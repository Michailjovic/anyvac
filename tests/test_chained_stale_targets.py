"""Field 2026-12-21: a chained task's map still names the previous room's
segment for ~40 s. That room must not become a target of the new task, or
the robot's drive through it steals the new room's time."""

from __future__ import annotations

from tests.test_run_vs_sortie import (  # noqa: F401 - shared harness + fixture
    HALL, KITCHEN, _clean, _device, _new_coordinator, _poll, _return, clock,
)


def _chain_into_kitchen(coord, clock) -> None:
    coord.set_job_rooms("s8", {"Hall", "Kitchen"})
    coord.set_task_item("s8", {"Hall"})
    _clean(coord, clock, "s8", HALL, "Hall", 1)
    _return(coord, clock, "s8", HALL, 1)
    coord.set_task_item("s8", {"Kitchen"})
    # The new firmware trajectory crosses Hall (well past the 1.5 m dwell)
    # before Kitchen, while the map still says the task is segment 1 (Hall).
    lead = [{"x": 100 + i * 100, "y": 500} for i in range(9)]
    path = lead + KITCHEN
    i = n = 0
    while i < len(path):
        i = min(len(path), i + 6)
        n += 1
        _poll(coord, _device("s8", vacuum_room_name="Hall" if i <= 9 else "Kitchen",
                             target_segments=[1] if n <= 3 else [2],
                             status_state="segment_cleaning", battery=80, _path_dry=path[:i]))
        clock.advance(seconds=30)


def test_the_previous_rooms_stale_segment_is_not_a_target(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    _chain_into_kitchen(coord, clock)
    run = coord._runs["s8"]
    assert run.activated == ["Kitchen"]
    assert coord._run_targets_seen["s8"] == {"Kitchen"}
    assert run.ignored.get("Hall", 0) > 0


def test_without_a_job_item_the_maps_segments_still_decide(monkeypatch, clock) -> None:
    """A clean from the app: no item, the firmware's segments are the targets."""
    coord = _new_coordinator(monkeypatch, clock)
    _clean(coord, clock, "s6", HALL, "Hall", 1)
    assert coord._run_targets_seen["s6"] == {"Hall"}
    assert coord._runs["s6"].activated == ["Hall"]
