"""Hintergrundaufgaben, damit Netzwerk- und Dateiprüfungen die Oberfläche nie blockieren."""
from __future__ import annotations

import logging
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

from ..library.database import DatabaseError
from ..sources.base import SourceError

log = logging.getLogger(__name__)
_active: set = set()


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(object)


class _Task(QRunnable):
    def __init__(self, fn: Callable[[], object]):
        super().__init__()
        self.fn = fn
        self.signals = _Signals()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            result = self.fn()
        except SourceError as exc:
            self.signals.failed.emit(exc.to_dict())
        except DatabaseError as exc:
            self.signals.failed.emit({"code": "database", "message": str(exc), "offer_local_import": False})
        except Exception as exc:  # nie die Oberfläche abstürzen lassen
            log.exception("Hintergrundaufgabe fehlgeschlagen")
            self.signals.failed.emit({"code": "internal", "message": f"Unerwarteter Fehler: {exc}",
                                      "offer_local_import": False})
        else:
            self.signals.done.emit(result)


class _Relay(QObject):
    """Lebt im Hauptthread; Signale aus dem Worker werden dadurch sicher in den GUI-Thread übergeben."""

    def __init__(self, task: "_Task", on_done, on_failed):
        super().__init__()
        self._task, self._on_done, self._on_failed = task, on_done, on_failed

    @Slot(object)
    def done(self, result) -> None:
        _active.discard(self)
        self._on_done(result)

    @Slot(object)
    def failed(self, err) -> None:
        _active.discard(self)
        self._on_failed(err)


def run_in_background(fn: Callable[[], object], on_done: Callable[[object], None],
                      on_failed: Callable[[dict], None]) -> None:
    """Muss aus dem GUI-Thread aufgerufen werden."""
    task = _Task(fn)
    relay = _Relay(task, on_done, on_failed)
    _active.add(relay)
    task.signals.done.connect(relay.done)
    task.signals.failed.connect(relay.failed)
    QThreadPool.globalInstance().start(task)
