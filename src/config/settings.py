"""Zentrale Pfade und Laufzeitkonfiguration.

Alle Daten (Datenbank, Logs, Thumbnails) liegen im Projektverzeichnis, damit das
komplette Projekt unter ``D:\\Banger Songs Player`` bleibt. Über die Umgebungs-
variable ``BSP_DATA_DIR`` kann der Datenordner verschoben werden.

Das Discord-Bot-Token wird hier bewusst NICHT verwaltet, siehe ``secrets.py``.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
APP_NAME = "Banger Songs Player"
APP_ID = "BangerSongsPlayer"
APP_VERSION = "1.0.0"
USER_AGENT = f"{APP_ID}/{APP_VERSION}"


def load_dotenv(path: Path | None = None, override: bool = False) -> None:
    """Minimaler .env-Parser (KEY=VALUE, # Kommentare), ohne Zusatzabhängigkeit."""
    path = path or PROJECT_ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not key:
            continue
        if override or key not in os.environ:
            os.environ[key] = value


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "ja", "on"}


@dataclass(frozen=True)
class Paths:
    root: Path
    data: Path
    database: Path
    logs: Path
    thumbnails: Path

    def ensure(self) -> "Paths":
        for p in (self.data, self.logs, self.thumbnails):
            p.mkdir(parents=True, exist_ok=True)
        return self


def get_paths() -> Paths:
    data = Path(os.environ.get("BSP_DATA_DIR") or PROJECT_ROOT / "data")
    return Paths(
        root=PROJECT_ROOT,
        data=data,
        database=data / "library.db",
        logs=PROJECT_ROOT / "logs",
        thumbnails=data / "thumbnails",
    )


@dataclass(frozen=True)
class RuntimeConfig:
    ffmpeg: str | None
    ffprobe: str | None
    allow_private_urls: bool

    @property
    def ffmpeg_available(self) -> bool:
        return bool(self.ffmpeg)


def _locate_tool(name: str, explicit: str | None) -> str | None:
    """Findet ffmpeg/ffprobe: explizite Angabe > ./tools/ffmpeg/bin > PATH."""
    candidates: list[str] = []
    if explicit:
        p = Path(explicit)
        if p.is_dir():
            candidates.append(str(p / name))
            candidates.append(str(p / f"{name}.exe"))
        else:
            if name == "ffprobe" and p.stem.lower() == "ffmpeg":
                candidates.append(str(p.with_name(p.name.lower().replace("ffmpeg", "ffprobe"))))
            else:
                candidates.append(str(p))
    local_bin = PROJECT_ROOT / "tools" / "ffmpeg" / "bin"
    candidates += [str(local_bin / f"{name}.exe"), str(local_bin / name)]
    for c in candidates:
        if Path(c).is_file():
            return c
    return shutil.which(name)


def get_runtime_config() -> RuntimeConfig:
    explicit = os.environ.get("BSP_FFMPEG_PATH") or None
    return RuntimeConfig(
        ffmpeg=_locate_tool("ffmpeg", explicit),
        ffprobe=_locate_tool("ffprobe", explicit),
        allow_private_urls=_env_flag("BSP_ALLOW_PRIVATE_URLS", False),
    )


# --------------------------------------------------------------------------- Songs-Ordner / DM-Downloader
def get_songs_dir() -> Path:
    """Zentrales Songsverzeichnis (Standard: <Projekt>\\songs, überschreibbar mit BSP_SONGS_DIR)."""
    return Path(os.environ.get("BSP_SONGS_DIR") or PROJECT_ROOT / "songs")


@dataclass(frozen=True)
class DmDownloadConfig:
    songs_dir: Path
    allowed_user_ids: frozenset
    max_file_bytes: int
    max_concurrent: int
    timeout: float

    @property
    def enabled(self) -> bool:
        return bool(self.allowed_user_ids)


def _read_env_file(path: Path) -> dict:
    values: dict = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def parse_user_ids(raw: str) -> frozenset:
    ids = set()
    for part in raw.replace(";", ",").replace(" ", ",").split(","):
        part = part.strip()
        if part.isdigit() and 15 <= len(part) <= 21:   # Discord-Snowflakes
            ids.add(int(part))
    return frozenset(ids)


def get_dm_config() -> DmDownloadConfig:
    """Liest die DM-Downloader-Konfiguration bei jedem Aufruf neu (auch aus der .env), damit Änderungen an der
    Allowlist ohne Neustart greifen."""
    env = dict(os.environ)
    env.update(_read_env_file(PROJECT_ROOT / ".env"))

    def number(key: str, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(env.get(key) or default)))
        except ValueError:
            return default

    return DmDownloadConfig(
        songs_dir=Path(env.get("BSP_SONGS_DIR") or PROJECT_ROOT / "songs"),
        allowed_user_ids=parse_user_ids(env.get("BSP_DM_ALLOWED_USER_IDS", "")),
        max_file_bytes=int(number("BSP_DM_MAX_FILE_MB", 100, 1, 500) * 1024 * 1024),
        max_concurrent=int(number("BSP_DM_MAX_CONCURRENT", 2, 1, 8)),
        timeout=number("BSP_DM_DOWNLOAD_TIMEOUT", 300, 10, 3600),
    )
