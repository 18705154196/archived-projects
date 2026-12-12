@echo off
cd /d "%~dp0"
:MENU
cls
echo.
echo    MI6 私有云 - 电脑热点管理
echo    ====================================
echo.
echo    1. 开启热点
echo    2. 关闭热点
echo    3. 查看状态（谁连上了）
echo    0. 退出
echo.
set /p CH=请选择: 
if "%CH%"=="1" goto ON
if "%CH%"=="2" goto OFF
if "%CH%"=="3" goto SHOW
if "%CH%"=="0" goto END
goto MENU

:ON
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\tools\热点管理.ps1" -Start
goto WAIT

:OFF
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\tools\热点管理.ps1" -Stop
goto WAIT

:SHOW
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\tools\热点管理.ps1"
goto WAIT

:WAIT
echo.
pause
goto MENU

:END
