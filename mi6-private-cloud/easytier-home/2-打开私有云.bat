@echo off
setlocal
title MI6 私有云 - 打开共享
cd /d "%~dp0"

where python >nul 2>nul
if not errorlevel 1 goto py3
where py >nul 2>nul
if not errorlevel 1 goto py

echo.
echo   没找到 Python，无法自动寻址。
echo   可以直接在资源管理器地址栏输入：
echo.
echo       \\mi6cloud\cloud
echo.
pause
exit /b 1

:py3
python "%~dp0..\tools\open_cloud.py" %*
goto end

:py
py "%~dp0..\tools\open_cloud.py" %*
goto end

:end
if errorlevel 1 pause
exit /b
