@echo off
setlocal enabledelayedexpansion
title PC Remote Sentinel - Universal Auto Installer
color 0B
cd /d "%~dp0"

:: Check for /SILENT flag (used by network deployer)
set "SILENT_MODE=0"
for %%a in (%*) do (
    if /i "%%a"=="/SILENT" set "SILENT_MODE=1"
)

echo ==============================================================
echo       PC REMOTE SENTINEL — UNIVERSAL PC AUTO INSTALLER
echo ==============================================================
echo.

:: 1. Check for Admin privileges and auto-elevate
net session >nul 2>&1
if %errorlevel% equ 0 goto :is_admin

echo.
echo ==============================================================
echo  [!] ADMINISTRATOR PRIVILEGES REQUIRED
echo ==============================================================
echo.
echo  [*] Requesting Administrator elevation [click YES if prompted by Windows]...

set "TARGET_BAT=%~f0"
if "%~1"=="" (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process cmd.exe -ArgumentList @('/k', 'call', ('\"' + $env:TARGET_BAT + '\"')) -Verb RunAs" >nul 2>&1
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process cmd.exe -ArgumentList @('/k', 'call', ('\"' + $env:TARGET_BAT + '\"'), '%*') -Verb RunAs" >nul 2>&1
)
if !errorlevel! equ 0 (
    echo  [OK] Elevated Administrator installation window opened.
    echo  [*] Installation is running in the elevated window.
    timeout /t 3 /nobreak >nul
    exit /b 0
)

:: Fallback to VBScript elevation if PowerShell was blocked
set "VBS_FILE=%TEMP%\sentinel_elevate.vbs"
(
    echo Set UAC = CreateObject("Shell.Application"^)
    echo UAC.ShellExecute "cmd.exe", "/k call " ^& Chr(34^) ^& "%~f0" ^& Chr(34^) ^& " %*", "", "runas", 1
) > "!VBS_FILE!"
cscript //nologo "!VBS_FILE!" >nul 2>&1
set "VBS_ERR=!errorlevel!"
del /f /q "!VBS_FILE!" >nul 2>&1
if !VBS_ERR! equ 0 (
    echo  [OK] Elevated Administrator installation window opened.
    echo  [*] Installation is running in the elevated window.
    timeout /t 3 /nobreak >nul
    exit /b 0
)

color 0C
echo  [X] Could not automatically request Administrator privileges.
echo.
echo  PLEASE DO THIS:
echo    1. Right-click 'install.bat' or '1-CLICK-INSTALL.bat'
echo    2. Select 'Run as administrator'
echo.
echo  Press any key to exit...
pause >nul
exit /b 1

:is_admin

set "SRC_DIR=%~dp0"
set "DEST_DIR=C:\PCSentinel"
set "CONFIG_SRC=%SRC_DIR%deploy_config.env"

echo [*] Source directory: %SRC_DIR%
echo [*] Target install directory: %DEST_DIR%
echo [*] Target PC Name: [%COMPUTERNAME%]
echo.

:: 2a. Portable runtime (built by build_portable.py): a private Python with every package
::     preinstalled. Fastest and cleanest path - no Python install, no pip, no internet,
::     nothing outside C:\PCSentinel. Re-installs skip the unpack if the runtime is unchanged.
set "RUNTIME_MODE=0"
set "AGENT_EXE=%DEST_DIR%\pc-sentinel-agent.exe"
if not exist "%SRC_DIR%runtime.zip" goto :find_python

