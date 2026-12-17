"""docs/57 §12 (1.81.0): the mop waits for its water, mop and dock tanks.

Until 1.80 a wet room was sent to a robot with an empty clean-water tank (or
no mop), failed on the robot and ended blocked as `water_shortage`. Now the
runner checks the robot and dock before sending: the wet item waits
(`held: "station"`, `held_reason`) and goes on its own once the state clears.
"""
from __future__ import annotations

import pytest

import custom_components.anyvac.jobrunner as jr
from custom_components.anyvac.station import REASONS, wet_block
from tests._fake_robot import Rig, item

S6, S8 = "vacuum.s6", "vacuum.s8"


# -- wet_block -----------------------------------------------------------------


def _dd(ms=None, ds=None):
    return {"mop_signal": ms or {}, "dock_status": ds or {}}


def test_nothing_reported_holds_nothing() -> None:
    assert wet_block(None) is None
    assert wet_block({}) is None
    assert wet_block(_dd({"fan_speed_name": "max"}, {"dock_type": 1})) is None


def test_mop_and_water_box_not_in() -> None:
    assert wet_block(_dd({"water_box_carriage_status": 0, "water_box_status": 1})) == "mop_missing"
    assert wet_block(_dd({"water_box_carriage_status": 1, "water_box_status": 0})) == "water_box_missing"
    assert wet_block(_dd({"water_box_carriage_status": 1, "water_box_status": 1})) is None


def test_robot_water_counts_only_without_a_refilling_dock() -> None:
    assert wet_block(_dd({}, {"water_shortage_status": 1})) == "water_shortage"
    # A washing dock refills the robot before it mops (VOI does the same).
    assert wet_block(_dd({}, {"water_shortage_status": 1, "features": {"is_washable": True}})) is None


def test_dock_tanks() -> None:
    assert wet_block(_dd({}, {"clean_water_box": "out_of_water"})) == "clean_water_empty"
    assert wet_block(_dd({}, {"clean_water_box": "refill_error"})) == "clean_water_refill_error"
    assert wet_block(_dd({}, {"dirty_water_box": "full_not_installed"})) == "dirty_water_full"
    assert wet_block(_dd({}, {"dirty_water_box": "drain_error"})) == "dirty_water_drain_error"
    assert wet_block(_dd({}, {"clean_water_box": "okay", "dirty_water_box": "okay"})) is None


def test_only_water_dock_errors_hold_the_mop() -> None:
    assert wet_block(_dd({}, {"dock_error": "water_empty"})) == "clean_water_empty"
    assert wet_block(_dd({}, {"dock_error": "waste_water_tank_full"})) == "dirty_water_full"
    assert wet_block(_dd({}, {"dock_error": "dirty_tank_latch_open"})) == "dirty_tank_open"
    assert wet_block(_dd({}, {"dock_error": "cleaning_tank_full_or_blocked"})) == "dock_tray_blocked"
    # A dust-bin error does not stop a mop.
    assert wet_block(_dd({}, {"dock_error": "duct_blockage"})) is None


def test_every_reason_is_listed() -> None:
    for dd in (
        _dd({"water_box_carriage_status": 0}), _dd({"water_box_status": 0}),
        _dd({}, {"water_shortage_status": True}), _dd({}, {"clean_water_box": "out_of_water"}),
        _dd({}, {"clean_water_box": "refill_error"}), _dd({}, {"dirty_water_box": "full_not_installed"}),
        _dd({}, {"dirty_water_box": "drain_error"}), _dd({}, {"dock_error": "dirty_tank_latch_open"}),
        _dd({}, {"dock_error": "cleaning_tank_full_or_blocked"}),
    ):
        assert wet_block(dd) in REASONS


# -- the runner ----------------------------------------------------------------


async def _job(rig, items, mode="both"):
    runner = jr.JobRunner(rig.hass, items, mode=mode)
    await runner.start()
    await rig.drain()
    await rig.poll()
    return runner


