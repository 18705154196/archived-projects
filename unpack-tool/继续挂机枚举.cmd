@echo off
cd /d "%~dp0"
if exist "logs\enum.pid" del /q "logs\enum.pid" >nul 2>&1
start "T1挂机枚举" /min ".venv\Scripts\python.exe" -u batch_enum_20261112.py
echo.
echo T1 挂机枚举已在最小化窗口启动（断点续跑，已在解出的包自动跳过）。
echo 进度看：打开进度窗口.cmd
echo 想停：关闭那个最小化的「T1挂机枚举」窗口。
pause