echo [*] Portable runtime found - installing private Python [offline, no pip needed]...
:: Stop the agent first: its Python lives in the folder we are about to replace.
taskkill /f /im pc-sentinel-agent.exe >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*PCSentinel*' -or $_.ExecutablePath -like '*PCSentinel*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
schtasks /end /tn "PCSentinelAgent" >nul 2>&1
set "RT_DIR=%DEST_DIR%\Python"
set "SRC_RT=%SRC_DIR%runtime.zip"
set "WANT_ID="
set "HAVE_ID="
if exist "%SRC_DIR%runtime.id" set /p WANT_ID=<"%SRC_DIR%runtime.id"
if exist "%RT_DIR%\.runtime_id" set /p HAVE_ID=<"%RT_DIR%\.runtime_id"
if defined WANT_ID if "!WANT_ID!"=="!HAVE_ID!" if exist "%RT_DIR%\pc-sentinel-agent.exe" (
    echo   [OK] Runtime already up to date - skipping unpack.
    goto :runtime_ready
)
if not exist "%DEST_DIR%" mkdir "%DEST_DIR%"
if exist "%RT_DIR%" rmdir /s /q "%RT_DIR%" >nul 2>&1
mkdir "%RT_DIR%" >nul 2>&1
"%SystemRoot%\System32\tar.exe" -xf "%SRC_RT%" -C "%RT_DIR%" >nul 2>&1
if not exist "%RT_DIR%\pc-sentinel-agent.exe" (
    echo   [*] Built-in tar unavailable - unpacking with PowerShell [slower]...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath $env:SRC_RT -DestinationPath $env:RT_DIR -Force" >nul 2>&1
)
:runtime_ready
"%RT_DIR%\pc-sentinel-agent.exe" -c "import fastapi, paho.mqtt.client, cryptography, psutil" >nul 2>&1
if !errorlevel! neq 0 (
    echo [!] Portable runtime does not run on this PC - falling back to standard Python setup.
    goto :find_python
)
set "PY_CMD=%RT_DIR%\pc-sentinel-agent.exe"
set "AGENT_EXE=%RT_DIR%\pc-sentinel-agent.exe"
set "RUNTIME_MODE=1"
echo   [OK] Private runtime ready.
goto :py_found

:find_python
:: 2. Check for working Python
echo [*] Checking Python environment...
set "PY_CMD="

:: Method 0: Check dedicated Sentinel Python directory
if exist "%DEST_DIR%\Python\python.exe" (
    "%DEST_DIR%\Python\python.exe" -c "import sys" >nul 2>&1
    if !errorlevel! equ 0 (
        set "PY_CMD=%DEST_DIR%\Python\python.exe"
        goto :py_found
    )
)

:: Method 1: If offline installer python-installer.exe exists, prioritize Python 3.11 for wheels compatibility
if exist "%SRC_DIR%wheels" (
    for /f "delims=" %%i in ('python -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}|{sys.executable}')" 2^>nul') do (
        for /f "tokens=1,2 delims=|" %%a in ("%%i") do (
            if "%%a"=="3.11" (
                echo %%b | findstr /i "WindowsApps" >nul 2>&1
                if errorlevel 1 set "PY_CMD=%%b"
            )
        )
    )
    if defined PY_CMD goto :py_found

    for %%p in (
        "C:\Program Files\Python311\python.exe"
        "C:\Python311\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    ) do (
        if not defined PY_CMD (
            if exist %%p (
                %%p -c "import sys" >nul 2>&1
                if !errorlevel! equ 0 set "PY_CMD=%%~p"
            )
        )
    )
    if defined PY_CMD goto :py_found
)

:: Method 2: Check general python in PATH
if not defined PY_CMD (
    for /f "delims=" %%i in ('python -c "import sys; print(sys.executable)" 2^>nul') do (
        set "CANDIDATE=%%i"
        if exist "!CANDIDATE!" (
            echo !CANDIDATE! | findstr /i "WindowsApps" >nul 2>&1
            if errorlevel 1 set "PY_CMD=!CANDIDATE!"
        )
    )
)
if defined PY_CMD goto :py_found

:: Method 3: Check py launcher
if not defined PY_CMD (
    for /f "delims=" %%i in ('py -3.11 -c "import sys; print(sys.executable)" 2^>nul') do (
        set "CANDIDATE=%%i"
        if exist "!CANDIDATE!" set "PY_CMD=!CANDIDATE!"
    )
)
if defined PY_CMD goto :py_found

