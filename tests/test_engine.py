import asyncio
import json

import pytest

from src.application import protocol
from src.engine.server import EngineServer
from src.engine.service import CommandError, EngineService, PlaybackState
from src.sources.base import PlayableInput
from src.sources.registry import SourceRegistry

from .conftest import needs_ffmpeg, run_async
from .fakes import FakeBackend, PipeBackend


class StubRegistry:
    def __init__(self, fail_sources=()):
        self.fail_sources = set(fail_sources)
        self.released = 0

    def resolve(self, song):
        from src.sources.base import SourceError
        if song["source"] in self.fail_sources:
            raise SourceError("expired", "Link abgelaufen")
        return PlayableInput(input=song["source"], is_remote=False, duration=song.get("duration"))

    def release(self, song, playable):
        self.released += 1


def tracks(n):
    return [{"entry_id": i, "song_id": f"s{i}", "title": f"T{i}", "source": f"src{i}", "source_type": "local",
             "duration": 100.0} for i in range(n)]


async def settle():
    for _ in range(5):
        await asyncio.sleep(0.01)


def make_service(registry=None, backend=None):
    events = []
    backend = backend or FakeBackend()
    svc = EngineService(backend, registry or StubRegistry(), "ffmpeg", lambda n, d: events.append((n, d)))
    return svc, backend, events


async def connected_service(n=3, **kw):
    svc, be, ev = make_service(**kw)
    await svc.handle("connect", {"token": "x"})
    await svc.handle("join", {"guild_id": "1", "channel_id": "10"})
    await svc.handle("set_queue", {"tracks": tracks(n)})
    return svc, be, ev


def test_play_requires_voice_and_queue():
    async def main():
        svc, be, ev = make_service()
        with pytest.raises(CommandError) as e:
            await svc.handle("play", {})
        assert e.value.code == "empty_queue"
        await svc.handle("set_queue", {"tracks": tracks(2)})
        with pytest.raises(CommandError) as e:
            await svc.handle("play", {})
        assert e.value.code == "not_in_voice"
        with pytest.raises(CommandError) as e:
            await svc.handle("list_guilds", {})
        assert e.value.code == "bot_offline"
    run_async(main())


def test_join_missing_permissions_reported():
    async def main():
        svc, be, ev = make_service()
        await svc.handle("connect", {"token": "x"})
        with pytest.raises(CommandError) as e:
            await svc.handle("join", {"guild_id": "1", "channel_id": "11"})
        assert e.value.code == "missing_permissions"
    run_async(main())


def test_invalid_token():
    async def main():
        svc, be, ev = make_service()
        be.fail_token = "bad"
        with pytest.raises(CommandError) as e:
            await svc.handle("connect", {"token": "bad"})
        assert e.value.code == "invalid_token"
    run_async(main())


def test_autoplay_next_and_end_of_queue():
    async def main():
        svc, be, ev = await connected_service(2)
        await svc.handle("play", {})
        await settle()
        assert svc.state == PlaybackState.PLAYING and be.plays[-1][0] == "src0"
        be.finish()
        await settle()
        assert be.plays[-1][0] == "src1"
        be.finish()
        await settle()
        assert svc.state == PlaybackState.STOPPED
        assert len(be.plays) == 2
    run_async(main())


def test_pause_resume_volume_seek_stop():
    async def main():
        svc, be, ev = await connected_service(2)
        await svc.handle("play", {"index": 1})
        await settle()
        await svc.handle("pause", {})
        assert be.paused and svc.state == PlaybackState.PAUSED
        await svc.handle("resume", {})
        assert not be.paused and svc.state == PlaybackState.PLAYING
        await svc.handle("set_volume", {"volume": 3})
        assert svc.volume == 1.5 and be.volume == 1.5
        await svc.handle("seek", {"position": 42})
        await settle()
        assert be.plays[-1] == ("src1", 42.0, 1.5)
        await svc.handle("stop", {})
        assert svc.state == PlaybackState.STOPPED
        # Rückmeldung der gestoppten Wiedergabe darf nichts auslösen
        be.finish()
        await settle()
        assert svc.state == PlaybackState.STOPPED and len(be.plays) == 2
    run_async(main())


