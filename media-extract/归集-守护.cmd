@echo off
setlocal
cd /d "%~dp0"
set PY=%~dp0python\python.exe
if not exist "%PY%" set PY=python
echo 守护模式：每 60 秒扫一轮，Ctrl+C 退出
"%PY%" -u "%~dp0tools\collect_local.py" --go --watch 60
pause
