@echo off
setlocal
cd /d "%~dp0"
set PY=%~dp0python\python.exe
if not exist "%PY%" set PY=python

set TXT=D:\qq-local-agent\threads
echo ============================================================
echo   New QQ -^> links / password library  (from UIA text)
echo ============================================================
echo.
echo   Source : %TXT%
echo   Step 1 : qq-local-agent\thread_expand.py
echo            (QQ must be visible; existing txt is reused)
echo   Step 2 : qq_links pipeline --txt-dir
echo.
echo   Output : F:\媒体提取\链接整理
echo.
echo   Need newest messages? run thread_expand.py first, then this.
pause >nul

"%PY%" -u "%~dp0tools\qq_links_pipeline.py" --txt-dir "%TXT%"

echo.
choice /c YN /n /m "Open output dir? Y/N > "
if errorlevel 2 goto :eof
start "" "F:\媒体提取\链接整理"
