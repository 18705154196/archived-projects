@echo off
rem stable-download PreToolUse 闸门包装器
rem 作用：找一个能用的 Python 跑 download-guard.py；一个都没有就放行，绝不阻塞流程。
rem 注意：必须用 delayed expansion，否则 if 块内的 ERRORLEVEL 会在解析期就展开成 0。
setlocal enabledelayedexpansion
set "GUARD=%~dp0download-guard.py"

if exist "D:\esp\python312\python.exe" (
  "D:\esp\python312\python.exe" "%GUARD%"
  exit /b !ERRORLEVEL!
)

if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
  "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" "%GUARD%"
  exit /b !ERRORLEVEL!
)

if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
  "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" "%GUARD%"
  exit /b !ERRORLEVEL!
)

if exist "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe" (
  "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe" "%GUARD%"
  exit /b !ERRORLEVEL!
)

rem 全都找不到：安静放行
exit /b 0
