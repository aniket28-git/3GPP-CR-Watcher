@echo off
rem ---------------------------------------------------------------------------
rem Registers a Windows Task Scheduler job: every Monday 09:00 (local time).
rem Change /ST or /D below to taste, then run this file once.
rem Remove it later with:  schtasks /Delete /TN "3GPP CR watcher" /F
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
schtasks /Create /TN "3GPP CR watcher" /TR "\"%~dp0run_weekly.bat\"" /SC WEEKLY /D MON /ST 09:00 /F
if %ERRORLEVEL%==0 (
    echo Scheduled. Check it in Task Scheduler ^> Task Scheduler Library ^> "3GPP CR watcher".
    echo Note: the laptop must be on and logged in at that time; if it is not,
    echo open the task's Settings tab and tick "Run task as soon as possible after a scheduled start is missed".
)
