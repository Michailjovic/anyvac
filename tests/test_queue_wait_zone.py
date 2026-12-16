"""docs/54 B6 (1.75.0): a wait and a saved zone as items of a job's queue."""
from __future__ import annotations

from datetime import timedelta

import pytest

import custom_components.anyvac.jobrunner as jr
from custom_components.anyvac.planner import simulate_queues
from tests._fake_robot import Rig, item

pytestmark = pytest.mark.asyncio


async def _job(rig, items):
    runner = jr.JobRunner(rig.hass, items, mode="both")
    await runner.start()
    await rig.drain()
    await rig.poll()
    return runner


async def test_wait_by_minutes_holds_the_next_room(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", "vacuum.s8", wet=True)
    runner = await _job(rig, [item("s8", "vacuum.s8", "wet", "Kitchen", 1), item("s8", "vacuum.s8", "wet", "Hall", 2)])
    wid = runner.add_wait("s8", minutes=20, index=0)  # after Kitchen, before Hall
    await rig.drain()
    await rig.finish_room(s8, ["Kitchen"])
    await rig.dock(s8)
    q = runner.queues["s8"]
    wait = next(it for it in q["items"] if it["id"] == wid)
    assert wait["state"] == "active" and q["phase"] == "waiting"
    assert rig.hass.services.sent("vacuum.s8") == [[1]]  # Hall not sent during the wait
    rig.clock.advance(minutes=10)
    await rig.poll()
    assert wait["state"] == "active"
    rig.clock.advance(minutes=11)
    # The wait's own timer (the shortest one pending) is what ends it.
    delay, cb = min((t for t in rig.timers), key=lambda t: t[0])
    assert delay <= 30
    rig.timers.remove((delay, cb))
    cb(rig.clock.now)
    await rig.drain()
    assert wait["state"] == "done" and wait["ended_by"] == "time"
    assert rig.hass.services.sent("vacuum.s8") == [[1], [2]]


async def test_wait_on_an_entity_and_by_hand(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", "vacuum.s8", wet=True)
    runner = await _job(rig, [item("s8", "vacuum.s8", "wet", "Kitchen", 1), item("s8", "vacuum.s8", "wet", "Hall", 2)])
    with pytest.raises(ValueError):
        runner.add_wait("s8")  # neither minutes nor an entity
    wid = runner.add_wait("s8", until={"entity_id": "input_boolean.dinner", "state": "off"}, index=0)
    await rig.drain()
    await rig.finish_room(s8, ["Kitchen"])
    await rig.dock(s8)
    wait = next(it for it in runner.items() if it["id"] == wid)
    assert wait["state"] == "active"
    assert any("input_boolean.dinner" in ents for ents, _ in rig.trackers)
    await rig.set_entity("input_boolean.dinner", "off")
    assert wait["state"] == "done" and wait["ended_by"] == "entity"
    assert rig.hass.services.sent("vacuum.s8")[-1] == [2]
    # A second wait ended by hand; a queued one is dropped.
    w2 = runner.add_wait("s8", minutes=30)
    assert runner.end_wait(w2)
    assert next(it for it in runner.items() if it["id"] == w2)["state"] == "removed"


async def test_wait_keeps_its_slot_and_the_job_open(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", "vacuum.s6")
    runner = await _job(rig, [item("s6", "vacuum.s6", "dry", "Kitchen", 1)])
    wid = runner.add_wait("s6", minutes=5)
    await rig.drain()
    await rig.finish_room(s6, ["Kitchen"])
    await rig.dock(s6)
    assert not runner._closed  # the job lives through the wait
    assert runner.remove_items([wid]) == [wid]
    await rig.drain()
    assert runner._closed
    assert rig.hass.bus.of("anyvac_job_finished")


async def test_zone_item_is_sent_as_zoned_clean_and_done_with_the_task(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", "vacuum.s6")
    runner = await _job(rig, [item("s6", "vacuum.s6", "dry", "Kitchen", 1)])
    zone = {
        "type": "zone", "duid": "s6", "vacuum": "vacuum.s6", "kind": "dry", "batch": False,
        "room": None, "rooms": [], "segments": [], "zones": ["Sofa"],
        "zone_params": [[1000, 500, 3000, 2000, 2]], "selects": [], "fan_speed": None,
        "repeat": 2, "expect": {"fan_speed": None, "mop_mode": None, "water_off": False}, "est_min": 6.0,
    }
    zid = runner.add_zone(zone)
    await rig.drain()
    await rig.finish_room(s6, ["Kitchen"])
    await rig.poll()
    zoned = [d for dom, svc, d in rig.hass.services.calls if d.get("command") == "app_zoned_clean"]
    assert zoned == [{"entity_id": "vacuum.s6", "command": "app_zoned_clean", "params": [[1000, 500, 3000, 2000, 2]]}]
    z = next(it for it in runner.items() if it["id"] == zid)
    assert z["state"] == "active"  # accepted without comparing segments
    await rig.finish_room(s6, ["Living"], cleaned=False)  # the rooms around do not judge a zone
    assert z["state"] == "done"
    run = rig.hass.bus.of("anyvac_run_finished")[0]
    assert run["zones"] == [{"zones": ["Sofa"], "kind": "dry"}]
    assert "Living" not in run["rooms"]


def test_timing_model_counts_the_wait_at_the_dock() -> None:
    times = simulate_queues({"s8": {"items": [
        {"id": "a", "kind": "wet", "rooms": ["Kitchen"], "est_min": 10},
        {"id": "w", "kind": "wait", "type": "wait", "rooms": [], "est_min": 30},
        {"id": "b", "kind": "wet", "rooms": ["Hall"], "est_min": 5},
    ], "transit": {"Kitchen": {"dock": 1.0}}, "place": "dock"}})
    assert times["w"][0] == pytest.approx(times["a"][1] + 1.0)  # drives home first
    assert times["w"][1] == pytest.approx(times["w"][0] + 30)
    assert times["b"][0] >= times["w"][1]
