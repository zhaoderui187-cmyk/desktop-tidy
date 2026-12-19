@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where pythonw >nul 2>nul
if errorlevel 1 goto nopython

start "" pythonw "%~dp0widget.py"
exit /b 0

:nopython
echo.
echo   未找到 Python。
echo   请先安装 Python 3.8+，安装时勾选 "Add python.exe to PATH"。
echo   下载地址：https://www.python.org/downloads/windows/
echo.
pause
exit /b 1
