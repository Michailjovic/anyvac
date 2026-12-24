"""1.84.1 (field 2026-12-24): S7 MaxV was called home one second after its
start and reported "no map loaded" from then on. Roborock had no current map
and no room names for it, and every plan left the robot out."""
from __future__ import annotations

from types import SimpleNamespace

from custom_components.anyvac import coordinator as cm
from custom_components.anyvac.coordinator import AnyVacCoordinator

from .test_dock_status_and_modes import _map_data, _rb_coordinator


def _two_maps():
    """A robot with two saved floors, on the second one (like S7 MaxV)."""
    rb = _rb_coordinator(status={})
    home = rb.properties_api.home
    rooms = [SimpleNamespace(segment_id=16, name="Kitchen")]
    here, there = _map_data(), _map_data()
    there.rooms = {17: SimpleNamespace(x0=0, y0=0, x1=1000, y1=1000, name=None, pos_x=None, pos_y=None)}
    here.rooms = {16: SimpleNamespace(x0=0, y0=0, x1=1000, y1=1000, name=None, pos_x=None, pos_y=None)}
    home.home_map_content = {
        0: SimpleNamespace(map_data=there, raw_api_response=b"other floor"),
        1: SimpleNamespace(map_data=here, raw_api_response=b"this floor"),
    }
    home.home_map_info = {
        0: SimpleNamespace(map_flag=0, name="Other", rooms=[SimpleNamespace(segment_id=16, name="Garage")]),
        1: SimpleNamespace(map_flag=1, name="", rooms=rooms),
    }
    home.current_map_data, home.current_rooms = home.home_map_info[1], rooms
    return rb, home


def _names(c, rb):
    return [r["name"] for r in AnyVacCoordinator._extract_device(c, rb).data["rooms"]]


def test_the_last_map_stays_in_use_while_the_robot_reports_none() -> None:
    c = object.__new__(AnyVacCoordinator)
    rb, home = _two_maps()
    assert _names(c, rb) == ["Kitchen"]
    home.current_map_data, home.current_rooms = None, []
    assert _names(c, rb) == ["Kitchen"]
    assert cm._raw_map_bytes(rb, c._last_map_flag(rb.duid)) == b"this floor"


def test_a_map_roborock_no_longer_has_is_not_kept() -> None:
    c = object.__new__(AnyVacCoordinator)
    rb, home = _two_maps()
    _names(c, rb)
    home.current_map_data, home.current_rooms = None, []
    del home.home_map_info[1], home.home_map_content[1]
    assert c._last_map_flag(rb.duid) == 1
    assert "Kitchen" not in _names(c, rb)


def test_another_loaded_map_replaces_the_last_one() -> None:
    c = object.__new__(AnyVacCoordinator)
    rb, home = _two_maps()
    _names(c, rb)
    home.current_map_data, home.current_rooms = home.home_map_info[0], home.home_map_info[0].rooms
    AnyVacCoordinator._extract_device(c, rb)
    assert c._last_map_flag(rb.duid) == 0
