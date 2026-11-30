"""Hauptfenster: verbindet Bibliothek, Wiedergabeliste, Player und Discord-Steuerung mit der Engine."""
from __future__ import annotations

import logging
import time
from pathlib import Path

from PySide6.QtCore import QByteArray, QKeyCombination, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QHBoxLayout, QInputDialog, QLabel, QMainWindow, QMessageBox, QSplitter, QStatusBar,
                               QVBoxLayout, QWidget)

from ..application.library_service import LibraryService
from ..config import secrets
from ..config.settings import APP_NAME, Paths, RuntimeConfig, get_songs_dir
from ..library.database import DatabaseError, LibraryDatabase
from ..library.models import SourceType
from ..sources.local_file import SUPPORTED_EXTENSIONS
from . import theme
from .dialogs import AddSongDialog, SettingsDialog
from .engine_client import EngineClient
from .widgets import DiscordPanel, LibraryPanel, PlayerBar, PlaylistPanel
from .workers import run_in_background

log = logging.getLogger(__name__)

POSITION_SAVE_INTERVAL = 5.0
REPEAT_CYCLE = {"off": "all", "all": "one", "one": "off"}
IMPORTANT_ERRORS = {"invalid_token", "missing_permissions", "voice_lost", "voice_timeout", "voice_deps_missing",
                    "ffmpeg_missing", "no_token", "connect_failed", "connect_timeout", "missing_voice_activity", "server_muted",
                    "dave_incompatible",
                    "no_audio_data"}


