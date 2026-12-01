"""Steuerlogik der Audio-Engine: Befehle, Wiedergabezustand, automatischer Songwechsel.

Unabhängig von Oberfläche und Discord: Ein :class:`VoiceBackend` übernimmt die
eigentliche Übertragung, ein ``emit``-Callback verteilt Statusereignisse.

Schutz gegen gleichzeitige Wiedergabe: Jede gestartete Wiedergabe bekommt eine
Generationsnummer. Vor jedem Start wird die laufende Wiedergabe gestoppt, und
Rückmeldungen veralteter Generationen werden ignoriert.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Callable

from ..application.play_queue import PlayQueue, RepeatMode
from ..config import secrets
from ..sources.base import SourceError
from ..sources.registry import SourceRegistry
from .backend import BackendError, BackendListener, BotState, VoiceBackend

log = logging.getLogger(__name__)

MIN_FRAMES_FOR_SUCCESS = 5      # < 100 ms Audio gilt als fehlgeschlagene Wiedergabe
PREVIOUS_RESTART_THRESHOLD = 3.0
RESOLVE_TIMEOUT = 45
TICK_INTERVAL = 0.5
MAX_VOLUME = 1.5


class PlaybackState:
    STOPPED = "stopped"
    LOADING = "loading"
    PLAYING = "playing"
    PAUSED = "paused"
    INTERRUPTED = "interrupted"   # Sprachverbindung verloren, wird nach Wiederverbindung fortgesetzt


class CommandError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


PUBLIC_TRACK_KEYS = ("entry_id", "song_id", "title", "artist", "source_type", "duration", "has_thumbnail")


class EngineService(BackendListener):
    def __init__(self, backend: VoiceBackend, registry: SourceRegistry, ffmpeg: str | None,
                 emit: Callable[[str, dict], None]):
        self.backend = backend
        backend.listener = self
        self.registry = registry
        self.ffmpeg = ffmpeg
        self.emit = emit
        self.queue = PlayQueue()
        self.state = PlaybackState.STOPPED
        self.volume = 0.5
        self._gen = 0
        self._now_playing: dict | None = None
        self._start_offset = 0.0
        self._duration: float | None = None
        self._failures = 0
        self._resume_position: float | None = None
        self._play_lock = asyncio.Lock()
        self._conn_lock = asyncio.Lock()
        self._tick_task: asyncio.Task | None = None
        self._start_task: asyncio.Task | None = None
        self._closed = False
        # (entry_id, Position): beim ersten Play nach einem Neustart an dieser Stelle fortsetzen
        self.resume_hint: tuple | None = None

    # ================================================================ Status
    def position(self) -> float:
        if self.state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            pos = self.backend.position()
            if pos is not None:
                return pos
        if self.state == PlaybackState.INTERRUPTED and self._resume_position is not None:
            return self._resume_position
        return self._start_offset if self.state == PlaybackState.LOADING else 0.0

    def status(self) -> dict:
        track = self._now_playing if self.state != PlaybackState.STOPPED else self.queue.current()
        public = {k: track.get(k) for k in PUBLIC_TRACK_KEYS} if track else None
        return {
            "bot": {"state": self.backend.bot_state, "user": self.backend.bot_user, "error": self.backend.bot_error},
            "voice": self.backend.voice_info(),
            "playback": {
                "state": self.state,
                "track": public,
                "index": self.queue.current_index,
                "position": round(self.position(), 2),
                "duration": self._duration if self.state != PlaybackState.STOPPED else (track or {}).get("duration"),
                "volume": self.volume,
                "shuffle": self.queue.shuffle,
                "repeat": self.queue.repeat,
                "queue_length": len(self.queue),
            },
            "ffmpeg": bool(self.ffmpeg),
        }

    def _push(self) -> None:
        if not self._closed:
            self.emit("status", self.status())

    def _error(self, code: str, message: str) -> None:
        log.warning("Fehler [%s]: %s", code, message)
        self.emit("error", {"code": code, "message": message})

    # ======================================================== BackendListener
    def backend_changed(self) -> None:
        self._push()

    def backend_error(self, code: str, message: str) -> None:
        self._error(code, message)
        self._push()

    def voice_lost(self) -> None:
        if self.state in (PlaybackState.PLAYING, PlaybackState.PAUSED, PlaybackState.LOADING):
            self._resume_position = self.position()
            self._gen += 1  # Rückmeldungen der abgebrochenen Wiedergabe ignorieren
            self.state = PlaybackState.INTERRUPTED
            log.info("Sprachverbindung verloren – Wiedergabe unterbrochen bei %.1fs", self._resume_position)
        self._push()

    def voice_restored(self) -> None:
        if self.state == PlaybackState.INTERRUPTED and self.queue.current() is not None:
            pos = self._resume_position or 0.0
            self._resume_position = None
            log.info("Sprachverbindung wiederhergestellt – setze bei %.1fs fort", pos)
            self._begin(start_at=pos)
        self._push()

    def media_saved(self, paths: list[str]) -> None:
        """Per Discord-DM empfangene Dateien wurden im Songs-Ordner gespeichert."""
        self.emit("media_saved", {"files": list(paths)})

    # ============================================================== Befehle
    async def handle(self, cmd: str, args: dict) -> object:
        handler = getattr(self, f"cmd_{cmd}", None)
        if handler is None:
            raise CommandError("unknown_command", f"Unbekannter Befehl: {cmd}")
        if not isinstance(args, dict):
            raise CommandError("bad_args", "Argumente müssen ein Objekt sein")
        try:
            return await handler(**args)
        except TypeError as exc:
            raise CommandError("bad_args", f"Ungültige Argumente für {cmd}: {exc}")
        except BackendError as exc:
            raise CommandError(exc.code, exc.message)

    async def cmd_ping(self):
        return {"pong": True}

    async def cmd_get_status(self):
        return self.status()

    # ------------------------------------------------------------ Discord
    async def cmd_connect(self, token: str | None = None):
        token = (token or secrets.get_token() or "").strip()
        if not token:
            raise CommandError("no_token", "Kein Discord-Bot-Token hinterlegt. Bitte in den Einstellungen eintragen.")
        secrets.register_secret(token)
        async with self._conn_lock:
            if self.backend.bot_state == BotState.ONLINE:
                return self.status()
            await self.backend.connect(token)
        self._push()
        return self.status()

    async def cmd_disconnect(self):
        async with self._conn_lock:
            await self._stop_playback()
            await self.backend.disconnect()
        self._push()
        return self.status()

    async def cmd_list_guilds(self):
        self._require_online()
        return await self.backend.list_guilds()

    async def cmd_list_channels(self, guild_id: str):
        self._require_online()
        return await self.backend.list_channels(str(guild_id))

    async def cmd_join(self, guild_id: str, channel_id: str):
        self._require_online()
        async with self._conn_lock:
            await self.backend.join(str(guild_id), str(channel_id))
        self._push()
        return self.status()

    async def cmd_leave(self):
        async with self._conn_lock:
            await self._stop_playback()
            await self.backend.leave()
        self._push()
        return self.status()

    # ---------------------------------------------------------- Warteschlange
    async def cmd_set_queue(self, tracks: list, current_entry_id=None):
        if not isinstance(tracks, list) or not all(isinstance(t, dict) for t in tracks):
            raise CommandError("bad_args", "tracks muss eine Liste von Objekten sein")
        for t in tracks:
            if "source" not in t or "source_type" not in t:
                raise CommandError("bad_args", "Jeder Track benötigt source und source_type")
        async with self._play_lock:
            playing_entry = (self._now_playing or {}).get("entry_id") if self.state != PlaybackState.STOPPED else None
            keep = playing_entry if playing_entry is not None else current_entry_id
            if keep is None:
                keep = (self.queue.current() or {}).get("entry_id")
            old_index = self.queue.current_index
            self.queue.set_tracks(tracks, current_entry_id=keep)
            if keep is not None and self.queue.current_index < 0 and tracks and not self.queue.shuffle:
                # Aktueller Song wurde entfernt: der nächste Song rückt an seine Stelle
                self.queue.cursor = min(max(old_index, 0), len(tracks)) - 1
            if self.state == PlaybackState.STOPPED:
                self._now_playing = None
        self._push()
        return self.status()

    async def cmd_set_shuffle(self, enabled: bool):
        async with self._play_lock:
            self.queue.set_shuffle(bool(enabled))
        self._push()
        return self.status()

    async def cmd_set_repeat(self, mode: str):
        try:
            self.queue.set_repeat(mode)
        except ValueError as exc:
            raise CommandError("bad_args", str(exc))
        self._push()
        return self.status()

    async def cmd_set_volume(self, volume: float):
        try:
            v = float(volume)
        except (TypeError, ValueError):
            raise CommandError("bad_args", "Lautstärke muss eine Zahl sein")
        self.volume = max(0.0, min(MAX_VOLUME, v))
        self.backend.set_volume(self.volume)
        self._push()
        return self.status()

    # ------------------------------------------------------------ Wiedergabe
    async def cmd_play(self, index: int | None = None, start_at: float = 0.0):
        async with self._play_lock:
            if index is None and self.state == PlaybackState.PAUSED:
                self.backend.resume()
                self.state = PlaybackState.PLAYING
                self._ensure_ticker()
                self._push()
                return self.status()
            if not len(self.queue):
                raise CommandError("empty_queue", "Die Wiedergabeliste ist leer.")
            self._require_voice()
            if index is not None:
                if self.queue.jump_to(int(index)) is None:
                    raise CommandError("bad_args", "Ungültiger Songindex")
            elif self.state == PlaybackState.INTERRUPTED:
                start_at = self._resume_position or 0.0
            elif self.queue.ensure_current() is None:
                raise CommandError("empty_queue", "Die Wiedergabeliste ist leer.")
            elif self.resume_hint and not start_at:
                entry, pos = self.resume_hint
                if (self.queue.current() or {}).get("entry_id") == entry and pos > 2:
                    start_at = pos
            self.resume_hint = None
            self._failures = 0
            self._begin(start_at=max(0.0, float(start_at or 0.0)))
        return self.status()

    async def cmd_pause(self):
        if self.state == PlaybackState.PLAYING:
            self.backend.pause()
            self.state = PlaybackState.PAUSED
            self._push()
        return self.status()

    async def cmd_resume(self):
        if self.state == PlaybackState.PAUSED:
            self.backend.resume()
            self.state = PlaybackState.PLAYING
            self._ensure_ticker()
            self._push()
            return self.status()
        if self.state in (PlaybackState.STOPPED, PlaybackState.INTERRUPTED):
            return await self.cmd_play()
        return self.status()

    async def cmd_toggle_pause(self):
        if self.state == PlaybackState.PLAYING:
            return await self.cmd_pause()
        return await self.cmd_resume()

    async def cmd_stop(self):
        async with self._play_lock:
            await self._stop_playback()
        self._push()
        return self.status()

    async def cmd_next(self):
        async with self._play_lock:
            if not len(self.queue):
                raise CommandError("empty_queue", "Die Wiedergabeliste ist leer.")
            nxt = self.queue.advance(auto=False)
            if nxt is None:
                await self._stop_playback()
                self._push()
                return self.status()
            if self.state == PlaybackState.STOPPED:
                self._push()  # nur Auswahl ändern
                return self.status()
            self._require_voice()
            self._failures = 0
            self._begin(0.0)
        return self.status()

    async def cmd_previous(self):
        async with self._play_lock:
            if not len(self.queue):
                raise CommandError("empty_queue", "Die Wiedergabeliste ist leer.")
            if self.state in (PlaybackState.PLAYING, PlaybackState.PAUSED) and self.position() > PREVIOUS_RESTART_THRESHOLD:
                self._begin(0.0)
                return self.status()
            self.queue.back()
            if self.state == PlaybackState.STOPPED:
                self._push()
                return self.status()
            self._require_voice()
            self._failures = 0
            self._begin(0.0)
        return self.status()

    async def cmd_seek(self, position: float):
        async with self._play_lock:
            if self.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED, PlaybackState.LOADING):
                raise CommandError("not_playing", "Es wird gerade nichts abgespielt.")
            try:
                pos = max(0.0, float(position))
            except (TypeError, ValueError):
                raise CommandError("bad_args", "Position muss eine Zahl sein")
            if self._duration:
                pos = min(pos, max(0.0, self._duration - 0.5))
            self._begin(start_at=pos)
        return self.status()

    async def cmd_shutdown(self):
        await self.shutdown()
        return {"bye": True}

    # ============================================================== Intern
    def _require_online(self):
        if self.backend.bot_state != BotState.ONLINE:
            raise CommandError("bot_offline", "Der Discord-Bot ist nicht verbunden.")

    def _require_voice(self):
        if not self.backend.voice_connected:
            raise CommandError("not_in_voice", "Der Bot ist mit keinem Sprachkanal verbunden. Bitte zuerst einen "
                                               "Sprachkanal betreten.")

    def _begin(self, start_at: float) -> None:
        """Startet den aktuellen Song asynchron (Auflösung der Quelle kann dauern)."""
        self._gen += 1
        gen = self._gen
        prev = self._start_task
        if prev is not None and not prev.done() and prev is not asyncio.current_task():
            prev.cancel()
        track = self.queue.current()
        self._now_playing = track
        self._start_offset = start_at
        self._duration = (track or {}).get("duration")
        self.state = PlaybackState.LOADING
        self._push()
        self._start_task = asyncio.create_task(self._start(gen, track, start_at))

    async def _start(self, gen: int, track: dict | None, start_at: float) -> None:
        try:
            await self.backend.stop()
            if track is None or gen != self._gen:
                return
            if not self.ffmpeg:
                from ..audio.ffmpeg import ffmpeg_missing_error
                raise ffmpeg_missing_error()
            if not self.backend.voice_connected:
                raise BackendError("not_in_voice", "Der Bot ist mit keinem Sprachkanal verbunden.")
            try:
                playable = await asyncio.wait_for(asyncio.to_thread(self.registry.resolve, track), RESOLVE_TIMEOUT)
            except asyncio.TimeoutError:
                raise SourceError("network", "Zeitüberschreitung beim Laden der Audioquelle.")
            if gen != self._gen:
                self.registry.release(track, playable)
                return
            self._duration = playable.duration or track.get("duration")
            loop = asyncio.get_running_loop()

            def finished(error: str | None, frames: int, _gen=gen, _track=track, _playable=playable):
                # Wird aus dem Audio-Thread von discord.py aufgerufen
                loop.call_soon_threadsafe(self._on_finished, _gen, _track, _playable, error, frames)

            self.backend.set_volume(self.volume)
            await self.backend.play(playable, start_at, self.volume, finished)
            if gen != self._gen:
                return
            self.state = PlaybackState.PLAYING
            self._ensure_ticker()
            self._push()
        except asyncio.CancelledError:
            raise
        except (SourceError, BackendError) as exc:
            if gen == self._gen:
                self._handle_failure(track, exc.message, fatal=getattr(exc, "code", "") in ("ffmpeg_missing", "not_in_voice"))
        except Exception as exc:  # unerwartet: nie die Engine abstürzen lassen
            log.exception("Unerwarteter Fehler beim Start der Wiedergabe")
            if gen == self._gen:
                self._handle_failure(track, f"Unerwarteter Fehler: {exc}")

    def _on_finished(self, gen: int, track: dict, playable, error: str | None, frames: int) -> None:
        self.registry.release(track, playable)
        if gen != self._gen or self._closed:
            return
        if error or frames < MIN_FRAMES_FOR_SUCCESS:
            detail = error or ("FFmpeg hat keine Audiodaten geliefert (Datei beschädigt, keine Audiospur "
                               "oder Link abgelaufen).")
            self._handle_failure(track, detail)
            return
        self._failures = 0
        nxt = self.queue.advance(auto=True)
        if nxt is None:
            self.state = PlaybackState.STOPPED
            self._now_playing = None
            self._push()
            return
        self._begin(0.0)

    def _handle_failure(self, track: dict | None, message: str, fatal: bool = False) -> None:
        title = (track or {}).get("title", "Song")
        self._error("playback_failed", f"„{title}“ konnte nicht abgespielt werden: {message}")
        self._failures += 1
        if fatal or self._failures >= max(1, len(self.queue)):
            self.state = PlaybackState.STOPPED
            self._now_playing = None
            self._gen += 1
            self._push()
            return
        nxt = self.queue.advance(auto=False)  # fehlerhaften Song überspringen (auch bei „Song wiederholen“)
        if nxt is None:
            self.state = PlaybackState.STOPPED
            self._now_playing = None
            self._push()
            return
        self._begin(0.0)

    async def _stop_playback(self) -> None:
        self._gen += 1
        if self._start_task and not self._start_task.done():
            self._start_task.cancel()
        await self.backend.stop()
        self.state = PlaybackState.STOPPED
        self._now_playing = None
        self._start_offset = 0.0
        self._resume_position = None

    def _ensure_ticker(self) -> None:
        if self._tick_task is None or self._tick_task.done():
            self._tick_task = asyncio.create_task(self._tick())

    async def _tick(self) -> None:
        try:
            while not self._closed and self.state in (PlaybackState.PLAYING, PlaybackState.LOADING):
                await asyncio.sleep(TICK_INTERVAL)
                if self.state == PlaybackState.PLAYING:
                    self._push()
        except asyncio.CancelledError:
            pass

    async def shutdown(self) -> None:
        if self._closed:
            return
        try:
            await self._stop_playback()
        finally:
            self._closed = True
            if self._tick_task:
                self._tick_task.cancel()
            try:
                await self.backend.shutdown()
            except Exception:
                log.exception("Backend-Shutdown fehlgeschlagen")


__all__ = ["EngineService", "PlaybackState", "CommandError", "RepeatMode"]
