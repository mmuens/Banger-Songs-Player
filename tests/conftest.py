from __future__ import annotations

import asyncio
import functools
import http.server
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config.settings import RuntimeConfig, get_runtime_config  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="FFmpeg/ffprobe nicht installiert")


def run_async(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory) -> Path:
    d = tmp_path_factory.mktemp("media")
    if not FFMPEG:
        return d
    common = [FFMPEG, "-y", "-v", "error"]
    # MP4 mit Video + Audio (3 s Sinuston) und Titel-Tag
    subprocess.run(common + ["-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                             "-f", "lavfi", "-i", "color=c=black:s=64x64:d=3",
                             "-shortest", "-c:v", "mpeg4", "-c:a", "aac", "-metadata", "title=Testsong",
                             "-metadata", "artist=Misura", str(d / "song.mp4")], check=True)
    # MP4 nur mit Video
    subprocess.run(common + ["-f", "lavfi", "-i", "color=c=red:s=64x64:d=2", "-c:v", "mpeg4",
                             str(d / "video_only.mp4")], check=True)
    # MP3
    subprocess.run(common + ["-f", "lavfi", "-i", "sine=frequency=220:duration=2", str(d / "tone.mp3")], check=True)
    # Beschädigte "MP4"
    (d / "broken.mp4").write_bytes(b"\x00\x01garbage" * 500)
    (d / "page.html").write_text("<html><head><title>Keine Musik</title></head><body>Hallo</body></html>",
                                 encoding="utf-8")
    (d / "notes.txt").write_text("hallo", encoding="utf-8")
    return d


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture(scope="session")
def http_server(media_dir):
    handler = functools.partial(_QuietHandler, directory=str(media_dir))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def runtime_config() -> RuntimeConfig:
    cfg = get_runtime_config()
    return RuntimeConfig(ffmpeg=cfg.ffmpeg or FFMPEG, ffprobe=cfg.ffprobe or FFPROBE, allow_private_urls=True)
