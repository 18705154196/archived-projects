@echo off
rem 优雅停止进度服务（只向本机端口发一次停止请求）
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=D:\unpack-tool\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0进度服务.py" --stop
