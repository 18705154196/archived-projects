@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"
set "PY=%~dp0python\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0webui.py" --open
if errorlevel 1 pause
endlocal
