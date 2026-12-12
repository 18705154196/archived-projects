@echo off
setlocal EnableExtensions
title Netdisk Direct-Link Downloader - aria2
set "PKG=%~dp0"
if "%PKG:~-1%"=="\" set "PKG=%PKG:~0,-1%"

rem Locate the python entry anywhere under this package (no non-ASCII in this file).
set "TOOL="
for /r "%PKG%" %%F in (netdisk2aria.py) do if exist "%%~fF" if not defined TOOL set "TOOL=%%~fF"

set "PY="
for /f "delims=" %%P in ('where python 2^>nul') do if not defined PY set "PY=%%P"
if not defined PY if exist "%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe" set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not defined PY (
  echo [!] Python 3 not found. Please install Python 3 first.
  pause
  exit /b 1
)
if not defined TOOL (
  echo [!] netdisk2aria.py not found under %PKG%
  pause
  exit /b 1
)

echo ============================================================
echo   Netdisk direct link  --^>  aria2   (multi-drive toolkit)
echo ------------------------------------------------------------
echo   Before use (one time):
echo    1. Run the debug-browser .bat and LOG IN to the netdisk.
echo       Guest links return HTTP 412. A full quota is fine:
echo       this flow does NOT save files into your own drive.
echo    2. Start aria2 with the launcher .bat
echo    3. After a new share link or re-login, choose 1 to refresh.
echo   New files are saved into the share's ORIGINAL folder tree.
echo   Full Chinese guide: see the bundled HTML manual.
echo ============================================================
echo.
echo   1 = Refresh file list   (new link / re-login)
echo   2 = Check links only    (no download)
echo   3 = Push to aria2       (default)
echo   4 = Show download status
echo   5 = Organize old flat files  (PREVIEW only)
echo   6 = Organize old flat files  (APPLY, move files)
echo.
set "OPT="
set /p "OPT=Select [3]: "
if "%OPT%"=="" set "OPT=3"
if not "%~1"=="" set "QUARK_DL_DIR=%~1"
set "ARGS="
if "%OPT%"=="1" set "ARGS=--scan"
if "%OPT%"=="2" set "ARGS=--check"
if "%OPT%"=="3" set "ARGS=--push"
if "%OPT%"=="4" set "ARGS=--status"
if "%OPT%"=="5" set "ARGS=--organize"
if "%OPT%"=="6" set "ARGS=--organize --apply"
if not defined ARGS (
  echo [!] Invalid selection: %OPT%
  pause
  exit /b 1
)
echo.
if not "%~1"=="" echo   Target directory: %~1
if defined QUARK_DL_DIR echo   Using QUARK_DL_DIR=%QUARK_DL_DIR%
"%PY%" "%TOOL%" %ARGS%
echo.
pause
