"""Zentrale Steuerung: führt alle Befehle aller Clients aus und verteilt Änderungen.

* Es gibt genau eine :class:`ServerCore` pro Server-Prozess und genau einen Discord-Bot dahinter.
* Jeder Befehl wird zuerst auf Berechtigung geprüft, dann ausgeführt; erst nach Erfolg gehen Ereignisse
  an alle verbundenen Clients.
* Wiedergabebefehle laufen in der Reihenfolge ihres Eingangs durch die Sperre des Playback-Service;
  der zuletzt verarbeitete Befehl bestimmt den Zustand.
* Playlist-Änderungen sind Datenbanktransaktionen mit Revisionszähler (Konflikterkennung beim Umsortieren).
* Jeder Client hat eine eigene Sende-Warteschlange; ein langsamer Client bremst die anderen nicht.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..config import secrets
from ..config.settings import APP_VERSION, ServerConfig, load_dotenv
from ..engine.service import CommandError, EngineService, PlaybackState
from ..library.database import ConflictError, DatabaseError, LibraryDatabase
from ..library.models import Song, User, now_iso
from .auth import ADMIN, EDIT_PLAYLISTS, EDIT_SONGS, PLAY, UPLOAD, VIEW, AuthError, AuthService, Permissions, allowed
from .library import CentralLibrary, LibraryError

log = logging.getLogger(__name__)
_client_ids = itertools.count(1)
PERSIST_INTERVAL = 5.0
SEND_QUEUE_MAX = 1000


@dataclass
class ClientConnection:
    user: User
    ip: str
    name: str
    token_hash: str | None
    send_raw: Callable[[str], Awaitable[None]]
    close: Callable[[int, str], Awaitable[None]]
    id: int = field(default_factory=lambda: next(_client_ids))
    connected_at: str = field(default_factory=now_iso)
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(SEND_QUEUE_MAX))
    writer: asyncio.Task | None = None

    def public(self) -> dict:
        return {"id": self.id, "user": self.user.username, "role": self.user.role, "ip": self.ip,
                "name": self.name, "connected_at": self.connected_at}

    def send(self, message: dict) -> None:
        try:
            self.queue.put_nowait(json.dumps(message, ensure_ascii=False, separators=(",", ":")))
        except asyncio.QueueFull:
            log.warning("Client %s reagiert nicht – Verbindung wird getrennt", self.id)
            asyncio.ensure_future(self.close(4008, "Client zu langsam"))

    async def run_writer(self) -> None:
        try:
            while True:
                text = await self.queue.get()
                await self.send_raw(text)
        except (asyncio.CancelledError, ConnectionError, RuntimeError):
            pass


Handler = Callable[..., Awaitable[Any]]


class ServerCore:
    def __init__(self, db: LibraryDatabase, library: CentralLibrary, auth: AuthService, perms: Permissions,
                 config: ServerConfig):
        self.db = db
        self.library = library
        self.auth = auth
        self.perms = perms
        self.config = config
        self.service: EngineService | None = None
        self.clients: dict[int, ClientConnection] = {}
        self.active_playlist_id: int | None = None
        self._last_status: dict = {}
        self._last_persist = 0.0
        self._last_actor: tuple[str, float] | None = None
        self._persist_task: asyncio.Task | None = None
        self.shutdown_requested = asyncio.Event()
        self._commands: dict[str, tuple[str, Handler]] = {
            # Wiedergabe
            "get_status": (VIEW, self._get_status), "play": (PLAY, self._play), "pause": (PLAY, self._engine),
            "resume": (PLAY, self._engine), "toggle_pause": (PLAY, self._engine), "stop": (PLAY, self._engine),
            "next": (PLAY, self._engine), "previous": (PLAY, self._engine), "seek": (PLAY, self._engine),
            "set_volume": (PLAY, self._engine), "set_shuffle": (PLAY, self._engine),
            "set_repeat": (PLAY, self._engine), "play_playlist": (PLAY, self._play_playlist),
            "set_active_playlist": (PLAY, self._set_active_cmd),
            # Discord
            "list_guilds": (VIEW, self._engine), "list_channels": (VIEW, self._engine),
            "join": (PLAY, self._join), "leave": (PLAY, self._engine),
            "connect": (ADMIN, self._connect), "disconnect": (ADMIN, self._engine),
            # Bibliothek
            "list_songs": (VIEW, self._list_songs), "get_song": (VIEW, self._get_song),
            "import_url": (UPLOAD, self._import_url), "update_song": (EDIT_SONGS, self._update_song),
            "delete_song": (ADMIN, self._delete_song),
            # Wiedergabelisten
            "list_playlists": (VIEW, self._list_playlists), "get_playlist": (VIEW, self._get_playlist),
            "create_playlist": (EDIT_PLAYLISTS, self._create_playlist),
            "rename_playlist": (EDIT_PLAYLISTS, self._rename_playlist),
            "delete_playlist": (ADMIN, self._delete_playlist),
            "add_to_playlist": (EDIT_PLAYLISTS, self._add_to_playlist),
            "remove_entries": (EDIT_PLAYLISTS, self._remove_entries),
            "move_entry": (EDIT_PLAYLISTS, self._move_entry),
            "reorder_playlist": (EDIT_PLAYLISTS, self._reorder_playlist),
            "clear_playlist": (EDIT_PLAYLISTS, self._clear_playlist),
            # Clients, Benutzer, Server
            "list_clients": (VIEW, self._list_clients), "kick_client": (ADMIN, self._kick_client),
            "list_users": (ADMIN, self._list_users), "create_user": (ADMIN, self._create_user),
            "update_user": (ADMIN, self._update_user), "delete_user": (ADMIN, self._delete_user),
            "change_password": (VIEW, self._change_password),
            "get_server_settings": (VIEW, self._get_settings), "set_server_settings": (ADMIN, self._set_settings),
            "server_info": (VIEW, self._server_info), "snapshot": (VIEW, self._snapshot_cmd),
            "ping": (VIEW, self._ping), "shutdown_server": (ADMIN, self._shutdown),
        }

    # ================================================================ Clients
    def register(self, conn: ClientConnection) -> None:
        self.clients[conn.id] = conn
        conn.writer = asyncio.create_task(conn.run_writer())
        log.info("Client verbunden: #%d %s (%s, %s)", conn.id, conn.user.username, conn.name, conn.ip)
        self.broadcast("clients_changed", {"clients": self.client_list()})

    def unregister(self, conn: ClientConnection) -> None:
        if self.clients.pop(conn.id, None) is not None:
            log.info("Client getrennt: #%d %s", conn.id, conn.user.username)
            self.broadcast("clients_changed", {"clients": self.client_list()})
        if conn.writer:
            conn.writer.cancel()

    def client_list(self) -> list[dict]:
        return [c.public() for c in self.clients.values()]

    def broadcast(self, event: str, data: dict, *, admins_only: bool = False) -> None:
        msg = {"type": "event", "event": event, "data": data}
        for conn in list(self.clients.values()):
            if admins_only and conn.user.role != "admin":
                continue
            conn.send(msg)

    # ================================================================ Snapshot
    def snapshot(self, user: User) -> dict:
        return {
            "me": {"username": user.username, "role": user.role, "id": user.id},
            "server": self._server_info_dict(),
            "status": self.status(),
            "songs": [s.to_public() for s in self.db.list_songs()],
            "playlists": self.library.all_playlists(),
            "clients": self.client_list(),
            "settings": self._settings_dict(),
        }

    def status(self) -> dict:
        st = self.service.status() if self.service else {}
        st.setdefault("playback", {})["playlist_id"] = self.active_playlist_id
        return st

    # ================================================================ Ausführung
    async def execute(self, user: User, cmd: str, args: dict | None = None, client: ClientConnection | None = None):
        entry = self._commands.get(cmd)
        if entry is None:
            raise CommandError("unknown_command", f"Unbekannter Befehl: {cmd}")
        capability, handler = entry
        if not allowed(user, capability, self.perms):
            raise CommandError("forbidden", "Dafür fehlen dir die Berechtigungen." +
                               (" (nur Administratoren)" if capability == ADMIN else ""))
        args = args or {}
        if not isinstance(args, dict):
            raise CommandError("bad_args", "Argumente müssen ein Objekt sein")
        if capability == PLAY:
            self._last_actor = (user.username, time.monotonic())
        try:
            return await handler(user=user, cmd=cmd, client=client, **args)
        except TypeError as exc:
            raise CommandError("bad_args", f"Ungültige Argumente für {cmd}: {exc}")
        except ConflictError as exc:
            raise CommandError("conflict", str(exc))
        except LibraryError as exc:
            raise CommandError(exc.code, exc.message)
        except AuthError as exc:
            raise CommandError(exc.code, exc.message)
        except DatabaseError as exc:
            raise CommandError("database", str(exc))

    # ================================================================ Engine-Ereignisse
    def on_engine_event(self, name: str, data: dict) -> None:
        if name == "status":
            data.setdefault("playback", {})["playlist_id"] = self.active_playlist_id
            self._derive_playback_events(data)
            self.broadcast("status", data)
            self._persist(data)
        elif name == "media_saved":
            asyncio.ensure_future(self._register_dm_files(data.get("files", [])))
        else:
            self.broadcast(name, data)

    def _actor(self) -> str | None:
        if self._last_actor and time.monotonic() - self._last_actor[1] < 3:
            return self._last_actor[0]
        return None

    def _derive_playback_events(self, st: dict) -> None:
        pb = st.get("playback") or {}
        old = self._last_status.get("playback") or {}
        events = []
        state, old_state = pb.get("state"), old.get("state")
        if state != old_state:
            action = {"playing": "resumed" if old_state == "paused" else "started", "paused": "paused",
                      "stopped": "stopped"}.get(state)
            if action:
                events.append(action)
        entry = (pb.get("track") or {}).get("entry_id")
        old_entry = (old.get("track") or {}).get("entry_id")
        if entry != old_entry and entry is not None and old_entry is not None and state in ("playing", "loading"):
            events.append("track_changed")
        if old and pb.get("volume") != old.get("volume"):
            events.append("volume_changed")
        for action in events:
            self.broadcast("playback", {"action": action, "by": self._actor(),
                                        "title": (pb.get("track") or {}).get("title"), "volume": pb.get("volume")})
        self._last_status = {"playback": {k: pb.get(k) for k in ("state", "volume")} | {"track": pb.get("track")}}

    def _persist(self, st: dict) -> None:
        pb = st.get("playback") or {}
        try:
            for key, value in (("volume", pb.get("volume")), ("shuffle", "1" if pb.get("shuffle") else "0"),
                               ("repeat", pb.get("repeat"))):
                if value is not None and self.db.get_setting(key) != str(value):
                    self.db.set_setting(key, value)
            track = pb.get("track") or {}
            if track.get("entry_id") is not None and self.db.get_setting("last_entry_id") != str(track["entry_id"]):
                self.db.set_setting("last_entry_id", track["entry_id"])
            now = time.monotonic()
            if pb.get("state") in ("playing", "paused") and now - self._last_persist > PERSIST_INTERVAL:
                self._last_persist = now
                self.db.set_setting("last_position", round(float(pb.get("position") or 0), 1))
        except DatabaseError as exc:
            log.warning("Wiedergabestatus konnte nicht gespeichert werden: %s", exc)

    async def _register_dm_files(self, files: list[str]) -> None:
        from pathlib import Path
        for f in files:
            try:
                song, created = await asyncio.to_thread(self.library.register_file, Path(f), "discord-dm")
            except (LibraryError, DatabaseError, OSError) as exc:
                log.warning("DM-Datei %s nicht übernommen: %s", f, exc)
                continue
            if created and song:
                self.broadcast("song_added", {"song": song.to_public(), "by": "Discord-DM"})

    # ================================================================ Start/Stopp
    async def startup(self) -> None:
        playlists = self.db.list_playlists()
        wanted = self.db.get_setting("active_playlist_id") or self.db.get_setting("current_playlist")
        ids = {p.id for p in playlists}
        active = int(wanted) if wanted and wanted.isdigit() and int(wanted) in ids else playlists[0].id
        try:
            last_entry = int(self.db.get_setting("last_entry_id") or 0) or None
        except ValueError:
            last_entry = None
        svc = self.service
        try:
            await svc.cmd_set_volume(float(self.db.get_setting("volume", "0.5") or 0.5))
            await svc.cmd_set_shuffle(self.db.get_setting("shuffle", "0") == "1")
            await svc.cmd_set_repeat(self.db.get_setting("repeat", "off") or "off")
        except (CommandError, ValueError):
            pass
        await self.set_active_playlist(active, current_entry_id=last_entry)
        try:
            pos = float(self.db.get_setting("last_position", "0") or 0)
        except ValueError:
            pos = 0.0
        if last_entry:
            svc.resume_hint = (last_entry, pos)
        if self.db.get_setting("auto_connect", "1") == "1" and secrets.get_token():
            try:
                await svc.cmd_connect()
                guild, channel = self.db.get_setting("last_guild"), self.db.get_setting("last_channel")
                if self.db.get_setting("auto_join", "1") == "1" and guild and channel:
                    await svc.cmd_join(guild, channel)
            except CommandError as exc:
                log.warning("Automatische Discord-Verbindung fehlgeschlagen: %s", exc.message)

    async def close_all(self) -> None:
        for conn in list(self.clients.values()):
            try:
                await conn.close(1001, "Server wird beendet")
            except Exception:
                pass

    # ================================================================ Wiedergabe
    async def set_active_playlist(self, playlist_id: int, current_entry_id=None) -> None:
        if self.db.get_playlist(playlist_id) is None:
            raise CommandError("not_found", "Die Wiedergabeliste existiert nicht (mehr).")
        changed = playlist_id != self.active_playlist_id
        self.active_playlist_id = playlist_id
        if changed:
            self.db.set_setting("active_playlist_id", playlist_id)
        await self.service.cmd_set_queue(tracks=self.library.queue_items(playlist_id), current_entry_id=current_entry_id)

    async def _refresh_queue_if_active(self, playlist_ids) -> None:
        if self.active_playlist_id in set(playlist_ids):
            await self.service.cmd_set_queue(tracks=self.library.queue_items(self.active_playlist_id))

    async def _get_status(self, **_):
        return self.status()

    async def _engine(self, cmd: str, user: User, client=None, **args):
        result = await self.service.handle(cmd, args)
        return self.status() if isinstance(result, dict) and "playback" in result else result

    async def _play(self, user: User, cmd: str, client=None, playlist_id: int | None = None,
                    entry_id: int | None = None, index: int | None = None, start_at: float = 0.0):
        if playlist_id is not None and int(playlist_id) != self.active_playlist_id:
            await self.set_active_playlist(int(playlist_id))
        if entry_id is not None:
            index = self.service.queue.index_of_entry(int(entry_id))
            if index < 0:
                raise CommandError("not_found", "Der Eintrag ist nicht (mehr) in der Wiedergabeliste.")
        args = {"start_at": start_at}
        if index is not None:
            args["index"] = int(index)
        await self.service.handle("play", args)
        return self.status()

    async def _play_playlist(self, user: User, cmd: str, client=None, playlist_id: int = 0, entry_id: int | None = None):
        return await self._play(user, cmd, client, playlist_id=playlist_id, entry_id=entry_id,
                                index=None if entry_id is not None else 0)

    async def _set_active_cmd(self, user: User, cmd: str, client=None, playlist_id: int = 0):
        await self.set_active_playlist(int(playlist_id))
        self.broadcast("status", self.status())
        return self.status()

    async def _join(self, user: User, cmd: str, client=None, guild_id: str = "", channel_id: str = ""):
        await self.service.handle("join", {"guild_id": guild_id, "channel_id": channel_id})
        self.db.set_setting("last_guild", guild_id)
        self.db.set_setting("last_channel", channel_id)
        return self.status()

    async def _connect(self, user: User, cmd: str, client=None, **_ignored):
        # Ein Token wird nie von Clients angenommen oder an sie gesendet – nur die Server-Konfiguration zählt.
        load_dotenv(override=True)
        await self.service.cmd_connect()
        return self.status()

    # ================================================================ Bibliothek
    async def _list_songs(self, user: User, cmd: str, client=None, search: str | None = None):
        return [s.to_public() for s in self.db.list_songs(search)]

    async def _get_song(self, user: User, cmd: str, client=None, song_id: str = ""):
        song = self.db.get_song(song_id)
        if not song:
            raise CommandError("not_found", "Der Song existiert nicht (mehr).")
        return song.to_public()

    async def song_created(self, song: Song, user: User, playlist_id: int | None = None) -> dict:
        """Nach Upload/Import: Ereignis senden und optional zur Wiedergabeliste hinzufügen."""
        self.broadcast("song_added", {"song": song.to_public(), "by": user.username})
        if playlist_id is not None and allowed(user, EDIT_PLAYLISTS, self.perms):
            await self._add_to_playlist(user, "add_to_playlist", None, playlist_id=int(playlist_id),
                                        song_ids=[song.id])
        return song.to_public()

    async def _import_url(self, user: User, cmd: str, client=None, url: str = "", playlist_id: int | None = None):
        song, created = await asyncio.to_thread(self.library.import_url, url, user.username)
        if created:
            await self.song_created(song, user, playlist_id)
        elif playlist_id is not None:
            await self._add_to_playlist(user, cmd, None, playlist_id=int(playlist_id), song_ids=[song.id])
        return {"song": song.to_public(), "created": created}

    async def _update_song(self, user: User, cmd: str, client=None, song_id: str = "", **fields):
        song = self.library.update_song(song_id, **{k: v for k, v in fields.items() if k in ("title", "artist", "album")})
        self.broadcast("song_updated", {"song": song.to_public(), "by": user.username})
        await self._refresh_queue_if_active(self.db.playlists_containing(song_id))
        return song.to_public()

    async def _delete_song(self, user: User, cmd: str, client=None, song_id: str = ""):
        playing = ((self.service.status().get("playback") or {}).get("track") or {}).get("song_id")
        if playing == song_id and self.service.state != PlaybackState.STOPPED:
            await self.service.handle("stop", {})
        song, pids = self.library.delete_song(song_id)
        self.broadcast("song_deleted", {"song_id": song_id, "title": song.title, "by": user.username})
        for pid in pids:
            self._playlist_event("playlist_updated", pid, "song_deleted", user)
        await self._refresh_queue_if_active(pids)
        return {"deleted": song_id}

    # ================================================================ Wiedergabelisten
    def _playlist_event(self, event: str, playlist_id: int, change: str, user: User) -> dict | None:
        pl = self.library.playlist_dict(playlist_id)
        if pl is not None:
            self.broadcast(event, {"playlist": pl, "change": change, "by": user.username})
        return pl

    def _require_playlist(self, playlist_id) -> int:
        try:
            pid = int(playlist_id)
        except (TypeError, ValueError):
            raise CommandError("bad_args", "playlist_id fehlt")
        if self.db.get_playlist(pid) is None:
            raise CommandError("not_found", "Die Wiedergabeliste existiert nicht (mehr).")
        return pid

    async def _list_playlists(self, **_):
        return self.library.all_playlists()

    async def _get_playlist(self, user: User, cmd: str, client=None, playlist_id: int = 0):
        return self.library.playlist_dict(self._require_playlist(playlist_id))

    async def _create_playlist(self, user: User, cmd: str, client=None, name: str = "", description: str | None = None):
        if not (name or "").strip():
            raise CommandError("bad_args", "Bitte einen Namen angeben.")
        pl = self.db.create_playlist(name[:100], description)
        return self._playlist_event("playlist_created", pl.id, "created", user)

    async def _rename_playlist(self, user: User, cmd: str, client=None, playlist_id: int = 0, name: str = "",
                               description: str | None = None):
        pid = self._require_playlist(playlist_id)
        if not (name or "").strip():
            raise CommandError("bad_args", "Bitte einen Namen angeben.")
        self.db.rename_playlist(pid, name[:100], description)
        return self._playlist_event("playlist_updated", pid, "renamed", user)

    async def _delete_playlist(self, user: User, cmd: str, client=None, playlist_id: int = 0):
        pid = self._require_playlist(playlist_id)
        before = {p.id for p in self.db.list_playlists()}
        self.db.delete_playlist(pid)
        self.broadcast("playlist_deleted", {"playlist_id": pid, "by": user.username})
        remaining = self.db.list_playlists()
        for new in [p for p in remaining if p.id not in before]:
            # letzte Liste gelöscht -> Standardliste wurde neu angelegt
            self.broadcast("playlist_created", {"playlist": self.library.playlist_dict(new.id),
                                                "change": "created", "by": user.username})
        if pid == self.active_playlist_id:
            if self.service.state != PlaybackState.STOPPED:
                await self.service.handle("stop", {})
            await self.set_active_playlist(remaining[0].id)
        self.broadcast("status", self.status())
        return {"deleted": pid}

    async def _add_to_playlist(self, user: User, cmd: str, client=None, playlist_id: int = 0,
                               song_ids: list | None = None, at: int | None = None):
        pid = self._require_playlist(playlist_id)
        ids = [str(s) for s in (song_ids or [])]
        if not ids:
            raise CommandError("bad_args", "Keine Songs angegeben.")
        missing = [s for s in ids if self.db.get_song(s) is None]
        if missing:
            raise CommandError("not_found", "Mindestens ein Song existiert nicht (mehr).")
        self.db.add_to_playlist(pid, ids, at)
        await self._refresh_queue_if_active([pid])
        return self._playlist_event("playlist_updated", pid, "added", user)

    async def _remove_entries(self, user: User, cmd: str, client=None, playlist_id: int = 0,
                              entry_ids: list | None = None):
        pid = self._require_playlist(playlist_id)
        self.db.remove_entries([int(e) for e in (entry_ids or [])])
        await self._refresh_queue_if_active([pid])
        return self._playlist_event("playlist_updated", pid, "removed", user)

    async def _move_entry(self, user: User, cmd: str, client=None, playlist_id: int = 0, entry_id: int = 0,
                          index: int = 0):
        pid = self._require_playlist(playlist_id)
        self.db.move_entry(pid, int(entry_id), int(index))
        await self._refresh_queue_if_active([pid])
        return self._playlist_event("playlist_updated", pid, "reordered", user)

    async def _reorder_playlist(self, user: User, cmd: str, client=None, playlist_id: int = 0,
                                entry_ids: list | None = None, revision: int | None = None):
        pid = self._require_playlist(playlist_id)
        try:
            self.db.reorder(pid, [int(e) for e in (entry_ids or [])], None if revision is None else int(revision))
        except ConflictError:
            if client:  # betroffenem Client den aktuellen Stand schicken
                client.send({"type": "event", "event": "playlist_updated",
                             "data": {"playlist": self.library.playlist_dict(pid), "change": "conflict", "by": None}})
            raise
        await self._refresh_queue_if_active([pid])
        return self._playlist_event("playlist_updated", pid, "reordered", user)

    async def _clear_playlist(self, user: User, cmd: str, client=None, playlist_id: int = 0):
        pid = self._require_playlist(playlist_id)
        self.db.clear_playlist(pid)
        await self._refresh_queue_if_active([pid])
        return self._playlist_event("playlist_updated", pid, "cleared", user)

    # ================================================================ Clients & Benutzer
    async def _list_clients(self, **_):
        return self.client_list()

    async def kick(self, client_id: int, revoke: bool, by: str) -> bool:
        conn = self.clients.get(int(client_id))
        if conn is None:
            return False
        if revoke and conn.token_hash:
            self.db.delete_session(conn.token_hash)
        log.info("Client #%d (%s) von %s getrennt%s", conn.id, conn.user.username, by, " und abgemeldet" if revoke else "")
        await conn.close(4001, "Vom Administrator abgemeldet" if revoke else "Vom Administrator getrennt")
        self.unregister(conn)
        return True

    async def _kick_client(self, user: User, cmd: str, client=None, client_id: int = 0, revoke: bool = False):
        if client is not None and int(client_id) == client.id:
            raise CommandError("bad_args", "Du kannst dich nicht selbst trennen.")
        if not await self.kick(client_id, bool(revoke), user.username):
            raise CommandError("not_found", "Dieser Client ist nicht mehr verbunden.")
        return {"kicked": int(client_id)}

    async def _list_users(self, **_):
        return [u.to_public() for u in self.db.list_users()]

    def _admins(self) -> list[User]:
        return [u for u in self.db.list_users() if u.role == "admin" and not u.disabled]

    async def _create_user(self, user: User, cmd: str, client=None, username: str = "", password: str = "",
                           role: str = "user"):
        new = self.auth.create_user(username, password, role)
        self.broadcast("users_changed", {}, admins_only=True)
        return new.to_public()

    async def _update_user(self, user: User, cmd: str, client=None, user_id: int = 0, role: str | None = None,
                           disabled: bool | None = None, password: str | None = None):
        target = self.db.get_user(int(user_id))
        if not target:
            raise CommandError("not_found", "Benutzer nicht gefunden.")
        if role is not None and role not in ("admin", "user"):
            raise CommandError("bad_args", "Unbekannte Rolle")
        demote = (role == "user" or disabled) and target.role == "admin" and not target.disabled
        if demote and len(self._admins()) <= 1:
            raise CommandError("forbidden", "Der letzte Administrator kann nicht herabgestuft oder gesperrt werden.")
        self.db.update_user(target.id, role=role, disabled=disabled)
        if password:
            self.auth.change_password(target.id, password)
        if disabled or password or role:
            await self._drop_user_clients(target.id, revoke=bool(disabled or password))
        self.broadcast("users_changed", {}, admins_only=True)
        return self.db.get_user(target.id).to_public()

    async def _drop_user_clients(self, user_id: int, revoke: bool) -> None:
        if revoke:
            self.db.delete_sessions_of(user_id)
        for conn in [c for c in self.clients.values() if c.user.id == user_id]:
            await conn.close(4001, "Benutzerkonto wurde geändert – bitte neu anmelden")
            self.unregister(conn)

    async def _delete_user(self, user: User, cmd: str, client=None, user_id: int = 0):
        target = self.db.get_user(int(user_id))
        if not target:
            raise CommandError("not_found", "Benutzer nicht gefunden.")
        if target.id == user.id:
            raise CommandError("bad_args", "Du kannst dein eigenes Konto nicht löschen.")
        if target.role == "admin" and len(self._admins()) <= 1:
            raise CommandError("forbidden", "Der letzte Administrator kann nicht gelöscht werden.")
        await self._drop_user_clients(target.id, revoke=True)
        self.db.delete_user(target.id)
        self.broadcast("users_changed", {}, admins_only=True)
        return {"deleted": target.id}

    async def _change_password(self, user: User, cmd: str, client=None, old_password: str = "",
                               new_password: str = ""):
        found = self.db.get_user_auth(user.username)
        from .auth import verify_password
        if not found or not verify_password(old_password, found[1]):
            raise CommandError("auth_failed", "Das bisherige Passwort ist falsch.")
        self.auth.change_password(user.id, new_password, revoke_sessions=False)
        return {"changed": True}

    # ================================================================ Server
    def _settings_dict(self) -> dict:
        return {"auto_connect": self.db.get_setting("auto_connect", "1") == "1",
                "auto_join": self.db.get_setting("auto_join", "1") == "1",
                "token_configured": bool(secrets.get_token()),
                "last_guild": self.db.get_setting("last_guild"), "last_channel": self.db.get_setting("last_channel")}

    async def _get_settings(self, **_):
        return self._settings_dict()

    async def _set_settings(self, user: User, cmd: str, client=None, auto_connect: bool | None = None,
                            auto_join: bool | None = None):
        if auto_connect is not None:
            self.db.set_setting("auto_connect", "1" if auto_connect else "0")
        if auto_join is not None:
            self.db.set_setting("auto_join", "1" if auto_join else "0")
        self.broadcast("settings_changed", self._settings_dict())
        return self._settings_dict()

    def _server_info_dict(self) -> dict:
        return {"name": self.config.server_name, "version": APP_VERSION, "port": self.config.port,
                "scheme": self.config.scheme, "addresses": local_addresses(),
                "permissions": {"users_can_upload": self.perms.users_can_upload,
                                "users_can_edit_playlists": self.perms.users_can_edit_playlists,
                                "users_can_edit_songs": self.perms.users_can_edit_songs},
                "upload_formats": list(self.config.upload_formats),
                "max_upload_mb": self.config.max_upload_bytes // (1024 * 1024)}

    async def _server_info(self, **_):
        return self._server_info_dict()

    async def _snapshot_cmd(self, user: User, **_):
        return self.snapshot(user)

    async def _ping(self, **_):
        return {"pong": True}

    async def _shutdown(self, user: User, **_):
        log.info("Server-Stopp angefordert von %s", user.username)
        asyncio.get_running_loop().call_later(0.3, self.shutdown_requested.set)
        return {"shutdown": True}


def local_addresses() -> list[str]:
    """IP-Adressen des Servers (LAN und Tailscale 100.x), damit Clients wissen, wohin sie sich verbinden."""
    addrs: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addrs.add(info[4][0])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))   # kein Paketversand, nur Routing-Ermittlung
            addrs.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(a for a in addrs if not a.startswith("127."))
