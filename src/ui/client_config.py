"""Lokale Einstellungen des Desktop-Clients (nicht maßgeblich für Songs/Playlists – die liegen am Server)."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass

from ..config.settings import APP_ID, DEFAULT_SERVER_PORT, get_paths

log = logging.getLogger(__name__)
MODE_HOST = "host"       # Dieser PC betreibt den Server (und damit den Discord-Bot)
MODE_REMOTE = "remote"   # Mit dem Server auf einem anderen PC verbinden


@dataclass
class ClientSettings:
    mode: str = MODE_HOST
    server_url: str = f"http://127.0.0.1:{DEFAULT_SERVER_PORT}"
    username: str = ""
    remember: bool = True
    view_playlist_id: int | None = None
    window_geometry: str | None = None

    @property
    def effective_url(self) -> str:
        return f"http://127.0.0.1:{DEFAULT_SERVER_PORT}" if self.mode == MODE_HOST else normalize_server_url(self.server_url)


def normalize_server_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    scheme, rest = url.split("://", 1)
    host = rest.split("/", 1)[0]
    if ":" not in host.split("]")[-1]:
        host = f"{host}:{DEFAULT_SERVER_PORT}"
    return f"{scheme.lower()}://{host}"


def _path():
    return get_paths().data / "client.json"


def load_settings() -> ClientSettings:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        known = {k: v for k, v in data.items() if k in ClientSettings.__dataclass_fields__}
        return ClientSettings(**known)
    except (OSError, ValueError, TypeError):
        return ClientSettings()


def save_settings(s: ClientSettings) -> None:
    try:
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(asdict(s), indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("Client-Einstellungen nicht gespeichert: %s", exc)


# --- Sitzungs-Token des Clients (kein Discord-Token!) in der Windows-Anmeldeinformationsverwaltung
def _keyring():
    try:
        import keyring
        return keyring
    except Exception:
        return None


def load_session(url: str, username: str) -> str | None:
    kr = _keyring()
    if not kr or not url or not username:
        return None
    try:
        return kr.get_password(APP_ID, f"session:{url}:{username.lower()}")
    except Exception:
        return None


def save_session(url: str, username: str, token: str) -> None:
    kr = _keyring()
    if kr and url and username:
        try:
            kr.set_password(APP_ID, f"session:{url}:{username.lower()}", token)
        except Exception as exc:
            log.warning("Anmeldung konnte nicht gespeichert werden: %s", exc)


def forget_session(url: str, username: str) -> None:
    kr = _keyring()
    if kr and url and username:
        try:
            kr.delete_password(APP_ID, f"session:{url}:{username.lower()}")
        except Exception:
            pass