class MainWindow(QMainWindow):
    def __init__(self, db: LibraryDatabase, service: LibraryService, config: RuntimeConfig, paths: Paths):
        super().__init__()
        self.db = db
        self.service = service
        self.config = config
        self.paths = paths
        self.engine = EngineClient(self)
        self.status: dict = {}
        self.entries = []
        self._last_entry_saved = None
        self._last_pos_save = 0.0
        self._restore_entry = self._int(db.get_setting("last_entry_id"))
        self._restore_pos = float(db.get_setting("last_position", "0") or 0)
        self._pending_autojoin = db.get_setting("auto_join", "1") == "1"
        self._engine_restarts: list[float] = []
        self._add_dialog: AddSongDialog | None = None
        self._bot_state = "offline"

        playlists = db.list_playlists()
        pid = self._int(db.get_setting("current_playlist"))
        self.playlist_id = pid if pid in {p.id for p in playlists} else playlists[0].id

        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(1100, 680)
        self.setAcceptDrops(True)
        self._build()
        self._wire()
        self._restore_geometry()
        self.reload_library()
        self.reload_playlists()
        self.reload_entries(sync=False)
        self.player.set_volume(float(db.get_setting("volume", "0.5") or 0.5))
        self.player.set_shuffle(db.get_setting("shuffle", "0") == "1")
        self.player.set_repeat(db.get_setting("repeat", "off") or "off")
        self.discord.set_ffmpeg(bool(config.ffmpeg))
        self._show_restored_track()
        self._import_queue: list[str] = []
        self._importing = False
        self.engine.start()
        QTimer.singleShot(1500, self.sync_songs_folder)

    @staticmethod
    def _int(value) -> int | None:
        try:
            return int(value) if value not in (None, "") else None
        except ValueError:
            return None

    # =============================================================== Aufbau
    def _build(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        body = QHBoxLayout()
        body.setContentsMargins(12, 12, 12, 12)
        body.setSpacing(12)
        self.discord = DiscordPanel()
        body.addWidget(self.discord)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setHandleWidth(12)
        self.library = LibraryPanel()
        self.playlist = PlaylistPanel()
        split.addWidget(self.library)
        split.addWidget(self.playlist)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([620, 400])
        body.addWidget(split, 1)
        root.addLayout(body, 1)
        self.player = PlayerBar()
        root.addWidget(self.player)
        self.setCentralWidget(central)
        sb = QStatusBar()
        self.status_msg = QLabel("")
        sb.addWidget(self.status_msg, 1)
        self.setStatusBar(sb)
        self._msg_timer = QTimer(self)
        self._msg_timer.setSingleShot(True)
        self._msg_timer.timeout.connect(lambda: self.status_msg.setText(""))

    def _wire(self) -> None:
        e = self.engine
        e.connected.connect(self._engine_connected)
        e.disconnected.connect(lambda: self.discord.set_bot_state("engine"))
        e.status_changed.connect(self._on_status)
        e.error_event.connect(self._on_engine_error)
        e.engine_failed.connect(self._on_engine_failed)
        e.event_received.connect(self._on_engine_event)

        lib = self.library
        lib.add_requested.connect(lambda: self.open_add_dialog())
        lib.add_to_playlist.connect(self.add_songs_to_playlist)
        lib.play_now.connect(self.play_song_now)
        lib.delete_songs.connect(self.delete_songs)

        pl = self.playlist
        pl.playlist_selected.connect(self.select_playlist)
        pl.create_playlist.connect(self.create_playlist)
        pl.rename_playlist.connect(self.rename_playlist)
        pl.delete_playlist.connect(self.delete_playlist)
        pl.play_entry.connect(self.play_entry)
        pl.remove_entries.connect(self.remove_entries)
        pl.reorder.connect(self.reorder_entries)
        pl.clear.connect(self.clear_playlist)

        p = self.player
        p.play_pause.connect(self.play_pause)
        p.stop.connect(lambda: self._cmd("stop"))
        p.next.connect(lambda: self._cmd("next"))
        p.previous.connect(lambda: self._cmd("previous"))
        p.seek.connect(lambda pos: self._cmd("seek", {"position": pos}))
        p.volume_changed.connect(self.set_volume)
        p.shuffle_toggled.connect(self.set_shuffle)
        p.repeat_clicked.connect(self.cycle_repeat)

        d = self.discord
        d.connect_clicked.connect(lambda: self.connect_bot(auto=False))
        d.disconnect_clicked.connect(lambda: self._cmd("disconnect"))
        d.guild_selected.connect(self.load_channels)
        d.refresh_clicked.connect(self.load_guilds)
        d.join_clicked.connect(self.join_channel)
        d.leave_clicked.connect(lambda: self._cmd("leave"))
        d.settings_clicked.connect(self.open_settings)

        for seq, slot in ((QKeySequence("Ctrl+Space"), self.play_pause),
                          (QKeySequence(QKeyCombination(Qt.Key.Key_MediaPlay)), self.play_pause),
                          (QKeySequence(QKeyCombination(Qt.Key.Key_MediaTogglePlayPause)), self.play_pause),
                          (QKeySequence(QKeyCombination(Qt.Key.Key_MediaNext)), lambda: self._cmd("next")),
                          (QKeySequence(QKeyCombination(Qt.Key.Key_MediaPrevious)), lambda: self._cmd("previous")),
                          (QKeySequence(QKeyCombination(Qt.Key.Key_MediaStop)), lambda: self._cmd("stop")),
                          (QKeySequence("Ctrl+N"), lambda: self.open_add_dialog())):
            sc = QShortcut(seq, self)
            sc.activated.connect(slot)

    # ============================================================ Meldungen
    def notify(self, text: str, level: str = "info", ms: int = 8000) -> None:
        color = {"error": theme.DANGER, "warn": theme.WARNING, "ok": theme.SUCCESS}.get(level, theme.MUTED)
        self.status_msg.setStyleSheet(f"color: {color}; padding-left: 8px;")
        self.status_msg.setText(text)
        self._msg_timer.start(ms)

    def alert(self, title: str, text: str) -> None:
        box = QMessageBox(QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.Ok, self)
        box.open()

    def _cmd(self, cmd: str, args: dict | None = None, on_ok=None, quiet_codes=()) -> None:
        def cb(ok, payload):
            if ok:
                if on_ok:
                    on_ok(payload)
                return
            code = payload.get("code", "")
            msg = payload.get("message", "Unbekannter Fehler")
            if code in quiet_codes:
                return
            if code in ("not_in_voice", "bot_offline"):
                self.notify(msg, "warn")
            elif code in IMPORTANT_ERRORS:
                self.alert("Discord", msg)
            else:
                self.notify(msg, "error")
        self.engine.request(cmd, args, cb)

    # ================================================================ Engine
    def _engine_connected(self) -> None:
        self.notify("Audio-Engine bereit.", "ok", 3000)
        vol = float(self.db.get_setting("volume", "0.5") or 0.5)
        self._cmd("set_volume", {"volume": vol})
        self._cmd("set_shuffle", {"enabled": self.db.get_setting("shuffle", "0") == "1"})
        self._cmd("set_repeat", {"mode": self.db.get_setting("repeat", "off") or "off"})
        self.sync_queue(initial=True)
        if self.db.get_setting("auto_connect", "1") == "1" and secrets.get_token():
            self.connect_bot(auto=True)
        else:
            self.discord.set_bot_state("offline")
            if not secrets.get_token():
                self.discord.hint.setText("Noch kein Bot-Token hinterlegt. Öffne die Einstellungen (Zahnrad).")

    def _on_engine_failed(self, message: str) -> None:
        log.error("Engine-Fehler: %s", message)
        self.discord.set_bot_state("error", error="Audio-Engine nicht verfügbar")
        if "discord.py fehlt" in message:
            self.alert("Audio-Engine", "discord.py ist nicht installiert. Bitte scripts\\setup.ps1 ausführen.\n\n"
                       + message)
            return
        now = time.monotonic()
        self._engine_restarts = [t for t in self._engine_restarts if now - t < 120] + [now]
        if len(self._engine_restarts) <= 3:
            self.notify("Audio-Engine wurde beendet – starte neu …", "warn")
            self._pending_autojoin = self.db.get_setting("auto_join", "1") == "1"
            QTimer.singleShot(1500, self.engine.start)
        else:
            box = QMessageBox(QMessageBox.Icon.Critical, "Audio-Engine",
                              "Die Audio-Engine stürzt wiederholt ab. Details stehen in logs\\engine.log.\n\n"
                              + message, QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Close, self)
            box.buttonClicked.connect(lambda b: self.engine.start()
                                      if box.standardButton(b) == QMessageBox.StandardButton.Retry else None)
            box.open()

    def _on_engine_error(self, err: dict) -> None:
        code, msg = err.get("code", ""), err.get("message", "")
        if code in IMPORTANT_ERRORS:
            self.alert("Discord", msg)
        else:
            self.notify(msg, "error", 12000)

    # ===================================================== Songs-Ordner / DMs
    def _on_engine_event(self, name: str, data: dict) -> None:
        if name == "media_saved":
            files = [f for f in data.get("files", []) if isinstance(f, str)]
            if files:
                self.notify(f"Per Discord empfangen: {', '.join(Path(f).name for f in files)}", "ok")
                self.queue_imports(files)

    def sync_songs_folder(self) -> None:
        """Nimmt Dateien aus dem Songs-Ordner, die noch nicht in der Bibliothek sind, automatisch auf."""
        folder = get_songs_dir()
        if not folder.is_dir():
            return
        known = set()
        try:
            known = {(s.local_path or s.source).lower() for s in self.db.list_songs()}
        except DatabaseError:
            return
        new = []
        for p in sorted(folder.iterdir()):
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in SUPPORTED_EXTENSIONS:
                if str(p.resolve()).lower() not in known:
                    new.append(str(p))
        if new:
            log.info("%d neue Datei(en) im Songs-Ordner", len(new))
            self.queue_imports(new)

    def queue_imports(self, files: list[str]) -> None:
        self._import_queue.extend(files)
        if not self._importing:
            self._next_import()

    def _next_import(self) -> None:
        if not self._import_queue:
            self._importing = False
            self.reload_library()
            return
        self._importing = True
        path = self._import_queue.pop(0)

        def failed(err, p=path):
            log.warning("Import fehlgeschlagen (%s): %s", Path(p).name, err.get("message"))
            self.notify(f"{Path(p).name}: {err.get('message')}", "error")
            self._next_import()

        run_in_background(lambda p=path: self.service.import_reference(p), lambda _r: self._next_import(), failed)

    # ============================================================== Discord
    def connect_bot(self, auto: bool = False) -> None:
        if not secrets.get_token():
            if not auto:
                self.open_settings()
            return
        self.discord.set_bot_state("connecting")

        def cb(ok, payload):
            if ok:
                self.load_guilds()
            else:
                self.discord.set_bot_state("error", error=payload.get("message"))
                if auto:
                    self.notify(payload.get("message", ""), "error", 15000)
                else:
                    self.alert("Discord", payload.get("message", "Verbindung fehlgeschlagen"))
        self.engine.request("connect", {}, cb)

    def load_guilds(self) -> None:
        def ok(guilds):
            self.discord.set_guilds(guilds, self.db.get_setting("last_guild"))
        self._cmd("list_guilds", on_ok=ok)

    def load_channels(self, guild_id: str) -> None:
        self.db.set_setting("last_guild", guild_id)

        def ok(channels):
            saved = self.db.get_setting("last_channel")
            self.discord.set_channels(channels, saved)
            if self._pending_autojoin:
                self._pending_autojoin = False
                ch = next((c for c in channels if c["id"] == saved), None)
                voice = (self.status.get("voice") or {}).get("state")
                if ch and ch.get("can_join") and voice != "connected":
                    self.join_channel(guild_id, saved)
        self._cmd("list_channels", {"guild_id": guild_id}, on_ok=ok)

    def join_channel(self, guild_id: str, channel_id: str) -> None:
        def ok(_):
            self.db.set_setting("last_guild", guild_id)
            self.db.set_setting("last_channel", channel_id)
            self.notify("Sprachkanal betreten.", "ok", 3000)
        self._cmd("join", {"guild_id": guild_id, "channel_id": channel_id}, on_ok=ok)

    # ============================================================== Status
    def _on_status(self, st: dict) -> None:
        self.status = st
        bot = st.get("bot") or {}
        if bot.get("state") != self._bot_state:
            self._bot_state = bot.get("state")
        self.discord.set_bot_state(bot.get("state", "offline"), bot.get("user"), bot.get("error"))
        voice = st.get("voice") or {}
        self.discord.set_voice(voice.get("guild"), voice.get("channel"), voice.get("state", "disconnected"))
        self.discord.set_ffmpeg(bool(st.get("ffmpeg", True)))

        pb = st.get("playback") or {}
        state = pb.get("state", "stopped")
        track = pb.get("track")
        self.player.set_playing(state in ("playing", "loading"))
        self.player.set_shuffle(bool(pb.get("shuffle")))
        self.player.set_repeat(pb.get("repeat", "off"))
        if track:
            sub = track.get("artist") or SourceType.LABELS.get(track.get("source_type"), "")
            self.player.set_track(track.get("title"), sub, track.get("thumbnail_path"))
        else:
            self.player.set_track(None)
        channel = (voice.get("channel") or {}).get("name")
        texts = {
            "loading": ("Lade …", theme.WARNING),
            "playing": (f"Läuft in #{channel}" if channel else "Läuft", theme.SUCCESS),
            "paused": ("Pausiert", theme.MUTED),
            "interrupted": ("Unterbrochen – warte auf Sprachverbindung …", theme.WARNING),
            "stopped": ("", None),
        }
        self.player.set_state_text(*texts.get(state, ("", None)))
        position = float(pb.get("position") or 0)
        if state == "stopped" and self._restore_entry is not None and track and \
                track.get("entry_id") == self._restore_entry:
            position = self._restore_pos
        self.player.set_progress(position, pb.get("duration"))
        self.player.set_seekable(state in ("playing", "paused") and bool(pb.get("duration")))
        active = track.get("entry_id") if (track and state != "stopped") else None
        self.playlist.set_current_entry(active)
        self._persist_position(track, state, position)

    def _persist_position(self, track, state, position) -> None:
        entry = track.get("entry_id") if track else None
        try:
            if entry is not None and entry != self._last_entry_saved:
                self._last_entry_saved = entry
                self.db.set_setting("last_entry_id", entry)
            now = time.monotonic()
            if state in ("playing", "paused") and now - self._last_pos_save > POSITION_SAVE_INTERVAL:
                self._last_pos_save = now
                self.db.set_setting("last_position", round(position, 1))
                self._restore_entry = None  # neue Wiedergabe ersetzt den gespeicherten Stand
            elif state == "stopped" and self._restore_entry is None and self._last_pos_save:
                self._last_pos_save = 0.0
                self.db.set_setting("last_position", 0)
        except DatabaseError as exc:
            log.warning("Position konnte nicht gespeichert werden: %s", exc)

    def _show_restored_track(self) -> None:
        entry = next((e for e in self.entries if e.entry_id == self._restore_entry), None)
        if entry:
            self.player.set_track(entry.song.title, entry.song.artist or "", entry.song.thumbnail_path)
            self.player.set_progress(self._restore_pos, entry.song.duration)

    # ============================================================ Wiedergabe
    def play_pause(self) -> None:
        state = (self.status.get("playback") or {}).get("state", "stopped")
        if state == "playing":
            self._cmd("pause")
        elif state == "paused":
            self._cmd("resume")
        elif state == "loading":
            return
        else:
            pb = self.status.get("playback") or {}
            track = pb.get("track") or {}
            args = {}
            if self._restore_entry is not None and track.get("entry_id") == self._restore_entry \
                    and self._restore_pos > 2:
                args["start_at"] = self._restore_pos
            self._restore_entry = None
            self._cmd("play", args)

    def play_entry(self, entry_id: int) -> None:
        idx = next((i for i, e in enumerate(self.entries) if e.entry_id == entry_id), None)
        if idx is not None:
            self._restore_entry = None
            self._cmd("play", {"index": idx})

    def play_song_now(self, song_id: str) -> None:
        entry = next((e for e in self.entries if e.song.id == song_id), None)
        if entry is None:
            try:
                ids = self.db.add_to_playlist(self.playlist_id, [song_id])
            except DatabaseError as exc:
                self.notify(str(exc), "error")
                return
            self.reload_entries(on_synced=lambda: self.play_entry(ids[0]))
            return
        self.play_entry(entry.entry_id)

    def set_volume(self, volume: float) -> None:
        self._safe_setting("volume", round(volume, 2))
        self._cmd("set_volume", {"volume": volume})

    def set_shuffle(self, enabled: bool) -> None:
        self._safe_setting("shuffle", "1" if enabled else "0")
        self._cmd("set_shuffle", {"enabled": enabled})

    def cycle_repeat(self) -> None:
        current = (self.status.get("playback") or {}).get("repeat") or self.db.get_setting("repeat", "off")
        mode = REPEAT_CYCLE.get(current, "off")
        self.player.set_repeat(mode)
        self._safe_setting("repeat", mode)
        self._cmd("set_repeat", {"mode": mode})

    def _safe_setting(self, key, value) -> None:
        try:
            self.db.set_setting(key, value)
        except DatabaseError as exc:
            self.notify(str(exc), "error")

    # ============================================================ Bibliothek
    def reload_library(self) -> None:
        try:
            self.library.set_songs(self.db.list_songs())
        except DatabaseError as exc:
            self.notify(str(exc), "error")

    def open_add_dialog(self, files: list[str] | None = None) -> None:
        if self._add_dialog is None:
            self._add_dialog = AddSongDialog(self.service, self)
            self._add_dialog.imported.connect(self._song_imported)
            self._add_dialog.finished.connect(lambda _r: setattr(self, "_add_dialog", None))
        self._add_dialog.show()
        self._add_dialog.raise_()
        self._add_dialog.activateWindow()
        if files:
            self._add_dialog.import_files(files)

    def _song_imported(self, song_id: str, add_to_playlist: bool) -> None:
        self.reload_library()
        if add_to_playlist:
            self.add_songs_to_playlist([song_id])

    def add_songs_to_playlist(self, song_ids: list[str]) -> None:
        try:
            self.db.add_to_playlist(self.playlist_id, song_ids)
        except DatabaseError as exc:
            self.notify(str(exc), "error")
            return
        self.reload_entries()
        self.notify(f"{len(song_ids)} Song(s) zur Wiedergabeliste hinzugefügt.", "ok", 3000)

    def delete_songs(self, song_ids: list[str]) -> None:
        if not song_ids:
            return
        res = QMessageBox.question(self, "Songs löschen",
                                   f"{len(song_ids)} Song(s) aus der Bibliothek und allen Wiedergabelisten "
                                   "entfernen? Lokale Dateien bleiben auf der Festplatte erhalten.")
        if res != QMessageBox.StandardButton.Yes:
            return
        playing_song = ((self.status.get("playback") or {}).get("track") or {}).get("song_id")
        try:
            for sid in song_ids:
                song = self.db.get_song(sid)
                self.db.delete_song(sid)
                if song and song.thumbnail_path and Path(song.thumbnail_path).is_relative_to(self.paths.thumbnails):
                    Path(song.thumbnail_path).unlink(missing_ok=True)
        except (DatabaseError, OSError) as exc:
            self.notify(f"Löschen fehlgeschlagen: {exc}", "error")
        if playing_song in song_ids:
            self._cmd("stop")
        self.reload_library()
        self.reload_entries()

    # ======================================================= Wiedergabelisten
    def reload_playlists(self) -> None:
        self.playlist.set_playlists(self.db.list_playlists(), self.playlist_id)

    def reload_entries(self, sync: bool = True, on_synced=None) -> None:
        try:
            self.entries = self.db.get_entries(self.playlist_id)
        except DatabaseError as exc:
            self.notify(str(exc), "error")
            return
        self.playlist.set_entries(self.entries)
        if sync:
            self.sync_queue(on_synced=on_synced)

    def sync_queue(self, initial: bool = False, on_synced=None) -> None:
        items = [e.to_queue_item() for e in self.entries]
        args = {"tracks": items}
        if initial and self._restore_entry is not None:
            args["current_entry_id"] = self._restore_entry
        self._cmd("set_queue", args, on_ok=(lambda _r: on_synced()) if on_synced else None)

    def select_playlist(self, playlist_id: int) -> None:
        if playlist_id == self.playlist_id:
            return
        self.playlist_id = playlist_id
        self._safe_setting("current_playlist", playlist_id)
        self.reload_entries()

    def create_playlist(self) -> None:
        name, ok = QInputDialog.getText(self, "Neue Wiedergabeliste", "Name:")
        if ok and name.strip():
            pl = self.db.create_playlist(name)
            self.playlist_id = pl.id
            self._safe_setting("current_playlist", pl.id)
            self.reload_playlists()
            self.reload_entries()

    def rename_playlist(self) -> None:
        current = next((p for p in self.db.list_playlists() if p.id == self.playlist_id), None)
        if not current:
            return
        name, ok = QInputDialog.getText(self, "Wiedergabeliste umbenennen", "Name:", text=current.name)
        if ok and name.strip():
            self.db.rename_playlist(self.playlist_id, name)
            self.reload_playlists()

    def delete_playlist(self) -> None:
        current = next((p for p in self.db.list_playlists() if p.id == self.playlist_id), None)
        if not current:
            return
        if QMessageBox.question(self, "Wiedergabeliste löschen",
                                f"„{current.name}“ löschen? Die Songs bleiben in der Bibliothek.") \
                != QMessageBox.StandardButton.Yes:
            return
        self.db.delete_playlist(self.playlist_id)
        self.playlist_id = self.db.list_playlists()[0].id
        self._safe_setting("current_playlist", self.playlist_id)
        self.reload_playlists()
        self.reload_entries()

    def remove_entries(self, entry_ids: list[int]) -> None:
        try:
            self.db.remove_entries(entry_ids)
        except DatabaseError as exc:
            self.notify(str(exc), "error")
        self.reload_entries()

    def reorder_entries(self, entry_ids: list[int]) -> None:
        try:
            self.db.reorder(self.playlist_id, entry_ids)
        except DatabaseError as exc:
            self.notify(str(exc), "error")
        self.reload_entries()

    def clear_playlist(self) -> None:
        if not self.entries:
            return
        if QMessageBox.question(self, "Wiedergabeliste leeren", "Alle Songs aus dieser Wiedergabeliste entfernen?") \
                != QMessageBox.StandardButton.Yes:
            return
        self.db.clear_playlist(self.playlist_id)
        self.reload_entries()

    # ============================================================ Einstellungen
    def open_settings(self) -> None:
        dlg = SettingsDialog(self.db, self.config, self)
        changed = {"token": False}
        dlg.token_changed.connect(lambda: changed.__setitem__("token", True))
        dlg.exec()
        if changed["token"]:
            token = secrets.get_token()
            if not token:
                self._cmd("disconnect")
            elif self.engine.is_ready:
                def reconnect(_=None):
                    self.discord.set_bot_state("connecting")
                    self.engine.request("connect", {"token": token},
                                        lambda ok, p: self.load_guilds() if ok else
                                        self.alert("Discord", p.get("message", "Verbindung fehlgeschlagen")))
                if self._bot_state in ("online", "reconnecting"):
                    self._cmd("disconnect", on_ok=reconnect)
                else:
                    reconnect()

    # ============================================================ Drag & Drop
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()
        elif event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        md = event.mimeData()
        files = [u.toLocalFile() for u in md.urls() if u.isLocalFile()
                 and Path(u.toLocalFile()).suffix.lower() in SUPPORTED_EXTENSIONS]
        if files:
            self.open_add_dialog(files)
            event.acceptProposedAction()
            return
        text = md.text().strip() if md.hasText() else ""
        if text.startswith(("http://", "https://")):
            self.open_add_dialog()
            self._add_dialog.url_edit.setText(text)
            self._add_dialog.tabs.setCurrentIndex(0)
            event.acceptProposedAction()

    # ============================================================== Fenster
    def _restore_geometry(self) -> None:
        geo = self.db.get_setting("window_geometry")
        if geo:
            self.restoreGeometry(QByteArray.fromBase64(geo.encode()))
        else:
            self.resize(1320, 820)

    def closeEvent(self, event) -> None:
        try:
            self.db.set_setting("window_geometry", bytes(self.saveGeometry().toBase64()).decode())
            pb = self.status.get("playback") or {}
            if pb.get("state") in ("playing", "paused") and pb.get("track"):
                self.db.set_setting("last_entry_id", pb["track"].get("entry_id"))
                self.db.set_setting("last_position", round(float(pb.get("position") or 0), 1))
        except DatabaseError:
            pass
        self.engine.shutdown()
        super().closeEvent(event)
