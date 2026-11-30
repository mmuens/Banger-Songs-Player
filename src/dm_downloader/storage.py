"""Sichere Ablage im Songsverzeichnis: bereinigte Dateinamen, keine Überschreibungen, atomares Verschieben."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

TEMP_PREFIX = ".bsp-download-"
TEMP_SUFFIX = ".part"           # keine Medien-Endung -> wird vom Player nie als Song erkannt
MAX_NAME_LENGTH = 150
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                    *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
                    "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³"}
_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


class StorageError(Exception):
    pass


def sanitize_filename(name: str, fallback: str = "song") -> str:
    """Macht einen von außen kommenden Dateinamen für Windows sicher. Endung bleibt erhalten."""
    name = unicodedata.normalize("NFC", name or "")
    name = name.replace("\\", "/").split("/")[-1]           # Pfadbestandteile entfernen
    name = _INVALID_CHARS.sub("_", name)
    stem, ext = os.path.splitext(name)
    stem = stem.strip().strip(".").strip()                 # keine versteckten/„..“-Namen, kein Punkt am Ende
    ext = _INVALID_CHARS.sub("", ext).strip()
    if not stem:
        stem = fallback
    if stem.split(".")[0].strip().upper() in WINDOWS_RESERVED:
        stem = "_" + stem
    room = MAX_NAME_LENGTH - len(ext)
    if len(stem) > room:
        stem = stem[:room].rstrip(" .") or fallback
    return stem + ext


class SongStorage:
    def __init__(self, songs_dir: Path):
        self.songs_dir = Path(songs_dir)
        self._lock = threading.Lock()

    def ensure_dir(self) -> Path:
        self.songs_dir.mkdir(parents=True, exist_ok=True)
        return self.songs_dir

    def _root(self) -> Path:
        return self.songs_dir.resolve()

    def _check_inside(self, path: Path) -> Path:
        resolved = path.resolve()
        if resolved.parent != self._root():
            raise StorageError(f"Pfad liegt außerhalb des Songsverzeichnisses: {path}")
        return resolved

    def new_temp_path(self) -> Path:
        self.ensure_dir()
        return self._check_inside(self.songs_dir / f"{TEMP_PREFIX}{uuid.uuid4().hex}{TEMP_SUFFIX}")

    def candidates(self, filename: str):
        safe = sanitize_filename(filename)
        stem, ext = os.path.splitext(safe)
        yield safe
        for i in range(1, 10_000):
            yield f"{stem} ({i}){ext}"

    def finalize(self, temp: Path, original_name: str) -> Path:
        """Verschiebt die geprüfte temporäre Datei auf einen freien, endgültigen Namen. Thread-sicher und
        ohne Überschreiben – auch wenn mehrere Downloads denselben Namen haben."""
        temp = self._check_inside(temp)
        with self._lock:
            for name in self.candidates(original_name):
                target = self._check_inside(self.songs_dir / name)
                if target.exists():
                    continue
                try:
                    _move_no_overwrite(temp, target)
                except FileExistsError:
                    continue
                return target
        raise StorageError("Kein freier Dateiname gefunden")

    def remove_temp(self, temp: Path) -> None:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            log.warning("Temporäre Datei konnte nicht entfernt werden: %s", temp.name)

    def cleanup_stale_temps(self, max_age_s: float = 3600) -> int:
        """Entfernt liegengebliebene .part-Dateien (z. B. nach einem Absturz)."""
        if not self.songs_dir.is_dir():
            return 0
        removed = 0
        now = time.time()
        for p in self.songs_dir.glob(f"{TEMP_PREFIX}*{TEMP_SUFFIX}"):
            try:
                if now - p.stat().st_mtime > max_age_s:
                    p.unlink()
                    removed += 1
            except OSError:
                pass
        return removed


def _move_no_overwrite(src: Path, dst: Path) -> None:
    """Atomares Verschieben, das niemals eine vorhandene Datei überschreibt."""
    if os.name == "nt":
        os.rename(src, dst)  # Windows: schlägt mit FileExistsError fehl, wenn das Ziel existiert
        return
    try:
        os.link(src, dst)    # POSIX: Hardlink schlägt fehl, wenn das Ziel existiert
    except FileExistsError:
        raise
    except OSError:
        if dst.exists():
            raise FileExistsError(dst)
        os.rename(src, dst)
        return
    os.unlink(src)
