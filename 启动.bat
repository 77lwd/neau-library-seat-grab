@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 图书馆座位助手

echo ============================================================
echo    图书馆座位助手
echo ============================================================
echo.

set "PY="
py --version >nul 2>nul && set "PY=py"
if not defined PY (
    python --version >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo  [!] 没有找到 Python。
    echo      请先安装 Python 3.10 或更高版本：https://www.python.org/downloads/
    echo      安装时记得勾选 "Add Python to PATH"
    echo.
    pause
    exit /b 1
)

echo  正在启动，浏览器会自动打开界面…
echo  这个窗口不要关，关掉就停止运行了。
echo.

%PY% app.py
if errorlevel 3 (
    echo.
    echo  已经有一个在跑了，这个窗口可以关掉。
    echo.
    pause
    exit /b 0
)

echo.
echo  程序已退出。
pause
