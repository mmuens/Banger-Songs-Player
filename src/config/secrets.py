"""Sichere Ablage des Discord-Bot-Tokens.

Reihenfolge beim Lesen:
1. Umgebungsvariable ``DISCORD_BOT_TOKEN`` (auch aus der lokalen ``.env``-Datei).
2. Windows-Anmeldeinformationsverwaltung über ``keyring`` (falls installiert).

Das Token wird nie in der Datenbank, im Quellcode oder in Logs gespeichert.
Für Logs gibt es zusätzlich :class:`RedactingFilter`, der tokenähnliche
Zeichenketten maskiert, falls sie versehentlich in einer Meldung landen.
"""
from __future__ import annotations

import logging
import os
import re

from .settings import APP_ID, PROJECT_ROOT

ENV_KEY = "DISCORD_BOT_TOKEN"
KEYRING_SERVICE = APP_ID
KEYRING_USER = "discord_bot_token"

# Discord-Tokens: base64(user_id).timestamp.hmac
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_\-]{23,28}\.[A-Za-z0-9_\-]{6,7}\.[A-Za-z0-9_\-]{27,}")
_redact_extra: set[str] = set()


def _keyring():
    try:
        import keyring  # type: ignore

        return keyring
    except Exception:  # pragma: no cover - optional dependency
        return None


def keyring_available() -> bool:
    kr = _keyring()
    if kr is None:
        return False
    try:
        backend = kr.get_keyring()
        return "fail" not in type(backend).__module__.lower()
    except Exception:
        return False


def looks_like_token(value: str) -> bool:
    return bool(TOKEN_PATTERN.fullmatch(value.strip()))


def get_token() -> str | None:
    token = os.environ.get(ENV_KEY, "").strip()
    if token:
        register_secret(token)
        return token
    kr = _keyring()
    if kr is not None:
        try:
            token = (kr.get_password(KEYRING_SERVICE, KEYRING_USER) or "").strip()
        except Exception:
            token = ""
        if token:
            register_secret(token)
            return token
    return None


def token_source() -> str:
    if os.environ.get(ENV_KEY, "").strip():
        return "Umgebungsvariable / .env"
    kr = _keyring()
    if kr is not None:
        try:
            if kr.get_password(KEYRING_SERVICE, KEYRING_USER):
                return "Windows-Anmeldeinformationsverwaltung"
        except Exception:
            pass
    return "nicht hinterlegt"


def save_token(token: str) -> str:
    """Speichert das Token. Gibt den Speicherort als Text zurück."""
    token = token.strip()
    if not token:
        raise ValueError("Leeres Token")
    register_secret(token)
    if keyring_available():
        _keyring().set_password(KEYRING_SERVICE, KEYRING_USER, token)
        # Falls ein altes Token aus der .env aktiv ist, für diese Sitzung ersetzen
        if os.environ.get(ENV_KEY):
            os.environ[ENV_KEY] = token
        return "Windows-Anmeldeinformationsverwaltung"
    _write_env_token(token)
    os.environ[ENV_KEY] = token
    return ".env-Datei im Projektordner"


def delete_token() -> None:
    kr = _keyring()
    if kr is not None:
        try:
            kr.delete_password(KEYRING_SERVICE, KEYRING_USER)
        except Exception:
            pass
    os.environ.pop(ENV_KEY, None)
    env = PROJECT_ROOT / ".env"
    if env.is_file():
        lines = [l for l in env.read_text(encoding="utf-8").splitlines() if not l.strip().startswith(ENV_KEY + "=")]
        env.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _write_env_token(token: str) -> None:
    env = PROJECT_ROOT / ".env"
    lines: list[str] = []
    if env.is_file():
        lines = [l for l in env.read_text(encoding="utf-8").splitlines() if not l.strip().startswith(ENV_KEY + "=")]
    lines.append(f"{ENV_KEY}={token}")
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(env, 0o600)
    except OSError:
        pass


def register_secret(value: str) -> None:
    if value:
        _redact_extra.add(value)


def redact(text: str) -> str:
    for secret in _redact_extra:
        if secret and secret in text:
            text = text.replace(secret, "***")
    return TOKEN_PATTERN.sub("***TOKEN***", text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        cleaned = redact(msg)
        if cleaned != msg:
            record.msg = cleaned
            record.args = ()
        return True
