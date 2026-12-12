@echo off
cd /d "%~dp0"
set PYTHONPATH=%~dp0src

REM 优先用便携版自带 Python，其次本机 Python，最后 WorkBuddy 运行时
if exist "%~dp0runtime\python\python.exe" (
  "%~dp0runtime\python\python.exe" -m qqvc %*
) else (
  where python >nul 2>nul
  if not errorlevel 1 (
    python -m qqvc %*
  ) else (
    echo [错误] 未找到 Python，请先运行 install.bat
    pause
    exit /b 1
  )
)
