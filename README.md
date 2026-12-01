# Banger Songs Player

Desktop-Musikplayer, der ausschließlich über einen **Discord-Sprachkanal** abspielt – gemeinsam steuerbar
von **mehreren Rechnern** gleichzeitig. Ein zentraler Server auf deinem Haupt-PC hält Discord-Bot,
Songbibliothek, Wiedergabelisten und Wiedergabestatus; die Desktop-App ist auf jedem PC (auch deinem)
ein Client dieses Servers.

---

## Schnellstart

**Server-PC (dein Haupt-PC, hier läuft der Discord-Bot)**
1. `scripts\setup.bat` ausführen, die Frage „Ist dieser PC der SERVER?“ mit **j** beantworten.
   Installiert Python-Pakete und FFmpeg, auf Wunsch Desktop-Verknüpfung und Server-Autostart.
2. `start.bat` → **„Dieser PC ist der Server“** → beim ersten Mal ein **Admin-Konto** anlegen.
3. Einstellungen (Zahnrad) → Bot-Token eintragen (siehe „Discord-Bot einrichten“) → Bot verbinden,
   Server/Sprachkanal wählen, **Beitreten**.
4. **Benutzer** → für jeden Freund ein Konto anlegen.
5. Einstellungen → Abschnitt **Server**: die Adresse (über Tailscale `http://100.x.y.z:8765`) an die
   Freunde weitergeben.

**Weitere PCs (Freunde)**
1. Auf dem Server-PC `scripts\package-client.bat` ausführen → `Banger-Songs-Player-Client.zip`
   (nur Programmcode, ohne Datenbank, Songs und Token) an Freunde geben.
2. Freund entpackt, führt `scripts\setup.bat` aus (Frage „SERVER?“ mit **n**), installiert Tailscale
   (siehe „Fernzugriff über Tailscale“) und startet `start.bat` → **„Mit dem Server verbinden“** →
   Adresse, Benutzername, Passwort.

Der Server läuft unabhängig von den Fenstern weiter: Schließt jemand die App – auch du auf dem Server-PC –,
läuft die Musik weiter. Beenden lässt sich der Server in den Einstellungen (nur Admins) oder über das
Konsolenfenster von `scripts\start-server.bat`. Logs: `logs\server.log` und `logs\app.log`.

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
 PC A (Server-PC)                                         PC B / PC C (Freunde)
┌──────────────────────────── Server-Prozess ───────────────────────┐     ┌──────────────┐
│ python -m src.server  (genau EINE Instanz – Sperrdatei)            │     │ Desktop-App  │
│                                                                    │     │ (Client)     │
│  HTTP/WebSocket-API (aiohttp)  ◄────────── LAN / Tailscale ────────┼─────┤ ApiClient:   │
│    · Anmeldung, Rechteprüfung, Netzfilter                          │     │ WebSocket +  │
│    · REST + /api/ws (Snapshot + Echtzeit-Ereignisse)               │     │ HTTP-Upload/ │
│    · Upload/Download von Mediendateien                             │     │ Download     │
│  ServerCore  – zentrale Befehlsausführung, Client-Verwaltung       │     └──────────────┘
│  CentralLibrary – SQLite (data\library.db) + Medienspeicher (songs\)│
│  EngineService – Warteschlange, Wiedergabezustand                  │     ┌──────────────┐
│  DiscordBackend – einzige Discord-Verbindung, FFmpeg → Opus/DAVE   │◄────┤ Desktop-App  │
└────────────────────────────────────────────────────────────────────┘     │ auf PC A     │
                                                                           │ (auch Client)│
                                                                           └──────────────┘
