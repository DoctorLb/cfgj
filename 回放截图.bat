@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "RUNTIME=%LOCALAPPDATA%\CFMacro\runtime\python.exe"
if exist "%RUNTIME%" (
    "%RUNTIME%" capture_replay.py %*
) else (
    py -3 capture_replay.py %*
)

echo.
pause