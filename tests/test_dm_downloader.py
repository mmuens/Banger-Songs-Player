"""Tests für den Discord-DM-Downloader (ohne echtes Discord: Fake-Nachrichten und Fake-Downloads)."""
import asyncio
import os
from dataclasses import replace
from pathlib import Path

import pytest

from src.config.settings import DmDownloadConfig, get_dm_config, parse_user_ids
from src.dm_downloader.handler import DmMediaHandler, DownloadError
from src.dm_downloader.storage import TEMP_SUFFIX, SongStorage, sanitize_filename
from src.dm_downloader.validator import Reject, looks_like

from .conftest import FFPROBE, needs_ffmpeg, run_async

USER = 123456789012345678
STRANGER = 876543210987654321


# ------------------------------------------------------------------ Fakes
class DMChannel:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


class TextChannel(DMChannel):
    pass


class GroupChannel(DMChannel):
    pass


class Author:
    def __init__(self, uid, bot=False):
        self.id, self.bot = uid, bot


class Attachment:
    def __init__(self, filename, data: bytes, content_type=None, size=None,
                 url="https://cdn.discordapp.com/attachments/1/2/file"):
        self.filename, self.data, self.content_type = filename, data, content_type
        self.size = len(data) if size is None else size
        self.url = url + "#" + filename   # eindeutig je Anhang


class Message:
    def __init__(self, attachments=(), author=USER, channel=None, guild=None):
        self.attachments = list(attachments)
        self.author = Author(author) if isinstance(author, int) else author
        self.channel = channel or DMChannel()
        self.guild = guild


class FakeFetcher:
    """Liefert die Anhangsdaten in Stücken; kann Fehler/Verzögerungen simulieren."""

    def __init__(self, attachments, fail_after=None, delay=0.0):
        self.by_url = {a.url: a.data for a in attachments}
        self.fail_after = fail_after
        self.delay = delay
        self.calls = 0

    async def stream(self, url):
        self.calls += 1
        data = self.by_url[url]
        for i in range(0, len(data), 1024):
            if self.fail_after is not None and i >= self.fail_after:
                raise DownloadError("Verbindung abgebrochen")
            if self.delay:
                await asyncio.sleep(self.delay)
            yield data[i:i + 1024]


def config(songs_dir, users=(USER,), max_mb=5):
    return DmDownloadConfig(songs_dir=Path(songs_dir), allowed_user_ids=frozenset(users),
                            max_file_bytes=max_mb * 1024 * 1024, max_concurrent=2, timeout=10)


def make_handler(cfg, attachments, ffprobe=None, **fetch_kw):
    saved = []
    fetcher = FakeFetcher(attachments, **fetch_kw)
    h = DmMediaHandler(lambda: cfg, fetcher, ffprobe, is_dm_channel=lambda ch: type(ch).__name__ == "DMChannel",
                       on_saved=saved.extend)
    return h, fetcher, saved


def media_files(folder):
    return sorted(p.name for p in Path(folder).iterdir() if not p.name.startswith("."))


def leftovers(folder):
    return [p.name for p in Path(folder).iterdir() if p.name.endswith(TEMP_SUFFIX)] if Path(folder).exists() else []


MP3_HEAD = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 2000
MP4_HEAD = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 2000


# ------------------------------------------------------------- Erfolgsfälle
@needs_ffmpeg
def test_valid_mp3_and_mp4_are_saved_and_reported(tmp_path, media_dir):
    songs = tmp_path / "songs"          # existiert noch nicht -> wird angelegt
    a = Attachment("Meine Musik.mp3", (media_dir / "tone.mp3").read_bytes(), "audio/mpeg")
    b = Attachment("Mein Video.mp4", (media_dir / "song.mp4").read_bytes(), "video/mp4")
    h, _, saved = make_handler(config(songs), [a, b], ffprobe=FFPROBE)
    msg = Message([a, b])
    reply = run_async(h.handle(msg))
    assert media_files(songs) == ["Mein Video.mp4", "Meine Musik.mp3"]
    assert (songs / "Meine Musik.mp3").read_bytes() == a.data
    assert reply.startswith("✅ 2 Dateien erfolgreich heruntergeladen und gespeichert:")
    assert "- Meine Musik.mp3" in reply and "- Mein Video.mp4" in reply
    assert msg.channel.sent == [reply]
    assert sorted(Path(p).name for p in saved) == ["Mein Video.mp4", "Meine Musik.mp3"]
    assert leftovers(songs) == []


