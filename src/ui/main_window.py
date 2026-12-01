"""Hauptfenster (Client): zeigt den zentralen Stand des Servers und schickt alle Aktionen dorthin.

Die App hält keine eigene maßgebliche Datenhaltung mehr: Songs, Wiedergabelisten, Wiedergabestatus und
Clients kommen als Snapshot vom Server und werden über Echtzeit-Ereignisse aktualisiert. Nach einer
Wiederverbindung ersetzt ein frischer Snapshot den lokalen Stand vollständig.
"""
from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QByteArray, QKeyCombination, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QFileDialog, QHBoxLayout, QInputDialog, QLabel, QMainWindow, QMessageBox, QSplitter,
                               QStatusBar, QVBoxLayout, QWidget)

from ..config.settings import APP_NAME
from ..library.models import Playlist, PlaylistEntry, Song, SourceType
from . import theme
from .api_client import ApiClient
from .client_config import MODE_HOST, ClientSettings, forget_session, save_settings
from .dialogs import AccountDialog, AddSongDialog, ClientsDialog, SettingsDialog, SongEditDialog, UsersDialog
from .widgets import DiscordPanel, LibraryPanel, PlayerBar, PlaylistPanel

log = logging.getLogger(__name__)
REPEAT_CYCLE = {"off": "all", "all": "one", "one": "off"}
IMPORTANT_ERRORS = {"invalid_token", "missing_permissions", "voice_lost", "voice_timeout", "voice_deps_missing",
                    "ffmpeg_missing", "no_token", "connect_failed", "connect_timeout", "missing_voice_activity",
                    "server_muted", "dave_incompatible"}
ACTION_TEXT = {"started": "hat die Wiedergabe gestartet", "paused": "hat pausiert", "resumed": "hat fortgesetzt",
               "stopped": "hat gestoppt", "track_changed": "hat den Song gewechselt",
               "volume_changed": "hat die Lautstärke geändert"}


