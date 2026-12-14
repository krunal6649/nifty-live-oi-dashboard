@echo off
title Live OI Dashboard
cd /d "%~dp0"
set PY=
python --version >nul 2>nul && set PY=python
if "%PY%"=="" (py -3 --version >nul 2>nul && set PY=py -3)
if "%PY%"=="" (
  echo Real Python not found. Installing Python 3.12 with winget, please wait...
  winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
  echo.
  echo Done. CLOSE this window, then double-click START-Live-OI.bat again.
  pause
  exit /b
)
%PY% -m pip install -q -r requirements.txt
start "" http://127.0.0.1:5000
%PY% app.py
pause
