@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-Worker.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [Install-Worker] Failed with exit code %RC%.
)
if "%HFSS_NO_PAUSE%"=="" pause
exit /b %RC%
