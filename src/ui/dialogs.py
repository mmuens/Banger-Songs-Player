"""Dialoge: Song hinzufügen und Einstellungen."""
from __future__ import annotations

import base64
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QProgressBar, QPushButton, QTabWidget, QVBoxLayout, QWidget)

from ..application.library_service import ImportResult, LibraryService
from ..config import secrets
from ..config.settings import RuntimeConfig
from ..library.database import LibraryDatabase
from ..sources.local_file import SUPPORTED_EXTENSIONS
from . import theme
from .icons import icon
from .widgets import label
from .workers import run_in_background

# View Channel (1<<10) + Connect (1<<20) + Speak (1<<21) + Use Voice Activity (1<<25)
BOT_PERMISSIONS = (1 << 10) | (1 << 20) | (1 << 21) | (1 << 25)
FILE_FILTER = ("Audio/Video (" + " ".join(f"*{e}" for e in sorted(SUPPORTED_EXTENSIONS)) + ");;MP4-Dateien (*.mp4);;"
               "Alle Dateien (*)")


def client_id_from_token(token: str | None) -> str | None:
    if not token or "." not in token:
        return None
    part = token.split(".", 1)[0]
    try:
        decoded = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode()
    except Exception:
        return None
    return decoded if decoded.isdigit() else None


def invite_url(client_id: str) -> str:
    return (f"https://discord.com/oauth2/authorize?client_id={client_id}&scope=bot"
            f"&permissions={BOT_PERMISSIONS}")


