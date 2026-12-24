"""Coordinator that reads parsed Roborock map data and normalises it.

Design note (piggyback): we deliberately do NOT open our own Roborock
connection. Instead we read the parsed ``MapData`` out of the official Roborock
integration's runtime coordinators:

    roborock config entry
      -> entry.runtime_data.v1            (list of v1 coordinators)
      -> coord.properties_api.home        (HomeTrait)
      -> home.home_map_content[flag]      (MapContent)
      -> map_content.map_data             (vacuum_map_parser MapData)

This couples us to the Roborock integration's internal structure, so every
access is defensive (getattr / try-except) and a missing/changed attribute just
yields no data for that vacuum rather than raising.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from collections.abc import Callable
from typing import Any

import numpy as np

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import coverage as covmod
from . import errorrec, homeframe, livediff, localchannel, mapblocks, robot_error
from . import roomtime as roomtimemod
from . import typical as typicalmod
from .station import wet_block
from . import reach as reachmod
from . import roles as rolesmod
from . import presets as presetsmod
from . import battery as batterymod
from . import rules as rulesmod
from . import zones as zonesmod
from . import transit as transitmod
from .const import (
    DEFAULT_EXPOSE_LEGACY_MM,
    DEFAULT_LIVE_CLOUD,
    DEFAULT_LIVE_CLOUD_INTERVAL,
    DEFAULT_ERROR_NOTIFY,
    DEFAULT_ERROR_NOTIFY_TARGET,
    DEFAULT_ERROR_RECORDER,
    DEFAULT_ERROR_SETTLE,
    DEFAULT_LIVE_DIFF,
    DOMAIN,
    LIVE_DIFF_BACKOFF_S,
    LIVE_DIFF_INTERVAL_S,
    LIVE_DIFF_MAX_FAILS,
    LIVE_DIFF_NODIFF_LIMIT,
    LIVE_CLOUD_INTERVAL_MAX,
    LIVE_CLOUD_INTERVAL_MIN,
    LIVE_CLOUD_TIMEOUT_S,
    LIVE_DIFF_TIMEOUT_S,
    LIVE_UNSUPPORTED_RECHECK_DAYS,
    LIVE_VIEW_TTL_S,
    OPT_EXPOSE_LEGACY_MM,
    OPT_LIVE_CLOUD,
    OPT_LIVE_CLOUD_INTERVAL,
    OPT_ERROR_NOTIFY,
    OPT_ERROR_NOTIFY_TARGET,
    OPT_ERROR_RECORDER,
    OPT_ERROR_SETTLE,
    OPT_LIVE_DIFF,
    PATH_MAX_POINTS,
    ROBOROCK_DOMAIN,
    SCAN_INTERVAL_SECONDS,
    SERVICE_POINT_NAME_MAX,
    SERVICE_POINTS_MAX,
)

_LOGGER = logging.getLogger(__name__)

# docs/52 §2, HW 2026-11-25: ``in_cleaning`` stays on while the robot drives
# home after a finished task and while the dock washes the mop at its end
# (S8 19:29 -> 19:48:52 over two chained rooms). The end of a TASK is the
# state edge from active cleaning to ``returning_home`` — unless the battery is
# this low, which is the firmware's own trip home to recharge mid-task
# (it returns at 20 %).
LOW_BATTERY_RETURN_PCT = 25
# A turn home within this many minutes of the dock's wash interval (by-time
# wash mode) is the firmware's mid-task mop wash, not the end of the task: the
# S8 drove home in the middle of Bathroom at 15.2 min of mopping (interval
# 15 min), washed and finished the room on its own (field 2026-12-10).
# 1.84.1: 1.5 -> 0.75. In all 21 washes on record (2026-12-10 … 12-24) the leg
# before was 15.2 min or longer; the slack only covers the map lag. With 1.5 a
# Bedroom finished 14.0 min after the last wash stayed "under way" for 6.5 min.
MID_WASH_SLACK_MIN = 0.75
# docs/55: a room the robot stopped in on its own error (trapped, brush jammed)
# counts as cleaned only when it still covered this much of its reachable floor
# afterwards — the user resumed it and it finished. Field 2026-12-15: S6 got
# trapped in the Living room at 21 % and the mop robot was let into it.
ERROR_COMPLETE_FLOOR_PCT = 80
# docs/55: a vacuumed room left with less than this share of its reachable
# floor is not done even without an error code — field 2026-12-16 the S6 got
# stuck in the Living room, the firmware reported no error, turned home after
# 7 min at 40 % and stopped on the spot. Dry only: some rooms' mop floor reads
# low on every pass (Kitchen wet 16 %), so a mop pass is judged by errors only.
DRY_INCOMPLETE_FLOOR_PCT = 50
# docs/55 §6: a task that ended from one of these states was interrupted, not
# finished — the robot stopped (an error it may not report: the S6 shows a
# cliff error as `state 12` for under a second, then `paused`), and the user
# or a timeout ended the task from there. Field 2026-12-16.
INTERRUPTED_END_STATES = {"paused", "idle", "error"}
# docs/58 A7: a trajectory longer than this on the first poll after a start (~1
# min of cleaning) means Home Assistant restarted in the middle of the task.
MID_TASK_PATH_MM = 12000.0
# Snapshots further apart than this do not add to the mopping time (a gap is
# not evidence of mopping).
MOP_COUNT_GAP_MAX_MIN = 2.0
# How long the app room order read from the robot stays valid (docs/52 O1).
APP_SEQUENCE_TTL_S = 3600

# Raw Roborock states in which the robot is driving somewhere / servicing itself rather
# than cleaning the room it is physically in. CRITICAL (docs/13 A1+A2, docs/14 rule 4):
# a mid-clean mop wash keeps ``in_cleaning`` truthy while HA maps the vacuum state to
# ``docked`` — so room confirmation, per-room elapsed time and coverage attribution must
# all FREEZE during these states, otherwise the dock's room gets "confirmed", rooms fire
# ``anyvac_room_done`` prematurely and single-room calibration never sees exactly 1 room.
# Raw Roborock states that mean "the dock is washing the mop right now" — the same
# pair HA 2026.9's `switch.<vacuum>_mop_washing` uses for its `is_on`.
WASH_STATES = {"washing_the_mop", "washing_the_mop_2"}


def managed_coords(coords: list[Any], ignored: frozenset[str] | set[str]) -> list[Any]:
    """The Roborock coordinators AnyVac reads: all but the vacuums the user set
    to "not managed by AnyVac" (role `ignored`, 1.79.0)."""
    return [c for c in coords if getattr(c, "duid", None) not in ignored]


def _clean_sequence_segments(resp: Any) -> list[int]:
    """Segment ids of a `get_clean_sequence` answer, in order. The firmware
    answers a flat list (``[16, 19, 17]``); tolerate one level of wrapping."""
    if isinstance(resp, dict):
        resp = resp.get("result", resp.get("clean_sequence"))
    if isinstance(resp, (list, tuple)) and len(resp) == 1 and isinstance(resp[0], (list, tuple)):
        resp = resp[0]
    out: list[int] = []
    for v in resp if isinstance(resp, (list, tuple)) else []:
        if isinstance(v, (int, float)) and int(v) > 0:
            out.append(int(v))
    return out


def _mode_is_off(name: Any) -> bool:
    """Is a Roborock fan/water mode name the "not running" one?

    python-roborock 7.x (HA 2026.9) stopped offering ``VacuumModes.OFF_RAISE_MAIN_BRUSH``
    (code 109) in ``fan_speed_options`` for pure-clean-mop devices that can raise the
    main brush — they now get plain ``OFF`` (105, "off"). On 5.x such a device reported
    ``fan_speed_name == "off_raise_main_brush"``, which a plain membership test does NOT
    recognise as off — so a mop-only pass counted as vacuuming and painted the dry layer
    (the docs/16 bug class). Prefix-matching "off" is correct on BOTH library versions;
    do not narrow this back to an exact-match set.
    """
    if name is None:
        return False
    n = str(name).strip().lower()
    return n.startswith("off") or n in ("none", "closed")


# Raw Roborock states in which the robot is driving AND cleaning (docs/47 §1.5).
# A poll that sees no new map snapshot in one of these states defers its time to
# the points the next snapshot brings; in any other state (paused, idle, transit,
# unknown) the time is dropped exactly as before docs/47. A positive list on
# purpose: an unknown/new firmware state falls back to the old behaviour.
# 1.51.6 (plan po auditu, A0): how many full polls `clean_type_trace` keeps
# before and after a clean's falling edge, and how many of AnyVac's own clean
# events it remembers.
_CT_TRACE_BEFORE = 8
_CT_TRACE_AFTER = 3
_CT_TRACE_EVENTS = 6

ACTIVE_CLEAN_STATES = {
    "cleaning",
    "spot_cleaning",
    "zoned_cleaning",
    "segment_cleaning",
    "robot_status_mopping",
    "clean_mop_cleaning",
    "clean_mop_mopping",
    "segment_mopping",
    "segment_clean_mop_cleaning",
    "segment_clean_mop_mopping",
    "zoned_mopping",
    "zoned_clean_mop_cleaning",
    "zoned_clean_mop_mopping",
}


TRANSIT_STATES = {
    "returning_home",
    "docking",
    "going_to_target",
    "emptying_the_bin",
    "washing_the_mop",
    "washing_the_mop_2",
    "going_to_wash_the_mop",
    "back_to_dock_washing_duster",
    "air_drying",
    "air_drying_stopping",
    "charging",
    "charging_complete",
}


@dataclass
class AnyVacDevice:
    """Normalised, card-ready map data for a single vacuum."""

    duid: str
    slug: str
    name: str
    data: dict[str, Any] = field(default_factory=dict)


def _point(p: Any) -> dict[str, float] | None:
    """Convert a parser Point (x, y, optional angle a) to a plain dict."""
    if p is None:
        return None
    x = getattr(p, "x", None)
    y = getattr(p, "y", None)
    if x is None or y is None:
        return None
    out: dict[str, float] = {"x": x, "y": y}
    a = getattr(p, "a", None)
    if a is not None:
        out["a"] = a
    return out


# Ramer-Douglas-Peucker tolerance, in mm — a point is dropped only if it's within
# this distance of the straight line between its kept neighbours. Well under a
# room-scale feature and under the robot's own positioning precision, so this
# never causes a visible shape change; it just removes points that were adding
# no information (near-collinear runs). Fixed, not derived from max_points: the
# goal is "don't distort geometry", not "hit an exact point count" — max_points
# below is a separate hard safety cap for pathological (very long) sessions.
_RDP_EPSILON_MM = 20.0
# Guard against RDP's rare worst-case (near O(n^2) for adversarially-shaped
# input): pre-thin anything absurdly large with a cheap stride pass first, so
# RDP itself never has to chew through more than this many points at once.
_RDP_PRETHIN_MAX = 4000

# Debounce (seconds) for the two `_paths_store` write paths (1.1.0).
#
# The store is a full-file rewrite, so at the old 5 s debounce a 30 s poll meant
# one whole-file write per poll for the entire clean. Persistence exists so a HA
# restart doesn't blank the last trace — it does NOT need 30 s granularity, and
# losing the last minute of a trace to an unclean shutdown is a non-event (the
# next poll re-reads it from the robot's own buffer anyway). Raised to 2 min for
# incremental appends.
#
# A wipe keeps the short delay: it must land promptly, because until it does the
# on-disk copy still holds the PREVIOUS job's trace, and a restart in that window
# would restore it as if it belonged to the new job (`_sortie_is_new_job` has
# already fired by then and won't fire again for the same job).
_PATHS_SAVE_DELAY_S = 120
_PATHS_WIPE_SAVE_DELAY_S = 5


def _rdp_simplify(points: list[dict[str, float]], epsilon: float) -> list[dict[str, float]]:
    """Ramer-Douglas-Peucker trajectory simplification, iterative (stack-based,
    so a long straight run can't blow the recursion limit). Keeps a point only
    if it deviates from the straight line between its surviving neighbours by
    more than ``epsilon`` — unlike naive every-Nth-point stride decimation, this
    barely touches straight sweeps (which need almost no points to represent
    exactly) and preserves turns (where real information/curvature lives)."""
    n = len(points)
    if n < 3:
        return points
    keep = bytearray(n)
    keep[0] = keep[-1] = 1
    eps2 = epsilon * epsilon
    stack = [(0, n - 1)]
    while stack:
        start, end = stack.pop()
        if end <= start + 1:
            continue
        p0, p1 = points[start], points[end]
        dx, dy = p1["x"] - p0["x"], p1["y"] - p0["y"]
        seg_len2 = dx * dx + dy * dy
        max_dist2 = -1.0
        max_idx = start
        for i in range(start + 1, end):
            p = points[i]
            if seg_len2 > 0:
                t = ((p["x"] - p0["x"]) * dx + (p["y"] - p0["y"]) * dy) / seg_len2
                t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                projx, projy = p0["x"] + t * dx, p0["y"] + t * dy
            else:
                projx, projy = p0["x"], p0["y"]
            ddx, ddy = p["x"] - projx, p["y"] - projy
            dist2 = ddx * ddx + ddy * ddy
            if dist2 > max_dist2:
                max_dist2 = dist2
                max_idx = i
        if max_dist2 > eps2:
            keep[max_idx] = 1
            stack.append((start, max_idx))
            stack.append((max_idx, end))
    return [p for p, k in zip(points, keep) if k]


def _simplify(points: list[Any]) -> list[Any]:
    """The expensive, budget-INDEPENDENT half of ``_decimate``: optional stride
    pre-thin (RDP worst-case guard) followed by RDP itself. Split out in 1.1.0
    purely so it can be memoised — its result depends only on the point list,
    unlike the cap below, which depends on how big the rest of the trace is."""
    n = len(points)
    pre = points[:: max(1, n // _RDP_PRETHIN_MAX)] if n > _RDP_PRETHIN_MAX else points
    return _rdp_simplify(pre, _RDP_EPSILON_MM)


def _cap(simplified: list[Any], max_points: int) -> list[Any]:
    """The cheap, budget-DEPENDENT half: a last-resort uniform stride so a
    pathological (very long / multi-hour) session still can't exceed the cap.
    In the common case RDP alone lands under it and this is a no-op."""
    m = len(simplified)
    if m <= max_points:
        return simplified
    step = (m + max_points - 1) // max_points
    return simplified[::step]


def _decimate(points: list[Any], max_points: int) -> list[Any]:
    """Down-sample a list to at most ``max_points`` entries, preserving shape.

    Shape-preserving RDP simplification (see ``_rdp_simplify``) does the real
    work; ``max_points`` is a hard safety cap for pathological cases, applied as
    a last-resort uniform stride on top of the already-simplified points.
    """
    if len(points) <= max_points or max_points <= 0:
        return points
    return _cap(_simplify(points), max_points)


def _decimate_segments(
    segments: list[list[Any]],
    max_points: int,
    cache: dict[int, tuple[int, list[Any]]] | None = None,
) -> list[list[Any]]:
    """Down-sample each segment independently, preserving the segment breaks.

    Budget is split across segments proportional to their length so long segments
    keep more detail. Never merges/reorders across segments — that would recreate
    the exact straight-line-across-a-gap bug this segmentation exists to avoid.

    ``cache`` (1.1.0) memoises the expensive ``_simplify`` (RDP) step per segment
    INDEX, keyed on that segment's point count. Only the last segment of a live
    trace ever grows; every earlier one is closed and can never change again, yet
    this ran RDP over all of them from scratch on every 30 s poll, so the cost
    grew with session length rather than with new data.

    Only the RDP result is cached, deliberately NOT the finished output: the
    ``budget`` below is derived from ``total``, which shifts every time the last
    segment grows, so a closed segment's budget drifts even while the segment
    itself is untouched. Caching the finished output under a key that includes
    the budget would therefore miss on essentially every poll — the memo would
    be dead weight. Splitting at ``_simplify``/``_cap`` puts the whole cost on
    the cacheable side and leaves only an O(n) stride outside it.

    A hit is provably identical to a recompute: points are only ever APPENDED to
    a segment (a wipe replaces the whole list and resets `path_seen` with it), so
    equal length means equal content. Callers that don't benefit (one-shot
    conversions) simply pass no cache.
    """
    total = sum(len(s) for s in segments)
    if total <= max_points or max_points <= 0:
        return segments
    out: list[list[Any]] = []
    for i, seg in enumerate(segments):
        if not seg:
            continue
        budget = max(1, round(len(seg) / total * max_points))
        # Mirrors `_decimate`'s early return exactly, so caching changes nothing
        # about what a caller sees: a segment already under its budget is passed
        # through untouched rather than simplified.
        if len(seg) <= budget:
            out.append(seg)
            continue
        hit = cache.get(i) if cache is not None else None
        if hit is not None and hit[0] == len(seg):
            simplified = hit[1]
        else:
            simplified = _simplify(seg)
            if cache is not None:
                cache[i] = (len(seg), simplified)
        out.append(_cap(simplified, budget))
    return out


def _solve_affine(calib: Any) -> tuple[float, float, float, float, float, float] | None:
    """Solve the 2D affine transform mm→px from the parser's calibration points.

    Kontrakt v2 (docs/14 §3.6): mm never leave the backend. The parser gives ≥3
    (vacuum mm ↔ rendered-image px) pairs; solving `u = a·x + b·y + c`,
    `v = d·x + e·y + f` from the first three yields the exact transform the card
    used to compute client-side. Returns (a, b, c, d, e, f) or None.
    """

    def _xy(o: Any) -> tuple[float, float] | None:
        if o is None:
            return None
        x = o.get("x") if isinstance(o, dict) else getattr(o, "x", None)
        y = o.get("y") if isinstance(o, dict) else getattr(o, "y", None)
        if x is None or y is None:
            return None
        return float(x), float(y)

    pts: list[tuple[float, float, float, float]] = []
    for cp in calib or []:
        v = cp.get("vacuum") if isinstance(cp, dict) else getattr(cp, "vacuum", None)
        m = cp.get("map") if isinstance(cp, dict) else getattr(cp, "map", None)
        vxy, mxy = _xy(v), _xy(m)
        if vxy is None or mxy is None:
            continue
        pts.append((vxy[0], vxy[1], mxy[0], mxy[1]))
        if len(pts) == 3:
            break
    if len(pts) < 3:
        return None
    (x1, y1, u1, v1), (x2, y2, u2, v2), (x3, y3, u3, v3) = pts
    det = x1 * (y2 - y3) - y1 * (x2 - x3) + (x2 * y3 - x3 * y2)
    if abs(det) < 1e-9:
        return None

    def _cramer(r1: float, r2: float, r3: float) -> tuple[float, float, float]:
        a = (r1 * (y2 - y3) - y1 * (r2 - r3) + (r2 * y3 - r3 * y2)) / det
        b = (x1 * (r2 - r3) - r1 * (x2 - x3) + (x2 * r3 - x3 * r2)) / det
        c = (x1 * (y2 * r3 - y3 * r2) - y1 * (x2 * r3 - x3 * r2) + r1 * (x2 * y3 - x3 * y2)) / det
        return a, b, c

    a, b, c = _cramer(u1, u2, u3)
    d, e, f = _cramer(v1, v2, v3)
    return (a, b, c, d, e, f)


# docs/42 §9 (fáze pre-H) — defensive re-validation of a stored appearance
# override on load, mirroring `_FLOORPLAN_SEAT_APPEARANCE_SCHEMA` in
# services.py (same duplication posture the `map` fields above already
# have: the schema validates on the way IN via the service call, this
# re-validates on the way OUT of the store in case the on-disk JSON was
# hand-edited or written by an older/different version). Unknown keys and
# invalid values are silently dropped field-by-field, never crashing
# `_async_setup` — an empty result means "nothing survived", which the
# caller treats as "no appearance override".
_APPEARANCE_BLEND_VALUES = ("normal", "lighten", "screen", "plus-lighter")


def _parse_stored_appearance(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}

    def _bool(key: str) -> None:
        v = raw.get(key)
        if isinstance(v, bool):
            out[key] = v

    def _ranged_float(key: str, lo: float, hi: float) -> None:
        v = raw.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return
        v = float(v)
        if math.isfinite(v) and lo <= v <= hi:
            out[key] = v

    def _nullable_str(key: str) -> None:
        if key not in raw:
            return
        v = raw.get(key)
        if v is None or isinstance(v, str):
            out[key] = v

    _bool("hide_map")
    _ranged_float("overlay_opacity", 0, 100)
    blend = raw.get("overlay_blend")
    if blend in _APPEARANCE_BLEND_VALUES:
        out["overlay_blend"] = blend
    _nullable_str("path_color")
    _ranged_float("path_width", 20, 300)
    _nullable_str("mop_path_color")
    _ranged_float("mop_band_opacity", 0, 100)
    _ranged_float("mop_band_width", 20, 400)
    _bool("robot_image_on_map")
    _ranged_float("robot_size", 40, 220)
    _ranged_float("robot_image_rotation", -180, 180)
    return out


# docs/42 §4.4/§8 bod 1 (fáze K) — defensive re-validation of a stored room
# override on load, mirroring `_FLOORPLAN_SEAT_ROOM_SCHEMA` in services.py,
# same posture as `_parse_stored_appearance` above: the schema validates on
# the way IN via the service call, this re-validates on the way OUT of the
# store. Unknown keys and invalid values are silently dropped field-by-field;
# an empty result means "nothing survived for this room".
def _parse_stored_room(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}

    def _finite(key: str) -> None:
        v = raw.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return
        v = float(v)
        if math.isfinite(v):
            out[key] = v

    def _positive_finite(key: str) -> None:
        v = raw.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return
        v = float(v)
        if math.isfinite(v) and v > 0:
            out[key] = v

    _finite("map_x")
    _finite("map_y")
    _positive_finite("map_w")
    _positive_finite("map_h")
    area_id = raw.get("area_id")
    if area_id is None or isinstance(area_id, str):
        if "area_id" in raw:
            out["area_id"] = area_id
    return out


def _parse_stored_rooms(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Re-validate a stored per-vacuum `rooms` map (room_key -> room dict),
    dropping any room_key whose stored value isn't a dict, and any room_key
    whose validated fields all failed re-validation (nothing left to keep)."""
    out: dict[str, dict[str, Any]] = {}
    for room_key, room_raw in raw.items():
        if not isinstance(room_raw, dict):
            continue
        parsed = _parse_stored_room(room_raw)
        if parsed:
            out[str(room_key)] = parsed
    return out


# docs/42 §3.3/§9 (fáze I addendum) — defensive re-validation of the stored
# card-level `room_style` override, same posture as `_parse_stored_appearance`/
# `_parse_stored_room` above (schema validates on the way IN, this re-validates
# on the way OUT of the store).
def _parse_stored_room_style(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}

    def _ranged_float(key: str) -> None:
        v = raw.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return
        v = float(v)
        if math.isfinite(v) and 0 <= v <= 12:
            out[key] = v

    _ranged_float("border_normal")
    _ranged_float("border_selected")
    return out


def _merge_room_overrides(
    existing: dict[str, dict[str, Any]] | None, rooms: dict[str, dict[str, Any] | None]
) -> dict[str, dict[str, Any]]:
    """Apply one `set_floorplan_seat(rooms=...)` call's per-room_key merge
    onto an existing stored `rooms` map — shared by both the per-vacuum
    branch (split mode) and the card-level branch (merged mode) of
    `AnyVacCoordinator.set_floorplan_seat`, since the merge semantics
    (docs/42 §4.4, fáze K) are identical either way: a dict value sets/
    replaces that one room's override, ``None`` clears just that one room's
    override, and any room_key not mentioned in `rooms` is left untouched.
    Values are already validated by SET_FLOORPLAN_SEAT_SCHEMA's
    `_FLOORPLAN_SEAT_ROOMS_SCHEMA` before this is called."""
    stored_rooms: dict[str, dict[str, Any]] = dict(existing or {})
    for room_key, room_val in rooms.items():
        room_key = str(room_key)
        if room_val is None:
            stored_rooms.pop(room_key, None)
            continue
        rounded_room: dict[str, Any] = {}
        for geo_key in ("map_x", "map_y", "map_w", "map_h"):
            if room_val.get(geo_key) is not None:
                rounded_room[geo_key] = round(float(room_val[geo_key]), 2)
        if "area_id" in room_val:
            rounded_room["area_id"] = room_val["area_id"]
        stored_rooms[room_key] = rounded_room
    return stored_rooms


# 1.83.0 (docs/57 §12): at most this many obstacles are published per vacuum.
OBSTACLES_MAX = 60
# Entries kept per vacuum in `coverage_debug.task_log` (field 2026-12-21).
TASK_LOG_MAX = 120


def _extract_obstacles(map_data: Any) -> list[dict[str, Any]]:
    """Obstacles the robot's camera saw (S7 MaxV, S8 …), in its mm space.

    `obstacles` and `obstacles_with_photo` of the parsed map, the ones the
    user marked as ignored left out; one record per spot. `type` is
    Roborock's obstacle code, `label` the parser's name for it (None when the
    code is unknown), `photo` whether the robot took a photo of it.
    """
    out: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for attr in ("obstacles_with_photo", "obstacles"):
        for ob in getattr(map_data, attr, None) or []:
            x, y = getattr(ob, "x", None), getattr(ob, "y", None)
            if x is None or y is None:
                continue
            key = (int(round(x)), int(round(y)))
            if key in seen:
                continue
            seen.add(key)
            det = getattr(ob, "details", None)
            typ = getattr(det, "type", None)
            conf = getattr(det, "confidence_level", None)
            out.append({
                "x": float(x),
                "y": float(y),
                "type": int(typ) if isinstance(typ, (int, float)) else None,
                "label": getattr(det, "description", None),
                "confidence": round(float(conf), 2) if isinstance(conf, (int, float)) else None,
                "photo": bool(getattr(det, "photo_name", None)) or attr == "obstacles_with_photo",
            })
            if len(out) >= OBSTACLES_MAX:
                return out
    return out


def _obstacles_to(obstacles: list[dict[str, Any]], fn: Callable[[dict[str, float]], dict[str, float] | None]) -> list[dict[str, Any]]:
    """The same obstacles with their point moved by `fn` (px or home px)."""
    res: list[dict[str, Any]] = []
    for ob in obstacles or []:
        q = fn({"x": ob["x"], "y": ob["y"]})
        if q:
            res.append({**{k: v for k, v in ob.items() if k not in ("x", "y")}, "x": q["x"], "y": q["y"]})
    return res


def _px_point(
    p: dict[str, float] | None, aff: tuple[float, float, float, float, float, float]
) -> dict[str, float] | None:
    """Transform one {x, y[, a]} mm point into rendered-image px space. The angle
    ``a`` is passed through unchanged (it is a heading, not a coordinate)."""
    if p is None:
        return None
    x, y = p.get("x"), p.get("y")
    if x is None or y is None:
        return None
    a, b, c, d, e, f = aff
    out: dict[str, float] = {
        "x": round(a * x + b * y + c, 1),
        "y": round(d * x + e * y + f, 1),
    }
    if p.get("a") is not None:
        out["a"] = p["a"]
    return out


def _home_px_heading(a_deg: float, rec: dict[str, Any], frame: dict[str, Any]) -> float:
    """Transform a heading (degrees, robot-mm convention — same space
    `vacuum_position`'s `x`/`y` are in) into the home frame's own PX-space
    heading convention (standard `atan2`: 0° = +x/right, increasing toward
    +y/down — i.e. the raw image-pixel convention, no extra sign flip
    needed by whoever draws it, unlike the legacy per-vacuum `*_px` contract
    where the card itself negates `sin` to undo a flip baked into that
    contract's own solved affine).

    Found 2026-09-14 while wiring the card's home-frame renderer: the FIRST
    real consumer of `vacuum_position_home_px.a` — nothing published it
    correctly before, because nothing had ever needed to read it. A naive
    passthrough of `a_deg` (what shipped in 1.7.0 by mistake) is only
    correct at `rot_deg == 0`; any vacuum registered at 90/180/270°
    (`robot_mm_to_frame_mm`'s own rotation, docs/40 §4.2) would draw its
    marker facing the wrong way once anything actually read this field.

    Deliberately reuses the exact same `robot_mm_to_frame_mm` +
    `mm_to_home_px` pipeline `_home_px_point` uses for positions — two
    points 1mm apart along the heading, transformed exactly like any other
    coordinate pair — rather than re-deriving the rotation/axis-convention
    algebra by hand a second time (docs/14 rule 1): whatever rotation or
    axis convention those already-tested functions apply to a position
    applies identically here, by construction, with no separate formula to
    get wrong.
    """
    rad = math.radians(a_deg)
    x0, y0 = homeframe.robot_mm_to_frame_mm(rec["rot_deg"], rec["tx_mm"], rec["ty_mm"], 0.0, 0.0)
    x1, y1 = homeframe.robot_mm_to_frame_mm(
        rec["rot_deg"], rec["tx_mm"], rec["ty_mm"], math.cos(rad), math.sin(rad)
    )
    cell_mm = frame.get("cell_mm", homeframe.FRAME_CELL_MM)
    scale = frame.get("scale", homeframe.HOME_PX_SCALE)
    px0, py0 = homeframe.mm_to_home_px(frame["origin_mm"], cell_mm, scale, x0, y0)
    px1, py1 = homeframe.mm_to_home_px(frame["origin_mm"], cell_mm, scale, x1, y1)
    return math.degrees(math.atan2(py1 - py0, px1 - px0)) % 360


def _home_px_point(
    p: dict[str, float] | None, rec: dict[str, Any] | None, frame: dict[str, Any] | None
) -> dict[str, float] | None:
    """Transform one {x, y[, a]} point in THIS VACUUM'S OWN mm space into
    published `*_home_px` space (docs/40 §4.2 point 6, kontrakt v3) — the
    stored registration `rec` maps robot mm -> frame mm
    (`homeframe.robot_mm_to_frame_mm`), then the frame's own origin/cell/
    scale maps frame mm -> home px (`homeframe.mm_to_home_px`). Mirrors
    `_px_point`'s shape/rounding so the card treats both contracts
    identically EXCEPT for `a` (see `_home_px_heading` — home-px heading is
    its own self-consistent convention, not a straight copy of the mm-space
    value). None whenever any input is missing (no home-frame registration
    yet for this duid)."""
    if p is None or rec is None or frame is None:
        return None
    x, y = p.get("x"), p.get("y")
    if x is None or y is None:
        return None
    fx_mm, fy_mm = homeframe.robot_mm_to_frame_mm(rec["rot_deg"], rec["tx_mm"], rec["ty_mm"], x, y)
    px, py = homeframe.mm_to_home_px(
        frame["origin_mm"],
        frame.get("cell_mm", homeframe.FRAME_CELL_MM),
        frame.get("scale", homeframe.HOME_PX_SCALE),
        fx_mm,
        fy_mm,
    )
    out: dict[str, float] = {"x": round(px, 1), "y": round(py, 1)}
    if p.get("a") is not None:
        out["a"] = round(_home_px_heading(p["a"], rec, frame), 1)
    return out


def _parse_service_points(stored: Any) -> dict[str, list[dict[str, Any]]]:
    """Load `{duid: [{name, x, y}]}` defensively — a malformed entry is dropped,
    never the whole store (same posture as the other stores)."""
    out: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(stored, dict):
        return out
    for duid, points in stored.items():
        if not isinstance(points, list):
            continue
        kept: list[dict[str, Any]] = []
        for p in points:
            try:
                name = str(p["name"]).strip()
                x, y = float(p["x"]), float(p["y"])
            except (KeyError, TypeError, ValueError):
                continue
            if not name or not (math.isfinite(x) and math.isfinite(y)):
                continue
            if any(k["name"] == name for k in kept) or len(kept) >= SERVICE_POINTS_MAX:
                continue
            kept.append({"name": name[:SERVICE_POINT_NAME_MAX], "x": int(round(x)), "y": int(round(y))})
        if kept:
            out[str(duid)] = kept
    return out


def _room_at(rooms: list[dict[str, Any]], x: float, y: float) -> str | None:
    """Name of the room whose mm bbox holds (x, y); the smallest one when
    bboxes overlap (a bbox is coarser than the room's real shape)."""
    best: tuple[float, str] | None = None
    for r in rooms:
        try:
            x0, x1 = sorted((float(r["x0"]), float(r["x1"])))
            y0, y1 = sorted((float(r["y0"]), float(r["y1"])))
        except (KeyError, TypeError, ValueError):
            continue
        if x0 <= x <= x1 and y0 <= y <= y1 and r.get("name"):
            area = (x1 - x0) * (y1 - y0)
            if best is None or area < best[0]:
                best = (area, r["name"])
    return best[1] if best else None


def _frame_mm_to_home_px(fx_mm: float, fy_mm: float, frame: dict[str, Any]) -> list[float]:
    """Frame-space mm (e.g. an `outline_from_mask` point, already offset by
    the frame's own `origin_mm`) -> published home px `[x, y]` — no
    robot-space registration step, unlike `_home_px_point` above."""
    px, py = homeframe.mm_to_home_px(
        frame["origin_mm"],
        frame.get("cell_mm", homeframe.FRAME_CELL_MM),
        frame.get("scale", homeframe.HOME_PX_SCALE),
        fx_mm,
        fy_mm,
    )
    return [round(px, 1), round(py, 1)]


def _apply_home_frame_contract(
    device: AnyVacDevice,
    path_dry: list[list[dict[str, float]]],
    path_wet: list[list[dict[str, float]]],
    home_frames: dict[str, dict[str, Any]],
    robot_frame: dict[str, str],
    room_masks: dict[str, dict[str, dict[int, Any]]],
) -> None:
    """Kontrakt v3 (docs/40 §4.2 point 6, additive — every `*_px` attribute
    stays untouched): the SAME points already on `device.data`, re-expressed
    in the shared home frame's own px space, for a vacuum that has a
    home-frame registration. Mutates `device.data`/`device.data["rooms"]` in
    place, mirroring the v2 `*_px` block's own style. Factored out of
    `_async_update_data` (a plain function, not a method) purely so it can be
    unit-tested directly against a hand-built `AnyVacDevice` + frame table,
    without the full Roborock piggyback tree `_async_update_data` itself
    needs (docs/14 rule 1 — no second implementation of this logic for
    tests). `home_frame`/`registration` are `None` and every `*_home_px` is
    `None`/`[]` when this duid has no assignment yet (self-test disabled,
    not polled since restart, or `unaligned` with no matching frame) — the
    card falls back to today's per-vacuum px contract in that case."""
    frame_id = robot_frame.get(device.duid)
    frame = home_frames.get(frame_id) if frame_id else None
    rec = (frame.get("robots") or {}).get(device.duid) if frame is not None else None
    if frame is None or rec is None:
        device.data["home_frame"] = None
        device.data["registration"] = None
        device.data["vacuum_position_home_px"] = None
        device.data["charger_home_px"] = None
        device.data["path_dry_home_px"] = []
        device.data["path_wet_home_px"] = []
        device.data["obstacles_home_px"] = []
        for room in device.data.get("rooms", []):
            room["bbox_home_px"] = None
            room["outline_home_px"] = None
            room["home_room_id"] = None
        return

    cell_mm = frame.get("cell_mm", homeframe.FRAME_CELL_MM)
    scale = frame.get("scale", homeframe.HOME_PX_SCALE)
    device.data["home_frame"] = {
        "id": frame_id,
        "cell_mm": cell_mm,
        "scale": scale,
        "width_px": frame["width"] * scale,
        "height_px": frame["height"] * scale,
    }
    device.data["registration"] = {
        "status": rec.get("status"),
        "method": rec.get("method"),
        "rotation_deg": rec.get("rot_deg"),
        "score": rec.get("score"),
        "iou": rec.get("iou"),
        "wall_conflict": rec.get("wall_conflict"),
    }
    device.data["vacuum_position_home_px"] = _home_px_point(
        device.data.get("vacuum_position"), rec, frame
    )
    device.data["charger_home_px"] = _home_px_point(device.data.get("charger"), rec, frame)
    device.data["obstacles_home_px"] = _obstacles_to(
        device.data.get("obstacles") or [], lambda p: _home_px_point(p, rec, frame)
    )
    device.data["path_dry_home_px"] = [
        seg_px
        for seg in path_dry
        if (seg_px := [q for p in seg if (q := _home_px_point(p, rec, frame))])
    ]
    device.data["path_wet_home_px"] = [
        seg_px
        for seg in path_wet
        if (seg_px := [q for p in seg if (q := _home_px_point(p, rec, frame))])
    ]
    # `outline_home_px`/`home_room_id` (docs/40 §4.2 point 6 "vedlejší
    # produkt"): from the in-memory-only per-segment masks cached at the
    # last registration event (never a fresh decode on the hot poll path —
    # see `_home_frame_room_masks`'s own docstring in `__init__`).
    frame_masks = room_masks.get(frame_id) or {}
    seg_masks = frame_masks.get(device.duid) or {}
    home_room_ids = homeframe.room_identity(frame_masks) if frame_masks else {}
    for room in device.data.get("rooms", []):
        p0 = _home_px_point({"x": room.get("x0"), "y": room.get("y0")}, rec, frame)
        p1 = _home_px_point({"x": room.get("x1"), "y": room.get("y1")}, rec, frame)
        if p0 and p1:
            room["bbox_home_px"] = {
                "x0": min(p0["x"], p1["x"]),
                "y0": min(p0["y"], p1["y"]),
                "x1": max(p0["x"], p1["x"]),
                "y1": max(p0["y"], p1["y"]),
            }
        else:
            room["bbox_home_px"] = None
        seg_id = room.get("segment_id")
        mask = seg_masks.get(seg_id) if seg_id is not None else None
        if mask is not None and mask.any():
            outline_local = homeframe.outline_from_mask(
                mask, cell_mm, label=f"{device.name} / {room.get('name')} (segment {seg_id})"
            )
            room["outline_home_px"] = [
                _frame_mm_to_home_px(frame["origin_mm"][0] + ox, frame["origin_mm"][1] + oy, frame)
                for ox, oy in outline_local
            ] or None
        else:
            room["outline_home_px"] = None
        room["home_room_id"] = home_room_ids.get((device.duid, seg_id)) if seg_id is not None else None


