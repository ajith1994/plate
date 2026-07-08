@echo off
rem Restarts the Plate server hidden: stop whatever listens on the port,
rem then launch start_server_hidden.vbs again. Handy after a git pull.
set PORT=8765

for /f "tokens=5" %%p in ('netstat -aon ^| findstr ":%PORT%" ^| findstr "LISTENING"') do (
    echo Stopping Plate server, PID %%p ...
    taskkill /pid %%p /f
)
timeout /t 2 /nobreak >nul
echo Starting Plate server hidden...
wscript "%~dp0start_server_hidden.vbs"
echo Done. Give it a few seconds, then check http://localhost:%PORT%
pause