class AddSongDialog(QDialog):
    imported = Signal(str, bool)   # song_id, zur Wiedergabeliste hinzufügen

    def __init__(self, service: LibraryService, parent=None, start_tab: int = 0):
        super().__init__(parent)
        self.service = service
        self.setWindowTitle("Song hinzufügen")
        self.setMinimumWidth(560)
        self._busy = False
        self._queue: list[str] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(12)
        lay.addWidget(label("Song hinzufügen", "SectionTitle"))

        self.tabs = QTabWidget()
        # --- URL
        url_tab = QWidget()
        ul = QVBoxLayout(url_tab)
        ul.setContentsMargins(14, 14, 14, 14)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://suno.com/song/…  oder direkte Audio-URL (.mp3, .m4a, …)")
        self.url_edit.returnPressed.connect(self._add_url)
        ul.addWidget(self.url_edit)
        hint = label("Unterstützt: öffentlich geteilte Suno-Songs (suno.com/song/… und suno.com/s/…) sowie direkte "
                     "Links auf Audiodateien. Webseiten anderer Plattformen werden nicht unterstützt – lade den Song "
                     "dort (falls erlaubt) herunter und importiere die Datei.", "Hint")
        hint.setWordWrap(True)
        ul.addWidget(hint)
        row = QHBoxLayout()
        row.addStretch()
        self.url_btn = QPushButton("Prüfen und hinzufügen")
        self.url_btn.setObjectName("Primary")
        self.url_btn.clicked.connect(self._add_url)
        row.addWidget(self.url_btn)
        ul.addLayout(row)
        ul.addStretch()
        self.tabs.addTab(url_tab, "URL")
        # --- Datei
        file_tab = QWidget()
        fl = QVBoxLayout(file_tab)
        fl.setContentsMargins(14, 14, 14, 14)
        self.file_btn = QPushButton(" Dateien auswählen …")
        self.file_btn.setIcon(icon("add"))
        self.file_btn.clicked.connect(self._pick_files)
        fl.addWidget(self.file_btn)
        fhint = label("MP4-Dateien (und gängige Audioformate). Aus Videos wird nur die Tonspur verwendet.", "Hint")
        fhint.setWordWrap(True)
        fl.addWidget(fhint)
        self.file_list = QListWidget()
        self.file_list.setMaximumHeight(130)
        fl.addWidget(self.file_list)
        self.tabs.addTab(file_tab, "Lokale Datei")
        self.tabs.setCurrentIndex(start_tab)
        lay.addWidget(self.tabs)

        self.add_to_pl = QCheckBox("Direkt zur aktuellen Wiedergabeliste hinzufügen")
        self.add_to_pl.setChecked(True)
        lay.addWidget(self.add_to_pl)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        self.progress.hide()
        lay.addWidget(self.progress)
        self.msg = QLabel("")
        self.msg.setWordWrap(True)
        self.msg.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.msg)
        self.local_instead = QPushButton("Stattdessen lokale Datei importieren")
        self.local_instead.hide()
        self.local_instead.clicked.connect(lambda: (self.tabs.setCurrentIndex(1), self._pick_files()))
        lay.addWidget(self.local_instead, 0, Qt.AlignmentFlag.AlignLeft)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        bb.button(QDialogButtonBox.StandardButton.Close).setText("Schließen")
        lay.addWidget(bb)

    # ------------------------------------------------------------------
    def _set_busy(self, busy: bool, text: str = "") -> None:
        self._busy = busy
        self.progress.setVisible(busy)
        self.url_btn.setEnabled(not busy)
        self.file_btn.setEnabled(not busy)
        self.url_edit.setEnabled(not busy)
        if text:
            self._message(text, None)

    def _message(self, text: str, kind: str | None) -> None:
        color = {"error": theme.DANGER, "ok": theme.SUCCESS}.get(kind, theme.MUTED)
        self.msg.setStyleSheet(f"color: {color};")
        self.msg.setText(text)

    def _add_url(self) -> None:
        url = self.url_edit.text().strip()
        if not url or self._busy:
            return
        self.local_instead.hide()
        self._set_busy(True, "Prüfe URL …")
        run_in_background(lambda: self.service.import_reference(url), self._url_done, self._failed)

    def _url_done(self, result: ImportResult) -> None:
        self._set_busy(False)
        self._message(("Hinzugefügt: " if result.created else "Bereits in der Bibliothek: ") + result.song.title, "ok")
        self.url_edit.clear()
        self.imported.emit(result.song.id, self.add_to_pl.isChecked())

    def _failed(self, err: dict) -> None:
        self._set_busy(False)
        self._message(err.get("message", "Unbekannter Fehler"), "error")
        self.local_instead.setVisible(bool(err.get("offer_local_import")) and self.tabs.currentIndex() == 0)
        self._next_file()

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Dateien auswählen", str(Path.home() / "Music"), FILE_FILTER)
        if files:
            self.import_files(files)

    def import_files(self, files: list[str]) -> None:
        self.tabs.setCurrentIndex(1)
        self._queue.extend(files)
        if not self._busy:
            self._next_file()

    def _next_file(self) -> None:
        if self._busy or not self._queue:
            return
        path = self._queue.pop(0)
        self._set_busy(True, f"Analysiere {Path(path).name} …")
        run_in_background(lambda: self.service.import_reference(path),
                          lambda r, p=path: self._file_done(p, r),
                          lambda e, p=path: self._file_failed(p, e))

    def _file_done(self, path: str, result: ImportResult) -> None:
        self._set_busy(False)
        self.file_list.addItem(f"✔  {result.song.title}" + ("" if result.created else "  (bereits vorhanden)"))
        self._message(f"Hinzugefügt: {result.song.title}", "ok")
        self.imported.emit(result.song.id, self.add_to_pl.isChecked())
        self._next_file()

    def _file_failed(self, path: str, err: dict) -> None:
        self._set_busy(False)
        self.file_list.addItem(f"✖  {Path(path).name}: {err.get('message')}")
        self._message(err.get("message", "Fehler"), "error")
        self._next_file()

    def reject(self) -> None:
        if self._busy:
            self._queue.clear()
        super().reject()


