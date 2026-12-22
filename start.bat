@echo off
setlocal
title AutoLeads AI - Local Platform
echo ============================================
echo   AutoLeads AI 本地平台启动
echo ============================================
echo.

set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PY%" (
  echo [错误] 未找到 Python: %PY%
  pause
  exit /b 1
)

echo [1/2] 启动后端 API (http://127.0.0.1:8000) ...
start "AutoLeads-API" /MIN "%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --app-dir "%~dp0backend"

echo [2/2] 打开平台首页 ...
timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:8000/"

echo.
echo 已启动。平台首页: http://127.0.0.1:8000/  使用手册: http://127.0.0.1:8000/guide
echo 登录凭据请向平台管理员私下获取；本脚本不在屏幕上显示任何账号或密码。
echo 关闭服务: 关闭标题为 AutoLeads-API 的窗口，或运行 stop.bat
echo.
pause
