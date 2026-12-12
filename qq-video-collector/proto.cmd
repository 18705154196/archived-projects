@echo off
cd /d "%~dp0"
REM 清掉会话继承的 WorkBuddy 代理，否则 Node 下载腾讯 CDN / QQNT 拉媒体会被代理劫持（502/超时）
set HTTPS_PROXY=
set HTTP_PROXY=
set https_proxy=
set http_proxy=
set ALL_PROXY=
set all_proxy=

REM 优先用便携版自带 Node，其次 proto\node_modules，最后系统 PATH
REM （绝不能写死绝对路径：换笔记本后那个路径一定不存在）
if exist "%~dp0runtime\node\node.exe" (
  "%~dp0runtime\node\node.exe" proto/bot.js %*
) else if exist "%~dp0proto\node_modules\.bin\node.exe" (
  "%~dp0proto\node_modules\.bin\node.exe" proto/bot.js %*
) else (
  where node >nul 2>nul
  if not errorlevel 1 (
    node proto/bot.js %*
  ) else (
    echo [错误] 未找到 Node.js，请先运行 install.bat
    pause
    exit /b 1
  )
)
