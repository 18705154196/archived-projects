@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if exist "%~dp0重要信息提取器.exe" (
    "%~dp0重要信息提取器.exe" %*
) else (
    echo 未找到 重要信息提取器.exe，改用便携 Python 启动...
    if exist "%~dp0python\python.exe" (
        "%~dp0python\python.exe" "%~dp0webui.py" --open
    ) else (
        echo 既没有 exe 也没有 python 目录，包可能不完整。
        pause
    )
)
if errorlevel 1 pause
endlocal