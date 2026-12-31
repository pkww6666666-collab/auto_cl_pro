@echo off
cd /d "%~dp0"
echo ============================================================
echo   创量自动建计划极速版 auto_cl_pro - 一键安装 Python 依赖
echo ============================================================
echo.

set "PY_CMD="
py -3 --version >nul 2>&1
if not errorlevel 1 set "PY_CMD=py -3"
if defined PY_CMD goto :FOUND_PY

python --version >nul 2>&1
if not errorlevel 1 set "PY_CMD=python"
if defined PY_CMD goto :FOUND_PY

for %%V in (313 312 311 310) do (
    if not defined PY_CMD if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
    if not defined PY_CMD if exist "C:\Program Files\Python%%V\python.exe" set "PY_CMD=C:\Program Files\Python%%V\python.exe"
    if not defined PY_CMD if exist "C:\Python%%V\python.exe" set "PY_CMD=C:\Python%%V\python.exe"
)
if defined PY_CMD goto :FOUND_PY

echo [错误] 当前电脑未检测到 Python！
echo 请先安装 Python 3.12: https://www.python.org/downloads/windows/
echo 安装界面最下方请务必勾选 Add python.exe to PATH
echo.
pause
exit /b 1

:FOUND_PY
echo 已检测到 Python: %PY_CMD%
%PY_CMD% --version
echo.
echo 正在安装依赖包 playwright, colorama, openpyxl ...
%PY_CMD% -m pip install playwright colorama openpyxl -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 (
    echo 清华源安装失败，尝试使用官方源重试...
    %PY_CMD% -m pip install playwright colorama openpyxl
)
if errorlevel 1 (
    echo [失败] 依赖安装失败，请检查网络连接。
) else (
    echo [成功] 所有依赖已安装完毕！接下来请双击 2_启动调试Chrome.bat
)
echo.
pause