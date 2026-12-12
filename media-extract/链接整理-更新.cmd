@echo off
setlocal
cd /d "%~dp0"
set PY=%~dp0python\python.exe
if not exist "%PY%" set PY=python

rem 账号号来源（优先级）：命令行参数 > 环境变量 MEDIAEXTRACT_QQ_UIN >
rem tools\_local_config.json 的 qq_uin。两者都没有时由 python 端自行取配置。
set UIN=%~1
if not defined UIN set UIN=%MEDIAEXTRACT_QQ_UIN%

echo ============================================================
echo   QQ 消息 -^> 链接/密码库 一键更新
echo ============================================================
echo.
echo   账号：%UIN%
echo   范围：群聊 + 私聊
echo.
echo   流程：复制消息库副本 -^> 导出消息正文 -^> 按 organizer 口径
echo         提取链接/解压码/追踪服务器 -^> 生成 xlsx -^> 清副本
echo.
echo   产物：F:\媒体提取\链接整理\链接去重与密码库.xlsx
echo         （已存在的消息会自动跳过，只处理新增，可反复跑）
echo.
echo   要换账号，把号码拖到本文件上，或改命令行：本文件 12345
echo.
echo   按任意键开始，Ctrl+C 取消...
pause >nul

if defined UIN (
  "%PY%" -u "%~dp0tools\qq_links_pipeline.py" --uin %UIN% --mode all
) else (
  "%PY%" -u "%~dp0tools\qq_links_pipeline.py" --mode all
)

echo.
echo 打开产物目录？
choice /c YN /n /m "按 Y 打开 F:\媒体提取\链接整理\，按 N 退出 > "
if errorlevel 2 goto :eof
start "" "F:\媒体提取\链接整理"
