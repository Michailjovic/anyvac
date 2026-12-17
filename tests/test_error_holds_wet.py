"""docs/55 (1.77.0): a dry pass the robot got stuck in must not let the mop in.

Field 2026-12-15: S6 vacuumed the Living room, got trapped at 14:41 (21 % of
the floor), the user freed it, the task ended at 14:44 — and the room counted
as vacuumed, so S8 mopped it at 16:09.

Two sides: the coordinator records the robot's own error inside a task and
marks the room `incomplete` (no `room_done` either); the runner blocks the dry
item as "error" and keeps the wet gate shut. Since 1.80.0 (docs/55 §8) the wet
item stays queued, `held: "dry_failed"`, and the job stays open: Retry, the
robot finishing the room on its own, removing the dry pass, or Cancel.
"""
from __future__ import annotations

import pytest

import custom_components.anyvac.jobrunner as jr
from tests._fake_robot import Rig, item
from tests.test_run_vs_sortie import HALL, HALF, _clean, _device, _new_coordinator, _poll, clock  # noqa: F401

S6, S8 = "vacuum.s6", "vacuum.s8"


async def _job(rig, items):
    runner = jr.JobRunner(rig.hass, items, mode="both")
    await runner.start()
    await rig.drain()
    await rig.poll()
    return runner


def _trapped(rig, robot, room):
    return {"rooms_result": [{"room": room, "cleaned": True, "active_min": 12.0, "passes": 2,
                              "dry": 21, "error": "robot_trapped", "incomplete": True}],
            "errors": [{"code": "robot_trapped", "room": room}]}


@pytest.mark.asyncio
async def test_trapped_dry_pass_keeps_the_mop_out(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    s8 = rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s8", S8, "wet", "Living room", 16)])
    assert rig.hass.services.sent(S6) == [[18]]
    assert rig.hass.services.sent(S8) == []
    s6.data.update(status_state="idle")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig, s6, "Living room")})
    await rig.drain()
    s6.data.update(in_cleaning=False, status_state="idle")
    await rig.poll()
    dry = next(it for it in runner.items() if it["kind"] == "dry")
    wet = next(it for it in runner.items() if it["kind"] == "wet")
    assert dry["state"] == "blocked" and dry["reason"] == "error" and dry["error"] == "robot_trapped"
    assert "Living room" not in runner.dry_rooms_done
    assert rig.hass.services.sent(S8) == []  # the mop never went in
    # 1.80.0: the mop waits in the queue and the job stays open for the user.
    assert wet["state"] == "queued" and wet["held"] == "dry_failed"
    assert not runner._closed and not rig.hass.bus.of("anyvac_job_finished")
    # Cancel still ends it all.
    runner.finish()
    assert runner._closed


@pytest.mark.asyncio
async def test_error_then_finished_room_releases_the_mop(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s8", S8, "wet", "Living room", 16)])
    # Freed and resumed, the robot finished the room: error noted, not incomplete.
    await rig.finish_room(s6, ["Living room"])
    runner.queues["s6"]["items"][0]["result"][0]["error"] = "robot_trapped"
    await rig.dock(s6)
    assert runner.items()[0]["state"] == "done"
    assert rig.hass.services.sent(S8) == [[16]]


@pytest.mark.asyncio
async def test_retry_of_the_dry_pass_brings_the_mop_back(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s6", S6, "dry", "Kitchen", 16),
                              item("s8", S8, "wet", "Living room", 16)])
    s6.data.update(status_state="idle")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig, s6, "Living room")})
    await rig.drain()
    await rig.dock(s6)
    wet = next(it for it in runner.items() if it["kind"] == "wet")
    assert wet["held"] == "dry_failed"
    assert runner.retry("Living room", "dry")
    assert wet["state"] == "queued" and "held" not in wet
    await rig.poll()
    # Kitchen was sent first (S6 carried on), then the retried Living room.
    await rig.finish_room(s6, ["Kitchen"])
    await rig.dock(s6)
    assert rig.hass.services.sent(S6)[-1] == [18]
    assert rig.hass.services.sent(S8) == []  # still waits for the retried dry pass
    await rig.finish_room(s6, ["Living room"])
    await rig.dock(s6)
    assert rig.hass.services.sent(S8) == [[16]]


