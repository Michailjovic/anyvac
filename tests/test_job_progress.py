"""`job_progress` v2 (docs/52 §9.4, docs/44 F2): the card-facing snapshot of
the running job, built by the coordinator from the runner's queues with the
same timing model the plan uses (`planner.simulate_queues`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

import custom_components.anyvac.coordinator as coord_mod
from custom_components.anyvac.coordinator import AnyVacCoordinator
from custom_components.anyvac.planner import CHAIN_GAP_MIN

UTC = timezone.utc
T0 = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _coord(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> AnyVacCoordinator:
    monkeypatch.setattr(coord_mod.dt_util, "utcnow", clock)
    c = object.__new__(AnyVacCoordinator)
    c._pending_saves = {}
    c._job_state = None
    c.data = {}
    c.async_update_listeners = lambda: None  # type: ignore[method-assign]
    return c


def _it(id_: str, room: str, kind: str, state: str, est: float, **kw: Any) -> dict[str, Any]:
    return {"id": id_, "room": room, "rooms": [room], "kind": kind, "state": state, "est_min": est, **kw}


def _state(queues: dict[str, Any]) -> dict[str, Any]:
    return {"job_id": "j1", "started_at": T0, "mode": "both", "queues": queues, "warnings": []}


def _queues(s6_items, s8_items) -> dict[str, Any]:
    return {
        "s6": {"vacuum": "vacuum.s6", "batch": False, "items": s6_items, "phase": "cleaning", "wash": {}},
        "s8": {"vacuum": "vacuum.s8", "batch": False, "items": s8_items, "phase": "waiting_gate",
               "wash": {"mode": None}},
    }


def test_inactive_without_a_job(monkeypatch) -> None:
    assert _coord(monkeypatch, _Clock(T0)).job_progress == {"active": False}


def test_active_item_uses_live_coverage_and_gates_the_wet_robot(monkeypatch) -> None:
    clock = _Clock(T0 + timedelta(minutes=10))
    c = _coord(monkeypatch, clock)
    c.data = {"s6": SimpleNamespace(data={"rooms_progress": {"Living": {"dry_pct": 75}}})}
    c.set_job_state(_state(_queues(
        [_it("a", "Hall", "dry", "done", 6), _it("b", "Living", "dry", "active", 40)],
        [_it("c", "Living", "wet", "queued", 20)],
    )))
    jp = c.job_progress
    assert jp["active"] and jp["schema"] == 2 and jp["job_id"] == "j1"
    s6 = jp["queues"]["vacuum.s6"]["items"]
    assert [r["state"] for r in s6] == ["done", "active"]
    assert s6[1]["pct"] == 75
    # 25 % of 40 min left; the wet pass of Living waits for it, then 20 min.
    assert jp["eta_min_left"] == pytest.approx(10 + 20)
    wet = jp["queues"]["vacuum.s8"]["items"][0]
    assert wet["start_at"] == (clock.now + timedelta(minutes=10)).isoformat(timespec="seconds")
    # v1 fields stay for older cards.
    assert jp["rooms_total"] == 2 and jp["rooms_done"] == 1
    assert {r["state"] for r in jp["rooms"]} == {"done", "active", "queued"}
    assert jp["vacuums"]["vacuum.s6"]["room"] == "Living"
    assert jp["vacuums"]["vacuum.s8"]["next_room"] == "Living"


def test_removed_items_disappear_and_blocked_ones_keep_their_reason(monkeypatch) -> None:
    c = _coord(monkeypatch, _Clock(T0))
    c.set_job_state(_state(_queues(
        [_it("a", "Hall", "dry", "removed", 6), _it("b", "Bath", "dry", "queued", 4)],
        [_it("c", "Kitchen", "wet", "blocked", 10, reason="water_shortage")],
    )))
    jp = c.job_progress
    assert [r["id"] for r in jp["queues"]["vacuum.s6"]["items"]] == ["b"]
    blocked = jp["queues"]["vacuum.s8"]["items"][0]
    assert blocked["state"] == "blocked" and blocked["reason"] == "water_shortage"
    assert jp["eta_min_left"] == pytest.approx(4)


def test_chained_rooms_include_the_gap(monkeypatch) -> None:
    c = _coord(monkeypatch, _Clock(T0))
    c.set_job_state(_state({"s6": {"vacuum": "vacuum.s6", "items": [
        _it("a", "A", "dry", "queued", 5), _it("b", "B", "dry", "queued", 5)]}}))
    assert c.job_progress["eta_min_left"] == pytest.approx(10 + CHAIN_GAP_MIN, abs=0.1)


def test_clear_returns_to_inactive(monkeypatch) -> None:
    c = _coord(monkeypatch, _Clock(T0))
    c.set_job_state(_state({}))
    c.set_job_state(None)
    assert c.job_progress == {"active": False}


def test_job_progress_is_published_and_unrecorded() -> None:
    from custom_components.anyvac.sensor import AnyVacMapSensor

    assert "job_progress" in AnyVacMapSensor._unrecorded_attributes


def test_a_waiting_wet_item_names_the_robots_it_waits_for(monkeypatch) -> None:
    """The card's lock ("after S6", docs/52 §5 item 3): a queued wet item lists
    the robots whose dry pass of the same room is not over yet."""
    c = _coord(monkeypatch, _Clock(T0))
    c.set_job_state(_state(_queues(
        [_it("a", "Hall", "dry", "done", 6), _it("b", "Living", "dry", "active", 40),
         _it("x", "Pantry", "dry", "blocked", 3, reason="error")],
        [_it("c", "Hall", "wet", "queued", 8), _it("d", "Living", "wet", "queued", 20),
         _it("e", "Pantry", "wet", "queued", 3), _it("f", "Living", "wet", "done", 2)],
    )))
    wet = {r["id"]: r for r in c.job_progress["queues"]["vacuum.s8"]["items"]}
    assert wet["c"]["waits_for"] == []            # Hall's dry pass is done
    assert wet["d"]["waits_for"] == ["vacuum.s6"]  # Living is still being vacuumed
    assert wet["e"]["waits_for"] == []            # a blocked dry pass opens the gate
    assert "waits_for" not in wet["f"]            # only queued wet items carry it
    dry = c.job_progress["queues"]["vacuum.s6"]["items"]
    assert all("waits_for" not in r for r in dry)


def test_a_room_under_way_keeps_its_real_start(monkeypatch) -> None:
    """Field 2026-12-10: the active room's `start_at` moved to "now" with every
    publish (the model runs from now over what is left). It is the time the
    robot took the room; the finish still comes from the model."""
    clock = _Clock(T0 + timedelta(minutes=10))
    c = _coord(monkeypatch, clock)
    took = (T0 + timedelta(minutes=2)).isoformat(timespec="seconds")
    c.set_job_state(_state(_queues(
        [_it("b", "Living", "dry", "active", 40, accepted_at=took, sent_at=T0.isoformat())],
        [_it("s", "Hall", "wet", "sent", 5, sent_at=(T0 + timedelta(minutes=9)).isoformat(timespec="seconds"))],
    )))
    row = c.job_progress["queues"]["vacuum.s6"]["items"][0]
    assert row["start_at"] == took
    clock.now += timedelta(minutes=3)
    assert c.job_progress["queues"]["vacuum.s6"]["items"][0]["start_at"] == took
    sent = c.job_progress["queues"]["vacuum.s8"]["items"][0]
    assert sent["start_at"] == (T0 + timedelta(minutes=9)).isoformat(timespec="seconds")


def test_overrun_reaches_the_card(monkeypatch) -> None:
    """docs/54 B2: a room running long carries `overrun` and by how much."""
    clock = _Clock(T0 + timedelta(minutes=20))
    c = _coord(monkeypatch, clock)
    c.data = {"s6": SimpleNamespace(data={"rooms_progress": {}})}
    c.set_job_state(_state(_queues(
        [_it("b", "Living", "dry", "active", 10, accepted_at=T0.isoformat(),
             overrun_at=(T0 + timedelta(minutes=16)).isoformat(), overrun_est=10.0)],
        [],
    )))
    row = c.job_progress["queues"]["vacuum.s6"]["items"][0]
    assert row["overrun"] is True and row["overrun_min"] == 10.0


def test_finish_band_counts_only_what_is_left(monkeypatch) -> None:
    """docs/54 B3: the band of the robot that ends last, from the remaining
    minutes of its open items (a room under way only its unfinished part)."""
    clock = _Clock(T0 + timedelta(minutes=5))
    c = _coord(monkeypatch, clock)
    c.data = {"s6": SimpleNamespace(data={"rooms_progress": {"Living": {"dry_pct": 50}}})}
    c.set_job_state(_state(_queues(
        [_it("a", "Living", "dry", "active", 20, accepted_at=T0.isoformat(), est_err=0.2, confidence="medium"),
         _it("b", "Hall", "dry", "queued", 10, est_err=0.3, confidence="low"),
         _it("c", "Done", "dry", "done", 50, est_err=0.5, confidence="none")],
        [],
    )))
    jp = c.job_progress
    # (20 × 50 % left × 0.2)² + (10 × 0.3)² = 4 + 9 → √13 ≈ 3.6
    assert jp["finish_band_min"] == 4
    assert jp["confidence"] == "low"  # the done room no longer counts


def test_wait_and_zone_rows(monkeypatch) -> None:
    """docs/54 B6: a wait counts its minutes left, an entity-only wait leaves
    the finish time open, and both rows say what they are."""
    clock = _Clock(T0)
    c = _coord(monkeypatch, clock)
    c.data = {}
    wait = {"id": "w1", "type": "wait", "kind": "wait", "room": None, "rooms": [], "state": "active",
            "est_min": 20.0, "wait_min": 20.0, "accepted_at": T0.isoformat(),
            "wait_until": (T0 + timedelta(minutes=20)).isoformat()}
    zone = {"id": "z1", "type": "zone", "kind": "dry", "room": None, "rooms": [], "state": "queued",
            "est_min": 6.0, "zones": ["Sofa"]}
    c.set_job_state(_state(_queues([], [wait, zone])))
    clock.now = T0 + timedelta(minutes=5)
    jp = c.job_progress
    rows = {r["id"]: r for r in jp["queues"]["vacuum.s8"]["items"]}
    assert rows["w1"]["type"] == "wait" and rows["w1"]["wait_min"] == 20.0
    assert rows["z1"]["zones"] == ["Sofa"]
    from custom_components.anyvac.planner import CHAIN_GAP_MIN
    assert jp["eta_min_left"] == pytest.approx(15 + CHAIN_GAP_MIN + 6, abs=0.1)  # wait in the dock, then the zone
    assert jp["open_wait"] is False
    wait.update(wait_min=None, wait_until=None, until={"entity_id": "input_boolean.dinner", "state": "off"}, est_min=0.0)
    assert c.job_progress["open_wait"] is True


def test_held_mop_has_no_time_and_the_finish_is_not_before(monkeypatch) -> None:
    """docs/55 §8 (1.80.1, field 2026-12-17): a mop held by a failed dry pass
    has no time; the finish leaves it out ("not before")."""
    c = _coord(monkeypatch, _Clock(T0))
    c.set_job_state(_state(_queues(
        [_it("a", "Living", "dry", "blocked", 40, reason="stopped early"), _it("b", "Hall", "dry", "queued", 6)],
        [_it("c", "Living", "wet", "queued", 20, held="dry_failed")],
    )))
    jp = c.job_progress
    assert jp["eta_min_left"] == pytest.approx(6) and jp["open_wait"] is True
    held = jp["queues"]["vacuum.s8"]["items"][0]
    assert held["held"] == "dry_failed" and held["start_at"] is None and held["finish_at"] is None


def test_only_held_work_left_has_no_finish_time(monkeypatch) -> None:
    c = _coord(monkeypatch, _Clock(T0))
    c.set_job_state(_state(_queues(
        [_it("a", "Living", "dry", "blocked", 40, reason="stopped early")],
        [_it("c", "Living", "wet", "queued", 20, held="dry_failed")],
    )))
    jp = c.job_progress
    assert jp["finish_at"] is None and jp["eta_min_left"] is None and jp["active"] is True


def test_mop_held_by_the_station_says_why(monkeypatch) -> None:
    """docs/57 §12 (1.81.0): a mop waiting for its water / dock tank carries
    `held_reason` and has no time, like a mop held by a failed dry pass."""
    c = _coord(monkeypatch, _Clock(T0))
    c.set_job_state(_state(_queues(
        [_it("a", "Hall", "dry", "queued", 6)],
        [_it("c", "Living", "wet", "queued", 20, held="station", held_reason="clean_water_empty")],
    )))
    jp = c.job_progress
    row = jp["queues"]["vacuum.s8"]["items"][0]
    assert row["held"] == "station" and row["held_reason"] == "clean_water_empty"
    assert row["start_at"] is None and jp["open_wait"] is True


def test_warnings_tied_to_an_item_are_marked(monkeypatch) -> None:
    """docs/58 A19: the card words these from the item itself."""
    c = _coord(monkeypatch, _Clock(T0))
    text = "S6: Bath — stopped on an error (robot_trapped)"
    st = _state(_queues([_it("b", "Bath", "dry", "blocked", 4, reason="error", warnings=[text])], []))
    st["warnings"] = [text, "something else"]
    c.set_job_state(st)
    assert c.job_progress["item_warnings"] == [text]
    assert c.job_progress["warnings"] == [text, "something else"]
