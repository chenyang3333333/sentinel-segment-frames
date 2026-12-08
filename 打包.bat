@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if not exist "third_party\ffmpeg\ffmpeg.exe" (
    echo [ERROR] third_party\ffmpeg\ffmpeg.exe not found.
    pause
    exit /b 1
)
"D:\开发环境\Python311\python.exe" -m PyInstaller sentinel.spec --noconfirm --clean
if errorlevel 1 (
    pause
    exit /b 1
)
echo.
echo Build finished: dist
pause
endlocal
