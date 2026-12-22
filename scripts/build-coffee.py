#!/usr/bin/env python3
"""
Build public/coffee.json from the two Coffee Brand Coffee trackers.

Inputs (both outside this repo, on OneDrive; override with env vars):
  COFFEE_AMAZON_CSV    StockTracker/tracker_data/history.csv
                       date,time,asin,label,available,price,status  (1 row per SKU per run)
  COFFEE_AMAZON_CATALOG StockTracker/tracker_data/products.json  (asin -> canonical label)
  COFFEE_SHOPIFY_CSV   ShopifyTracker/data/shopify_history.csv
                       date,time,product,variant,price,compare_at,stock,status

What this does is CLEANING and ALIGNMENT only. Every derived figure (units sold,
restocks, revenue, margin) is computed in the page from the aligned series, so
the controls there (period, margin, bulk-drop handling) can recompute live.

Cleaning rules, and why:
  * One reading per SKU per day: the LAST by time. Catch-up runs produce a second
    reading on ~4% of SKU-days; the later one is the better-rested read.
  * Amazon "available" is used only when it is an exact number. Blank (no stock
    figure / read failed / timeout) and any "at least N" value are both emitted
    as null - "unknown that day" - and the page skips such days when it
    differences stock. Treating a lower bound as a number would invent sales.
  * "out of stock" rows carry available=0, which IS a real reading (zero).
  * Amazon price: a per-SKU MODAL in-stock price is emitted alongside the daily
    price series. About a third of listings flap between $19.99 and $85 because
    the tracker records whichever size variant Amazon puts in the buy box, most
    often the 5 lb one while the 12 oz is out of stock. The daily series keeps
    the raw reads for the price log; valuations use the modal figure.
  * Non-persistent price misreads are emitted as null, not a number, the same
    "no usable reading" class the stock rule already nulls (see clean_prices /
    detect_bad_days). An isolated spike ABOVE 1.35x the modal is always dropped -
    a sudden hike is never the real selling price (buy-box flip to a pricier
    seller/size, or the upward half of a bad scan; a site-wide one on 2026-09-11
    put $44/$85/$95 on 42 of 68 listings for a day). A reading far BELOW the modal
    is dropped ONLY on a detected bad-scan day, so genuine clearance (short or
    stepped, e.g. Tigers Blood to $10-12, Spiked Jack-o'-Lantern to $9.49) is
    never erased. Sustained reads are always kept; raw reads stay in the CSV.
  * Size is not in the Amazon label (the same name is listed once per size), so
    it is inferred: K-Cups -> 12-pack, "Kona" -> 7oz, modal price >= $45 -> 5lb,
    else 12oz.
  * Shopify is still read and summarised in the run log for our own reference,
    but is not part of the published JSON (2026-10-09): its reported stock is
    merchant-configured, not a dependable sales signal. in_stock -> the reported
    number; sold_out -> 0; any other status -> null.

Usage:
  python scripts/build-coffee.py            # write public/coffee.json, print a summary
  python scripts/build-coffee.py --commit   # + git add/commit/push to main
  python scripts/build-coffee.py --auto     # as --commit, but only once today's scan is
                                            # complete and passes auto_gate (run by the scan)
"""
import csv, json, os, re, sys, subprocess, collections, datetime
from pathlib import Path


