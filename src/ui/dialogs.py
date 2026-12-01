"""Dialoge: Song hinzufügen, Einstellungen, Song bearbeiten, Benutzer, Clients, Passwort."""
from __future__ import annotations

import base64
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget,
                               QMessageBox, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QTabWidget,
                               QVBoxLayout, QWidget)

from ..config import secrets
from . import theme
from .api_client import ApiClient
from .icons import icon
from .widgets import label

# View Channel (1<<10) + Connect (1<<20) + Speak (1<<21) + Use Voice Activity (1<<25)
BOT_PERMISSIONS = (1 << 10) | (1 << 20) | (1 << 21) | (1 << 25)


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


def file_filter(formats: list[str]) -> str:
    pattern = " ".join(f"*.{f}" for f in formats) or "*.mp3 *.mp4"
    return f"Audio/Video ({pattern});;Alle Dateien (*)"


def _msg_style(widget: QLabel, kind: str | None) -> None:
    widget.setStyleSheet(f"color: {({'error': theme.DANGER, 'ok': theme.SUCCESS}).get(kind, theme.MUTED)};")


# ====================================================================== Song hinzufügen
class AddSongDialog(QDialog):
    """Lädt Dateien zum Server hoch bzw. lässt den Server eine URL importieren."""

    def __init__(self, api: ApiClient, playlist_id_getter, formats: list[str], max_mb: int, can_add_to_playlist: bool,
                 parent=None):
        super().__init__(parent)
        self.api = api
        self.playlist_id_getter = playlist_id_getter
        self.formats = formats
        self._queue: list[str] = []
        self._busy = False
        self.setWindowTitle("Song hinzufügen")
        self.setMinimumWidth(580)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(12)
        lay.addWidget(label("Song hinzufügen", "SectionTitle"))
        lay.addWidget(label("Hochgeladene Songs liegen zentral auf dem Server und stehen sofort allen verbundenen "
                            "Rechnern zur Verfügung.", "Hint"))

        self.tabs = QTabWidget()
        file_tab = QWidget()
        fl = QVBoxLayout(file_tab)
        fl.setContentsMargins(14, 14, 14, 14)
        self.file_btn = QPushButton(" Dateien auswählen und hochladen …")
        self.file_btn.setIcon(icon("add"))
        self.file_btn.clicked.connect(self._pick_files)
        fl.addWidget(self.file_btn)
        fl.addWidget(label(f"Erlaubt: {', '.join(f.upper() for f in formats)} · max. {max_mb} MB pro Datei. "
                           "Gleiche Dateien werden nicht doppelt gespeichert.", "Hint"))
        self.file_list = QListWidget()
        self.file_list.setMaximumHeight(150)
        fl.addWidget(self.file_list)
        self.tabs.addTab(file_tab, "Datei hochladen")

        url_tab = QWidget()
        ul = QVBoxLayout(url_tab)
        ul.setContentsMargins(14, 14, 14, 14)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("Direkte Audio-URL (.mp3, .m4a, …) oder Suno-Link")
        self.url_edit.returnPressed.connect(self._add_url)
        ul.addWidget(self.url_edit)
        hint = label("Hinweis: Suno gibt seit 09/2026 keine öffentlichen Audiodateien mehr frei – Suno-Links lassen "
                     "sich daher meist nicht abspielen.", "Hint")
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
        lay.addWidget(self.tabs)

        self.add_to_pl = QCheckBox("Direkt zur angezeigten Wiedergabeliste hinzufügen")
        self.add_to_pl.setChecked(can_add_to_playlist)
        self.add_to_pl.setEnabled(can_add_to_playlist)
        lay.addWidget(self.add_to_pl)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(8)
        self.progress.setTextVisible(False)
        self.progress.hide()
        lay.addWidget(self.progress)
        self.msg = QLabel("")
        self.msg.setWordWrap(True)
        lay.addWidget(self.msg)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.button(QDialogButtonBox.StandardButton.Close).setText("Schließen")
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _pl(self):
        return self.playlist_id_getter() if self.add_to_pl.isChecked() else None

    def _set_busy(self, busy: bool, text: str = "", indeterminate: bool = False) -> None:
        self._busy = busy
        self.progress.setVisible(busy)
        self.progress.setRange(0, 0 if indeterminate else 100)
        self.file_btn.setEnabled(not busy)
        self.url_btn.setEnabled(not busy)
        if text:
            _msg_style(self.msg, None)
            self.msg.setText(text)

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Dateien hochladen", str(Path.home() / "Music"),
                                                file_filter(self.formats))
        if files:
            self.upload_files(files)

    def upload_files(self, files: list[str]) -> None:
        self.tabs.setCurrentIndex(0)
        self._queue.extend(files)
        if not self._busy:
            self._next()

    def _next(self) -> None:
        if self._busy or not self._queue:
            return
        path = self._queue.pop(0)
        self._set_busy(True, f"Lade {Path(path).name} hoch …")
        self.progress.setValue(0)

        def progress(sent, total):
            if total > 0:
                self.progress.setValue(int(sent * 100 / total))
                if sent >= total:
                    self.msg.setText(f"Prüfe {Path(path).name} auf dem Server …")

        def done(ok, result, p=path):
            self._set_busy(False)
            if ok:
                song = result.get("song") or {}
                note = " (war schon vorhanden)" if result.get("duplicate") else ""
                self.file_list.addItem(f"✔  {song.get('title', Path(p).name)}{note}")
                _msg_style(self.msg, "ok")
                self.msg.setText(f"Hochgeladen: {song.get('title', Path(p).name)}{note}")
            else:
                self.file_list.addItem(f"✖  {Path(p).name}: {result.get('message')}")
                _msg_style(self.msg, "error")
                self.msg.setText(result.get("message", "Upload fehlgeschlagen"))
            self._next()

        self.api.upload(path, self._pl(), progress, done)

    def _add_url(self) -> None:
        url = self.url_edit.text().strip()
        if not url or self._busy:
            return
        self._set_busy(True, "Server prüft die URL …", indeterminate=True)
        args = {"url": url}
        if self._pl() is not None:
            args["playlist_id"] = self._pl()

        def done(ok, result):
            self._set_busy(False)
            if ok:
                _msg_style(self.msg, "ok")
                song = result.get("song") or {}
                self.msg.setText(("Hinzugefügt: " if result.get("created") else "Bereits vorhanden: ")
                                 + song.get("title", url))
                self.url_edit.clear()
            else:
                _msg_style(self.msg, "error")
                self.msg.setText(result.get("message", "Fehler"))
        self.api.request("import_url", args, done)


