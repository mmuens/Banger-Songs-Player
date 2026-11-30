"""Anwendungslogik rund um die Bibliothek: Songs importieren, Wiedergabelisten pflegen."""
from __future__ import annotations

import logging
from dataclasses import dataclass

from ..config.settings import Paths
from ..library.database import LibraryDatabase
from ..library.models import Song
from ..sources.base import SourceError
from ..sources.registry import SourceRegistry, download_thumbnail

log = logging.getLogger(__name__)


@dataclass
class ImportResult:
    song: Song
    created: bool


class LibraryService:
    def __init__(self, db: LibraryDatabase, registry: SourceRegistry, paths: Paths):
        self.db = db
        self.registry = registry
        self.paths = paths

    def import_reference(self, reference: str) -> ImportResult:
        """Prüft eine URL oder Datei und legt sie in der Bibliothek an.
        Blockierend – in einem Worker-Thread aufrufen. Wirft :class:`SourceError`."""
        reference = reference.strip().strip('"')
        adapter = self.registry.adapter_for(reference)
        # Doppelte Einträge schon vor der (langsamen) Netzwerkprüfung erkennen
        meta = self.registry.inspect(reference)
        existing = self.db.get_song_by_source(meta.source)
        if existing:
            return ImportResult(existing, False)
        song = Song(title=meta.title, source=meta.source, source_type=meta.source_type,
                    duration=meta.duration, artist=meta.artist, local_path=meta.local_path)
        if meta.thumbnail_url:
            song.thumbnail_path = download_thumbnail(meta.thumbnail_url, self.paths.thumbnails, song.id)
        song, created = self.db.add_song(song)
        log.info("Song importiert (%s): %s", adapter.display_name, song.title)
        return ImportResult(song, created)

    def queue_items(self, playlist_id: int) -> list[dict]:
        return [e.to_queue_item() for e in self.db.get_entries(playlist_id)]


__all__ = ["LibraryService", "ImportResult", "SourceError"]
