@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if "%SVG_PROXY_HOST%"=="" set "SVG_PROXY_HOST=127.0.0.1"
if "%SVG_PROXY_PORT%"=="" set "SVG_PROXY_PORT=8787"
if "%OLLAMA_URL%"=="" set "OLLAMA_URL=http://127.0.0.1:11434"
if "%MODEL%"=="" set "MODEL=gemma4:e4b"

echo ========================================================
echo   墨矢工坊 · 本地 Ollama SVG 语义精修代理
echo   监听地址 : http://%SVG_PROXY_HOST%:%SVG_PROXY_PORT%
echo   Ollama   : %OLLAMA_URL%
echo   默认模型 : %MODEL%
if not "%~1"=="" echo   附加参数 : %*
echo ========================================================
echo.

if not exist "ollama_svg_proxy.py" (
    echo [错误] 当前目录下未找到 ollama_svg_proxy.py
    echo 请确认 start_svg_proxy.bat 与 ollama_svg_proxy.py 位于同一文件夹。
    pause
    exit /b 1
)

set "PYTHON_CMD="
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -c "import sys; sys.exit(0)" >nul 2>nul
    if %errorlevel%==0 set "PYTHON_CMD=py -3"
)

if "%PYTHON_CMD%"=="" (
    where python >nul 2>nul
    if %errorlevel%==0 (
        python -c "import sys; sys.exit(0)" >nul 2>nul
        if %errorlevel%==0 set "PYTHON_CMD=python"
    )
)

if "%PYTHON_CMD%"=="" (
    echo [错误] 未检测到可用的 Python 3（已自动跳过 Windows Store 占位 stub）。
    echo 请先安装 Python 3 并勾选 Add Python to PATH。
    pause
    exit /b 1
)

echo [信息] 使用解释器：%PYTHON_CMD%
echo [信息] 正在启动代理服务...（关闭本窗口即可停止）
echo.

%PYTHON_CMD% ollama_svg_proxy.py --host "%SVG_PROXY_HOST%" --port "%SVG_PROXY_PORT%" --ollama-url "%OLLAMA_URL%" --model "%MODEL%" %*
set "EXIT_CODE=%errorlevel%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [异常退出] 代理服务已停止，退出码：%EXIT_CODE%
    pause
    exit /b %EXIT_CODE%
)

endlocal
