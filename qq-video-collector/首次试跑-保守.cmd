@echo off
title QQ视频归集器 - 首次试跑(保守档)
cd /d "%~dp0"

if exist "%~dp0runtime\python\python.exe" (
  set "PY=%~dp0runtime\python\python.exe"
) else (
  set "PY=python"
)

REM 先体检再用保守参数启动；有失败项会直接中止
"%PY%" "%~dp0first_run.py" %*
if errorlevel 1 (
  echo.
  echo 已中止。按上面提示处理后再试。
  pause
)
