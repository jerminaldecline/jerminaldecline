#!/usr/bin/env node
/**
 * Build public/daily-views.json — daily VIEW GAINS across the network,
 * split by format (Shorts / long-form) and by content age (uploaded THIS
 * month vs. from PREVIOUS months), per channel.
 *
 * data.json only carries each video's *current* cumulative view count, so it
 * cannot say how many views arrived on a given day. That signal lives in the
 * sibling jerminaldecline-snapshots repo: twice-daily full dumps of every
 * video's viewCount. We diff consecutive daily snapshots per video and bucket
 * the gain. The "Daily views" panel reads this side-file — same arrangement as
 * removed-reasons.json.
 *
 * Day attribution (Central Time / Wisconsin): the creator is in Wisconsin, and
 * we want each day's figure to line up with HIS calendar day. We take one
 * snapshot per date (the AM dump, captured ~00-04 UTC ≈ ~19-23 CT the previous
 * evening — closest to Central midnight; PM as fallback). The gain between the
 * snapshot dated D and the snapshot dated D+1 covers, in CT terms, roughly the
 * whole of day D, so it is labelled D. Because snapshots are only twice-daily,
 * a "day" here is an approximate ~24h window, not an exact CT-midnight boundary.
 *
 * "This month vs previous months" is evaluated per day against that day's own
 * month, which is well-defined: the panel only ever shows days within a single
 * month, so a video published in that same month is "this month", anything
 * earlier is "previous months" (a video can't gain views before it exists, so
 * nothing later ever contributes).
 *
 * Usage:  node scripts/build-daily-views.js
 *         node scripts/build-daily-views.js --snapshots ../jerminaldecline-snapshots
 */
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

const args = process.argv.slice(2);
const snapArg = args.includes('--snapshots') ? args[args.indexOf('--snapshots') + 1] : null;
// SNAPSHOTS_DIR matches the convention used by the sibling Python builders so
// this drops into the same "Rebuild view-velocity.json" CI step unchanged.
const SNAP_DIR = path.resolve(snapArg || process.env.SNAPSHOTS_DIR || path.join(__dirname, '..', '..', 'jerminaldecline-snapshots', 'snapshots'));
const OUT = path.join(__dirname, '..', 'public', 'daily-views.json');
// Per-video breakdown of each day, one file per month, for the click-to-expand
// list under the Daily views chart: the top TOP videos by views gained that day
// plus a bucketed remainder, so a day's list always sums to its bar.
const VID_DIR = path.join(__dirname, '..', 'public', 'daily-videos');
const TOP = 30;

// Publish month in the creator's local (Central) time, cached per timestamp.
const _fmt = new Intl.DateTimeFormat('en-US', { timeZone: 'America/Chicago', year: 'numeric', month: '2-digit' });
const _pmCache = new Map();
function pubMonthCT(iso) {
  if (!iso) return null;
  if (_pmCache.has(iso)) return _pmCache.get(iso);
  let ym;
  try { const o = {}; for (const x of _fmt.formatToParts(new Date(iso))) if (x.type !== 'literal') o[x.type] = x.value; ym = o.year + '-' + o.month; }
  catch (e) { ym = String(iso).slice(0, 7); }
  _pmCache.set(iso, ym);
  return ym;
}

// Publish DATE (YYYY-MM-DD) in Central time — used to flag the "final week of the
// previous month" slice of the prior-months bucket (a recency cut, not a new bucket).
const _fmtD = new Intl.DateTimeFormat('en-US', { timeZone: 'America/Chicago', year: 'numeric', month: '2-digit', day: '2-digit' });
const _pdCache = new Map();
function pubDateCT(iso) {
  if (!iso) return null;
  if (_pdCache.has(iso)) return _pdCache.get(iso);
  let ymd;
  try { const o = {}; for (const x of _fmtD.formatToParts(new Date(iso))) if (x.type !== 'literal') o[x.type] = x.value; ymd = o.year + '-' + o.month + '-' + o.day; }
  catch (e) { ymd = String(iso).slice(0, 10); }
  _pdCache.set(iso, ymd);
  return ymd;
}

function loadSnap(file) {
  const d = JSON.parse(zlib.gunzipSync(fs.readFileSync(path.join(SNAP_DIR, file))));
  const m = new Map();
  for (const v of d.videos) m.set(v.id, v);
  return { videos: m, channels: d.channels || {}, at: (d.meta && Date.parse(d.meta.lastUpdated)) || 0 };
}

