@echo off
cd /d "%~dp0"
setlocal

rem Use the Python bundled inside this package (runtime\python).
rem This makes the tool fully portable: copy the folder to any Windows
rem machine and double-click, no Python install required.
set "PY=%~dp0runtime\python\python.exe"

if exist "%PY%" (
    goto RUN
)

rem Fallback: try a system Python if the bundled one is missing.
where python >nul 2>&1
if not errorlevel 1 (
    set "PY=python"
    goto RUN
)

echo.
echo   [ERROR] Python not found
echo   This package bundles its own Python under runtime\python\
echo   Please keep that folder next to this .bat file.
echo.
pause
exit /b 1

:RUN
echo.
echo   Starting video organizer...
echo.

"%PY%" "%~dp0video_organizer.py"
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
    echo   [EXIT CODE] %RC%
)

pause
endlocal
