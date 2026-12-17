"""Can the robot mop right now? (docs/57 §12, 1.81.0)

Before a wet item is sent, the robot and its dock are checked: a mop or water
tank that is not in, a robot out of water, an empty clean-water tank, a full
dirty-water tank or a water-related dock error. While one of these holds, the
wet item waits (`held: "station"`) and goes on its own once the state clears —
instead of being sent, failing on the robot and ending blocked as
`water_shortage` (until 1.80).

Inspired by Vacuum Orchestrator (stops mopping before it starts) and
roborock-vacuum-map-card (pre-start checks), both read in docs/57.

Every signal is optional: a robot or dock that does not report one is not
held by it (AnyVac stays universal — no per-model exceptions).
"""

from __future__ import annotations

from typing import Any

# Dock error names (`RoborockDockErrorCode`) that stop mopping, mapped onto the
# reason this module reports. Other dock errors (dust bin, duct, brush) do not
# keep a mop from working — the dock card still shows them.
_WET_DOCK_ERRORS: dict[str, str] = {
    "water_empty": "clean_water_empty",
    "waste_water_tank_full": "dirty_water_full",
    "dirty_tank_latch_open": "dirty_tank_open",
    "cleaning_tank_full_or_blocked": "dock_tray_blocked",
}

# Every reason `wet_block` can return (the card translates these).
REASONS: tuple[str, ...] = (
    "mop_missing",
    "water_box_missing",
    "water_shortage",
    "clean_water_empty",
    "clean_water_refill_error",
    "dirty_water_full",
    "dirty_water_drain_error",
    "dirty_tank_open",
    "dock_tray_blocked",
)

# Short English text per reason (job warnings, logs). The card has its own,
# translated words.
TEXT: dict[str, str] = {
    "mop_missing": "the mop is not attached",
    "water_box_missing": "the water tank is not in",
    "water_shortage": "the robot is out of water",
    "clean_water_empty": "the clean water tank is empty",
    "clean_water_refill_error": "the clean water does not refill",
    "dirty_water_full": "the dirty water tank is full",
    "dirty_water_drain_error": "the dirty water does not drain",
    "dirty_tank_open": "the dirty water tank is not closed",
    "dock_tray_blocked": "the dock tray is full or blocked",
}


def _off(value: Any) -> bool:
    """A 0/1 status that reads 0 (not attached). None = not reported."""
    if value is None or isinstance(value, str):
        return False
    try:
        return int(value) == 0
    except (TypeError, ValueError):
        return False


def wet_block(dd: dict[str, Any] | None) -> str | None:
    """Why this robot cannot mop right now, or None.

    `dd` is one robot's device data (`AnyVacDevice.data`): `mop_signal` and
    `dock_status` from the coordinator (python-roborock `status`, the same
    fields the core binary sensors read).
    """
    if not dd:
        return None
    ms = dd.get("mop_signal") or {}
    ds = dd.get("dock_status") or {}
    feats = ds.get("features") or {}
    if _off(ms.get("water_box_carriage_status")):
        return "mop_missing"
    if _off(ms.get("water_box_status")):
        return "water_box_missing"
    # A washing dock refills the robot's own tank before it mops: then only
    # the dock's tanks count (an emptied robot tank after a clean is normal).
    if not feats.get("is_washable") and ds.get("water_shortage_status"):
        return "water_shortage"
    clean = ds.get("clean_water_box")
    if clean and clean != "okay":
        return "clean_water_refill_error" if clean == "refill_error" else "clean_water_empty"
    dirty = ds.get("dirty_water_box")
    if dirty and dirty != "okay":
        return "dirty_water_drain_error" if dirty == "drain_error" else "dirty_water_full"
    dock_error = ds.get("dock_error")
    if dock_error in _WET_DOCK_ERRORS:
        return _WET_DOCK_ERRORS[dock_error]
    return None


def text(reason: str | None) -> str:
    return TEXT.get(reason or "", reason or "")
