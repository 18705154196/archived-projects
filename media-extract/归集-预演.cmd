@echo off
setlocal
cd /d "%~dp0"
set PY=%~dp0python\python.exe
if not exist "%PY%" set PY=python
echo ============================================
echo  多账号本地缓存归集（预演，不会复制）
echo ============================================
echo.
"%PY%" -u "%~dp0tools\collect_local.py" %*
echo.
pause
