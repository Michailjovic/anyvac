"""The firmware's mid-task mop wash is not the end of the task (1.69.0).

Field 2026-12-10: S8 (wash every 15 min, by time) chained Kitchen, Corridor
and Bathroom on its way home without docking. At 15.2 min of mopping it drove
home in the middle of Bathroom (``returning_home``, battery high), washed and
finished the room on its own. AnyVac read the turn home as the end of the
task: Bathroom was reported not started, the job ended, and the resumed rest
came out as two extra ``run_finished``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.anyvac.coordinator import AnyVacCoordinator
from tests.test_dock_status_and_modes import _rb_coordinator
from tests.test_run_vs_sortie import HALF, HALL, _clean, _device, _new_coordinator, _poll

UTC = timezone.utc
DOCK = {"wash_interval_min": 15.0, "smart_wash_enabled": False}


@pytest.fixture
def clock():
    from tests.test_run_vs_sortie import _Clock
    return _Clock(datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC))


def _wet(**kw):
    return dict(clean_type="wet", mop_dirty=True, dock_status=dict(DOCK), **kw)


def _turn_home(coord, clock, mins, **kw):
    _poll(coord, _device("s8", status_state="returning_home", transit=True, battery=80,
                         _path_dry=HALL[:HALF], **_wet(mop_min_since_wash=mins), **kw))
    clock.advance(seconds=20)


def _finished(coord):
    return [d for n, d in coord.hass.bus.events if n == "anyvac_clean_finished"]


def test_turn_home_at_the_wash_interval_keeps_the_task_open(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s8", {"Hall"})
    coord.set_task_item("s8", {"Hall"})
    _clean(coord, clock, "s8", HALL[:HALF], "Hall", 1, **_wet(mop_min_since_wash=14.0))
    _turn_home(coord, clock, 14.6)
    assert _finished(coord) == []
    assert coord._task_open["s8"] is True
    # Washes at the dock, `in_cleaning` stays on, then finishes the room.
    _poll(coord, _device("s8", status_state="washing_the_mop", transit=True, _path_dry=HALL[:HALF],
                         **_wet(mop_min_since_wash=0.0)))
    clock.advance(minutes=5)
    _clean(coord, clock, "s8", HALL, "Hall", 1, **_wet(mop_min_since_wash=1.0))
    assert _finished(coord) == []
    _turn_home(coord, clock, 3.0)
    (done,) = _finished(coord)
    assert [r["room"] for r in done["rooms_result"]] == ["Hall"]


def test_turn_home_well_before_the_interval_ends_the_task(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    _clean(coord, clock, "s8", HALL, "Hall", 1, **_wet(mop_min_since_wash=8.0))
    _turn_home(coord, clock, 9.0)
    assert len(_finished(coord)) == 1


def test_a_room_finished_just_before_the_interval_closes_at_once(monkeypatch, clock) -> None:
    """Field 2026-12-24: Bedroom over 14.0 min after the last wash (interval
    15) stayed open until the wash at the dock was done, 6.5 min later."""
    coord = _new_coordinator(monkeypatch, clock)
    _clean(coord, clock, "s8", HALL, "Hall", 1, **_wet(mop_min_since_wash=13.5))
    _turn_home(coord, clock, 14.0)
    assert len(_finished(coord)) == 1


@pytest.mark.parametrize("dock", [
    {"wash_interval_min": 15.0, "smart_wash_enabled": True},   # dirt sensing: no signal
    {"wash_interval_min": None, "smart_wash_enabled": False},  # no washing dock
    {},
])
def test_no_prediction_without_a_by_time_interval(monkeypatch, clock, dock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    _clean(coord, clock, "s8", HALL, "Hall", 1, clean_type="wet", mop_dirty=True,
           mop_min_since_wash=14.9, dock_status=dock)
    _poll(coord, _device("s8", status_state="returning_home", transit=True, battery=80, _path_dry=HALL,
                         clean_type="wet", mop_dirty=True, mop_min_since_wash=15.1, dock_status=dock))
    assert len(_finished(coord)) == 1


def test_a_wrong_guess_closes_when_the_robot_stops(monkeypatch, clock) -> None:
    """Predicted a mid-task wash, but the task was done: it closes after the
    dock's wash, when `in_cleaning` falls."""
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s8", {"Hall"})
    coord.set_task_item("s8", {"Hall"})
    _clean(coord, clock, "s8", HALL, "Hall", 1, **_wet(mop_min_since_wash=14.5))
    _turn_home(coord, clock, 14.9)
    assert _finished(coord) == []
    _poll(coord, _device("s8", status_state="washing_the_mop", transit=True, _path_dry=HALL,
                         **_wet(mop_min_since_wash=0.0)))
    _poll(coord, _device("s8", in_cleaning=False, status_state="charging", _path_dry=HALL,
                         **_wet(mop_min_since_wash=0.0)))
    assert len(_finished(coord)) == 1
    assert coord._mid_wash == {}


