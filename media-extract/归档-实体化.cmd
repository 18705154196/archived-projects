@echo off
setlocal
cd /d "%~dp0"
set PY=%~dp0python\python.exe
if not exist "%PY%" set PY=python
echo ============================================
echo  实体化硬链接（把硬链接拆成独立文件）
echo ============================================
echo.
echo  警告：
echo    本操作会把「媒体提取」里与 F:\视频整理、F:\迅雷下载 等目录
echo    共享的硬链接拆成独立文件，本机将额外占用约 50 GB 空间。
echo    仅在准备把整个目录剪切到移动硬盘之前执行。
echo    另一端的文件不受影响，但本机可用空间会明显减少。
echo.
echo  建议先双击「归档-出口审计.cmd」看清报告，再回来执行本操作。
echo.
set /p ANSWER=  确认请输入 GO 后回车（其它任意输入取消）:
if /i not "%ANSWER%"=="GO" goto cancelled
echo.
echo  正在实体化，请耐心等待 ...
echo.
"%PY%" -u "%~dp0tools\export_stage.py" unlink --go %*
echo.
goto finished
:cancelled
echo.
echo  已取消，未做任何修改。
echo.
:finished
pause
