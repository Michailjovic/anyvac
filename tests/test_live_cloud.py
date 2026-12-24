"""docs/54 (1.70.0) — live position from the FULL map over the cloud, only
while the AnyVac card is open (`anyvac.live_view`).

`parse_full_map` is checked against python-roborock's own `MapParser` (the one
Home Assistant uses) on a synthetic map that carries the robot position, the
path and the mop flags; the poller tests use the same fake coordinator as
test_livediff.py.
"""

from __future__ import annotations

import struct
from typing import Any

import pytest

from custom_components.anyvac import livediff, localchannel
from custom_components.anyvac.coordinator import AnyVacCoordinator, AnyVacDevice

from ._synthetic_raw_map import make_raw_map

CALIB = [
    {"vacuum": {"x": 25500, "y": 25500}, "map": {"x": 255.0, "y": 255.0}},
    {"vacuum": {"x": 26500, "y": 25500}, "map": {"x": 265.0, "y": 255.0}},
    {"vacuum": {"x": 25500, "y": 26500}, "map": {"x": 255.0, "y": 245.0}},
]


def _block(btype: int, data: bytes, header: bytes = b"") -> bytes:
    hlen = 8 + len(header)
    return struct.pack("<HHI", btype, hlen, len(data)) + header + data


def full_map(
    points: list[tuple[int, int]],
    pos: tuple[int, int, int] | None = (25000, 24000, 90),
    flags: list[int] | None = None,
    map_sequence: int = 7,
    image: bool = True,
) -> bytes:
    if image:
        out = make_raw_map(40, 30, top=230, left=230, map_sequence=map_sequence, rooms={16: (2, 2, 20, 20)})
    else:  # header only — the library then parses the blocks without rendering
        out = bytearray(20)
        struct.pack_into("<H", out, 0x02, 20)
        struct.pack_into("<i", out, 0x0C, 1)
        struct.pack_into("<i", out, 0x10, map_sequence)
        out = bytes(out)
    if pos is not None:
        out += _block(8, struct.pack("<iii", *pos))
    path = b"".join(struct.pack("<HH", x, y) for x, y in points)
    # PATH header: point_length, point_size, angle (library reads data at +0x14).
    out += _block(3, path, struct.pack("<iii", len(points), 1, 0))
    if flags is not None:
        out += _block(18, bytes(flags))
    return out


PTS = [(25000 + 10 * i, 24000 + 5 * i) for i in range(12)]
FLAGS = [0] * 5 + [1] * 4 + [0] * 3


def test_full_map_decodes_like_the_library_parser() -> None:
    from roborock.map.map_parser import MapParser, MapParserConfig

    # The library's own block walk (the parser Home Assistant uses), without the
    # image render, which a synthetic IMAGE block cannot satisfy.
    raw = full_map(PTS, flags=FLAGS, image=False)
    md = MapParser(MapParserConfig())._map_parser.parse(raw)

    ours = livediff.parse_full_map(raw)
    assert ours is not None
    assert ours["map_sequence"] == md.additional_parameters["map_sequence"] == 7
    assert ours["pos"] == {"x": md.vacuum_position.x, "y": md.vacuum_position.y, "a": md.vacuum_position.a}
    lib_pts = [(p.x, p.y) for seg in md.path.path for p in seg]
    assert ours["points"] == lib_pts and len(ours["points"]) == 12
    lib_mop = [(p.x, p.y) for seg in md.mop_path.path for p in seg]
    ours_mop = [p for p, f in zip(ours["points"], ours["flags"]) if f]
    assert ours_mop == lib_mop and len(lib_mop) == 4


def test_full_map_walks_past_the_image_block() -> None:
    with_image = livediff.parse_full_map(full_map(PTS, flags=FLAGS))
    without = livediff.parse_full_map(full_map(PTS, flags=FLAGS, image=False))
    assert with_image == without and len(with_image["points"]) == 12


def test_full_map_without_mop_block_is_dry_and_junk_is_none() -> None:
    ours = livediff.parse_full_map(full_map(PTS))
    assert ours["flags"] == [0] * 12
    assert livediff.parse_full_map(b"short") is None
    assert livediff.parse_full_map(None) is None
    assert livediff.last_path_point(full_map(PTS)) == (12, PTS[-1])


