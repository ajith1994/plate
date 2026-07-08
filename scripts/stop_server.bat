@echo off
rem Stops the Plate server, even when it runs hidden (started by
rem start_server_hidden.vbs). Finds the process LISTENING on the server
rem port and stops only that one — other Python programs are untouched.
rem If you changed server.port in server\config.yaml, change it here too.
set PORT=8765

for /f "tokens=5" %%p in ('netstat -aon ^| findstr ":%PORT%" ^| findstr "LISTENING"') do (
    echo Stopping Plate server, PID %%p ...
    taskkill /pid %%p /f
    goto :done
)
echo No Plate server found listening on port %PORT%.

:done
pause
