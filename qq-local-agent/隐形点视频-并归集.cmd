@echo off
setlocal
cd /d "%~dp0.."
echo ============================================================
echo   GHOST mode: click inner-forwarded video download buttons
echo   while the QQ window is INVISIBLE on your desktop
echo ------------------------------------------------------------
echo   How it works:
echo     - the forward window is set to 0.8%% opacity (you can not
echo       see it) and moved to the top-left corner
echo     - clicks are posted straight into QQ's render window, so
echo       the mouse pointer does NOT jump around
echo     - if a post gets no reaction in 10s, one real click is
echo       made as a fallback (cursor blinks briefly)
echo     - window opacity/size/position are restored at the end
echo   Prereq: QQ started by  launch QQ (accessible)  and the
echo   nested-forward window is OPEN (not minimized to tray).
echo   It does NOT send messages and does NOT touch other apps.
echo ============================================================
echo.
call "%~dp0..\_python.cmd" video_click.py --commit --i-allow-ui-clicks --ghost --ghost-alpha 2 --work-size 1180x940 --max-per-round 8 --auto-scroll --probe-wait 10 --wait 120 --sink
echo.
echo [done] exit=%ERRORLEVEL%
pause
