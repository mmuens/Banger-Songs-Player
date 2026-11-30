"""Reine Wiedergabelogik ohne Ein-/Ausgabe: Reihenfolge, Zufall, Wiederholung.

``tracks`` ist die Wiedergabeliste in Anzeigereihenfolge. ``order`` ist die
Abspielreihenfolge als Liste von Indizes in ``tracks`` (bei Zufallswiedergabe
gemischt). ``cursor`` zeigt auf die aktuelle Position in ``order``.
"""
from __future__ import annotations

import random


class RepeatMode:
    OFF = "off"
    ONE = "one"
    ALL = "all"
    ALL_MODES = (OFF, ALL, ONE)


class PlayQueue:
    def __init__(self, rng: random.Random | None = None):
        self.tracks: list[dict] = []
        self.order: list[int] = []
        self.cursor: int = -1
        self.shuffle = False
        self.repeat = RepeatMode.OFF
        self._rng = rng or random.Random()

    # ------------------------------------------------------------- Abfragen
    def __len__(self) -> int:
        return len(self.tracks)

    @property
    def current_index(self) -> int:
        if 0 <= self.cursor < len(self.order):
            return self.order[self.cursor]
        return -1

    def current(self) -> dict | None:
        idx = self.current_index
        return self.tracks[idx] if idx >= 0 else None

    def index_of_entry(self, entry_id) -> int:
        for i, t in enumerate(self.tracks):
            if t.get("entry_id") == entry_id:
                return i
        return -1

    # ------------------------------------------------------------ Änderungen
    def set_tracks(self, tracks: list[dict], current_entry_id=None) -> None:
        """Ersetzt die Liste. Der aktuelle Song bleibt erhalten, sofern er noch enthalten ist."""
        keep = current_entry_id if current_entry_id is not None else (self.current() or {}).get("entry_id")
        self.tracks = list(tracks)
        new_idx = self.index_of_entry(keep) if keep is not None else -1
        self._rebuild_order(anchor=new_idx)

    def _rebuild_order(self, anchor: int) -> None:
        n = len(self.tracks)
        if self.shuffle:
            rest = [i for i in range(n) if i != anchor]
            self._rng.shuffle(rest)
            self.order = ([anchor] if anchor >= 0 else []) + rest
            self.cursor = 0 if anchor >= 0 else -1
        else:
            self.order = list(range(n))
            self.cursor = anchor if anchor >= 0 else -1

    def set_shuffle(self, enabled: bool) -> None:
        if enabled == self.shuffle:
            return
        self.shuffle = enabled
        self._rebuild_order(anchor=self.current_index)

    def set_repeat(self, mode: str) -> None:
        if mode not in RepeatMode.ALL_MODES:
            raise ValueError(f"Unbekannter Wiederholmodus: {mode}")
        self.repeat = mode

    def jump_to(self, track_index: int) -> dict | None:
        if not 0 <= track_index < len(self.tracks):
            return None
        if self.shuffle:
            # gewählter Song wird Ausgangspunkt einer neuen Zufallsreihenfolge
            self._rebuild_order(anchor=track_index)
        else:
            self.cursor = track_index
        return self.current()

    def ensure_current(self) -> dict | None:
        """Stellt sicher, dass ein Song ausgewählt ist (z. B. beim ersten Play)."""
        if self.current() is None and self.tracks:
            self._rebuild_order(anchor=-1)
            self.cursor = 0
        return self.current()

    def advance(self, *, auto: bool) -> dict | None:
        """Nächster Song. ``auto=True`` bei natürlichem Songende (berücksichtigt „Song wiederholen“).
        Gibt ``None`` zurück, wenn das Ende erreicht ist."""
        if not self.order:
            return None
        if auto and self.repeat == RepeatMode.ONE and self.current() is not None:
            return self.current()
        nxt = self.cursor + 1
        if nxt >= len(self.order):
            if self.repeat == RepeatMode.OFF:
                return None  # Ende der Liste erreicht, Cursor bleibt auf dem letzten Song
            if self.shuffle:
                # Neue Runde neu mischen, aber nicht direkt denselben Song wiederholen
                last = self.current_index
                rest = list(range(len(self.tracks)))
                self._rng.shuffle(rest)
                if len(rest) > 1 and rest[0] == last:
                    rest[0], rest[1] = rest[1], rest[0]
                self.order = rest
            nxt = 0
        self.cursor = nxt
        return self.current()

    def back(self) -> dict | None:
        if not self.order:
            return None
        prev = self.cursor - 1
        if prev < 0:
            if self.repeat == RepeatMode.ALL:
                prev = len(self.order) - 1
            else:
                prev = 0
        self.cursor = prev
        return self.current()

    def snapshot(self) -> dict:
        return {
            "length": len(self.tracks),
            "index": self.current_index,
            "shuffle": self.shuffle,
            "repeat": self.repeat,
        }
