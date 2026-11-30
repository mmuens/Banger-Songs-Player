"""Discord-Anbindung über einen regulären Bot-Account (offizielle Bot-API, discord.py).

* Keine Selfbots, keine Benutzerkonten, keine inoffiziellen Endpunkte.
* Nur nicht-privilegierte Gateway-Intents: ``guilds``, ``voice_states`` und ``dm_messages`` (für den
  DM-Downloader; Nachrichteninhalte und Anhänge in DMs an den Bot brauchen keinen privilegierten Intent).
* Sprachverbindung ausdrücklich NICHT stumm/taub: Discord behandelt taub geschaltete Teilnehmer auch als
  stumm, dann wäre der Bot nicht hörbar.
* Seit März 2026 verlangt Discord für Sprachkanäle Ende-zu-Ende-Verschlüsselung
  (DAVE). discord.py unterstützt das ab Version 2.7 über das Paket ``davey``.
"""
from __future__ import annotations

import asyncio
import logging
import shlex

import discord

from ..audio.ffmpeg import input_options, output_options
from ..config.settings import USER_AGENT, get_dm_config
from ..dm_downloader.handler import AiohttpFetcher, DmMediaHandler
from ..engine.backend import BackendError, BotState, FinishedCallback, VoiceBackend, VoiceState
from ..sources.base import PlayableInput
from .audio_source import TrackedAudio

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 45
VOICE_TIMEOUT = 25
RECONNECT_DELAYS = (2, 5, 10, 20)
REQUIRED_PERMISSIONS = (("view_channel", "View Channel"), ("connect", "Connect"), ("speak", "Speak"))
# Ohne „Sprachaktivierung verwenden“ hört man den Bot in Kanälen mit Push-to-Talk-Pflicht nicht.
RECOMMENDED_PERMISSIONS = (("use_voice_activation", "Use Voice Activity"),)
DIAGNOSE_AFTER = 3.0
UNMUTE_CHECK_DELAY = 0.5


def _missing_voice_dependencies() -> list[str]:
    missing = []
    try:
        import nacl  # noqa: F401
    except ImportError:
        missing.append("PyNaCl")
    try:
        import davey  # noqa: F401
    except ImportError:
        missing.append("davey")
    return missing


def _dave_incompatibility() -> str | None:
    """davey >= 0.2 verlangt prepare_transition()/execute_transition(), die discord.py 2.7.1 nicht aufruft.
    Dann wird die DAVE-Sitzung nie bereit und Discord-Clients verwerfen das (unverschlüsselte) Audio."""
    try:
        import davey
        from discord import voice_state
    except ImportError:
        return None
    version = getattr(davey, "__version__", "0")
    try:
        major, minor = (int(x) for x in version.split(".")[:2])
    except ValueError:
        return None
    try:
        import inspect
        calls_prepare = "prepare_transition" in inspect.getsource(voice_state)
    except (OSError, TypeError):
        calls_prepare = True
    if (major, minor) >= (0, 2) and not calls_prepare:
        return (f"Die installierte Verschlüsselungsbibliothek davey {version} passt nicht zu discord.py "
                f"{discord.__version__}: Die Musik wird gesendet, ist für Zuhörer aber stumm. Bitte die App schließen "
                "und scripts\\update-packages.bat ausführen.")
    return None


class _Client(discord.Client):
    def __init__(self, backend: "DiscordBackend"):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.dm_messages = True
        super().__init__(intents=intents)
        self._backend = backend

    async def on_ready(self):
        self._backend._on_ready(self)

    async def on_disconnect(self):
        self._backend._on_gateway_disconnect(self)

    async def on_resumed(self):
        self._backend._on_ready(self)

    async def on_voice_state_update(self, member, before, after):
        if self.user and member.id == self.user.id:
            self._backend._on_own_voice_update(before, after)

    async def on_guild_remove(self, guild):
        self._backend._notify()

    async def on_message(self, message):
        self._backend._on_message(message)


