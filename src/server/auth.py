"""Benutzer, Passwörter, Sitzungen und Berechtigungen.

* Passwörter: PBKDF2-HMAC-SHA256 mit zufälligem Salt (Standardbibliothek), nie im Klartext.
* Sitzungen: zufälliges Token für den Client; in der Datenbank liegt nur dessen SHA-256-Hash.
* Rollen: ``admin`` (alles) und ``user`` (Wiedergabe, Ansehen, je nach Konfiguration Bearbeiten/Hochladen).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..library.database import DatabaseError, LibraryDatabase
from ..library.models import User

PBKDF2_ITERATIONS = 310_000
SESSION_DAYS = 30
MIN_PASSWORD = 8
ROLES = ("admin", "user")


class AuthError(Exception):
    def __init__(self, message: str, code: str = "auth_failed"):
        super().__init__(message)
        self.message = message
        self.code = code


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_b64, hash_b64 = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), base64.b64decode(salt_b64), int(iters))
        return hmac.compare_digest(dk, base64.b64decode(hash_b64))
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_username(name: str) -> str:
    name = (name or "").strip()
    if not 2 <= len(name) <= 32 or not all(ch.isalnum() or ch in "._- " for ch in name):
        raise AuthError("Benutzername: 2–32 Zeichen, nur Buchstaben, Ziffern, Leerzeichen, Punkt, Bindestrich, "
                        "Unterstrich.", "bad_args")
    return name


def validate_password(pw: str) -> str:
    if len(pw or "") < MIN_PASSWORD:
        raise AuthError(f"Das Passwort muss mindestens {MIN_PASSWORD} Zeichen lang sein.", "bad_args")
    return pw


@dataclass
class Permissions:
    """Was Standardbenutzer dürfen (Administratoren dürfen immer alles)."""
    users_can_upload: bool = True
    users_can_edit_playlists: bool = True
    users_can_edit_songs: bool = True

    @classmethod
    def from_env(cls) -> "Permissions":
        def flag(key: str, default: bool) -> bool:
            v = os.environ.get(key)
            return default if v is None else v.strip().lower() in {"1", "true", "ja", "yes", "on"}
        return cls(flag("BSP_USERS_CAN_UPLOAD", True), flag("BSP_USERS_CAN_EDIT_PLAYLISTS", True),
                   flag("BSP_USERS_CAN_EDIT_SONGS", True))


# Befehl -> benötigte Fähigkeit
ADMIN = "admin"
VIEW = "view"
PLAY = "play"
UPLOAD = "upload"
EDIT_PLAYLISTS = "edit_playlists"
EDIT_SONGS = "edit_songs"


def allowed(user: User, capability: str, perms: Permissions) -> bool:
    if user.disabled:
        return False
    if user.role == "admin":
        return True
    return {
        VIEW: True, PLAY: True,
        UPLOAD: perms.users_can_upload,
        EDIT_PLAYLISTS: perms.users_can_edit_playlists,
        EDIT_SONGS: perms.users_can_edit_songs,
        ADMIN: False,
    }.get(capability, False)


class LoginThrottle:
    """Bremst Passwort-Raten: nach 5 Fehlversuchen pro IP 60 s Sperre."""

    def __init__(self, max_failures: int = 5, lock_seconds: float = 60):
        self.max_failures = max_failures
        self.lock_seconds = lock_seconds
        self._fails: dict[str, list[float]] = {}

    def check(self, ip: str) -> None:
        now = time.monotonic()
        recent = [t for t in self._fails.get(ip, []) if now - t < self.lock_seconds]
        self._fails[ip] = recent
        if len(recent) >= self.max_failures:
            raise AuthError("Zu viele Fehlversuche. Bitte eine Minute warten.", "throttled")

    def failed(self, ip: str) -> None:
        self._fails.setdefault(ip, []).append(time.monotonic())

    def succeeded(self, ip: str) -> None:
        self._fails.pop(ip, None)


class AuthService:
    def __init__(self, db: LibraryDatabase):
        self.db = db
        self.throttle = LoginThrottle()

    @property
    def setup_required(self) -> bool:
        return self.db.count_users() == 0

    def create_user(self, username: str, password: str, role: str = "user") -> User:
        if role not in ROLES:
            raise AuthError("Unbekannte Rolle", "bad_args")
        try:
            return self.db.create_user(validate_username(username), hash_password(validate_password(password)), role)
        except DatabaseError as exc:
            raise AuthError(str(exc), "bad_args")

    def setup_admin(self, username: str, password: str) -> User:
        if not self.setup_required:
            raise AuthError("Die Einrichtung wurde bereits abgeschlossen.", "forbidden")
        return self.create_user(username, password, "admin")

    def login(self, username: str, password: str, ip: str, client_name: str | None = None) -> tuple[str, User]:
        self.throttle.check(ip)
        found = self.db.get_user_auth((username or "").strip())
        # gleiche Rechenzeit auch bei unbekanntem Namen (kein Rückschluss auf existierende Konten)
        stored = found[1] if found else hash_password("dummy-passwort", 10_000)
        ok = verify_password(password or "", stored) and found is not None
        if not ok or found[0].disabled:
            self.throttle.failed(ip)
            raise AuthError("Benutzername oder Passwort ist falsch.")
        self.throttle.succeeded(ip)
        return self.issue_session(found[0], client_name), found[0]

    def issue_session(self, user: User, client_name: str | None = None) -> str:
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).replace(microsecond=0).isoformat()
        self.db.create_session(token_hash(token), user.id, expires, (client_name or "")[:64] or None)
        return token

    def authenticate(self, token: str | None) -> User:
        if not token:
            raise AuthError("Nicht angemeldet.", "unauthorized")
        th = token_hash(token)
        found = self.db.get_session(th)
        if not found:
            raise AuthError("Die Anmeldung ist ungültig oder abgelaufen. Bitte neu anmelden.", "unauthorized")
        user, expires = found
        if expires < datetime.now(timezone.utc).isoformat() or user.disabled:
            self.db.delete_session(th)
            raise AuthError("Die Anmeldung ist abgelaufen. Bitte neu anmelden.", "unauthorized")
        self.db.touch_session(th)
        return user

    def logout(self, token: str) -> None:
        self.db.delete_session(token_hash(token))

    def change_password(self, user_id: int, new_password: str, *, revoke_sessions: bool = True) -> None:
        self.db.update_user(user_id, password_hash=hash_password(validate_password(new_password)))
        if revoke_sessions:
            self.db.delete_sessions_of(user_id)
