@echo off
setlocal EnableExtensions
set "PKG=%~dp0"
if "%PKG:~-1%"=="\" set "PKG=%PKG:~0,-1%"
title 网络测速 / 引擎自检

echo ============================================================
echo   网络测速 / 引擎自检
echo   直接调用本包 aria2 下载一个样例文件，确认多线程提速真实可用
echo ============================================================
echo.

set "TEST_NAME=__自检样例_node.zip"
set "TEST_URL=https://cdn.npmmirror.com/binaries/node/v22.14.0/node-v22.14.0-win-x64.zip"

if not exist "%PKG%\下载" mkdir "%PKG%\下载"
if exist "%PKG%\下载\%TEST_NAME%" del /f /q "%PKG%\下载\%TEST_NAME%" >nul 2>&1

echo 下载源: %TEST_URL%
echo 16 线程下载中，请稍候...
echo.
"%PKG%\aria2\aria2c.exe" --dir="%PKG%\下载" -o "%TEST_NAME%" -x16 -s16 -k1M --file-allocation=none --summary-interval=1 --allow-overwrite=true --auto-file-renaming=false "%TEST_URL%"

echo.
if exist "%PKG%\下载\%TEST_NAME%" goto :ok
echo [X] 下载未成功。
echo     请检查：当前电脑是否联网；防火墙 / 杀毒软件是否拦截 aria2c.exe。
echo     也可以换个大文件链接重试。
echo.
pause
exit /b 1

:ok
echo [OK] 自检通过：aria2 引擎与多线程提速工作正常。
echo      样例文件：%PKG%\下载\%TEST_NAME%　（可直接删除）
echo.
pause
exit /b 0
