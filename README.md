# Banger Songs Player

Desktop-Musikplayer, der ausschließlich über einen **Discord-Sprachkanal** abspielt. Songs kommen aus
**Suno-Links**, **direkten Audio-URLs** oder **lokalen MP4-Dateien**. Der PC dient nur als Steuerung
und als Lieferant der Audioquellen; lokal wird nichts ausgegeben.

---

## Schnellstart

1. `scripts\setup.bat` doppelklicken. Das Skript
   - sucht Python 3.10–3.14 (bietet sonst die Installation über winget an),
   - legt `.venv` an und installiert alle Pakete,
   - prüft FFmpeg und bietet `winget install Gyan.FFmpeg` an,
   - legt `.env` an, führt die Tests aus und erstellt auf Wunsch eine Desktop-Verknüpfung.
2. Discord-Bot einrichten (Abschnitt unten) und das Token in der App unter **Einstellungen**
   (Zahnrad) speichern.
3. `start.bat` starten, **Bot verbinden**, Server und Sprachkanal wählen, **Beitreten**.
4. **Song hinzufügen** → URL einfügen oder MP4 wählen → doppelklicken zum Abspielen.

Zur Fehlersuche gibt es `scripts\start-debug.bat` (mit Konsole). Die Logs liegen in `logs\app.log`
und `logs\engine.log`.

---

## Discord-Bot einrichten

1. <https://discord.com/developers/applications> → **New Application** → Name vergeben.
2. Links **Bot** → **Reset Token** → Token kopieren. Das Token ist ein Passwort: nicht weitergeben.
3. Unter *Privileged Gateway Intents* muss **nichts** aktiviert werden. Der Bot verwendet nur die
   Standard-Intents `guilds` und `voice_states`.
4. Token in der App unter **Einstellungen → Token speichern** eintragen. Es landet in der
   **Windows-Anmeldeinformationsverwaltung** (über `keyring`), nicht in der Datenbank, nicht im
   Quellcode und nicht in Logs. Alternativ geht `DISCORD_BOT_TOKEN=` in der lokalen `.env`.
5. Bot einladen: In den Einstellungen **Einladungslink kopieren**, im Browser öffnen, Server wählen.
   Der Link fordert genau diese Berechtigungen an (Wert `36701184`):

   | Berechtigung | Zweck |
   |---|---|
   | View Channel | Sprachkanäle sehen |
   | Connect | Sprachkanal betreten |
   | Speak | Audio senden |
   | Use Voice Activity | ohne sie ist der Bot in Kanälen mit Push-to-Talk-Pflicht stumm |

   Manuell: `https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=36701184`
6. Hat der Bot in einem Kanal nicht die nötigen Rechte (z. B. durch Kanal-Overrides), zeigt die App den
   Kanal mit ⛔ an und nennt die fehlende Berechtigung im Tooltip.

Der Bot ist ein regulärer Bot-Account über die offizielle Bot-API. Es gibt keine Selfbots, keine
Steuerung von Benutzerkonten und keine inoffiziellen Endpunkte.

---

## Architektur

```
┌──────────────────────────── Desktop-Prozess (PySide6) ────────────────────────────┐
│  MainWindow ── LibraryPanel / PlaylistPanel / PlayerBar / DiscordPanel             │
│     │                                                                              │
│     ├─ LibraryService ── SQLite (data\library.db)                                  │
│     │      └─ SourceRegistry ── SunoSource │ DirectUrlSource │ LocalFileSource     │
│     │                              (Import/Prüfung im Worker-Thread, ffprobe)      │
│     └─ EngineClient ── QProcess (startet Engine) + QTcpSocket (JSON-Lines)         │
└────────────────────────────────────────┬───────────────────────────────────────────┘
                                         │ 127.0.0.1, Sitzungsgeheimnis
┌────────────────────────── Audio-Engine-Prozess (asyncio) ─────────────────────────┐
│  EngineServer (IPC) → EngineService (Queue, Zustand, Auto-Weiter, Fehler)          │
│                         ├─ SourceRegistry.resolve()  (frischer Audio-Link je Song) │
│                         └─ DiscordBackend (discord.py 2.7+, DAVE)                  │
│                               FFmpeg → PCM 48 kHz/Stereo → Opus → Sprachkanal      │
└────────────────────────────────────────────────────────────────────────────────────┘
```

