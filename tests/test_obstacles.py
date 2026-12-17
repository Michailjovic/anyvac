"""1.83.0 (docs/57 §12): camera obstacles on the map.

The robot's map carries what its camera saw (cable, shoes, pet waste …) in
the robot's mm space. AnyVac publishes them as `obstacles` (mm),
`obstacles_px` (v2) and `obstacles_home_px` (v3) for the card.
"""
from __future__ import annotations

from types import SimpleNamespace

from custom_components.anyvac.coordinator import (
    OBSTACLES_MAX,
    _extract_obstacles,
    _obstacles_to,
    _px_point,
)


def _ob(x, y, typ=None, desc=None, conf=None, photo=None):
    return SimpleNamespace(x=x, y=y, details=SimpleNamespace(
        type=typ, description=desc, confidence_level=conf, photo_name=photo))


def test_obstacles_with_labels_photos_and_no_ignored_ones() -> None:
    md = SimpleNamespace(
        obstacles=[_ob(1000, 2000, 0, "cable", 9.5), _ob(3000, 1500, 99)],
        obstacles_with_photo=[_ob(1000, 2000, 0, "cable", 9.5, "abc.jpg"), _ob(500, 500, 2, "shoes", 8.0, "x.jpg")],
        ignored_obstacles=[_ob(10, 10, 3, "poop")],
        ignored_obstacles_with_photo=[],
    )
    obs = _extract_obstacles(md)
    assert len(obs) == 3  # the cable twice is one spot; ignored ones stay out
    cable = next(o for o in obs if o["label"] == "cable")
    assert cable == {"x": 1000.0, "y": 2000.0, "type": 0, "label": "cable", "confidence": 9.5, "photo": True}
    unknown = next(o for o in obs if o["type"] == 99)
    assert unknown["label"] is None and unknown["photo"] is False


def test_no_obstacles_no_problem() -> None:
    assert _extract_obstacles(SimpleNamespace()) == []
    assert _extract_obstacles(SimpleNamespace(obstacles=None, obstacles_with_photo=None)) == []


def test_capped() -> None:
    md = SimpleNamespace(obstacles=[_ob(i * 10, 0, 0) for i in range(OBSTACLES_MAX + 20)])
    assert len(_extract_obstacles(md)) == OBSTACLES_MAX


def test_obstacles_follow_the_same_transform_as_the_path() -> None:
    aff = (0.02, 0.0, 10.0, 0.0, -0.02, 500.0)  # mm → px, y flips
    obs = [{"x": 1000.0, "y": 2000.0, "type": 2, "label": "shoes", "confidence": 8.0, "photo": True}]
    [px] = _obstacles_to(obs, lambda p: _px_point(p, aff))
    expect = _px_point({"x": 1000.0, "y": 2000.0}, aff)
    assert (px["x"], px["y"]) == (expect["x"], expect["y"])
    assert px["label"] == "shoes" and px["type"] == 2 and px["photo"] is True
    # A point the transform cannot place is left out.
    assert _obstacles_to(obs, lambda p: None) == []


def test_obstacles_in_the_home_frame_match_the_robot_position_transform() -> None:
    from custom_components.anyvac.coordinator import AnyVacDevice, _apply_home_frame_contract
    from tests.test_home_frame_lifecycle import _registered_two_robot_setup

    frames, robot_frame, room_masks = _registered_two_robot_setup()
    device = AnyVacDevice(
        duid="s6", slug="s6", name="s6",
        data={"vacuum_position": {"x": 1234.0, "y": 567.0}, "charger": None, "rooms": [],
              "obstacles": [{"x": 1234.0, "y": 567.0, "type": 0, "label": "cable", "confidence": None, "photo": False}]},
    )
    _apply_home_frame_contract(device, [], [], frames, robot_frame, room_masks)
    [ob] = device.data["obstacles_home_px"]
    pos = device.data["vacuum_position_home_px"]
    assert (ob["x"], ob["y"]) == (pos["x"], pos["y"]) and ob["label"] == "cable"
    # Without a registration there are none.
    lone = AnyVacDevice(duid="sX", slug="sX", name="sX", data={"rooms": [], "obstacles": [{"x": 1, "y": 2}]})
    _apply_home_frame_contract(lone, [], [], frames, robot_frame, room_masks)
    assert lone.data["obstacles_home_px"] == []
