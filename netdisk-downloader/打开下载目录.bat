@echo off
setlocal
set "PKG=%~dp0"
if "%PKG:~-1%"=="\" set "PKG=%PKG:~0,-1%"
if not exist "%PKG%\обть" mkdir "%PKG%\обть"
start "" explorer.exe "%PKG%\обть"
