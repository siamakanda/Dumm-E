@echo off
rem Scheduled worker: assigns every due rate deck, then exits. Safe to run any time.
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

if not exist "logs" mkdir "logs"
rem Rotate the log once it passes ~1 MB, keeping one previous file.
if exist "logs\scheduler.log" for %%F in ("logs\scheduler.log") do if %%~zF GTR 1048576 move /Y "logs\scheduler.log" "logs\scheduler.log.1" >nul
"%PY%" dumm_e.py --run-scheduled >> "logs\scheduler.log" 2>&1
endlocal & exit /b %ERRORLEVEL%
