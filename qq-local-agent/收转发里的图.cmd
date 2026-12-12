@echo off
setlocal
cd /d "%~dp0.."
echo ============================================================
echo   Collect pictures inside MERGED-FORWARD cards
echo ------------------------------------------------------------
echo   Why you need this:
echo     Forwarding a group of pictures does NOT download them.
echo     QQ only fetches the files after you OPEN that forward
echo     card once. This tool opens each card for you, waits for
echo     the pictures to land in QQ's cache, then files them
echo     into  output\  automatically.
echo.
echo   What it does:
echo     - opens every forward card in the CURRENT chat
echo       (UIA trigger: no foreground stealing, no typing)
echo     - the popped "chat history" window is made invisible
echo       (0.8%% opacity) so your desktop stays clean
echo     - closes every window it opened when done
echo     - cards already handled are remembered and skipped
echo   Prereq: QQ started by  launch QQ (accessible)  and the
echo   chat you want to collect is OPEN in the main window.
echo   Cards scrolled out of view are SKIPPED (not auto-scrolled).
echo ============================================================
echo.
call "%~dp0..\_python.cmd" forward_images.py --commit --i-allow-ui-clicks --max-cards 6 --wait 10 --sink
echo.
echo [done] exit=%ERRORLEVEL%
pause
