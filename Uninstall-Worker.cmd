@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Uninstall-Worker.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [Uninstall-Worker] Failed with exit code %RC%.
)
if "%HFSS_NO_PAUSE%"=="" pause
exit /b %RC%