def test_stale_callbacks_ignored_no_double_playback():
    async def main():
        svc, be, ev = await connected_service(3)
        await svc.handle("play", {"index": 0})
        await settle()
        await svc.handle("next", {})
        await settle()
        assert be.plays[-1][0] == "src1"
        be.finish(index=0)  # Ende des alten Songs (wurde durch "next" ersetzt)
        await settle()
        assert len(be.plays) == 2 and svc.queue.current()["entry_id"] == 1
    run_async(main())


def test_previous_restarts_when_past_threshold():
    async def main():
        svc, be, ev = await connected_service(3)
        await svc.handle("play", {"index": 2})
        await settle()
        be._pos = 10.0
        await svc.handle("previous", {})
        await settle()
        assert be.plays[-1][0] == "src2"
        be._pos = 1.0
        await svc.handle("previous", {})
        await settle()
        assert be.plays[-1][0] == "src1"
    run_async(main())


def test_failed_source_is_skipped_and_reported():
    async def main():
        svc, be, ev = await connected_service(3, registry=StubRegistry(fail_sources={"src0"}))
        await svc.handle("play", {})
        await settle()
        assert be.plays[-1][0] == "src1"
        assert any(n == "error" and "T0" in d["message"] for n, d in ev)
    run_async(main())


def test_all_failing_stops_instead_of_looping():
    async def main():
        svc, be, ev = await connected_service(3, registry=StubRegistry(fail_sources={"src0", "src1", "src2"}))
        await svc.handle("set_repeat", {"mode": "all"})
        await svc.handle("play", {})
        await asyncio.sleep(0.2)
        assert svc.state == PlaybackState.STOPPED and be.plays == []
    run_async(main())


def test_empty_output_counts_as_failure():
    async def main():
        svc, be, ev = await connected_service(2)
        await svc.handle("play", {})
        await settle()
        be.finish(frames=0)
        await settle()
        assert be.plays[-1][0] == "src1"
        assert any(n == "error" for n, _ in ev)
    run_async(main())


def test_voice_lost_and_restored_resumes_position():
    async def main():
        svc, be, ev = await connected_service(2)
        await svc.handle("play", {})
        await settle()
        be._pos = 33.0
        svc.voice_lost()
        assert svc.state == PlaybackState.INTERRUPTED
        be.finish()  # abgebrochene Wiedergabe meldet Ende -> ignorieren
        await settle()
        assert svc.state == PlaybackState.INTERRUPTED
        svc.voice_restored()
        await settle()
        assert be.plays[-1] == ("src0", 33.0, 0.5)
    run_async(main())


def test_set_queue_keeps_current_while_playing():
    async def main():
        svc, be, ev = await connected_service(3)
        await svc.handle("play", {"index": 1})
        await settle()
        reordered = [tracks(3)[i] for i in (2, 1, 0)]
        await svc.handle("set_queue", {"tracks": reordered})
        assert svc.queue.current()["entry_id"] == 1
        # aktuellen Song entfernen -> nach Ende geht es mit dem Nachfolger weiter
        await svc.handle("set_queue", {"tracks": [tracks(3)[0], tracks(3)[2]]})
        be.finish()
        await settle()
        assert be.plays[-1][0] == "src2"
    run_async(main())


def test_unknown_command_and_bad_args():
    async def main():
        svc, be, ev = make_service()
        with pytest.raises(CommandError):
            await svc.handle("explode", {})
        with pytest.raises(CommandError) as e:
            await svc.handle("set_repeat", {"mode": "sometimes"})
        assert e.value.code == "bad_args"
        with pytest.raises(CommandError) as e:
            await svc.handle("set_queue", {"tracks": [{"title": "x"}]})
        assert e.value.code == "bad_args"
    run_async(main())


