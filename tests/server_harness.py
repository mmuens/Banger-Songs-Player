"""Startet einen echten zentralen Server (aiohttp) in-process mit nachgebildetem Discord-Backend."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
from aiohttp import web

from src.config.settings import Paths, RuntimeConfig, ServerConfig
from src.engine.service import EngineService
from src.library.database import LibraryDatabase
from src.server.auth import AuthService, Permissions
from src.server.core import ServerCore
from src.server.http_api import build_app
from src.server.library import CentralLibrary
from src.server.media_store import LocalMediaStore
from src.sources.registry import SourceRegistry

from .conftest import FFMPEG, FFPROBE
from .fakes import FakeBackend

ADMIN = ("admin", "admin-passwort-123")
USER = ("freund", "freund-passwort-123")


class Harness:
    def __init__(self, root: Path, perms: Permissions | None = None, max_upload: int = 50 * 1024 * 1024):
        self.root = Path(root)
        self.perms = perms or Permissions()
        self.max_upload = max_upload
        self.backend = FakeBackend()

    async def start(self) -> "Harness":
        r = self.root
        self.paths = Paths(root=r, data=r / "data", database=r / "data" / "library.db", logs=r / "logs",
                           thumbnails=r / "data" / "thumbnails").ensure()
        self.db = LibraryDatabase(self.paths.database)
        self.media = LocalMediaStore(r / "songs").ensure()
        runtime = RuntimeConfig(FFMPEG, FFPROBE, True)
        self.config = ServerConfig(host="127.0.0.1", port=0, allow_public=False, tls_cert=None, tls_key=None,
                                   max_upload_bytes=self.max_upload, upload_formats=("mp3", "mp4", "m4a"),
                                   server_name="testserver")
        registry = SourceRegistry(runtime)
        self.library = CentralLibrary(self.db, self.media, registry, FFPROBE, self.paths, self.config.upload_formats,
                                      self.max_upload)
        self.library.migrate_media()
        self.library.scan_media_folder()
        self.auth = AuthService(self.db)
        self.core = ServerCore(self.db, self.library, self.auth, self.perms, self.config)
        self.service = EngineService(self.backend, registry, FFMPEG or "ffmpeg", self.core.on_engine_event)
        self.core.service = self.service
        self.runner = web.AppRunner(build_app(self.core))
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        await self.core.startup()
        return self

    async def stop(self) -> None:
        await self.core.close_all()
        await self.service.shutdown()
        await self.runner.cleanup()
        self.db.close()

    def ensure_users(self) -> None:
        if self.auth.setup_required:
            self.auth.create_user(*ADMIN, role="admin")
            self.auth.create_user(*USER, role="user")


class WsClient:
    """Minimaler Test-Client: Anmeldung, Befehle, gesammelte Ereignisse und Rohnachrichten."""

    def __init__(self, url: str):
        self.url = url
        self.events: list[tuple[str, dict]] = []
        self.raw: list[str] = []
        self._pending: dict[int, asyncio.Future] = {}
        self._next = 1
        self.snapshot: dict | None = None
        self.auth_ok: dict | None = None

    async def open(self, **auth) -> "WsClient":
        self.session = aiohttp.ClientSession()
        self.ws = await self.session.ws_connect(self.url + "/api/ws")
        await self.ws.send_json(auth)
        first = await self.ws.receive_json(timeout=10)
        self.raw.append(json.dumps(first))
        if first.get("type") != "auth_ok":
            await self.close()
            raise PermissionError(first)
        self.auth_ok = first
        snap = await self.ws.receive_json(timeout=10)
        self.raw.append(json.dumps(snap))
        self.snapshot = snap["data"]
        self._reader = asyncio.create_task(self._read())
        return self

    @property
    def token(self) -> str | None:
        return (self.auth_ok or {}).get("token")

    async def _read(self) -> None:
        async for msg in self.ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            self.raw.append(msg.data)
            data = json.loads(msg.data)
            if data.get("type") == "response":
                fut = self._pending.pop(data.get("id"), None)
                if fut and not fut.done():
                    fut.set_result(data)
            elif data.get("type") == "event":
                self.events.append((data["event"], data["data"]))
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("geschlossen"))

    async def call(self, cmd: str, **args):
        rid = self._next
        self._next += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self.ws.send_json({"type": "request", "id": rid, "cmd": cmd, "args": args})
        resp = await asyncio.wait_for(fut, 10)
        if not resp["ok"]:
            raise CommandFailed(resp["error"]["code"], resp["error"]["message"])
        return resp["result"]

    async def wait_event(self, name: str, pred=lambda d: True, timeout: float = 5.0) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        seen = 0
        while asyncio.get_running_loop().time() < deadline:
            for ev, data in self.events[seen:]:
                if ev == name and pred(data):
                    return data
            seen = 0
            await asyncio.sleep(0.02)
        raise AssertionError(f"Ereignis {name} nicht empfangen; erhalten: {[e for e, _ in self.events]}")

    async def close(self) -> None:
        try:
            await self.ws.close()
        except Exception:
            pass
        await self.session.close()


class CommandFailed(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


async def login(h: Harness, who=ADMIN, name="pc") -> WsClient:
    return await WsClient(h.url).open(type="login", username=who[0], password=who[1], client_name=name)
