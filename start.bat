@echo off
setlocal EnableExtensions

REM ============================================================================
REM  Mobile Laptop Access - simple cmd.exe launcher
REM
REM  start.ps1 is the preferred launcher (named -Pin/-Quality/... params,
REM  richer checks). Use this one if you can't/don't want to run PowerShell
REM  scripts on this machine.
REM
REM  Must run under native Windows Python (python.exe), not WSL - mss/pynput
REM  need to talk directly to the real Windows desktop.
REM
REM  USAGE
REM    start.bat --pin 1234
REM    start.bat --pin 1234 --quality 60 --fps 20 --width 1024
REM
REM  All flags are passed straight through to server\server.py (%*). Valid
REM  flags: --host --port --pin --quality --fps --width --monitor --chrome
REM  --terminal --claude --clipboard-read
REM ============================================================================

cd /d "%~dp0"

set "PY="
set "PYARGS="

REM --- Prefer the "py" launcher (registered by the python.org installer)
REM     with -3, which unambiguously selects a native Windows Python 3.
py -3 --version >nul 2>nul
if not errorlevel 1 (
    set "PY=py"
    set "PYARGS=-3"
    goto :havepython
)

REM --- Fall back to a plain "python" on PATH.
python --version >nul 2>nul
if not errorlevel 1 (
    set "PY=python"
    goto :havepython
)

echo.
echo [ERROR] Python was not found on this machine.
echo Install it from https://www.python.org/downloads/windows/
echo and make sure "Add python.exe to PATH" is checked during setup.
echo Then close this window, open a NEW Command Prompt, and try again.
echo.
exit /b 1

:havepython
echo Using: %PY% %PYARGS%

if not exist "server\requirements.txt" (
    echo [ERROR] server\requirements.txt not found. Run this from the repo root.
    exit /b 1
)

echo.
echo Installing dependencies from server\requirements.txt ...
%PY% %PYARGS% -m pip install --user -r "server\requirements.txt"
if errorlevel 1 (
    echo.
    echo [ERROR] pip install failed - see output above.
    exit /b 1
)

echo.
echo ============================================================================
echo  Find this laptop's IPv4 address below (under your Wi-Fi/Ethernet adapter),
echo  then on your phone (same Wi-Fi) open:   http://THAT_IP:8765
echo ============================================================================
ipconfig | findstr /R /C:"IPv4"
echo.

echo %*| findstr /C:"--pin" >nul
if errorlevel 1 (
    echo.
    echo *** WARNING: no --pin given - server will start WITHOUT a PIN.        ***
    echo *** Anyone who can reach this port gets full control of this laptop.  ***
    echo *** Stop this now (Ctrl+C) and re-run as:  start.bat --pin 1234       ***
    echo.
)

echo Starting server... (Ctrl+C to stop)
echo.
%PY% %PYARGS% server\server.py %*

endlocal
