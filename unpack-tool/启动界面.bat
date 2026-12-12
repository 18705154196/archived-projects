@echo off
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if exist "%PY%" goto launch
set "PY=%~dp0python\python.exe"
if exist "%PY%" goto launch
set "PY=C://Users//Administrator//.workbuddy//binaries//python//versions//3.13.12//python.exe"
if exist "%PY%" goto launch
set "PY=python"
goto launch
:launch
"%PY%" webui.py
if errorlevel 1 pause
