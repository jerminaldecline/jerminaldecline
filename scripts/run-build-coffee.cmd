@echo off
REM Scheduled-task wrapper for build-coffee.py (no PowerShell, no policy changes).
REM Rebuilds public/coffee.json from the two Coffee Brand Coffee trackers and
REM commits+pushes it (data -> main). Since 2026-12-18 it runs every 30 min from
REM 10:00 to 23:30 with --auto, which publishes only once today's Amazon scan is
REM complete and passes the checks in auto_gate (see build-coffee.py); until then each
REM run is a no-op. The old single 13:30 run often fired mid-scan.
REM Logs to %LOCALAPPDATA%\jerminaldecline\build-coffee.log.
setlocal
set "PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
set "LOGDIR=%LOCALAPPDATA%\jerminaldecline"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
>> "%LOGDIR%\build-coffee.log" echo.
>> "%LOGDIR%\build-coffee.log" echo ===== run %DATE% %TIME% =====
"%PY%" "%~dp0build-coffee.py" --auto >> "%LOGDIR%\build-coffee.log" 2>&1
set "RC=%ERRORLEVEL%"
>> "%LOGDIR%\build-coffee.log" echo exit code: %RC%
REM Propagate the real result to Task Scheduler (LastTaskResult).
endlocal & exit /b %RC%
