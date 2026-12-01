"""Testdoubles für die Engine."""
from __future__ import annotations

import asyncio
import subprocess

from src.audio.ffmpeg import FRAME_BYTES, build_pcm_command
from src.engine.backend import BackendError, BotState, VoiceBackend, VoiceState


class FakeBackend(VoiceBackend):
    def __init__(self):
        self._state = BotState.OFFLINE
        self._voice = False
        self.plays: list[tuple] = []
        self.callbacks: list = []
        self.paused = False
        self.volume = None
        self.stops = 0
        self.fail_token = None
        self._pos = None
        self.connect_calls = 0

    # Bot
    @property
    def bot_state(self):
        return self._state

    @property
    def bot_user(self):
        return "TestBot#0001" if self._state == BotState.ONLINE else None

    @property
    def bot_error(self):
        return None

    async def connect(self, token):
        self.connect_calls += 1
        await asyncio.sleep(0.05)   # Anmeldung dauert etwas -> parallele Aufrufe überlappen
        if token == self.fail_token:
            raise BackendError("invalid_token", "Das Bot-Token ist ungültig.")
        self._state = BotState.ONLINE

    async def disconnect(self):
        self._state = BotState.OFFLINE
        self._voice = False

    async def list_guilds(self):
        return [{"id": "1", "name": "Testserver"}]

    async def list_channels(self, guild_id):
        return [{"id": "10", "name": "Musik", "can_join": True, "missing_permissions": []},
                {"id": "11", "name": "Gesperrt", "can_join": False, "missing_permissions": ["Speak"]}]

    async def join(self, guild_id, channel_id):
        if channel_id == "11":
            raise BackendError("missing_permissions", "Dem Bot fehlen die Berechtigungen: Speak.")
        self._voice = True

    async def leave(self):
        self._voice = False

    def voice_info(self):
        return {"state": VoiceState.CONNECTED if self._voice else VoiceState.DISCONNECTED,
                "guild": {"id": "1", "name": "Testserver"} if self._voice else None,
                "channel": {"id": "10", "name": "Musik"} if self._voice else None}

    @property
    def voice_connected(self):
        return self._voice

    # Audio
    async def play(self, playable, start_at, volume, on_finished):
        self.plays.append((playable.input, start_at, volume))
        self.callbacks.append(on_finished)
        self.paused = False
        self._pos = start_at

    async def stop(self):
        self.stops += 1
        self._pos = None

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def set_volume(self, volume):
        self.volume = volume

    def position(self):
        return self._pos

    def finish(self, frames=500, error=None, index=-1):
        self.callbacks[index](error, frames)


class PipeBackend(FakeBackend):
    """Führt FFmpeg wirklich aus und liest die PCM-Daten (wie discord.py), ohne Discord."""

    def __init__(self, ffmpeg):
        super().__init__()
        self.ffmpeg = ffmpeg
        self.bytes_read = []
        self._state = BotState.ONLINE
        self._voice = True

    async def play(self, playable, start_at, volume, on_finished):
        await super().play(playable, start_at, volume, on_finished)
        cmd = build_pcm_command(self.ffmpeg, playable, start_at)
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
        self.bytes_read.append(len(proc.stdout))
        frames = len(proc.stdout) // FRAME_BYTES
        err = None if proc.returncode == 0 else proc.stderr.decode(errors="replace")[-300:]
        on_finished(err, frames)
