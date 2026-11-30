import pytest

from src.library.database import DatabaseError, LibraryDatabase
from src.library.models import Song, SourceType


@pytest.fixture
def db(tmp_path):
    d = LibraryDatabase(tmp_path / "sub" / "library.db")
    yield d
    d.close()


def make_song(n=1, **kw):
    return Song(title=f"Song {n}", source=f"https://example.com/{n}.mp3", source_type=SourceType.DIRECT_URL, **kw)


def test_database_created_automatically_with_default_playlist(tmp_path):
    path = tmp_path / "neu" / "library.db"
    d = LibraryDatabase(path)
    assert path.exists()
    assert len(d.list_playlists()) == 1
    d.close()


def test_add_song_and_duplicate_detection(db):
    s, created = db.add_song(make_song(1, duration=12.5, artist="X"))
    assert created
    again, created2 = db.add_song(make_song(1))
    assert not created2 and again.id == s.id
    got = db.get_song(s.id)
    assert got.title == "Song 1" and got.duration == 12.5 and got.artist == "X" and got.added_at


def test_search_escapes_wildcards(db):
    db.add_song(make_song(1))
    s = make_song(2)
    s.title = "100% Banger"
    db.add_song(s)
    assert [x.title for x in db.list_songs("100%")] == ["100% Banger"]
    assert len(db.list_songs("Song")) == 1


def test_playlist_operations(db):
    pl = db.list_playlists()[0]
    ids = [db.add_song(make_song(i))[0].id for i in range(4)]
    entries = db.add_to_playlist(pl.id, ids)
    assert [e.song.id for e in db.get_entries(pl.id)] == ids
    db.move_entry(pl.id, entries[3], 0)
    assert [e.song.id for e in db.get_entries(pl.id)] == [ids[3], ids[0], ids[1], ids[2]]
    db.remove_entries([entries[0]])
    order = db.get_entries(pl.id)
    assert [e.song.id for e in order] == [ids[3], ids[1], ids[2]]
    assert [e.position for e in order] == [0, 1, 2]
    db.add_to_playlist(pl.id, [ids[0]], at=1)
    assert [e.song.id for e in db.get_entries(pl.id)] == [ids[3], ids[0], ids[1], ids[2]]
    # derselbe Song darf mehrfach vorkommen
    db.add_to_playlist(pl.id, [ids[0]])
    assert len(db.get_entries(pl.id)) == 5


def test_deleting_song_removes_playlist_entries(db):
    pl = db.list_playlists()[0]
    s, _ = db.add_song(make_song(1))
    db.add_to_playlist(pl.id, [s.id])
    db.delete_song(s.id)
    assert db.get_entries(pl.id) == []


def test_playlists_persist_across_restart(tmp_path):
    path = tmp_path / "library.db"
    d = LibraryDatabase(path)
    pl = d.create_playlist("Party")
    s, _ = d.add_song(make_song(7))
    d.add_to_playlist(pl.id, [s.id])
    d.set_setting("volume", 0.4)
    d.close()
    d2 = LibraryDatabase(path)
    names = [p.name for p in d2.list_playlists()]
    assert "Party" in names
    party = [p for p in d2.list_playlists() if p.name == "Party"][0]
    assert d2.get_entries(party.id)[0].song.title == "Song 7"
    assert d2.get_setting("volume") == "0.4"
    d2.close()


def test_reorder_rejects_mismatch(db):
    pl = db.list_playlists()[0]
    s, _ = db.add_song(make_song(1))
    db.add_to_playlist(pl.id, [s.id])
    with pytest.raises(DatabaseError):
        db.reorder(pl.id, [999])


def test_token_never_stored_in_settings(db):
    with pytest.raises(DatabaseError):
        db.set_setting("discord_token", "abc")


def test_delete_last_playlist_recreates_default(db):
    for p in db.list_playlists():
        db.delete_playlist(p.id)
    assert len(db.list_playlists()) == 1
