"""Anmeldung am zentralen Server (und Ersteinrichtung des Admin-Kontos auf dem Server-PC)."""
from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QProgressBar,
                               QPushButton, QRadioButton, QVBoxLayout)

from . import theme
from .api_client import ApiClient
from .client_config import (MODE_HOST, MODE_REMOTE, ClientSettings, forget_session, load_session,
                            normalize_server_url, save_session, save_settings)
from .server_process import LocalServerLauncher
from .widgets import label


class ConnectDialog(QDialog):
    def __init__(self, api: ApiClient, settings: ClientSettings, parent=None, auto: bool = True, message: str = ""):
        super().__init__(parent)
        self.api = api
        self.settings = settings
        self.snapshot: dict | None = None
        self.launcher = LocalServerLauncher(api, self)
        self._setup_mode = False
        self._using_token = False
        self.setWindowTitle("Banger Songs Player – Anmelden")
        self.setMinimumWidth(500)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 22, 22, 22)
        lay.setSpacing(10)
        self.title = label("Mit dem Banger Songs Player verbinden", "SectionTitle")
        lay.addWidget(self.title)

        self.rb_host = QRadioButton("Dieser PC ist der Server (der Discord-Bot läuft hier)")
        self.rb_remote = QRadioButton("Mit dem Server auf einem anderen PC verbinden")
        grp = QButtonGroup(self)
        grp.addButton(self.rb_host)
        grp.addButton(self.rb_remote)
        lay.addWidget(self.rb_host)
        lay.addWidget(self.rb_remote)
        self.url_edit = QLineEdit(settings.server_url if settings.mode == MODE_REMOTE else "")
        self.url_edit.setPlaceholderText("Server-Adresse, z. B. 100.101.102.103 oder http://banger-pc:8765")
        lay.addWidget(self.url_edit)
        self.url_hint = label("Die Adresse steht am Server-PC unter Einstellungen → Server. Über Tailscale beginnt sie "
                              "meist mit 100.", "Hint")
        self.url_hint.setWordWrap(True)
        lay.addWidget(self.url_hint)

        lay.addSpacing(6)
        self.user_edit = QLineEdit(settings.username)
        self.user_edit.setPlaceholderText("Benutzername")
        self.pw_edit = QLineEdit()
        self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pw_edit.setPlaceholderText("Passwort")
        self.pw2_edit = QLineEdit()
        self.pw2_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pw2_edit.setPlaceholderText("Passwort wiederholen")
        self.pw2_edit.hide()
        for w in (self.user_edit, self.pw_edit, self.pw2_edit):
            w.returnPressed.connect(self._go)
            lay.addWidget(w)
        self.remember = QCheckBox("Angemeldet bleiben")
        self.remember.setChecked(settings.remember)
        lay.addWidget(self.remember)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        self.progress.hide()
        lay.addWidget(self.progress)
        self.msg = QLabel(message)
        self.msg.setWordWrap(True)
        self.msg.setStyleSheet(f"color: {theme.DANGER};" if message else "")
        lay.addWidget(self.msg)

        row = QHBoxLayout()
        row.addStretch()
        self.cancel_btn = QPushButton("Beenden")
        self.cancel_btn.clicked.connect(self.reject)
        self.go_btn = QPushButton("Verbinden")
        self.go_btn.setObjectName("Primary")
        self.go_btn.clicked.connect(self._go)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.go_btn)
        lay.addLayout(row)

        (self.rb_host if settings.mode == MODE_HOST else self.rb_remote).setChecked(True)
        self.rb_host.toggled.connect(self._mode_changed)
        self._mode_changed()

        api.authenticated.connect(self._on_auth)
        api.auth_failed.connect(self._on_failed)
        api.snapshot_received.connect(self._on_snapshot)

        if auto and settings.username and load_session(settings.effective_url, settings.username) and not message:
            QTimer.singleShot(0, lambda: self._go(use_token=True))

    # ------------------------------------------------------------------
    def _mode_changed(self) -> None:
        remote = self.rb_remote.isChecked()
        self.url_edit.setVisible(remote)
        self.url_hint.setVisible(remote)

    def _busy(self, busy: bool, text: str = "") -> None:
        self.progress.setVisible(busy)
        self.go_btn.setEnabled(not busy)
        for w in (self.rb_host, self.rb_remote, self.url_edit, self.user_edit, self.pw_edit, self.pw2_edit):
            w.setEnabled(not busy)
        if text:
            self.msg.setStyleSheet(f"color: {theme.MUTED};")
            self.msg.setText(text)

    def _error(self, text: str) -> None:
        self._busy(False)
        self.msg.setStyleSheet(f"color: {theme.DANGER};")
        self.msg.setText(text)

    def _go(self, use_token: bool = False) -> None:
        s = self.settings
        s.mode = MODE_HOST if self.rb_host.isChecked() else MODE_REMOTE
        if s.mode == MODE_REMOTE:
            url = normalize_server_url(self.url_edit.text())
            if not url:
                self._error("Bitte die Server-Adresse eingeben.")
                return
            s.server_url = url
        s.username = self.user_edit.text().strip()
        s.remember = self.remember.isChecked()
        self._using_token = bool(use_token)
        if not use_token and not self._setup_mode and (not s.username or not self.pw_edit.text()):
            self._error("Bitte Benutzername und Passwort eingeben.")
            return
        url = s.effective_url
        if s.mode == MODE_HOST:
            self._busy(True, "Starte bzw. prüfe den Server auf diesem PC …")
            self.launcher.ensure(url, self._health_done)
        else:
            self._busy(True, f"Verbinde mit {url} …")
            self.api.health(url, lambda ok, data: self._health_done(ok, data.get("message", ""), data))

    def _health_done(self, ok: bool, message: str, health: dict) -> None:
        url = self.settings.effective_url
        if not ok:
            hint = "" if self.settings.mode == MODE_HOST else (" Läuft der Server-PC, und seid ihr im selben Netz "
                                                               "bzw. in Tailscale angemeldet?")
            self._error(f"Server nicht erreichbar: {message}.{hint}")
            return
        if health.get("setup_required"):
            if self.settings.mode != MODE_HOST:
                self._error("Der Server ist noch nicht eingerichtet. Melde dich zuerst am Server-PC an "
                            "(dort wird das Admin-Konto angelegt).")
                return
            if not self._setup_mode:
                self._enter_setup()
                return
            if self.pw_edit.text() != self.pw2_edit.text():
                self._error("Die Passwörter stimmen nicht überein.")
                return
            self._busy(True, "Lege Admin-Konto an …")
            self.api.connect_to(url, {"type": "setup", "username": self.user_edit.text().strip(),
                                      "password": self.pw_edit.text()})
            return
        token = load_session(url, self.settings.username) if self._using_token else None
        if token:
            self._busy(True, "Melde an …")
            self.api.connect_to(url, {"type": "auth", "token": token})
        else:
            self._busy(True, "Melde an …")
            self.api.connect_to(url, {"type": "login", "username": self.settings.username,
                                      "password": self.pw_edit.text()})

    def _enter_setup(self) -> None:
        self._setup_mode = True
        self._busy(False)
        self.title.setText("Ersteinrichtung: Admin-Konto anlegen")
        self.pw2_edit.show()
        self.go_btn.setText("Admin-Konto anlegen")
        self.msg.setStyleSheet(f"color: {theme.MUTED};")
        self.msg.setText("Willkommen! Lege den ersten Benutzer an. Er wird Administrator und kann später weitere "
                         "Konten für deine Freunde erstellen. Passwort: mindestens 8 Zeichen.")
        self.user_edit.setFocus()

    def _on_auth(self, msg: dict) -> None:
        user = (msg.get("user") or {}).get("username") or self.settings.username
        self.settings.username = user
        url = self.settings.effective_url
        if self.settings.remember and self.api.token:
            save_session(url, user, self.api.token)
        elif not self.settings.remember:
            forget_session(url, user)
        save_settings(self.settings)
        self._busy(True, "Lade Daten …")

    def _on_snapshot(self, data: dict) -> None:
        if self.isVisible():
            self.snapshot = data
            self.accept()

    def _on_failed(self, code: str, message: str, setup_required: bool) -> None:
        if self._using_token:
            forget_session(self.settings.effective_url, self.settings.username)
            self._using_token = False
            self._error("Die gespeicherte Anmeldung ist abgelaufen. Bitte Passwort eingeben.")
            self.pw_edit.setFocus()
            return
        if setup_required and self.settings.mode == MODE_HOST:
            self._enter_setup()
            return
        self._error(message)

    def done(self, result: int) -> None:
        for sig, slot in ((self.api.authenticated, self._on_auth), (self.api.auth_failed, self._on_failed),
                          (self.api.snapshot_received, self._on_snapshot)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        super().done(result)

