@echo off
title Remove the Visual QA logon task
cd /d "%~dp0"
echo This removes the optional "Visual QA Detector" logon task, if it exists.
echo Your runs, baselines and database are NOT touched.
echo.
set /p OK=Type YES to remove it, or just press Enter to cancel:
if /i not "%OK%"=="YES" (
  echo Cancelled. Nothing was changed.
  pause
  exit /b 0
)
schtasks /Delete /TN "Visual QA Detector" /F
if errorlevel 1 (
  echo.
  echo The task was not found, or Windows refused. Read the message above.
) else (
  echo.
  echo Done. Visual QA will no longer start at logon.
)
pause
