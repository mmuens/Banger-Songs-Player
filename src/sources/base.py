"""Einheitlicher Vertrag für alle Audioquellen.

Jede Quelle (lokale Datei, direkte Audio-URL, Suno, …) wird als Adapter
implementiert. Die Bibliothek speichert nur die *Referenz* (Pfad bzw. Seiten-URL);
die tatsächlich abspielbare Eingabe wird erst unmittelbar vor der Wiedergabe über
:meth:`SourceAdapter.resolve` ermittelt. So funktionieren auch Plattformen,
deren Audio-Links ablaufen.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class ErrorCode:
    INVALID = "invalid"              # Eingabe ist keine gültige URL / Datei
    UNSUPPORTED = "unsupported"      # Plattform oder Webseite nicht unterstützt
    EXPIRED = "expired"              # URL abgelaufen / nicht mehr gültig
    NOT_FOUND = "not_found"          # Datei oder Ressource existiert nicht
    PRIVATE = "private"              # Inhalt nicht öffentlich zugänglich
    NO_AUDIO = "no_audio"            # Keine Audiospur vorhanden
    CORRUPT = "corrupt"              # Datei beschädigt / nicht dekodierbar
    NETWORK = "network"              # Netzwerkfehler
    FORBIDDEN_HOST = "forbidden_host"  # Ziel aus Sicherheitsgründen gesperrt
    FFMPEG_MISSING = "ffmpeg_missing"


class SourceError(Exception):
    def __init__(self, code: str, message: str, *, offer_local_import: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.offer_local_import = offer_local_import

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "offer_local_import": self.offer_local_import}


@dataclass
class SongMetadata:
    """Ergebnis der Prüfung einer Quelle beim Import."""

    source: str                 # normalisierte Referenz, wird in der Bibliothek gespeichert
    source_type: str
    title: str
    artist: str | None = None
    duration: float | None = None
    thumbnail_url: str | None = None
    local_path: str | None = None


@dataclass
class PlayableInput:
    """Konkrete FFmpeg-Eingabe für eine Wiedergabe."""

    input: str                  # Dateipfad oder http(s)-URL
    is_remote: bool
    duration: float | None = None
    seekable: bool = True
    extra: dict = field(default_factory=dict)


class SourceAdapter(ABC):
    source_type: str = ""
    display_name: str = ""

    @abstractmethod
    def matches(self, reference: str) -> bool:
        """True, wenn dieser Adapter für die Referenz zuständig ist."""

    @abstractmethod
    def inspect(self, reference: str) -> SongMetadata:
        """Validiert die Quelle und ermittelt Metadaten (blockierend, im Worker-Thread aufrufen)."""

    @abstractmethod
    def resolve(self, song: dict) -> PlayableInput:
        """Liefert die abspielbare Eingabe für einen gespeicherten Song."""

    def release(self, playable: PlayableInput) -> None:
        """Gibt Ressourcen nach der Wiedergabe frei (Standard: nichts zu tun)."""
        return None
