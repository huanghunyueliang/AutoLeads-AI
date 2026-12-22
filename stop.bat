@echo off
setlocal
echo 正在关闭 AutoLeads AI 后端服务...
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | Where-Object { $_.CommandLine -like '*uvicorn*app.main:app*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
echo 已关闭。
pause