def _extract_debug(map_data: Any) -> dict[str, Any]:
    """Debug exposure of so-far unadopted MapData fields (docs/17 §2) — for reverse
    engineering which sources are worth adopting (goto/predicted path for transit
    labeling, no-go areas for coverage totals, …). Everything defensive: a missing
    field just reports 0 / []."""
    out: dict[str, Any] = {}

    # Navigation routes — the transit-labeling candidates.
    for name in ("goto_path", "predicted_path"):
        obj = getattr(map_data, name, None)
        pts: list[dict[str, float]] = []
        subpaths = getattr(obj, "path", None) if obj is not None else None
        if subpaths:
            for sub in subpaths:
                for pt in sub:
                    px = getattr(pt, "x", None)
                    py = getattr(pt, "y", None)
                    if px is not None and py is not None:
                        pts.append({"x": px, "y": py})
        out[f"{name}_points"] = len(pts)
        out[name] = _decimate(pts, 60)

    def _shape_list(attr: str) -> list[dict[str, float]]:
        res: list[dict[str, float]] = []
        for obj in getattr(map_data, attr, None) or []:
            shape: dict[str, float] = {}
            for k in ("x0", "y0", "x1", "y1", "x2", "y2", "x3", "y3", "x", "y"):
                v = getattr(obj, k, None)
                if v is not None:
                    shape[k] = v
            if shape:
                res.append(shape)
        return res

    # NOTE: `walls` are USER-DRAWN virtual walls (differ per robot). Physical walls =
    # the image pixel layer ("Show walls" render toggle draws them from pixels).
    out["walls"] = _shape_list("walls")
    out["no_go_areas"] = _shape_list("no_go_areas")
    out["no_mopping_areas"] = _shape_list("no_mopping_areas")
    out["no_carpet_areas"] = _shape_list("no_carpet_areas")
    out["zones"] = _shape_list("zones")
    out["cleaned_areas"] = _shape_list("cleaned_areas") or _shape_list("cleaned_area")
    out["goto"] = _point(getattr(map_data, "goto", None))

    def _obstacle_list(attr: str) -> list[dict[str, Any]]:
        res: list[dict[str, Any]] = []
        for ob in getattr(map_data, attr, None) or []:
            rec: dict[str, Any] = {}
            for k in ("x", "y"):
                v = getattr(ob, k, None)
                if v is not None:
                    rec[k] = v
            for k in ("type", "details"):
                v = getattr(ob, k, None)
                if v is not None:
                    rec[k] = str(v)
            if rec:
                res.append(rec)
        return res

    for attr in ("obstacles", "obstacles_with_photo", "ignored_obstacles", "ignored_obstacles_with_photo"):
        obs = _obstacle_list(attr)
        out[attr] = obs[:30]
        out[f"{attr}_count"] = len(obs)

    # Presence/size probes for heavier structures.
    for name in ("blocks",):
        v = getattr(map_data, name, None)
        try:
            out[f"{name}_count"] = len(v) if v is not None else 0
        except TypeError:
            out[f"{name}_count"] = 1 if v is not None else 0

    # Carpet detection (ultrasonic models, e.g. S7): cells the ROBOT believes are
    # carpet — false positives (mats, thresholds, glossy tiles) are common, so the
    # coordinates matter more than the count.
    carpet = getattr(map_data, "carpet_map", None)
    try:
        out["carpet_map_count"] = len(carpet) if carpet is not None else 0
    except TypeError:
        out["carpet_map_count"] = 1 if carpet is not None else 0
    carpet_sample: list[Any] = []
    if carpet:
        try:
            for item in list(carpet)[:30]:
                p = _point(item)
                carpet_sample.append(p if p is not None else str(item))
        except TypeError:
            carpet_sample = [str(carpet)[:200]]
    out["carpet_map_sample"] = carpet_sample
    img = getattr(map_data, "image", None)
    out["image_present"] = img is not None
    out["image_data_type"] = type(getattr(img, "data", None)).__name__ if img is not None else None

    # docs/40 Fáze 0: raw-map inventory, purely diagnostic (no behaviour depends on
    # these). `map_index`/`map_sequence` come from the parser's own header read,
    # exposed via `additional_parameters` (vacuum-map-parser-roborock 0.1.5) — never
    # assume the key exists, a parser version bump may drop or rename it.
    add_params = getattr(map_data, "additional_parameters", None)
    out["map_index"] = add_params.get("map_index") if isinstance(add_params, dict) else None
    out["map_sequence"] = add_params.get("map_sequence") if isinstance(add_params, dict) else None
    # `image.dimensions` already reflects the library's own trim/crop, which can
    # differ from the raw IMAGE block header docs/40 §2 decodes directly from
    # bytes — recording both here is exactly the discrepancy Fáze 0's report is
    # meant to surface, not something to reconcile in code.
    dims = getattr(img, "dimensions", None) if img is not None else None
    out["image_top"] = getattr(dims, "top", None) if dims is not None else None
    out["image_left"] = getattr(dims, "left", None) if dims is not None else None
    out["image_width"] = getattr(dims, "width", None) if dims is not None else None
    out["image_height"] = getattr(dims, "height", None) if dims is not None else None

    # Field inventory — the definitive ground truth: every public, non-callable field
    # the parser actually carries on THIS model. Ends the guesswork about what exists.
    def _fields(obj: Any) -> list[str]:
        names: list[str] = []
        for k in dir(obj):
            if k.startswith("_"):
                continue
            try:
                v = getattr(obj, k)
            except Exception:  # noqa: BLE001 - a raising property is still a field
                names.append(k + "!")
                continue
            if callable(v):
                continue
            names.append(k)
        return sorted(names)

    out["map_data_fields"] = _fields(map_data)
    out["image_fields"] = _fields(img) if img is not None else []

    return out


def _current_map_flag(home: Any, last: int | None = None) -> int | None:
    """The flag of the map the robot has loaded; `last` = the one it had before.

    1.84.1 (field 2026-12-24): a robot called home a second after it started
    says "no map loaded" (`map_status`) although it stands in its dock and its
    saved maps are all there. Roborock then has no current map and no room
    names, and AnyVac dropped the robot from every plan. The last map stays in
    use as long as Roborock still has it."""
    flag = getattr(getattr(home, "current_map_data", None), "map_flag", None)
    if flag is not None:
        return flag
    return last if last is not None and last in (getattr(home, "home_map_info", None) or {}) else None


def _resolve_map_content(coord: Any, last_flag: int | None = None) -> Any | None:
    """Resolve the current (or best-effort fallback) ``MapContent`` object for one
    Roborock v1 coordinator. Factored out of `_extract_device` (docs/40 Fáze 0) so
    `AnyVacCoordinator.raw_map_for` — a second, on-demand caller needing the same
    object, for `anyvac.dump_raw_map` — does not reimplement this walk a second
    time (docs/14 rule 1 / docs/34 finding B4). Same defensive getattr-chain,
    same "prefer current map, else any cached one" fallback as before."""
    home = getattr(getattr(coord, "properties_api", None), "home", None)
    if home is None:
        return None
    contents = getattr(home, "home_map_content", None) or {}
    flag = _current_map_flag(home, last_flag)
    map_content = contents.get(flag) if flag is not None else None
    if map_content is None:
        map_content = next(iter(contents.values()), None)
    return map_content


def _current_map_entity(hass: Any, coord: Any, home: Any, last_flag: int | None = None) -> str | None:
    """The `image` entity of the robot's current map. The Roborock integration
    names it `{duid_slug}_map_{map name or "Map <flag>"}` (its own unique id);
    None when anything on the way is missing."""
    try:
        flag = _current_map_flag(home, last_flag)
        infos = getattr(home, "home_map_info", None) or {}
        info = infos.get(flag) if flag is not None else None
        slug = getattr(coord, "duid_slug", None)
        if hass is None or info is None or not slug:
            return None
        name = getattr(info, "name", None) or f"Map {flag}"
        from homeassistant.helpers import entity_registry as er

        return er.async_get(hass).async_get_entity_id("image", ROBOROCK_DOMAIN, f"{slug}_map_{name}")
    except Exception:  # noqa: BLE001 - a lookup must never break the update
        return None


def _dock_error_name(err: Any) -> str | None:
    """Name of a set dock error (`RoborockDockErrorCode`), None for none/ok."""
    try:
        if err is None or int(err) == 0:
            return None
    except (TypeError, ValueError):
        return None
    name = getattr(err, "name", None)
    return str(name) if name else f"code_{int(err)}"


def _enum_name(value: Any) -> str | None:
    """Name of an enum status value, None when not reported."""
    if value is None:
        return None
    name = getattr(value, "name", None)
    return str(name) if name else str(value)


def _raw_map_bytes(coord: Any, last_flag: int | None = None) -> bytes | None:
    """Raw map bytes of one Roborock v1 coordinator's current map, or None
    (docs/47 — the change test behind the map-snapshot driven refresh)."""
    map_content = _resolve_map_content(coord, last_flag)
    raw = getattr(map_content, "raw_api_response", None) if map_content else None
    return raw if isinstance(raw, (bytes, bytearray)) else None


def _compute_home_frame_result(
    frames_snapshot: dict[str, dict[str, Any]],
    robot_frame_snapshot: dict[str, str],
    duid: str,
    raw: bytes,
    map_index: Any,
    map_sequence: Any,
    grid_sha1: str,
    lib_rooms: dict[int, Any],
    now_iso: str,
) -> dict[str, Any]:
    """Pure docs/40 §4.2 home-frame registration step for ONE duid's changed
    map. A pure function — everything it needs is passed in as a snapshot
    (never live coordinator state) and everything it returns is a plain
    description of what changed — so `AnyVacCoordinator` can run it in
    `hass.async_add_executor_job` while other work continues on the event
    loop. Frames are only ever REPLACED wholesale (`homeframe.
    merge_robot_into_frame`/`grow_frame_canvas` both copy-on-write), so a
    concurrent caller still holding an old frame object from `frames_snapshot`
    is never corrupted by this call's result being applied afterwards.

    Lifecycle (docs/40 §4.2, numbered to match that section):
    1. Decode + self-test against the library's own room bboxes; a failed
       self-test PERMANENTLY disables registration for this duid (never a
       silent "best effort" geometry) — ``disabled: True``.
    2. No frames exist anywhere yet -> this duid founds the very first frame,
       identity (0°, 0, 0), status ``reference``.
    3. Otherwise: try registering this duid's floor mask against the frame it
       is ALREADY assigned to first (continuity — point 5 below), then, if
       that fails the gate (or it has no assignment yet), against every OTHER
       known frame, keeping the best gate-passing result.
    4. Nothing passes the gate anywhere -> a brand-new frame is founded for
       this duid. If frames already existed elsewhere, this is published as
       ``unaligned`` (docs/40 §4.2 point 4: "different floor" is the expected
       reading, even though the new frame's own internal record for this duid
       is technically ``method: reference``); if `frames_snapshot` was
       completely empty this really is the first robot ever, so ``reference``.
    5. A duid that founded its OWN frame, remapped, and now fails to
       re-register against that SAME frame ("opravdu jiný byt") gets a new
       frame; the old one is kept (never deleted) and flagged
       ``stale_frame_id`` for the caller to mark ``{"stale": True}`` so the
       card can prompt to re-accept a new floorplan rather than silently
       losing it.
    """
    result: dict[str, Any] = {
        "duid": duid,
        "cache_key": (map_index, map_sequence, grid_sha1),
        "disabled": False,
        "error": None,
        "updated_frames": {},
        "removed_robot_from_frames": [],
        "robot_frame": None,
        "stale_frame_id": None,
        "origin_shifted": False,
        "status": None,
        "score": None,
        "iou": None,
        "method": None,
        "rot_deg": None,
        "wall_conflict": None,
        "segment_masks": {},
    }
    try:
        grid = homeframe.decode_grid(raw)
    except Exception as err:  # noqa: BLE001 - a malformed/short raw blob, never fatal
        result["error"] = f"decode_grid: {err}"
        return result

    if lib_rooms and not homeframe.grid_self_test(grid, lib_rooms):
        result["disabled"] = True
        result["status"] = "disabled"
        result["error"] = "grid_self_test failed"
        return result

    def _record(
        rot_deg: float, tx_mm: float, ty_mm: float, score: float, iou: float, method: str, status: str
    ) -> dict[str, Any]:
        return {
            "rot_deg": rot_deg, "tx_mm": tx_mm, "ty_mm": ty_mm, "score": score, "iou": iou,
            "method": method, "status": status, "map_index": map_index, "map_sequence": map_sequence,
            "grid_sha1": grid_sha1, "updated": now_iso,
        }

    def _found_new_frame(status: str) -> dict[str, Any]:
        margin_cells = max(1, round(homeframe.FRAME_MARGIN_MM / homeframe.FRAME_CELL_MM))
        width = grid.width + 2 * margin_cells
        height = grid.height + 2 * margin_cells
        floor_mask = np.zeros((height, width), dtype=bool)
        wall_mask = np.zeros((height, width), dtype=bool)
        floor_mask[margin_cells : margin_cells + grid.height, margin_cells : margin_cells + grid.width] = grid.floor
        wall_mask[margin_cells : margin_cells + grid.height, margin_cells : margin_cells + grid.width] = grid.wall
        origin_mm = (
            (grid.left - margin_cells) * homeframe.CELL_MM,
            (grid.top - margin_cells) * homeframe.CELL_MM,
        )
        return {
            "origin_mm": origin_mm, "cell_mm": float(homeframe.FRAME_CELL_MM),
            "scale": float(homeframe.HOME_PX_SCALE), "width": width, "height": height,
            "epoch": 1, "floor_mask": floor_mask, "wall_mask": wall_mask,
            "robots": {duid: _record(0.0, 0.0, 0.0, 1.0, 1.0, "reference", status)},
        }

    # Continuity first (docs/40 §4.2 point 5): the frame this duid is already
    # in keeps it as long as it still matches AND other robots share it.
    #
    # 1.57.1: a frame this duid holds ALONE does not short-circuit the search.
    # Registrations used to run concurrently against one snapshot, so on a
    # fresh start every robot saw no frames and founded its own; continuity
    # then kept each one in its private frame forever (it always matches
    # itself). Now a robot alone in its frame joins another frame that passes
    # the gate, and its old frame — left empty — is marked stale.
    #
    # The gate is floor overlap (covered / IoU) AND `wall_conflict`: floor
    # blobs alone matched a one-room cellar to the flat at covered 0.72 / IoU
    # 0.67; its walls cut through the flat's open floor (conflict 0.72+), the
    # same flat's robots stay at 0.21-0.41.
    current_frame_id = robot_frame_snapshot.get(duid)
    candidates: list[str] = [current_frame_id] if current_frame_id in frames_snapshot else []
    candidates += [fid for fid in frames_snapshot if fid not in candidates]

    def _others(fid: str) -> bool:
        return any(d != duid for d in (frames_snapshot[fid].get("robots") or {}))

    passing: list[tuple[str, Any, tuple[float, float, float], float]] = []
    for fid in candidates:
        frame = frames_snapshot[fid]
        if frame.get("stale") or not frame.get("width") or not frame.get("height"):
            continue
        if fid != current_frame_id and not _others(fid):
            continue  # an empty frame is no reference
        reg = homeframe.register_with_fallback(grid.floor, frame["floor_mask"])
        if reg.covered < homeframe.DEFAULT_GATE_COVERED or reg.iou < homeframe.DEFAULT_GATE_IOU:
            continue
        affine = homeframe.affine_from_registration(reg, grid, frame["origin_mm"])
        if fid == current_frame_id and not _others(fid):
            conflict = 0.0  # its own map: walls agree by construction
        else:
            conflict = homeframe.wall_conflict(frame, grid, *affine)
        if conflict > homeframe.DEFAULT_GATE_WALL_CONFLICT:
            continue
        passing.append((fid, reg, affine, conflict))
        if fid == current_frame_id and _others(fid):
            break

    best: tuple[str, Any, tuple[float, float, float], float] | None = None
    shared = [p for p in passing if _others(p[0])]
    pool = shared or passing
    for cand in pool:
        if best is None or (cand[1].covered, cand[1].iou) > (best[1].covered, best[1].iou):
            best = cand
    if shared and current_frame_id in [p[0] for p in shared]:
        best = next(p for p in shared if p[0] == current_frame_id)

    if best is not None:
        fid, reg, (rot_deg, tx_mm, ty_mm), conflict = best
        frame = frames_snapshot[fid]
        merged = homeframe.merge_robot_into_frame(frame, grid, rot_deg, tx_mm, ty_mm)
        was_founder = (frame.get("robots") or {}).get(duid, {}).get("method") == "reference"
        status = "reference" if was_founder else "aligned"
        merged["robots"][duid] = _record(
            rot_deg, tx_mm, ty_mm, reg.covered, reg.iou,
            "reference" if was_founder else reg.method, status,
        )
        merged["robots"][duid]["wall_conflict"] = round(conflict, 3)
        result["updated_frames"][fid] = merged
        result["robot_frame"] = fid
        result["status"] = status
        result["score"] = reg.covered
        result["iou"] = reg.iou
        result["method"] = reg.method
        result["rot_deg"] = rot_deg
        result["wall_conflict"] = conflict
        # docs/40 §4.2 point 6 byproduct (`outline_home_px`/`home_room_id`):
        # one full-frame-sized mask per room segment, registered the SAME
        # point-based way the floor/wall masks were just merged — computed
        # against `merged`'s FINAL shape/origin (post growth/shift), never
        # persisted (docs/40 §4.2's on-disk schema stays exactly as
        # specified — this is coordinator-side, in-memory-only cache).
        result["segment_masks"] = homeframe.segment_masks_in_frame(
            grid, rot_deg, tx_mm, ty_mm, merged["origin_mm"], merged.get("cell_mm", homeframe.FRAME_CELL_MM),
            merged["width"], merged["height"],
        )
        if merged.get("epoch") != frame.get("epoch", 1):
            result["origin_shifted"] = True
        if current_frame_id and current_frame_id != fid:
            result["removed_robot_from_frames"].append(current_frame_id)
        return result

    # Nothing matched anywhere -> found a brand-new frame for this duid
    # (docs/40 §4.2 point 4: "unaligned -> robot dostane vlastní frame").
    new_frame_id = str(uuid.uuid4())
    new_status = "reference" if not frames_snapshot else "unaligned"
    new_frame = _found_new_frame(new_status)
    result["updated_frames"][new_frame_id] = new_frame
    result["robot_frame"] = new_frame_id
    result["status"] = new_status
    result["score"] = 1.0
    result["iou"] = 1.0
    result["method"] = "reference"
    result["rot_deg"] = 0.0
    result["segment_masks"] = homeframe.segment_masks_in_frame(
        grid, 0.0, 0.0, 0.0, new_frame["origin_mm"], new_frame["cell_mm"],
        new_frame["width"], new_frame["height"],
    )
    if current_frame_id and current_frame_id in frames_snapshot:
        was_founder = (frames_snapshot[current_frame_id].get("robots") or {}).get(duid, {}).get(
            "method"
        ) == "reference"
        if was_founder:
            result["stale_frame_id"] = current_frame_id
        else:
            result["removed_robot_from_frames"].append(current_frame_id)
    return result


def _extract_map(map_data: Any, decimate: bool = True) -> dict[str, Any]:
    """Pull the fields the card needs out of a parser MapData object."""
    out: dict[str, Any] = {}

    out["vacuum_position"] = _point(getattr(map_data, "vacuum_position", None))
    out["charger"] = _point(getattr(map_data, "charger", None))

    # Calibration points (vacuum mm <-> map px), computed by the parser itself.
    try:
        out["calibration_points"] = map_data.calibration()
    except Exception as err:  # noqa: BLE001 - never let calibration break the update
        _LOGGER.debug("AnyVac: calibration() failed: %s", err)
        out["calibration_points"] = None

    # Cleaning path: list[list[Point]] -> flat decimated list of {x, y}.
    flat: list[dict[str, float]] = []
    path_obj = getattr(map_data, "path", None)
    subpaths = getattr(path_obj, "path", None) if path_obj is not None else None
    if subpaths:
        for sub in subpaths:
            for pt in sub:
                px = getattr(pt, "x", None)
                py = getattr(pt, "y", None)
                if px is not None and py is not None:
                    flat.append({"x": px, "y": py})
    # `decimate=False` (D4, 1.52.3): the decimated `path` / `mop_path` only feed the
    # opt-in legacy mm attributes; with those off they were computed (20-40 ms per
    # vacuum and poll, on the event loop) and then dropped. The raw list is handed
    # over untouched — `_async_update_data` pops it, nothing else reads it.
    out["path"] = _decimate(flat, PATH_MAX_POINTS) if decimate else flat
    out["path_points"] = len(flat)  # raw (undecimated) count — grows through the clean

    # Mop (wet) path as a separate layer.
    mflat: list[dict[str, float]] = []
    mop_obj = getattr(map_data, "mop_path", None)
    msub = getattr(mop_obj, "path", None) if mop_obj is not None else None
    if msub:
        for sub in msub:
            for pt in sub:
                mx = getattr(pt, "x", None)
                my = getattr(pt, "y", None)
                if mx is not None and my is not None:
                    mflat.append({"x": mx, "y": my})
    out["mop_path"] = _decimate(mflat, PATH_MAX_POINTS) if decimate else mflat
    out["mop_path_points"] = len(mflat)

    # Rooms: {segment_number: Room} -> list of plain dicts.
    rooms: list[dict[str, Any]] = []
    room_dict = getattr(map_data, "rooms", None) or {}
    for num, room in room_dict.items():
        rooms.append(
            {
                "segment_id": getattr(room, "number", num),
                "name": getattr(room, "name", None),
                "x0": getattr(room, "x0", None),
                "y0": getattr(room, "y0", None),
                "x1": getattr(room, "x1", None),
                "y1": getattr(room, "y1", None),
                "pos_x": getattr(room, "pos_x", None),
                "pos_y": getattr(room, "pos_y", None),
            }
        )
    out["rooms"] = rooms
    # Same {segment_number: Room} dict, kept transiently (docs/40 §4.2/§4.3)
    # so `_maybe_register_home_frame` can pass it straight to
    # `homeframe.grid_self_test` as `lib_rooms` without a second parse of the
    # raw map (docs/14 rule 1) — popped before the data is exposed on the
    # sensor, same as `_path_dry`/`_path_wet` below.
    out["_lib_rooms"] = dict(room_dict)

    # Full (undecimated) trajectories, kept transiently so the coordinator can attribute
    # only the newly-added points to the room currently being cleaned. Dry (vacuum) and
    # wet (mop) are kept separate so coverage can be reported per clean type. Popped
    # before the data is exposed on the sensor.
    out["_path_dry"] = flat
    out["_path_wet"] = mflat

    # Which segments the robot has cleaned (this session) + where it currently is.
    out["cleaned_rooms"] = sorted(getattr(map_data, "cleaned_rooms", None) or [])
    # Segments of the RUNNING clean (docs/45 §2.2): the map's BLOCKS block —
    # one byte per segment id, present only while a segment clean runs, and
    # carrying the whole ordered list (verified on S6/S7/S8 dumps 2026-09-30:
    # a room the robot only drove through is absent, a later target present).
    # `vacuum-map-parser-roborock` keeps it as raw bytes and never fills
    # `cleaned_rooms` from it, which is why `cleaned_rooms` above is empty.
    blocks = getattr(map_data, "blocks", None)
    out["target_segments"] = (
        sorted({int(b) for b in blocks if int(b) > 0})
        if isinstance(blocks, (bytes, bytearray, list, tuple))
        else []
    )
    out["vacuum_room"] = getattr(map_data, "vacuum_room", None)
    out["vacuum_room_name"] = getattr(map_data, "vacuum_room_name", None)

    # Image dimensions (for mm <-> map-pixel conversions on the card side).
    img = getattr(map_data, "image", None)
    dims = getattr(img, "dimensions", None) if img is not None else None
    if dims is not None:
        out["image_dims"] = {
            "top": getattr(dims, "top", None),
            "left": getattr(dims, "left", None),
            "width": getattr(dims, "width", None),
            "height": getattr(dims, "height", None),
            "scale": getattr(dims, "scale", None),
            "rotation": getattr(dims, "rotation", None),
        }

    return out


def _path_mm(points: list[dict[str, float]]) -> float:
    """Length of a trajectory, jumps between separate stretches left out."""
    total = 0.0
    for a, b in zip(points, points[1:]):
        try:
            d = math.hypot(float(b["x"]) - float(a["x"]), float(b["y"]) - float(a["y"]))
        except (KeyError, TypeError, ValueError):
            continue
        if d < 1000.0:
            total += d
    return total