### Entscheidungen und Begründungen

- **Zwei Prozesse (Oberfläche und Engine).** discord.py braucht eine eigene asyncio-Schleife, Qt hat
  seine eigene Ereignisschleife. Getrennte Prozesse halten die Oberfläche flüssig, und ein Absturz der
  Audioverarbeitung reißt die Oberfläche nicht mit. Die Oberfläche startet die Engine automatisch,
  startet sie nach einem Absturz neu (bis zu 3× in 2 Minuten) und beendet sie beim Schließen. Endet die
  Oberfläche unerwartet, bemerkt die Engine das am geschlossenen stdin und beendet sich selbst.
- **Lokale Schnittstelle als JSON-Lines über TCP auf `127.0.0.1`.** Sie braucht keine Zusatzpakete,
  funktioniert unter Windows zuverlässig und lässt sich gut testen. Die Engine bindet nur an localhost,
  wählt einen freien Port und lässt nur Clients mit dem Sitzungsgeheimnis zu, das die Oberfläche beim
  Start per Umgebungsvariable übergibt. Jede Anfrage bekommt eine Antwort mit `ok`/`error`.
  Statusänderungen kommen als Ereignisse, die Position alle 0,5 s. Das Protokoll steht in
  `src/application/protocol.py`.
- **Die Engine hält die Warteschlange.** Der automatische Wechsel zum nächsten Song, Zufall und
  Wiederholung laufen deshalb ohne die Oberfläche. Die Oberfläche speichert die Wiedergabelisten in
  SQLite und schickt bei jeder Änderung die aktuelle Liste (`set_queue`).
- **Audio-Weg:** FFmpeg dekodiert nur den Audiostream (`-vn -sn -dn`) zu rohem PCM s16le, 48 kHz,
  Stereo. discord.py kodiert das mit libopus (C-Bibliothek, wenig CPU) in 20-ms-Frames und sendet es.
  Die Lautstärke wirkt per `PCMVolumeTransformer` nur auf diesen Datenstrom, die Systemlautstärke
  bleibt unverändert. Die Opus-Bitrate richtet sich nach der Bitrate des Sprachkanals. Es gibt im
  ganzen Programm keinen Ausgabepfad zu einem lokalen Audiogerät, und die Oberfläche nutzt kein
  QtMultimedia.
- **Seek** startet FFmpeg mit `-ss` an der Zielposition neu (schnelles Input-Seeking). Die Position
  ergibt sich exakt aus der Zahl gesendeter 20-ms-Frames.
- **Keine doppelte Wiedergabe:** Jede Wiedergabe trägt eine Generationsnummer. Vor jedem Start wird
  gestoppt, und Rückmeldungen veralteter Generationen werden verworfen.

---

## Audioquellen

Alle Quellen erfüllen denselben Vertrag (`src/sources/base.py`): `matches`, `inspect`
(validieren + Metadaten), `resolve` (abspielbare Eingabe direkt vor der Wiedergabe), `release`. Fehler
kommen als `SourceError` mit Code und verständlicher Meldung. Eine neue Plattform heißt: einen
Adapter schreiben und in `SourceRegistry` registrieren.

| Quelle | Erkennung | Hinweise |
|---|---|---|
| **Lokale Datei** | Pfad, Endung `.mp4 .m4a .mov .mp3 .wav .flac .ogg .opus .aac .webm .mkv` | ffprobe prüft die Audiospur. Videos ohne Ton und beschädigte Dateien werden beim Import abgelehnt. |
| **Direkte Audio-URL** | `http(s)`, Content-Type `audio/*`/`video/mp4` oder Audio-Endung | HTML-Seiten werden als „nicht unterstützt“ erkannt, 404/410 als abgelaufen. |
| **Suno** | `suno.com/song/<id>`, Kurzlinks `suno.com/s/<code>` | siehe unten |