if not defined PY_CMD (
    for /f "delims=" %%i in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
        set "CANDIDATE=%%i"
        if exist "!CANDIDATE!" set "PY_CMD=!CANDIDATE!"
    )
)
if defined PY_CMD goto :py_found

:: Method 4: Check standard Python install directories
if not defined PY_CMD (
    for %%p in (
        "C:\Program Files\Python311\python.exe"
        "C:\Python311\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
        "C:\Program Files\Python312\python.exe"
        "C:\Program Files\Python313\python.exe"
        "C:\Program Files\Python314\python.exe"
        "C:\Program Files\Python310\python.exe"
        "C:\Python312\python.exe"
        "C:\Python313\python.exe"
        "C:\Python314\python.exe"
        "C:\Python310\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    ) do (
        if not defined PY_CMD (
            if exist %%p (
                %%p -c "import sys" >nul 2>&1
                if !errorlevel! equ 0 set "PY_CMD=%%~p"
            )
        )
    )
)
if defined PY_CMD goto :py_found

:: Method 5: PowerShell query
if not defined PY_CMD (
    for /f "delims=" %%i in ('powershell -NoProfile -Command "(Get-Command python -ErrorAction SilentlyContinue).Source" 2^>nul') do (
        set "CANDIDATE=%%i"
        if exist "!CANDIDATE!" (
            echo !CANDIDATE! | findstr /i "WindowsApps" >nul 2>&1
            if errorlevel 1 set "PY_CMD=!CANDIDATE!"
        )
    )
)
if defined PY_CMD goto :py_found

:: Python not installed or needs Python 3.11 - Perform silent automated Python installation
echo [!] Suitable Python 3.11 environment not found on this PC.
echo [*] Starting silent automated Python installation...

:: Priority A: Offline installer on USB drive (Target C:\PCSentinel\Python)
if exist "%SRC_DIR%python-installer.exe" (
    echo [*] Installing dedicated Python 3.11 from offline USB installer...
    start /wait "" "%SRC_DIR%python-installer.exe" /quiet InstallAllUsers=0 TargetDir="%DEST_DIR%\Python" PrependPath=0 Include_pip=1 AssociateFiles=0 Shortcuts=0 Include_doc=0 Include_test=0 SimpleInstall=1
    timeout /t 3 /nobreak >nul
) else (
    :: Priority B: Download official installer silently via PowerShell
    echo [*] Downloading official Python 3.11 installer...
    powershell -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; (New-Object Net.WebClient).DownloadFile('https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe', '%TEMP%\python-installer.exe')"
    if exist "%TEMP%\python-installer.exe" (
        echo [*] Installing Python silently...
        start /wait "" "%TEMP%\python-installer.exe" /quiet InstallAllUsers=0 TargetDir="%DEST_DIR%\Python" PrependPath=0 Include_pip=1 AssociateFiles=0 Shortcuts=0 Include_doc=0 Include_test=0 SimpleInstall=1
        timeout /t 3 /nobreak >nul
        del /f /q "%TEMP%\python-installer.exe" >nul 2>&1
    ) else (
        :: Priority C: Winget fallback
        echo [*] Attempting winget silent install...
        winget install Python.Python.3.11 --silent --accept-package-agreements --accept-source-agreements >nul 2>&1
        timeout /t 8 /nobreak >nul
    )
)

:: Re-verify Python after installation
if exist "%DEST_DIR%\Python\python.exe" (
    "%DEST_DIR%\Python\python.exe" -c "import sys" >nul 2>&1
    if !errorlevel! equ 0 (
        set "PY_CMD=%DEST_DIR%\Python\python.exe"
        goto :py_found
    )
)

