@echo off
rem vidpack window (GUI). Needs: py -3 -m pip install -r app\requirements.txt
rem The terminal menu is vidpack.cmd; both use the same settings.
chcp 65001 >nul
cd /d "%~dp0app"
where py >nul 2>nul || (echo Python launcher "py" not found. Install Python 3 from https://www.python.org/ & pause & exit /b 1)
py -3 -c "import webview" >nul 2>nul || (echo The window needs the Python package pywebview. Install it once with: & echo   py -3 -m pip install -r app\requirements.txt & echo Or use the terminal menu: vidpack.cmd & pause & exit /b 1)
start "" pyw -3 -m vidpack.gui