def test_uppercase_extension_and_duplicate_names(tmp_path):
    songs = tmp_path / "songs"
    songs.mkdir()
    (songs / "song.MP3").write_bytes(b"alt")
    a = Attachment("song.MP3", MP3_HEAD)
    h, _, _ = make_handler(config(songs), [a])
    run_async(h.handle(Message([a])))
    run_async(h.handle(Message([a])))
    assert media_files(songs) == ["song (1).MP3", "song (2).MP3", "song.MP3"]
    assert (songs / "song.MP3").read_bytes() == b"alt"   # nie überschrieben


def test_concurrent_downloads_with_same_name_do_not_overwrite(tmp_path):
    songs = tmp_path / "songs"
    a1 = Attachment("gleich.mp3", MP3_HEAD + b"A" * 5000)
    a2 = Attachment("gleich.mp3", MP3_HEAD + b"B" * 5000, url="https://cdn.discordapp.com/x/y/other")
    h, _, _ = make_handler(config(songs), [a1, a2], delay=0.001)

    async def main():
        await asyncio.gather(h.handle(Message([a1])), h.handle(Message([a2])))
    run_async(main())
    files = media_files(songs)
    assert files == ["gleich (1).mp3", "gleich.mp3"]
    contents = {(songs / f).read_bytes()[-1:] for f in files}
    assert contents == {b"A", b"B"}


def test_mixed_message_keeps_valid_files(tmp_path):
    songs = tmp_path / "songs"
    good = Attachment("gut.mp3", MP3_HEAD)
    wav = Attachment("schlecht.wav", b"RIFF....WAVE")
    exe = Attachment("virus.exe", b"MZ")
    h, fetcher, _ = make_handler(config(songs), [good, wav, exe])
    reply = run_async(h.handle(Message([good, wav, exe])))
    assert media_files(songs) == ["gut.mp3"]
    assert fetcher.calls == 1                         # WAV/EXE werden gar nicht heruntergeladen
    assert "✅ 1 Datei erfolgreich" in reply and "schlecht.wav" in reply and "virus.exe" in reply
    assert "MP3 und MP4" in reply


# --------------------------------------------------------------- Fehlerfälle
def test_unauthorized_user_cannot_save(tmp_path):
    songs = tmp_path / "songs"
    a = Attachment("x.mp3", MP3_HEAD)
    h, fetcher, saved = make_handler(config(songs), [a])
    msg = Message([a], author=STRANGER)
    reply = run_async(h.handle(msg))
    assert reply == Reject.UNAUTHORIZED and msg.channel.sent == [Reject.UNAUTHORIZED]
    assert fetcher.calls == 0 and saved == [] and not songs.exists()


def test_empty_allowlist_rejects_everyone(tmp_path):
    a = Attachment("x.mp3", MP3_HEAD)
    h, fetcher, _ = make_handler(config(tmp_path / "s", users=()), [a])
    assert run_async(h.handle(Message([a]))) == Reject.UNAUTHORIZED
    assert fetcher.calls == 0


@pytest.mark.parametrize("channel,guild", [(TextChannel(), object()), (GroupChannel(), None), (DMChannel(), object())])
def test_server_and_group_messages_are_ignored(tmp_path, channel, guild):
    a = Attachment("x.mp3", MP3_HEAD)
    h, fetcher, _ = make_handler(config(tmp_path / "s"), [a])
    msg = Message([a], channel=channel, guild=guild)
    assert run_async(h.handle(msg)) is None
    assert fetcher.calls == 0 and channel.sent == []


