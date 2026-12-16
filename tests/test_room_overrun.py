"""docs/54 B2 (1.71.0) — `anyvac_room_overrun` when a room under way takes
clearly longer than learned. Against the fake fleet in `_fake_robot`."""

from __future__ import annotations

import pytest

import custom_components.anyvac.jobrunner as jr
from tests._fake_robot import Rig, item

pytestmark = pytest.mark.asyncio


async def _job(rig: Rig, monkeypatch, learned: float | None) -> tuple[jr.JobRunner, object]:
    s6 = rig.add("s6", "vacuum.s6")
    monkeypatch.setattr(jr.JobRunner, "_learned_estimate", lambda self, q, it: learned)
    runner = jr.JobRunner(rig.hass, [item("s6", "vacuum.s6", "dry", "Kitchen", 16, est=10.0)])
    await runner.start()
    await rig.drain()
    await rig.poll()  # the robot took the room
    assert runner.queues["s6"]["items"][0]["state"] == "active"
    return runner, s6


def test_limit_is_the_larger_of_factor_and_extra() -> None:
    assert jr.JobRunner.overrun_limit_min(10) == 15.0  # 1.5 x 10
    assert jr.JobRunner.overrun_limit_min(4) == 7.0  # 4 + 3 beats 1.5 x 4
    assert jr.JobRunner.overrun_limit_min(None) is None
    assert jr.JobRunner.overrun_limit_min(0) is None


async def test_fires_once_after_the_limit(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    runner, _s6 = await _job(rig, monkeypatch, learned=10.0)
    rig.clock.advance(minutes=14)
    await rig.poll()
    assert rig.hass.bus.of("anyvac_room_overrun") == []
    rig.clock.advance(minutes=2)
    await rig.poll()
    await rig.poll()
    ev = rig.hass.bus.of("anyvac_room_overrun")
    assert len(ev) == 1
    assert ev[0]["room"] == "Kitchen" and ev[0]["entity_id"] == "vacuum.s6"
    assert ev[0]["est_min"] == 10.0 and ev[0]["elapsed_min"] == 16.0
    assert runner.queues["s6"]["items"][0]["overrun_at"]
    # The card sees it in the published job.
    row = rig.coord.job_state["queues"]["s6"]["items"][0]
    assert row["overrun_at"]


async def test_no_estimate_no_event(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    await _job(rig, monkeypatch, learned=None)
    rig.clock.advance(minutes=120)
    await rig.poll()
    assert rig.hass.bus.of("anyvac_room_overrun") == []


async def test_not_while_the_robot_washes_or_pauses(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    _runner, s6 = await _job(rig, monkeypatch, learned=10.0)
    rig.clock.advance(minutes=20)
    s6.data.update(status_state="washing_the_mop")
    await rig.poll()
    s6.data.update(status_state="paused")
    await rig.poll()
    assert rig.hass.bus.of("anyvac_room_overrun") == []
    s6.data.update(status_state="segment_cleaning")
    await rig.poll()
    assert len(rig.hass.bus.of("anyvac_room_overrun")) == 1


async def test_a_timer_is_set_for_the_limit(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    await _job(rig, monkeypatch, learned=10.0)
    rig.clock.advance(minutes=5)
    await rig.poll()
    delays = [round(d) for d, _cb in rig.timers]
    assert 601 in delays  # 15 - 5 minutes, + 1 s