function main() {
  const all = fs.readdirSync(SNAP_DIR).filter(f => /^\d{4}-\d{2}-\d{2}-(AM|PM)\.json\.gz$/.test(f)).sort();
  // One file per date, preferring the AM dump (closest to Central midnight).
  const byDate = new Map();
  for (const f of all) {
    const date = f.slice(0, 10), half = f.slice(11, 13);
    const cur = byDate.get(date);
    if (!cur || (cur.half === 'PM' && half === 'AM')) byDate.set(date, { file: f, half });
  }
  const dates = [...byDate.keys()].sort();
  if (dates.length < 2) { console.error('Need at least two daily snapshots.'); process.exit(1); }

  // Videos that are currently unavailable (privatised / deleted), keyed to the
  // Central-time date each was FOUND gone. A video's gains on days it was still
  // live are real views that happened, and they stay in the main buckets; only
  // gains from the day it vanished onward go to `removed`. Until 2026-12-07 this
  // excluded a since-removed video from the whole history, which was invisible
  // while removals were a handful and wiped the Shorts line back to June when
  // 2,628 Shorts were deleted in one night. `removedLive` keeps a per-day tally
  // of the while-live gains of since-removed videos, so the panel can say how
  // much of a day belonged to videos that no longer exist.
  const goneOn = new Map();
  try {
    const data = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'public', 'data.json'), 'utf8'));
    for (const v of (data.videos || [])) if (v.unavailable) goneOn.set(v.id, pubDateCT(v.unavailableSince) || '0000-00-00');
    console.log('unavailable videos: ' + goneOn.size + ' (views count up to the day each was found gone)');
  } catch (e) { console.warn('Could not load data.json for the unavailable filter — nothing excluded:', e.message); }

  const days = {};
  const removed = {};                       // [newShort, newLong, oldShort, oldLong] gains of removed videos from the day found gone
  const removedLive = {};                   // same shape: gains of since-removed videos on days they were still live
  const perMonth = {};                      // YYYY-MM -> { days: { date: { channelId: { top, rest } } } }
  const channelTitles = {};
  let prev = loadSnap(byDate.get(dates[0]).file);
  Object.entries(prev.channels).forEach(([id, c]) => { channelTitles[id] = c.title || c.handle || id; });

  for (let i = 1; i < dates.length; i++) {
    const labelDate = dates[i - 1];                 // gain over ~CT day = earlier snapshot's date
    const dayMonth = labelDate.slice(0, 7);         // this-month test is against the labelled day's month
    // Previous calendar month + the first day of its final 7-day window. Used to
    // flag the freshest slice of the "previous months" bucket.
    const _dmY = +dayMonth.slice(0, 4), _dmM = +dayMonth.slice(5, 7);
    const _pmY = _dmM === 1 ? _dmY - 1 : _dmY, _pmM = _dmM === 1 ? 12 : _dmM - 1;
    const prevMonth = _pmY + '-' + String(_pmM).padStart(2, '0');
    const prevMonthCutoff = new Date(Date.UTC(_pmY, _pmM, 0)).getUTCDate() - 6; // last 7 days inclusive
    const cur = loadSnap(byDate.get(dates[i]).file);
    Object.entries(cur.channels).forEach(([id, c]) => { channelTitles[id] = c.title || c.handle || id; });

    // per-channel [newShort, newLong, oldShort, oldLong]
    const prevTime = prev.at || Date.parse(dates[i - 1] + 'T00:00:00Z');
    const perCh = {};
    const remCh = {};
    const remLiveCh = {};
    const listCh = {};                            // channelId -> [[videoId, gain, isShort, isNew], ...]
    for (const [id, v] of cur.videos) {
      const before = prev.videos.get(id);
      let gain;
      if (before) {
        gain = (v.views || 0) - (before.views || 0);
        if (gain <= 0) continue;                     // clamp drops (privatisations/corrections) to zero
      } else {
        // First time this video appears. Count its whole view count ONLY if it
        // is a genuinely new upload (published since the previous snapshot) —
        // those views all accrued inside this window, and skipping them would
        // drop every upload's debut burst (the biggest chunk of its views).
        // A video merely reappearing (un-privated, or re-added by the audit)
        // carries historical views that were NOT gained now, so skip it.
        const pub = Date.parse(v.publishedAt || '');
        if (!(pub > prevTime)) continue;
        gain = v.views || 0;
        if (gain <= 0) continue;
      }
      const isNew = pubMonthCT(v.publishedAt) === dayMonth;
      const idx = (isNew ? 0 : 2) + (v.isShort ? 0 : 1);
      // Since-removed video: from the day it was found gone its gains go to
      // `removed` and stay out of the main buckets. Before that day they count
      // like any other video's, and are also noted in `removedLive`.
      const gone = goneOn.get(id);
      if (gone !== undefined) {
        if (labelDate >= gone) {
          const rarr = remCh[v.channelId] || (remCh[v.channelId] = [0, 0, 0, 0]);
          rarr[idx] += gain;
          continue;
        }
        const larr = remLiveCh[v.channelId] || (remLiveCh[v.channelId] = [0, 0, 0, 0]);
        larr[idx] += gain;
      }
      const arr = perCh[v.channelId] || (perCh[v.channelId] = [0, 0, 0, 0, 0, 0]);
      arr[idx] += gain;
      (listCh[v.channelId] || (listCh[v.channelId] = [])).push([id, Math.round(gain), v.isShort ? 1 : 0, isNew ? 1 : 0]);
      // Prev-month-final-week: an *additional* recency tally over the old bucket
      // (already counted above) — uploads from the last 7 days of the prev month.
      if (!isNew) {
        const pd = pubDateCT(v.publishedAt);
        if (pd && pd.slice(0, 7) === prevMonth && (+pd.slice(8, 10)) >= prevMonthCutoff) {
          arr[4 + (v.isShort ? 0 : 1)] += gain;
        }
      }
    }
    // Drop channels with no gains that day; round to ints.
    const rec = {};
    for (const [id, arr] of Object.entries(perCh)) {
      if (arr.some(n => n)) rec[id] = arr.map(n => Math.round(n));
    }
    days[labelDate] = rec;
    // The same day, video by video. rest is bucketed like the value arrays above
    // ([newShort, newLong, oldShort, oldLong], each [count, gain]) so the page can
    // apply the chart's format and prior-months toggles to the remainder too.
    const dayList = {};
    for (const [chId, list] of Object.entries(listCh)) {
      list.sort((a, b) => b[1] - a[1]);
      const rest = [[0, 0], [0, 0], [0, 0], [0, 0]];
      for (const e of list.slice(TOP)) { const bi = (e[3] ? 0 : 2) + (e[2] ? 0 : 1); rest[bi][0]++; rest[bi][1] += e[1]; }
      dayList[chId] = { top: list.slice(0, TOP), rest };
    }
    if (Object.keys(dayList).length) (perMonth[dayMonth] || (perMonth[dayMonth] = { days: {} })).days[labelDate] = dayList;
    const remRec = {};
    for (const [id, arr] of Object.entries(remCh)) { if (arr.some(n => n)) remRec[id] = arr.map(n => Math.round(n)); }
    if (Object.keys(remRec).length) removed[labelDate] = remRec;
    const remLiveRec = {};
    for (const [id, arr] of Object.entries(remLiveCh)) { if (arr.some(n => n)) remLiveRec[id] = arr.map(n => Math.round(n)); }
    if (Object.keys(remLiveRec).length) removedLive[labelDate] = remLiveRec;
    prev = cur;
  }

  const out = {
    _note: 'Daily view gains across the network, split by format (Shorts/long-form) and content age (this-month vs previous-months uploads), per channel. Value arrays are [newShort, newLong, oldShort, oldLong, prevWeekShort, prevWeekLong] — the last two are a recency subset of the old buckets: views on uploads from the final 7 days of the previous calendar month. A since-removed (privatised/deleted) video counts in `days` up to the day it was found gone; from that day its gains are kept out and tallied in `removed` ([newShort, newLong, oldShort, oldLong]). `removedLive` (same shape) notes how much of each day came from videos that have since been removed.',
    _pw: true,
    _method: 'consecutive daily snapshot diffs (jerminaldecline-snapshots); a new upload\'s full view count is counted on first appearance (debut burst), reappearances of old videos are ignored, negative deltas clamped to 0; since-removed videos counted while live and excluded from the day they were found gone (tallied in removed); days labelled in Central Time (Wisconsin)',
    _generated: new Date().toISOString().slice(0, 10),
    _range: { from: dates[0], to: dates[dates.length - 2] },
    _channels: channelTitles,
    days,
    removed,
    removedLive,
  };
  fs.writeFileSync(OUT, JSON.stringify(out));
  fs.mkdirSync(VID_DIR, { recursive: true });
  for (const [ym, mf] of Object.entries(perMonth)) {
    fs.writeFileSync(path.join(VID_DIR, ym + '.json'), JSON.stringify({
      _note: 'The videos behind daily-views.json for ' + ym + ', per day and channel: top = the ' + TOP + ' videos that gained most views that day as [videoId, gain, isShort, publishedThisMonth]; rest = the remainder bucketed as [newShort, newLong, oldShort, oldLong], each [count, gain]. Same method and exclusions as daily-views.json, so a day here sums to its figures there.',
      _generated: out._generated, _month: ym, top: TOP, days: mf.days,
    }));
  }
  console.log('daily-videos/: ' + Object.keys(perMonth).length + ' month files written');
  // Summary
  let tot = 0; const dcount = Object.keys(days).length;
  for (const rec of Object.values(days)) for (const arr of Object.values(rec)) tot += arr[0] + arr[1] + arr[2] + arr[3];
  let rem = 0; for (const rec of Object.values(removed)) for (const arr of Object.values(rec)) rem += arr[0] + arr[1] + arr[2] + arr[3];
  console.log('daily-views.json: ' + dcount + ' days (' + out._range.from + ' → ' + out._range.to + '), ' + tot.toLocaleString() + ' views counted; ' + rem.toLocaleString() + ' excluded from ' + Object.keys(removed).length + ' days as removed');
}

main();
