@echo off
setlocal
title AutoLeads AI - Reset Admin
echo ============================================
echo   恢复平台/企业管理员账号为初始凭据
echo   并重新要求首次登录必须修改密码
echo   凭据详情请查看本地运维文档，勿在公开场合展示
echo ============================================
echo.

set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PY%" (
  echo [错误] 未找到 Python: %PY%
  pause
  exit /b 1
)

"%PY%" "%~dp0backend\reset_admin.py"
echo.
pause
