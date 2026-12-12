@echo off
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
