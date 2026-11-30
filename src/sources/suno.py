"""Adapter für Suno-Songlinks (``https://suno.com/song/<id>`` und Kurzlinks ``/s/<code>``).

Suno bietet keine offizielle öffentliche API zum Abspielen an. Für Songs, die vom
Urheber öffentlich oder per Link geteilt wurden, stellt die Songseite selbst
öffentliche Metadaten bereit (Open-Graph-Tags wie ``og:title``/``og:image``/
``og:audio``), und der Web-Player der Seite streamt dieselbe MP3-Datei vom
öffentlichen Suno-CDN. Genau diese öffentlich ausgelieferte Datei nutzt der Adapter
– ohne Anmeldung, ohne Cookies und ohne irgendeine Zugangssperre zu umgehen.

Private Songs liefern keinen Zugriff (HTTP 403/404). In diesem Fall meldet der
Adapter das verständlich und bietet an, die in Suno heruntergeladene Datei lokal
zu importieren.

Der Audio-Link wird bei jeder Wiedergabe neu ermittelt, gespeichert wird nur die
Seiten-URL.
"""
from __future__ import annotations

import html
import logging
import re
import urllib.parse
from html.parser import HTMLParser

from ..audio.ffmpeg import probe
from ..library.models import SourceType
from .base import ErrorCode, PlayableInput, SongMetadata, SourceAdapter, SourceError
from .direct_url import is_media_content_type
from .http import http_request, normalize_url, probe_remote_media

SUNO_HOSTS = {"suno.com", "www.suno.com", "app.suno.ai", "suno.ai", "www.suno.ai"}
TRUSTED_MEDIA_SUFFIXES = (".suno.ai", ".suno.com")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
SONG_PATH_RE = re.compile(r"^/(?:song|embed|listen)/(" + UUID_RE.pattern + r")", re.I)
SHORT_PATH_RE = re.compile(r"^/s/[A-Za-z0-9_-]{4,64}/?$")
CDN_AUDIO = "https://cdn1.suno.ai/{id}.mp3"

log = logging.getLogger(__name__)


class _MetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self._in_title = False
        self.title = ""

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = {k.lower(): (v or "") for k, v in attrs}
            key = (a.get("property") or a.get("name") or "").lower()
            if key and "content" in a and key not in self.meta:
                self.meta[key] = a["content"].strip()
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def _clean_title(raw: str) -> tuple[str, str | None]:
    t = html.unescape(raw or "").strip()
    t = re.sub(r"\s*[|\-–]\s*Suno\s*$", "", t, flags=re.I).strip()
    artist = None
    m = re.match(r"^(.*)\s+by\s+(@?[^|]+?)$", t)
    if m and m.group(1).strip():
        t, artist = m.group(1).strip(), m.group(2).strip().lstrip("@")
    return t or "Suno-Song", artist


def _trusted_media(url: str | None) -> str | None:
    if not url:
        return None
    try:
        url = normalize_url(html.unescape(url))
    except SourceError:
        return None
    host = urllib.parse.urlsplit(url).hostname or ""
    if host in SUNO_HOSTS or host.endswith(TRUSTED_MEDIA_SUFFIXES):
        return url
    return None


