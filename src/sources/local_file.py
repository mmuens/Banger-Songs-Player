"""Adapter für lokale Dateien (primär MP4, weitere gängige Audio-/Videocontainer)."""
from __future__ import annotations

import os
from pathlib import Path

from ..audio.ffmpeg import probe
from ..library.models import SourceType
from .base import ErrorCode, PlayableInput, SongMetadata, SourceAdapter, SourceError

SUPPORTED_EXTENSIONS = {".mp4", ".m4a", ".m4v", ".mov", ".mp3", ".wav", ".flac", ".ogg", ".opus", ".aac",
                        ".webm", ".mkv"}
MAX_FILE_SIZE = 4 * 1024 ** 3  # 4 GB


class LocalFileSource(SourceAdapter):
    source_type = SourceType.LOCAL
    display_name = "Lokale Datei"

    def __init__(self, ffprobe: str | None):
        self.ffprobe = ffprobe

    def matches(self, reference: str) -> bool:
        ref = reference.strip().strip('"')
        if ref.lower().startswith(("http://", "https://")):
            return False
        return bool(ref) and (os.path.isabs(ref) or Path(ref).suffix.lower() in SUPPORTED_EXTENSIONS)

    @staticmethod
    def _validate_path(reference: str) -> Path:
        path = Path(reference.strip().strip('"')).expanduser()
        try:
            path = path.resolve(strict=True)
        except (FileNotFoundError, OSError):
            raise SourceError(ErrorCode.NOT_FOUND, f"Die Datei wurde nicht gefunden: {reference}")
        if not path.is_file():
            raise SourceError(ErrorCode.INVALID, "Der Pfad ist keine Datei.")
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise SourceError(ErrorCode.UNSUPPORTED,
                              f"Dateityp „{path.suffix or '?'}“ wird nicht unterstützt. Unterstützt: "
                              + ", ".join(sorted(SUPPORTED_EXTENSIONS)))
        size = path.stat().st_size
        if size == 0:
            raise SourceError(ErrorCode.CORRUPT, "Die Datei ist leer.")
        if size > MAX_FILE_SIZE:
            raise SourceError(ErrorCode.INVALID, "Die Datei ist größer als 4 GB.")
        return path

    def inspect(self, reference: str) -> SongMetadata:
        path = self._validate_path(reference)
        info = probe(self.ffprobe, str(path), remote=False)
        if not info.has_audio:
            raise SourceError(ErrorCode.NO_AUDIO, "Die Datei enthält keine Audiospur.")
        return SongMetadata(
            source=str(path),
            source_type=self.source_type,
            title=info.title or path.stem,
            artist=info.artist,
            duration=info.duration,
            local_path=str(path),
        )

    def resolve(self, song: dict) -> PlayableInput:
        path = self._validate_path(song.get("local_path") or song["source"])
        return PlayableInput(input=str(path), is_remote=False, duration=song.get("duration"))