**Suno – Stand 11/2026:** Seit Ende August 2026 sperrt Suno die öffentlichen MP3-Links
(`cdn1.suno.ai/<id>.mp3` → HTTP 403, nur noch signierte Links für angemeldete Nutzer). Der Adapter
erkennt Suno-Links und liest Titel/Künstler/Cover, das direkte Streamen scheitert aber mit einer
entsprechenden Meldung. Weg: Song in Suno herunterladen und als Datei importieren. Der folgende
Absatz beschreibt das ursprüngliche Verfahren, das greift, falls Suno öffentliche Links wieder zulässt.

**Suno (ursprüngliches Verfahren):** Suno bietet keine offizielle öffentliche API zum Abspielen. Für Songs, die der Urheber
öffentlich oder per Link geteilt hat, liefert die Songseite öffentliche Open-Graph-Metadaten (Titel,
Cover, Audio), und Sunos eigener Web-Player streamt dieselbe MP3 vom öffentlichen Suno-CDN. Genau
diese öffentlich ausgelieferte Datei nutzt der Adapter: ohne Login, ohne Cookies, ohne Umgehung von
Sperren. Die App speichert nur die Seiten-URL und ermittelt den Audio-Link vor jeder Wiedergabe neu.
Private, gelöschte oder noch nicht fertige Songs ergeben eine klare Fehlermeldung mit dem Angebot,
die in Suno heruntergeladene Datei lokal zu importieren. Die Seitenstruktur von Suno kann sich ändern;
dann greift ersatzweise der öffentliche CDN-Link, und erst danach erscheint eine Fehlermeldung.

**Rechtliches:** Nutze nur Inhalte, die du abspielen darfst, also deine eigenen Songs oder Songs,
deren Urheber sie öffentlich geteilt haben. Beachte die Nutzungsbedingungen von Suno und Discord.
Die App umgeht weder DRM noch Anmeldungen oder Download-Sperren.

---

## Bedienung

- **Bibliothek:** Suche, Sortierung per Spaltenkopf, Doppelklick spielt ab. Rechtsklick: abspielen,
  zur Wiedergabeliste, löschen. Dateien oder URLs lassen sich direkt ins Fenster ziehen.
- **Wiedergabelisten:** mehrere Listen (anlegen, umbenennen, löschen), Reihenfolge per Drag & Drop
  oder ▲▼, entfernen, leeren. Derselbe Song kann mehrfach vorkommen.
- **Player:** Play/Pause, Stopp, Weiter, Zurück (nach mehr als 3 s springt Zurück an den Songanfang),
  Seek per Klick oder Ziehen, Zufall, Wiederholung (aus → Liste → Song), Lautstärke 0–150 %.
  Tastatur: `Strg+Leertaste`, Medientasten, `Strg+N` für „Song hinzufügen“.
- **Nach einem Neustart** sind Bibliothek, Wiedergabelisten, aktive Liste, aktueller Song mit Position,
  Lautstärke, Zufall/Wiederholung, Fenstergröße und der zuletzt genutzte Server/Kanal wieder da.
  Auf Wunsch verbindet sich die App automatisch und betritt den letzten Kanal (Einstellungen).

---

## Bot spielt, aber man hört nichts

1. Leuchtet beim Abspielen ein **grüner Ring** um das Bild des Bots? Wenn ja, sendet er Audio.
   Dann im Discord-Client Rechtsklick auf den Bot → **Benutzerlautstärke** prüfen und sicherstellen,
   dass er nicht **stummgeschaltet** ist (auch nicht serverseitig).
2. Kein grüner Ring: Der Bot braucht im Kanal **Sprachaktivierung verwenden** (Use Voice Activity),
   sonst ist er bei Push-to-Talk-Pflicht stumm. Die App zeigt solche Kanäle mit ⚠ an.
3. Steht in `logs\engine.log` `DAVE bereit=False`, ist die Ende-zu-Ende-Verschlüsselung nicht aktiv, und
   Discord verwirft das Audio. Häufigste Ursache: eine unpassende `davey`-Version. Abhilfe:
   App schließen, `scripts\update-packages.bat` ausführen.
4. In `logs\engine.log` steht drei Sekunden nach dem Start eine Zeile `Diagnose: … Audio-Frames
   gesendet`. Bei 0 Frames liefert FFmpeg keine Daten; FFmpeg-Meldungen stehen dann in `logs\app.log`.

