@echo off
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

"%PY%" --version >nul 2>&1
if errorlevel 1 goto :nopython

"%PY%" -c "import pandas, requests, dotenv" >nul 2>&1
if errorlevel 1 goto :nodeps

cls
title Dumm-E - rate deck converter
"%PY%" dumm_e.py %*
set "CODE=%ERRORLEVEL%"

echo.
pause
endlocal & exit /b %CODE%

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
