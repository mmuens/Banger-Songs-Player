"""Sicherung von Datenbank, Mediendateien und Konfiguration: ``python -m src.server.backup``.

* Datenbank: konsistente Online-Sicherung über die SQLite-Backup-API (auch bei laufendem Server).
* Mediendateien: inkrementell – nur neue/geänderte Dateien werden kopiert (Spiegel unter ``songs``).
* Konfiguration: ``.env`` wird nur mit ``--include-secrets`` gesichert, weil sie das Bot-Token enthalten kann.
* Alte Datenbank-Sicherungen über ``--keep`` hinaus werden entfernt (Mediendateien-Spiegel bleibt).

Wiederherstellung: siehe README, Abschnitt „Backup und Wiederherstellung“.
"""
from __future__ import annotations

import argparse
import logging
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from ..config.settings import PROJECT_ROOT, get_paths, get_songs_dir, load_dotenv
from ..library.database import backup_database

log = logging.getLogger("backup")


def run_backup(target: Path, *, db_path: Path, songs_dir: Path, thumbnails: Path | None = None,
               include_secrets: bool = False, keep: int = 14) -> dict:
    target.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    report = {"database": None, "copied": 0, "skipped": 0, "removed_old": 0}
    if db_path.is_file():
        src = sqlite3.connect(str(db_path))
        try:
            dest = backup_database(src, target / "database" / f"library-{stamp}.db")
        finally:
            src.close()
        check = sqlite3.connect(str(dest))
        try:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Integritätsprüfung der Sicherung fehlgeschlagen")
        finally:
            check.close()
        report["database"] = str(dest)
        olds = sorted((target / "database").glob("library-*.db"))
        for old in olds[:-keep] if keep > 0 else []:
            old.unlink()
            report["removed_old"] += 1
    for folder, name in ((songs_dir, "songs"), (thumbnails, "thumbnails")):
        if not folder or not folder.is_dir():
            continue
        mirror = target / name
        mirror.mkdir(parents=True, exist_ok=True)
        for f in folder.iterdir():
            if not f.is_file() or f.name.startswith(".") or f.name.endswith(".part"):
                continue
            dst = mirror / f.name
            st = f.stat()
            if dst.exists() and dst.stat().st_size == st.st_size and int(dst.stat().st_mtime) >= int(st.st_mtime):
                report["skipped"] += 1
                continue
            shutil.copy2(f, dst)
            report["copied"] += 1
    conf = target / "config"
    conf.mkdir(exist_ok=True)
    for name in (".env.example", "requirements.txt"):
        if (PROJECT_ROOT / name).is_file():
            shutil.copy2(PROJECT_ROOT / name, conf / name)
    if include_secrets and (PROJECT_ROOT / ".env").is_file():
        shutil.copy2(PROJECT_ROOT / ".env", conf / ".env")
    return report


def main() -> None:
    load_dotenv()
    import os
    parser = argparse.ArgumentParser(description="Banger Songs Player – Sicherung")
    parser.add_argument("--target", default=os.environ.get("BSP_BACKUP_DIR") or str(PROJECT_ROOT / "backups"),
                        help="Zielordner (Standard: BSP_BACKUP_DIR oder <Projekt>\\backups)")
    parser.add_argument("--keep", type=int, default=int(os.environ.get("BSP_BACKUP_KEEP") or 14),
                        help="Anzahl aufbewahrter Datenbank-Sicherungen")
    parser.add_argument("--include-secrets", action="store_true", help=".env (mit Bot-Token) mitsichern")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    paths = get_paths()
    try:
        report = run_backup(Path(args.target), db_path=paths.database, songs_dir=get_songs_dir(),
                            thumbnails=paths.thumbnails, include_secrets=args.include_secrets, keep=args.keep)
    except Exception as exc:
        log.error("Sicherung fehlgeschlagen: %s", exc)
        sys.exit(1)
    log.info("Sicherung fertig: Datenbank %s, %d Datei(en) kopiert, %d unverändert, %d alte DB-Sicherung(en) entfernt.",
             report["database"], report["copied"], report["skipped"], report["removed_old"])


if __name__ == "__main__":
    main()