## Songs per Discord-DM schicken (DM-Downloader)

Schick dem Bot eine **Privatnachricht mit MP3- oder MP4-Anhängen**. Er lädt sie automatisch in den
Songs-Ordner `D:\Banger Songs Player\songs`, meldet das Ergebnis per DM zurück, und die Songs erscheinen
sofort in der Bibliothek des Players. Mehrere Anhänge pro Nachricht gehen; jede Datei wird einzeln
behandelt, eine ungültige Datei verhindert die anderen nicht.

**Einrichten**
1. Eigene Discord-User-ID kopieren: Discord → Einstellungen → Erweitert → **Entwicklermodus** an, dann
   Rechtsklick auf deinen Namen → **Benutzer-ID kopieren**.
2. In der Datei `.env` im Projektordner eintragen (mehrere IDs mit Komma trennen):
   `BSP_DM_ALLOWED_USER_IDS=123456789012345678`
   Die Allowlist wird bei jeder Nachricht neu gelesen; ein Neustart ist nicht nötig.
3. Den Bot einmal neu verbinden (App neu starten), damit er DMs empfängt.

**Discord Developer Portal:** Keine Änderung nötig. Der Bot nutzt zusätzlich den nicht-privilegierten
Intent `dm_messages`. Der privilegierte *Message Content Intent* wird **nicht** gebraucht, weil Inhalte
und Anhänge von DMs an den Bot davon ausgenommen sind. Du kannst dem Bot nur schreiben, wenn ihr einen
gemeinsamen Server habt (Rechtsklick auf den Bot → Nachricht).

**Regeln**
| | |
|---|---|
| Formate | nur `.mp3` und `.mp4` (Groß-/Kleinschreibung egal); WAV, FLAC, ZIP, EXE usw. werden abgelehnt |
| Prüfung | Endung, MIME-Typ von Discord, Größe, Dateisignatur (ID3/MPEG-Frame bzw. `ftyp`), Vollständigkeit, ffprobe (Audiospur vorhanden, nicht beschädigt) |
| Größe | `BSP_DM_MAX_FILE_MB` (Standard 100 MB); Prüfung vor und während des Downloads |
| Absender | nur 1:1-DMs von freigeschalteten User-IDs; Server-Channels, Gruppen-DMs und Bots lösen nichts aus |
| Dateinamen | Originalname, bereinigt (Windows-verbotene Zeichen, Pfadteile, `..`, reservierte Namen wie `CON`, max. 150 Zeichen); vorhandene Dateien werden nie überschrieben, stattdessen `song (1).mp3`, `song (2).mp3` … |
| Speichern | streamend in eine versteckte `.bsp-download-….part`-Datei im Songs-Ordner, erst nach erfolgreicher Prüfung atomar umbenannt; bei Fehler/Zeitlimit wird sie gelöscht |
| Parallelität | höchstens `BSP_DM_MAX_CONCURRENT` (Standard 2) Downloads gleichzeitig; die Wiedergabe läuft ungestört weiter |

Dateien, die du direkt in den Songs-Ordner kopierst, übernimmt der Player beim nächsten Start ebenfalls
automatisch in die Bibliothek.

**Erster Test:** App starten, Bot verbinden. In Discord dem Bot per DM eine MP3 schicken. Er antwortet mit
„✅ 1 Datei erfolgreich heruntergeladen und gespeichert“, und der Song steht in der Bibliothek. Zum
Gegentest eine `.wav` schicken (Ablehnung) und von einem nicht freigeschalteten Account schreiben
(„Du bist nicht berechtigt …“). Details stehen in `logs\engine.log`.

## Fehlerbehandlung

