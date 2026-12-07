@echo off
rem ---------------------------------------------------------------------------
rem Registers two Windows Task Scheduler jobs: the weekly run every Monday 09:00 and,
rem since Phase 12.7, a daily 09:30 check for Monitor revisit dates (no download).
rem Change /ST or /D below to taste, then run this file once.
rem Remove them later with:  schtasks /Delete /TN "3GPP CR watcher" /F
rem                          schtasks /Delete /TN "3GPP CR watcher - revisits" /F
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
schtasks /Create /TN "3GPP CR watcher" /TR "\"%~dp0run_weekly.bat\"" /SC WEEKLY /D MON /ST 09:00 /F
rem Phase 12.7: a small daily task for Monitor revisit reminders (no download).
schtasks /Create /TN "3GPP CR watcher - revisits" /TR "\"%~dp0run_revisits.bat\"" /SC DAILY /ST 09:30 /F
if %ERRORLEVEL%==0 (
    echo Scheduled. Check it in Task Scheduler ^> Task Scheduler Library ^> "3GPP CR watcher".
    echo Note: the laptop must be on and logged in at that time; if it is not,
    echo open the task's Settings tab and tick "Run task as soon as possible after a scheduled start is missed".
)
