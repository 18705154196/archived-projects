@echo off
cd /d "%~dp0"
echo ============================================================
echo   Expand forwarded chats -^> threads .txt   (new QQ / QQNT)
echo ============================================================
echo.
echo   Requires: QQ visible, started with the accessibility flag.
echo   It switches sessions, opens history cards (up to 3 levels),
echo   reads message text, closes every window after writing.
echo.
echo   Step 2 runs by itself when thread_expand finishes:
echo   the txt files are merged into the link library.
echo.
pause >nul
call "%~dp0_python.cmd" thread_expand.py --all --commit --i-allow-ui-clicks --max-chats 12 --max-cards 3
if errorlevel 1 goto :PIPE_SKIP
set "MPY=D:\media-extract\python\python.exe"
if not exist "%MPY%" goto :PIPE_SKIP
if not exist "D:\media-extract\tools\qq_links_pipeline.py" goto :PIPE_SKIP
echo.
echo   [2/2] merging threads\*.txt into the link library ...
"%MPY%" -u "D:\media-extract\tools\qq_links_pipeline.py" --txt-dir "%~dp0threads"
if errorlevel 1 echo   [warn] link pipeline failed, the txt files are kept
:PIPE_SKIP
pause
