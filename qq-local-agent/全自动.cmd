@echo off
setlocal
cd /d "%~dp0.."
title QQ Media Auto - keep this window open
echo ==================================================================
echo   QQ Media Auto  (one click, then hands off)
echo ------------------------------------------------------------------
echo   * collects pictures / videos / voice into  output\
echo   * every 15 min it also looks inside groups and chats for
echo     forwarded albums, opens them once so QQ downloads the files
echo   * while it works it hides the QQ window from your desktop
echo   * it will NOT touch QQ while you are typing or QQ is in front
echo.
echo   Keep this window open. Ctrl+C or close it to stop.
echo   Stopping restores the QQ window and closes stray players.
echo ==================================================================
echo.
call "%~dp0..\_python.cmd" auto.py %*
echo.
echo [stopped] press any key to close
pause >nul
