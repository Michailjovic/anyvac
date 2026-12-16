"""docs/55 §5 (1.77.0): anyvac.probe_dps — what a robot pushes, kept."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.anyvac import dpsprobe, services as svc

UTC = timezone.utc
NOW = datetime(2026, 12, 16, 7, 13, 50, tzinfo=UTC)


def _msg(protocol, body=None, raw=None):
    payload = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    return SimpleNamespace(protocol=protocol, payload=payload)


def test_classify_legacy_notification_in_dps_102() -> None:
    inner = json.dumps({"method": "event.error_code", "params": [{"error_code": 9}]})
    recs = dpsprobe.classify(_msg(102, {"dps": {"102": inner}, "t": 1}))
    assert recs == [{"kind": "notify", "protocol": 102, "method": "event.error_code",
                     "params": [{"error_code": 9}]}]


def test_classify_rpc_answer_known_and_unknown_dps_and_map() -> None:
    ans = json.dumps({"id": 123, "result": [{"state": 8}]})
    recs = dpsprobe.classify(_msg(102, {"dps": {"102": ans, "121": 3, "139": 5}}))
    kinds = {(r["kind"], r.get("code")) for r in recs}
    assert kinds == {("rpc_answer", None), ("dps", 121), ("unknown_dps", 139)}
    assert dpsprobe.classify(_msg(301, raw=b"\x00" * 50)) == [{"kind": "map", "protocol": 301, "bytes": 50}]
    assert dpsprobe.classify(_msg(500, {"online": False}))[0]["kind"] == "other"
    assert dpsprobe.classify(_msg(102, raw=b"\xff\xfe"))[0]["kind"] == "other"


def test_probe_counts_answers_but_keeps_pushes() -> None:
    p = dpsprobe.DpsProbe("d", "s6", "/tmp/x.jsonl", NOW + timedelta(hours=1))
    ans = json.dumps({"id": 1, "result": ["ok"]})
    push = json.dumps({"method": "event.status", "params": [{"state": 3}]})
    assert p.on_message("cloud", _msg(102, {"dps": {"102": ans}}), NOW) == []
    kept = p.on_message("cloud", _msg(102, {"dps": {"102": push}}), NOW)
    assert kept and kept[0]["method"] == "event.status" and kept[0]["via"] == "cloud"
    assert p.counts == {"cloud:rpc_answer": 1, "cloud:notify": 1}
    assert len(p.pending) == 1 and len(p.notable) == 1
    # An answer carrying an error is worth a line too.
    err = json.dumps({"id": 2, "error": {"code": -1}})
    p.on_message("local", _msg(102, {"dps": {"102": err}}), NOW)
    assert len(p.pending) == 2


class _Chan:
    def __init__(self) -> None:
        self.cb = None
        self.unsubbed = False

    async def subscribe(self, cb):
        self.cb = cb
        return lambda: setattr(self, "unsubbed", True)


class _Hass:
    async def async_add_executor_job(self, fn, *args):
        return fn(*args)

    def async_create_task(self, coro):
        return asyncio.get_running_loop().create_task(coro)


@pytest.mark.asyncio
async def test_run_writes_pushes_from_both_transports_and_unsubscribes(tmp_path, monkeypatch) -> None:
    clock = {"now": NOW}
    monkeypatch.setattr(svc.dt_util, "utcnow", lambda: clock["now"])
    local, mqtt = _Chan(), _Chan()
    v1ch = SimpleNamespace(_local_channel=local, _mqtt_channel=mqtt)
    path = str(tmp_path / "debug" / "dps_s6.jsonl")
    probe = dpsprobe.DpsProbe("d", "s6", path, NOW + timedelta(hours=1))
    wake = asyncio.Event()
    task = asyncio.create_task(svc._run_dps_probe(_Hass(), probe, v1ch, wake, tick_s=0.01))
    for _ in range(5):
        await asyncio.sleep(0.01)
    assert local.cb and mqtt.cb
    mqtt.cb(_msg(102, {"dps": {"102": json.dumps({"method": "event.error_code", "params": [9]})}}))
    local.cb(_msg(102, {"dps": {"121": 12, "120": 9}}))
    local.cb(_msg(102, {"dps": {"102": json.dumps({"id": 7, "result": [{"state": 3}]})}}))
    await asyncio.sleep(0.05)
    wake.set()
    await task
    lines = [json.loads(x) for x in open(path, encoding="utf-8")]
    assert [(l["via"], l["kind"]) for l in lines] == [
        ("cloud", "notify"), ("local", "dps"), ("local", "dps")]
    assert local.unsubbed and mqtt.unsubbed and probe.stopped is not None
    assert probe.counts["local:rpc_answer"] == 1


@pytest.mark.asyncio
async def test_run_follows_a_new_local_channel(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(svc.dt_util, "utcnow", lambda: NOW)
    first, second = _Chan(), _Chan()
    v1ch = SimpleNamespace(_local_channel=first, _mqtt_channel=None)
    probe = dpsprobe.DpsProbe("d", "s6", str(tmp_path / "p.jsonl"), NOW + timedelta(hours=1))
    wake = asyncio.Event()
    task = asyncio.create_task(svc._run_dps_probe(_Hass(), probe, v1ch, wake, tick_s=0.01))
    await asyncio.sleep(0.03)
    v1ch._local_channel = second  # the library reconnected locally
    await asyncio.sleep(0.05)
    assert second.cb is not None
    wake.set()
    await task
    assert first.unsubbed and second.unsubbed


def test_probe_dps_is_an_admin_service() -> None:
    assert svc.SERVICE_PROBE_DPS in svc.ADMIN_SERVICES
    assert svc.SERVICE_PROBE_DPS in svc.ALL_SERVICES


def test_local_transport_is_counted_not_kept() -> None:
    p = dpsprobe.DpsProbe("d", "s6", "/tmp/x.jsonl", NOW + timedelta(hours=1))
    assert dpsprobe.classify(_msg(3)) == [{"kind": "transport", "protocol": 3}]
    assert dpsprobe.classify(_msg(5, raw=b"")) == [{"kind": "transport", "protocol": 5}]
    p.on_message("local", _msg(3), NOW)
    p.on_message("local", _msg(5, raw=b""), NOW)
    assert p.counts == {"local:transport": 2} and p.pending == [] and p.notable == []


def test_error_state_push_and_status_fields() -> None:
    rec = {"kind": "notify", "method": "props", "params": {"state": 12, "battery": 98}}
    assert dpsprobe.error_state_push(rec)
    assert not dpsprobe.error_state_push({**rec, "params": {"state": 10}})
    assert dpsprobe.status_fields([{"state": 12, "error_code": 7, "msg_seq": 1}]) == {"state": 12, "error_code": 7}


@pytest.mark.asyncio
async def test_error_state_asks_for_the_status_at_once(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(svc.dt_util, "utcnow", lambda: NOW)
    asked = []

    async def fake_request(v1ch, method, **kw):
        asked.append((method, kw))
        return {"ack": [{"state": 12, "error_code": 7}], "latency_ms": 80, "ack_error": None}

    monkeypatch.setattr(svc.localprobe, "local_request", fake_request)
    mqtt = _Chan()
    v1ch = SimpleNamespace(_local_channel=None, _mqtt_channel=mqtt)
    probe = dpsprobe.DpsProbe("d", "s6", str(tmp_path / "p.jsonl"), NOW + timedelta(hours=1))
    wake = asyncio.Event()
    task = asyncio.create_task(svc._run_dps_probe(_Hass(), probe, v1ch, wake, tick_s=0.01))
    await asyncio.sleep(0.02)
    push = json.dumps({"method": "props", "params": {"state": 12, "battery": 98}})
    mqtt.cb(_msg(102, {"dps": {"102": push}}))
    mqtt.cb(_msg(102, {"dps": {"102": push}}))  # the burst asks once
    await asyncio.sleep(0.05)
    wake.set()
    await task
    assert asked == [("get_status", {"watch_cloud": False})]
    rec = next(r for r in probe.notable if r["kind"] == "status_on_error")
    assert rec["error_code"] == 7 and rec["state"] == 12
