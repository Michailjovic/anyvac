"""Push-message probe (docs/55 §5, DEBUG ONLY).

Field 2026-12-16: the Roborock app showed "stuck" for the S6 (roborock.vacuum.a08)
while Home Assistant saw no error at all — the error sensor stayed ``none`` and
the status went ``returning_home`` → ``idle``. python-roborock drops every push
data point it does not know (``Ignoring unknown V1 data protocol code: 102``),
and older V1 firmware sends its real-time events as JSON-RPC notifications in
data point 102 (python-roborock PR #1108: ``event.status``, ``props``,
``event.error_code``). Whether the "stuck" travels that way is unknown.

This module listens to everything one robot sends — over the local connection
and the Roborock cloud — for a while, and writes what is not an answer to
somebody's request to a JSON-lines file under ``anyvac_debug/``. Answers to
requests (the official integration polls every 30 s) are only counted, unless
asked for. Nothing here is read by the pipeline or the card.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from typing import Any

# Data points python-roborock decodes (roborock_message.RoborockDataProtocol).
KNOWN_DPS = {120, 121, 122, 123, 124, 125, 126, 127, 128, 130, 131, 132, 133, 134, 135}
MAP_PROTOCOLS = {300, 301}
# Hello / ping messages of the local connection — transport only.
TRANSPORT_PROTOCOLS = {0, 1, 2, 3}
# 1.77.1: the S6 shows an error as `state 12` for under a second
# (field 2026-12-16), so the probe asks for the status right away.
ERROR_STATE = 12
STATUS_ON_ERROR_GAP_S = 5.0
NOTABLE_MAX = 300
TEXT_MAX = 2000


def classify(message: Any) -> list[dict[str, Any]]:
    """What one message carries, as records ``{"kind", ...}``.

    kinds: ``map`` (map frame, size only), ``rpc_answer`` (an answer to a
    request: ``id`` + ``result``/``error``), ``notify`` (a JSON-RPC
    notification: ``method`` + ``params`` — the legacy pushes), ``dps`` (a data
    point python-roborock knows), ``unknown_dps`` (one it drops), ``other``
    (anything else, e.g. protocol 500 device online/offline)."""
    proto = getattr(message, "protocol", None)
    try:
        proto = int(proto) if proto is not None else None
    except (TypeError, ValueError):
        proto = None
    payload = getattr(message, "payload", None)
    if proto in MAP_PROTOCOLS:
        return [{"kind": "map", "protocol": proto, "bytes": len(payload or b"")}]
    if proto in TRANSPORT_PROTOCOLS or not payload:
        # Local hello/ping, and the empty acks the local connection sends
        # around every request (1.77.1: they buried the notable list).
        return [{"kind": "transport", "protocol": proto}]
    try:
        body = json.loads(payload.decode()) if payload else None
    except (UnicodeDecodeError, ValueError, AttributeError):
        return [{"kind": "other", "protocol": proto, "bytes": len(payload or b"")}]
    dps = body.get("dps") if isinstance(body, dict) else None
    if not isinstance(dps, dict):
        return [{"kind": "other", "protocol": proto, "body": _text(body)}]
    out: list[dict[str, Any]] = []
    for key, value in dps.items():
        try:
            code = int(key)
        except (TypeError, ValueError):
            out.append({"kind": "unknown_dps", "protocol": proto, "code": key, "value": _text(value)})
            continue
        if code == 102:
            inner = value
            if isinstance(value, str):
                try:
                    inner = json.loads(value)
                except ValueError:
                    inner = value
            if isinstance(inner, dict) and "method" in inner:
                out.append({"kind": "notify", "protocol": proto, "method": inner.get("method"),
                            "params": inner.get("params")})
            elif isinstance(inner, dict) and "id" in inner:
                rec: dict[str, Any] = {"kind": "rpc_answer", "protocol": proto, "id": inner.get("id")}
                if "error" in inner:
                    rec["error"] = inner.get("error")
                rec["result"] = _text(inner.get("result"))
                out.append(rec)
            else:
                out.append({"kind": "unknown_dps", "protocol": proto, "code": 102, "value": _text(inner)})
        elif code in KNOWN_DPS:
            out.append({"kind": "dps", "protocol": proto, "code": code, "value": value})
        else:
            out.append({"kind": "unknown_dps", "protocol": proto, "code": code, "value": _text(value)})
    return out


def _text(value: Any) -> Any:
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= TEXT_MAX else text[:TEXT_MAX] + "…"


class DpsProbe:
    """One running probe: counts, the notable records, and lines to write."""

    def __init__(self, duid: str, name: str, path: str, until: datetime, include_rpc: bool = False) -> None:
        self.duid = duid
        self.name = name
        self.path = path
        self.until = until
        self.include_rpc = include_rpc
        self.counts: Counter[str] = Counter()
        self.notable: list[dict[str, Any]] = []
        self.pending: list[str] = []  # JSON lines not written yet
        self.unsubs: list[Any] = []
        self.local_id: int | None = None  # id() of the local channel we listen to
        self.started: datetime | None = None
        self.stopped: datetime | None = None

    def on_message(self, via: str, message: Any, now: datetime) -> list[dict[str, Any]]:
        try:
            records = classify(message)
        except Exception as err:  # noqa: BLE001 - a probe must never raise into the library
            records = [{"kind": "other", "error": f"{type(err).__name__}: {err}"[:200]}]
        kept: list[dict[str, Any]] = []
        for rec in records:
            kind = rec["kind"]
            self.counts[f"{via}:{kind}"] += 1
            if kind in ("map", "transport") or (
                kind == "rpc_answer" and not self.include_rpc and "error" not in rec
            ):
                continue
            rec = {"t": now.isoformat(timespec="milliseconds"), "via": via, **rec}
            self.pending.append(json.dumps(rec, ensure_ascii=False, default=str))
            if kind != "rpc_answer":
                kept.append(rec)
                self.notable.append(rec)
                if len(self.notable) > NOTABLE_MAX:
                    del self.notable[0]
        return kept

    def record(self, rec: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Keep a record the probe made itself (e.g. ``status_on_error``)."""
        rec = {"t": now.isoformat(timespec="milliseconds"), **rec}
        self.counts[rec.get("kind", "other")] += 1
        self.pending.append(json.dumps(rec, ensure_ascii=False, default=str))
        self.notable.append(rec)
        if len(self.notable) > NOTABLE_MAX:
            del self.notable[0]
        return rec

    def summary(self, status: str) -> dict[str, Any]:
        return {
            "status": status,
            "vacuum": self.name,
            "duid": self.duid,
            "file": self.path,
            "started": self.started.isoformat() if self.started else None,
            "until": self.until.isoformat(),
            "stopped": self.stopped.isoformat() if self.stopped else None,
            "counts": dict(sorted(self.counts.items())),
            "notable": self.notable[-100:],
        }


def probe_filename(name: str, at: datetime) -> str:
    slug = "".join(c if c.isalnum() else "_" for c in name.lower()).strip("_") or "vacuum"
    return f"dps_{slug}_{at.strftime('%Y%m%d-%H%M%S')}.jsonl"


def error_state_push(rec: dict[str, Any]) -> bool:
    """A legacy push saying the robot is in its error state."""
    params = rec.get("params")
    if isinstance(params, list) and params and isinstance(params[0], dict):
        params = params[0]
    return rec.get("kind") == "notify" and isinstance(params, dict) and params.get("state") == ERROR_STATE


def status_fields(ack: Any) -> dict[str, Any]:
    """`error_code` / `state` from a get_status answer (a list with a dict)."""
    st = ack[0] if isinstance(ack, list) and ack and isinstance(ack[0], dict) else ack
    if not isinstance(st, dict):
        return {"raw": _text(ack)}
    return {k: st.get(k) for k in ("state", "error_code", "in_cleaning", "battery") if k in st}
