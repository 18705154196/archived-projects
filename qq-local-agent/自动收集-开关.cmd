@echo off
setlocal
cd /d "%~dp0"
title QQ Media Auto - SWITCH (double-click to start / stop)
call "%~dp0_python.cmd" switch.py %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" goto HOLD
echo  this window closes itself in 6 seconds
echo  (the collector keeps running in the background)
"%SystemRoot%\System32\timeout.exe" /t 6 >nul
exit /b 0
:HOLD
echo  press any key to close this window
pause >nul
exit /b %RC%
