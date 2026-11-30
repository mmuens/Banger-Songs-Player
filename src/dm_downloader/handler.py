"""Verarbeitet Discord-Privatnachrichten mit MP3-/MP4-Anhängen.

Ablauf je Nachricht: nur echte 1:1-DMs → Absender in der Allowlist? → jeden Anhang einzeln prüfen,
streamend in eine temporäre Datei laden (Größenlimit, Timeout), Inhalt prüfen, ohne Überschreiben in
den Songs-Ordner verschieben → Rückmeldung per DM → gespeicherte Pfade an die App melden.

Die Klasse kennt discord.py nicht direkt (Duck-Typing), damit sie ohne Discord testbar ist.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Callable, Protocol

from ..config.settings import DmDownloadConfig
from .storage import SongStorage, StorageError
from .validator import Reject, ValidationError, check_attachment, check_content

log = logging.getLogger(__name__)
CHUNK_SIZE = 64 * 1024
MAX_REPLY = 1900


class Fetcher(Protocol):
    def stream(self, url: str) -> AsyncIterator[bytes]: ...


class DownloadError(Exception):
    pass


class AiohttpFetcher:
    """Streamt Anhänge vom Discord-CDN. aiohttp ist bereits als Abhängigkeit von discord.py installiert;
    ``Attachment.read()`` würde die ganze Datei in den Speicher laden."""

    def __init__(self, user_agent: str):
        self.user_agent = user_agent

    async def stream(self, url: str) -> AsyncIterator[bytes]:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=30)
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": self.user_agent}) as session:
                async with session.get(url, allow_redirects=False) as resp:
                    if resp.status != 200:
                        raise DownloadError(f"HTTP {resp.status}")
                    async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                        yield chunk
        except aiohttp.ClientError as exc:
            raise DownloadError(str(exc)) from exc


@dataclass
class FileResult:
    filename: str
    ok: bool
    message: str
    path: Path | None = None


class DmMediaHandler:
    def __init__(self, config_provider: Callable[[], DmDownloadConfig], fetcher: Fetcher, ffprobe: str | None,
                 is_dm_channel: Callable[[object], bool],
                 on_saved: Callable[[list[str]], None] | None = None):
        self.config_provider = config_provider
        self.fetcher = fetcher
        self.ffprobe = ffprobe
        self.is_dm_channel = is_dm_channel
        self.on_saved = on_saved
        self._semaphore: asyncio.Semaphore | None = None
        self._sem_size = 0
        self._storage: SongStorage | None = None

    # ---------------------------------------------------------------- Hilfen
    def _get_semaphore(self, size: int) -> asyncio.Semaphore:
        if self._semaphore is None or self._sem_size != size:
            self._semaphore = asyncio.Semaphore(size)
            self._sem_size = size
        return self._semaphore

    def _get_storage(self, songs_dir: Path) -> SongStorage:
        if self._storage is None or self._storage.songs_dir != songs_dir:
            self._storage = SongStorage(songs_dir)
        return self._storage

    def is_relevant(self, message) -> bool:
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return False
        if getattr(message, "guild", None) is not None:      # Server-Channels
            return False
        return self.is_dm_channel(getattr(message, "channel", None))  # keine Gruppen-DMs

    # ------------------------------------------------------------ Hauptlogik
    async def handle(self, message) -> str | None:
        """Verarbeitet eine Nachricht. Gibt den gesendeten Antworttext zurück (oder None ohne Aktion)."""
        if not self.is_relevant(message):
            return None
        attachments = list(getattr(message, "attachments", None) or [])
        if not attachments:
            return None                                       # normale Textnachricht
        cfg = self.config_provider()                          # Allowlist bei jeder Nachricht neu lesen
        author_id = int(message.author.id)
        if author_id not in cfg.allowed_user_ids:
            log.warning("DM-Download abgelehnt: Absender %s ist nicht freigeschaltet", author_id)
            return await self._reply(message, Reject.UNAUTHORIZED)

        storage = self._get_storage(cfg.songs_dir)
        try:
            await asyncio.to_thread(storage.ensure_dir)
            await asyncio.to_thread(storage.cleanup_stale_temps)
        except OSError as exc:
            log.error("Songsverzeichnis nicht verfügbar: %s", exc)
            return await self._reply(message, f"❌ {Reject.STORAGE}")

        sem = self._get_semaphore(cfg.max_concurrent)
        results = await asyncio.gather(*(self._process(a, cfg, storage, sem) for a in attachments))
        saved = [str(r.path) for r in results if r.ok and r.path]
        if saved and self.on_saved:
            try:
                self.on_saved(saved)
            except Exception:
                log.exception("Weitergabe gespeicherter Dateien fehlgeschlagen")
        return await self._reply(message, self.format_reply(results))

    async def _process(self, att, cfg: DmDownloadConfig, storage: SongStorage, sem: asyncio.Semaphore) -> FileResult:
        name = str(getattr(att, "filename", "") or "datei")
        size = getattr(att, "size", None)
        try:
            ext = check_attachment(name, size, getattr(att, "content_type", None), str(getattr(att, "url", "")),
                                   cfg.max_file_bytes)
        except ValidationError as exc:
            log.info("DM-Anhang abgelehnt (%s): %s", name, exc.message)
            return FileResult(name, False, exc.message)

        async with sem:
            temp = storage.new_temp_path()
            try:
                written = await asyncio.wait_for(self._download(att.url, temp, size, cfg.max_file_bytes), cfg.timeout)
                if size is not None and written != size:
                    raise DownloadError(f"unvollständig ({written} von {size} Bytes)")
                await asyncio.to_thread(check_content, temp, ext, self.ffprobe)
                final = await asyncio.to_thread(storage.finalize, temp, name)
            except ValidationError as exc:
                storage.remove_temp(temp)
                log.info("DM-Anhang abgelehnt (%s): %s", name, exc.message)
                return FileResult(name, False, exc.message)
            except (asyncio.TimeoutError, DownloadError, OSError) as exc:
                storage.remove_temp(temp)
                log.warning("DM-Download fehlgeschlagen (%s): %s", name, exc or "Zeitüberschreitung")
                return FileResult(name, False, Reject.FAILED)
            except StorageError as exc:
                storage.remove_temp(temp)
                log.error("Speichern fehlgeschlagen (%s): %s", name, exc)
                return FileResult(name, False, Reject.STORAGE)
            except asyncio.CancelledError:
                storage.remove_temp(temp)
                raise
        log.info("DM-Download gespeichert: %s", final.name)
        return FileResult(name, True, "gespeichert", final)

    async def _download(self, url: str, temp: Path, expected: int | None, max_bytes: int) -> int:
        limit = min(max_bytes, expected) if expected is not None else max_bytes
        written = 0
        f = await asyncio.to_thread(open, temp, "xb")
        try:
            async for chunk in self.fetcher.stream(url):
                written += len(chunk)
                if written > limit:
                    if expected is not None and written > expected:
                        raise DownloadError("mehr Daten als angekündigt")
                    raise ValidationError(Reject.TOO_LARGE.format(limit=round(max_bytes / 1024 / 1024)))
                await asyncio.to_thread(f.write, chunk)
        finally:
            await asyncio.to_thread(f.close)
        if written == 0:
            raise DownloadError("leere Antwort")
        return written

    # -------------------------------------------------------------- Antwort
    @staticmethod
    def format_reply(results: list[FileResult]) -> str:
        ok = [r for r in results if r.ok]
        bad = [r for r in results if not r.ok]
        parts = []
        if ok:
            word = "Datei" if len(ok) == 1 else "Dateien"
            parts.append(f"✅ {len(ok)} {word} erfolgreich heruntergeladen und gespeichert:\n"
                         + "\n".join(f"- {r.path.name if r.path else r.filename}" for r in ok))
        if bad:
            if not ok and len(bad) == 1:
                parts.append(f"❌ Die Datei „{bad[0].filename}“ wurde nicht gespeichert. {bad[0].message}")
            else:
                parts.append("❌ Nicht gespeichert:\n" + "\n".join(f"- {r.filename}: {r.message}" for r in bad))
        text = "\n\n".join(parts)
        return text if len(text) <= MAX_REPLY else text[:MAX_REPLY - 1] + "…"

    async def _reply(self, message, text: str) -> str:
        try:
            await message.channel.send(text)
        except Exception as exc:  # z. B. Absender hat DMs geschlossen
            log.warning("Rückmeldung per DM fehlgeschlagen: %s", exc)
        return text
