"""Prüft DiscordBackend gegen eine minimale Nachbildung der discord.py-API.

Ist das echte discord.py installiert, wird die Nachbildung trotzdem verwendet (nur für diesen Test),
damit kein Netzwerkzugriff nötig ist.
"""
import asyncio
import importlib
import sys
import types

import pytest

from src.sources.base import PlayableInput

from .conftest import run_async


def build_stub():
    d = types.ModuleType("discord")

    class LoginFailure(Exception): ...
    class PrivilegedIntentsRequired(Exception): ...
    class ClientException(Exception): ...

    class Intents:
        @classmethod
        def none(cls):
            return cls()

    class Perms:
        def __init__(self, **kw):
            self.view_channel = kw.get("view_channel", True)
            self.connect = kw.get("connect", True)
            self.speak = kw.get("speak", True)
            self.move_members = False

    class Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)

        def __str__(self):
            return getattr(self, "name", "obj")

    class AudioSource:
        def cleanup(self): ...

    class DMChannel:
        def __init__(self):
            self.sent = []

        async def send(self, text):
            self.sent.append(text)

    class FFmpegPCMAudio(AudioSource):
        instances = []

        def __init__(self, source, *, executable, before_options, options):
            self.source, self.executable, self.before, self.options = source, executable, before_options, options
            FFmpegPCMAudio.instances.append(self)
            self.left = 10

        def read(self):
            if self.left <= 0:
                return b""
            self.left -= 1
            return b"\x00" * 3840

    class PCMVolumeTransformer(AudioSource):
        def __init__(self, original, volume=1.0):
            self.original, self.volume = original, volume

        def read(self):
            return self.original.read()

        def cleanup(self):
            self.original.cleanup()

    class VoiceClient:
        def __init__(self, channel):
            self.channel, self.guild = channel, channel.guild
            self._connected, self._playing, self._paused, self._source, self._after = True, False, False, None, None
            self.play_kwargs = None

        def is_connected(self): return self._connected
        def is_playing(self): return self._playing
        def is_paused(self): return self._paused

        def play(self, source, *, after, **kw):
            if self._playing:
                raise ClientException("Already playing audio.")
            self._source, self._after, self._playing, self.play_kwargs = source, after, True, kw

        def run_to_end(self):
            while self._source.read():
                pass
            self._playing = False
            self._after(None)

        def stop(self):
            if self._playing or self._paused:
                self._playing = self._paused = False
                self._after(None)

        def pause(self): self._paused, self._playing = True, False
        def resume(self): self._paused, self._playing = False, True

        async def move_to(self, channel):
            self.channel = channel

        async def disconnect(self, force=False):
            self._connected = False
            self.guild.voice_client = None

    class VoiceChannel(Obj):
        def permissions_for(self, member):
            return self.perms

        async def connect(self, *, timeout, reconnect, self_deaf, self_mute):
            assert self_deaf is False and self_mute is False
            if getattr(self, "hang", False):
                raise asyncio.TimeoutError()
            vc = VoiceClient(self)
            self.guild.voice_client = vc
            return vc

    class Client:
        def __init__(self, *, intents):
            assert intents.guilds and intents.voice_states and intents.dm_messages
            self.intents = intents
            self.user = None
            self.guilds = []
            self._closed = asyncio.Event()

        async def start(self, token, reconnect=True):
            if token == "bad":
                raise LoginFailure("Improper token")
            self.user = Obj(id=999, name="BangerBot#1")
            g = Obj(id=1, name="Server", voice_client=None, me=Obj(id=999))
            ok = VoiceChannel(id=10, name="Musik", guild=g, category=None, position=0, members=[], user_limit=0,
                              bitrate=96000, perms=Perms())
            mute = VoiceChannel(id=11, name="Stumm", guild=g, category=None, position=1, members=[], user_limit=0,
                                bitrate=64000, perms=Perms(speak=False))
            g.voice_channels = [ok, mute]
            g.get_channel = lambda cid: {10: ok, 11: mute}.get(cid)
            self.guilds = [g]
            await self.on_ready()
            await self._closed.wait()

        def get_guild(self, gid):
            return next((g for g in self.guilds if g.id == gid), None)

        async def close(self):
            self._closed.set()

    for name, obj in list(locals().items()):
        if not name.startswith("_") and name not in ("d", "types"):
            setattr(d, name, obj)
    d.Guild = Obj
    return d


