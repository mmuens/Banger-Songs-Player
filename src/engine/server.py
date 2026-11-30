"""Lokaler IPC-Server der Engine (JSON-Lines über TCP auf 127.0.0.1)."""
from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Awaitable, Callable

from ..application import protocol
from .service import CommandError

log = logging.getLogger(__name__)

HELLO_TIMEOUT = 5.0
QUIET_COMMANDS = {"get_status", "ping"}


class EngineServer:
    def __init__(self, handler: Callable[[str, dict], Awaitable[object]], secret: str,
                 host: str = "127.0.0.1", port: int = 0, on_shutdown: Callable[[], None] | None = None):
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("Die Engine lauscht aus Sicherheitsgründen nur auf localhost")
        if not secret:
            raise ValueError("Ein IPC-Geheimnis ist erforderlich")
        self.handler = handler
        self.secret = secret
        self.host = host
        self.port = port
        self.on_shutdown = on_shutdown
        self._server: asyncio.base_events.Server | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, self.host, self.port, limit=protocol.MAX_LINE_BYTES)
        self.port = self._server.sockets[0].getsockname()[1]
        log.info("IPC-Server lauscht auf %s:%d", self.host, self.port)
        return self.port

    async def close(self) -> None:
        if self._server:
            self._server.close()
        for w in list(self._clients):
            try:
                w.close()
            except Exception:
                pass
        self._clients.clear()
        if self._server:
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2)
            except (asyncio.TimeoutError, Exception):
                pass

    def broadcast(self, name: str, data: dict) -> None:
        payload = protocol.encode(protocol.event(name, data))
        for w in list(self._clients):
            try:
                if w.is_closing():
                    self._clients.discard(w)
                    continue
                w.write(payload)
            except Exception:
                self._clients.discard(w)

    async def _send(self, writer: asyncio.StreamWriter, message: dict) -> None:
        try:
            writer.write(protocol.encode(message))
            await writer.drain()
        except (ConnectionError, RuntimeError):
            self._clients.discard(writer)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        try:
            line = await asyncio.wait_for(reader.readline(), HELLO_TIMEOUT)
            hello = protocol.decode(line)
            given = str(hello.get("secret", ""))
            if hello.get("type") != "hello" or not hmac.compare_digest(given.encode(), self.secret.encode()):
                log.warning("IPC: Verbindung von %s abgelehnt (Authentifizierung fehlgeschlagen)", peer)
                writer.close()
                return
        except (asyncio.TimeoutError, protocol.ProtocolError, ValueError, ConnectionError, UnicodeDecodeError):
            writer.close()
            return
        await self._send(writer, {"type": "hello_ok", "version": protocol.PROTOCOL_VERSION})
        self._clients.add(writer)
        log.info("IPC: Client verbunden (%s)", hello.get("client", "?"))
        try:
            while True:
                try:
                    line = await reader.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    log.warning("IPC: Nachricht zu groß – Verbindung wird getrennt")
                    break
                if not line:
                    break
                try:
                    msg = protocol.decode(line)
                except (protocol.ProtocolError, UnicodeDecodeError) as exc:
                    await self._send(writer, protocol.fail(None, "protocol", str(exc)))
                    continue
                if msg.get("type") != "request":
                    continue
                task = asyncio.create_task(self._dispatch(writer, msg))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        except ConnectionError:
            pass
        finally:
            self._clients.discard(writer)
            try:
                writer.close()
            except Exception:
                pass
            log.info("IPC: Client getrennt")

    async def _dispatch(self, writer: asyncio.StreamWriter, msg: dict) -> None:
        req_id = msg.get("id")
        cmd = str(msg.get("cmd", ""))
        args = msg.get("args") or {}
        if cmd not in protocol.COMMANDS:
            await self._send(writer, protocol.fail(req_id, "unknown_command", f"Unbekannter Befehl: {cmd}"))
            return
        if cmd not in QUIET_COMMANDS:
            # Argumente bewusst nicht loggen (connect kann ein Token enthalten)
            log.info("IPC-Befehl: %s", cmd)
        try:
            result = await self.handler(cmd, args)
            await self._send(writer, protocol.ok(req_id, result))
        except CommandError as exc:
            await self._send(writer, protocol.fail(req_id, exc.code, exc.message))
        except Exception as exc:
            log.exception("Befehl %s fehlgeschlagen", cmd)
            await self._send(writer, protocol.fail(req_id, "internal", f"Interner Fehler: {exc}"))
        if cmd == "shutdown" and self.on_shutdown:
            self.on_shutdown()
