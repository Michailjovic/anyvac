"""Usual floor coverage of a room per robot (docs/55 §9, 1.80.2).

The completion % stays geometric (docs/45: the denominator is the floor a
robot body fits on, from the robot's own map — moved furniture shows at once).
But some floor the map shows is never reachable — a shower tray behind a step
(field 2026-12-17: S7 MaxV always ends the Bathroom at ~70 %). The rules that
decide "finished or not" after a robot error, a stop or an early turn home
(docs/55) would then never call that room finished.

So those thresholds are scaled by what the robot USUALLY covers in that room:
the median of its last `SAMPLES` finished, error-free cleans (per kind). A
changed room (a new sofa) takes over within `SAMPLES` cleans. With fewer than
`MIN_SAMPLES` the thresholds stay as they are.

Pure functions — no Home Assistant imports.
"""

from __future__ import annotations

from statistics import median
from typing import Any

SAMPLES = 5
MIN_SAMPLES = 3


def add_sample(samples: list[float] | None, floor_pct: float) -> list[float]:
    """The room's samples with this clean's floor % added (last `SAMPLES`)."""
    out = [float(x) for x in (samples or []) if isinstance(x, (int, float))]
    out.append(float(floor_pct))
    return out[-SAMPLES:]


def usual(samples: list[float] | None, min_samples: int = MIN_SAMPLES) -> float | None:
    """The usual floor % (median), or None while there are too few samples."""
    vals = [float(x) for x in (samples or []) if isinstance(x, (int, float))]
    if not vals or len(vals) < min_samples:
        return None
    return min(100.0, median(vals))


def scaled(threshold_pct: float, usual_pct: float | None) -> float:
    """`threshold_pct` of the usual coverage (unchanged without one)."""
    if usual_pct is None or usual_pct <= 0:
        return float(threshold_pct)
    return threshold_pct * usual_pct / 100.0


def clean_payload(raw: Any) -> dict[str, dict[str, dict[str, list[float]]]]:
    """The stored samples, defensively ({duid: {room: {kind: [floor %]}}})."""
    out: dict[str, dict[str, dict[str, list[float]]]] = {}
    if not isinstance(raw, dict):
        return out
    for duid, rooms in raw.items():
        if not isinstance(rooms, dict):
            continue
        for room, kinds in rooms.items():
            if not isinstance(kinds, dict):
                continue
            for kind, vals in kinds.items():
                if kind in ("dry", "wet") and isinstance(vals, list):
                    clean = [float(x) for x in vals if isinstance(x, (int, float))][-SAMPLES:]
                    if clean:
                        out.setdefault(str(duid), {}).setdefault(str(room), {})[kind] = clean
    return out
