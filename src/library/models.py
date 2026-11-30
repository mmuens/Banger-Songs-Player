from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone


class SourceType:
    LOCAL = "local"
    DIRECT_URL = "url"
    SUNO = "suno"

    LABELS = {LOCAL: "Lokale Datei", DIRECT_URL: "Audio-URL", SUNO: "Suno"}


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

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Song":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


@dataclass
class Playlist:
    id: int
    name: str
    created_at: str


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
