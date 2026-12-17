@echo off
rem vidpack: CPU (x265), smallest files, slow.
rem Double-click: compress input\ -> output\.  Or drag a folder onto this file.
chcp 65001 >nul
cd /d "%~dp0app"
where py >nul 2>nul || (echo Python launcher "py" not found. Install Python 3 from https://www.python.org/ & pause & exit /b 1)
py -3 -m vidpack %* --mode cpu --pause
