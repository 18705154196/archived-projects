@echo off

cd /d "%~dp0"

where python >nul 2>nul && goto :runpy3

where py >nul 2>nul && goto :runpy

echo.

echo  没找到 Python，无法自检。

pause

exit /b



:runpy3

python "%~dp0..\tools\check_cloud.py"

goto :end



:runpy

py "%~dp0..\tools\check_cloud.py"



:end

echo.

pause

