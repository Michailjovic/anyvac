"""docs/55 §7 (1.78.0, DEV): the always-on error recorder."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.anyvac import errorrec

UTC = timezone.utc
NOW = datetime(2026, 12, 16, 11, 2, 7, tzinfo=UTC)


def _msg(protocol, body=None, raw=None):
    payload = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    return SimpleNamespace(protocol=protocol, payload=payload)


def _push(state):
    return _msg(102, {"dps": {"102": json.dumps({"method": "props", "params": {"state": state}})}})


# -- when a stop opens an incident --------------------------------------------

@pytest.mark.parametrize(
    ("prev", "state", "in_cleaning", "task_open", "want"),
    [
        # The user's case: the robot pauses in a room it has not finished.
        ("segment_cleaning", "paused", True, True, "paused_unfinished"),
        ("cleaning", "paused", True, False, "paused_unfinished"),
        ("segment_cleaning", "error", True, True, "error"),
        ("segment_cleaning", "idle", False, True, "idle_unfinished"),
        # Field 2026-12-16: turned home, never docked, stopped.
        ("returning_home", "idle", False, False, "stopped_on_way_home"),
        # Not incidents: no work left, already stopped, docked robot.
        ("segment_cleaning", "paused", False, False, None),
        ("paused", "paused", True, True, None),
        ("charging", "idle", False, False, None),
        ("paused", "idle", True, True, None),
        ("segment_cleaning", "returning_home", True, True, None),
    ],
)
def test_stop_reason(prev, state, in_cleaning, task_open, want) -> None:
    assert errorrec.stop_reason(prev, state, in_cleaning=in_cleaning, task_open=task_open) == want


# -- the ring and one incident --------------------------------------------------

def test_ring_keeps_only_the_window_and_drops_noise() -> None:
    rob = errorrec.RobotRecorder("d", "S6")
    rob.on_message("cloud", _push(18), NOW, 0.0)
    rob.on_message("cloud", _msg(301, raw=b"\0" * 10), NOW, 1.0)          # map
    rob.on_message("local", _msg(1, raw=b""), NOW, 1.0)                   # transport
    ans = json.dumps({"id": 1, "result": ["ok"]})
    rob.on_message("cloud", _msg(102, {"dps": {"102": ans}}), NOW, 2.0)   # poll answer
    assert len(rob.ring) == 1
    rob.on_message("cloud", _push(18), NOW, errorrec.BUFFER_S + 10)
    assert len(rob.ring) == 1  # the first one aged out


def test_incident_holds_before_and_after_and_closes() -> None:
    rob = errorrec.RobotRecorder("d", "S6")
    rob.on_message("cloud", _push(18), NOW, 10.0)
    rob.on_status({"state": "segment_cleaning", "in_cleaning": True}, NOW, 11.0)
    inc, new = rob.trigger("paused_unfinished", {"state": "paused"}, {"room": "Kitchen", "error": None},
                           NOW, 20.0)
    assert new and inc.context == {"room": "Kitchen"} and len(inc.records) == 2
    rob.on_message("cloud", _push(10), NOW, 25.0)
    assert len(inc.records) == 3
    # A second stop extends the same incident, capped at INCIDENT_MAX_S.
    inc2, new2 = rob.trigger("error_state_push", {}, {"room": "Corridor"}, NOW, 70.0)
    assert inc2 is inc and not new2 and inc.context["room"] == "Kitchen"
    assert inc.until_mono == 70.0 + errorrec.AFTER_S
    rob.trigger("paused_unfinished", {}, {}, NOW, 400.0)
    assert inc.until_mono == 20.0 + errorrec.INCIDENT_MAX_S
    assert rob.due(100.0) is None
    done = rob.due(inc.until_mono)
    assert done is inc and rob.incident is None and done.closed is not None
    d = done.to_dict()
    assert d["reason"] == "paused_unfinished" and d["room"] == "Kitchen" and len(d["reasons"]) == 3


def test_status_record_only_on_change() -> None:
    rob = errorrec.RobotRecorder("d", "S6")
    assert rob.on_status({"state": "paused", "in_cleaning": True}, NOW, 0.0) is not None
    assert rob.on_status({"state": "paused", "in_cleaning": True, "battery": 70}, NOW, 1.0) is None


def test_records_cap() -> None:
    rob = errorrec.RobotRecorder("d", "S6")
    inc, _ = rob.trigger("error", {}, {}, NOW, 0.0)
    for i in range(errorrec.RECORDS_MAX + 5):
        rob.on_message("cloud", _push(18), NOW, 1.0 + i * 0.01)
    assert len(inc.records) == errorrec.RECORDS_MAX and inc.dropped == 5


# -- the hub ---------------------------------------------------------------------

class _Store:
    saved = None

    def __init__(self, *_a, **_k) -> None:
        pass

    def async_delay_save(self, fn, _delay) -> None:
        _Store.saved = fn()


class _Bus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def async_fire(self, name, data) -> None:
        self.events.append((name, data))


class _Hass:
    def __init__(self) -> None:
        self.bus = _Bus()
        self.tasks: list = []

    def async_create_task(self, coro):
        self.tasks.append(coro)
        coro.close()


class _Coord:
    def __init__(self) -> None:
        self.data = {"d6": SimpleNamespace(name="S6", data={"vacuum_room_name": "Kitchen", "battery": 80})}
        self._task_open = {"d6": True}
        self._task_item = {"d6": {"Kitchen"}}
        self._confirmed_room = {}
        self.updates = 0

    def async_update_listeners(self) -> None:
        self.updates += 1

    def roborock_coordinator_for(self, _duid):
        return None

    def _delay_save(self, store, fn, delay) -> None:
        store.async_delay_save(fn, delay)


def _rb(state, in_cleaning=True, error=None):
    st = SimpleNamespace(state_name=state, in_cleaning=in_cleaning, battery=80,
                         error_code=SimpleNamespace(name=error or "none"))
    return SimpleNamespace(properties_api=SimpleNamespace(status=st))


@pytest.fixture
def hub():
    h = errorrec.ErrorRecorderHub(_Hass(), _Coord(), _Store())
    h.started = True
    return h


def test_hub_pause_mid_room_opens_incident_and_fires_event(hub) -> None:
    hub.on_status("d6", _rb("segment_cleaning"))
    assert hub.hass.bus.events == []
    hub.on_status("d6", _rb("paused"))
    (name, data), = hub.hass.bus.events
    assert name == "anyvac_incident"
    assert data["reason"] == "paused_unfinished" and data["room"] == "Kitchen" and data["vacuum"] == "S6"
    assert hub.last_incident("d6")["closed"] is None
    # Open incidents are listed too.
    assert hub.list_incidents()[0]["open"] is True


def test_hub_legacy_error_push_opens_incident(hub) -> None:
    hub._on_message("d6", "cloud", _push(12))
    assert hub.hass.bus.events[0][1]["reason"] == "error_state_push"


def test_hub_tick_keeps_incident_and_only_the_last_ten(hub, monkeypatch) -> None:
    clock = {"m": 1000.0}
    monkeypatch.setattr(errorrec.time, "monotonic", lambda: clock["m"])
    for i in range(errorrec.INCIDENTS_MAX + 2):
        hub.on_status("d6", _rb("segment_cleaning"))
        hub.on_status("d6", _rb("paused"))
        clock["m"] += errorrec.INCIDENT_MAX_S + 1
        hub._tick()
        hub.robots["d6"].last_status = None  # next round starts clean
    assert len(hub.incidents) == errorrec.INCIDENTS_MAX
    assert _Store.saved == {"incidents": hub.incidents}
    last = hub.last_incident("d6")
    assert last["closed"] is not None and last["reason"] == "paused_unfinished"
    slim = hub.list_incidents("d6", records=False, limit=3)
    assert len(slim) == 3 and "records" not in slim[0]
    assert hub.list_incidents("other") == []
    assert hub.clear() == errorrec.INCIDENTS_MAX and hub.incidents == []


@pytest.mark.asyncio
async def test_hub_asks_status_on_trigger(hub, monkeypatch) -> None:
    async def _req(_v1ch, method, watch_cloud=True):
        assert method == "get_status" and watch_cloud is False
        return {"ack": [{"state": 10, "error_code": 8}], "latency_ms": 40}

    monkeypatch.setattr(errorrec.localchannel, "local_request", _req)
    ran: list = []
    hub.hass.async_create_task = lambda coro: ran.append(asyncio.get_running_loop().create_task(coro))
    hub._subs["d6"] = {"v1ch": object(), "unsubs": []}
    hub.on_status("d6", _rb("segment_cleaning"))
    hub.on_status("d6", _rb("paused"))
    await asyncio.gather(*ran)
    ctx = hub.robots["d6"].incident.context
    assert ctx["status_on_trigger"]["error_code"] == 8
    assert hub.last_incident("d6")["error_code"] == 8


def test_recorder_off_by_default() -> None:
    from custom_components.anyvac import const
    assert const.DEFAULT_ERROR_RECORDER is False
    assert "incidents" in const.STORE_KEYS
