@echo off
rem Install (or remove) the hourly Dumm-E assignment worker.
rem   Double-click               -> install the hourly scheduled task
rem   install.bat remove        -> remove it
setlocal
cd /d "%~dp0"
set "TASK=Dumm-E Assignments"
set "WORKER=%~dp0run.bat"

if /I "%~1"=="remove" goto :remove

schtasks /Create /F /TN "%TASK%" /SC HOURLY /MO 1 /ST 00:00 ^
  /TR "\"%WORKER%\" --run-scheduled"
if errorlevel 1 goto :failed

echo.
echo   Installed "%TASK%" - it runs hourly and assigns every deck that is due.
echo   Run it once now with:  "%WORKER%" --run-scheduled
echo.
pause
endlocal & exit /b 0

:remove
schtasks /Delete /F /TN "%TASK%"
if errorlevel 1 goto :failed
echo.
echo   Removed "%TASK%".
echo.
pause
endlocal & exit /b 0

:failed
echo.
echo   Failed to update the scheduled task "%TASK%".
echo.
pause
endlocal & exit /b 1
