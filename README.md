# AnyVac (companion integration)

Companion Home Assistant integration for the [AnyVac card](https://github.com/Michailjovic/anyvac-card).

The official Roborock integration already parses the vacuum map into structured
data — robot position, cleaning path, room geometry and calibration points — but
it only renders that to a PNG image entity and never exposes the structured data.
**AnyVac reads that already-parsed data out of the Roborock integration and
re-publishes it**, so the AnyVac card can draw the robot and its path on a custom
floorplan and run zone / pin-and-go cleaning with **no manual calibration**.

## Requirements

- The official **Roborock** integration set up and working (AnyVac reads from it;
  it does not open its own Roborock connection).
- Home Assistant 2026.12.3 or newer — the version the integration is tested on
  (its Roborock integration ships python-roborock 7.26.1). HACS will not offer
  an update to an older Home Assistant; each new release raises this to the
  version it was tested on.

## Install

1. Add this repository to HACS as a custom repository (category: *Integration*).
2. Install **AnyVac** and restart Home Assistant.
3. Add the **AnyVac** integration (Settings → Devices & services → Add integration).
   There is nothing to configure — it discovers your Roborock vacuums automatically.

## What it exposes

For each Roborock vacuum, a sensor (e.g. `sensor.<vacuum>_anyvac_map`) whose state
is the current path-point count and whose attributes carry the map payload. The card
consumes the **pixel-space** attributes below (`schema_version: 2`) — no calibration
or mm math on the card side:

| Attribute | Meaning |
| --- | --- |
| `schema_version` | `2` once the integration's own 3-point affine solve succeeds; the card shows a degraded-mode banner and disables smart features below this |
| `vacuum_position_px` / `charger_px` | `{x, y}` robot / dock position, in **rendered image pixels** |
| `map_entity` | the Roborock `image` entity of the robot's current map (Roborock keeps one per saved map and all of them look live), integration ≥ 1.62.1 |
| `live` | docs/48: while the vacuum cleans, its newest position and trace from the robot's local `get_dynamic_map_diff`, extending the last full map — `{base_points, seq, at, broken, pos_px, pos_home_px, dry_px, wet_px, dry_home_px, wet_home_px, dry_continues, wet_continues}`; applies only while `base_points` equals `path_points`; `null` otherwise. Option "Live position from the local connection" (default on). docs/54: a vacuum without the local diff (older firmware, no local connection) gets the same attribute from its full map over the Roborock cloud — only while it cleans and an AnyVac card showing it is open (`anyvac.live_view`); option "Faster live map over the cloud while the card is open" (default on) and its interval (5–30 s, default 10 s) |
| `path_dry_px` | dry-clean trajectory, as **segments** (list of point-lists — one contiguous run per segment, so gaps from transit/mop-wash aren't bridged with a straight line) |
| `path_wet_px` | mop trajectory, flat list of `{x, y}` pixels |
| `rooms` | `[{segment_id, name, bbox_px:{x0,y0,x1,y1}, pos_x, pos_y, estimate_dry, estimate_wet, progress_pct}, …]` |
| `rooms_estimate` | learned per-room clean times in minutes **per pass**: `{room: {dry, wet, "wet@<mop route>"}}` — the median of the last 5 measured cleans (time the robot actively cleaned in the room's task, without washing, charging and pauses); a room not measured yet is estimated from its floor area and the robot's pace (docs/59, 1.84.0) |
| `rooms_estimate_confidence` | how far each learned time can be trusted: `{room: {key: {n, err, level}}}` — samples, rolling relative error, `none`/`low`/`medium`/`high`. `anyvac.plan` answers with `eta_band_min` + `confidence`, `job_progress` carries `finish_band_min` + `confidence` (docs/54 B3) |
| `travel_min` | travel time between rooms and the dock, `{from: {to: minutes}}` — the way along the floor of the map, measured transits on top (docs/53, 1.64.0) |
| `battery_model` | learned battery drain (%/min per kind and fan speed) and charging speed (below / above 80 %), with the number of samples kept (docs/53 §5, 1.65.0) |
| `battery_health` | `{cycles, since, discharged, health_pct, state, keys, charge}` — discharge counter (cycles = total % lost ÷ 100, counted from `since`, not from the factory), drain of the last cleans against the robot's first ones per key, `state` `learning`/`ok`/`worn`/`replace`, charging speed `lo`/`hi`/`deep` (below 29 %). `run_finished.battery_used` counts the discharge, so charging between rooms no longer hides it; `job_finished.battery_used` `{vacuum: %}` (docs/54 B4) |
| `vacuum_error` | the robot's own error by name (`RoborockErrorCode`, e.g. `no_dustbin`), `null` without one (1.65.4) |
| `wash_min` | learned length of a mop wash in minutes: `mid` = inside a task (drive to the dock + wash), `dock` = started in the dock (the pre-wash) (1.65.3) |
| `mop_dirty` | has the mop mopped since the dock last washed it (`null` until seen); drives the pre-wash while a wet robot waits for its room (1.63.0) |
| `mop_blocked` | why this robot cannot mop right now (`mop_missing`, `clean_water_empty`, …), else `null` (1.84.0) |
| `rooms_progress` | per-room debug progress: `{room: {spatial_pct, visited_cells, total_cells, time_pct, elapsed_s, est_s}}` |
| `rooms_last_cleaned` | per-room last-cleaned info by clean type (mirrors the timestamp sensors below) |
| `room_pins` / `selected_rooms` / `view_layers` | orchestration/UI state the card reads and writes via services below (`room_sequence` stays empty since 1.60.0) |
| `floorplan_seats` | Visual editor manual seat + appearance + per-room + room-style override layer (docs/41 + docs/42), keyed by floorplan `image_base.src` — set/cleared via `anyvac.set_floorplan_seat`, merged over config by the card |
| `reach` | docs/51: reach mask meta — `{entity_id, home_entity_id, home_frame_id, updated, home_ready, rooms: {room: {at, floor_pct, kinds, stale}}}`; the rasters themselves are the image entities below |
| `pipeline_ok` / `pipeline_error` | integration self-diagnostic for the current poll |
| `duid`, `calib_debug`, `transit_cells` | diagnostics — device id, calibration solve debug info, "seen but not counted" cells outside the active job's room scope |

### Reach mask images (docs/51)

Two diagnostic `image` entities per vacuum, not attached to the Roborock device:
`image.<vacuum>_reach_mask` (on the vacuum's own map canvas — same size and pixel
space as its Roborock map image) and `image.<vacuum>_reach_mask_home` (on its
home-frame canvas, empty without a home-frame registration). Both show where the
vacuum's body has been in its last complete clean of every room: after each
finished run, every room the run cleaned and swept at least 80 % of gets its mask
replaced; a half-finished clean never overwrites a good one, and rooms of a map
that was deleted and redrawn in the Roborock app (new segment ids) stop being
drawn until they are cleaned again. Transparent PNG, served through Home
Assistant's image entity (access token) rather than as a `/local/` file, since it
is the floor plan of your home. The card's Visual editor uses them as a
calibration and furniture guide.

### Home frame (multi-vacuum, `schema_version: 3`)

`schema_version` is now `3` — purely additive, every attribute above is
unchanged. When two or more vacuums share the same physical space, AnyVac
automatically works out how their maps line up (docs/40) and republishes the
SAME geometry above in one shared coordinate space, so a floorplan built once
(via `anyvac.snapshot_map_as_floorplan`) can show every vacuum on it without
any manual "seat" configuration per robot:

| Attribute | Meaning |
| --- | --- |
| `home_frame` | `{id, cell_mm, scale, width_px, height_px}` — the shared raster this vacuum currently belongs to, or `null` if it has none yet (just restarted, or its map failed the decoder self-test) |
| `registration` | `{status, method, rotation_deg, score, iou, wall_conflict}` — `wall_conflict` is the share of walls that cut through the other map's open floor (0 for a frame's founder; a match needs at most 0.55). `status` is `reference` (this vacuum's map founded/still founds the frame), `aligned` (successfully registered onto it), or `unaligned` (its map doesn't currently match anything, e.g. a different floor — it gets its own frame automatically) |
| `vacuum_position_home_px` / `charger_home_px` | the same points as `vacuum_position_px`/`charger_px`, in the shared frame's px space. `vacuum_position_home_px.a` (heading) is its OWN self-consistent convention — standard image-px `atan2` (0°=+x/right, 90°=+y/down), integration ≥ 1.8.1 — distinct from the legacy `vacuum_position_px.a` contract, where a consumer negates `sin` to undo a flip baked into that contract's solved affine |
| `path_dry_home_px` / `path_wet_home_px` | the same segmented trajectories, in the shared frame's px space |
| `rooms[].bbox_home_px` | room bounding box in the shared frame's px space |
| `rooms[].outline_home_px` | the room's actual traced shape (a simplified polygon, ≤ 60 points) instead of just a bounding box |
| `rooms[].home_room_id` | a stable id shared by two vacuums' rooms once their floor masks overlap enough to be the same physical room — use this (not the room name) to match rooms across vacuums |

Every `*_home_px` field and `home_room_id` are `null`/empty for a vacuum with
no home-frame registration (`home_frame: null`) — nothing here changes how a
single-vacuum setup behaves.

`goto`, `zone_clean`, `snapshot_map_as_floorplan` and `export_map_guide`
(below) all accept this shared frame as an alternative to their normal
per-vacuum input (`frame: "home"`, Fáze 2 of docs/40), and `clean`/`plan`
transparently pair up the SAME physical room across two robots that each
call it something different, once a home frame links them. `anyvac-card`
≥ 1.7.0 (Fáze 3 core of docs/40) reads these attributes directly in merged
mode: a home-frame-registered vacuum renders through one shared identity
crop instead of a per-vacuum seat, room rectangles/outlines come from
`bbox_home_px`/`outline_home_px`, and Pin & Go / Zone send `frame: "home"`
automatically — set up once via the editor's "Snapshot home frame as
floorplan" button. A vacuum without a current registration (or an older
card) keeps working exactly as before, per-vacuum.

For a floorplan of your OWN (a photo or drawing, not a home-frame snapshot),
`anyvac-card` ≥ 1.8.0 offers a second calibration path (docs/40 §5.B): the
editor's "Calibrate floorplan against home frame" button walks through
clicking a handful of matching points once against a scratch home-frame
snapshot (each click snapped to the nearest wall corner via
`anyvac.snap_wall_corner` above) and once against the floorplan photo, and
saves the raw clicked pairs as `image_base.home_anchors` — never a solved
seat. The card re-fits those pairs live every render against the frame's
*current* size, so it keeps working as the frame's canvas grows (the robots
exploring further) without asking you to re-click anything.

