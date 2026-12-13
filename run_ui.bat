@echo off
chcp 65001 >nul
echo ========================================================
echo   正在启动 CN12 注塑 OPERA vs SAP 产量核对助手...
echo   启动后浏览器将自动打开操作界面，使用期间请勿关闭此黑框
echo ========================================================
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" (
    call .venv\Scripts\activate.bat
)
streamlit run app.py
pause