def test_extension_continues_the_snapshot_only() -> None:
    full = livediff.parse_full_map(full_map(PTS, flags=FLAGS))
    ext = livediff.extension_since(full, 8, PTS[7])
    assert ext["start"] == 8 and ext["points"] == PTS[8:] and ext["flags"] == FLAGS[8:]
    assert ext["pos"] == {"x": 25000, "y": 24000, "a": 90}
    # A new task restarted the trace: point base-1 is not the snapshot's last one.
    other = livediff.extension_since(full, 8, (1, 1))
    assert other["points"] == [] and other["start"] is None and other["pos"] is not None
    # Fewer points than the snapshot (the trace was reset) — position only.
    assert livediff.extension_since(full, 20, PTS[-1])["points"] == []
    assert livediff.extension_since(full, 8, None)["points"] == []


# ---------------------------------------------------------------- the poller


class _Hass:
    def __init__(self) -> None:
        self.tasks: list[str] = []

    def async_create_background_task(self, coro: Any, name: str) -> None:
        self.tasks.append(name)
        coro.close()


class _Channel:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.sent: list[Any] = []

    async def send_command(self, command: Any) -> Any:
        self.sent.append(command)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _rb(answer: Any, snapshot: bytes | None) -> Any:
    trait = type("Trait", (), {})()
    trait.rpc_channel = _Channel(answer)
    trait.command = "get_map_v1"
    trait.raw_api_response = b"untouched"
    props = type("Props", (), {})()
    props.map_content = trait
    rb = type("RB", (), {})()
    rb.properties_api = props
    rb.snapshot = snapshot
    return rb


def _coord(rb: Any, path_points: int = 8, cleaning: bool = True) -> AnyVacCoordinator:
    c = object.__new__(AnyVacCoordinator)
    c._pending_saves = {}
    c.data = {"d1": AnyVacDevice(duid="d1", slug="d1", name="S6", data={
        "path_points": path_points, "calibration_points": CALIB, "in_cleaning": cleaning})}
    c._dry_path_open = {"d1": True}
    c._wet_path_open = {"d1": False}
    c._robot_frame, c._home_frames = {}, {}
    c._live, c._live_pub = {}, {}
    c._live_inflight, c._live_fails, c._live_backoff = set(), {}, {}
    c._live_nodiff, c._live_stats = {}, {}
    c._live_unsupported = set()
    c._live_enabled = True
    c._live_cloud_enabled = True
    c._live_cloud_interval = 10
    c._live_view_until, c._live_view_all_until = {}, 0.0
    c._live_anchor = {}
    c.roborock_coordinator_for = lambda duid: rb  # type: ignore[method-assign]
    c.hass = _Hass()
    c.updates = 0

    def _upd() -> None:
        c.updates += 1

    c.async_update_listeners = _upd  # type: ignore[method-assign]
    return c


@pytest.fixture
def no_local(monkeypatch: pytest.MonkeyPatch) -> None:
    v1 = type("V1", (), {"is_local_connected": False})()
    monkeypatch.setattr(localchannel, "v1_channel_of", lambda rb: v1)


@pytest.fixture
def snapshot_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.anyvac import coordinator as coordinator_mod

    monkeypatch.setattr(coordinator_mod, "_raw_map_bytes", lambda rb, last=None: rb.snapshot)


def test_cloud_tick_needs_a_viewer(no_local: None) -> None:
    c = _coord(_rb(None, None))
    c._live_cloud_tick()
    assert c.hass.tasks == []  # nobody looks
    c.note_live_view(["d1"])
    c._live_cloud_tick()
    assert c.hass.tasks == ["anyvac live cloud d1"]


def test_cloud_tick_skips_other_vacuums_and_expired_views(no_local: None) -> None:
    c = _coord(_rb(None, None))
    c.note_live_view(["d2"])  # a card that shows another vacuum only
    c._live_cloud_tick()
    assert c.hass.tasks == []
    c.note_live_view(None)  # a card without a vacuum list = all
    c._live_view_all_until = 0.0  # ... that has expired
    c._live_cloud_tick()
    assert c.hass.tasks == []


def test_cloud_tick_only_while_cleaning_and_not_backing_off(no_local: None) -> None:
    c = _coord(_rb(None, None), cleaning=False)
    c.note_live_view(None)
    c._live_cloud_tick()
    assert c.hass.tasks == []
    c.data["d1"].data["in_cleaning"] = True
    c._live_backoff["d1"] = float("inf")
    c._live_cloud_tick()
    assert c.hass.tasks == []
    c._live_backoff["d1"] = 0.0
    c._live_inflight.add("d1")
    c._live_cloud_tick()
    assert c.hass.tasks == []  # one fetch in flight per robot


