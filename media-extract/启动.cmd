@echo off
cd /d "%~dp0"
title 媒体提取器
set PYTHONPATH=
set PYTHONHOME=
set PYTHONIOENCODING=
if exist "%~dp0python\python.exe" goto run
echo.
echo 找不到 python\python.exe，这个整合包不完整，请重新解压一次。
echo.
pause
exit /b 1
:run
"%~dp0python\python.exe" "%~dp0webui.py"
if errorlevel 1 pause
