@echo off
rem ---------------------------------------------------------------------------
rem Web UI in DEMO MODE: runs read the saved pages in tests\fixtures (week 1 and
rem week 2) and write only to demo\out\. Your real data\cr.db is not touched.
rem Try: Create baseline (week 1) -> choose "Demo week 2" -> Run now.
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
if exist demo\out rmdir /s /q demo\out
.venv\Scripts\python -m cr_watcher ui --demo %*
pause
