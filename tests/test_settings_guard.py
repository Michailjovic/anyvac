"""Settings guard (1.68.0): a firmware reset is undone the moment the robot's
entities show it, not when acceptance is next checked.

Field 2026-12-06 15:44: S8 took Bathroom on its way home (returning ->
cleaning in 5 s), the firmware set its suction to "balanced" for the new task
and it mopped ~12 s with the suction on — the runner saw the acceptance only
with the 12 s check and applied the preset (suction off) then.
"""

from __future__ import annotations

import pytest

import custom_components.anyvac.jobrunner as jr
from tests._fake_robot import Rig, item

pytestmark = pytest.mark.asyncio

S8 = "vacuum.s8"
MOP = "select.s8_mop_intensity"


def _wet(room: str, seg: int):
    it = item("s8", S8, "wet", room, seg, fan_speed="off",
              selects=[{"entity_id": MOP, "option": "high"}])
    it["watch"] = [MOP]
    return it


async def _chained(monkeypatch):
    """S8 finished Kitchen and turned home; Bathroom is next in its queue."""
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", S8, wet=True)
    rig.hass.entity_states[S8] = jr_state("docked", fan_speed="balanced")
    runner = jr.JobRunner(rig.hass, [_wet("Kitchen", 1), _wet("Bathroom", 2)], mode="wet")
    await runner.start()
    await rig.drain()
    s8.data.update(status_state="segment_cleaning")
    await rig.set_entity(S8, "cleaning", fan_speed="off")
    await rig.poll()
    rig.timers.clear()
    # Kitchen done: the robot heads home and the runner sends Bathroom at once.
    await rig.finish_room(s8, ["Kitchen"])
    assert rig.hass.services.sent(S8)[-1] == [2]
    # The coordinator's snapshot lags the task (it refreshes with the next
    # map): for AnyVac the robot is still on its way home.
    s8.data.update(status_state="returning_home")
    await rig.set_entity(S8, "returning", fan_speed="off")
    item_ = next(it for it in runner.queues["s8"]["items"] if it["room"] == "Bathroom")
    assert item_["state"] == "sent"
    return rig, s8, runner


def jr_state(state, **attrs):
    from types import SimpleNamespace
    return SimpleNamespace(state=state, attributes=attrs)


def _fan_calls(rig) -> list[str]:
    return [d["fan_speed"] for dom, svc, d in rig.hass.services.calls if dom == "vacuum" and svc == "set_fan_speed"]


async def test_reset_on_taking_the_room_is_undone_at_once(monkeypatch) -> None:
    rig, s8, runner = await _chained(monkeypatch)
    before = len(_fan_calls(rig))
    # The push: S8 cleans Bathroom, its firmware put the suction back on.
    await rig.set_entity(S8, "cleaning", fan_speed="balanced")
    # No poll, no timer: the guard alone sent the preset again.
    assert _fan_calls(rig)[before:] == ["off"]
    runner.finish()


async def test_mop_select_reset_is_undone_too(monkeypatch) -> None:
    rig, s8, runner = await _chained(monkeypatch)
    rig.hass.entity_states[S8] = jr_state("cleaning", fan_speed="off")
    n = rig.hass.services.count("select", "select_option", MOP)
    await rig.set_entity(MOP, "mild")
    assert rig.hass.services.count("select", "select_option", MOP) == n + 1
    assert rig.hass.services.states[MOP] == "high"
    runner.finish()


async def test_nothing_while_the_robot_is_not_cleaning(monkeypatch) -> None:
    rig, s8, runner = await _chained(monkeypatch)
    before = len(_fan_calls(rig))
    await rig.set_entity(S8, "returning", fan_speed="balanced")
    assert _fan_calls(rig)[before:] == []
    runner.finish()


async def test_after_the_settings_settled_a_change_is_the_users(monkeypatch) -> None:
    rig, s8, runner = await _chained(monkeypatch)
    await rig.set_entity(S8, "cleaning", fan_speed="off")
    s8.data.update(status_state="segment_cleaning")
    await rig.poll()  # accepted; reapply + verify set the baseline
    q = runner.queues["s8"]
    cur = next(it for it in q["items"] if it["state"] == "active")
    assert cur.get("baseline") is not None
    before = len(_fan_calls(rig))
    await rig.set_entity(S8, "cleaning", fan_speed="balanced")  # the user, in the app
    assert _fan_calls(rig)[before:] == []
    runner.finish()


async def test_a_refused_setting_does_not_loop(monkeypatch) -> None:
    rig, s8, runner = await _chained(monkeypatch)
    clock = [100.0]
    monkeypatch.setattr(jr.time, "monotonic", lambda: clock[0])
    before = len(_fan_calls(rig))
    for _ in range(10):
        await rig.set_entity(S8, "cleaning", fan_speed="balanced")
        clock[0] += 1.0  # faster than GUARD_GAP_S
    assert 1 <= len(_fan_calls(rig)) - before <= jr.GUARD_MAX
    runner.finish()
