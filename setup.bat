@echo off
chcp 65001 >nul
setlocal
title AutoLeads AI - One-click Setup
cd /d "%~dp0"

echo ============================================
echo   AutoLeads AI 一键安装 / 配置 / 自检
echo ============================================
echo.

set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY for /f "delims=" %%P in ('py -3.12 -c "import sys; print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY for /f "delims=" %%P in ('py -3.11 -c "import sys; print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY for /f "delims=" %%P in ('py -3.10 -c "import sys; print(sys.executable)" 2^>nul') do set "PY=%%P"
if not defined PY for /f "delims=" %%P in ('where python 2^>nul') do if not defined PY set "PY=%%P"

if not defined PY (
  echo [错误] 未找到 Python 3.10+。
  echo 请先安装 Python 3.12：https://www.python.org/downloads/windows/
  echo 或执行：winget install Python.Python.3.12
  echo 安装时请勾选 Add Python to PATH。
  pause
  exit /b 1
)

echo 使用 Python：%PY%
echo.

rem 用法：
rem   setup.bat                 一键安装、配置、初始化并自检
rem   setup.bat --check         仅检查环境
rem   setup.bat --configure     重新进入配置向导
rem   setup.bat --mysql         使用 MySQL 并初始化
rem   setup.bat --mysql --migrate  初始化 MySQL 并迁移 SQLite 数据
rem   setup.bat --start         完成后立即启动
"%PY%" "%~dp0backend\setup_env.py" %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
  echo 安装配置完成。双击 start.bat 启动平台。
) else (
  echo 安装配置未完成，请根据上方错误排查。
)
pause
exit /b %RC%
