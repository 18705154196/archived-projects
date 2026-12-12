@echo off
title QQ视频归集器 - 试跑前体检
cd /d "%~dp0"

if exist "%~dp0runtime\python\python.exe" (
  set "PY=%~dp0runtime\python\python.exe"
) else (
  set "PY=python"
)

REM 只查本机状态，不联网、不登录
"%PY%" "%~dp0preflight.py"
echo.
pause
