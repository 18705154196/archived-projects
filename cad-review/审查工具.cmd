@echo off
chcp 936 >nul
title 管线综合图纸审查工具
cd /d "%~dp0"

set "PY="
for %%I in (python.exe) do if not defined PY set "PY=%%~$PATH:I"
if not defined PY if exist "C:/Users/Administrator/.workbuddy/binaries/python/versions/3.13.12\python.exe" set "PY=C:/Users/Administrator/.workbuddy/binaries/python/versions/3.13.12\python.exe"
if not defined PY (
    echo.
    echo   未找到 Python，无法启动审查工具。
    echo   请安装 Python 3.9 以上版本，安装时勾选 "Add Python to PATH"。
    echo.
    pause
    exit /b 1
)

"%PY%" -c "import ezdxf, docx, win32com.client" 2>nul
if errorlevel 1 (
    echo.
    echo   首次运行，正在安装依赖组件，请稍候（约 1-3 分钟）…
    echo.
    "%PY%" -m pip install --no-cache-dir -i https://pypi.org/simple ezdxf python-docx pywin32
    echo.
)

"%PY%" "%~dp0src\webui.py"
if errorlevel 1 pause
