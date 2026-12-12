@echo off
rem 命令行版进度速查：绕开系统 .py 关联（本机 .py 指向 ArcGIS Python 2.7）
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=D:\unpack-tool\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0查看进度.py"
if errorlevel 1 pause