def test_text_message_and_bot_messages_do_nothing(tmp_path):
    h, fetcher, _ = make_handler(config(tmp_path / "s"), [])
    msg = Message([])
    assert run_async(h.handle(msg)) is None and msg.channel.sent == []
    a = Attachment("x.mp3", MP3_HEAD)
    h2, f2, _ = make_handler(config(tmp_path / "s"), [a])
    assert run_async(h2.handle(Message([a], author=Author(USER, bot=True)))) is None
    assert f2.calls == 0


@pytest.mark.parametrize("name,ctype", [("lied.wav", None), ("lied.flac", None), ("archiv.zip", None),
                                        ("prog.exe", None), ("ohne_endung", None), ("lied.mp3", "text/html"),
                                        ("lied.mp4", "application/x-msdownload")])
def test_unsupported_formats_rejected(tmp_path, name, ctype):
    a = Attachment(name, MP3_HEAD, ctype)
    h, fetcher, _ = make_handler(config(tmp_path / "s"), [a])
    reply = run_async(h.handle(Message([a])))
    assert reply.startswith("❌") and "MP3 und MP4" in reply
    assert fetcher.calls == 0


def test_too_large_rejected_before_and_during_download(tmp_path):
    songs = tmp_path / "s"
    big = Attachment("gross.mp3", MP3_HEAD, size=6 * 1024 * 1024)     # angekündigt > 5 MB
    h, fetcher, _ = make_handler(config(songs), [big])
    reply = run_async(h.handle(Message([big])))
    assert "zu groß" in reply and fetcher.calls == 0
    # Server liefert mehr als angekündigt -> Abbruch, keine Reste
    liar = Attachment("luege.mp3", MP3_HEAD + b"x" * 10000, size=100)
    h2, _, _ = make_handler(config(songs), [liar])
    reply2 = run_async(h2.handle(Message([liar])))
    assert "fehlgeschlagen" in reply2 and leftovers(songs) == [] and media_files(songs) == []


@pytest.mark.parametrize("evil,expected", [
    ("../../evil.mp3", "evil.mp3"),
    ("..\\..\\Windows\\evil.mp3", "evil.mp3"),
    ("C:\\Users\\x\\abs.mp3", "abs.mp3"),
    ("CON.mp3", "_CON.mp3"),
    ("lpt1.mp3", "_lpt1.mp3"),
    ("a<b>:c|d?e*.mp3", "a_b__c_d_e_.mp3"),
    (".versteckt.mp3", "versteckt.mp3"),
    ("   .mp3", "song.mp3"),
    ("name. .mp3", "name.mp3"),
])
def test_filename_sanitizing(evil, expected):
    assert sanitize_filename(evil) == expected


def test_long_names_are_truncated_and_stored_inside(tmp_path):
    songs = tmp_path / "s"
    name = "x" * 400 + ".mp3"
    a = Attachment(name, MP3_HEAD)
    h, _, _ = make_handler(config(songs), [a])
    run_async(h.handle(Message([a])))
    (saved,) = media_files(songs)
    assert len(saved) <= 150 and saved.endswith(".mp3")
    evil = Attachment("../../../ausbruch.mp3", MP3_HEAD)
    h2, _, _ = make_handler(config(songs), [evil])
    run_async(h2.handle(Message([evil])))
    assert (songs / "ausbruch.mp3").exists() and not (tmp_path / "ausbruch.mp3").exists()


def test_failed_download_leaves_no_partial_files(tmp_path):
    songs = tmp_path / "s"
    a = Attachment("abbruch.mp3", MP3_HEAD + b"z" * 20000)
    h, _, saved = make_handler(config(songs), [a], fail_after=4096)
    reply = run_async(h.handle(Message([a])))
    assert reply == "❌ Die Datei „abbruch.mp3“ wurde nicht gespeichert. " + Reject.FAILED
    assert media_files(songs) == [] and leftovers(songs) == [] and saved == []