def scan_today():
    """The scanner's date. history.csv rows are stamped in Wisconsin time (US Central)
    whichever machine ran the scan, so the freshness guard and the commit message must
    read the same clock: a scan started at 01:00 UK is 19:00 the previous day there, and
    the PC's own date would call it stale (2026-12-22). UTC-6, or UTC-5 from the second
    Sunday in March to the first Sunday in November at 2 am local, as the scanner does."""
    utc = datetime.datetime.now(datetime.timezone.utc)

    def nth_sunday(month, n):
        first = datetime.date(utc.year, month, 1)
        return first + datetime.timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))
    dst_start = datetime.datetime.combine(nth_sunday(3, 2), datetime.time(8), datetime.timezone.utc)   # 2 am CST
    dst_end = datetime.datetime.combine(nth_sunday(11, 1), datetime.time(7), datetime.timezone.utc)    # 2 am CDT
    offset = -5 if dst_start <= utc < dst_end else -6
    return (utc + datetime.timedelta(hours=offset)).date().isoformat()

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "public" / "coffee.json"
ONEDRIVE = Path(os.environ.get("USERPROFILE", "C:/Users/bradw")) / "OneDrive" / "Desktop" / "Project FIles" / "StockTracker"
AMAZON_CSV = Path(os.environ.get("COFFEE_AMAZON_CSV", ONEDRIVE / "StockTracker" / "tracker_data" / "history.csv"))
AMAZON_CATALOG = Path(os.environ.get("COFFEE_AMAZON_CATALOG", ONEDRIVE / "StockTracker" / "tracker_data" / "products.json"))
SHOPIFY_CSV = Path(os.environ.get("COFFEE_SHOPIFY_CSV", ONEDRIVE / "ShopifyTracker" / "data" / "shopify_history.csv"))
AUTO = "--auto" in sys.argv
COMMIT = "--commit" in sys.argv or AUTO
BAD_DAYS = set()   # filled by build_amazon; read by auto_gate


def log(msg):
    print(f"[build-coffee] {msg}", flush=True)


