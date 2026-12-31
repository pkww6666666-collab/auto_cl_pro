@echo off
cd /d "%~dp0"
echo ============================================================
echo   创量自动建计划 auto_cl_pro - 演练模式 --dry-run 不提交审核
echo ============================================================
echo.
if not exist "%~dp0main.py" (
    echo [错误] 未找到 main.py，请完整解压整个 auto_cl_pro 文件夹后再双击运行。
    pause
    exit /b 1
)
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
echo [错误] 未检测到 Python，请先安装 Python 3.12 并运行 1_安装依赖.bat
pause
exit /b 1
:FOUND_PY
%PY_CMD% "%~dp0main.py" --dry-run
echo.
pause