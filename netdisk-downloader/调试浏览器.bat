@echo off
chcp 936 >nul 2>&1
setlocal EnableExtensions
title 调试浏览器（带暴力猴 + 远程调试 9333）
set "PKG=%~dp0"
if "%PKG:~-1%"=="\" set "PKG=%PKG:~0,-1%"
set "EXT=%PKG%\浏览器扩展\Violentmonkey"

if not exist "%EXT%\manifest.json" (
  echo [!] 找不到扩展目录：%EXT%
  pause
  exit /b 1
)

set "BROWSER="
if exist "%PKG%\浏览器.txt" for /f "usebackq delims=" %%B in ("%PKG%\浏览器.txt") do if exist "%%~B" set "BROWSER=%%~B"
if not defined BROWSER if exist "%LOCALAPPDATA%\Google\Chrome\Bin\chromex.exe" set "BROWSER=%LOCALAPPDATA%\Google\Chrome\Bin\chromex.exe"
if not defined BROWSER if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "BROWSER=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined BROWSER if exist "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" set "BROWSER=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not defined BROWSER (
  echo [!] 没找到浏览器，请先在 浏览器.txt 里写一行 exe 全路径
  pause
  exit /b 1
)

echo 浏览器: %BROWSER%
echo 扩展名: %EXT%
echo.
echo 提示：如果浏览器已经开着，请先全部关掉，否则参数不会生效。

start "" "%BROWSER%" --remote-debugging-port=9333 --remote-allow-origins=* ^
  --load-extension="%EXT%" ^
  --user-data-dir="%LOCALAPPDATA%\Google\Chrome\User Data" ^
  --no-first-run --no-default-browser-check ^
  "https://pan.baidu.com/s/1VktlwCd1USDgI-St_-BtAA?pwd=thwj"
exit /b 0
