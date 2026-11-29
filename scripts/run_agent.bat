@echo off
rem shhone-invoice-agent launcher (Task Scheduler "ShhoneInvoiceAgent" runs this at logon).
rem  - cd to repo, activate .venv if present, run "python agent.py run"
rem  - stdout/stderr appended to logs\run_stdout.log (moved to .1 when over 10MB, checked at each (re)start)
rem  - exit 0 (stopped by agent_ctl stop), 2 (already running) or 3 (mass re-quote guard: a person
rem    must check the sheet first) -> quit
rem  - any other exit (crash) -> wait 60s and start again
rem    (Task Scheduler "restart on failure" does not fire on a non-zero exit code, so the loop is here)
setlocal
cd /d "%~dp0.."
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
set PYTHONIOENCODING=utf-8
if not exist logs mkdir logs
title ShhoneInvoiceAgent

:loop
python ops.py rotate logs\run_stdout.log 10485760
echo [%date% %time%] run_agent.bat: start>> logs\run_stdout.log
echo [%date% %time%] agent starting (output -^> logs\run_stdout.log, details -^> logs\agent.log)
python agent.py run >> logs\run_stdout.log 2>&1
set RC=%ERRORLEVEL%
echo [%date% %time%] run_agent.bat: exit code %RC%>> logs\run_stdout.log
echo [%date% %time%] agent exited with code %RC%
if "%RC%"=="0" goto end
if "%RC%"=="2" goto end
if "%RC%"=="3" goto end
echo restarting in 60 seconds... (scripts\agent_ctl.bat stop to quit)
timeout /t 60 /nobreak >nul
goto loop

:end
endlocal
exit /b %RC%
