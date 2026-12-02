@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"

REM Auto-detects 1920x1080 (pc_1080p) vs 2560x1440 (pc_1440p) from live Arknights PC client.
REM Examples:
REM   launch_pc_ruler.bat --console
REM   launch_pc_ruler.bat --profile pc_1080p
REM   launch_pc_ruler.bat --profile pc_1440p
if /I "%~1"=="--console" (
    shift
    python "%~dp0scripts\launch_pc_ruler.py" %*
    pause
    exit /b %errorlevel%
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0scripts\launch_pc_ruler.py" %*
) else (
    python "%~dp0scripts\launch_pc_ruler.py" %*
)
