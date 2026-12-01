# Erstellt ein ZIP fuer Freunde (nur Programmcode - ohne Datenbank, Songs, Logs, .env und Token).
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$out = Join-Path $Root "Banger-Songs-Player-Client.zip"
$tmp = Join-Path $env:TEMP ("bsp-client-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
$exclude = @(".venv", "data", "songs", "logs", "backups", "tools", ".pytest_cache", "__pycache__", ".git")
Get-ChildItem -Path $Root -Force | Where-Object { $exclude -notcontains $_.Name -and $_.Name -ne ".env" -and $_.Extension -ne ".zip" } |
    ForEach-Object { Copy-Item $_.FullName -Destination $tmp -Recurse -Force }
Get-ChildItem -Path $tmp -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
if (Test-Path $out) { Remove-Item $out }
Compress-Archive -Path (Join-Path $tmp "*") -DestinationPath $out
Remove-Item $tmp -Recurse -Force
Write-Host "Client-Paket erstellt: $out" -ForegroundColor Green
Write-Host "Freunde entpacken es, fuehren scripts\setup.bat aus (Frage 'Server?' mit n beantworten) und starten start.bat."