for %%p in (
    "C:\Program Files\Python311\python.exe"
    "C:\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "C:\Program Files\Python312\python.exe"
    "C:\Program Files\Python313\python.exe"
    "C:\Program Files\Python314\python.exe"
    "C:\Program Files\Python310\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
) do (
    if not defined PY_CMD (
        if exist %%p (
            %%p -c "import sys" >nul 2>&1
            if !errorlevel! equ 0 (
                set "PY_CMD=%%~p"
                goto :py_found
            )
        )
    )
)

for /f "delims=" %%i in ('python -c "import sys; print(sys.executable)" 2^>nul') do (
    set "CANDIDATE=%%i"
    if exist "!CANDIDATE!" (
        echo !CANDIDATE! | findstr /i "WindowsApps" >nul 2>&1
        if errorlevel 1 (
            set "PY_CMD=!CANDIDATE!"
            goto :py_found
        )
    )
)

echo [X] Error: Could not automatically install Python.
echo     Please install Python 3.11 from https://www.python.org/downloads/
if not "%SILENT_MODE%"=="1" pause
exit /b 1

:py_found
echo [OK] Python is ready: %PY_CMD%
echo.

:: 3. Stop existing running agent processes (including launcher loops) if upgrading
echo [*] Stopping existing Sentinel agent processes [if any]...
taskkill /f /im pc-sentinel-agent.exe >nul 2>&1
taskkill /f /im cloudflared.exe >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*agent.py*' -or $_.CommandLine -like '*start_agent*' -or $_.CommandLine -like '*PCSentinel*' -or $_.ExecutablePath -like '*PCSentinel*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
schtasks /end /tn "PCSentinelAgent" >nul 2>&1
timeout /t 1 /nobreak >nul

:: 4. Create destination directory structure
echo [*] Creating agent directory at %DEST_DIR%...
if not exist "%DEST_DIR%" mkdir "%DEST_DIR%"
if not exist "%DEST_DIR%\recordings" mkdir "%DEST_DIR%\recordings"
if not exist "%DEST_DIR%\downloads" mkdir "%DEST_DIR%\downloads"

:: 5. Copy ONLY essential agent files (minimal footprint ~250KB)
echo [*] Copying necessary agent files...
copy /y "%SRC_DIR%agent.py" "%DEST_DIR%\" >nul
copy /y "%SRC_DIR%fleet_relay.py" "%DEST_DIR%\" >nul
copy /y "%SRC_DIR%system_controller.py" "%DEST_DIR%\" >nul
copy /y "%SRC_DIR%screen_caster.py" "%DEST_DIR%\" >nul
copy /y "%SRC_DIR%requirements_agent.txt" "%DEST_DIR%\" >nul
copy /y "%SRC_DIR%start_agent.bat" "%DEST_DIR%\" >nul
copy /y "%SRC_DIR%start_agent_hidden.vbs" "%DEST_DIR%\" >nul
copy /y "%SRC_DIR%register_target_pc.py" "%DEST_DIR%\" >nul 2>&1
copy /y "%SRC_DIR%DIAGNOSE-PC.bat" "%DEST_DIR%\" >nul 2>&1
copy /y "%SRC_DIR%diagnose_agent.py" "%DEST_DIR%\" >nul 2>&1

if exist "%SRC_DIR%cloudflared.exe" (
    copy /y "%SRC_DIR%cloudflared.exe" "%DEST_DIR%\" >nul
)

if exist "%SRC_DIR%uninstall.bat" (
    copy /y "%SRC_DIR%uninstall.bat" "%DEST_DIR%\" >nul
)

:: 6. Generate agent.env
echo [*] Configuring agent settings for PC [%COMPUTERNAME%]...
if not exist "%CONFIG_SRC%" (
    if exist "%SRC_DIR%.env" set "CONFIG_SRC=%SRC_DIR%.env"
)
if not exist "%CONFIG_SRC%" (
    if exist "%SRC_DIR%deploy_config.env.example" set "CONFIG_SRC=%SRC_DIR%deploy_config.env.example"
)

