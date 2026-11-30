@echo off
rem Aktualisiert die Python-Pakete gemaess requirements.txt (z. B. passende davey-Version).
cd /d "%~dp0.."
".venv\Scripts\python.exe" -m pip install -r requirements-dev.txt --disable-pip-version-check
".venv\Scripts\python.exe" -c "import davey, discord; print('discord.py', discord.__version__, '/ davey', davey.__version__)"
pause
