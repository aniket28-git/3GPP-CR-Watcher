@echo off
rem ---------------------------------------------------------------------------
rem Weekly job: fetch all watched specs, record changes, write the HTML digest.
rem Output: reports\latest.html (+ a dated copy). Log: data\cr-watcher.log
rem Exit code 0 = OK, 2 = some specs failed (see the red box in the digest).
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
    echo Run setup.bat first.
    exit /b 1
)
.venv\Scripts\python -m cr_watcher run %*
exit /b %ERRORLEVEL%
