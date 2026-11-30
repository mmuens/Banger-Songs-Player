"""SQLite-Zugriff für Bibliothek, Wiedergabelisten und Einstellungen.

Die Datenbank wird beim ersten Zugriff automatisch angelegt und über
``PRAGMA user_version`` versioniert, damit spätere Schemaänderungen als
Migration ergänzt werden können.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .models import Playlist, PlaylistEntry, Song, now_iso

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_PLAYLIST = "Meine Wiedergabeliste"

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS songs (
    id             TEXT PRIMARY KEY,
    title          TEXT NOT NULL,
    source         TEXT NOT NULL UNIQUE,
    source_type    TEXT NOT NULL,
    duration       REAL,
    added_at       TEXT NOT NULL,
    artist         TEXT,
    thumbnail_path TEXT,
    local_path     TEXT
);
CREATE TABLE IF NOT EXISTS playlists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS playlist_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    song_id     TEXT    NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_playlist ON playlist_items(playlist_id, position);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class DatabaseError(Exception):
    """Verständliche Fehlermeldung für fehlgeschlagene Datenbankoperationen."""


class LibraryDatabase:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        try:
            self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        except sqlite3.Error as exc:
            raise DatabaseError(f"Datenbank konnte nicht geöffnet werden: {exc}") from exc
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    # ------------------------------------------------------------------ intern
    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                with self._conn:
                    yield self._conn
            except sqlite3.IntegrityError:
                raise
            except sqlite3.Error as exc:
                log.exception("Datenbankfehler")
                raise DatabaseError(f"Datenbankoperation fehlgeschlagen: {exc}") from exc

    def _migrate(self) -> None:
        with self._tx() as c:
            version = c.execute("PRAGMA user_version").fetchone()[0]
            if version < 1:
                c.executescript(_SCHEMA_V1)
                c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        if not self.list_playlists():
            self.create_playlist(DEFAULT_PLAYLIST)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_song(row: sqlite3.Row) -> Song:
        return Song(
            id=row["id"],
            title=row["title"],
            source=row["source"],
            source_type=row["source_type"],
            duration=row["duration"],
            added_at=row["added_at"],
            artist=row["artist"],
            thumbnail_path=row["thumbnail_path"],
            local_path=row["local_path"],
        )

    # ------------------------------------------------------------------ Songs
    def add_song(self, song: Song) -> tuple[Song, bool]:
        """Fügt einen Song hinzu. Existiert die Quelle bereits, wird der vorhandene
        Song zurückgegeben. Rückgabe: (song, neu_angelegt)."""
        existing = self.get_song_by_source(song.source)
        if existing:
            return existing, False
        with self._tx() as c:
            c.execute(
                "INSERT INTO songs (id,title,source,source_type,duration,added_at,artist,thumbnail_path,local_path)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (song.id, song.title, song.source, song.source_type, song.duration, song.added_at,
                 song.artist, song.thumbnail_path, song.local_path),
            )
        return song, True

    def update_song(self, song: Song) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE songs SET title=?, duration=?, artist=?, thumbnail_path=?, local_path=? WHERE id=?",
                (song.title, song.duration, song.artist, song.thumbnail_path, song.local_path, song.id),
            )

    def set_duration(self, song_id: str, duration: float) -> None:
        with self._tx() as c:
            c.execute("UPDATE songs SET duration=? WHERE id=? AND (duration IS NULL OR duration<=0)",
                      (duration, song_id))

    def delete_song(self, song_id: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM songs WHERE id=?", (song_id,))

    def get_song(self, song_id: str) -> Song | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM songs WHERE id=?", (song_id,)).fetchone()
        return self._row_to_song(row) if row else None

    def get_song_by_source(self, source: str) -> Song | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM songs WHERE source=?", (source,)).fetchone()
        return self._row_to_song(row) if row else None

    def list_songs(self, search: str | None = None) -> list[Song]:
        sql = "SELECT * FROM songs"
        params: tuple = ()
        if search:
            sql += " WHERE title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\' OR source LIKE ? ESCAPE '\\'"
            esc = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{esc}%"
            params = (like, like, like)
        sql += " ORDER BY added_at DESC, title COLLATE NOCASE"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_song(r) for r in rows]

    # -------------------------------------------------------------- Playlists
    def list_playlists(self) -> list[Playlist]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM playlists ORDER BY id").fetchall()
        return [Playlist(id=r["id"], name=r["name"], created_at=r["created_at"]) for r in rows]

    def create_playlist(self, name: str) -> Playlist:
        name = name.strip() or DEFAULT_PLAYLIST
        with self._tx() as c:
            cur = c.execute("INSERT INTO playlists (name, created_at) VALUES (?,?)", (name, now_iso()))
            pid = cur.lastrowid
        return Playlist(id=pid, name=name, created_at=now_iso())

    def rename_playlist(self, playlist_id: int, name: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE playlists SET name=? WHERE id=?", (name.strip(), playlist_id))

    def delete_playlist(self, playlist_id: int) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM playlists WHERE id=?", (playlist_id,))
        if not self.list_playlists():
            self.create_playlist(DEFAULT_PLAYLIST)

    def get_entries(self, playlist_id: int) -> list[PlaylistEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT pi.id AS entry_id, pi.position AS position, s.* FROM playlist_items pi"
                " JOIN songs s ON s.id = pi.song_id WHERE pi.playlist_id=? ORDER BY pi.position, pi.id",
                (playlist_id,),
            ).fetchall()
        return [PlaylistEntry(entry_id=r["entry_id"], position=r["position"], song=self._row_to_song(r)) for r in rows]

    def add_to_playlist(self, playlist_id: int, song_ids: list[str], at: int | None = None) -> list[int]:
        with self._tx() as c:
            count = c.execute("SELECT COUNT(*) FROM playlist_items WHERE playlist_id=?", (playlist_id,)).fetchone()[0]
            if at is None or at < 0 or at > count:
                at = count
            c.execute("UPDATE playlist_items SET position = position + ? WHERE playlist_id=? AND position >= ?",
                      (len(song_ids), playlist_id, at))
            ids = []
            for offset, sid in enumerate(song_ids):
                cur = c.execute("INSERT INTO playlist_items (playlist_id, song_id, position) VALUES (?,?,?)",
                                (playlist_id, sid, at + offset))
                ids.append(cur.lastrowid)
        self._normalize(playlist_id)
        return ids

    def remove_entries(self, entry_ids: list[int]) -> None:
        if not entry_ids:
            return
        with self._tx() as c:
            pids = {r[0] for r in c.execute(
                f"SELECT DISTINCT playlist_id FROM playlist_items WHERE id IN ({','.join('?' * len(entry_ids))})",
                entry_ids)}
            c.executemany("DELETE FROM playlist_items WHERE id=?", [(e,) for e in entry_ids])
        for pid in pids:
            self._normalize(pid)

    def clear_playlist(self, playlist_id: int) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM playlist_items WHERE playlist_id=?", (playlist_id,))

    def reorder(self, playlist_id: int, entry_ids_in_order: list[int]) -> None:
        """Setzt die Reihenfolge anhand der übergebenen Eintrags-IDs."""
        existing = [e.entry_id for e in self.get_entries(playlist_id)]
        if sorted(existing) != sorted(entry_ids_in_order):
            raise DatabaseError("Reihenfolge passt nicht zur Wiedergabeliste")
        with self._tx() as c:
            c.executemany("UPDATE playlist_items SET position=? WHERE id=?",
                          [(i, eid) for i, eid in enumerate(entry_ids_in_order)])

    def move_entry(self, playlist_id: int, entry_id: int, new_index: int) -> None:
        order = [e.entry_id for e in self.get_entries(playlist_id)]
        if entry_id not in order:
            return
        order.remove(entry_id)
        new_index = max(0, min(new_index, len(order)))
        order.insert(new_index, entry_id)
        self.reorder(playlist_id, order)

    def _normalize(self, playlist_id: int) -> None:
        with self._tx() as c:
            rows = c.execute("SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY position, id",
                             (playlist_id,)).fetchall()
            c.executemany("UPDATE playlist_items SET position=? WHERE id=?",
                          [(i, r[0]) for i, r in enumerate(rows)])

    # --------------------------------------------------------------- Settings
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value) -> None:
        if "token" in key.lower():
            raise DatabaseError("Zugangsdaten dürfen nicht in der Datenbank gespeichert werden")
        with self._tx() as c:
            c.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, None if value is None else str(value)))
