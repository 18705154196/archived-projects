@echo off
setlocal
cd /d "%~dp0.."
echo ============================================================
echo   Auto click the download button on inner forwarded videos
echo   then collect the mp4 into output\
echo ------------------------------------------------------------
echo   Prereq: QQ started by  launch QQ (accessible)  and the
echo   nested-forward window is OPEN and visible.
echo   This will: bring that QQ window to front, click the
echo   circular down-arrow download button, wait for the mp4,
echo   scroll down and repeat, then collect into output\.
echo   It does NOT send messages and does NOT touch other apps.
echo ============================================================
echo.
call "%~dp0..\_python.cmd" video_click.py --commit --i-allow-ui-clicks --max-per-round 8 --auto-scroll --wait 150 --sink
echo.
echo [done] exit=%ERRORLEVEL%
pause
