"""Robot errors as an event with the room, and optional notifications (1.82.0).

docs/57 §11.3 (field 2026-12-17): a home automation told "S6 got stuck in the
kitchen" while S6 sat in the living room — it took the room from the HA area of
the vacuum's DEVICE (S6 Kitchen), not from where the robot was. AnyVac knows
where the robot is (the map), so it publishes the error with that room:

* event `anyvac_robot_error` {vacuum, name, duid, code, text, room,
  task_rooms, at} — once per new error, after it has held for `settle_s`
  (default 30 s: the dock's 1–2 s `charging_error` blips stay out);
* optional notification from the integration (off by default): a
  `notify.*` service, or a persistent notification that goes away once the
  error clears. Inspired by Tasshack/dreame-vacuum (docs/57 §7).

The robot's error code is read on every Roborock status push, and on every
AnyVac poll as a fallback. The first value seen after a start is taken as it
is: an error that was already there does not notify again after a restart.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

EVENT_ROBOT_ERROR = f"{DOMAIN}_robot_error"

# Readable words for the error codes (`RoborockErrorCode` names) — English and
# Czech. An unknown code reads as its words ("fan error").
ERROR_TEXT: dict[str, tuple[str, str]] = {
    "lidar_blocked": ("lidar is blocked", "lidar je zakrytý"),
    "bumper_stuck": ("bumper is stuck", "nárazník se zasekl"),
    "wheels_suspended": ("wheels are off the floor", "kola visí ve vzduchu"),
    "cliff_sensor_error": ("cliff sensor error", "chyba senzoru schodů"),
    "main_brush_jammed": ("main brush is jammed", "hlavní kartáč se zasekl"),
    "side_brush_jammed": ("side brush is jammed", "boční kartáč se zasekl"),
    "wheels_jammed": ("wheels are jammed", "kola se zasekla"),
    "robot_trapped": ("robot is stuck", "robot uvízl"),
    "no_dustbin": ("dustbin is missing", "chybí zásobník na prach"),
    "strainer_error": ("filter is wet or blocked", "filtr je mokrý nebo ucpaný"),
    "compass_error": ("strong magnetic field", "silné magnetické pole"),
    "low_battery": ("battery is low", "slabá baterie"),
    "charging_error": ("charging error", "chyba nabíjení"),
    "battery_error": ("battery error", "chyba baterie"),
    "wall_sensor_dirty": ("wall sensor is dirty", "senzor stěny je špinavý"),
    "robot_tilted": ("robot is tilted", "robot je nakloněný"),
    "side_brush_error": ("side brush error", "chyba bočního kartáče"),
    "fan_error": ("fan error", "chyba ventilátoru"),
    "dock": ("dock has no power", "dok není pod proudem"),
    "optical_flow_sensor_dirt": ("floor sensor is dirty", "senzor podlahy je špinavý"),
    "vertical_bumper_pressed": ("top bumper is pressed", "horní nárazník je zmáčknutý"),
    "dock_locator_error": ("cannot find the dock", "nenachází dok"),
    "return_to_dock_fail": ("could not return to the dock", "nedojel do doku"),
    "nogo_zone_detected": ("in a no-go zone", "stojí v zakázané zóně"),
    "visual_sensor": ("camera error", "chyba kamery"),
    "light_touch": ("wall sensor error", "chyba senzoru stěny"),
    "vibrarise_jammed": ("mop lift is jammed", "zvedání mopu se zaseklo"),
    "robot_on_carpet": ("robot is on a carpet", "robot stojí na koberci"),
    "filter_blocked": ("filter is blocked", "filtr je ucpaný"),
    "invisible_wall_detected": ("at a virtual wall", "u virtuální zdi"),
    "cannot_cross_carpet": ("cannot cross the carpet", "nepřejede koberec"),
    "internal_error": ("internal error", "vnitřní chyba"),
    "clear_water_box_hoare": ("check the clean water tank", "zkontroluj nádrž čisté vody"),
    "dirty_water_box_hoare": ("check the dirty water tank", "zkontroluj nádrž špinavé vody"),
    "clear_water_box_exception": ("clean water tank is empty", "nádrž čisté vody je prázdná"),
    "water_carriage_drop": ("mop is not attached", "mop není nasazený"),
    "temperature_protection": ("too hot or too cold", "přehřátí nebo podchlazení"),
}


def error_text(code: str | None, language: str | None = None) -> str:
    """The error in words, in Czech for a Czech HA, else English."""
    if not code:
        return ""
    words = ERROR_TEXT.get(code)
    if words is None:
        return code.replace("_", " ")
    return words[1] if (language or "").lower().startswith("cs") else words[0]


class RobotErrorWatcher:
    """One per coordinator: watches each robot's error code."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: Any,
        *,
        settle_s: float = 30.0,
        notify: bool = False,
        target: str | None = None,
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.settle_s = max(0.0, float(settle_s))
        self.notify = notify
        self.target = (target or "").strip() or None
        self._seen: dict[str, str | None] = {}
        self._pending: dict[str, Any] = {}
        self._notified: set[str] = set()

    # -- input -----------------------------------------------------------

    @callback
    def on_code(self, duid: str | None, code: str | None) -> None:
        """The robot's current error code (None = no error)."""
        if not duid:
            return
        first = duid not in self._seen
        if not first and self._seen[duid] == code:
            return
        self._seen[duid] = code
        self._cancel(duid)
        if first:
            return  # already there at start: not new
        if code is None:
            self._cleared(duid)
            return
        if self.settle_s <= 0:
            self._fire(duid, code)
            return

        @callback
        def _check(_now: Any) -> None:
            self._pending.pop(duid, None)
            if self._seen.get(duid) == code:
                self._fire(duid, code)

        self._pending[duid] = async_call_later(self.hass, self.settle_s, _check)

    def stop(self) -> None:
        for duid in list(self._pending):
            self._cancel(duid)

    def _cancel(self, duid: str) -> None:
        cancel = self._pending.pop(duid, None)
        if cancel is not None:
            cancel()

    # -- output ----------------------------------------------------------

    def _room(self, duid: str) -> str | None:
        coord = self.coordinator
        room = (getattr(coord, "_confirmed_room", None) or {}).get(duid)
        if room:
            return room
        dev = (getattr(coord, "data", None) or {}).get(duid)
        data = getattr(dev, "data", None) or {}
        return data.get("vacuum_room_name") or None

    def _payload(self, duid: str, code: str) -> dict[str, Any]:
        from .planner import vacuum_entity_for_duid

        coord = self.coordinator
        dev = (getattr(coord, "data", None) or {}).get(duid)
        task = sorted((getattr(coord, "_task_item", None) or {}).get(duid) or ())
        return {
            "vacuum": vacuum_entity_for_duid(self.hass, duid),
            "name": getattr(dev, "name", None) or duid,
            "duid": duid,
            "code": code,
            "text": error_text(code, "en"),
            "room": self._room(duid),
            "task_rooms": task,
            "at": dt_util.utcnow().isoformat(),
        }

    def _fire(self, duid: str, code: str) -> None:
        payload = self._payload(duid, code)
        _LOGGER.info("AnyVac: %s error %s in %s", payload["name"], code, payload["room"] or "an unknown room")
        self.hass.bus.async_fire(EVENT_ROBOT_ERROR, payload)
        if self.notify:
            self.hass.async_create_task(self._send(duid, payload))

    def _message(self, payload: dict[str, Any]) -> tuple[str, str]:
        lang = getattr(getattr(self.hass, "config", None), "language", None)
        cs = (lang or "").lower().startswith("cs")
        text = error_text(payload["code"], lang)
        title = f"{payload['name']} – {'chyba' if cs else 'error'}"
        room = payload.get("room")
        msg = f"{text[:1].upper()}{text[1:]}"
        if room:
            msg += f" ({room})"
        return title, msg

    async def _send(self, duid: str, payload: dict[str, Any]) -> None:
        title, message = self._message(payload)
        try:
            if self.target:
                domain, _, service = self.target.partition(".")
                await self.hass.services.async_call(
                    domain or "notify", service or domain, {"title": title, "message": message}, blocking=False,
                )
            else:
                await self.hass.services.async_call(
                    "persistent_notification", "create",
                    {"title": title, "message": message, "notification_id": f"{DOMAIN}_error_{duid}"},
                    blocking=False,
                )
                self._notified.add(duid)
        except Exception as err:  # noqa: BLE001 - a notification must never break the poll
            _LOGGER.warning("AnyVac: could not send the error notification (%s): %s", self.target or "persistent", err)

    def _cleared(self, duid: str) -> None:
        if duid in self._notified:
            self._notified.discard(duid)
            self.hass.async_create_task(self.hass.services.async_call(
                "persistent_notification", "dismiss",
                {"notification_id": f"{DOMAIN}_error_{duid}"}, blocking=False,
            ))
