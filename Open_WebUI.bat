@echo off
rem ASCII ONLY - do not add non-ASCII characters.
rem Open DanmakuRepo WebUI using dynamic port and Tailscale discovery.
chcp 65001 <nul >nul
cd /d "%~dp0"
call "%~dp0_env.bat"
if errorlevel 1 (
  echo [X] No Python 3 found on this machine.
  echo     Run Setup.bat once ^(double-click it^) - it installs everything.
  pause
  exit /b 1
)
"%DMR_PY%" tools\open_webui.py %*
if errorlevel 1 pause