# ====================================================================== Song bearbeiten
class SongEditDialog(QDialog):
    def __init__(self, song, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Song bearbeiten")
        self.setMinimumWidth(420)
        form = QFormLayout(self)
        self.title = QLineEdit(song.title)
        self.artist = QLineEdit(song.artist or "")
        self.album = QLineEdit(song.album or "")
        form.addRow("Titel", self.title)
        form.addRow("Künstler", self.artist)
        form.addRow("Album", self.album)
        if song.original_filename:
            form.addRow("Datei", QLabel(song.original_filename))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def values(self) -> dict:
        return {"title": self.title.text().strip(), "artist": self.artist.text().strip(),
                "album": self.album.text().strip()}


# ====================================================================== Einstellungen
class SettingsDialog(QDialog):
    def __init__(self, api: ApiClient, server_info: dict, server_settings: dict, is_admin: bool, is_host: bool,
                 ffmpeg_ok: bool, parent=None):
        super().__init__(parent)
        self.api = api
        self.setWindowTitle("Einstellungen")
        self.setMinimumWidth(600)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(10)

        lay.addWidget(label("Server", "SectionTitle"))
        port = server_info.get("port", 8765)
        scheme = server_info.get("scheme", "http")
        addrs = server_info.get("addresses") or []
        lines = []
        for a in addrs:
            tag = "  (Tailscale – für Freunde von außerhalb)" if a.startswith("100.") else "  (Heimnetz)"
            lines.append(f"{scheme}://{a}:{port}{tag}")
        info = label(f"Name: {server_info.get('name', '?')} · Version {server_info.get('version', '?')}<br>"
                     "Adressen für weitere Rechner:<br>" + ("<br>".join(lines) or "–"), "Muted")
        info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info.setWordWrap(True)
        lay.addWidget(info)
        if addrs:
            copy = QPushButton("Adresse kopieren")
            best = next((a for a in addrs if a.startswith("100.")), addrs[0])
            copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(f"{scheme}://{best}:{port}"))
            lay.addWidget(copy, 0, Qt.AlignmentFlag.AlignLeft)

        lay.addSpacing(8)
        lay.addWidget(label("Discord-Bot", "SectionTitle"))
        self.token_status = label("", "Muted")
        self.token_status.setWordWrap(True)
        if is_host and is_admin:
            lay.addWidget(label("Das Bot-Token liegt nur auf diesem Server-PC (Windows-Anmeldeinformationsverwaltung) "
                                "und wird nie an andere Rechner übertragen.", "Hint"))
            row = QHBoxLayout()
            self.token_edit = QLineEdit()
            self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.token_edit.setPlaceholderText("Neues Bot-Token einfügen")
            row.addWidget(self.token_edit, 1)
            save = QPushButton("Speichern und Bot verbinden")
            save.setObjectName("Primary")
            save.clicked.connect(self._save_token)
            row.addWidget(save)
            lay.addLayout(row)
            inv = QPushButton("Einladungslink kopieren")
            inv.setEnabled(client_id_from_token(secrets.get_token()) is not None)
            inv.clicked.connect(self._copy_invite)
            lay.addWidget(inv, 0, Qt.AlignmentFlag.AlignLeft)
            link = QLabel('<a style="color:#a78bfa" href="https://discord.com/developers/applications">'
                          'Discord Developer Portal öffnen</a>')
            link.setOpenExternalLinks(True)
            lay.addWidget(link)
        else:
            lay.addWidget(label("Das Bot-Token wird ausschließlich am Server-PC eingetragen.", "Hint"))
        self.token_status.setText("Bot-Token am Server: " + ("hinterlegt" if server_settings.get("token_configured")
                                                             else "fehlt"))
        lay.addWidget(self.token_status)

        lay.addSpacing(8)
        lay.addWidget(label("Verhalten des Servers", "SectionTitle"))
        self.auto_connect = QCheckBox("Beim Serverstart automatisch mit Discord verbinden")
        self.auto_connect.setChecked(bool(server_settings.get("auto_connect", True)))
        self.auto_join = QCheckBox("Zuletzt genutzten Sprachkanal automatisch betreten")
        self.auto_join.setChecked(bool(server_settings.get("auto_join", True)))
        for cb in (self.auto_connect, self.auto_join):
            cb.setEnabled(is_admin)
            lay.addWidget(cb)
        if not is_admin:
            lay.addWidget(label("Nur Administratoren können diese Einstellungen ändern.", "Hint"))
        self.is_admin = is_admin

        if is_admin:
            stop = QPushButton("Server beenden")
            stop.setObjectName("Danger")
            stop.setToolTip("Beendet den zentralen Server und trennt den Discord-Bot für alle Nutzer.")
            stop.clicked.connect(self._stop_server)
            lay.addWidget(stop, 0, Qt.AlignmentFlag.AlignLeft)

        lay.addSpacing(8)
        lay.addWidget(label("FFmpeg am Server", "SectionTitle"))
        ff = label("vorhanden" if ffmpeg_ok else "nicht gefunden – am Server-PC scripts\\setup.bat ausführen",
                   "Success" if ffmpeg_ok else "Error")
        lay.addWidget(ff)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _save_token(self) -> None:
        token = self.token_edit.text().strip()
        if not secrets.looks_like_token(token):
            _msg_style(self.token_status, "error")
            self.token_status.setText("Das sieht nicht wie ein Discord-Bot-Token aus.")
            return
        try:
            where = secrets.save_token(token)   # lokal auf dem Server-PC
        except Exception as exc:
            _msg_style(self.token_status, "error")
            self.token_status.setText(f"Speichern fehlgeschlagen: {exc}")
            return
        self.token_edit.clear()
        _msg_style(self.token_status, None)
        self.token_status.setText(f"Token gespeichert ({where}). Verbinde Bot …")

        def done(ok, result):
            _msg_style(self.token_status, "ok" if ok else "error")
            self.token_status.setText("Bot verbunden." if ok else result.get("message", "Verbindung fehlgeschlagen"))
        # Der Server liest das Token selbst aus seiner Konfiguration – es wird NICHT übertragen.
        self.api.request("disconnect", {}, lambda ok, r: self.api.request("connect", {}, done))

    def _stop_server(self) -> None:
        if QMessageBox.question(self, "Server beenden", "Den Server wirklich beenden? Die Musik stoppt für alle, und "
                                "alle Rechner werden getrennt.") == QMessageBox.StandardButton.Yes:
            self.api.request("shutdown_server", {})
            self.reject()

    def _copy_invite(self) -> None:
        cid = client_id_from_token(secrets.get_token())
        if cid:
            QGuiApplication.clipboard().setText(invite_url(cid))
            _msg_style(self.token_status, "ok")
            self.token_status.setText("Einladungslink kopiert – im Browser öffnen und Server auswählen.")

    def accept(self) -> None:
        if self.is_admin:
            self.api.request("set_server_settings", {"auto_connect": self.auto_connect.isChecked(),
                                                     "auto_join": self.auto_join.isChecked()})
        super().accept()


