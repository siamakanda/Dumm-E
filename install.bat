@echo off
rem Install (or remove) the hourly Dumm-E CLI assignment worker.
rem   Double-click          -> install
rem   install.bat remove   -> remove
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

if /I "%~1"=="remove" (
  "%PY%" scheduler.py remove
) else (
  "%PY%" scheduler.py install
)
set "CODE=%ERRORLEVEL%"

echo.
pause
endlocal & exit /b %CODE%
