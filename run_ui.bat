@echo off
cd /d "%~dp0"
echo ========================================================
echo   Starting CN12 IM OPERA vs SAP Reconciliation UI...
echo   Keep this window open while using the browser UI.
echo ========================================================

if not exist ".venv\Scripts\python.exe" (
    echo [INFO] Virtual environment not found. Running setup_env.bat first...
    call setup_env.bat
)

".venv\Scripts\python.exe" -m streamlit run app.py
pause