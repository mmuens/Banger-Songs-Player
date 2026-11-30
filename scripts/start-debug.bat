@echo off
rem Startet die Anwendung mit sichtbarer Konsole (Logausgabe von Oberflaeche und Engine).
cd /d "%~dp0.."
".venv\Scripts\python.exe" app.py
pause
