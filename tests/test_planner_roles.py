"""Vacuum roles as the planner's default (1.66.0, roles.py).

The field fleet: S6 (no water box) and S7 MaxV (water box, used dry only)
vacuum, S8 MaxV Ultra mops. Before roles, `anyvac.clean {rooms: ["Bedroom"],
mode: "both"}` without `vacuums` gave BOTH passes to whichever capable robot
was least loaded — on this fleet the dry pass could land on S8 and the wet one
on S7, because only the AnyVac card knew the roles (its `clean_type` config,
sent as `vacuums`). Every other caller (Room Card, an automation, a voice
assistant) got a different plan than the card.

Built via `object.__new__` like the other planner tests.
"""

from __future__ import annotations

import pytest

from custom_components.anyvac import roles
from custom_components.anyvac.coordinator import AnyVacCoordinator
from custom_components.anyvac.planner import CleanPlanner

S6, S7, S8 = "s6", "s7", "s8"
ENT = {S6: "vacuum.s6", S7: "vacuum.s7_maxv", S8: "vacuum.s8_maxv_ultra"}
WATER = {"water_box_mode": 200}


class _Coord:
    def __init__(self, roles_: dict[str, str]) -> None:
        self.vacuum_roles = roles_
        self.room_sequence = {}
        self.rooms_estimate = {}


class _Data(dict):
    pass


class _Dev:
    def __init__(self, mop_signal: dict | None) -> None:
        self.data = _Data(mop_signal=mop_signal)


def _planner(monkeypatch: pytest.MonkeyPatch, roles_: dict[str, str]) -> CleanPlanner:
    monkeypatch.setattr("custom_components.anyvac.planner.selects_for_duid", lambda hass, duid: {})
    p = object.__new__(CleanPlanner)
    p.hass = None
    p.coord = _Coord(roles_)
    p.devices = {S6: _Dev(None), S7: _Dev(WATER), S8: _Dev(WATER)}
    p.segments = {d: {"Bedroom": 1, "Kitchen": 2} for d in p.devices}
    p.entity_of = dict(ENT)
    p.duid_of_entity = {v: k for k, v in ENT.items()}
    return p


FIELD = {S6: "dry", S7: "dry", S8: "wet"}


def test_both_without_vacuums_follows_the_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """The acceptance case: dry = S6 or S7, wet = S8."""
    p = _planner(monkeypatch, FIELD)
    items, plan = p.build_tasks(["Bedroom"], "both")
    assert "unassigned" not in plan
    assert list(plan["dry"]) in (["vacuum.s6"], ["vacuum.s7_maxv"])
    assert plan["wet"] == {"vacuum.s8_maxv_ultra": ["Bedroom"]}
    kinds = {(it["kind"], it["vacuum"]) for it in items}
    assert ("wet", "vacuum.s8_maxv_ultra") in kinds
    assert all(it["vacuum"] != "vacuum.s8_maxv_ultra" for it in items if it["kind"] == "dry")


def test_plan_is_the_same_for_every_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """No caller needs to know the roles: the same inputs give the same plan."""
    a = _planner(monkeypatch, FIELD).build_tasks(["Bedroom", "Kitchen"], "both")[1]
    b = _planner(monkeypatch, FIELD).build_tasks(["Bedroom", "Kitchen"], "both")[1]
    assert {k: a[k] for k in ("dry", "wet")} == {k: b[k] for k in ("dry", "wet")}
    assert set(a["wet"]) == {"vacuum.s8_maxv_ultra"}
    assert "vacuum.s8_maxv_ultra" not in a["dry"]


def test_auto_behaves_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """No roles at all = the capability-only behaviour from before 1.66.0."""
    p = _planner(monkeypatch, {})
    assert p._allowed("dry", None) == {S6, S7, S8}
    assert p._allowed("wet", None) == {S6, S7, S8}  # hardware gate comes after
    _, plan = p.build_tasks(["Bedroom"], "wet")
    assert set(plan["wet"]) <= {"vacuum.s7_maxv", "vacuum.s8_maxv_ultra"}


def test_explicit_vacuums_win_over_the_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    p = _planner(monkeypatch, FIELD)
    _, plan = p.build_tasks(["Bedroom"], "both", vacuums=["vacuum.s8_maxv_ultra"])
    assert plan["dry"] == {"vacuum.s8_maxv_ultra": ["Bedroom"]}
    assert plan["wet"] == {"vacuum.s8_maxv_ultra": ["Bedroom"]}


def test_explicit_vacuums_for_one_pass_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """`{dry: [...]}` restricts the dry pass; the wet pass keeps the roles."""
    p = _planner(monkeypatch, FIELD)
    _, plan = p.build_tasks(["Bedroom"], "both", vacuums={"dry": ["vacuum.s7_maxv"]})
    assert plan["dry"] == {"vacuum.s7_maxv": ["Bedroom"]}
    assert plan["wet"] == {"vacuum.s8_maxv_ultra": ["Bedroom"]}


def test_a_pin_wins_over_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    p = _planner(monkeypatch, FIELD)
    _, plan = p.build_tasks(["Bedroom"], "both", pin={"Bedroom": {"wet": "vacuum.s7_maxv"}})
    assert plan["wet"] == {"vacuum.s7_maxv": ["Bedroom"]}


def test_a_pin_never_wins_over_the_hardware(monkeypatch: pytest.MonkeyPatch) -> None:
    p = _planner(monkeypatch, FIELD)
    _, plan = p.build_tasks(["Bedroom"], "wet", pin={"Bedroom": {"wet": "vacuum.s6"}})
    assert plan["wet"] == {"vacuum.s8_maxv_ultra": ["Bedroom"]}


def test_role_wet_without_a_water_box_cleans_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    p = _planner(monkeypatch, {S6: "wet", S7: "dry", S8: "dry"})
    _, plan = p.build_tasks(["Bedroom"], "wet")
    assert plan["unassigned"] == {"wet": ["Bedroom"]}


def test_effective_is_role_and_hardware() -> None:
    assert roles.effective("auto", {"mop_signal": None}) == {"dry": True, "wet": False}
    assert roles.effective("auto", {"mop_signal": WATER}) == {"dry": True, "wet": True}
    assert roles.effective("dry", {"mop_signal": WATER}) == {"dry": True, "wet": False}
    assert roles.effective("wet", {"mop_signal": WATER}) == {"dry": False, "wet": True}
    assert roles.effective("both", {"mop_signal": None}) == {"dry": True, "wet": False}


class _Store:
    def __init__(self) -> None:
        self.saved = None

    def async_delay_save(self, func, delay) -> None:
        self.saved = func()


def _coord() -> AnyVacCoordinator:
    c = object.__new__(AnyVacCoordinator)
    c._roles_store = _Store()
    c._pending_saves = {}
    c.data = {S8: _Dev(WATER)}
    c.async_update_listeners = lambda: None
    return c


def test_coordinator_stores_the_role_even_auto() -> None:
    c = _coord()
    assert c.role_attrs(S8) == {"role": "auto", "role_set": False, "role_effective": {"dry": True, "wet": True}}
    c.set_vacuum_role(S8, "wet")
    assert c._roles_store.saved == {S8: "wet"}
    assert c.role_attrs(S8) == {"role": "wet", "role_set": True, "role_effective": {"dry": False, "wet": True}}
    c.set_vacuum_role(S8, "auto")
    assert c.role_attrs(S8)["role_set"] is True  # chosen, so a card does not migrate again
    with pytest.raises(ValueError):
        c.set_vacuum_role(S8, "mop")
