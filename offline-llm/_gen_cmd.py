#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""生成 .cmd 启动器（GBK 无 BOM，中文在 cmd 里才不会乱码）。"""
from pathlib import Path

HERE = Path(__file__).resolve().parent

FINDPY = r''':findpy
set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY if exist "D:\py38-x64\python.exe" set "PY=D:\py38-x64\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if not defined PY if exist "D:\media-extract\python\python.exe" set "PY=D:\media-extract\python\python.exe"
if not defined PY exit /b 1
exit /b 0
'''

WRAP = r'''@echo off
setlocal
cd /d "%~dp0"
call :findpy
if errorlevel 1 goto nopy
"%PY%" {script} {args}
{after}
goto end
:nopy
echo.
echo 没找到 Python 3.8 及以上版本。
echo 请安装 Python，或把 python.exe 所在目录加到 PATH 里。
echo （本套件只用标准库，不装任何第三方包）
echo.
pause
:end
endlocal
exit /b 0

{findpy}'''


def write(name: str, text: str) -> None:
    (HERE / name).write_bytes(text.replace("\n", "\r\n").encode("gbk", "replace"))
    print(f"写入 {name}")


def main() -> None:
    write("对话.cmd", WRAP.format(script="chat.py", args="%*", after="", findpy=FINDPY))
    write("一次提问.cmd", WRAP.format(script="ask.py", args="%*", after="", findpy=FINDPY))
    write("自检.cmd", WRAP.format(script="自检.py", args="--prove-offline",
                                 after="echo.\npause", findpy=FINDPY))
    write("停止服务.cmd", WRAP.format(script="停止服务.py", args="",
                                     after="echo.\npause", findpy=FINDPY))

    serve = r'''@echo off
setlocal
cd /d "%~dp0"
set "OLLAMA_HOST=127.0.0.1:11434"
if exist "D:\Ollama\models2\models" set "OLLAMA_MODELS=D:\Ollama\models2\models"
set "OLLAMA_KEEP_ALIVE=30m"
set "OLLAMA_EXE=%LOCALAPPDATA%\Programs\Ollama\ollama.exe"
if not exist "%OLLAMA_EXE%" set "OLLAMA_EXE=%ProgramFiles%\Ollama\ollama.exe"
if not exist "%OLLAMA_EXE%" set "OLLAMA_EXE=D:\Ollama\app\ollama.exe"
if not exist "%OLLAMA_EXE%" (
  echo 没找到 ollama.exe，请确认 Ollama 已安装。
  pause
  exit /b 1
)
echo.
echo  离线模型服务：http://127.0.0.1:11434  （只绑本机回环，局域网访问不到）
echo  关掉这个窗口 = 停止服务；对话窗口可以另开。
echo.
"%OLLAMA_EXE%" serve
echo.
echo 服务已退出。
pause
'''
    write("启动模型服务.cmd", serve)


if __name__ == "__main__":
    main()
