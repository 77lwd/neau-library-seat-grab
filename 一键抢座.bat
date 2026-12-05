@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 一键抢座

echo ============================================================
echo    一键抢座
echo ============================================================
echo.

set "PY="
py --version >nul 2>nul && set "PY=py"
if not defined PY (
    python --version >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo  [!] 没有找到 Python，请先安装。
    echo.
    pause
    exit /b 1
)

%PY% app.py --grab
set CODE=%ERRORLEVEL%

echo.
if "%CODE%"=="0" (
    echo  已完成。
) else (
    echo  结束，代码 %CODE%。
)
pause
