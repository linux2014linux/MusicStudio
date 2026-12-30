@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo.
    echo 没有找到 Python。请先到 python.org 安装 Python 3，
    echo 安装时务必勾选 "Add python.exe to PATH" 和 "tcl/tk and IDLE"。
    echo.
    pause
    exit /b 1
)

python build_exe.py %*
echo.
pause
