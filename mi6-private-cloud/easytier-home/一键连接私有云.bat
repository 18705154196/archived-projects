@echo off
setlocal
title MI6 私有云
cd /d "%~dp0easytier-windows-x86_64"

net session >nul 2>&1
if errorlevel 1 (
  echo 需要管理员权限，正在申请...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

echo ============================================
echo    MI6 私有云  -  一键连接
echo ============================================
echo   手机虚拟 IP : 10.144.144.1
echo   共享地址    : \\10.144.144.1\cloud
echo ============================================
echo.

tasklist /FI "IMAGENAME eq easytier-core.exe" 2>nul | findstr /I /C:"easytier-core.exe" >nul
if not errorlevel 1 (
  echo [1/2] EasyTier 已在运行，直接检测隧道...
  goto wait
)

echo [1/2] 正在建立加密隧道（任务栏会出现一个最小化的 EasyTier 窗口，别关它）...
start "EasyTier-MI6 关掉这个窗口就断开" /min easytier-core.exe -i 10.144.144.2 --network-name [网络标识已脱敏] --network-secret [密钥已脱敏] -p tcp://183.230.36.171:11010 -p tcp://116.237.234.70:11010 --hostname HOME-PC --rpc-portal 127.0.0.1:15888
ping -n 4 127.0.0.1 >nul

:wait
set /a n=0
:loop
set /a n+=1
dir \\10.144.144.1\cloud >nul 2>&1
if not errorlevel 1 goto ok
if %n% GEQ 25 goto fail
ping -n 2 127.0.0.1 >nul
goto loop

:ok
echo [2/2] 已连通，正在打开私有云...
start "" explorer.exe "\\10.144.144.1\cloud"
ping -n 3 127.0.0.1 >nul
exit /b 0

:fail
echo [!] 30 秒内没能连上手机，按下面三条排查：
echo     1) 手机是否开机联网；重启后约 1 分钟 EasyTier 模块才自动起来
echo     2) 任务栏那个最小化窗口里有没有红色报错
echo     3) 公共中继偶尔不可用，过几分钟再试
echo.
pause
exit /b 1