def _empty(robot) -> None:
    robot.data["dock_status"] = {"clean_water_box": "out_of_water", "features": {"is_washable": True}}


def _refilled(robot) -> None:
    robot.data["dock_status"] = {"clean_water_box": "okay", "features": {"is_washable": True}}


@pytest.mark.asyncio
async def test_empty_tank_holds_the_mop_and_it_goes_once_refilled(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", S8, wet=True)
    _empty(s8)
    runner = await _job(rig, [item("s8", S8, "wet", "Kitchen", 16)], mode="wet")
    wet = runner.items()[0]
    assert rig.hass.services.sent(S8) == []
    assert wet["state"] == "queued" and wet["held"] == "station"
    assert wet["held_reason"] == "clean_water_empty"
    assert runner.queues["s8"]["phase"] == "station"
    assert any("clean water tank is empty" in w for w in runner.warnings)
    assert not runner._closed
    _refilled(s8)
    await rig.poll()
    assert rig.hass.services.sent(S8) == [[16]]
    assert "held" not in wet and "held_reason" not in wet
    assert not any("clean water tank is empty" in w for w in runner.warnings)


@pytest.mark.asyncio
async def test_dry_rooms_of_the_same_robot_go_on(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", S8, wet=True)
    s8.data["mop_signal"]["water_box_carriage_status"] = 0  # mop taken off on purpose
    runner = await _job(rig, [item("s8", S8, "dry", "Kitchen", 16),
                              item("s8", S8, "wet", "Bedroom", 17)])
    assert rig.hass.services.sent(S8) == [[16]]
    wet = next(it for it in runner.items() if it["kind"] == "wet")
    assert wet["held"] == "station" and wet["held_reason"] == "mop_missing"


@pytest.mark.asyncio
async def test_a_failed_dry_pass_wins_over_the_station(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s6 = rig.add("s6", S6)
    s8 = rig.add("s8", S8, wet=True)
    _empty(s8)
    runner = await _job(rig, [item("s6", S6, "dry", "Kitchen", 16),
                              item("s8", S8, "wet", "Kitchen", 19)])
    s6.data.update(status_state="idle")
    rig.hass.bus.async_fire("anyvac_clean_finished", {
        "duid": "s6", "vacuum": S6,
        "rooms_result": [{"room": "Kitchen", "cleaned": True, "active_min": 3.0, "dry": 20,
                          "error": "robot_trapped", "incomplete": True}],
        "errors": [{"code": "robot_trapped", "room": "Kitchen"}],
    })
    await rig.drain()
    s6.data.update(in_cleaning=False, status_state="idle")
    await rig.poll()
    wet = next(it for it in runner.items() if it["kind"] == "wet")
    assert wet["held"] == "dry_failed"
    # Refilling does not release a mop whose vacuuming failed.
    _refilled(s8)
    await rig.poll()
    assert wet["held"] == "dry_failed" and rig.hass.services.sent(S8) == []


@pytest.mark.asyncio
async def test_job_progress_shows_why_and_gives_no_time(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", S8, wet=True)
    _empty(s8)
    runner = await _job(rig, [item("s8", S8, "wet", "Kitchen", 16)], mode="wet")
    wet = runner.items()[0]
    assert wet["held"] == "station"
    # The runner's published snapshot carries both fields for the coordinator.
    assert wet.get("held_reason") == "clean_water_empty"


@pytest.mark.asyncio
async def test_no_prewash_without_water(monkeypatch) -> None:
    rig = Rig(monkeypatch)
    s8 = rig.add("s8", S8, wet=True)
    _empty(s8)
    runner = await _job(rig, [item("s8", S8, "wet", "Kitchen", 16)], mode="wet")
    runner.queues["s8"]["wash"] = {"mode": "time", "interval_min": 15}
    await rig.poll()
    assert rig.hass.services.count("vacuum", "send_command", S8) == 0