| Situation | Verhalten |
|---|---|
| Ungültiges Token | Meldung mit Hinweis, neues Token zu erzeugen |
| Fehlende Berechtigungen | Kanal mit ⛔ markiert, Beitritt verweigert mit Nennung der Berechtigung |
| Discord-Gateway getrennt | Status „Verbindung unterbrochen“, discord.py verbindet automatisch neu |
| Bot aus dem Kanal geworfen / Verbindung weg | Wiedergabe „unterbrochen“, bis zu 4 Wiederverbindungen (2/5/10/20 s), danach Fortsetzung an derselben Position |
| URL abgelaufen / privat / Webseite | verständliche Meldung, Angebot zum lokalen Import |
| Datei beschädigt / ohne Audiospur | Ablehnung beim Import; zur Laufzeit wird der Song übersprungen |
| Alle Songs nicht abspielbar | Stopp statt Endlosschleife |
| FFmpeg fehlt | Hinweis in Seitenleiste und Einstellungen |
| Engine-Absturz | automatischer Neustart, Warteschlange wird neu übertragen |
| Datenbankfehler | Meldung in der Statusleiste, App läuft weiter |

---

## Sicherheit

- Token nur in der Windows-Anmeldeinformationsverwaltung oder in `.env`, nie in Datenbank, Code oder
  Log. Ein Log-Filter maskiert zusätzlich alles, was wie ein Token aussieht. Die Datenbank lehnt
  Einstellungsschlüssel mit „token“ ab.
- Kein offener Netzwerkport nach außen: Die IPC lauscht nur auf `127.0.0.1` und verlangt das
  Sitzungsgeheimnis.
- FFmpeg/ffprobe laufen nur mit Argumentlisten (nie über eine Shell). `-protocol_whitelist` erlaubt
  nur `file` bzw. `http(s)/tcp/tls`.
- URLs: nur `http(s)`, keine eingebetteten Zugangsdaten, keine lokalen/privaten Netzadressen (auch
  nicht nach Weiterleitungen; freischaltbar mit `BSP_ALLOW_PRIVATE_URLS=1`), Größenlimits für Antworten.
- Heruntergeladen werden nur Vorschaubilder (max. 3 MB, nur Bildtypen). Nichts Heruntergeladenes wird
  ausgeführt.

---

## Projektstruktur

```
app.py                     Startpunkt der Desktop-App
start.bat                  Start ohne Konsole
scripts\setup.bat/.ps1     Einrichtung (venv, Pakete, FFmpeg, Verknüpfung)
scripts\start-debug.bat    Start mit Konsole
scripts\run-tests.bat      Tests ausführen
src\config\                Pfade, .env, Token-Ablage, Logging mit Maskierung
src\library\               Datenmodell + SQLite (automatisch angelegt, versioniert)
src\sources\               Quellenvertrag, Adapter (lokal, URL, Suno), sichere HTTP-Hilfen
src\audio\                 FFmpeg-/ffprobe-Aufrufe, Audioformat
src\application\           Warteschlange, IPC-Protokoll, Bibliotheksdienst
src\engine\                Engine-Prozess: Service, IPC-Server, Backend-Schnittstelle
src\discord_bot\           discord.py-Backend, Audioquelle mit Positionszählung
src\dm_downloader\         DM-Downloader: Prüfung, Download, sichere Ablage im Songs-Ordner
src\ui\                    PySide6-Oberfläche
tests\                     pytest-Suite (u. a. echte FFmpeg-Pipeline mit MP4 und HTTP)
assets\                    App-Icon
songs\                     Songs-Ordner (DM-Downloads, automatische Übernahme in die Bibliothek)
data\, logs\               werden zur Laufzeit angelegt
```

## Tests

`scripts\run-tests.bat` oder `.venv\Scripts\python -m pytest`. Die Suite prüft Datenbank,
Warteschlangenlogik, URL-Validierung, alle Quellenadapter (Suno mit simulierten Antworten), die
komplette Engine-Steuerung mit einem simulierten Discord-Backend, die IPC-Authentifizierung und die
echte FFmpeg-Konvertierung (MP4 und HTTP-Stream → 48-kHz-PCM, Seek).

## Bekannte Einschränkungen

- Stage-Kanäle werden nicht angeboten, nur normale Sprachkanäle.
- Es kann immer nur ein Sprachkanal gleichzeitig bespielt werden.
- Seek bei Remote-Streams setzt voraus, dass der Server Range-Anfragen unterstützt (Suno-CDN: ja).
- Der Suno-Adapter hängt von öffentlich zugänglichen Seiten ab. Ändert Suno das, bleibt der
  lokale Import als Weg.

Icons: Pfade aus Google Material Icons (Apache License 2.0).
