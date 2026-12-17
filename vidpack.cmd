@echo off
rem vidpack: interactive menu (arrow keys, Enter, Esc). Needs: py -3 -m pip install -r app\requirements.txt
chcp 65001 >nul
cd /d "%~dp0app"
where py >nul 2>nul || (echo Python launcher "py" not found. Install Python 3 from https://www.python.org/ & pause & exit /b 1)
py -3 -m vidpack.menu
rem exit code 1 = unexpected error: keep the window open so it can be read
if errorlevel 1 if not errorlevel 2 pause
