"""Saved zones (docs/54 B5): named rectangles per vacuum, in the robot's own mm.

Like the service points (docs/52 §5 item 7) the zone is kept in robot mm, so
it survives any change of how the map is shown; the coordinator publishes it
in image px (v2) and home-frame px (v3) for the card. Pure helpers, no Home
Assistant here.
"""

from __future__ import annotations

import math
from typing import Any

ZONES_MAX = 12
ZONE_NAME_MAX = 40
# One `app_zoned_clean` takes at most five zones (Roborock).
ZONES_PER_COMMAND = 5
MIN_SIDE_MM = 100


def make_zone(name: str, x1: float, y1: float, x2: float, y2: float, repeat: int = 1) -> dict[str, Any]:
    """A checked zone record; raises ValueError for a bad name or a zone too
    small to clean."""
    name = str(name).strip()
    if not name or len(name) > ZONE_NAME_MAX:
        raise ValueError(f"name must be 1-{ZONE_NAME_MAX} characters")
    vals = [float(v) for v in (x1, y1, x2, y2)]
    if not all(math.isfinite(v) for v in vals):
        raise ValueError("zone corners must be numbers")
    ax, bx = sorted((vals[0], vals[2]))
    ay, by = sorted((vals[1], vals[3]))
    if bx - ax < MIN_SIDE_MM or by - ay < MIN_SIDE_MM:
        raise ValueError(f"zone is smaller than {MIN_SIDE_MM} mm on a side")
    rep = int(repeat)
    if not 1 <= rep <= 3:
        raise ValueError("repeat must be 1-3")
    return {"name": name, "x1": round(ax), "y1": round(ay), "x2": round(bx), "y2": round(by), "repeat": rep}


def parse(stored: Any) -> dict[str, list[dict[str, Any]]]:
    """Load `{duid: [zone]}` defensively — a malformed zone is dropped, never
    the whole store."""
    out: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(stored, dict):
        return out
    for duid, zones in stored.items():
        if not isinstance(zones, list):
            continue
        kept: list[dict[str, Any]] = []
        for z in zones:
            try:
                zone = make_zone(z["name"], z["x1"], z["y1"], z["x2"], z["y2"], z.get("repeat", 1))
            except (KeyError, TypeError, ValueError):
                continue
            if any(k["name"] == zone["name"] for k in kept) or len(kept) >= ZONES_MAX:
                continue
            kept.append(zone)
        if kept:
            out[str(duid)] = kept
    return out


def put(zones: list[dict[str, Any]], zone: dict[str, Any], from_name: str | None = None) -> None:
    """Add, replace (same name) or move/rename (`from_name`) a zone in place.
    Raises ValueError for an unknown `from_name`, a taken name or a full list."""
    if from_name is not None:
        idx = next((i for i, z in enumerate(zones) if z["name"] == from_name), None)
        if idx is None:
            raise ValueError(f"no saved zone '{from_name}'")
        if zone["name"] != from_name and any(z["name"] == zone["name"] for z in zones):
            raise ValueError(f"a saved zone '{zone['name']}' already exists")
        zones[idx] = zone
        return
    for i, z in enumerate(zones):
        if z["name"] == zone["name"]:
            zones[i] = zone
            return
    if len(zones) >= ZONES_MAX:
        raise ValueError(f"a vacuum can hold at most {ZONES_MAX} saved zones")
    zones.append(zone)


def rename(zones: list[dict[str, Any]], old: str, new: str) -> None:
    new = str(new).strip()
    if not new or len(new) > ZONE_NAME_MAX:
        raise ValueError(f"name must be 1-{ZONE_NAME_MAX} characters")
    zone = next((z for z in zones if z["name"] == old), None)
    if zone is None:
        raise ValueError(f"no saved zone '{old}'")
    if new != old and any(z["name"] == new for z in zones):
        raise ValueError(f"a saved zone '{new}' already exists")
    zone["name"] = new


def command_params(zones: list[dict[str, Any]], repeat: int | None = None) -> list[list[int]]:
    """`app_zoned_clean` params: [[x1, y1, x2, y2, repeat], …]."""
    return [[z["x1"], z["y1"], z["x2"], z["y2"], int(repeat or z.get("repeat") or 1)] for z in zones]
