# Banger Songs Player – Einrichtung
# Aufruf: Doppelklick auf scripts\setup.bat  (oder: powershell -ExecutionPolicy Bypass -File scripts\setup.ps1)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
Write-Host ""
Write-Host "=== Banger Songs Player – Einrichtung ===" -ForegroundColor Magenta
Write-Host "Projektordner: $Root"

# ---------------------------------------------------------------- Python finden
function Test-Python($cmd, $cmdArgs) {
    try {
        $v = & $cmd @cmdArgs -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $v) {
            $parts = $v.Trim().Split(".")
            $major = [int]$parts[0]; $minor = [int]$parts[1]
            if ($major -eq 3 -and $minor -ge 10 -and $minor -le 14) { return $v.Trim() }
        }
    } catch {}
    return $null
}

$python = $null; $pyArgs = @()
foreach ($ver in @("-3.13", "-3.12", "-3.14", "-3.11", "-3.10")) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $found = Test-Python "py" @($ver)
        if ($found) { $python = "py"; $pyArgs = @($ver); break }
    }
}
if (-not $python -and (Get-Command python -ErrorAction SilentlyContinue)) {
    if (Test-Python "python" @()) { $python = "python" }
}
if (-not $python) {
    Write-Host "Python 3.10 – 3.14 wurde nicht gefunden." -ForegroundColor Red
    $ans = Read-Host "Python 3.13 jetzt mit winget installieren? (j/n)"
    if ($ans -match "^[jJyY]") {
        winget install --id Python.Python.3.13 -e --accept-source-agreements --accept-package-agreements
        Write-Host "Bitte dieses Skript nach der Installation erneut starten." -ForegroundColor Yellow
    }
    exit 1
}
Write-Host "Python gefunden: $python $pyArgs" -ForegroundColor Green

# ------------------------------------------------------------- virtuelle Umgebung
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Erstelle virtuelle Umgebung (.venv) ..."
    & $python @pyArgs -m venv .venv
}
$venvPy = Join-Path $Root ".venv\Scripts\python.exe"
Write-Host "Installiere Pakete ..."
& $venvPy -m pip install --upgrade pip --disable-pip-version-check | Out-Null
& $venvPy -m pip install -r requirements-dev.txt --disable-pip-version-check
if ($LASTEXITCODE -ne 0) { Write-Host "Paketinstallation fehlgeschlagen." -ForegroundColor Red; exit 1 }

# --------------------------------------------------------------- Server oder Client?
$isServer = $true
$ans = Read-Host "Ist dieser PC der SERVER (hier laeuft der Discord-Bot)? (j = Server, n = nur Client fuer Freunde)"
if ($ans -match "^[nN]") { $isServer = $false }

# ------------------------------------------------------------------------ FFmpeg
$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
if ($isServer -and -not $ffmpeg -and -not (Test-Path "tools\ffmpeg\bin\ffmpeg.exe")) {
    Write-Host "FFmpeg wurde nicht gefunden (wird für die Audiokonvertierung benötigt)." -ForegroundColor Yellow
    $ans = Read-Host "FFmpeg jetzt mit winget installieren? (j/n)"
    if ($ans -match "^[jJyY]") {
        winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                    [System.Environment]::GetEnvironmentVariable("Path", "User")
    } else {
        Write-Host "Alternativ: FFmpeg-Build nach tools\ffmpeg\ entpacken (tools\ffmpeg\bin\ffmpeg.exe)."
    }
} elseif ($isServer) {
    Write-Host "FFmpeg gefunden." -ForegroundColor Green
}

# --------------------------------------------------------------------------- .env
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host ".env aus .env.example angelegt."
}

# ------------------------------------------------------------------- Selbsttest
Write-Host "Prüfe Installation ..."
& $venvPy -m discord --version
& $venvPy -m pytest -q
if ($LASTEXITCODE -ne 0) { Write-Host "Einige Tests sind fehlgeschlagen (Details oben)." -ForegroundColor Yellow }

# ----------------------------------------------------------- Desktop-Verknüpfung
$ans = Read-Host "Verknüpfung auf dem Desktop anlegen? (j/n)"
if ($ans -match "^[jJyY]") {
    $shell = New-Object -ComObject WScript.Shell
    $lnk = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath("Desktop")) "Banger Songs Player.lnk"))
    $lnk.TargetPath = Join-Path $Root ".venv\Scripts\pythonw.exe"
    $lnk.Arguments = "`"$(Join-Path $Root 'app.py')`""
    $lnk.WorkingDirectory = $Root
    $lnk.Description = "Banger Songs Player"
    $lnk.Save()
    Write-Host "Verknüpfung erstellt." -ForegroundColor Green
}

# --------------------------------------------------- Server-Autostart (nur Server-PC)
if ($isServer) {
    $ans = Read-Host "Server automatisch beim Windows-Start starten (unsichtbar im Hintergrund)? (j/n)"
    if ($ans -match "^[jJyY]") {
        $shell = New-Object -ComObject WScript.Shell
        $lnk = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath("Startup")) "Banger Songs Player Server.lnk"))
        $lnk.TargetPath = Join-Path $Root ".venv\Scripts\pythonw.exe"
        $lnk.Arguments = "-m src.server"
        $lnk.WorkingDirectory = $Root
        $lnk.Description = "Banger Songs Player - zentraler Server"
        $lnk.Save()
        Write-Host "Autostart eingerichtet." -ForegroundColor Green
    }
    Write-Host ""
    Write-Host "Hinweis: Beim ersten Serverstart fragt die Windows-Firewall nach dem Netzwerkzugriff." -ForegroundColor Yellow
    Write-Host "Nur 'Private Netzwerke' erlauben (Heimnetz/Tailscale), NICHT 'Oeffentliche Netzwerke'." -ForegroundColor Yellow
}

Write-Host ""
if ($isServer) {
    Write-Host "Fertig! Start mit: start.bat  ->  'Dieser PC ist der Server' waehlen und Admin-Konto anlegen." -ForegroundColor Green
} else {
    Write-Host "Fertig! Start mit: start.bat  ->  'Mit dem Server verbinden' waehlen und die Adresse eintragen." -ForegroundColor Green
}