def test_timeout_leaves_no_partial_files(tmp_path):
    songs = tmp_path / "s"
    a = Attachment("langsam.mp3", MP3_HEAD + b"z" * 20000)
    cfg = replace(config(songs), timeout=0.05)
    h, _, _ = make_handler(cfg, [a], delay=0.02)
    reply = run_async(h.handle(Message([a])))
    assert "fehlgeschlagen" in reply and leftovers(songs) == [] and media_files(songs) == []


def test_non_discord_url_is_not_fetched(tmp_path):
    a = Attachment("x.mp3", MP3_HEAD, url="https://evil.example.com/x")
    h, fetcher, _ = make_handler(config(tmp_path / "s"), [a])
    assert "fehlgeschlagen" in run_async(h.handle(Message([a])))
    assert fetcher.calls == 0


def test_mislabeled_content_rejected_by_signature(tmp_path):
    songs = tmp_path / "s"
    fake_mp3 = Attachment("eigentlich_mp4.mp3", MP4_HEAD)
    fake_mp4 = Attachment("eigentlich_text.mp4", b"Hallo, ich bin kein Video" * 50)
    h, _, _ = make_handler(config(songs), [fake_mp3, fake_mp4])
    reply = run_async(h.handle(Message([fake_mp3, fake_mp4])))
    assert "keine gültige MP3-Datei" in reply and "keine gültige MP4-Datei" in reply
    assert media_files(songs) == [] and leftovers(songs) == []


@needs_ffmpeg
def test_corrupt_or_silent_media_rejected_by_ffprobe(tmp_path, media_dir):
    songs = tmp_path / "s"
    corrupt = Attachment("kaputt.mp4", MP4_HEAD + os.urandom(3000))
    silent = Attachment("stumm.mp4", (media_dir / "video_only.mp4").read_bytes())
    h, _, _ = make_handler(config(songs), [corrupt, silent], ffprobe=FFPROBE)
    reply = run_async(h.handle(Message([corrupt, silent])))
    assert "kaputt.mp4" in reply and "keine Audiospur" in reply
    assert media_files(songs) == [] and leftovers(songs) == []


def test_reply_failure_does_not_crash(tmp_path):
    class ClosedDM(DMChannel):
        async def send(self, text):
            raise RuntimeError("Cannot send messages to this user")
    ClosedDM.__name__ = "DMChannel"
    a = Attachment("x.mp3", MP3_HEAD)
    h, _, _ = make_handler(config(tmp_path / "s"), [a])
    assert run_async(h.handle(Message([a], channel=ClosedDM()))).startswith("✅")


# ---------------------------------------------------------- Konfiguration
def test_config_reads_env_and_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("BSP_DM_ALLOWED_USER_IDS", f"{USER}, abc ,{STRANGER};42")
    monkeypatch.setenv("BSP_DM_MAX_FILE_MB", "25")
    monkeypatch.setenv("BSP_SONGS_DIR", str(tmp_path / "songs"))
    monkeypatch.setattr("src.config.settings._read_env_file", lambda p: {})
    cfg = get_dm_config()
    assert cfg.allowed_user_ids == {USER, STRANGER} and cfg.max_file_bytes == 25 * 1024 * 1024
    assert cfg.songs_dir == tmp_path / "songs" and cfg.enabled
    assert parse_user_ids("") == frozenset()


def test_temp_files_are_not_player_media(tmp_path):
    from src.sources.local_file import SUPPORTED_EXTENSIONS
    storage = SongStorage(tmp_path / "s")
    temp = storage.new_temp_path()
    assert temp.suffix not in SUPPORTED_EXTENSIONS and temp.name.startswith(".")
    assert temp.parent == (tmp_path / "s").resolve()


def test_signature_detection(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"\x00" * 10 + b"\xff\xfb\x90\x00" + b"\x00" * 100)
    assert looks_like(p, ".mp3")
    p.write_bytes(b"\x00" * 200)
    assert not looks_like(p, ".mp3") and not looks_like(p, ".mp4")