(
    echo # Auto-generated by install.bat on %DATE% %TIME%
    echo PC_NAME=%COMPUTERNAME%
    
    if exist "%CONFIG_SRC%" (
        for /f "usebackq eol=# tokens=1* delims==" %%A in ("%CONFIG_SRC%") do (
            if not "%%A"=="" (
                echo %%A=%%B
            )
        )
    ) else (
        echo FLEET_SECRET=your_fleet_secret_here
        echo TELEGRAM_BOT_TOKEN=your_telegram_bot_token_here
        echo AUTHORIZED_USER_IDS=your_telegram_user_id_here
        echo MQTT_BROKER=broker.emqx.io
        echo MQTT_PORT=8883
        echo MQTT_USE_TLS=true
        echo AGENT_PORT=9010
        echo STREAM_PORT=8585
    )
) > "%DEST_DIR%\agent.env"

:: 7. Save verified Python executable path and create named binary
echo %PY_CMD%> "%DEST_DIR%\python_path.txt"
if "!RUNTIME_MODE!"=="1" (
    del /f /q "%DEST_DIR%\pc-sentinel-agent.exe" "%DEST_DIR%\python3*.dll" "%DEST_DIR%\vcruntime140*.dll" >nul 2>&1
    goto :deps_done
)
if not exist "%DEST_DIR%\pc-sentinel-agent.exe" (
    copy "%PY_CMD%" "%DEST_DIR%\pc-sentinel-agent.exe" >nul 2>&1
    for %%d in ("%PY_CMD%") do set "PY_DIR=%%~dpd"
    if exist "!PY_DIR!python3*.dll" copy /y "!PY_DIR!python3*.dll" "%DEST_DIR%\" >nul 2>&1
    if exist "!PY_DIR!python3.dll" copy /y "!PY_DIR!python3.dll" "%DEST_DIR%\" >nul 2>&1
    if exist "!PY_DIR!vcruntime140*.dll" copy /y "!PY_DIR!vcruntime140*.dll" "%DEST_DIR%\" >nul 2>&1
)

:: 8. Install Python pip requirements
echo [*] Installing required Python packages...
"%PY_CMD%" -m ensurepip >nul 2>&1

set "PIP_SUCCESS=0"
if exist "%SRC_DIR%wheels" (
    echo [*] Installing pre-bundled Core Sentinel packages [100%% offline]...
    "%PY_CMD%" -m pip install --quiet --no-index --find-links="%SRC_DIR%wheels" fastapi uvicorn paho-mqtt cryptography httpx psutil pillow python-dotenv loguru pywin32 python-multipart >nul 2>&1
    "%PY_CMD%" -c "import fastapi, uvicorn, paho.mqtt, cryptography, httpx, psutil, PIL, loguru" >nul 2>&1
    if !errorlevel! equ 0 (
        echo   [OK] Core Sentinel packages installed and verified offline!
        set "PIP_SUCCESS=1"
        
        echo [*] Installing pre-bundled Multimedia packages [OpenCV, PyAV, NumPy, Playsound3]...
        "%PY_CMD%" -m pip install --quiet --no-index --find-links="%SRC_DIR%wheels" numpy opencv-python av playsound3 >nul 2>&1
        "%PY_CMD%" -c "import numpy, cv2, av, playsound3" >nul 2>&1
        if !errorlevel! equ 0 (
            echo   [OK] Offline multimedia and AV packages installed and verified!
        ) else (
            echo   [*] Optional multimedia codecs notice: Core Sentinel administration remains 100%% active.
        )
    )
)

if "!PIP_SUCCESS!"=="0" (
    echo [*] Installing packages via online pip...
    "%PY_CMD%" -m pip install --quiet -r "%DEST_DIR%\requirements_agent.txt"
    "%PY_CMD%" -c "import fastapi, uvicorn, paho.mqtt, cryptography, httpx, psutil, PIL, loguru" >nul 2>&1
    if !errorlevel! equ 0 (
        echo   [OK] Online packages installed and verified successfully!
        set "PIP_SUCCESS=1"
    ) else (
        echo [!] Warning: Some pip dependencies could not be verified. Proceeding...
    )
)

