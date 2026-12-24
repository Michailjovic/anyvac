"""docs/58 — faults of the job queue found in the 2026-12-24 audit (1.84.0)."""

from __future__ import annotations

import asyncio
import copy
from datetime import timedelta
from types import SimpleNamespace
import pytest
import custom_components.anyvac.jobrunner as jr
from tests._fake_robot import Rig, item

pytestmark = pytest.mark.asyncio
S6 = "vacuum.s6"
S7 = "vacuum.s7"


def gate_service(rig, domain, service):
    ev = asyncio.Event()
    hit = asyncio.Event()
    orig = rig.hass.services.async_call

    async def call(d, s, data, blocking=True, context=None):
        if d == domain and s == service and not ev.is_set():
            hit.set()
            await ev.wait()
        return await orig(d, s, data, blocking, context)

    rig.hass.services.async_call = call
    return ev, hit


async def test_cancel_while_settings_are_sent(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    ev, hit = gate_service(rig, "vacuum", "set_fan_speed")
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1, fan_speed="max")])
    t = asyncio.create_task(r.start())
    await hit.wait()
    r.finish()
    ev.set()
    await t
    await rig.drain()
    assert rig.hass.services.sent() == []


async def test_remove_while_settings_are_sent(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    ev, hit = gate_service(rig, "vacuum", "set_fan_speed")
    r = jr.JobRunner(
        rig.hass,
        [item("a", S6, "dry", "Kitchen", 1, fan_speed="max"), item("a", S6, "dry", "Hall", 2, fan_speed="max")],
    )
    t = asyncio.create_task(r.start())
    await hit.wait()
    r.remove_room("Kitchen")
    ev.set()
    await t
    await rig.drain()
    assert [1] not in rig.hass.services.sent()


async def test_wait_after_skipping_the_active_room(monkeypatch):
    rig = Rig(monkeypatch)
    a = rig.add("a", S6)
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Hall", 2)])
    await r.start()
    await rig.poll()
    r.add_wait("a", minutes=30, index=0)
    await rig.drain()
    r.remove_room("Kitchen")
    await rig.drain()
    rig.clock.advance(seconds=15)
    await rig.poll()
    assert [] not in rig.hass.services.sent()


def with_rules(rig, rules):
    rig.coord.room_rules = lambda: rules


async def test_second_rule_still_holds(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    rule = lambda e: {"entity_id": e, "state": "on", "action": "skip", "resume": True}
    with_rules(rig, {"Bedroom": [rule("binary_sensor.a"), rule("binary_sensor.b")]})
    for e in ("binary_sensor.a", "binary_sensor.b"):
        rig.hass.entity_states[e] = SimpleNamespace(state="on", attributes={})
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Bedroom", 2)])
    await r.start()
    await rig.poll()
    await rig.set_entity("binary_sensor.a", "off")
    bed = r.items()[1]
    assert bed["state"] == "blocked"


async def test_unavailable_does_not_release(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    with_rules(rig, {"Bedroom": [{"entity_id": "binary_sensor.a", "state": "on", "action": "skip", "resume": True}]})
    rig.hass.entity_states["binary_sensor.a"] = SimpleNamespace(state="on", attributes={})
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Bedroom", 2)])
    await r.start()
    await rig.poll()
    await rig.set_entity("binary_sensor.a", "unavailable")
    assert r.items()[1]["state"] == "blocked"


async def test_new_vacuum_added_during_a_send(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    rig.add("b", S7)
    ev, hit = gate_service(rig, "vacuum", "set_fan_speed")
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1, fan_speed="max")])
    t = asyncio.create_task(r.start())
    await hit.wait()
    r.add_items([item("b", S7, "dry", "Hall", 2)])
    ev.set()
    await t


async def test_offline_after_restart_is_adopted(monkeypatch):
    rig = Rig(monkeypatch)
    a = rig.add("a", S6)
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Hall", 2)])
    await r.start()
    await rig.poll()
    snap = copy.deepcopy(r.snapshot())
    r.finish(keep_saved=True)
    keep = rig.hass.robots.pop("a")
    r2 = jr.JobRunner.from_snapshot(rig.hass, snap)
    await r2.start(restored=True)
    await rig.drain()
    rig.hass.robots["a"] = keep
    await rig.poll()
    await rig.finish_room(keep, ["Kitchen"])
    assert r2.items()[0]["state"] == "done"


async def test_rule_on_the_last_room_keeps_the_job(monkeypatch):
    rig = Rig(monkeypatch)
    a = rig.add("a", S6)
    with_rules(rig, {"Bedroom": [{"entity_id": "binary_sensor.a", "state": "on", "action": "skip", "resume": True}]})
    rig.hass.entity_states["binary_sensor.a"] = SimpleNamespace(state="on", attributes={})
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Bedroom", 2)])
    await r.start()
    await rig.poll()
    await rig.finish_room(a, ["Kitchen"])
    await rig.dock(a)
    await rig.set_entity("binary_sensor.a", "off")
    await rig.poll()
    assert [2] in rig.hass.services.sent()


async def test_timeout_reports_the_job(monkeypatch):
    rig = Rig(monkeypatch)
    a = rig.add("a", S6)
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Hall", 2)])
    await r.start()
    await rig.poll()
    await rig.finish_room(a, ["Kitchen"])
    r._on_timeout(None)
    await rig.drain()
    assert "anyvac_job_finished" in rig.hass.bus.names()


async def test_removing_a_rule_releases_its_rooms(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    rules = {"Bedroom": [{"entity_id": "binary_sensor.a", "state": "on", "action": "skip", "resume": True}]}
    with_rules(rig, rules)
    rig.hass.entity_states["binary_sensor.a"] = SimpleNamespace(state="on", attributes={})
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Bedroom", 2)])
    await r.start()
    await rig.poll()
    rules.clear()
    r.rules_changed()
    await rig.drain()
    assert r.items()[1]["state"] == "queued"


async def test_one_slow_robot_does_not_hold_the_others(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    rig.add("b", S7)
    ev, hit = gate_service(rig, "vacuum", "send_command")
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("b", S7, "dry", "Hall", 2)])
    t = asyncio.create_task(r.start())
    await hit.wait()
    for _ in range(20):
        await asyncio.sleep(0)
    st = [i["state"] for i in r.items()]
    ev.set()
    await t
    await rig.drain()
    assert st[1] != "queued"


async def test_edit_while_a_command_is_out(monkeypatch):
    """The command is on its way (blocking ~11 s) and the room is removed: the
    robot is paused, once more if it took the room only after the pause."""
    rig = Rig(monkeypatch)
    a = rig.add("a", S6)
    ev, hit = gate_service(rig, "vacuum", "send_command")
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Hall", 2)])
    t = asyncio.create_task(r.start())
    await hit.wait()
    r.remove_room("Kitchen")
    for _ in range(10):
        await asyncio.sleep(0)
    assert rig.hass.services.count("vacuum", "pause") == 1
    a.data["status_state"] = "charging"
    ev.set()  # the robot takes the Kitchen only now
    await t
    await rig.drain()
    rig.clock.advance(seconds=31)
    await rig.poll()
    assert rig.hass.services.count("vacuum", "pause") == 2
    rig.clock.advance(seconds=11)
    await rig.poll()
    assert rig.hass.services.sent() == [[1], [2]]


async def test_cancel_while_the_command_is_out_sends_the_robot_home(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    ev, hit = gate_service(rig, "vacuum", "send_command")
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1)])
    t = asyncio.create_task(r.start())
    await hit.wait()
    assert r.started_vacuums == {S6}
    r.recall = True
    r.finish()
    ev.set()
    await t
    await rig.drain()
    assert rig.hass.services.count("vacuum", "return_to_base") == 1