class SettingsDialog(QDialog):
    token_changed = Signal()

    def __init__(self, db: LibraryDatabase, config: RuntimeConfig, parent=None):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Einstellungen")
        self.setMinimumWidth(580)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(10)

        lay.addWidget(label("Discord-Bot", "SectionTitle"))
        info = label("Erstelle im Discord Developer Portal eine Anwendung mit Bot und kopiere das Bot-Token. "
                     "Das Token wird in der Windows-Anmeldeinformationsverwaltung gespeichert – nie in der "
                     "Datenbank oder in Logdateien. Anleitung: README.md, Abschnitt „Discord-Bot einrichten“.", "Hint")
        info.setWordWrap(True)
        lay.addWidget(info)
        link = QLabel('<a style="color:#a78bfa" href="https://discord.com/developers/applications">'
                      'Discord Developer Portal öffnen</a>')
        link.setOpenExternalLinks(True)
        lay.addWidget(link)

        row = QHBoxLayout()
        self.token_edit = QLineEdit()
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_edit.setPlaceholderText("Neues Bot-Token einfügen")
        row.addWidget(self.token_edit, 1)
        self.show_btn = QPushButton("Anzeigen")
        self.show_btn.setCheckable(True)
        self.show_btn.toggled.connect(lambda on: self.token_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password))
        row.addWidget(self.show_btn)
        lay.addLayout(row)
        row2 = QHBoxLayout()
        self.save_btn = QPushButton("Token speichern")
        self.save_btn.setObjectName("Primary")
        self.save_btn.clicked.connect(self._save_token)
        self.del_btn = QPushButton("Token entfernen")
        self.del_btn.setObjectName("Danger")
        self.del_btn.clicked.connect(self._delete_token)
        row2.addWidget(self.save_btn)
        row2.addWidget(self.del_btn)
        row2.addStretch()
        lay.addLayout(row2)
        self.token_status = label("", "Muted")
        self.token_status.setWordWrap(True)
        lay.addWidget(self.token_status)

        inv_row = QHBoxLayout()
        self.invite_btn = QPushButton("Einladungslink kopieren")
        self.invite_btn.setToolTip("Lädt den Bot mit den Berechtigungen View Channel, Connect, Speak und Use Voice Activity ein")
        self.invite_btn.clicked.connect(self._copy_invite)
        inv_row.addWidget(self.invite_btn)
        inv_row.addStretch()
        lay.addLayout(inv_row)

        lay.addSpacing(8)
        lay.addWidget(label("Verhalten", "SectionTitle"))
        self.auto_connect = QCheckBox("Beim Start automatisch mit Discord verbinden")
        self.auto_connect.setChecked(db.get_setting("auto_connect", "1") == "1")
        self.auto_join = QCheckBox("Zuletzt genutzten Sprachkanal automatisch betreten")
        self.auto_join.setChecked(db.get_setting("auto_join", "1") == "1")
        lay.addWidget(self.auto_connect)
        lay.addWidget(self.auto_join)

        lay.addSpacing(8)
        lay.addWidget(label("FFmpeg", "SectionTitle"))
        if config.ffmpeg:
            ff = label(f"Gefunden: {config.ffmpeg}", "Success")
        else:
            ff = label("Nicht gefunden. Führe scripts\\setup.ps1 aus oder installiere FFmpeg mit "
                       "„winget install Gyan.FFmpeg“ und starte die Anwendung neu. Alternativ den Pfad in der .env "
                       "über BSP_FFMPEG_PATH setzen.", "Error")
        ff.setWordWrap(True)
        ff.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(ff)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        bb.accepted.connect(self.accept)
        lay.addWidget(bb)
        self._refresh()

    def _refresh(self) -> None:
        src = secrets.token_source()
        self.token_status.setText(f"Gespeichertes Token: {src}")
        self.invite_btn.setEnabled(client_id_from_token(secrets.get_token()) is not None)
        self.del_btn.setEnabled(src != "nicht hinterlegt")

    def _save_token(self) -> None:
        token = self.token_edit.text().strip()
        if not token:
            return
        if not secrets.looks_like_token(token):
            self.token_status.setText("Das sieht nicht wie ein Discord-Bot-Token aus. Bitte im Developer Portal "
                                      "unter „Bot → Reset Token“ kopieren.")
            self.token_status.setStyleSheet(f"color: {theme.DANGER};")
            return
        try:
            where = secrets.save_token(token)
        except Exception as exc:
            self.token_status.setText(f"Speichern fehlgeschlagen: {exc}")
            self.token_status.setStyleSheet(f"color: {theme.DANGER};")
            return
        self.token_edit.clear()
        self.token_status.setStyleSheet(f"color: {theme.SUCCESS};")
        self._refresh()
        self.token_status.setText(f"Token gespeichert ({where}).")
        self.token_changed.emit()

    def _delete_token(self) -> None:
        secrets.delete_token()
        self.token_status.setStyleSheet("")
        self._refresh()
        self.token_changed.emit()

    def _copy_invite(self) -> None:
        cid = client_id_from_token(secrets.get_token())
        if cid:
            QGuiApplication.clipboard().setText(invite_url(cid))
            self.token_status.setText("Einladungslink kopiert – im Browser öffnen und Server auswählen.")
            self.token_status.setStyleSheet(f"color: {theme.SUCCESS};")

    def accept(self) -> None:
        self.db.set_setting("auto_connect", "1" if self.auto_connect.isChecked() else "0")
        self.db.set_setting("auto_join", "1" if self.auto_join.isChecked() else "0")
        super().accept()
