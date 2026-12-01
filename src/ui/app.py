"""Start der Desktop-App (Client des zentralen Servers)."""
from __future__ import annotations

import logging
import sys
import traceback

from PySide6.QtCore import QLockFile, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from ..config.logging_setup import setup_logging
from ..config.secrets import redact
from ..config.settings import APP_ID, APP_NAME, APP_VERSION, get_paths, load_dotenv
from . import theme
from .api_client import ApiClient
from .client_config import load_settings
from .connect_dialog import ConnectDialog
from .main_window import MainWindow

log = logging.getLogger("app")


def _install_excepthook() -> None:
    def hook(exc_type, exc, tb):
        text = redact("".join(traceback.format_exception(exc_type, exc, tb)))
        log.error("Unbehandelter Fehler:\n%s", text)
        if QApplication.instance() is not None:
            QMessageBox.critical(None, APP_NAME, f"Ein unerwarteter Fehler ist aufgetreten:\n\n{exc}\n\n"
                                                 "Details stehen in logs\\app.log. Die Anwendung läuft weiter.")
    sys.excepthook = hook


def run() -> int:
    load_dotenv()
    paths = get_paths().ensure()
    setup_logging(paths.logs, "app")
    log.info("%s %s (Client) startet", APP_NAME, APP_VERSION)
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
        QMessageBox.information(None, APP_NAME, "Banger Songs Player ist auf diesem PC bereits geöffnet.")
        return 0

    settings = load_settings()
    api = ApiClient()

    def login(message: str = "", auto: bool = True):
        dlg = ConnectDialog(api, settings, None, auto=auto, message=message)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.snapshot is None:
            return None
        return dlg.snapshot

    snapshot = login()
    if snapshot is None:
        api.close()
        return 0
    window = MainWindow(api, settings, snapshot, relogin=lambda msg="": login(msg, auto=False))
    window.show()
    code = app.exec()
    lock.unlock()
    log.info("Client beendet (der Server läuft weiter)")
    return code
