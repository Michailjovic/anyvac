"""1.84.1 (field 2026-12-24): Bedroom added to a running job went to S6, still
in the middle of the Kitchen, while S7 stood free in its dock."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from custom_components.anyvac import planner as planner_mod
from custom_components.anyvac import services

from .test_planner_order import _planner

EST = {"s6": {"Bedroom": {"dry": 27.0}}, "s7": {"Bedroom": {"dry": 29.0}}}


def _rooms(p):
    _items, plan = p.build_tasks(["Bedroom"], "dry", vacuums={"dry": ["vacuum.s6", "vacuum.s7"]})
    return plan["dry"], plan["eta_min"]


def test_an_added_room_goes_to_the_robot_that_is_done_with_it_first(monkeypatch) -> None:
    monkeypatch.setattr(planner_mod, "selects_for_duid", lambda hass, duid: {})
    p = _planner(EST, {})
    assert _rooms(p)[0] == {"vacuum.s6": ["Bedroom"]}
    p.ahead = {"s6": 7.0}
    assert _rooms(p) == ({"vacuum.s7": ["Bedroom"]}, 29)
    # A robot that is nearly through keeps the room.
    p.ahead = {"s6": 1.0}
    assert _rooms(p)[0] == {"vacuum.s6": ["Bedroom"]}


def test_minutes_ahead_come_from_the_live_queue(monkeypatch) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(services.dt_util, "utcnow", lambda: now)
    at = lambda m: (now + timedelta(minutes=m)).isoformat()  # noqa: E731
    jp = {"queues": {
        "vacuum.s6": {"items": [{"state": "done", "finish_at": at(90)}, {"state": "active", "finish_at": at(7)}]},
        "vacuum.s7": {"items": [{"state": "queued", "finish_at": None}]},
    }}
    ahead = services._minutes_ahead(_planner(EST, {}), SimpleNamespace(job_progress=jp))
    assert ahead == {"s6": 7.0}
    assert services._minutes_ahead(_planner(EST, {}), SimpleNamespace(job_progress={"active": False})) == {}
