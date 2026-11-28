@echo off
rem ASCII ONLY - do not add non-ASCII characters.
rem Launch the idle-restart watcher in its own window (independent of any parent).
rem Why a separate window: WorkBuddy / terminal sandboxes kill their whole process
rem tree when the invoking command returns. explorer.exe is a separate shell, so a
rem process it spawns is parented to explorer and survives. This is the same trick
rem Restart_DMR.bat / Start_Render.bat already rely on.
chcp 65001 <nul >nul
cd /d "%~dp0"
title DMR Idle Restart Watch
call "%~dp0_env.bat"
if errorlevel 1 (
  echo [X] No Python 3 found. Run Setup.bat once.
  pause
  exit /b 1
)
"%DMR_PY%" tools\restart_when_idle.py %*
echo.
echo [exit] idle-restart watcher finished.
timeout /t 60
exit /b 0
