import pytest

from src.sources import suno as suno_mod
from src.sources.base import ErrorCode, SourceError
from src.sources.http import HttpResponse, check_host_allowed, normalize_url
from src.sources.registry import SourceRegistry
from src.sources.suno import SunoSource, _clean_title

from .conftest import needs_ffmpeg


# ------------------------------------------------------------ URL-Validierung
@pytest.mark.parametrize("bad", ["", "   ", "ftp://x.com/a.mp3", "file:///C:/x.mp3", "javascript:alert(1)",
                                 "https://user:pw@example.com/a.mp3", "https://exa mple.com/a.mp3", "https:///nohost"])
def test_invalid_urls_rejected(bad):
    with pytest.raises(SourceError) as e:
        normalize_url(bad)
    assert e.value.code == ErrorCode.INVALID


def test_normalize_adds_scheme_and_strips_fragment():
    assert normalize_url("suno.com/song/abc#x") == "https://suno.com/song/abc"


@pytest.mark.parametrize("host", ["http://127.0.0.1/a.mp3", "http://localhost/a.mp3", "http://10.0.0.5/a.mp3",
                                  "http://192.168.1.2/x", "http://[::1]/x"])
def test_private_hosts_blocked(host):
    with pytest.raises(SourceError) as e:
        check_host_allowed(host, allow_private=False)
    assert e.value.code == ErrorCode.FORBIDDEN_HOST


def test_unsupported_reference(runtime_config):
    reg = SourceRegistry(runtime_config)
    with pytest.raises(SourceError) as e:
        reg.adapter_for("einfach nur text")
    assert e.value.code == ErrorCode.INVALID


# ------------------------------------------------------------ Lokale Dateien
@needs_ffmpeg
def test_local_mp4_inspect_and_resolve(runtime_config, media_dir):
    reg = SourceRegistry(runtime_config)
    meta = reg.inspect(str(media_dir / "song.mp4"))
    assert meta.source_type == "local"
    assert meta.title == "Testsong" and meta.artist == "Misura"
    assert 2.5 < meta.duration < 3.5
    playable = reg.resolve({"source": meta.source, "source_type": "local", "local_path": meta.local_path})
    assert not playable.is_remote


@needs_ffmpeg
@pytest.mark.parametrize("name,code", [("video_only.mp4", ErrorCode.NO_AUDIO), ("broken.mp4", ErrorCode.CORRUPT),
                                       ("fehlt.mp4", ErrorCode.NOT_FOUND), ("notes.txt", ErrorCode.UNSUPPORTED)])
def test_local_file_errors(runtime_config, media_dir, name, code):
    reg = SourceRegistry(runtime_config)
    with pytest.raises(SourceError) as e:
        reg.inspect(str(media_dir / name))
    assert e.value.code == code


# ------------------------------------------------------------ Direkte URLs
@needs_ffmpeg
def test_direct_url(runtime_config, http_server):
    reg = SourceRegistry(runtime_config)
    meta = reg.inspect(f"{http_server}/tone.mp3")
    assert meta.source_type == "url" and meta.title == "tone"
    assert 1.5 < meta.duration < 2.5
    assert reg.resolve(meta.__dict__).is_remote


@needs_ffmpeg
def test_html_page_is_not_audio(runtime_config, http_server):
    reg = SourceRegistry(runtime_config)
    with pytest.raises(SourceError) as e:
        reg.inspect(f"{http_server}/page.html")
    assert e.value.code == ErrorCode.UNSUPPORTED and e.value.offer_local_import


@needs_ffmpeg
def test_expired_url(runtime_config, http_server):
    reg = SourceRegistry(runtime_config)
    with pytest.raises(SourceError) as e:
        reg.inspect(f"{http_server}/weg.mp3")
    assert e.value.code == ErrorCode.EXPIRED


def test_private_url_blocked_by_default(runtime_config):
    from dataclasses import replace
    reg = SourceRegistry(replace(runtime_config, allow_private_urls=False))
    with pytest.raises(SourceError) as e:
        reg.inspect("http://127.0.0.1:9/a.mp3")
    assert e.value.code == ErrorCode.FORBIDDEN_HOST


# ------------------------------------------------------------ Suno
SONG_ID = "0123abcd-1111-2222-3333-444455556666"
PAGE_REAL = f"""<html><head><title>THE INNER WORLD 2 by ThreeSeven | Suno</title>
<meta property="og:title" content="THE INNER WORLD 2"><meta property="og:type" content="music.song">
<meta property="og:image" content="https://cdn2.suno.ai/image_large_{SONG_ID}.jpeg">
</head><body><audio src="https://cdn-o.suno.com/sil-100.mp3"></audio></body></html>"""
PAGE = f"""<html><head>
<meta property="og:title" content="Mein Banger by misura | Suno">
<meta property="og:image" content="https://cdn2.suno.ai/image_{SONG_ID}.jpeg">
<meta property="og:audio" content="https://cdn1.suno.ai/{SONG_ID}.mp3">
<meta property="og:audio" content="https://evil.example.com/x.mp3">
</head><body></body></html>"""


