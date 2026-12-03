@echo off
rem Runs the pytest suite on the saved 3GPP pages in tests\fixtures (no network).
cd /d "%~dp0"
.venv\Scripts\python -m pytest -v %*
