"""Adapter für direkte Audio-URLs (die URL liefert selbst eine Audiodatei)."""
from __future__ import annotations

import posixpath
import urllib.parse

from ..audio.ffmpeg import probe
from ..library.models import SourceType
from .base import ErrorCode, PlayableInput, SongMetadata, SourceAdapter, SourceError
from .http import normalize_url, probe_remote_media

AUDIO_EXTENSIONS = {".mp3", ".m4a", ".mp4", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac", ".webm", ".weba"}
AUDIO_CONTENT_TYPES = ("audio/", "video/mp4", "video/webm", "application/ogg")


def is_media_content_type(ctype: str) -> bool:
    return any(ctype.startswith(p) for p in AUDIO_CONTENT_TYPES)


class DirectUrlSource(SourceAdapter):
    source_type = SourceType.DIRECT_URL
    display_name = "Audio-URL"

    def __init__(self, ffprobe: str | None, allow_private: bool = False):
        self.ffprobe = ffprobe
        self.allow_private = allow_private

    def matches(self, reference: str) -> bool:
        return reference.strip().lower().startswith(("http://", "https://"))

    def _check(self, url: str) -> str:
        """Prüft, dass hinter der URL wirklich Audio liegt. Gibt die finale URL zurück."""
        resp = probe_remote_media(url, self.allow_private)
        ctype = resp.content_type
        if ctype in ("text/html", "application/xhtml+xml"):
            raise SourceError(ErrorCode.UNSUPPORTED,
                              "Die URL führt zu einer Webseite, nicht zu einer Audiodatei. Diese Plattform wird nicht "
                              "unterstützt. Lade den Song – sofern erlaubt – herunter und importiere ihn als lokale Datei.",
                              offer_local_import=True)
        ext = posixpath.splitext(urllib.parse.urlsplit(resp.url).path)[1].lower()
        if not is_media_content_type(ctype) and ext not in AUDIO_EXTENSIONS:
            raise SourceError(ErrorCode.UNSUPPORTED,
                              f"Unter der URL liegt keine erkennbare Audiodatei (Typ: {ctype or 'unbekannt'}).",
                              offer_local_import=True)
        return resp.url

    def inspect(self, reference: str) -> SongMetadata:
        url = normalize_url(reference)
        final = self._check(url)
        info = probe(self.ffprobe, final, remote=True)
        if not info.has_audio:
            raise SourceError(ErrorCode.NO_AUDIO, "Die Datei unter der URL enthält keine Audiospur.")
        name = posixpath.basename(urllib.parse.unquote(urllib.parse.urlsplit(final).path))
        title = info.title or posixpath.splitext(name)[0] or urllib.parse.urlsplit(final).hostname or "Unbenannt"
        return SongMetadata(source=url, source_type=self.source_type, title=title, artist=info.artist,
                            duration=info.duration)

    def resolve(self, song: dict) -> PlayableInput:
        final = self._check(normalize_url(song["source"]))
        return PlayableInput(input=final, is_remote=True, duration=song.get("duration"))