# ====================================================================== Benutzer
class UsersDialog(QDialog):
    def __init__(self, api: ApiClient, me: dict, parent=None):
        super().__init__(parent)
        self.api = api
        self.me = me
        self.users: list[dict] = []
        self.setWindowTitle("Benutzer verwalten")
        self.setMinimumSize(620, 380)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 18, 18, 18)
        lay.addWidget(label("Benutzerkonten", "SectionTitle"))
        lay.addWidget(label("Administratoren dürfen alles. Standardbenutzer dürfen abspielen, steuern und – je nach "
                            "Server-Konfiguration – hochladen und Playlists bearbeiten.", "Hint"))
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Benutzer", "Rolle", "Status"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        for text, slot in (("Neuer Benutzer …", self._new), ("Passwort setzen …", self._password),
                           ("Rolle wechseln", self._role), ("Sperren/Entsperren", self._toggle),
                           ("Löschen", self._delete)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        lay.addLayout(row)
        self.msg = QLabel("")
        lay.addWidget(self.msg)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.refresh()

    def refresh(self) -> None:
        self.api.request("list_users", {}, self._fill)

    def _fill(self, ok, result) -> None:
        if not ok:
            self._error(result)
            return
        self.users = result
        self.table.setRowCount(len(result))
        for i, u in enumerate(result):
            self.table.setItem(i, 0, QTableWidgetItem(u["username"] + ("  (du)" if u["id"] == self.me.get("id") else "")))
            self.table.setItem(i, 1, QTableWidgetItem("Administrator" if u["role"] == "admin" else "Benutzer"))
            self.table.setItem(i, 2, QTableWidgetItem("gesperrt" if u["disabled"] else "aktiv"))

    def _selected(self) -> dict | None:
        row = self.table.currentRow()
        return self.users[row] if 0 <= row < len(self.users) else None

    def _error(self, result) -> None:
        _msg_style(self.msg, "error")
        self.msg.setText(result.get("message", "Fehler") if isinstance(result, dict) else str(result))

    def _done(self, ok, result) -> None:
        if ok:
            _msg_style(self.msg, "ok")
            self.msg.setText("Gespeichert.")
        else:
            self._error(result)
        self.refresh()

    def _new(self) -> None:
        name, ok = QInputDialog.getText(self, "Neuer Benutzer", "Benutzername:")
        if not ok or not name.strip():
            return
        pw, ok = QInputDialog.getText(self, "Neuer Benutzer", f"Passwort für {name} (min. 8 Zeichen):",
                                      QLineEdit.EchoMode.Password)
        if not ok:
            return
        role, ok = QInputDialog.getItem(self, "Neuer Benutzer", "Rolle:", ["Benutzer", "Administrator"], 0, False)
        if not ok:
            return
        self.api.request("create_user", {"username": name.strip(), "password": pw,
                                         "role": "admin" if role == "Administrator" else "user"}, self._done)

    def _password(self) -> None:
        u = self._selected()
        if not u:
            return
        pw, ok = QInputDialog.getText(self, "Passwort setzen", f"Neues Passwort für {u['username']}:",
                                      QLineEdit.EchoMode.Password)
        if ok and pw:
            self.api.request("update_user", {"user_id": u["id"], "password": pw}, self._done)

    def _role(self) -> None:
        u = self._selected()
        if u:
            self.api.request("update_user", {"user_id": u["id"], "role": "user" if u["role"] == "admin" else "admin"},
                             self._done)

    def _toggle(self) -> None:
        u = self._selected()
        if u:
            self.api.request("update_user", {"user_id": u["id"], "disabled": not u["disabled"]}, self._done)

    def _delete(self) -> None:
        u = self._selected()
        if u and QMessageBox.question(self, "Benutzer löschen", f"Konto „{u['username']}“ endgültig löschen?") \
                == QMessageBox.StandardButton.Yes:
            self.api.request("delete_user", {"user_id": u["id"]}, self._done)


