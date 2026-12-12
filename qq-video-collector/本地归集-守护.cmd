@echo off
setlocal
cd /d "%~dp0"
set PYTHONPATH=%~dp0src

echo.
echo   ============================================
echo     QQ 视频本地归集 - 守护模式
echo   ============================================
echo.
echo   只读取本机 QQ 缓存目录，不登录、不联网、
echo   不启动任何协议端，账号零风险。
echo.
echo   每 30 秒扫描一次，发现新视频即归档。
echo   按 Ctrl+C 可以随时停止。
echo.

"%~dp0runtime\python\python.exe" -m qqvc watch

echo.
echo   已退出守护模式。
pause
