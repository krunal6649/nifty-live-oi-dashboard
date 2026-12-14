@echo off
title Live OI - Share Link
cd /d "%~dp0"
where cloudflared >nul 2>nul
if errorlevel 1 (
  echo Installing Cloudflare tunnel tool with winget, please wait...
  winget install -e --id Cloudflare.cloudflared --accept-source-agreements --accept-package-agreements
  echo.
  echo Done. CLOSE this window, then double-click START-Share-Link.bat again.
  pause
  exit /b
)
echo Starting the dashboard in a new window...
start "Live OI app" cmd /k "%~dp0START-Live-OI.bat"
echo Waiting 10 seconds for it to start...
timeout /t 10 /nobreak >nul
echo.
echo ============================================================
echo  Look below for a line like:  https://something.trycloudflare.com
echo  That is your public link. Copy it and send it to anyone.
echo  Keep BOTH black windows open. Close them to stop sharing.
echo ============================================================
echo.
cloudflared tunnel --url http://127.0.0.1:5000
pause
