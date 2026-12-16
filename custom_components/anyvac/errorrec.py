"""Error recorder (docs/55 §7, DEV — off by default).

A vacuum gets stuck or hits a cliff now and then, and the official integration
does not see it on older robots (field 2026-12-16: the S6 shows a cliff error
as `state 12` for under a second, then sits `paused`; HA's error sensor stays
``none``). `anyvac.probe_dps` catches it only while somebody runs it. This
recorder runs all the time instead, cheaply:

* it listens to what each Roborock V1 robot pushes over the local connection
  and the cloud (the same subscriptions as the probe) and to the status the
  official integration publishes, and keeps only the last few minutes in
  memory (a ring);
* when a robot stops in the middle of unfinished work — ``paused``, ``error``
  or ``idle`` straight after cleaning (or after heading home without docking),
  or a legacy push with the error state — it opens an INCIDENT: the ring so
  far, the reason, the room, the robot's status asked for right away (the
  error code, if the firmware gives one), and what follows for one more
  minute;
* only the last `INCIDENTS_MAX` incidents are kept (`.storage/anyvac_incidents`).

The paused trigger comes first on purpose: a robot that cannot leave a spot
pauses (the S6's "stuck" never reaches HA as an error), and the minute
around it is what tells the app's message apart.

Nothing here is read by the pipeline or the job runner. It only records.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter, deque
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import dpsprobe, localchannel

_LOGGER = logging.getLogger(__name__)

# What the ring holds before an incident, and what an incident adds after it.
BUFFER_S = 180.0
BUFFER_MAX = 1500
AFTER_S = 60.0
# A robot that keeps stopping extends its incident, up to this long in total.
INCIDENT_MAX_S = 300.0
RECORDS_MAX = 600
INCIDENTS_MAX = 10
VALUE_MAX = 500
TICK_S = 5.0
STATUS_GAP_S = 5.0

# A robot doing work — leaving one of these for a stop is what counts.
WORKING_STATES = frozenset({
    "cleaning", "spot_cleaning", "zoned_cleaning", "segment_cleaning",
    "robot_status_mopping", "clean_mop_cleaning", "clean_mop_mopping",
    "segment_mopping", "segment_clean_mop_cleaning", "segment_clean_mop_mopping",
    "zoned_mopping", "zoned_clean_mop_cleaning", "zoned_clean_mop_mopping",
    "returning_home", "going_to_target", "docking", "remote_control",
})
STOP_STATES = frozenset({"paused", "error", "idle"})
EVENT_INCIDENT = "anyvac_incident"


def _shrink(value: Any) -> Any:
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= VALUE_MAX else text[:VALUE_MAX] + "…"


def _iso(at: datetime) -> str:
    return dt_util.as_local(at).isoformat(timespec="milliseconds")


def stop_reason(prev: str | None, state: str | None, *, in_cleaning: bool, task_open: bool) -> str | None:
    """Why a status change opens an incident, or None.

    A stop straight after work, while the robot still had work (``in_cleaning``
    or an open task) — or one on its way home (it never reached the dock)."""
    if state not in STOP_STATES or prev == state or prev not in WORKING_STATES:
        return None
    if not (in_cleaning or task_open or prev == "returning_home"):
        return None
    if state == "paused":
        return "paused_unfinished"
    if state == "error":
        return "error"
    return "stopped_on_way_home" if prev == "returning_home" else "idle_unfinished"


class Incident:
    """One incident: the ring before it, the reasons, and what came after."""

    def __init__(self, duid: str, vacuum: str, at: datetime, mono: float, before: list[dict[str, Any]]) -> None:
        self.duid = duid
        self.vacuum = vacuum
        self.opened = at
        self.opened_mono = mono
        self.until_mono = mono + AFTER_S
        self.closed: datetime | None = None
        self.reasons: list[dict[str, Any]] = []
        self.context: dict[str, Any] = {}
        self.records: list[dict[str, Any]] = list(before)[-RECORDS_MAX:]
        self.dropped = 0
        self.close_asked = False
        self.id = f"{vacuum}-{dt_util.as_local(at).strftime('%Y%m%d-%H%M%S')}"

    def add(self, rec: dict[str, Any]) -> None:
        if len(self.records) >= RECORDS_MAX:
            self.dropped += 1
            return
        self.records.append(rec)

    def extend(self, mono: float) -> None:
        self.until_mono = min(max(self.until_mono, mono + AFTER_S), self.opened_mono + INCIDENT_MAX_S)

    def summary(self) -> dict[str, Any]:
        first = self.reasons[0] if self.reasons else {}
        return {
            "id": self.id,
            "vacuum": self.vacuum,
            "duid": self.duid,
            "opened": _iso(self.opened),
            "closed": _iso(self.closed) if self.closed else None,
            "reason": first.get("reason"),
            "room": self.context.get("room"),
            "state": first.get("state"),
            "error": self.context.get("error"),
            "error_code": (self.context.get("status_on_trigger") or {}).get("error_code"),
            "reasons": len(self.reasons),
        }

    def to_dict(self) -> dict[str, Any]:
        out = self.summary()
        out["reasons"] = list(self.reasons)
        out["context"] = dict(self.context)
        out["records"] = list(self.records)
        if self.dropped:
            out["records_dropped"] = self.dropped
        out["counts"] = dict(Counter(r.get("kind", "?") for r in self.records))
        return out


class RobotRecorder:
    """The ring and the open incident of one robot. Pure — no HA, no I/O."""

    def __init__(self, duid: str, vacuum: str) -> None:
        self.duid = duid
        self.vacuum = vacuum
        self.ring: deque[tuple[float, dict[str, Any]]] = deque(maxlen=BUFFER_MAX)
        self.incident: Incident | None = None
        self.last_status: tuple[Any, ...] | None = None
        self.prev_state: str | None = None

    def _keep(self, rec: dict[str, Any], mono: float) -> None:
        self.ring.append((mono, rec))
        while self.ring and mono - self.ring[0][0] > BUFFER_S:
            self.ring.popleft()
        if self.incident is not None:
            self.incident.add(rec)

    def on_message(self, via: str, message: Any, at: datetime, mono: float) -> list[dict[str, Any]]:
        """Keep what a pushed message carries (not maps, transport or plain
        answers to the integration's own polls). Returns the kept records."""
        try:
            records = dpsprobe.classify(message)
        except Exception as err:  # noqa: BLE001 - never raise into the library
            records = [{"kind": "other", "error": f"{type(err).__name__}: {err}"[:200]}]
        kept = []
        for rec in records:
            kind = rec.get("kind")
            if kind in ("map", "transport") or (kind == "rpc_answer" and "error" not in rec):
                continue
            # Test for the error state on the record as decoded, before long
            # values are cut to text for keeping.
            err = dpsprobe.error_state_push(rec)
            rec = {"t": _iso(at), "via": via, **{k: _shrink(v) if k in ("params", "value", "body", "result") else v
                                                 for k, v in rec.items()}}
            if err:
                rec["error_state"] = True
            self._keep(rec, mono)
            kept.append(rec)
        return kept

    def on_status(self, status: dict[str, Any], at: datetime, mono: float) -> dict[str, Any] | None:
        """Keep a status change the official integration published (state,
        error, in_cleaning, battery). Returns the record when it changed."""
        key = (status.get("state"), status.get("error"), status.get("in_cleaning"))
        if key == self.last_status:
            return None
        self.last_status = key
        rec = {"t": _iso(at), "via": "ha", "kind": "status", **status}
        self._keep(rec, mono)
        return rec

    def note(self, rec: dict[str, Any], at: datetime, mono: float) -> dict[str, Any]:
        rec = {"t": _iso(at), **rec}
        self._keep(rec, mono)
        return rec

    def trigger(self, reason: str, detail: dict[str, Any], context: dict[str, Any],
                at: datetime, mono: float) -> tuple[Incident, bool]:
        """Open an incident (or extend the open one). Returns (incident, new)."""
        new = self.incident is None
        if new:
            self.incident = Incident(self.duid, self.vacuum, at, mono, [r for _m, r in self.ring])
            self.incident.context.update({k: v for k, v in context.items() if v is not None})
        else:
            self.incident.extend(mono)
            for k, v in context.items():
                if v is not None:
                    self.incident.context.setdefault(k, v)
        self.incident.reasons.append({"t": _iso(at), "reason": reason, **detail})
        return self.incident, new

    def due(self, mono: float) -> Incident | None:
        """The open incident, closed, once its after-window has passed."""
        inc = self.incident
        if inc is None or mono < inc.until_mono:
            return None
        inc.closed = dt_util.utcnow()
        self.incident = None
        return inc


class ErrorRecorderHub:
    """The HA side: subscriptions, triggers, the store, and the event."""

    def __init__(self, hass: HomeAssistant, coordinator: Any, store: Store) -> None:
        self.hass = hass
        self.coord = coordinator
        self.robots: dict[str, RobotRecorder] = {}
        self.incidents: list[dict[str, Any]] = []
        self._subs: dict[str, dict[str, Any]] = {}
        # The coordinator owns the store (`.storage/anyvac_incidents`), so its
        # flush on unload writes the incidents too.
        self._store = store
        self._status_asked: dict[str, float] = {}
        self._unsub_tick: Callable[[], None] | None = None
        self.started = False

    # -- lifecycle -----------------------------------------------------------

    async def async_start(self) -> Callable[[], None]:
        try:
            saved = await self._store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("AnyVac error recorder: could not load incidents: %s", err)
            saved = None
        if isinstance(saved, dict) and isinstance(saved.get("incidents"), list):
            self.incidents = [i for i in saved["incidents"] if isinstance(i, dict)][-INCIDENTS_MAX:]
        self.started = True
        self._unsub_tick = async_track_time_interval(self.hass, self._tick, timedelta(seconds=TICK_S))
        self.hass.async_create_task(self._attach_all())
        _LOGGER.info("AnyVac error recorder (dev) is on")
        return self.stop

    @callback
    def stop(self) -> None:
        self.started = False
        if self._unsub_tick is not None:
            self._unsub_tick()
            self._unsub_tick = None
        for subs in self._subs.values():
            for unsub in subs.get("unsubs", []):
                try:
                    unsub()
                except Exception:  # noqa: BLE001
                    pass
        self._subs.clear()

    def _robot(self, duid: str) -> RobotRecorder:
        rob = self.robots.get(duid)
        if rob is None:
            rob = self.robots[duid] = RobotRecorder(duid, self._vacuum_name(duid))
        return rob

    def _vacuum_name(self, duid: str) -> str:
        device = (getattr(self.coord, "data", None) or {}).get(duid)
        name = getattr(device, "name", None)
        return str(name) if name else duid

    # -- subscriptions -------------------------------------------------------

    async def _attach_all(self) -> None:
        for duid in list(getattr(self.coord, "data", None) or {}):
            await self._attach(duid)

    async def _attach(self, duid: str) -> None:
        if not self.started:
            return
        rb = self.coord.roborock_coordinator_for(duid)
        if rb is None:
            return
        try:
            v1ch = localchannel.v1_channel_of(rb)
        except Exception:  # noqa: BLE001 - not a V1 robot
            return
        subs = self._subs.setdefault(duid, {"unsubs": [], "local_id": None, "cloud_id": None})
        subs["v1ch"] = v1ch
        mqtt = getattr(v1ch, "_mqtt_channel", None)
        if mqtt is not None and id(mqtt) != subs["cloud_id"]:
            try:
                subs["unsubs"].append(await mqtt.subscribe(lambda m, d=duid: self._on_message(d, "cloud", m)))
                subs["cloud_id"] = id(mqtt)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("AnyVac error recorder: cloud subscribe failed for %s: %s", duid, err)
        local = getattr(v1ch, "_local_channel", None)
        if local is not None and id(local) != subs["local_id"]:
            try:
                subs["unsubs"].append(await local.subscribe(lambda m, d=duid: self._on_message(d, "local", m)))
                subs["local_id"] = id(local)
            except Exception as err:  # noqa: BLE001 - retried next tick
                _LOGGER.debug("AnyVac error recorder: local subscribe failed for %s: %s", duid, err)

    # -- inputs --------------------------------------------------------------

    def _on_message(self, duid: str, via: str, message: Any) -> None:
        if not self.started:
            return
        rob = self._robot(duid)
        now, mono = dt_util.utcnow(), time.monotonic()
        for rec in rob.on_message(via, message, now, mono):
            if rec.get("error_state"):
                self._trigger(duid, "error_state_push", {"via": via}, now, mono)

    @callback
    def on_status(self, duid: str | None, rb: Any) -> None:
        """A status push from the official integration (`_on_roborock_update`)."""
        if not self.started or duid is None:
            return
        status = getattr(getattr(rb, "properties_api", None), "status", None)
        if status is None:
            return
        state = getattr(status, "state_name", None) or getattr(getattr(status, "state", None), "name", None)
        err = getattr(status, "error_code", None)
        err_name = getattr(err, "name", err)
        in_cleaning = bool(getattr(status, "in_cleaning", False))
        rob = self._robot(duid)
        now, mono = dt_util.utcnow(), time.monotonic()
        rec = rob.on_status(
            {"state": state, "error": err_name if err_name not in (0, "none") else None,
             "in_cleaning": in_cleaning, "battery": getattr(status, "battery", None)},
            now, mono,
        )
        if rec is None:
            return
        prev, rob.prev_state = rob.prev_state, state
        reason = stop_reason(prev, state, in_cleaning=in_cleaning,
                             task_open=bool(getattr(self.coord, "_task_open", {}).get(duid)))
        if reason is not None:
            self._trigger(duid, reason, {"state": state, "prev_state": prev,
                                         "error": rec.get("error")}, now, mono)

    # -- incidents -----------------------------------------------------------

    def _context(self, duid: str) -> dict[str, Any]:
        coord = self.coord
        device = (getattr(coord, "data", None) or {}).get(duid)
        data = getattr(device, "data", None) or {}
        task = sorted((getattr(coord, "_task_item", {}) or {}).get(duid) or ())
        room = (getattr(coord, "_confirmed_room", {}) or {}).get(duid) or data.get("vacuum_room_name")
        if not room and len(task) == 1:
            room = task[0]
        return {
            "room": room,
            "task_rooms": task or None,
            "error": data.get("vacuum_error"),
            "battery": data.get("battery"),
            "position_px": data.get("vacuum_position_px"),
        }

    def _trigger(self, duid: str, reason: str, detail: dict[str, Any], now: datetime, mono: float) -> None:
        rob = self._robot(duid)
        inc, new = rob.trigger(reason, detail, self._context(duid), now, mono)
        _LOGGER.info("AnyVac error recorder: %s — %s (%s)", rob.vacuum, reason,
                     "new incident" if new else "same incident")
        self._ask_status(duid, "status_on_trigger")
        if new:
            self.hass.bus.async_fire(EVENT_INCIDENT, inc.summary())
            self.coord.async_update_listeners()

    def _ask_status(self, duid: str, kind: str) -> None:
        mono = time.monotonic()
        if kind == "status_on_trigger" and mono - self._status_asked.get(duid, 0.0) < STATUS_GAP_S:
            return
        v1ch = (self._subs.get(duid) or {}).get("v1ch")
        if v1ch is None:
            return
        self._status_asked[duid] = mono
        self.hass.async_create_task(self._status(duid, v1ch, kind, mono))

    async def _status(self, duid: str, v1ch: Any, kind: str, t0: float) -> None:
        """Ask the robot for its status at once (the S6's error state lasts
        under a second — the code, if any, is only readable now)."""
        try:
            res = await localchannel.local_request(v1ch, "get_status", watch_cloud=False)
            rec: dict[str, Any] = {"kind": kind, "latency_ms": res.get("latency_ms"),
                                   **dpsprobe.status_fields(res.get("ack"))}
            if res.get("ack_error"):
                rec["error"] = res["ack_error"]
        except Exception as err:  # noqa: BLE001 - not connected locally etc.
            rec = {"kind": kind, "error": f"{type(err).__name__}: {err}"[:200]}
        rec["since_trigger_ms"] = round((time.monotonic() - t0) * 1000)
        rob = self._robot(duid)
        rec = rob.note(rec, dt_util.utcnow(), time.monotonic())
        if rob.incident is not None:
            rob.incident.context.setdefault(kind, {k: v for k, v in rec.items() if k not in ("t", "kind")})
            if kind == "status_on_trigger" and rec.get("error_code") not in (None, 0):
                self.coord.async_update_listeners()

    @callback
    def _tick(self, _now: Any = None) -> None:
        mono = time.monotonic()
        for duid, rob in list(self.robots.items()):
            inc = rob.incident
            if inc is not None and mono >= inc.until_mono - TICK_S and not inc.close_asked:
                inc.close_asked = True
                self._ask_status(duid, "status_at_close")
            done = rob.due(mono)
            if done is not None:
                self._keep_incident(done)
        self.hass.async_create_task(self._attach_all())

    def _keep_incident(self, inc: Incident) -> None:
        self.incidents.append(inc.to_dict())
        del self.incidents[:-INCIDENTS_MAX]
        self.coord._delay_save(self._store, lambda: {"incidents": self.incidents}, 2)
        _LOGGER.info("AnyVac error recorder: kept incident %s (%d records)", inc.id, len(inc.records))
        self.coord.async_update_listeners()

    # -- outputs -------------------------------------------------------------

    def last_incident(self, duid: str) -> dict[str, Any] | None:
        """The sensor attribute: the open incident, else the last kept one."""
        rob = self.robots.get(duid)
        if rob is not None and rob.incident is not None:
            return rob.incident.summary()
        for inc in reversed(self.incidents):
            if inc.get("duid") == duid:
                return {k: inc.get(k) for k in (
                    "id", "vacuum", "duid", "opened", "closed", "reason", "room",
                    "state", "error", "error_code",
                )} | {"reasons": len(inc.get("reasons") or [])}
        return None

    def list_incidents(self, duid: str | None = None, *, records: bool = True,
                       limit: int = INCIDENTS_MAX) -> list[dict[str, Any]]:
        out = [i for i in self.incidents if duid is None or i.get("duid") == duid]
        for rob in self.robots.values():
            if rob.incident is not None and (duid is None or rob.duid == duid):
                open_inc = rob.incident.to_dict()
                open_inc["open"] = True
                out.append(open_inc)
        out = out[-limit:]
        if not records:
            out = [{k: v for k, v in i.items() if k != "records"} for i in out]
        return list(reversed(out))

    def clear(self) -> int:
        n = len(self.incidents)
        self.incidents = []
        self.coord._delay_save(self._store, lambda: {"incidents": self.incidents}, 1)
        self.coord.async_update_listeners()
        return n

