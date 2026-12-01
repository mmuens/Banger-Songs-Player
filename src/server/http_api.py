"""HTTP-/WebSocket-Schnittstelle des zentralen Servers (aiohttp, bereits über discord.py installiert).

* ``GET  /api/ws``     – WebSocket: Anmeldung, Snapshot, Befehle (Request/Response), Echtzeit-Ereignisse.
* REST-Endpunkte unter ``/api/...`` für dieselben Funktionen (z. B. für Skripte), alle mit Bearer-Token.
* ``POST /api/songs/upload`` und ``GET /api/songs/{id}/file`` für Mediendateien (gestreamt).

Schutz: Anfragen werden nur aus Loopback, privaten Netzen und dem Tailscale-Bereich (100.64.0.0/10)
angenommen (abschaltbar nur ausdrücklich per ``BSP_SERVER_ALLOW_PUBLIC=1``). Jede Anfrage außer
``/api/health`` verlangt eine gültige Anmeldung; Admin-Aktionen werden serverseitig geprüft.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import urllib.parse

from aiohttp import WSMsgType, web

from ..config.settings import APP_NAME, APP_VERSION
from ..engine.service import CommandError
from ..library.models import User
from .auth import UPLOAD, AuthError, allowed, token_hash
from .core import ClientConnection, ServerCore
from .library import LibraryError

log = logging.getLogger(__name__)
CORE_KEY = web.AppKey("core", ServerCore)
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
AUTH_TIMEOUT = 15
WS_MAX_MESSAGE = 4 * 1024 * 1024


def is_allowed_network(ip: str | None) -> bool:
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_loopback or addr.is_private or addr.is_link_local or \
        (isinstance(addr, ipaddress.IPv4Address) and addr in TAILSCALE_NET)


def is_loopback(ip: str | None) -> bool:
    try:
        addr = ipaddress.ip_address((ip or "").split("%")[0])
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return addr.is_loopback
    except ValueError:
        return False


def _json_error(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": {"code": code, "message": message}}, status=status)


STATUS_FOR_CODE = {"unauthorized": 401, "auth_failed": 401, "forbidden": 403, "not_found": 404, "conflict": 409,
                   "too_large": 413, "unsupported": 415, "throttled": 429, "bad_args": 400, "unknown_command": 404}


@web.middleware
async def network_guard(request: web.Request, handler):
    core: ServerCore = request.app[CORE_KEY]
    if not core.config.allow_public and not is_allowed_network(request.remote):
        log.warning("Zugriff aus nicht freigegebenem Netz abgelehnt: %s", request.remote)
        return _json_error(403, "forbidden_network", "Zugriff nur aus dem Heimnetz oder über Tailscale erlaubt.")
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except CommandError as exc:
        return _json_error(STATUS_FOR_CODE.get(exc.code, 400), exc.code, exc.message)
    except AuthError as exc:
        return _json_error(STATUS_FOR_CODE.get(exc.code, 401), exc.code, exc.message)
    except LibraryError as exc:
        return _json_error(STATUS_FOR_CODE.get(exc.code, 400), exc.code, exc.message)
    except Exception:
        log.exception("Fehler bei %s %s", request.method, request.path)
        return _json_error(500, "internal", "Interner Serverfehler.")


def _bearer(request: web.Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return None


def _user(request: web.Request) -> User:
    return request.app[CORE_KEY].auth.authenticate(_bearer(request))


async def _body(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise CommandError("bad_args", "Ungültiges JSON")
    if not isinstance(data, dict):
        raise CommandError("bad_args", "JSON-Objekt erwartet")
    return data


def _ok(result) -> web.Response:
    return web.json_response({"ok": True, "result": result})


# ====================================================================== Basis
async def health(request: web.Request) -> web.Response:
    core = request.app[CORE_KEY]
    return web.json_response({"ok": True, "app": APP_NAME, "version": APP_VERSION, "name": core.config.server_name,
                              "setup_required": core.auth.setup_required})


async def setup(request: web.Request) -> web.Response:
    core = request.app[CORE_KEY]
    if not is_loopback(request.remote):
        raise CommandError("forbidden", "Das erste Admin-Konto kann nur direkt am Server angelegt werden.")
    data = await _body(request)
    user = core.auth.setup_admin(data.get("username", ""), data.get("password", ""))
    token = core.auth.issue_session(user, data.get("client_name"))
    return _ok({"token": token, "user": user.to_public()})


async def login(request: web.Request) -> web.Response:
    core = request.app[CORE_KEY]
    data = await _body(request)
    token, user = core.auth.login(data.get("username", ""), data.get("password", ""), request.remote or "?",
                                  data.get("client_name"))
    return _ok({"token": token, "user": user.to_public()})


async def logout(request: web.Request) -> web.Response:
    token = _bearer(request)
    request.app[CORE_KEY].auth.authenticate(token)
    request.app[CORE_KEY].auth.logout(token)
    return _ok({"logged_out": True})


def rest(cmd: str, args_from=None):
    """Erzeugt einen REST-Handler, der denselben Befehl wie der WebSocket ausführt."""
    async def handler(request: web.Request) -> web.Response:
        user = _user(request)
        args = dict(await _body(request)) if request.method in ("POST", "PUT", "PATCH", "DELETE") else {}
        if args_from:
            args.update(args_from(request))
        return _ok(await request.app[CORE_KEY].execute(user, cmd, args))
    return handler


def _int(request: web.Request, key: str) -> int:
    try:
        return int(request.match_info[key])
    except ValueError:
        raise CommandError("bad_args", f"Ungültige {key}")


# ====================================================================== Dateien
async def upload(request: web.Request) -> web.Response:
    core = request.app[CORE_KEY]
    user = _user(request)
    if not allowed(user, UPLOAD, core.perms):
        raise CommandError("forbidden", "Dafür fehlen dir die Berechtigungen.")
    raw_name = request.headers.get("X-Filename") or request.query.get("filename") or ""
    filename = urllib.parse.unquote(raw_name).replace("\\", "/").split("/")[-1].strip()
    if not filename:
        raise CommandError("bad_args", "Dateiname fehlt (Header X-Filename).")
    if request.content_length and request.content_length > core.config.max_upload_bytes:
        raise LibraryError("too_large", f"Die Datei ist größer als das Upload-Limit "
                                        f"({core.config.max_upload_bytes // (1024 * 1024)} MB).")
    playlist_id = request.query.get("playlist_id")

    async def chunks():
        async for chunk in request.content.iter_chunked(256 * 1024):
            yield chunk

    song, created = await core.library.ingest_upload(chunks(), filename, user.username)
    if created:
        await core.song_created(song, user, int(playlist_id) if playlist_id and playlist_id.isdigit() else None)
    elif playlist_id and playlist_id.isdigit():
        await core.execute(user, "add_to_playlist", {"playlist_id": int(playlist_id), "song_ids": [song.id]})
    return _ok({"song": song.to_public(), "created": created, "duplicate": not created})


async def download(request: web.Request) -> web.StreamResponse:
    core = request.app[CORE_KEY]
    _user(request)
    song = core.db.get_song(request.match_info["song_id"])
    if not song:
        raise CommandError("not_found", "Der Song existiert nicht (mehr).")
    path = core.library.media_path(song)
    name = song.original_filename or path.name
    quoted = urllib.parse.quote(name)
    return web.FileResponse(path, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quoted}"})


async def thumbnail(request: web.Request) -> web.StreamResponse:
    core = request.app[CORE_KEY]
    _user(request)
    song = core.db.get_song(request.match_info["song_id"])
    if not song or not song.thumbnail_path:
        raise CommandError("not_found", "Kein Vorschaubild vorhanden.")
    from pathlib import Path
    p = Path(song.thumbnail_path)
    if not p.is_file() or p.resolve().parent != core.library.paths.thumbnails.resolve():
        raise CommandError("not_found", "Kein Vorschaubild vorhanden.")
    return web.FileResponse(p)


# ====================================================================== WebSocket
async def websocket(request: web.Request) -> web.WebSocketResponse:
    core: ServerCore = request.app[CORE_KEY]
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=WS_MAX_MESSAGE)
    await ws.prepare(request)
    ip = request.remote or "?"
    conn: ClientConnection | None = None
    try:
        try:
            first = await ws.receive(timeout=AUTH_TIMEOUT)
            if first.type != WSMsgType.TEXT:
                raise AuthError("Anmeldung erwartet.")
            msg = json.loads(first.data)
            if not isinstance(msg, dict):
                raise AuthError("Anmeldung erwartet.")
            mtype, client_name = msg.get("type"), str(msg.get("client_name") or "")[:64] or ip
            new_token = None
            if mtype == "auth":
                token = str(msg.get("token") or "")
                user = core.auth.authenticate(token)
            elif mtype == "login":
                token, user = core.auth.login(str(msg.get("username") or ""), str(msg.get("password") or ""), ip,
                                              client_name)
                new_token = token
            elif mtype == "setup":
                if not is_loopback(ip):
                    raise AuthError("Das erste Admin-Konto kann nur direkt am Server angelegt werden.", "forbidden")
                user = core.auth.setup_admin(str(msg.get("username") or ""), str(msg.get("password") or ""))
                token = new_token = core.auth.issue_session(user, client_name)
            else:
                raise AuthError("Anmeldung erwartet.")
        except (asyncio.TimeoutError, json.JSONDecodeError, TypeError):
            await ws.send_json({"type": "auth_failed", "code": "unauthorized", "message": "Anmeldung erwartet."})
            await ws.close(code=4401, message=b"auth")
            return ws
        except AuthError as exc:
            await ws.send_json({"type": "auth_failed", "code": exc.code, "message": exc.message,
                                "setup_required": core.auth.setup_required})
            await ws.close(code=4401, message=b"auth")
            return ws

        async def send_raw(text: str) -> None:
            if not ws.closed:
                await ws.send_str(text)

        async def close(code: int, reason: str) -> None:
            if not ws.closed:
                await ws.close(code=code, message=reason.encode("utf-8")[:120])

        conn = ClientConnection(user=user, ip=ip, name=client_name, token_hash=token_hash(token), send_raw=send_raw,
                                close=close)
        ok_msg = {"type": "auth_ok", "user": user.to_public(), "client_id": conn.id}
        if new_token:
            ok_msg["token"] = new_token
        await ws.send_json(ok_msg)
        await ws.send_json({"type": "snapshot", "data": core.snapshot(user)})
        core.register(conn)

        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                req = json.loads(message.data)
            except json.JSONDecodeError:
                conn.send({"type": "response", "id": None, "ok": False,
                           "error": {"code": "protocol", "message": "Ungültiges JSON"}})
                continue
            if not isinstance(req, dict) or req.get("type") != "request":
                continue
            asyncio.create_task(_dispatch(core, conn, req))
    finally:
        if conn is not None:
            core.unregister(conn)
    return ws


async def _dispatch(core: ServerCore, conn: ClientConnection, req: dict) -> None:
    req_id = req.get("id")
    cmd = str(req.get("cmd") or "")
    try:
        # Benutzer bei jedem Befehl neu prüfen (gesperrt/gelöscht/abgemeldet?)
        user = core.db.get_user(conn.user.id)
        if user is None or user.disabled:
            raise CommandError("unauthorized", "Benutzerkonto nicht mehr gültig.")
        conn.user = user
        if cmd not in ("get_status", "ping", "snapshot", "list_songs", "list_playlists"):
            log.info("Befehl %s von %s (#%d)", cmd, user.username, conn.id)   # Argumente bewusst nicht loggen
        result = await core.execute(user, cmd, req.get("args") or {}, conn)
        conn.send({"type": "response", "id": req_id, "ok": True, "result": result})
    except CommandError as exc:
        conn.send({"type": "response", "id": req_id, "ok": False, "error": {"code": exc.code, "message": exc.message}})
    except Exception as exc:
        log.exception("Befehl %s fehlgeschlagen", cmd)
        conn.send({"type": "response", "id": req_id, "ok": False,
                   "error": {"code": "internal", "message": f"Interner Fehler: {exc}"}})


# ====================================================================== App
def build_app(core: ServerCore) -> web.Application:
    app = web.Application(middlewares=[network_guard], client_max_size=core.config.max_upload_bytes + 1024 * 1024)
    app[CORE_KEY] = core
    r = app.router
    r.add_get("/api/health", health)
    r.add_post("/api/setup", setup)
    r.add_post("/api/login", login)
    r.add_post("/api/logout", logout)
    r.add_get("/api/ws", websocket)
    # Status & Wiedergabe
    r.add_get("/api/status", rest("get_status"))
    for action in ("play", "pause", "resume", "stop", "next", "previous", "seek", "set_volume", "set_shuffle",
                   "set_repeat", "toggle_pause", "play_playlist", "join", "leave"):
        r.add_post(f"/api/playback/{action}", rest(action))
    # Songs
    r.add_get("/api/songs", rest("list_songs", lambda q: {"search": q.query.get("search")}))
    r.add_post("/api/songs/upload", upload)
    r.add_post("/api/songs/import-url", rest("import_url"))
    r.add_get("/api/songs/{song_id}", rest("get_song", lambda q: {"song_id": q.match_info["song_id"]}))
    r.add_patch("/api/songs/{song_id}", rest("update_song", lambda q: {"song_id": q.match_info["song_id"]}))
    r.add_delete("/api/songs/{song_id}", rest("delete_song", lambda q: {"song_id": q.match_info["song_id"]}))
    r.add_get("/api/songs/{song_id}/file", download)
    r.add_get("/api/songs/{song_id}/thumbnail", thumbnail)
    # Wiedergabelisten
    r.add_get("/api/playlists", rest("list_playlists"))
    r.add_post("/api/playlists", rest("create_playlist"))
    pid = lambda q: {"playlist_id": _int(q, "playlist_id")}  # noqa: E731
    r.add_get("/api/playlists/{playlist_id}", rest("get_playlist", pid))
    r.add_patch("/api/playlists/{playlist_id}", rest("rename_playlist", pid))
    r.add_delete("/api/playlists/{playlist_id}", rest("delete_playlist", pid))
    r.add_post("/api/playlists/{playlist_id}/songs", rest("add_to_playlist", pid))
    r.add_delete("/api/playlists/{playlist_id}/entries/{entry_id}",
                 rest("remove_entries", lambda q: {"playlist_id": _int(q, "playlist_id"),
                                                   "entry_ids": [_int(q, "entry_id")]}))
    r.add_put("/api/playlists/{playlist_id}/order", rest("reorder_playlist", pid))
    # Clients & Benutzer
    r.add_get("/api/clients", rest("list_clients"))
    r.add_delete("/api/clients/{client_id}",
                 rest("kick_client", lambda q: {"client_id": _int(q, "client_id")}))
    r.add_get("/api/users", rest("list_users"))
    r.add_post("/api/users", rest("create_user"))
    r.add_patch("/api/users/{user_id}", rest("update_user", lambda q: {"user_id": _int(q, "user_id")}))
    r.add_delete("/api/users/{user_id}", rest("delete_user", lambda q: {"user_id": _int(q, "user_id")}))
    r.add_get("/api/server", rest("server_info"))
    return app
