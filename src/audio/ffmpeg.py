"""FFmpeg-/ffprobe-Aufrufe.

Sicherheitsprinzipien:
* Prozesse werden immer mit Argumentlisten gestartet (niemals ``shell=True``).
* Die Eingabe (Pfad/URL) ist ein einzelnes Listenelement und wird nie geparst.
* ``-protocol_whitelist`` beschränkt FFmpeg auf das jeweils nötige Protokoll,
  damit präparierte Dateien (z. B. Playlists mit ``file:``-Verweisen) nichts
  anderes öffnen können.

Discord erwartet für die Sprachübertragung Opus mit 48 kHz Stereo in 20-ms-Frames.
FFmpeg dekodiert deshalb nur den Audiostream (``-vn``) zu rohem PCM
s16le/48000 Hz/2 Kanäle; discord.py kodiert das mit libopus und überträgt es.
Es gibt keinen Ausgabepfad zu einem lokalen Audiogerät.
"""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass

from ..sources.base import ErrorCode, PlayableInput, SourceError

SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2  # s16le
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH * FRAME_MS // 1000  # 3840

REMOTE_PROTOCOLS = "https,http,tcp,tls,crypto"
LOCAL_PROTOCOLS = "file"

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW


def ffmpeg_missing_error() -> SourceError:
    return SourceError(
        ErrorCode.FFMPEG_MISSING,
        "FFmpeg wurde nicht gefunden. Installiere FFmpeg (z. B. mit scripts\\setup.ps1 oder "
        "„winget install Gyan.FFmpeg“) oder setze BSP_FFMPEG_PATH in der .env-Datei.",
    )


def input_options(playable: PlayableInput, start_at: float = 0.0) -> list[str]:
    """Optionen VOR ``-i`` (Eingabeoptionen)."""
    opts = ["-nostdin", "-hide_banner"]
    if playable.is_remote:
        opts += [
            "-protocol_whitelist", REMOTE_PROTOCOLS,
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_on_network_error", "1",
            "-reconnect_delay_max", "5",
            "-rw_timeout", "15000000",
        ]
    else:
        opts += ["-protocol_whitelist", LOCAL_PROTOCOLS]
    if start_at and start_at > 0 and playable.seekable:
        opts += ["-ss", f"{start_at:.3f}"]
    return opts


def output_options() -> list[str]:
    """Optionen NACH ``-i`` (zusätzlich zu dem, was discord.py selbst setzt)."""
    # -vn/-sn/-dn: Video, Untertitel und Datenströme verwerfen – nur Audio wird dekodiert.
    return ["-vn", "-sn", "-dn"]


def build_pcm_command(ffmpeg: str, playable: PlayableInput, start_at: float = 0.0) -> list[str]:
    """Vollständiger Befehl wie ihn discord.FFmpegPCMAudio ausführt (für Tests/Diagnose)."""
    return [
        ffmpeg, *input_options(playable, start_at), "-i", playable.input,
        "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-loglevel", "warning",
        *output_options(), "pipe:1",
    ]


@dataclass
class ProbeResult:
    has_audio: bool
    duration: float | None
    title: str | None
    artist: str | None
    audio_codec: str | None
    has_video: bool


def probe(ffprobe: str | None, target: str, *, remote: bool, timeout: float = 25) -> ProbeResult:
    if not ffprobe:
        raise ffmpeg_missing_error()
    args = [ffprobe, "-v", "error", "-hide_banner", "-print_format", "json", "-show_format", "-show_streams",
            "-protocol_whitelist", REMOTE_PROTOCOLS if remote else LOCAL_PROTOCOLS]
    if remote:
        args += ["-rw_timeout", "15000000"]
    args.append(target)
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW,
                              stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise ffmpeg_missing_error()
    except subprocess.TimeoutExpired:
        raise SourceError(ErrorCode.NETWORK if remote else ErrorCode.CORRUPT,
                          "Zeitüberschreitung beim Analysieren der Audioquelle.")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        detail = err[-1] if err else "unbekannter Fehler"
        if remote:
            if "403" in detail or "401" in detail:
                raise SourceError(ErrorCode.PRIVATE, "Zugriff auf die Audiodatei verweigert.", offer_local_import=True)
            if "404" in detail or "410" in detail:
                raise SourceError(ErrorCode.EXPIRED, "Die Audiodatei existiert nicht mehr (Link abgelaufen?).",
                                  offer_local_import=True)
            raise SourceError(ErrorCode.NETWORK, f"Die Audioquelle konnte nicht gelesen werden: {detail}",
                              offer_local_import=True)
        raise SourceError(ErrorCode.CORRUPT, f"Die Datei ist beschädigt oder kein unterstütztes Format ({detail}).")
    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        raise SourceError(ErrorCode.CORRUPT, "ffprobe lieferte unlesbare Daten.")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    video = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    duration = None
    for candidate in (fmt.get("duration"), audio[0].get("duration") if audio else None):
        try:
            if candidate is not None and float(candidate) > 0:
                duration = float(candidate)
                break
        except (TypeError, ValueError):
            pass
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    return ProbeResult(
        has_audio=bool(audio),
        duration=duration,
        title=(tags.get("title") or "").strip() or None,
        artist=(tags.get("artist") or tags.get("album_artist") or "").strip() or None,
        audio_codec=audio[0].get("codec_name") if audio else None,
        has_video=bool(video),
    )
