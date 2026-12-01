"""Bausteine der Hauptansicht: Bibliothek, Wiedergabeliste, Player-Leiste, Discord-Bereich."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSize, QSortFilterProxyModel, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMenu, QPushButton, QSizePolicy, QSlider, QStyle,
                               QTableView, QToolButton, QVBoxLayout, QWidget)

from ..library.models import Song, SourceType
from . import theme
from .icons import icon, pixmap


def fmt_time(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "–:––"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def tool_button(name: str, tooltip: str, size: int = 20, checkable: bool = False) -> QToolButton:
    b = QToolButton()
    b.setIcon(icon(name, theme.MUTED if checkable else theme.TEXT, active_color=theme.ACCENT))
    b.setIconSize(QSize(size, size))
    b.setToolTip(tooltip)
    b.setCheckable(checkable)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


def panel(object_name: str = "Panel") -> tuple[QWidget, QVBoxLayout]:
    w = QWidget()
    w.setObjectName(object_name)
    w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    lay = QVBoxLayout(w)
    lay.setContentsMargins(14, 14, 14, 14)
    lay.setSpacing(10)
    return w, lay


def label(text: str = "", name: str | None = None) -> QLabel:
    lab = QLabel(text)
    if name:
        lab.setObjectName(name)
    return lab


class ClickSlider(QSlider):
    """Schieberegler, der beim Klick direkt an die Mausposition springt."""

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            value = QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), int(event.position().x()),
                                                   max(1, self.width()))
            self.setValue(value)
        super().mousePressEvent(event)


# =============================================================== Bibliothek
class LibraryModel(QAbstractTableModel):
    HEADERS = ["Titel", "Künstler", "Quelle", "Dauer", "Hinzugefügt"]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.songs: list[Song] = []

    def set_songs(self, songs: list[Song]) -> None:
        self.beginResetModel()
        self.songs = list(songs)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.songs)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        song = self.songs[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return song.title
            if col == 1:
                return song.artist or ""
            if col == 2:
                if song.missing:
                    return "fehlt"
                if song.source_type == SourceType.LOCAL and song.file_format:
                    return song.file_format.upper()
                return SourceType.LABELS.get(song.source_type, song.source_type)
            if col == 3:
                return fmt_time(song.duration) if song.duration else ""
            if col == 4:
                try:
                    return datetime.fromisoformat(song.added_at).astimezone().strftime("%d.%m.%Y")
                except ValueError:
                    return song.added_at
        if role == Qt.ItemDataRole.ToolTipRole:
            parts = [song.original_filename or song.source]
            if song.uploaded_by:
                parts.append(f"hinzugefügt von {song.uploaded_by}")
            if song.missing:
                parts.append("Datei fehlt auf dem Server")
            return " · ".join(parts)
        if role == Qt.ItemDataRole.ForegroundRole and col in (1, 2, 3, 4):
            return QColor(theme.MUTED)
        if role == Qt.ItemDataRole.UserRole:
            # Sortierschlüssel
            return [song.title.lower(), (song.artist or "").lower(), song.source_type, song.duration or 0,
                    song.added_at][col]
        return None


class LibraryPanel(QWidget):
    add_to_playlist = Signal(list)    # song_ids
    play_now = Signal(str)            # song_id
    delete_songs = Signal(list)       # song_ids
    add_requested = Signal()
    edit_song = Signal(str)
    download_song = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Panel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)
        head = QHBoxLayout()
        head.addWidget(label("Musikbibliothek", "SectionTitle"))
        self.count_label = label("", "Muted")
        head.addWidget(self.count_label)
        head.addStretch()
        self.add_btn = QPushButton(" Song hinzufügen")
        self.add_btn.setObjectName("Primary")
        self.add_btn.setIcon(icon("add", "#ffffff"))
        self.add_btn.clicked.connect(self.add_requested)
        head.addWidget(self.add_btn)
        lay.addLayout(head)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Bibliothek durchsuchen …")
        self.search.setClearButtonEnabled(True)
        lay.addWidget(self.search)

        self.model = LibraryModel(self)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.proxy.setFilterKeyColumn(-1)
        self.proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self.search.textChanged.connect(self.proxy.setFilterFixedString)

        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(4, Qt.SortOrder.DescendingOrder)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setDefaultSectionSize(34)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in (1, 2, 3, 4):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        hh.setHighlightSections(False)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.doubleClicked.connect(lambda idx: self.play_now.emit(self._song_at(idx).id))
        lay.addWidget(self.table, 1)

        row = QHBoxLayout()
        self.queue_btn = QPushButton(" Zur Wiedergabeliste")
        self.queue_btn.setIcon(icon("queue_add"))
        self.queue_btn.clicked.connect(lambda: self._emit_selected(self.add_to_playlist))
        self.del_btn = QPushButton(" Löschen")
        self.del_btn.setIcon(icon("delete", theme.DANGER))
        self.del_btn.setObjectName("Danger")
        self.del_btn.clicked.connect(lambda: self._emit_selected(self.delete_songs))
        row.addWidget(self.queue_btn)
        row.addStretch()
        row.addWidget(self.del_btn)
        lay.addLayout(row)
        self.empty_hint = label("Noch keine Songs. Füge über „Song hinzufügen“ eine URL oder eine MP4-Datei hinzu "
                                "– oder ziehe Dateien einfach in dieses Fenster.", "Hint")
        self.empty_hint.setWordWrap(True)
        lay.addWidget(self.empty_hint)

    def set_permissions(self, *, can_upload: bool, can_edit_songs: bool, can_edit_playlists: bool,
                        is_admin: bool) -> None:
        self._can_edit_songs = can_edit_songs
        self._is_admin = is_admin
        self._can_edit_playlists = can_edit_playlists
        self.add_btn.setVisible(can_upload)
        self.del_btn.setVisible(is_admin)
        self.queue_btn.setEnabled(can_edit_playlists)

    def set_songs(self, songs: list[Song]) -> None:
        self.model.set_songs(songs)
        self.count_label.setText(f"{len(songs)} Songs" if songs else "")
        self.empty_hint.setVisible(not songs)

    def _song_at(self, proxy_index) -> Song:
        return self.model.songs[self.proxy.mapToSource(proxy_index).row()]

    def selected_ids(self) -> list[str]:
        rows = {self.proxy.mapToSource(i).row() for i in self.table.selectionModel().selectedRows()}
        return [self.model.songs[r].id for r in sorted(rows)]

    def _emit_selected(self, signal) -> None:
        ids = self.selected_ids()
        if ids:
            signal.emit(ids)

    def _menu(self, pos) -> None:
        idx = self.table.indexAt(pos)
        if not idx.isValid():
            return
        ids = self.selected_ids()
        song = self._song_at(idx)
        menu = QMenu(self)
        a_play = QAction(icon("play"), "Jetzt abspielen", menu)
        a_play.triggered.connect(lambda: self.play_now.emit(song.id))
        menu.addAction(a_play)
        if getattr(self, "_can_edit_playlists", True):
            a_queue = QAction(icon("queue_add"), "Zur Wiedergabeliste hinzufügen", menu)
            a_queue.triggered.connect(lambda: self.add_to_playlist.emit(ids))
            menu.addAction(a_queue)
        if getattr(self, "_can_edit_songs", True):
            a_edit = QAction(icon("edit"), "Titel/Künstler bearbeiten …", menu)
            a_edit.triggered.connect(lambda: self.edit_song.emit(song.id))
            menu.addAction(a_edit)
        if song.source_type == SourceType.LOCAL and song.stored_filename and not song.missing:
            a_dl = QAction(icon("down"), "Herunterladen …", menu)
            a_dl.triggered.connect(lambda: self.download_song.emit(song.id))
            menu.addAction(a_dl)
        if getattr(self, "_is_admin", True):
            menu.addSeparator()
            a_del = QAction(icon("delete", theme.DANGER), "Aus der Bibliothek löschen", menu)
            a_del.triggered.connect(lambda: self.delete_songs.emit(ids))
            menu.addAction(a_del)
        menu.exec(self.table.viewport().mapToGlobal(pos))


# ============================================================ Wiedergabeliste
class PlaylistWidget(QListWidget):
    order_changed = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setUniformItemSizes(True)

    def dropEvent(self, event):
        super().dropEvent(event)
        self.order_changed.emit(self.entry_ids())

    def entry_ids(self) -> list[int]:
        return [self.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.count())]


class PlaylistPanel(QWidget):
    playlist_selected = Signal(int)
    create_playlist = Signal()
    rename_playlist = Signal()
    delete_playlist = Signal()
    play_entry = Signal(int)
    remove_entries = Signal(list)
    reorder = Signal(list)
    move_entry = Signal(int, int)     # entry_id, neuer Index
    clear = Signal()
    play_playlist = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Panel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)
        head = QHBoxLayout()
        head.addWidget(label("Wiedergabeliste", "SectionTitle"))
        head.addStretch()
        self.info = label("", "Muted")
        head.addWidget(self.info)
        self.play_btn = QPushButton(" Abspielen")
        self.play_btn.setIcon(icon("play"))
        self.play_btn.setToolTip("Diese Wiedergabeliste im Discord-Kanal abspielen")
        self.play_btn.clicked.connect(self.play_playlist)
        head.addWidget(self.play_btn)
        lay.addLayout(head)
        self.active_label = label("", "Hint")
        lay.addWidget(self.active_label)

        sel = QHBoxLayout()
        self.combo = QComboBox()
        self.combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo.currentIndexChanged.connect(self._combo_changed)
        sel.addWidget(self.combo, 1)
        self.pl_buttons = {}
        for name, tip, sig in (("add", "Neue Wiedergabeliste", self.create_playlist),
                               ("edit", "Umbenennen", self.rename_playlist),
                               ("delete", "Wiedergabeliste löschen (nur Administratoren)", self.delete_playlist)):
            b = tool_button(name, tip, 18)
            b.clicked.connect(sig)
            sel.addWidget(b)
            self.pl_buttons[name] = b
        lay.addLayout(sel)

        self.list = PlaylistWidget()
        self.list.itemDoubleClicked.connect(lambda it: self.play_entry.emit(it.data(Qt.ItemDataRole.UserRole)))
        self.list.order_changed.connect(self.reorder)
        lay.addWidget(self.list, 1)

        row = QHBoxLayout()
        self.up_btn = tool_button("up", "Nach oben", 18)
        self.down_btn = tool_button("down", "Nach unten", 18)
        self.rm_btn = tool_button("delete", "Aus der Wiedergabeliste entfernen", 18)
        self.clear_btn = tool_button("clear", "Wiedergabeliste leeren", 18)
        self.up_btn.clicked.connect(lambda: self._move(-1))
        self.down_btn.clicked.connect(lambda: self._move(1))
        self.rm_btn.clicked.connect(self._remove)
        self.clear_btn.clicked.connect(self.clear)
        for b in (self.up_btn, self.down_btn, self.rm_btn):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(self.clear_btn)
        lay.addLayout(row)
        self._current_entry: int | None = None
        self._entries: list = []
        self._suppress_combo = False

    # ---------------------------------------------------------------- Daten
    def set_playlists(self, playlists, current_id: int) -> None:
        self._suppress_combo = True
        self.combo.clear()
        for p in playlists:
            self.combo.addItem(p.name, p.id)
        idx = self.combo.findData(current_id)
        self.combo.setCurrentIndex(max(0, idx))
        self._suppress_combo = False

    def current_playlist_id(self) -> int | None:
        return self.combo.currentData()

    def _combo_changed(self, _i) -> None:
        if not self._suppress_combo and self.combo.currentData() is not None:
            self.playlist_selected.emit(self.combo.currentData())

    def set_entries(self, entries) -> None:
        selected = {it.data(Qt.ItemDataRole.UserRole) for it in self.list.selectedItems()}
        self._entries = entries
        self.list.clear()
        total = 0.0
        for e in entries:
            it = QListWidgetItem()
            it.setData(Qt.ItemDataRole.UserRole, e.entry_id)
            it.setToolTip(e.song.local_path or e.song.source)
            self.list.addItem(it)
            if e.entry_id in selected:
                it.setSelected(True)
            total += e.song.duration or 0
        self._render()
        n = len(entries)
        self.info.setText(f"{n} Songs · {fmt_time(total)}" if n else "leer")

    def set_current_entry(self, entry_id) -> None:
        if entry_id != self._current_entry:
            self._current_entry = entry_id
            self._render()

    def _render(self) -> None:
        bold = QFont()
        bold.setBold(True)
        for i, e in enumerate(self._entries):
            it = self.list.item(i)
            if it is None:
                continue
            playing = e.entry_id == self._current_entry
            artist = f" — {e.song.artist}" if e.song.artist else ""
            dur = f"   {fmt_time(e.song.duration)}" if e.song.duration else ""
            it.setText(f"{'▶  ' if playing else f'{i + 1}.  '}{e.song.title}{artist}{dur}")
            it.setFont(bold if playing else QFont())
            it.setForeground(QColor(theme.ACCENT if playing else theme.TEXT))

    def _selected_rows(self) -> list[int]:
        return sorted(self.list.row(it) for it in self.list.selectedItems())

    def _move(self, delta: int) -> None:
        rows = self._selected_rows()
        if len(rows) != 1:
            return
        r = rows[0]
        target = r + delta
        if not 0 <= target < self.list.count():
            return
        entry_id = self.list.item(r).data(Qt.ItemDataRole.UserRole)
        self.move_entry.emit(entry_id, target)
        QTimer.singleShot(150, lambda: self.list.setCurrentRow(target))

    def set_permissions(self, *, can_edit: bool, can_delete: bool) -> None:
        self._can_edit = can_edit
        for name in ("add", "edit"):
            self.pl_buttons[name].setEnabled(can_edit)
        self.pl_buttons["delete"].setEnabled(can_delete)
        for b in (self.up_btn, self.down_btn, self.rm_btn, self.clear_btn):
            b.setEnabled(can_edit)
        self.list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove if can_edit
                                  else QAbstractItemView.DragDropMode.NoDragDrop)

    def set_active(self, is_active: bool, active_name: str | None) -> None:
        if is_active:
            self.active_label.setText("▶ Diese Liste läuft gerade im Discord-Kanal")
        elif active_name:
            self.active_label.setText(f"Im Kanal läuft gerade: {active_name}")
        else:
            self.active_label.setText("")

    def _remove(self) -> None:
        ids = [it.data(Qt.ItemDataRole.UserRole) for it in self.list.selectedItems()]
        if ids:
            self.remove_entries.emit(ids)


# ============================================================ Player-Leiste
class PlayerBar(QWidget):
    play_pause = Signal()
    stop = Signal()
    next = Signal()
    previous = Signal()
    seek = Signal(float)
    volume_changed = Signal(float)
    shuffle_toggled = Signal(bool)
    repeat_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("PlayerBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(96)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(18, 10, 18, 10)
        lay.setSpacing(16)

        # Links: aktueller Song
        left = QHBoxLayout()
        left.setSpacing(12)
        self.thumb = QLabel()
        self.thumb.setObjectName("Thumb")
        self.thumb.setFixedSize(60, 60)
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        left.addWidget(self.thumb)
        txt = QVBoxLayout()
        txt.setSpacing(2)
        txt.addStretch()
        self.title = label("Kein Song ausgewählt", "TrackTitle")
        self.subtitle = label("", "Muted")
        self.state_label = label("", "Hint")
        for w in (self.title, self.subtitle, self.state_label):
            w.setMaximumWidth(320)
            txt.addWidget(w)
        txt.addStretch()
        left.addLayout(txt)
        lw = QWidget()
        lw.setLayout(left)
        lw.setFixedWidth(400)
        lay.addWidget(lw)

        # Mitte: Steuerung + Fortschritt
        mid = QVBoxLayout()
        mid.setSpacing(4)
        ctrl = QHBoxLayout()
        ctrl.setSpacing(10)
        ctrl.addStretch()
        self.shuffle_btn = tool_button("shuffle", "Zufallswiedergabe", 18, checkable=True)
        self.prev_btn = tool_button("previous", "Vorheriger Song", 24)
        self.play_btn = QToolButton()
        self.play_btn.setObjectName("PlayButton")
        self.play_btn.setFixedSize(40, 40)
        self.play_btn.setIconSize(QSize(22, 22))
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.setToolTip("Wiedergabe / Pause (Strg+Leertaste)")
        self.next_btn = tool_button("next", "Nächster Song", 24)
        self.stop_btn = tool_button("stop", "Stopp", 20)
        self.repeat_btn = tool_button("repeat", "Wiederholung: aus", 18, checkable=True)
        for b in (self.shuffle_btn, self.prev_btn, self.play_btn, self.next_btn, self.stop_btn, self.repeat_btn):
            ctrl.addWidget(b)
        ctrl.addStretch()
        mid.addLayout(ctrl)
        prog = QHBoxLayout()
        self.pos_label = label("0:00", "Muted")
        self.dur_label = label("–:––", "Muted")
        self.slider = ClickSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 1000)
        self.slider.setCursor(Qt.CursorShape.PointingHandCursor)
        prog.addWidget(self.pos_label)
        prog.addWidget(self.slider, 1)
        prog.addWidget(self.dur_label)
        mid.addLayout(prog)
        lay.addLayout(mid, 1)

        # Rechts: Lautstärke
        right = QHBoxLayout()
        self.vol_icon = QLabel()
        self.vol_icon.setPixmap(pixmap("volume", theme.MUTED, 20))
        self.volume = ClickSlider(Qt.Orientation.Horizontal)
        self.volume.setRange(0, 150)
        self.volume.setValue(50)
        self.volume.setFixedWidth(130)
        self.volume.setToolTip("Lautstärke im Discord-Sprachkanal (lokale Systemlautstärke bleibt unverändert)")
        self.vol_label = label("50 %", "Muted")
        self.vol_label.setFixedWidth(42)
        right.addWidget(self.vol_icon)
        right.addWidget(self.volume)
        right.addWidget(self.vol_label)
        rw = QWidget()
        rw.setLayout(right)
        rw.setFixedWidth(240)
        lay.addWidget(rw)

        self._duration: float | None = None
        self._dragging = False
        self._repeat = "off"
        self._vol_timer = QTimer(self)
        self._vol_timer.setSingleShot(True)
        self._vol_timer.setInterval(120)
        self._vol_timer.timeout.connect(lambda: self.volume_changed.emit(self.volume.value() / 100.0))

        self.play_btn.clicked.connect(self.play_pause)
        self.stop_btn.clicked.connect(self.stop)
        self.next_btn.clicked.connect(self.next)
        self.prev_btn.clicked.connect(self.previous)
        self.shuffle_btn.toggled.connect(self.shuffle_toggled)
        self.repeat_btn.clicked.connect(self.repeat_clicked)
        self.slider.sliderPressed.connect(self._drag_start)
        self.slider.sliderReleased.connect(self._drag_end)
        self.slider.sliderMoved.connect(self._drag_move)
        self.volume.valueChanged.connect(self._volume_moved)
        self.set_playing(False)
        self.set_thumbnail(None)
        self.set_seekable(False)

    # ------------------------------------------------------------ Anzeige
    def set_playing(self, playing: bool) -> None:
        self.play_btn.setIcon(icon("pause" if playing else "play", theme.BG))

    def set_track(self, title: str | None, subtitle: str = "", thumbnail: str | None = None) -> None:
        self.title.setText(title or "Kein Song ausgewählt")
        self.title.setToolTip(title or "")
        self.subtitle.setText(subtitle)
        self.set_thumbnail(thumbnail)

    def set_thumbnail(self, path: str | None) -> None:
        if path and Path(path).is_file():
            px = QPixmap(path)
            if not px.isNull():
                self.thumb.setPixmap(px.scaled(60, 60, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                               Qt.TransformationMode.SmoothTransformation))
                return
        self.thumb.setPixmap(pixmap("music", theme.MUTED, 28))

    def set_thumbnail_data(self, data: bytes | None) -> None:
        if data:
            px = QPixmap()
            if px.loadFromData(data):
                self.thumb.setPixmap(px.scaled(60, 60, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                               Qt.TransformationMode.SmoothTransformation))
                return
        self.thumb.setPixmap(pixmap("music", theme.MUTED, 28))

    def set_state_text(self, text: str, color: str | None = None) -> None:
        self.state_label.setText(text)
        self.state_label.setStyleSheet(f"color: {color};" if color else "")

    def set_progress(self, position: float, duration: float | None) -> None:
        self._duration = duration if duration and duration > 0 else None
        self.dur_label.setText(fmt_time(self._duration))
        if self._dragging:
            return
        self.pos_label.setText(fmt_time(position))
        if self._duration:
            self.slider.blockSignals(True)
            self.slider.setValue(int(min(1.0, position / self._duration) * 1000))
            self.slider.blockSignals(False)
        else:
            self.slider.setValue(0)

    def set_seekable(self, enabled: bool) -> None:
        self.slider.setEnabled(enabled)

    def set_shuffle(self, enabled: bool) -> None:
        self.shuffle_btn.blockSignals(True)
        self.shuffle_btn.setChecked(enabled)
        self.shuffle_btn.blockSignals(False)

    def set_repeat(self, mode: str) -> None:
        self._repeat = mode
        self.repeat_btn.setIcon(icon("repeat_one" if mode == "one" else "repeat", theme.MUTED, active_color=theme.ACCENT))
        self.repeat_btn.setChecked(mode != "off")
        self.repeat_btn.setToolTip({"off": "Wiederholung: aus", "all": "Wiederholung: ganze Liste",
                                    "one": "Wiederholung: aktueller Song"}[mode])

    def set_volume(self, volume: float) -> None:
        self.volume.blockSignals(True)
        self.volume.setValue(int(round(volume * 100)))
        self.volume.blockSignals(False)
        self._update_vol_label()

    # ----------------------------------------------------------- Eingaben
    def _drag_start(self):
        self._dragging = True

    def _drag_move(self, value):
        if self._duration:
            self.pos_label.setText(fmt_time(value / 1000 * self._duration))

    def _drag_end(self):
        self._dragging = False
        if self._duration:
            self.seek.emit(self.slider.value() / 1000 * self._duration)

    def _volume_moved(self, _v):
        self._update_vol_label()
        self._vol_timer.start()

    def _update_vol_label(self):
        v = self.volume.value()
        self.vol_label.setText(f"{v} %")
        self.vol_icon.setPixmap(pixmap("mute" if v == 0 else "volume", theme.MUTED, 20))


# ============================================================ Discord-Bereich
class DiscordPanel(QWidget):
    connect_clicked = Signal()
    disconnect_clicked = Signal()
    guild_selected = Signal(str)
    join_clicked = Signal(str, str)
    leave_clicked = Signal()
    refresh_clicked = Signal()
    settings_clicked = Signal()
    clients_clicked = Signal()
    users_clicked = Signal()
    account_clicked = Signal()

    STATE_TEXT = {"offline": ("Offline", theme.MUTED), "connecting": ("Verbinde …", theme.WARNING),
                  "online": ("Online", theme.SUCCESS), "reconnecting": ("Verbindung unterbrochen …", theme.WARNING),
                  "error": ("Fehler", theme.DANGER), "engine": ("Warte auf den Server …", theme.WARNING)}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Sidebar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(270)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        title_row = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(pixmap("music", theme.ACCENT, 26))
        title_row.addWidget(logo)
        t = label("BANGER SONGS\nPLAYER", "AppTitle")
        title_row.addWidget(t)
        title_row.addStretch()
        self.settings_btn = tool_button("settings", "Einstellungen", 20)
        self.settings_btn.clicked.connect(self.settings_clicked)
        title_row.addWidget(self.settings_btn, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(title_row)
        lay.addSpacing(4)

        # Server-Verbindung und Konto
        self.session_label = label("", "Hint")
        self.session_label.setWordWrap(True)
        lay.addWidget(self.session_label)
        acc = QHBoxLayout()
        self.clients_btn = QPushButton("Clients")
        self.clients_btn.setToolTip("Verbundene Rechner anzeigen")
        self.clients_btn.clicked.connect(self.clients_clicked)
        self.users_btn = QPushButton("Benutzer")
        self.users_btn.setToolTip("Benutzerkonten verwalten (nur Administratoren)")
        self.users_btn.clicked.connect(self.users_clicked)
        self.account_btn = QPushButton("Konto")
        self.account_btn.setToolTip("Passwort ändern, abmelden, Server wechseln")
        self.account_btn.clicked.connect(self.account_clicked)
        for b in (self.clients_btn, self.users_btn, self.account_btn):
            acc.addWidget(b)
        lay.addLayout(acc)
        lay.addSpacing(8)

        lay.addWidget(label("Discord", "SectionTitle"))
        status_row = QHBoxLayout()
        self.dot = QLabel()
        self.dot.setFixedSize(10, 10)
        self.status_text = label("Offline")
        status_row.addWidget(self.dot)
        status_row.addWidget(self.status_text, 1)
        lay.addLayout(status_row)
        self.user_label = label("", "Muted")
        self.user_label.setWordWrap(True)
        lay.addWidget(self.user_label)

        self.connect_btn = QPushButton("Bot verbinden")
        self.connect_btn.setObjectName("Primary")
        self.connect_btn.clicked.connect(self._connect_toggle)
        lay.addWidget(self.connect_btn)

        lay.addSpacing(6)
        lay.addWidget(label("Server", "Hint"))
        self.guild_combo = QComboBox()
        self.guild_combo.currentIndexChanged.connect(self._guild_changed)
        lay.addWidget(self.guild_combo)
        ch_head = QHBoxLayout()
        ch_head.addWidget(label("Sprachkanal", "Hint"))
        ch_head.addStretch()
        self.refresh_btn = tool_button("refresh", "Kanäle neu laden", 16)
        self.refresh_btn.clicked.connect(self.refresh_clicked)
        ch_head.addWidget(self.refresh_btn)
        lay.addLayout(ch_head)
        self.channel_combo = QComboBox()
        lay.addWidget(self.channel_combo)

        btns = QHBoxLayout()
        self.join_btn = QPushButton(" Beitreten")
        self.join_btn.setIcon(icon("headset"))
        self.join_btn.clicked.connect(self._join)
        self.leave_btn = QPushButton(" Verlassen")
        self.leave_btn.setIcon(icon("logout"))
        self.leave_btn.clicked.connect(self.leave_clicked)
        btns.addWidget(self.join_btn)
        btns.addWidget(self.leave_btn)
        lay.addLayout(btns)

        self.voice_label = label("Nicht in einem Sprachkanal", "Muted")
        self.voice_label.setWordWrap(True)
        lay.addWidget(self.voice_label)
        self.hint = label("", "Hint")
        self.hint.setWordWrap(True)
        lay.addWidget(self.hint)
        lay.addStretch()
        self.ffmpeg_label = label("", "Hint")
        self.ffmpeg_label.setWordWrap(True)
        lay.addWidget(self.ffmpeg_label)

        self._bot_state = "offline"
        self._suppress = False
        self._is_admin = True
        self.set_bot_state("engine")
        self.set_voice(None, None, "disconnected")

    # ------------------------------------------------------------ Anzeige
    def set_bot_state(self, state: str, user: str | None = None, error: str | None = None) -> None:
        key = (state, user, error)
        if getattr(self, "_bot_key", None) == key:
            return
        self._bot_key = key
        self._bot_state = state
        text, color = self.STATE_TEXT.get(state, (state, theme.MUTED))
        self.status_text.setText(text)
        self.dot.setStyleSheet(f"background: {color}; border-radius: 5px;")
        self.user_label.setText(f"Angemeldet als {user}" if user and state == "online" else (error or ""))
        self.user_label.setObjectName("Error" if state == "error" else "Muted")
        self.user_label.style().unpolish(self.user_label)
        self.user_label.style().polish(self.user_label)
        online = state in ("online", "reconnecting")
        self.connect_btn.setText("Bot trennen" if online else ("Verbinde …" if state == "connecting" else "Bot verbinden"))
        self.connect_btn.setObjectName("" if online else "Primary")
        self.connect_btn.style().unpolish(self.connect_btn)
        self.connect_btn.style().polish(self.connect_btn)
        self.connect_btn.setEnabled(state not in ("connecting", "engine") and self._is_admin)
        self.connect_btn.setToolTip("" if self._is_admin else "Nur Administratoren können den Bot verbinden/trennen.")
        for w in (self.guild_combo, self.channel_combo, self.join_btn, self.refresh_btn):
            w.setEnabled(online)
        if not online:
            self.leave_btn.setEnabled(False)

    def set_voice(self, guild: dict | None, channel: dict | None, state: str) -> None:
        key = (str(guild), str(channel), state, self._bot_state)
        if getattr(self, "_voice_key", None) == key:
            return
        self._voice_key = key
        if state == "connected" and channel:
            self.voice_label.setText(f"🔊  {channel['name']}  ·  {guild['name'] if guild else ''}")
            self.voice_label.setStyleSheet(f"color: {theme.SUCCESS};")
        elif state in ("connecting", "reconnecting"):
            self.voice_label.setText("Verbinde mit Sprachkanal …" if state == "connecting"
                                     else "Sprachverbindung unterbrochen – verbinde neu …")
            self.voice_label.setStyleSheet(f"color: {theme.WARNING};")
        else:
            self.voice_label.setText("Nicht in einem Sprachkanal")
            self.voice_label.setStyleSheet("")
        self.leave_btn.setEnabled(state in ("connected", "reconnecting", "connecting"))

    def set_guilds(self, guilds: list[dict], select_id: str | None) -> None:
        self._suppress = True
        self.guild_combo.clear()
        for g in guilds:
            self.guild_combo.addItem(g["name"], g["id"])
        idx = self.guild_combo.findData(select_id) if select_id else -1
        self.guild_combo.setCurrentIndex(idx if idx >= 0 else (0 if guilds else -1))
        self._suppress = False
        if not guilds:
            self.hint.setText("Der Bot ist noch auf keinem Server. Lade ihn über den Einladungslink in den "
                              "Einstellungen ein.")
        else:
            self.hint.setText("")
        if self.guild_combo.currentData():
            self.guild_selected.emit(self.guild_combo.currentData())

    def set_channels(self, channels: list[dict], select_id: str | None) -> None:
        self.channel_combo.clear()
        model = self.channel_combo.model()
        first_ok = -1
        for ch in channels:
            name = ch["name"] + (f"   ({ch['category']})" if ch.get("category") else "")
            if ch.get("members"):
                name += f"  · {ch['members']} 👤"
            self.channel_combo.addItem(name, ch["id"])
            i = self.channel_combo.count() - 1
            if not ch.get("can_join", True):
                item = model.item(i)
                item.setEnabled(False)
                reason = ("Fehlende Berechtigungen: " + ", ".join(ch["missing_permissions"])
                          if ch.get("missing_permissions") else "Kanal ist voll")
                item.setToolTip(reason)
                self.channel_combo.setItemText(i, name + "  ⛔")
            else:
                if ch.get("warnings"):
                    model.item(i).setToolTip("Hinweis: Es fehlt " + ", ".join(ch["warnings"]) +
                                             " – bei Push-to-Talk-Pflicht ist der Bot nicht hörbar.")
                    self.channel_combo.setItemText(i, name + "  ⚠")
                if first_ok < 0:
                    first_ok = i
        idx = self.channel_combo.findData(select_id) if select_id else -1
        if idx < 0 or not model.item(idx).isEnabled():
            idx = first_ok
        self.channel_combo.setCurrentIndex(idx)
        blocked = [c for c in channels if not c.get("can_join", True)]
        if not channels:
            self.hint.setText("Auf diesem Server gibt es keine Sprachkanäle.")
        elif blocked and first_ok < 0:
            self.hint.setText("Der Bot kann keinem Kanal beitreten. Benötigt: View Channel, Connect, Speak.")
        else:
            self.hint.setText("")

    def set_session(self, server: str, username: str, role: str, conn_state: str, clients: int) -> None:
        role_txt = "Administrator" if role == "admin" else "Benutzer"
        state_txt = {"connected": f"verbunden · {clients} Client(s) online", "reconnecting": "Verbindung unterbrochen – "
                     "verbinde neu …", "connecting": "verbinde …", "offline": "getrennt"}.get(conn_state, conn_state)
        color = theme.SUCCESS if conn_state == "connected" else theme.WARNING
        self.session_label.setText(f"Server <b>{server}</b> · {username} ({role_txt})<br>"
                                   f"<span style='color:{color}'>{state_txt}</span>")
        self.users_btn.setVisible(role == "admin")

    def set_admin(self, is_admin: bool) -> None:
        if is_admin != self._is_admin:
            self._is_admin = is_admin
            self._bot_key = None
            self.set_bot_state(self._bot_state)

    def set_ffmpeg(self, ok: bool) -> None:
        self.ffmpeg_label.setText("" if ok else "⚠ FFmpeg nicht gefunden – Wiedergabe nicht möglich. "
                                                "Siehe Einstellungen.")
        self.ffmpeg_label.setStyleSheet("" if ok else f"color: {theme.WARNING};")

    # ----------------------------------------------------------- Eingaben
    def _connect_toggle(self):
        if self._bot_state in ("online", "reconnecting"):
            self.disconnect_clicked.emit()
        else:
            self.connect_clicked.emit()

    def _guild_changed(self, _i):
        if not self._suppress and self.guild_combo.currentData():
            self.guild_selected.emit(self.guild_combo.currentData())

    def _join(self):
        gid, cid = self.guild_combo.currentData(), self.channel_combo.currentData()
        if gid and cid:
            self.join_clicked.emit(gid, cid)

    def selected_ids(self) -> tuple[str | None, str | None]:
        return self.guild_combo.currentData(), self.channel_combo.currentData()
