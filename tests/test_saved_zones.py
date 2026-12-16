"""Saved zones per vacuum (docs/54 B5, 1.74.0)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.anyvac import zones as zm
from custom_components.anyvac.coordinator import AnyVacCoordinator
from custom_components.anyvac.services import CLEAN_SAVED_ZONES_SCHEMA, _pick_saved_zones


def test_make_zone_sorts_corners_and_checks() -> None:
    z = zm.make_zone(" Sofa ", 3000.4, 2000, 1000, 500, 2)
    assert z == {"name": "Sofa", "x1": 1000, "y1": 500, "x2": 3000, "y2": 2000, "repeat": 2}
    for bad in (("", 0, 0, 500, 500), ("x" * 41, 0, 0, 500, 500), ("A", 0, 0, 50, 500)):
        with pytest.raises(ValueError):
            zm.make_zone(*bad)
    with pytest.raises(ValueError):
        zm.make_zone("A", 0, 0, 500, 500, 4)


def test_put_rename_and_limit() -> None:
    zones: list = []
    zm.put(zones, zm.make_zone("A", 0, 0, 500, 500))
    zm.put(zones, zm.make_zone("B", 0, 0, 600, 600))
    zm.put(zones, zm.make_zone("A", 0, 0, 700, 700))  # same name: replaced in place
    assert [(z["name"], z["x2"]) for z in zones] == [("A", 700), ("B", 600)]
    zm.put(zones, zm.make_zone("C", 0, 0, 800, 800), from_name="A")  # moved + renamed
    assert [z["name"] for z in zones] == ["C", "B"]
    with pytest.raises(ValueError):
        zm.put(zones, zm.make_zone("B", 0, 0, 800, 800), from_name="C")  # name taken
    with pytest.raises(ValueError):
        zm.rename(zones, "missing", "D")
    zm.rename(zones, "C", "Kitchen corner")
    assert zones[0]["name"] == "Kitchen corner"
    for i in range(zm.ZONES_MAX - 2):
        zm.put(zones, zm.make_zone(f"z{i}", 0, 0, 500, 500))
    with pytest.raises(ValueError):
        zm.put(zones, zm.make_zone("one more", 0, 0, 500, 500))


def test_parse_drops_bad_entries_not_the_store() -> None:
    stored = {
        "s6": [
            {"name": "Ok", "x1": 0, "y1": 0, "x2": 500, "y2": 500, "repeat": 1},
            {"name": "Ok", "x1": 0, "y1": 0, "x2": 900, "y2": 900},  # duplicate
            {"name": "Tiny", "x1": 0, "y1": 0, "x2": 10, "y2": 10},
            {"x1": 0},
        ],
        "s7": "garbage",
    }
    assert zm.parse(stored) == {"s6": [{"name": "Ok", "x1": 0, "y1": 0, "x2": 500, "y2": 500, "repeat": 1}]}


def test_command_params() -> None:
    zones = [zm.make_zone("A", 0, 0, 500, 500, 2), zm.make_zone("B", 100, 100, 900, 900)]
    assert zm.command_params(zones) == [[0, 0, 500, 500, 2], [100, 100, 900, 900, 1]]
    assert zm.command_params(zones, 3) == [[0, 0, 500, 500, 3], [100, 100, 900, 900, 3]]


ROOMS = [{"name": "Kitchen", "x0": 0, "y0": 0, "x1": 4000, "y1": 3000}]


def _coord() -> AnyVacCoordinator:
    c = object.__new__(AnyVacCoordinator)
    c._saved_zones = {}
    c._robot_frame = {}
    c._home_frames = {}
    c._delay_save = lambda *a, **k: None  # type: ignore[method-assign]
    c.async_update_listeners = lambda: None  # type: ignore[method-assign]
    c.data = {}
    return c


def test_coordinator_keeps_and_publishes_zones() -> None:
    c = _coord()
    c.set_saved_zone("s6", "Sofa", 1000, 2000, 3000, 500, 2)
    c.set_saved_zone("s6", "Sofa", 1000, 500, 3500, 2000, 2, from_name="Sofa")
    c.rename_saved_zone("s6", "Sofa", "Under the sofa", repeat=3)
    assert c.saved_zones("s6") == [
        {"name": "Under the sofa", "x1": 1000, "y1": 500, "x2": 3500, "y2": 2000, "repeat": 3}
    ]
    c.mm_to_home_px = lambda duid, x, y: (x / 10, y / 10)  # type: ignore[method-assign]
    device = SimpleNamespace(duid="s6", data={"rooms": ROOMS})
    aff = (0.05, 0.0, 10.0, 0.0, -0.05, 500.0)  # py flips: y up in mm, down in px
    (z,) = c._published_saved_zones(device, aff)
    assert z["px"] == [60.0, 400.0, 185.0, 475.0]
    assert z["home_px"] == [100.0, 50.0, 350.0, 200.0]
    assert z["room"] == "Kitchen"
    c.mm_to_home_px = lambda duid, x, y: None  # type: ignore[method-assign]
    assert c._published_saved_zones(device, None)[0]["px"] is None
    assert c.remove_saved_zone("s6", "missing") == []
    assert c.remove_saved_zone("s6") == ["Under the sofa"]
    assert c.saved_zones("s6") == []


def test_clean_picks_named_zones_once_in_order() -> None:
    zones = [zm.make_zone("A", 0, 0, 500, 500), zm.make_zone("B", 0, 0, 600, 600)]
    assert [z["name"] for z in _pick_saved_zones(zones, ["B", "A", "B"], "s6")] == ["B", "A"]
    with pytest.raises(HomeAssistantError):
        _pick_saved_zones(zones, ["C"], "s6")
    assert CLEAN_SAVED_ZONES_SCHEMA({"names": "A"})["names"] == ["A"]
    with pytest.raises(Exception):
        CLEAN_SAVED_ZONES_SCHEMA({"names": ["a", "b", "c", "d", "e", "f"]})
