"""Setting presets in the integration (1.67.0, presets.py).

Field 2026-11-28: Corridor + Bedroom started from a Room Card ran with the
robots' firmware settings — S7 in quiet, S8 mopping with the suction on, S6
one pass — because the presets lived only in the AnyVac card's config and
only that card sent them as `settings`. Now a call without `settings` uses
each vacuum's chosen preset, and `preset` on the call picks one by name.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.anyvac import presets as presetsmod
from custom_components.anyvac.coordinator import AnyVacCoordinator
from custom_components.anyvac.planner import CleanPlanner
from custom_components.anyvac.services import _merge_preset_settings

S6, S7, S8 = "s6", "s7", "s8"
ENT = {S6: "vacuum.s6", S7: "vacuum.s7_maxv", S8: "vacuum.s8_maxv_ultra"}
WATER = {"water_box_mode": 200}


class _Store:
    def __init__(self) -> None:
        self.saved = None

    def async_delay_save(self, func, delay) -> None:
        self.saved = func()


class _Data(dict):
    pass


class _Dev:
    def __init__(self, mop_signal=None) -> None:
        self.data = _Data(mop_signal=mop_signal)


def _coord() -> AnyVacCoordinator:
    c = object.__new__(AnyVacCoordinator)
    c._presets_store = _Store()
    c._pending_saves = {}
    c._vacuum_roles = {S6: "dry", S7: "dry", S8: "wet"}
    c.data = {S6: _Dev(), S7: _Dev(WATER), S8: _Dev(WATER)}
    c.async_update_listeners = lambda: None
    return c


def _planner(monkeypatch: pytest.MonkeyPatch, coord) -> CleanPlanner:
    monkeypatch.setattr("custom_components.anyvac.planner.selects_for_duid",
                        lambda hass, duid: {"mop_mode": f"select.{duid}_mop_mode", "mop_intensity": f"select.{duid}_mop_intensity"}
                        if duid != S6 else {})
    p = object.__new__(CleanPlanner)
    p.hass = None
    p.coord = SimpleNamespace(
        vacuum_roles=coord.vacuum_roles, active_preset=coord.active_preset,
        rooms_estimate={}, room_sequence={},
    )
    p.devices = coord.data
    p.segments = {d: {"Bedroom": 1, "Corridor": 2} for d in p.devices}
    p.entity_of = dict(ENT)
    p.duid_of_entity = {v: k for k, v in ENT.items()}
    return p


def _field(c: AnyVacCoordinator) -> None:
    c.set_presets(S6, [{"id": "deep", "label": "Deep", "fan_speed": "max", "repeat": 2}])
    c.set_presets(S7, [{"id": "std", "label": "Standard", "fan_speed": "max_plus"},
                       {"id": "quiet", "label": "Quiet", "fan_speed": "quiet"}])
    c.set_presets(S8, [{"id": "mop", "label": "Mop", "fan_speed": "off", "mop_mode": "deep", "mop_intensity": "high"},
                       {"id": "light", "label": "Light", "fan_speed": "off", "mop_intensity": "low"}])


def _items(items):
    return {(it["kind"], it["vacuum"], it["room"]): it for it in items}


def test_a_call_without_settings_uses_the_chosen_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The field case: Corridor + Bedroom from a Room Card, no `settings`."""
    c = _coord(); _field(c)
    items, _ = _planner(monkeypatch, c).build_tasks(["Corridor", "Bedroom"], "both")
    by = _items(items)
    s7 = [it for it in items if it["vacuum"] == "vacuum.s7_maxv"]
    s6 = [it for it in items if it["vacuum"] == "vacuum.s6"]
    s8 = [it for it in items if it["vacuum"] == "vacuum.s8_maxv_ultra"]
    assert s6 and all(it["repeat"] == 2 and it["fan_speed"] == "max" for it in s6)
    assert all(it["fan_speed"] == "max_plus" for it in s7)
    assert s8 and all(it["kind"] == "wet" and it["fan_speed"] == "off" for it in s8)
    assert all({"entity_id": "select.s8_mop_intensity", "option": "high"} in it["selects"] for it in s8)
    # A dry pass still forces the water off on a robot that has the select.
    assert all({"entity_id": "select.s7_mop_intensity", "option": "off"} in it["selects"] for it in s7)
    assert by  # sanity


