@echo off
rem ---------------------------------------------------------------------------
rem Offline demo of M1-M3 using the saved pages in tests\fixtures (no network).
rem Writes only to demo\out\ - your real data\cr.db is not touched.
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
if exist demo\out rmdir /s /q demo\out
set PYEXE=.venv\Scripts\python
echo === M1: fetch (week 1 pages) ===
%PYEXE% -m cr_watcher --config demo\config.yaml --offline tests\fixtures fetch
echo.
echo === M2: backfill week 1, then run week 2 ===
%PYEXE% -m cr_watcher --config demo\config.yaml --offline tests\fixtures backfill
%PYEXE% -m cr_watcher --config demo\config.yaml --offline tests\fixtures\week2 run
echo.
echo === M3: opening the digest ===
start "" "demo\out\reports\latest.html"
