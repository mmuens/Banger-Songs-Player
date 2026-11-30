"""Zentrale Auswahl des passenden Quellenadapters.

Neue Plattformen werden ergänzt, indem ein weiterer :class:`SourceAdapter`
implementiert und hier registriert wird. Spezifische Plattformadapter stehen vor
dem generischen Adapter für direkte Audio-URLs.
"""
from __future__ import annotations

import logging
from pathlib import Path

from ..config.settings import RuntimeConfig
from .base import ErrorCode, PlayableInput, SongMetadata, SourceAdapter, SourceError
from .direct_url import DirectUrlSource
from .http import http_request
from .local_file import LocalFileSource
from .suno import SunoSource

log = logging.getLogger(__name__)


class SourceRegistry:
    def __init__(self, config: RuntimeConfig, adapters: list[SourceAdapter] | None = None):
        self.config = config
        self.adapters: list[SourceAdapter] = adapters or [
            SunoSource(config.ffprobe),
            DirectUrlSource(config.ffprobe, config.allow_private_urls),
            LocalFileSource(config.ffprobe),
        ]
        self._by_type = {a.source_type: a for a in self.adapters}

    def register(self, adapter: SourceAdapter, first: bool = True) -> None:
        if first:
            self.adapters.insert(0, adapter)
        else:
            self.adapters.append(adapter)
        self._by_type[adapter.source_type] = adapter

    def adapter_for(self, reference: str) -> SourceAdapter:
        for adapter in self.adapters:
            try:
                if adapter.matches(reference):
                    return adapter
            except Exception:
                log.exception("Adapter %s: matches() fehlgeschlagen", adapter)
        if reference.strip().lower().startswith(("http://", "https://")):
            raise SourceError(ErrorCode.UNSUPPORTED, "Diese URL wird nicht unterstützt.", offer_local_import=True)
        raise SourceError(ErrorCode.INVALID, "Bitte eine gültige URL (https://…) oder eine lokale Datei angeben.")

    def adapter_by_type(self, source_type: str) -> SourceAdapter:
        try:
            return self._by_type[source_type]
        except KeyError:
            raise SourceError(ErrorCode.UNSUPPORTED, f"Unbekannter Quellentyp „{source_type}“.")

    def inspect(self, reference: str) -> SongMetadata:
        if not self.config.ffprobe:
            from ..audio.ffmpeg import ffmpeg_missing_error
            raise ffmpeg_missing_error()
        return self.adapter_for(reference).inspect(reference)

    def resolve(self, song: dict) -> PlayableInput:
        return self.adapter_by_type(song["source_type"]).resolve(song)

    def release(self, song: dict, playable: PlayableInput) -> None:
        try:
            self.adapter_by_type(song["source_type"]).release(playable)
        except Exception:
            log.exception("Freigabe der Quelle fehlgeschlagen")


def download_thumbnail(url: str, target_dir: Path, song_id: str) -> str | None:
    """Lädt ein Vorschaubild (max. 3 MB, nur Bildtypen). Fehler werden ignoriert."""
    try:
        resp = http_request(url, max_bytes=3_000_000)
    except SourceError as exc:
        log.info("Thumbnail nicht geladen: %s", exc.message)
        return None
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(resp.content_type)
    if not ext or not resp.body:
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{song_id}{ext}"
    path.write_bytes(resp.body)
    return str(path)
