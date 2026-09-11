@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
rem 强制 Python 全程 UTF-8：管道/重定向输出（日志文件等）也不再退回 GBK 乱码
set "PYTHONUTF8=1"
title AI 福利签到平台 - 关闭本窗口即停止服务

rem ============ 1. 定位项目目录（从脚本所在位置） ============
cd /d "%~dp0"

rem ============ 2. 选择 Python（优先项目虚拟环境） ============
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    where python >nul 2>nul
    if errorlevel 1 (
        echo [错误] 未找到 Python。
        echo   请先安装 Python 3.11，或运行: python -m venv .venv
        echo.
        pause
        exit /b 1
    )
    set "PY=python"
)

rem ============ 3. 端口配置 ============
set "PORT=8765"
set "URL=http://127.0.0.1:%PORT%"

rem ============ 4. 已存在实例则不再重复启动 ============
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if not errorlevel 1 (
    echo 服务已在 %PORT% 端口运行，无需重复启动。
    start "" "%URL%"
    echo.
    pause
    exit /b 0
)

rem ============ 5. 延迟打开浏览器（等待服务就绪） ============
start "" /b cmd /c "timeout /t 4 /nobreak >nul & start %URL%"

rem ============ 6. 前台启动 uvicorn（本窗口即服务进程，关闭窗口或 Ctrl+C 即停止） ============
echo   启动服务中... 浏览器将自动打开 %URL%
echo.
"%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port %PORT%

echo.
echo   服务已停止。本窗口可以关闭；也可按任意键关闭。
echo.
pause
exit /b 0