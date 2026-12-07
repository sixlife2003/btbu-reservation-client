@echo off
setlocal
cd /d "%~dp0"
set "BTBU_PYTHON="
where py >nul 2>&1
if not errorlevel 1 (
    py -3 --version >nul 2>&1
    if not errorlevel 1 set "BTBU_PYTHON=py -3"
)
if not defined BTBU_PYTHON (
    where python >nul 2>&1
    if not errorlevel 1 (
        python --version >nul 2>&1
        if not errorlevel 1 set "BTBU_PYTHON=python"
    )
)
if not defined BTBU_PYTHON (
    echo Python 3.9+ was not found. Install Python and enable Add Python to PATH.
    pause
    exit /b 1
)
%BTBU_PYTHON% -c "import sys; assert sys.version_info >= (3,9)" >nul 2>&1
if errorlevel 1 (
    echo Python 3.9 or newer is required.
    pause
    exit /b 1
)
%BTBU_PYTHON% -c "import requests; from PIL.Image import Resampling; from PIL import ImageTk" >nul 2>&1
if errorlevel 1 (
    echo Installing the required packages...
    %BTBU_PYTHON% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Installation failed. Check Python and network settings.
        pause
        exit /b 1
    )
)
%BTBU_PYTHON% gui.py
if errorlevel 1 pause