def test_suno_matching():
    s = SunoSource(None)
    assert s.matches(f"https://suno.com/song/{SONG_ID}")
    assert s.matches("https://suno.com/s/AbCdEf12")
    assert not s.matches("https://example.com/song/x")


def test_suno_title_parsing():
    assert _clean_title("Mein Banger by misura | Suno") == ("Mein Banger", "misura")
    assert _clean_title("Nur Titel") == ("Nur Titel", None)


@pytest.fixture
def fake_suno(monkeypatch):
    calls = {"probe": []}

    def fake_http(url, **kw):
        if url.endswith(f"/song/{SONG_ID}") or "/s/" in url:
            return HttpResponse(url=f"https://suno.com/song/{SONG_ID}", status=200, content_type="text/html",
                                content_length=None, body=PAGE.encode())
        raise AssertionError(url)

    def fake_probe(url, allow_private):
        calls["probe"].append(url)
        assert "evil" not in url
        return HttpResponse(url=url, status=200, content_type="audio/mpeg", content_length=1000, body=b"")

    monkeypatch.setattr(suno_mod, "http_request", fake_http)
    monkeypatch.setattr(suno_mod, "probe_remote_media", fake_probe)
    monkeypatch.setattr(suno_mod, "probe", lambda *a, **k: type("P", (), {"duration": 123.0})())
    return calls


def test_suno_inspect_and_resolve(fake_suno):
    s = SunoSource("ffprobe")
    meta = s.inspect(f"https://suno.com/song/{SONG_ID}?sh=abc")
    assert meta.source == f"https://suno.com/song/{SONG_ID}"
    assert meta.title == "Mein Banger" and meta.artist == "misura" and meta.duration == 123.0
    assert meta.thumbnail_url.startswith("https://cdn2.suno.ai/")
    playable = s.resolve({"source": meta.source})
    assert playable.input == f"https://cdn1.suno.ai/{SONG_ID}.mp3" and playable.is_remote


def test_suno_short_link(fake_suno):
    meta = SunoSource("ffprobe").inspect("https://suno.com/s/AbCdEf12")
    assert SONG_ID in meta.source


def test_suno_private_song(monkeypatch):
    def private(url, **kw):
        raise SourceError(ErrorCode.PRIVATE, "403")

    monkeypatch.setattr(suno_mod, "http_request", private)
    monkeypatch.setattr(suno_mod, "probe_remote_media", lambda url, allow_private: private(url))
    with pytest.raises(SourceError) as e:
        SunoSource("ffprobe").inspect(f"https://suno.com/song/{SONG_ID}")
    assert e.value.code == ErrorCode.PRIVATE and e.value.offer_local_import


def test_suno_non_song_link():
    with pytest.raises(SourceError) as e:
        SunoSource("ffprobe").inspect("https://suno.com/@misura")
    assert e.value.code == ErrorCode.UNSUPPORTED


def test_suno_real_page_structure_uses_cdn_and_title_artist(monkeypatch):
    """Aufbau wie bei echten Suno-Seiten (Stand 11/2026): kein og:audio, Künstler nur im <title>."""
    probed = []

    def fake_http(url, **kw):
        return HttpResponse(url=url, status=200, content_type="text/html", content_length=None,
                            body=PAGE_REAL.encode())

    def fake_probe(url, allow_private):
        probed.append(url)
        return HttpResponse(url=url, status=200, content_type="audio/mpeg", content_length=1, body=b"")

    monkeypatch.setattr(suno_mod, "http_request", fake_http)
    monkeypatch.setattr(suno_mod, "probe_remote_media", fake_probe)
    monkeypatch.setattr(suno_mod, "probe", lambda *a, **k: type("P", (), {"duration": 200.0})())
    meta = SunoSource("ffprobe").inspect(f"https://suno.com/song/{SONG_ID}")
    assert meta.title == "THE INNER WORLD 2" and meta.artist == "ThreeSeven"
    assert probed == [f"https://cdn1.suno.ai/{SONG_ID}.mp3"]  # sil-100.mp3 wird nie geprüft


def test_suno_blocked_page_still_streams_from_cdn(monkeypatch):
    def blocked(url, **kw):
        raise SourceError(ErrorCode.PRIVATE, "403")

    monkeypatch.setattr(suno_mod, "http_request", blocked)
    monkeypatch.setattr(suno_mod, "probe_remote_media",
                        lambda url, allow_private: HttpResponse(url, 200, "audio/mpeg", 1, b""))
    monkeypatch.setattr(suno_mod, "probe", lambda *a, **k: type("P", (), {"duration": None})())
    playable = SunoSource("ffprobe").resolve({"source": f"https://suno.com/song/{SONG_ID}"})
    assert playable.input.endswith(f"{SONG_ID}.mp3")
