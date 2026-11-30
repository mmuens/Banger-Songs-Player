"""Startet die Audio-Engine als eigenen Prozess und spricht über das lokale Protokoll mit ihr.

Alles läuft über Qt-Ereignisse (QProcess, QTcpSocket) – die Oberfläche blockiert nie.
"""
from __future__ import annotations

import logging
import secrets as pysecrets
import sys
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal
from PySide6.QtNetwork import QAbstractSocket, QTcpSocket

from ..application import protocol
from ..config import secrets
from ..config.settings import PROJECT_ROOT

log = logging.getLogger(__name__)

Callback = Callable[[bool, object], None]
DEFAULT_TIMEOUT_MS = 30_000
LONG_COMMANDS = {"connect": 60_000, "join": 45_000, "list_channels": 20_000}


def _python_executable() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        console = exe.with_name("python.exe")
        if console.is_file():
            return str(console)
    return str(exe)


class EngineClient(QObject):
    connected = Signal()
    disconnected = Signal()
    status_changed = Signal(dict)
    error_event = Signal(dict)
    event_received = Signal(str, dict)
    engine_failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._secret = pysecrets.token_urlsafe(32)
        self._proc: QProcess | None = None
        self._sock = QTcpSocket(self)
        self._sock.connected.connect(self._on_socket_connected)
        self._sock.readyRead.connect(self._on_ready_read)
        self._sock.disconnected.connect(self._on_socket_disconnected)
        self._sock.errorOccurred.connect(self._on_socket_error)
        self._buffer = b""
        self._stdout_buffer = b""
        self._authed = False
        self._next_id = 1
        self._pending: dict[int, tuple[Callback | None, QTimer]] = {}
        self._port: int | None = None
        self._shutting_down = False
        self._stderr_tail: list[str] = []

    # =============================================================== Prozess
    @property
    def is_ready(self) -> bool:
        return self._authed and self._sock.state() == QAbstractSocket.SocketState.ConnectedState

    def start(self) -> None:
        if self._proc and self._proc.state() != QProcess.ProcessState.NotRunning:
            return
        self._shutting_down = False
        self._authed = False
        self._stdout_buffer = b""
        self._stderr_tail = []
        proc = QProcess(self)
        env = QProcessEnvironment.systemEnvironment()
        env.insert(protocol.ENV_SECRET, self._secret)
        env.insert("PYTHONIOENCODING", "utf-8")
        env.insert("PYTHONUNBUFFERED", "1")
        token = secrets.get_token()
        if token:
            env.insert(secrets.ENV_KEY, token)  # nur Prozessumgebung, nie Kommandozeile oder Datei
        proc.setProcessEnvironment(env)
        proc.setWorkingDirectory(str(PROJECT_ROOT))
        proc.readyReadStandardOutput.connect(self._on_stdout)
        proc.readyReadStandardError.connect(self._on_stderr)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_proc_error)
        self._proc = proc
        log.info("Starte Audio-Engine …")
        proc.start(_python_executable(), ["-u", "-m", "src.engine"])

    def _on_stdout(self) -> None:
        self._stdout_buffer += bytes(self._proc.readAllStandardOutput())
        while b"\n" in self._stdout_buffer:
            raw, self._stdout_buffer = self._stdout_buffer.split(b"\n", 1)
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith(protocol.READY_PREFIX):
                try:
                    self._port = int(line.split()[1])
                except (IndexError, ValueError):
                    self.engine_failed.emit("Engine meldete einen ungültigen Port.")
                    continue
                self._sock.connectToHost("127.0.0.1", self._port)
            elif line.startswith("BSP_ENGINE_ERROR"):
                self.engine_failed.emit(line.split(" ", 1)[-1])

    def _on_stderr(self) -> None:
        text = bytes(self._proc.readAllStandardError()).decode("utf-8", "replace")
        for line in text.splitlines():
            if line.strip():
                clean = secrets.redact(line)
                self._stderr_tail = (self._stderr_tail + [clean])[-15:]
                if not clean[:4].isdigit():  # eigene Logzeilen stehen schon in engine.log; FFmpeg-Ausgaben nicht
                    log.warning("Engine/FFmpeg: %s", clean)

    def _on_finished(self, code: int, _status) -> None:
        self._authed = False
        self._fail_pending("Die Audio-Engine wurde beendet.")
        if not self._shutting_down:
            detail = "\n".join(self._stderr_tail[-5:])
            self.engine_failed.emit(f"Die Audio-Engine wurde unerwartet beendet (Code {code}).\n{detail}".strip())

    def _on_proc_error(self, err) -> None:
        if err == QProcess.ProcessError.FailedToStart:
            self.engine_failed.emit("Die Audio-Engine konnte nicht gestartet werden (Python nicht gefunden?).")

    def shutdown(self, wait_ms: int = 3000) -> None:
        self._shutting_down = True
        if self.is_ready:
            self.request("shutdown")
            self._sock.flush()
            self._sock.waitForBytesWritten(500)
        if self._proc and self._proc.state() != QProcess.ProcessState.NotRunning:
            self._proc.closeWriteChannel()  # EOF auf stdin -> Engine beendet sich
            if not self._proc.waitForFinished(wait_ms):
                log.warning("Engine reagiert nicht – Prozess wird beendet")
                self._proc.kill()
                self._proc.waitForFinished(1000)
        self._sock.abort()

    def restart(self) -> None:
        self.shutdown(1500)
        self._shutting_down = False
        self.start()

    # =============================================================== Socket
    def _on_socket_connected(self) -> None:
        self._buffer = b""
        self._sock.write(protocol.encode({"type": "hello", "secret": self._secret, "client": "ui"}))

    def _on_socket_error(self, _err) -> None:
        if not self._authed and not self._shutting_down and self._port:
            # Engine evtl. noch nicht bereit – kurz warten und erneut versuchen
            QTimer.singleShot(300, lambda: self._sock.connectToHost("127.0.0.1", self._port))

    def _on_socket_disconnected(self) -> None:
        was = self._authed
        self._authed = False
        self._fail_pending("Verbindung zur Audio-Engine getrennt.")
        if was:
            self.disconnected.emit()

    def _on_ready_read(self) -> None:
        self._buffer += bytes(self._sock.readAll())
        if len(self._buffer) > protocol.MAX_LINE_BYTES:
            log.error("Übergroße Nachricht der Engine verworfen")
            self._buffer = b""
            return
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                msg = protocol.decode(line)
            except protocol.ProtocolError as exc:
                log.warning("Ungültige Nachricht der Engine: %s", exc)
                continue
            self._dispatch(msg)

    def _dispatch(self, msg: dict) -> None:
        mtype = msg.get("type")
        if mtype == "hello_ok":
            self._authed = True
            log.info("Mit Audio-Engine verbunden (Port %s)", self._port)
            self.connected.emit()
        elif mtype == "response":
            entry = self._pending.pop(msg.get("id"), None)
            if entry:
                cb, timer = entry
                timer.stop()
                timer.deleteLater()
                if cb:
                    if msg.get("ok"):
                        cb(True, msg.get("result"))
                    else:
                        cb(False, msg.get("error") or {"code": "unknown", "message": "Unbekannter Fehler"})
        elif mtype == "event":
            name, data = msg.get("event"), msg.get("data") or {}
            if name == "status":
                self.status_changed.emit(data)
            elif name == "error":
                self.error_event.emit(data)
            else:
                self.event_received.emit(name, data)

    # ============================================================ Anfragen
    def request(self, cmd: str, args: dict | None = None, callback: Callback | None = None,
                timeout_ms: int | None = None) -> None:
        if not self.is_ready:
            if callback:
                callback(False, {"code": "engine_offline", "message": "Die Audio-Engine ist nicht bereit."})
            return
        req_id = self._next_id
        self._next_id += 1
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda rid=req_id: self._on_timeout(rid))
        timer.start(timeout_ms or LONG_COMMANDS.get(cmd, DEFAULT_TIMEOUT_MS))
        self._pending[req_id] = (callback, timer)
        self._sock.write(protocol.encode(protocol.request(req_id, cmd, args)))

    def _on_timeout(self, req_id: int) -> None:
        entry = self._pending.pop(req_id, None)
        if entry:
            cb, timer = entry
            timer.deleteLater()
            if cb:
                cb(False, {"code": "timeout", "message": "Die Audio-Engine hat nicht rechtzeitig geantwortet."})

    def _fail_pending(self, message: str) -> None:
        pending, self._pending = self._pending, {}
        for cb, timer in pending.values():
            timer.stop()
            timer.deleteLater()
            if cb:
                cb(False, {"code": "engine_offline", "message": message})

