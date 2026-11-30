"""Prüfung von Discord-Anhängen: Endung, MIME-Typ, Größe, Dateiinhalt und Abspielbarkeit."""
from __future__ import annotations

import os
import urllib.parse
from pathlib import Path

from ..audio.ffmpeg import probe
from ..sources.base import SourceError

ALLOWED_EXTENSIONS = (".mp3", ".mp4")
MIME_TYPES = {
    ".mp3": {"audio/mpeg", "audio/mp3", "audio/mpeg3", "audio/x-mpeg", "audio/x-mpeg-3"},
    ".mp4": {"video/mp4", "audio/mp4", "application/mp4", "audio/x-m4a", "video/x-m4v"},
}
GENERIC_MIME = {"", "application/octet-stream", "binary/octet-stream"}
DISCORD_CDN_HOSTS = {"cdn.discordapp.com", "media.discordapp.net", "cdn.discord.com"}


class Reject:
    """Ablehnungsgründe mit den Rückmeldetexten für Discord."""
    UNAUTHORIZED = "❌ Du bist nicht berechtigt, Dateien an diesen Bot zu senden."
    UNSUPPORTED = "Nicht unterstütztes Format. Unterstützte Formate sind MP3 und MP4."
    TOO_LARGE = "Die Datei ist zu groß und überschreitet das konfigurierte Upload-Limit ({limit} MB)."
    FAILED = "Der Download ist fehlgeschlagen. Bitte versuche es erneut."
    INVALID_CONTENT = "Der Dateiinhalt ist keine gültige {fmt}-Datei (beschädigt oder falsch benannt)."
    NO_AUDIO = "Die Datei enthält keine Audiospur und kann nicht abgespielt werden."
    STORAGE = "Die Datei konnte nicht gespeichert werden."


class ValidationError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def extension_of(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def check_attachment(filename: str, size: int | None, content_type: str | None, url: str,
                     max_bytes: int) -> str:
    """Prüft die Metadaten vor dem Download. Gibt die (kleingeschriebene) Endung zurück."""
    ext = extension_of(filename)
    if ext not in ALLOWED_EXTENSIONS:
        raise ValidationError(Reject.UNSUPPORTED)
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime not in GENERIC_MIME and mime not in MIME_TYPES[ext]:
        raise ValidationError(Reject.UNSUPPORTED)
    if size is not None and size > max_bytes:
        raise ValidationError(Reject.TOO_LARGE.format(limit=round(max_bytes / 1024 / 1024)))
    host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    if urllib.parse.urlsplit(url or "").scheme != "https" or host not in DISCORD_CDN_HOSTS:
        raise ValidationError(Reject.FAILED)
    return ext


def looks_like(path: Path, ext: str) -> bool:
    """Prüft die Dateisignatur (Magic Bytes) passend zur Endung."""
    with open(path, "rb") as f:
        head = f.read(4096)
    if ext == ".mp4":
        return len(head) >= 12 and head[4:8] == b"ftyp"
    if ext == ".mp3":
        if head[:3] == b"ID3":
            return True
        # MPEG-Audio-Frame-Sync irgendwo am Anfang (manche Dateien beginnen mit Füllbytes)
        for i in range(min(len(head) - 1, 2048)):
            if head[i] == 0xFF and (head[i + 1] & 0xE0) == 0xE0 and (head[i + 1] & 0x06) != 0:
                return True
        return False
    return False


def check_content(path: Path, ext: str, ffprobe: str | None) -> float | None:
    """Prüft den heruntergeladenen Inhalt. Gibt die Dauer zurück (falls ermittelbar)."""
    fmt = ext[1:].upper()
    if not looks_like(path, ext):
        raise ValidationError(Reject.INVALID_CONTENT.format(fmt=fmt))
    if not ffprobe:
        return None  # ohne ffprobe bleibt es bei der Signaturprüfung
    try:
        info = probe(ffprobe, str(path), remote=False)
    except SourceError:
        raise ValidationError(Reject.INVALID_CONTENT.format(fmt=fmt))
    if not info.has_audio:
        raise ValidationError(Reject.NO_AUDIO)
    return info.duration
