@echo off
title 安装 QQ 视频归集器
cd /d "%~dp0"

echo.
echo ================================================
echo    QQ 群视频自动归集器 - 首次安装
echo ================================================
echo.

if exist "%~dp0runtime\python\python.exe" (
  "%~dp0runtime\python\python.exe" "%~dp0install_helper.py"
) else (
  python "%~dp0install_helper.py"
)
if errorlevel 1 (
  echo.
  echo 安装过程中出现问题，请查看上方提示。
  pause
  exit /b 1
)

echo.
echo ================================================
echo    安装完成！
echo ================================================
echo.
echo   下一步：双击 "启动.cmd"
echo.
echo   * 首次启动会先让你【选择要抓取的 QQ 账号】，
echo     然后弹出 QQ 窗口，请手动登录/授权（扫码）。
echo     程序只从这个账号抓取，不会碰其它账号。
echo.
pause