@pytest.mark.asyncio
async def test_removing_the_failed_dry_pass_lets_the_mop_go(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s8", S8, "wet", "Living room", 16),
                              item("s8", S8, "wet", "Kitchen", 19)])
    s6.data.update(status_state="idle")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig, s6, "Living room")})
    await rig.drain()
    await rig.dock(s6)
    assert not runner._closed  # Kitchen (wet, no dry pass) keeps it going
    ids = runner.remove_room("Living room", "dry")
    assert ids
    wet = next(it for it in runner.items() if it["kind"] == "wet" and it["room"] == "Living room")
    assert wet["state"] == "queued"


def test_coordinator_marks_a_room_stuck_in_as_incomplete(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"})
    _clean(coord, clock, "s6", HALL[:HALF], "Hall", 1)
    # Trapped in the middle of the room, then the task ends where it stands.
    _poll(coord, _device("s6", vacuum_room_name="Hall", status_state="error", vacuum_error="robot_trapped",
                         _path_dry=HALL[:HALF]))
    clock.advance(minutes=1)
    _poll(coord, _device("s6", in_cleaning=False, status_state="idle", vacuum_room_name="Hall", _path_dry=HALL[:HALF]))
    (finished,) = [d for n, d in coord.hass.bus.events if n == "anyvac_clean_finished"]
    (row,) = finished["rooms_result"]
    assert row["error"] == "robot_trapped" and row["incomplete"] is True
    assert finished["errors"][0]["code"] == "robot_trapped"
    assert [d for n, d in coord.hass.bus.events if n == "anyvac_room_done"] == []


def test_coordinator_room_finished_after_the_error_is_complete(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"})
    _clean(coord, clock, "s6", HALL[:HALF], "Hall", 1)
    _poll(coord, _device("s6", vacuum_room_name="Hall", status_state="error", vacuum_error="robot_trapped",
                         _path_dry=HALL[:HALF]))
    clock.advance(minutes=1)
    _clean(coord, clock, "s6", HALL, "Hall", 1)  # freed, resumed, finished
    _poll(coord, _device("s6", status_state="returning_home", transit=True, target_segments=[1],
                         battery=80, _path_dry=HALL))
    (finished,) = [d for n, d in coord.hass.bus.events if n == "anyvac_clean_finished"]
    (row,) = finished["rooms_result"]
    assert row["error"] == "robot_trapped" and "incomplete" not in row
    assert [d["room"] for n, d in coord.hass.bus.events if n == "anyvac_room_done"] == ["Hall"]


@pytest.mark.asyncio
async def test_retry_on_the_held_mop_retries_the_vacuuming_first(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s8", S8, "wet", "Living room", 16)])
    s6.data.update(status_state="idle")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig, s6, "Living room")})
    await rig.drain()
    await rig.dock(s6)
    assert not runner._closed  # 1.80.0: the held mop keeps the job open
    rig2 = Rig(monkeypatch)
    s6b = rig2.add("s6", S6)
    rig2.add("s8", S8, wet=True)
    runner2 = await _job(rig2, [item("s6", S6, "dry", "Living room", 18),
                                item("s6", S6, "dry", "Kitchen", 16),
                                item("s8", S8, "wet", "Living room", 16)])
    s6b.data.update(status_state="idle")
    rig2.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig2, s6b, "Living room")})
    await rig2.drain()
    await rig2.dock(s6b)
    ids = runner2.retry("Living room", "wet")
    states = {it["kind"]: it["state"] for it in runner2.items() if it["room"] == "Living room"}
    assert len(ids) == 2 and states == {"dry": "queued", "wet": "queued"}


# Field 2026-12-16: S6 stuck in the Living room, no error code from the
# firmware; it turned home after 7 min at 40 % of the floor and stopped there.

