@echo off
rem pd-notify: run a command, then send one generic "finished" notification.
rem   pd-notify.cmd make build        (set PD_LABEL=nightly for a label)
rem The message holds only status, exit code, duration and the optional label.
rem It never includes the command line, paths, environment values or output.
rem NTFY_URL set: post straight to it. Otherwise post to the local server /notify.
rem A failed notification never changes the exit code of the wrapped command.
rem   pd-notify.cmd --say "Claude needs you"   sends one fixed text (40 bytes at most,
rem   no control or bidi characters), runs nothing, never reads stdin, and sends the same
rem   text once per PD_COOLDOWN seconds (default 60, 0 disables). Errors exit 1, never 2:
rem   a hook that exits 2 can block an agent. The text is operator-written; avoid quotes.
setlocal EnableExtensions
if /i "%~1"=="--say" goto :say
if "%~1"=="" (
  echo usage: pd-notify COMMAND [ARGS...] 1>&2
  exit /b 2
)
set "PD_T0="
for /f %%t in ('powershell -NoProfile -Command "[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()"') do set "PD_T0=%%t"

rem A wrapped batch file (npm.cmd, npx.cmd) must be started with call or it never returns here
rem and no notification is sent. call re-parses % and ^ in arguments, so use it only for them.
set "PD_CALL="
set "PD_DONE="
if /i "%~x1"==".cmd" set "PD_CALL=1"
if /i "%~x1"==".bat" set "PD_CALL=1"
if not defined PD_CALL for /f "delims=" %%p in ('where "%~1" 2^>nul') do if not defined PD_DONE (
  if /i "%%~xp"==".exe" set "PD_DONE=1"
  if /i "%%~xp"==".com" set "PD_DONE=1"
  if /i "%%~xp"==".bat" set "PD_DONE=1" & set "PD_CALL=1"
  if /i "%%~xp"==".cmd" set "PD_DONE=1" & set "PD_CALL=1"
)
if defined PD_CALL (call %*) else (%*)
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

:say
if "%~2"=="" goto :say_usage
if not "%~3"=="" goto :say_usage
set "PD_SAY_TEXT=%~2"
set "PD_SAY_ACT="
set "PD_STAMP="
set "PD_NOW="
for /f "usebackq tokens=1,2,3 delims=|" %%a in (`powershell -NoProfile -Command "$t=$env:PD_SAY_TEXT; if($t.Length -eq 0 -or [Text.Encoding]::UTF8.GetByteCount($t) -gt 40 -or $t -match '[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]'){'BAD'; exit}; $c=60; if($env:PD_COOLDOWN -match '^\d+$'){$c=[int]$env:PD_COOLDOWN}; $h=[BitConverter]::ToString([Security.Cryptography.SHA1]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($t))).Replace('-',''); $f=Join-Path $env:TEMP ('pd-notify-say-'+$h); $n=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); if($c -gt 0 -and (Test-Path -LiteralPath $f)){$l=0; [void][int64]::TryParse((Get-Content -LiteralPath $f -TotalCount 1),[ref]$l); if($n-$l -lt $c){'SKIP'; exit}}; 'SEND|'+$f+'|'+$n"`) do (
  set "PD_SAY_ACT=%%a"
  set "PD_STAMP=%%b"
  set "PD_NOW=%%c"
)
if "%PD_SAY_ACT%"=="BAD" (
  echo pd-notify --say: text is empty, longer than 40 bytes, or has control or bidi characters 1>&2
  exit /b 1
)
if not "%PD_SAY_ACT%"=="SEND" exit /b 0
where curl.exe >nul 2>&1
if errorlevel 1 exit /b 0
if defined NTFY_URL (
  (echo url = "%NTFY_URL%") | curl.exe -sS -f -K - -o NUL --connect-timeout 3 -m 5 --data-raw "%PD_SAY_TEXT%" >nul 2>&1
) else (
  if not defined PD_PORT set "PD_PORT=8765"
  curl.exe -sS -f -o NUL --connect-timeout 3 -m 5 -H "X-Notify: 1" --data-raw "%PD_SAY_TEXT%" "http://127.0.0.1:%PD_PORT%/notify" >nul 2>&1 <nul
)
rem Remember the send only if it worked, so a dead ntfy does not mute the next real one.
if errorlevel 1 exit /b 0
powershell -NoProfile -Command "Set-Content -LiteralPath $env:PD_STAMP -Value $env:PD_NOW" >nul 2>&1
exit /b 0

:say_usage
echo pd-notify --say: usage: pd-notify --say TEXT 1>&2
exit /b 1