class MainWindow(QMainWindow):
    def __init__(self, api: ApiClient, settings: ClientSettings, snapshot: dict, relogin):
        super().__init__()
        self.api = api
        self.settings = settings
        self.relogin = relogin          # Callable: zeigt erneut den Anmeldedialog, liefert neuen Snapshot oder None
        self.me: dict = {}
        self.client_id: int | None = None
        self.server_info: dict = {}
        self.server_settings: dict = {}
        self.songs: dict[str, Song] = {}
        self.playlists: dict[int, dict] = {}
        self.status: dict = {}
        self.clients: list[dict] = []
        self.view_playlist_id: int | None = settings.view_playlist_id
        self._thumb_cache: dict[str, bytes | None] = {}
        self._thumb_song: str | None = None
        self._guilds_loaded_for = None
        self._add_dialog: AddSongDialog | None = None
        self._clients_dialog: ClientsDialog | None = None
        self._users_dialog: UsersDialog | None = None
        self._closing = False

        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(1100, 700)
        self.setAcceptDrops(True)
        self._build()
        self._wire()
        self._restore_geometry()
        api.event_received.connect(self._on_event)
        api.snapshot_received.connect(self.apply_snapshot)
        api.connection_changed.connect(self._on_connection)
        api.authenticated.connect(lambda msg: setattr(self, "client_id", msg.get("client_id")))
        api.auth_failed.connect(self._on_auth_failed)
        self.apply_snapshot(snapshot)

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
        split.setSizes([620, 420])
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
        lib = self.library
        lib.add_requested.connect(lambda: self.open_add_dialog())
        lib.add_to_playlist.connect(self.add_songs_to_playlist)
        lib.play_now.connect(self.play_song_now)
        lib.delete_songs.connect(self.delete_songs)
        lib.edit_song.connect(self.edit_song)
        lib.download_song.connect(self.download_song)

        pl = self.playlist
        pl.playlist_selected.connect(self.select_playlist)
        pl.create_playlist.connect(self.create_playlist)
        pl.rename_playlist.connect(self.rename_playlist)
        pl.delete_playlist.connect(self.delete_playlist)
        pl.play_entry.connect(self.play_entry)
        pl.remove_entries.connect(lambda ids: self._cmd("remove_entries", {"playlist_id": self.view_playlist_id,
                                                                           "entry_ids": ids}))
        pl.reorder.connect(self.reorder_entries)
        pl.move_entry.connect(lambda eid, idx: self._cmd("move_entry", {"playlist_id": self.view_playlist_id,
                                                                        "entry_id": eid, "index": idx}))
        pl.clear.connect(self.clear_playlist)
        pl.play_playlist.connect(lambda: self._cmd("play_playlist", {"playlist_id": self.view_playlist_id}))

        p = self.player
        p.play_pause.connect(self.play_pause)
        p.stop.connect(lambda: self._cmd("stop"))
        p.next.connect(lambda: self._cmd("next"))
        p.previous.connect(lambda: self._cmd("previous"))
        p.seek.connect(lambda pos: self._cmd("seek", {"position": pos}))
        p.volume_changed.connect(lambda v: self._cmd("set_volume", {"volume": v}))
        p.shuffle_toggled.connect(lambda on: self._cmd("set_shuffle", {"enabled": on}))
        p.repeat_clicked.connect(self.cycle_repeat)

        d = self.discord
        d.connect_clicked.connect(lambda: self._cmd("connect", on_ok=lambda _r: self.load_guilds()))
        d.disconnect_clicked.connect(lambda: self._cmd("disconnect"))
        d.guild_selected.connect(self.load_channels)
        d.refresh_clicked.connect(self.load_guilds)
        d.join_clicked.connect(lambda g, c: self._cmd("join", {"guild_id": g, "channel_id": c},
                                                      on_ok=lambda _r: self.notify("Sprachkanal betreten.", "ok")))
        d.leave_clicked.connect(lambda: self._cmd("leave"))
        d.settings_clicked.connect(self.open_settings)
        d.clients_clicked.connect(self.open_clients)
        d.users_clicked.connect(self.open_users)
        d.account_clicked.connect(self.open_account)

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
        QMessageBox(QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.Ok, self).open()

    def _cmd(self, cmd: str, args: dict | None = None, on_ok=None, on_error=None) -> None:
        def cb(ok, payload):
            if ok:
                if on_ok:
                    on_ok(payload)
                return
            code, msg = payload.get("code", ""), payload.get("message", "Unbekannter Fehler")
            if on_error and on_error(code, msg):
                return
            if code in ("not_in_voice", "bot_offline", "offline", "conflict"):
                self.notify(msg, "warn")
            elif code in IMPORTANT_ERRORS or code == "forbidden":
                self.alert("Banger Songs Player", msg)
            else:
                self.notify(msg, "error")
        self.api.request(cmd, args, cb)

    # =============================================================== Rechte
    @property
    def is_admin(self) -> bool:
        return self.me.get("role") == "admin"

    def can(self, what: str) -> bool:
        if self.is_admin:
            return True
        return bool((self.server_info.get("permissions") or {}).get(what, False))

    def _apply_permissions(self) -> None:
        self.library.set_permissions(can_upload=self.can("users_can_upload"),
                                     can_edit_songs=self.can("users_can_edit_songs"),
                                     can_edit_playlists=self.can("users_can_edit_playlists"), is_admin=self.is_admin)
        self.playlist.set_permissions(can_edit=self.can("users_can_edit_playlists"), can_delete=self.is_admin)
        self.discord.set_admin(self.is_admin)

    # ============================================================== Snapshot
    def apply_snapshot(self, snap: dict) -> None:
        if not snap:
            return
        self.me = snap.get("me") or self.me
        self.server_info = snap.get("server") or {}
        self.server_settings = snap.get("settings") or {}
        self.songs = {s["id"]: Song.from_dict(s) for s in snap.get("songs", [])}
        self.playlists = {p["id"]: p for p in snap.get("playlists", [])}
        self.clients = snap.get("clients", [])
        if self.view_playlist_id not in self.playlists:
            active = (snap.get("status", {}).get("playback") or {}).get("playlist_id")
            self.view_playlist_id = active if active in self.playlists else (min(self.playlists) if self.playlists
                                                                            else None)
        self._apply_permissions()
        self._render_library()
        self._render_playlists()
        self._on_status(snap.get("status") or {})
        self._update_session()
        if self._clients_dialog:
            self._clients_dialog.set_clients(self.clients)
        self._guilds_loaded_for = None
        self._maybe_load_guilds()

    def _update_session(self) -> None:
        self.discord.set_session(self.server_info.get("name", "?"), self.me.get("username", "?"),
                                 self.me.get("role", "user"), self.api.state, len(self.clients))
        self.setWindowTitle(f"{APP_NAME} – {self.server_info.get('name', '')}")

    def _on_connection(self, state: str) -> None:
        self._update_session()
        if state == "reconnecting":
            self.notify("Verbindung zum Server unterbrochen – verbinde neu …", "warn", 60000)
            self.discord.set_bot_state("engine")
        elif state == "connected":
            self.notify("Mit dem Server verbunden.", "ok", 3000)

    def _on_auth_failed(self, code: str, message: str, _setup: bool) -> None:
        if self._closing or not self.isVisible():
            return
        QTimer.singleShot(0, lambda: self._relogin(message))

    def _relogin(self, message: str) -> None:
        snap = self.relogin(message)
        if snap is None:
            self._closing = True
            self.close()
        else:
            self.apply_snapshot(snap)

    # ============================================================== Rendern
    def _render_library(self) -> None:
        self.library.set_songs(sorted(self.songs.values(), key=lambda s: s.added_at or "", reverse=True))

    def _entries(self, playlist_id) -> list[PlaylistEntry]:
        pl = self.playlists.get(playlist_id)
        if not pl:
            return []
        return [PlaylistEntry(e["entry_id"], e["position"], self.songs[e["song_id"]])
                for e in pl.get("entries", []) if e["song_id"] in self.songs]

    def _render_playlists(self) -> None:
        pls = [Playlist(id=p["id"], name=p["name"], created_at=p.get("created_at", ""))
               for p in sorted(self.playlists.values(), key=lambda p: p["id"])]
        self.playlist.set_playlists(pls, self.view_playlist_id)
        self._render_entries()

    def _render_entries(self) -> None:
        self.playlist.set_entries(self._entries(self.view_playlist_id))
        self._update_active_marker()

    def _update_active_marker(self) -> None:
        pb = self.status.get("playback") or {}
        active = pb.get("playlist_id")
        is_active = active == self.view_playlist_id
        self.playlist.set_active(is_active, (self.playlists.get(active) or {}).get("name"))
        track = pb.get("track") or {}
        self.playlist.set_current_entry(track.get("entry_id") if is_active and pb.get("state") != "stopped" else None)

    # ============================================================== Ereignisse
    def _on_event(self, name: str, data: dict) -> None:
        by = data.get("by")
        mine = by == self.me.get("username")
        if name == "status":
            self._on_status(data)
        elif name == "playback":
            if data.get("by") and not mine and data.get("action") in ACTION_TEXT:
                title = f" („{data.get('title')}“)" if data.get("title") and data["action"] != "volume_changed" else ""
                self.notify(f"{data['by']} {ACTION_TEXT[data['action']]}{title}", "info", 5000)
        elif name in ("song_added", "song_updated"):
            song = Song.from_dict(data["song"])
            self.songs[song.id] = song
            self._render_library()
            self._render_entries()
            if name == "song_added" and not mine:
                self.notify(f"Neuer Song von {by or 'jemandem'}: {song.title}", "ok", 5000)
        elif name == "song_deleted":
            self.songs.pop(data.get("song_id"), None)
            self._render_library()
            self._render_entries()
        elif name in ("playlist_created", "playlist_updated"):
            pl = data["playlist"]
            self.playlists[pl["id"]] = pl
            if name == "playlist_created" or data.get("change") == "renamed":
                self._render_playlists()
            elif pl["id"] == self.view_playlist_id:
                self._render_entries()
            if data.get("change") == "conflict":
                self.notify("Die Wiedergabeliste wurde inzwischen geändert – Ansicht aktualisiert.", "warn")
        elif name == "playlist_deleted":
            self.playlists.pop(data.get("playlist_id"), None)
            if self.view_playlist_id not in self.playlists and self.playlists:
                self.view_playlist_id = min(self.playlists)
            self._render_playlists()
        elif name == "clients_changed":
            self.clients = data.get("clients", [])
            self._update_session()
            if self._clients_dialog:
                self._clients_dialog.set_clients(self.clients)
        elif name == "settings_changed":
            self.server_settings = data
        elif name == "users_changed":
            if self._users_dialog:
                self._users_dialog.refresh()
        elif name == "error":
            code, msg = data.get("code", ""), data.get("message", "")
            if code in IMPORTANT_ERRORS:
                self.alert("Discord", msg)
            else:
                self.notify(msg, "error", 12000)

    def _on_status(self, st: dict) -> None:
        if not st:
            return
        self.status = st
        bot = st.get("bot") or {}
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
        if pb.get("volume") is not None and not self.player.volume.isSliderDown() \
                and not self.player._vol_timer.isActive():
            self.player.set_volume(float(pb["volume"]))
        if track:
            sub = track.get("artist") or SourceType.LABELS.get(track.get("source_type"), "")
            self.player.set_track(track.get("title"), sub, None)
            self._show_thumbnail(track)
        else:
            self.player.set_track(None)
            self._thumb_song = None
        channel = (voice.get("channel") or {}).get("name")
        texts = {"loading": ("Lade …", theme.WARNING),
                 "playing": (f"Läuft in #{channel}" if channel else "Läuft", theme.SUCCESS),
                 "paused": ("Pausiert", theme.MUTED),
                 "interrupted": ("Unterbrochen – warte auf Sprachverbindung …", theme.WARNING),
                 "stopped": ("", None)}
        self.player.set_state_text(*texts.get(state, ("", None)))
        self.player.set_progress(float(pb.get("position") or 0), pb.get("duration"))
        self.player.set_seekable(state in ("playing", "paused") and bool(pb.get("duration")))
        self._update_active_marker()
        self._maybe_load_guilds()

    def _show_thumbnail(self, track: dict) -> None:
        sid = track.get("song_id")
        if sid == self._thumb_song:
            return
        self._thumb_song = sid
        if not track.get("has_thumbnail"):
            self.player.set_thumbnail_data(None)
            return
        if sid in self._thumb_cache:
            self.player.set_thumbnail_data(self._thumb_cache[sid])
            return

        def got(data, s=sid):
            self._thumb_cache[s] = data
            if self._thumb_song == s:
                self.player.set_thumbnail_data(data)
        self.api.fetch_thumbnail(sid, got)

    # =============================================================== Discord
    def _maybe_load_guilds(self) -> None:
        bot = (self.status.get("bot") or {})
        if bot.get("state") == "online" and self._guilds_loaded_for != bot.get("user"):
            self._guilds_loaded_for = bot.get("user")
            self.load_guilds()

    def load_guilds(self) -> None:
        self._cmd("list_guilds", on_ok=lambda guilds: self.discord.set_guilds(
            guilds, (self.status.get("voice") or {}).get("guild", {}).get("id") if (self.status.get("voice") or {})
            .get("guild") else self.server_settings.get("last_guild")))

    def load_channels(self, guild_id: str) -> None:
        voice_ch = ((self.status.get("voice") or {}).get("channel") or {}).get("id")
        self._cmd("list_channels", {"guild_id": guild_id},
                  on_ok=lambda chans: self.discord.set_channels(chans, voice_ch or
                                                                self.server_settings.get("last_channel")))

    # ============================================================ Wiedergabe
    def play_pause(self) -> None:
        pb = self.status.get("playback") or {}
        state = pb.get("state", "stopped")
        if state == "playing":
            self._cmd("pause")
        elif state == "paused":
            self._cmd("resume")
        elif state == "loading":
            return
        elif pb.get("playlist_id") != self.view_playlist_id and self.view_playlist_id is not None:
            self._cmd("play_playlist", {"playlist_id": self.view_playlist_id})
        else:
            self._cmd("play", {})

    def play_entry(self, entry_id: int) -> None:
        self._cmd("play", {"playlist_id": self.view_playlist_id, "entry_id": entry_id})

    def play_song_now(self, song_id: str) -> None:
        entry = next((e for e in self._entries(self.view_playlist_id) if e.song.id == song_id), None)
        if entry:
            self.play_entry(entry.entry_id)
            return
        if not self.can("users_can_edit_playlists"):
            self.notify("Der Song ist nicht in der Wiedergabeliste, und du darfst sie nicht bearbeiten.", "warn")
            return

        def added(pl):
            if pl:
                self.playlists[pl["id"]] = pl
                last = [e for e in pl["entries"] if e["song_id"] == song_id]
                if last:
                    self.play_entry(last[-1]["entry_id"])
        self._cmd("add_to_playlist", {"playlist_id": self.view_playlist_id, "song_ids": [song_id]}, on_ok=added)

    def cycle_repeat(self) -> None:
        current = (self.status.get("playback") or {}).get("repeat", "off")
        mode = REPEAT_CYCLE.get(current, "off")
        self.player.set_repeat(mode)
        self._cmd("set_repeat", {"mode": mode})

    # ============================================================ Bibliothek
    def open_add_dialog(self, files: list[str] | None = None) -> None:
        if not self.can("users_can_upload"):
            self.notify("Du darfst keine Songs hinzufügen.", "warn")
            return
        if self._add_dialog is None:
            self._add_dialog = AddSongDialog(self.api, lambda: self.view_playlist_id,
                                             self.server_info.get("upload_formats") or ["mp3", "mp4"],
                                             self.server_info.get("max_upload_mb", 200),
                                             self.can("users_can_edit_playlists"), self)
            self._add_dialog.finished.connect(lambda _r: setattr(self, "_add_dialog", None))
        self._add_dialog.show()
        self._add_dialog.raise_()
        self._add_dialog.activateWindow()
        if files:
            self._add_dialog.upload_files(files)

    def add_songs_to_playlist(self, song_ids: list[str]) -> None:
        if self.view_playlist_id is None:
            return
        self._cmd("add_to_playlist", {"playlist_id": self.view_playlist_id, "song_ids": song_ids},
                  on_ok=lambda _r: self.notify(f"{len(song_ids)} Song(s) hinzugefügt.", "ok", 3000))

    def delete_songs(self, song_ids: list[str]) -> None:
        if not song_ids or not self.is_admin:
            return
        if QMessageBox.question(self, "Songs löschen",
                                f"{len(song_ids)} Song(s) für ALLE Nutzer aus der Bibliothek, allen Wiedergabelisten "
                                "und dem Server-Speicher löschen?") != QMessageBox.StandardButton.Yes:
            return
        for sid in song_ids:
            self._cmd("delete_song", {"song_id": sid})

    def edit_song(self, song_id: str) -> None:
        song = self.songs.get(song_id)
        if not song:
            return
        dlg = SongEditDialog(song, self)
        if dlg.exec():
            self._cmd("update_song", {"song_id": song_id, **dlg.values()})

    def download_song(self, song_id: str) -> None:
        song = self.songs.get(song_id)
        if not song:
            return
        default = str(Path.home() / "Downloads" / (song.original_filename or f"{song.title}.{song.file_format or 'mp3'}"))
        target, _ = QFileDialog.getSaveFileName(self, "Song speichern", default)
        if not target:
            return
        self.notify(f"Lade {song.title} herunter …", "info", 60000)
        self.api.download(song_id, target, lambda got, total: None,
                          lambda ok, msg: self.notify(f"Gespeichert: {msg}" if ok else f"Download fehlgeschlagen: {msg}",
                                                      "ok" if ok else "error"))

    # ======================================================= Wiedergabelisten
    def select_playlist(self, playlist_id: int) -> None:
        if playlist_id != self.view_playlist_id:
            self.view_playlist_id = playlist_id
            self.settings.view_playlist_id = playlist_id
            self._render_entries()

    def create_playlist(self) -> None:
        name, ok = QInputDialog.getText(self, "Neue Wiedergabeliste", "Name:")
        if ok and name.strip():
            def created(pl):
                if pl:
                    self.playlists[pl["id"]] = pl
                    self.view_playlist_id = pl["id"]
                    self._render_playlists()
            self._cmd("create_playlist", {"name": name.strip()}, on_ok=created)

    def rename_playlist(self) -> None:
        pl = self.playlists.get(self.view_playlist_id)
        if not pl:
            return
        name, ok = QInputDialog.getText(self, "Wiedergabeliste umbenennen", "Name:", text=pl["name"])
        if ok and name.strip():
            self._cmd("rename_playlist", {"playlist_id": pl["id"], "name": name.strip()})

    def delete_playlist(self) -> None:
        pl = self.playlists.get(self.view_playlist_id)
        if not pl:
            return
        if QMessageBox.question(self, "Wiedergabeliste löschen",
                                f"„{pl['name']}“ für alle löschen? Die Songs bleiben in der Bibliothek.") \
                == QMessageBox.StandardButton.Yes:
            self._cmd("delete_playlist", {"playlist_id": pl["id"]})

    def reorder_entries(self, entry_ids: list[int]) -> None:
        pl = self.playlists.get(self.view_playlist_id)
        if not pl:
            return
        self._cmd("reorder_playlist", {"playlist_id": pl["id"], "entry_ids": entry_ids,
                                       "revision": pl.get("revision")},
                  on_error=lambda code, msg: (self._render_entries(), False)[1])

    def clear_playlist(self) -> None:
        pl = self.playlists.get(self.view_playlist_id)
        if pl and pl.get("entries") and QMessageBox.question(
                self, "Wiedergabeliste leeren", f"Alle Songs aus „{pl['name']}“ für alle entfernen?") \
                == QMessageBox.StandardButton.Yes:
            self._cmd("clear_playlist", {"playlist_id": pl["id"]})

    # ============================================================== Dialoge
    def open_settings(self) -> None:
        dlg = SettingsDialog(self.api, self.server_info, self.server_settings, self.is_admin,
                             self.settings.mode == MODE_HOST, bool(self.status.get("ffmpeg", True)), self)
        dlg.exec()

    def open_clients(self) -> None:
        self._clients_dialog = ClientsDialog(self.api, self.clients, self.client_id, self.is_admin, self)
        self._clients_dialog.finished.connect(lambda _r: setattr(self, "_clients_dialog", None))
        self._clients_dialog.show()

    def open_users(self) -> None:
        if not self.is_admin:
            return
        self._users_dialog = UsersDialog(self.api, self.me, self)
        self._users_dialog.finished.connect(lambda _r: setattr(self, "_users_dialog", None))
        self._users_dialog.show()

    def open_account(self) -> None:
        result = AccountDialog(self.api, self.me.get("username", ""), self).exec()
        if result in (AccountDialog.LOGOUT, AccountDialog.SWITCH):
            if result == AccountDialog.LOGOUT:
                forget_session(self.settings.effective_url, self.settings.username)
                self.api.logout()
            self.api.close()
            self._relogin("Abgemeldet." if result == AccountDialog.LOGOUT else "")

    # =========================================================== Drag & Drop
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        formats = {f".{f}" for f in (self.server_info.get("upload_formats") or ["mp3", "mp4"])}
        files = [u.toLocalFile() for u in event.mimeData().urls()
                 if u.isLocalFile() and Path(u.toLocalFile()).suffix.lower() in formats]
        if files:
            self.open_add_dialog(files)
            event.acceptProposedAction()

    # ============================================================== Fenster
    def _restore_geometry(self) -> None:
        if self.settings.window_geometry:
            self.restoreGeometry(QByteArray.fromBase64(self.settings.window_geometry.encode()))
        else:
            self.resize(1340, 840)

    def closeEvent(self, event) -> None:
        self._closing = True
        self.settings.window_geometry = bytes(self.saveGeometry().toBase64()).decode()
        self.settings.view_playlist_id = self.view_playlist_id
        save_settings(self.settings)
        self.api.close()      # nur dieser Client trennt sich – Server und Bot laufen weiter
        super().closeEvent(event)
