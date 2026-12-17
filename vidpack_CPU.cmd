@echo off
rem vidpack, CPU (x265): smallest files, slow. Drag a folder onto this file, or run it and paste a path.
chcp 65001 >nul
cd /d "%~dp0"
set "IN=%~1"
if "%IN%"=="" set /p "IN=Input folder: "
if "%IN%"=="" goto :eof
set IN=%IN:"=%
py -3 -m vidpack "%IN%" --mode cpu %2 %3 %4 %5 %6 %7 %8 %9
echo.
pause
