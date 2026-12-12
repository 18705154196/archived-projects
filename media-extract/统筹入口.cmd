@echo off
setlocal
cd /d "%~dp0"
set PY=%~dp0python\python.exe
if not exist "%PY%" set PY=python

echo ============================================================
echo   QQ 聊天链接 一键统筹：出表 + 生成解压密码本
echo ============================================================
echo.
echo   账号：取本机配置（tools\_local_config.json 的 qq_uin）
echo   范围：群 + 私聊
echo.
echo   流程：消息库副本 -^> 解正文 -^> organizer 出表
echo         -^> 解压码成密码本 -^> 对接批量解压器
echo.
echo   产物：
echo     链接表：F:/媒体提取/链接整理/链接去重与密码库.xlsx
echo     密码本：D:/unpack-tool/passwords/20_QQ聊天链接解压码.txt
echo.
echo   仅重生成密码本（不碰 QQ 库）：命令行加 --passbook-only
echo.
echo   按任意键开始，Ctrl+C 取消...
pause >nul

"%PY%" -u "%~dp0tools\orchestrate.py" %*

echo.
echo ============================================================
echo   运行结束。结果见上面的「统筹完成」汇总
echo   日志：_tmp\orchestrate-last.log
echo   按任意键关闭窗口（不按就一直停在这里，不会被自动关掉）
echo ============================================================
pause
