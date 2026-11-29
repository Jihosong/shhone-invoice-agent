@echo off
rem scripts\agent_ctl.bat start^|stop^|restart^|status
rem   stop    : stop request (data\agent.stop) -> wait 5s -> schtasks /End -> force kill if still alive
rem   start   : schtasks /Run ShhoneInvoiceAgent
rem   restart : stop (reason "restart" in data\agent.stop: logged as planned daily restart, not counted
rem             by the restart-storm check) + start. Task ShhoneInvoiceAgent-DailyRestart runs this at 06:00
rem   status  : lock PID alive?, task state, next daily restart (registered?), last line of logs\agent.log,
rem             today's outbox file count
setlocal
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
set PY=python
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
if "%~1"=="" (
  echo usage: scripts\agent_ctl.bat start^|stop^|restart^|status
  exit /b 2
)
"%PY%" ops.py ctl %1
set RC=%ERRORLEVEL%
endlocal & exit /b %RC%