def money(s):
    s = (s or "").strip().replace("$", "").replace(",", "")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def mode(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    c = collections.Counter(values)
    top = max(c.values())
    # tie -> the lower price (the 12 oz default, not the 5 lb variant)
    return min(v for v, n in c.items() if n == top)


def _held(prices, i, min_run=3, tol=0.08):
    """Is prices[i] part of a run of >= min_run adjacent readings near its value?
    A real price persists; an isolated 1-2 day reading does not."""
    p = prices[i]
    if p is None:
        return False
    n = len(prices)
    run, j = 1, i - 1
    while j >= 0 and prices[j] is not None and abs(prices[j] - p) <= tol * p:
        run += 1; j -= 1
    j = i + 1
    while j < n and prices[j] is not None and abs(prices[j] - p) <= tol * p:
        run += 1; j += 1
    return run >= min_run


def detect_bad_days(skus, hi=1.35, thresh=5):
    """Day-indices where >= thresh listings each read a price above hi x their
    own modal at once. One scan can't make dozens of unrelated coffees jump to
    the same few prices by chance - it means that scan grabbed the wrong element
    across the run (a variant/seller price, or a bad page). 2026-09-11 hit 42 of
    68; smaller bursts hit 2026-07-05, 08-01, 08-13, 08-27."""
    bad = collections.Counter()
    for s in skus:
        m = s["price"]
        if not m:
            continue
        for i, p in enumerate(s["prices"]):
            if p is not None and p > hi * m:
                bad[i] += 1
    return {i for i, c in bad.items() if c >= thresh}


def clean_prices(prices, modal, bad_days, hi=1.35, lo=0.65):
    """Null non-persistent price misreads, asymmetrically.

    ALWAYS drop a non-held reading ABOVE 1.35 x the modal: a sudden one/two-day
    hike is never this seller's real selling price - it's the buy box flipping to
    a pricier seller or the 5 lb size, or the upward half of a bad scan. These are
    the spikes that dominate the price chart.

    Drop a non-held reading far BELOW the modal ONLY on a detected bad-scan day.
    Off a bad day a low reading is left alone, because genuine clearance is real
    and can be short or drift down in steps (Tigers Blood to $10-12 in Oct, Spiked
    Jack-o'-Lantern to $9.49 in Nov) - never erase that.

    Sustained reads - real clearance, the 5 lb $85-while-out-of-stock runs - are
    always kept (they are held). Nulled days show as a gap, "no usable reading",
    the same policy the stock rule already uses; the raw reads stay in history.csv.
    Returns (cleaned, n_nulled). Added 2026-11-12 after the price log showed these.
    """
    if modal is None or modal <= 0:
        return list(prices), 0
    out = list(prices)
    nulled = 0
    for i, p in enumerate(prices):
        if p is None:
            continue
        high = p > hi * modal
        low = p < lo * modal
        if not (high or (low and i in bad_days)):
            continue
        if not _held(prices, i):
            out[i] = None
            nulled += 1
    return out, nulled


def tidy(label):
    return (label or "").replace("\ufffd", "'").replace("\u2019", "'").strip()


def _usable_reading(r):
    """True if this row is a reading we can publish as a number: an exact stock
    read, or an explicit out-of-stock (available=0). A floor (">=30") or a failed/
    blocked read is NOT usable - its available is blank or non-numeric."""
    st = (r.get("status") or "").strip().lower()
    av = (r.get("available") or "").strip()
    return (st.startswith("ok") or st.startswith("out")) and bool(re.fullmatch(r"\d+", av))


# ---------------------------------------------------------------- Amazon ---
def build_amazon():
    if not AMAZON_CSV.exists():
        log(f"Amazon history not found: {AMAZON_CSV}")
        return None
    catalog = {}
    if AMAZON_CATALOG.exists():
        for p in json.load(open(AMAZON_CATALOG, encoding="utf-8")):
            catalog[p["asin"]] = p   # keep the whole entry (label + optional explicit size)
    rows = list(csv.DictReader(open(AMAZON_CSV, encoding="utf-8", errors="replace")))
    rows.sort(key=lambda r: (r["date"], r["time"]))
    by = collections.defaultdict(dict)          # asin -> date -> chosen row
    last_label = {}
    for r in rows:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["date"] or ""):
            continue
        # One reading per SKU per day. Normally the LAST by time wins - a later
        # catch-up read is usually the better-rested one. EXCEPTION (2026-12-08): a
        # later read that only FLOORED (">=30") or FAILED must not erase an earlier
        # EXACT on the same day. When a later read in a run comes back worse than an
        # earlier clean one, plain "last wins" was dropping real numbers already
        # captured. Rule: the last USABLE read (an exact number / explicit
        # out-of-stock) wins; a floor/fail is kept only when the day has no usable
        # read at all. Measured when this landed: exactly 3 SKU-days changed (all
        # 2026-12-08); 0 historical days moved.
        prev = by[r["asin"]].get(r["date"])
        if prev is None or _usable_reading(r) or not _usable_reading(prev):
            by[r["asin"]][r["date"]] = r
        if r.get("label"):
            last_label[r["asin"]] = tidy(r["label"])
    days = sorted({d for a in by.values() for d in a})
    skus = []
    for asin, per_day in by.items():
        entry = catalog.get(asin) or {}
        label = tidy(entry.get("label")) or last_label.get(asin) or asin
        family, _, name = label.partition(" - ")
        if not name:
            family, name = "Other", label
        family = {"K-Cups": "K-Cups", "Ground": "Ground", "Whole Bean": "Whole Bean"}.get(family.strip(), "Other")
        stock, prices, statuses = [], [], []
        for d in days:
            r = per_day.get(d)
            if r is None:
                stock.append(None); prices.append(None); continue
            av = (r.get("available") or "").strip()
            stock.append(int(av) if re.fullmatch(r"\d+", av) else None)
            prices.append(money(r.get("price")))
            statuses.append((r.get("status") or "").strip())
        in_stock_prices = [p for p, s, r in zip(prices, stock, [per_day.get(d) for d in days])
                           if p is not None and s and (r.get("status") or "").startswith("ok")]
        price = mode(in_stock_prices) if in_stock_prices else mode(prices)
        # Size: an explicit catalogue "size" wins (read off the listing, e.g. the
        # 12 oz hot-cocoa tubs added 2026-10-11, which the price rule would only
        # default to 12oz by luck). Otherwise infer from family/price.
        size = (entry.get("size") or "").strip()
        if not size:
            if family == "K-Cups":
                size = "12-pack"
            elif "kona" in name.lower():
                size = "7oz"
            elif price is not None and price >= 45:
                size = "5lb"
            else:
                size = "12oz"
        known = [d for d, s in zip(days, stock) if s is not None]
        skus.append({
            "id": asin, "name": name.strip(), "family": family, "size": size,
            "price": price, "url": f"https://www.amazon.com/dp/{asin}",
            "stock": stock, "prices": prices,
            "lastReading": known[-1] if known else None,
        })
    # Price cleaning needs every SKU's modal first, so do it after the loop:
    # flag the bad-scan days (many listings spiking at once), then null each
    # SKU's non-persistent misreads. Raw reads remain in history.csv.
    bad_days = detect_bad_days(skus)
    BAD_DAYS.update(bad_days)
    nulled_total = 0
    for s in skus:
        s["prices"], nulled = clean_prices(s["prices"], s["price"], bad_days)
        nulled_total += nulled
    skus.sort(key=lambda s: (s["family"], s["name"], s["size"]))
    log(f"amazon: {len(bad_days)} bad-scan day(s); nulled {nulled_total} non-persistent price outliers")

    # Drop failed / aborted scan days from the PUBLISHED series (2026-12-04, after
    # the 11-27 + 12-02 residential-IP soft-flags). When the home IP is flagged the
    # scan's abort-net bails after ~15 SKUs - the rest read "read failed / possible
    # block" - leaving a thin, error-riddled day: 12-02..04 each read 0-1 exact of
    # 76, and 11-25 / 11-28 the same during the earlier flag. Those near-empty days
    # pollute the charts and understate sales. A COMPLETE run reads every SKU (76/76
    # "ok" or explicit out-of-stock, high-stock ones floored to null); the gap
    # between a complete day and an aborted one is clean - ~76 vs ~15 genuine reads -
    # so a day must have genuine reads for at least half the catalogue to publish.
    # Raw rows stay in history.csv untouched; this only gates coffee.json. (A failed
    # "today" is thus dropped too, so the freshness guard below sees fresh=0 and
    # refuses to republish on a flagged day - the last good day stays live.)
    genuine = collections.Counter()
    for per_day in by.values():
        for d, r in per_day.items():
            st = (r.get("status") or "").strip().lower()
            if st.startswith("ok") or st.startswith("out"):
                genuine[d] += 1
    min_reads = max(1, len(skus) // 2)
    dropped = [d for d in days if genuine[d] < min_reads]
    if dropped:
        keep = [i for i, d in enumerate(days) if genuine[d] >= min_reads]
        days = [days[i] for i in keep]
        for s in skus:
            s["stock"] = [s["stock"][i] for i in keep]
            s["prices"] = [s["prices"][i] for i in keep]
            known = [d for d, v in zip(days, s["stock"]) if v is not None]
            s["lastReading"] = known[-1] if known else None
        log(f"amazon: dropped {len(dropped)} failed/incomplete day(s) (<{min_reads} genuine reads): {', '.join(dropped)}")
    return {"days": days, "skus": skus, "cap": None}


# --------------------------------------------------------------- Shopify ---
def build_shopify():
    if not SHOPIFY_CSV.exists():
        log(f"Shopify history not found: {SHOPIFY_CSV}")
        return None
    rows = list(csv.DictReader(open(SHOPIFY_CSV, encoding="utf-8", errors="replace")))
    rows.sort(key=lambda r: (r["date"], r["time"]))
    by = collections.defaultdict(dict)
    for r in rows:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["date"] or ""):
            continue
        by[(tidy(r["product"]), tidy(r["variant"]))][r["date"]] = r
    days = sorted({d for a in by.values() for d in a})
    skus = []
    for (product, variant), per_day in by.items():
        v = variant.lower()
        if "12 pack" in v or "kcup" in product.lower():
            family = "K-Cups"
        elif "whole bean" in v:
            family = "Whole Bean"
        elif "ground" in v:
            family = "Ground"
        else:
            family = "Other"
        size = ("5lb" if "5lb" in v else "7oz" if "7oz" in v else "12oz" if "12oz" in v
                else "12-pack" if family == "K-Cups" else "")
        stock, prices, compare = [], [], []
        for d in days:
            r = per_day.get(d)
            if r is None:
                stock.append(None); prices.append(None); compare.append(None); continue
            st = (r.get("status") or "").strip()
            sv = (r.get("stock") or "").strip()
            if st == "in_stock" and re.fullmatch(r"\d+", sv):
                stock.append(int(sv))
            elif st == "sold_out":
                stock.append(0)
            else:
                stock.append(None)
            prices.append(money(r.get("price")))
            c = money(r.get("compare_at"))
            compare.append(c if c and prices[-1] is not None and c > prices[-1] else None)
        latest_price = next((p for p in reversed(prices) if p is not None), None)
        known = [d for d, s in zip(days, stock) if s is not None]
        skus.append({
            "id": f"{product} / {variant}", "name": product, "variant": variant,
            "family": family, "size": size, "price": latest_price,
            "url": "https://coffeebrandcoffee.com/",
            "stock": stock, "prices": prices, "compareAt": compare,
            "lastReading": known[-1] if known else None,
        })
    skus.sort(key=lambda s: (s["family"], s["name"], s["size"], s["variant"]))
    return {"days": days, "skus": skus, "cap": None}