class DiscordBackend(VoiceBackend):
    def __init__(self, ffmpeg: str | None, ffprobe: str | None = None):
        self.ffmpeg = ffmpeg
        self.dm_handler = DmMediaHandler(
            get_dm_config, AiohttpFetcher(USER_AGENT), ffprobe,
            is_dm_channel=lambda ch: isinstance(ch, discord.DMChannel),
            on_saved=self._media_saved,
        )
        self._dm_tasks: set[asyncio.Task] = set()
        self._client: _Client | None = None
        self._runner: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._state = BotState.OFFLINE
        self._error: str | None = None
        self._vc: discord.VoiceClient | None = None
        self._voice_state = VoiceState.DISCONNECTED
        self._target: tuple[int, int] | None = None   # (guild_id, channel_id)
        self._intentional_leave = False
        self._reconnect_task: asyncio.Task | None = None
        self._current: TrackedAudio | None = None
        self._missing_deps = _missing_voice_dependencies()
        self._dave_problem = _dave_incompatibility()
        if self._dave_problem:
            log.error(self._dave_problem)

    # ============================================================ Hilfen
    def _notify(self):
        if self.listener:
            self.listener.backend_changed()

    def _set_state(self, state: str, error: str | None = None):
        self._state = state
        self._error = error
        self._notify()

    # ============================================================== Bot
    @property
    def bot_state(self) -> str:
        return self._state

    @property
    def bot_user(self) -> str | None:
        if self._client and self._client.user:
            return str(self._client.user)
        return None

    @property
    def bot_error(self) -> str | None:
        return self._error

    async def connect(self, token: str) -> None:
        if self._client is not None:
            await self.disconnect()
        self._set_state(BotState.CONNECTING)
        self._ready = asyncio.Event()
        client = _Client(self)
        self._client = client
        self._runner = asyncio.create_task(self._run(client, token), name="discord-client")
        ready_wait = asyncio.create_task(self._ready.wait())
        done, _ = await asyncio.wait({ready_wait, self._runner}, timeout=CONNECT_TIMEOUT,
                                     return_when=asyncio.FIRST_COMPLETED)
        if ready_wait in done:
            return
        ready_wait.cancel()
        if self._runner in done:
            exc = self._runner.exception() if not self._runner.cancelled() else None
            raise self._map_login_error(exc)
        await self._close_client()
        msg = "Zeitüberschreitung bei der Anmeldung an Discord. Prüfe Internetverbindung und Firewall."
        self._set_state(BotState.ERROR, msg)
        raise BackendError("connect_timeout", msg)

    def _map_login_error(self, exc: BaseException | None) -> BackendError:
        if isinstance(exc, discord.LoginFailure):
            err = BackendError("invalid_token", "Das Bot-Token ist ungültig. Erzeuge im Discord Developer Portal ein "
                                                "neues Token und trage es in den Einstellungen ein.")
        elif isinstance(exc, discord.PrivilegedIntentsRequired):
            err = BackendError("intents", "Discord verlangt privilegierte Intents – das sollte nicht passieren.")
        elif exc is not None:
            err = BackendError("connect_failed", f"Verbindung zu Discord fehlgeschlagen: {exc}")
        else:
            err = BackendError("connect_failed", "Verbindung zu Discord wurde beendet.")
        self._client = None
        self._set_state(BotState.ERROR, err.message)
        return err

    async def _run(self, client: _Client, token: str) -> None:
        try:
            await client.start(token, reconnect=True)
        finally:
            if self._client is client and self._state == BotState.ONLINE:
                self._set_state(BotState.OFFLINE)

    def _on_ready(self, client: _Client) -> None:
        if client is not self._client:
            return
        log.info("Discord verbunden als %s (%d Server)", client.user, len(client.guilds))
        cfg = get_dm_config()
        if cfg.enabled:
            log.info("DM-Downloader aktiv: %d freigeschaltete Nutzer, Ziel %s, max. %d MB",
                     len(cfg.allowed_user_ids), cfg.songs_dir, cfg.max_file_bytes // (1024 * 1024))
        else:
            log.info("DM-Downloader: keine freigeschalteten Nutzer (BSP_DM_ALLOWED_USER_IDS in .env)")
        self._set_state(BotState.ONLINE)
        self._ready.set()

    # ========================================================= DM-Downloader
    def _on_message(self, message) -> None:
        if not self.dm_handler.is_relevant(message) or not getattr(message, "attachments", None):
            return
        task = asyncio.create_task(self._handle_dm(message))   # blockiert weder Gateway noch Wiedergabe
        self._dm_tasks.add(task)
        task.add_done_callback(self._dm_tasks.discard)

    async def _handle_dm(self, message) -> None:
        try:
            await self.dm_handler.handle(message)
        except Exception:
            log.exception("Fehler im DM-Downloader")

    def _media_saved(self, paths: list[str]) -> None:
        if self.listener and hasattr(self.listener, "media_saved"):
            self.listener.media_saved(paths)

    def _on_gateway_disconnect(self, client: _Client) -> None:
        if client is self._client and self._state == BotState.ONLINE:
            self._set_state(BotState.RECONNECTING, "Verbindung zu Discord unterbrochen – verbinde neu …")

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.close()
            except Exception:
                log.exception("Fehler beim Schließen des Discord-Clients")
        if self._runner and not self._runner.done():
            self._runner.cancel()
            try:
                await self._runner
            except BaseException:
                pass
        self._runner = None

    async def disconnect(self) -> None:
        for task in list(self._dm_tasks):
            task.cancel()
        await self.leave()
        await self._close_client()
        self._set_state(BotState.OFFLINE)

    async def list_guilds(self) -> list[dict]:
        client = self._require_client()
        return sorted(({"id": str(g.id), "name": g.name} for g in client.guilds), key=lambda g: g["name"].lower())

    def _require_client(self) -> _Client:
        if not self._client or self._state not in (BotState.ONLINE, BotState.RECONNECTING):
            raise BackendError("bot_offline", "Der Discord-Bot ist nicht verbunden.")
        return self._client

    def _guild(self, guild_id) -> discord.Guild:
        guild = self._require_client().get_guild(int(guild_id))
        if guild is None:
            raise BackendError("guild_not_found", "Der Bot ist nicht Mitglied dieses Servers (oder wurde entfernt).")
        return guild

    @staticmethod
    def _missing(channel: discord.VoiceChannel) -> list[str]:
        perms = channel.permissions_for(channel.guild.me)
        return [label for attr, label in REQUIRED_PERMISSIONS if not getattr(perms, attr)]

    @staticmethod
    def _missing_recommended(channel: discord.VoiceChannel) -> list[str]:
        perms = channel.permissions_for(channel.guild.me)
        return [label for attr, label in RECOMMENDED_PERMISSIONS if not getattr(perms, attr, True)]

    async def list_channels(self, guild_id: str) -> list[dict]:
        guild = self._guild(guild_id)
        result = []
        for ch in sorted(guild.voice_channels, key=lambda c: (c.category.position if c.category else -1, c.position)):
            missing = self._missing(ch)
            perms = ch.permissions_for(guild.me)
            full = bool(ch.user_limit) and len(ch.members) >= ch.user_limit and not perms.move_members
            result.append({
                "id": str(ch.id), "name": ch.name,
                "category": ch.category.name if ch.category else None,
                "members": len(ch.members), "user_limit": ch.user_limit,
                "missing_permissions": missing, "full": full,
                "warnings": self._missing_recommended(ch),
                "can_join": not missing and not full,
            })
        return result

    # ============================================================= Voice
    @property
    def voice_connected(self) -> bool:
        return bool(self._vc and self._vc.is_connected())

    def voice_info(self) -> dict:
        vc = self._vc
        guild = channel = None
        if vc and vc.channel:
            guild = {"id": str(vc.guild.id), "name": vc.guild.name}
            channel = {"id": str(vc.channel.id), "name": vc.channel.name}
        state = self._voice_state
        if state == VoiceState.CONNECTED and not self.voice_connected:
            state = VoiceState.RECONNECTING if self._target else VoiceState.DISCONNECTED
        return {"state": state, "guild": guild, "channel": channel}

    async def join(self, guild_id: str, channel_id: str) -> None:
        if self._missing_deps:
            raise BackendError("voice_deps_missing",
                               "Für Sprachkanäle fehlen Pakete: " + ", ".join(self._missing_deps) +
                               ". Bitte scripts\\setup.ps1 erneut ausführen.")
        guild = self._guild(guild_id)
        channel = guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.VoiceChannel):
            raise BackendError("channel_not_found", "Der Sprachkanal existiert nicht oder ist kein normaler Sprachkanal.")
        missing = self._missing(channel)
        if missing:
            raise BackendError("missing_permissions",
                               f"Dem Bot fehlen im Kanal „{channel.name}“ die Berechtigungen: {', '.join(missing)}.")
        if self._reconnect_task and not self._reconnect_task.done() and asyncio.current_task() is not self._reconnect_task:
            self._reconnect_task.cancel()
        self._intentional_leave = False
        self._voice_state = VoiceState.CONNECTING
        self._notify()
        try:
            # Nur ein Sprachkanal gleichzeitig: ggf. Verbindung in anderem Server trennen
            if self._vc and self._vc.guild.id != guild.id:
                self._intentional_leave = True
                await self._vc.disconnect(force=True)
                self._intentional_leave = False
                self._vc = None
            vc = guild.voice_client
            if isinstance(vc, discord.VoiceClient) and vc.is_connected():
                if vc.channel.id != channel.id:
                    await vc.move_to(channel)
            else:
                if vc is not None:
                    await vc.disconnect(force=True)
                vc = await channel.connect(timeout=VOICE_TIMEOUT, reconnect=True, self_deaf=False, self_mute=False)
        except asyncio.TimeoutError:
            self._voice_state = VoiceState.DISCONNECTED
            self._notify()
            raise BackendError("voice_timeout", "Zeitüberschreitung beim Betreten des Sprachkanals. Häufige Ursache: "
                                                "Firewall blockiert UDP-Verbindungen zu Discord.")
        except discord.ClientException as exc:
            self._voice_state = VoiceState.DISCONNECTED
            self._notify()
            raise BackendError("voice_error", f"Sprachkanal konnte nicht betreten werden: {exc}")
        except Exception as exc:
            log.exception("Fehler beim Betreten des Sprachkanals")
            self._voice_state = VoiceState.DISCONNECTED
            self._notify()
            raise BackendError("voice_error", f"Sprachkanal konnte nicht betreten werden: {exc}")
        self._vc = vc
        self._target = (guild.id, channel.id)
        self._voice_state = VoiceState.CONNECTED
        log.info("Sprachkanal betreten: %s / %s", guild.name, channel.name)
        self._notify()
        await self._ensure_unmuted(guild, channel)
        if self._dave_problem and self.listener:
            self.listener.backend_error("dave_incompatible", self._dave_problem)
        warn = self._missing_recommended(channel)
        if warn and self.listener:
            log.warning("Bot fehlt im Kanal %s: %s", channel.name, ", ".join(warn))
            self.listener.backend_error(
                "missing_voice_activity",
                f"Dem Bot fehlt im Kanal „{channel.name}“ die Berechtigung „Sprachaktivierung verwenden“ "
                "(Use Voice Activity). Ist im Kanal Push-to-Talk Pflicht, hört man den Bot nicht. Gib dem Bot "
                "bzw. seiner Rolle diese Berechtigung in den Server- oder Kanaleinstellungen.")

    async def _ensure_unmuted(self, guild: discord.Guild, channel) -> None:
        """Stellt sicher, dass der Bot nicht selbst stumm/taub ist, und warnt bei Server-Stummschaltung."""
        await asyncio.sleep(UNMUTE_CHECK_DELAY)  # Voice-State-Update von Discord abwarten
        state = getattr(guild.me, "voice", None)
        if state is None:
            return
        log.info("Voice-Status des Bots: self_mute=%s self_deaf=%s server_mute=%s server_deaf=%s",
                 state.self_mute, state.self_deaf, state.mute, state.deaf)
        if state.self_mute or state.self_deaf:
            try:
                await guild.change_voice_state(channel=channel, self_mute=False, self_deaf=False)
                log.info("Stumm-/Taubschaltung des Bots aufgehoben")
            except Exception:
                log.exception("Stummschaltung konnte nicht aufgehoben werden")
        if (state.mute or state.deaf) and self.listener:
            self.listener.backend_error(
                "server_muted",
                "Der Bot ist auf dem Server stummgeschaltet (von einem Moderator oder durch Servereinstellungen). "
                "Rechtsklick auf den Bot im Sprachkanal → „Server-Stummschaltung“ aufheben.")

    async def leave(self) -> None:
        self._intentional_leave = True
        self._target = None
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
        await self.stop()
        vc, self._vc = self._vc, None
        if vc is not None:
            try:
                await vc.disconnect(force=False)
            except Exception:
                log.exception("Fehler beim Verlassen des Sprachkanals")
        self._voice_state = VoiceState.DISCONNECTED
        self._notify()

    def _on_own_voice_update(self, before, after) -> None:
        if after.channel is None:
            if self._intentional_leave or self._target is None:
                return
            log.warning("Bot wurde aus dem Sprachkanal getrennt – versuche Wiederverbindung")
            self._current = None
            self._voice_state = VoiceState.RECONNECTING
            if self.listener:
                self.listener.voice_lost()
            if not self._reconnect_task or self._reconnect_task.done():
                self._reconnect_task = asyncio.create_task(self._reconnect())
        elif before.channel is not None and before.channel.id != after.channel.id:
            # Jemand hat den Bot verschoben – die Verbindung folgt automatisch
            self._target = (after.channel.guild.id, after.channel.id)
            self._notify()

    async def _reconnect(self) -> None:
        target = self._target
        for delay in RECONNECT_DELAYS:
            await asyncio.sleep(delay)
            if self._intentional_leave or self._target is None or target is None:
                return
            try:
                await self.join(str(target[0]), str(target[1]))
            except BackendError as exc:
                log.info("Wiederverbindung fehlgeschlagen: %s", exc.message)
                continue
            if self.listener:
                self.listener.voice_restored()
            return
        self._target = None
        self._voice_state = VoiceState.DISCONNECTED
        if self.listener:
            self.listener.backend_error("voice_lost", "Die Verbindung zum Sprachkanal ging verloren und konnte nicht "
                                                      "wiederhergestellt werden.")

    # ============================================================= Audio
    def _bitrate(self) -> int:
        try:
            return max(32, min(512, int(self._vc.channel.bitrate) // 1000))
        except Exception:
            return 96

    async def play(self, playable: PlayableInput, start_at: float, volume: float,
                   on_finished: FinishedCallback) -> None:
        vc = self._vc
        if not vc or not vc.is_connected():
            raise BackendError("not_in_voice", "Der Bot ist mit keinem Sprachkanal verbunden.")
        if not self.ffmpeg:
            raise BackendError("ffmpeg_missing", "FFmpeg wurde nicht gefunden.")
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        try:
            pcm = discord.FFmpegPCMAudio(
                playable.input,
                executable=self.ffmpeg,
                before_options=shlex.join(input_options(playable, start_at)),
                options=shlex.join(output_options()),
            )
        except discord.ClientException as exc:
            raise BackendError("ffmpeg_failed", f"FFmpeg konnte nicht gestartet werden: {exc}")
        tracked = TrackedAudio(discord.PCMVolumeTransformer(pcm, volume=max(0.0, volume)), start_at)
        self._current = tracked

        def after(error: Exception | None) -> None:
            if self._current is tracked:
                self._current = None
            try:
                on_finished(str(error) if error else None, tracked.frames)
            except Exception:
                log.exception("after-Callback fehlgeschlagen")

        log.info("Wiedergabe: %s (Start bei %.1fs, Lautstärke %d%%, %d kbps)",
                 "Stream" if playable.is_remote else playable.input, start_at, volume * 100, self._bitrate())
        try:
            vc.play(tracked, after=after, application="audio", bitrate=self._bitrate(), signal_type="music")
        except TypeError:  # ältere discord.py-Signatur ohne Encoder-Optionen
            vc.play(tracked, after=after)
        except discord.ClientException as exc:
            tracked.cleanup()
            raise BackendError("play_failed", f"Wiedergabe konnte nicht gestartet werden: {exc}")
        asyncio.get_running_loop().call_later(DIAGNOSE_AFTER, self._diagnose, tracked)

    def _diagnose(self, tracked: TrackedAudio) -> None:
        """Protokolliert kurz nach dem Start, ob wirklich Audio an Discord fließt."""
        if self._current is not tracked:
            return
        vc = self._vc
        conn = getattr(vc, "_connection", None)
        dave_version = getattr(conn, "dave_protocol_version", "?")
        dave_ready = getattr(conn, "can_encrypt", "?")
        me_voice = getattr(getattr(vc, "guild", None), "me", None)
        me_voice = getattr(me_voice, "voice", None)
        flags = (f"self_mute={me_voice.self_mute} self_deaf={me_voice.self_deaf} server_mute={me_voice.mute}"
                 if me_voice else "unbekannt")
        log.info("Diagnose: %d Audio-Frames (%.1fs) gesendet, spielt=%s, DAVE-Version=%s, DAVE bereit=%s, %s",
                 tracked.frames, tracked.frames * 0.02, bool(vc and vc.is_playing()), dave_version, dave_ready, flags)
        if tracked.frames == 0:
            log.warning("Diagnose: FFmpeg liefert keine Audiodaten")
            if self.listener:
                self.listener.backend_error("no_audio_data", "FFmpeg liefert keine Audiodaten. Details in "
                                                             "logs\\engine.log.")
        elif dave_version not in (0, "?") and dave_ready is False and self.listener:
            log.warning("Diagnose: DAVE-Verschlüsselung ist noch nicht bereit – Audio ist evtl. nicht hörbar")

    async def stop(self) -> None:
        vc = self._vc
        self._current = None
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()

    def pause(self) -> None:
        if self._vc and self._vc.is_playing():
            self._vc.pause()

    def resume(self) -> None:
        if self._vc and self._vc.is_paused():
            self._vc.resume()

    def set_volume(self, volume: float) -> None:
        cur = self._current
        if cur is not None:
            cur.inner.volume = max(0.0, volume)

    def position(self) -> float | None:
        cur = self._current
        return cur.position if cur else None

    async def shutdown(self) -> None:
        try:
            await self.disconnect()
        except Exception:
            log.exception("Fehler beim Beenden der Discord-Verbindung")