:: Verify critical FastAPI multipart form support
"%PY_CMD%" -c "import multipart" >nul 2>&1
if !errorlevel! neq 0 (
    if exist "%SRC_DIR%wheels" (
        "%PY_CMD%" -m pip install --quiet --no-index --find-links="%SRC_DIR%wheels" python-multipart >nul 2>&1
    ) else (
        "%PY_CMD%" -m pip install --quiet python-multipart >nul 2>&1
    )
)

:deps_done
:: 9. Authorize Windows Defender Firewall (Prevents any firewall popups or blocks)
echo [*] Configuring Windows Defender Firewall permissions...
netsh advfirewall firewall delete rule name="PCSentinelAgent" >nul 2>&1
netsh advfirewall firewall delete rule name="PCSentinelPython" >nul 2>&1
netsh advfirewall firewall delete rule name="PCSentinelPort" >nul 2>&1
netsh advfirewall firewall delete rule name="PCSentinelStream" >nul 2>&1
netsh advfirewall firewall add rule name="PCSentinelAgent" dir=in action=allow program="%AGENT_EXE%" enable=yes profile=private,domain >nul 2>&1
netsh advfirewall firewall add rule name="PCSentinelPort" dir=in action=allow protocol=TCP localport=9010 enable=yes profile=private,domain >nul 2>&1
netsh advfirewall firewall add rule name="PCSentinelStream" dir=in action=allow protocol=TCP localport=8585 enable=yes profile=private,domain >nul 2>&1

:: 9b. Lock down the install folder. New folders under C:\ inherit "Authenticated Users: Modify",
:: which would let ANY local account read agent.env (fleet secret, bot token) or rewrite agent.py
:: (which runs elevated at logon). Keep only Administrators, SYSTEM and the installing user.
echo [*] Restricting %DEST_DIR% permissions to Administrators, SYSTEM and %USERNAME%...
icacls "%DEST_DIR%" /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "%USERDOMAIN%\%USERNAME%:(OI)(CI)M" /C /Q >nul 2>&1
if !errorlevel! neq 0 echo [!] Warning: could not restrict folder permissions. agent.env may be readable by other local users.

:: 10. Register Task Scheduler auto-start (Runs completely silent on user logon with battery resilience)
echo [*] Registering auto-start background task in Windows Task Scheduler...
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { try { $trig = New-ScheduledTaskTrigger -AtLogOn; $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 0) -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1); $princ = New-ScheduledTaskPrincipal -UserId \"$env:USERDOMAIN\$env:USERNAME\" -LogonType Interactive -RunLevel Highest; $act = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument '\"%DEST_DIR%\start_agent_hidden.vbs\"' -WorkingDirectory '%DEST_DIR%'; Register-ScheduledTask -TaskName 'PCSentinelAgent' -Action $act -Trigger $trig -Settings $set -Principal $princ -Force >$null; } catch { exit 1 } }" >nul 2>&1
if %errorlevel% neq 0 (
    schtasks /delete /tn "PCSentinelAgent" /f >nul 2>&1
    schtasks /create /tn "PCSentinelAgent" /tr "wscript.exe \"%DEST_DIR%\start_agent_hidden.vbs\"" /sc ONLOGON /rl HIGHEST /f >nul 2>&1
)

:: Startup folder & Registry Run fallbacks (Triple redundancy)
copy /y "%DEST_DIR%\start_agent_hidden.vbs" "C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Startup\PCSentinelAgent.vbs" >nul 2>&1
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "PCSentinelAgent" /t REG_SZ /d "wscript.exe \"%DEST_DIR%\start_agent_hidden.vbs\"" /f >nul 2>&1

