"""Start der Desktop-Anwendung."""
from __future__ import annotations

import logging
import sys
import traceback

from PySide6.QtCore import QLockFile, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from ..application.library_service import LibraryService
from ..config.logging_setup import setup_logging
from ..config.secrets import redact
from ..config.settings import APP_ID, APP_NAME, APP_VERSION, get_paths, get_runtime_config, load_dotenv
from ..library.database import DatabaseError, LibraryDatabase
from ..sources.registry import SourceRegistry
from . import theme
from .main_window import MainWindow

log = logging.getLogger("app")


def _install_excepthook() -> None:
    def hook(exc_type, exc, tb):
        text = redact("".join(traceback.format_exception(exc_type, exc, tb)))
        log.error("Unbehandelter Fehler:\n%s", text)
        app = QApplication.instance()
        if app is not None:
            QMessageBox.critical(None, APP_NAME, f"Ein unerwarteter Fehler ist aufgetreten:\n\n{exc}\n\n"
                                                 "Details stehen in logs\\app.log. Die Anwendung läuft weiter.")
    sys.excepthook = hook


def run() -> int:
    load_dotenv()
    paths = get_paths().ensure()
    setup_logging(paths.logs, "app")
    log.info("%s %s startet", APP_NAME, APP_VERSION)
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setStyle("Fusion")
    app.setStyleSheet(theme.STYLESHEET)
    icon_path = paths.root / "assets" / "icon.svg"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    _install_excepthook()

    lock = QLockFile(str(paths.data / "app.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        QMessageBox.information(None, APP_NAME, "Banger Songs Player läuft bereits.")
        return 0

    config = get_runtime_config()
    try:
        db = LibraryDatabase(paths.database)
    except DatabaseError as exc:
        QMessageBox.critical(None, APP_NAME, f"Die Musikbibliothek konnte nicht geöffnet werden:\n{exc}")
        return 1
    registry = SourceRegistry(config)
    service = LibraryService(db, registry, paths)
    window = MainWindow(db, service, config, paths)
    window.show()
    code = app.exec()
    db.close()
    lock.unlock()
    log.info("Beendet")
    return code
