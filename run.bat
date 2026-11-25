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
"%PY%" dumm_e.py %*
set "CODE=%ERRORLEVEL%"

echo.
if "%CODE%"=="0" echo Done.
pause
endlocal & exit /b %CODE%

:nopython
echo Python 3.11+ was not found on this PC.
echo Install it from https://www.python.org/downloads/ and tick "Add Python to PATH".
echo.
pause
exit /b 1

:nodeps
echo Dependencies are missing.
echo Run this once in this folder:
echo     pip install -r requirements.txt
echo.
pause
exit /b 1
