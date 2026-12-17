"""Constants for the AnyVac companion integration."""

from __future__ import annotations

DOMAIN = "anyvac"
ROBOROCK_DOMAIN = "roborock"

# How often we re-read the parsed map data from the Roborock integration.
SCAN_INTERVAL_SECONDS = 30

# Path can contain thousands of points; simplify before exposing as an attribute
# to keep the websocket payload reasonable (the map attributes are unrecorded —
# recorder DB size is not the concern here, live push size is). Raised from the
# original 400: a real full-apartment dry session (2026-07-22 field data) had
# ~3000 raw points, and 400 meant an ~8x uniform-stride decimation that visibly
# butchered turns — worse the longer a session ran, since this is recomputed
# from the FULL accumulated path every poll (see _decimate/_rdp_simplify in
# coordinator.py, which now preserves shape via Douglas-Peucker instead of
# naive every-Nth-point stride).
PATH_MAX_POINTS = 2000
# Named service points per vacuum (docs/52 §5 item 7).
SERVICE_POINTS_MAX = 8
SERVICE_POINT_NAME_MAX = 40

# Config-entry option (1.1.0): republish the legacy mm-space path arrays
# (`path`, `mop_path`, `path_dry`, `path_wet`) on the map sensor.
#
# The card stopped reading any of them at Fáze 3 of the canon (docs/14) when it
# moved onto the px contract, but the backend kept publishing them — measured at
# ~224 KiB per vacuum per poll of pure websocket payload nobody consumes. They
# are documented in anyvac/README.md as available for user automations, though,
# so this is opt-in rather than a silent removal. Default off; the px attributes
# (`path_dry_px`/`path_wet_px`) and every small mm field are unaffected either
# way, so Pin & Go, zone clean and the card itself do not depend on this.
OPT_EXPOSE_LEGACY_MM = "expose_legacy_mm_attributes"
DEFAULT_EXPOSE_LEGACY_MM = False
# docs/48: live position/trace from the robot's local get_dynamic_map_diff.
OPT_LIVE_DIFF = "live_position_local"
DEFAULT_LIVE_DIFF = True
LIVE_DIFF_INTERVAL_S = 3
LIVE_DIFF_TIMEOUT_S = 4.0
LIVE_DIFF_MAX_FAILS = 3
LIVE_DIFF_BACKOFF_S = 60.0
# docs/48 §4.2: diff-less answers in a row (while cleaning) before the live
# poller gives up on a robot — 20 × 3 s = one minute of cleaning.
LIVE_DIFF_NODIFF_LIMIT = 20
# 1.70.1: "this robot gives no diff" is remembered across restarts (S7 MaxV
# otherwise spends the first minute of every clean on 20 empty answers before
# the cloud live map takes over). Re-checked after this many days, so a
# firmware update that adds the diff is noticed.
LIVE_UNSUPPORTED_RECHECK_DAYS = 30
# docs/54 (1.70.0): live position from the full map over the cloud, for robots
# without a usable local diff — only while the AnyVac card is open (the card
# calls `anyvac.live_view`) and the robot cleans.
OPT_LIVE_CLOUD = "live_position_cloud"
DEFAULT_LIVE_CLOUD = True
OPT_LIVE_CLOUD_INTERVAL = "live_position_cloud_interval"
DEFAULT_LIVE_CLOUD_INTERVAL = 10
LIVE_CLOUD_INTERVAL_MIN = 5
LIVE_CLOUD_INTERVAL_MAX = 30
LIVE_CLOUD_TIMEOUT_S = 15.0
# How long one `anyvac.live_view` keeps the cloud fetch going. The card sends
# one every 60 s while visible, so 90 s survives one late heartbeat.
LIVE_VIEW_TTL_S = 90.0
# docs/55 §7 (1.78.0, DEV): always-on error recorder — the last few minutes of
# what each robot pushes, frozen into an incident when it stops mid-work.
# Off by default; the user turns it on in the options.
OPT_ERROR_RECORDER = "error_recorder"
DEFAULT_ERROR_RECORDER = False
# 1.82.0 (docs/57 §12): notifications about robot errors, sent by the
# integration (event `anyvac_robot_error` fires either way).
OPT_ERROR_NOTIFY = "error_notify"
DEFAULT_ERROR_NOTIFY = False
OPT_ERROR_NOTIFY_TARGET = "error_notify_target"
DEFAULT_ERROR_NOTIFY_TARGET = ""
OPT_ERROR_SETTLE = "error_settle_s"
DEFAULT_ERROR_SETTLE = 30
ERROR_SETTLE_MIN = 0
ERROR_SETTLE_MAX = 300


# 1.51.8 (plan po auditu, B2): every `.storage` file the integration writes, as
# the suffix after `anyvac_`. `async_remove_entry` deletes them when the last
# AnyVac entry is removed; `tests/test_unload_and_remove.py` keeps this list in
# step with the Stores the coordinator creates.
STORE_KEYS: tuple[str, ...] = (
    "room_history",
    "room_estimates",
    "selection",
    "room_pins",
    "room_sequence",
    "coverage_baseline",
    "room_completion",
    "room_coverage_pct",
    "paths",
    "view_layers",
    "floorplan_seats",
    "home_frame",
    "last_run",
    "reach_masks",
    "job",
    "service_points",
    "transit",
    "battery",
    "wash",
    "vacuum_roles",
    "presets",
    "live_unsupported",
    "saved_zones",
    "room_rules",
    "incidents",
    "typical_cover",
)