# ------------------------------------------------------------------ main ---
def auto_gate(amazon, today):
    """--auto publishes a day only once it is COMPLETE and passes sanity checks
    (2026-12-18). Returns (ok, reason). Called by the scan itself when it finishes
    with every item read, on the machine that holds this repo.

    Complete: every product in the catalogue has an exact reading (or an explicit
    sold-out) dated today. Checks, set from 124 historical scan-to-scan pairs:
      * today is not a detected bad-scan day (many prices jumping at once);
      * total units on the items read both days moved between -15% and +30% vs the
        previous published day (history: -9.8% .. +25.3%, the rises being restocks);
      * no more than 12 items each moved by over half their stock and over 20 units
        (history: at most 8, on August restock days).
    A day that fails stays unpublished for a person to look at."""
    if not amazon or not amazon["days"] or amazon["days"][-1] != today:
        return False, "no reading dated today yet"
    ids = [p["asin"] for p in json.load(open(AMAZON_CATALOG, encoding="utf-8"))] \
        if AMAZON_CATALOG.exists() else [s["id"] for s in amazon["skus"]]
    by_id = {s["id"]: s for s in amazon["skus"]}
    i = len(amazon["days"]) - 1
    missing = [a for a in ids if a not in by_id or by_id[a]["stock"][i] is None]
    if missing:
        return False, f"not complete yet: {len(ids) - len(missing)}/{len(ids)} exact readings today"
    if today in BAD_DAYS:
        return False, "VALIDATION FAILED: today's prices look like a bad scan"
    if i == 0:
        return True, "complete (no previous day to compare)"
    j = i - 1
    both = [s for s in amazon["skus"] if s["stock"][i] is not None and s["stock"][j] is not None]
    t0 = sum(s["stock"][j] for s in both)
    t1 = sum(s["stock"][i] for s in both)
    pct = 100.0 * (t1 - t0) / t0 if t0 else 0.0
    if not -15.0 <= pct <= 30.0:
        return False, (f"VALIDATION FAILED: total units {t0} -> {t1} ({pct:+.1f}%) vs "
                       f"{amazon['days'][j]}, outside -15%..+30%")
    big = [s["name"] for s in both
           if abs(s["stock"][i] - s["stock"][j]) > max(20, 0.5 * max(s["stock"][j], 1))]
    if len(big) > 12:
        return False, (f"VALIDATION FAILED: {len(big)} items moved by over half their stock "
                       f"since {amazon['days'][j]} (limit 12)")
    return True, (f"complete and valid: {len(ids)}/{len(ids)} readings, total {t0} -> {t1} "
                  f"({pct:+.1f}%) vs {amazon['days'][j]}, {len(big)} big mover(s)")


