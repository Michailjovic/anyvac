"""1.82.0 (docs/57 §11.3, §12): robot errors as an event with the room.

Field 2026-12-17: a notification said S6 got stuck "in the kitchen" while it
stood in the living room — the room came from the HA area of the vacuum's
device. `anyvac_robot_error` carries the room from the map.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import custom_components.anyvac.robot_error as re_mod
from custom_components.anyvac.robot_error import RobotErrorWatcher, error_text


class _Bus:
    def __init__(self) -> None:
        self.fired: list[tuple[str, dict[str, Any]]] = []

    def async_fire(self, name: str, data: dict[str, Any]) -> None:
        self.fired.append((name, dict(data)))


class _Services:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def async_call(self, domain, service, data, blocking=True, context=None):
        self.calls.append((domain, service, dict(data)))


class _Hass:
    def __init__(self, language: str = "en") -> None:
        self.bus = _Bus()
        self.services = _Services()
        self.config = SimpleNamespace(language=language)
        self.tasks: list[Any] = []

    def async_create_task(self, coro, *a, **k):
        self.tasks.append(coro)
        return coro

    async def drain(self) -> None:
        while self.tasks:
            await self.tasks.pop(0)


def _coord(room: str | None = "Living room", confirmed: str | None = None, task=()) -> Any:
    dev = SimpleNamespace(name="S6 Kitchen", data={"vacuum_room_name": room})
    return SimpleNamespace(
        data={"s6": dev},
        _confirmed_room={"s6": confirmed} if confirmed else {},
        _task_item={"s6": set(task)} if task else {},
    )


@pytest.fixture
def timers(monkeypatch):
    """async_call_later, run by hand."""
    pending: list[list[Any]] = []

    def _later(hass, delay, cb):
        entry = [delay, cb, True]
        pending.append(entry)

        def _cancel() -> None:
            entry[2] = False

        return _cancel

    monkeypatch.setattr(re_mod, "async_call_later", _later)
    monkeypatch.setattr("custom_components.anyvac.planner.vacuum_entity_for_duid", lambda hass, duid: "vacuum.s6")

    def run() -> None:
        for entry in list(pending):
            pending.remove(entry)
            if entry[2]:
                entry[1](None)

    return SimpleNamespace(pending=pending, run=run)


def _errors(hass) -> list[dict[str, Any]]:
    return [d for n, d in hass.bus.fired if n == "anyvac_robot_error"]


def test_error_text() -> None:
    assert error_text("robot_trapped") == "robot is stuck"
    assert error_text("robot_trapped", "cs") == "robot uvízl"
    assert error_text("vertical_bumper_pressed", "cs-CZ") == "horní nárazník je zmáčknutý"
    assert error_text("brand_new_code") == "brand new code"
    assert error_text(None) == ""


@pytest.mark.asyncio
async def test_error_fires_once_it_lasts_with_the_room_from_the_map(timers) -> None:
    hass = _Hass()
    w = RobotErrorWatcher(hass, _coord(room="Living room"), settle_s=30)
    w.on_code("s6", None)  # first value: the baseline
    w.on_code("s6", "robot_trapped")
    assert _errors(hass) == []  # not yet: it must last
    timers.run()
    [ev] = _errors(hass)
    assert ev["room"] == "Living room" and ev["code"] == "robot_trapped"
    assert ev["name"] == "S6 Kitchen" and ev["vacuum"] == "vacuum.s6" and ev["text"] == "robot is stuck"
    # The same error again (another push) does not fire twice.
    w.on_code("s6", "robot_trapped")
    timers.run()
    assert len(_errors(hass)) == 1


@pytest.mark.asyncio
async def test_a_short_blip_does_not_fire(timers) -> None:
    hass = _Hass()
    w = RobotErrorWatcher(hass, _coord(), settle_s=30)
    w.on_code("s6", None)
    w.on_code("s6", "charging_error")
    w.on_code("s6", None)  # cleared within the settle time
    timers.run()
    assert _errors(hass) == []


@pytest.mark.asyncio
async def test_an_error_already_there_at_start_is_not_new(timers) -> None:
    hass = _Hass()
    w = RobotErrorWatcher(hass, _coord(), settle_s=0)
    w.on_code("s6", "charging_error")
    assert _errors(hass) == []
    w.on_code("s6", None)
    w.on_code("s6", "robot_trapped")
    assert len(_errors(hass)) == 1


@pytest.mark.asyncio
async def test_the_confirmed_room_wins_and_the_task_is_named(timers) -> None:
    hass = _Hass()
    w = RobotErrorWatcher(hass, _coord(room="Kitchen", confirmed="Bedroom", task=["Bedroom"]), settle_s=0)
    w.on_code("s6", None)
    w.on_code("s6", "wheels_jammed")
    [ev] = _errors(hass)
    assert ev["room"] == "Bedroom" and ev["task_rooms"] == ["Bedroom"]


@pytest.mark.asyncio
async def test_no_notification_unless_turned_on(timers) -> None:
    hass = _Hass()
    w = RobotErrorWatcher(hass, _coord(), settle_s=0)
    w.on_code("s6", None)
    w.on_code("s6", "robot_trapped")
    await hass.drain()
    assert hass.services.calls == []


@pytest.mark.asyncio
async def test_persistent_notification_in_czech_and_dismissed_once_cleared(timers) -> None:
    hass = _Hass(language="cs")
    w = RobotErrorWatcher(hass, _coord(room="Obývák"), settle_s=0, notify=True)
    w.on_code("s6", None)
    w.on_code("s6", "robot_trapped")
    await hass.drain()
    [(dom, svc, data)] = hass.services.calls
    assert (dom, svc) == ("persistent_notification", "create")
    assert data["title"] == "S6 Kitchen – chyba"
    assert data["message"] == "Robot uvízl (Obývák)"
    assert data["notification_id"] == "anyvac_error_s6"
    w.on_code("s6", None)
    await hass.drain()
    assert hass.services.calls[-1][:2] == ("persistent_notification", "dismiss")


@pytest.mark.asyncio
async def test_notify_service_target(timers) -> None:
    hass = _Hass()
    w = RobotErrorWatcher(hass, _coord(room=None), settle_s=0, notify=True, target="notify.mobile_app_phone")
    w.on_code("s6", None)
    w.on_code("s6", "no_dustbin")
    await hass.drain()
    [(dom, svc, data)] = hass.services.calls
    assert (dom, svc) == ("notify", "mobile_app_phone")
    assert data == {"title": "S6 Kitchen – error", "message": "Dustbin is missing"}


def test_bundled_blueprint_reads_the_event() -> None:
    import os

    path = os.path.join(os.path.dirname(re_mod.__file__), "blueprints", "anyvac_robot_error.yaml")

    class _L(yaml.SafeLoader):
        pass

    _L.add_constructor("!input", lambda loader, node: {"!input": loader.construct_scalar(node)})
    bp = yaml.load(open(path, encoding="utf-8"), Loader=_L)
    assert bp["trigger"][0]["event_type"] == "anyvac_robot_error"
    assert set(bp["blueprint"]["input"]) == {"notify_service", "vacuum_filter", "title", "message"}


def test_the_coordinator_hands_every_status_push_to_the_watcher(monkeypatch) -> None:
    from custom_components.anyvac.coordinator import AnyVacCoordinator

    seen: list[tuple[str, Any]] = []
    coord = object.__new__(AnyVacCoordinator)
    coord.robot_errors = SimpleNamespace(on_code=lambda duid, code: seen.append((duid, code)))
    monkeypatch.setattr(AnyVacCoordinator, "_note_battery_push", lambda self, duid, c: None)

    class _Code(int):
        name = "robot_trapped"

    rb = SimpleNamespace(duid="s6", properties_api=SimpleNamespace(status=SimpleNamespace(error_code=_Code(8))))
    coord._on_roborock_update(rb)
    rb.properties_api.status.error_code = 0
    coord._on_roborock_update(rb)
    assert seen == [("s6", "robot_trapped"), ("s6", None)]
