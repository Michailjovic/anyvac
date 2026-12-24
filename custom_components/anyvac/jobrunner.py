"""Room-by-room clean jobs (docs/52).

The firmware ignores a new ``app_segment_clean`` while it cleans, washes the mop
in the middle of a task only, and goes back to its default settings whenever a
task closes (docs/52 §2). So AnyVac keeps the queue itself: every robot gets ONE
room per command, the next one when it finishes the previous (on its way home,
or after it docked to wash the mop), with the settings sent before the command
and again once the robot took it.

A queue item moves ``queued → sent → active → done | blocked | removed``.
The coordinator closes a task and reports what it cleaned
(``anyvac_clean_finished`` with ``rooms_result``); the runner turns that into
the item's result, picks the next item, reports each vacuum once its queue is
done (``anyvac_run_finished``) and the whole job at its end
(``anyvac_job_finished``). The job is saved on every change and resumed after a
Home Assistant restart (docs/52 §9.5).

Batch robots (``batch``, docs/52 R7) get one item per pass with all their
rooms; the firmware then runs them in the order set in the Roborock app.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import rules as rulesmod
from .const import DOMAIN
from .station import text as station_text, wet_block

_LOGGER = logging.getLogger(__name__)

# The robot must take a command within this long (HW: 7–27 s, docs/52 §2).
ACCEPT_TIMEOUT_S = 45
# How often a sent item is checked for acceptance (and the coordinator asked for
# a fresh status) until it is taken.
ACCEPT_CHECK_S = 12
# The firmware resets settings when it takes a task; mop mode shows ~15 s later
# (docs/52 §8.1). Applied again the moment the robot took the room (field
# 2026-11-25: with a 6 s wait S8 vacuumed the start of Corridor at the default
# fan), then checked after VERIFY_DELAY_S and applied once more if the late
# mop mode reset landed.
REAPPLY_DELAY_S = 0
VERIFY_DELAY_S = 20
# The settings guard (1.68.0): from the command until the settings settled
# (`baseline`), a reset the robot reports through its entities while it runs a
# task is undone at once — the vacuum entity and the mop selects follow the
# Roborock push within ~1 s, while acceptance itself is only seen with the
# next map or the ACCEPT_CHECK_S timer. Field 2026-12-06: S8 took the next
# room on its way home, the firmware set the suction to "balanced", and it
# ran ~12 s before the reapply. At most GUARD_MAX corrections per item, at
# least GUARD_GAP_S apart, so a setting the robot refuses cannot loop.
GUARD_GAP_S = 3.0
GUARD_MAX = 4
# Below this the firmware refuses a forced start (docs/52 R2).
MIN_START_BATTERY = 30
# A job that never ends (robot offline, events lost) is torn down after this
# long; also the limit for resuming one after a restart.
JOB_MAX_AGE = timedelta(hours=6)
# A pause before removing the room the robot is in (docs/52 §3.4).
PAUSE_SETTLE_S = 10
# docs/58 (1.84.0): a job whose last rooms are held by a room rule stays open
# this long after everything else ended, so a rule that lets go still gets its
# room cleaned.
RULE_WAIT = timedelta(minutes=60)
# docs/58 (1.84.0): after a restart the Roborock integration may need a while
# to deliver a robot's data; until then its room is neither lost nor repeated.
OFFLINE_WAIT = timedelta(minutes=10)
# docs/54 B2 (1.71.0): a room under way longer than max(factor × estimate,
# estimate + extra) fires `anyvac_room_overrun`, once per item.
OVERRUN_FACTOR = 1.5
OVERRUN_EXTRA_MIN = 3.0

ACTIVE_STATES = {
    "cleaning",
    "spot_cleaning",
    "zoned_cleaning",
    "segment_cleaning",
    "robot_status_mopping",
    "clean_mop_cleaning",
    "clean_mop_mopping",
    "segment_mopping",
    "segment_clean_mop_cleaning",
    "zoned_mopping",
    "zoned_clean_mop_cleaning",
    "going_to_wash_the_mop",
}
WASH_STATES = {"washing_the_mop", "washing_the_mop_2"}
# A robot in one of these takes a new task (docs/52 §2.8: also on its way home).
FREE_STATES = {
    "returning_home",
    "docking",
    "charging",
    "charging_complete",
    "idle",
    "charger_disconnected",
    "paused",
}
DOCKED_STATES = {"charging", "charging_complete"}
FINAL = {"done", "blocked", "removed"}
# Pre-wash (field idea 2026-11-26): a wet robot waiting in the dock for the dry
# pass of its next room starts the mop wash this long before that room is
# expected to be ready, so it can leave the moment the dry robot does instead
# of washing first (~3 min, `planner.PRE_WASH_MIN`).
PREWASH_LEAD_MIN = 4.0
# docs/54 B6: how often an active wait checks its entity when no state event
# arrives (the event tracker is the fast path).
WAIT_RECHECK_S = 30.0
# docs/54 B6: rough zone time — 1 min per m² per pass (not learned).
ZONE_MIN_PER_M2 = 1.0


def _active_jobs(hass: HomeAssistant) -> list[JobRunner]:
    return hass.data.setdefault(DOMAIN, {}).setdefault("jobs", [])


def _coordinators(hass: HomeAssistant) -> list[Any]:
    out = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        coord = getattr(entry, "runtime_data", None)
        if coord is not None:
            out.append(coord)
    return out


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt is not None else None


def _parse(val: Any) -> datetime | None:
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        return dt_util.parse_datetime(val)
    return None


class JobRunner:
    """One orchestrated clean job: a queue of rooms per vacuum."""

    def __init__(
        self,
        hass: HomeAssistant,
        items: list[dict[str, Any]],
        *,
        mode: str = "dry",
        settings: dict[str, Any] | None = None,
        context: Context | None = None,
        wash: dict[str, dict[str, Any]] | None = None,
        job_id: str | None = None,
        started_at: datetime | None = None,
        vacuums: Any = None,
    ) -> None:
        self.hass = hass
        # 1.51.8 (B4): the context of the call that started the job, handed to
        # every call the runner makes, so the logbook names the user.
        self.context = context
        self.job_id = job_id or uuid.uuid4().hex[:12]
        self.started_at = started_at or dt_util.utcnow()
        self.mode = mode
        self.settings = settings or {}
        # The `vacuums` limit of the call that started the job, if it had one
        # (field 2026-11-27: an added Bedroom went dry to S8 and wet to S7).
        # A room added later keeps to it; without one the vacuum roles apply
        # (roles.py, 1.66.0), the same as for the start.
        self.vacuums = vacuums
        self.warnings: list[str] = []
        self.queues: dict[str, dict[str, Any]] = {}
        self._seq = 0
        for it in items:
            self._add_item(dict(it), wash=(wash or {}).get(it["duid"]))
        # Dry rooms a batch robot reported done (`anyvac_room_done`): the gate of
        # a wet item whose dry pass is one batch with other rooms.
        self.dry_rooms_done: set[str] = set()
        # Vacuums sent a command — what `anyvac.cancel` sends home.
        self.started_vacuums: set[str] = set()
        self._unsub: list[Any] = []
        self._timers: dict[str, Any] = {}
        self._guard_ents: frozenset[str] = frozenset()
        self._guard_unsub: Any = None
        self._guard_hits: dict[str, tuple[int, float]] = {}
        self._wait_ents: frozenset[str] = frozenset()
        self._wait_unsub: Any = None
        self._rule_ents: frozenset[str] = frozenset()
        self._rule_unsub: Any = None
        self._lock = asyncio.Lock()
        # docs/58 (1.84.0): the one command under way per robot — its phase
        # (`settings` = the room's settings go out, `command` = the command
        # itself, `other` = pause / home / mop wash). It runs OUTSIDE the
        # lock: a blocking call takes up to ~11 s (field 2026-12-10), and until
        # 1.83 it held up every other robot, every edit and the cancel.
        self._busy: dict[str, dict[str, Any]] = {}
        self._calls: set[Any] = set()
        # `anyvac.cancel` with return_to_base: a robot whose command was
        # already on its way when the job closed is sent home once more.
        self.recall = False
        self._closed = False
        self._finished_reported = False
        self._publishing = False
        self._published: Any = None

    # -- queue helpers -----------------------------------------------------------

    def _add_item(self, it: dict[str, Any], wash: dict[str, Any] | None = None, index: int | None = None) -> dict[str, Any]:
        duid = it["duid"]
        q = self.queues.setdefault(duid, {
            "duid": duid,
            "vacuum": it.get("vacuum"),
            "batch": bool(it.get("batch")),
            "items": [],
            "phase": "idle",
            "wash": dict(wash or {"mode": None, "interval_min": None, "mop_min_since_wash": 0.0}),
            "last_kind": None,
            "reported": False,
            "battery_start": None,
            "first_sent_at": None,
        })
        if wash and not q["wash"].get("mode"):
            q["wash"].update({k: v for k, v in wash.items() if k != "mop_min_since_wash"})
        it.setdefault("state", "queued")
        it.setdefault("manual", False)
        it.setdefault("attempts", 0)
        if it.get("id") is None or any(x["id"] == it["id"] for qq in self.queues.values() for x in qq["items"]):
            self._seq += 1
            it["id"] = f"{it.get('kind')}-{duid}-x{self._seq}"
        items = q["items"]
        if index is None:
            items.append(it)
        else:
            open_items = [x for x in items if x["state"] == "queued"]
            if index >= len(open_items):
                items.append(it)
            else:
                items.insert(items.index(open_items[max(index, 0)]), it)
        return it

    def items(self) -> list[dict[str, Any]]:
        return [it for q in self.queues.values() for it in q["items"]]

    def _current(self, q: dict[str, Any]) -> dict[str, Any] | None:
        return next((it for it in q["items"] if it["state"] in ("sent", "active")), None)

    def _gate_open(self, it: dict[str, Any]) -> bool:
        """A wet item waits for the dry pass of its room(s) (docs/52 §3.1.4).

        A dry pass that did not end done (blocked: robot error, could not reach
        the room, not accepted) keeps the gate shut — the mop must not follow a
        vacuum that never finished (docs/55, field 2026-12-15). Only a dry pass
        the user removed releases it."""
        if it.get("kind") != "wet":
            return True
        return not self._dry_holding(it)

    def _dry_holding(self, it: dict[str, Any]) -> list[dict[str, Any]]:
        """The dry items keeping the wet item `it` waiting."""
        held: list[dict[str, Any]] = []
        for room in it.get("rooms") or []:
            if room in self.dry_rooms_done:
                continue
            for other in self.items():
                if (other.get("kind") == "dry" and other.get("type") != "zone"
                        and room in (other.get("rooms") or [])
                        and other["state"] not in ("done", "removed")):
                    held.append(other)
        return held

    def _hold_orphan_wet(self) -> None:
        """A wet item whose dry pass failed (docs/55 §8, 1.80.0).

        It stays in the queue, marked `held: "dry_failed"`, and the job stays
        open: the mop goes once the vacuuming is done after all — Retry, or the
        robot finishing the room on its own (from the app, `_adopt_finished`).
        The user's other ways out are removing the failed dry pass (mop
        anyway) or cancelling the job. Until 1.79 the mop was blocked as
        "dry pass failed" and the job ended (field 2026-12-16: S6 got stuck,
        was freed and went on; the mop must wait for it, not give up)."""
        for q in self.queues.values():
            for it in q["items"]:
                if it.get("kind") != "wet" or it.get("type"):
                    continue
                if it["state"] == "blocked" and it.get("reason") == "dry pass failed":
                    # A job saved by 1.77–1.79: back to the queue, held.
                    it["state"] = "queued"
                    it.pop("reason", None)
                    it.pop("done_at", None)
                if it["state"] != "queued":
                    continue
                held = self._dry_holding(it)
                if held and all(o["state"] == "blocked" for o in held):
                    if it.get("held") != "dry_failed":
                        it["held"] = "dry_failed"
                        self._warn(f"{q['vacuum']}: {', '.join(it.get('rooms') or [])} — mopping waits, the vacuuming did not finish", it)
                        _LOGGER.info("AnyVac job %s: %s %s waits, its dry pass failed", self.job_id, q["vacuum"], it.get("rooms"))
                elif it.get("held") == "dry_failed":
                    it.pop("held", None)

    def _occupied(self, q: dict[str, Any]) -> set[str]:
        """Rooms another robot was sent to or is cleaning (docs/53 P4: two
        robots in one room run into each other). Field 2026-11-25: a dry pass
        removed and added again released the wet gate in between, the mop
        robot took the room, and the re-added dry pass would have sent a
        second robot into it."""
        return {
            r
            for other in self.queues.values()
            if other is not q
            for it in other["items"]
            if it["state"] in ("sent", "active")
            for r in it.get("rooms") or []
        }

    def _next_ready(self, q: dict[str, Any]) -> dict[str, Any] | None:
        busy = self._occupied(q)
        # docs/57 §12 (1.81.0): no water / no mop / dock tank problem — the
        # robot's wet items wait, its dry items go on.
        no_mop = wet_block(self._device(q["duid"])) is not None
        for it in q["items"]:
            if no_mop and it.get("kind") == "wet":
                continue
            if it["state"] == "queued" and self._gate_open(it) and not busy & set(it.get("rooms") or []):
                return it
        return None

    def _hold_station(self) -> None:
        """Mark wet items waiting for the robot's water / mop / dock tanks
        (`held: "station"`, `held_reason`) and release them once it clears
        (docs/57 §12, 1.81.0). The item then simply goes — nothing to retry.
        A mop held by a failed dry pass stays `dry_failed` (that comes first)."""
        for q in self.queues.values():
            reason = wet_block(self._device(q["duid"]))
            for it in q["items"]:
                if it.get("kind") != "wet" or it["state"] != "queued" or it.get("held") == "dry_failed":
                    continue
                if reason:
                    if it.get("held") != "station" or it.get("held_reason") != reason:
                        it["held"] = "station"
                        it["held_reason"] = reason
                        what = ", ".join(it.get("rooms") or []) or "zone"
                        self._warn(f"{q['vacuum']}: {what} — mopping waits, {station_text(reason)}", it)
                        _LOGGER.info("AnyVac job %s: %s %s waits — %s", self.job_id, q["vacuum"], it.get("rooms"), reason)
                elif it.get("held") == "station":
                    it.pop("held", None)
                    it.pop("held_reason", None)
                    _LOGGER.info("AnyVac job %s: %s %s goes on — the station is fine again", self.job_id, q["vacuum"], it.get("rooms"))

    def _device_name(self, duid: str) -> str | None:
        for coord in _coordinators(self.hass):
            dev = (getattr(coord, "data", None) or {}).get(duid)
            if dev is not None and getattr(dev, "name", None):
                return dev.name
        return None

    def _discharged(self, duid: str) -> float | None:
        """docs/54 B4: the robot's discharge counter (charging adds nothing)."""
        for coord in _coordinators(self.hass):
            if duid in (getattr(coord, "data", None) or {}):
                fn = getattr(coord, "battery_discharged", None)
                return fn(duid) if fn is not None else None
        return None

    def _battery_used(self, q: dict[str, Any]) -> float | None:
        """% the robot spent in this job: the counter's growth (a charge between
        two rooms does not hide anything), else start − now."""
        d0, d1 = q.get("discharged_start"), self._discharged(q["duid"])
        if isinstance(d0, (int, float)) and isinstance(d1, (int, float)):
            return round(d1 - d0)
        bat0, bat1 = q.get("battery_start"), self._device(q["duid"]).get("battery")
        if isinstance(bat0, (int, float)) and isinstance(bat1, (int, float)):
            return bat0 - bat1
        return None

    def _device(self, duid: str) -> dict[str, Any]:
        for coord in _coordinators(self.hass):
            dev = (getattr(coord, "data", None) or {}).get(duid)
            if dev is not None:
                return getattr(dev, "data", None) or {}
        return {}

    def _scope(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for duid, q in self.queues.items():
            out[duid] = {r for it in q["items"] if it["state"] != "removed" for r in it.get("rooms") or []}
        return out

    # -- lifecycle -----------------------------------------------------------------

    async def start(self, restored: bool = False) -> None:
        async with self._lock:
            _active_jobs(self.hass).append(self)
            for duid, rooms in self._scope().items():
                for coord in _coordinators(self.hass):
                    coord.set_job_rooms(duid, rooms)
            self._unsub.append(self.hass.bus.async_listen(f"{DOMAIN}_clean_finished", self._on_finished))
            self._unsub.append(self.hass.bus.async_listen(f"{DOMAIN}_room_done", self._on_room_done))
            for coord in _coordinators(self.hass):
                add = getattr(coord, "async_add_listener", None)
                if add is not None:
                    self._unsub.append(add(self._on_coordinator_update))
            self._timers["job"] = async_call_later(self.hass, JOB_MAX_AGE.total_seconds(), self._on_timeout)
            self._watch_settings()
            if restored:
                self._reconcile()
            self.apply_rules()  # docs/54 B1: a rule that took hold meanwhile
            self._publish(force=True)
            await self._step()
        # `anyvac.clean` returns once the first rooms are on their way.
        if self._calls:
            await asyncio.wait(set(self._calls))

    @callback
    def _on_coordinator_update(self) -> None:
        if self._closed or self._publishing:
            return
        self.hass.async_create_task(self._locked_step())

    async def _locked_step(self) -> None:
        async with self._lock:
            if not self._closed:
                await self._step()

    def _schedule(self, key: str, delay: float) -> None:
        old = self._timers.pop(key, None)
        if old is not None:
            old()

        # Must be a HA callback: without it `async_call_later` runs a plain
        # function in a worker thread, `async_create_task` raises there, and the
        # step never runs (field 2026-11-26 — acceptance checks lost, a room
        # blocked as "command not accepted" while the robot was cleaning it).
        @callback
        def _fire(_now: Any) -> None:
            self._timers.pop(key, None)
            if not self._closed:
                self.hass.async_create_task(self._locked_step())

        self._timers[key] = async_call_later(self.hass, delay, _fire)

    @callback
    def _on_timeout(self, _now: Any) -> None:
        self._timers.pop("job", None)
        open_items = [it["id"] for it in self.items() if it["state"] not in FINAL]
        _LOGGER.warning("AnyVac job %s: still open after %s (%s); cleaning up.", self.job_id, JOB_MAX_AGE, open_items)
        # docs/58 A15: an automation waiting for the job's end must get it.
        for it in self.items():
            if it["state"] not in FINAL:
                it["state"], it["reason"] = "blocked", "timeout"
                it["done_at"] = _iso(dt_util.utcnow())
        self._close_reported()

    # -- the step: send what can be sent ----------------------------------------------

    async def _step(self) -> None:
        now = dt_util.utcnow()
        self._refresh_estimates()
        for duid, q in list(self.queues.items()):
            if self._closed:
                return
            dd = self._device(duid)
            if q.get("restoring") and not self._reconcile_robot(q, dd, now):
                continue
            cur = self._current(q)
            if cur is None and dd.get("status_state") in WASH_STATES:
                self.note_washed(duid)  # the dock washed the mop at the end of a task
            if duid in self._busy:
                # A command to this robot is under way. The robot may take a
                # room long before the call returns — see that at once.
                if cur is not None and cur["state"] == "sent" and self._busy[duid]["phase"] == "command":
                    self._note_accepted(q, cur, dd, now)
                continue
            if q.get("pausing"):
                self._continue_after_pause(q, dd, now)
                continue
            if cur is not None and cur.get("type") == "wait":
                if not self._check_wait(q, cur, now):
                    continue
                cur = None  # the wait is over: on to the next item now
            if cur is not None:
                if cur["state"] == "sent":
                    self._check_accepted(q, cur, dd, now)
                else:
                    self._adopt_user_changes(q, cur, dd)
                    self._check_overrun(q, cur, dd, now)
                continue
            if all(it["state"] in FINAL for it in q["items"]):
                if any(self._rule_pending(it) for it in q["items"]):
                    q["phase"] = "rule"  # reported once the rule let go or the wait is over
                    continue
                q["phase"] = "done"
                self._report_vacuum(q)
                continue
            if self._robot_free(dd):
                self._replan(q)
            nxt = self._next_ready(q)
            if nxt is None:
                if wet_block(dd) and any(
                    it.get("kind") == "wet" and it["state"] == "queued" for it in q["items"]
                ):
                    # Washing the mop with no water would only fail at the dock.
                    q["phase"] = "station"
                    continue
                q["phase"] = "waiting_gate"
                self._maybe_prewash(q, dd)
                continue
            if not self._robot_free(dd):
                continue
            retry = _parse(nxt.get("retry_at"))
            if retry is not None and now < retry:
                continue  # the last command failed; again in a moment
            if nxt.get("type") == "wait":
                self._start_wait(q, nxt, now)
                continue
            wait = self._wait_reason(q, nxt, dd)
            if wait:
                q["phase"] = wait
                continue
            self._send(q, nxt)
        self._hold_orphan_wet()
        self._hold_station()
        self._clear_resolved_warnings()
        self._watch_settings()
        self._watch_waits()
        self._watch_rules()
        self._publish()
        self._maybe_finish()

    @staticmethod
    def _robot_free(dd: dict[str, Any]) -> bool:
        if not dd:
            return False
        state = dd.get("status_state")
        if not dd.get("in_cleaning"):
            return state not in WASH_STATES and state != "error"
        return state in FREE_STATES

    @staticmethod
    def _docked(dd: dict[str, Any]) -> bool:
        return not dd.get("in_cleaning") or dd.get("status_state") in DOCKED_STATES

    def _wait_reason(self, q: dict[str, Any], it: dict[str, Any], dd: dict[str, Any]) -> str | None:
        """Why the robot should not get `it` right now (docs/52 §3.2, R2)."""
        docked = self._docked(dd)
        if it.get("kind") == "wet" and q.get("last_kind") == "wet" and not q["batch"] and not docked:
            wash = q.get("wash") or {}
            mode = wash.get("mode")
            interval = wash.get("interval_min")
            # The coordinator counts what the firmware counts — task time with
            # the mop down, transit included. Our per-room results count only
            # the time in the room and fell 7 min short (field 2026-12-10).
            live = dd.get("mop_min_since_wash")
            since = float(live if isinstance(live, (int, float)) else (wash.get("mop_min_since_wash") or 0.0))
            # A room that would run past the interval gets the wash first, at
            # the dock — not in its middle (the firmware drives home mid-room).
            ahead = since + float(it.get("est_min") or 0.0)
            if mode == "room" or (mode == "unknown") or (mode == "time" and interval and ahead >= interval):
                return "washing"
        battery = dd.get("battery")
        if docked and isinstance(battery, (int, float)) and battery < MIN_START_BATTERY:
            return "charging"
        return self._battery_wait(q, it, dd)

    def _battery_wait(self, q: dict[str, Any], it: dict[str, Any], dd: dict[str, Any]) -> str | None:
        """docs/53 §5: send a room only when the battery stays at or above the
        reserve after it (travel included). Otherwise charge — to 20 % + what
        the rest of this robot's queue needs + 3 % (P1) — and then go on."""
        from .planner import battery_need, charge_goal, needs_charge

        battery = dd.get("battery")
        if not isinstance(battery, (int, float)):
            return None
        goal = q.get("charging_to")
        if goal is not None:
            if battery < goal and battery < 100 and dd.get("status_state") != "charging_complete":
                return "charging"
            q.pop("charging_to", None)
            q.pop("sent_home", None)
            return None
        model = self._robot_model(q["duid"], q)
        row = next((x for x in model["items"] if x["id"] == it["id"]), None)
        if row is None or model.get("bat") is None:
            return None
        need = battery_need(model, row, model.get("place"))
        if not needs_charge(battery, need):
            return None
        rest = sum(battery_need(model, x, None) for x in model["items"])
        q["charging_to"] = round(charge_goal(rest, need), 1)
        _LOGGER.info("AnyVac job %s: %s at %s %% charges to %s %% before %s (needs ~%.0f %%)",
                     self.job_id, q["vacuum"], battery, q["charging_to"], it.get("rooms"), need)
        if not self._docked(dd) and dd.get("status_state") not in ("returning_home", "docking") and not q.get("sent_home"):
            q["sent_home"] = True
            self._send_home(q)
        self._save()
        return "charging"

    # -- commands to a robot (one at a time each, outside the lock) ----------------------

    def _launch(self, duid: str, phase: str, coro: Any, item_id: str | None = None) -> None:
        """Run a command to `duid` in the background; the queue goes on once it
        returned (`coro` returning True = nothing to do until the robot
        answers). Nothing else is sent to this robot meanwhile."""
        self._busy[duid] = {"phase": phase, "item": item_id}

        async def _run() -> None:
            waiting = False
            try:
                waiting = await coro is True
            finally:
                self._busy.pop(duid, None)
            if not waiting:
                await self._locked_step()

        task = self.hass.async_create_task(_run())
        self._calls.add(task)
        task.add_done_callback(self._calls.discard)

    async def _call_vacuum(self, q: dict[str, Any], service: str) -> None:
        try:
            await self.hass.services.async_call(
                "vacuum", service, {"entity_id": q["vacuum"]}, blocking=True, context=self.context,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("AnyVac job %s: %s of %s failed: %s", self.job_id, service, q["vacuum"], err)

    def _send_home(self, q: dict[str, Any]) -> None:
        self._launch(q["duid"], "other", self._call_vacuum(q, "return_to_base"))

    def _send(self, q: dict[str, Any], it: dict[str, Any]) -> None:
        """Take `it` for this robot now (nobody else gets its room) and send it
        in the background: settings first, then the command."""
        if it.get("held") == "station":
            # docs/57 §12: the station was fine again in this very step.
            it.pop("held", None)
            it.pop("held_reason", None)
        self._guard_hits.pop(it["id"], None)
        it["state"] = "sent"
        it.pop("retry_at", None)
        q["phase"] = "starting"
        self._launch(q["duid"], "settings", self._send_room(q, it), it["id"])

    def _unsend(self, it: dict[str, Any]) -> None:
        for k in ("sent_at", "sent_from_dock", "sent_targets", "sent_state"):
            it.pop(k, None)
        if it["state"] == "sent":
            it["state"] = "queued"

    async def _send_room(self, q: dict[str, Any], it: dict[str, Any]) -> bool:
        """Settings, then the command. True once the robot has the command."""
        duid = q["duid"]
        entity = q["vacuum"]
        await self._apply_settings(it)
        # The world may have moved on meanwhile (docs/58 A2, A3): the job was
        # cancelled or the room taken out. Then the robot must not start.
        if self._closed or it["state"] != "sent":
            return False
        # The map's target segments and the robot's state before it got the
        # command: right after a task ends the map still shows the old room's
        # segments for a while (field 2026-11-26), see `_check_accepted`.
        # Taken before the call — `dd` is the live device data.
        dd = self._device(duid)
        if not self._robot_free(dd):
            self._unsend(it)  # started by hand, or it washes its mop: later
            q["phase"] = "idle"
            return False
        first = q["first_sent_at"] is None
        scope = self._scope().get(duid) or set(it.get("rooms") or [])
        for coord in _coordinators(self.hass):
            # The job's scope once more: a coordinator that lost it (field
            # 2026-12-10, after a restart) learns it with the next room.
            coord.set_job_rooms(duid, scope, keep_id=True)
            coord.set_task_item(duid, set(it.get("rooms") or []), int(it.get("repeat") or 1))
        # Everything about the item is set BEFORE the call returns: on its way
        # home the S8 takes the task within a second, yet the blocking
        # `send_command` returns ~11 s later (field 2026-12-10: called
        # 08:24:07.5, robot cleaning 08:24:08.1 with fan reset to balanced, call
        # back 08:24:18.8). The settings guard (`_on_entity_change`) watches
        # only a sent/active item.
        it["sent_at"] = _iso(dt_util.utcnow())
        it["sent_from_dock"] = self._docked(dd)
        it["sent_targets"] = sorted(int(x) for x in dd.get("target_segments") or [])
        it["sent_state"] = dd.get("status_state")
        self._busy[duid] = {"phase": "command", "item": it["id"]}
        self.started_vacuums.add(entity)
        if first:
            q["first_sent_at"] = it["sent_at"]
            q["battery_start"] = dd.get("battery")
            q["discharged_start"] = self._discharged(duid)
        self._save()
        if it.get("type") == "zone":
            # docs/54 B6: saved zones of the vacuum, one command.
            command, params = "app_zoned_clean", [list(z) for z in it.get("zone_params") or []]
        else:
            command = "app_segment_clean"
            params = [{"segments": list(it["segments"]), "repeat": int(it.get("repeat") or 1)}]
        try:
            await self.hass.services.async_call(
                "vacuum",
                "send_command",
                {"entity_id": entity, "command": command, "params": params},
                blocking=True,
                context=self.context,
            )
        except Exception as err:  # noqa: BLE001 - one bad item must not wedge the job
            _LOGGER.warning("AnyVac job %s: sending %s to %s failed: %s", self.job_id, it["rooms"], entity, err)
            if self._closed or it["state"] != "sent":
                return False
            self._unsend(it)
            if first:
                q["first_sent_at"] = None
            it["attempts"] = int(it.get("attempts") or 0) + 1
            q["phase"] = "idle"
            if it["attempts"] >= 2:
                self._block(q, it, "command failed")
            else:
                it["retry_at"] = _iso(dt_util.utcnow() + timedelta(seconds=ACCEPT_CHECK_S))
                self._schedule(f"retry-{it['id']}", ACCEPT_CHECK_S)
            return False
        if self._closed:
            if self.recall:
                # Cancelled while the command was on its way: the robot may
                # have taken it after the cancel sent it home.
                await self._call_vacuum(q, "return_to_base")
            return False
        it["attempts"] = int(it.get("attempts") or 0) + 1
        _LOGGER.info("AnyVac job %s: %s <- %s (%s, repeat %s)", self.job_id, entity, it["rooms"], it["kind"], it.get("repeat"))
        self._schedule(f"accept-{duid}", ACCEPT_CHECK_S)
        self._save()
        return True

    def _note_accepted(self, q: dict[str, Any], it: dict[str, Any], dd: dict[str, Any], now: datetime) -> bool:
        """The robot took the command: the item is active. (docs/52 §9.2.4)"""
        state = dd.get("status_state")
        targets = set(dd.get("target_segments") or [])
        # The robot was free when it got the command (the runner sends only
        # then), so a robot that is now cleaning runs OUR task — even while its
        # map still lists the previous room's segments (the map lags the task
        # by up to a snapshot; S8 chained Kitchen -> Living room in 22 s and the
        # map said Kitchen for 45 s). A map showing yet other segments still
        # means a different task.
        stale = (
            it.get("sent_targets") is not None
            and sorted(targets) == it["sent_targets"]
            and it.get("sent_state") not in ACTIVE_STATES
        )
        # A zone has no segments to compare (docs/54 B6): a robot that was free
        # and now cleans runs it.
        matches = it.get("type") == "zone" or not targets or targets == set(it["segments"]) or stale
        started = state in ACTIVE_STATES or (
            it.get("sent_from_dock") and dd.get("in_cleaning") and state in WASH_STATES
        )
        if not (started and matches):
            return False
        it["state"] = "active"
        it["accepted_at"] = _iso(now)
        q["phase"] = "cleaning"
        self._save()
        self.hass.async_create_task(self._reapply_and_verify(q["duid"], it))
        return True

    def _check_accepted(self, q: dict[str, Any], it: dict[str, Any], dd: dict[str, Any], now: datetime) -> None:
        """Did the robot take the command? The firmware ignores a command it
        cannot take and the service still reports success."""
        if self._note_accepted(q, it, dd, now):
            return
        sent = _parse(it.get("sent_at")) or now
        if (now - sent).total_seconds() < ACCEPT_TIMEOUT_S:
            for coord in _coordinators(self.hass):
                refresh = getattr(coord, "async_request_refresh", None)
                if refresh is not None:
                    self.hass.async_create_task(refresh())
            self._schedule(f"accept-{q['duid']}", ACCEPT_CHECK_S)
            return
        if int(it.get("attempts") or 0) < 2 and self._robot_free(dd):
            _LOGGER.info("AnyVac job %s: %s did not take %s, sending again", self.job_id, q["vacuum"], it["rooms"])
            self._send(q, it)
            return
        self._block(q, it, "command not accepted")

    @staticmethod
    def overrun_limit_min(est_min: Any) -> float | None:
        """Minutes after which a room under way counts as running long, or
        None without an estimate (docs/54 B2)."""
        try:
            est = float(est_min)
        except (TypeError, ValueError):
            return None
        if est <= 0:
            return None
        return max(OVERRUN_FACTOR * est, est + OVERRUN_EXTRA_MIN)

    def _check_overrun(self, q: dict[str, Any], it: dict[str, Any], dd: dict[str, Any], now: datetime) -> None:
        """docs/54 B2: fire `anyvac_room_overrun` once when the room under way
        takes clearly longer than its learned estimate. Not while the robot is
        paused, washes the mop or reports an error (none of that is the room
        taking long), and never for an item without an estimate."""
        if it.get("overrun_at"):
            return
        if "overrun_est" not in it:
            it["overrun_est"] = self._learned_estimate(q, it)
        limit = self.overrun_limit_min(it.get("overrun_est"))
        start = _parse(it.get("accepted_at"))
        if limit is None or start is None:
            return
        elapsed = (now - start).total_seconds() / 60.0
        if elapsed < limit:
            self._schedule(f"overrun-{q['duid']}", (limit - elapsed) * 60.0 + 1.0)
            return
        if dd.get("status_state") not in ACTIVE_STATES:
            return
        it["overrun_at"] = _iso(now)
        payload = {
            "job_id": self.job_id,
            "vacuum": self._device_name(q["duid"]) or q.get("vacuum"),
            "entity_id": q.get("vacuum"),
            "duid": q["duid"],
            "room": it.get("room") or (it.get("rooms") or [None])[0],
            "rooms": list(it.get("rooms") or []),
            "kind": it.get("kind"),
            "est_min": round(float(it["overrun_est"]), 1),
            "elapsed_min": round(elapsed, 1),
            "started_at": it.get("accepted_at"),
        }
        _LOGGER.info("AnyVac job %s: %s runs long in %s (%.1f of ~%.1f min)",
                     self.job_id, q.get("vacuum"), payload["rooms"], elapsed, payload["est_min"])
        self.hass.bus.async_fire(f"{DOMAIN}_room_overrun", payload)
        self._save()

    def _learned_estimate(self, q: dict[str, Any], it: dict[str, Any]) -> float | None:
        """The item's time from LEARNED estimates only (all passes), or None
        when any of its rooms has none — the default guess is no yardstick."""
        from .planner import CleanPlanner

        coords = _coordinators(self.hass)
        if not coords:
            return None
        try:
            planner = CleanPlanner(self.hass, coords[0])
            kind = it.get("kind")
            repeat = max(1, int(it.get("repeat") or 1))
            route = (it.get("expect") or {}).get("mop_mode") if kind == "wet" else None
            total = 0.0
            measured = getattr(coords[0], "estimate_measured", None)
            for room in it.get("rooms") or []:
                val = planner._estimate(q["duid"], room, kind, repeat, route)
                key = planner._estimate_key(q["duid"], room, kind, route)
                if val is None or key is None or (callable(measured) and not measured(q["duid"], *key)):
                    return None  # a guess, or a value from before 1.84.0
                total += float(val)
        except Exception:  # noqa: BLE001 - no yardstick, no event
            return None
        return round(total, 1) if total > 0 else None

    def _block(self, q: dict[str, Any], it: dict[str, Any], reason: str) -> None:
        it["state"] = "blocked"
        it["reason"] = reason
        it["done_at"] = _iso(dt_util.utcnow())
        q["phase"] = "idle"
        for coord in _coordinators(self.hass):
            coord.set_task_item(q["duid"], None)
        _LOGGER.warning("AnyVac job %s: %s %s blocked: %s", self.job_id, q["vacuum"], it["rooms"], reason)
        self._save()
        self.hass.async_create_task(self._locked_step())

    # -- settings ----------------------------------------------------------------------

    async def _apply_settings(self, it: dict[str, Any], record: bool = False) -> list[str]:
        """Selects + fan speed of the item. Returns what did not take."""
        problems: list[str] = []
        states = getattr(self.hass, "states", None)
        for sel in it.get("selects") or []:
            entity, option = sel.get("entity_id"), sel.get("option")
            before = states.get(entity) if states is not None else None
            inert = before is not None and before.state in ("unknown", "unavailable")
            try:
                await self.hass.services.async_call(
                    "select", "select_option", {"entity_id": entity, "option": option},
                    blocking=True, context=self.context,
                )
            except Exception as err:  # noqa: BLE001
                if not inert:
                    problems.append(f"{entity} -> {option} failed: {err}")
        if it.get("fan_speed") and it.get("vacuum"):
            try:
                await self.hass.services.async_call(
                    "vacuum", "set_fan_speed",
                    {"entity_id": it["vacuum"], "fan_speed": it["fan_speed"]},
                    blocking=True, context=self.context,
                )
            except Exception as err:  # noqa: BLE001
                problems.append(f"{it['vacuum']} fan {it['fan_speed']} failed: {err}")
        return problems

    def _settings_mismatch(self, it: dict[str, Any], dd: dict[str, Any]) -> list[str]:
        """What the robot reports differently from the item's settings."""
        out: list[str] = []
        states = getattr(self.hass, "states", None)
        for sel in it.get("selects") or []:
            st = states.get(sel.get("entity_id")) if states is not None else None
            if st is not None and st.state not in ("unknown", "unavailable") and st.state != sel.get("option"):
                out.append(f"{sel['entity_id']} is '{st.state}', expected '{sel.get('option')}'")
        sig = dd.get("mop_signal") or {}
        want = (it.get("expect") or {}).get("fan_speed")
        got = sig.get("fan_speed_name")
        if want and got and str(got).lower() != str(want).lower():
            out.append(f"{it['vacuum']} fan is '{got}', expected '{want}'")
        water = sig.get("water_mode_name")
        if (it.get("expect") or {}).get("water_off") and water and not str(water).lower().startswith("off"):
            # A dry pass of a mop robot: the water must be off (docs/49 A5).
            out.append(f"{it['vacuum']} water is '{water}', expected 'off'")
        return out

    async def _reapply_and_verify(self, duid: str, it: dict[str, Any]) -> None:
        """The firmware resets the settings when it takes a task (S8) or when
        the previous one ends (S7): send them again now, then check (docs/52
        §3.3). Also checks the passes — only while this very item runs, never
        on a stale status (docs/52 O3, the false "reports 1" warning)."""
        await asyncio.sleep(REAPPLY_DELAY_S)
        if self._closed or it["state"] != "active":
            return
        await self._apply_settings(it)
        problems: list[str] = []
        for attempt in range(2):
            await asyncio.sleep(VERIFY_DELAY_S)
            if self._closed or it["state"] != "active":
                return
            dd = self._device(duid)
            problems = self._settings_mismatch(it, dd)
            if not problems:
                break
            if attempt == 0:
                await self._apply_settings(it)
        dd = self._device(duid)
        rep = dd.get("repeat")
        wanted = int(it.get("repeat") or 1)
        if (
            wanted > 1
            and rep is not None
            and dd.get("status_state") in ACTIVE_STATES
            and set(dd.get("target_segments") or []) == set(it["segments"])
            and int(rep) != wanted
        ):
            problems.append(f"{it['vacuum']}: asked for {wanted} passes, the robot reports {rep}")
        for p in problems:
            _LOGGER.warning("AnyVac job %s: %s", self.job_id, p)
            self._warn(p)
        if not self._closed and it["state"] == "active":
            # From now on a change on the robot is the user's (docs/52 §3.3).
            it["baseline"] = self._observe(it, self._device(duid))

    # -- settings guard: undo a firmware reset the moment it shows (1.68.0) -------------

    def _guard_entities(self) -> frozenset[str]:
        ents: set[str] = set()
        for q in self.queues.values():
            if any(it["state"] not in FINAL for it in q["items"]):
                if q.get("vacuum"):
                    ents.add(q["vacuum"])
                for it in q["items"]:
                    ents.update(e for e in it.get("watch") or [] if e)
                    ents.update(sel.get("entity_id") for sel in it.get("selects") or [] if sel.get("entity_id"))
        return frozenset(ents)

    def _watch_settings(self) -> None:
        """(Re)subscribe the guard to the job's vacuums and mop selects."""
        ents = frozenset() if self._closed else self._guard_entities()
        if ents == self._guard_ents and (self._guard_unsub is not None or not ents):
            return
        if self._guard_unsub is not None:
            self._guard_unsub()
            self._guard_unsub = None
        self._guard_ents = ents
        if ents:
            self._guard_unsub = async_track_state_change_event(self.hass, sorted(ents), self._on_entity_change)

    def _live_mismatch(self, it: dict[str, Any], vac: Any) -> bool:
        """Do the robot's entities (not the coordinator's snapshot) show
        other settings than the item's?"""
        want = it.get("fan_speed")
        got = (getattr(vac, "attributes", None) or {}).get("fan_speed")
        if want and got and str(got).lower() != str(want).lower():
            return True
        states = getattr(self.hass, "states", None)
        for sel in it.get("selects") or []:
            st = states.get(sel.get("entity_id")) if states is not None else None
            if st is not None and st.state not in ("unknown", "unavailable") and st.state != sel.get("option"):
                return True
        return False

    @callback
    def _on_entity_change(self, event: Any) -> None:
        if self._closed:
            return
        ent = (getattr(event, "data", None) or {}).get("entity_id")
        states = getattr(self.hass, "states", None)
        for q in self.queues.values():
            it = self._current(q)
            # Only while the settings are settling; afterwards a change on the
            # robot is the user's (docs/52 §3.3, `_adopt_user_changes`).
            if it is None or it.get("baseline") is not None:
                continue
            mine = {q.get("vacuum")} | set(it.get("watch") or []) | {
                sel.get("entity_id") for sel in it.get("selects") or []
            }
            if ent not in mine:
                continue
            vac = states.get(q["vacuum"]) if states is not None else None
            # The robot runs a task: it took ours (it was free when we sent).
            if vac is None or vac.state != "cleaning" or not self._live_mismatch(it, vac):
                continue
            count, last = self._guard_hits.get(it["id"], (0, 0.0))
            now = time.monotonic()
            if count >= GUARD_MAX or (count and now - last < GUARD_GAP_S):
                continue
            self._guard_hits[it["id"]] = (count + 1, now)
            _LOGGER.info(
                "AnyVac job %s: %s reset its settings on taking %s; applying them again",
                self.job_id, q["vacuum"], it["rooms"],
            )
            self.hass.async_create_task(self._apply_settings(it))

    # -- settings the user changes on the robot ----------------------------------------

    def _observe(self, it: dict[str, Any], dd: dict[str, Any]) -> dict[str, Any]:
        """The robot's current fan and mop selects, as far as they are known."""
        out: dict[str, Any] = {}
        fan = (dd.get("mop_signal") or {}).get("fan_speed_name")
        if fan:
            out["fan"] = str(fan)
        states = getattr(self.hass, "states", None)
        ents = set(it.get("watch") or []) | {s.get("entity_id") for s in it.get("selects") or []}
        for ent in sorted(e for e in ents if e):
            st = states.get(ent) if states is not None else None
            if st is not None and st.state not in ("unknown", "unavailable"):
                out[ent] = st.state
        return out

    @staticmethod
    def _set_setting(it: dict[str, Any], key: str, value: str) -> None:
        if key == "fan":
            it["fan_speed"] = value
            it.setdefault("expect", {})["fan_speed"] = value
            return
        sels = it.setdefault("selects", [])
        for sel in sels:
            if sel.get("entity_id") == key:
                sel["option"] = value
                break
        else:
            sels.append({"entity_id": key, "option": value})
        exp = it.setdefault("expect", {})
        if "mop_mode" in key and it.get("kind") == "wet":
            exp["mop_mode"] = value
        if "mop_intensity" in key and it.get("kind") == "dry":
            exp["water_off"] = value == "off"

    def _adopt_user_changes(self, q: dict[str, Any], it: dict[str, Any], dd: dict[str, Any]) -> None:
        """A setting the user changed on the robot while it cleans (the app,
        the card, a button) is kept: for this room and for every room of the
        same pass still in this vacuum's queue. Only while the robot really
        cleans — the firmware's own resets come when a task closes."""
        base = it.get("baseline")
        if base is None or dd.get("status_state") not in ACTIVE_STATES:
            return
        # The snapshot lags the entities: S7 MaxV reset its mop intensity to
        # "mild" at 08:14:25.019, turned home at 08:14:25.020, and a step at
        # 08:14:26 still read "segment_cleaning" from the snapshot — the reset
        # was kept as the user's choice for the next two dry rooms (field
        # 2026-12-10). The vacuum entity must say it cleans too.
        states = getattr(self.hass, "states", None)
        vac = states.get(q.get("vacuum")) if states is not None else None
        if vac is not None and vac.state != "cleaning":
            return
        now = self._observe(it, dd)
        changed = {k: v for k, v in now.items() if k in base and base[k] != v}
        if not changed:
            return
        base.update(changed)
        targets = [it] + [x for x in q["items"] if x["state"] == "queued" and x.get("kind") == it.get("kind")]
        for key, value in changed.items():
            for x in targets:
                self._set_setting(x, key, value)
        _LOGGER.info(
            "AnyVac job %s: %s changed on the robot %s — kept for %d room(s)",
            self.job_id, q["vacuum"], changed, len(targets),
        )
        self._save()

    def update_settings(self, duid: str, kind: str, fields: dict[str, Any]) -> list[str]:
        """New settings for one vacuum's pass (`anyvac.edit_job` settings):
        every queued room of it, and the room it cleans right now (applied
        live). `fields` = what `CleanPlanner.make_item` built: selects,
        fan_speed, repeat, expect."""
        q = self.queues.get(duid)
        if q is None:
            return []
        changed: list[str] = []
        for it in q["items"]:
            if it.get("kind") != kind or it["state"] not in ("queued", "sent", "active"):
                continue
            for key in ("selects", "fan_speed", "expect"):
                if key in fields:
                    it[key] = fields[key]
            if it["state"] == "queued" and "repeat" in fields:
                it["repeat"] = fields["repeat"]
            if it["state"] == "active":
                it.pop("baseline", None)
                self.hass.async_create_task(self._reapply_and_verify(duid, it))
            changed.append(it["id"])
        self._save()
        return changed

    def _warn(self, text: str, it: dict[str, Any] | None = None) -> None:
        """A job warning; tied to `it`, it goes away once that item is fine
        again (`_clear_resolved_warnings`)."""
        if text not in self.warnings:
            self.warnings.append(text)
        if it is not None and text not in it.setdefault("warnings", []):
            it["warnings"].append(text)
        for coord in _coordinators(self.hass):
            coord.add_job_warning(text)

    def _clear_resolved_warnings(self) -> None:
        """docs/55 §8 (1.80.1, field 2026-12-17): "left the room unfinished" and
        "mopping waits" stayed after the room was finished from the app and
        the mop went. An item's warnings go once it is neither blocked nor
        held (done, queued again, removed)."""
        for it in self.items():
            texts = it.get("warnings")
            if not texts or it["state"] == "blocked" or it.get("held"):
                continue
            it.pop("warnings", None)
            for text in texts:
                if any(text in (o.get("warnings") or []) for o in self.items()):
                    continue  # another item still has the same problem
                if text in self.warnings:
                    self.warnings.remove(text)
                for coord in _coordinators(self.hass):
                    if hasattr(coord, "remove_job_warning"):
                        coord.remove_job_warning(text)

    # -- events ----------------------------------------------------------------------------

    async def _on_room_done(self, event: Any) -> None:
        async with self._lock:
            if self._closed:
                return
            duid = event.data.get("duid")
            room = event.data.get("room")
            q = self.queues.get(duid)
            cur = self._current(q) if q else None
            if cur is not None and cur.get("kind") == "dry" and room in (cur.get("rooms") or []):
                self.dry_rooms_done.add(room)
                await self._step()

    async def _on_finished(self, event: Any) -> None:
        async with self._lock:
            if self._closed:
                return
            await self._handle_finished(event.data)

    async def _handle_finished(self, data: dict[str, Any]) -> None:
        duid = data.get("duid")
        q = self.queues.get(duid)
        if q is None:
            return
        it = self._current(q)
        busy = self._busy.get(str(duid)) or {}
        if it is None or (it["state"] == "sent" and busy.get("phase") == "settings"):
            # Nothing of ours ran: another task of the robot ended.
            self._adopt_finished(q, data)
            return
        if it["state"] == "sent" and not data.get("rooms_result"):
            # The previous task's end, reported after we sent the next one.
            return
        results = {r.get("room"): r for r in data.get("rooms_result") or []}
        rows = [results[r] for r in it.get("rooms") or [] if r in results]
        if it.get("type") == "zone":
            # The zone ended with the task; what the rooms around it got is
            # no measure of a zone (docs/54 B6).
            rows = list(data.get("rooms_result") or [])
        # docs/55: a room the robot got stuck in and did not finish afterwards
        # is not cleaned, whatever the coverage evidence says.
        failed = [r for r in rows if r.get("incomplete")]
        cleaned = [r for r in rows if r.get("cleaned") and not r.get("incomplete")] or (
            [True] if it.get("type") == "zone" and not failed else [])
        now = dt_util.utcnow()
        it["result"] = rows
        it["done_at"] = _iso(now)
        if it.get("kind") == "dry" and it.get("type") != "zone":
            self.dry_rooms_done.update(r["room"] for r in cleaned if isinstance(r, dict))
            self.dry_rooms_done.difference_update(r["room"] for r in failed)
        if cleaned and not failed:
            it["state"] = "done"
        elif failed:
            it["state"] = "blocked"
            names = ", ".join(r["room"] for r in failed)
            code = next((r.get("error") for r in failed if r.get("error")), None)
            if code:
                it["reason"] = "error"
                it["error"] = code
                self._warn(f"{q['vacuum']}: {names} — stopped on an error ({code})", it)
            elif any(r.get("interrupted") for r in failed):
                # The task ended from a pause / stop (docs/55 §6).
                it["reason"] = "interrupted"
                self._warn(f"{q['vacuum']}: {names} — interrupted before the room was done", it)
            else:
                # No error code, but the room was left mostly undone (docs/55).
                it["reason"] = "stopped early"
                self._warn(f"{q['vacuum']}: {names} — left the room unfinished", it)
        else:
            it["state"] = "blocked"
            if data.get("water_shortage"):
                it["reason"] = "water_shortage"
            elif (self._device(duid).get("status_state")) == "error":
                it["reason"] = "error"
            else:
                it["reason"] = "could not reach the room"
            self._warn(f"{q['vacuum']}: {', '.join(it['rooms'])} — {it['reason']}", it)
        if it.get("kind") == "wet":
            self._count_mopping(q, sum(float(r.get("active_min") or 0) for r in rows))
        q["last_kind"] = it.get("kind")
        q["phase"] = "returning"
        for coord in _coordinators(self.hass):
            coord.set_task_item(duid, None)
        self._save()
        await self._step()

    # Blocked rooms a robot may still clean on its own (the app, a resumed
    # task): its task's result then counts. Rule holds and a water shortage
    # stay with their own way back.
    ADOPTABLE = frozenset({"command not accepted", "error", "interrupted", "stopped early",
                           "could not reach the room", "offline"})

    def _adopt_finished(self, q: dict[str, Any], data: dict[str, Any]) -> None:
        """A blocked room the robot then cleaned after all — "command not
        accepted" (field 2026-11-26), or, 1.80.0, one it got stuck in, was
        freed and finished from the app (docs/55 §8): the task's result says
        so, take it as done. A dry pass done that way lets its mop go."""
        cleaned = {
            r.get("room") for r in data.get("rooms_result") or []
            if r.get("cleaned") and not r.get("incomplete")
        }
        changed = False
        for it in q["items"]:
            if (it["state"] == "blocked" and it.get("reason") in self.ADOPTABLE
                    and set(it.get("rooms") or []) and set(it.get("rooms") or []) <= cleaned):
                it["state"] = "done"
                it.pop("reason", None)
                it.pop("error", None)
                it["done_at"] = _iso(dt_util.utcnow())
                it["result"] = [r for r in data.get("rooms_result") or [] if r.get("room") in (it.get("rooms") or [])]
                if it.get("kind") == "dry":
                    self.dry_rooms_done.update(it.get("rooms") or [])
                changed = True
                _LOGGER.info("AnyVac job %s: %s %s cleaned after all", self.job_id, q["vacuum"], it["rooms"])
        if changed:
            for it in q["items"]:
                if it["state"] == "done" and it.get("kind") == "dry":
                    for room in it.get("rooms") or []:
                        self._requeue_held_wet(room)
            self._save()
            self.hass.async_create_task(self._locked_step())

    @staticmethod
    def _count_mopping(q: dict[str, Any], minutes: float) -> None:
        """Mopping since the last wash, across tasks (docs/52 §3.2). Inside one
        task the firmware washes on its own interval and starts counting again."""
        wash = q.setdefault("wash", {})
        interval = wash.get("interval_min")
        since = float(wash.get("mop_min_since_wash") or 0.0)
        if interval and minutes >= interval:
            since = minutes % interval
        else:
            since += minutes
        wash["mop_min_since_wash"] = round(since, 1)

    def note_washed(self, duid: str) -> None:
        q = self.queues.get(duid)
        if q is not None:
            wash = q.setdefault("wash", {})
            wash["mop_min_since_wash"] = 0.0
            wash["washed_at"] = _iso(dt_util.utcnow())

    def _robot_model(self, duid: str, q: dict[str, Any]) -> dict[str, Any]:
        """`planner.live_robot_model` with the coordinator's travel data."""
        from .planner import live_robot_model

        transit, place = {}, None
        for coord in _coordinators(self.hass):
            tm, rp = getattr(coord, "transit_minutes", None), getattr(coord, "robot_place", None)
            if callable(tm):
                transit = tm(duid) or {}
            if callable(rp):
                place = rp(duid)
            break
        bat = None
        for coord in _coordinators(self.hass):
            bm = getattr(coord, "battery_model", None)
            bat = bm(duid) if callable(bm) else None
            break
        return live_robot_model(q, self._device(duid), transit, place, bat)

    def _refresh_estimates(self) -> None:
        """Re-read the learned time of every room still to come — once at the
        start (also after a restart) and after every room that ends: each
        finished room may have taught a new value. Field 2026-11-27: the queue
        kept the estimates of the moment the job started, so neither a fix nor
        anything learned that morning reached the ETA."""
        key = tuple(it["state"] for it in self.items())
        if self.__dict__.get("_est_key") == key:
            return
        self._est_key = key
        from .planner import DEFAULT_ROOM_MIN, CleanPlanner

        coords = _coordinators(self.hass)
        if not coords:
            return
        try:
            planner = CleanPlanner(self.hass, coords[0])
        except Exception:  # noqa: BLE001 - keep the old estimates
            return
        changed = False
        for q in self.queues.values():
            if q.get("batch"):
                continue
            for it in q["items"]:
                if it["state"] != "queued" or it.get("type"):
                    continue  # a wait / zone keeps its own time (docs/54 B6)
                kind = it.get("kind")
                repeat = max(1, int(it.get("repeat") or 1))
                route = (it.get("expect") or {}).get("mop_mode") if kind == "wet" else None
                try:
                    est = sum(
                        planner._estimate(q["duid"], r, kind, repeat, route) or DEFAULT_ROOM_MIN * repeat
                        for r in it.get("rooms") or []
                    )
                except Exception:  # noqa: BLE001
                    continue
                if est and abs(est - float(it.get("est_min") or 0.0)) > 0.05:
                    it["est_min"] = round(est, 1)
                    changed = True
                try:  # docs/54 B3: what was learned meanwhile also moves the confidence
                    conf = planner.item_confidence(q["duid"], kind, list(it.get("rooms") or []), route)
                except Exception:  # noqa: BLE001
                    conf = None
                if conf and (conf["confidence"], conf["est_err"]) != (it.get("confidence"), it.get("est_err")):
                    it.update(conf)
                    changed = True
        if changed:
            self._save()

    def _replan(self, q: dict[str, Any]) -> None:
        """docs/53 §4.4: when the robot is free, put the rest of its queue in
        the order that ends the job soonest, with the times measured so far.
        Rooms the user placed by hand (`manual`, P2) keep their slot; a batch
        robot keeps the app's order."""
        from .planner import candidate_orders, plan_score

        if q.get("batch"):
            return
        slots = [i for i, it in enumerate(q["items"])
                 if it["state"] == "queued" and not it.get("manual") and not it.get("type")]
        if len(slots) < 2:
            return
        key = tuple((it["id"], it["state"]) for it in self.items())
        keys = self.__dict__.setdefault("_replan_keys", {})
        if keys.get(q["duid"]) == key:
            return
        keys[q["duid"]] = key
        pool = [q["items"][i] for i in slots]
        original = list(q["items"])
        others = {d: self._robot_model(d, oq) for d, oq in self.queues.items() if oq is not q}

        def apply(order: list[dict[str, Any]]) -> None:
            items = list(original)
            for i, it in zip(slots, order):
                items[i] = it
            q["items"] = items

        best, best_order = None, pool
        for n, order in enumerate(candidate_orders(pool)):
            if n >= 2000:
                break
            apply(order)
            sc = plan_score({**others, q["duid"]: self._robot_model(q["duid"], q)})
            if best is None or sc < best:
                best, best_order = sc, order
        apply(best_order)
        if [it["id"] for it in best_order] != [it["id"] for it in pool]:
            keys[q["duid"]] = tuple((it["id"], it["state"]) for it in self.items())
            _LOGGER.info("AnyVac job %s: %s new order %s", self.job_id, q["vacuum"],
                         [it.get("room") or it.get("rooms") for it in best_order])
            self._save()

    def _gate_eta_min(self, it: dict[str, Any]) -> float | None:
        """Minutes until the dry pass of `it`'s room(s) is expected to end —
        the same timing model as the plan and `job_progress`."""
        from .planner import simulate_queues  # local, as in the coordinator

        robots = {duid: self._robot_model(duid, q) for duid, q in self.queues.items()}
        times = simulate_queues(robots)
        rooms = set(it.get("rooms") or [])
        ends = [
            times[o["id"]][1]
            for o in self.items()
            if o.get("kind") == "dry" and o["state"] not in FINAL and rooms & set(o.get("rooms") or []) and o["id"] in times
        ]
        return max(ends) if ends else None

    def _maybe_prewash(self, q: dict[str, Any], dd: dict[str, Any]) -> None:
        """Wash the mop while the wet robot waits for its next room, timed to be
        done when the room is ready. Only when the robot sits in the dock, the
        dock washes (a wash mode is known), the mop is not clean already, and
        the room is expected within `PREWASH_LEAD_MIN`."""
        nxt = next((it for it in q["items"] if it["state"] == "queued"), None)
        if nxt is None or nxt.get("kind") != "wet" or nxt.get("type") or q.get("batch") or q.get("prewash_for") == nxt["id"]:
            return
        wash = q.get("wash") or {}
        if not wash.get("mode"):
            return
        if wash.get("washed_at") and not wash.get("mop_min_since_wash"):
            return  # washed in this job and has not mopped since
        if dd.get("mop_dirty") is False:
            return  # the dock washed it after its last mopping
        state = dd.get("status_state")
        if not self._docked(dd) or state in WASH_STATES or state == "error":
            return
        eta = self._gate_eta_min(nxt)
        # As long as this robot's wash takes, plus half a minute (field
        # 2026-11-27: the S8 pre-wash took 5.2 min, the 4 min lead left it
        # washing 2.6 min after the Bathroom was ready).
        learned = (dd.get("wash_min") or {}).get("dock")
        lead = float(learned) + 0.5 if isinstance(learned, (int, float)) else PREWASH_LEAD_MIN
        if eta is None or eta > lead:
            if eta is not None:
                self._schedule(f"prewash-{q['duid']}", max(30.0, (eta - lead) * 60))
            return
        q["prewash_for"] = nxt["id"]
        self._launch(q["duid"], "other", self._prewash(q, nxt, eta))

    async def _prewash(self, q: dict[str, Any], nxt: dict[str, Any], eta: float) -> None:
        try:
            await self.hass.services.async_call(
                "vacuum", "send_command",
                {"entity_id": q["vacuum"], "command": "app_start_wash"},
                blocking=True, context=self.context,
            )
        except Exception as err:  # noqa: BLE001 - a missed wash only costs the old ~3 min
            _LOGGER.warning("AnyVac job %s: pre-wash for %s failed: %s", self.job_id, q["vacuum"], err)
            return
        q["phase"] = "washing"
        _LOGGER.info("AnyVac job %s: %s washes its mop now, %s ready in ~%.1f min",
                     self.job_id, q["vacuum"], nxt.get("rooms"), eta)
        self._save()

    # -- reports ---------------------------------------------------------------------------

    def _report_vacuum(self, q: dict[str, Any]) -> None:
        """`anyvac_run_finished` once per vacuum, after its last item (docs/52 R6)."""
        if q.get("reported") or not any(it["state"] != "removed" for it in q["items"]):
            q["reported"] = True
            return
        q["reported"] = True
        now = dt_util.utcnow()
        started = _parse(q.get("first_sent_at"))
        rooms: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        kinds: set[str] = set()
        zones: list[dict[str, Any]] = []
        for it in q["items"]:
            if it.get("type") == "wait":
                continue
            if it["state"] == "done" and it.get("type") == "zone":
                kinds.add(it["kind"])
                zones.append({"zones": list(it.get("zones") or []), "kind": it["kind"]})
                continue
            if it["state"] == "done":
                kinds.add(it["kind"])
                for r in it.get("result") or []:
                    rooms.append({
                        "room": r.get("room"), "kind": it["kind"],
                        "active_min": r.get("active_min"),
                        "completion": r.get(it["kind"]),
                        "passes": r.get("passes"),
                    })
            elif it["state"] == "blocked":
                for room in it.get("rooms") or []:
                    blocked.append({"room": room, "kind": it["kind"], "reason": it.get("reason")})
        payload = {
            # Same keys as the coordinator's own `run_finished` (a clean
            # started outside AnyVac), so one automation serves both.
            "vacuum": self._device_name(q["duid"]) or q["vacuum"],
            "entity_id": q["vacuum"],
            "duid": q["duid"],
            "job_id": self.job_id,
            "kind": "both" if len(kinds) == 2 else (next(iter(kinds)) if kinds else None),
            "started_at": q.get("first_sent_at"),
            "finished_at": _iso(now),
            "duration_min": round((now - started).total_seconds() / 60) if started else None,
            "battery_used": self._battery_used(q),
            "rooms": sorted({r["room"] for r in rooms if r.get("room")}),
            "rooms_result": rooms,
            "blocked": blocked,
            "clean_type": "both" if len(kinds) == 2 else (next(iter(kinds)) if kinds else None),
            "kinds": sorted(kinds),
            # docs/54 B6: saved zones the robot cleaned in the job.
            "zones": zones,
        }
        self.hass.bus.async_fire(f"{DOMAIN}_run_finished", payload)

    def _maybe_finish(self) -> None:
        if self._closed:
            return
        # A robot whose room was blocked as "command not accepted" but which is
        # cleaning anyway may well be doing that room: wait for its task to end
        # (`_adopt_finished`) instead of closing the job under it.
        unsure = [
            q for q in self.queues.values()
            if any(it["state"] == "blocked" and it.get("reason") == "command not accepted" for it in q["items"])
            and self._device(q["duid"]).get("status_state") in ACTIVE_STATES
        ]
        if unsure:
            self._schedule("finish-wait", 60)
            return
        if not all(it["state"] in FINAL for it in self.items()) or any(q.get("pausing") for q in self.queues.values()):
            return
        # docs/58 (1.84.0): rooms a rule holds may still come — wait for it.
        left = self._rule_wait_left()
        if left > 0:
            self._schedule("rule-wait", left + 1)
            return
        self._close_reported()

    def _rule_pending(self, it: dict[str, Any]) -> bool:
        """Held by a room rule that may still let go (docs/58)."""
        return (it["state"] == "blocked" and it.get("reason") == "rule"
                and it.get("rule_resume", True) and self._rule_wait_left() > 0)

    def _rule_wait_left(self) -> float:
        """Seconds the job still waits for rooms held by a rule: RULE_WAIT
        after everything else ended; 0 without such a room."""
        held = [it for it in self.items() if it["state"] == "blocked" and it.get("reason") == "rule" and it.get("rule_resume", True)]
        if not held:
            return 0.0
        if any(it["state"] not in FINAL for it in self.items()):
            return RULE_WAIT.total_seconds()
        ends = [d for it in self.items() if (d := _parse(it.get("done_at")))]
        last = max(ends, default=self.started_at)
        return max(0.0, (last + RULE_WAIT - dt_util.utcnow()).total_seconds())

    def _close_reported(self) -> None:
        """The job is over: one report per vacuum, one for the job, tear down."""
        for q in self.queues.values():
            self._report_vacuum(q)
        if not self._finished_reported:
            self._finished_reported = True
            now = dt_util.utcnow()
            self.hass.bus.async_fire(f"{DOMAIN}_job_finished", {
                "job_id": self.job_id,
                "started_at": _iso(self.started_at),
                "finished_at": _iso(now),
                "duration_min": round((now - self.started_at).total_seconds() / 60),
                "vacuums": [q["vacuum"] for q in self.queues.values()],
                # docs/54 B4: % each robot spent in the job.
                "battery_used": {
                    q["vacuum"]: self._battery_used(q)
                    for q in self.queues.values() if q.get("first_sent_at")
                },
                "rooms_done": sorted({r for it in self.items() if it["state"] == "done" for r in it.get("rooms") or []}),
                "blocked": [
                    {"room": r, "kind": it["kind"], "vacuum": it.get("vacuum"), "reason": it.get("reason")}
                    for it in self.items() if it["state"] == "blocked" for r in it.get("rooms") or []
                ],
                "warnings": list(self.warnings),
            })
        self.finish()

    # -- edits (anyvac.edit_job, docs/52 §3.4) ------------------------------------------------

    def remove_room(self, room: str, kind: str | None = None) -> list[str]:
        """Take a room out of the job. A queued item just leaves the queue; the
        item a robot is cleaning ends with a pause and the next item."""
        changed: list[str] = []
        for q in self.queues.values():
            for it in q["items"]:
                if room not in (it.get("rooms") or []) or (kind and it.get("kind") != kind):
                    continue
                if it["state"] == "blocked":
                    # docs/55: a failed dry pass the user gives up on.
                    it["state"] = "removed"
                    changed.append(it["id"])
                elif it["state"] == "queued":
                    if it.get("batch") and len(it["rooms"]) > 1:
                        pairs = [(r, s) for r, s in zip(it["rooms"], it["segments"]) if r != room]
                        it["rooms"] = [r for r, _ in pairs]
                        it["segments"] = [s for _, s in pairs]
                    else:
                        it["state"] = "removed"
                    changed.append(it["id"])
                elif it["state"] in ("sent", "active"):
                    if it.get("batch") and len(it["rooms"]) > 1:
                        raise ValueError(f"{q['vacuum']} runs {room} in a batch it already started")
                    self._interrupt(q, it)
                    it["state"] = "removed"
                    it["done_at"] = _iso(dt_util.utcnow())
                    changed.append(it["id"])
        if kind == "dry":
            # Vacuuming skipped on purpose: the mop may go (docs/55).
            changed += self._requeue_held_wet(room)
        self._after_edit()
        return changed

    def _interrupt(self, q: dict[str, Any], it: dict[str, Any]) -> None:
        """The room `it` a robot was sent to is taken from it (the caller sets
        its new state). Only settings out yet: `_send_room` stops by itself.
        Otherwise the robot is paused and then gets its next item."""
        busy = self._busy.get(q["duid"]) or {}
        if it["state"] == "sent" and busy.get("phase") == "settings" and busy.get("item") == it["id"]:
            q["phase"] = "idle"
            return
        if it["state"] == "active" and it.get("kind") == "wet":
            q["last_kind"] = "wet"  # the mop is used: its wash rules apply
        q["pausing"] = {"at": _iso(dt_util.utcnow())}
        q["phase"] = "pausing"
        for coord in _coordinators(self.hass):
            coord.discard_task(q["duid"])
            coord.set_task_item(q["duid"], None)
        self.hass.async_create_task(self._pause(q))

    async def _pause(self, q: dict[str, Any]) -> None:
        await self._call_vacuum(q, "pause")
        if not self._closed:
            self._schedule(f"pause-{q['duid']}", PAUSE_SETTLE_S)

    def _continue_after_pause(self, q: dict[str, Any], dd: dict[str, Any], now: datetime) -> None:
        pausing = q.get("pausing") or {}
        since = _parse(pausing.get("at")) or now
        state = dd.get("status_state")
        if state not in ("paused", "idle", "charging", "charging_complete"):
            if (now - since).total_seconds() < 30:
                return
            if state in ACTIVE_STATES and int(pausing.get("tries") or 0) < 2:
                # The pause came before the robot took the room: once more.
                q["pausing"] = {"at": _iso(now), "tries": int(pausing.get("tries") or 0) + 1}
                self.hass.async_create_task(self._pause(q))
                return
        q.pop("pausing", None)
        nxt = self._next_ready(q)
        # The next item gets the same checks as any other (docs/58 A12): a wait
        # is not a room to send, a used mop is washed first, a low battery
        # charges first. Until 1.83 the item was sent whatever it was.
        wait = None
        if nxt is not None and nxt.get("type") != "wait":
            wait = self._wait_reason(q, nxt, dd)
            if wait is None:
                self._send(q, nxt)  # a paused robot takes a new task (docs/52 §2.2)
                return
        q["phase"] = wait or "returning"
        if q["duid"] not in self._busy and state not in DOCKED_STATES:
            self._send_home(q)

    # -- waits and zones (docs/54 B6) ---------------------------------------------------

    def _start_wait(self, q: dict[str, Any], it: dict[str, Any], now: datetime) -> None:
        """The robot is free and its next item is a wait: it stays in (or
        drives to) the dock and charges — nothing is sent."""
        it["state"] = "active"
        it["accepted_at"] = _iso(now)
        minutes = it.get("wait_min")
        if isinstance(minutes, (int, float)) and minutes > 0:
            it["wait_until"] = _iso(now + timedelta(minutes=float(minutes)))
        q["phase"] = "waiting"
        for coord in _coordinators(self.hass):
            coord.set_task_item(q["duid"], None)
        _LOGGER.info("AnyVac job %s: %s waits (%s)", self.job_id, q["vacuum"],
                     ", ".join(x for x in (f"{minutes} min" if minutes else "", self._until_text(it)) if x))
        self._save()
        if self._check_wait(q, it, now):
            self._schedule(f"wait-{q['duid']}", 0.5)

    @staticmethod
    def _until_text(it: dict[str, Any]) -> str:
        until = it.get("until") or {}
        return f"until {until.get('entity_id')} = {until.get('state')}" if until.get("entity_id") else ""

    def _check_wait(self, q: dict[str, Any], it: dict[str, Any], now: datetime) -> bool:
        """End an active wait when its minutes are up or its entity reached the
        state; True once it ended."""
        reason = None
        end = _parse(it.get("wait_until"))
        if end is not None and now >= end:
            reason = "time"
        until = it.get("until") or {}
        if reason is None and until.get("entity_id"):
            st = self.hass.states.get(until["entity_id"])
            if st is not None and str(st.state) == str(until.get("state")):
                reason = "entity"
        if reason is None:
            delay = (end - now).total_seconds() + 0.5 if end is not None else None
            if until.get("entity_id"):
                delay = WAIT_RECHECK_S if delay is None else min(delay, WAIT_RECHECK_S)
            if delay is not None:
                self._schedule(f"wait-{q['duid']}", max(1.0, delay))
            return False
        self._end_wait_item(q, it, reason)
        return True

    def _end_wait_item(self, q: dict[str, Any], it: dict[str, Any], reason: str) -> None:
        it["state"] = "done"
        it["done_at"] = _iso(dt_util.utcnow())
        it["ended_by"] = reason
        q["phase"] = "idle"
        self._timers.pop(f"wait-{q['duid']}", lambda: None)()
        _LOGGER.info("AnyVac job %s: %s ends its wait (%s)", self.job_id, q["vacuum"], reason)
        self._save()

    def _watch_waits(self) -> None:
        """Follow the entities of the active waits, so a wait ends the moment
        its entity changes (WAIT_RECHECK_S is only the fallback)."""
        ents = frozenset(
            str(it["until"]["entity_id"])
            for it in self.items()
            if it.get("type") == "wait" and it["state"] == "active" and (it.get("until") or {}).get("entity_id")
        )
        if ents == self._wait_ents:
            return
        if self._wait_unsub is not None:
            self._wait_unsub()
            self._wait_unsub = None
        self._wait_ents = ents
        if ents:
            @callback
            def _changed(_event: Any) -> None:
                if not self._closed:
                    self.hass.async_create_task(self._locked_step())

            self._wait_unsub = async_track_state_change_event(self.hass, list(ents), _changed)

    def add_wait(
        self, duid: str, minutes: float | None = None, until: dict[str, Any] | None = None,
        index: int | None = None,
    ) -> str:
        """Put a wait into a vacuum's queue (before its `index`-th waiting item,
        default at the end)."""
        q = self.queues.get(duid)
        if q is None:
            raise ValueError(f"{duid} has nothing in the running job to wait between")
        if q.get("batch"):
            raise ValueError(f"{q['vacuum']} runs its rooms as one batch — there is no gap for a wait")
        if not minutes and not (until or {}).get("entity_id"):
            raise ValueError("a wait needs minutes or an entity and its state")
        it = {
            "type": "wait", "duid": duid, "vacuum": q["vacuum"], "kind": "wait",
            "room": None, "rooms": [], "segments": [], "manual": True,
            "wait_min": float(minutes) if minutes else None,
            "until": {"entity_id": str(until["entity_id"]), "state": str(until.get("state"))} if (until or {}).get("entity_id") else None,
            "est_min": float(minutes) if minutes else 0.0,
            "est_err": 0.0,
        }
        new = self._add_item(it, index=index)
        self._after_edit()
        return new["id"]

    def add_zone(self, item: dict[str, Any], index: int | None = None, wash: dict[str, Any] | None = None) -> str:
        """A zone item (`services._zone_item`) into its vacuum's queue."""
        q = self.queues.get(item["duid"])
        if q is not None and q["batch"] and any(x["state"] in ("sent", "active") for x in q["items"]):
            raise ValueError(f"{q['vacuum']} runs a batch it already started")
        new = self._add_item(dict(item, manual=True), wash=wash, index=index)
        self._after_edit()
        return new["id"]

    def end_wait(self, item_id: str) -> bool:
        """Finish a wait now (the card's Continue): a waiting one ends, a queued
        one is dropped."""
        for q in self.queues.values():
            for it in q["items"]:
                if it["id"] != item_id or it.get("type") != "wait":
                    continue
                if it["state"] == "active":
                    self._end_wait_item(q, it, "user")
                elif it["state"] == "queued":
                    it["state"] = "removed"
                else:
                    return False
                self._after_edit()
                return True
        return False

    def remove_items(self, ids: list[str]) -> list[str]:
        """Take items out by id: a queued item of any type, or a running wait.
        A room under way goes through `remove_room` (it needs the pause)."""
        removed: list[str] = []
        for q in self.queues.values():
            for it in q["items"]:
                if it["id"] not in ids:
                    continue
                if it["state"] in ("queued", "blocked"):
                    was_blocked = it["state"] == "blocked"
                    it["state"] = "removed"
                    removed.append(it["id"])
                    if was_blocked and it.get("kind") == "dry":
                        for room in it.get("rooms") or []:
                            removed += self._requeue_held_wet(room)
                elif it.get("type") == "wait" and it["state"] == "active":
                    self._end_wait_item(q, it, "user")
                    removed.append(it["id"])
                elif it["state"] in ("sent", "active") and it.get("rooms"):
                    removed += self.remove_room(it["rooms"][0], it.get("kind"))
                elif it["state"] in ("sent", "active"):
                    raise ValueError(f"{q['vacuum']} cleans the zone already — cancel the job or let it finish")
        if removed:
            self._after_edit()
        return removed

    # -- room rules (docs/54 B1) -------------------------------------------------------

    def _rules(self) -> dict[str, list[dict[str, Any]]]:
        for coord in _coordinators(self.hass):
            fn = getattr(coord, "room_rules", None)
            if callable(fn):
                return fn()
        return {}

    def _watch_rules(self) -> None:
        """Follow the entities of the rules of the job's rooms (still to come,
        or held by a rule that may let go)."""
        rules = self._rules()
        rooms = {
            r for it in self.items()
            if it["state"] not in FINAL or it.get("reason") == "rule"
            for r in it.get("rooms") or []
        }
        ents = frozenset(rule["entity_id"] for room in rooms for rule in rules.get(room) or [])
        if ents == self._rule_ents:
            return
        if self._rule_unsub is not None:
            self._rule_unsub()
            self._rule_unsub = None
        self._rule_ents = ents
        if ents:
            @callback
            def _changed(event: Any) -> None:
                if not self._closed:
                    self.hass.async_create_task(self._on_rule_change(str(event.data.get("entity_id"))))

            self._rule_unsub = async_track_state_change_event(self.hass, list(ents), _changed)

    async def _on_rule_change(self, entity_id: str) -> None:
        async with self._lock:
            if self._closed:
                return
            if self.apply_rules():
                self._save()
            await self._step()

    def _holding_rule(self, rules: list[dict[str, Any]]) -> tuple[dict[str, Any], str] | None:
        """The rule that keeps robots out of a room now, and how: ``match``, or
        ``unknown`` — its entity is unavailable, so nobody can say the room is
        free (docs/58 A9, the user's decision 2026-12-24: hold)."""
        def state_of(entity_id: str) -> Any:
            st = self.hass.states.get(entity_id)
            return None if st is None else st.state

        found = [(r, how) for r in rules if (how := rulesmod.holds(r, state_of))]
        return next((x for x in found if x[1] == "match"), found[0] if found else None)

    def rules_changed(self) -> None:
        """A rule was set or removed while the job runs."""
        if self.apply_rules():
            self._after_edit()
        else:
            self._watch_rules()

    def apply_rules(self) -> bool:
        """A rule took hold: its room's waiting items are held (reason `rule`),
        with `stop` also the one under way (only on a real match — a sensor
        dropping out never stops a robot in the room). Items go back to the
        queue once NO rule of the room holds it any more (docs/58 A10, A11) and
        the rule that held them had `resume` (or was only unavailable, or is
        gone). One `anyvac_room_rule` event per room and change. True when
        anything changed."""
        rules = self._rules()
        events: dict[tuple[str, str, bool], dict[str, Any]] = {}
        now = dt_util.utcnow()
        for q in self.queues.values():
            for it in q["items"]:
                rooms = it.get("rooms") or []
                if len(rooms) != 1 or it.get("ignore_rules"):
                    continue  # a batch of several rooms runs as one command
                room = rooms[0]
                own = rules.get(room) or []
                hold = self._holding_rule(own)

                def note(rule: dict[str, Any], active: bool, item_id: str = it["id"], room: str = room) -> None:
                    ev = events.setdefault((room, rule["entity_id"], active), {"rule": rule, "items": []})
                    ev["items"].append(item_id)

                if hold is not None:
                    rule, how = hold
                    if it["state"] == "queued":
                        self._hold_by_rule(it, rule, how, now)
                        note(rule, True)
                    elif it["state"] in ("sent", "active") and rule["action"] == "stop" and how == "match":
                        self._interrupt(q, it)
                        self._hold_by_rule(it, rule, how, now)
                        note(rule, True)
                    elif it["state"] == "blocked" and it.get("reason") == "rule":
                        # Still held, maybe by another rule than before.
                        self._name_rule(it, rule, how)
                elif it["state"] == "blocked" and it.get("reason") == "rule":
                    ent = it.get("rule_entity")
                    old = next((r for r in own if r["entity_id"] == ent), None)
                    if old is not None and not it.get("rule_resume", True):
                        continue
                    it["state"] = "queued"
                    for k in ("reason", "rule_entity", "rule_resume", "rule_unknown", "done_at", "sent_at",
                              "accepted_at", "sent_from_dock", "baseline", "overrun_at", "overrun_est"):
                        it.pop(k, None)
                    it["attempts"] = 0
                    q["reported"] = False
                    note(old or {"entity_id": ent, "state": None, "action": "skip"}, False)
        changed = False
        for (room, ent, active), ev in events.items():
            if not ev["items"]:
                continue
            changed = True
            _LOGGER.info("AnyVac job %s: rule %s=%s %s %s (%s)", self.job_id, ent, ev["rule"]["state"],
                         "holds" if active else "lets go of", room, ev["items"])
            self.hass.bus.async_fire(f"{DOMAIN}_room_rule", {
                "job_id": self.job_id, "room": room, "entity_id": ent, "state": ev["rule"]["state"],
                "action": ev["rule"]["action"], "active": active, "items": ev["items"],
            })
        return changed

    @staticmethod
    def _name_rule(it: dict[str, Any], rule: dict[str, Any], how: str) -> None:
        it["rule_entity"] = rule["entity_id"]
        # An unavailable entity is no verdict: the room comes back with it.
        it["rule_resume"] = bool(rule.get("resume", True)) or how == "unknown"
        it["rule_unknown"] = how == "unknown"

    @classmethod
    def _hold_by_rule(cls, it: dict[str, Any], rule: dict[str, Any], how: str, now: datetime) -> None:
        it["state"] = "blocked"
        it["reason"] = "rule"
        it["done_at"] = _iso(now)
        cls._name_rule(it, rule, how)

    def add_items(self, items: list[dict[str, Any]], wash: dict[str, dict[str, Any]] | None = None) -> list[str]:
        """New rooms for the running job. An item for a room+kind the job
        already has (queued or running) is skipped."""
        have = {(r, it["kind"]) for it in self.items() if it["state"] not in ("removed", "blocked") for r in it.get("rooms") or []}
        added: list[str] = []
        for it in items:
            if all((r, it["kind"]) in have for r in it.get("rooms") or []):
                continue
            q = self.queues.get(it["duid"])
            if q is not None and q["batch"] and any(x["state"] in ("sent", "active") for x in q["items"]):
                raise ValueError(f"{q['vacuum']} runs a batch it already started")
            # docs/58 A14: a room that ended blocked and is added again starts
            # over — the old row goes, the new one is what runs.
            for old in self.items():
                if (old["state"] == "blocked" and old.get("kind") == it["kind"]
                        and set(old.get("rooms") or []) <= set(it.get("rooms") or []) and old.get("rooms")):
                    old["state"] = "removed"
            new = self._add_item(dict(it), wash=(wash or {}).get(it["duid"]))
            added.append(new["id"])
            if it["kind"] == "dry":
                for room in it.get("rooms") or []:
                    self.dry_rooms_done.discard(room)
                    self._requeue_held_wet(room)
        self._after_edit()
        return added

    def retry(self, room: str, kind: str | None = None) -> list[str]:
        """A blocked room goes back into its queue where it was (the card's
        Retry, docs/52 §5 item 3) — e.g. after the user filled the tank."""
        changed: list[str] = []
        # docs/55: Retry on a mop held by a failed dry pass retries that dry
        # pass too — vacuum first, then mop.
        held = any(
            ((it["state"] == "blocked" and it.get("reason") == "dry pass failed")
             or (it["state"] == "queued" and it.get("held") == "dry_failed"))
            and room in (it.get("rooms") or [])
            for it in self.items()
        ) if kind == "wet" else False
        for q in self.queues.values():
            for it in q["items"]:
                match_kind = not kind or it.get("kind") == kind or (held and it.get("kind") == "dry")
                if it["state"] == "blocked" and room in (it.get("rooms") or []) and match_kind:
                    it["state"] = "queued"
                    it.pop("reason", None)
                    it.pop("done_at", None)
                    for k in ("sent_at", "accepted_at", "sent_from_dock", "baseline", "overrun_at", "overrun_est"):
                        it.pop(k, None)
                    it["attempts"] = 0
                    it.pop("error", None)
                    changed.append(it["id"])
        if kind == "dry" or held:
            # The mop waits for the vacuum again (docs/55).
            changed += self._requeue_held_wet(room)
        if changed:
            self._after_edit()
        return changed

    def _requeue_held_wet(self, room: str) -> list[str]:
        """Wet items held by a failed dry pass in `room` are plain queued items
        again: the dry pass is retried, done after all, or the user removed it
        (docs/55). Blocked "dry pass failed" = a job saved by 1.77–1.79."""
        out: list[str] = []
        for q in self.queues.values():
            for it in q["items"]:
                if room not in (it.get("rooms") or []):
                    continue
                if it["state"] == "blocked" and it.get("reason") == "dry pass failed":
                    it["state"] = "queued"
                    it.pop("reason", None)
                    it.pop("done_at", None)
                    out.append(it["id"])
                elif it["state"] == "queued" and it.pop("held", None):
                    out.append(it["id"])
        return out

    def move(self, room: str, kind: str, index: int) -> bool:
        """Manual order (docs/53 P2): the planner never moves it back."""
        for q in self.queues.values():
            for it in q["items"]:
                if it["state"] == "queued" and it.get("kind") == kind and room in (it.get("rooms") or []):
                    q["items"].remove(it)
                    it["manual"] = True
                    queued = [x for x in q["items"] if x["state"] == "queued"]
                    if index >= len(queued):
                        q["items"].append(it)
                    else:
                        q["items"].insert(q["items"].index(queued[max(index, 0)]), it)
                    self._after_edit()
                    return True
        return False

    def reassign(self, room: str, kind: str, item: dict[str, Any]) -> None:
        """Hand a room's pass to another robot (`item` is built for it)."""
        self.remove_room(room, kind)
        it = dict(item)
        it["manual"] = True
        self._add_item(it)
        self._after_edit()

    def _after_edit(self) -> None:
        self._watch_settings()
        for duid, rooms in self._scope().items():
            for coord in _coordinators(self.hass):
                coord.set_job_rooms(duid, rooms, keep_id=True)
        for q in self.queues.values():
            if any(it["state"] not in FINAL for it in q["items"]):
                q["reported"] = False
        self._save()
        self._publish()
        self.hass.async_create_task(self._locked_step())

    # -- state for the card / persistence -------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "started_at": _iso(self.started_at),
            "mode": self.mode,
            "settings": self.settings,
            "vacuums": self.vacuums,
            "user_id": getattr(self.context, "user_id", None),
            "queues": self.queues,
            "dry_rooms_done": sorted(self.dry_rooms_done),
            "warnings": list(self.warnings),
        }

    def _signature(self) -> Any:
        return (
            tuple(
                (it["id"], it["state"], it.get("reason"), tuple(it.get("rooms") or ()), it.get("manual"),
                 it.get("overrun_at"))
                for it in self.items()
            ),
            tuple((d, q.get("phase"), (q.get("wash") or {}).get("mop_min_since_wash")) for d, q in self.queues.items()),
            tuple(self.warnings),
        )

    def _publish(self, force: bool = False) -> None:
        sig = self._signature()
        if not force and sig == self._published:
            return
        self._published = sig
        state = {
            "job_id": self.job_id,
            "started_at": self.started_at,
            "mode": self.mode,
            "queues": self.queues,
            "warnings": list(self.warnings),
        }
        self._publishing = True
        try:
            for coord in _coordinators(self.hass):
                setter = getattr(coord, "set_job_state", None)
                if setter is not None:
                    setter(state)
        finally:
            self._publishing = False

    def _save(self) -> None:
        for coord in _coordinators(self.hass):
            save = getattr(coord, "save_job", None)
            if save is not None:
                save(self.snapshot())

    @classmethod
    def from_snapshot(cls, hass: HomeAssistant, snap: dict[str, Any]) -> JobRunner | None:
        started = _parse(snap.get("started_at"))
        if started is None or dt_util.utcnow() - started > JOB_MAX_AGE:
            return None
        user_id = snap.get("user_id")
        runner = cls(
            hass, [], mode=snap.get("mode") or "dry", settings=snap.get("settings"),
            context=Context(user_id=user_id) if user_id else None,
            job_id=snap.get("job_id"), started_at=started, vacuums=snap.get("vacuums"),
        )
        runner.queues = {str(k): v for k, v in (snap.get("queues") or {}).items()}
        runner.dry_rooms_done = set(snap.get("dry_rooms_done") or [])
        runner.warnings = list(snap.get("warnings") or [])
        runner.started_vacuums = {q["vacuum"] for q in runner.queues.values() if q.get("first_sent_at")}
        return runner

    def _reconcile(self) -> None:
        """After a restart (docs/52 §9.5): match what each robot does now with
        the item we had sent it."""
        now = dt_util.utcnow()
        for duid, q in self.queues.items():
            q.pop("pausing", None)
            it = self._current(q)
            if it is None or it.get("type") == "wait":
                continue  # a wait goes on by its clock / entity (docs/54 B6)
            q["restoring"] = _iso(now)
            self._reconcile_robot(q, self._device(duid), now)
        self._save()

    def _reconcile_robot(self, q: dict[str, Any], dd: dict[str, Any], now: datetime) -> bool:
        """One robot after a restart; False while its data is not there yet
        (docs/58 A13: the Roborock integration may start after AnyVac)."""
        duid = q["duid"]
        it = self._current(q)
        state = dd.get("status_state")
        if it is not None and state is None:
            since = _parse(q.get("restoring")) or now
            if now - since < OFFLINE_WAIT:
                self._schedule(f"restore-{duid}", ACCEPT_CHECK_S)
                return False
            q.pop("restoring", None)
            self._block(q, it, "offline")
            return True
        q.pop("restoring", None)
        if it is None:
            return True
        targets = set(dd.get("target_segments") or [])
        if state == "error":
            it["state"], it["reason"] = "blocked", "error"
            it["done_at"] = _iso(now)
        elif dd.get("in_cleaning") and state in ACTIVE_STATES | WASH_STATES:
            if it.get("type") == "zone" or not targets or targets == set(it["segments"]):
                it["state"] = "active"
                it.setdefault("accepted_at", it.get("sent_at") or _iso(now))
                for coord in _coordinators(self.hass):
                    coord.set_task_item(duid, set(it.get("rooms") or []), int(it.get("repeat") or 1))
                # The restart may have cut the send-again-and-check after the
                # robot took the room (field 2026-11-27: S7 took the Bedroom at
                # 10:23:23, HA restarted at 10:24, and S7 vacuumed it with the
                # mop down and water on — its firmware had reset the settings
                # when the Kitchen task closed). Apply them once more and
                # check; a change the user made on the robot was already
                # taken into the item's settings, so it is what gets applied.
                it.pop("baseline", None)
                self.hass.async_create_task(self._reapply_and_verify(duid, it))
            else:
                self._warn(f"{q['vacuum']} cleans something else than the job sent; the job stopped")
                for x in q["items"]:
                    if x["state"] not in FINAL:
                        x["state"], x["reason"] = "blocked", "robot runs another clean"
                        x["done_at"] = _iso(now)
        else:
            # Not finished as far as we know: again rather than skipped.
            it["state"] = "queued"
            it["attempts"] = 0
            q["items"].remove(it)
            q["items"].insert(0, it)
        self._save()
        return True

    # -- teardown ------------------------------------------------------------------------------

    def finish(self, keep_saved: bool = False) -> None:
        """Stop listening and deregister (idempotent). ``keep_saved`` (unload)
        leaves the saved job for the next start to resume."""
        if self._closed and self not in _active_jobs(self.hass):
            return
        self._closed = True
        if self._guard_unsub is not None:
            self._guard_unsub()
            self._guard_unsub = None
        if self._wait_unsub is not None:
            self._wait_unsub()
            self._wait_unsub = None
        if self._rule_unsub is not None:
            self._rule_unsub()
            self._rule_unsub = None
        for unsub in self._unsub:
            try:
                unsub()
            except Exception:  # noqa: BLE001
                pass
        self._unsub = []
        for cancel in self._timers.values():
            cancel()
        self._timers = {}
        for duid in self.queues:
            for coord in _coordinators(self.hass):
                coord.set_job_rooms(duid, None)
        for coord in _coordinators(self.hass):
            setter = getattr(coord, "set_job_state", None)
            if setter is not None:
                setter(None)
            if not keep_saved:
                save = getattr(coord, "save_job", None)
                if save is not None:
                    save(None)
        jobs = _active_jobs(self.hass)
        if self in jobs:
            jobs.remove(self)
