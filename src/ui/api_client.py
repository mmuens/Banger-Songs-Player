"""Verbindung der Desktop-App zum zentralen Server.

* WebSocket ``/api/ws``: Anmeldung, Snapshot, Befehle (Request/Response) und Echtzeit-Ereignisse.
* HTTP: Upload (gestreamt aus der Datei) und Download von Mediendateien, Vorschaubilder.
* Bricht die Verbindung ab, verbindet sich der Client automatisch neu und erhält einen frischen Snapshot.
Alles läuft über Qt-Ereignisse – die Oberfläche blockiert nie.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import urllib.parse
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QFile, QIODevice, QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QAbstractSocket, QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWebSockets import QWebSocket

log = logging.getLogger(__name__)
Callback = Callable[[bool, object], None]
DEFAULT_TIMEOUT_MS = 30_000
LONG_COMMANDS = {"connect": 70_000, "join": 50_000, "list_channels": 25_000, "import_url": 90_000}
RECONNECT_DELAYS = (1, 2, 4, 8, 15)


def ws_url(base: str) -> str:
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):] + "/api/ws"
    return "ws://" + base.split("://", 1)[-1] + "/api/ws"


class ApiClient(QObject):
    authenticated = Signal(dict)            # auth_ok-Nachricht (user, client_id, ggf. token)
    auth_failed = Signal(str, str, bool)    # code, Meldung, setup_required
    snapshot_received = Signal(dict)
    event_received = Signal(str, dict)
    connection_changed = Signal(str)        # connecting | connected | reconnecting | offline

    def __init__(self, parent=None):
        super().__init__(parent)
        self.base_url = ""
        self.token: str | None = None
        self.me: dict = {}
        self._auth_msg: dict | None = None
        self._ws = QWebSocket(parent=self)
        self._ws.connected.connect(self._on_connected)
        self._ws.disconnected.connect(self._on_disconnected)
        self._ws.textMessageReceived.connect(self._on_text)
        self._ws.errorOccurred.connect(self._on_error)
        self._nam = QNetworkAccessManager(self)
        self._pending: dict[int, tuple[Callback | None, QTimer]] = {}
        self._next_id = 1
        self._authed = False
        self._intentional_close = False
        self._reconnect_attempt = 0
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self._reconnect)
        self.state = "offline"

    # ================================================================ Verbindung
    @property
    def is_ready(self) -> bool:
        return self._authed and self._ws.state() == QAbstractSocket.SocketState.ConnectedState

    def client_name(self) -> str:
        return socket.gethostname()[:64]

    def connect_to(self, base_url: str, auth: dict) -> None:
        """auth: {"type": "auth", "token": …} | {"type": "login", …} | {"type": "setup", …}"""
        self._intentional_close = False
        self._reconnect_timer.stop()
        if self._ws.state() != QAbstractSocket.SocketState.UnconnectedState:
            self._intentional_close = True
            self._ws.abort()
            self._intentional_close = False
        self.base_url = base_url.rstrip("/")
        self._auth_msg = dict(auth, client_name=self.client_name())
        self._authed = False
        self._set_state("connecting")
        self._ws.open(QUrl(ws_url(self.base_url)))

    def close(self) -> None:
        self._intentional_close = True
        self._reconnect_timer.stop()
        self._authed = False
        self._ws.close()
        self._set_state("offline")

    def _set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.connection_changed.emit(state)

    def _on_connected(self) -> None:
        self._ws.sendTextMessage(json.dumps(self._auth_msg or {}))

    def _on_error(self, _err) -> None:
        log.info("Serververbindung: %s", self._ws.errorString())
        if not self._authed and self.state == "connecting" and self._auth_msg and self._auth_msg.get("type") != "auth":
            # Login-Versuch: Fehler direkt melden statt endlos neu zu versuchen
            self.auth_failed.emit("offline", f"Server nicht erreichbar ({self._ws.errorString()}).", False)
            self._set_state("offline")

    def _on_disconnected(self) -> None:
        was_authed = self._authed
        self._authed = False
        self._fail_pending("Verbindung zum Server getrennt.")
        code = self._ws.closeCode()
        code = getattr(code, "value", code)
        if self._intentional_close:
            return
        if code == 4001:  # vom Administrator abgemeldet
            reason = self._ws.closeReason() or "Vom Administrator getrennt"
            self.token = None
            self._set_state("offline")
            self.auth_failed.emit("kicked", reason, False)
            return
        if was_authed or (self._auth_msg or {}).get("type") == "auth":
            self._schedule_reconnect()
        else:
            self._set_state("offline")

    def _schedule_reconnect(self) -> None:
        delay = RECONNECT_DELAYS[min(self._reconnect_attempt, len(RECONNECT_DELAYS) - 1)]
        self._reconnect_attempt += 1
        self._set_state("reconnecting")
        self._reconnect_timer.start(delay * 1000)

    def _reconnect(self) -> None:
        if not self.token:
            self._set_state("offline")
            return
        self._auth_msg = {"type": "auth", "token": self.token, "client_name": self.client_name()}
        self._ws.open(QUrl(ws_url(self.base_url)))

    # ================================================================ Nachrichten
    def _on_text(self, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            return
        mtype = msg.get("type")
        if mtype == "auth_ok":
            self._authed = True
            self._reconnect_attempt = 0
            if msg.get("token"):
                self.token = msg["token"]
            elif (self._auth_msg or {}).get("type") == "auth":
                self.token = self._auth_msg.get("token")
            self.me = msg.get("user") or {}
            self._set_state("connected")
            self.authenticated.emit(msg)
        elif mtype == "auth_failed":
            self._intentional_close = True
            self._authed = False
            if (self._auth_msg or {}).get("type") == "auth":
                self.token = None
            self._set_state("offline")
            self.auth_failed.emit(msg.get("code", "auth_failed"), msg.get("message", "Anmeldung fehlgeschlagen"),
                                  bool(msg.get("setup_required")))
        elif mtype == "snapshot":
            self.snapshot_received.emit(msg.get("data") or {})
        elif mtype == "response":
            entry = self._pending.pop(msg.get("id"), None)
            if entry:
                cb, timer = entry
                timer.stop()
                timer.deleteLater()
                if cb:
                    cb(bool(msg.get("ok")), msg.get("result") if msg.get("ok") else (msg.get("error") or {}))
        elif mtype == "event":
            self.event_received.emit(msg.get("event", ""), msg.get("data") or {})

    def request(self, cmd: str, args: dict | None = None, callback: Callback | None = None,
                timeout_ms: int | None = None) -> None:
        if not self.is_ready:
            if callback:
                callback(False, {"code": "offline", "message": "Keine Verbindung zum Server."})
            return
        rid = self._next_id
        self._next_id += 1
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda r=rid: self._on_timeout(r))
        timer.start(timeout_ms or LONG_COMMANDS.get(cmd, DEFAULT_TIMEOUT_MS))
        self._pending[rid] = (callback, timer)
        self._ws.sendTextMessage(json.dumps({"type": "request", "id": rid, "cmd": cmd, "args": args or {}}))

    def _on_timeout(self, rid: int) -> None:
        entry = self._pending.pop(rid, None)
        if entry:
            cb, timer = entry
            timer.deleteLater()
            if cb:
                cb(False, {"code": "timeout", "message": "Der Server hat nicht rechtzeitig geantwortet."})

    def _fail_pending(self, message: str) -> None:
        pending, self._pending = self._pending, {}
        for cb, timer in pending.values():
            timer.stop()
            timer.deleteLater()
            if cb:
                cb(False, {"code": "offline", "message": message})

    # ================================================================ HTTP
    def _request(self, path: str) -> QNetworkRequest:
        req = QNetworkRequest(QUrl(self.base_url + path))
        if self.token:
            req.setRawHeader(b"Authorization", f"Bearer {self.token}".encode())
        return req

    @staticmethod
    def _status(reply: QNetworkReply) -> int:
        code = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        try:
            return int(code)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _error_message(reply: QNetworkReply, body: bytes) -> str:
        try:
            return json.loads(body.decode("utf-8")).get("error", {}).get("message") or reply.errorString()
        except (ValueError, AttributeError):
            return reply.errorString() or "Unbekannter Fehler"

    def health(self, base_url: str, callback: Callable[[bool, dict], None]) -> None:
        req = QNetworkRequest(QUrl(base_url.rstrip("/") + "/api/health"))
        req.setTransferTimeout(4000)
        reply = self._nam.get(req)

        def done():
            body = bytes(reply.readAll())
            ok = reply.error() == QNetworkReply.NetworkError.NoError and self._status(reply) == 200
            try:
                data = json.loads(body.decode("utf-8")) if ok else {}
            except ValueError:
                ok, data = False, {}
            reply.deleteLater()
            callback(ok, data if ok else {"message": reply.errorString()})
        reply.finished.connect(done)

    def upload(self, path: str, playlist_id: int | None, on_progress: Callable[[int, int], None],
               on_done: Callable[[bool, dict], None]) -> QNetworkReply | None:
        f = QFile(path)
        if not f.open(QIODevice.OpenModeFlag.ReadOnly):
            on_done(False, {"message": f"Datei kann nicht gelesen werden: {path}"})
            return None
        query = f"?playlist_id={int(playlist_id)}" if playlist_id is not None else ""
        req = self._request("/api/songs/upload" + query)
        req.setRawHeader(b"X-Filename", urllib.parse.quote(Path(path).name).encode("ascii"))
        req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/octet-stream")
        reply = self._nam.post(req, f)
        f.setParent(reply)
        reply.uploadProgress.connect(lambda sent, total: on_progress(int(sent), int(total)))

        def done():
            body = bytes(reply.readAll())
            status = self._status(reply)
            if reply.error() == QNetworkReply.NetworkError.NoError and status == 200:
                try:
                    on_done(True, json.loads(body.decode("utf-8")).get("result") or {})
                except ValueError:
                    on_done(False, {"message": "Ungültige Serverantwort"})
            else:
                on_done(False, {"message": self._error_message(reply, body), "status": status})
            reply.deleteLater()
        reply.finished.connect(done)
        return reply

    def download(self, song_id: str, target: str, on_progress: Callable[[int, int], None],
                 on_done: Callable[[bool, str], None]) -> None:
        part = target + ".part"
        try:
            out = open(part, "wb")
        except OSError as exc:
            on_done(False, f"Datei kann nicht angelegt werden: {exc}")
            return
        reply = self._nam.get(self._request(f"/api/songs/{urllib.parse.quote(song_id)}/file"))
        reply.readyRead.connect(lambda: out.write(bytes(reply.readAll())) if self._status(reply) == 200 else None)
        reply.downloadProgress.connect(lambda got, total: on_progress(int(got), int(total)))

        def done():
            body = bytes(reply.readAll())
            status = self._status(reply)
            ok = reply.error() == QNetworkReply.NetworkError.NoError and status == 200
            if ok:
                out.write(body)
            out.close()
            if ok:
                try:
                    os.replace(part, target)
                    on_done(True, target)
                except OSError as exc:
                    on_done(False, str(exc))
            else:
                try:
                    os.remove(part)
                except OSError:
                    pass
                on_done(False, self._error_message(reply, body))
            reply.deleteLater()
        reply.finished.connect(done)

    def fetch_thumbnail(self, song_id: str, callback: Callable[[bytes | None], None]) -> None:
        reply = self._nam.get(self._request(f"/api/songs/{urllib.parse.quote(song_id)}/thumbnail"))

        def done():
            body = bytes(reply.readAll())
            ok = reply.error() == QNetworkReply.NetworkError.NoError and self._status(reply) == 200
            reply.deleteLater()
            callback(body if ok else None)
        reply.finished.connect(done)

    def logout(self) -> None:
        if self.is_ready:
            req = self._request("/api/logout")
            reply = self._nam.post(req, b"")
            reply.finished.connect(reply.deleteLater)
        self.token = None
