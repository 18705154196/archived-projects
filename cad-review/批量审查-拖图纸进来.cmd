@echo off
chcp 936 >nul
title 管线综合图纸审查 - 批量出报告
cd /d "%~dp0"

if "%~1"=="" (
    echo.
    echo   用法：把 DWG / DXF 图纸（或整个文件夹）直接拖到这个图标上，
    echo         松开鼠标即可批量生成 Word 审查意见书。
    echo.
    echo   也可以双击后在这里粘贴路径再回车。
    echo.
    set /p TARGET=  图纸路径：
) else (
    set "TARGET=%~1"
)

if not defined TARGET goto :eof
set "TARGET=%TARGET:"=%"

set "PY="
for %%I in (python.exe) do if not defined PY set "PY=%%~$PATH:I"
if not defined PY if exist "C:/Users/Administrator/.workbuddy/binaries/python/versions/3.13.12\python.exe" set "PY=C:/Users/Administrator/.workbuddy/binaries/python/versions/3.13.12\python.exe"
if not defined PY (
    echo   未找到 Python，无法运行。
    pause
    exit /b 1
)

"%PY%" "%~dp0src\main.py" "%TARGET%" --out "%~dp0out\reports"

echo.
echo   报告已输出到：%~dp0out\reports
echo.
pause