class AnyVacCoordinator(DataUpdateCoordinator[dict[str, AnyVacDevice]]):
    """Periodically read parsed map data from the Roborock integration."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.entry = entry
        # 1.51.8 (plan po auditu, B2): every Store's latest delayed-save data
        # function, so `async_shutdown` can write what is still pending. HA's own
        # final write only runs when HA stops; on an entry reload the old
        # coordinator's timers used to fire AFTER the new one had loaded the
        # files, overwriting newer data with the old snapshot — or the pending
        # write was simply lost.
        self._pending_saves: dict[Store, Callable[[], Any]] = {}
        # duid -> has the mop mopped since its last wash (None = not seen yet).
        self._mop_dirty: dict[str, bool] = {}
        # duid -> [minutes the mop was down in a cleaning state since its last
        # wash (None = no wash seen yet), time of the last update]. The
        # firmware's wash interval counts TASK time, transit inside the task
        # included, across chained tasks (field 2026-12-10).
        self._mop_since_wash: dict[str, list[Any]] = {}
        # duid -> a turn home read as the firmware's mid-task mop wash: the task
        # stays open (`_track_and_emit`).
        self._mid_wash: dict[str, bool] = {}
        self._store: Store = Store(hass, 1, f"{DOMAIN}_room_history")
        # Read once at construction: `__init__.py` reloads the entry on an
        # options change (`async_update_listener`), so a new coordinator picks
        # up the new value — no need to re-read it on every poll.
        self._expose_legacy_mm: bool = entry.options.get(
            OPT_EXPOSE_LEGACY_MM, DEFAULT_EXPOSE_LEGACY_MM
        )
        # Cross-vacuum room history keyed by room NAME: {name: {dry, wet, any: iso}}
        self._history: dict[str, dict[str, str]] = {}
        self._was_cleaning: dict[str, bool] = {}
        self._session_rooms: dict[str, set[str]] = {}
        self._session_start: dict[str, datetime] = {}
        self._est_store: Store = Store(hass, 1, f"{DOMAIN}_room_estimates")
        # Estimates learned before 1.63.0 were whole cleans (all passes in
        # one value). (duid, room, kind) here = such a value: the planner does
        # not multiply it by `repeat`, and the first per-pass sample replaces
        # it (field 2026-11-27: 402 min left for ~2 h of cleaning).
        self._est_legacy: set[tuple[str, str, str]] = set()
        # Learned clean-time estimates kept PER VACUUM (cleaning speeds differ between
        # models, so they are never shared): {duid: {room_name: {dry: min, wet: min}}}
        self._estimates: dict[str, dict[str, dict[str, float]]] = {}
        # docs/54 B3: per estimate {n, err} — samples and the rolling relative
        # error of the estimate against each new sample. Saved with the
        # estimates (`__stats`).
        self._est_stats: dict[str, dict[str, dict[str, dict[str, float]]]] = {}
        # Room-done detection (orchestrator real-time signal): debounce a room change
        # over consecutive polls so a momentary boundary cross does not fire.
        self._raw_room: dict[str, str | None] = {}
        self._raw_count: dict[str, int] = {}
        self._confirmed_room: dict[str, str | None] = {}
        # Rooms the robot was *confirmed* in this session (debounced) — used for the
        # single-room calibration check so a momentary boundary cross does not count.
        self._session_confirmed: dict[str, set[str]] = {}
        # Clean type observed *while actually cleaning a room* this session. The robot
        # resets its settings to default at the end of a clean, so the clean_type read
        # at the finish poll is unreliable — capture it mid-clean instead.
        self._session_clean_type: dict[str, str] = {}
        # First candidate of the two-poll stability check of that capture (docs/49).
        self._signal_candidate: dict[str, str] = {}
        # Verdict of the LAST finished run per vacuum: {kind, source, finished_at,
        # rooms}. Persisted (`_last_run_store`) — the idle `clean_type` is null, so
        # this is what a card/automation reads after the run (docs/49).
        self._last_run_store: Store = Store(hass, 1, f"{DOMAIN}_last_run")
        self._last_run: dict[str, dict[str, Any]] = {}
        # Diagnostics: the last single-room calibration decision per vacuum (for the
        # card's Debug tab) — so you can see exactly why an estimate did / didn't write.
        self._last_calib: dict[str, dict[str, Any]] = {}
        # Card-level room selection (which rooms are queued to clean), shared across
        # devices and fed to the orchestrator. Persisted across restarts.
        self._sel_store: Store = Store(hass, 1, f"{DOMAIN}_selection")
        self._selected_rooms: set[str] = set()
        # Per-room, per-pass vacuum pins (docs/18 §7e, per-kind since 2026-07-25):
        # the user's "clean THIS room's dry/wet pass with THAT robot" overrides,
        # {room_name: {"dry": vacuum entity_id or duid, "wet": ...}}. dry and wet
        # are independent — a fleet with no dual-capable robot (e.g. dry-only S6/S7
        # + wet-only S8) needs to be able to hold both preferences for the same
        # room at once, which a single flat {room: vacuum} value could not do: the
        # last pin set always silently overwrote the other pass's, and the planner
        # would fall back to automatic assignment (with a WARNING) for whichever
        # pass no longer matched the stored vacuum every single time. Shared across
        # devices like the selection; the planner uses this as the default `pin`
        # (an explicit `pin` parameter on anyvac.clean wins). Each pass auto-clears
        # once that pass of the room actually finishes. Persisted across restarts.
        self._pins_store: Store = Store(hass, 1, f"{DOMAIN}_room_pins")
        self._room_pins: dict[str, dict[str, str]] = {}
        # Vacuum roles (roles.py, 1.66.0): {duid: "auto"/"dry"/"wet"/"both"},
        # the planner's default candidates when a call has no `vacuums`. A duid
        # with an entry was set by the user (even to "auto"); the card uploads
        # its old `clean_type` config only for a vacuum without one. Persisted.
        self._roles_store: Store = Store(hass, 1, f"{DOMAIN}_vacuum_roles")
        self._vacuum_roles: dict[str, str] = {}
        # Setting presets (presets.py, 1.67.0): {duid: {"presets": [...],
        # "active": id | None}}. A duid with an entry was set by the user (even
        # to an empty list); the card uploads its old config only for a vacuum
        # without one. The planner uses the active preset whenever a call has
        # no `settings` for that vacuum. Persisted.
        self._presets_store: Store = Store(hass, 1, f"{DOMAIN}_presets")
        self._presets: dict[str, dict[str, Any]] = {}
        # Room cleaning sequence (docs/19): the order configured in the Roborock app,
        # which is dominant regardless of what order HA sends segment ids in — the
        # firmware always visits rooms in this order (confirmed in the field across
        # thousands of cleans). We don't control it, we just need to KNOW it so the
        # planner can predict per-room dry-finish / wet-start timing instead of
        # guessing. {room_name: 1-based position}. Backend-owned (not card config)
        # for the same reason as room_pins: it's a physical fact, not a per-dashboard
        # preference, and multiple cards/browsers would otherwise duplicate it.
        # Persisted across restarts.
        # Legacy store of the hand-edited room order (docs/19, removed in 1.60.0,
        # docs/52 O1). Never read again; kept so uninstall removes the file.
        self._seq_store: Store = Store(hass, 1, f"{DOMAIN}_room_sequence")
        # The running room-by-room job (docs/52 §9.5), saved on every change of an
        # item so a Home Assistant restart resumes it. Written by the job runner.
        self._job_store: Store = Store(hass, 1, f"{DOMAIN}_job")
        self._job_saved: dict[str, Any] | None = None
        # Named service points (docs/52 §5 item 7): {duid: [{name, x, y}]} in
        # the robot's OWN mm — what `app_goto_target` takes, so going there
        # needs no conversion. Persisted across restarts.
        self._sp_store: Store = Store(hass, 1, f"{DOMAIN}_service_points")
        # docs/54 B5: saved zones per vacuum, robot mm.
        self._zone_store: Store = Store(hass, 1, f"{DOMAIN}_saved_zones")
        self._saved_zones: dict[str, list[dict[str, Any]]] = {}
        # docs/54 B1: room rules by room name, for every vacuum.
        self._rules_store: Store = Store(hass, 1, f"{DOMAIN}_room_rules")
        self._room_rules: dict[str, list[dict[str, Any]]] = {}
        self._rule_ents: frozenset[str] = frozenset()
        self._rule_unsub: Any = None
        # docs/53 §3: travel between rooms. Default from the floor of the map
        # (`transit.floor_minutes`, computed in the executor when the map
        # changes), measured transits on top (last 5 per robot and pair, low median).
        self._transit_store: Store = Store(hass, 1, f"{DOMAIN}_transit")
        # docs/55 §9 (1.80.2): usual floor % per robot/room/kind (`typical.py`).
        self._typical_store: Store = Store(hass, 1, f"{DOMAIN}_typical_cover")
        self._typical: dict[str, dict[str, dict[str, list[float]]]] = {}
        self._transit_learned: dict[str, dict[str, dict[str, float]]] = {}
        self._transit_samples: dict[str, dict[str, dict[str, list[float]]]] = {}
        self._transit_default: dict[str, dict[str, dict[str, float]]] = {}
        self._transit_key: dict[str, Any] = {}
        self._transit_busy: set[str] = set()
        self._transit_watch: dict[str, dict[str, Any]] = {}
        self._last_task_room: dict[str, str] = {}
        # docs/53 §5: learned drain / charging speed per robot (+ samples for
        # the later battery-health estimate), and the open measuring segment.
        # How long a mop wash takes, per robot: "mid" = in a task (drive to the
        # dock + wash), "dock" = started in the dock (the pre-wash). Field
        # 2026-11-27: the S8 pre-wash took 5.2 min against the 3 assumed.
        self._wash_store: Store = Store(hass, 1, f"{DOMAIN}_wash")
        self._wash_learned: dict[str, dict[str, float]] = {}
        self._wash_watch: dict[str, dict[str, Any]] = {}
        self._battery_store: Store = Store(hass, 1, f"{DOMAIN}_battery")
        self._battery_learned: dict[str, dict[str, Any]] = {}
        self._bat_seg: dict[str, batterymod.Segment] = {}
        self._service_points: dict[str, list[dict[str, Any]]] = {}
        # The room order set in the Roborock app, read from the robot
        # (`get_clean_sequence`, docs/52 O1): {duid: {room: position}} + when.
        # Only a batch dispatch (or a multi-room clean started outside AnyVac)
        # follows it — room-by-room jobs choose their own order.
        self.app_sequence: dict[str, dict[str, int]] = {}
        self._app_sequence_at: dict[str, datetime] = {}
        # Per-TASK state (docs/52 §9.3): one task = one room in a room-by-room
        # job. `_task_open` = a task is running; `_task_item` = the room(s) the
        # job runner sent with it (the measurement targets); `_task_last` = the
        # last closed task's event, re-fired as `run_finished` once a robot with
        # no job docks.
        self._task_open: dict[str, bool] = {}
        self._task_item: dict[str, set[str]] = {}
        self._task_last: dict[str, dict[str, Any]] = {}
        self._prev_state: dict[str, str | None] = {}
        self._task_rooms_done: dict[str, set[str]] = {}
        # The robot's own errors inside the open task (docs/55):
        # {duid: [{"code", "room", "at"}]}.
        self._task_errors: dict[str, list[dict[str, Any]]] = {}
        # Tasks closed but not learned yet: {duid: {"at": closed, "polls": n}}.
        self._harvest_pending: dict[str, dict[str, Any]] = {}
        # Live per-room elapsed cleaning seconds this session (for the debug progress
        # gauge's time-ratio) + last poll timestamp to measure the per-poll delta.
        self._room_elapsed: dict[str, dict[str, float]] = {}
        self._last_poll: dict[str, datetime] = {}
        # Map-snapshot driven refresh (docs/47). `_rb_listeners`: one listener per
        # Roborock v1 coordinator object we are subscribed to, keyed by id() — the
        # coordinator itself is kept in the tuple so the id cannot be reused while
        # we hold it. `_rb_seen_raw`: the raw map bytes we last PROCESSED per duid
        # (the listener's change test and the poll's freshness test both compare
        # against it). `_map_fresh`: per duid, did THIS poll see a new snapshot.
        self._rb_listeners: dict[int, tuple[Any, CALLBACK_TYPE]] = {}
        # docs/48: live extension of the last full-map snapshot per duid, from
        # the robot's local get_dynamic_map_diff. Display only — nothing in the
        # pipeline reads it (docs/48 §1.1).
        self._live_enabled: bool = entry.options.get(OPT_LIVE_DIFF, DEFAULT_LIVE_DIFF)
        # docs/55 §7 (DEV, off by default): the error recorder.
        self._incidents_store: Store = Store(hass, 1, f"{DOMAIN}_incidents")
        self.error_recorder: errorrec.ErrorRecorderHub | None = (
            errorrec.ErrorRecorderHub(hass, self, self._incidents_store)
            if entry.options.get(OPT_ERROR_RECORDER, DEFAULT_ERROR_RECORDER) else None
        )
        # 1.82.0 (docs/57 §12): `anyvac_robot_error` with the room from the
        # map, and the optional notification.
        self.robot_errors = robot_error.RobotErrorWatcher(
            hass, self,
            settle_s=float(entry.options.get(OPT_ERROR_SETTLE, DEFAULT_ERROR_SETTLE)),
            notify=bool(entry.options.get(OPT_ERROR_NOTIFY, DEFAULT_ERROR_NOTIFY)),
            target=entry.options.get(OPT_ERROR_NOTIFY_TARGET, DEFAULT_ERROR_NOTIFY_TARGET),
        )
        self._live: dict[str, livediff.LiveTrail] = {}
        self._live_pub: dict[str, dict[str, Any]] = {}
        self._live_inflight: set[str] = set()
        self._live_fails: dict[str, int] = {}
        self._live_backoff: dict[str, float] = {}
        # Per-robot poller counters, published as `live_stats` (docs/48 follow-up:
        # field report "still every 30 s" — live updates only right after a
        # full-map refresh; these say what the diff answers in between).
        self._live_stats: dict[str, dict[str, Any]] = {}
        # docs/54 (1.70.0): the same live trail from the FULL map over the cloud,
        # for robots without a usable local diff — only while someone has the
        # AnyVac card open (`anyvac.live_view`) and the robot cleans.
        self._live_cloud_enabled: bool = entry.options.get(OPT_LIVE_CLOUD, DEFAULT_LIVE_CLOUD)
        try:
            interval = int(entry.options.get(OPT_LIVE_CLOUD_INTERVAL, DEFAULT_LIVE_CLOUD_INTERVAL))
        except (TypeError, ValueError):
            interval = DEFAULT_LIVE_CLOUD_INTERVAL
        self._live_cloud_interval: int = max(
            LIVE_CLOUD_INTERVAL_MIN, min(LIVE_CLOUD_INTERVAL_MAX, interval)
        )
        # monotonic deadline per duid, and for "every vacuum" (a call without
        # `vacuums`). In memory only — the signal is meant to expire on its own.
        self._live_view_until: dict[str, float] = {}
        self._live_view_all_until: float = 0.0
        # Per duid: (raw snapshot bytes, its path point count, its last point) —
        # the anchor a cloud extension must continue from (livediff.extension_since).
        self._live_anchor: dict[str, tuple[bytes, int, tuple[int, int] | None]] = {}
        # 1.51.6 (plan po auditu, A0): `clean_type_trace` — the full polls around
        # a clean's falling edge plus the clean_type AnyVac's own clean events
        # carried. Field report 2026-11-12: a dry S7 MaxV run is announced as wet.
        # The fix depends on WHICH path produces it (no room name during the run,
        # or in_cleaning still set while the water mode is already reset), and the
        # sensor's attributes are not recorded, so only a live capture can tell.
        # Observation only: nothing here feeds back into the pipeline.
        self._ct_trace_buf: dict[str, deque[dict[str, Any]]] = {}
        self._ct_trace_prev: dict[str, bool] = {}
        self._ct_trace_tail: dict[str, int] = {}
        self._ct_trace_last: dict[str, dict[str, Any]] = {}
        self._ct_trace_events: dict[str, deque[dict[str, Any]]] = {}
        self._ct_trace_unsub: list[CALLBACK_TYPE] = [
            hass.bus.async_listen(f"{DOMAIN}_{name}", self._ct_trace_on_event)
            for name in ("clean_started", "clean_finished", "run_finished")
        ]
        # Robots whose firmware rejects get_dynamic_map_diff ("method not
        # recognized" — S6, field-caught 2026-10-08) or never give a diff (S7
        # MaxV). Not polled again — retrying every 60 s would only produce the
        # same answer; since 1.70.1 remembered across restarts (re-checked
        # after LIVE_UNSUPPORTED_RECHECK_DAYS).
        self._live_unsupported: set[str] = set()
        # 1.70.1: persisted {duid: {"reason", "at"}} — see LIVE_UNSUPPORTED_RECHECK_DAYS.
        self._live_unsupported_meta: dict[str, dict[str, str]] = {}
        self._live_unsupported_store: Store = Store(hass, 1, f"{DOMAIN}_live_unsupported")
        self._live_nodiff: dict[str, int] = {}  # consecutive diff-less answers
        self._rb_seen_raw: dict[str, bytes] = {}
        self._map_fresh: dict[str, bool] = {}
        # Plan-scope transit labeling (docs/17 §1.3): room-name scope of the currently
        # running orchestrated job (anyvac.clean), PER VACUUM — set by services.py's
        # _JobRunner when a job starts, cleared when it finishes/cancels. Not persisted
        # (a job-in-progress does not survive a restart anyway). None/absent = no active
        # job scope known for that duid (manual/native/degraded runs) — attribution then
        # falls back to today's state-only TRANSIT_STATES gating, unchanged.
        self._job_rooms: dict[str, set[str]] = {}
        # Monotonic id of the currently active job per vacuum, and the id the
        # STORED path currently belongs to (docs/27 follow-up, 2026-07-26). A
        # `job_rooms` presence check alone cannot tell "still the same job's
        # next sortie" apart from "a brand new job's first sortie" — both look
        # identical (job_rooms just became truthy again) the moment a new
        # `anyvac.clean` starts, which is exactly the confirmed field bug: the
        # cross-sortie stitching from docs/27 accidentally also stitched
        # across ENTIRELY SEPARATE job runs, so a vacuum's trace never got
        # wiped again once it had run inside any orchestrated job at least
        # once. `_job_id` increments on every `set_job_rooms(duid, rooms)`
        # start call; comparing it against `_path_job_id` (see
        # `_sortie_is_new_job`) is what actually distinguishes the two cases.
        self._job_seq = 0
        self._job_id: dict[str, int] = {}
        # Live progress of the running orchestrated job (docs/44 F2): the plan's
        # room passes in order, with per-pass done timestamps. Set/cleared by
        # services.py's _JobRunner; not persisted — a job does not survive a
        # restart, and neither should a stale "done around HH:MM".
        self._job_state: dict[str, Any] | None = None
        self._path_job_id: dict[str, int | None] = {}
        # Room completion (docs/45): one `coverage.RunTracker` per vacuum for the
        # whole RUN (docs/36 — a dock trip between two batches of one job keeps it).
        # It decides which room is really being cleaned (run targets + sequence +
        # dwell, so rooms merely driven through never get a number) and holds the
        # footprint cells + path length per room and kind. Not persisted — an
        # in-flight run does not survive a restart, same as `_job_rooms`.
        self._runs: dict[str, covmod.RunTracker] = {}
        # Rooms named as targets so far in the current run (map BLOCKS of every
        # sortie ∪ the job scope) — a later batch's BLOCKS never forgets an
        # earlier one's rooms. {duid: set[room_name]}.
        self._run_targets_seen: dict[str, set[str]] = {}
        # Field 2026-12-21: a chained room's points were all ignored and the
        # cause could not be read back. A short in-memory log per vacuum of
        # the task lifecycle and what each attribution step saw (debug only).
        self._task_log: dict[str, deque] = {}
        # Was the previous poll genuinely cleaning (in_cleaning and not transit)?
        # The poll right after it closes is still attributed, restricted to the
        # active room (docs/45 §1.2). {duid: bool}.
        self._cov_gate: dict[str, bool] = {}
        # Coverage geometry per vacuum, rebuilt only when the map image or room
        # list changes: {duid: (fast_key, geometry_key, coverage.Geometry)}.
        self._geo: dict[str, tuple[Any, Any, covmod.Geometry]] = {}
        # How many dry/wet trajectory points have already been attributed, per vacuum, so
        # each poll only processes the newly-added points. {duid: {"dry": n, "wet": n}}.
        self._path_seen: dict[str, dict[str, int]] = {}
        # Legacy store of the pre-docs/45 learned coverage baselines — no longer
        # read; removed from disk once at setup (`_async_setup`).
        self._cov_store: Store = Store(hass, 1, f"{DOMAIN}_coverage_baseline")
        # Persistent per-room completion of the LAST run that cleaned the room
        # (docs/29 → docs/45): keyed like `_history` (room NAME, shared across the
        # fleet; whichever pass most recently finished wins). Values: "dry"/"wet" =
        # % of the ordered work done (passes included, 100 for a room the robot
        # finished), "dry_floor"/"wet_floor" = % of the reachable floor the footprint
        # covered — the card's "part of the room was not reachable" warning.
        # Missing kind = never measured; the card shows "—".
        self._cov_pct_store: Store = Store(hass, 1, f"{DOMAIN}_room_completion")
        self._cov_legacy_pct_store: Store = Store(hass, 1, f"{DOMAIN}_room_coverage_pct")
        self._room_coverage: dict[str, dict[str, int]] = {}
        # Reach mask (docs/51 §2): {duid: {room: record}} — the swept footprint of
        # the robot's last complete clean of each room (`reach.make_record`),
        # replaced by the next one. Rendered onto the robot's own map canvas and
        # served by the `image` platform (authenticated, never a /local/ file:
        # it is the floor plan of the user's home, same reasoning as 1.51.9 C2).
        self._reach_store: Store = Store(hass, 1, f"{DOMAIN}_reach_masks")
        self._reach_masks: dict[str, dict[str, dict[str, Any]]] = {}
        self._reach_rev: dict[str, int] = {}
        self._reach_png: dict[str, bytes | None] = {}
        # Same records on the robot's home-frame canvas (docs/51 §2.5, home variant).
        self._reach_png_home: dict[str, bytes | None] = {}
        self._reach_updated: dict[str, datetime | None] = {}
        self._reach_sig: dict[str, tuple[Any, ...]] = {}
        self._reach_busy: set[str] = set()
        # Segmented DRY trace (docs/14 §3.9): the parser's ``path`` is the robot's FULL
        # trajectory (transit, mop-wash trips and goto included), so it must not be shown
        # as the "dry" layer directly. Only points recorded while actively cleaning and
        # not in a TRANSIT state are appended here.
        # Stored as a LIST OF SEGMENTS (not one flat list): every time the gate closes
        # (transit / mop-wash / not-vacuuming) and reopens, a NEW segment starts. A flat
        # list would splice the last kept point before a gap directly to the first kept
        # point after it, and the card's single <polyline> would draw a straight line
        # across the gap — visible as spurious diagonal streaks once a session has
        # covered more than one room (bug found 2026-07-15: finished traces looked like
        # scribbles while the live in-progress trace still looked clean).
        # {duid: [ [ {x, y}, ... ], [ {x, y}, ... ], ... ]}.
        # Persisted across restarts since 2026-07-26 (see `_paths_store` below) —
        # this is the user-visible "last clean" trace, not just live-session
        # scratch state; a HA restart must not blank it or replace it with an
        # unsegmented dump of the robot's own raw buffer (field report: dry
        # showed nothing at all post-restart since its gate never reopens for
        # an idle robot, wet showed one giant undifferentiated blob since it has
        # no such gate — see `_paths_store`/`_paths_for_save` for the fix).
        self._dry_path: dict[str, list[list[dict[str, float]]]] = {}
        # Whether the gate was open on the immediately preceding poll, per vacuum — tells
        # `_attribute_points` whether new points continue the last segment or must start
        # a fresh one. Not the same as "new points arrived": a poll with the gate open but
        # zero new points (robot paused, suction still on) must NOT start a new segment.
        # Persisted alongside `_dry_path` (same reason).
        self._dry_path_open: dict[str, bool] = {}
        # Wet (mop) trace, segmented the same shape as `_dry_path` (docs/27) — needed so
        # cross-sortie stitching (below) can bridge a dock trip with a new segment instead
        # of a straight line, same as dry. Unlike dry, wet needs no semantic gate: the
        # parser's `mop_path` already only contains points while the mop is physically
        # down, so a poll with new wet points always continues (or opens) the current
        # segment; `_wet_path_open` is only forced closed at a genuine job/session
        # boundary (never mid-sortie), so a slow mop pass never gets fragmented.
        # Persisted alongside `_dry_path` (same reason).
        self._wet_path: dict[str, list[list[dict[str, float]]]] = {}
        self._wet_path_open: dict[str, bool] = {}
        # Persistence for the four dicts above (2026-07-26 follow-up to docs/27):
        # without this, a HA restart wiped the segmented trace entirely — the
        # very next poll then re-diffed the robot's raw path buffers against a
        # freshly-empty `_path_seen`, which (a) for wet unconditionally dumped
        # the robot's ENTIRE last-session raw mop path as one undifferentiated
        # blob (no semantic gate to stop it) and (b) for dry produced nothing at
        # all unless the robot happened to be actively vacuuming at that exact
        # poll (its gate requires live state). Net effect: "I only see some old
        # mop path, no dry trace" after every restart — reported 2026-07-26.
        # The fix persists our OWN already-gated/segmented trace + the bookkeeping
        # needed to resume diffing correctly (`_path_seen`/open-flags), so a
        # restart shows exactly the last clean as it looked before restart, and
        # only a genuinely NEW job/sortie (`_sortie_is_new_job`) wipes it — never
        # the restart itself.
        self._paths_store: Store = Store(hass, 1, f"{DOMAIN}_paths")
        # Pipeline observability (docs/13 B6): warn (once) when a previously seen vacuum
        # stops yielding map data — the roborock internals may have changed.
        self._known_duids: set[str] = set()
        self._pipeline_warned = False
        # Shared dry/wet layer visibility (card view state, synced across devices the
        # same way as the room selection). Persisted across restarts.
        self._layers_store: Store = Store(hass, 1, f"{DOMAIN}_view_layers")
        self._view_layers: dict[str, bool] = {"dry": True, "wet": False}
        # Visual editor override layer (docs/41 §4.6 + docs/42 appearance +
        # rooms extensions), keyed by floorplan identity (`image_base.src`,
        # exactly as the config has it — no normalization): {src: {"vacuums":
        # {entity: {"map": {rotation, scale, scale_y?, offset_x, offset_y},
        # "appearance": {...}, "rooms": {room_key: {map_x?, map_y?, map_w?,
        # map_h?, area_id?}}}}, "image_base": dict|None, "rooms": {room_key:
        # {...}} (card-level, merged mode — sibling of "image_base", NOT
        # nested under "vacuums"), "updated": iso}}. "map", "appearance" and
        # "rooms" are each independently optional per vacuum entry — any
        # subset present is normal (a vacuum with only an appearance override
        # and no seat override, or vice versa, etc.). `rooms` (both the
        # per-vacuum and the card-level one) further merges at the room_key
        # level rather than being a single atomic value (docs/42 §4.4, fáze K
        # — see `set_floorplan_seat`'s own docstring for why, and for how it
        # relates to `image_base`'s OWN atomic clear-on-omit contract when
        # both live in the same card-level branch). `image_base`'s own shape
        # (crop_box/home_anchors) is phase G — stored/returned opaquely,
        # never interpreted here. Shared across devices/dashboards like
        # room_pins/view_layers above, for the same reason: one alignment
        # should apply to every card showing that floorplan, not be
        # duplicated per-dashboard. Persisted across restarts. BREAKING
        # (integration 1.12.0): the per-vacuum shape changed from a flat
        # `{rotation,...}` dict to this nested `{"map": ..., "appearance":
        # ...}` shape — no migration, any previously stored data is discarded
        # at load time (docs/42). `rooms` (1.13.0, fáze K) is purely additive
        # on top of that 1.12.0 shape — not another breaking change.
        self._seats_store: Store = Store(hass, 1, f"{DOMAIN}_floorplan_seats")
        self._floorplan_seats: dict[str, dict[str, Any]] = {}
        # Debug watermarks (docs/17 §2): goto/predicted paths are TRANSIENT — they only
        # exist while the robot navigates and are gone by the time anyone reads the
        # sensor manually. Remember the last non-empty sighting per vacuum so a regular
        # clean answers "does the firmware publish them?" without manual timing.
        self._debug_seen: dict[str, dict[str, Any]] = {}
        # Per-duid, per-layer memo for `_decimate_segments` (1.1.0) — see its
        # docstring. {duid: {"dry"/"wet": {segment_index: ((len, budget), pts)}}}.
        # Dropped wholesale whenever a trace is wiped, so it can never outlive
        # the segments it describes.
        self._decim_cache: dict[str, dict[str, dict[int, Any]]] = {}
        # Home frame (docs/40 §4.1-4.2, Fáze 1): a shared raster + per-robot
        # rigid registration onto it, built purely from raw map geometry —
        # no card/config involvement (additive contract v3, see sensor.py).
        # In memory, `_home_frames[frame_id]["floor_mask"/"wall_mask"]` are
        # numpy bool arrays (never the base64 `Store` encoding — that only
        # exists on disk, via `homeframe.frames_to/from_storage`).
        # {frame_id: {"origin_mm", "cell_mm", "scale", "width", "height",
        #             "epoch", "floor_mask", "wall_mask", "robots": {duid: {...}}}}.
        # Persisted across restarts (debounced, like `_paths_store` — never on
        # every 30s poll unless a registration actually changed something).
        self._home_frame_store: Store = Store(hass, 1, f"{DOMAIN}_home_frame")
        self._home_frames: dict[str, dict[str, Any]] = {}
        # Which frame each robot currently belongs to. {duid: frame_id}.
        self._robot_frame: dict[str, str] = {}
        # Cache key (docs/40 §4.3) so an unchanged map never re-triggers
        # registration on a plain 30s poll: {duid: (map_index, map_sequence,
        # grid_sha1)}. Populated/consulted by the Fáze 1 registration pipeline.
        self._home_frame_cache_key: dict[str, tuple[Any, Any, str]] = {}
        # Grid self-test (docs/40 §4.3): once a duid's decoded grid fails the
        # self-test against the library's own room bboxes, home-frame
        # registration is disabled for it (no `*_home_px`, rest of the
        # pipeline unaffected) and the WARNING is logged only once.
        self._home_frame_disabled: set[str] = set()
        # Per-duid busy-set (docs/40 §4.3 "jen v executoru") — NOT a real
        # asyncio.Lock, just a set checked/added/discarded on the event loop
        # thread only, so it never races: prevents dispatching a second
        # executor job for a duid whose first one hasn't finished yet (a slow
        # ~5s registration overlapping the next 30s poll).
        self._home_frame_inflight: set[str] = set()
        # docs/40 §4.2 point 6 byproduct (`outline_home_px`/`home_room_id`):
        # one full-frame-sized bool mask per room segment per duid, IN
        # MEMORY ONLY (never persisted — `homeframe.frame_to_storage` doesn't
        # know this key, so it simply doesn't survive a restart; the next
        # registration event for that duid rebuilds it, no correctness
        # issue, just a brief gap right after startup). Rebuilt wholesale
        # per duid on every registration event (`_async_run_home_frame_
        # registration`), never mutated in place. {frame_id: {duid: {segment_id: mask}}}.
        self._home_frame_room_masks: dict[str, dict[str, dict[int, Any]]] = {}

    @property
    def rooms_history(self) -> dict[str, dict[str, str]]:
        """Cross-vacuum per-room clean history (by room name)."""
        return self._history

    def all_room_names(self) -> set[str]:
        """All known room names across vacuums (for per-room timestamp sensors)."""
        names: set[str] = set()
        for dev in (self.data or {}).values():
            for r in dev.data.get("rooms", []):
                nm = r.get("name")
                if nm:
                    names.add(nm)
        return names

    @property
    def rooms_estimate(self) -> dict[str, dict[str, dict[str, float]]]:
        """Learned clean-time estimates per vacuum: {duid: {room: {dry, wet}}}."""
        return self._estimates

    @property
    def selected_rooms(self) -> list[str]:
        """Card-level set of rooms queued to clean (shared across devices)."""
        return sorted(self._selected_rooms)

    # ── Reach mask (docs/51 §2) ─────────────────────────────────────────────

    @staticmethod
    def _map_index(device: AnyVacDevice) -> Any:
        return (device.data.get("debug_map") or {}).get("map_index")

    def _reach_ready(self) -> bool:
        """Unit tests build partial coordinators (`object.__new__`) for the poll
        pipeline; the reach mask is an add-on there, never a reason to crash."""
        if "_reach_masks" in self.__dict__:
            return True
        self._reach_masks, self._reach_rev, self._reach_png = {}, {}, {}
        self._reach_png_home = {}
        self._reach_updated, self._reach_sig, self._reach_busy = {}, {}, set()
        self._reach_store = None  # type: ignore[assignment]
        return False

    def _reach_save(self, delay: float) -> None:
        if self._reach_store is not None:
            self._delay_save(self._reach_store, lambda: self._reach_masks, delay)

    def _record_reach(self, device: AnyVacDevice, run: covmod.RunTracker, geo: Any) -> bool:
        """After a finished run: replace the reach record of every room the run
        really cleaned and swept enough of (`reach.make_record`). Rooms that do
        not qualify keep whatever was stored."""
        self._reach_ready()
        if geo is None:
            return False
        duid = device.duid
        at = dt_util.utcnow().isoformat(timespec="seconds")
        map_index = self._map_index(device)
        changed = False
        for nm in run.activated:
            rg = geo.rooms.get(nm)
            kinds = run.rooms.get(nm) or {}
            if rg is None or not kinds:
                continue
            cells: set[int] = set()
            used: list[str] = []
            for k, kr in kinds.items():
                if kr.cells:
                    cells |= kr.cells
                    used.append(k)
            usual = max((self._usual_floor(duid, nm, k) or 100.0 for k in used), default=100.0)
            rec = reachmod.make_record(
                cells, rg.reach, segment_id=rg.segment_id, kinds=used, map_index=map_index, at=at,
                min_floor=typicalmod.scaled(100 * reachmod.REACH_MIN_FLOOR, usual) / 100,
            )
            if rec is None:
                continue
            self._reach_masks.setdefault(duid, {})[nm] = rec
            changed = True
        if changed:
            self._reach_rev[duid] = self._reach_rev.get(duid, 0) + 1
            self._reach_save(5)
        return changed

    def reset_reach(self, duid: str | None = None, room: str | None = None) -> None:
        """anyvac.reset_reach — forget stored reach records (one robot, one room,
        or everything). The next complete clean of a room records it again."""
        self._reach_ready()
        for dd in list(self._reach_masks):
            if duid and dd != duid:
                continue
            rooms = self._reach_masks[dd]
            for nm in list(rooms):
                if room and nm != room:
                    continue
                rooms.pop(nm)
            if not rooms:
                self._reach_masks.pop(dd)
            self._reach_rev[dd] = self._reach_rev.get(dd, 0) + 1
        self._reach_save(2)
        self.async_update_listeners()

    def _reach_current(self, device: AnyVacDevice) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """(records that still match the robot's current map, per-room meta incl.
        stale ones) for this robot."""
        self._reach_ready()
        rooms_now = {
            r.get("name"): r for r in device.data.get("rooms") or [] if r.get("name")
        }
        live: list[dict[str, Any]] = []
        meta: dict[str, dict[str, Any]] = {}
        for nm, rec in sorted((self._reach_masks.get(device.duid) or {}).items()):
            room = rooms_now.get(nm) or {}
            stale = reachmod.is_stale(rec, room.get("segment_id"), room)
            meta[nm] = {
                "at": rec.get("at"),
                "floor_pct": rec.get("floor_pct"),
                "kinds": rec.get("kinds"),
                "stale": stale,
            }
            if not stale:
                live.append(rec)
        return live, meta

    def _reach_canvas(self, device: AnyVacDevice) -> tuple[tuple[float, ...], int, int] | None:
        aff = _solve_affine(device.data.get("calibration_points"))
        dims = device.data.get("image_dims") or {}
        width, height = dims.get("width"), dims.get("height")
        scale = dims.get("scale") or 1
        if aff is None or not width or not height:
            return None
        return aff, int(round(width * scale)), int(round(height * scale))

    def reach_render_args(
        self, duid: str, device: AnyVacDevice | None = None
    ) -> tuple[int, int, Any, tuple[float, ...], int, int] | None:
        """`(x0, y0, mask, aff, width, height)` for `reach.render_rgba` — the
        union of this robot's current (non-stale) records on its own map canvas.
        None when there is nothing to draw or no calibration yet.

        `device` is the poll's fresh device; without it the last published one
        (`self.data`) is used — which is None during the first poll after a
        restart (1.57.1)."""
        device = device or (self.data or {}).get(duid)
        if device is None:
            return None
        live, _meta = self._reach_current(device)
        canvas = self._reach_canvas(device)
        union = reachmod.union_mask(live)
        if canvas is None or union is None:
            return None
        aff, w, h = canvas
        x0, y0, mask = union
        return x0, y0, mask, aff, w, h

    def _home_affine(self, duid: str) -> tuple[float, float, float, float, float, float] | None:
        """This robot's mm -> home-frame px as one affine, probed through the SAME
        `mm_to_home_px` every `*_home_px` attribute uses (registration rotation +
        translation, then the frame's origin/cell/scale — all affine, so three
        points determine it exactly; docs/14 rule 1, no second transform)."""
        p0 = self.mm_to_home_px(duid, 0.0, 0.0)
        px = self.mm_to_home_px(duid, 1000.0, 0.0)
        py = self.mm_to_home_px(duid, 0.0, 1000.0)
        if p0 is None or px is None or py is None:
            return None
        return (
            (px[0] - p0[0]) / 1000.0, (py[0] - p0[0]) / 1000.0, p0[0],
            (px[1] - p0[1]) / 1000.0, (py[1] - p0[1]) / 1000.0, p0[1],
        )

    def _home_canvas(self, duid: str) -> tuple[str, tuple[float, ...], int, int] | None:
        frame_id = self._robot_frame.get(duid) if "_robot_frame" in self.__dict__ else None
        frame = self._home_frames.get(frame_id) if frame_id else None
        aff = self._home_affine(duid) if frame is not None else None
        if frame is None or aff is None:
            return None
        scale = frame.get("scale", homeframe.HOME_PX_SCALE)
        return frame_id, aff, int(frame["width"] * scale), int(frame["height"] * scale)

    def reach_home_args(
        self, duid: str, device: AnyVacDevice | None = None
    ) -> tuple[int, int, Any, tuple[float, ...], int, int] | None:
        """Like `reach_render_args`, on the robot's home-frame canvas — the frame's
        own px space (`*_home_px`, `crop_box.frame_id`). None without a
        registration or without current records."""
        device = device or (self.data or {}).get(duid)
        if device is None:
            return None
        live, _meta = self._reach_current(device)
        canvas = self._home_canvas(duid)
        union = reachmod.union_mask(live)
        if canvas is None or union is None:
            return None
        _fid, aff, w, h = canvas
        x0, y0, mask = union
        return x0, y0, mask, aff, w, h

    def _reach_publish(self, device: AnyVacDevice) -> None:
        """Per poll: publish the per-room meta, and re-render the rasters (robot
        map canvas + home-frame canvas) when their inputs changed (records,
        staleness, calibration, registration or canvas size)."""
        self._reach_ready()
        duid = device.duid
        live, meta = self._reach_current(device)
        canvas = self._reach_canvas(device)
        home = self._home_canvas(duid)
        sig = (
            self._reach_rev.get(duid, 0),
            tuple(sorted(r.get("at") or "" for r in live)),
            tuple(round(v, 4) for v in canvas[0]) if canvas else None,
            canvas[1:] if canvas else None,
            (home[0], tuple(round(v, 4) for v in home[1]), home[2], home[3]) if home else None,
        )
        device.data["reach"] = {
            "entity_id": self._reach_entity_id(duid),
            "home_entity_id": self._reach_entity_id(duid, home=True),
            "home_frame_id": home[0] if home else None,
            "updated": (u.isoformat(timespec="seconds") if (u := self._reach_updated.get(duid)) else None),
            "home_ready": self._reach_png_home.get(duid) is not None,
            "rooms": meta,
        }
        if self._reach_sig.get(duid) == sig or duid in self._reach_busy:
            return
        self._reach_sig[duid] = sig
        # 1.57.1: render from THIS poll's device. `self.data` is still None
        # during the first poll after a restart; reading it there produced no
        # args, the signature was stored anyway, and nothing re-rendered until
        # the next recorded clean — every restart blanked the reach images.
        args = self.reach_render_args(duid, device)
        hargs = self.reach_home_args(duid, device)
        if args is None and hargs is None:
            if self._reach_png.get(duid) is not None or self._reach_png_home.get(duid) is not None:
                self._reach_png[duid] = None
                self._reach_png_home[duid] = None
                self._reach_updated[duid] = dt_util.utcnow()
            return
        self._reach_busy.add(duid)

        def _one(a: Any) -> bytes | None:
            if a is None:
                return None
            rgba = reachmod.render_rgba(*a)
            return reachmod.png_bytes(rgba) if rgba is not None else None

        def _render() -> tuple[bytes | None, bytes | None]:
            return _one(args), _one(hargs)

        async def _job() -> None:
            try:
                png, png_home = await self.hass.async_add_executor_job(_render)
            except Exception as err:  # noqa: BLE001 - a render failure must never break the poll
                _LOGGER.warning("AnyVac: reach mask render failed for %s: %s", device.name, err)
                png = png_home = None
            finally:
                self._reach_busy.discard(duid)
            self._reach_png[duid] = png
            self._reach_png_home[duid] = png_home
            self._reach_updated[duid] = dt_util.utcnow()
            self.async_update_listeners()

        self.hass.async_create_task(_job())

    def _reach_entity_id(self, duid: str, home: bool = False) -> str | None:
        try:
            from homeassistant.helpers import entity_registry as er

            uid = f"{duid}_anyvac_reach_home" if home else f"{duid}_anyvac_reach"
            return er.async_get(self.hass).async_get_entity_id("image", DOMAIN, uid)
        except Exception:  # noqa: BLE001 - registry not ready (tests, early start)
            return None

    def reach_png(self, duid: str, home: bool = False) -> bytes | None:
        return (self._reach_png_home if home else self._reach_png).get(duid)

    def reach_updated(self, duid: str) -> datetime | None:
        return self._reach_updated.get(duid)

    def reset_learning(
        self,
        duid: str | None = None,
        room: str | None = None,
        kind: str | None = None,
        estimates: bool = True,
        baselines: bool = True,
    ) -> None:
        """Prune learned data (anyvac.reset_learning) — e.g. estimate entries poisoned
        before the evidence-based typing fix. ``baselines`` (name kept for existing
        automations) now clears the persisted per-room completion % (docs/45 —
        there are no learned coverage baselines any more). Filters: vacuum duid,
        room name, kind (dry/wet); omitted = all."""
        kinds = [kind] if kind in ("dry", "wet") else ["dry", "wet"]

        def _prune(table: dict[str, dict[str, dict[str, Any]]]) -> None:
            for dd, rooms in table.items():
                if duid and dd != duid:
                    continue
                for rnm in list(rooms):
                    if room and rnm != room:
                        continue
                    for k in list(rooms[rnm]):
                        if k.split("@")[0] in kinds:  # "wet@deep_plus" is wet
                            rooms[rnm].pop(k, None)
                    if not rooms[rnm]:
                        rooms.pop(rnm)

        if estimates:
            _prune(self._estimates)
            _prune(self.__dict__.setdefault("_est_stats", {}))
            _prune(self.__dict__.setdefault("_est_samples", {}))
            self._est_legacy = {x for x in self._est_legacy if x[2] in (self._estimates.get(x[0]) or {}).get(x[1], {})}
            self._delay_save(self._est_store, self._est_payload, 2)
        if baselines:
            # `_room_coverage` has no duid dimension (mirrors `_history`'s cross-fleet
            # room-name keying), so a duid-scoped reset still clears by room/kind only.
            for rnm in list(self._room_coverage):
                if room and rnm != room:
                    continue
                for k in kinds:
                    self._room_coverage[rnm].pop(k, None)
                    self._room_coverage[rnm].pop(f"{k}_floor", None)
                if not self._room_coverage[rnm]:
                    self._room_coverage.pop(rnm)
            self._delay_save(self._cov_pct_store, lambda: self._room_coverage, 2)
            # docs/55 §9: the usual coverage per robot/room/kind goes with it.
            table = self.__dict__.setdefault("_typical", {})
            for dd in list(table):
                if duid and dd != duid:
                    continue
                for rnm in list(table[dd]):
                    if room and rnm != room:
                        continue
                    for k in kinds:
                        table[dd][rnm].pop(k, None)
                    if not table[dd][rnm]:
                        table[dd].pop(rnm)
                if not table[dd]:
                    table.pop(dd)
            if getattr(self, "_typical_store", None) is not None:
                self._delay_save(self._typical_store, lambda: self._typical, 2)
        self.async_update_listeners()

    def pct_to_mm(self, duid: str, x_pct: float, y_pct: float) -> tuple[int, int] | None:
        """Convert a click given as PERCENT of the rendered map image into vacuum mm.

        Kontrakt v2 (docs/14 §3.6): the card sends clicks as image percentages to
        ``anyvac.goto`` / ``anyvac.zone_clean``; the pct→px→mm conversion lives here.
        Returns (x_mm, y_mm) or None when the vacuum/calibration is unavailable.
        """
        device = (self.data or {}).get(duid)
        if device is None:
            return None
        aff = _solve_affine(device.data.get("calibration_points"))
        dims = device.data.get("image_dims") or {}
        width, height = dims.get("width"), dims.get("height")
        scale = dims.get("scale") or 1
        if aff is None or not width or not height:
            return None
        # Percent → rendered-image px (the same px space as calibration_points).
        u = x_pct / 100.0 * width * scale
        v = y_pct / 100.0 * height * scale
        a, b, c, d, e, f = aff
        det = a * e - b * d
        if abs(det) < 1e-12:
            return None
        x = (e * (u - c) - b * (v - f)) / det
        y = (-d * (u - c) + a * (v - f)) / det
        return round(x), round(y)

    def px_per_mm(self, duid: str) -> float | None:
        """Linear mm→px scale factor from the vacuum's calibration affine
        transform (docs/37 §5) — for sizing a physical measurement (e.g. a
        drawn stroke width) in rendered-image pixels. Geometry stays owned by
        the coordinator (docs/14 §1); callers must not solve the affine
        transform themselves. None when calibration is unavailable — the
        caller falls back to a fixed pixel width.
        """
        device = (self.data or {}).get(duid)
        if device is None:
            return None
        aff = _solve_affine(device.data.get("calibration_points"))
        if aff is None:
            return None
        a, b, c, d, e, f = aff
        det = a * e - b * d
        return math.sqrt(abs(det)) if det else None

    def raw_map_for(self, duid: str) -> tuple[bytes, dict[str, Any]] | None:
        """Fresh raw Roborock map bytes for one duid (docs/40 Fáze 0), for
        ``anyvac.dump_raw_map``. Walks the SAME piggyback tree `_extract_device`
        does (via `_resolve_map_content` — no second implementation), but does it
        fresh on every call rather than reading `self.data`: raw bytes are
        deliberately never cached on the published device data (that would put
        them one accidental `**device.data` away from a sensor attribute /
        websocket payload). Returns ``(raw_bytes, meta)`` where meta carries
        ``map_flag``/``map_index``/``map_sequence``, or None when no Roborock v1
        coordinator for this duid has raw bytes available yet.
        """
        for rb_entry in self.hass.config_entries.async_entries(ROBOROCK_DOMAIN):
            runtime = getattr(rb_entry, "runtime_data", None)
            for coord in getattr(runtime, "v1", None) or []:
                if getattr(coord, "duid", None) != duid:
                    continue
                last = self._last_map_flag(duid)
                map_content = _resolve_map_content(coord, last)
                raw = getattr(map_content, "raw_api_response", None) if map_content else None
                if not isinstance(raw, (bytes, bytearray)):
                    return None
                home = getattr(getattr(coord, "properties_api", None), "home", None)
                map_data = getattr(map_content, "map_data", None)
                add_params = getattr(map_data, "additional_parameters", None) if map_data else None
                meta: dict[str, Any] = {
                    "map_flag": _current_map_flag(home, last),
                    "map_index": add_params.get("map_index") if isinstance(add_params, dict) else None,
                    "map_sequence": add_params.get("map_sequence") if isinstance(add_params, dict) else None,
                }
                return bytes(raw), meta
        return None

    def roborock_coordinator_for(self, duid: str) -> Any | None:
        """The Roborock v1 coordinator of one duid (same piggyback walk as
        `raw_map_for`)."""
        for rb_entry in self.hass.config_entries.async_entries(ROBOROCK_DOMAIN):
            runtime = getattr(rb_entry, "runtime_data", None)
            for coord in getattr(runtime, "v1", None) or []:
                if getattr(coord, "duid", None) == duid:
                    return coord
        return None

    def roborock_status_for(self, duid: str) -> Any | None:
        """The Roborock `StatusTrait` of one duid (docs/47 §3, for
        ``anyvac.dock_resolve_error``)."""
        coord = self.roborock_coordinator_for(duid)
        return getattr(getattr(coord, "properties_api", None), "status", None)

    @property
    def view_layers(self) -> dict[str, bool]:
        """Shared dry/wet layer visibility for the card (synced across devices)."""
        return dict(self._view_layers)

    def set_layers(self, dry: bool | None = None, wet: bool | None = None) -> None:
        """Mutate the shared layer visibility (anyvac.set_layers)."""
        if dry is not None:
            self._view_layers["dry"] = bool(dry)
        if wet is not None:
            self._view_layers["wet"] = bool(wet)
        self._delay_save(self._layers_store, lambda: dict(self._view_layers), 2)
        self.async_update_listeners()

    @property
    def floorplan_seats(self) -> dict[str, dict[str, Any]]:
        """Visual editor override layer (docs/41 §4.6 + docs/42 appearance/
        rooms/room_style extensions), keyed by floorplan `src`. Each per-vacuum
        entry carries an optional "map" key, an optional "appearance" key and an
        optional "rooms" key, independently — any subset, or (defensively)
        none. The top-level entry ALSO carries its own card-level "rooms" key
        (sibling of "image_base"), for merged mode — set/cleared per room_key
        via a `set_floorplan_seat` call with `vacuum` omitted, same "vacuum
        given = per-vacuum, omitted = card-level" split `image_base` already
        uses (docs/42 §4.4) — and a card-level-only "room_style" key (fáze I
        addendum, §9), for the Rooms tool's global border-width sliders."""
        return {
            src: {
                "vacuums": {
                    ent: {
                        **({"map": dict(v["map"])} if "map" in v else {}),
                        **({"appearance": dict(v["appearance"])} if "appearance" in v else {}),
                        **(
                            {"rooms": {rk: dict(rv) for rk, rv in v["rooms"].items()}}
                            if "rooms" in v
                            else {}
                        ),
                    }
                    for ent, v in entry.get("vacuums", {}).items()
                },
                "image_base": dict(entry["image_base"]) if entry.get("image_base") else None,
                **(
                    {"rooms": {rk: dict(rv) for rk, rv in entry["rooms"].items()}}
                    if entry.get("rooms")
                    else {}
                ),
                **(
                    {"room_style": dict(entry["room_style"])}
                    if entry.get("room_style")
                    else {}
                ),
                "updated": entry.get("updated"),
            }
            for src, entry in self._floorplan_seats.items()
        }

    def set_floorplan_seat(
        self,
        floorplan: str,
        vacuum: str | None = None,
        map: dict[str, float] | None = None,
        image_base: dict[str, Any] | None = None,
        appearance: dict[str, Any] | None = None,
        rooms: dict[str, dict[str, Any] | None] | None = None,
        room_style: dict[str, Any] | None = None,
    ) -> None:
        """Set or clear a manual floorplan/appearance/rooms/room_style override
        (anyvac.set_floorplan_seat, docs/41 §4.6 + docs/42 appearance + rooms +
        room_style extensions).

        `vacuum` given → this call is about that vacuum's per-vacuum entry.
        `map` and `appearance` are two fully independent nullable fields on
        that entry, symmetric with each other: ``None`` clears just that
        part of the override, a dict sets it — exactly like `map` always
        worked, now also true for `appearance`. The card always sends both
        together on every Save (the current draft state for each), so a
        partial update from the UI never happens in practice, but the API
        itself does not assume that — a caller sending only one of the two
        legitimately clears the other.

        `rooms` is DIFFERENT on purpose (docs/42 §4.4, fáze K): it is a MAP of
        room_key -> (room override dict | ``None``), not a single atomic
        value like `map`/`appearance`. Each room_key in that map is merged
        independently into this vacuum's existing stored `rooms` map — a dict
        value sets/replaces just that one room's override, ``None`` clears
        just that one room's override, and any room_key this vacuum already
        has an override for but that isn't mentioned in THIS call is left
        completely untouched. `rooms` omitted entirely from a call (its
        Python default, ``None``) means "this call doesn't touch rooms at
        all" — unlike `map`/`appearance`, omitting `rooms` never clears
        anything. This asymmetry is deliberate: `map`/`appearance` are each
        one whole-record edit the card always resends in full on every Save,
        while Rooms-tool edits are inherently per-room (drag one room, delete
        another) and forcing every unrelated room's override to be resent on
        every single-room edit would be exactly the kind of accidental-wipe
        footgun the "no sentinel" `map`/`appearance` design has to work
        around by resending everything — rooms avoids it structurally
        instead, by keying the merge.

        `vacuum` omitted → this call is about the card-level entry instead:
        `image_base` (``None`` clears it, same atomic "no sentinel" contract
        as `map`/`appearance` — a caller that cares about an existing
        `image_base` override must resend it in the same call or it's
        cleared), `room_style` (fáze I addendum, §9 — the SAME atomic "no
        sentinel" contract as `image_base`: it is a whole-record override,
        not per-key like `rooms`, since it only ever has two fields the card
        always edits/sends together, mirroring `appearance`'s "card always
        sends both together on every Save" precedent) and/or `rooms` (same
        per-room_key merge/omit-is-untouched semantics described above, just
        stored as a sibling of `image_base` on the floorplan entry itself
        instead of nested under one vacuum — docs/42 §4.4: "stejná vacuum/
        card-level volba jako u map"). `map`/`appearance` are ignored when
        `vacuum` is omitted — those two only ever have per-vacuum meaning,
        unlike `rooms`/`image_base`/`room_style`. `room_style` is likewise
        ignored when `vacuum` IS given — it is a global setting (applies to
        every vacuum's rooms), there is no per-vacuum `room_style`. A caller
        never mixes `vacuum`+`map`/`appearance` with a card-level-only call
        in practice (the card's tools are per-vacuum XOR card-level), but a
        `rooms`-only (or `room_style`-only) card-level Save (e.g. the Rooms
        tool editing one room's geometry, or just dragging a border-width
        slider) DOES still clear `image_base`/`room_style` if either isn't
        resent, by the same "no sentinel" logic — `image_base`, `room_style`
        and `rooms` are independent of EACH OTHER within this branch, but
        none of the three gets a free pass from its own resend-to-keep rule
        just because a different one was the one being edited; the card's
        Rooms tool Save handler is responsible for always resending the
        other two's current draft alongside whichever one actually changed
        (same discipline `_alignSave` already applies to `map`+`appearance`).
        `image_base`'s own shape (crop_box/home_anchors, phase G) is opaque
        here: stored and returned as-is, never interpreted.
        """
        floorplan = str(floorplan)
        if vacuum:
            vacuum = str(vacuum)
            entry = self._floorplan_seats.setdefault(
                floorplan, {"vacuums": {}, "image_base": None}
            )
            vac_entry = dict(entry["vacuums"].get(vacuum) or {})
            if map is None:
                vac_entry.pop("map", None)
            else:
                rounded: dict[str, float] = {
                    "rotation": round(float(map["rotation"]), 2),
                    "scale": round(float(map["scale"]), 2),
                    "offset_x": round(float(map["offset_x"]), 2),
                    "offset_y": round(float(map["offset_y"]), 2),
                }
                if map.get("scale_y") is not None:
                    rounded["scale_y"] = round(float(map["scale_y"]), 2)
                vac_entry["map"] = rounded
            if appearance is None:
                vac_entry.pop("appearance", None)
            else:
                # Already validated by SET_FLOORPLAN_SEAT_SCHEMA's
                # _FLOORPLAN_SEAT_APPEARANCE_SCHEMA before this is called —
                # stored as-is, no further coercion/rounding here.
                vac_entry["appearance"] = dict(appearance)
            if rooms is not None:
                stored_rooms = _merge_room_overrides(vac_entry.get("rooms"), rooms)
                if stored_rooms:
                    vac_entry["rooms"] = stored_rooms
                else:
                    vac_entry.pop("rooms", None)
            if vac_entry:
                entry["vacuums"][vacuum] = vac_entry
            else:
                entry["vacuums"].pop(vacuum, None)
        else:
            entry = self._floorplan_seats.setdefault(
                floorplan, {"vacuums": {}, "image_base": None}
            )
            if image_base is None:
                entry["image_base"] = None
            else:
                entry["image_base"] = dict(image_base)
            if rooms is not None:
                # docs/42 §4.4 — card-level `rooms` (merged mode): same
                # per-room_key merge as the per-vacuum branch above, just
                # stored as a sibling of "image_base" instead of nested under
                # one vacuum's own entry. `vacuum` omitted is what selects
                # this branch (§4.4: "stejná vacuum/card-level volba jako u
                # map"), same as `image_base` already works.
                stored_rooms = _merge_room_overrides(entry.get("rooms"), rooms)
                if stored_rooms:
                    entry["rooms"] = stored_rooms
                else:
                    entry.pop("rooms", None)
            # docs/42 §3.3/§9 (fáze I addendum) — same atomic "no sentinel"
            # contract as `image_base` immediately above: whole-record,
            # `None`/omitted clears it.
            if room_style is None:
                entry.pop("room_style", None)
            else:
                # Already validated by SET_FLOORPLAN_SEAT_SCHEMA's
                # _FLOORPLAN_SEAT_ROOM_STYLE_SCHEMA before this is called.
                entry["room_style"] = dict(room_style)
        # Prune once an entry holds nothing at all — otherwise renaming or
        # removing floorplans over time would leave an ever-growing pile of
        # dead `src` keys in the store.
        entry = self._floorplan_seats.get(floorplan)
        if entry is not None:
            if (
                not entry.get("vacuums")
                and not entry.get("image_base")
                and not entry.get("rooms")
                and not entry.get("room_style")
            ):
                self._floorplan_seats.pop(floorplan, None)
            else:
                entry["updated"] = dt_util.utcnow().isoformat(timespec="seconds")
        self._delay_save(self._seats_store, lambda: self._floorplan_seats, 2)
        self.async_update_listeners()

    @property
    def room_pins(self) -> dict[str, dict[str, str]]:
        """Per-room, per-pass vacuum pins {room_name: {"dry"/"wet": vacuum ref}}
        (docs/18 §7e; per-kind since 2026-07-25)."""
        return {room: dict(kinds) for room, kinds in self._room_pins.items()}

    def set_room_pin(
        self, room: str, vacuum: str | None = None, kind: str | None = None
    ) -> None:
        """Pin a room's dry or wet pass to a vacuum (anyvac.pin_room).

        ``kind`` omitted unpins the room entirely (both passes) — used when a
        room is deselected on the dashboard, so there's always a simple way
        back to fully automatic assignment. ``kind`` given with no/empty
        ``vacuum`` unpins just that one pass, leaving the other untouched.
        """
        room = str(room)
        if kind is None:
            self._room_pins.pop(room, None)
        elif vacuum:
            self._room_pins.setdefault(room, {})[kind] = str(vacuum)
        else:
            kinds = self._room_pins.get(room)
            if kinds is not None:
                kinds.pop(kind, None)
                if not kinds:
                    self._room_pins.pop(room, None)
        self._delay_save(self._pins_store, lambda: dict(self._room_pins), 2)
        self.async_update_listeners()

    @property
    def vacuum_roles(self) -> dict[str, str]:
        """{duid: role} the user set (roles.py); a duid absent = `auto`, never set."""
        return dict(getattr(self, "_vacuum_roles", None) or {})

    def vacuum_role(self, duid: str) -> str:
        return self.vacuum_roles.get(duid) or rolesmod.DEFAULT_ROLE

    @property
    def ignored_duids(self) -> frozenset[str]:
        """Vacuums the user set to "not managed by AnyVac" (role `ignored`)."""
        return frozenset(d for d, r in self.vacuum_roles.items() if r == rolesmod.IGNORED)

    def role_attrs(self, duid: str) -> dict[str, Any]:
        """What the map sensor publishes: the role, whether the user set it, and
        the passes the planner will give this vacuum without `vacuums`."""
        device = (self.data or {}).get(duid)
        role = self.vacuum_role(duid)
        return {
            "role": role,
            "role_set": duid in self.vacuum_roles,
            "role_effective": rolesmod.effective(role, device.data if device else None),
        }

    def set_vacuum_role(self, duid: str, role: str, *, reload: bool = True) -> bool:
        """Set a vacuum's role (anyvac.set_vacuum_role, options flow). Stored even
        for `auto`, so a card knows the role was chosen and does not migrate."""
        if role not in rolesmod.ROLES:
            raise ValueError(f"unknown role {role!r}")
        if not hasattr(self, "_vacuum_roles"):
            self._vacuum_roles = {}
        old = self._vacuum_roles.get(duid)
        if old == role:
            return False
        self._vacuum_roles[duid] = role
        if rolesmod.IGNORED in (old, role):
            # 1.79.0: in or out of AnyVac — its entities come or go, so the
            # entry reloads; the role is written first so the reload sees it.
            # Returns True; with `reload=False` the caller reloads (options flow).
            if reload and getattr(self, "config_entry", None) is not None:
                self.hass.async_create_task(self._save_roles_and_reload())
            return True
        self._delay_save(self._roles_store, lambda: dict(self._vacuum_roles), 1)
        self.async_update_listeners()
        return False

    async def async_save_roles(self) -> None:
        await self._roles_store.async_save(dict(self._vacuum_roles))

    async def _save_roles_and_reload(self) -> None:
        await self.async_save_roles()
        await self.hass.config_entries.async_reload(self.config_entry.entry_id)

    def presets_for(self, duid: str) -> list[dict[str, Any]]:
        entry = (getattr(self, "_presets", None) or {}).get(duid) or {}
        return [dict(p) for p in entry.get("presets") or []]

    def active_preset(self, duid: str) -> dict[str, Any] | None:
        entry = (getattr(self, "_presets", None) or {}).get(duid) or {}
        return presetsmod.active(entry.get("presets") or [], entry.get("active"))

    def preset_attrs(self, duid: str) -> dict[str, Any]:
        """What the map sensor publishes: the vacuum's presets, the chosen one
        and whether the presets were ever set here."""
        act = self.active_preset(duid)
        return {
            "presets": self.presets_for(duid),
            "preset_active": act["id"] if act else None,
            "presets_set": duid in (getattr(self, "_presets", None) or {}),
        }

    def set_presets(self, duid: str, presets: Any, active: str | None = None) -> None:
        """Replace a vacuum's presets (anyvac.set_presets). The choice is kept
        when that preset is still there, else `active`, else the first."""
        clean = presetsmod.normalize(presets)
        if not hasattr(self, "_presets"):
            self._presets = {}
        prev = (self._presets.get(duid) or {}).get("active")
        want = active if active is not None else prev
        chosen = presetsmod.find(clean, want) if want else None
        if active is not None and chosen is None:
            raise ValueError(f"unknown preset {active!r}")
        self._presets[duid] = {
            "presets": clean,
            "active": (chosen or (clean[0] if clean else {})).get("id"),
        }
        self._delay_save(self._presets_store, lambda: dict(self._presets), 1)
        self.async_update_listeners()

    def select_preset(self, duid: str, ref: str) -> None:
        """Choose a vacuum's preset by id or label (anyvac.select_preset)."""
        entry = (getattr(self, "_presets", None) or {}).get(duid)
        chosen = presetsmod.find((entry or {}).get("presets") or [], ref)
        if chosen is None:
            raise ValueError(f"vacuum has no preset {ref!r}")
        if entry.get("active") == chosen["id"]:
            return
        entry["active"] = chosen["id"]
        self._delay_save(self._presets_store, lambda: dict(self._presets), 1)
        self.async_update_listeners()

    @property
    def room_sequence(self) -> dict[str, int]:
        """Kept for older cards (docs/19): the hand-edited order is gone (docs/52
        O1); the app's own order is read from each robot (`app_sequence`)."""
        return {}

    async def async_refresh_app_sequence(self, duid: str, force: bool = False) -> dict[str, int]:
        """Read the room order set in the Roborock app from the robot
        (`get_clean_sequence`, docs/52 O1). Cached for an hour; any failure
        keeps what we had — the order is a nicety, never a reason to fail."""
        at = self._app_sequence_at.get(duid)
        if not force and at is not None and (dt_util.utcnow() - at).total_seconds() < APP_SEQUENCE_TTL_S:
            return dict(self.app_sequence.get(duid) or {})
        rb = self.roborock_coordinator_for(duid)
        api = getattr(rb, "properties_api", None)
        channel = getattr(getattr(api, "map_content", None), "rpc_channel", None)
        if channel is None:
            channel = getattr(getattr(api, "command", None), "rpc_channel", None)
        if channel is None:
            return dict(self.app_sequence.get(duid) or {})
        try:
            from roborock.roborock_typing import RoborockCommand  # official integration's library

            resp = await channel.send_command(RoborockCommand.GET_CLEAN_SEQUENCE)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("AnyVac: get_clean_sequence for %s failed: %s", duid, err)
            return dict(self.app_sequence.get(duid) or {})
        segs = _clean_sequence_segments(resp)
        dev = (self.data or {}).get(duid)
        names = {
            r.get("segment_id"): r.get("name")
            for r in ((getattr(dev, "data", None) or {}).get("rooms") or [])
        }
        seq: dict[str, int] = {}
        for seg in segs:
            nm = names.get(seg)
            if nm and nm not in seq:
                seq[nm] = len(seq) + 1
        self.app_sequence[duid] = seq
        self._app_sequence_at[duid] = dt_util.utcnow()
        return dict(seq)

    # -- docs/44 F2: job progress (read by the card's hero bar) -----------------

    def set_job_state(self, state: dict[str, Any] | None) -> None:
        """The running job, as the job runner holds it (docs/52 §9.4):
        ``{job_id, started_at, mode, queues: {duid: {vacuum, batch, items:
        [{id, room, rooms, kind, state, est_min, reason, manual, ...}],
        wash: {...}}}, warnings}``. None when no job runs. The runner owns
        the queues; the coordinator only turns them into `job_progress`."""
        self._job_state = state
        self.async_update_listeners()

    def _live_robot_model(self, duid: str, q: dict[str, Any]) -> dict[str, Any]:
        """`planner.live_robot_model` with this robot's device data."""
        from .planner import live_robot_model  # local: planner imports nothing from here

        dev = (self.data or {}).get(duid)
        return live_robot_model(
            q, getattr(dev, "data", None) or {}, self.transit_minutes(duid), self.robot_place(duid),
            self.battery_model(duid),
        )

    @staticmethod
    def _item_pct(dd: dict[str, Any], it: dict[str, Any]) -> int:
        from .planner import item_pct

        return item_pct(dd, it)

    @property
    def job_progress(self) -> dict[str, Any]:
        """Card-facing snapshot of the running job (docs/44 F2, v2 docs/52 §9.4).

        The card never estimates time itself (docs/14): every item's start and
        finish come from `planner.simulate_queues` over what is left — the same
        model the plan was made with — so an edit, a slow room or a blocked one
        moves the finish time at once."""
        from .planner import simulate_queues  # local: planner imports nothing from here

        st = self._job_state
        if not st:
            return {"active": False}
        now = dt_util.utcnow()
        data = self.data or {}
        queues = st.get("queues") or {}
        robots = {duid: self._live_robot_model(duid, q) for duid, q in queues.items()}
        stops: dict[str, list[dict[str, Any]]] = {}
        times = simulate_queues(robots, stops)
        # docs/55 §8 (1.80.1): a mop held by a failed dry pass has no time — it
        # waits for Retry, the robot or Cancel. The finish leaves it out ("not
        # before"); with only held work left there is no finish time at all.
        held_ids = {
            it.get("id") for q in queues.values() for it in q.get("items") or []
            if it.get("held") and it.get("state") == "queued"
        }
        left = max((f for iid, (_, f) in times.items() if iid not in held_ids), default=0.0)
        only_held = bool(held_ids) and not any(
            it.get("state") in ("queued", "sent", "active") and it.get("id") not in held_ids
            for q in queues.values() for it in q.get("items") or []
        )

        # docs/58 (1.84.0): rooms held by a room rule — the job waits for them,
        # and nobody knows when the rule lets go.
        rule_open = any(
            it.get("state") == "blocked" and it.get("reason") == "rule" and it.get("rule_resume", True)
            for q in queues.values() for it in q.get("items") or []
        )
        if rule_open and not any(
            it.get("state") in ("queued", "sent", "active")
            for q in queues.values() for it in q.get("items") or []
        ):
            only_held = True

        def at(minutes: float) -> str:
            return (now + timedelta(minutes=minutes)).isoformat(timespec="seconds")

        # Who a wet item still waits for (the gate, docs/52 §3.1.4): the robots
        # whose dry pass of the same room is not over yet — the card's lock.
        dry_open: dict[str, set[str]] = {}
        for q in queues.values():
            for it in q.get("items") or []:
                if it.get("kind") == "dry" and it.get("state") not in ("done", "blocked", "removed"):
                    for room in it.get("rooms") or []:
                        dry_open.setdefault(room, set()).add(q.get("vacuum"))

        out_rows: list[dict[str, Any]] = []
        out_queues: dict[str, dict[str, Any]] = {}
        vacs: dict[str, dict[str, Any]] = {}
        for duid, q in queues.items():
            dd = getattr(data.get(duid), "data", None) or {}
            entity = q.get("vacuum")
            qitems: list[dict[str, Any]] = []
            for it in q.get("items") or []:
                state = it.get("state")
                if state == "removed":
                    continue
                pct = 100 if state == "done" else (self._item_pct(dd, it) if state == "active" else 0)
                start_finish = times.get(it["id"])
                row = {
                    "id": it["id"], "room": it.get("room"), "rooms": it.get("rooms"),
                    "kind": it.get("kind"), "state": state, "pct": pct,
                    "est_min": it.get("est_min"), "manual": bool(it.get("manual")),
                    "repeat": it.get("repeat") or 1, "fan_speed": it.get("fan_speed"),
                    "start_at": at(start_finish[0]) if start_finish else None,
                    "finish_at": at(start_finish[1]) if start_finish else it.get("done_at"),
                }
                if state in ("active", "sent") and (it.get("accepted_at") or it.get("sent_at")):
                    # The model runs from now over what is left; a room under
                    # way started when the robot took it (field 2026-12-10:
                    # its start moved to "now" with every publish).
                    row["start_at"] = it.get("accepted_at") or it.get("sent_at")
                if it.get("reason"):
                    row["reason"] = it["reason"]
                if it.get("reason") == "rule":
                    row["rule_entity"] = it.get("rule_entity")
                    row["rule_unknown"] = bool(it.get("rule_unknown"))
                if it.get("error"):
                    row["error"] = it["error"]
                if it.get("type"):
                    # docs/54 B6: a wait or a zone.
                    row["type"] = it["type"]
                    for k in ("zones", "wait_min", "until", "wait_until", "ended_by"):
                        if it.get(k) is not None:
                            row[k] = it[k]
                if it.get("overrun_at") and state == "active":
                    # docs/54 B2: the room runs clearly longer than learned.
                    start = dt_util.parse_datetime(str(it.get("accepted_at") or ""))
                    row["overrun"] = True
                    if start is not None and it.get("overrun_est"):
                        row["overrun_min"] = round(
                            (now - start).total_seconds() / 60.0 - float(it["overrun_est"]), 1
                        )
                if it.get("held"):
                    # docs/55 §8: the mop waits for a dry pass that failed —
                    # no time to give it (Retry, the robot or Cancel decide).
                    row["held"] = it["held"]
                    if it.get("held_reason"):
                        # docs/57 §12 (1.81.0): why the station holds the mop.
                        row["held_reason"] = it["held_reason"]
                    row["start_at"] = row["finish_at"] = None
                if it.get("kind") == "wet" and state == "queued":
                    row["waits_for"] = sorted(
                        {v for room in it.get("rooms") or [] for v in dry_open.get(room, ())} - {entity, None}
                    )
                qitems.append(row)
                # v1 rows: queued / active / done (blocked kept as its own word).
                legacy = {"sent": "active", "queued": "queued"}.get(state, state)
                for room in it.get("rooms") or []:
                    out_rows.append({
                        "room": room, "kind": it.get("kind"), "vacuum": entity,
                        "state": legacy, "pct": pct,
                    })
            v = vacs.setdefault(entity, {"room": None, "kind": None, "pct": None, "next_room": None})
            for r in qitems:
                if r["state"] in ("active", "sent") and v["room"] is None:
                    v.update(room=r["room"], kind=r["kind"], pct=r["pct"])
                elif r["state"] == "queued" and v["next_room"] is None:
                    v["next_room"] = r["room"]
            out_queues[entity] = {
                "mode": "batch" if q.get("batch") else "rooms",
                "state": q.get("phase") or "idle",
                "items": qitems,
                "wash": dict(q.get("wash") or {}),
                # The robot stopped on its own error (field 2026-11-27: S7 a
                # badly seated dustbin) — the room under way stays active until
                # it is fixed and resumed, so the card has to say why it waits.
                "robot_error": (dd.get("vacuum_error") or "error") if dd.get("status_state") == "error" else None,
                # docs/52 §9.4: the charging stops the timing model put in (the
                # wait before an item is otherwise a gap with no reason).
                "planned_stops": [
                    {
                        "type": "charge", "before_item": s["before"],
                        "est_min": round(s["end"] - s["start"], 1), "to_pct": s["to_pct"],
                        "start_at": at(s["start"]), "finish_at": at(s["end"]),
                    }
                    for s in stops.get(duid) or []
                ],
            }
        # docs/54 B3: the uncertainty of what is left, for the robot that ends
        # last — each open item's remaining minutes × its relative error.
        from .planner import ERR_NO_ESTIMATE, worst_confidence

        band_sq: dict[str, float] = {}
        levels: list[str] = []
        for duid, q in queues.items():
            dd = getattr(data.get(duid), "data", None) or {}
            for it in q.get("items") or []:
                state = it.get("state")
                if state not in ("queued", "sent", "active") or it.get("type") == "wait":
                    continue
                left_min = float(it.get("est_min") or 0.0)
                if state == "active":
                    left_min *= max(0.0, 1.0 - self._item_pct(dd, it) / 100.0)
                err = it.get("est_err")
                err = float(err) if isinstance(err, (int, float)) else ERR_NO_ESTIMATE
                band_sq[duid] = band_sq.get(duid, 0.0) + (left_min * err) ** 2
                if it.get("confidence"):
                    levels.append(it["confidence"])
        ends = {d: max((f for i, (_, f) in times.items() if i in {x["id"] for x in q.get("items") or []}), default=0.0)
                for d, q in queues.items()}
        last = max(ends, key=lambda d: ends[d], default=None)
        finish_band = round(band_sq.get(last, 0.0) ** 0.5) if last else 0

        rooms = {r["room"] for r in out_rows}
        rooms_done = {
            rm for rm in rooms if all(r["state"] == "done" for r in out_rows if r["room"] == rm)
        }
        started = st.get("started_at")
        return {
            "active": True,
            "schema": 2,
            "job_id": st.get("job_id"),
            "started_at": started.isoformat(timespec="seconds") if hasattr(started, "isoformat") else started,
            "finish_at": None if only_held else at(left),
            "eta_min_left": None if only_held else round(left, 1),
            "finish_band_min": finish_band,
            "confidence": worst_confidence(levels),
            # docs/54 B6: a wait on an entity alone has no minutes — the finish
            # time above is the earliest one.
            "open_wait": bool(held_ids) or rule_open or any(
                it.get("type") == "wait" and not it.get("wait_min")
                and it.get("state") in ("queued", "active")
                for q in queues.values() for it in q.get("items") or []
            ),
            "rooms_total": len(rooms),
            "rooms_done": len(rooms_done),
            "passes_total": len(out_rows),
            "passes_done": sum(1 for r in out_rows if r["state"] == "done"),
            "rooms": out_rows,
            "vacuums": vacs,
            "queues": out_queues,
            # docs/49 A5: pre-clean settings that did not take (e.g. the dry run's
            # `mop_intensity: off`) — the run was NOT blocked, the card may say so.
            "warnings": list(st.get("warnings") or []),
            # Those of them that belong to an item (its `reason` / `held` says
            # the same) — the card words these itself, in its language.
            "item_warnings": sorted({
                w for q in queues.values() for it in q.get("items") or []
                for w in it.get("warnings") or [] if it.get("state") != "removed"
            }),
        }

    def add_job_warning(self, text: str) -> None:
        """Note a problem of the running job (shown in `job_progress.warnings`)."""
        st = self._job_state
        if st is None:
            return
        warnings = st.setdefault("warnings", [])
        if text not in warnings:
            warnings.append(text)
            self.async_update_listeners()

    def remove_job_warning(self, text: str) -> None:
        """A job warning whose problem is gone (docs/55 §8, 1.80.1)."""
        st = self._job_state
        warnings = (st or {}).get("warnings") or []
        if text in warnings:
            warnings.remove(text)
            self.async_update_listeners()

    def save_job(self, snapshot: dict[str, Any] | None) -> None:
        """Persist the running job (None = no job any more)."""
        self._job_saved = snapshot
        self._delay_save(self._job_store, lambda: self._job_saved or {}, 2)

    async def async_load_job(self) -> dict[str, Any] | None:
        data = await self._job_store.async_load()
        return data if isinstance(data, dict) and data.get("job_id") else None

    # -- service points (docs/52 §5 item 7) -----------------------------------

    def service_points(self, duid: str) -> list[dict[str, Any]]:
        """This vacuum's named points, robot mm, in the order they were made."""
        return [dict(p) for p in self._service_points.get(duid, [])]

    def set_service_point(self, duid: str, name: str, x: float, y: float) -> None:
        """Add or replace (same name) a named point. Raises ValueError when the
        name is empty/too long or the vacuum already has SERVICE_POINTS_MAX."""
        name = name.strip()
        if not name or len(name) > SERVICE_POINT_NAME_MAX:
            raise ValueError(f"name must be 1-{SERVICE_POINT_NAME_MAX} characters")
        points = self._service_points.setdefault(duid, [])
        point = {"name": name, "x": int(round(x)), "y": int(round(y))}
        for i, p in enumerate(points):
            if p["name"] == name:
                points[i] = point
                break
        else:
            if len(points) >= SERVICE_POINTS_MAX:
                raise ValueError(f"a vacuum can hold at most {SERVICE_POINTS_MAX} service points")
            points.append(point)
        self._save_service_points()

    def rename_service_point(self, duid: str, old: str, new: str) -> None:
        """Keep the point, change its name (and its place in nothing else).
        Raises ValueError for an unknown old name or a taken / bad new one."""
        new = new.strip()
        if not new or len(new) > SERVICE_POINT_NAME_MAX:
            raise ValueError(f"name must be 1-{SERVICE_POINT_NAME_MAX} characters")
        points = self._service_points.get(duid, [])
        if not any(p["name"] == old for p in points):
            raise ValueError(f"no service point '{old}'")
        if new != old and any(p["name"] == new for p in points):
            raise ValueError(f"a service point '{new}' already exists")
        for p in points:
            if p["name"] == old:
                p["name"] = new
        self._save_service_points()

    def remove_service_point(self, duid: str, name: str | None = None) -> list[str]:
        """Remove one named point, or all of the vacuum's points (name None).
        Returns the names removed."""
        points = self._service_points.get(duid, [])
        if name is None:
            removed = [p["name"] for p in points]
            self._service_points.pop(duid, None)
        else:
            removed = [p["name"] for p in points if p["name"] == name]
            rest = [p for p in points if p["name"] != name]
            if rest:
                self._service_points[duid] = rest
            else:
                self._service_points.pop(duid, None)
        if removed:
            self._save_service_points()
        return removed

    def _save_service_points(self) -> None:
        self._delay_save(self._sp_store, lambda: self._service_points, 1)
        # Publish at once rather than on the next poll (up to 30 s away).
        for device in (self.data or {}).values():
            aff = _solve_affine(device.data.get("calibration_points"))
            device.data["service_points"] = self._published_service_points(device, aff)
        self.async_update_listeners()

    def _published_service_points(
        self, device: AnyVacDevice, aff: tuple[float, ...] | None
    ) -> list[dict[str, Any]]:
        """`service_points` attribute: robot mm plus the same point in the
        robot's image px (v2), the home frame px (v3) and the room it lies in."""
        out: list[dict[str, Any]] = []
        for p in getattr(self, "_service_points", {}).get(device.duid, []):
            mm = {"x": p["x"], "y": p["y"]}
            home = self.mm_to_home_px(device.duid, p["x"], p["y"])
            out.append({
                **p,
                "px": _px_point(mm, aff) if aff is not None else None,
                "home_px": {"x": round(home[0], 1), "y": round(home[1], 1)} if home else None,
                "room": _room_at(device.data.get("rooms") or [], p["x"], p["y"]),
            })
        return out

    # -- room rules (docs/54 B1) ----------------------------------------------

    def room_rules(self) -> dict[str, list[dict[str, Any]]]:
        """`{room: [rule]}` — a copy."""
        return {r: [dict(x) for x in rules] for r, rules in self.__dict__.get("_room_rules", {}).items()}

    def _state_of(self, entity_id: str) -> Any:
        st = self.hass.states.get(entity_id)
        return None if st is None else st.state

    def rules_blocking(self, rooms: list[str]) -> list[dict[str, Any]]:
        """Rooms an active rule keeps out of a job now (docs/54 B1)."""
        return rulesmod.blocking(self.__dict__.get("_room_rules", {}), rooms, self._state_of)

    def set_room_rule(self, room: str, entity_id: str, state: Any, action: str = "skip", resume: bool = True) -> None:
        rule = rulesmod.make_rule(entity_id, state, action, resume)
        table = self.__dict__.setdefault("_room_rules", {})
        rules = list(table.get(room, []))
        rulesmod.put(rules, rule)
        table[str(room)] = rules
        self._save_room_rules()

    def remove_room_rule(self, room: str, entity_id: str | None = None) -> int:
        table = self.__dict__.setdefault("_room_rules", {})
        rules = table.get(room, [])
        rest = [r for r in rules if entity_id is not None and r["entity_id"] != entity_id]
        removed = len(rules) - len(rest)
        if rest:
            table[room] = rest
        else:
            table.pop(room, None)
        if removed:
            self._save_room_rules()
        return removed

    def _save_room_rules(self) -> None:
        store = self.__dict__.get("_rules_store")
        if store is not None:
            self._delay_save(store, lambda: self._room_rules, 1)
        self._watch_rule_entities()
        self._publish_room_rules()

    def _published_room_rules(self) -> dict[str, list[dict[str, Any]]]:
        return {
            room: [
                {**r, "active": how is not None, **({"unknown": True} if how == "unknown" else {})}
                for r in rules
                for how in (rulesmod.holds(r, self._state_of),)
            ]
            for room, rules in self.__dict__.get("_room_rules", {}).items()
        }

    def _publish_room_rules(self) -> None:
        published = self._published_room_rules()
        for device in (self.data or {}).values():
            device.data["room_rules"] = published
        self.async_update_listeners()

    def _watch_rule_entities(self) -> None:
        """Republish `room_rules` the moment a rule's entity changes (the card
        shows which rule holds a room now)."""
        ents = frozenset(r["entity_id"] for rules in self.__dict__.get("_room_rules", {}).values() for r in rules)
        if ents == self.__dict__.get("_rule_ents"):
            return
        unsub = self.__dict__.get("_rule_unsub")
        if unsub is not None:
            unsub()
        self._rule_unsub = None
        self._rule_ents = ents
        if ents and getattr(self, "hass", None) is not None:
            from homeassistant.helpers.event import async_track_state_change_event

            @callback
            def _changed(_event: Any) -> None:
                self._publish_room_rules()

            self._rule_unsub = async_track_state_change_event(self.hass, list(ents), _changed)

    # -- saved zones (docs/54 B5) ---------------------------------------------

    def saved_zones(self, duid: str) -> list[dict[str, Any]]:
        """This vacuum's saved zones, robot mm, in the order they were made."""
        return [dict(z) for z in self.__dict__.get("_saved_zones", {}).get(duid, [])]

    def set_saved_zone(
        self, duid: str, name: str, x1: float, y1: float, x2: float, y2: float,
        repeat: int = 1, from_name: str | None = None,
    ) -> None:
        """Add, replace or move (`from_name`) a zone. Raises ValueError."""
        zone = zonesmod.make_zone(name, x1, y1, x2, y2, repeat)
        table = self.__dict__.setdefault("_saved_zones", {})
        zones = list(table.get(duid, []))
        zonesmod.put(zones, zone, from_name)
        table[duid] = zones
        self._save_saved_zones()

    def rename_saved_zone(self, duid: str, old: str, new: str, repeat: int | None = None) -> None:
        zones = self.__dict__.setdefault("_saved_zones", {}).get(duid, [])
        zonesmod.rename(zones, old, new)
        if repeat is not None:
            zone = next(z for z in zones if z["name"] == str(new).strip())
            if not 1 <= int(repeat) <= 3:
                raise ValueError("repeat must be 1-3")
            zone["repeat"] = int(repeat)
        self._save_saved_zones()

    def remove_saved_zone(self, duid: str, name: str | None = None) -> list[str]:
        """Remove one zone, or all of the vacuum's (name None); the names removed."""
        table = self.__dict__.setdefault("_saved_zones", {})
        zones = table.get(duid, [])
        removed = [z["name"] for z in zones if name is None or z["name"] == name]
        rest = [z for z in zones if name is not None and z["name"] != name]
        if rest:
            table[duid] = rest
        else:
            table.pop(duid, None)
        if removed:
            self._save_saved_zones()
        return removed

    def _save_saved_zones(self) -> None:
        store = self.__dict__.get("_zone_store")
        if store is not None:
            self._delay_save(store, lambda: self._saved_zones, 1)
        for device in (self.data or {}).values():
            aff = _solve_affine(device.data.get("calibration_points"))
            device.data["saved_zones"] = self._published_saved_zones(device, aff)
        self.async_update_listeners()

    def _published_saved_zones(
        self, device: AnyVacDevice, aff: tuple[float, ...] | None
    ) -> list[dict[str, Any]]:
        """`saved_zones` attribute: robot mm plus the rectangle in image px
        (v2) and home-frame px (v3), and the room its centre lies in."""
        out: list[dict[str, Any]] = []
        for z in self.__dict__.get("_saved_zones", {}).get(device.duid, []):
            corners = [(z["x1"], z["y1"]), (z["x2"], z["y1"]), (z["x2"], z["y2"]), (z["x1"], z["y2"])]
            px = None
            if aff is not None:
                pts = [_px_point({"x": x, "y": y}, aff) for x, y in corners]
                xs, ys = [p["x"] for p in pts if p], [p["y"] for p in pts if p]
                px = [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)] if xs else None
            home = [self.mm_to_home_px(device.duid, x, y) for x, y in corners]
            home_px = None
            if all(home):
                hx, hy = [h[0] for h in home], [h[1] for h in home]
                home_px = [round(min(hx), 1), round(min(hy), 1), round(max(hx), 1), round(max(hy), 1)]
            out.append({
                **z,
                "px": px,
                "home_px": home_px,
                "room": _room_at(device.data.get("rooms") or [], (z["x1"] + z["x2"]) / 2, (z["y1"] + z["y2"]) / 2),
            })
        return out

    def set_task_item(self, duid: str, rooms: set[str] | None, repeat: int | None = None) -> None:
        """The room(s) of the queue item a job just sent to this robot — the
        measurement targets of the task (docs/52 §9.3). None = not known.
        ``repeat`` = the passes the job asked for: S6 and S7 MaxV do not report
        `repeat` in their status, so their runs counted 1 pass (field
        2026-12-10, both did 2)."""
        reps = self.__dict__.setdefault("_task_repeat", {})
        self._tlog(duid, "item", rooms=sorted(rooms) if rooms else None)
        if rooms:
            self.__dict__.setdefault("_task_from", {})[duid] = (
                self.robot_place(duid) if hasattr(self, "_last_task_room") else None
            )
            self._task_item[duid] = set(rooms)
            if isinstance(repeat, int) and 1 <= repeat <= 3:
                reps[duid] = repeat
            else:
                reps.pop(duid, None)
            self._watch_transit(duid, set(rooms))
        else:
            reps.pop(duid, None)
            done = self._task_item.pop(duid, None)
            if done and len(done) == 1 and hasattr(self, "_last_task_room"):
                self._last_task_room[duid] = next(iter(done))

    # ── Travel between rooms (docs/53 §3) ────────────────────────────────────

    def transit_minutes(self, duid: str) -> dict[str, dict[str, float]]:
        """{from: {to: minutes}} incl. "dock" for one robot: the floor model
        with measured transits on top. Empty until the map was read."""
        return transitmod.blend(
            getattr(self, "_transit_default", {}).get(duid) or {},
            getattr(self, "_transit_learned", {}).get(duid) or {},
        )

    def robot_place(self, duid: str) -> str:
        """Where the robot is for the timing model: "dock" or a room name."""
        dd = getattr((self.data or {}).get(duid), "data", None) or {}
        if not dd.get("in_cleaning") or dd.get("status_state") in ("charging", "charging_complete"):
            return transitmod.DOCK
        return getattr(self, "_last_task_room", {}).get(duid) or transitmod.DOCK

    def battery_model(self, duid: str) -> batterymod.Model:
        """Learned drain / charging speed of one robot, defaults filled in."""
        return batterymod.model_from(getattr(self, "_battery_learned", {}).get(duid))

    def battery_discharged(self, duid: str) -> float | None:
        """docs/54 B4: the robot's discharge counter in % (None = not measured)."""
        learned = getattr(self, "_battery_learned", {}).get(duid)
        if not learned or "counter" not in learned:
            return None
        return batterymod.discharged(learned)

    def _count_battery(self, duid: str, level: float, at: Any) -> None:
        """Feed the discharge counter (docs/54 B4)."""
        learned = getattr(self, "_battery_learned", None)
        if learned is None:
            return
        rec = learned.setdefault(duid, {})
        before = (rec.get("counter") or {}).get("last")
        batterymod.note_level(rec, level, at)
        if before != float(level):
            self._delay_save(self._battery_store, self._battery_payload, 30)

    def _note_battery(self, device: AnyVacDevice) -> None:
        """Measure drain while cleaning and charging speed while charging, in
        segments of one activity (docs/53 §5)."""
        segs = getattr(self, "_bat_seg", None)
        if segs is None:
            return
        b = device.data.get("battery")
        if not isinstance(b, (int, float)):
            return
        now = dt_util.utcnow()
        # The push is the counter's source; the snapshot only for a robot whose
        # pushes do not reach us (a stale snapshot would count a step twice).
        if device.duid not in (self.__dict__.get("_bat_push") or {}):
            self._count_battery(device.duid, float(b), now)
        mode, setting = batterymod.activity(device.data, ACTIVE_CLEAN_STATES)
        seg = segs.get(device.duid)
        if (
            mode is None and seg is not None and not seg.mode.startswith("charge")
            and device.data.get("in_cleaning")
            and device.data.get("status_state") in ("returning_home", *ACTIVE_CLEAN_STATES)
            and (now - seg.t_last).total_seconds() <= batterymod.BRIDGE_S
        ):
            # Driving to the next room of the same clean: the segment goes on.
            mode, setting = seg.mode, seg.setting
            bridging = True
        else:
            bridging = False
        if seg is not None and mode == seg.mode and setting == seg.setting:
            # The level as of the last Roborock push, timed at the push.
            pushed = getattr(self, "_bat_push", {}).get(device.duid)
            if pushed is not None and pushed[0] > seg.t0:
                seg.edge(pushed[0], pushed[1])
            seg.edge(now, float(b))
        if seg is not None:
            gap = (now - seg.t_last).total_seconds() > batterymod.MAX_GAP_S
            if gap or seg.mode != mode or seg.setting != setting:
                segs.pop(device.duid, None)
                res = batterymod.close(seg)
                rec = self._battery_learned.setdefault(device.duid, {})
                if res is not None:
                    batterymod.learn(rec, res[0], res[1], seg.setting, now)
                    batterymod.update_baselines(rec)
                deep = batterymod.deep_rate(seg)
                if deep is not None:
                    batterymod.learn_deep(rec, deep)
                seg = None
                self._delay_save(self._battery_store, self._battery_payload, 30)
        if mode is None:
            return
        if seg is None:
            segs[device.duid] = batterymod.Segment(mode, setting, now, float(b), now, float(b))
            self._delay_save(self._battery_store, self._battery_payload, 30)
        else:
            n_edges = len(seg.edges)
            if not bridging:
                seg.t_last, seg.b_last = now, float(b)
            if len(seg.edges) != n_edges:
                self._delay_save(self._battery_store, self._battery_payload, 30)

    def _battery_payload(self) -> dict[str, Any]:
        """What the battery store keeps: the learned rates per robot and the
        segments being measured (so a restart does not lose them)."""
        out: dict[str, Any] = {d: v for d, v in self._battery_learned.items()}
        open_segs = {d: batterymod.seg_to_dict(s) for d, s in (getattr(self, "_bat_seg", None) or {}).items()}
        if open_segs:
            out["__open"] = open_segs
        return out

    def _note_battery_push(self, duid: str | None, coord: Any) -> None:
        """Time of each battery level change as Roborock pushes it — far closer
        to the real moment than the next map snapshot (docs/53 §5)."""
        if duid is None or not hasattr(self, "_bat_seg"):
            return
        status = getattr(getattr(coord, "properties_api", None), "status", None)
        level = getattr(status, "battery", None)
        if not isinstance(level, (int, float)):
            return
        pushes = self.__dict__.setdefault("_bat_push", {})
        last = pushes.get(duid)
        if last is None or last[1] != float(level):
            now = dt_util.utcnow()
            pushes[duid] = (now, float(level))
            self._count_battery(duid, float(level), now)
            seg = self._bat_seg.get(duid)
            if seg is not None and last is not None:
                seg.edge(now, float(level))

    def _note_wash(self, device: AnyVacDevice) -> None:
        """Measure every mop wash: from the first snapshot that shows the
        robot going to wash (or washing) to the first that shows it doing
        something else."""
        watches = getattr(self, "_wash_watch", None)
        if watches is None:
            return
        state = device.data.get("status_state")
        now = dt_util.utcnow()
        w = watches.get(device.duid)
        washing = state in WASH_STATES or state == "going_to_wash_the_mop"
        if washing:
            if w is None:
                kind = "mid" if device.data.get("in_cleaning") and state == "going_to_wash_the_mop" else "dock"
                watches[device.duid] = {"t0": now, "kind": kind}
            return
        if w is None:
            return
        watches.pop(device.duid, None)
        minutes = (now - w["t0"]).total_seconds() / 60
        if not 0.5 <= minutes <= 20:
            return
        row = self._wash_learned.setdefault(device.duid, {})
        old = row.get(w["kind"])
        row[w["kind"]] = round(minutes if old is None else 0.6 * old + 0.4 * minutes, 2)
        self._delay_save(self._wash_store, lambda: self._wash_learned, 10)

    def wash_minutes(self, duid: str) -> dict[str, float]:
        """Learned wash length of one robot: {"mid": .., "dock": ..} (minutes)."""
        return dict(getattr(self, "_wash_learned", {}).get(duid) or {})

    def _watch_transit(self, duid: str, rooms: set[str]) -> None:
        if not hasattr(self, "_transit_watch"):
            return
        self._transit_watch[duid] = {
            "to": rooms, "from": self.robot_place(duid),
            "t0": dt_util.utcnow(), "tainted": False,
        }

    def _note_transit(self, device: AnyVacDevice) -> None:
        """Learn the travel time of a task: from the command to the first map
        snapshot that shows the robot cleaning in its target room. A wash on
        the way (the dock washes before leaving) does not count."""
        watch = getattr(self, "_transit_watch", {}).get(device.duid)
        if not watch:
            return
        state = device.data.get("status_state")
        if state in ("washing_the_mop", "washing_the_mop_2", "going_to_wash_the_mop"):
            watch["tainted"] = True
            return
        if state not in ACTIVE_CLEAN_STATES:
            return
        room = None
        pos = device.data.get("vacuum_position")
        geo = (self._geo.get(device.duid) or (None, None, None))[2]
        if geo is not None and isinstance(pos, dict) and pos.get("x") is not None:
            room = geo.room_at(float(pos["x"]), float(pos["y"]))
        room = room or device.data.get("vacuum_room_name")
        if room not in watch["to"]:
            return
        self._transit_watch.pop(device.duid, None)
        minutes = (dt_util.utcnow() - watch["t0"]).total_seconds() / 60
        frm = watch.get("from")
        if watch["tainted"] or not frm or frm == room or not (0.05 <= minutes <= 30):
            return
        samples = self.__dict__.setdefault("_transit_samples", {})
        kept = samples.setdefault(device.duid, {}).setdefault(frm, {}).setdefault(room, [])
        kept.append(round(minutes, 2))
        del kept[:-transitmod.SAMPLES_KEPT]
        row = self._transit_learned.setdefault(device.duid, {}).setdefault(frm, {})
        row[room] = transitmod.low_median(kept)
        self._delay_save(self._transit_store, lambda: self._transit_samples, 10)

    def _maybe_update_transit(self, device: AnyVacDevice) -> None:
        """Recompute the floor model in the executor when the map changed."""
        if not hasattr(self, "_transit_busy"):
            return
        duid = device.duid
        # The coverage pipeline builds the geometry only while cleaning; the
        # plan needs travel before the first room is sent (field 2026-11-27:
        # empty `travel_min` with every robot docked). Cached by map, cheap.
        try:
            geo = self._update_geometry(device)
        except Exception as err:  # noqa: BLE001 - travel is an estimate, never break the poll
            _LOGGER.debug("AnyVac: geometry for travel unavailable for %s: %s", duid, err)
            geo = None
        if geo is None or geo.room_id is None:
            return
        ch = device.data.get("charger") or {}
        key = (id(geo), ch.get("x"), ch.get("y"))
        if self._transit_key.get(duid) == key or duid in self._transit_busy:
            return
        self._transit_key[duid] = key
        self._transit_busy.add(duid)

        async def _run() -> None:
            try:
                self._transit_default[duid] = await self.hass.async_add_executor_job(
                    transitmod.floor_minutes, geo.room_id, geo.left, geo.top, dict(geo.seg_names), dict(ch)
                )
            except Exception as err:  # noqa: BLE001 - travel is an estimate, never break the poll
                _LOGGER.debug("AnyVac: travel model for %s failed: %s", duid, err)
            finally:
                self._transit_busy.discard(duid)

        self.hass.async_create_task(_run())

    def _state_log(self, duid: str) -> roomtimemod.StateLog:
        """The robot's state changes (docs/59): every push, polls as a backup."""
        return self.__dict__.setdefault("_state_logs", {}).setdefault(duid, roomtimemod.StateLog())

    def _note_state_push(self, duid: str | None, coord: Any) -> None:
        """The moment of a state change as Roborock pushes it — up to 30 s
        earlier than the map that comes with it."""
        if duid is None:
            return
        status = getattr(getattr(coord, "properties_api", None), "status", None)
        if status is None:
            return
        state = getattr(status, "state_name", None) or getattr(getattr(status, "state", None), "name", None)
        if isinstance(state, str):
            self._state_log(duid).note(dt_util.utcnow(), state)

    def _task_minutes(self, duid: str) -> dict[str, Any] | None:
        """{room, minutes} of the task that just ended, when it was one room:
        its active cleaning time without the way there. None when it cannot be
        told (several rooms, a restart in the middle, an error on the way)."""
        item = self._task_item.get(duid)
        rooms = set(item) if item else set((self._runs.get(duid) or covmod.RunTracker()).activated)
        t0 = self.__dict__.get("_task_t0", {}).get(duid)
        if len(rooms) != 1 or t0 is None or self.__dict__.get("_task_errors", {}).get(duid):
            return None
        room = next(iter(rooms))
        minutes = self._state_log(duid).active_minutes(t0, dt_util.utcnow(), ACTIVE_CLEAN_STATES)
        if minutes is None:
            return None
        frm = self.__dict__.get("_task_from", {}).get(duid) if item else None
        travel = (self.transit_minutes(duid).get(frm) or {}).get(room) if frm else None
        if isinstance(travel, (int, float)):
            minutes = max(minutes * 0.5, minutes - float(travel))
        return {"room": room, "minutes": round(minutes, 2)}

    def room_area_m2(self, duid: str, room: str) -> float | None:
        """Floor the robot can reach in a room, from its own map."""
        geo = (self._geo.get(duid) or (None, None, None))[2]
        rg = geo.rooms.get(room) if geo is not None else None
        return len(rg.reach) * (covmod.CELL_MM / 1000.0) ** 2 if rg is not None else None

    def pace_estimate(self, duid: str, room: str, key: str) -> tuple[float | None, int]:
        """(minutes per pass guessed from the robot's pace, rooms behind it)."""
        area = self.room_area_m2(duid, room)
        if not area:
            return None, 0
        table = self.__dict__.get("_est_samples", {}).get(duid) or {}
        times = {r: t for r, keys in table.items() if (t := roomtimemod.typical(keys.get(key)))}
        areas = {r: a for r in times if (a := self.room_area_m2(duid, r))}
        rate, n = roomtimemod.pace(times, areas, room)
        return (round(rate * area, 1) if rate else None), n

    def estimate_measured(self, duid: str, room: str, key: str) -> bool:
        """The estimate rests on whole-task times (1.84.0), not on an older value."""
        return bool(((self.__dict__.get("_est_samples", {}).get(duid) or {}).get(room) or {}).get(key))

    def discard_task(self, duid: str) -> None:
        """Forget what the running task measured without learning from it: the
        job removed the room mid-clean (docs/52 §3.4) — an interrupted room
        must never calibrate."""
        self._room_elapsed[duid] = {}
        self._runs[duid] = covmod.RunTracker()
        self._run_targets_seen.pop(duid, None)
        self._session_confirmed[duid] = set()
        self._session_rooms[duid] = set()
        self._task_open[duid] = False

    def set_job_rooms(self, duid: str, rooms: set[str] | None, keep_id: bool = False) -> None:
        """Plan-scope transit labeling (docs/17 §1.3) — called by services.py's
        _JobRunner when an orchestrated job (anyvac.clean) starts/finishes for this
        vacuum. `rooms` = the full room-name scope of the job for this duid (union of
        its dry + wet assignment); `None` clears it. Not persisted and does not touch
        `async_update_listeners()` — this is a side-channel for the next poll's
        `_attribute_points`, not user-facing sensor state."""
        self._tlog(duid, "job", rooms=sorted(rooms) if rooms else None)
        if rooms is None:
            self._job_rooms.pop(duid, None)
            self._task_item.pop(duid, None)
        else:
            # An edit of the running job (docs/52 §3.4) widens the scope but is
            # still the same job: the drawn trace keeps stitching (docs/27).
            if not (keep_id and duid in self._job_rooms):
                self._job_seq += 1
                self._job_id[duid] = self._job_seq
            self._job_rooms[duid] = set(rooms)

    def _sortie_is_new_job(self, duid: str) -> bool:
        """Cross-sortie path stitching (docs/27), corrected 2026-07-26: tells
        the two path-wipe call sites below whether the sortie that's about to
        start belongs to a job the stored trace hasn't seen yet.

        True (wipe) when either: (a) no job scope is active right now — the
        original pre-docs/27 case, manual/degraded/raw `run_job` starts, wiped
        on every sortie as before; or (b) a job IS active, but its id differs
        from the one the currently stored trace was last stamped with — a
        genuinely NEW `anyvac.clean` job, whose id `set_job_rooms` assigned
        fresh, distinct from whatever job (if any) the old trace belonged to.

        False (keep, just close the segment) only when the active job's id
        matches what the stored trace already belongs to — a sortie restart
        WITHIN the same job (progressive pool dispatch, dock trip between a
        dry and wet pass, docs/23), which is the one case docs/27 exists to
        stitch instead of drawing a straight line across the dock trip.

        Has the side effect of stamping the trace with the current job id, so
        each detected sortie-reset must call this exactly once."""
        current = self._job_id.get(duid) if duid in self._job_rooms else None
        is_new = current is None or current != self._path_job_id.get(duid)
        self._path_job_id[duid] = current
        return is_new

    def set_selection(self, rooms: list[str], mode: str = "set") -> None:
        """Mutate the shared room selection. mode: set / add / remove / toggle / clear."""
        names = {str(r) for r in rooms}
        if mode == "clear":
            self._selected_rooms = set()
        elif mode == "set":
            self._selected_rooms = set(names)
        elif mode == "add":
            self._selected_rooms |= names
        elif mode == "remove":
            self._selected_rooms -= names
        elif mode == "toggle":
            self._selected_rooms ^= names
        self._delay_save(self._sel_store, lambda: sorted(self._selected_rooms), 2)
        self.async_update_listeners()

    def _learn_task_time(
        self, duid: str, room: str, key: str, minutes: float
    ) -> tuple[float | None, float | None]:
        """docs/59: one whole-task time per pass. The estimate is the median of
        the last few; the first one replaces whatever was learned before."""
        if not (key in ("dry", "wet") or key.startswith("wet@")) or not (0.3 <= minutes <= 300):
            return None, None
        keys = self.__dict__.setdefault("_est_samples", {}).setdefault(duid, {}).setdefault(room, {})
        rec = self._estimates.setdefault(duid, {}).setdefault(room, {})
        before = rec.get(key) if keys.get(key) else None
        getattr(self, "_est_legacy", set()).discard((duid, room, key))
        keys[key] = roomtimemod.add_sample(keys.get(key), minutes)
        rec[key] = roomtimemod.typical(keys[key])
        self._learn_estimate_stats(duid, room, key, before, minutes)
        self._delay_save(self._est_store, self._est_payload, 5)
        return before, rec[key]

    def _learn_estimate(
        self, duid: str, room: str, kind: str | None, minutes: float
    ) -> tuple[float | None, float | None]:
        """Update one vacuum's learned estimate for a room+type from a measured
        single-room clean. Estimates are kept PER VACUUM because cleaning speeds differ
        between models — they are never shared across vacuums. Rolling average (first
        sample = the measured value, then weighted). Returns (before, after)."""
        if not (kind in ("dry", "wet") or str(kind).startswith("wet@")) or not (1 <= minutes <= 180):
            return None, None
        rec = self._estimates.setdefault(duid, {}).setdefault(room, {})
        before = rec.get(kind)
        if self.estimate_measured(duid, room, str(kind)):
            # Split out of a clean of several rooms — whole-task times are far
            # closer (docs/59), such a value never dilutes them.
            return before, before
        legacy = getattr(self, "_est_legacy", set())
        if (duid, room, kind) in legacy:
            # A whole-clean value from before 1.63.0: the first per-pass sample
            # replaces it instead of being averaged into it.
            legacy.discard((duid, room, kind))
            before = None
        # One decimal: a per-pass value of a small room is 2–3 minutes.
        after = round(minutes, 1) if before is None else round(0.6 * before + 0.4 * minutes, 1)
        rec[kind] = after
        self._learn_estimate_stats(duid, room, kind, before, minutes)
        self._delay_save(self._est_store, self._est_payload, 5)
        return before, after

    def _learn_estimate_stats(
        self, duid: str, room: str, kind: str, before: float | None, minutes: float
    ) -> None:
        """docs/54 B3: how well the estimate predicted this sample."""
        table = self.__dict__.setdefault("_est_stats", {})
        rec = table.setdefault(duid, {}).setdefault(room, {})
        if before is None:
            rec[kind] = {"n": 1}  # a fresh (or replaced pre-1.63.0) estimate
            return
        st = dict(rec.get(kind) or {"n": 1})
        rel = abs(minutes - before) / max(before, 0.5)
        err = st.get("err")
        st["err"] = round(rel if not isinstance(err, (int, float)) else 0.6 * err + 0.4 * rel, 3)
        st["n"] = int(st.get("n") or 1) + 1
        rec[kind] = st

    def estimate_stats(self, duid: str, room: str, kind: str) -> dict[str, float] | None:
        """{n, err} of one learned estimate (docs/54 B3), or None."""
        return ((self.__dict__.get("_est_stats") or {}).get(duid) or {}).get(room, {}).get(kind)

    def estimate_level(self, duid: str, room: str, key: str) -> dict[str, float] | None:
        """`estimate_stats` for the confidence shown: a value from before 1.84.0
        has none — its statistics compared one wrong value with the next (S8
        Living room read "high" while it was 4× too short)."""
        return self.estimate_stats(duid, room, key) if self.estimate_measured(duid, room, key) else None

    def estimate_confidence_table(self, duid: str) -> dict[str, dict[str, dict[str, Any]]]:
        """`rooms_estimate_confidence`: {room: {key: {n, err, level}}}."""
        from .planner import confidence_of

        out: dict[str, dict[str, dict[str, Any]]] = {}
        for room, kinds in (self._estimates.get(duid) or {}).items():
            for key in kinds:
                st = self.estimate_level(duid, room, key) or {}
                level, err = confidence_of(st, True)
                out.setdefault(room, {})[key] = {"n": int(st.get("n") or 0), "err": round(err, 3), "level": level}
        return out

    def _est_payload(self) -> dict[str, Any]:
        """What the estimate store keeps: per-pass values (format 2), which
        of them are still whole cleans from before 1.63.0, and (docs/54 B3)
        their statistics."""
        return {
            "__format": 2,
            "__legacy": sorted(list(x) for x in getattr(self, "_est_legacy", set())),
            "__stats": self.__dict__.get("_est_stats") or {},
            "__samples": self.__dict__.get("_est_samples") or {},
            **self._estimates,
        }

    def convert_whole_cleans(self, passes: int, duid: str | None = None) -> int:
        """Turn the estimates learned before 1.63.0 (one value for all passes)
        into per-pass values: divide by `passes`, the passes they were cleaned
        with. Returns how many values changed."""
        n = 0
        for key in sorted(getattr(self, "_est_legacy", set())):
            d, room, kind = key
            if duid and d != duid:
                continue
            rec = (self._estimates.get(d) or {}).get(room) or {}
            if isinstance(rec.get(kind), (int, float)):
                rec[kind] = round(float(rec[kind]) / max(1, passes), 1)
                n += 1
            self._est_legacy.discard(key)
        if n:
            self._delay_save(self._est_store, self._est_payload, 2)
            self.async_update_listeners()
        return n

    def estimate_is_whole_clean(self, duid: str, room: str, kind: str) -> bool:
        """True for a value learned before 1.63.0 (all passes in one)."""
        return (duid, room, kind) in getattr(self, "_est_legacy", set())

    def _update_geometry(self, device: AnyVacDevice) -> covmod.Geometry | None:
        """Coverage geometry for one vacuum (docs/45 §2.1): room floor decoded
        from the robot's own raw map, reachable part only. Rebuilt only when the
        map IMAGE or the room list changes — the raw blob itself changes on every
        poll while cleaning (the trajectory lives in it), so the key is the
        decoded room-id grid, not the raw hash. Falls back to bounding boxes when
        the raw map is unavailable or the decoder's self-test fails, so the rest
        of the pipeline never needs a second code path."""
        duid = device.duid
        rooms = device.data.get("rooms") or []
        names = tuple(sorted((str(r.get("segment_id")), r.get("name") or "") for r in rooms))
        dbg = device.data.get("debug_map") if isinstance(device.data.get("debug_map"), dict) else {}
        raw_sha1 = dbg.get("raw_sha1") if dbg else None
        cached = self._geo.get(duid)
        if cached is not None and cached[0] == (raw_sha1, names):
            return cached[2]
        grid = None
        if raw_sha1 is not None and duid not in self._home_frame_disabled:
            try:
                fetched = self.raw_map_for(duid)
                if fetched is not None:
                    candidate = homeframe.decode_grid(fetched[0])
                    lib_rooms = dict(device.data.get("_lib_rooms") or {})
                    if not lib_rooms or homeframe.grid_self_test(candidate, lib_rooms):
                        grid = candidate
            except Exception as err:  # noqa: BLE001 - geometry must never break the poll
                _LOGGER.debug("AnyVac: coverage grid unavailable for %s: %s", device.name, err)
        if grid is not None:
            gkey = (
                "grid", grid.left, grid.top, grid.width, grid.height,
                hashlib.sha1(grid.room_id.tobytes()).hexdigest(), names,
            )
        else:
            gkey = ("bbox", tuple((r.get("name"), r.get("x0"), r.get("y0"), r.get("x1"), r.get("y1")) for r in rooms))
        if cached is not None and cached[1] == gkey:
            geo = cached[2]
        else:
            geo = (
                covmod.geometry_from_grid(grid, rooms)
                if grid is not None
                else covmod.geometry_from_bboxes(rooms)
            )
        self._geo[duid] = ((raw_sha1, names), gkey, geo)
        return geo

    def _next_room(
        self, run: covmod.RunTracker, targets: set[str] | None, duid: str | None = None
    ) -> str | None:
        """The room the configured sequence (docs/19) says the robot cleans next:
        the lowest-numbered target not yet finished or active. None when the
        sequence doesn't know any of the remaining targets."""
        seq = self.app_sequence.get(duid) or {} if duid else {}
        pool = targets if targets is not None else set(seq)
        left = [r for r in pool if r not in run.done and r != run.active]
        if targets is not None and len(left) == 1:
            return left[0]  # the only room left to clean is next, sequence or not
        ordered = [r for r in left if r in seq]
        return min(ordered, key=lambda r: seq[r]) if ordered else None

    def _run_targets(self, device: AnyVacDevice) -> set[str] | None:
        """Rooms this run was asked to clean (docs/45 §2.2): the firmware's own
        list of segments of the running clean (map BLOCKS) — present for every
        segment clean however it was started — united with an orchestrated
        job's scope. None = unknown (full-home clean): every room is a target."""
        duid = device.duid
        seg_names = {
            str(r.get("segment_id")): r.get("name") for r in device.data.get("rooms", [])
        }
        segs = device.data.get("target_segments") or []
        names = {seg_names.get(str(s)) for s in segs} - {None}
        # The item the job runner sent (docs/52 §9.3) — one room per task. A
        # job without per-item information falls back to its whole scope.
        item = self._task_item.get(duid)
        job = self._job_rooms.get(duid)
        if item:
            # The room the runner sent IS the task (one room, or a batch). The
            # map's segments lag a chained task by ~40 s and still name the
            # previous room (field 2026-12-21, S8 Bathroom → Corridor: segs
            # [17] = Bathroom for the first polls of the Corridor task) — kept
            # as a target, that room could take the new task's drive through
            # it (morning Kitchen → Corridor: Corridor got 0.5 of ~3.5 min).
            # `_run_targets_seen` is sticky for the task, so the stale room
            # must never get in.
            names = set(item)
        elif job:
            names |= set(job)
        if names:
            self._run_targets_seen[duid] = set(names) | self._run_targets_seen.get(duid, set())
        return set(self._run_targets_seen.get(duid) or ()) or None

    def _attribute_points(self, device: AnyVacDevice, tail_only: bool = False) -> None:
        """Point attribution (docs/16 §3, rewritten for docs/45).

        Slice the newly-added trajectory points per layer and hand them to the
        run's `RunTracker`, which decides which room is really being cleaned
        (targets + sequence + dwell) and stamps the robot footprint there. The
        per-room path length it credits splits this poll's time delta, so the
        30 s polling interval stops mattering for accuracy and pauses (no new
        points) attribute nothing.

        The poll that ENDS active cleaning (return, mop-wash trip, run end) is
        still attributed — restricted to the active room: the firmware refreshes
        the map on that very state change, so its new points are the last
        seconds of cleaning (docs/45 §1.2 — dropping them cost the last room of
        every sortie 15-25 %).

        ``tail_only`` = called from `_track_and_emit` on the sortie's falling
        edge, right before a possible harvest: take the tail, but never read a
        shorter trajectory as a path reset there — a reset verdict could wipe
        the run the harvest is about to read. The regular call later in the
        same poll handles any genuine reset.
        """
        duid = device.duid
        now = dt_util.utcnow()
        last = self._last_poll.get(duid)
        # docs/47 §1.3/§1.5: time is measured between map SNAPSHOTS. A poll that
        # saw no new snapshot while the robot is actively cleaning leaves the
        # clock where it is — its time belongs to the points the next snapshot
        # brings. In any other state it advances as before (pauses drop out).
        fresh = self._is_map_fresh(duid)
        if fresh or device.data.get("status_state") not in ACTIVE_CLEAN_STATES:
            self._last_poll[duid] = now

        seen = self._path_seen.setdefault(duid, {"dry": 0, "wet": 0})
        layers = (("dry", "_path_dry"), ("wet", "_path_wet"))
        run = self._runs.get(duid)
        if run is None:
            run = self._runs[duid] = covmod.RunTracker()

        # Slice out the new points per layer (handle a path reset) regardless of state.
        new_by_layer: dict[str, list[dict[str, float]]] = {}
        # Computed lazily, at most once per poll, and reused across both layers below —
        # `_sortie_is_new_job` stamps as a side effect, so calling it twice for the SAME
        # sortie-reset event (dry and wet both reset together at every sortie boundary)
        # would make the second call wrongly see "already stamped, not new".
        sortie_wipe: bool | None = None
        for layer, dkey in layers:
            full = device.data.get(dkey) or []
            start = seen.get(layer, 0)
            if tail_only and len(full) < start:
                new_by_layer[layer] = []
                continue
            if len(full) < start:  # path was reset/trimmed -> start this layer over
                start = 0
                # Cross-sortie stitching (docs/27, job-id corrected 2026-07-26): a
                # mid-job sortie restart (robot back from a dock trip, next
                # pool-dispatch batch) must NOT wipe the already-drawn trace — only
                # close the current segment so the next points start a new one. A
                # genuinely NEW job (or no job scope at all — degraded mode / manual
                # per-vacuum start / raw run_job) DOES wipe, same as before docs/27.
                if sortie_wipe is None:
                    sortie_wipe = self._sortie_is_new_job(duid)
                if sortie_wipe:
                    # docs/36: what the run measured follows the SAME verdict as the
                    # trace — a firmware path reset in the middle of a run keeps it.
                    run = self._runs[duid] = covmod.RunTracker()
                    self._run_targets_seen.pop(duid, None)
                run.break_path(layer)
                if layer == "dry":
                    if sortie_wipe:
                        self._dry_path[duid] = []
                    self._dry_path_open[duid] = False
                else:
                    if sortie_wipe:
                        self._wet_path[duid] = []
                    self._wet_path_open[duid] = False
                if sortie_wipe:
                    # Segment indexes are about to be reused by a different
                    # trace — drop the decimation memo with them (1.1.0).
                    self._decim_cache.get(duid, {}).pop(layer, None)
            new_by_layer[layer] = full[start:]
            seen[layer] = len(full)

        cleaning = bool(device.data.get("in_cleaning"))
        transit = bool(device.data.get("transit"))
        vacuuming = bool(device.data.get("vacuuming"))

        # Segmented dry trace (docs/14 §3.9): append the new trajectory points only when
        # the robot is genuinely cleaning AND vacuuming (suction on) — transit / mop-wash
        # / goto driving and mop-only passes must not render (or count) as the dry layer.
        # Gate just closed→open (or first points ever): start a NEW segment so the gap
        # left by the excluded points is never bridged by a straight line. Gate stayed
        # open across this poll (even one with zero new points, e.g. a paused robot):
        # keep extending the current segment.
        gate_open = cleaning and not transit and vacuuming
        was_dry_open = self._dry_path_open.get(duid, False)
        dry_changed = gate_open and bool(new_by_layer["dry"])
        if dry_changed:
            segs = self._dry_path.setdefault(duid, [])
            # `not segs`: the gate can open on a poll that brought no points yet
            # (no segment was started then) — the first points must still get one.
            if not was_dry_open or not segs:
                segs.append([])
            segs[-1].extend(new_by_layer["dry"])
        self._dry_path_open[duid] = gate_open
        # The gate closing (e.g. the session-end poll, cleaning -> not cleaning)
        # touches no NEW points at all, so `dry_changed` alone would miss it —
        # but it must still persist: otherwise a restart landing right after a
        # session ends (before any new sortie) would reload with the segment
        # incorrectly still marked "open" (2026-07-26, path persistence tests).
        dry_open_changed = was_dry_open != gate_open

        # Wet trace (docs/27): no semantic gate needed (see `_wet_path_open` docstring in
        # __init__) — a new segment opens whenever `_wet_path_open` was forced closed by a
        # job/session boundary above; otherwise new points just extend the open segment.
        wet_changed = bool(new_by_layer["wet"])
        if wet_changed:
            wsegs = self._wet_path.setdefault(duid, [])
            if not self._wet_path_open.get(duid):
                wsegs.append([])
            wsegs[-1].extend(new_by_layer["wet"])
            self._wet_path_open[duid] = True

        # Persist the trace (2026-07-26, see `_paths_store`) only when it actually
        # changed this poll — new points appended, an open/closed transition, or
        # a wipe/stitch decision was made — not on every idle poll, to avoid
        # writing to disk every SCAN_INTERVAL forever regardless of whether the
        # vacuum is doing anything.
        if dry_changed or wet_changed or dry_open_changed or sortie_wipe is not None:
            self._delay_save(self._paths_store,
                self._paths_for_save,
                _PATHS_WIPE_SAVE_DELAY_S if sortie_wipe else _PATHS_SAVE_DELAY_S,
            )

        # Coverage (docs/45). `cleaning_gate` = genuinely cleaning this poll; the
        # poll right after it closed is attributed once more, restricted to the
        # active room (see docstring).
        cleaning_gate = cleaning and not transit
        # A task closed on its return edge is learned only once the next map
        # snapshot brought its last seconds (`_maybe_harvest_pending`) — keep
        # attributing that tail, restricted to the room, until then.
        was_gate = self._cov_gate.get(duid, False) or duid in self._harvest_pending
        self._cov_gate[duid] = cleaning_gate
        if not cleaning_gate and not was_gate:
            if new_by_layer["dry"] and cleaning:
                self._tlog(duid, "skip", state=device.data.get("status_state"),
                           pts=len(new_by_layer["dry"]))
            for layer in ("dry", "wet"):
                run.break_path(layer)
            return
        # Not for the tail of a task that already ended: the job may have named
        # the next room and ITS passes by now (docs/58 A8 — a 2-pass room was
        # graded and timed as one pass).
        if cleaning and duid not in self._harvest_pending:
            rep = device.data.get("repeat")
            if not (isinstance(rep, int) and 1 <= rep <= 3):
                rep = self.__dict__.get("_task_repeat", {}).get(duid)
            if isinstance(rep, int) and 1 <= rep <= 3:
                run.passes = rep
            route = (device.data.get("mop_signal") or {}).get("mop_route_name")
            if device.data.get("clean_type") == "wet" and route:
                run.route = str(route).lower()
        geo = self._update_geometry(device)
        if geo is None or not geo.rooms:
            return
        targets = self._run_targets(device)

        def _xy(points: list[dict[str, float]]) -> list[tuple[float, float]]:
            return [
                (float(p["x"]), float(p["y"]))
                for p in points
                if p.get("x") is not None and p.get("y") is not None
            ]

        # A mop carriage that is down while the water is off leaves mop points
        # but no wet floor (S7 MaxV, docs/49 / docs/52 O3): no wet evidence.
        wet_pts = [] if device.data.get("water_off") else new_by_layer["wet"]
        rooms_hit: dict[str, int] = {}
        for p in new_by_layer["dry"]:
            if p.get("x") is not None and p.get("y") is not None:
                nm = geo.room_at(float(p["x"]), float(p["y"])) or "-"
                rooms_hit[nm] = rooms_hit.get(nm, 0) + 1
        self._tlog(
            duid, "feed", state=device.data.get("status_state"),
            targets=sorted(targets) if targets is not None else None,
            item=sorted(self._task_item.get(duid) or ()) or None,
            restrict=not cleaning_gate, pts=rooms_hit or None,
            segs=list(device.data.get("target_segments") or []),
            active=run.active,
        )
        # Field 2026-12-21: a mop that never reaches 85 % of the floor never
        # ended pass 1 — scale "a full pass" to what this robot usually covers.
        run.usual = lambda room, kind, _d=duid: self._usual_floor(_d, room, kind, min_samples=1)
        weights = run.feed(
            geo,
            _xy(new_by_layer["dry"]),
            _xy(wet_pts),
            targets=targets,
            next_room=self._next_room(run, targets, duid),
            vacuuming=vacuuming,
            restrict=not cleaning_gate,
        )
        if not cleaning_gate:
            # The restricted tail poll adds coverage only. Its time delta stays
            # unattributed exactly as before docs/45 — the wall-clock gap may
            # already contain the start of a mop-wash trip.
            for layer in ("dry", "wet"):
                run.break_path(layer)
            return

        if last is None or not fresh:
            return
        delta = (now - last).total_seconds()
        if delta <= 0 or delta > 600:  # ignore restarts / large gaps
            return
        total = sum(weights.values())
        if not total:
            return  # no new cleaning points this poll → no time attributed
        e = self._room_elapsed.setdefault(duid, {})
        for nm, w in weights.items():
            e[nm] = e.get(nm, 0.0) + delta * (w / total)

    def _detect_room_done(self, device: AnyVacDevice) -> None:
        """Fire anyvac_room_done when a vacuum has truly finished and left a room.

        This is the real-time signal the orchestrator's wet robot waits on. We do NOT
        use the raw current room directly (the robot crosses its own room borders
        mid-clean and briefly reports neighbours); a new room must persist over two
        consecutive polls before it is "confirmed", and the previously confirmed room
        is then reported done. The last room is also reported done on return-to-dock.
        """
        duid = device.duid
        cleaning = bool(device.data.get("in_cleaning"))
        raw = device.data.get("vacuum_room_name")

        # Mid-clean transit (mop wash, bin empty, returning, goto): the robot drives
        # through / sits in rooms it is NOT cleaning. Freeze the debounce entirely —
        # neither confirm the room the dock is in, nor report the previous room done
        # (docs/13 A2: this used to break single-room calibration and released the wet
        # robot into rooms the dry robot had not finished).
        if cleaning and device.data.get("transit"):
            return

        if not cleaning:
            prev = self._confirmed_room.get(duid)
            if prev and self._was_cleaning.get(duid):
                # Fire done/stamp only with real cleaning evidence — a confirmed room
                # the robot merely drove through (dock in room) must not release the
                # orchestrator's wet pass nor stamp history.
                self._emit_room_done(device, prev, "docked")
            self._confirmed_room[duid] = None
            self._raw_room[duid] = None
            self._raw_count[duid] = 0
            return

        if raw == self._raw_room.get(duid):
            # docs/47 §1.3: "two consecutive polls" means two map SNAPSHOTS — a
            # second poll on the same snapshot must not confirm the room.
            if self._is_map_fresh(duid):
                self._raw_count[duid] = self._raw_count.get(duid, 0) + 1
        else:
            self._raw_room[duid] = raw
            self._raw_count[duid] = 1

        if raw and self._raw_count[duid] >= 2 and raw != self._confirmed_room.get(duid):
            prev = self._confirmed_room.get(duid)
            run = self._runs.get(duid)
            if prev and run is not None and run.active == prev and self._task_open.get(duid):
                # Still at it as far as the measurement says: the robot only
                # drives through (docs/58 A5 — S8 comes back from a mid-room mop
                # wash through the Kitchen, already "cleaning" again, and the
                # Living room was reported done up to 52 min early).
                return
            self._confirmed_room[duid] = raw
            self._session_confirmed.setdefault(duid, set()).add(raw)
            if prev:
                self._emit_room_done(device, prev, "left")

    def _note_task_end(self, duid: str, prev_state: str | None) -> None:
        """How the open task ends (docs/55 §6): from active cleaning (the robot
        finished it) or from a stop (paused / idle / error — interrupted)."""
        self.__dict__.setdefault("_task_end_state", {})[duid] = prev_state

    def _task_interrupted(self, duid: str) -> bool:
        return self.__dict__.get("_task_end_state", {}).get(duid) in INTERRUPTED_END_STATES

    def _note_task_error(self, device: AnyVacDevice) -> None:
        """The robot stopped on its own error inside a task (docs/55). The room
        it happened in: the confirmed room, else the room the map puts it in,
        else the room the job sent (one room per task)."""
        duid = device.duid
        room = self._confirmed_room.get(duid) or device.data.get("vacuum_room_name")
        if not room:
            sent = sorted(self._task_item.get(duid) or ())
            room = sent[0] if len(sent) == 1 else None
        code = device.data.get("vacuum_error") or "error"
        self.__dict__.setdefault("_task_errors", {}).setdefault(duid, []).append(
            {"code": code, "room": room, "at": dt_util.utcnow().isoformat()}
        )
        _LOGGER.info("AnyVac: %s stopped on an error (%s) in %s", device.name, code, room or "an unknown room")

    def _room_error(self, duid: str, room: str) -> str | None:
        """The error code the robot hit in `room` in this task, if any. An error
        whose room is unknown applies to every room of the task."""
        for err in self.__dict__.get("_task_errors", {}).get(duid) or []:
            if err.get("room") in (room, None):
                return str(err.get("code") or "error")
        return None

    def _floors(self, duid: str, room: str) -> dict[str, int]:
        """The task's floor coverage of `room` per kind (only kinds measured)."""
        run = self._runs.get(duid)
        geo = (self._geo.get(duid) or (None, None, None))[2]
        out: dict[str, int] = {}
        if run is not None and geo is not None:
            for kind in covmod.KINDS:
                res = run.kind_result(geo, room, kind)
                if res is not None:
                    out[kind] = res["floor"]
        return out

    def _usual_floor(self, duid: str, room: str, kind: str, min_samples: int = typicalmod.MIN_SAMPLES) -> float | None:
        """docs/55 §9: the usual floor % of this robot in `room` (median of its
        last finished clean), None while unknown."""
        samples = ((self.__dict__.get("_typical") or {}).get(duid) or {}).get(room, {}).get(kind)
        return typicalmod.usual(samples, min_samples)

    def _floor_reaches(self, duid: str, room: str, floors: dict[str, int], threshold: float) -> bool:
        """Any measured kind at `threshold` % of the robot's usual coverage."""
        return any(
            f >= typicalmod.scaled(threshold, self._usual_floor(duid, room, k))
            for k, f in floors.items()
        )

    def _note_typical(self, duid: str, rows: list[dict[str, Any]]) -> None:
        """docs/55 §9: a room finished without an error, stop or early turn
        adds its floor % to the robot's usual coverage of that room."""
        fired = (self.__dict__.get("_task_rooms_done") or {}).get(duid) or set()
        table = self.__dict__.setdefault("_typical", {})
        changed = False
        for row in rows:
            nm = row.get("room")
            if (not row.get("cleaned") or row.get("incomplete") or row.get("error")
                    or nm not in fired):
                continue
            for kind, floor in self._floors(duid, nm).items():
                if floor < 5:
                    continue
                kinds = table.setdefault(duid, {}).setdefault(nm, {})
                kinds[kind] = typicalmod.add_sample(kinds.get(kind), floor)
                changed = True
        if changed and getattr(self, "_typical_store", None) is not None:
            self._delay_save(self._typical_store, lambda: self._typical, 10)

    def _error_incomplete(self, device: AnyVacDevice, room: str) -> str | None:
        """Why `room` is not finished this task (docs/55), or None:
        the error code when it hit an error and covered less than
        `ERROR_COMPLETE_FLOOR_PCT` of its reachable floor afterwards (or there
        is no geometry to tell); ``stopped_early`` when a vacuum pass (no mop)
        left it under `DRY_INCOMPLETE_FLOOR_PCT` without any error code."""
        duid = device.duid
        floors = self._floors(duid, room)
        code = self._room_error(duid, room)
        # docs/55 §9 (1.80.2): thresholds relative to the robot's usual
        # coverage of the room (a shower tray it never reaches).
        if code is not None:
            if floors and self._floor_reaches(duid, room, floors, ERROR_COMPLETE_FLOOR_PCT):
                return None
            return code
        if self._task_interrupted(duid) and room in (self._task_item.get(duid) or ()):
            # docs/55 §6: the task ended from a stop, the room is not done
            # unless it was covered all but a little anyway.
            if floors and self._floor_reaches(duid, room, floors, ERROR_COMPLETE_FLOOR_PCT):
                return None
            return "interrupted"
        dry = floors.get("dry")
        if (dry is not None and "wet" not in floors
                and dry < typicalmod.scaled(DRY_INCOMPLETE_FLOOR_PCT, self._usual_floor(duid, room, "dry"))):
            return "stopped_early"
        return None

    def _emit_room_done(self, device: AnyVacDevice, room: str, reason: str) -> None:
        """Stamp history + fire ``anyvac_room_done`` for `room` — only with real
        cleaning evidence (a room merely driven through must neither release a
        wet pass nor stamp history), and once per task."""
        duid = device.duid
        fired = self._task_rooms_done.setdefault(duid, set())
        if room in fired:
            return
        kinds = self._evidence_kinds(device, room)
        if not kinds:
            _LOGGER.debug("AnyVac: %s left %s without evidence — no room_done", device.name, room)
            return
        err = self._error_incomplete(device, room)
        if err is not None:
            # docs/55: a room the robot got stuck in (or left mostly undone)
            # is not done — it must neither stamp history nor release the mop.
            _LOGGER.info("AnyVac: %s did not finish %s (%s) — no room_done", device.name, room, err)
            return
        fired.add(room)
        self._stamp_room(device, room)
        self.hass.bus.async_fire(
            f"{DOMAIN}_room_done",
            {
                "vacuum": device.name, "duid": duid, "room": room, "reason": reason,
                "kind": self._kind_of(kinds), "kinds": list(kinds),
            },
        )

    def _track_and_emit(self, device: AnyVacDevice) -> None:
        """Fire the clean lifecycle events and drive the per-task accumulators.

        A TASK is one command the robot runs to its end (docs/52 §9.3): in a
        room-by-room job one room, in a clean started from the app or a batch
        dispatch all its rooms. The robot chains tasks without ever dropping
        ``in_cleaning`` (the next room is sent on its way home), so the end of
        a task is the edge into ``returning_home`` (not the firmware's low
        battery trip) or the fall of ``in_cleaning``, whichever comes first.

        * ``anyvac_clean_finished`` — one per task, with what it cleaned
          (``rooms_result``). The job runner reads its items' results from it.
        * ``anyvac_clean_started`` — once per run (the first task of a job).
        * ``anyvac_run_finished`` — without a job: when the robot is done (its
          ``in_cleaning`` falls). In a job the runner fires it per vacuum once
          its queue is done (docs/52 R6).

        Learning (calibration, completion %) happens at every task end: one
        task is one clean measurement, never a mix of two (docs/52 O3).
        """
        duid = device.duid
        cleaning = bool(device.data.get("in_cleaning"))
        was = self._was_cleaning.get(duid, False)
        state = device.data.get("status_state")
        self._state_log(duid).note(dt_util.utcnow(), state)
        # First poll since the start, already cleaning and well on its way: a
        # restart in the middle of a task (docs/58 A7) — see
        # `RunTracker.partial`. A task that only just began is measured.
        mid_task = (
            duid not in self._prev_state and cleaning and state in ACTIVE_CLEAN_STATES
            and _path_mm(device.data.get("_path_dry") or []) > MID_TASK_PATH_MM
        )
        prev_state = self._prev_state.get(duid)
        self._prev_state[duid] = state
        if state == "error" and prev_state != "error" and self._task_open.get(duid):
            self._note_task_error(device)
        mid_wash = self.__dict__.setdefault("_mid_wash", {})
        if cleaning and not was:
            # RUN vs SORTIE (docs/36): a later sortie of the same job (the robot
            # docked to wash, then got its next room) keeps the drawn trace;
            # a new job or a manual start wipes it.
            new_run = self._sortie_is_new_job(duid)
            self._path_seen[duid] = {"dry": 0, "wet": 0}
            run = self._runs.get(duid)
            if run is not None:
                run.break_path("dry")
                run.break_path("wet")
            self._task_last.pop(duid, None)
            if new_run:
                self._session_clean_type.pop(duid, None)
                self._signal_candidate.pop(duid, None)
                self._dry_path[duid] = []
                self._wet_path[duid] = []
                self._decim_cache.pop(duid, None)  # see `_decimate_segments` (1.1.0)
                # Persist the wipe right away (2026-07-26) — a poll without the
                # new session's first points must not leave the old trace on disk.
                self._delay_save(self._paths_store,
                    self._paths_for_save, _PATHS_WIPE_SAVE_DELAY_S
                )
                ct_start, ct_src = self.resolve_run_kind(duid)
                if ct_start is None:
                    ct_start = device.data.get("clean_type")
                    ct_src = "signal" if ct_start else None
                self.hass.bus.async_fire(
                    f"{DOMAIN}_clean_started",
                    {
                        "vacuum": device.name, "duid": duid,
                        "clean_type": ct_start, "clean_type_source": ct_src,
                    },
                )
                if self.hass is not None and getattr(self.hass, "async_create_task", None):
                    # The app's room order, for a multi-room clean started outside
                    # AnyVac (`_next_room`, docs/52 O1). Best-effort.
                    try:
                        self.hass.async_create_task(self.async_refresh_app_sequence(duid))
                    except Exception:  # noqa: BLE001 - test doubles without a loop
                        pass
            self._begin_task(device)
            self._runs[duid].partial = mid_task
            self._dry_path_open[duid] = False
            self._wet_path_open[duid] = False
        elif cleaning and not self._task_open.get(duid) and state in ACTIVE_CLEAN_STATES:
            # The next task, accepted on the way home (docs/52 §2.8): no
            # `in_cleaning` edge, the robot just starts cleaning again.
            self._begin_task(device)
        if cleaning:
            room = device.data.get("vacuum_room_name")
            if room and self._task_open.get(duid):
                self._session_rooms.setdefault(duid, set()).add(room)
            self._capture_signal(device)
            battery = device.data.get("battery")
            if state in ACTIVE_CLEAN_STATES and mid_wash.pop(duid, None):
                _LOGGER.info("AnyVac: %s resumed its task after the mop wash", device.name)
            if (
                self._task_open.get(duid)
                and state == "returning_home"
                and prev_state != "returning_home"
                and not (isinstance(battery, (int, float)) and battery <= LOW_BATTERY_RETURN_PCT)
            ):
                if self._mid_wash_expected(device):
                    mid_wash[duid] = True
                    _LOGGER.info(
                        "AnyVac: %s turns home at %.1f min of mopping (wash every %s min) "
                        "— a mid-task wash, the task stays open",
                        device.name, device.data.get("mop_min_since_wash") or 0,
                        (device.data.get("dock_status") or {}).get("wash_interval_min"),
                    )
                else:
                    self._note_task_end(duid, prev_state)
                    self._close_task(device)
        elif was:
            mid_wash.pop(duid, None)
            if self._task_open.get(duid):
                self._note_task_end(duid, prev_state)
                self._close_task(device)
            if duid not in self._job_rooms:
                event = self._task_last.pop(duid, None)
                if event is not None:
                    self.hass.bus.async_fire(f"{DOMAIN}_run_finished", event)
        self._was_cleaning[duid] = cleaning

    def _mid_wash_expected(self, device: AnyVacDevice) -> bool:
        """Is this turn home the firmware's own mop wash in the middle of the
        task? Only for a by-time wash interval (the dirt-sensing mode gives no
        signal) and a mop that has mopped up to the interval."""
        data = device.data
        dock = data.get("dock_status") or {}
        interval = dock.get("wash_interval_min")
        if not isinstance(interval, (int, float)) or interval <= 0:
            return False
        if dock.get("smart_wash_enabled") is not False:
            return False
        if not data.get("mop_dirty"):
            return False
        mins = data.get("mop_min_since_wash")
        return isinstance(mins, (int, float)) and mins >= interval - MID_WASH_SLACK_MIN

    def _begin_task(self, device: AnyVacDevice) -> None:
        duid = device.duid
        self._tlog(duid, "begin", state=device.data.get("status_state"),
                   item=sorted(self._task_item.get(duid) or ()) or None)
        if duid in self._harvest_pending:
            # The next room came before the next map: learn the last one now,
            # before its measurement is reset.
            self._harvest_now(device)
        self._task_open[duid] = True
        self._task_rooms_done[duid] = set()
        self.__dict__.setdefault("_task_errors", {})[duid] = []
        self.__dict__.setdefault("_task_end_state", {}).pop(duid, None)
        now = dt_util.utcnow()
        self._session_start[duid] = now
        self.__dict__.setdefault("_task_t0", {})[duid] = (
            self._state_log(duid).active_since(now, ACTIVE_CLEAN_STATES) or now
        )
        self._session_rooms[duid] = set()
        self._session_confirmed[duid] = set()
        self._room_elapsed[duid] = {}
        self._runs[duid] = covmod.RunTracker()
        self._run_targets_seen.pop(duid, None)

    def _close_task(self, device: AnyVacDevice) -> None:
        """End of one task: last seconds of cleaning, the last room's
        ``room_done``, the task's room results, learning, ``clean_finished``."""
        duid = device.duid
        self._tlog(duid, "close", state=device.data.get("status_state"),
                   item=sorted(self._task_item.get(duid) or ()) or None,
                   activated=list((self._runs.get(duid) or covmod.RunTracker()).activated))
        # The last seconds of cleaning arrive with this very poll (the firmware
        # refreshes the map on the state change) — attribute them BEFORE the
        # harvest reads the run (docs/45 §1.2).
        self._attribute_points(device, tail_only=True)
        # The room the robot was in is finished now. Reported here because
        # `_detect_room_done` only sees the robot leave it once `in_cleaning`
        # falls, which a chained task never does.
        # A short room may never get confirmed (two snapshots): the room the
        # job sent counts too.
        for room in [self._confirmed_room.get(duid), *sorted(self._task_item.get(duid) or ())]:
            if room:
                self._emit_room_done(device, room, "task_end")
        self._confirmed_room[duid] = None
        self._raw_room[duid] = None
        self._raw_count[duid] = 0
        # A task the job sent is a job task even if the job scope is missing
        # (field 2026-12-10, after a restart: the Kitchen task came out again
        # as a run of its own once the job had ended).
        in_job = duid in self._job_rooms or bool(self._task_item.get(duid))
        event = self._run_event(device)
        event["rooms_result"] = self._task_result(device)
        self._note_typical(duid, event["rooms_result"])
        errors = list(self.__dict__.get("_task_errors", {}).get(duid) or [])
        if errors:
            event["errors"] = errors
        event["battery"] = device.data.get("battery")
        event["water_shortage"] = bool((device.data.get("dock_status") or {}).get("water_shortage_status"))
        task = self._task_minutes(duid)
        if task is not None:
            for row in event["rooms_result"]:
                if row["room"] == task["room"]:
                    row["active_min"] = round(task["minutes"], 1)
                    if row.get("incomplete") or not row.get("cleaned"):
                        task = None  # not a finished room: nothing to learn
                        break
        self._task_open[duid] = False
        self._task_item.pop(duid, None)
        self.hass.bus.async_fire(f"{DOMAIN}_clean_finished", event)
        # Learning waits for the next map snapshot when the robot only turned
        # home: S7 MaxV's map with the room's last seconds came after the
        # state change (field 2026-11-25, Bathroom read 71 %). A robot that
        # already stopped (`in_cleaning` fell) is learned now.
        self._harvest_pending[duid] = {
            "at": dt_util.utcnow(), "polls": 0, "event": event,
            "job": in_job, "task": task,
        }
        if not device.data.get("in_cleaning"):
            self._harvest_now(device)

    def _maybe_harvest_pending(self, device: AnyVacDevice) -> None:
        """Learn a closed task once a later map snapshot arrived, the robot
        stopped, or a minute passed — whichever is first."""
        pend = self._harvest_pending.get(device.duid)
        if pend is None:
            return
        pend["polls"] += 1
        age = (dt_util.utcnow() - pend["at"]).total_seconds()
        if (
            (pend["polls"] >= 2 and self._is_map_fresh(device.duid))
            or not device.data.get("in_cleaning")
            or age >= 60
        ):
            self._harvest_now(device)

    def _harvest_now(self, device: AnyVacDevice) -> None:
        duid = device.duid
        pend = self._harvest_pending.pop(duid, None) or {}
        event = pend.get("event") or self._run_event(device)
        calibrated = self._harvest_run(device, pend.get("task"))
        if calibrated:
            event["calibrated"] = calibrated
        # A job task stays a job task: its harvest can come after the job
        # ended (the robot chained on into a task of its own) — re-firing it as
        # a run without a job doubled `run_finished` (field 2026-12-10).
        in_job = pend["job"] if "job" in pend else duid in self._job_rooms
        if not in_job:
            if device.data.get("in_cleaning"):
                self._task_last[duid] = event  # `run_finished` once it docks
            else:
                self.hass.bus.async_fire(f"{DOMAIN}_run_finished", event)

    def _task_result(self, device: AnyVacDevice) -> list[dict[str, Any]]:
        """What the task did per room (docs/52 §5b): read before the harvest
        resets the run. ``cleaned`` = really cleaned, not driven through."""
        duid = device.duid
        run = self._runs.get(duid) or covmod.RunTracker()
        geo = (self._geo.get(duid) or (None, None, None))[2]
        elapsed = self._room_elapsed.get(duid) or {}
        rooms = set(self._task_item.get(duid) or ()) | set(run.activated)
        out: list[dict[str, Any]] = []
        for nm in sorted(rooms):
            row: dict[str, Any] = {
                "room": nm,
                "cleaned": nm in run.activated,
                "active_min": round((elapsed.get(nm) or 0.0) / 60, 1),
                "passes": run.passes,
            }
            err = self._room_error(duid, nm)
            if err is not None:
                row["error"] = err
            why = self._error_incomplete(device, nm) if nm in run.activated else None
            if why is not None:
                row["incomplete"] = True
                if why == "stopped_early":
                    row["stopped_early"] = True
                elif why == "interrupted":
                    row["interrupted"] = True
            for kind in covmod.KINDS:
                res = run.kind_result(geo, nm, kind) if geo is not None else None
                if res is not None and res["floor"] >= 5:
                    row[kind] = 100 if res["pct"] >= 90 else res["pct"]
            out.append(row)
        return out

    # -- docs/49: what KIND of run was it? ----------------------------------------
    # One rule: EVIDENCE decides (the run's real dry/wet footprint); until evidence
    # exists the job's PLAN says what it ordered; the mode KNOB comes last, and only
    # the value captured during active cleaning (`_capture_signal`). The knob read at
    # the finish poll is never used — the S7 MaxV firmware resets the water mode in
    # the very state update that starts `returning_home`.

    @staticmethod
    def _kind_of(kinds: Any) -> str | None:
        """{"dry"} → "dry", {"wet"} → "wet", both → "both", nothing → None."""
        ks = {k for k in kinds if k in covmod.KINDS}
        if len(ks) == len(covmod.KINDS):
            return "both"
        return next(iter(ks)) if ks else None

    @staticmethod
    def _kinds_list(kind: str | None) -> list[str]:
        if kind == "both":
            return list(covmod.KINDS)
        return [kind] if kind in covmod.KINDS else []

    def _run_evidence(self, duid: str) -> dict[str, list[str]]:
        """{room: [kinds]} the running run has real footprint evidence for (lenient
        5 % floor, rooms the run actually cleaned — `RunTracker.activated`)."""
        run = self._runs.get(duid)
        if run is None:
            return {}
        geo = (self._geo.get(duid) or (None, None, None))[2]
        out: dict[str, list[str]] = {}
        for nm in run.activated:
            ks = [k for k in covmod.KINDS if run.floor_fraction(geo, nm, k) >= 0.05]
            if ks:
                out[nm] = ks
        return out

    def _plan_kinds(self, duid: str) -> set[str]:
        """Kinds the registered job ordered of this robot (open passes first)."""
        st = self._job_state
        if not st:
            return set()
        q = (st.get("queues") or {}).get(duid) or {}
        rows = [r for r in q.get("items") or [] if r.get("kind") in covmod.KINDS]
        cur = [r for r in rows if r.get("state") in ("sent", "active")]
        open_rows = cur or [r for r in rows if r.get("state") == "queued"]
        return {r["kind"] for r in (open_rows or rows)}

    def resolve_run_kind(self, duid: str) -> tuple[str | None, str | None]:
        """``(kind, source)`` of this vacuum's current run: kind ∈ dry | wet | both |
        None, source ∈ evidence | plan | signal | None."""
        kinds = {k for ks in self._run_evidence(duid).values() for k in ks}
        if kinds:
            return self._kind_of(kinds), "evidence"
        plan = self._plan_kinds(duid)
        if len(plan) == 1:
            return next(iter(plan)), "plan"
        sig = self._session_clean_type.get(duid)
        if sig in covmod.KINDS:
            return sig, "signal"
        return None, None

    def _capture_signal(self, device: AnyVacDevice) -> None:
        """Remember the mode knob — only during active, non-transit cleaning, the
        FIRST value that holds for two consecutive polls, independent of whether a
        room name is known. No "last value wins": the end-of-clean reset would win."""
        duid = device.duid
        if duid in self._session_clean_type:
            return
        d = device.data
        if (
            not d.get("in_cleaning")
            or d.get("transit")
            or d.get("status_state") not in ACTIVE_CLEAN_STATES
        ):
            self._signal_candidate.pop(duid, None)
            return
        sig = d.get("clean_type")
        if sig not in covmod.KINDS:
            return
        if self._signal_candidate.get(duid) == sig:
            self._session_clean_type[duid] = sig
            self._signal_candidate.pop(duid, None)
        else:
            self._signal_candidate[duid] = sig

    def _last_run_for_save(self) -> dict[str, Any]:
        return {duid: dict(rec) for duid, rec in self._last_run.items()}

    def _run_event(self, device: AnyVacDevice) -> dict[str, Any]:
        """The shared payload of ``clean_finished`` / ``run_finished``."""
        duid = device.duid
        started = self._session_start.get(duid)
        duration_min = round((dt_util.utcnow() - started).total_seconds() / 60) if started else None
        kind, source = self.resolve_run_kind(duid)
        return {
            "vacuum": device.name,
            "duid": duid,
            # docs/49: `both` is possible now (a combined pass leaves both footprints).
            "clean_type": kind,
            "clean_type_source": source,
            "kinds": self._kinds_list(kind),
            "rooms_kinds": self._run_evidence(duid),
            "rooms": sorted(self._session_rooms.get(duid, set())),
            "duration_min": duration_min,
        }

    def _harvest_run(
        self, device: AnyVacDevice, task: dict[str, Any] | None = None
    ) -> dict[str, dict[str, Any]]:
        """Close a finished RUN: calibrate, persist the per-room completion % (docs/45),
        clear the one-shot UI state and reset the per-run accumulators.

        Split out of `_track_and_emit` in docs/36 because it no longer runs on every
        ``in_cleaning`` falling edge — a job dispatched in batches docks between them,
        and harvesting each batch as if it were a whole clean is what made a room's %
        read 60 % after the first batch and then drag its baseline down to the size of
        that batch. Returns the ``calibrated`` payload (empty when nothing was learned).
        """
        duid = device.duid
        rooms = sorted(self._session_rooms.get(duid, set()))
        duration_min = self._run_event(device)["duration_min"]
        ct, ct_source = self.resolve_run_kind(duid)
        # Continuous calibration (docs/16 §4): EVERY room the run finished is a
        # sample — a single-room clean is just the trivial case. Which rooms were
        # really cleaned (not driven through) and how complete they are comes from
        # the run's `RunTracker` (docs/45); the point-weighted active time already
        # excludes pauses, transit and mop washes.
        # Which KIND(S) a room calibrates is decided by EVIDENCE (its dry/wet
        # footprint), never by the water-mode signal — an S7 dry pass once reported
        # clean_type=wet and poisoned the wet estimate table. Wet coverage only
        # exists while the mop is physically down; dry only while suction is on.
        # A combined pass rightfully learns the same minutes into BOTH tables.
        run = self._runs.get(duid) or covmod.RunTracker()
        geo = (self._geo.get(duid) or (None, None, None))[2]
        calibrated: dict[str, dict[str, Any]] = {}
        calib_rooms: dict[str, dict[str, Any]] = {}
        # Persistent per-room completion (docs/45 §2.4). Only rooms the run really
        # cleaned (`run.activated`) — a room merely driven through never gets a
        # number. A room the robot left for the next target is finished (100); the
        # room the run ended in reads its measured completion, snapped to 100 from
        # 90 up (the firmware ended the run inside it, the tail is measurement noise).
        completion: dict[str, dict[str, int]] = {}
        coverage_changed = False
        for nm in ([] if run.partial else run.activated):
            for kind in covmod.KINDS:
                res = run.kind_result(geo, nm, kind)
                if res is None or res["floor"] < 5:
                    continue
                pct = 100 if res["pct"] >= 90 else res["pct"]
                completion.setdefault(nm, {})[kind] = pct
                rec = self._room_coverage.setdefault(nm, {})
                if rec.get(kind) != pct or rec.get(f"{kind}_floor") != res["floor"]:
                    rec[kind] = pct
                    rec[f"{kind}_floor"] = res["floor"]
                    coverage_changed = True
        passes = max(1, int(run.passes or 1))
        elapsed = dict(self._room_elapsed.get(duid) or {})
        # docs/59: a one-room task is timed as a whole (`_task_minutes`), and
        # its end is the robot's own word that the room is done — no floor %
        # needed (S8 never covers more than ~83 % of the Living room floor, so
        # its real 55 min were refused and the first 15 min leg was learned).
        whole = task["room"] if task else None
        if whole is not None:
            elapsed[whole] = task["minutes"] * 60
        for nm, sec in sorted(elapsed.items()):
            active_min = round(sec / 60)
            # Estimates are learned PER PASS (docs/52 §5a): a room cleaned twice
            # takes about twice as long, and the planner multiplies by the
            # item's `repeat` (field: S8 Living room on 2 passes read half).
            per_pass = sec / 60 / passes
            room_rec: dict[str, Any] = {"active_min": active_min}
            for kind in covmod.KINDS:
                res = run.kind_result(geo, nm, kind)
                pct = (completion.get(nm) or {}).get(kind)
                krec: dict[str, Any] = {
                    "completion": pct,
                    "floor": res["floor"] if res else None,
                    "passes": run.passes,
                }
                if run.partial:
                    krec["accepted"], krec["reason"] = False, "started before a restart"
                elif res is None or res["floor"] < 5:
                    krec["accepted"], krec["reason"] = False, "no evidence of this kind"
                elif nm not in run.activated:
                    krec["accepted"], krec["reason"] = False, "not cleaned (transit only)"
                elif nm != whole and (pct is None or pct < 100):
                    krec["accepted"], krec["reason"] = False, f"completion {pct}% < 100%"
                elif not (1 <= sec / 60 <= 300):
                    krec["accepted"], krec["reason"] = False, "active time out of 1-300 min range"
                else:
                    learn = self._learn_task_time if nm == whole else self._learn_estimate
                    before, after = learn(duid, nm, kind, per_pass)
                    if after is not None and kind == "wet" and run.route:
                        # Per mop route too: deep+ is far slower than standard.
                        learn(duid, nm, f"wet@{run.route}", per_pass)
                    if after is not None:
                        krec["accepted"], krec["reason"] = True, "ok"
                        krec["before"], krec["after"] = before, after
                        calibrated.setdefault(nm, {})[kind] = {"before": before, "after": after}
                    else:
                        krec["accepted"], krec["reason"] = False, "rejected by learner"
                room_rec[kind] = krec
            calib_rooms[nm] = room_rec
        if coverage_changed:
            self._delay_save(self._cov_pct_store, lambda: self._room_coverage, 5)
        if not run.partial:
            self._record_reach(device, run, geo)
        self._last_calib[duid] = {
            "at": dt_util.utcnow().isoformat(timespec="seconds"),
            "clean_type": ct,
            "clean_type_source": ct_source,
            "duration_min": duration_min,
            "passes": run.passes,
            "cleaned_rooms": list(run.activated),
            "finished_rooms": list(run.done),
            "ignored_mm": {k: round(v) for k, v in run.ignored.items()},
            "accepted": sorted(calibrated),
            "rooms": calib_rooms,
        }
        # Auto-clear the finished rooms from the shared card-level selection —
        # this replaces the card's old client-side selection clearing (docs/14 §3.11;
        # room keys == integration room names by convention).
        if rooms and self._selected_rooms & set(rooms):
            self._selected_rooms -= set(rooms)
            self._delay_save(self._sel_store, lambda: sorted(self._selected_rooms), 2)
        # Pins are one-shot user overrides — clear them with the finished rooms
        # (docs/18 §7e), same lifecycle as the selection auto-clear above.
        # Per-kind since 2026-07-25: this session's evidence-based `ct` is a
        # single "dry" or "wet" (never both — one physical robot session is
        # one pass), so only the pass that actually just ran is cleared,
        # leaving the other pass's pin (e.g. a still-pending wet pin while
        # the dry robot finishes first in a "both" job) untouched. `ct`
        # unknown (no settings signal captured) falls back to clearing the
        # whole room, same as the old flat-pin behavior.
        if rooms and any(r in self._room_pins for r in rooms):
            pins_changed = False
            for r in rooms:
                kinds = self._room_pins.get(r)
                if not kinds:
                    continue
                if ct in ("dry", "wet", "both"):
                    for k in self._kinds_list(ct):
                        if kinds.pop(k, None) is not None:
                            pins_changed = True
                    if not kinds:
                        self._room_pins.pop(r, None)
                else:
                    self._room_pins.pop(r, None)
                    pins_changed = True
            if pins_changed:
                self._delay_save(self._pins_store, lambda: dict(self._room_pins), 2)
        self._session_rooms[duid] = set()
        # Clear the live per-room session accumulators NOW (calibration + baseline
        # learning above already consumed them). Without this, rooms_progress kept
        # showing residual transit percentages (e.g. "Kitchen 9 %" from the drive
        # home through it) until the NEXT session started — stale gauges on the card.
        self._room_elapsed[duid] = {}
        self._runs[duid] = covmod.RunTracker()
        self._run_targets_seen.pop(duid, None)
        self._session_confirmed[duid] = set()
        self._session_clean_type.pop(duid, None)
        self._signal_candidate.pop(duid, None)
        if ct is not None or rooms:
            self._last_run[duid] = {
                "kind": ct,
                "source": ct_source,
                "finished_at": dt_util.utcnow().isoformat(timespec="seconds"),
                "rooms": rooms,
            }
            self._delay_save(self._last_run_store, self._last_run_for_save, 2)
        return calibrated

    async def _async_setup(self) -> None:
        """Load persisted per-room clean history before the first refresh."""
        lu_store = getattr(self, "_live_unsupported_store", None)
        lu = await lu_store.async_load() if lu_store else None
        if isinstance(lu, dict):
            self._load_live_unsupported(lu)
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self._history = {k: dict(v) for k, v in stored.items() if isinstance(v, dict)}
        sel = await self._sel_store.async_load()
        if isinstance(sel, list):
            self._selected_rooms = {str(r) for r in sel}
        bat_store = getattr(self, "_battery_store", None)
        bat = await bat_store.async_load() if bat_store else None
        if isinstance(bat, dict):
            open_segs = bat.get("__open") if isinstance(bat.get("__open"), dict) else {}
            self._battery_learned = {
                str(d): dict(v) for d, v in bat.items() if isinstance(v, dict) and d != "__open"
            }
            if any([batterymod.reclassify(v) for v in self._battery_learned.values()]):
                self._delay_save(self._battery_store, self._battery_payload, 5)
            # docs/54 B4: the samples kept since 1.65.0 give the starting state.
            if any([batterymod.update_baselines(v) for v in self._battery_learned.values()]):
                self._delay_save(self._battery_store, self._battery_payload, 5)
            for d, raw in open_segs.items():
                seg = batterymod.seg_from_dict(raw)
                if seg is not None:
                    self.__dict__.setdefault("_bat_seg", {})[str(d)] = seg
        wa_store = getattr(self, "_wash_store", None)
        wa = await wa_store.async_load() if wa_store else None
        if isinstance(wa, dict):
            self._wash_learned = {
                str(d): {str(k): float(v) for k, v in row.items() if isinstance(v, (int, float))}
                for d, row in wa.items() if isinstance(row, dict)
            }
        ty_store = getattr(self, "_typical_store", None)
        ty = await ty_store.async_load() if ty_store else None
        self._typical = typicalmod.clean_payload(ty)
        tr_store = getattr(self, "_transit_store", None)
        tr = await tr_store.async_load() if tr_store else None
        if isinstance(tr, dict):
            # Samples per pair (1.65.3); before, one averaged value per pair —
            # it becomes the first sample.
            def _samples(v: Any) -> list[float]:
                if isinstance(v, (int, float)):
                    return [float(v)]
                if isinstance(v, list):
                    return [float(x) for x in v if isinstance(x, (int, float))][-transitmod.SAMPLES_KEPT:]
                return []

            self._transit_samples = {
                str(d): {str(a): {str(b): s for b, v in row.items() if (s := _samples(v))}
                         for a, row in rows.items() if isinstance(row, dict)}
                for d, rows in tr.items() if isinstance(rows, dict)
            }
            self._transit_learned = {
                d: {a: {b: transitmod.low_median(s) for b, s in row.items()} for a, row in rows.items()}
                for d, rows in self._transit_samples.items()
            }
        sp_store = getattr(self, "_sp_store", None)  # absent in __new__-built test doubles
        self._service_points = _parse_service_points(await sp_store.async_load() if sp_store else None)
        zone_store = getattr(self, "_zone_store", None)
        self._saved_zones = zonesmod.parse(await zone_store.async_load() if zone_store else None)
        rules_store = getattr(self, "_rules_store", None)
        self._room_rules = rulesmod.parse(await rules_store.async_load() if rules_store else None)
        self._watch_rule_entities()
        pins = await self._pins_store.async_load()
        if isinstance(pins, dict):
            # Per-kind format (2026-07-25+): {room: {"dry"/"wet": vacuum}}. A
            # pre-migration flat {room: vacuum} entry carries no kind info to
            # migrate onto — dropped rather than guessed, equivalent to a
            # one-time reset to automatic assignment for any room pinned at
            # the moment of upgrade (consistent with the pin's existing
            # self-healing/one-shot lifecycle, docs/18 §7e).
            migrated: dict[str, dict[str, str]] = {}
            for k, v in pins.items():
                if not isinstance(v, dict):
                    continue
                kinds = {
                    kk: str(vv) for kk, vv in v.items() if kk in ("dry", "wet") and vv
                }
                if kinds:
                    migrated[str(k)] = kinds
            self._room_pins = migrated
        roles_store = getattr(self, "_roles_store", None)  # absent in __new__-built test doubles
        roles = await roles_store.async_load() if roles_store else None
        if isinstance(roles, dict):
            self._vacuum_roles = {
                str(d): str(r) for d, r in roles.items() if str(r) in rolesmod.ROLES
            }
        presets_store = getattr(self, "_presets_store", None)
        stored = await presets_store.async_load() if presets_store else None
        if isinstance(stored, dict):
            self._presets = {}
            for d, entry in stored.items():
                try:
                    clean = presetsmod.normalize((entry or {}).get("presets") or [])
                except (ValueError, TypeError, AttributeError):
                    _LOGGER.warning("AnyVac: dropped unreadable presets of %s", d)
                    continue
                act = presetsmod.active(clean, (entry or {}).get("active"))
                self._presets[str(d)] = {"presets": clean, "active": act["id"] if act else None}
        lay = await self._layers_store.async_load()
        if isinstance(lay, dict):
            self._view_layers = {
                "dry": bool(lay.get("dry", True)),
                "wet": bool(lay.get("wet", False)),
            }
        seats = await self._seats_store.async_load()
        if isinstance(seats, dict):
            loaded: dict[str, dict[str, Any]] = {}
            for src, entry in seats.items():
                if not isinstance(entry, dict):
                    continue
                vacs: dict[str, dict[str, Any]] = {}
                vacs_raw = entry.get("vacuums")
                if isinstance(vacs_raw, dict):
                    for ent, v in vacs_raw.items():
                        # BREAKING (integration 1.12.0, docs/42): the
                        # per-vacuum shape is now {"map": {...}, "appearance":
                        # {...}}, both independently optional. A stored entry
                        # that isn't a dict, or is still the pre-1.12.0 flat
                        # `{rotation,...}` shape (no "map"/"appearance" keys
                        # at all), is silently discarded — no migration, same
                        # defensive-load posture as every other malformed
                        # shape here.
                        if not isinstance(v, dict):
                            continue
                        vac_entry: dict[str, Any] = {}
                        m = v.get("map")
                        if isinstance(m, dict):
                            try:
                                rotation = float(m["rotation"])
                                scale = float(m["scale"])
                                offset_x = float(m["offset_x"])
                                offset_y = float(m["offset_y"])
                            except (KeyError, TypeError, ValueError):
                                rotation = scale = offset_x = offset_y = None  # type: ignore[assignment]
                            if (
                                rotation is not None
                                and math.isfinite(rotation)
                                and math.isfinite(offset_x)
                                and math.isfinite(offset_y)
                                and math.isfinite(scale)
                                and scale > 0
                            ):
                                parsed: dict[str, float] = {
                                    "rotation": rotation,
                                    "scale": scale,
                                    "offset_x": offset_x,
                                    "offset_y": offset_y,
                                }
                                scale_y_raw = m.get("scale_y")
                                if scale_y_raw is not None:
                                    try:
                                        scale_y = float(scale_y_raw)
                                    except (TypeError, ValueError):
                                        scale_y = None
                                    if scale_y is not None and math.isfinite(scale_y) and scale_y > 0:
                                        parsed["scale_y"] = scale_y
                                vac_entry["map"] = parsed
                        appearance_raw = v.get("appearance")
                        if isinstance(appearance_raw, dict):
                            parsed_appearance = _parse_stored_appearance(appearance_raw)
                            if parsed_appearance:
                                vac_entry["appearance"] = parsed_appearance
                        # docs/42 §4.4 (fáze K): "rooms" added alongside
                        # "map"/"appearance" above — same defensive-load
                        # posture, per-room_key re-validation via
                        # `_parse_stored_rooms`.
                        rooms_raw = v.get("rooms")
                        if isinstance(rooms_raw, dict):
                            parsed_rooms = _parse_stored_rooms(rooms_raw)
                            if parsed_rooms:
                                vac_entry["rooms"] = parsed_rooms
                        if vac_entry:
                            vacs[str(ent)] = vac_entry
                image_base = entry.get("image_base")
                if not isinstance(image_base, dict):
                    image_base = None
                # docs/42 §4.4 (fáze K): card-level "rooms" — sibling of
                # "image_base" on the entry itself, NOT nested under
                # "vacuums". Same defensive re-validation as the per-vacuum
                # one above.
                card_rooms_raw = entry.get("rooms")
                card_rooms = (
                    _parse_stored_rooms(card_rooms_raw)
                    if isinstance(card_rooms_raw, dict)
                    else {}
                )
                # docs/42 §3.3/§9 (fáze I addendum) — card-level "room_style",
                # same sibling-of-"image_base" posture as "rooms" above.
                room_style_raw = entry.get("room_style")
                room_style = (
                    _parse_stored_room_style(room_style_raw)
                    if isinstance(room_style_raw, dict)
                    else {}
                )
                if vacs or image_base or card_rooms or room_style:
                    updated = entry.get("updated")
                    loaded[str(src)] = {
                        "vacuums": vacs,
                        "image_base": image_base,
                        **({"rooms": card_rooms} if card_rooms else {}),
                        **({"room_style": room_style} if room_style else {}),
                        "updated": updated if isinstance(updated, str) else None,
                    }
            self._floorplan_seats = loaded
        # docs/45: the learned coverage baselines and the old coverage-% table
        # (different meaning — "like last time", not "work done") are gone; drop
        # their files once instead of leaving orphans in .storage.
        for legacy in (self._cov_store, self._cov_legacy_pct_store):
            try:
                await legacy.async_remove()
            except Exception as err:  # noqa: BLE001 - housekeeping only
                _LOGGER.debug("AnyVac: removing a legacy store failed: %s", err)
        last_run = await self._last_run_store.async_load()
        if isinstance(last_run, dict):
            self._last_run = {
                duid: dict(rec) for duid, rec in last_run.items() if isinstance(rec, dict)
            }
        reach_store = self.__dict__.get("_reach_store")  # absent in partial test coordinators
        reach_raw = await reach_store.async_load() if reach_store is not None else None
        if isinstance(reach_raw, dict):
            self._reach_masks = {
                duid: {nm: dict(rec) for nm, rec in rooms.items() if isinstance(rec, dict)}
                for duid, rooms in reach_raw.items()
                if isinstance(rooms, dict)
            }
        cov_pct = await self._cov_pct_store.async_load()
        if isinstance(cov_pct, dict):
            self._room_coverage = {
                room: {
                    k: int(v)
                    for k, v in kinds.items()
                    if k in ("dry", "wet", "dry_floor", "wet_floor") and isinstance(v, (int, float))
                }
                for room, kinds in cov_pct.items()
                if isinstance(kinds, dict)
            }
        est = await self._est_store.async_load()
        if isinstance(est, dict):
            loaded: dict[str, dict[str, dict[str, float]]] = {}
            per_pass = est.get("__format") == 2
            legacy_saved = {tuple(x) for x in est.get("__legacy") or [] if isinstance(x, list) and len(x) == 3}
            for duid, rooms in est.items():
                if str(duid).startswith("__") or not isinstance(rooms, dict):
                    continue
                for room, kinds in rooms.items():
                    if not isinstance(kinds, dict):
                        continue
                    vals = {k: float(v) for k, v in kinds.items() if isinstance(v, (int, float))}
                    if vals:
                        loaded.setdefault(duid, {})[room] = vals
                        for k in vals:
                            if not per_pass or (duid, room, k) in legacy_saved:
                                self._est_legacy.add((duid, room, k))
            self._estimates = loaded
            self._est_samples = roomtimemod.clean_payload(est.get("__samples"))
            stats = est.get("__stats")
            if isinstance(stats, dict):
                self._est_stats = {
                    str(d): {
                        str(rm): {str(k): dict(v) for k, v in kinds.items() if isinstance(v, dict)}
                        for rm, kinds in rooms.items() if isinstance(kinds, dict)
                    }
                    for d, rooms in stats.items() if isinstance(rooms, dict)
                }
        paths = await self._paths_store.async_load()
        if isinstance(paths, dict):
            for raw_duid, rec in paths.items():
                if not isinstance(rec, dict):
                    continue
                duid = str(raw_duid)

                def _segs(val: Any) -> list[list[dict[str, float]]]:
                    if not isinstance(val, list):
                        return []
                    out: list[list[dict[str, float]]] = []
                    for seg in val:
                        if not isinstance(seg, list):
                            continue
                        out.append(
                            [
                                {"x": float(p["x"]), "y": float(p["y"])}
                                for p in seg
                                if isinstance(p, dict) and "x" in p and "y" in p
                            ]
                        )
                    return out

                dp = _segs(rec.get("dry_path"))
                if dp:
                    self._dry_path[duid] = dp
                wp = _segs(rec.get("wet_path"))
                if wp:
                    self._wet_path[duid] = wp
                ps = rec.get("path_seen")
                if isinstance(ps, dict):
                    self._path_seen[duid] = {
                        "dry": int(ps.get("dry", 0) or 0),
                        "wet": int(ps.get("wet", 0) or 0),
                    }
                if rec.get("dry_path_open"):
                    self._dry_path_open[duid] = True
                if rec.get("wet_path_open"):
                    self._wet_path_open[duid] = True
        hf_raw = await self._home_frame_store.async_load()
        if isinstance(hf_raw, dict):
            if homeframe.storage_is_current(hf_raw):
                self._home_frames, self._robot_frame = homeframe.frames_from_storage(hf_raw)
            elif hf_raw.get("frames"):
                _LOGGER.warning(
                    "AnyVac: home frames were built under older registration rules — "
                    "dropping %d frame(s) and rebuilding them from the vacuums' current "
                    "maps. A floorplan snapshotted from a home frame (crop_box.frame_id) "
                    "or calibrated against one (home_anchors) needs to be redone.",
                    len(hf_raw.get("frames") or {}),
                )

    def _history_for_save(self) -> dict[str, dict[str, str]]:
        return self._history

    def _home_frame_for_save(self) -> dict[str, Any]:
        """Snapshot for `self._home_frame_store.async_delay_save` (docs/40
        §4.2) — mirrors `_paths_for_save`'s pattern: a plain method (not a
        lambda inline at the call site) so the Fáze 1 registration pipeline
        (`coordinator integrace`, next) can debounce-save from more than one
        place without duplicating the snapshot logic."""
        return homeframe.frames_to_storage(self._home_frames, self._robot_frame)

    def _maybe_register_home_frame(self, device: AnyVacDevice) -> None:
        """Trigger docs/40 §4.2 home-frame registration for one duid — but
        only when its raw map actually changed since the last attempt (the
        §4.3 cache key `(map_index, map_sequence, hash(raw))`), never on
        every plain 30s poll otherwise. Cheap check only: the heavy FFT work
        itself always runs in the executor
        (`_async_run_home_frame_registration`), so this never blocks the
        polling coroutine it's called from."""
        duid = device.duid
        # 1.57.1: one registration at a time, for ALL robots. Concurrent runs
        # each worked on a snapshot taken before the others' results landed —
        # on a fresh start every robot saw no frames and founded its own, and
        # two robots joining one frame at once lost one merge. A robot skipped
        # here keeps its old cache key, so the next poll tries again.
        if duid in self._home_frame_disabled or self._home_frame_inflight:
            return
        dbg = device.data.get("debug_map")
        if not isinstance(dbg, dict):
            return
        raw_sha1 = dbg.get("raw_sha1")
        if raw_sha1 is None:
            return
        seen = self.__dict__.setdefault("_home_frame_raw_seen", {})
        if seen.get(duid) == raw_sha1:
            return
        fetched = self.raw_map_for(duid)
        if fetched is None:
            return
        raw, _meta = fetched
        # 1.57.1: the cache key is the decoded floor/wall grid, not the raw map.
        # The raw map (and its header's map_index counter) changes with every
        # upload — trace and position included — so 1.57.0 re-ran the FFT
        # registration on every map upload of a cleaning robot. Decoding the
        # grid costs ~1 ms; the registration only runs when the floor plan
        # itself changed.
        try:
            grid_sha1 = homeframe.grid_signature(homeframe.decode_grid(raw))
        except Exception:  # noqa: BLE001 - malformed raw: let the registration report it
            grid_sha1 = raw_sha1
        key = (dbg.get("map_index"), dbg.get("map_sequence"), grid_sha1)
        if (self._home_frame_cache_key.get(duid) or (None, None, None))[2] == grid_sha1:
            seen[duid] = raw_sha1
            return
        seen[duid] = raw_sha1
        lib_rooms = dict(device.data.get("_lib_rooms") or {})
        self._home_frame_inflight.add(duid)
        self.hass.async_create_task(
            self._async_run_home_frame_registration(duid, raw, key, lib_rooms)
        )

    async def _async_run_home_frame_registration(
        self, duid: str, raw: bytes, cache_key: tuple[Any, Any, str], lib_rooms: dict[int, Any]
    ) -> None:
        """Runs the pure, executor-safe `_compute_home_frame_result` off the
        event loop, then applies its result back on it (docs/40 §4.2/§4.3).
        Frames are only ever REPLACED wholesale — never mutated in place, see
        `homeframe.merge_robot_into_frame`/`grow_frame_canvas` — so this is
        safe even while another duid's registration is running concurrently
        against a snapshot of the same frame table."""
        try:
            frames_snapshot = dict(self._home_frames)
            robot_frame_snapshot = dict(self._robot_frame)
            now_iso = dt_util.utcnow().isoformat(timespec="seconds")
            result = await self.hass.async_add_executor_job(
                _compute_home_frame_result,
                frames_snapshot,
                robot_frame_snapshot,
                duid,
                raw,
                cache_key[0],
                cache_key[1],
                cache_key[2],
                lib_rooms,
                now_iso,
            )
        finally:
            self._home_frame_inflight.discard(duid)

        if result.get("disabled"):
            if duid not in self._home_frame_disabled:
                self._home_frame_disabled.add(duid)
                _LOGGER.warning(
                    "AnyVac: home-frame grid self-test failed for %s — disabling automatic "
                    "home-frame registration for this vacuum (%s). Its existing *_px "
                    "attributes are unaffected.",
                    duid, result.get("error"),
                )
            return
        if result.get("error"):
            _LOGGER.debug(
                "AnyVac: home-frame registration skipped for %s: %s", duid, result["error"]
            )
            return

        for fid, frame in result.get("updated_frames", {}).items():
            self._home_frames[fid] = frame
        for old_fid in result.get("removed_robot_from_frames", []):
            old_frame = self._home_frames.get(old_fid)
            if old_frame is not None and duid in (old_frame.get("robots") or {}):
                trimmed = dict(old_frame)
                trimmed["robots"] = {k: v for k, v in old_frame["robots"].items() if k != duid}
                if not trimmed["robots"]:
                    # 1.57.1: left empty (its robot joined a shared frame) —
                    # nothing references it as a live reference any more.
                    trimmed["stale"] = True
                self._home_frames[old_fid] = trimmed
            old_masks = dict(self._home_frame_room_masks.get(old_fid) or {})
            if duid in old_masks:
                old_masks.pop(duid)
                self._home_frame_room_masks[old_fid] = old_masks
        stale_fid = result.get("stale_frame_id")
        if stale_fid and stale_fid in self._home_frames and not self._home_frames[stale_fid].get("stale"):
            stale_frame = dict(self._home_frames[stale_fid])
            stale_frame["stale"] = True
            self._home_frames[stale_fid] = stale_frame
            _LOGGER.warning(
                "AnyVac: home-frame %s no longer matches vacuum %s's map (re-registration "
                "failed) — marked stale and a new frame was created for it. The old "
                "floorplan/crop_box tied to it will need to be re-accepted (docs/40 §4.2).",
                stale_fid, duid,
            )
        new_frame_id = result.get("robot_frame")
        if new_frame_id:
            self._robot_frame[duid] = new_frame_id
            frame_masks = dict(self._home_frame_room_masks.get(new_frame_id) or {})
            frame_masks[duid] = result.get("segment_masks") or {}
            self._home_frame_room_masks[new_frame_id] = frame_masks
        if result.get("origin_shifted"):
            _LOGGER.warning(
                "AnyVac: home-frame %s's origin shifted to accommodate vacuum %s's newly "
                "explored area (epoch bumped) — the card should re-read crop_box.",
                new_frame_id, duid,
            )
        self._home_frame_cache_key[duid] = result["cache_key"]
        self._delay_save(self._home_frame_store, self._home_frame_for_save, 5)
        self.async_update_listeners()

    def home_px_to_mm(self, duid: str, x: float, y: float) -> tuple[float, float] | None:
        """Home-frame px (docs/40 §4.1, `*_home_px` density) -> this vacuum's
        OWN mm space — the inverse of what `mm_to_home_px` publishes.
        Geometry stays owned by the coordinator (docs/14 §1); callers must
        not solve this transform themselves. None when this duid has no
        home-frame assignment yet (self-test disabled, no map seen since
        restart, or `unaligned` with no matching frame)."""
        frame_id = self._robot_frame.get(duid)
        frame = self._home_frames.get(frame_id) if frame_id else None
        if frame is None:
            return None
        rec = (frame.get("robots") or {}).get(duid)
        if rec is None:
            return None
        fx_mm, fy_mm = homeframe.home_px_to_mm(
            frame["origin_mm"],
            frame.get("cell_mm", homeframe.FRAME_CELL_MM),
            frame.get("scale", homeframe.HOME_PX_SCALE),
            x,
            y,
        )
        return homeframe.frame_mm_to_robot_mm(rec["rot_deg"], rec["tx_mm"], rec["ty_mm"], fx_mm, fy_mm)

    def mm_to_home_px(self, duid: str, x_mm: float, y_mm: float) -> tuple[float, float] | None:
        """Inverse of `home_px_to_mm` — this vacuum's own mm -> home-frame px."""
        frame_id = self._robot_frame.get(duid)
        frame = self._home_frames.get(frame_id) if frame_id else None
        if frame is None:
            return None
        rec = (frame.get("robots") or {}).get(duid)
        if rec is None:
            return None
        fx_mm, fy_mm = homeframe.robot_mm_to_frame_mm(rec["rot_deg"], rec["tx_mm"], rec["ty_mm"], x_mm, y_mm)
        return homeframe.mm_to_home_px(
            frame["origin_mm"],
            frame.get("cell_mm", homeframe.FRAME_CELL_MM),
            frame.get("scale", homeframe.HOME_PX_SCALE),
            fx_mm,
            fy_mm,
        )

    def home_frames_snapshot(self) -> dict[str, dict[str, Any]]:
        """Read-only view of every known home frame (docs/40 §4.1), keyed by
        `frame_id` — for services.py's Fáze 2 composite snapshot/export
        (`snapshot_map_as_floorplan`/`export_map_guide` with `frame: "home"`),
        which needs the frame's own `floor_mask`/`wall_mask` rasters directly
        (not per-robot geometry, so `home_px_to_mm`/`mm_to_home_px` don't fit).
        A shallow copy of the top-level dict — the individual frame dicts
        themselves are already copy-on-write everywhere they're built
        (never mutated in place), so handing out references is safe as long
        as the caller only reads them, which is all services.py does."""
        return dict(self._home_frames)

    def _paths_for_save(self) -> dict[str, dict[str, Any]]:
        """Snapshot of the segmented trace + the bookkeeping needed to resume
        diffing the robot's raw path buffers correctly next time (2026-07-26,
        see `_paths_store`) — one JSON-safe dict per known duid.

        Points are RDP-simplified before being written (1.1.0). The store is a
        full-file JSON rewrite on every save, and it used to persist the raw
        trajectory: measured at ~378 KiB per write for three vacuums at 3000
        points each, i.e. roughly 66 MiB rewritten over a three-hour whole-home
        job — enough to matter on the SD/eMMC installs this typically runs on.
        Simplification is lossless for our purposes: the card only ever receives
        an RDP-simplified path anyway (`_decimate_segments` on the way out), and
        the epsilon is below the robot's own positioning precision, so a restart
        restores a visually identical trace.

        Deliberately NOT simplified: `path_seen`, which counts RAW points
        consumed from the robot's buffers. That's a diff cursor, not geometry —
        rewriting it to the simplified count would make the next poll re-attribute
        points that were already counted.
        """
        duids = set(self._dry_path) | set(self._wet_path) | set(self._path_seen)

        def _thin(segments: list[list[dict[str, float]]]) -> list[list[dict[str, float]]]:
            return [_rdp_simplify(seg, _RDP_EPSILON_MM) for seg in segments]

        return {
            duid: {
                "dry_path": _thin(self._dry_path.get(duid, [])),
                "wet_path": _thin(self._wet_path.get(duid, [])),
                "path_seen": self._path_seen.get(duid, {"dry": 0, "wet": 0}),
                "dry_path_open": self._dry_path_open.get(duid, False),
                "wet_path_open": self._wet_path_open.get(duid, False),
            }
            for duid in duids
        }

    def _evidence_kinds(self, device: AnyVacDevice, room: str, strict: bool = True) -> list[str]:
        """Which clean kinds have real EVIDENCE in `room` this run (docs/16 → docs/45).

        Ground truth is the run's footprint coverage: wet only exists while the mop
        is physically engaged, dry only while suction is on, and only for a room
        the run actually cleaned (`RunTracker.activated` — a room driven through
        never qualifies, so it can neither be stamped "cleaned" nor release the
        wet robot). A kind counts from 30 % of the room's reachable floor
        (``strict``) or 5 % (``strict=False``, rooms the firmware itself lists as
        cleaned)."""
        run = self._runs.get(device.duid)
        if run is None or room not in run.activated:
            return []
        geo = (self._geo.get(device.duid) or (None, None, None))[2]
        floor = 0.3 if strict else 0.05
        return [k for k in covmod.KINDS if run.floor_fraction(geo, room, k) >= floor]

    def _stamp_room(self, device: AnyVacDevice, name: str | None, strict: bool = True) -> None:
        """Record that `name` was cleaned now — kinds decided by evidence (see
        _evidence_kinds). Keyed by room NAME so history aggregates across all vacuums.
        Persisted across restarts."""
        if not name:
            return
        kinds = self._evidence_kinds(device, name, strict)
        if not kinds:
            return
        now = dt_util.utcnow().isoformat()
        rec = self._history.setdefault(name, {})
        rec["any"] = now
        for kind in kinds:
            rec[kind] = now
        self._delay_save(self._store, self._history_for_save, 5)

    def _update_history(self, device: AnyVacDevice) -> None:
        """Stamp rooms the firmware explicitly reports as cleaned (cleaned_rooms).

        Presence-based stamping (the room the robot is currently in) is intentionally
        NOT done here: the robot crosses its own room borders and drives through rooms
        on its way elsewhere, so the raw current room over-reports. Presence is instead
        recorded by the DEBOUNCED confirmation in _detect_room_done (a room must be
        genuinely cleaned and then left before it is stamped), the same signal as
        anyvac_room_done. cleaned_rooms, when the firmware provides it, lists only
        actually-cleaned segments, so it is trustworthy and unioned in here.
        """
        if not device.data.get("in_cleaning"):
            return
        seg_to_name = {
            str(r.get("segment_id")): r.get("name") for r in device.data.get("rooms", [])
        }
        for seg in device.data.get("cleaned_rooms") or []:
            # Firmware-confirmed cleans use the lenient evidence floor.
            self._stamp_room(device, seg_to_name.get(str(seg)), strict=False)

    def _build_progress(self, device: AnyVacDevice) -> dict[str, dict[str, Any]]:
        """Live per-room completion of the running run (docs/45):
        {room: {dry_pct, wet_pct, spatial_pct, dry_floor, wet_floor, passes,
        dry_pass, wet_pass, active, done, elapsed_s, est_s, time_pct}}.

        ``*_pct`` = % of the ORDERED work done (passes included), ``*_floor`` =
        % of the room's reachable floor the footprint covered, ``*_pass`` = which
        pass the robot is on. Only rooms the run really cleaned appear — a room
        merely driven through gets no entry at all. ``*_calibrating`` stays in
        the payload as False for cards older than 1.45.0."""
        duid = device.duid
        run = self._runs.get(duid)
        if run is None:
            return {}
        geo = (self._geo.get(duid) or (None, None, None))[2]
        elapsed = self._room_elapsed.get(duid, {})
        ests = self._estimates.get(duid, {})
        ctype = self.resolve_run_kind(duid)[0]
        out: dict[str, dict[str, Any]] = {}
        for nm in run.activated:
            res = {k: run.kind_result(geo, nm, k) for k in covmod.KINDS}
            pcts = [r["pct"] for r in res.values() if r]
            el = elapsed.get(nm)
            er = ests.get(nm) or {}
            # Estimates are per pass since 1.63.0 (docs/52 §5a) and a wet run
            # prefers its mop route's; the room's time covers every ordered
            # pass, so the per-pass value is multiplied — a 2-pass corridor read
            # 152 % half way through its second pass (field 2026-12-21).
            key = None
            route = getattr(run, "route", None)
            for k in ((f"wet@{route}" if ctype == "wet" and route else None),
                      ctype if ctype in ("dry", "wet") else None, "dry", "wet"):
                if k and er.get(k):
                    key = k
                    break
            est_min = er.get(key) if key else None
            if est_min and not self.estimate_is_whole_clean(duid, nm, key):
                est_min = est_min * max(1, int(run.passes or 1))
            est_s = round(est_min * 60) if est_min else None
            time_pct = None
            if el is not None and est_s:
                time_pct = min(round(100 * el / est_s), 999)
            out[nm] = {
                "spatial_pct": max(pcts) if pcts else None,
                "dry_pct": res["dry"]["pct"] if res["dry"] else None,
                "wet_pct": res["wet"]["pct"] if res["wet"] else None,
                "dry_floor": res["dry"]["floor"] if res["dry"] else None,
                "wet_floor": res["wet"]["floor"] if res["wet"] else None,
                "dry_pass": res["dry"]["pass"] if res["dry"] else None,
                "wet_pass": res["wet"]["pass"] if res["wet"] else None,
                "passes": run.passes,
                "active": nm == run.active,
                "done": nm in run.done,
                "dry_calibrating": False,
                "wet_calibrating": False,
                "elapsed_s": round(el) if el is not None else None,
                "est_s": est_s,
                "time_pct": time_pct,
            }
        return out

    @callback
    def _ct_trace_on_event(self, event: Any) -> None:
        """Remember which clean_type AnyVac's own clean events carried (A0)."""
        duid = event.data.get("duid")
        if not duid:
            return
        events = self._ct_trace_events.setdefault(duid, deque(maxlen=_CT_TRACE_EVENTS))
        events.append(
            {
                "event": event.event_type.removeprefix(f"{DOMAIN}_"),
                "at": dt_util.utcnow().isoformat(timespec="seconds"),
                "clean_type": event.data.get("clean_type"),
            }
        )

    def _record_clean_type_trace(
        self, device: AnyVacDevice, session_before: str | None
    ) -> None:
        """Keep the last full polls of a clean and freeze them a few polls after
        its falling edge into `clean_type_trace` (A0).

        Called once per full poll AFTER the pipeline, so ``signal`` is the
        clean_type `_extract_device` derived for this poll and ``session_after`` is
        what `_track_and_emit` kept. ``event_clean_type`` on the edge poll is the
        value `_run_event` built the finish events from (session first, then this
        poll's signal) — the field report's symptom in one number."""
        duid = device.duid
        cleaning = bool(device.data.get("in_cleaning"))
        prev = self._ct_trace_prev.get(duid, False)
        self._ct_trace_prev[duid] = cleaning
        tail = self._ct_trace_tail.get(duid)
        if not cleaning and not prev and tail is None:
            return
        buf = self._ct_trace_buf.setdefault(
            duid, deque(maxlen=_CT_TRACE_BEFORE + 1 + _CT_TRACE_AFTER)
        )
        edge = prev and not cleaning
        sig = device.data.get("mop_signal") or {}
        signal = device.data.get("clean_type")
        buf.append(
            {
                "at": dt_util.utcnow().isoformat(timespec="seconds"),
                "edge": edge,
                "in_cleaning": cleaning,
                "status_state": device.data.get("status_state"),
                "transit": bool(device.data.get("transit")),
                "vacuuming": bool(device.data.get("vacuuming")),
                "room": device.data.get("vacuum_room_name"),
                "water_mode_name": sig.get("water_mode_name"),
                "water_box_carriage_status": sig.get("water_box_carriage_status"),
                "fan_speed_name": sig.get("fan_speed_name"),
                "signal": signal,
                "session_before": session_before,
                "session_after": self._session_clean_type.get(duid),
                "event_clean_type": (session_before or signal) if edge else None,
                "task_open": bool(self._task_open.get(duid)),
                "dry_points": sum(len(seg) for seg in self._dry_path.get(duid, [])),
                "wet_points": sum(len(seg) for seg in self._wet_path.get(duid, [])),
            }
        )
        if edge:
            tail = _CT_TRACE_AFTER
        elif tail is not None:
            tail -= 1
        if tail is not None and tail <= 0:
            edges = [p["at"] for p in buf if p["edge"]]
            self._ct_trace_last[duid] = {
                "edge_at": edges[-1] if edges else None,
                "polls": list(buf),
            }
            buf.clear()
            tail = None
        if tail is None:
            self._ct_trace_tail.pop(duid, None)
        else:
            self._ct_trace_tail[duid] = tail

    def _clean_type_trace(self, duid: str) -> dict[str, Any] | None:
        """The published `clean_type_trace` attribute (A0)."""
        last = self._ct_trace_last.get(duid)
        events = self._ct_trace_events.get(duid)
        if last is None and not events:
            return None
        return {**(last or {}), "events": list(events or [])}

    def _tlog(self, duid: str, ev: str, **kw: Any) -> None:
        """Append to the per-vacuum task log (`coverage_debug.task_log`)."""
        log = self.__dict__.setdefault("_task_log", {}).setdefault(duid, deque(maxlen=TASK_LOG_MAX))
        log.append({"t": dt_util.utcnow().strftime("%H:%M:%S"), "ev": ev, **kw})

    def _coverage_debug(self, device: AnyVacDevice) -> dict[str, Any] | None:
        """What the room-completion tracker currently believes (docs/45) — for the
        card's debug view and field reports."""
        run = self._runs.get(device.duid)
        cached = self._geo.get(device.duid)
        if run is None and cached is None:
            return None
        return {
            "geometry": (cached[1][0] if cached else None),
            "targets": sorted(self._run_targets_seen.get(device.duid) or ()) or None,
            "active": run.active if run else None,
            "finished": list(run.done) if run else [],
            "passes": run.passes if run else None,
            "ignored_mm": {k: round(v) for k, v in (run.ignored if run else {}).items()} or None,
            "activated": list(run.activated) if run else [],
            "task_log": list(self.__dict__.get("_task_log", {}).get(device.duid) or ()),
        }

    async def _async_update_data(self) -> dict[str, AnyVacDevice]:
        """Read every Roborock v1 coordinator and normalise its map data."""
        result: dict[str, AnyVacDevice] = {}
        all_coords: list[Any] = []
        # 1.79.0: vacuums set to "not managed by AnyVac" are not read at all.
        ignored = self.ignored_duids
        for rb_entry in self.hass.config_entries.async_entries(ROBOROCK_DOMAIN):
            runtime = getattr(rb_entry, "runtime_data", None)
            coords = managed_coords(getattr(runtime, "v1", None) or [], ignored)
            all_coords.extend(coords)
            for coord in coords:
                try:
                    device = self._extract_device(coord)
                except Exception as err:  # noqa: BLE001 - one bad device must not fail the rest
                    _LOGGER.debug("AnyVac: failed reading a Roborock coordinator: %s", err)
                    continue
                if device is not None:
                    self._note_snapshot(device.duid, _raw_map_bytes(coord, self._last_map_flag(device.duid)))
                    if self._is_map_fresh(device.duid):
                        # docs/48 §1.3: the new snapshot already contains every
                        # point the live trail added — drop it.
                        getattr(self, "_live", {}).pop(device.duid, None)
                        getattr(self, "_live_pub", {}).pop(device.duid, None)
                        st = getattr(self, "_live_stats", {}).get(device.duid)
                        if st is not None:
                            st["snapshot_at"] = dt_util.utcnow().isoformat(timespec="seconds")
                            st["since_snapshot"] = {"with_points": 0, "empty": 0, "no_diff": 0, "no_answer": 0, "failed": 0}
                    # docs/40 §4.2/§4.3: cheap cache-key check inline, heavy
                    # FFT registration itself always in the executor — never
                    # blocks this polling coroutine.
                    self._maybe_register_home_frame(device)
                    dbg = device.data.get("debug_map")
                    if isinstance(dbg, dict):
                        seen = self._debug_seen.setdefault(device.duid, {})
                        for pname in ("goto_path", "predicted_path", "goto"):
                            val = dbg.get(pname)
                            n = dbg.get(f"{pname}_points", 1 if val else 0)
                            if val and n:
                                seen[pname] = {
                                    "points": n,
                                    "at": dt_util.utcnow().isoformat(timespec="seconds"),
                                    "status_state": device.data.get("status_state"),
                                    "sample": val[:20] if isinstance(val, list) else val,
                                }
                        dbg["watermarks"] = seen or None
                    ct_session_before = self._session_clean_type.get(device.duid)
                    self._update_history(device)
                    self._detect_room_done(device)
                    self._track_and_emit(device)
                    watcher = self.__dict__.get("robot_errors")
                    if watcher is not None:
                        watcher.on_code(device.duid, device.data.get("vacuum_error"))
                    self._attribute_points(device)
                    self._note_transit(device)
                    self._note_wash(device)
                    device.data["wash_min"] = self.wash_minutes(device.duid) or None
                    self._note_battery(device)
                    lb = self._battery_learned.get(device.duid) or {}
                    device.data["battery_model"] = {
                        "drain": lb.get("drain") or {}, "charge": lb.get("charge") or {},
                        "samples": len(lb.get("samples") or []),
                    }
                    device.data["battery_health"] = batterymod.health(lb)
                    self._maybe_update_transit(device)
                    device.data["travel_min"] = self.transit_minutes(device.duid) or None
                    self._maybe_harvest_pending(device)
                    self._record_clean_type_trace(device, ct_session_before)
                    progress = self._build_progress(device)
                    for room in device.data.get("rooms", []):
                        rec = self._history.get(room.get("name")) or {}
                        room["last_cleaned"] = rec.get("any")
                        room["last_dry"] = rec.get("dry")
                        room["last_wet"] = rec.get("wet")
                        est = (self._estimates.get(device.duid) or {}).get(room.get("name")) or {}
                        room["estimate_dry"] = est.get("dry")
                        room["estimate_wet"] = est.get("wet")
                        room["progress_pct"] = (progress.get(room.get("name")) or {}).get("spatial_pct")
                        cov_rec = self._room_coverage.get(room.get("name")) or {}
                        room["coverage_dry"] = cov_rec.get("dry")
                        room["coverage_wet"] = cov_rec.get("wet")
                    device.data["rooms_last_cleaned"] = {k: dict(v) for k, v in self._history.items()}
                    device.data["rooms_estimate"] = {
                        r: dict(c) for r, c in (self._estimates.get(device.duid) or {}).items()
                    }
                    device.data["rooms_estimate_confidence"] = self.estimate_confidence_table(device.duid)
                    device.data["rooms_progress"] = progress
                    # docs/58 A18: why this robot could not mop right now — the
                    # card asks for a new plan when it changes.
                    device.data["mop_blocked"] = wet_block(device.data)
                    device.data["rooms_coverage"] = {k: dict(v) for k, v in self._room_coverage.items()}
                    self._reach_publish(device)
                    device.data.pop("_path_dry", None)
                    device.data.pop("_path_wet", None)
                    device.data.pop("_lib_rooms", None)
                    # Typed trace layers (docs/14 §3.9): path_dry = trajectory segmented
                    # to actual cleaning (no transit / mop-wash driving); path_wet = the
                    # mop trace. ``path`` (full trajectory) stays for backward compat.
                    # Both are LISTS OF SEGMENTS — each a contiguous run of points with no
                    # excluded gap inside it — so the card draws one polyline per segment
                    # instead of bridging gaps with a straight line (dry: bug found
                    # 2026-07-15, docs/14 §3.9; wet: cross-sortie stitching, docs/27 —
                    # a dock trip between two dispatches of the same orchestrated job must
                    # not draw as a straight line either).
                    dcache = self._decim_cache.setdefault(device.duid, {})
                    dry_segs = self._dry_path.get(device.duid, [])
                    path_dry = _decimate_segments(
                        dry_segs, PATH_MAX_POINTS, dcache.setdefault("dry", {})
                    )
                    device.data["path_dry_points"] = sum(len(s) for s in dry_segs)
                    wet_segs = self._wet_path.get(device.duid, [])
                    path_wet = _decimate_segments(
                        wet_segs, PATH_MAX_POINTS, dcache.setdefault("wet", {})
                    )
                    device.data["path_wet_points"] = sum(len(s) for s in wet_segs)
                    device.data["duid"] = device.duid
                    device.data["calib_debug"] = self._last_calib.get(device.duid)
                    # Room-completion tracker state (docs/45): run targets, active and
                    # finished rooms, passes, path driven through rooms that were NOT
                    # counted. Replaces the docs/17 `transit_cells` debug counter.
                    device.data["coverage_debug"] = self._coverage_debug(device)
                    device.data["clean_type_trace"] = self._clean_type_trace(device.duid)
                    # docs/49: `clean_type` is the verdict about the RUN (null when
                    # idle); the knob itself — the old meaning — moves to `mode_signal`.
                    device.data["mode_signal"] = device.data.get("clean_type")
                    if device.data.get("in_cleaning") or self._task_open.get(device.duid):
                        kind, kind_src = self.resolve_run_kind(device.duid)
                    else:
                        kind = kind_src = None
                    device.data["clean_type"] = kind
                    device.data["clean_type_source"] = kind_src
                    device.data["last_run"] = self._last_run.get(device.duid)
                    # Kontrakt v2 (docs/14 §3.6 + §5): geometry in rendered image
                    # PIXELS so the card never has to do mm math again.
                    aff = _solve_affine(device.data.get("calibration_points"))
                    device.data["schema_version"] = 3
                    if aff is not None:
                        device.data["vacuum_position_px"] = _px_point(
                            device.data.get("vacuum_position"), aff
                        )
                        device.data["charger_px"] = _px_point(device.data.get("charger"), aff)
                        # 1.83.0 (docs/57 §12): camera obstacles for the map.
                        device.data["obstacles_px"] = _obstacles_to(
                            device.data.get("obstacles") or [], lambda p: _px_point(p, aff)
                        )
                        # Segment-preserving px conversion: one sub-list per contiguous
                        # run (drop segments that yield zero valid px points). Both dry
                        # and wet are segmented (docs/27) — same shape, same conversion.
                        device.data["path_dry_px"] = [
                            seg_px
                            for seg in path_dry
                            if (seg_px := [q for p in seg if (q := _px_point(p, aff))])
                        ]
                        device.data["path_wet_px"] = [
                            seg_px
                            for seg in path_wet
                            if (seg_px := [q for p in seg if (q := _px_point(p, aff))])
                        ]
                        for room in device.data.get("rooms", []):
                            p0 = _px_point({"x": room.get("x0"), "y": room.get("y0")}, aff)
                            p1 = _px_point({"x": room.get("x1"), "y": room.get("y1")}, aff)
                            if p0 and p1:
                                # Normalise after the transform — the y axis flips.
                                room["bbox_px"] = {
                                    "x0": min(p0["x"], p1["x"]),
                                    "y0": min(p0["y"], p1["y"]),
                                    "x1": max(p0["x"], p1["x"]),
                                    "y1": max(p0["y"], p1["y"]),
                                }
                            else:
                                room["bbox_px"] = None
                    else:
                        device.data["vacuum_position_px"] = None
                        device.data["charger_px"] = None
                        device.data["obstacles_px"] = []
                        device.data["path_dry_px"] = []
                        device.data["path_wet_px"] = []
                        for room in device.data.get("rooms", []):
                            room["bbox_px"] = None
                    _apply_home_frame_contract(
                        device, path_dry, path_wet,
                        self._home_frames, self._robot_frame, self._home_frame_room_masks,
                    )
                    device.data["service_points"] = self._published_service_points(device, aff)
                    device.data["saved_zones"] = self._published_saved_zones(device, aff)
                    device.data["room_rules"] = self._published_room_rules()
                    # Legacy mm-space attributes (1.1.0). The card has not read
                    # any of these since Fáze 3 of the canon (docs/14) moved it
                    # onto the px contract — verified by scanning every attribute
                    # the card and editor actually touch. They are pure websocket
                    # payload: four point arrays of up to PATH_MAX_POINTS each,
                    # measured at ~224 KiB per vacuum per poll (~670 KiB every
                    # 30 s for a three-vacuum fleet), pushed to every open tab.
                    #
                    # Not deleted outright, because anyvac/README.md documents
                    # them as available for the user's own automations — so they
                    # stay behind an opt-in config-entry option (default off).
                    #
                    # Only the four big ARRAYS are dropped. The single-point mm
                    # fields (`vacuum_position`, `charger`) and especially
                    # `calibration_points` stay unconditionally: they cost a few
                    # points each, and `pct_to_mm()` — the pct->mm conversion
                    # behind Pin & Go and zone clean — reads `calibration_points`
                    # back off `self.data` on every call. `path_points` /
                    # `mop_path_points` stay too (two integers, read by the
                    # editor's debug rows and by the sensor's own state).
                    if self._expose_legacy_mm:
                        device.data["path_dry"] = path_dry
                        device.data["path_wet"] = path_wet
                    else:
                        for key in ("path", "mop_path", "path_dry", "path_wet"):
                            device.data.pop(key, None)
                    result[device.duid] = device

        # Observability (docs/13 B6): a vacuum we used to read suddenly yields no map
        # data -> one clear warning instead of silent degradation.
        missing = self._known_duids - set(result)
        if missing and not self._pipeline_warned:
            _LOGGER.warning(
                "AnyVac: no map data for previously seen vacuum(s) %s — the Roborock "
                "integration may have changed internally, be reloading, or the map is "
                "unavailable. AnyVac sensors for them will be unavailable until data returns.",
                sorted(missing),
            )
            self._pipeline_warned = True
        if not missing and self._pipeline_warned:
            _LOGGER.info("AnyVac: map data restored for all known vacuums.")
            self._pipeline_warned = False
        self._known_duids |= set(result)
        # Kontrakt v2 (docs/14 §5, docs/13 B6): the piggyback must not die silently —
        # expose pipeline health on every sensor so the card can show a warning.
        err_txt = (
            "no map data for previously seen vacuum(s): " + ", ".join(sorted(missing))
            if missing
            else None
        )
        for device in result.values():
            device.data["pipeline_ok"] = not missing
            device.data["pipeline_error"] = err_txt
        self._sync_roborock_listeners(all_coords)
        return result

    # ------------------------------------------------------------------
    # Map-snapshot driven refresh (docs/47)
    # ------------------------------------------------------------------

    def _is_map_fresh(self, duid: str) -> bool:
        """Did this poll see a new map snapshot for `duid` (docs/47 §1.3)?

        True when unknown — no raw bytes available (older library) or a caller
        that never went through `_note_snapshot` (unit tests driving the
        pipeline methods directly): that is exactly the pre-docs/47 behaviour.
        """
        return getattr(self, "_map_fresh", {}).get(duid, True)

    def _note_snapshot(self, duid: str, raw: bytes | None) -> None:
        """Record the raw map this poll is about to process and whether it is
        a new snapshot. Equality, not identity: python-roborock < 7.12 builds a
        new bytes object on every refresh even when nothing changed."""
        if raw is None:
            self._map_fresh[duid] = True
            return
        prev = self._rb_seen_raw.get(duid)
        self._map_fresh[duid] = not (prev is raw or prev == raw)
        self._rb_seen_raw[duid] = raw

    def _sync_roborock_listeners(self, coords: list[Any]) -> None:
        """Keep exactly one listener on each live Roborock v1 coordinator.

        A Roborock reload replaces its coordinator objects — new ones get a
        listener on our next poll, vanished ones are unsubscribed here.
        """
        live: set[int] = set()
        for coord in coords:
            key = id(coord)
            live.add(key)
            if key in self._rb_listeners:
                continue
            add = getattr(coord, "async_add_listener", None)
            if not callable(add):
                continue
            try:
                unsub = add(lambda c=coord: self._on_roborock_update(c))
            except Exception as err:  # noqa: BLE001 - never break the poll over this
                _LOGGER.debug("AnyVac: could not subscribe to a Roborock coordinator: %s", err)
                continue
            self._rb_listeners[key] = (coord, unsub)
        for key in [k for k in self._rb_listeners if k not in live]:
            _coord, unsub = self._rb_listeners.pop(key)
            unsub()

    @callback
    def _on_roborock_update(self, coord: Any) -> None:
        """A Roborock coordinator published new data (docs/47 §1.1).

        Refresh only when its map actually changed — a status push alone is
        ignored on purpose: it arrives before the new map, and a falling edge
        processed against the old map loses the last room's final points
        (docs/45 §1.2). Roborock fetches the map on every state change, so the
        state change reaches us together with that map.
        """
        duid = getattr(coord, "duid", None)
        self._note_battery_push(duid, coord)
        self._note_state_push(duid, coord)
        rec = self.__dict__.get("error_recorder")
        if rec is not None:
            # docs/55 §7: every status push, before the map test below.
            try:
                rec.on_status(duid, coord)
            except Exception as err:  # noqa: BLE001 - a recorder must never break the poll
                _LOGGER.debug("AnyVac error recorder: %s", err)
        watcher = self.__dict__.get("robot_errors")
        if watcher is not None:
            # 1.82.0: the robot's error code straight from the push.
            status = getattr(getattr(coord, "properties_api", None), "status", None)
            if status is not None:
                try:
                    watcher.on_code(duid, _dock_error_name(getattr(status, "error_code", None)))
                except Exception as err:  # noqa: BLE001 - never break the listener
                    _LOGGER.debug("AnyVac robot error watcher: %s", err)
        raw = _raw_map_bytes(coord, self._last_map_flag(duid))
        if duid is None or raw is None:
            return
        prev = self._rb_seen_raw.get(duid)
        if prev is raw or prev == raw:
            return
        self.hass.async_create_task(self.async_request_refresh())

    # ------------------------------------------------------------------
    # Live position from the local diff (docs/48)
    # ------------------------------------------------------------------

    def live_for(self, duid: str) -> dict[str, Any] | None:
        """The `live` attribute of one vacuum's sensor (docs/48 §1.5)."""
        return self._live_pub.get(duid)

    def last_incident(self, duid: str) -> dict[str, Any] | None:
        """`last_incident` attribute (docs/55 §7); None with the recorder off."""
        rec = self.__dict__.get("error_recorder")
        return rec.last_incident(duid) if rec is not None else None

    def live_stats_for(self, duid: str) -> dict[str, Any] | None:
        """The `live_stats` attribute (docs/48 follow-up diagnostics).

        A COPY: the counters are mutated in place, and HA keeps the previous
        state's attributes by reference — handing out the live dict made the
        new state compare equal to the old one, so the frontend never saw the
        counters move (field-caught 2026-10-08, 1.51.1)."""
        st = getattr(self, "_live_stats", {}).get(duid)
        if st is None:
            return None
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in st.items()}

    def _live_count(self, duid: str, what: str, **extra: Any) -> None:
        stats = getattr(self, "_live_stats", None)
        if stats is None:
            return
        zero = {"with_points": 0, "empty": 0, "no_diff": 0, "no_answer": 0, "failed": 0}
        st = stats.setdefault(duid, {**zero, "since_snapshot": dict(zero)})
        # docs/54: which poller answered last — "local" diff or "cloud" full map.
        st["source"] = extra.pop("source", "local")
        if st["source"] == "cloud" and isinstance(extra.get("bytes"), int):
            st["cloud_bytes"] = st.get("cloud_bytes", 0) + extra["bytes"]
        st[what] = st.get(what, 0) + 1
        st["since_snapshot"][what] = st["since_snapshot"].get(what, 0) + 1
        st["last"] = {"what": what, "at": dt_util.utcnow().isoformat(timespec="seconds"), **extra}

    def start_live(self) -> CALLBACK_TYPE:
        """Start the live pollers (local diff, docs/48; cloud full map while the
        card is open, docs/54); returns one unsubscribe callback for both."""
        unsubs: list[CALLBACK_TYPE] = []
        if self._live_enabled:
            unsubs.append(async_track_time_interval(
                self.hass, self._live_tick, timedelta(seconds=LIVE_DIFF_INTERVAL_S)
            ))
        if getattr(self, "_live_cloud_enabled", False):
            unsubs.append(async_track_time_interval(
                self.hass, self._live_cloud_tick,
                timedelta(seconds=self._live_cloud_interval),
            ))

        def _unsub() -> None:
            for u in unsubs:
                u()

        return _unsub

    # -- docs/54: cloud live map while the card is open ----------------------

    def note_live_view(self, duids: list[str] | None) -> None:
        """`anyvac.live_view`: someone looks at these vacuums (None = all)."""
        until = time.monotonic() + LIVE_VIEW_TTL_S
        if duids is None:
            self._live_view_all_until = until
            return
        for duid in duids:
            self._live_view_until[duid] = until

    def _live_viewed(self, duid: str, now: float) -> bool:
        return (
            getattr(self, "_live_view_all_until", 0.0) > now
            or getattr(self, "_live_view_until", {}).get(duid, 0.0) > now
        )

    def _local_diff_usable(self, duid: str) -> bool:
        """Does the local diff poller (docs/48) cover this robot right now?"""
        if not self._live_enabled or duid in getattr(self, "_live_unsupported", ()):
            return False
        rb = self.roborock_coordinator_for(duid)
        if rb is None:
            return False
        try:
            v1ch = localchannel.v1_channel_of(rb)
        except Exception:  # noqa: BLE001 - no v1 channel = no local diff
            return False
        return bool(getattr(v1ch, "is_local_connected", False))

    @callback
    def _live_cloud_tick(self, _now: Any = None) -> None:
        now = time.monotonic()
        for duid, device in (self.data or {}).items():
            if not device.data.get("in_cleaning") or duid in self._live_inflight:
                continue
            if not self._live_viewed(duid, now):
                continue
            if self._live_backoff.get(duid, 0.0) > now:
                continue
            if self._local_diff_usable(duid):
                continue  # the local diff is faster and uses no cloud
            self._live_inflight.add(duid)
            self.hass.async_create_background_task(
                self._live_cloud_fetch(duid), f"anyvac live cloud {duid}"
            )

    def _live_snapshot_anchor(self, duid: str, rb: Any) -> tuple[int, tuple[int, int] | None]:
        """(path points, last point) of the snapshot HA holds for this robot,
        decoded once per snapshot."""
        raw = _raw_map_bytes(rb, self._last_map_flag(duid))
        if raw is None:
            return 0, None
        cached = self._live_anchor.get(duid)
        if cached is not None and (cached[0] is raw or cached[0] == raw):
            return cached[1], cached[2]
        count, last = livediff.last_path_point(raw)
        self._live_anchor[duid] = (raw, count, last)
        return count, last

    async def _live_cloud_fetch(self, duid: str) -> None:
        """One full map over the cloud → the live trail (docs/54 A2).

        Sends `get_map_v1` on python-roborock's own map channel but does NOT
        touch its map trait: the answer is decoded here (livediff, no image
        render) and only feeds the display-only `live` attribute."""
        try:
            rb = self.roborock_coordinator_for(duid)
            trait = getattr(getattr(rb, "properties_api", None), "map_content", None)
            channel = getattr(trait, "rpc_channel", None)
            command = getattr(trait, "command", None)
            if channel is None or command is None:
                return
            t0 = time.monotonic()
            raw = await asyncio.wait_for(channel.send_command(command), LIVE_CLOUD_TIMEOUT_S)
            ms = round((time.monotonic() - t0) * 1000)
            full = livediff.parse_full_map(raw)
            if full is None:
                self._live_count(duid, "failed", source="cloud", error="not a map", ms=ms)
                self._live_failed(duid)
                return
            self._live_fails[duid] = 0
            device = (self.data or {}).get(duid)
            if device is None:
                return
            base = int(device.data.get("path_points") or 0)
            count, last = self._live_snapshot_anchor(duid, rb)
            anchor = last if count == base else None
            parsed = livediff.extension_since(full, base, anchor)
            self._live_count(
                duid, "with_points" if parsed["points"] else "empty", source="cloud",
                points=len(parsed["points"]), ms=ms, bytes=len(raw),
                map_sequence=full.get("map_sequence"),
            )
            self._apply_live(duid, parsed)
        except Exception as err:  # noqa: BLE001 - display-only, never fatal
            _LOGGER.debug("AnyVac: live cloud map for %s failed: %s", duid, err)
            self._live_count(duid, "failed", source="cloud",
                             error=f"{type(err).__name__}: {err}"[:120])
            self._live_failed(duid)
        finally:
            self._live_inflight.discard(duid)

    @callback
    def _live_tick(self, _now: Any = None) -> None:
        now = time.monotonic()
        for duid, device in (self.data or {}).items():
            if not device.data.get("in_cleaning") or duid in self._live_inflight:
                continue
            if self._live_backoff.get(duid, 0.0) > now:
                continue
            if duid in getattr(self, "_live_unsupported", ()):
                continue
            self._live_inflight.add(duid)
            self.hass.async_create_background_task(
                self._live_fetch(duid), f"anyvac live diff {duid}"
            )

    def _live_failed(self, duid: str) -> None:
        n = self._live_fails.get(duid, 0) + 1
        self._live_fails[duid] = n
        if n >= LIVE_DIFF_MAX_FAILS:
            self._live_fails[duid] = 0
            self._live_backoff[duid] = time.monotonic() + LIVE_DIFF_BACKOFF_S
            _LOGGER.debug("AnyVac: live diff for %s paused for %ss", duid, LIVE_DIFF_BACKOFF_S)

    def _load_live_unsupported(self, raw: dict[str, Any]) -> None:
        """1.70.1: restore the robots known to give no diff, except entries
        older than LIVE_UNSUPPORTED_RECHECK_DAYS (those are probed again)."""
        cutoff = dt_util.utcnow() - timedelta(days=LIVE_UNSUPPORTED_RECHECK_DAYS)
        for duid, rec in raw.items():
            if not isinstance(rec, dict):
                continue
            at = dt_util.parse_datetime(str(rec.get("at") or ""))
            if at is None or at < cutoff:
                continue
            reason = str(rec.get("reason") or "")
            self._live_unsupported.add(str(duid))
            self._live_unsupported_meta[str(duid)] = {"reason": reason, "at": at.isoformat()}
            st = getattr(self, "_live_stats", {}).setdefault(str(duid), {
                "with_points": 0, "empty": 0, "no_diff": 0, "no_answer": 0, "failed": 0,
                "since_snapshot": {"with_points": 0, "empty": 0, "no_diff": 0, "no_answer": 0, "failed": 0},
            })
            st["unsupported"] = reason
            st["unsupported_since"] = at.isoformat(timespec="seconds")

    def _mark_live_unsupported(self, duid: str, reason: str) -> None:
        """Stop the live poller for one robot (docs/48 §4.2) — remembered
        across restarts for LIVE_UNSUPPORTED_RECHECK_DAYS (1.70.1).

        `reason`: "method" = the firmware rejects get_dynamic_map_diff (S6),
        "no_diff" = it answers but never with a diff (S7 MaxV)."""
        self._live_unsupported.add(duid)
        meta = getattr(self, "_live_unsupported_meta", None)
        store = getattr(self, "_live_unsupported_store", None)
        if meta is not None:
            meta[duid] = {"reason": reason, "at": dt_util.utcnow().isoformat()}
            if store is not None:
                self._delay_save(store, lambda: dict(meta), 1)
        st = getattr(self, "_live_stats", {}).get(duid)
        if st is not None:
            st["unsupported"] = reason
        _LOGGER.info(
            "AnyVac: %s gives no get_dynamic_map_diff data (%s) — live position "
            "off for it, the map updates with the official integration (~30 s)",
            duid, reason,
        )
        self.async_update_listeners()

    async def _live_fetch(self, duid: str) -> None:
        try:
            rb = self.roborock_coordinator_for(duid)
            if rb is None:
                return
            v1ch = localchannel.v1_channel_of(rb)
            if not getattr(v1ch, "is_local_connected", False):
                return  # not a failure: no local connection right now
            res = await localchannel.local_request(
                v1ch, "get_dynamic_map_diff",
                timeout_s=LIVE_DIFF_TIMEOUT_S, watch_cloud=False,
            )
            parsed = livediff.parse_diff(res.get("ack"))
            if parsed is None:
                err = res.get("ack_error") or ""
                self._live_count(duid, "no_answer", ack=repr(res.get("ack"))[:80], ack_error=err)
                if "not recognized" in err.lower() or "unknown method" in err.lower():
                    self._mark_live_unsupported(duid, "method")
                    return
                self._live_failed(duid)
                return
            self._live_fails[duid] = 0
            diff = (res.get("ack") or {}).get("diff")
            if not isinstance(diff, dict):
                # `{"nonce": 0, "result": 2}` — a valid answer that never
                # carries a diff. S7 MaxV answers only this, even while
                # cleaning (field 2026-10-08): its firmware keeps no diff.
                # After LIVE_DIFF_NODIFF_LIMIT such answers in a row the
                # poller stops for that robot (same as an unsupported method).
                n = self._live_nodiff.get(duid, 0) + 1  # reset by any real diff
                self._live_nodiff[duid] = n
                self._live_count(duid, "no_diff", ack=repr(res.get("ack"))[:80],
                                 ms=res.get("latency_ms"))
                if n >= LIVE_DIFF_NODIFF_LIMIT:
                    self._mark_live_unsupported(duid, "no_diff")
                return
            self._live_nodiff[duid] = 0
            self._live_count(
                duid, "with_points" if parsed["points"] else "empty",
                start=parsed["start"], points=len(parsed["points"]),
                max_len=(diff.get("3") or {}).get("max_len"),
                c26=(diff.get("26") or {}).get("count"),
                ms=res.get("latency_ms"),
            )
            self._apply_live(duid, parsed)
        except Exception as err:  # noqa: BLE001 - display-only, never fatal
            _LOGGER.debug("AnyVac: live diff for %s failed: %s", duid, err)
            self._live_count(duid, "failed", error=f"{type(err).__name__}: {err}"[:120])
            self._live_failed(duid)
        finally:
            self._live_inflight.discard(duid)

    def _apply_live(self, duid: str, parsed: dict[str, Any]) -> None:
        """Merge one parsed diff into the live trail and publish (docs/48 §1.3)."""
        device = (self.data or {}).get(duid)
        if device is None:
            return
        base = int(device.data.get("path_points") or 0)
        trail = self._live.get(duid)
        if trail is None or trail.base != base:
            trail = self._live[duid] = livediff.LiveTrail(base=base)
        if not trail.apply(parsed):
            # An answer that moved nothing changes only the `live_stats` counters.
            # Pushing those every 3 s is a `state_changed` per answer and with it a
            # recorder row (47 rows in 3.5 min measured 2026-11-10, all with the
            # same stored attributes — docs/49 D1). They ride along with the next
            # real update or the regular poll instead.
            return
        self._live_pub[duid] = self._live_payload(device, trail)
        self.async_update_listeners()

    def _live_payload(self, device: AnyVacDevice, trail: livediff.LiveTrail) -> dict[str, Any]:
        """Trail → px-space `live` attribute (docs/48 §1.4–1.5). Same
        transforms as the snapshot's own `*_px` / `*_home_px` (docs/14)."""
        duid = device.duid
        dry_open = self._dry_path_open.get(duid, False)
        wet_open = self._wet_path_open.get(duid, False)
        dry = [trail.dry_segment()] if dry_open and trail.points else []
        wet = trail.wet_segments()
        aff = _solve_affine(device.data.get("calibration_points"))

        def _px(segs: list[list[dict[str, float]]]) -> list[list[dict[str, float]]]:
            if aff is None:
                return []
            return [s for seg in segs if (s := [q for p in seg if (q := _px_point(p, aff))])]

        frame_id = self._robot_frame.get(duid)
        frame = self._home_frames.get(frame_id) if frame_id else None
        rec = (frame.get("robots") or {}).get(duid) if frame is not None else None

        def _hpx(segs: list[list[dict[str, float]]]) -> list[list[dict[str, float]]]:
            if rec is None:
                return []
            return [
                s for seg in segs if (s := [q for p in seg if (q := _home_px_point(p, rec, frame))])
            ]

        return {
            "base_points": trail.base,
            "seq": trail.seq,
            "at": dt_util.utcnow().isoformat(timespec="seconds"),
            "broken": trail.broken,
            "pos_px": _px_point(trail.pos, aff) if aff is not None else None,
            "pos_home_px": _home_px_point(trail.pos, rec, frame),
            "dry_px": _px(dry),
            "wet_px": _px(wet),
            "dry_home_px": _hpx(dry),
            "wet_home_px": _hpx(wet),
            "dry_continues": bool(dry),
            "wet_continues": wet_open and trail.wet_starts_on_first_point(),
        }

    def unsubscribe_roborock(self) -> None:
        """Drop every Roborock listener (entry unload)."""
        for _coord, unsub in self._rb_listeners.values():
            unsub()
        self._rb_listeners.clear()

    async def async_shutdown(self) -> None:
        """Unsubscribe from Roborock before the base shutdown."""
        self.unsubscribe_roborock()
        if self.__dict__.get("robot_errors") is not None:
            self.robot_errors.stop()
        for unsub in self._ct_trace_unsub:
            unsub()
        self._ct_trace_unsub = []
        if self.__dict__.get("_rule_unsub") is not None:
            self._rule_unsub()
            self._rule_unsub = None
        await super().async_shutdown()
        await self._flush_stores()

    def _delay_save(self, store: Store, data_func: Callable[[], Any], delay: float) -> None:
        """`store.async_delay_save` that `_flush_stores` can complete on unload."""
        self._pending_saves[store] = data_func
        store.async_delay_save(data_func, delay)

    async def _flush_stores(self) -> None:
        """Write every Store with a delayed save now (B2).

        `Store.async_save` cancels the store's pending delayed write, so the
        file ends up with this coordinator's final data exactly once and no
        timer is left to fire after a reload. A store whose delayed write
        already ran is simply written again with the same data."""
        pending, self._pending_saves = self._pending_saves, {}
        for store, data_func in pending.items():
            try:
                await store.async_save(data_func())
            except Exception:  # noqa: BLE001 — one store must not block the rest
                _LOGGER.exception("AnyVac: could not write %s on unload", store.key)

    def _last_map_flag(self, duid: str | None) -> int | None:
        """The map this robot had loaded last (see `_current_map_flag`)."""
        return (getattr(self, "_map_flags", None) or {}).get(duid or "")

    def _extract_device(self, coord: Any) -> AnyVacDevice | None:
        """Extract normalised map data for one Roborock v1 coordinator."""
        home = getattr(getattr(coord, "properties_api", None), "home", None)
        if home is None:
            return None

        flags: dict[str, int] = getattr(self, "_map_flags", None) or {}
        last_flag = flags.get(getattr(coord, "duid", None) or "")
        flag = _current_map_flag(home, last_flag)
        if flag is not None and flag != last_flag and self is not None and getattr(coord, "duid", None):
            flags[coord.duid] = flag
            self._map_flags = flags
        map_content = _resolve_map_content(coord, flag)

        map_data = getattr(map_content, "map_data", None) if map_content else None
        if map_data is None:
            return None

        # `self` is None in unit tests that call this unbound — keep decimating there.
        data = _extract_map(map_data, decimate=getattr(self, "_expose_legacy_mm", True))
        try:
            data["debug_map"] = _extract_debug(map_data)
        except Exception as err:  # noqa: BLE001 - debug data must never break the update
            _LOGGER.debug("AnyVac: debug extraction failed: %s", err)
            data["debug_map"] = None
        try:
            data["obstacles"] = _extract_obstacles(map_data)
        except Exception as err:  # noqa: BLE001 - obstacles must never break the update
            _LOGGER.debug("AnyVac: obstacle extraction failed: %s", err)
            data["obstacles"] = []

        # Which Roborock image entity shows THIS map (card 1.62.1): Roborock
        # makes one per saved floor and keeps all of them "live", so the card
        # could not tell them apart (S7 MaxV with two maps had none).
        data["map_entity"] = _current_map_entity(getattr(self, "hass", None), coord, home, flag)

        # docs/40 Fáze 0: raw map bytes inventory (length + short hash) only — the
        # bytes THEMSELVES never go on `debug_map` / any sensor attribute, since
        # attributes are pushed over the websocket to every card client. The bytes
        # are only ever written to disk on-demand, by `anyvac.dump_raw_map`
        # (`AnyVacCoordinator.raw_map_for`), never cached here.
        if isinstance(data.get("debug_map"), dict):
            raw = getattr(map_content, "raw_api_response", None) if map_content else None
            if isinstance(raw, (bytes, bytearray)):
                data["debug_map"]["raw_len"] = len(raw)
                data["debug_map"]["raw_sha1"] = hashlib.sha1(raw).hexdigest()[:12]
                # docs/57 §14: which blocks the map carries and its nonce table
                # (block 34) — the identity `get_dynamic_map_diff` can be asked
                # against. Diagnostics only.
                try:
                    data["debug_map"]["raw_blocks"] = mapblocks.block_types(raw)
                    nt = mapblocks.nonce_table(raw)
                    data["debug_map"]["map_nonce"] = nt["map"] if nt else None
                    data["debug_map"]["nonce_elements"] = (
                        {str(k): v for k, v in sorted(nt["elements"].items())} if nt else None
                    )
                except Exception as err:  # noqa: BLE001 - debug data must never break the update
                    _LOGGER.debug("AnyVac: map block scan failed: %s", err)
            else:
                data["debug_map"]["raw_len"] = None
                data["debug_map"]["raw_sha1"] = None

        # MapData.rooms carry no names; merge them from the home trait's room mapping.
        names: dict[int, str] = {}
        try:
            rooms_of_map = getattr(home, "current_rooms", None) or getattr(
                (getattr(home, "home_map_info", None) or {}).get(flag), "rooms", None,
            )
            for room_map in rooms_of_map or []:
                seg = getattr(room_map, "segment_id", None)
                nm = getattr(room_map, "name", None)
                if seg is not None and nm:
                    names[seg] = nm
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("AnyVac: failed reading room names: %s", err)
        for room in data.get("rooms", []):
            if room.get("name") is None and room.get("segment_id") in names:
                room["name"] = names[room["segment_id"]]

        status = getattr(getattr(coord, "properties_api", None), "status", None)

        def _s(attr: str) -> Any:
            return getattr(status, attr, None) if status is not None else None

        data["in_cleaning"] = bool(_s("in_cleaning"))
        bat = _s("battery")
        data["battery"] = int(bat) if isinstance(bat, (int, float)) else None
        # Passes of the running clean (docs/45 §2.3) — the status only carries
        # `repeat` while a clean runs (verified via diagnostics 2026-09-30).
        rep = _s("repeat")
        data["repeat"] = int(rep) if isinstance(rep, (int, float)) and 1 <= int(rep) <= 3 else None
        # Raw Roborock state (e.g. "washing_the_mop"). NEVER use the HA vacuum entity
        # state for phase detection — a mid-clean mop wash maps to "docked" there
        # (docs/14 rule 4). ``transit`` = in a self-service/driving state.
        state_name = _s("state_name") or getattr(_s("state"), "name", None)
        data["status_state"] = state_name
        # Name of the robot's own error (`RoborockErrorCode`, e.g. "no_dustbin"),
        # None without one — the queue says why a robot stopped.
        data["vacuum_error"] = _dock_error_name(_s("error_code"))
        # ``transit`` is a *session* concept (mid-clean self-service driving). Outside a
        # cleaning session it must read False — a docked robot is "charging" which is in
        # TRANSIT_STATES, and the dangling True after a clean confused the card's debug
        # view (stale flags). All consumers already condition on in_cleaning.
        data["transit"] = bool(
            data["in_cleaning"] and state_name and state_name in TRANSIT_STATES
        )
        water_name = _s("water_mode_name")
        data["mop_signal"] = {
            "fan_power": _s("fan_power"),
            "fan_speed_name": _s("fan_speed_name"),
            "water_box_mode": _s("water_box_mode"),
            "water_mode_name": water_name,
            "mop_mode": _s("mop_mode"),
            "mop_route_name": _s("mop_route_name"),
            "water_box_status": _s("water_box_status"),
            "water_box_carriage_status": _s("water_box_carriage_status"),
        }
        # Dock status (docs/26 §1 vrstva A — same `properties_api.status` object
        # already read above for mop_signal, zero new polls/risk). Backs the new
        # portrait footer's Dock sheet (docs/25 §7 field follow-up, 2026-07-24):
        # coarse status flags only (Roborock's API doesn't expose fine-grained
        # tank fill percentages — verified against python-roborock's `DeviceProp`/
        # `DockSummary` dataclasses, which carry dust_collection_mode/wash_towel_mode/
        # smart_wash_params but no tank-level field).
        data["dock_status"] = {
            "dust_collection_status": _s("dust_collection_status"),
            "auto_dust_collection": _s("auto_dust_collection"),
            "water_shortage_status": _s("water_shortage_status"),
            "wash_phase": _s("wash_phase"),
            "wash_ready": _s("wash_ready"),
            "dock_error_status": _s("dock_error_status"),
            # Enum NAME of a set dock error (e.g. "water_empty", docs/47 §3) so the
            # card can say what is wrong; None when there is none.
            "dock_error": _dock_error_name(_s("dock_error_status")),
            "dock_type": _s("dock_type"),
            # Is the dryer running right now? Same field HA 2026.9's own
            # `switch.<vacuum>_mop_drying` reads for its `is_on`.
            "dry_status": _s("dry_status"),
            # Dock tanks (docs/57 §12, 1.81.0): enum NAMES of the clean and
            # dirty water box (`ClearWaterBoxStatus` / `DirtyWaterBoxStatus`,
            # "okay" when fine, None without a washing dock) — the same
            # fields the core `clean_box_empty` / `dirty_box_full` binary
            # sensors read. `station.wet_block` holds a mop on them.
            "clean_water_box": _enum_name(_s("clear_water_box_status")),
            "dirty_water_box": _enum_name(_s("dirty_water_box_status")),
        }
        # Dock CAPABILITIES (2026-09-02). docs/26 §3 said HA/firmware has no
        # documented way to report which dock accessories are installed, so the
        # card gated dock actions on a hand-maintained `dock_type` tier table
        # (`_dockTier`). That is no longer true: `properties_api.device_features
        # .dock_features` is a `RoborockDockFeatures` derived from the dock type
        # by python-roborock itself, and HA 2026.9's own new dock switches
        # (`switch.<vacuum>_dust_emptying` / `_mop_washing` / `_mop_drying`) gate
        # on exactly these three flags. Same object tree as `status` above — no
        # extra poll, no new failure mode. Available in python-roborock 5.31.1
        # too (HA 2026.8); the flags simply went unnoticed until 2026.9 used them.
        #
        # Every flag is a computed property, so read defensively: a library that
        # renames or drops one must degrade to None (card falls back to the
        # `dock_type` tier), never raise mid-poll.
        dock_features = getattr(
            getattr(getattr(coord, "properties_api", None), "device_features", None),
            "dock_features",
            None,
        )

        def _cap(attr: str) -> bool | None:
            if dock_features is None:
                return None
            try:
                val = getattr(dock_features, attr, None)
            except Exception as err:  # noqa: BLE001 - a capability must never break the poll
                _LOGGER.debug("AnyVac: dock feature %s unreadable: %s", attr, err)
                return None
            return bool(val) if val is not None else None

        data["dock_status"]["features"] = {
            "has_dock": _cap("has_dock"),
            "is_collectable": _cap("is_collectable"),
            "is_washable": _cap("is_washable"),
            "is_dryable": _cap("is_dryable"),
        }
        # Which dock action is running right now (docs/14 rule 1 — the card is a
        # view, it does not re-derive state). Mirrors HA 2026.9's dock switches
        # 1:1: emptying/washing come from the raw status state, drying from
        # `dry_status`. `state_name` is the same value already published as
        # `status_state`, so this adds no new source of truth — it just names the
        # three phases the Dock sheet has buttons for.
        data["dock_status"]["running"] = {
            "empty": state_name == "emptying_the_bin" if state_name else False,
            "wash": state_name in WASH_STATES if state_name else False,
            "dry": (
                bool(data["dock_status"]["dry_status"])
                if data["dock_status"]["dry_status"] is not None
                else None
            ),
        }
        # Mop wash cadence (docs/23 §6, docs/26 §3 "vrstva A" item 1) — a separate
        # trait from `status`, only populated for docks that actually support the
        # wash cycle (`dock_features.is_washable`, e.g. S8 MaxV Ultra; None on an
        # empty-only dock like S7 MaxV or no dock at all, S6). Live-verified
        # 2026-07-31 against the user's own S8 (Claude in Chrome, config entry
        # diagnostics JSON — `vacuum.send_command` does not return response data,
        # docs/26 §2 vrstva A caveat, so the diagnostics download was the only way
        # to see the raw payload): ``washInterval`` is in **seconds** (900 == the
        # app's "wash every 15 min" setting, matching the app's 10/15/20/25 min
        # options), NOT minutes — do not "fix" this back to raw minutes.
        # ``smartWash`` is a 0/1 toggle for the app's dirt-sensing auto mode vs.
        # this fixed interval; the planner applies wash_interval_min as a best-
        # effort average cadence either way (docs/23 §6 — no dirt signal available
        # to do better), which is why it's surfaced separately for the card/debug
        # rather than folded silently into a single opaque number.
        smart_wash = getattr(
            getattr(coord, "properties_api", None), "smart_wash_params", None
        )
        wash_interval_s = getattr(smart_wash, "wash_interval", None)
        data["dock_status"]["wash_interval_min"] = (
            round(wash_interval_s / 60, 2)
            if isinstance(wash_interval_s, (int, float))
            else None
        )
        data["dock_status"]["smart_wash_enabled"] = (
            bool(getattr(smart_wash, "smart_wash", None))
            if smart_wash is not None
            else None
        )
        # Dry/wet MODE SIGNAL: "wet" only when a water level is active AND the mop
        # carriage is actually attached (docs/13 B2 — water set + mop pad removed used
        # to record a dry clean as wet). python-roborock only knows
        # `water_box_carriage_status` (0/1) — the `is_water_box_carriage_attached`
        # this once read does not exist (docs/49, P1), so the "no carriage → dry"
        # branch never ran. Unknown attachment (None) keeps the water-mode verdict.
        # This is only the knob: the verdict about a RUN is `resolve_run_kind`.
        water_active = bool(water_name) and not _mode_is_off(water_name)
        # The robot says outright that no water flows (docs/52 O3).
        data["water_off"] = water_name is not None and _mode_is_off(water_name)
        carriage = _s("water_box_carriage_status")
        attached = None if carriage is None else bool(carriage)
        data["clean_type"] = (
            "wet" if water_active and (attached is None or bool(attached)) else "dry"
        )
        # Is the robot actually VACUUMING (suction on)? A mop-only pass (fan "off")
        # must not paint the dry layer / dry coverage (docs/16 field finding: an S8
        # wet clean filled dry cells because its trajectory was counted as dry).
        fan_name = _s("fan_speed_name")
        if not data["in_cleaning"]:
            # Same session-gating as ``transit``: a docked robot still reports its last
            # fan speed, which is not "vacuuming".
            data["vacuuming"] = False
        elif fan_name is not None:
            data["vacuuming"] = not _mode_is_off(fan_name)
        else:
            data["vacuuming"] = data["clean_type"] == "dry"
        vr = data.get("vacuum_room")
        if vr is not None and not data.get("vacuum_room_name"):
            data["vacuum_room_name"] = names.get(vr)

        duid = getattr(coord, "duid", None) or "unknown"
        # Has the mop mopped since the dock last washed it? The firmware washes
        # before a task from the dock when it has, and the runner pre-washes
        # while the robot waits (jobrunner `_maybe_prewash`). Unknown (None)
        # after a restart until one of the two is seen.
        dirty = getattr(self, "_mop_dirty", None) if self is not None else None
        if isinstance(dirty, dict):
            if data.get("status_state") in ("washing_the_mop", "washing_the_mop_2"):
                dirty[duid] = False
            elif data.get("in_cleaning") and data["clean_type"] == "wet" and not data.get("water_off") \
                    and data.get("status_state") not in ("returning_home", "docking", "charging", "charging_complete", "idle", "paused"):
                dirty[duid] = True
            data["mop_dirty"] = dirty.get(duid)
        since = getattr(self, "_mop_since_wash", None) if self is not None else None
        if isinstance(since, dict):
            t_now = dt_util.utcnow()
            prev = since.get(duid)
            mins = prev[0] if prev else None
            state_now = data.get("status_state")
            if state_now in WASH_STATES:
                mins = 0.0
            elif (
                prev is not None and mins is not None and data.get("in_cleaning")
                and data["clean_type"] == "wet" and not data.get("water_off")
                and state_now in ACTIVE_CLEAN_STATES
            ):
                step = (t_now - prev[1]).total_seconds() / 60
                if 0 < step <= MOP_COUNT_GAP_MAX_MIN:
                    mins += step
            since[duid] = [mins, t_now]
            data["mop_min_since_wash"] = None if mins is None else round(mins, 2)
        slug = getattr(coord, "duid_slug", None) or duid
        name = getattr(getattr(coord, "device", None), "name", None) or slug
        return AnyVacDevice(duid=duid, slug=slug, name=name, data=data)
