@echo off
setlocal
cd /d "%~dp0"
set PY=%~dp0python\python.exe
if not exist "%PY%" set PY=python
echo ============================================================
echo  抓取 QQ 数据库密钥（用于解库：链接整理 / 群消息统计）
echo ============================================================
echo.
echo  用法：先运行本脚本，挂上钩子后，再去 QQ 里
echo        退出当前账号、切换或重启 QQ 客户端。
echo        钩子会在新进程出现后 1 秒内挂上，全程跟随到登录完成。
echo.
echo  注意：只有这一步需要碰 QQ 进程，其余全部离线。
echo        本脚本不写库、不改库、不打开任何副本。
echo.
echo  守候 15 分钟，抓到即记录到 _pcqq\keys_v2.jsonl
echo.
"%PY%" -u "%~dp0_pcqq\watch_qq_restart.py" 15
echo.
echo ---- 整理密钥表 ----
"%PY%" -u "%~dp0_pcqq\keyreg.py"
echo.
pause
