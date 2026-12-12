@echo off
title QQ视频归集器 - 本地补收
cd /d "%~dp0"

REM 只把「本机已有缓存文件」的视频补进归档；零网络请求，随时可跑
if exist "%~dp0runtime\python\python.exe" (
  "%~dp0runtime\python\python.exe" "%~dp0本地补收.py" %*
) else (
  python "%~dp0本地补收.py" %*
)
echo.
pause
