"""Startet auf dem Server-PC den zentralen Server, falls er noch nicht läuft.

Der Server wird als eigenständiger Hintergrundprozess gestartet (nicht als Kind der Oberfläche) und läuft
deshalb weiter, wenn die Desktop-App geschlossen wird. Ein zweiter Start ist harmlos: Der Server
verweigert ihn über seine Instanz-Sperre, es entsteht nie eine zweite Discord-Verbindung.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QProcess, QTimer

from ..config.settings import PROJECT_ROOT

log = logging.getLogger(__name__)


def _pythonw() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        windowless = exe.with_name("pythonw.exe")
        if windowless.is_file():
            return str(windowless)
    return str(exe)


class LocalServerLauncher(QObject):
    def __init__(self, api, parent=None):
        super().__init__(parent)
        self.api = api
        self._tries = 0
        self._callback: Callable[[bool, str, dict], None] | None = None
        self._url = ""

    def ensure(self, base_url: str, callback: Callable[[bool, str, dict], None]) -> None:
        """callback(ok, meldung, health)"""
        self._callback = callback
        self._url = base_url
        self._tries = 0
        self.api.health(base_url, self._first_check)

    def _first_check(self, ok: bool, data: dict) -> None:
        if ok:
            self._callback(True, "", data)
            return
        log.info("Lokaler Server läuft nicht – wird gestartet")
        started, _pid = QProcess.startDetached(_pythonw(), ["-m", "src.server"], str(PROJECT_ROOT))
        if not started:
            self._callback(False, "Der Server konnte nicht gestartet werden (Python nicht gefunden?).", {})
            return
        QTimer.singleShot(800, self._poll)

    def _poll(self) -> None:
        self._tries += 1
        self.api.health(self._url, self._poll_result)

    def _poll_result(self, ok: bool, data: dict) -> None:
        if ok:
            self._callback(True, "", data)
        elif self._tries >= 40:
            self._callback(False, "Der Server startet nicht. Details stehen in logs\\server.log.", {})
        else:
            QTimer.singleShot(500, self._poll)
