@echo off
rem scripts\desktop_run.bat <agent.py args...>
rem   Run "python agent.py <args>" in the logged-on desktop session even from SSH (session without a screen):
rem   creates a one-time scheduled task (/IT), runs it, streams its output, prints the exit code, deletes the task.
rem   Example: scripts\desktop_run.bat gyeongri print-pending
setlocal
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
set PY=python
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
"%PY%" desktop_run.py %*
set RC=%ERRORLEVEL%
endlocal & exit /b %RC%