class SunoSource(SourceAdapter):
    source_type = SourceType.SUNO
    display_name = "Suno"

    def __init__(self, ffprobe: str | None):
        self.ffprobe = ffprobe

    def matches(self, reference: str) -> bool:
        try:
            host = urllib.parse.urlsplit(normalize_url(reference)).hostname or ""
        except SourceError:
            return False
        return host in SUNO_HOSTS

    # ------------------------------------------------------------------ intern
    def _song_id(self, url: str) -> str:
        parts = urllib.parse.urlsplit(url)
        m = SONG_PATH_RE.match(parts.path)
        if m:
            return m.group(1).lower()
        if SHORT_PATH_RE.match(parts.path):
            resp = http_request(url, max_bytes=500_000)
            m = SONG_PATH_RE.match(urllib.parse.urlsplit(resp.url).path)
            if m:
                return m.group(1).lower()
            found = UUID_RE.search(resp.body.decode("utf-8", "replace"))
            if found:
                return found.group(0).lower()
            raise SourceError(ErrorCode.EXPIRED, "Der Suno-Kurzlink führt zu keinem Song (abgelaufen oder ungültig).")
        raise SourceError(ErrorCode.UNSUPPORTED,
                          "Diese Suno-Adresse ist kein Songlink. Erwartet wird z. B. https://suno.com/song/<ID>.")

    def _page(self, song_id: str) -> tuple[dict, str, str]:
        """Lädt die öffentliche Songseite für Titel/Künstler/Cover. Fehler sind nicht fatal: Die Audiodatei
        wird notfalls direkt über den öffentlichen CDN-Link gesucht."""
        page_url = f"https://suno.com/song/{song_id}"
        try:
            resp = http_request(page_url, max_bytes=3_000_000, headers={"Accept": "text/html"})
        except SourceError as exc:
            log.info("Suno-Seite %s nicht lesbar (%s) – versuche CDN direkt", song_id, exc.message)
            return {}, "", page_url
        body = resp.body.decode("utf-8", "replace")
        parser = _MetaParser()
        try:
            parser.feed(body)
        except Exception:
            pass
        meta = dict(parser.meta)
        meta["_html_title"] = parser.title.strip()
        if "og:title" not in meta and parser.title:
            meta["og:title"] = parser.title
        return meta, body, page_url

    def _audio_url(self, song_id: str, meta: dict, body: str) -> str:
        candidates = [meta.get(k) for k in ("og:audio", "og:audio:url", "og:audio:secure_url", "twitter:player:stream")]
        # Im Seiten-HTML eingebettete Audio-Links – nur solche mit der Song-ID (schließt z. B. sil-100.mp3 aus)
        for m in re.finditer(r"https://cdn\d*\.suno\.ai/" + re.escape(song_id) + r"\.(?:mp3|m4a)", body):
            candidates.append(m.group(0))
        candidates.append(CDN_AUDIO.format(id=song_id))
        seen: set[str] = set()
        last_error: SourceError | None = None
        for cand in candidates:
            url = _trusted_media(cand)
            if not url or url in seen:
                continue
            seen.add(url)
            try:
                resp = probe_remote_media(url, allow_private=False)
            except SourceError as exc:
                log.info("Suno-Audio %s nicht verfügbar: %s", url, exc.message)
                last_error = exc
                continue
            if is_media_content_type(resp.content_type) or resp.url.lower().endswith(".mp3"):
                log.info("Suno-Audio gefunden: %s (%s)", resp.url, resp.content_type or "?")
                return resp.url
            log.info("Suno-Kandidat %s ist keine Audiodatei (%s)", url, resp.content_type)
        if last_error and last_error.code in (ErrorCode.NETWORK,):
            raise last_error
        raise SourceError(ErrorCode.PRIVATE,
                          "Suno gibt die Audiodatei nicht mehr ohne Anmeldung frei (seit Ende August 2026 sind die "
                          "öffentlichen MP3-Links gesperrt). Direktes Streamen von Suno-Links ist daher nicht "
                          "möglich. Lade den Song in Suno herunter (Menü „…“ → Download) und importiere die Datei.",
                          offer_local_import=True)

    # --------------------------------------------------------------- Vertrag
    def inspect(self, reference: str) -> SongMetadata:
        url = normalize_url(reference)
        song_id = self._song_id(url)
        meta, body, page_url = self._page(song_id)
        audio = self._audio_url(song_id, meta, body)
        title, artist = _clean_title(meta.get("og:title") or meta.get("twitter:title") or "")
        if not artist and meta.get("_html_title"):
            # <title> lautet z. B. "THE INNER WORLD 2 by ThreeSeven | Suno"
            _t, artist = _clean_title(meta["_html_title"])
        artist = artist or meta.get("music:musician") or None
        if title == "Suno-Song" and not meta:
            title = f"Suno-Song {song_id[:8]}"
        duration = None
        for key in ("music:duration", "og:audio:duration", "og:video:duration"):
            try:
                if meta.get(key):
                    duration = float(meta[key])
                    break
            except ValueError:
                pass
        if duration is None:
            try:
                duration = probe(self.ffprobe, audio, remote=True).duration
            except SourceError:
                duration = None
        return SongMetadata(source=page_url, source_type=self.source_type, title=title, artist=artist,
                            duration=duration, thumbnail_url=_trusted_media(meta.get("og:image")))

    def resolve(self, song: dict) -> PlayableInput:
        url = normalize_url(song["source"])
        song_id = self._song_id(url)
        try:
            meta, body, _ = self._page(song_id)
        except SourceError:
            raise
        audio = self._audio_url(song_id, meta, body)
        return PlayableInput(input=audio, is_remote=True, duration=song.get("duration"))
