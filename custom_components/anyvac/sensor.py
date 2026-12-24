"""AnyVac map sensor — one per discovered Roborock vacuum.

The sensor state is the number of (decimated) path points, which changes as the
robot cleans, so it is a cheap "is this map live" indicator. The real payload is
in the attributes: vacuum_position, charger, calibration_points, path, rooms and
image_dims. Because the ``path`` attribute can be large, exclude this entity from
the recorder (see README).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import DOMAIN, ROBOROCK_DOMAIN
from .coordinator import AnyVacCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up AnyVac sensors, adding new vacuums as they are discovered."""
    coordinator: AnyVacCoordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        new_entities = []
        for duid in coordinator.data or {}:
            if duid not in known:
                known.add(duid)
                new_entities.append(AnyVacMapSensor(coordinator, duid))
        if new_entities:
            async_add_entities(new_entities)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))

    known_rooms: set[str] = set()

    @callback
    def _add_room_sensors() -> None:
        new = []
        for room in coordinator.all_room_names():
            for kind in ("dry", "wet"):
                key = f"{room}|{kind}"
                if key not in known_rooms:
                    known_rooms.add(key)
                    new.append(AnyVacRoomTimeSensor(coordinator, room, kind))
        if new:
            async_add_entities(new)

    _add_room_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_room_sensors))


class AnyVacMapSensor(CoordinatorEntity[AnyVacCoordinator], SensorEntity):
    """Exposes parsed map data for one vacuum as state attributes."""

    _attr_has_entity_name = True
    _attr_name = "AnyVac Map"
    _attr_icon = "mdi:map-marker-path"
    # Keep the large / fast-changing map payload out of the recorder automatically,
    # so the user never has to add a `recorder: exclude` to configuration.yaml.
    _unrecorded_attributes = frozenset(
        {
            "vacuum_position", "charger", "calibration_points", "path", "mop_path", "rooms",
            "image_dims", "cleaned_rooms", "rooms_last_cleaned", "rooms_estimate",
            "rooms_estimate_confidence",
            "vacuum_room", "vacuum_room_name", "in_cleaning", "clean_type", "mop_signal", "duid",
            "path_points", "mop_path_points", "calib_debug", "selected_rooms",
            "rooms_progress", "rooms_coverage", "path_dry", "path_dry_points", "path_wet", "path_wet_points",
            "status_state", "transit", "coverage_debug", "repeat", "target_segments", "vacuuming", "view_layers",
            "debug_map", "schema_version", "vacuum_position_px", "charger_px",
            "path_dry_px", "path_wet_px", "pipeline_ok", "pipeline_error",
            "room_pins", "room_sequence", "dock_status", "floorplan_seats",
            # docs/44 F2 — live job progress for the card's hero bar.
            "job_progress",
            # docs/48 — live extension of the snapshot from the local diff.
            "live", "live_stats",
            # 1.51.6 (plan po auditu, A0) — polls around a clean's end.
            "clean_type_trace",
            # docs/49 — the knob, the verdict's source and the last run's verdict.
            "mode_signal", "clean_type_source", "last_run",
            # Kontrakt v3 (docs/40 §4.2 point 6) — additive, same "large/
            # fast-changing map payload" reasoning as the v2 *_px attributes above.
            "home_frame", "registration", "vacuum_position_home_px", "charger_home_px",
            "path_dry_home_px", "path_wet_home_px",
            # docs/51 §2.5 — reach mask meta (the raster itself is the image entity).
            "reach",
            # docs/52 §5 item 7 — named service points per vacuum.
            "service_points", "saved_zones", "room_rules",
            "travel_min",
            "battery_model", "battery_health",
            "wash_min",
            # 1.66.0 — vacuum role for the planner (roles.py).
            "role", "role_set", "role_effective",
            # 1.67.0 — setting presets (presets.py).
            "presets", "preset_active", "presets_set",
            # 1.78.0 — error recorder (docs/55 §7, DEV).
            "last_incident",
            # 1.83.0 — camera obstacles (docs/57 §12).
            "obstacles", "obstacles_px", "obstacles_home_px",
            # 1.84.0 (docs/58 A22) — change with every map while mopping or
            # belong to the card alone.
            "mop_dirty", "mop_min_since_wash", "water_off", "vacuum_error",
            "map_entity", "battery", "mop_blocked",
        }
    )

    def __init__(self, coordinator: AnyVacCoordinator, duid: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._duid = duid
        self._attr_unique_id = f"{duid}_anyvac_map"
        # Attach to the existing Roborock device so the entity shows up there.
        self._attr_device_info = {
            "identifiers": {(ROBOROCK_DOMAIN, duid)},
        }

    @property
    def _device(self) -> Any:
        return (self.coordinator.data or {}).get(self._duid)

    @property
    def available(self) -> bool:
        """Available only while the vacuum is present in coordinator data."""
        return super().available and self._device is not None

    @property
    def native_value(self) -> int | None:
        """Number of path points currently known (a 'map is live' proxy).

        Reads the RAW count (`path_points`) rather than `len(path)` since 1.1.0:
        the decimated `path` array is only published when the legacy mm option is
        on, and the raw count is the better signal anyway — it keeps ticking up
        through a long clean instead of flattening once decimation caps the
        exposed array at PATH_MAX_POINTS.
        """
        device = self._device
        if device is None:
            return None
        return device.data.get("path_points") or 0

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The actual map payload consumed by the AnyVac card."""
        device = self._device
        if device is None:
            return None
        return {
            **device.data,
            "selected_rooms": self.coordinator.selected_rooms,
            "view_layers": self.coordinator.view_layers,
            "room_pins": self.coordinator.room_pins,
            "room_sequence": self.coordinator.room_sequence,
            "floorplan_seats": self.coordinator.floorplan_seats,
            "job_progress": self.coordinator.job_progress,
            "live": self.coordinator.live_for(self._duid),
            "live_stats": self.coordinator.live_stats_for(self._duid),
            "last_incident": self.coordinator.last_incident(self._duid),
            **self.coordinator.role_attrs(self._duid),
            **self.coordinator.preset_attrs(self._duid),
        }


class AnyVacRoomTimeSensor(CoordinatorEntity[AnyVacCoordinator], SensorEntity):
    """Per-room 'last cleaned' timestamp (dry or wet) — for overdue notifications/automations."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AnyVacCoordinator, room: str, kind: str) -> None:
        """Initialize the room timestamp sensor."""
        super().__init__(coordinator)
        self._room = room
        self._kind = kind
        self._attr_name = f"{room} last {kind}"
        self._attr_unique_id = f"anyvac_room_{slugify(room)}_{kind}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, "rooms")},
            "name": "AnyVac Rooms",
            "manufacturer": "AnyVac",
        }

    @property
    def native_value(self) -> datetime | None:
        """Timestamp of the last clean of this room for this clean type."""
        iso = (self.coordinator.rooms_history.get(self._room) or {}).get(self._kind)
        if not iso:
            return None
        try:
            return datetime.fromisoformat(iso)
        except ValueError:
            return None
