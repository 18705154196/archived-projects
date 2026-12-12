@echo off
cd /d %~dp0
echo [1/3] Stage A: face + style + adult  (resumable)
.venv\Scripts\python.exe tools\pipeline.py a --workers 3 --threads 3
echo [2/3] Stage B: CLIP content  (resumable)
.venv\Scripts\python.exe tools\pipeline.py b --where "stage=1 AND face_n=0 AND adult=0" --workers 2 --threads 3
echo [3/3] Decide
.venv\Scripts\python.exe tools\decide.py
echo.
echo All done. Check report\分类结果.csv
pause
