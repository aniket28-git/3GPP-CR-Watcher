@echo off
rem ---------------------------------------------------------------------------
rem Daily job (Phase 12.7): email leads whose "Monitor" revisit date has come.
rem No download, takes a second. Registered by schedule_weekly.bat.
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
    echo Run setup.bat first.
    exit /b 1
)
.venv\Scripts\python -m cr_watcher revisits
exit /b %ERRORLEVEL%
