@echo off
setlocal
cd /d "%~dp0"
call :findpy
if errorlevel 1 goto nopy
"%PY%" 自检.py --prove-offline
echo.
pause
goto end
:nopy
echo.
echo 没找到 Python 3.8 及以上版本。
echo 请安装 Python，或把 python.exe 所在目录加到 PATH 里。
echo （本套件只用标准库，不装任何第三方包）
echo.
pause
:end
endlocal
exit /b 0

:findpy
set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY if exist "D:\py38-x64\python.exe" set "PY=D:\py38-x64\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if not defined PY if exist "D:\media-extract\python\python.exe" set "PY=D:\media-extract\python\python.exe"
if not defined PY exit /b 1
exit /b 0
