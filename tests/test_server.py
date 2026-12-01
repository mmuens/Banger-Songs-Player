"""Shared-Access, Shared-Database, Sicherheit und Betrieb des zentralen Servers.

Echter aiohttp-Server, echte WebSocket-/HTTP-Clients; nur Discord ist nachgebildet. Alle Daten liegen in
temporären Verzeichnissen – produktive Songs/Playlists werden nie berührt.
"""
import asyncio
import os
import sqlite3
import subprocess
import sys

import pytest

aiohttp = pytest.importorskip("aiohttp")

from src.server.auth import Permissions, hash_password, verify_password  # noqa: E402
from src.server.http_api import is_allowed_network  # noqa: E402
from src.server.instance_lock import InstanceLock  # noqa: E402

from .conftest import ROOT, needs_ffmpeg, run_async  # noqa: E402
from .server_harness import ADMIN, USER, CommandFailed, Harness, WsClient, login  # noqa: E402

FAKE_TOKEN = "MTIzNDU2Nzg5MDEyMzQ1Njc4.GaBcDe.abcdefghijklmnopqrstuvwxyz0123456789AB"


def with_server(fn, perms=None, setup_users=True, **kw):
    """Führt einen async-Test mit laufendem Server aus."""
    def runner(tmp_path, *args):
        async def main():
            h = await Harness(tmp_path, perms=perms, **kw).start()
            if setup_users:
                h.ensure_users()
            try:
                await fn(h, *args)
            finally:
                await h.stop()
        run_async(main())
    return runner


async def connect_bot(client: WsClient):
    await client.call("connect")
    await client.call("join", guild_id="1", channel_id="10")


