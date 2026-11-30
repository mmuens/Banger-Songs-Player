"""Abgesicherte HTTP-Hilfsfunktionen für die Quellenadapter.

* Nur ``http``/``https``.
* Keine Zugangsdaten in URLs.
* Lokale/private Netzadressen werden standardmäßig blockiert (Schutz davor, dass
  eine eingefügte URL Dienste im Heimnetz anspricht). Mit
  ``BSP_ALLOW_PRIVATE_URLS=1`` lässt sich das z. B. für ein NAS freischalten.
* Jede Weiterleitung wird erneut geprüft.
* Antwortgrößen sind begrenzt.
"""
from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from ..config.settings import USER_AGENT
from .base import ErrorCode, SourceError

MAX_URL_LENGTH = 2048
DEFAULT_TIMEOUT = 12


def normalize_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        raise SourceError(ErrorCode.INVALID, "Bitte eine URL eingeben.")
    if len(url) > MAX_URL_LENGTH:
        raise SourceError(ErrorCode.INVALID, "Die URL ist zu lang.")
    if any(ch.isspace() for ch in url) or any(ord(ch) < 32 for ch in url):
        raise SourceError(ErrorCode.INVALID, "Die URL enthält ungültige Zeichen (Leerzeichen/Steuerzeichen).")
    if "://" not in url and "." in url.split("/")[0]:
        url = "https://" + url
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise SourceError(ErrorCode.INVALID, "Nur http- und https-Adressen werden unterstützt.")
    if not parsed.hostname:
        raise SourceError(ErrorCode.INVALID, "Die URL enthält keinen gültigen Hostnamen.")
    if parsed.username or parsed.password:
        raise SourceError(ErrorCode.INVALID, "URLs mit eingebetteten Zugangsdaten werden aus Sicherheitsgründen abgelehnt.")
    try:
        _ = parsed.port
    except ValueError:
        raise SourceError(ErrorCode.INVALID, "Ungültiger Port in der URL.")
    return urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or "/",
                                    parsed.query, ""))


def check_host_allowed(url: str, allow_private: bool) -> None:
    host = urllib.parse.urlsplit(url).hostname or ""
    if allow_private:
        return
    if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".local"):
        raise SourceError(ErrorCode.FORBIDDEN_HOST, "Lokale Netzwerkadressen sind gesperrt.")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise SourceError(ErrorCode.NETWORK, f"Der Server „{host}“ ist nicht erreichbar (DNS).")
    for info in infos:
        addr = info[4][0].split("%")[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise SourceError(ErrorCode.FORBIDDEN_HOST,
                              "Die URL zeigt auf eine lokale/private Netzwerkadresse und wird blockiert.")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_private: bool):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = normalize_url(urllib.parse.urljoin(req.full_url, newurl))
        check_host_allowed(newurl, self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass
class HttpResponse:
    url: str
    status: int
    content_type: str
    content_length: int | None
    body: bytes


def http_request(url: str, *, method: str = "GET", allow_private: bool = False, max_bytes: int = 2_000_000,
                 timeout: float = DEFAULT_TIMEOUT, headers: dict | None = None, read_body: bool = True) -> HttpResponse:
    url = normalize_url(url)
    check_host_allowed(url, allow_private)
    opener = urllib.request.build_opener(_SafeRedirect(allow_private))
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, method=method, headers=hdrs)
    try:
        with opener.open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            clen = resp.headers.get("Content-Length")
            body = resp.read(max_bytes + 1) if (read_body and method != "HEAD") else b""
            if len(body) > max_bytes:
                body = body[:max_bytes]
            return HttpResponse(url=resp.geturl(), status=resp.status, content_type=ctype,
                                content_length=int(clen) if clen and clen.isdigit() else None, body=body)
    except SourceError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise SourceError(ErrorCode.PRIVATE, "Zugriff verweigert (HTTP %d). Der Inhalt ist nicht öffentlich "
                              "oder der Link ist abgelaufen." % exc.code, offer_local_import=True)
        if exc.code in (404, 410):
            raise SourceError(ErrorCode.EXPIRED, "Die Ressource existiert nicht (mehr) (HTTP %d). Der Link ist "
                              "ungültig oder abgelaufen." % exc.code, offer_local_import=True)
        raise SourceError(ErrorCode.NETWORK, f"Der Server antwortete mit HTTP {exc.code}.")
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, SourceError):
            raise reason
        raise SourceError(ErrorCode.NETWORK, f"Netzwerkfehler: {reason}")
    except (TimeoutError, socket.timeout):
        raise SourceError(ErrorCode.NETWORK, "Zeitüberschreitung beim Abruf der URL.")
    except OSError as exc:
        raise SourceError(ErrorCode.NETWORK, f"Netzwerkfehler: {exc}")


def probe_remote_media(url: str, allow_private: bool) -> HttpResponse:
    """Prüft per HEAD (Fallback: GET mit Range 0-0), was hinter einer URL liegt."""
    try:
        resp = http_request(url, method="HEAD", allow_private=allow_private, read_body=False)
        if resp.content_type:
            return resp
    except SourceError as exc:
        if exc.code not in (ErrorCode.NETWORK,):
            # 403 bei HEAD kommt bei manchen CDNs vor -> mit GET erneut versuchen
            if exc.code != ErrorCode.PRIVATE:
                raise
    return http_request(url, method="GET", allow_private=allow_private, headers={"Range": "bytes=0-0"},
                        max_bytes=4096)
