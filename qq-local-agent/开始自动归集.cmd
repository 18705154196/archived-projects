@echo off
cd /d "%~dp0.."
call "%~dp0..\_python.cmd" serve.py
pause
