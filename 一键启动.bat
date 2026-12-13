@echo off
setlocal EnableExtensions
chcp 65001 >nul
title QQDailyTool 一键启动

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%" || goto :cd_error

set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "PYTHONPATH=%ROOT%"

set "PY_CMD="
py -3.14 --version >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3.14"
    goto :check_deps
)

py -3 --version >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
    goto :check_deps
)

python --version >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python"
    goto :check_deps
)

echo [错误] 未检测到可用的 Python 环境（推荐 Python 3.14）。
echo 请先安装 Python 3.14 或将 python / py 加入系统 PATH 后重试。
pause
exit /b 1

:cd_error
echo [错误] 无法切换到项目目录：%ROOT%
pause
exit /b 1

:check_deps
%PY_CMD% -X utf8 -c "import tkinter, requests, websocket" >nul 2>&1
if not errorlevel 1 goto :dispatch

echo [提示] 检测到运行依赖缺失（需要 requests、websocket-client、tkinter）。
echo 是否立即尝试自动安装缺失依赖？[Y/N]
choice /c YN /n
if errorlevel 2 goto :deps_abort

%PY_CMD% -m pip install requests websocket-client
if errorlevel 1 goto :deps_install_fail

%PY_CMD% -X utf8 -c "import tkinter, requests, websocket" >nul 2>&1
if errorlevel 1 goto :deps_install_fail
goto :dispatch

:deps_install_fail
echo [错误] 依赖安装或校验失败，请检查网络连接与 Python 环境（确保已安装 tkinter）。
echo 手动安装命令：%PY_CMD% -m pip install requests websocket-client
pause
exit /b 1

:deps_abort
echo 已取消自动安装。请手动执行：%PY_CMD% -m pip install requests websocket-client
pause
exit /b 1

:dispatch
if /i "%~1"=="--cli" (
    shift
    goto :collect_cli_args
)

echo [信息] 正在启动 QQDailyTool 桌面界面...
%PY_CMD% -X utf8 -m qqdaily %*
if errorlevel 1 (
    echo.
    echo [错误] QQDailyTool 启动或运行异常（退出码 %errorlevel%）。
    pause
    exit /b 1
)
exit /b 0

:collect_cli_args
set "CLI_ARGS="
:cli_arg_loop
if "%~1"=="" goto :run_cli
set "CLI_ARGS=%CLI_ARGS% %1"
shift
goto :cli_arg_loop

:run_cli
%PY_CMD% -X utf8 -m qqdaily.cli%CLI_ARGS%
if errorlevel 1 (
    echo.
    echo [错误] CLI 执行异常（退出码 %errorlevel%）。
    exit /b %errorlevel%
)
exit /b 0