# ====================================================================== Clients
class ClientsDialog(QDialog):
    def __init__(self, api: ApiClient, clients: list[dict], my_client_id: int | None, is_admin: bool, parent=None):
        super().__init__(parent)
        self.api = api
        self.my_id = my_client_id
        self.clients = clients
        self.setWindowTitle("Verbundene Rechner")
        self.setMinimumSize(620, 320)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 18, 18, 18)
        lay.addWidget(label("Verbundene Rechner", "SectionTitle"))
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Rechner", "Benutzer", "Adresse", "Seit"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.kick_btn = QPushButton("Trennen")
        self.kick_btn.clicked.connect(lambda: self._kick(False))
        self.revoke_btn = QPushButton("Abmelden (Anmeldung ungültig machen)")
        self.revoke_btn.clicked.connect(lambda: self._kick(True))
        for b in (self.kick_btn, self.revoke_btn):
            b.setVisible(is_admin)
            row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)
        self.msg = QLabel("")
        lay.addWidget(self.msg)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.set_clients(clients)

    def set_clients(self, clients: list[dict]) -> None:
        self.clients = clients
        self.table.setRowCount(len(clients))
        for i, c in enumerate(clients):
            name = c.get("name", "?") + ("  (dieser PC)" if c.get("id") == self.my_id else "")
            for col, val in enumerate((name, c.get("user", "?"), c.get("ip", "?"), (c.get("connected_at") or "")[11:16])):
                self.table.setItem(i, col, QTableWidgetItem(val))

    def _kick(self, revoke: bool) -> None:
        row = self.table.currentRow()
        if not 0 <= row < len(self.clients):
            return
        c = self.clients[row]

        def done(ok, result):
            _msg_style(self.msg, "ok" if ok else "error")
            self.msg.setText("Getrennt." if ok else result.get("message", "Fehler"))
        self.api.request("kick_client", {"client_id": c["id"], "revoke": revoke}, done)