:: 11. Note this PC in the drive's installed_pcs.json (names/IPs only, no secrets) so offline
::     installs can be synced with sync_fleet.bat. PCs with internet register themselves.
if exist "%SRC_DIR%register_target_pc.py" (
    "%PY_CMD%" "%SRC_DIR%register_target_pc.py" "%SRC_DIR%installed_pcs.json" "%COMPUTERNAME%" >nul 2>&1
)

:: 12. Launch agent right now in the background
set "AGENT_PORT_NUM=9010"
for /f "tokens=2 delims==" %%p in ('findstr /b /c:"AGENT_PORT=" "%DEST_DIR%\agent.env" 2^>nul') do set "AGENT_PORT_NUM=%%p"
set "LOG_START=0"
if exist "%DEST_DIR%\agent.log" for %%A in ("%DEST_DIR%\agent.log") do set "LOG_START=%%~zA"
echo [*] Starting PC Sentinel Agent in the background...
wscript.exe "%DEST_DIR%\start_agent_hidden.vbs"

:: 13. Verify: agent listening locally, then connected to the cloud relay
echo [*] Waiting for the agent to start...
set "AGENT_HEALTHY=0"
"%PY_CMD%" -c "import socket,sys,time; ok=any((time.sleep(1.5) or socket.socket().connect_ex(('127.0.0.1', int(sys.argv[1]))) == 0) for _ in range(20)); sys.exit(0 if ok else 1)" !AGENT_PORT_NUM! >nul 2>&1
if !errorlevel! equ 0 set "AGENT_HEALTHY=1"
set "RELAY_OK=0"
if "!AGENT_HEALTHY!"=="1" (
    echo [*] Checking cloud relay connection...
    "%PY_CMD%" -c "import os,sys,time; p,o=sys.argv[1],int(sys.argv[2] or 0); seen=lambda d: b'Fleet Relay connected' in (d[o:] if len(d)>=o else d); ok=any((time.sleep(1) or (os.path.exists(p) and seen(open(p,'rb').read()))) for _ in range(20)); sys.exit(0 if ok else 1)" "%DEST_DIR%\agent.log" !LOG_START! >nul 2>&1
    if !errorlevel! equ 0 set "RELAY_OK=1"
)

echo.
if "!AGENT_HEALTHY!"=="1" (
    color 0A
    echo ==============================================================
    echo    [OK] PC REMOTE SENTINEL INSTALLED AND RUNNING
    echo ==============================================================
    echo.
    echo    PC Name:     %COMPUTERNAME%
    echo    Location:    %DEST_DIR%
    if "!RUNTIME_MODE!"=="1" echo    Python:      private runtime - this PC's own Python untouched
    echo    Auto-start:  every logon, silently in the background
    if "!RELAY_OK!"=="1" (
        echo    Cloud relay: CONNECTED - it now appears in your bot under /pcs
    ) else (
        echo    Cloud relay: not connected yet - no internet? It connects by
        echo                 itself as soon as this PC gets online.
    )
    echo.
    echo    You can unplug the drive now.
    echo ==============================================================
) else (
    color 0E
    echo ==============================================================
    echo    [!] INSTALLED, BUT THE AGENT HAS NOT STARTED YET
    echo ==============================================================
    echo    Last lines of the agent boot log:
    echo.
    if exist "%DEST_DIR%\agent_boot.log" (
        powershell -NoProfile -Command "Get-Content -LiteralPath (Join-Path $env:DEST_DIR 'agent_boot.log') -Tail 12"
    )
    echo.
    echo    Auto-start is enabled. Run CHECK-PC.bat on the drive for details.
    echo ==============================================================
)
echo.
if "%SILENT_MODE%"=="1" (
    echo [*] Silent network install complete. Exiting...
    exit /b 0
)
echo This window closes in 30 seconds [press any key to close now]...
timeout /t 30 >nul