For that same floorplan-of-your-own case, `anyvac-card` ≥ 1.9.0 also offers
a third, zero-click path (docs/40 §5.A.2, "fiducial markers") when clicking
through calibration isn't convenient — e.g. the file also needs rotating,
not just cropping. The editor's "Snapshot home frame with markers" button
saves a home-frame snapshot with 4 invisible markers baked into its own
border (`anyvac.snapshot_map_as_floorplan`, `fiducials: true`); crop/resize/
rotate that file in an external editor as needed, keeping it as PNG and
without flattening it; then "Detect markers in edited file" calls
`anyvac.detect_floorplan_fiducials` to resolve the exact result and write
the SAME `image_base.home_anchors` shape the manual flow above produces —
one less thing for the rest of the card to know about. This only works if
the file's alpha channel survives the edit; a flattened image or one
re-exported as JPEG loses the markers, which is exactly why it's opt-in and
positioned as a last resort in the editor.

### Legacy millimetre attributes

The small mm-space fields — `vacuum_position`, `charger`, `calibration_points`
and `rooms[].x0/y0/x1/y1` — are always published, for custom automations that
want to do their own mm math.

The mm **path arrays** (`path`, `mop_path`, `path_dry`, `path_wet`) are **off by
default since 1.1.0**. The card has not read them since it moved to the
pixel-space contract, and they were measured at roughly 224 KB per vacuum on
every 30-second update — pushed over the websocket to every open browser tab
whether anything consumed them or not. If you have automations or templates that
read them, turn them back on under **Settings → Devices & Services → AnyVac →
Configure**; the integration reloads and starts publishing them again.