```

### Entscheidungen und Begründungen

- **Server und Bot in einem Prozess, aber getrennte Komponenten.** Der bisherige Engine-Prozess wurde
  zum zentralen Server erweitert (geringster Umbau). API, Bibliothek, Playback-Service und Discord-Backend
  sind getrennte Klassen mit klaren Schnittstellen. Eine Sperrdatei (`data\server.lock`) und der belegte
  Port verhindern einen zweiten Server – und damit eine zweite Discord-Verbindung. Clients starten nie
  einen Bot; auf dem Server-PC startet die App höchstens den Server, falls er noch nicht läuft.
- **SQLite als zentrale Datenbank.** Nur der Server-Prozess öffnet die Datenbank; Clients greifen
  ausschließlich über die API zu. Für eine Freundesgruppe ist das sicher und wartungsfrei (kein
  zusätzlicher Datenbankserver), Transaktionen und WAL-Modus sorgen für Konsistenz. Das Datenmodell ist
  relational mit Fremdschlüsseln und Indizes; ein späterer Wechsel zu PostgreSQL betrifft nur
  `src\library\database.py`.
- **Mediendateien im Dateisystem, nicht in der Datenbank.** `songs\` auf dem Server ist der zentrale
  Medienspeicher; die Datenbank speichert nur die Referenz (`stored_filename`), Größe, Format und
  SHA-256-Prüfsumme. Die Schnittstelle `MediaStore` erlaubt später andere Speicher (NAS, Objektspeicher).
- **WebSocket für Befehle und Echtzeit, REST für Skripte, HTTP für Dateien.** aiohttp ist über discord.py
  bereits installiert – kein zusätzliches Framework. Nach jeder (Wieder-)Verbindung erhält ein Client
  einen vollständigen Snapshot, verpasste Ereignisse führen deshalb nie zu dauerhaften Abweichungen.
- **Konfliktbehandlung.** Wiedergabebefehle laufen nacheinander durch eine Sperre des Playback-Service –
  der zuletzt verarbeitete Befehl bestimmt den Zustand, Rückmeldungen veralteter Wiedergaben werden über
  Generationsnummern verworfen. Playlist-Änderungen sind Transaktionen mit Revisionszähler: Hinzufügen,
  Entfernen und Einzelverschieben wirken immer auf den aktuellen Stand (kein Datenverlust bei
  gleichzeitigen Änderungen); komplettes Umsortieren mit veralteter Revision wird als Konflikt abgelehnt,
  und der Client bekommt sofort den aktuellen Stand.
- **Audio-Weg (unverändert):** FFmpeg dekodiert nur den Audiostream zu PCM 48 kHz Stereo, discord.py
  kodiert mit libopus und verschlüsselt per DAVE. Lautstärke wirkt nur auf das Discord-Signal.

### Echtzeit-Ereignisse

`status` (Wiedergabe, Bot, Sprachkanal), `playback` (started/paused/resumed/stopped/track_changed/
volume_changed mit auslösendem Benutzer), `song_added`, `song_updated`, `song_deleted`, `playlist_created`,
`playlist_updated` (umbenannt, hinzugefügt, entfernt, umsortiert, geleert), `playlist_deleted`,
`clients_changed`, `settings_changed`, `users_changed` (nur Admins), `error`.

### REST-API (Auszug, alle mit `Authorization: Bearer <Token>`)

| Methode | Pfad | Funktion |
|---|---|---|
| GET | `/api/health` | Erreichbarkeit (ohne Anmeldung) |
| POST | `/api/login`, `/api/logout` | Anmelden (liefert Token) / Abmelden |
| GET | `/api/status` | Wiedergabestatus |
| POST | `/api/playback/{play,pause,resume,stop,next,previous,seek,set_volume,…}` | Steuerung |
| GET/POST | `/api/songs`, `/api/songs/upload`, `/api/songs/import-url` | Songs auflisten/suchen, hochladen |
| GET/PATCH/DELETE | `/api/songs/{id}` · GET `/api/songs/{id}/file` | Details, Metadaten, löschen, Download |
| GET/POST | `/api/playlists` · GET/PATCH/DELETE `/api/playlists/{id}` | Playlists |
| POST/DELETE/PUT | `/api/playlists/{id}/songs`, `/entries/{entry}`, `/order` | Einträge, Reihenfolge |
| GET/DELETE | `/api/clients`, `/api/clients/{id}` | verbundene Clients, trennen (Admin) |
| GET/POST/PATCH/DELETE | `/api/users…` | Benutzerverwaltung (Admin) |

Upload: `POST /api/songs/upload?playlist_id=<id>` mit Rohdaten im Body und Header `X-Filename`.

---

## Benutzer und Berechtigungen

| | Administrator | Standardbenutzer |
|---|---|---|
| Songs suchen, abspielen, pausieren, überspringen, Lautstärke | ✓ | ✓ |
| Sprachkanal betreten/verlassen | ✓ | ✓ |
| Songs hochladen, URL importieren | ✓ | ✓ (`BSP_USERS_CAN_UPLOAD`) |
| Playlists anlegen/umbenennen/bearbeiten | ✓ | ✓ (`BSP_USERS_CAN_EDIT_PLAYLISTS`) |
| Songtitel/Künstler bearbeiten | ✓ | ✓ (`BSP_USERS_CAN_EDIT_SONGS`) |
| Songs und Playlists löschen | ✓ | – |
| Bot verbinden/trennen, Server-Einstellungen, Server beenden | ✓ | – |
| Benutzer verwalten, Clients trennen/abmelden | ✓ | – |

- Das erste Konto wird bei der Ersteinrichtung **direkt am Server-PC** angelegt und ist Administrator.
- Passwörter werden nur als PBKDF2-SHA256-Hash gespeichert. Sitzungen sind zufällige Tokens (30 Tage),
  in der Datenbank liegt nur deren Hash; „Angemeldet bleiben“ legt das Token in der
  Windows-Anmeldeinformationsverwaltung des jeweiligen PCs ab.
- Nach 5 falschen Passwörtern ist die Anmeldung von dieser Adresse eine Minute gesperrt.
- Das **Discord-Bot-Token verlässt den Server-PC nie**: Clients können es weder senden noch abrufen.

## Fernzugriff über Tailscale

Tailscale verbindet eure PCs zu einem privaten, verschlüsselten Netz – ohne Portfreigabe am Router.

1. Auf dem Server-PC und bei jedem Freund <https://tailscale.com/download> installieren und anmelden.
2. Freunde ins eigene Tailnet holen: in der Tailscale-Verwaltung (admin console) unter **Users → Invite**
   einladen – oder den Server-PC per **Share** gezielt mit einzelnen Freunden teilen (dann sehen sie nur
   diesen einen PC).
3. Die Tailscale-Adresse des Server-PCs (beginnt mit `100.`) steht in der App unter Einstellungen →
   Server. Freunde verbinden sich mit `http://100.x.y.z:8765`.
