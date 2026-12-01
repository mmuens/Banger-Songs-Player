"""Zentrale Bibliothek: Songs, Wiedergabelisten, Uploads, Medien-Migration.

Einzige Stelle, die Datenbank und Medienspeicher gemeinsam verändert. Regeln:
* Ein Upload ist erst bestätigt, wenn die Datei geprüft im Speicher liegt UND der Datenbankeintrag steht.
  Scheitert der Datenbankeintrag, wird die Datei wieder entfernt.
* Gleicher Inhalt (SHA-256) wird nicht doppelt gespeichert; stattdessen kommt der vorhandene Song zurück.
* Uploads werden über eine Sperre serialisiert (Duplikatprüfung + Speichern + Eintrag sind atomar).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import AsyncIterator

from ..config.settings import Paths
from ..dm_downloader.storage import StorageError
from ..dm_downloader.validator import ValidationError, looks_like
from ..audio.ffmpeg import probe
from ..library.database import ConflictError, DatabaseError, LibraryDatabase
from ..library.models import MEDIA_PREFIX, PlaylistEntry, Song, SourceType, now_iso
from ..sources.base import SourceError
from ..sources.registry import SourceRegistry, download_thumbnail
from .media_store import LocalMediaStore, file_sha256

log = logging.getLogger(__name__)
SIGNATURE_FORMATS = {".mp3", ".mp4", ".m4a"}


class LibraryError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class CentralLibrary:
    def __init__(self, db: LibraryDatabase, media: LocalMediaStore, registry: SourceRegistry, ffprobe: str | None,
                 paths: Paths, upload_formats: tuple[str, ...], max_upload_bytes: int):
        self.db = db
        self.media = media
        self.registry = registry
        self.ffprobe = ffprobe
        self.paths = paths
        self.upload_formats = tuple(f".{f.lower().lstrip('.')}" for f in upload_formats)
        self.max_upload_bytes = max_upload_bytes
        self._ingest_lock = asyncio.Lock()

    # ================================================================ Darstellung
    def song_public(self, song: Song) -> dict:
        return song.to_public()

    def playlist_dict(self, playlist_id: int) -> dict | None:
        pl = self.db.get_playlist(playlist_id)
        if pl is None:
            return None
        d = pl.to_dict()
        d["entries"] = [{"entry_id": e.entry_id, "position": e.position, "song_id": e.song.id}
                        for e in self.db.get_entries(playlist_id)]
        return d

    def all_playlists(self) -> list[dict]:
        return [self.playlist_dict(p.id) for p in self.db.list_playlists()]

    def queue_item(self, entry: PlaylistEntry) -> dict:
        d = entry.to_queue_item()
        song = entry.song
        if song.source_type == SourceType.LOCAL and song.stored_filename:
            d["local_path"] = str(self.media.path(song.stored_filename))
        d["has_thumbnail"] = bool(song.thumbnail_path)
        d.pop("thumbnail_path", None)
        return d

    def queue_items(self, playlist_id: int) -> list[dict]:
        return [self.queue_item(e) for e in self.db.get_entries(playlist_id)]

    def media_path(self, song: Song) -> Path:
        if song.source_type != SourceType.LOCAL or not song.stored_filename:
            raise LibraryError("not_downloadable", "Dieser Song ist keine gespeicherte Datei (z. B. ein Link).")
        path = self.media.path(song.stored_filename)
        if not path.is_file():
            raise LibraryError("missing", "Die Mediendatei fehlt im Speicher.")
        return path

    # ================================================================ Prüfung
    def _validate_file(self, path: Path, original_name: str) -> dict:
        ext = Path(original_name).suffix.lower()
        if ext not in self.upload_formats:
            raise LibraryError("unsupported", "Nicht unterstütztes Format. Erlaubt: "
                               + ", ".join(f[1:].upper() for f in self.upload_formats))
        if ext in SIGNATURE_FORMATS and not looks_like(path, ".mp4" if ext == ".m4a" else ext):
            raise LibraryError("invalid_content", f"Der Dateiinhalt ist keine gültige {ext[1:].upper()}-Datei.")
        if not self.ffprobe:
            raise LibraryError("ffmpeg_missing", "FFmpeg/ffprobe fehlt auf dem Server.")
        try:
            info = probe(self.ffprobe, str(path), remote=False)
        except SourceError:
            raise LibraryError("invalid_content", "Die Datei ist beschädigt oder kein unterstütztes Format.")
        if not info.has_audio:
            raise LibraryError("no_audio", "Die Datei enthält keine Audiospur.")
        return {"duration": info.duration, "title": info.title, "artist": info.artist}

    # ================================================================ Upload
    async def ingest_upload(self, chunks: AsyncIterator[bytes], filename: str, uploaded_by: str) -> tuple[Song, bool]:
        """Nimmt einen Upload entgegen. Rückgabe: (Song, neu_angelegt)."""
        if not filename or Path(filename).suffix.lower() not in self.upload_formats:
            raise LibraryError("unsupported", "Nicht unterstütztes Format. Erlaubt: "
                               + ", ".join(f[1:].upper() for f in self.upload_formats))
        temp = self.media.new_temp()
        hasher = hashlib.sha256()
        size = 0
        try:
            f = await asyncio.to_thread(open, temp, "xb")
            try:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > self.max_upload_bytes:
                        raise LibraryError("too_large", f"Die Datei ist größer als das Upload-Limit "
                                           f"({self.max_upload_bytes // (1024 * 1024)} MB).")
                    hasher.update(chunk)
                    await asyncio.to_thread(f.write, chunk)
            finally:
                await asyncio.to_thread(f.close)
            if size == 0:
                raise LibraryError("empty", "Die Datei ist leer.")
            meta = await asyncio.to_thread(self._validate_file, temp, filename)
            digest = hasher.hexdigest()
            async with self._ingest_lock:
                existing = self.db.get_song_by_hash(digest)
                if existing:
                    self.media.discard_temp(temp)
                    return existing, False
                ref = await asyncio.to_thread(self.media.commit, temp, filename)
                song = Song(
                    title=meta["title"] or Path(filename).stem, artist=meta["artist"], duration=meta["duration"],
                    source=MEDIA_PREFIX + ref, source_type=SourceType.LOCAL, original_filename=Path(filename).name,
                    stored_filename=ref, file_format=Path(filename).suffix.lower().lstrip("."), file_size=size,
                    content_hash=digest, uploaded_at=now_iso(), uploaded_by=uploaded_by,
                )
                try:
                    self.db.add_song(song)
                except Exception as exc:  # Datenbank fehlgeschlagen -> Datei wieder entfernen
                    self.media.delete(ref)
                    log.error("Upload-Eintrag fehlgeschlagen, Datei entfernt: %s", exc)
                    raise LibraryError("database", "Der Song konnte nicht gespeichert werden (Datenbankfehler).")
            log.info("Upload gespeichert: %s (%s, %d Bytes) von %s", ref, song.title, size, uploaded_by)
            return song, True
        except BaseException:
            self.media.discard_temp(temp)
            raise

    def register_file(self, path: Path, uploaded_by: str) -> tuple[Song | None, bool]:
        """Nimmt eine Datei auf, die bereits im Medienspeicher liegt (DM-Download, Ordner-Abgleich).
        Gleicher Inhalt wie ein vorhandener Song -> kein neuer Eintrag."""
        path = Path(path)
        if not self.media.contains(path) or not path.is_file():
            raise LibraryError("invalid", "Datei liegt nicht im Medienspeicher.")
        existing = self.db.get_song_by_stored(path.name)
        if existing:
            return existing, False
        try:
            meta = self._validate_file(path, path.name)
        except LibraryError as exc:
            log.info("Datei %s nicht übernommen: %s", path.name, exc.message)
            return None, False
        digest = file_sha256(path)
        dup = self.db.get_song_by_hash(digest)
        if dup:
            log.info("Datei %s ist inhaltsgleich mit „%s“ – kein doppelter Eintrag", path.name, dup.title)
            return dup, False
        song = Song(title=meta["title"] or path.stem, artist=meta["artist"], duration=meta["duration"],
                    source=MEDIA_PREFIX + path.name, source_type=SourceType.LOCAL, original_filename=path.name,
                    stored_filename=path.name, file_format=path.suffix.lower().lstrip("."),
                    file_size=path.stat().st_size, content_hash=digest, uploaded_at=now_iso(), uploaded_by=uploaded_by)
        self.db.add_song(song)
        return song, True

    def import_url(self, url: str, uploaded_by: str) -> tuple[Song, bool]:
        """Suno-/Audio-URL prüfen und als Link-Song anlegen (blockierend, im Thread aufrufen)."""
        ref = (url or "").strip()
        if not ref.lower().startswith(("http://", "https://")):
            raise LibraryError("bad_args", "Bitte eine http(s)-URL angeben. Dateien bitte hochladen.")
        try:
            meta = self.registry.inspect(ref)
        except SourceError as exc:
            raise LibraryError(exc.code, exc.message)
        existing = self.db.get_song_by_source(meta.source)
        if existing:
            return existing, False
        song = Song(title=meta.title, source=meta.source, source_type=meta.source_type, duration=meta.duration,
                    artist=meta.artist, uploaded_at=now_iso(), uploaded_by=uploaded_by)
        if meta.thumbnail_url:
            song.thumbnail_path = download_thumbnail(meta.thumbnail_url, self.paths.thumbnails, song.id)
        self.db.add_song(song)
        return song, True

    # ================================================================ Bearbeiten
    def update_song(self, song_id: str, **fields) -> Song:
        song = self.db.get_song(song_id)
        if not song:
            raise LibraryError("not_found", "Der Song existiert nicht (mehr).")
        for key in ("title", "artist", "album"):
            if key in fields and fields[key] is not None:
                value = str(fields[key]).strip()[:300]
                if key == "title" and not value:
                    raise LibraryError("bad_args", "Der Titel darf nicht leer sein.")
                setattr(song, key, value or None)
        self.db.update_song(song)
        return song

    def delete_song(self, song_id: str) -> tuple[Song, list[int]]:
        song = self.db.get_song(song_id)
        if not song:
            raise LibraryError("not_found", "Der Song existiert nicht (mehr).")
        pids = self.db.delete_song(song_id)
        if song.stored_filename and not self.db.get_song_by_stored(song.stored_filename):
            self.media.delete(song.stored_filename)
        if song.thumbnail_path:
            try:
                Path(song.thumbnail_path).unlink(missing_ok=True)
            except OSError:
                pass
        return song, pids

    # ================================================================ Migration
    def migrate_media(self) -> dict:
        """Übernimmt alle lokalen Songs, die noch auf absolute Pfade zeigen, in den zentralen Speicher.
        Nicht destruktiv: Dateien außerhalb werden kopiert (nie verschoben/gelöscht); fehlende Dateien
        werden markiert, ihre Einträge bleiben erhalten. Wiederholbar (bereits migrierte werden übersprungen)."""
        report = {"migrated": 0, "copied": 0, "missing": 0, "errors": 0, "backup": None}
        pending = [s for s in self.db.list_songs() if s.source_type == SourceType.LOCAL and not s.stored_filename]
        if not pending:
            return report
        backup = self.db.backup("vor-medien-migration")
        report["backup"] = str(backup) if backup else None
        for song in pending:
            src = Path(song.local_path or song.source)
            if not src.is_file():
                if not song.missing:
                    song.missing = True
                    self.db.update_song(song)
                report["missing"] += 1
                log.warning("Migration: Datei fehlt, Eintrag bleibt erhalten: %s", src)
                continue
            copied_ref = None
            try:
                if self.media.contains(src):
                    ref = src.name
                    if self.db.get_song_by_stored(ref):
                        raise LibraryError("conflict", f"{ref} ist bereits einem anderen Song zugeordnet")
                else:
                    ref = copied_ref = self.media.import_copy(src)
                    report["copied"] += 1
                stored = self.media.path(ref)
                song.stored_filename = ref
                song.original_filename = song.original_filename or src.name
                song.file_format = src.suffix.lower().lstrip(".")
                song.file_size = stored.stat().st_size
                song.content_hash = file_sha256(stored)
                song.uploaded_at = song.uploaded_at or song.added_at
                song.source = MEDIA_PREFIX + ref
                song.local_path = None
                song.missing = False
                self.db.update_song(song)
                report["migrated"] += 1
            except Exception as exc:
                report["errors"] += 1
                if copied_ref:
                    self.media.delete(copied_ref)
                log.error("Migration von %s fehlgeschlagen: %s", src, exc)
        log.info("Medien-Migration: %s", report)
        return report

    def scan_media_folder(self) -> list[Song]:
        """Nimmt Dateien im Medienspeicher auf, die noch keinem Song zugeordnet sind."""
        new = []
        for path in self.media.list_files():
            if path.suffix.lower() not in self.upload_formats and path.suffix.lower() not in SIGNATURE_FORMATS:
                continue
            if self.db.get_song_by_stored(path.name):
                continue
            try:
                song, created = self.register_file(path, "ordner")
            except (LibraryError, DatabaseError, OSError) as exc:
                log.warning("Ordner-Abgleich: %s übersprungen (%s)", path.name, exc)
                continue
            if created and song:
                new.append(song)
        if new:
            log.info("Ordner-Abgleich: %d neue Datei(en) aufgenommen", len(new))
        return new


__all__ = ["CentralLibrary", "LibraryError", "ConflictError", "StorageError", "ValidationError"]
