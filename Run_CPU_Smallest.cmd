@echo off
rem H.265 with the CPU (x265): smallest files, slow.
cd /d "%~dp0"
where pwsh >nul 2>nul && (set PS=pwsh) || (set PS=powershell)
%PS% -NoProfile -ExecutionPolicy Bypass -File "%~dp0Compress-Videos.ps1" -Codec hevc -Encoder cpu %*
echo.
pause
