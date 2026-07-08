@echo off
rem Starts the Plate server. Works from any clone location:
rem %~dp0 = the folder this script lives in; ".." = the repo root.
cd /d "%~dp0.."
call .venv\Scripts\activate.bat
cd server
python main.py
pause
