@echo off
title 停止 aria2 下载引擎
setlocal
set "PKG=%~dp0"
if "%PKG:~-1%"=="\" set "PKG=%PKG:~0,-1%"

rem 先停自适应守护，否则它会在引擎消失后继续空转
set "GPID="
if exist "%PKG%\自适应.pid" set /p GPID=<"%PKG%\自适应.pid"
if defined GPID %SystemRoot%\System32\taskkill.exe /f /pid %GPID% >nul 2>&1
if defined GPID del /f /q "%PKG%\自适应.pid" >nul 2>&1

%SystemRoot%\System32\taskkill.exe /f /im aria2c.exe >nul 2>&1
if errorlevel 1 (
  echo aria2 引擎本来就未在运行。
) else (
  echo aria2 下载引擎已停止。
)
%SystemRoot%\System32\PING.EXE -n 3 127.0.0.1 >nul 2>&1
