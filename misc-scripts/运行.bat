@echo off
cd /d "%~dp0"
echo ============================================
echo   Link / Password Organizer - One-Click Tool
echo   Supported files: .txt .docx .xls .xlsx .md
echo   Usage:
echo     1) Double-click this file = scan 'inbox' for new files and merge
echo     2) With file args: run.bat "D:\a.docx" "D:\b.txt" "D:\c.xls"
echo     3) Full rebuild:  run.bat --reset
echo     4) Tags only:     run.bat --tags "D:\src1.txt" "D:\src2.docx"
echo        (re-scan sources to add no-censor / uncut category tags;
echo         does NOT change links or passwords)
echo   See README.md (UTF-8) for the full Chinese guide.
echo ============================================
"C:\Users\Administrator\.workbuddy\binaries\python\envs\default\Scripts\python.exe" organize.py %*
echo.
echo Done. Press any key to close...
pause >nul
