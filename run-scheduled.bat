@echo off
rem Scheduled worker: assigns every due rate deck, then exits. Safe to run any time.
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

if not exist "logs" mkdir "logs"
"%PY%" dumm_e.py --run-scheduled >> "logs\scheduler.log" 2>&1
endlocal & exit /b %ERRORLEVEL%
