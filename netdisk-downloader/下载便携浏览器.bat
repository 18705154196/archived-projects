@echo off
setlocal EnableExtensions
set "PKG=%~dp0"
if "%PKG:~-1%"=="\" set "PKG=%PKG:~0,-1%"
set "OUT=%PKG%\便携浏览器"
title 下载绿色版 Chrome

echo ============================================================
echo   下载绿色版 Chrome  Chrome for Testing 免安装
echo   用途：目标电脑没有 Chrome / Edge 时，一键获得可用浏览器
echo ============================================================
echo.

if exist "%OUT%\Chrome\chrome.exe" (
  echo 已存在绿色 Chrome：
  echo   %OUT%\Chrome\chrome.exe
  echo 如需重新下载，请先删除 便携浏览器\Chrome 目录。
  echo.
  pause
  exit /b 0
)
if not exist "%OUT%" mkdir "%OUT%"

echo [1/4] 获取 Chrome 稳定版版本号...
set "VER="
for /f "usebackq delims=" %%v in (`%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "try{$j=Invoke-RestMethod -TimeoutSec 10 'https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions.json';$j.channels.Stable.version}catch{''}"`) do set "VER=%%v"
if not defined VER set "VER=157.0.8103.50"
echo     目标版本: %VER%

echo [2/4] 从国内镜像下载 win64 包，约 200MB，请耐心等待...
set "ZIP=chrome-win64.zip"
pushd "%OUT%"
if exist "%ZIP%" del /f /q "%ZIP%" >nul 2>&1
"%PKG%\aria2\aria2c.exe" -x16 -s16 -k1M --file-allocation=none --summary-interval=5 --allow-overwrite=true --auto-file-renaming=false --dir="%OUT%" -o "%ZIP%" "https://cdn.npmmirror.com/binaries/chrome-for-testing/%VER%/win64/chrome-win64.zip"
if errorlevel 1 (
  echo     国内镜像失败，改用 Google 官方源重试...
  "%PKG%\aria2\aria2c.exe" -x16 -s16 -k1M --file-allocation=none --summary-interval=5 --allow-overwrite=true --auto-file-renaming=false --dir="%OUT%" -o "%ZIP%" "https://storage.googleapis.com/chrome-for-testing-public/%VER%/win64/chrome-win64.zip"
)
if not exist "%OUT%\%ZIP%" goto :fail
popd

echo [3/4] 解压中...
if exist "%OUT%\chrome-win64" rmdir /s /q "%OUT%\chrome-win64" >nul 2>&1
pushd "%OUT%"
%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Force -LiteralPath 'chrome-win64.zip' -DestinationPath '.'" >nul 2>&1
popd
if not exist "%OUT%\chrome-win64\chrome.exe" (
  echo     PowerShell 解压失败，改用系统 tar 解压...
  %SystemRoot%\System32\tar.exe -xf "%OUT%\%ZIP%" -C "%OUT%" >nul 2>&1
)
if not exist "%OUT%\chrome-win64\chrome.exe" goto :badzip

if exist "%OUT%\Chrome" rmdir /s /q "%OUT%\Chrome" >nul 2>&1
move /y "%OUT%\chrome-win64" "%OUT%\Chrome" >nul 2>&1
del /f /q "%OUT%\%ZIP%" >nul 2>&1

echo [4/4] 完成。
echo   绿色 Chrome: %OUT%\Chrome\chrome.exe
echo   以后双击「启动器.bat」会自动优先使用它。
echo.
pause
exit /b 0

:fail
popd
echo.
echo [X] 下载失败。请检查网络后重试；如公司网络有限制，可换手机热点再试。
echo.
pause
exit /b 1

:badzip
echo.
echo [X] 解压失败，压缩包可能不完整。请删除 便携浏览器\chrome-win64.zip 后重试。
echo.
pause
exit /b 1
