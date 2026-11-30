"""Abstrakte Schnittstelle zwischen Engine-Logik und konkreter Sprachübertragung.

Die einzige Produktiv-Implementierung ist :class:`src.discord_bot.backend.DiscordBackend`.
Für Tests existiert eine Fake-Implementierung, damit die gesamte Steuerlogik ohne
Discord-Verbindung geprüft werden kann.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Optional

from ..sources.base import PlayableInput

# on_finished(error_message_or_None, frames_sent)
FinishedCallback = Callable[[Optional[str], int], None]


class BotState:
    OFFLINE = "offline"
    CONNECTING = "connecting"
    ONLINE = "online"
    RECONNECTING = "reconnecting"
    ERROR = "error"


class VoiceState:
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


class BackendError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class BackendListener:
    """Wird von der Engine implementiert; das Backend meldet darüber Zustandsänderungen."""

    def backend_changed(self) -> None: ...
    def backend_error(self, code: str, message: str) -> None: ...
    def voice_lost(self) -> None: ...
    def voice_restored(self) -> None: ...
    def media_saved(self, paths: list[str]) -> None: ...


class VoiceBackend(ABC):
    listener: BackendListener | None = None

    # ------------------------------------------------------------ Bot
    @property
    @abstractmethod
    def bot_state(self) -> str: ...

    @property
    @abstractmethod
    def bot_user(self) -> str | None: ...

    @property
    @abstractmethod
    def bot_error(self) -> str | None: ...

    @abstractmethod
    async def connect(self, token: str) -> None: ...

    @abstractmethod
    async def disconnect(self) -> None: ...

    @abstractmethod
    async def list_guilds(self) -> list[dict]: ...

    @abstractmethod
    async def list_channels(self, guild_id: str) -> list[dict]: ...

    # ------------------------------------------------------------ Voice
    @abstractmethod
    async def join(self, guild_id: str, channel_id: str) -> None: ...

    @abstractmethod
    async def leave(self) -> None: ...

    @abstractmethod
    def voice_info(self) -> dict: ...

    @property
    @abstractmethod
    def voice_connected(self) -> bool: ...

    # ------------------------------------------------------------ Audio
    @abstractmethod
    async def play(self, playable: PlayableInput, start_at: float, volume: float,
                   on_finished: FinishedCallback) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    def pause(self) -> None: ...

    @abstractmethod
    def resume(self) -> None: ...

    @abstractmethod
    def set_volume(self, volume: float) -> None: ...

    @abstractmethod
    def position(self) -> float | None: ...

    async def shutdown(self) -> None:
        await self.disconnect()