def test_the_choice_is_the_shared_one(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _coord(); _field(c)
    c.select_preset(S7, "Quiet")  # by label
    items, _ = _planner(monkeypatch, c).build_tasks(["Corridor"], "dry", vacuums=["vacuum.s7_maxv"])
    assert [it["fan_speed"] for it in items] == ["quiet"]


def test_explicit_settings_win_per_vacuum_and_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _coord(); _field(c)
    items, _ = _planner(monkeypatch, c).build_tasks(
        ["Bedroom"], "both", vacuums={"dry": ["vacuum.s6"]},
        settings={"dry": {"vacuum.s6": {"fan_speed": "quiet"}}},
    )
    s6 = [it for it in items if it["vacuum"] == "vacuum.s6"]
    s8 = [it for it in items if it["vacuum"] == "vacuum.s8_maxv_ultra"]
    assert s6[0]["fan_speed"] == "quiet" and s6[0]["repeat"] == 1
    assert s8[0]["fan_speed"] == "off"  # no entry for S8: its preset


def test_preset_by_name_on_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _coord(); _field(c)
    p = _planner(monkeypatch, c)
    settings = _merge_preset_settings("clean", p, c, "Light", None)
    items, _ = p.build_tasks(["Bedroom"], "wet", settings=settings)
    s8 = [it for it in items if it["vacuum"] == "vacuum.s8_maxv_ultra"][0]
    assert {"entity_id": "select.s8_mop_intensity", "option": "low"} in s8["selects"]
    # Vacuums without that preset keep their chosen one; settings still win.
    merged = _merge_preset_settings("clean", p, c, "Light", {"wet": {"vacuum.s8_maxv_ultra": {"repeat": 3}}})
    assert merged["wet"] == {"vacuum.s8_maxv_ultra": {"repeat": 3}}
    with pytest.raises(HomeAssistantError):
        _merge_preset_settings("clean", p, c, "Nope", None)
    with pytest.raises(HomeAssistantError):
        _merge_preset_settings("clean", p, c, {"vacuum.s6": "Light"}, None)


def test_an_empty_named_preset_does_not_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _coord(); _field(c)
    c.set_presets(S6, [{"id": "deep", "fan_speed": "max", "repeat": 2}, {"id": "plain"}])
    p = _planner(monkeypatch, c)
    items, _ = p.build_tasks(["Bedroom"], "dry", vacuums=["vacuum.s6"],
                             settings=_merge_preset_settings("clean", p, c, "plain", None))
    # (S6 has no mop selects in this fixture, so the dry pass sends nothing.)
    assert items[0]["repeat"] == 1 and items[0]["fan_speed"] is None


def test_no_presets_behaves_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _coord()
    items, _ = _planner(monkeypatch, c).build_tasks(["Bedroom"], "dry", vacuums=["vacuum.s6"])
    assert items[0]["repeat"] == 1 and items[0]["fan_speed"] is None


def test_coordinator_keeps_the_choice_and_publishes_it() -> None:
    c = _coord()
    assert c.preset_attrs(S7) == {"presets": [], "preset_active": None, "presets_set": False}
    _field(c)
    assert c.preset_attrs(S7)["preset_active"] == "std"
    c.select_preset(S7, "quiet")
    # Replacing the list keeps the choice while it is still there…
    c.set_presets(S7, [{"id": "quiet", "fan_speed": "quiet"}, {"id": "std", "fan_speed": "max"}])
    assert c.preset_attrs(S7)["preset_active"] == "quiet"
    # …and falls back to the first when it is gone.
    c.set_presets(S7, [{"id": "std", "label": "Std"}])
    assert c.preset_attrs(S7)["preset_active"] == "std"
    c.set_presets(S7, [])
    assert c.preset_attrs(S7) == {"presets": [], "preset_active": None, "presets_set": True}
    assert c._presets_store.saved[S7] == {"presets": [], "active": None}
    with pytest.raises(ValueError):
        c.select_preset(S7, "std")


def test_normalize_rejects_and_cleans() -> None:
    assert presetsmod.normalize([{"id": "a", "label": "", "fan_speed": "", "repeat": 9}]) == [
        {"id": "a", "label": "a", "repeat": 3}
    ]
    with pytest.raises(ValueError):
        presetsmod.normalize([{"id": "a"}, {"id": "a"}])
    with pytest.raises(ValueError):
        presetsmod.normalize([{"label": "no id"}])
    assert presetsmod.settings_for({"fan_speed": "max", "mop_mode": "deep", "repeat": 2}, "dry") == {"fan_speed": "max", "repeat": 2}
    assert presetsmod.settings_for({"fan_speed": "off", "mop_mode": "deep"}, "wet") == {"fan_speed": "off", "mop_mode": "deep"}
