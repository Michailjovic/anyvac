"""docs/59 (1.84.0): a room's time is the time of its task."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import custom_components.anyvac.coordinator as coordmod
from custom_components.anyvac import roomtime as rt
from custom_components.anyvac.coordinator import ACTIVE_CLEAN_STATES as ACTIVE
from custom_components.anyvac.planner import CleanPlanner
from tests.test_run_vs_sortie import HALF, HALL, _device, _new_coordinator, _poll, clock  # noqa: F401

T = datetime(2026, 12, 21, 12, 28, 45, tzinfo=timezone.utc)
# S8 MaxV Ultra, Living room, mop deep+, 2 passes — as recorded on 2026-12-21.
S8_LIVING = [
    ("washing_the_mop", 2.4), ("segment_cleaning", 15.75), ("going_to_wash_the_mop", 1.3),
    ("washing_the_mop", 5.63), ("segment_cleaning", 16.25), ("going_to_wash_the_mop", 0.97),
    ("washing_the_mop", 5.62), ("segment_cleaning", 15.93), ("going_to_wash_the_mop", 1.27),
    ("washing_the_mop", 5.63), ("segment_cleaning", 7.12), ("returning_home", 0.9),
]


def _log(rows, t0=T):
    log, t = rt.StateLog(), t0
    for state, minutes in rows:
        log.note(t, state)
        t += timedelta(minutes=minutes)
    return log, t


def test_a_mop_room_longer_than_the_wash_interval_counts_all_its_legs() -> None:
    log, end = _log(S8_LIVING)
    start = log.active_since(T + timedelta(minutes=2.8), ACTIVE)  # noticed with the next map
    assert start == T + timedelta(minutes=2.4)
    # The robot's own counter said 3303 s for this clean.
    assert log.active_minutes(start, end, ACTIVE) == pytest.approx(3303 / 60, abs=0.2)


def test_a_log_that_starts_later_gives_no_time() -> None:
    log, end = _log(S8_LIVING[3:])
    assert log.active_minutes(T - timedelta(minutes=1), end, ACTIVE) is None


def test_the_log_forgets_old_states_but_keeps_the_one_running() -> None:
    log = rt.StateLog()
    log.note(T - timedelta(hours=20), "charging")
    log.note(T - timedelta(hours=10), "segment_cleaning")
    log.note(T, "returning_home")
    log.note(T, "returning_home")
    assert [s for _, s in log.rows] == ["segment_cleaning", "returning_home"]


def test_one_odd_clean_does_not_move_the_estimate() -> None:
    samples: list[float] = []
    for m in (29.0, 29.5, 87.0, 28.8):
        samples = rt.add_sample(samples, m)
    assert rt.typical(samples) == pytest.approx(29.2, abs=0.1)
    assert len(rt.add_sample(rt.add_sample(samples, 1), 2)) == rt.SAMPLES


def test_pace() -> None:
    rate, n = rt.pace({"A": 10.0, "B": 20.0, "C": 99.0}, {"A": 5.0, "B": 10.0, "C": 1.0}, but="C")
    assert (rate, n) == (2.0, 2)
    assert rt.pace({}, {}) == (None, 0)
    assert rt.old_value_is_off(7.0, 27.0) and not rt.old_value_is_off(20.0, 27.0)


def test_the_store_loads_defensively() -> None:
    raw = {"s8": {"Living": {"wet": [27, "x", 26.5], "dry": []}}, "bad": 3}
    assert rt.clean_payload(raw) == {"s8": {"Living": {"wet": [27.0, 26.5]}}}


def _mop_with_a_wash(c, clk, floor_share=1.0):
    """The Hall in two legs with a mid-task mop wash (8 + 4 min of cleaning)."""
    c.set_job_rooms("s8", {"Hall"})
    c.set_task_item("s8", {"Hall"}, 1)
    path = HALL[: int(len(HALL) * floor_share)]
    half = min(HALF, len(path))

    def p(points, state, minutes):
        _poll(c, _device("s8", vacuum_room_name="Hall", status_state=state, battery=80, vacuuming=False,
                         _path_dry=points, _path_wet=points, clean_type="wet", target_segments=[1],
                         transit=state != "segment_cleaning"))
        clk.advance(minutes=minutes)

    for i in range(1, 9):
        p(path[: half * i // 8], "segment_cleaning", 1)
    p(path[:half], "going_to_wash_the_mop", 1)
    p(path[:half], "washing_the_mop", 5)
    for i in range(1, 5):
        p(path[: half + (len(path) - half) * i // 4], "segment_cleaning", 1)
    p(path, "returning_home", 0.5)
    p(path, "returning_home", 0.5)
    _poll(c, _device("s8", in_cleaning=False, _path_dry=path, _path_wet=path))


def test_the_task_time_is_learned_without_the_wash(monkeypatch, clock) -> None:  # noqa: F811
    c = _new_coordinator(monkeypatch, clock)
    c._estimates = {"s8": {"Hall": {"wet": 3.0}}}  # learned from the first leg before 1.84.0
    _mop_with_a_wash(c, clock)
    assert c._estimates["s8"]["Hall"]["wet"] == pytest.approx(12.0, abs=0.1)
    done = [e[1] for e in c.hass.bus.events if e[0] == "anyvac_clean_finished"]
    assert done[0]["rooms_result"][0]["active_min"] == pytest.approx(12.0, abs=0.1)


def test_a_room_never_fully_covered_is_still_timed(monkeypatch, clock) -> None:  # noqa: F811
    """S8's mop reaches ~83 % of the Living room: the robot ended the room, so
    its time counts (until 1.83 it was refused as "completion < 100 %")."""
    c = _new_coordinator(monkeypatch, clock)
    _mop_with_a_wash(c, clock, floor_share=0.7)
    assert c._estimates["s8"]["Hall"]["wet"] == pytest.approx(12.0, abs=0.1)


def test_an_old_value_the_pace_contradicts_is_not_used(monkeypatch) -> None:
    est = {"s8": {"Kitchen": {"wet": 11.5}, "Hall": {"wet": 4.2}, "Living": {"wet": 7.0}, "Bath": {}}}
    measured = {"Kitchen", "Hall"}
    guess = {"Living": 26.0, "Bath": 3.5}
    p = object.__new__(CleanPlanner)
    p.coord = SimpleNamespace(
        rooms_estimate=est, estimate_measured=lambda d, r, k: r in measured,
        pace_estimate=lambda d, r, k: (guess.get(r), 2),
    )
    p.home_room_owners, p.home_room_id_by_name = {}, {}
    p.segments = {}
    p.devices = {}
    assert p._estimate("s8", "Kitchen", "wet", 2) == 23.0
    assert p._estimate("s8", "Living", "wet", 2) == 52.0  # not 14
    assert p._estimate("s8", "Bath", "wet", 1) == 3.5  # never cleaned: from its area


def test_state_pushes_reach_the_log(monkeypatch, clock) -> None:  # noqa: F811
    c = _new_coordinator(monkeypatch, clock)
    coord = SimpleNamespace(properties_api=SimpleNamespace(status=SimpleNamespace(state_name="segment_cleaning")))
    c._note_state_push("s8", coord)
    assert c._state_log("s8").rows[-1][1] == "segment_cleaning"
    assert coordmod.ACTIVE_CLEAN_STATES >= {"segment_cleaning"}