def main():
    amazon = build_amazon()
    shopify = build_shopify()
    # Shopify is still scraped and summarised in the run log below for our own
    # reference, but dropped from the published JSON on 2026-10-09: its reported
    # stock is merchant-configured and not a reliable sales signal, so the public
    # page is Amazon-only, where the unit count is a dependable hard figure.
    out = {
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "amazon": amazon,
    }
    text = json.dumps(out, separators=(",", ":"), ensure_ascii=False)
    old = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
    # only the timestamp changed -> don't churn a commit for nothing
    strip = lambda t: re.sub(r'"generated":"[^"]*"', "", t)
    changed = strip(old) != strip(text)
    if changed or not OUT.exists():
        OUT.write_text(text, encoding="utf-8")
    for name, ch in (("amazon", amazon), ("shopify", shopify)):
        if ch:
            n_known = sum(1 for s in ch["skus"] for v in s["stock"] if v is not None)
            log(f"{name}: {len(ch['skus'])} SKUs x {len(ch['days'])} days ({ch['days'][0]} .. {ch['days'][-1]}), {n_known} exact readings")
    log(f"{'wrote' if changed else 'unchanged'} {OUT.relative_to(ROOT)} ({len(text)//1024} KB)")

    if not COMMIT:
        return 0
    # Freshness guard (2026-11-18): the scan and the publish now run on different
    # machines - the spare laptop scans Amazon on the home IP, OneDrive carries
    # history.csv here, and this PC builds + pushes at 13:30. If the scan never landed
    # (laptop asleep, OneDrive unsynced, scanner crashed) the CSV has no reading dated
    # today, and committing would republish yesterday's numbers under a fresh
    # "generated" stamp as if they were today's. Refuse to push a day with no reading
    # of its own. A healthy day lands 76/76 exact readings; the failure is a clean
    # zero, so this trips only when today's scan is genuinely missing. Fail closed.
    # "Today" is the scanner's day, not this PC's: see scan_today().
    today = scan_today()
    fresh = sum(1 for s in amazon["skus"] for d, v in zip(amazon["days"], s["stock"])
                if d == today and v is not None) if amazon else 0
    if not fresh:
        newest = amazon["days"][-1] if amazon and amazon["days"] else "none"
        log(f"ABORT commit: no Amazon reading dated today ({today}, scanner's clock); newest is {newest}. "
            f"Scan did not run or OneDrive is unsynced - not publishing stale data.")
        return 5
    log(f"freshness ok: {fresh} exact Amazon readings dated {today}")
    if AUTO:
        ok, why = auto_gate(amazon, today)
        log(f"auto: {why}")
        if not ok:
            # Not complete -> exit 0, nothing published. A failed check exits 7 so the
            # caller's log shows the day was refused rather than merely incomplete.
            return 7 if why.startswith("VALIDATION FAILED") else 0
    # Compare with what is COMMITTED, not with the file on disk: a dry run (no --commit)
    # rewrites the file, after which an on-disk comparison said "nothing to commit" and
    # the day never went out (hit 2026-12-12). [2026-12-18]
    head = subprocess.run(["git", "show", "HEAD:public/coffee.json"], cwd=ROOT,
                          capture_output=True, text=True, encoding="utf-8").stdout
    if strip(head) == strip(text):
        log("nothing to commit (already live)")
        return 0
    if not changed:
        OUT.write_text(text, encoding="utf-8")
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    if branch != "main":
        log(f"ABORT commit: repo is on '{branch}', not main (data goes to main only)")
        return 2
    subprocess.run(["git", "add", "public/coffee.json"], cwd=ROOT, check=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode == 0:
        log("nothing staged")
        return 0
    msg = f"chore: coffee data ({today})"
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=ROOT, check=True)
    for attempt in range(3):   # bots push to main ~10x/day; retry the race
        rb = subprocess.run(["git", "pull", "--rebase", "--autostash", "origin", "main", "-q"], cwd=ROOT)
        if rb.returncode != 0:
            subprocess.run(["git", "rebase", "--abort"], cwd=ROOT)
            log("ABORT push: rebase conflict on pull; commit left local, repo restored.")
            return 3
        if subprocess.run(["git", "push", "-q", "origin", "main"], cwd=ROOT).returncode == 0:
            log(f"committed and pushed: {msg}")
            return 0
    log("push failed after 3 attempts; commit left local")
    return 4


if __name__ == "__main__":
    sys.exit(main())
