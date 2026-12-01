@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"

REM Pass --console to keep a diagnostic terminal window open; default launches windowless via pythonw.
if /I "%~1"=="--console" (
    shift
    python "%~dp0scripts\launch_mumu_ruler.py" %*
    pause
    exit /b %errorlevel%
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0scripts\launch_mumu_ruler.py" %*
) else (
    python "%~dp0scripts\launch_mumu_ruler.py" %*
)
