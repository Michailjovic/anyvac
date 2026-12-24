"""docs/54 B1 (1.76.0): room rules — skip a room while an entity is in a state."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import custom_components.anyvac.jobrunner as jr
from custom_components.anyvac import rules as rm
from custom_components.anyvac.coordinator import AnyVacCoordinator
from custom_components.anyvac.services import _apply_room_rules
from tests._fake_robot import Rig, item

DOOR = "binary_sensor.bedroom_door"


def test_rule_checks_and_store_parse() -> None:
    r = rm.make_rule(DOOR, "off")
    assert r == {"entity_id": DOOR, "state": "off", "action": "skip", "resume": True}
    for bad in (("nodot", "off"), (DOOR, ""), (DOOR, "off", "explode")):
        with pytest.raises(ValueError):
            rm.make_rule(*bad)
    rules: list = []
    rm.put(rules, r)
    rm.put(rules, rm.make_rule(DOOR, "on", "stop"))  # same entity: replaced
    assert rules == [{"entity_id": DOOR, "state": "on", "action": "stop", "resume": True}]
    for i in range(3):
        rm.put(rules, rm.make_rule(f"sensor.x{i}", "1"))
    with pytest.raises(ValueError):
        rm.put(rules, rm.make_rule("sensor.x9", "1"))
    assert rm.parse({"Bedroom": [{"entity_id": DOOR, "state": "off"}, {"bad": 1}], "Hall": "x"}) == {
        "Bedroom": [{"entity_id": DOOR, "state": "off", "action": "skip", "resume": True}]
    }


def test_blocking_needs_the_state_now() -> None:
    table = {"Bedroom": [rm.make_rule(DOOR, "off")], "Hall": [rm.make_rule("sensor.nobody", "x")]}
    states = {DOOR: "off"}
    out = rm.blocking(table, ["Bedroom", "Kitchen"], states.get)
    assert out == [{"room": "Bedroom", "entity_id": DOOR, "state": "off", "action": "skip"}]
    # docs/58 A9: a rule whose entity cannot be read holds its room.
    assert rm.blocking(table, ["Hall"], states.get) == [
        {"room": "Hall", "entity_id": "sensor.nobody", "state": "unavailable", "action": "skip", "unknown": True}]
    states[DOOR] = "on"
    assert rm.blocking(table, ["Bedroom"], states.get) == []


def _coord(states: dict) -> AnyVacCoordinator:
    c = object.__new__(AnyVacCoordinator)
    c.hass = SimpleNamespace(states=SimpleNamespace(get=lambda e: SimpleNamespace(state=states[e]) if e in states else None))
    c._room_rules = {}
    c._rule_ents = frozenset(("x",))  # not watching in the test
    c._rule_unsub = None
    c._delay_save = lambda *a, **k: None  # type: ignore[method-assign]
    c._watch_rule_entities = lambda: None  # type: ignore[method-assign]
    c.async_update_listeners = lambda: None  # type: ignore[method-assign]
    c.data = {"s6": SimpleNamespace(data={})}
    return c


def test_coordinator_keeps_publishes_and_filters() -> None:
    states = {DOOR: "off"}
    c = _coord(states)
    c.set_room_rule("Bedroom", DOOR, "off")
    assert c.data["s6"].data["room_rules"] == {"Bedroom": [{**rm.make_rule(DOOR, "off"), "active": True}]}
    call = SimpleNamespace(data={})
    assert _apply_room_rules(c, ["Bedroom", "Kitchen"], call) == (
        ["Kitchen"], [{"room": "Bedroom", "entity_id": DOOR, "state": "off", "action": "skip"}])
    assert _apply_room_rules(c, ["Bedroom"], SimpleNamespace(data={"ignore_rules": True})) == (["Bedroom"], [])
    assert c.remove_room_rule("Bedroom", "sensor.other") == 0
    assert c.remove_room_rule("Bedroom") == 1
    assert c.room_rules() == {}


def _rig(monkeypatch, rules: dict) -> Rig:
    rig = Rig(monkeypatch)
    rig.coord.room_rules = lambda: rules
    return rig


@pytest.mark.asyncio
async def test_rule_holds_waiting_room_and_gives_it_back(monkeypatch) -> None:
    rig = _rig(monkeypatch, {"Bedroom": [rm.make_rule(DOOR, "off")]})
    rig.hass.entity_states[DOOR] = SimpleNamespace(state="on", attributes={})
    s6 = rig.add("s6", "vacuum.s6")
    runner = jr.JobRunner(rig.hass, [item("s6", "vacuum.s6", "dry", "Kitchen", 1),
                                     item("s6", "vacuum.s6", "dry", "Bedroom", 2)], mode="dry")
    await runner.start()
    await rig.drain()
    await rig.poll()
    assert any(DOOR in ents for ents, _ in rig.trackers)
    await rig.set_entity(DOOR, "off")  # door closed while Kitchen is cleaned
    bed = next(it for it in runner.items() if it["rooms"] == ["Bedroom"])
    assert bed["state"] == "blocked" and bed["reason"] == "rule" and bed["rule_entity"] == DOOR
    ev = rig.hass.bus.of("anyvac_room_rule")
    assert ev[-1]["active"] is True and ev[-1]["room"] == "Bedroom" and ev[-1]["items"] == [bed["id"]]
    await rig.set_entity(DOOR, "on")  # opened again
    assert bed["state"] == "queued" and "reason" not in bed
    assert rig.hass.bus.of("anyvac_room_rule")[-1]["active"] is False
    await rig.finish_room(s6, ["Kitchen"])
    assert rig.hass.services.sent("vacuum.s6") == [[1], [2]]


@pytest.mark.asyncio
async def test_stop_leaves_the_room_under_way(monkeypatch) -> None:
    rig = _rig(monkeypatch, {"Kitchen": [rm.make_rule("binary_sensor.kitchen_presence", "on", "stop", resume=False)]})
    rig.hass.entity_states["binary_sensor.kitchen_presence"] = SimpleNamespace(state="off", attributes={})
    s6 = rig.add("s6", "vacuum.s6")
    runner = jr.JobRunner(rig.hass, [item("s6", "vacuum.s6", "dry", "Kitchen", 1),
                                     item("s6", "vacuum.s6", "dry", "Hall", 3)], mode="dry")
    await runner.start()
    await rig.drain()
    await rig.poll()
    kit = runner.items()[0]
    assert kit["state"] == "active"
    await rig.set_entity("binary_sensor.kitchen_presence", "on")
    assert kit["state"] == "blocked" and kit["reason"] == "rule"
    assert rig.hass.services.count("vacuum", "pause", "vacuum.s6") == 1
    assert "s6" in rig.coord.discarded  # nothing learned from the cut room
    await rig.set_entity("binary_sensor.kitchen_presence", "off")
    assert kit["state"] == "blocked"  # resume off: stays held
