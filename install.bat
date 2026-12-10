@echo off
rem Install (or remove) the hourly Dumm-E CLI assignment worker.
rem   Double-click          -> install
rem   install.bat remove   -> remove
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

"%PY%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 (
  echo.
  echo   Python 3.11 or newer was not found.
  echo   Install it from https://www.python.org/downloads/
  echo.
  pause
  exit /b 1
)

"%PY%" -c "import dotenv" >nul 2>&1
if errorlevel 1 (
  echo.
  echo   Dependencies are missing.
  echo   Run this once in this folder:
  echo.
  echo       pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)

if /I "%~1"=="remove" (
  "%PY%" scheduler.py remove
) else (
  "%PY%" scheduler.py install
)
set "CODE=%ERRORLEVEL%"

echo.
pause
endlocal & exit /b %CODE%
