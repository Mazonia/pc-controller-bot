@echo off
setlocal
title PC Remote Sentinel - Update Portable Installer
cd /d "%~dp0"
echo ==============================================================
echo       PC REMOTE SENTINEL - UPDATE PORTABLE SSD / USB INSTALLER
echo ==============================================================
echo.
echo   Builds a clean, fully offline installer on your SSD / USB drive:
echo     PC-Sentinel\INSTALL.bat   - the only thing to click on a target PC
echo     PC-Sentinel\files\         - agent + private Python runtime
echo.
echo   Never copies your bot .env, PIN, fleet.json or any PC's private key.
echo ==============================================================
echo.
set "PYEXE="
python -c "import sys" >nul 2>&1 && set "PYEXE=python"
if not defined PYEXE py -3 -c "import sys" >nul 2>&1 && set "PYEXE=py -3"
if not defined PYEXE (
    echo [X] Python is needed on THIS PC to build the drive. Install it from python.org.
    pause
    exit /b 1
)
%PYEXE% "%~dp0build_portable.py" %*
echo.
pause
