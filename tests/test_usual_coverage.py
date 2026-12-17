"""docs/55 §9 (1.80.2): thresholds relative to a robot's usual coverage.

Field 2026-12-17: S7 MaxV always ends the Bathroom at ~70 % of the geometric
floor — the map shows the shower tray, the robot never gets over its step.
"Finished despite the error" (80 %) must then mean 80 % of ~70 %.
"""
from __future__ import annotations

from types import SimpleNamespace

from custom_components.anyvac import coordinator as cmod
from custom_components.anyvac import reach as reachmod
from custom_components.anyvac import typical


def test_usual_is_the_median_of_the_last_five() -> None:
    s: list[float] = []
    for f in (70, 72, 68):
        s = typical.add_sample(s, f)
    assert typical.usual(s) == 70
    assert typical.usual(s[:2]) is None  # too few
    # A smaller room (a new sofa) takes over within five cleans.
    for f in (55, 54, 56, 55, 55):
        s = typical.add_sample(s, f)
    assert s == [55, 54, 56, 55, 55] and typical.usual(s) == 55
    assert typical.scaled(80, 70) == 56 and typical.scaled(80, None) == 80


def _coord(floors: dict[str, int], *, error: str | None = None, interrupted: bool = False,
           samples: dict | None = None):
    c = object.__new__(cmod.AnyVacCoordinator)
    c._typical = samples or {}
    c._task_item = {"s7": {"Bathroom"}}
    c._floors = lambda duid, room: dict(floors)
    c._room_error = lambda duid, room: error
    c._task_interrupted = lambda duid: interrupted
    return c, SimpleNamespace(duid="s7")


BATH = {"s7": {"Bathroom": {"dry": [70, 71, 69, 70, 72]}}}


def test_error_room_finished_at_its_usual_coverage_counts_as_done() -> None:
    c, dev = _coord({"dry": 68}, error="vertical_bumper_pressed", samples=BATH)
    assert c._error_incomplete(dev, "Bathroom") is None
    c, dev = _coord({"dry": 68}, error="vertical_bumper_pressed")  # nothing learned yet
    assert c._error_incomplete(dev, "Bathroom") == "vertical_bumper_pressed"
    c, dev = _coord({"dry": 40}, error="vertical_bumper_pressed", samples=BATH)
    assert c._error_incomplete(dev, "Bathroom") == "vertical_bumper_pressed"


def test_interrupted_and_early_turn_use_the_usual_coverage_too() -> None:
    c, dev = _coord({"dry": 60}, interrupted=True, samples=BATH)
    assert c._error_incomplete(dev, "Bathroom") is None  # 60 >= 80 % of 70
    c, dev = _coord({"dry": 30}, samples=BATH)
    assert c._error_incomplete(dev, "Bathroom") == "stopped_early"  # 30 < 50 % of 70
    c, dev = _coord({"dry": 40}, samples=BATH)
    assert c._error_incomplete(dev, "Bathroom") is None  # 40 >= 35


def test_only_finished_error_free_rooms_teach() -> None:
    c = object.__new__(cmod.AnyVacCoordinator)
    c._typical = {}
    c._task_rooms_done = {"s7": {"Bathroom", "Hall"}}
    c._floors = lambda duid, room: {"Bathroom": {"dry": 70}, "Hall": {"dry": 95}, "Kitchen": {"dry": 30}}[room]
    c._typical_store = None
    c._note_typical("s7", [
        {"room": "Bathroom", "cleaned": True},
        {"room": "Hall", "cleaned": True, "error": "robot_trapped"},
        {"room": "Kitchen", "cleaned": True, "incomplete": True},
    ])
    assert c._typical == {"s7": {"Bathroom": {"dry": [70.0]}}}


def test_reach_record_follows_the_usual_coverage() -> None:
    reach = set(range(100))
    cells = set(range(65))
    assert reachmod.make_record(cells, reach, segment_id=1, kinds=["dry"], map_index=0, at="t") is None
    rec = reachmod.make_record(cells, reach, segment_id=1, kinds=["dry"], map_index=0, at="t",
                               min_floor=typical.scaled(80, 70) / 100)
    assert rec is not None and rec["floor_pct"] == 65


def test_stored_samples_are_read_defensively() -> None:
    raw = {"s7": {"Bathroom": {"dry": [70, "x", 71], "mop": [1]}, "Bad": 3}, "x": None}
    assert typical.clean_payload(raw) == {"s7": {"Bathroom": {"dry": [70.0, 71.0]}}}
