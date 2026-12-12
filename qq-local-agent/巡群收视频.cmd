@echo off
setlocal
cd /d "%~dp0.."
echo ============================================================
echo   HUNT: walk your groups by itself, find forwarded chats
echo   that contain videos, open them and cache the mp4 files
echo ------------------------------------------------------------
echo   What it does (no mouse jump, no message sent):
echo     1. switch to each group with UIA (no foreground stealing)
echo     2. find merged-forward cards whose preview has [video]
echo     3. open the card, click the download ring, wait for the
echo        mp4 to land in QQ cache, then close that window
echo     4. close any video player window that pops up (so the
echo        desktop stays clean), then sink files into output\
echo   Prereq: QQ started by  launch QQ (accessible)  and the
echo   QQ main window is OPEN on screen (not minimized to tray).
echo ============================================================
echo.
call "%~dp0..\_python.cmd" group_hunt.py --commit --i-allow-ui-clicks --max-groups 8 --max-cards-per-group 3 --max-videos 6 --max-scroll 3 --ghost --sink
echo.
echo [done] exit=%ERRORLEVEL%
pause
