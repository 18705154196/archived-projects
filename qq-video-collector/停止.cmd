@echo off
title 停止 QQ 视频归集器
cd /d "%~dp0"

REM 只关本运行包拉起的进程（launcher / 机器人 / QQ 内核 / QQ 子进程）
if exist "%~dp0runtime\python\python.exe" (
  set "PY=%~dp0runtime\python\python.exe"
) else (
  set "PY=python"
)

"%PY%" "%~dp0stop_all.py"
echo.
pause