`path_points` / `mop_path_points` (raw point counts) are published either way.

## Recorder

Nothing to configure — the large map attributes (`path`, `rooms`, `calibration_points`, …) are marked
as unrecorded by the integration, so they stay out of your recorder database automatically. No
`recorder: exclude` in `configuration.yaml` is needed.

## Notifications

AnyVac exposes **data + events**, and you write the message (in any language) when you create an
automation. The one exception is the optional robot-error notification (1.82.0, below). Building blocks:

**Per-room timestamp sensors** (on the *AnyVac Rooms* device): `sensor.<room>_last_dry` and
`sensor.<room>_last_wet` (`device_class: timestamp`), keyed by room name across all vacuums. Use them
for "overdue" logic (`now() - states(sensor) > N days`).

**Events:**

| Event | Data |
| --- | --- |
| `anyvac_clean_started` | `{ vacuum, duid, clean_type, clean_type_source }` — once per RUN |
| `anyvac_clean_finished` | `{ vacuum, duid, clean_type, clean_type_source, kinds, rooms_kinds, rooms, duration_min }` — once per OUTING |
| `anyvac_run_finished` | the same payload, plus `calibrated` (per room and kind: `before`/`after` estimate) — once per RUN, when the whole job is done and its calibration/coverage has been written |
| `anyvac_room_overrun` | `{ job_id, vacuum, entity_id, duid, room, rooms, kind, est_min, elapsed_min, started_at }` — a room of an AnyVac job takes clearly longer than learned (max(1.5 × estimate, estimate + 3 min), only while the robot actually cleans, only with a learned estimate); once per room. Bundled blueprint "AnyVac — Room running long" (docs/54 B2) |
| `anyvac_robot_error` | `{ vacuum, name, duid, code, text, room, task_rooms, at }` — a vacuum reports an error (`code` = Roborock error name, `text` its words); `room` is where the robot is according to the map, not the Home Assistant area of its device. Once per error, after it has lasted the "Error must last" time (default 30 s, filters the dock's short charging-error blips). An error already present when Home Assistant starts does not fire. Bundled blueprint "AnyVac — Robot error with room" (1.82.0) |
| `anyvac_room_rule` | `{ job_id, room, entity_id, state, action, active, items }` — a room rule took hold of a room of the running job (`active: true`, its items held) or let go of it (`active: false`, items back in the queue) (docs/54 B1) |
| `anyvac_room_done` | `{ vacuum, duid, room, reason, kind, kinds }` — fired when a vacuum has truly left a room it was cleaning (`reason: "left"`, debounced over 2 polls) or on return-to-dock (`reason: "docked"`). The orchestrator's per-room "wet follows dry" signal. |

**Run vs outing** (docs/36): a job dispatched progressively sends the robot out several times, with a
dock trip between batches. `anyvac_clean_finished` fires on every one of those outings — the
orchestrator listens on it to dispatch the next batch — while `anyvac_clean_started` /
`anyvac_run_finished` bracket the whole job. **For a "cleaning done" notification, use
`anyvac_run_finished`**: `clean_finished` would fire once per batch.

**Kind of a run** (docs/49): `clean_type` is `dry`, `wet` or `both` (a combined pass leaves both
footprints), or `null` when nothing is known. The run's real footprint decides; before it exists the job's
plan; the water-mode knob only as a last resort and only the value held during active cleaning
(`clean_type_source`: `evidence` / `plan` / `signal`). The map sensor publishes the running run's kind as
`clean_type` (`null` when idle), the knob as `mode_signal`, and the last finished run as
`last_run: { kind, source, finished_at, rooms }`.

All events are fired **server-side** on the vacuum's cleaning transitions, so notifications built on
them fire reliably whether or not the AnyVac card (or any dashboard) is open. `rooms` is the set of
rooms actually visited during the run; `duration_min` is the measured run length in minutes.

**Errors:** `anyvac_robot_error` (above). Optionally the integration sends the notification itself —
options *Notify about robot errors*, *Notification service* (a `notify.*` action; empty = a
notification in Home Assistant that disappears once the error clears) and *Error must last* (0–300 s).

**Auto-installed blueprints.** On first setup AnyVac copies its automation blueprints into
`config/blueprints/automation/anyvac/`:

- *AnyVac — Room overdue* — pick a room timestamp sensor + threshold days + notify service + message.
- *AnyVac — Clean finished* — fires on `anyvac_clean_finished`; message can use `{{ vacuum }}`,
  `{{ clean_type }}`, `{{ clean_label }}` (`dry and wet` for `both`), `{{ rooms }}`.
- *AnyVac — Robot error with room* — fires on `anyvac_robot_error`; message can use `{{ name }}`,
  `{{ code }}`, `{{ text }}`, `{{ room }}` (1.82.0).
- *AnyVac — Vacuum error* — the older one: pick the error sensor + notify service + message
  (`{{ error }}`); it has no room.

Create an automation from one (Settings → Automations → Blueprints), choose your notify service and
write your own message. Existing (edited) blueprints are never overwritten.

## Services (orchestration)

The integration itself plans and runs cleans server-side (so a job survives the dashboard
closing) — the AnyVac card sends an *intent*, not a pre-built plan:

| Service | What it does |
| --- | --- |
| `anyvac.clean` | Clean intent: `rooms` + `mode` (`dry`/`wet`/`both`) + optional `vacuums` restriction (without it the vacuum roles apply, see `anyvac.set_vacuum_role`), `preset` (by name; without it each vacuum's chosen preset), per-room `pin`, and `settings`. The integration works out capability, room assignment (LPT-balanced), dry→wet gating and per-room pinning, then runs it server-side as a queue per vacuum: each robot gets one room per command and the next one when it finishes (on its way home, or after the dock washed the mop), a wet room waits for the dry pass of the same room, and the settings are sent with every room (docs/52). Vacuums listed in `batch` get all their rooms in one command instead, in the order set in the Roborock app. Once a home frame links two robots (above), a room name still resolves to whichever robot actually owns that physical room even if that robot calls it something else — no need to repeat the same `clean` call once per robot's own name for it. |
| `anyvac.set_presets` / `anyvac.select_preset` | A vacuum's setting presets (`{id, label, icon?, fan_speed?, mop_mode?, mop_intensity?, repeat?}`, up to 8) and the chosen one (id or label). Every clean without its own `settings` — from any card, automation or voice assistant — runs with the chosen preset; `anyvac.clean` / `anyvac.plan` / `anyvac.edit_job` take `preset: "Quick"` (or `{vacuum: preset}`) to pick one for that clean. The map sensor shows them as `presets`, `preset_active` and `presets_set`; the AnyVac card's editor and chips use these services. |
| `anyvac.set_vacuum_role` | `vacuum` + `role`: `dry` (vacuum only), `wet` (mop only), `both` or `auto` (what the hardware can do — the default). The planner's default when `anyvac.clean` / `anyvac.plan` comes without `vacuums`, so another card, an automation or a voice assistant gets the same plan as the AnyVac card. A role never gives a pass the hardware cannot do; an explicit `vacuums` or a pin wins over it. Also in the integration's options (Settings → Devices & services → AnyVac → Configure). The map sensor shows it as `role`, `role_set` and `role_effective` (`{dry, wet}` the planner will use). |
| `anyvac.plan` | Same planner as `anyvac.clean`, response-only — a preview of the assignment and estimated timeline without starting anything. |
| `anyvac.goto` | Pin & go: `x_pct`/`y_pct` (percent of the rendered map image) → the integration converts to real coordinates and sends the robot. With `frame: "home"`, `x_home_px`/`y_home_px` (pixels in the shared home frame) instead. |
| `anyvac.zone_clean` | Zone clean: two corners as percent of the map image, same conversion (or `frame: "home"` + `*_home_px` corners). |
| `anyvac.set_service_point` | Save a named point for a vacuum (e.g. "Trash bin"): from a map click like `goto`, or `here: true` for where the robot stands now. The same name replaces the point; up to 8 per vacuum. `from_name` renames a point (without x/y) or moves it (with them). |
| `anyvac.go_to_service_point` | Send the vacuum to its point (`name` needed only when it has several). Refused while the vacuum still has rooms in a running job. Send it home afterwards with `vacuum.return_to_base`. |
| `anyvac.remove_service_point` | Delete one point by `name`, or all of the vacuum's points. |
| `anyvac.set_saved_zone` | Save a named zone for a vacuum (kept in robot mm): corners like `zone_clean`, a `name` and `repeat` (1–3). The same name replaces it; up to 12 per vacuum. `from_name` renames a zone (without corners) or moves it (with them). The map sensor shows them as `saved_zones` (`[{name, x1, y1, x2, y2, repeat, room, px, home_px}]`) (docs/54 B5). |
| `anyvac.clean_saved_zones` | Clean saved zones by `names` (one or up to 5) in one command; `repeat` overrides the saved passes. Refused while the vacuum still has rooms in a running job. |
| `anyvac.remove_saved_zone` | Delete one zone by `name`, or all of the vacuum's zones. |
| `anyvac.set_room_rule` | Skip a `room` while `entity_id` is in `state` — e.g. the bedroom door closed, someone in the living room. Holds for every vacuum and every clean (card, automation, voice): `anyvac.clean` / `plan` / `edit_job add` leave the room out (`plan.skipped` says why; `ignore_rules: true` overrides), and during a job the room's waiting passes are held when the rule takes hold. `action: stop` also leaves the room under way; `resume` (default on) puts them back when the rule lets go. While the entity is `unavailable` / `unknown` the room is held too, but a robot already in it is not stopped; with several rules on a room all must let go. A job waits up to 60 min for a room held by a rule. Up to 4 per room; the map sensor shows them as `room_rules` with `active` and `unknown` (docs/54 B1, 1.84.0). |
| `anyvac.remove_room_rule` | Delete a room's rule on `entity_id`, or all of the room's rules. |
| `anyvac.snapshot_map_as_floorplan` | Saves a map image entity's picture as the shared floorplan file. With `frame: "home"`, renders a composite of every vacuum registered into the shared home frame instead, straight from their aligned floor/wall masks — no single vacuum's `image_entity` involved. |
| `anyvac.export_map_guide` | Draws room-boundary/dry/wet/reach tracing-aid layers for one vacuum's map. With `frame: "home"`, draws every vacuum's rooms and paths on one canvas, with each room's real traced outline (`outline_home_px`) instead of one vacuum's bounding box. |
| `anyvac.snap_wall_corner` | Snaps a home-frame pixel point to the nearest wall corner detected from that frame's own wall mask — response-only, `{frame_id?, x_home_px, y_home_px}` in, `{frame_id, snapped, x_home_px, y_home_px, distance_px?}` back (`snapped: false` echoes the input unchanged when the frame has no wall data yet). Used by the card's editor while calibrating a foreign-origin floorplan against the home frame (docs/40 §5.B) to remove most click noise — not something you'd normally call directly. |
| `anyvac.detect_floorplan_fiducials` | Scans a floorplan file for the invisible fiducial markers `snapshot_map_as_floorplan` embedded (`fiducials: true`) and returns `home_anchors` calibration pairs with zero clicking (docs/40 §5.A.2) — response-only, `{path, fiducials}` in, `{home_anchors, found, missing, image_width, image_height}` back. Only works if the file kept its alpha channel through whatever crop/resize/rotate you did to it externally; not something you'd normally call directly — the editor's "Detect markers in edited file" button does. |
| `anyvac.list_assets` / `anyvac.upload_asset` | docs/51: list / upload the furniture images in `config/www/anyvac/furniture/` for the card's Furniture tab (administrators only; upload takes base64, at most 2 MB, `.webp`/`.png`/`.svg`/`.jpg`). |
| `anyvac.floorplan_scale` | docs/51: mm per floorplan unit (floorplan width = 100) from a floorplan's `crop_box` or `home_anchors` + `aspect` — response-only, used for furniture sizes in centimetres. |
| `anyvac.reset_reach` | docs/51: forget stored reach masks (`duid`, `room` optional). |
| `anyvac.edit_job` | Change the running job: `add` / `remove` rooms, `move` a room within its vacuum's queue, `pin` a room's pass to another vacuum, `retry` a blocked room. A room a vacuum is cleaning is left right away (pause, then the next room or home); rooms not sent yet just change in the queue. Besides rooms (docs/54 B6): `wait` `{vacuum, minutes?, entity_id?, state?, index?}` puts a wait into a vacuum's queue (it waits in the dock until the minutes, 1–240, are up or the entity reaches the state — e.g. vacuum before dinner, mop after it), `zones` `{vacuum, names, kind?, index?}` adds saved zones as one item (without a running job it starts one), `end_wait` / `remove_items` take item ids from `job_progress`. `job_progress.open_wait` marks a finish time that is only the earliest (a wait on an entity alone). |
| `anyvac.cancel` | Stops the running job and (by default) returns started robots to base. |
| `anyvac.live_view` | "Someone is looking at these vacuums" (`vacuums`, or none = all). The AnyVac card calls it every 60 s while visible; for 90 s afterwards a cleaning vacuum without the local live position gets its map from the cloud at the configured interval (docs/54). |
| `anyvac.select_rooms` / `anyvac.pin_room` / `anyvac.set_layers` / `anyvac.reset_learning` | UI/learning state — room selection, per-room robot pinning, dry/wet layer visibility, and clearing bad learned estimates. |
| `anyvac.set_floorplan_seat` | Save or clear a manual Visual editor floorplan override (docs/41 §4.6 + docs/42) — `vacuum` with `map`/`appearance`/`rooms` for one vacuum's seat geometry, style and/or per-room overrides (`map`/`appearance` each independently nullable; `rooms` merges per room_key instead, `null` on one room_key clearing just that room), or `vacuum` omitted for the card-level overrides instead (`image_base` the floorplan itself, `rooms` the shared merged-mode room list, `room_style` the global room border widths — each independently nullable); `null` clears the given part. Shared across every dashboard/browser showing that floorplan. |

Events: `anyvac_clean_finished` after every task (one room in a room-by-room job, with
`rooms_result`), `anyvac_room_done` per room, `anyvac_run_finished` once per vacuum when its
part of the job is done (once per clean started outside AnyVac), `anyvac_job_finished` when the
whole job is done, `anyvac_room_overrun` when a room runs clearly longer than learned. A running job survives a Home Assistant restart. Jobs start through
`anyvac.clean` / `anyvac.edit_job` only (the old raw-task-list service `anyvac.run_job` was
removed in 1.52.1).

## Status

Experimental. See `CHANGELOG.md` for version history — the integration's version
syncs to the `anyvac-card` version it was released/tested against (so the number
tells you the minimum compatible card version). AnyVac reads the Roborock
integration's internal runtime data; if a future Roborock release changes that
structure, AnyVac degrades gracefully (no data) rather than breaking — please
open an issue if that happens.
