@echo off
setlocal
cd /d "%~dp0"
set PY=%~dp0python\python.exe
if not exist "%PY%" set PY=python
echo ============================================
echo  出口审计（只读，不会修改任何文件）
echo ============================================
echo  统计：文件数 / 逻辑体积 / 真实占用
echo        跨根硬链接分布 / 剪切后能释放多少空间
echo.
"%PY%" -u "%~dp0tools\export_stage.py" audit %*
echo.
pause
