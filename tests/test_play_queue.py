import random

from src.application.play_queue import PlayQueue, RepeatMode


def tracks(n):
    return [{"entry_id": i, "title": f"T{i}", "source": str(i), "source_type": "url"} for i in range(n)]


def test_sequential_and_end():
    q = PlayQueue()
    q.set_tracks(tracks(3))
    assert q.ensure_current()["entry_id"] == 0
    assert q.advance(auto=True)["entry_id"] == 1
    assert q.advance(auto=True)["entry_id"] == 2
    assert q.advance(auto=True) is None
    assert q.current()["entry_id"] == 2


def test_repeat_all_wraps_and_repeat_one_stays():
    q = PlayQueue()
    q.set_tracks(tracks(2))
    q.ensure_current()
    q.set_repeat(RepeatMode.ALL)
    q.advance(auto=True)
    assert q.advance(auto=True)["entry_id"] == 0
    q.set_repeat(RepeatMode.ONE)
    assert q.advance(auto=True)["entry_id"] == 0
    # manuelles Weiter ignoriert "Song wiederholen"
    assert q.advance(auto=False)["entry_id"] == 1


def test_previous():
    q = PlayQueue()
    q.set_tracks(tracks(3))
    q.jump_to(2)
    assert q.back()["entry_id"] == 1
    assert q.back()["entry_id"] == 0
    assert q.back()["entry_id"] == 0
    q.set_repeat(RepeatMode.ALL)
    assert q.back()["entry_id"] == 2


def test_shuffle_keeps_current_and_visits_all():
    q = PlayQueue(rng=random.Random(4))
    q.set_tracks(tracks(10))
    q.jump_to(5)
    q.set_shuffle(True)
    assert q.current()["entry_id"] == 5
    seen = {5}
    while (t := q.advance(auto=True)) is not None:
        seen.add(t["entry_id"])
    assert seen == set(range(10))
    q.set_shuffle(False)
    assert q.order == list(range(10))


def test_set_tracks_keeps_current_entry():
    q = PlayQueue()
    q.set_tracks(tracks(4))
    q.jump_to(2)
    new = [tracks(4)[i] for i in (3, 2, 1, 0)]
    q.set_tracks(new)
    assert q.current()["entry_id"] == 2
    assert q.current_index == 1


def test_empty_queue():
    q = PlayQueue()
    assert q.ensure_current() is None
    assert q.advance(auto=True) is None
    assert q.back() is None
    assert q.jump_to(0) is None