@pytest.mark.asyncio
async def test_dry_room_left_mostly_undone_keeps_the_mop_out(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s8", S8, "wet", "Living room", 16)])
    s6.data.update(status_state="returning_home")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, "rooms_result": [
        {"room": "Living room", "cleaned": True, "active_min": 7.0, "dry": 42,
         "incomplete": True, "stopped_early": True}]})
    await rig.drain()
    await rig.dock(s6)
    dry = next(it for it in runner.items() if it["kind"] == "dry")
    wet = next(it for it in runner.items() if it["kind"] == "wet")
    assert dry["state"] == "blocked" and dry["reason"] == "stopped early" and "error" not in dry
    assert wet["state"] == "queued" and wet["held"] == "dry_failed"
    assert rig.hass.services.sent(S8) == []


def test_coordinator_dry_room_left_under_half_is_incomplete(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"})
    part = HALL[: len(HALL) // 3]
    _clean(coord, clock, "s6", part, "Hall", 1)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, target_segments=[1],
                         battery=80, _path_dry=part))
    (finished,) = [d for n, d in coord.hass.bus.events if n == "anyvac_clean_finished"]
    (row,) = finished["rooms_result"]
    assert row["incomplete"] is True and row["stopped_early"] is True and "error" not in row
    assert [d for n, d in coord.hass.bus.events if n == "anyvac_room_done"] == []


def test_coordinator_finished_dry_room_is_not_incomplete(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"})
    _clean(coord, clock, "s6", HALL, "Hall", 1)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, target_segments=[1],
                         battery=80, _path_dry=HALL))
    (finished,) = [d for n, d in coord.hass.bus.events if n == "anyvac_clean_finished"]
    (row,) = finished["rooms_result"]
    assert "incomplete" not in row


# docs/55 §6 (1.77.1): the S6 shows a cliff error as `state 12` for under a
# second, then `paused` — HA only ever sees the pause. A task that ends from a
# pause (the user sends the robot home) is interrupted, not finished.

def _pause_then(coord, clock, points, end_state, **end_kw):
    _poll(coord, _device("s6", vacuum_room_name="Hall", status_state="paused", target_segments=[1],
                         battery=80, _path_dry=points))
    clock.advance(minutes=1)
    _poll(coord, _device("s6", status_state=end_state, target_segments=[1], battery=80,
                         _path_dry=points, **end_kw))


def test_coordinator_task_ended_from_a_pause_is_interrupted(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"})
    part = HALL[: int(len(HALL) * 0.65)]
    _clean(coord, clock, "s6", part, "Hall", 1)
    _pause_then(coord, clock, part, "returning_home", transit=True)
    (finished,) = [d for n, d in coord.hass.bus.events if n == "anyvac_clean_finished"]
    (row,) = finished["rooms_result"]
    assert row["incomplete"] is True and row["interrupted"] is True and "stopped_early" not in row
    assert [d for n, d in coord.hass.bus.events if n == "anyvac_room_done"] == []


def test_coordinator_paused_resumed_and_finished_is_done(monkeypatch, clock) -> None:
    coord = _new_coordinator(monkeypatch, clock)
    coord.set_job_rooms("s6", {"Hall"})
    coord.set_task_item("s6", {"Hall"})
    _clean(coord, clock, "s6", HALL[:HALF], "Hall", 1)
    _poll(coord, _device("s6", vacuum_room_name="Hall", status_state="paused", target_segments=[1],
                         battery=80, _path_dry=HALL[:HALF]))
    clock.advance(minutes=1)
    _clean(coord, clock, "s6", HALL, "Hall", 1)
    _poll(coord, _device("s6", status_state="returning_home", transit=True, target_segments=[1],
                         battery=80, _path_dry=HALL))
    (finished,) = [d for n, d in coord.hass.bus.events if n == "anyvac_clean_finished"]
    (row,) = finished["rooms_result"]
    assert "incomplete" not in row
    assert [d["room"] for n, d in coord.hass.bus.events if n == "anyvac_room_done"] == ["Hall"]


@pytest.mark.asyncio
async def test_interrupted_dry_room_keeps_the_mop_out(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Kitchen", 16),
                              item("s8", S8, "wet", "Kitchen", 19)])
    s6.data.update(status_state="returning_home")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, "rooms_result": [
        {"room": "Kitchen", "cleaned": True, "active_min": 3.0, "dry": 65,
         "incomplete": True, "interrupted": True}]})
    await rig.drain()
    await rig.dock(s6)
    dry = next(it for it in runner.items() if it["kind"] == "dry")
    assert dry["state"] == "blocked" and dry["reason"] == "interrupted"
    assert rig.hass.services.sent(S8) == []


