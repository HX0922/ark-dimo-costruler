@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"

REM Defaults to 2560x1440 PC profile (pc_1440p).
REM Examples:
REM   launch_pc_ruler.bat --console
REM   launch_pc_ruler.bat --profile auto
REM   launch_pc_ruler.bat --profile pc_1080p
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
