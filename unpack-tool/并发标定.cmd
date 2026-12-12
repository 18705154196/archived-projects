@echo off
cd /d "%~dp0"
title 并发标定
".venv\Scripts\python.exe" -u 并发标定.py
echo.
echo 上面每个并发档的「次/秒」就是这个并发下每秒能试几个密码。
echo 数值从某个并发档开始不再上涨，说明到了上限，再加大只会拖慢单次。
pause