# docs/55 §8 (1.80.0) — field 2026-12-16: S6 stuck in the Living room
# (vertical bumper), freed by hand. The mop waits; the room finished by the
# robot later (from the app) releases it.

@pytest.mark.asyncio
async def test_room_finished_from_the_app_after_the_block_lets_the_mop_go(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s8", S8, "wet", "Living room", 16)])
    s6.data.update(status_state="idle")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig, s6, "Living room")})
    await rig.drain()
    await rig.dock(s6)
    assert rig.hass.services.sent(S8) == []
    # The user starts the room again from the Roborock app; it finishes.
    s6.data.update(in_cleaning=True, status_state="segment_cleaning")
    await rig.finish_room(s6, ["Living room"])
    await rig.dock(s6)
    dry = next(it for it in runner.items() if it["kind"] == "dry")
    wet = next(it for it in runner.items() if it["kind"] == "wet")
    assert dry["state"] == "done" and "error" not in dry
    assert "held" not in wet
    assert rig.hass.services.sent(S8) == [[16]]
    # 1.80.1 (field 2026-12-17): the warnings of the resolved problem go too.
    assert runner.warnings == []


@pytest.mark.asyncio
async def test_unfinished_again_from_the_app_keeps_the_mop_waiting(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s8", S8, "wet", "Living room", 16)])
    s6.data.update(status_state="idle")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig, s6, "Living room")})
    await rig.drain()
    await rig.dock(s6)
    s6.data.update(in_cleaning=True, status_state="segment_cleaning")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig, s6, "Living room")})
    await rig.drain()
    await rig.dock(s6)
    assert next(it for it in runner.items() if it["kind"] == "dry")["state"] == "blocked"
    assert rig.hass.services.sent(S8) == []


def test_saved_job_with_a_blocked_mop_is_held_instead(monkeypatch) -> None:
    """A job saved by 1.77–1.79 ("dry pass failed" blocked) restores as held."""
    rig = Rig(monkeypatch)
    rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = jr.JobRunner(rig.hass, [item("s6", S6, "dry", "Living room", 18),
                                     item("s8", S8, "wet", "Living room", 16)], mode="both")
    dry, wet = runner.items()
    dry.update(state="blocked", reason="error")
    wet.update(state="blocked", reason="dry pass failed", done_at="x")
    runner._hold_orphan_wet()
    assert wet["state"] == "queued" and wet["held"] == "dry_failed" and "reason" not in wet


@pytest.mark.asyncio
async def test_warning_stays_while_the_mop_waits(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    rig.add("s8", S8, wet=True)
    runner = await _job(rig, [item("s6", S6, "dry", "Living room", 18),
                              item("s8", S8, "wet", "Living room", 16)])
    s6.data.update(status_state="idle")
    rig.hass.bus.async_fire("anyvac_clean_finished", {"duid": "s6", "vacuum": S6, **_trapped(rig, s6, "Living room")})
    await rig.drain()
    await rig.dock(s6)
    assert any("mopping waits" in w for w in runner.warnings)
    assert any("stopped on an error" in w for w in runner.warnings)
    # Retry: the dry pass is queued again — both problems are being dealt with.
    runner.retry("Living room", "dry")
    runner._hold_orphan_wet()
    runner._clear_resolved_warnings()
    assert runner.warnings == []
