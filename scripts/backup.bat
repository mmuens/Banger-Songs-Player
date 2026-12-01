@echo off
rem Sichert Datenbank, Songs und Konfiguration nach backups\ (oder BSP_BACKUP_DIR).
cd /d "%~dp0.."
".venv\Scripts\python.exe" -m src.server.backup %*
pause