async def test_skipping_into_a_wait_sends_the_robot_home(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Hall", 2)])
    await r.start()
    await rig.poll()
    r.add_wait("a", minutes=30, index=0)
    r.remove_room("Kitchen")
    await rig.drain()
    rig.clock.advance(seconds=15)
    await rig.poll()
    assert rig.hass.services.count("vacuum", "return_to_base") == 1
    assert next(i for i in r.items() if i.get("type") == "wait")["state"] == "active"


async def test_a_failed_command_is_not_repeated_at_once(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    orig = rig.hass.services.async_call
    fails = [0]

    async def call(d, s, data, blocking=True, context=None):
        if s == "send_command" and not fails[0]:
            fails[0] += 1
            raise RuntimeError("offline")
        return await orig(d, s, data, blocking, context)

    rig.hass.services.async_call = call
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1)])
    await r.start()
    await rig.poll()
    assert r.items()[0]["state"] == "queued" and rig.hass.services.sent() == []
    rig.clock.advance(seconds=13)
    await rig.poll()
    assert rig.hass.services.sent() == [[1]]


def _held_job(rig):
    rig.hass.entity_states["binary_sensor.a"] = SimpleNamespace(state="on", attributes={})
    with_rules(rig, {"Bedroom": [{"entity_id": "binary_sensor.a", "state": "on", "action": "skip", "resume": True}]})
    return [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Bedroom", 2)]


async def test_the_wait_for_a_rule_ends(monkeypatch):
    """The job does not wait for ever: one report per vacuum and one job end."""
    rig = Rig(monkeypatch)
    a = rig.add("a", S6)
    r = jr.JobRunner(rig.hass, _held_job(rig))
    await r.start()
    await rig.poll()
    await rig.finish_room(a, ["Kitchen"])
    await rig.dock(a)
    assert "anyvac_run_finished" not in rig.hass.bus.names()
    rig.clock.advance(minutes=61)
    await rig.poll()
    assert rig.hass.bus.names().count("anyvac_run_finished") == 1
    done = rig.hass.bus.of("anyvac_job_finished")
    assert done and done[0]["blocked"][0]["reason"] == "rule"


async def test_ignore_rules_holds_for_the_whole_job(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    items = _held_job(rig)
    for it in items:
        it["ignore_rules"] = True
    r = jr.JobRunner(rig.hass, items)
    await r.start()
    await rig.poll()
    assert r.items()[1]["state"] == "queued"


async def test_a_sensor_dropout_does_not_stop_a_robot_in_the_room(monkeypatch):
    rig = Rig(monkeypatch)
    rig.add("a", S6)
    with_rules(rig, {"Kitchen": [{"entity_id": "binary_sensor.a", "state": "on", "action": "stop", "resume": True}]})
    rig.hass.entity_states["binary_sensor.a"] = SimpleNamespace(state="off", attributes={})
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1)])
    await r.start()
    await rig.poll()
    await rig.set_entity("binary_sensor.a", "unavailable")
    assert r.items()[0]["state"] == "active" and rig.hass.services.count("vacuum", "pause") == 0
    await rig.set_entity("binary_sensor.a", "on")
    assert r.items()[0]["state"] == "blocked" and rig.hass.services.count("vacuum", "pause") == 1


async def test_a_blocked_room_can_be_added_again(monkeypatch):
    rig = Rig(monkeypatch)
    a = rig.add("a", S6)
    r = jr.JobRunner(rig.hass, [item("a", S6, "dry", "Kitchen", 1), item("a", S6, "dry", "Hall", 2)])
    await r.start()
    await rig.poll()
    await rig.finish_room(a, ["Kitchen"], cleaned=False)
    assert r.items()[0]["state"] == "blocked"
    r.add_items([item("a", S6, "dry", "Kitchen", 1)])
    await rig.drain()
    assert [i["state"] for i in r.items() if i["room"] == "Kitchen"] == ["removed", "queued"]
