"""Setting presets per vacuum: the "how" of a clean (1.67.0).

A preset is a named bundle of the settings a clean is sent with — suction,
mop mode, mop intensity, passes. Each vacuum has a list of them and one
chosen ("active"). They used to live in the AnyVac card's config, and only
the card sent them (as `settings`), so a clean started from another card, an
automation or a voice assistant ran with whatever the robot's firmware had
(field 2026-11-28: S7 in quiet, S8 with the suction on, S6 one pass).

The integration owns them now: `anyvac.clean` / `anyvac.plan` without
`settings` use each vacuum's chosen preset, and `preset` on the call picks one
by name. An explicit `settings` entry for a vacuum and pass still wins.
"""

from __future__ import annotations

from typing import Any

FIELDS: tuple[str, ...] = ("fan_speed", "mop_mode", "mop_intensity")
MAX_PRESETS = 8
MAX_REPEAT = 3


def normalize(presets: Any) -> list[dict[str, Any]]:
    """A clean list: ids unique and non-empty, labels default to the id,
    empty values dropped, repeat 1..3. Raises ValueError on a bad list."""
    if not isinstance(presets, list):
        raise ValueError("presets must be a list")
    if len(presets) > MAX_PRESETS:
        raise ValueError(f"at most {MAX_PRESETS} presets per vacuum")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, p in enumerate(presets):
        if not isinstance(p, dict):
            raise ValueError(f"preset {i} is not an object")
        pid = str(p.get("id") or "").strip()
        if not pid:
            raise ValueError(f"preset {i} has no id")
        if pid in seen:
            raise ValueError(f"duplicate preset id {pid!r}")
        seen.add(pid)
        item: dict[str, Any] = {"id": pid, "label": str(p.get("label") or pid).strip() or pid}
        if p.get("icon"):
            item["icon"] = str(p["icon"])
        for k in FIELDS:
            if p.get(k) not in (None, ""):
                item[k] = str(p[k])
        if p.get("repeat") not in (None, ""):
            item["repeat"] = max(1, min(MAX_REPEAT, int(p["repeat"])))
        out.append(item)
    return out


def find(presets: list[dict[str, Any]], ref: str | None) -> dict[str, Any] | None:
    """A preset by id, else by label (case-insensitive)."""
    if not ref:
        return None
    ref = str(ref)
    for p in presets:
        if p.get("id") == ref:
            return p
    low = ref.casefold()
    for p in presets:
        if str(p.get("label") or "").casefold() == low:
            return p
    return None


def active(presets: list[dict[str, Any]], active_id: str | None) -> dict[str, Any] | None:
    """The chosen preset, the first one when the choice is gone or unset."""
    return find(presets, active_id) if active_id and find(presets, active_id) else (presets[0] if presets else None)


def settings_for(preset: dict[str, Any] | None, kind: str) -> dict[str, Any]:
    """What a pass of `kind` is sent with: suction and passes always, the mop
    only for a wet pass (a dry pass forces the water off anyway)."""
    if not preset:
        return {}
    s: dict[str, Any] = {}
    if preset.get("fan_speed"):
        s["fan_speed"] = preset["fan_speed"]
    if kind == "wet":
        for k in ("mop_mode", "mop_intensity"):
            if preset.get(k):
                s[k] = preset[k]
    if int(preset.get("repeat") or 1) > 1:
        s["repeat"] = int(preset["repeat"])
    return s
