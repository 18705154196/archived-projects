@echo off
setlocal
title MI6 私有云 - 启动热点
cd /d "%~dp0"

echo.
echo  ============================================================
echo    MI6 私有云 - 检查并启动热点
echo  ============================================================
echo.
echo   [1/2] 检查热点状态，没开就启动...
echo.

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0hotspot_autostart.ps1"

echo.
echo   [2/2] 当前热点与已连接设备：
echo.

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0热点管理.ps1"

echo.
pause
exit /b
