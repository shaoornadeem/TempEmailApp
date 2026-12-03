@echo off
setlocal EnableExtensions

cd /d "%~dp0"

set "NO_PAUSE=0"
if /I "%~1"=="--nopause" set "NO_PAUSE=1"

echo ========================================================
echo Building GhostMail Tray Standalone Windows Executable
echo ========================================================

REM 1. Locate a real Python 3 executable (immune to Windows Store stub)
set "PYTHON_EXE="

for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
    if not defined PYTHON_EXE if exist "%%I" set "PYTHON_EXE=%%I"
)

if not defined PYTHON_EXE (
    for %%D in (
        "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
        "%ProgramFiles%\Python313\python.exe"
        "%ProgramFiles%\Python312\python.exe"
        "%ProgramFiles%\Python311\python.exe"
        "C:\Python313\python.exe"
        "C:\Python312\python.exe"
    ) do (
        if not defined PYTHON_EXE if exist %%D set "PYTHON_EXE=%%~D"
    )
)

if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        echo "%%P" | findstr /I "WindowsApps" >nul
        if errorlevel 1 (
            if not defined PYTHON_EXE (
                "%%P" -c "import sys" >nul 2>nul
                if not errorlevel 1 set "PYTHON_EXE=%%P"
            )
        )
    )
)

if not defined PYTHON_EXE (
    echo [ERROR] Python 3 executable not found!
    echo Checked py -3, %%LOCALAPPDATA%%\Programs\Python\Python313, ProgramFiles, and PATH.
    goto :fail
)

echo Using Python: "%PYTHON_EXE%"
"%PYTHON_EXE%" --version
if errorlevel 1 (
    echo [ERROR] Failed to execute Python at "%PYTHON_EXE%".
    goto :fail
)

REM 2. Stop running GhostMailTray / TempEmailApp instances so the EXE is not file-locked
for %%E in (GhostMailTray.exe TempEmailApp.exe) do (
    tasklist /FI "IMAGENAME eq %%E" 2>nul | find /I "%%E" >nul
    if not errorlevel 1 (
        echo Stopping running %%E before rebuilding...
        taskkill /F /IM "%%E" >nul 2>nul
        ping -n 2 127.0.0.1 >nul
    )
)

REM 3. Ensure distribution folder exists and remove stale executables BEFORE building
if not exist "distribution" mkdir "distribution"
for %%F in (
    "distribution\GhostMailTray.exe"
    "distribution\TempEmailApp.exe"
    "dist\GhostMailTray.exe"
) do (
    if exist %%F (
        del /F /Q %%F >nul 2>nul
        if exist %%F (
            echo [ERROR] Could not remove old executable %%F. Close any running instance and retry.
            goto :fail
        )
    )
)

REM 4. Install dependencies via located Python
echo Installing/verifying Python dependencies...
"%PYTHON_EXE%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] pip install failed.
    goto :fail
)

REM 5. Verify PyInstaller module is available
"%PYTHON_EXE%" -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo [ERROR] PyInstaller module is not available in "%PYTHON_EXE%".
    goto :fail
)

REM 6. Build single-file zero-console executable into distribution/
echo Running PyInstaller...
"%PYTHON_EXE%" -m PyInstaller --noconsole --onefile --distpath distribution --workpath build --name "GhostMailTray" --clean --collect-all customtkinter --add-data "cloudflare_worker.js;." main.py
if errorlevel 1 (
    echo [ERROR] PyInstaller build failed!
    goto :fail
)

if not exist "distribution\GhostMailTray.exe" (
    echo [ERROR] Expected output distribution\GhostMailTray.exe was not produced.
    goto :fail
)

REM 7. Copy TempEmailApp.exe and dist/ sync cleanly
copy /Y "distribution\GhostMailTray.exe" "distribution\TempEmailApp.exe" >nul
if errorlevel 1 (
    echo [ERROR] Failed to copy distribution\TempEmailApp.exe.
    goto :fail
)
if not exist "dist" mkdir "dist"
copy /Y "distribution\GhostMailTray.exe" "dist\GhostMailTray.exe" >nul
if errorlevel 1 (
    echo [ERROR] Failed to copy dist\GhostMailTray.exe.
    goto :fail
)

echo ========================================================
echo Build Complete! Fresh executables generated:
"%PYTHON_EXE%" -c "import os, sys, time, datetime; p='distribution/GhostMailTray.exe'; st=os.stat(p); age=time.time()-st.st_mtime; ts=datetime.datetime.fromtimestamp(st.st_mtime).strftime('%%Y-%%m-%%d %%H:%%M:%%S'); print(f'  - distribution\\GhostMailTray.exe ({st.st_size:,} bytes, {ts})'); sys.exit(0 if age < 600 else 1)"
if errorlevel 1 (
    echo [ERROR] Executable timestamp check failed - binary appears stale!
    goto :fail
)
echo   - distribution\TempEmailApp.exe
echo   - dist\GhostMailTray.exe
echo ========================================================
if "%NO_PAUSE%"=="0" pause
exit /b 0

:fail
echo ========================================================
echo BUILD FAILED! No valid executable was generated.
echo ========================================================
if "%NO_PAUSE%"=="0" pause
exit /b 1
