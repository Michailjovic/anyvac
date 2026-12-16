"""docs/54 B4 (1.73.0): discharge counter, deep charging, battery health."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.anyvac import battery as bm
from custom_components.anyvac import coordinator as c

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def test_counter_counts_drops_only() -> None:
    rec: dict = {}
    assert bm.note_level(rec, 80, T0) == 0  # first reading: nothing to compare
    bm.note_level(rec, 77, T0)
    bm.note_level(rec, 90, T0)  # charging adds nothing
    bm.note_level(rec, 88, T0)
    bm.note_level(rec, 60, T0)  # a 28 % jump is a gap, not a discharge
    bm.note_level(rec, 59, T0)
    assert bm.discharged(rec) == 6
    assert rec["counter"]["since"] == T0.isoformat(timespec="seconds")


def test_deep_charging_is_measured_below_30() -> None:
    seg = bm.Segment("charge_lo", None, T0, 21, T0, 21)
    for k in range(1, 13):  # +1 % every 75 s from 21 % to 33 %
        seg.edge(T0 + timedelta(seconds=75 * k), 21 + k)
    # 22 → 30 over 8 × 75 s = 10 min
    assert bm.deep_rate(seg) == pytest.approx(0.8)
    started_high = bm.Segment("charge_lo", None, T0, 40, T0, 40)
    started_high.edges = list(seg.edges)
    assert bm.deep_rate(started_high) is None


def _samples(rates: list[float], key: str = "dry", setting: str | None = "max") -> list[dict]:
    return [
        {"at": (T0 + timedelta(days=i)).isoformat(timespec="seconds"), "kind": key, "setting": setting, "rate": r}
        for i, r in enumerate(rates)
    ]


def test_health_compares_the_latest_with_the_start() -> None:
    rec = {"samples": _samples([0.6] * 4)}
    assert not bm.update_baselines(rec)
    assert bm.health(rec)["state"] == "learning"
    rec["samples"] = _samples([0.6] * 5 + [0.7] * 4)
    assert bm.update_baselines(rec)
    assert rec["baseline"]["dry@max"]["rate"] == 0.6
    assert bm.health(rec)["health_pct"] is None  # four after the start: not yet
    rec["samples"] = _samples([0.6] * 5 + [0.7] * 4 + [0.75] * 5)
    h = bm.health(rec)
    assert h["keys"]["dry@max"]["recent"] == 0.75
    assert h["health_pct"] == 80 and h["state"] == "worn"
    assert not bm.update_baselines(rec)  # the start stays where it was


def test_health_weights_the_keys_by_samples() -> None:
    rec = {"samples": _samples([0.6] * 15) + _samples([0.3] * 5 + [0.5] * 5, "wet", "off")}
    bm.update_baselines(rec)
    h = bm.health(rec)
    # dry@max 100 % (10 after the start), wet@off 60 % (5 after) → 86.7
    assert h["health_pct"] == 87 and h["state"] == "ok"
    rec["counter"] = {"discharged": 1234.4, "since": "x", "last": 50}
    assert bm.health(rec)["cycles"] == 12.3


def _co(monkeypatch, now):
    co = object.__new__(c.AnyVacCoordinator)
    co._bat_seg, co._battery_learned = {}, {}
    co._battery_store = None
    co._delay_save = lambda *a, **k: None
    monkeypatch.setattr(c.dt_util, "utcnow", lambda: now[0])
    return co


def _dev(battery):
    return SimpleNamespace(duid="s6", data={"battery": battery, "status_state": "docked"})


def test_coordinator_counts_from_pushes_and_snapshots_only_without_them(monkeypatch) -> None:
    now = [T0]
    co = _co(monkeypatch, now)
    co._note_battery(_dev(80))
    co._note_battery(_dev(78))  # no pushes from this robot: the snapshot counts
    assert co.battery_discharged("s6") == 2
    push = lambda lv: co._note_battery_push(  # noqa: E731
        "s6", SimpleNamespace(properties_api=SimpleNamespace(status=SimpleNamespace(battery=lv))))
    push(77)
    push(76)
    co._note_battery(_dev(77))  # a stale snapshot after the push: ignored
    co._note_battery(_dev(76))
    assert co.battery_discharged("s6") == 4
    assert co._battery_payload()["s6"]["counter"]["last"] == 76


@pytest.mark.asyncio
async def test_job_reports_what_the_battery_gave(monkeypatch) -> None:
    """run_finished / job_finished `battery_used` from the discharge counter:
    a charge between two rooms no longer hides what was spent."""
    import custom_components.anyvac.jobrunner as jr
    from tests._fake_robot import Rig, item

    rig = Rig(monkeypatch)
    counter = {"s6": 100.0}
    rig.coord.battery_discharged = lambda duid: counter.get(duid)
    s6 = rig.add("s6", "vacuum.s6", battery=90)
    runner = jr.JobRunner(rig.hass, [item("s6", "vacuum.s6", "dry", "Hall", 1)], mode="dry")
    await runner.start()
    await rig.drain()
    await rig.poll()
    counter["s6"] = 118.0  # 18 % spent, part of it recharged on the way
    s6.data["battery"] = 85
    await rig.finish_room(s6, ["Hall"])
    assert rig.hass.bus.of("anyvac_run_finished")[0]["battery_used"] == 18
    assert rig.hass.bus.of("anyvac_job_finished")[0]["battery_used"] == {"vacuum.s6": 18}
