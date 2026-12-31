@echo off
echo ============================================================
echo   启动带 9222 调试端口的独立 Chrome（不影响原有 Chrome）
echo ============================================================
echo.
set "CHROME_EXE="
if exist "C:\Program Files\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE (
    echo [错误] 未找到 Google Chrome，请手动编辑本脚本填写路径。
    pause
    exit /b 1
)
set "PROFILE_DIR=D:\chrome_cl_profile"
if not exist "D:\" set "PROFILE_DIR=%~dp0chrome_cl_profile"
echo 正在启动 Chrome 并打开创量快手批量创建页...
start "" "%CHROME_EXE%" --remote-debugging-port=9222 --user-data-dir="%PROFILE_DIR%" "https://cl.mobgi.com/promotion/ad/kuaishou/batch/"
echo 启动完成！请登录创量并确认停留在快手程序化批量创建页。
pause