# ====================================================================== Konto
class AccountDialog(QDialog):
    LOGOUT = 2
    SWITCH = 3

    def __init__(self, api: ApiClient, username: str, parent=None):
        super().__init__(parent)
        self.api = api
        self.setWindowTitle("Konto")
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 18, 18, 18)
        lay.addWidget(label(f"Angemeldet als {username}", "SectionTitle"))
        form = QFormLayout()
        self.old = QLineEdit()
        self.old.setEchoMode(QLineEdit.EchoMode.Password)
        self.new = QLineEdit()
        self.new.setEchoMode(QLineEdit.EchoMode.Password)
        self.new2 = QLineEdit()
        self.new2.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Bisheriges Passwort", self.old)
        form.addRow("Neues Passwort", self.new)
        form.addRow("Wiederholen", self.new2)
        lay.addLayout(form)
        change = QPushButton("Passwort ändern")
        change.clicked.connect(self._change)
        lay.addWidget(change, 0, Qt.AlignmentFlag.AlignLeft)
        self.msg = QLabel("")
        lay.addWidget(self.msg)
        lay.addSpacing(10)
        row = QHBoxLayout()
        logout = QPushButton("Abmelden")
        logout.clicked.connect(lambda: self.done(self.LOGOUT))
        switch = QPushButton("Anderen Server/Benutzer wählen")
        switch.clicked.connect(lambda: self.done(self.SWITCH))
        close = QPushButton("Schließen")
        close.clicked.connect(self.reject)
        for b in (logout, switch):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(close)
        lay.addLayout(row)

    def _change(self) -> None:
        if self.new.text() != self.new2.text():
            _msg_style(self.msg, "error")
            self.msg.setText("Die neuen Passwörter stimmen nicht überein.")
            return

        def done(ok, result):
            _msg_style(self.msg, "ok" if ok else "error")
            self.msg.setText("Passwort geändert." if ok else result.get("message", "Fehler"))
        self.api.request("change_password", {"old_password": self.old.text(), "new_password": self.new.text()}, done)


