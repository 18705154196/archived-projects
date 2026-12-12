@echo off
cd /d "%~dp0.."
call "%~dp0..\_python.cmd" verify_ui.py
pause