@pytest.fixture
def backend_mod(monkeypatch):
    stub = build_stub()
    monkeypatch.setitem(sys.modules, "discord", stub)
    nacl = types.ModuleType("nacl")
    davey = types.ModuleType("davey")
    monkeypatch.setitem(sys.modules, "nacl", nacl)
    monkeypatch.setitem(sys.modules, "davey", davey)
    for m in ("src.discord_bot.audio_source", "src.discord_bot.backend"):
        sys.modules.pop(m, None)
    mod = importlib.import_module("src.discord_bot.backend")
    monkeypatch.setattr(mod, "UNMUTE_CHECK_DELAY", 0)
    yield mod, stub
    for m in ("src.discord_bot.audio_source", "src.discord_bot.backend"):
        sys.modules.pop(m, None)


class Listener:
    def __init__(self):
        self.lost = self.restored = self.changes = 0
        self.errors = []

    def backend_changed(self): self.changes += 1
    def backend_error(self, code, msg): self.errors.append(code)
    def voice_lost(self): self.lost += 1
    def voice_restored(self): self.restored += 1


def test_connect_join_play_and_leave(backend_mod):
    mod, stub = backend_mod

    async def main():
        be = mod.DiscordBackend("ffmpeg.exe")
        be.listener = Listener()
        await be.connect("good")
        assert be.bot_state == "online" and be.bot_user == "BangerBot#1"
        assert await be.list_guilds() == [{"id": "1", "name": "Server"}]
        chans = await be.list_channels("1")
        assert chans[0]["can_join"] and not chans[1]["can_join"]
        assert chans[1]["missing_permissions"] == ["Speak"]
        with pytest.raises(mod.BackendError) as e:
            await be.join("1", "11")
        assert e.value.code == "missing_permissions"
        await be.join("1", "10")
        assert be.voice_connected and be.voice_info()["channel"] == {"id": "10", "name": "Musik"}

        finished = []
        await be.play(PlayableInput("C:\\Musik\\a b.mp4", False), 12.0, 0.7, lambda err, fr: finished.append((err, fr)))
        pcm = stub.FFmpegPCMAudio.instances[-1]
        assert pcm.source == "C:\\Musik\\a b.mp4"  # Pfad mit Leerzeichen bleibt ein Argument
        assert "-ss 12.000" in pcm.before and "-protocol_whitelist file" in pcm.before
        assert pcm.options == "-vn -sn -dn"
        vc = be._vc
        assert vc.play_kwargs["bitrate"] == 96 and vc.play_kwargs["signal_type"] == "music"
        be.set_volume(0.3)
        assert be._current.inner.volume == 0.3
        vc.run_to_end()
        assert finished == [(None, 10)]

        # zweiter Start stoppt den ersten (keine Doppelwiedergabe)
        await be.play(PlayableInput("https://cdn1.suno.ai/x.mp3", True), 0, 1, lambda e, f: finished.append(("1", f)))
        await be.play(PlayableInput("https://cdn1.suno.ai/y.mp3", True), 0, 1, lambda e, f: finished.append(("2", f)))
        assert finished[-1] == ("1", 0)
        assert "-reconnect 1" in stub.FFmpegPCMAudio.instances[-1].before
        await be.leave()
        assert not be.voice_connected and be.voice_info()["state"] == "disconnected"
        await be.disconnect()
        assert be.bot_state == "offline"
    run_async(main())


def test_invalid_token(backend_mod):
    mod, _ = backend_mod

    async def main():
        be = mod.DiscordBackend("ffmpeg")
        with pytest.raises(mod.BackendError) as e:
            await be.connect("bad")
        assert e.value.code == "invalid_token" and be.bot_state == "error"
    run_async(main())


