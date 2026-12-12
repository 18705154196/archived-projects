@echo off
setlocal
cd /d "%~dp0.."
echo ============================================================
echo   WATCH: keep an eye on your groups, every 5 minutes
echo ------------------------------------------------------------
echo   Each round it walks your groups, finds merged-forward
echo   cards with [video], opens them, clicks the download ring
echo   and sinks the mp4 into output\  - then closes both the
echo   record window and any player window it popped up.
echo   Already-downloaded videos are recognised (the ring turns
echo   into a play button) and skipped, so rounds stay fast.
echo ------------------------------------------------------------
echo   Prereq: QQ started by  launch QQ (accessible)  and the
echo   QQ main window is OPEN on screen (not minimized to tray).
echo   NOTE: QQ will switch chats by itself while scanning.
echo   Stop: press Ctrl+C in this window.
echo ============================================================
echo.
call "%~dp0..\_python.cmd" hunt_loop.py --interval 300
echo.
echo [done] exit=%ERRORLEVEL%
pause
