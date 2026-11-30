from __future__ import annotations

import discord

from ..audio.ffmpeg import FRAME_MS


class TrackedAudio(discord.AudioSource):
    """Hüllt die PCM-Quelle ein und zählt gesendete 20-ms-Frames.

    So kennt die Engine jederzeit die exakte Wiedergabeposition, und die
    Lautstärke (``PCMVolumeTransformer``) wirkt ausschließlich auf das an Discord
    gesendete Signal – nicht auf die Systemlautstärke.
    """

    def __init__(self, inner: discord.PCMVolumeTransformer, start_at: float = 0.0):
        self.inner = inner
        self.start_at = start_at
        self.frames = 0

    def read(self) -> bytes:
        data = self.inner.read()
        if data:
            self.frames += 1
        return data

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self.inner.cleanup()

    @property
    def position(self) -> float:
        return self.start_at + self.frames * FRAME_MS / 1000.0
