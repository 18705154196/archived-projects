@echo off
setlocal
rem Single entry point: resolve a REAL Python interpreter (never the Store stub).
set "PYEXE="
if exist "%~dp0runtime\python\python.exe" set "PYEXE=%~dp0runtime\python\python.exe"
if not defined PYEXE if exist "C:\Program Files\WorkBuddy\resources\vendor\python\python.exe" set "PYEXE=C:\Program Files\WorkBuddy\resources\vendor\python\python.exe"
if not defined PYEXE if exist "%LOCALAPPDATA%\.workbuddy\binaries\python\versions\3.13.12\python.exe" set "PYEXE=%LOCALAPPDATA%\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not defined PYEXE if exist "%LOCALAPPDATA%\Programs\WorkBuddy\resources\vendor\python\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\WorkBuddy\resources\vendor\python\python.exe"
if not defined PYEXE goto NOPYTHON
if /I "%~1"=="--print" (
echo %PYEXE%
exit /b 0
)
"%PYEXE%" %*
set "RC=%ERRORLEVEL%"
exit /b %RC%
:NOPYTHON
echo.
echo [ERROR] No real Python interpreter found.
echo Needed: %~dp0runtime\python\python.exe
echo Copy the runtime\ folder from this project, or see README.md.
echo.
exit /b 9009
