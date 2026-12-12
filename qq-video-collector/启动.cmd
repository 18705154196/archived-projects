@echo off
title QQ 视频归集器
cd /d "%~dp0"

REM 优先用便携版自带的 Python，其次本机 python
if exist "%~dp0runtime\python\python.exe" (
  set "PY=%~dp0runtime\python\python.exe"
) else (
  set "PY=python"
)

REM launcher 会一直驻留（面板开着），关掉本窗口即关闭面板；
REM 机器人与 QQ 内核已 detach，会在后台继续常驻抓取。
"%PY%" "%~dp0launcher.py"
if errorlevel 1 (
  echo.
  echo 启动出现问题，请把上面的提示发给开发者。
  pause
)
