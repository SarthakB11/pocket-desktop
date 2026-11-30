@echo off
rem pd-notify: run a command, then send one generic "finished" notification.
rem   pd-notify.cmd make build        (set PD_LABEL=nightly for a label)
rem The message holds only status, exit code, duration and the optional label.
rem It never includes the command line, paths, environment values or output.
rem NTFY_URL set: post straight to it. Otherwise post to the local server /notify.
rem A failed notification never changes the exit code of the wrapped command.
setlocal EnableExtensions
if "%~1"=="" (
  echo usage: pd-notify COMMAND [ARGS...] 1>&2
  exit /b 2
)
set "PD_T0="
for /f %%t in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set "PD_T0=%%t"

%*
set "PD_RC=%ERRORLEVEL%"

set "PD_T1="
for /f %%t in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set "PD_T1=%%t"
set /a PD_SECS=0
if defined PD_T0 if defined PD_T1 set /a PD_SECS=PD_T1-PD_T0
set /a PD_MIN=PD_SECS/60
set /a PD_SEC=PD_SECS%%60

set "PD_STATUS=Done"
if not "%PD_RC%"=="0" set "PD_STATUS=Failed"
set "PD_LABELTXT="
if defined PD_LABEL set "PD_LABELTXT=%PD_LABEL:~0,40%: "
set "PD_MSG=%PD_LABELTXT%%PD_STATUS%: exit %PD_RC% in %PD_MIN%m %PD_SEC%s"
set "PD_MSG=%PD_MSG:"=%"

where curl.exe >nul 2>&1
if errorlevel 1 goto :done
if defined NTFY_URL (
  (echo url = "%NTFY_URL%") | curl.exe -sS -K - -o NUL --connect-timeout 3 -m 5 --data-raw "%PD_MSG%" >nul 2>&1
) else (
  if not defined PD_PORT set "PD_PORT=8765"
  curl.exe -sS -o NUL --connect-timeout 3 -m 5 -H "X-Notify: 1" --data-raw "%PD_MSG%" "http://127.0.0.1:%PD_PORT%/notify" >nul 2>&1
)
:done
exit /b %PD_RC%
