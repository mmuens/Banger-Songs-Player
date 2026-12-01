"""Zentraler Banger-Songs-Player-Server: ``python -m src.server``.

Enthält als getrennte logische Komponenten: Datenbank + Medienspeicher (Bibliothek), Discord-Bot
(einzige Discord-Verbindung), Playback-Service und die HTTP-/WebSocket-API für alle Clients.
Läuft unabhängig von jeder Desktop-Oberfläche weiter – auch wenn alle Clients geschlossen sind.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import ssl
import sys

from ..config.logging_setup import setup_logging
from ..config.settings import (APP_NAME, APP_VERSION, get_paths, get_runtime_config, get_server_config, get_songs_dir,
                               load_dotenv)
from ..library.database import DatabaseError, LibraryDatabase
from ..sources.registry import SourceRegistry
from .auth import AuthService, Permissions
from .core import ServerCore
from .instance_lock import InstanceLock
from .library import CentralLibrary
from .media_store import LocalMediaStore

log = logging.getLogger("server")
READY_PREFIX = "BSP_SERVER_READY"
EXIT_ALREADY_RUNNING = 4


async def run(args: argparse.Namespace, backend_factory=None) -> int:
    paths = get_paths().ensure()
    lock = InstanceLock(paths.data / "server.lock")
    if not lock.acquire():
        log.error("Der Server läuft bereits (Sperre %s). Es wird keine zweite Discord-Verbindung aufgebaut.",
                  paths.data / "server.lock")
        print("BSP_SERVER_ERROR Server läuft bereits", flush=True)
        return EXIT_ALREADY_RUNNING
    try:
        return await _serve(args, paths, backend_factory)
    finally:
        lock.release()


async def _serve(args, paths, backend_factory) -> int:
    from aiohttp import web

    from ..engine.service import EngineService
    from .http_api import build_app

    runtime = get_runtime_config()
    config = get_server_config()
    if args.port:
        from dataclasses import replace
        config = replace(config, port=args.port)
    if args.host:
        from dataclasses import replace
        config = replace(config, host=args.host)
    if not runtime.ffmpeg:
        log.error("FFmpeg nicht gefunden – Wiedergabe und Upload-Prüfung sind erst nach der Installation möglich.")

    try:
        db = LibraryDatabase(paths.database)
    except DatabaseError as exc:
        log.error("Datenbank: %s", exc)
        print(f"BSP_SERVER_ERROR {exc}", flush=True)
        return 2
    media = LocalMediaStore(get_songs_dir()).ensure()
    registry = SourceRegistry(runtime)
    library = CentralLibrary(db, media, registry, runtime.ffprobe, paths, config.upload_formats,
                             config.max_upload_bytes)
    report = await asyncio.to_thread(library.migrate_media)
    if report["migrated"] or report["missing"] or report["errors"]:
        log.info("Migration: %d übernommen (%d kopiert), %d fehlend, %d Fehler. Sicherung: %s",
                 report["migrated"], report["copied"], report["missing"], report["errors"], report["backup"])
    await asyncio.to_thread(library.scan_media_folder)

    auth = AuthService(db)
    core = ServerCore(db, library, auth, Permissions.from_env(), config)
    if backend_factory is None:
        from ..discord_bot.backend import DiscordBackend
        backend = DiscordBackend(runtime.ffmpeg, runtime.ffprobe)
    else:
        backend = backend_factory()
    service = EngineService(backend, registry, runtime.ffmpeg, core.on_engine_event)
    core.service = service

    app = build_app(core)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    ssl_ctx = None
    if config.tls_cert and config.tls_key:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(config.tls_cert, config.tls_key)
    site = web.TCPSite(runner, config.host, config.port, ssl_context=ssl_ctx)
    try:
        await site.start()
    except OSError as exc:
        log.error("Port %d ist belegt oder nicht verfügbar: %s", config.port, exc)
        print(f"BSP_SERVER_ERROR Port {config.port} belegt", flush=True)
        await runner.cleanup()
        db.close()
        return 3
    port = site._server.sockets[0].getsockname()[1] if site._server and site._server.sockets else config.port
    log.info("%s-Server %s läuft auf %s://%s:%d (Setup nötig: %s)", APP_NAME, APP_VERSION, config.scheme,
             config.host, port, auth.setup_required)
    print(f"{READY_PREFIX} {port}", flush=True)

    try:
        await core.startup()
    except Exception:
        log.exception("Fehler beim Start (Server läuft trotzdem weiter)")
    try:
        await core.shutdown_requested.wait()
    finally:
        log.info("Server wird beendet …")
        await core.close_all()
        await service.shutdown()
        await runner.cleanup()
        db.close()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} – zentraler Server")
    parser.add_argument("--port", type=int, default=0, help="Port (Standard: BSP_SERVER_PORT oder 8765)")
    parser.add_argument("--host", default="", help="Adresse (Standard: BSP_SERVER_HOST oder 0.0.0.0)")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    load_dotenv()
    setup_logging(get_paths().logs, "server", logging.DEBUG if args.debug else logging.INFO)
    try:
        code = asyncio.run(run(args))
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()
