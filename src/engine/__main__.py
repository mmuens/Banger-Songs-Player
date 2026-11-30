"""Startpunkt der Audio-Engine: ``python -m src.engine``.

Normalerweise startet die Desktop-Anwendung die Engine automatisch als eigenen
Prozess. Für Diagnosezwecke kann sie auch eigenständig gestartet werden::

    python -m src.engine --standalone --port 8765
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import secrets as pysecrets
import sys
import threading

from ..application import protocol
from ..config.logging_setup import setup_logging
from ..config.settings import get_paths, get_runtime_config, load_dotenv
from ..sources.registry import SourceRegistry
from .server import EngineServer
from .service import EngineService

log = logging.getLogger("engine")


def _watch_parent(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """Beendet die Engine, sobald die Oberfläche (Elternprozess) wegfällt (stdin EOF)."""
    try:
        while True:
            chunk = sys.stdin.buffer.read(1) if sys.stdin else b""
            if not chunk:
                break
    except Exception:
        pass
    loop.call_soon_threadsafe(stop.set)


async def run(args: argparse.Namespace) -> int:
    get_paths().ensure()
    config = get_runtime_config()
    if not config.ffmpeg:
        log.error("FFmpeg nicht gefunden – Wiedergabe ist erst nach der Installation möglich.")

    secret = os.environ.get(protocol.ENV_SECRET, "")
    if not secret:
        if not args.standalone:
            log.error("Kein IPC-Geheimnis übergeben (%s). Engine wird beendet.", protocol.ENV_SECRET)
            return 2
        secret = pysecrets.token_urlsafe(24)
        print(f"IPC-Geheimnis für diese Sitzung: {secret}", flush=True)

    try:
        from ..discord_bot.backend import DiscordBackend
    except ImportError as exc:
        log.error("discord.py ist nicht installiert (%s). Bitte scripts\\setup.ps1 ausführen.", exc)
        print(f"BSP_ENGINE_ERROR discord.py fehlt: {exc}", flush=True)
        return 3

    registry = SourceRegistry(config)
    stop = asyncio.Event()
    server: EngineServer | None = None

    def emit(name: str, data: dict) -> None:
        if server is not None:
            server.broadcast(name, data)

    service = EngineService(DiscordBackend(config.ffmpeg, config.ffprobe), registry, config.ffmpeg, emit)
    server = EngineServer(service.handle, secret, port=args.port, on_shutdown=stop.set)
    port = await server.start()
    print(f"{protocol.READY_PREFIX} {port}", flush=True)

    if not args.standalone:
        threading.Thread(target=_watch_parent, args=(asyncio.get_running_loop(), stop), daemon=True).start()

    try:
        await stop.wait()
    finally:
        log.info("Engine wird beendet …")
        await service.shutdown()
        await server.close()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Banger Songs Player – Audio-Engine")
    parser.add_argument("--port", type=int, default=0, help="TCP-Port auf 127.0.0.1 (0 = automatisch)")
    parser.add_argument("--standalone", action="store_true", help="ohne Desktop-Anwendung starten")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    load_dotenv()
    setup_logging(get_paths().logs, "engine", logging.DEBUG if args.debug else logging.INFO)
    try:
        code = asyncio.run(run(args))
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()
