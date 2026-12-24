"""Field test 2026-12-10 (1.68.0): S7 dry + S8 wet over Kitchen, Corridor,
Bathroom. Four findings, one test each.

1. The settings guard never fired: on its way home the S8 took the task
   within a second (08:24:08, fan reset to "balanced") but the blocking
   ``send_command`` returned only at 08:24:18 — and the guard watches a
   sent/active item only, so the reset ran its full ~12 s again.
2. S7 MaxV reset its mop intensity to "mild" at the very instant it turned
   home; the snapshot still said "segment_cleaning" and the reset was kept as
   the user's choice for the next two dry rooms.
3. The runner's own mopping count (time in the room) fell 7 min short of the
   firmware's (task time): S8 chained Bathroom at "8 min" and the firmware
   drove home mid-room at 15 min to wash.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import custom_components.anyvac.jobrunner as jr
from tests._fake_robot import Rig, item

pytestmark = pytest.mark.asyncio

S8 = "vacuum.s8"
S7 = "vacuum.s7"
MOP = "select.s8_mop_intensity"
S7_MOP = "select.s7_mop_intensity"


def _st(state, **attrs):
    return SimpleNamespace(state=state, attributes=attrs)


def _fan_calls(rig) -> list[str]:
    return [d["fan_speed"] for dom, svc, d in rig.hass.services.calls if dom == "vacuum" and svc == "set_fan_speed"]


async def test_guard_watches_the_room_while_the_command_is_in_flight(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", S8, wet=True)
    rig.hass.entity_states[S8] = _st("docked", fan_speed="balanced")
    wet = []
    for room, seg in (("Kitchen", 1), ("Corridor", 2)):
        it = item("s8", S8, "wet", room, seg, fan_speed="off", selects=[{"entity_id": MOP, "option": "high"}])
        it["watch"] = [MOP]
        wet.append(it)
    runner = jr.JobRunner(rig.hass, wet, mode="wet")
    await runner.start()
    await rig.drain()
    s8.data.update(status_state="segment_cleaning")
    await rig.set_entity(S8, "cleaning", fan_speed="off")
    await rig.poll()
    rig.timers.clear()

    # The call for Corridor blocks like the real one on the way home.
    gate = asyncio.Event()
    inside = asyncio.Event()
    real = rig.hass.services.async_call

    async def slow_call(domain, service, data, blocking=True, context=None):
        await real(domain, service, data, blocking, context)
        if service == "send_command" and data.get("params", [{}])[0].get("segments") == [2]:
            inside.set()
            await gate.wait()

    rig.hass.services.async_call = slow_call
    s8.data.update(status_state="returning_home")
    rig.hass.bus.async_fire("anyvac_clean_finished", {
        "duid": "s8", "vacuum": S8,
        "rooms_result": [{"room": "Kitchen", "cleaned": True, "active_min": 5.0, "wet": 100}],
    })
    for _ in range(20):
        await asyncio.sleep(0)
        if inside.is_set():
            break
    assert inside.is_set()
    corridor = next(it for it in runner.queues["s8"]["items"] if it["room"] == "Corridor")
    assert corridor["state"] in ("sent", "active")  # 1.84.0: accepted while the call is still out

    before = len(_fan_calls(rig))
    # The push while the call is still out: cleaning, firmware default suction.
    new = _st("cleaning", fan_speed="balanced")
    rig.hass.entity_states[S8] = new
    for ents, action in list(rig.trackers):
        if S8 in ents:
            action(SimpleNamespace(data={"entity_id": S8, "new_state": new}))
    for _ in range(20):
        await asyncio.sleep(0)
    assert _fan_calls(rig)[before:] == ["off"]

    gate.set()
    await rig.drain()
    assert corridor["state"] in ("sent", "active")  # 1.84.0: accepted while the call is still out
    runner.finish()


async def test_a_failed_send_puts_the_room_back(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    rig.add("s6", "vacuum.s6")
    real = rig.hass.services.async_call

    async def failing(domain, service, data, blocking=True, context=None):
        if service == "send_command":
            raise RuntimeError("cloud timeout")
        await real(domain, service, data, blocking, context)

    rig.hass.services.async_call = failing
    runner = jr.JobRunner(rig.hass, [item("s6", "vacuum.s6", "dry", "A", 1)], mode="dry")
    await runner.start()
    await rig.drain()
    it = runner.queues["s6"]["items"][0]
    assert it["state"] == "queued"
    assert "sent_at" not in it and "sent_targets" not in it
    runner.finish()


async def test_a_reset_at_the_turn_home_is_not_the_users_even_with_a_stale_snapshot(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s7 = rig.add("s7", S7)
    rig.hass.services.states[S7_MOP] = "off"
    rows = [item("s7", S7, "dry", r, n, fan_speed="quiet", selects=[{"entity_id": S7_MOP, "option": "off"}])
            for r, n in (("Kitchen", 16), ("Bathroom", 18), ("Corridor", 17))]
    for r in rows:
        r["watch"] = [S7_MOP]
    runner = jr.JobRunner(rig.hass, rows, mode="dry")
    await runner.start()
    await rig.drain()
    rig.hass.entity_states[S7] = _st("cleaning", fan_speed="quiet")
    await rig.poll()  # accepted, baseline set
    kitchen = runner.queues["s7"]["items"][0]
    assert kitchen.get("baseline") is not None
    # 08:14:25.019 the firmware resets the water, .020 the entity turns home;
    # the step at 08:14:26 still has the snapshot saying segment_cleaning.
    rig.hass.services.states[S7_MOP] = "mild"
    rig.hass.entity_states[S7] = _st("returning", fan_speed="quiet")
    await rig.poll()
    for it in runner.queues["s7"]["items"][1:]:
        assert {s["entity_id"]: s["option"] for s in it["selects"]} == {S7_MOP: "off"}
    runner.finish()


async def test_a_user_change_while_cleaning_is_still_kept(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s7 = rig.add("s7", S7)
    rig.hass.services.states[S7_MOP] = "off"
    rows = [item("s7", S7, "dry", r, n, fan_speed="quiet", selects=[{"entity_id": S7_MOP, "option": "off"}])
            for r, n in (("Kitchen", 16), ("Bathroom", 18))]
    for r in rows:
        r["watch"] = [S7_MOP]
    runner = jr.JobRunner(rig.hass, rows, mode="dry")
    await runner.start()
    await rig.drain()
    rig.hass.entity_states[S7] = _st("cleaning", fan_speed="quiet")
    await rig.poll()
    rig.hass.services.states[S7_MOP] = "mild"  # the user, in the app, robot cleaning
    await rig.poll()
    second = runner.queues["s7"]["items"][1]
    assert {s["entity_id"]: s["option"] for s in second["selects"]} == {S7_MOP: "mild"}
    runner.finish()


async def test_the_firmwares_mopping_count_decides_the_wash(monkeypatch) -> None:
    """Runner count says 8 min, the coordinator (task time) 12.3; Bathroom's
    2.8 min would cross the 15 min interval mid-room: dock and wash first."""
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", S8, wet=True)
    runner = jr.JobRunner(rig.hass, [
        item("s8", S8, "wet", "Corridor", 18, est=1.9),
        item("s8", S8, "wet", "Bathroom", 17, est=2.8),
    ], mode="wet", wash={"s8": {"mode": "time", "interval_min": 15, "mop_min_since_wash": 7.0}})
    await runner.start()
    await rig.drain()
    await rig.poll()
    s8.data["mop_min_since_wash"] = 12.3
    await rig.finish_room(s8, ["Corridor"])
    assert rig.hass.services.sent(S8) == [[18]]
    assert runner.queues["s8"]["phase"] == "washing"
    s8.data["mop_min_since_wash"] = 0.0
    await rig.dock(s8, washed=True)
    assert rig.hass.services.sent(S8) == [[18], [17]]
    runner.finish()


async def test_room_that_fits_before_the_wash_still_chains(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", S8, wet=True)
    runner = jr.JobRunner(rig.hass, [
        item("s8", S8, "wet", "Corridor", 18, est=1.9),
        item("s8", S8, "wet", "Bathroom", 17, est=2.8),
    ], mode="wet", wash={"s8": {"mode": "time", "interval_min": 15, "mop_min_since_wash": 0.0}})
    await runner.start()
    await rig.drain()
    await rig.poll()
    s8.data["mop_min_since_wash"] = 9.0
    await rig.finish_room(s8, ["Corridor"])
    assert rig.hass.services.sent(S8) == [[18], [17]]
    runner.finish()


async def test_every_send_tells_the_coordinator_the_job_and_the_passes(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", "vacuum.s6")
    runner = jr.JobRunner(rig.hass, [
        item("s6", "vacuum.s6", "dry", "A", 1, repeat=2),
        item("s6", "vacuum.s6", "dry", "B", 2, repeat=2),
    ], mode="dry")
    await runner.start()
    await rig.drain()
    assert rig.coord.task_repeat["s6"] == 2
    await rig.poll()
    rig.coord.job_rooms.clear()  # lost, as after the restart
    await rig.finish_room(s6, ["A"])
    assert rig.coord.job_rooms["s6"] == {"A", "B"}
    runner.finish()
