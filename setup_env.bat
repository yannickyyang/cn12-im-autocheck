@echo off
chcp 65001 >nul
echo ========================================================
echo   正在初始化 CN12 注塑产量核对工具运行环境 (首次运行)...
echo ========================================================
cd /d "%~dp0"
if not exist ".venv" (
    python -m venv .venv
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
echo.
echo ✅ 环境安装完成！以后日常使用只需双击【run_ui.bat】即可。
pause
