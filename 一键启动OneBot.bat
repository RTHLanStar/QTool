@echo off
setlocal EnableExtensions
chcp 65001 >nul
title QQDailyTool 本地 OneBot 一键构建与启动中心

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%" || exit /b 1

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
pause
exit /b 1

:check_deps
%PY_CMD% -X utf8 -c "import requests" >nul 2>&1
if not errorlevel 1 goto :dispatch

echo [提示] 缺少 requests 依赖，正在安装...
%PY_CMD% -m pip install requests
if errorlevel 1 (
    echo [错误] requests 安装失败，请检查网络连接。
    pause
    exit /b 1
)

:dispatch
if not "%~1"=="" (
    %PY_CMD% -X utf8 -m qqdaily.cli onebot %*
    exit /b %errorlevel%
)

:menu
echo.
echo ====================================================
echo   QQDailyTool 本地 OneBot v11 一键构建与启动中心
echo ====================================================
echo   [1] 零下载秒启：内置本地 OneBot 服务 (127.0.0.1:3000)
echo   [2] 一键构建并启动 NapCatQQ v4.18.42 (推荐：解锁名片赞/续火/原生群打卡)
echo   [3] 一键构建并启动 LuckyLilliaBot (LLOneBot CLI，含 WebUI)
echo   [4] 一键构建并启动 Lagrange.OneBot (自包含独立协议端)
echo   [5] 检测当前 OneBot 连通状态与安装情况
echo   [0] 退出
echo.
choice /c 123450 /n /m "请选择操作 [1/2/3/4/5/0]: "
if errorlevel 6 exit /b 0
if errorlevel 5 goto :do_status
if errorlevel 4 goto :do_lagrange
if errorlevel 3 goto :do_llbot
if errorlevel 2 goto :do_napcat
if errorlevel 1 goto :do_serve

:do_serve
echo.
echo [信息] 正在启动内置本地 OneBot v11 服务 (http://127.0.0.1:3000)...
%PY_CMD% -X utf8 -m qqdaily.cli onebot serve --port 3000
pause
exit /b %errorlevel%

:do_napcat
echo.
echo [信息] 正在准备并启动 NapCatQQ v4.18.42 (首次需下载独立压缩包至纯英文目录)...
%PY_CMD% -X utf8 -m qqdaily.cli onebot setup --engine napcat --port 3000 --webui-port 6099
if errorlevel 1 (
    pause
    exit /b 1
)
%PY_CMD% -X utf8 -m qqdaily.cli onebot launch --engine napcat
echo [完成] 请在浏览器访问 http://127.0.0.1:6099 登录 QQ（WebUI Token 默认见安装目录 config\webui.json）。
pause
exit /b 0

:do_llbot
echo.
echo [提示] 若首次构建 LuckyLilliaBot，可前往 https://auth.luckylillia.com 获取免费 Auth Token（可回车跳过稍后填）。
set "LL_AUTH="
set /p "LL_AUTH=请输入 LLBot Auth Token（可留空回车跳过）: "
if "%LL_AUTH%"=="" (
    %PY_CMD% -X utf8 -m qqdaily.cli onebot setup --engine llbot --port 3000 --webui-port 3080
) else (
    %PY_CMD% -X utf8 -m qqdaily.cli onebot setup --engine llbot --port 3000 --webui-port 3080 --auth-token "%LL_AUTH%"
)
if errorlevel 1 (
    pause
    exit /b 1
)
%PY_CMD% -X utf8 -m qqdaily.cli onebot launch --engine llbot
echo [完成] 如未自动打开浏览器，可访问 http://127.0.0.1:3080 登录 QQ。
pause
exit /b 0

:do_lagrange
echo.
%PY_CMD% -X utf8 -m qqdaily.cli onebot setup --engine lagrange --port 3000
if errorlevel 1 (
    pause
    exit /b 1
)
%PY_CMD% -X utf8 -m qqdaily.cli onebot launch --engine lagrange
pause
exit /b 0

:do_status
echo.
%PY_CMD% -X utf8 -m qqdaily.cli onebot status
pause
exit /b 0
