@echo off
rem Starts the Plate tray client. Works from any clone location.
cd /d "%~dp0.."
call .venv\Scripts\activate.bat
cd client
python main.py
pause