def test_local_diff_wins_over_the_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    v1 = type("V1", (), {"is_local_connected": True})()
    monkeypatch.setattr(localchannel, "v1_channel_of", lambda rb: v1)
    c = _coord(_rb(None, None))
    c.note_live_view(None)
    c._live_cloud_tick()
    assert c.hass.tasks == []  # S8: the local diff covers it
    c._live_unsupported.add("d1")  # S6/S7 MaxV: the firmware has no diff
    c._live_cloud_tick()
    assert c.hass.tasks == ["anyvac live cloud d1"]


@pytest.mark.asyncio
async def test_cloud_fetch_extends_the_snapshot(no_local: None, snapshot_raw: None) -> None:
    rb = _rb(full_map(PTS, flags=FLAGS), full_map(PTS[:8]))
    c = _coord(rb, path_points=8)
    c._live_inflight.add("d1")
    await c._live_cloud_fetch("d1")
    live = c.live_for("d1")
    assert live is not None and live["base_points"] == 8 and c.updates == 1
    assert len(live["dry_px"][0]) == 4 and live["pos_px"] is not None
    st = c.live_stats_for("d1")
    assert st["source"] == "cloud" and st["with_points"] == 1
    assert st["cloud_bytes"] == len(rb.properties_api.map_content.rpc_channel.answer)
    assert rb.properties_api.map_content.raw_api_response == b"untouched"  # trait not touched
    assert "d1" not in c._live_inflight


@pytest.mark.asyncio
async def test_new_task_since_the_snapshot_moves_only_the_robot(no_local: None, snapshot_raw: None) -> None:
    other = [(30000 + i, 30000) for i in range(12)]  # the trace restarted
    rb = _rb(full_map(other), full_map(PTS[:8]))
    c = _coord(rb, path_points=8)
    await c._live_cloud_fetch("d1")
    live = c.live_for("d1")
    assert live["dry_px"] == [] and live["pos_px"] is not None


@pytest.mark.asyncio
async def test_cloud_failures_back_off_after_three(no_local: None, snapshot_raw: None) -> None:
    rb = _rb(RuntimeError("Something went wrong creating the map"), None)
    c = _coord(rb)
    await c._live_cloud_fetch("d1")
    assert "d1" not in c._live_backoff  # one failure (a task change) never pauses
    await c._live_cloud_fetch("d1")
    await c._live_cloud_fetch("d1")
    assert c._live_backoff["d1"] > 0
    assert c.live_stats_for("d1")["failed"] == 3


@pytest.mark.asyncio
async def test_live_view_service_resolves_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.anyvac import services as services_mod

    seen: list[Any] = []

    class _C:
        data = {"d1": object(), "d2": object()}

        def note_live_view(self, duids: Any) -> None:
            seen.append(duids)

    hass = type("H", (), {})()
    registered: dict[str, Any] = {}

    class _Services:
        def has_service(self, domain: str, name: str) -> bool:
            return False

        def async_register(self, domain: str, name: str, handler: Any, **kw: Any) -> None:
            registered[name] = (handler, kw["schema"])

    hass.services = _Services()
    monkeypatch.setattr(services_mod, "_coordinators", lambda h: [_C()])
    monkeypatch.setattr(services_mod, "duid_for_entity",
                        lambda h, e: {"vacuum.s6": "d1"}.get(e))
    services_mod.async_register_services(hass)
    handler, schema = registered["live_view"]
    call = type("Call", (), {})()
    call.data = schema({"vacuums": ["vacuum.s6", "d2", "vacuum.unknown"]})
    await handler(call)
    call.data = schema({})
    await handler(call)
    assert seen == [["d1", "d2"], None]


# ------------------------------------------------- 1.70.1: remembered "no diff"


def test_no_diff_is_remembered_and_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    saved: list[Any] = []
    c = _coord(_rb(None, None))
    c._live_unsupported_meta = {}
    c._live_unsupported_store = object()
    c._delay_save = lambda store, fn, delay: saved.append(fn())  # type: ignore[method-assign]
    c._mark_live_unsupported("d1", "no_diff")
    assert saved and saved[-1]["d1"]["reason"] == "no_diff"

    # A fresh start loads it: S7 goes to the cloud at once, not after a minute.
    fresh = _coord(_rb(None, None))
    fresh._live_unsupported_meta = {}
    old = (dt_util.utcnow() - timedelta(days=40)).isoformat()
    fresh._load_live_unsupported({**saved[-1], "d2": {"reason": "method", "at": old}, "d3": "junk"})
    assert fresh._live_unsupported == {"d1"}  # d2 is old enough to be probed again
    assert fresh.live_stats_for("d1")["unsupported"] == "no_diff"
