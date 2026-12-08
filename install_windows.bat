@echo off
chcp 65001 >nul
setlocal EnableExtensions
pushd "%~dp0"

set "NAME=Voice2Text_2"
set "EXE=%~dp0dist\%NAME%\%NAME%.exe"

REM 已经编译过：直接创建/刷新桌面快捷方式并启动 EXE
if exist "%EXE%" goto launch_local

echo.
echo ============================================================
echo    Voice2Text_2 本地编译无黑框 EXE - Windows 10 / 11 64 位
echo ============================================================
echo.
echo 提示：普通用户推荐直接到 GitHub Releases 下载开箱即用包：
echo   https://github.com/heyshou/Voice2Text_2/releases/latest
echo 本脚本用于从源码编译无黑框 EXE（需要 Python 3.11 至 3.14）。
echo.

python --version >nul 2>&1
if errorlevel 1 goto no_python
if exist ".venv\Scripts\python.exe" goto have_venv
echo [1/4] 正在创建虚拟环境 .venv ...
python -m venv .venv
if errorlevel 1 goto build_failed
:have_venv
echo [2/4] 正在安装构建依赖，首次可能需要几分钟...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
".venv\Scripts\python.exe" -m pip install -r requirements-build.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 ".venv\Scripts\python.exe" -m pip install -r requirements-build.txt
if errorlevel 1 goto build_failed
echo [3/4] 正在编译无黑框 EXE ...
".venv\Scripts\python.exe" scripts\build_release.py
if errorlevel 1 goto build_failed
if not exist "dist\%NAME%\%NAME%.exe" goto build_failed
echo [4/4] 正在创建桌面快捷方式并启动...
".venv\Scripts\python.exe" scripts\create_shortcut.py --exe "dist\%NAME%\%NAME%.exe"
start "" "dist\%NAME%\%NAME%.exe"
echo.
echo 编译完成：%CD%\dist\%NAME%\%NAME%.exe
echo 提示：首次启动后请到设置页下载两个离线模型。
goto done

:launch_local
echo 已检测到编译好的 EXE，正在创建桌面快捷方式并启动。
if exist "%~dp0.venv\Scripts\python.exe" "%~dp0.venv\Scripts\python.exe" "%~dp0scripts\create_shortcut.py" --exe "%~dp0dist\%NAME%\%NAME%.exe"
start "" "%~dp0dist\%NAME%\%NAME%.exe"
goto done

:no_python
echo.
echo 未检测到 Python。请安装 Python 3.11 至 3.14 并勾选 Add python.exe to PATH，
echo 或直接前往 GitHub Releases 下载开箱即用 EXE 压缩包：
echo   https://github.com/heyshou/Voice2Text_2/releases/latest
goto failed

:build_failed
echo.
echo 编译失败，请查看上方报错。可尝试删除 .venv 目录后重试，
echo 或直接前往 GitHub Releases 下载开箱即用 EXE 压缩包：
echo   https://github.com/heyshou/Voice2Text_2/releases/latest
goto failed

:failed
echo.
pause
popd
exit /b 1

:done
popd
echo.
pause >nul
exit /b 0