4. Windows-Firewall: Beim ersten Serverstart nur **private Netzwerke** erlauben.

Der Server nimmt ohnehin nur Verbindungen von localhost, aus privaten Netzen und aus dem Tailscale-Bereich
(`100.64.0.0/10`) an; Anfragen aus dem öffentlichen Internet werden abgelehnt. Über Tailscale ist die
Verbindung Ende-zu-Ende verschlüsselt (WireGuard), daher genügt HTTP.

**Ohne Tailscale (nicht empfohlen):** Portfreigabe am Router, (Dyn)DNS-Name, TLS-Zertifikat in
`BSP_SERVER_TLS_CERT`/`BSP_SERVER_TLS_KEY` und `BSP_SERVER_ALLOW_PUBLIC=1` setzen. Dann ist der Server
öffentlich angreifbar – nur mit starken Passwörtern.

## Migration bestehender Daten

Beim ersten Start des Servers passiert automatisch (und nur einmal):
1. **Sicherung** der Datenbank nach `data\backups\library-…-vor-schema-v2.db`; schlägt sie fehl, wird
   nicht migriert.
2. **Schema-Erweiterung** auf Version 2 in einer Transaktion (Benutzer, Sitzungen, Medien-Metadaten,
   Playlist-Revisionen). Songs, Playlists, Reihenfolgen und Einstellungen bleiben erhalten.
