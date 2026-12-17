@echo off
rem H.265 with the NVIDIA GPU (NVENC): 10x+ faster, files about 0-15% larger.
cd /d "%~dp0"
where pwsh >nul 2>nul && (set PS=pwsh) || (set PS=powershell)
%PS% -NoProfile -ExecutionPolicy Bypass -File "%~dp0Compress-Videos.ps1" -Codec hevc -Encoder gpu %*
echo.
pause
