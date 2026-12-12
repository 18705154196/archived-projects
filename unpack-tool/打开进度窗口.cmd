@echo off
rem 双击启动本地只读进度服务，并自动打开浏览器窗口
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=D:\unpack-tool\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
start "" /min "%PY%" "%~dp0进度服务.py"