# ------------------------------------------------------------ IPC-Server
async def _client(port, secret):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(protocol.encode({"type": "hello", "secret": secret, "client": "test"}))
    await writer.drain()
    return reader, writer


async def _call(reader, writer, req_id, cmd, args=None):
    writer.write(protocol.encode(protocol.request(req_id, cmd, args)))
    await writer.drain()
    while True:
        msg = json.loads(await asyncio.wait_for(reader.readline(), 5))
        if msg["type"] == "response" and msg["id"] == req_id:
            return msg


def test_ipc_roundtrip_and_auth():
    async def main():
        svc, be, ev = make_service()
        server = EngineServer(svc.handle, "geheim")
        svc.emit = server.broadcast
        port = await server.start()
        # falsches Geheimnis -> Verbindung wird geschlossen
        r, w = await _client(port, "falsch")
        assert await asyncio.wait_for(r.readline(), 5) == b""
        w.close()
        r, w = await _client(port, "geheim")
        hello = json.loads(await r.readline())
        assert hello["type"] == "hello_ok"
        resp = await _call(r, w, 1, "ping")
        assert resp["ok"] and resp["result"] == {"pong": True}
        resp = await _call(r, w, 2, "play")
        assert not resp["ok"] and resp["error"]["code"] == "empty_queue"
        resp = await _call(r, w, 3, "nonsense")
        assert resp["error"]["code"] == "unknown_command"
        resp = await _call(r, w, 4, "connect", {"token": "x"})
        assert resp["ok"] and resp["result"]["bot"]["state"] == "online"
        w.close()
        await server.close()
    run_async(main())


def test_server_refuses_non_localhost():
    with pytest.raises(ValueError):
        EngineServer(lambda c, a: None, "s", host="0.0.0.0")


# ------------------------------------------------------------ echte FFmpeg-Pipeline
@needs_ffmpeg
def test_real_ffmpeg_pipeline_local_mp4_and_url(runtime_config, media_dir, http_server):
    async def main():
        reg = SourceRegistry(runtime_config)
        local = reg.inspect(str(media_dir / "song.mp4"))
        remote = reg.inspect(f"{http_server}/tone.mp3")
        be = PipeBackend(runtime_config.ffmpeg)
        svc, _, ev = make_service(registry=reg, backend=be)
        items = []
        for i, m in enumerate((local, remote)):
            d = dict(m.__dict__, entry_id=i, song_id=str(i))
            items.append(d)
        await svc.handle("set_queue", {"tracks": items})
        await svc.handle("play", {})
        for _ in range(200):
            await asyncio.sleep(0.05)
            if svc.state == PlaybackState.STOPPED and len(be.plays) == 2:
                break
        assert len(be.plays) == 2, ev
        # 3 s bzw. 2 s Audio bei 48 kHz Stereo s16le
        assert abs(be.bytes_read[0] - 3 * 192000) < 192000 * 0.2
        assert abs(be.bytes_read[1] - 2 * 192000) < 192000 * 0.2
        assert not [d for n, d in ev if n == "error"]
    run_async(main())


@needs_ffmpeg
def test_real_ffmpeg_seek(runtime_config, media_dir):
    from src.audio.ffmpeg import build_pcm_command
    import subprocess
    cmd = build_pcm_command(runtime_config.ffmpeg, PlayableInput(str(media_dir / "song.mp4"), False), start_at=2.0)
    out = subprocess.run(cmd, capture_output=True, timeout=30).stdout
    assert abs(len(out) - 192000) < 192000 * 0.25


def test_media_saved_is_forwarded_as_event():
    svc, be, ev = make_service()
    svc.media_saved(["D:\\songs\\a.mp3"])
    assert ("media_saved", {"files": ["D:\\songs\\a.mp3"]}) in ev
