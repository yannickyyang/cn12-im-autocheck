@echo off
cd /d "%~dp0"
echo ========================================================
echo   Initializing CN12 IM AutoCheck Environment...
echo ========================================================

if not exist ".venv\Scripts\python.exe" (
    echo [1/2] Creating virtual environment .venv ...
    python -m venv .venv
)

echo [2/2] Installing dependencies from requirements.txt ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt

echo.
echo ========================================================
echo   Setup finished! Double-click [run_ui.bat] to start.
echo ========================================================
pause