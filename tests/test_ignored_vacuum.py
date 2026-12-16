"""1.79.0: a vacuum "not managed by AnyVac" (role `ignored`)."""
from __future__ import annotations

from types import SimpleNamespace

import custom_components.anyvac as anyvac_init
from custom_components.anyvac import coordinator as coordinator_mod
from custom_components.anyvac import roles


def test_ignored_is_a_role_without_passes() -> None:
    assert "ignored" in roles.ROLES
    full = {"mop_signal": {"water_box_mode": 203}}
    assert roles.effective("ignored", full) == {"dry": False, "wet": False}
    assert roles.effective("both", full) == {"dry": True, "wet": True}


def test_managed_coords_leave_the_ignored_vacuum_out() -> None:
    a, b, c = (SimpleNamespace(duid=d) for d in ("s6", "bunker", "s8"))
    assert coordinator_mod.managed_coords([a, b, c], frozenset({"bunker"})) == [a, c]
    assert coordinator_mod.managed_coords([a, b], frozenset()) == [a, b]


class _Store:
    def __init__(self) -> None:
        self.saved = None

    def async_delay_save(self, fn, _delay) -> None:
        self.saved = fn()

    async def async_save(self, data) -> None:
        self.saved = data


def _coord():
    c = object.__new__(coordinator_mod.AnyVacCoordinator)
    c._vacuum_roles = {"s8": "wet"}
    c._roles_store = _Store()
    c._pending_saves = {}
    c.tasks = []
    c.hass = SimpleNamespace(async_create_task=lambda coro: (c.tasks.append(coro), coro.close()))
    c.config_entry = SimpleNamespace(entry_id="e1")
    c.updates = 0
    c.async_update_listeners = lambda: setattr(c, "updates", c.updates + 1)
    return c


def test_ignoring_reloads_other_role_changes_do_not() -> None:
    c = _coord()
    assert c.set_vacuum_role("s6", "dry") is False
    assert c.tasks == [] and c.updates == 1
    assert c.set_vacuum_role("bunker", "ignored") is True
    assert len(c.tasks) == 1 and c.ignored_duids == frozenset({"bunker"})
    # Back in: reload again.
    assert c.set_vacuum_role("bunker", "auto") is True and len(c.tasks) == 2
    assert c.ignored_duids == frozenset()
    # The options flow reloads itself.
    assert c.set_vacuum_role("s6", "ignored", reload=False) is True and len(c.tasks) == 2


class _Reg:
    def __init__(self, entries) -> None:
        self.entries = entries
        self.removed: list[str] = []

    def async_remove(self, entity_id: str) -> None:
        self.removed.append(entity_id)


def test_entities_of_an_ignored_vacuum_are_removed(monkeypatch) -> None:
    ents = [
        SimpleNamespace(entity_id="sensor.bunker_map", unique_id="bunker_anyvac_map"),
        SimpleNamespace(entity_id="image.bunker_reach", unique_id="bunker_anyvac_reach"),
        SimpleNamespace(entity_id="image.bunker_reach_home", unique_id="bunker_anyvac_reach_home"),
        SimpleNamespace(entity_id="sensor.s6_map", unique_id="s6_anyvac_map"),
        SimpleNamespace(entity_id="sensor.room_kitchen_dry", unique_id="anyvac_room_kitchen_dry"),
    ]
    reg = _Reg(ents)
    monkeypatch.setattr(anyvac_init.er, "async_get", lambda hass: reg)
    monkeypatch.setattr(anyvac_init.er, "async_entries_for_config_entry", lambda r, eid: r.entries)
    anyvac_init._remove_ignored_entities(None, SimpleNamespace(entry_id="e1"), frozenset({"bunker"}))
    assert reg.removed == ["sensor.bunker_map", "image.bunker_reach", "image.bunker_reach_home"]
    reg.removed.clear()
    anyvac_init._remove_ignored_entities(None, SimpleNamespace(entry_id="e1"), frozenset())
    assert reg.removed == []
