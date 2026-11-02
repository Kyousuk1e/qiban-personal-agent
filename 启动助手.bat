@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 请先按照 README 创建 Python 虚拟环境并安装依赖。
  pause
  exit /b 1
)
echo 助手地址：http://127.0.0.1:4317
echo 自动简报需要此窗口及电脑保持运行，关闭窗口会停止服务。
".venv\Scripts\python.exe" -m qiban
if errorlevel 1 pause
