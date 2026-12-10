@echo off
rem Dumm-E CLI launcher.
rem   Double-click (no arguments)  -> interactive control panel
rem   run.bat --run-scheduled      -> headless hourly worker (Task Scheduler)
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

if /I "%~1"=="--run-scheduled" goto :worker

"%PY%" --version >nul 2>&1
if errorlevel 1 goto :nopython

"%PY%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 goto :nopython

"%PY%" -c "import pandas, openpyxl, requests, dotenv" >nul 2>&1
if errorlevel 1 goto :nodeps

cls
title Dumm-E CLI - rate deck converter
"%PY%" dumm_e.py %*
set "CODE=%ERRORLEVEL%"

rem A clean TUI exit leaves the tray daemon running; do not hold the console open.
if "%CODE%"=="0" (
  endlocal
  exit /b 0
)
echo.
pause
endlocal & exit /b %CODE%

:worker
if not exist "logs" mkdir "logs"
rem Rotate the log once it passes ~1 MB, keeping one previous file.
if exist "logs\scheduler.log" for %%F in ("logs\scheduler.log") do if %%~zF GTR 1048576 move /Y "logs\scheduler.log" "logs\scheduler.log.1" >nul
"%PY%" dumm_e.py --run-scheduled >> "logs\scheduler.log" 2>&1
endlocal & exit /b %ERRORLEVEL%

:nopython
echo.
echo   Python 3.11 or newer was not found on this PC.
echo   Install it from https://www.python.org/downloads/
echo   and tick "Add python.exe to PATH" during setup.
echo.
pause
exit /b 1

:nodeps
echo.
echo   Some dependencies are missing.
echo   Run this once in this folder:
echo.
echo       pip install -r requirements.txt
echo.
pause
exit /b 1
