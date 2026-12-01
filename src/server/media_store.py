"""Zentraler Mediendateispeicher.

Die eigentlichen MP3-/MP4-Dateien liegen nicht in der Datenbank, sondern in einem Verzeichnis auf dem
Server (Standard: ``D:\\Banger Songs Player\\songs``). Die Datenbank speichert nur die Referenz
(``stored_filename``). Die Schnittstelle :class:`MediaStore` ist bewusst klein gehalten, damit sich
später ein anderer Speicher (z. B. NAS oder Objektspeicher) als weitere Implementierung ergänzen lässt.
"""
from __future__ import annotations

import hashlib
import logging
import shutil
from abc import ABC, abstractmethod
from pathlib import Path

from ..dm_downloader.storage import TEMP_PREFIX, TEMP_SUFFIX, SongStorage, StorageError

log = logging.getLogger(__name__)
HASH_CHUNK = 1024 * 1024


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(HASH_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


class MediaStore(ABC):
    @abstractmethod
    def new_temp(self) -> Path: ...

    @abstractmethod
    def commit(self, temp: Path, original_name: str) -> str:
        """Übernimmt eine geprüfte temporäre Datei. Gibt die Speicherreferenz zurück."""

    @abstractmethod
    def import_copy(self, source: Path) -> str:
        """Kopiert eine vorhandene Datei in den Speicher (für Migrationen)."""

    @abstractmethod
    def path(self, ref: str) -> Path: ...

    @abstractmethod
    def exists(self, ref: str) -> bool: ...

    @abstractmethod
    def delete(self, ref: str) -> None: ...

    @abstractmethod
    def discard_temp(self, temp: Path) -> None: ...


class LocalMediaStore(MediaStore):
    def __init__(self, root: Path):
        self.root = Path(root)
        self.storage = SongStorage(self.root)

    def ensure(self) -> "LocalMediaStore":
        self.storage.ensure_dir()
        removed = self.storage.cleanup_stale_temps(max_age_s=600)
        if removed:
            log.info("%d verwaiste temporäre Upload-Dateien entfernt", removed)
        return self

    def new_temp(self) -> Path:
        return self.storage.new_temp_path()

    def commit(self, temp: Path, original_name: str) -> str:
        return self.storage.finalize(temp, original_name).name

    def import_copy(self, source: Path) -> str:
        temp = self.new_temp()
        try:
            shutil.copy2(source, temp)
            return self.commit(temp, source.name)
        except BaseException:
            self.discard_temp(temp)
            raise

    def path(self, ref: str) -> Path:
        p = (self.root / ref).resolve()
        if p.parent != self.root.resolve() or ref != p.name:
            raise StorageError(f"Ungültige Speicherreferenz: {ref!r}")
        return p

    def contains(self, path: Path) -> bool:
        try:
            return Path(path).resolve().parent == self.root.resolve()
        except OSError:
            return False

    def exists(self, ref: str) -> bool:
        try:
            return self.path(ref).is_file()
        except StorageError:
            return False

    def delete(self, ref: str) -> None:
        try:
            self.path(ref).unlink(missing_ok=True)
        except (OSError, StorageError) as exc:
            log.warning("Mediendatei konnte nicht gelöscht werden (%s): %s", ref, exc)

    def discard_temp(self, temp: Path) -> None:
        self.storage.remove_temp(temp)

    def list_files(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted(p for p in self.root.iterdir()
                      if p.is_file() and not p.name.startswith(TEMP_PREFIX) and not p.name.endswith(TEMP_SUFFIX)
                      and not p.name.startswith("."))