3. **Medien-Zentralisierung** (vorher zweite Sicherung `…-vor-medien-migration.db`): Songs, deren Datei
   außerhalb von `songs\` liegt (z. B. im Downloads-Ordner), werden in den zentralen Speicher **kopiert** –
   die Originale bleiben unangetastet. Dateien, die schon in `songs\` liegen, werden nur zugeordnet.
   Fehlende Dateien werden als „fehlt“ markiert, ihr Eintrag bleibt bestehen. Jede Datei wird einzeln
   übernommen; ein Fehler bei einer Datei bricht nur diese ab (bereits kopierte Datei wird entfernt).
4. **Ordner-Abgleich:** Dateien in `songs\`, die noch keinem Song gehören, werden aufgenommen – Dateien
   mit identischem Inhalt (SHA-256) werden dabei nicht doppelt angelegt.

Rückgängig machen: Server beenden, `data\library.db` durch die Sicherung ersetzen.

## Backup und Wiederherstellung

`scripts\backup.bat` sichert nach `backups\` (oder `BSP_BACKUP_DIR`, z. B. eine externe Platte/NAS):
die Datenbank (konsistente Online-Sicherung mit Integritätsprüfung, die letzten 14 Stände), die Songs
(inkrementeller Spiegel), Vorschaubilder und die Konfigurationsvorlagen. Die `.env` mit Bot-Token nur mit
`scripts\backup.bat --include-secrets`. Läuft auch bei aktivem Server. Für regelmäßige Sicherungen in der
Windows-Aufgabenplanung täglich `scripts\backup.bat` einplanen.

**Wiederherstellung nach Totalausfall:**
1. Projektordner (bzw. Client-Paket) auf den neuen PC kopieren, `scripts\setup.bat` (Server = j).
2. Aus dem Backup kopieren: `database\library-<neuester>.db` → `data\library.db`, `songs\*` → `songs\`,
   `thumbnails\*` → `data\thumbnails\`.
3. Bot-Token neu eintragen (Einstellungen) oder gesicherte `.env` zurückkopieren.
4. `start.bat` → „Dieser PC ist der Server“ → mit den bisherigen Benutzerkonten anmelden. Ändert sich die
   Tailscale-Adresse, die neue Adresse an die Freunde weitergeben.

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

- Zugriff nur nach Anmeldung; jede Anfrage und jeder Befehl wird serverseitig auf Berechtigung geprüft
  (auch Uploads, Downloads, Wiedergabe). Gesperrte/gelöschte Konten verlieren sofort den Zugriff.
- Netzfilter: nur localhost, private Netze und Tailscale; öffentliche Adressen werden abgelehnt.
- Uploads: Größenlimit, Formatliste, Signaturprüfung, ffprobe (Audiospur), gestreamt in versteckte
  `.part`-Dateien, erst nach Prüfung und Datenbankeintrag sichtbar; bei jedem Fehler wird aufgeräumt.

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
scripts\setup.bat/.ps1     Einrichtung (Server oder Client, venv, Pakete, FFmpeg, Autostart)
scripts\start-server.bat   Server mit sichtbarer Konsole starten
scripts\backup.bat         Sicherung von Datenbank, Songs, Konfiguration
scripts\package-client.bat Client-Paket (ZIP) für Freunde erstellen
scripts\start-debug.bat    Start mit Konsole
scripts\run-tests.bat      Tests ausführen
src\config\                Pfade, .env, Token-Ablage, Logging mit Maskierung
src\library\               Datenmodell + SQLite (automatisch angelegt, versioniert)
src\sources\               Quellenvertrag, Adapter (lokal, URL, Suno), sichere HTTP-Hilfen
src\audio\                 FFmpeg-/ffprobe-Aufrufe, Audioformat
src\application\           Warteschlangenlogik
src\server\                Zentraler Server: API, ServerCore, Bibliothek, Auth, Medienspeicher, Backup
src\engine\                Playback-Service (Warteschlange, Zustand) und Backend-Schnittstelle
src\discord_bot\           discord.py-Backend, Audioquelle mit Positionszählung
src\dm_downloader\         DM-Downloader: Prüfung, Download, sichere Ablage im Songs-Ordner
src\ui\                    PySide6-Client: Anmeldung, ApiClient, Hauptfenster, Dialoge
tests\                     pytest-Suite (u. a. echte FFmpeg-Pipeline mit MP4 und HTTP)
assets\                    App-Icon
songs\                     Songs-Ordner (DM-Downloads, automatische Übernahme in die Bibliothek)
data\, logs\               werden zur Laufzeit angelegt
```

## Tests

`scripts\run-tests.bat` oder `.venv\Scripts\python -m pytest`. Neben Bibliothek, Warteschlange, Quellen,
FFmpeg-Pipeline, DM-Downloader und Discord-Backend prüft `tests\test_server.py` den echten Server
(aiohttp, echte WebSocket-/HTTP-Clients, Discord nachgebildet): mehrere gleichzeitige Clients,
synchroner Wiedergabestatus, gleichzeitige Befehle, Trennen/Wiederverbinden mit Snapshot, genau eine
Bot-Verbindung, Uploads (auch doppelte, ungültige, abgebrochene, Datenbankfehler), gleichzeitige
Playlist-Änderungen und Konflikte, Rechte, Token-Schutz, Netzfilter, Neustart, Instanz-Sperre, Migration
und Backup. Alle Tests arbeiten in temporären Ordnern.

---

## Bekannte Einschränkungen

- Stage-Kanäle werden nicht angeboten, nur normale Sprachkanäle.
- Es kann immer nur ein Sprachkanal gleichzeitig bespielt werden.
- Seek bei Remote-Streams setzt voraus, dass der Server Range-Anfragen unterstützt (Suno-CDN: ja).
- Der Suno-Adapter hängt von öffentlich zugänglichen Seiten ab. Ändert Suno das, bleibt der
  lokale Import als Weg.

Icons: Pfade aus Google Material Icons (Apache License 2.0).
