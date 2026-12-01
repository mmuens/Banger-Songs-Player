"""SQLite-Zugriff für Bibliothek, Wiedergabelisten, Benutzer und Einstellungen.

Seit Version 2 ist diese Datenbank die zentrale, maßgebliche Datenquelle des Servers. Nur der
Server-Prozess öffnet sie; Clients greifen ausschließlich über die API zu. Alle Schreibzugriffe
laufen über Transaktionen und eine prozessweite Sperre.

Schema-Versionen (``PRAGMA user_version``):
  1 – Songs, Wiedergabelisten, Einstellungen
  2 – Medien-Metadaten (gespeicherter/originaler Dateiname, Format, Größe, Prüfsumme, Upload),
      Playlist-Revision/Änderungsdatum/Beschreibung, Benutzer und Sitzungen.
Vor jeder Schema-Umstellung einer bestehenden Datenbank wird automatisch eine Sicherung angelegt.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .models import Playlist, PlaylistEntry, Song, User, now_iso

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2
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

_V2_SONG_COLUMNS = [
    ("original_filename", "TEXT"), ("stored_filename", "TEXT"), ("file_format", "TEXT"),
    ("file_size", "INTEGER"), ("content_hash", "TEXT"), ("uploaded_at", "TEXT"), ("uploaded_by", "TEXT"),
    ("album", "TEXT"), ("missing", "INTEGER NOT NULL DEFAULT 0"),
]
_V2_PLAYLIST_COLUMNS = [("updated_at", "TEXT"), ("description", "TEXT"), ("revision", "INTEGER NOT NULL DEFAULT 0")]
_SCHEMA_V2_TABLES = """
CREATE INDEX IF NOT EXISTS idx_songs_hash ON songs(content_hash);
CREATE UNIQUE INDEX IF NOT EXISTS idx_songs_stored ON songs(stored_filename) WHERE stored_filename IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_songs_title ON songs(title COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_items_song ON playlist_items(song_id);
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('admin', 'user')),
    created_at    TEXT NOT NULL,
    disabled      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    last_seen   TEXT,
    client_name TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
"""

_SONG_COLUMNS = ("id", "title", "source", "source_type", "duration", "added_at", "artist", "thumbnail_path",
                 "local_path", "original_filename", "stored_filename", "file_format", "file_size", "content_hash",
                 "uploaded_at", "uploaded_by", "album", "missing")


class DatabaseError(Exception):
    """Verständliche Fehlermeldung für fehlgeschlagene Datenbankoperationen."""


class ConflictError(DatabaseError):
    """Gleichzeitige Änderung: Die Revision des Clients ist veraltet."""


def backup_database(conn: sqlite3.Connection, target: Path) -> Path:
    """Konsistente Online-Sicherung (auch während die Datenbank geöffnet ist)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    dest = sqlite3.connect(str(target))
    try:
        conn.backup(dest)
    finally:
        dest.close()
    return target


