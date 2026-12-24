"""docs/58 — faults of the measurement found in the 2026-12-24 audit (1.84.0)."""

from __future__ import annotations

import custom_components.anyvac.coordinator as coordmod
from tests.test_run_vs_sortie import HALF, HALL, _device, _new_coordinator, _poll, clock  # noqa: F401


def test_restart_mid_room_does_not_teach(monkeypatch, clock):
    monkeypatch.setattr(coordmod, "MID_TASK_PATH_MM", 5000.0)  # the test hall is small
    c = _new_coordinator(monkeypatch, clock)
    c._estimates = {"s6": {"Hall": {"dry": 20.0}}}
    c.set_job_rooms("s6", {"Hall"})
    c.set_task_item("s6", {"Hall"}, 1)
    n = len(HALL)
    for i in (int(n * 0.8), int(n * 0.9), n):
        _poll(
            c, _device("s6", vacuum_room_name="Hall", status_state="segment_cleaning", battery=80, _path_dry=HALL[:i])
        )
        clock.advance(minutes=1)
    _poll(
        c,
        _device(
            "s6", vacuum_room_name="Hall", status_state="returning_home", transit=True, battery=80, _path_dry=HALL
        ),
    )
    clock.advance(minutes=1)
    _poll(c, _device("s6", in_cleaning=False, _path_dry=HALL))
    assert c._estimates["s6"]["Hall"]["dry"] == 20.0


def test_next_rooms_repeat_does_not_grade_the_last(monkeypatch, clock):
    c = _new_coordinator(monkeypatch, clock)
    c.set_job_rooms("s6", {"Hall", "Kitchen"})
    c.set_task_item("s6", {"Hall"}, 2)
    path = HALL + [dict(p) for p in reversed(HALL)]
    i = 0
    while i < len(path):
        i = min(len(path), i + 8)
        _poll(
            c, _device("s6", vacuum_room_name="Hall", status_state="segment_cleaning", battery=80, _path_dry=path[:i])
        )
        clock.advance(minutes=1)
    _poll(
        c,
        _device(
            "s6", vacuum_room_name="Hall", status_state="returning_home", transit=True, battery=80, _path_dry=path
        ),
    )
    c.set_task_item("s6", {"Kitchen"}, 1)  # the runner sends the next room at once
    clock.advance(seconds=30)
    _poll(
        c,
        _device(
            "s6", vacuum_room_name="Hall", status_state="returning_home", transit=True, battery=80, _path_dry=path
        ),
    )
    clock.advance(seconds=30)
    _poll(c, _device("s6", vacuum_room_name="Hall", status_state="segment_cleaning", battery=80, _path_dry=path))
    r = c._last_calib["s6"]
    assert r["passes"] == 2


def test_room_done_not_before_the_room_is_done(monkeypatch, clock):
    """S8: Hall is mopped in two legs with a mid-task wash; the dock is in Kitchen."""
    c = _new_coordinator(monkeypatch, clock)
    c.set_job_rooms("s8", {"Hall"})
    c.set_task_item("s8", {"Hall"}, 1)
    half = HALL[:HALF]
    dock = {"x": 1500, "y": 500}

    def p(path, room, state, **k):
        _poll(
            c,
            _device(
                "s8",
                vacuum_room_name=room,
                status_state=state,
                battery=80,
                _path_dry=path,
                _path_wet=path,
                vacuuming=False,
                transit=state in ("going_to_wash_the_mop", "washing_the_mop"),
                target_segments=[1],
                clean_type="wet",
                **k,
            ),
        )
        d = [e for e in c.hass.bus.events if e[0] == "anyvac_room_done"]
        clock.advance(seconds=30)
        return d

    for i in range(6, HALF + 1, 6):
        p(HALL[:i], "Hall", "segment_cleaning")
    p(half, "Hall", "going_to_wash_the_mop")
    p(half + [dock], "Kitchen", "washing_the_mop")
    way = [dict(x=1500 - i * 100, y=500) for i in range(0, 8)]
    p(half + [dock] + way[:3], "Kitchen", "segment_cleaning")
    d = p(half + [dock] + way[:6], "Kitchen", "segment_cleaning")
    early = len(d)
    full = half + [dock] + way + HALL[HALF:]
    for i in range(HALF + 15, len(full) + 1, 6):
        p(full[:i], "Hall", "segment_cleaning")
    p(full, "Hall", "returning_home")
    assert early == 0
