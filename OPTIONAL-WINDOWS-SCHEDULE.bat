@echo off
title Optional: start Visual QA at logon
cd /d "%~dp0"
echo This is OPTIONAL. Nothing has been changed yet.
echo.
echo If you type YES, Windows will start START-HERE.bat each time you log on,
echo so scheduled website checks can run. The app window will be visible,
echo and checks only run while that window is open and the laptop is on.
echo You can undo this any time with REMOVE-WINDOWS-SCHEDULE.bat
echo.
set /p OK=Type YES to add the logon task, or just press Enter to cancel:
if /i not "%OK%"=="YES" (
  echo Cancelled. Nothing was changed.
  pause
  exit /b 0
)
schtasks /Create /TN "Visual QA Detector" /TR "\"%~dp0START-HERE.bat\"" /SC ONLOGON /RL LIMITED /F
if errorlevel 1 (
  echo.
  echo Windows did not add the task. Read the message above.
  echo Nothing else was changed. You can still start START-HERE.bat yourself.
) else (
  echo.
  echo Done. Visual QA will start next time you log on.
  echo Undo any time: REMOVE-WINDOWS-SCHEDULE.bat
)
pause
