@echo off
cd /d "%~dp0"
title Visual Website Bug Detector
where py >nul 2>nul
if %errorlevel%==0 (set "PYTHON=py") else (set "PYTHON=python")
%PYTHON% -c "import PIL" >nul 2>nul
if errorlevel 1 (
  echo Installing Pillow, the one picture library...
  %PYTHON% -m pip install -r requirements.txt
)
echo Starting your real bug detector...
%PYTHON% app.py
pause
