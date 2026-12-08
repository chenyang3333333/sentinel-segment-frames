@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
"D:\开发环境\Python311\python.exe" "%~dp0main.py"
echo.
echo exit code: %ERRORLEVEL%
pause
endlocal
