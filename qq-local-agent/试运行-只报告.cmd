@echo off
cd /d "%~dp0.."
call "%~dp0..\_python.cmd" run.py --dry-run
pause
