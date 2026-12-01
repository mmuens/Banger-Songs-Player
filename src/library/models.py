from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone


class SourceType:
    LOCAL = "local"
    DIRECT_URL = "url"
    SUNO = "suno"

    LABELS = {LOCAL: "Datei", DIRECT_URL: "Audio-URL", SUNO: "Suno"}


MEDIA_PREFIX = "media:"   # Quelle eines Songs im zentralen Medienspeicher: "media:<gespeicherter Dateiname>"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class Song:
    title: str
    source: str
    source_type: str
    duration: float | None = None
    artist: str | None = None
    thumbnail_path: str | None = None
    local_path: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    added_at: str = field(default_factory=now_iso)
    # ab Schema v2 (zentraler Medienspeicher)
    original_filename: str | None = None
    stored_filename: str | None = None
    file_format: str | None = None
    file_size: int | None = None
    content_hash: str | None = None
    uploaded_at: str | None = None
    uploaded_by: str | None = None
    album: str | None = None
    missing: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    def to_public(self) -> dict:
        """Darstellung für Clients – ohne serverinterne Dateipfade."""
        d = asdict(self)
        d.pop("local_path", None)
        d.pop("thumbnail_path", None)
        d["has_thumbnail"] = bool(self.thumbnail_path)
        d["downloadable"] = self.source_type == SourceType.LOCAL and bool(self.stored_filename) and not self.missing
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Song":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


@dataclass
class Playlist:
    id: int
    name: str
    created_at: str
    updated_at: str | None = None
    description: str | None = None
    revision: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class PlaylistEntry:
    """Ein Eintrag in einer Wiedergabeliste. Derselbe Song kann mehrfach vorkommen,
    deshalb hat jeder Eintrag eine eigene ``entry_id``."""

    entry_id: int
    position: int
    song: Song

    def to_queue_item(self) -> dict:
        d = self.song.to_dict()
        d["entry_id"] = self.entry_id
        d["song_id"] = self.song.id
        return d


@dataclass
class User:
    id: int
    username: str
    role: str
    created_at: str
    disabled: bool = False

    def to_public(self) -> dict:
        return {"id": self.id, "username": self.username, "role": self.role, "created_at": self.created_at,
                "disabled": self.disabled}