class LibraryDatabase:
    def __init__(self, path: Path | str, backup_dir: Path | None = None):
        self.path = Path(path)
        self.memory = str(path) == ":memory:"
        self.backup_dir = backup_dir or (self.path.parent / "backups")
        self.last_backup: Path | None = None
        if not self.memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        try:
            self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        except sqlite3.Error as exc:
            raise DatabaseError(f"Datenbank konnte nicht geöffnet werden: {exc}") from exc
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if not self.memory:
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

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Öffentliche Transaktion für mehrstufige Änderungen (alles oder nichts)."""
        with self._tx() as c:
            yield c

    def backup(self, label: str = "manual") -> Path | None:
        if self.memory:
            return None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self.backup_dir / f"library-{stamp}-{label}.db"
        n = 1
        while target.exists():
            target = self.backup_dir / f"library-{stamp}-{label}-{n}.db"
            n += 1
        with self._lock:
            backup_database(self._conn, target)
        self.last_backup = target
        log.info("Datenbank gesichert: %s", target)
        return target

    def schema_version(self) -> int:
        with self._lock:
            return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def _columns(self, table: str) -> set[str]:
        return {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self) -> None:
        version = self.schema_version()
        if version >= SCHEMA_VERSION:
            pass
        else:
            has_data = False
            if version >= 1:
                with self._lock:
                    has_data = self._conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0] > 0 or \
                        self._conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0] > 0
            if has_data:
                # Sicherung VOR der Umstellung; schlägt sie fehl, wird nicht migriert
                try:
                    self.backup(f"vor-schema-v{SCHEMA_VERSION}")
                except (sqlite3.Error, OSError) as exc:
                    raise DatabaseError(f"Sicherung vor der Migration fehlgeschlagen, Migration abgebrochen: {exc}")
            try:
                with self._tx() as c:
                    if version < 1:
                        c.executescript(_SCHEMA_V1)
                    # executescript beendet offene Transaktionen; danach alles in einer Transaktion
                with self._tx() as c:
                    cols = self._columns("songs")
                    for name, decl in _V2_SONG_COLUMNS:
                        if name not in cols:
                            c.execute(f"ALTER TABLE songs ADD COLUMN {name} {decl}")
                    pcols = self._columns("playlists")
                    for name, decl in _V2_PLAYLIST_COLUMNS:
                        if name not in pcols:
                            c.execute(f"ALTER TABLE playlists ADD COLUMN {name} {decl}")
                    for stmt in _SCHEMA_V2_TABLES.split(";"):
                        if stmt.strip():
                            c.execute(stmt)
                    c.execute("UPDATE playlists SET updated_at = COALESCE(updated_at, created_at)")
                    c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            except sqlite3.Error as exc:
                raise DatabaseError(f"Datenbank-Migration fehlgeschlagen (Sicherung: {self.last_backup}): {exc}")
            log.info("Datenbankschema auf Version %d aktualisiert", SCHEMA_VERSION)
        if not self.list_playlists():
            self.create_playlist(DEFAULT_PLAYLIST)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_song(row: sqlite3.Row) -> Song:
        keys = row.keys()
        data = {k: row[k] for k in _SONG_COLUMNS if k in keys}
        data["missing"] = bool(data.get("missing") or 0)
        return Song(**data)

    # ------------------------------------------------------------------ Songs
    def add_song(self, song: Song) -> tuple[Song, bool]:
        """Fügt einen Song hinzu. Existiert die Quelle bereits, wird der vorhandene
        Song zurückgegeben. Rückgabe: (song, neu_angelegt)."""
        existing = self.get_song_by_source(song.source)
        if existing:
            return existing, False
        d = song.to_dict()
        d["missing"] = 1 if song.missing else 0
        with self._tx() as c:
            c.execute(f"INSERT INTO songs ({','.join(_SONG_COLUMNS)}) VALUES ({','.join('?' * len(_SONG_COLUMNS))})",
                      tuple(d[k] for k in _SONG_COLUMNS))
        return song, True

    def update_song(self, song: Song) -> None:
        d = song.to_dict()
        d["missing"] = 1 if song.missing else 0
        cols = [k for k in _SONG_COLUMNS if k not in ("id", "added_at")]
        with self._tx() as c:
            c.execute(f"UPDATE songs SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                      tuple(d[k] for k in cols) + (song.id,))

    def set_duration(self, song_id: str, duration: float) -> None:
        with self._tx() as c:
            c.execute("UPDATE songs SET duration=? WHERE id=? AND (duration IS NULL OR duration<=0)",
                      (duration, song_id))

    def delete_song(self, song_id: str) -> list[int]:
        """Löscht einen Song. Gibt die IDs der betroffenen Wiedergabelisten zurück."""
        with self._tx() as c:
            pids = [r[0] for r in c.execute("SELECT DISTINCT playlist_id FROM playlist_items WHERE song_id=?",
                                            (song_id,))]
            c.execute("DELETE FROM songs WHERE id=?", (song_id,))
            for pid in pids:
                self._renumber(c, pid)
                self._bump(c, pid)
        return pids

    def get_song(self, song_id: str) -> Song | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM songs WHERE id=?", (song_id,)).fetchone()
        return self._row_to_song(row) if row else None

    def get_song_by_source(self, source: str) -> Song | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM songs WHERE source=?", (source,)).fetchone()
        return self._row_to_song(row) if row else None

    def get_song_by_hash(self, content_hash: str) -> Song | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM songs WHERE content_hash=? ORDER BY added_at LIMIT 1",
                                     (content_hash,)).fetchone()
        return self._row_to_song(row) if row else None

    def get_song_by_stored(self, stored_filename: str) -> Song | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM songs WHERE stored_filename=?", (stored_filename,)).fetchone()
        return self._row_to_song(row) if row else None

    def list_songs(self, search: str | None = None) -> list[Song]:
        sql = "SELECT * FROM songs"
        params: tuple = ()
        if search:
            sql += (" WHERE title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\' OR album LIKE ? ESCAPE '\\'"
                    " OR original_filename LIKE ? ESCAPE '\\'")
            esc = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{esc}%"
            params = (like, like, like, like)
        sql += " ORDER BY added_at DESC, title COLLATE NOCASE"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_song(r) for r in rows]

    # -------------------------------------------------------------- Playlists
    @staticmethod
    def _row_to_playlist(r: sqlite3.Row) -> Playlist:
        keys = r.keys()
        return Playlist(id=r["id"], name=r["name"], created_at=r["created_at"],
                        updated_at=r["updated_at"] if "updated_at" in keys else None,
                        description=r["description"] if "description" in keys else None,
                        revision=r["revision"] if "revision" in keys else 0)

    def list_playlists(self) -> list[Playlist]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM playlists ORDER BY id").fetchall()
        return [self._row_to_playlist(r) for r in rows]

    def get_playlist(self, playlist_id: int) -> Playlist | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM playlists WHERE id=?", (playlist_id,)).fetchone()
        return self._row_to_playlist(row) if row else None

    def create_playlist(self, name: str, description: str | None = None) -> Playlist:
        name = name.strip() or DEFAULT_PLAYLIST
        ts = now_iso()
        with self._tx() as c:
            if "updated_at" in self._columns("playlists"):
                cur = c.execute("INSERT INTO playlists (name, created_at, updated_at, description) VALUES (?,?,?,?)",
                                (name, ts, ts, description))
            else:
                cur = c.execute("INSERT INTO playlists (name, created_at) VALUES (?,?)", (name, ts))
            pid = cur.lastrowid
        return self.get_playlist(pid) or Playlist(id=pid, name=name, created_at=ts)

    def rename_playlist(self, playlist_id: int, name: str, description: str | None = None) -> None:
        with self._tx() as c:
            if description is None:
                c.execute("UPDATE playlists SET name=? WHERE id=?", (name.strip(), playlist_id))
            else:
                c.execute("UPDATE playlists SET name=?, description=? WHERE id=?",
                          (name.strip(), description, playlist_id))
            self._bump(c, playlist_id)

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

    def _bump(self, c: sqlite3.Connection, playlist_id: int) -> None:
        if "revision" in self._columns("playlists"):
            c.execute("UPDATE playlists SET revision = revision + 1, updated_at=? WHERE id=?", (now_iso(), playlist_id))

    def _check_revision(self, c: sqlite3.Connection, playlist_id: int, expected: int | None) -> None:
        row = c.execute("SELECT revision FROM playlists WHERE id=?", (playlist_id,)).fetchone()
        if row is None:
            raise DatabaseError("Die Wiedergabeliste existiert nicht (mehr).")
        if expected is not None and row[0] != expected:
            raise ConflictError("Die Wiedergabeliste wurde inzwischen von jemand anderem geändert. "
                                "Die Ansicht wurde aktualisiert – bitte erneut versuchen.")

    @staticmethod
    def _renumber(c: sqlite3.Connection, playlist_id: int) -> None:
        rows = c.execute("SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY position, id",
                         (playlist_id,)).fetchall()
        c.executemany("UPDATE playlist_items SET position=? WHERE id=?", [(i, r[0]) for i, r in enumerate(rows)])

    def add_to_playlist(self, playlist_id: int, song_ids: list[str], at: int | None = None) -> list[int]:
        with self._tx() as c:
            self._check_revision(c, playlist_id, None)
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
            self._renumber(c, playlist_id)
            self._bump(c, playlist_id)
        return ids

    def remove_entries(self, entry_ids: list[int]) -> list[int]:
        """Entfernt Einträge (idempotent). Gibt die betroffenen Playlist-IDs zurück."""
        if not entry_ids:
            return []
        with self._tx() as c:
            pids = [r[0] for r in c.execute(
                f"SELECT DISTINCT playlist_id FROM playlist_items WHERE id IN ({','.join('?' * len(entry_ids))})",
                entry_ids)]
            c.executemany("DELETE FROM playlist_items WHERE id=?", [(e,) for e in entry_ids])
            for pid in pids:
                self._renumber(c, pid)
                self._bump(c, pid)
        return pids

    def clear_playlist(self, playlist_id: int) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM playlist_items WHERE playlist_id=?", (playlist_id,))
            self._bump(c, playlist_id)

    def reorder(self, playlist_id: int, entry_ids_in_order: list[int], expected_revision: int | None = None) -> None:
        """Setzt die Reihenfolge. Mit ``expected_revision`` wird bei gleichzeitiger Änderung abgelehnt."""
        with self._tx() as c:
            self._check_revision(c, playlist_id, expected_revision)
            existing = [r[0] for r in c.execute("SELECT id FROM playlist_items WHERE playlist_id=?", (playlist_id,))]
            if sorted(existing) != sorted(entry_ids_in_order):
                raise ConflictError("Die Reihenfolge passt nicht mehr zur Wiedergabeliste (inzwischen geändert).")
            c.executemany("UPDATE playlist_items SET position=? WHERE id=?",
                          [(i, eid) for i, eid in enumerate(entry_ids_in_order)])
            self._bump(c, playlist_id)

    def move_entry(self, playlist_id: int, entry_id: int, new_index: int) -> None:
        """Verschiebt einen einzelnen Eintrag. Konfliktarm: wirkt auf den aktuellen Stand."""
        with self._tx() as c:
            self._check_revision(c, playlist_id, None)
            order = [r[0] for r in c.execute("SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY position, id",
                                             (playlist_id,))]
            if entry_id not in order:
                raise ConflictError("Der Eintrag existiert nicht mehr (inzwischen entfernt).")
            order.remove(entry_id)
            new_index = max(0, min(int(new_index), len(order)))
            order.insert(new_index, entry_id)
            c.executemany("UPDATE playlist_items SET position=? WHERE id=?", [(i, e) for i, e in enumerate(order)])
            self._bump(c, playlist_id)

    def playlists_containing(self, song_id: str) -> list[int]:
        with self._lock:
            return [r[0] for r in self._conn.execute(
                "SELECT DISTINCT playlist_id FROM playlist_items WHERE song_id=?", (song_id,))]

    # --------------------------------------------------------------- Settings
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value) -> None:
        if "token" in key.lower() or "password" in key.lower():
            raise DatabaseError("Zugangsdaten dürfen nicht in der Datenbank gespeichert werden")
        with self._tx() as c:
            c.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, None if value is None else str(value)))

    # ------------------------------------------------------------------ Users
    @staticmethod
    def _row_to_user(r: sqlite3.Row) -> User:
        return User(id=r["id"], username=r["username"], role=r["role"], created_at=r["created_at"],
                    disabled=bool(r["disabled"]))

    def count_users(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def create_user(self, username: str, password_hash: str, role: str) -> User:
        try:
            with self._tx() as c:
                cur = c.execute("INSERT INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)",
                                (username, password_hash, role, now_iso()))
                uid = cur.lastrowid
        except sqlite3.IntegrityError:
            raise DatabaseError(f"Der Benutzername „{username}“ ist bereits vergeben.")
        return self.get_user(uid)

    def get_user(self, user_id: int) -> User | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return self._row_to_user(r) if r else None

    def get_user_auth(self, username: str) -> tuple[User, str] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return (self._row_to_user(r), r["password_hash"]) if r else None

    def list_users(self) -> list[User]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM users ORDER BY username COLLATE NOCASE").fetchall()
        return [self._row_to_user(r) for r in rows]

    def update_user(self, user_id: int, *, password_hash: str | None = None, role: str | None = None,
                    disabled: bool | None = None) -> None:
        with self._tx() as c:
            if password_hash is not None:
                c.execute("UPDATE users SET password_hash=? WHERE id=?", (password_hash, user_id))
            if role is not None:
                c.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
            if disabled is not None:
                c.execute("UPDATE users SET disabled=? WHERE id=?", (1 if disabled else 0, user_id))

    def delete_user(self, user_id: int) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM users WHERE id=?", (user_id,))

    # --------------------------------------------------------------- Sessions
    def create_session(self, token_hash: str, user_id: int, expires_at: str, client_name: str | None) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO sessions (token_hash, user_id, created_at, expires_at, last_seen, client_name)"
                      " VALUES (?,?,?,?,?,?)", (token_hash, user_id, now_iso(), expires_at, now_iso(), client_name))

    def get_session(self, token_hash: str) -> tuple[User, str] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT s.expires_at AS expires_at, u.* FROM sessions s JOIN users u ON u.id = s.user_id"
                " WHERE s.token_hash=?", (token_hash,)).fetchone()
        return (self._row_to_user(r), r["expires_at"]) if r else None

    def touch_session(self, token_hash: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now_iso(), token_hash))

    def delete_session(self, token_hash: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))

    def delete_sessions_of(self, user_id: int) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))

    def purge_expired_sessions(self, now: str) -> int:
        with self._tx() as c:
            return c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,)).rowcount
