@echo off
rem ---------------------------------------------------------------------------
rem One-time setup: creates a private Python environment in .venv and installs
rem the libraries from requirements.txt. Re-run any time; it is safe.
rem ---------------------------------------------------------------------------
setlocal
cd /d "%~dp0"

rem Prefer the Windows "py" launcher with 3.11, fall back to "python".
set "PY="
py -3.11 -c "import sys" >nul 2>&1 && set "PY=py -3.11"
if not defined PY (
    python -c "import sys; assert sys.version_info >= (3, 11)" >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" during installation.
    exit /b 1
)

if not exist .venv (
    echo Creating virtual environment with %PY% ...
    %PY% -m venv .venv || exit /b 1
)
echo Installing libraries ...
rem If pip needs your proxy:  set HTTPS_PROXY=http://proxy.company:8080  before running this file.
.venv\Scripts\python -m pip install --upgrade pip >nul
.venv\Scripts\python -m pip install -r requirements.txt || exit /b 1

echo.
echo Setup done. Next steps:
echo   run_tests.bat                      - check everything works (no network needed)
echo   start_ui.bat                       - web UI in your browser (demo_ui.bat = offline demo)
echo   .venv\Scripts\python -m cr_watcher fetch      - M1: CR count per spec (needs network)
echo   .venv\Scripts\python -m cr_watcher backfill   - store today's state as the baseline
echo   run_weekly.bat                     - fetch, diff and write reports\latest.html
endlocal
