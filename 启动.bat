@echo off
setlocal
cd /d "%~dp0"
set "PYW=D:\开发环境\Python311\pythonw.exe"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if not exist "%PYW%" (
    echo [ERROR] pythonw.exe not found: %PYW%
    echo Run the debug launcher to see details.
    pause
    exit /b 1
)
rem start 立即返回，cmd 退出后不会留下黑色控制台窗口
start "" "%PYW%" "%~dp0main.py"
exit /b 0
