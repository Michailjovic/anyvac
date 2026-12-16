"""Options flow: one role per vacuum (1.66.0). The roles go to the
integration's store (the same one `anyvac.set_vacuum_role` writes), never into
the config entry's options — changing a role must not reload AnyVac."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import probatio

from homeassistant.helpers import config_validation as cv

from custom_components.anyvac import config_flow
from custom_components.anyvac.config_flow import ROLES_SECTION, AnyVacOptionsFlow


class _Coord:
    def __init__(self) -> None:
        self.data = {"s6": object(), "s8": object()}
        self.roles: dict[str, str] = {"s8": "wet"}
        self.saved = 0

    @property
    def ignored_duids(self) -> frozenset[str]:
        return frozenset(d for d, r in self.roles.items() if r == "ignored")

    def vacuum_role(self, duid: str) -> str:
        return self.roles.get(duid, "auto")

    def set_vacuum_role(self, duid: str, role: str, *, reload: bool = True) -> bool:
        old = self.roles.get(duid)
        self.roles[duid] = role
        return "ignored" in (old, role) and old != role

    async def async_save_roles(self) -> None:
        self.saved += 1


def _flow(monkeypatch: pytest.MonkeyPatch, coord: _Coord) -> AnyVacOptionsFlow:
    ents = {"s6": "vacuum.s6", "s8": "vacuum.s8_maxv_ultra", "bunker": "vacuum.s7_bunker"}
    monkeypatch.setattr(config_flow, "vacuum_entity_for_duid", lambda hass, duid: ents.get(duid))
    entry = SimpleNamespace(runtime_data=coord, options={"live_position_local": True})
    monkeypatch.setattr(AnyVacOptionsFlow, "config_entry", property(lambda self: entry))
    flow = AnyVacOptionsFlow()
    flow.hass = None
    flow.handler = "anyvac"
    flow.flow_id = "x"
    return flow


def test_form_has_one_role_per_vacuum_and_serializes(monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _flow(monkeypatch, _Coord())
    res = asyncio.run(flow.async_step_init(None))
    schema = probatio.to_field_list(res["data_schema"], custom_serializer=cv.custom_serializer)
    sec = next(f for f in schema if f["name"] == ROLES_SECTION)
    fields = {f["name"]: f for f in sec["schema"]}
    assert set(fields) == {"vacuum.s6", "vacuum.s8_maxv_ultra"}
    assert fields["vacuum.s8_maxv_ultra"]["default"] == "wet"
    assert fields["vacuum.s6"]["default"] == "auto"
    assert fields["vacuum.s6"]["selector"]["select"]["translation_key"] == "vacuum_role"
    # What the frontend sends back validates against the same schema.
    ok = res["data_schema"]({ROLES_SECTION: {"vacuum.s6": "dry", "vacuum.s8_maxv_ultra": "wet"}})
    assert ok[ROLES_SECTION] == {"vacuum.s6": "dry", "vacuum.s8_maxv_ultra": "wet"}


def test_submit_writes_roles_to_the_store_not_the_options(monkeypatch: pytest.MonkeyPatch) -> None:
    coord = _Coord()
    flow = _flow(monkeypatch, coord)
    res = asyncio.run(flow.async_step_init({
        ROLES_SECTION: {"vacuum.s6": "dry", "vacuum.s8_maxv_ultra": "wet"},
        "expose_legacy_mm_attributes": False,
        "live_position_local": True,
    }))
    assert coord.roles == {"s6": "dry", "s8": "wet"}
    assert ROLES_SECTION not in res["data"]
    assert res["data"] == {"expose_legacy_mm_attributes": False, "live_position_local": True}


class _Hass:
    def __init__(self) -> None:
        self.reloaded: list[str] = []
        self.config_entries = SimpleNamespace(async_reload=self._reload)

    async def _reload(self, entry_id: str) -> None:
        self.reloaded.append(entry_id)

    def async_create_task(self, coro):
        try:  # the fake reload never suspends
            coro.send(None)
        except StopIteration:
            pass


def test_ignored_vacuum_stays_in_the_form_to_be_brought_back(monkeypatch: pytest.MonkeyPatch) -> None:
    coord = _Coord()
    coord.roles["bunker"] = "ignored"  # no data: AnyVac does not read it
    flow = _flow(monkeypatch, coord)
    res = asyncio.run(flow.async_step_init(None))
    schema = probatio.to_field_list(res["data_schema"], custom_serializer=cv.custom_serializer)
    sec = next(f for f in schema if f["name"] == ROLES_SECTION)
    fields = {f["name"]: f for f in sec["schema"]}
    assert fields["vacuum.s7_bunker"]["default"] == "ignored"
    assert "ignored" in fields["vacuum.s6"]["selector"]["select"]["options"]


def test_ignoring_a_vacuum_saves_roles_and_reloads_once(monkeypatch: pytest.MonkeyPatch) -> None:
    coord = _Coord()
    flow = _flow(monkeypatch, coord)
    flow.hass = _Hass()
    flow.config_entry.entry_id = "e1"
    asyncio.run(flow.async_step_init({
        ROLES_SECTION: {"vacuum.s6": "ignored", "vacuum.s8_maxv_ultra": "wet"},
        "live_position_local": True,
    }))
    assert coord.roles["s6"] == "ignored" and coord.saved == 1
    assert flow.hass.reloaded == ["e1"]
    # Options changed as well: the update listener reloads, not the flow.
    flow.hass.reloaded.clear()
    asyncio.run(flow.async_step_init({
        ROLES_SECTION: {"vacuum.s6": "dry", "vacuum.s8_maxv_ultra": "wet"},
        "live_position_local": False,
    }))
    assert coord.roles["s6"] == "dry" and flow.hass.reloaded == []