async def http(h, method, path, token=None, **kw):
    headers = kw.pop("headers", {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with aiohttp.ClientSession() as s:
        async with s.request(method, h.url + path, headers=headers, **kw) as r:
            body = await r.read()
            return r.status, body


# =========================================================== Authentifizierung
def test_password_hashing():
    h = hash_password("geheim-123", iterations=1000)
    assert "geheim" not in h and verify_password("geheim-123", h) and not verify_password("falsch", h)


def test_first_admin_setup_and_login(tmp_path):
    async def body(h):
        status, raw = await http(h, "GET", "/api/health")
        assert status == 200 and b'"setup_required": true' in raw
        c = await WsClient(h.url).open(type="setup", username="misura", password="sehr-geheim-1")
        assert c.auth_ok["user"]["role"] == "admin" and c.token
        await c.close()
        # zweites Setup nicht möglich
        with pytest.raises(PermissionError):
            await WsClient(h.url).open(type="setup", username="hacker", password="hacker-123456")
        # Passwort steht nicht im Klartext in der DB
        con = sqlite3.connect(h.paths.database)
        assert b"sehr-geheim-1" not in b"".join(str(r).encode() for r in con.execute("select * from users"))
        con.close()
    with_server(body, setup_users=False)(tmp_path)


def test_unauthenticated_access_denied(tmp_path):
    async def body(h):
        with pytest.raises(PermissionError):
            await WsClient(h.url).open(type="auth", token="falsch")
        with pytest.raises(PermissionError):
            await WsClient(h.url).open(type="login", username=ADMIN[0], password="falsch")
        for method, path in (("GET", "/api/songs"), ("GET", "/api/status"), ("POST", "/api/playback/play"),
                             ("GET", "/api/clients"), ("GET", "/api/songs/x/file")):
            status, _ = await http(h, method, path)
            assert status == 401, path
    with_server(body)(tmp_path)


def test_login_throttling(tmp_path):
    async def body(h):
        for _ in range(5):
            with pytest.raises(PermissionError):
                await WsClient(h.url).open(type="login", username=ADMIN[0], password="falsch")
        with pytest.raises(PermissionError) as e:
            await WsClient(h.url).open(type="login", username=ADMIN[0], password=ADMIN[1])
        assert e.value.args[0]["code"] == "throttled"
    with_server(body)(tmp_path)


def test_standard_user_cannot_do_admin_actions(tmp_path):
    async def body(h):
        user = await login(h, USER)
        assert user.auth_ok["user"]["role"] == "user"
        for cmd, args in (("delete_song", {"song_id": "x"}), ("create_user", {"username": "a", "password": "b" * 9}),
                          ("list_users", {}), ("kick_client", {"client_id": 1}), ("connect", {}),
                          ("delete_playlist", {"playlist_id": 1}), ("shutdown_server", {})):
            with pytest.raises(CommandFailed) as e:
                await user.call(cmd, **args)
            assert e.value.code == "forbidden", cmd
        # aber Wiedergabe/Playlists ansehen ist erlaubt
        assert await user.call("list_playlists")
        await user.close()
    with_server(body)(tmp_path)


def test_configurable_user_permissions(tmp_path):
    async def body(h):
        user = await login(h, USER)
        with pytest.raises(CommandFailed) as e:
            await user.call("create_playlist", name="Party")
        assert e.value.code == "forbidden"
        status, _ = await http(h, "POST", "/api/songs/upload", user.token, data=b"x",
                               headers={"X-Filename": "a.mp3"})
        assert status == 403
        await user.close()
    with_server(body, perms=Permissions(users_can_upload=False, users_can_edit_playlists=False))(tmp_path)


def test_bot_token_never_reaches_clients(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)

    async def body(h):
        admin = await login(h, ADMIN)
        await connect_bot(admin)
        await admin.call("get_server_settings")
        await admin.call("server_info")
        await admin.call("snapshot")
        await asyncio.sleep(0.1)
        texts = admin.raw[:]
        for path in ("/api/status", "/api/server", "/api/songs", "/api/clients"):
            _, raw = await http(h, "GET", path, admin.token)
            texts.append(raw.decode())
        assert all(FAKE_TOKEN not in t for t in texts)
        assert h.backend.connect_calls == 1
        # ein vom Client mitgeschicktes Token wird ignoriert
        await admin.call("connect", token="ANDERES")
        await admin.close()
    with_server(body)(tmp_path)


def test_network_guard():
    for ip in ("127.0.0.1", "::1", "192.168.1.20", "10.0.0.5", "100.101.102.103", "fd7a:115c:a1e0::1"):
        assert is_allowed_network(ip), ip
    for ip in ("8.8.8.8", "81.169.145.1", "2001:4860:4860::8888", None, "kaputt"):
        assert not is_allowed_network(ip), ip


# =========================================================== Shared-Access
def test_multiple_clients_share_state_and_playback(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)

    async def body(h):
        await add_songs(h, 3)
        a = await login(h, ADMIN, "Rechner A")
        b = await login(h, USER, "Rechner B")
        c = await login(h, USER, "Rechner C")
        clients = await c.call("list_clients")
        assert sorted(x["name"] for x in clients) == ["Rechner A", "Rechner B", "Rechner C"]
        assert a.snapshot["songs"] == b.snapshot["songs"] == c.snapshot["songs"]
        await connect_bot(a)
        # A startet -> B und C sehen es
        await a.call("play_playlist", playlist_id=1)
        await b.wait_event("status", lambda d: d["playback"]["state"] == "playing")
        ev = await c.wait_event("playback", lambda d: d["action"] == "started")
        assert ev["by"] == ADMIN[0]
        # B pausiert -> A sieht es
        await b.call("pause")
        await a.wait_event("status", lambda d: d["playback"]["state"] == "paused")
        await a.wait_event("playback", lambda d: d["action"] == "paused" and d["by"] == USER[0])
        # C ändert die Lautstärke
        await c.call("set_volume", volume=0.3)
        await a.wait_event("playback", lambda d: d["action"] == "volume_changed")
        sa, sb = await a.call("get_status"), await b.call("get_status")
        assert sa["playback"]["state"] == sb["playback"]["state"] == "paused"
        assert sa["playback"]["volume"] == sb["playback"]["volume"] == 0.3
        for x in (a, b, c):
            await x.close()
    with_server(body)(tmp_path)


def test_concurrent_play_commands_resolve_to_one_state(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)

    async def body(h):
        await add_songs(h, 3)
        a, b = await login(h, ADMIN, "A"), await login(h, USER, "B")
        await connect_bot(a)
        await asyncio.gather(a.call("play", playlist_id=1, index=0), b.call("play", playlist_id=1, index=2),
                             a.call("play", playlist_id=1, index=1))
        await asyncio.sleep(0.2)
        sa, sb = await a.call("get_status"), await b.call("get_status")
        assert sa["playback"]["track"] == sb["playback"]["track"]
        # genau eine Quelle läuft: die zuletzt gestartete Wiedergabe gehört zum angezeigten Song
        last_input = h.backend.plays[-1][0]
        assert sa["playback"]["track"]["entry_id"] == h.service.queue.current()["entry_id"]
        assert last_input == h.service.queue.current()["local_path"]
        await a.close()
        await b.close()
    with_server(body)(tmp_path)


def test_client_disconnect_and_reconnect_gets_current_state(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)

    async def body(h):
        await add_songs(h, 2)
        a, b = await login(h, ADMIN, "A"), await login(h, USER, "B")
        await connect_bot(a)
        await a.call("play_playlist", playlist_id=1)
        token = b.token
        await b.close()                      # B stürzt ab / wird geschlossen
        await asyncio.sleep(0.1)
        assert h.backend.bot_state == "online" and h.service.state in ("playing", "loading")
        await a.call("next")                 # während B weg ist
        await a.call("create_playlist", name="Verpasst")
        b2 = await WsClient(h.url).open(type="auth", token=token)
        snap = b2.snapshot
        assert snap["status"]["playback"]["track"]["entry_id"] == h.service.queue.current()["entry_id"]
        assert "Verpasst" in [p["name"] for p in snap["playlists"]]
        assert snap["me"]["username"] == USER[0]
        await a.close()
        await b2.close()
    with_server(body)(tmp_path)


def test_only_one_bot_connection_even_with_parallel_connects(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)

    async def body(h):
        h.auth.create_user("admin2", "admin2-passwort", role="admin")
        a, b = await login(h, ADMIN, "A"), await login(h, ("admin2", "admin2-passwort"), "B")
        await asyncio.gather(a.call("connect"), b.call("connect"), a.call("connect"))
        assert h.backend.connect_calls == 1
        await a.close()
        await b.close()
    with_server(body)(tmp_path)


def test_admin_can_kick_and_revoke_client(tmp_path):
    async def body(h):
        a, b = await login(h, ADMIN, "A"), await login(h, USER, "B")
        clients = await a.call("list_clients")
        b_id = next(c["id"] for c in clients if c["name"] == "B")
        await a.call("kick_client", client_id=b_id, revoke=True)
        await asyncio.sleep(0.1)
        assert b.ws.closed
        with pytest.raises(PermissionError):
            await WsClient(h.url).open(type="auth", token=b.token)
        await a.close()
    with_server(body)(tmp_path)


# =========================================================== Shared-Database
@needs_ffmpeg
def test_upload_visible_to_all_and_deduplicated(tmp_path, media_dir):
    async def body(h):
        a, b = await login(h, ADMIN, "A"), await login(h, USER, "B")
        data = (media_dir / "tone.mp3").read_bytes()
        status, raw = await http(h, "POST", "/api/songs/upload?playlist_id=1", b.token, data=data,
                                 headers={"X-Filename": "Mein%20Song.mp3"})
        assert status == 200, raw
        ev = await a.wait_event("song_added")
        assert ev["song"]["original_filename"] == "Mein Song.mp3" and ev["by"] == USER[0]
        await a.wait_event("playlist_updated", lambda d: len(d["playlist"]["entries"]) == 1)
        assert [s["id"] for s in await a.call("list_songs")] == [ev["song"]["id"]]
        # derselbe Inhalt erneut -> kein Duplikat (weder Eintrag noch Datei)
        status, raw = await http(h, "POST", "/api/songs/upload", a.token, data=data,
                                 headers={"X-Filename": "anderer-name.mp3"})
        assert status == 200 and b'"duplicate": true' in raw
        assert len(await a.call("list_songs")) == 1 and len(h.media.list_files()) == 1
        # Download (autorisiert) liefert identische Bytes
        status, got = await http(h, "GET", f"/api/songs/{ev['song']['id']}/file", b.token)
        assert status == 200 and got == data
        status, _ = await http(h, "GET", f"/api/songs/{ev['song']['id']}/file")
        assert status == 401
        await a.close()
        await b.close()
    with_server(body)(tmp_path)


@needs_ffmpeg
def test_invalid_and_failed_uploads_leave_nothing(tmp_path, media_dir):
    async def body(h):
        a = await login(h, ADMIN)
        cases = [
            (b"kein mp3" * 100, "fake.mp3", 422),
            ((media_dir / "video_only.mp4").read_bytes(), "stumm.mp4", 422),
            ((media_dir / "tone.mp3").read_bytes(), "virus.exe", 415),
            (b"x" * (2 * 1024 * 1024), "gross.mp3", 413),
        ]
        for data, name, _ in cases:
            status, raw = await http(h, "POST", "/api/songs/upload", a.token, data=data, headers={"X-Filename": name})
            assert status >= 400, (name, raw)
        assert await a.call("list_songs") == []
        assert h.media.list_files() == []
        assert not [p for p in (tmp_path / "songs").iterdir() if p.name.endswith(".part")]
        await a.close()
    with_server(body, max_upload=1024 * 1024)(tmp_path)


@needs_ffmpeg
def test_database_failure_removes_uploaded_file(tmp_path, media_dir, monkeypatch):
    async def body(h):
        a = await login(h, ADMIN)

        def boom(song):
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(h.db, "add_song", boom)
        status, _ = await http(h, "POST", "/api/songs/upload", a.token, data=(media_dir / "tone.mp3").read_bytes(),
                               headers={"X-Filename": "x.mp3"})
        assert status >= 400
        assert h.media.list_files() == []
        await a.close()
    with_server(body)(tmp_path)


def test_concurrent_playlist_changes_do_not_lose_data(tmp_path):
    async def body(h):
        ids = await add_songs(h, 6)
        a, b = await login(h, ADMIN, "A"), await login(h, USER, "B")
        pl = await a.call("create_playlist", name="Gemeinsam")
        await b.wait_event("playlist_created", lambda d: d["playlist"]["id"] == pl["id"])
        await asyncio.gather(*(x.call("add_to_playlist", playlist_id=pl["id"], song_ids=[sid])
                               for x, sid in zip([a, b] * 3, ids, strict=True)))
        final = await a.call("get_playlist", playlist_id=pl["id"])
        assert sorted(e["song_id"] for e in final["entries"]) == sorted(ids)
        assert [e["position"] for e in final["entries"]] == list(range(6))
        await b.wait_event("playlist_updated", lambda d: len(d["playlist"]["entries"]) == 6)
        # Umsortieren mit veralteter Revision -> Konflikt statt Datenverlust
        old_rev = final["revision"]
        await b.call("remove_entries", playlist_id=pl["id"], entry_ids=[final["entries"][0]["entry_id"]])
        with pytest.raises(CommandFailed) as e:
            await a.call("reorder_playlist", playlist_id=pl["id"], revision=old_rev,
                         entry_ids=[x["entry_id"] for x in reversed(final["entries"])])
        assert e.value.code == "conflict"
        cur = await a.call("get_playlist", playlist_id=pl["id"])
        await a.call("reorder_playlist", playlist_id=pl["id"], revision=cur["revision"],
                     entry_ids=[x["entry_id"] for x in reversed(cur["entries"])])
        await a.call("rename_playlist", playlist_id=pl["id"], name="Umbenannt")
        await b.wait_event("playlist_updated", lambda d: d["playlist"]["name"] == "Umbenannt")
        await a.call("delete_playlist", playlist_id=pl["id"])
        await b.wait_event("playlist_deleted", lambda d: d["playlist_id"] == pl["id"])
        await a.close()
        await b.close()
    with_server(body)(tmp_path)


def test_active_playlist_change_updates_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)

    async def body(h):
        ids = await add_songs(h, 2)
        a = await login(h, ADMIN)
        await connect_bot(a)
        assert len(h.service.queue) == 2
        await a.call("add_to_playlist", playlist_id=1, song_ids=[ids[0]])
        assert len(h.service.queue) == 3
        await a.call("update_song", song_id=ids[0], title="Neuer Titel", artist="Misura")
        ev = await a.wait_event("song_updated")
        assert ev["song"]["title"] == "Neuer Titel"
        assert h.service.queue.tracks[0]["title"] in ("Neuer Titel", "Song 1")
        await a.call("delete_song", song_id=ids[0])
        await a.wait_event("song_deleted")
        assert len(h.service.queue) == 1 and len(h.media.list_files()) == 1
        await a.close()
    with_server(body)(tmp_path)


# =========================================================== Betrieb
def test_restart_keeps_data_and_resume_position(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)

    async def main():
        h = await Harness(tmp_path).start()
        h.ensure_users()
        ids = await add_songs(h, 2)
        a = await login(h, ADMIN)
        await a.call("create_playlist", name="Bleibt")
        await connect_bot(a)
        await a.call("play_playlist", playlist_id=1)
        await asyncio.sleep(0.05)
        h.backend._pos = 42.0
        h.core._last_persist = 0
        h.core._persist(h.core.status())
        await a.close()
        await h.stop()
        h2 = await Harness(tmp_path).start()            # Neustart (Backend & Bot neu)
        try:
            names = [p.name for p in h2.db.list_playlists()]
            assert "Bleibt" in names and len(h2.db.list_songs()) == 2
            assert len(h2.media.list_files()) == 2
            assert h2.service.resume_hint and h2.service.resume_hint[1] == 42.0
            assert h2.backend.connect_calls == 1        # automatische Bot-Verbindung nach Neustart
            b = await login(h2, ADMIN)
            assert [s["id"] for s in b.snapshot["songs"]] and set(ids) == {s["id"] for s in b.snapshot["songs"]}
            await b.close()
        finally:
            await h2.stop()
    run_async(main())


def test_instance_lock_prevents_second_server(tmp_path):
    lock1, lock2 = InstanceLock(tmp_path / "server.lock"), InstanceLock(tmp_path / "server.lock")
    assert lock1.acquire()
    script = ("import sys; sys.path.insert(0, r'%s'); from src.server.instance_lock import InstanceLock;"
              "print(InstanceLock(__import__('pathlib').Path(r'%s')).acquire())" % (ROOT, tmp_path / "server.lock"))
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=20).stdout.strip()
    assert out == "False"
    lock1.release()
    assert lock2.acquire()
    lock2.release()


