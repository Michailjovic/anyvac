"""How long a room takes (docs/59, 1.84.0).

Since 1.60.0 a robot gets one room per command, so the time of a room IS the
time the robot spent actively cleaning in that task. Nothing has to be split by
map points any more: `StateLog` keeps the robot's states with the moment
Roborock pushed them, and `active_minutes` adds up the cleaning ones — a mop
wash in the middle, a stop or the way home is another state and drops out.

Checked on ten days of the user's robots (docs/59 §2): the same robot, room and
settings repeat within a few per cent, while the point-weighted values learned
until 1.83 were off by up to 4× (a mop room larger than one wash interval was
learned from its first leg, or not at all when its floor % stayed under 100).

The estimate is the median of the last `SAMPLES` cleans per pass: one odd clean
(a chair in the way) does not move it, a changed room takes over in three.

A room without a clean of its own is guessed from its floor area and the
robot's own pace in the rooms it knows (`pace`), not from a fixed number.

Pure functions — no Home Assistant imports.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from typing import Any, Iterable

SAMPLES = 5
KEEP = timedelta(hours=8)
# Rooms with a measured time needed before a pace is trusted to overrule a
# value learned before 1.84.0.
PACE_ROOMS = 2
# Such an old value further than this factor from the pace is not used.
OLD_VALUE_FACTOR = 1.6


class StateLog:
    """One robot's state changes: `[(when, state)]`, oldest first."""

    def __init__(self) -> None:
        self.rows: list[tuple[datetime, str]] = []

    def note(self, when: datetime, state: str | None) -> None:
        if not state or (self.rows and self.rows[-1][1] == state):
            return
        if self.rows and when < self.rows[-1][0]:
            return
        self.rows.append((when, state))
        while len(self.rows) > 1 and self.rows[1][0] < when - KEEP:
            self.rows.pop(0)

    def active_since(self, when: datetime, active: Iterable[str]) -> datetime | None:
        """Start of the active stretch running at `when`, or None. The task is
        noticed with the next map; its state change was pushed before that."""
        for i in range(len(self.rows) - 1, -1, -1):
            t, state = self.rows[i]
            if t <= when:
                return t if state in active else None
        return None

    def active_minutes(self, start: datetime, end: datetime, active: Iterable[str]) -> float | None:
        """Minutes in an active state between the two; None when the log does
        not reach back to `start` (a restart in the middle)."""
        if not self.rows or self.rows[0][0] > start:
            return None
        total = 0.0
        for i, (t, state) in enumerate(self.rows):
            nxt = self.rows[i + 1][0] if i + 1 < len(self.rows) else end
            if state in active:
                total += max(0.0, (min(nxt, end) - max(t, start)).total_seconds())
        return total / 60.0


def add_sample(samples: Any, minutes: float) -> list[float]:
    out = [float(x) for x in (samples or []) if isinstance(x, (int, float))]
    out.append(round(float(minutes), 2))
    return out[-SAMPLES:]


def typical(samples: Any) -> float | None:
    vals = [float(x) for x in (samples or []) if isinstance(x, (int, float))]
    return round(median(vals), 1) if vals else None


def pace(times: dict[str, float], areas: dict[str, float], but: str | None = None) -> tuple[float | None, int]:
    """(minutes per m² and pass, rooms it rests on) of one robot and kind, from
    its measured rooms — the room asked for left out."""
    rates = [
        times[r] / areas[r]
        for r in times
        if r != but and areas.get(r) and areas[r] >= 0.5 and times[r] > 0
    ]
    return (median(rates), len(rates)) if rates else (None, 0)


def old_value_is_off(old: float, guess: float) -> bool:
    """A value learned before 1.84.0 that the robot's pace contradicts."""
    if old <= 0 or guess <= 0:
        return False
    return max(old, guess) / min(old, guess) > OLD_VALUE_FACTOR


def clean_payload(stored: Any) -> dict[str, dict[str, dict[str, list[float]]]]:
    """Load `{duid: {room: {key: [minutes]}}}` defensively."""
    out: dict[str, dict[str, dict[str, list[float]]]] = {}
    if not isinstance(stored, dict):
        return out
    for duid, rooms in stored.items():
        for room, keys in (rooms.items() if isinstance(rooms, dict) else ()):
            for key, vals in (keys.items() if isinstance(keys, dict) else ()):
                kept = [float(v) for v in vals if isinstance(v, (int, float))][-SAMPLES:] if isinstance(vals, list) else []
                if kept:
                    out.setdefault(str(duid), {}).setdefault(str(room), {})[str(key)] = kept
    return out
