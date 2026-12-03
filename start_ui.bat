@echo off
rem ---------------------------------------------------------------------------
rem Starts the CR watcher web UI and opens it in your browser:
rem     http://127.0.0.1:8765/
rem Only this laptop can open it. Keep this window open while you use the UI;
rem close it (or press Ctrl+C) to stop. Uses the same config.yaml and data\cr.db
rem as run_weekly.bat, so the weekly scheduled task keeps working independently.
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
    echo Run setup.bat first.
    pause
    exit /b 1
)
.venv\Scripts\python -m cr_watcher ui %*
pause