def test_a_job_task_harvested_after_the_job_is_not_a_run_of_its_own(monkeypatch, clock) -> None:
    """The second and third `run_finished` of the field test: the job's task
    was learned after the job had ended and came back as a run without a job."""
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"})
    _clean(coord, clock, "s6", HALL, "Hall", 1)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, battery=80, _path_dry=HALL))
    assert "s6" in coord._harvest_pending
    coord.set_job_rooms("s6", None)  # the job ends
    clock.advance(seconds=20)
    # The robot goes on with a task of its own before the next map.
    _clean(coord, clock, "s6", HALL, "Hall", 1)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, battery=80, _path_dry=HALL))
    clock.advance(seconds=20)
    _poll(coord, _device("s6", in_cleaning=False, status_state="charging", _path_dry=HALL))
    _poll(coord, _device("s6", in_cleaning=False, status_state="charging", _path_dry=HALL))
    assert coord.hass.bus.names().count("anyvac_run_finished") == 1


# ---- the mopping count itself (`_extract_device`) ---------------------------------


def _extract(fake, clock, monkeypatch, state, **status):
    monkeypatch.setattr("custom_components.anyvac.coordinator.dt_util.utcnow", lambda: clock.now)
    rb = _rb_coordinator(status=dict(in_cleaning=1, state_name=state, water_mode_name="standard",
                                     water_box_carriage_status=1, fan_speed_name="off", battery=90, **status))
    return AnyVacCoordinator._extract_device(fake, rb).data


def test_the_count_is_mopping_task_time_since_the_last_wash(monkeypatch, clock) -> None:
    fake = SimpleNamespace(_mop_dirty={}, _mop_since_wash={}, _expose_legacy_mm=False, hass=None)
    d = _extract(fake, clock, monkeypatch, "segment_cleaning")
    assert d["mop_min_since_wash"] is None  # no wash seen yet: unknown
    d = _extract(fake, clock, monkeypatch, "washing_the_mop")
    assert d["mop_min_since_wash"] == 0.0
    for _ in range(10):  # 10 min mopping, a snapshot a minute
        clock.advance(minutes=1)
        d = _extract(fake, clock, monkeypatch, "segment_cleaning")
    assert d["mop_min_since_wash"] == pytest.approx(10.0, abs=0.01)
    clock.advance(minutes=1)
    d = _extract(fake, clock, monkeypatch, "returning_home")  # driving home: not mopping
    clock.advance(minutes=5)  # a gap: not counted
    d = _extract(fake, clock, monkeypatch, "segment_cleaning")
    assert d["mop_min_since_wash"] == pytest.approx(10.0, abs=0.01)
    clock.advance(minutes=1)
    d = _extract(fake, clock, monkeypatch, "washing_the_mop")
    assert d["mop_min_since_wash"] == 0.0


# ---- second field test of the day (1.69.0, HA restarted mid-job) ------------------


def test_a_task_the_job_sent_is_a_job_task_without_the_job_scope(monkeypatch, clock) -> None:
    """After the restart the coordinator had no job scope for S8; its Kitchen
    task came out once more as a run of its own when S8 docked."""
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_task_item("s6", {"Hall"}, 2)
    _clean(coord, clock, "s6", HALL, "Hall", 1)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, battery=80, _path_dry=HALL))
    coord.set_task_item("s6", None)  # the runner took the result
    clock.advance(seconds=20)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, battery=80, _path_dry=HALL))
    _poll(coord, _device("s6", in_cleaning=False, status_state="charging", _path_dry=HALL))
    assert "anyvac_run_finished" not in coord.hass.bus.names()


def test_passes_come_from_the_job_when_the_robot_does_not_report_them(monkeypatch, clock) -> None:
    """S6 and S7 MaxV carry no `repeat` in their status: 2 passes read as 1."""
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"}, 2)
    _clean(coord, clock, "s6", HALL, "Hall", 1)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, battery=80, _path_dry=HALL))
    (done,) = _finished(coord)
    assert done["rooms_result"][0]["passes"] == 2


def test_the_robots_own_repeat_wins(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"}, 2)
    _clean(coord, clock, "s6", HALL, "Hall", 1, repeat=1)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, battery=80, _path_dry=HALL, repeat=1))
    (done,) = _finished(coord)
    assert done["rooms_result"][0]["passes"] == 1
