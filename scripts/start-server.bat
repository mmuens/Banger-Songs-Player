@echo off
rem Startet den zentralen Server mit sichtbarer Konsole (Logausgabe). Beenden mit Strg+C.
cd /d "%~dp0.."
".venv\Scripts\python.exe" -m src.server
pause
