@echo off
title MI6 私有云 - 加入虚拟网（调试用）
cd /d "%~dp0easytier-windows-x86_64"

net session >nul 2>&1
if errorlevel 1 (
  echo 需要管理员权限，正在申请...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

echo ============================================
echo    MI6 私有云  -  EasyTier 虚拟组网
echo ============================================
echo    本机虚拟 IP : 10.144.144.2
echo    手机虚拟 IP : 10.144.144.1
echo    共享地址    : \\10.144.144.1\cloud
echo ============================================
echo    保持本窗口开启；关闭窗口即断开连接。
echo ============================================
echo.

easytier-core.exe -i 10.144.144.2 --network-name [网络标识已脱敏] --network-secret [密钥已脱敏] -p tcp://183.230.36.171:11010 -p tcp://116.237.234.70:11010 --hostname HOME-PC --rpc-portal 127.0.0.1:15888

echo.
echo [已断开] 按任意键关闭...
pause >nul