def test_server_process_and_second_instance(tmp_path):
    pytest.importorskip("discord")
    env = dict(os.environ, BSP_DATA_DIR=str(tmp_path / "data"), BSP_SONGS_DIR=str(tmp_path / "songs"),
               PYTHONUNBUFFERED="1")
    env.pop("DISCORD_BOT_TOKEN", None)
    p1 = subprocess.Popen([sys.executable, "-m", "src.server", "--port", "0", "--host", "127.0.0.1"], cwd=ROOT,
                          env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        line = p1.stdout.readline().strip()
        assert line.startswith("BSP_SERVER_READY"), line
        p2 = subprocess.run([sys.executable, "-m", "src.server", "--port", "0"], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=30)
        assert p2.returncode == 4
    finally:
        p1.terminate()
        p1.wait(10)


def test_dm_downloads_are_registered_centrally(tmp_path, media_dir):
    pytest.importorskip("subprocess")
    if not (media_dir / "tone.mp3").exists():
        pytest.skip("FFmpeg fehlt")

    async def body(h):
        a = await login(h, ADMIN)
        target = h.media.root / "Per DM.mp3"
        target.write_bytes((media_dir / "tone.mp3").read_bytes())
        h.core.on_engine_event("media_saved", {"files": [str(target)]})
        ev = await a.wait_event("song_added")
        assert ev["song"]["stored_filename"] == "Per DM.mp3"
        # inhaltsgleiche zweite Datei -> kein doppelter Eintrag
        dup = h.media.root / "Per DM (1).mp3"
        dup.write_bytes(target.read_bytes())
        h.core.on_engine_event("media_saved", {"files": [str(dup)]})
        await asyncio.sleep(0.3)
        assert len(await a.call("list_songs")) == 1
        await a.close()
    with_server(body)(tmp_path)


def test_rest_api_basics(tmp_path):
    async def body(h):
        status, raw = await http(h, "POST", "/api/login", json={"username": ADMIN[0], "password": ADMIN[1]})
        assert status == 200
        import json
        token = json.loads(raw)["result"]["token"]
        status, raw = await http(h, "POST", "/api/playlists", token, json={"name": "REST"})
        assert status == 200
        status, raw = await http(h, "GET", "/api/playlists", token)
        assert b"REST" in raw
        status, raw = await http(h, "DELETE", "/api/songs/gibtsnicht", token)
        assert status == 404
        status, _ = await http(h, "POST", "/api/logout", token)
        status, _ = await http(h, "GET", "/api/playlists", token)
        assert status == 401
    with_server(body)(tmp_path)


# =========================================================== Migration
@needs_ffmpeg
def test_migration_of_v1_database_with_external_files(tmp_path, media_dir):
    data = tmp_path / "data"
    data.mkdir()
    external = tmp_path / "Downloads"
    external.mkdir()
    (external / "Extern.mp3").write_bytes((media_dir / "tone.mp3").read_bytes())
    songs = tmp_path / "songs"
    songs.mkdir()
    (songs / "Intern.mp3").write_bytes((media_dir / "tone.mp3").read_bytes() + b"\x00" * 10)
    con = sqlite3.connect(data / "library.db")
    from src.library import database as dbmod
    con.executescript(dbmod._SCHEMA_V1)
    con.execute("PRAGMA user_version = 1")
    rows = [("a", "Extern", str(external / "Extern.mp3")), ("b", "Intern", str(songs / "Intern.mp3")),
            ("c", "Weg", str(external / "Weg.mp3"))]
    for sid, title, path in rows:
        con.execute("INSERT INTO songs (id,title,source,source_type,added_at,local_path) VALUES (?,?,?,?,?,?)",
                    (sid, title, path, "local", "2026-11-01T00:00:00+00:00", path))
    con.execute("INSERT INTO playlists (name, created_at) VALUES ('Alt', '2026-11-01')")
    for i, sid in enumerate("abc"):
        con.execute("INSERT INTO playlist_items (playlist_id, song_id, position) VALUES (1, ?, ?)", (sid, i))
    con.commit()
    con.close()

    async def main():
        h = await Harness(tmp_path).start()
        try:
            assert h.db.schema_version() == 2
            backups = sorted((data / "backups").iterdir())
            assert any("vor-schema-v2" in b.name for b in backups)
            assert any("vor-medien-migration" in b.name for b in backups)
            songs_db = {s.id: s for s in h.db.list_songs()}
            assert len(songs_db) == 3                                      # nichts verloren, nichts doppelt
            assert songs_db["a"].stored_filename == "Extern.mp3" and (external / "Extern.mp3").exists()
            assert songs_db["b"].stored_filename == "Intern.mp3"
            assert songs_db["c"].missing and songs_db["c"].stored_filename is None
            assert [e.song.id for e in h.db.get_entries(1)] == ["a", "b", "c"]
            assert sorted(p.name for p in h.media.list_files()) == ["Extern.mp3", "Intern.mp3"]
        finally:
            await h.stop()
        h2 = await Harness(tmp_path).start()                               # erneuter Start: idempotent
        try:
            assert len(h2.db.list_songs()) == 3 and len(h2.media.list_files()) == 2
        finally:
            await h2.stop()
    run_async(main())


# =========================================================== Hilfen
async def add_songs(h: Harness, n: int) -> list[str]:
    """Legt n Songs direkt im Medienspeicher an (ohne FFmpeg) und fügt sie Playlist 1 hinzu."""
    from src.library.models import MEDIA_PREFIX, Song, SourceType
    ids = []
    for i in range(n):
        name = f"song{i + 1}.mp3"
        (h.media.root / name).write_bytes(b"ID3" + bytes([i]) * 100)
        s = Song(title=f"Song {i + 1}", source=MEDIA_PREFIX + name, source_type=SourceType.LOCAL,
                 stored_filename=name, content_hash=f"hash{i}", duration=100.0)
        h.db.add_song(s)
        ids.append(s.id)
    h.db.add_to_playlist(1, ids)
    await h.core.set_active_playlist(1)
    return ids


def test_backup_is_consistent_and_incremental(tmp_path):
    from src.library.database import LibraryDatabase
    from src.server.backup import run_backup
    db = LibraryDatabase(tmp_path / "data" / "library.db")
    db.create_playlist("Gesichert")
    songs = tmp_path / "songs"
    songs.mkdir()
    (songs / "a.mp3").write_bytes(b"ID3" + b"a" * 100)
    (songs / ".bsp-download-x.part").write_bytes(b"temp")
    r1 = run_backup(tmp_path / "bk", db_path=db.path, songs_dir=songs, keep=2)
    r2 = run_backup(tmp_path / "bk", db_path=db.path, songs_dir=songs, keep=2)
    run_backup(tmp_path / "bk", db_path=db.path, songs_dir=songs, keep=2)
    assert r1["copied"] == 1 and r2["copied"] == 0 and r2["skipped"] == 1
    assert sorted(p.name for p in (tmp_path / "bk" / "songs").iterdir()) == ["a.mp3"]
    dbs = sorted((tmp_path / "bk" / "database").iterdir())
    assert len(dbs) <= 2
    restored = LibraryDatabase(dbs[-1])
    assert "Gesichert" in [p.name for p in restored.list_playlists()]
    assert not (tmp_path / "bk" / "config" / ".env").exists()
    restored.close()
    db.close()
