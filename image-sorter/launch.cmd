@echo off
cd /d %~dp0
set PYTHONIOENCODING=utf-8
rem 2 workers x 3 threads = exactly the 6 physical cores (2x4 measured slower)
rem watchdog: rebuilds the pool and resumes from DB if no progress for 10 min
".venv\Scripts\python.exe" -u tools\sort_all.py --workers 2 --threads 3 --log run.log
pause
