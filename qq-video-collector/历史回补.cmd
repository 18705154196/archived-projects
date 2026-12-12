@echo off
title QQ视频归集器 - 历史回补
cd /d "%~dp0"
set DAYS=%1
if "%DAYS%"=="" set DAYS=3

if exist "%~dp0runtime\python\python.exe" (
  "%~dp0runtime\python\python.exe" "%~dp0backfill_req.py" %DAYS%
) else (
  python "%~dp0backfill_req.py" %DAYS%
)
echo.
pause
