"""Lokales Steuerprotokoll zwischen Desktop-Oberfläche und Audio-Engine.

Transport: TCP ausschließlich auf ``127.0.0.1``, ein JSON-Objekt pro Zeile (UTF-8).
Die Engine wählt beim Start einen freien Port und meldet ihn über stdout an den
startenden Prozess. Jeder Client muss sich zuerst mit dem Sitzungsgeheimnis
authentifizieren, das nur die Oberfläche kennt (per Umgebungsvariable an die
Engine übergeben). Damit können andere lokale Programme die Engine nicht steuern.

Nachrichten
-----------
Client → Engine::

    {"type": "hello", "secret": "...", "client": "ui"}
    {"type": "request", "id": 7, "cmd": "play", "args": {"index": 2}}

Engine → Client::

    {"type": "hello_ok", "version": 1}
    {"type": "response", "id": 7, "ok": true, "result": {...}}
    {"type": "response", "id": 7, "ok": false, "error": {"code": "...", "message": "..."}}
    {"type": "event", "event": "status", "data": {...}}
    {"type": "event", "event": "error", "data": {"code": "...", "message": "..."}}
"""
from __future__ import annotations

import json

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 4 * 1024 * 1024
READY_PREFIX = "BSP_ENGINE_READY"
ENV_SECRET = "BSP_IPC_SECRET"

COMMANDS = {
    "ping", "get_status", "connect", "disconnect", "list_guilds", "list_channels", "join", "leave",
    "set_queue", "play", "pause", "resume", "toggle_pause", "stop", "next", "previous", "seek",
    "set_volume", "set_shuffle", "set_repeat", "shutdown",
}


class ProtocolError(Exception):
    pass


def encode(message: dict) -> bytes:
    return (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def decode(line: bytes | str) -> dict:
    if isinstance(line, bytes):
        if len(line) > MAX_LINE_BYTES:
            raise ProtocolError("Nachricht zu groß")
        line = line.decode("utf-8")
    try:
        msg = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"Ungültiges JSON: {exc}") from exc
    if not isinstance(msg, dict) or "type" not in msg:
        raise ProtocolError("Nachricht ohne Typ")
    return msg


def request(req_id: int, cmd: str, args: dict | None = None) -> dict:
    return {"type": "request", "id": req_id, "cmd": cmd, "args": args or {}}


def ok(req_id, result=None) -> dict:
    return {"type": "response", "id": req_id, "ok": True, "result": result}


def fail(req_id, code: str, message: str, **extra) -> dict:
    err = {"code": code, "message": message}
    err.update(extra)
    return {"type": "response", "id": req_id, "ok": False, "error": err}


def event(name: str, data: dict) -> dict:
    return {"type": "event", "event": name, "data": data}
