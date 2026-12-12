@echo off
title QQ视频归集器 - 换号
cd /d "%~dp0"

if exist "%~dp0runtime\python\python.exe" (
  set "PY=%~dp0runtime\python\python.exe"
) else (
  set "PY=python"
)

REM 选号 -> 体检 -> 正常启动
"%PY%" "%~dp0switch_account.py" %*
if errorlevel 1 (
  echo.
  echo 已取消或体检未通过。
  pause
)
