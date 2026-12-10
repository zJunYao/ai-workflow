@echo off
setlocal
pushd "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\start_platform.ps1" %*
set "EXIT_CODE=%errorlevel%"
popd
if not "%EXIT_CODE%"=="0" (
    echo.
    echo Failed to start platform. Exit code: %EXIT_CODE%
    pause
)
exit /b %EXIT_CODE%