def test_voice_timeout_and_reconnect(backend_mod, monkeypatch):
    mod, _ = backend_mod
    monkeypatch.setattr(mod, "RECONNECT_DELAYS", (0.01, 0.01))

    async def main():
        be = mod.DiscordBackend("ffmpeg")
        lis = Listener()
        be.listener = lis
        await be.connect("good")
        guild = be._client.guilds[0]
        guild.get_channel(10).hang = True
        with pytest.raises(mod.BackendError) as e:
            await be.join("1", "10")
        assert e.value.code == "voice_timeout"
        guild.get_channel(10).hang = False
        await be.join("1", "10")
        # Bot wird aus dem Kanal geworfen
        be._vc._connected = False
        be._on_own_voice_update(types.SimpleNamespace(channel=guild.get_channel(10)),
                                types.SimpleNamespace(channel=None))
        assert lis.lost == 1 and be.voice_info()["state"] == "reconnecting"
        await asyncio.sleep(0.1)
        assert lis.restored == 1 and be.voice_connected
        # absichtliches Verlassen löst keine Wiederverbindung aus
        await be.leave()
        be._on_own_voice_update(types.SimpleNamespace(channel=guild.get_channel(10)),
                                types.SimpleNamespace(channel=None))
        assert lis.lost == 1
        await be.disconnect()
    run_async(main())


def test_missing_voice_dependencies(backend_mod, monkeypatch):
    mod, _ = backend_mod

    async def main():
        be = mod.DiscordBackend("ffmpeg")
        be._missing_deps = ["davey"]
        await be.connect("good")
        with pytest.raises(mod.BackendError) as e:
            await be.join("1", "10")
        assert e.value.code == "voice_deps_missing"
        await be.disconnect()
    run_async(main())


def test_self_mute_is_lifted_and_server_mute_reported(backend_mod):
    mod, _ = backend_mod

    async def main():
        be = mod.DiscordBackend("ffmpeg")
        lis = Listener()
        be.listener = lis
        await be.connect("good")
        guild = be._client.guilds[0]
        calls = []

        async def change_voice_state(**kw):
            calls.append(kw)
        guild.change_voice_state = change_voice_state
        guild.me.voice = types.SimpleNamespace(self_mute=True, self_deaf=True, mute=True, deaf=False)
        await be.join("1", "10")
        assert calls and calls[0]["self_mute"] is False and calls[0]["self_deaf"] is False
        assert "server_muted" in lis.errors
        await be.disconnect()
    run_async(main())


def test_dm_messages_are_routed_to_downloader(backend_mod, monkeypatch, tmp_path):
    mod, stub = backend_mod
    from src.config.settings import DmDownloadConfig
    uid = 123456789012345678
    cfg = DmDownloadConfig(tmp_path / "songs", frozenset({uid}), 5 * 1024 * 1024, 2, 10)

    async def main():
        be = mod.DiscordBackend("ffmpeg", None)
        lis = Listener()
        lis.saved = []
        lis.media_saved = lis.saved.extend
        be.listener = lis
        be.dm_handler.config_provider = lambda: cfg

        class Fetch:
            async def stream(self, url):
                yield b"ID3\x04" + b"\x00" * 500
        be.dm_handler.fetcher = Fetch()
        await be.connect("good")
        ch = stub.DMChannel()
        att = types.SimpleNamespace(filename="neu.mp3", size=504, content_type="audio/mpeg",
                                    url="https://cdn.discordapp.com/a/b/neu.mp3")
        msg = types.SimpleNamespace(author=types.SimpleNamespace(id=uid, bot=False), guild=None, channel=ch,
                                    attachments=[att])
        await be._client.on_message(msg)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if ch.sent:
                break
        assert ch.sent and ch.sent[0].startswith("✅")
        assert lis.saved and lis.saved[0].endswith("neu.mp3")
        # Server-Nachricht: keine Aktion
        server_msg = types.SimpleNamespace(author=msg.author, guild=object(), channel=ch, attachments=[att])
        await be._client.on_message(server_msg)
        await asyncio.sleep(0.05)
        assert len(ch.sent) == 1
        await be.disconnect()
    run_async(main())
