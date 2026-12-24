# Changelog

All notable changes to the AnyVac companion integration are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.84.1] - 2026-12-24

Pairs with card 1.84.1. From the 2026-12-24 field test.

- **Fixed: a robot that reports no loaded map dropped out of every plan.** S7
  MaxV, called home a second after its start, said "no map" from then on:
  Roborock had no current map and no room names for it, and all rooms went to
  the other robot. AnyVac keeps using the map the robot had last, as long as
  Roborock still has it. (After a Home Assistant restart in that state it needs
  the map to be selected once: `select.<vacuum>_selected_map`.)
- **Fixed: a room added to a running job went to a robot that was still busy.**
  The planner took every robot for idle. It now counts the time each one still
  needs for its own queue, so a free robot gets the room.
- **Fixed: a room could stay "under way" until the mop wash after it was over.**
  S8 finished the Bedroom 14 min after its last wash and AnyVac took the way
  home for the wash every 15 min. Real washes in the middle of a room never
  came before 15.2 min, so the margin is now 0.75 min (was 1.5).

## [1.84.0] - 2026-12-24

Pairs with card 1.84.0. Faults found in the 2026-12-24 audit (docs/58) and new
room times (docs/59).

### Room times
- **A room's time is measured on the whole task, not put together from map
  points.** The queue sends one room per command, so the minutes a robot
  spends actively cleaning in that task are the room's time; washing, charging
  and pauses are left out. Before, the time was split by trail points and only
  accepted at (nearly) full floor cover, so rooms the mop cannot reach
  completely never taught their real time (field: S8 Living room planned
  14 min, took 55).
- A room keeps its last 5 measured times per robot, pass and mop route; the
  plan uses their median. One odd clean no longer moves it.
- A room without a measured time is estimated from its floor area and the pace
  of the same robot in other rooms. An older learned value stays in use only
  while that pace does not contradict it (more than 1.6 ×). No
  `anyvac.reset_learning` needed: the first finished clean replaces it.
- The planned timeline washes the mop before a room that would not fit into the
  wash interval, as the queue really does.
- `anyvac_run_finished` `rooms_result.active_min` is the time of the whole task.

### Fixed — queue
- **A robot could start after CANCEL.** Commands took ~11 s in the field, and
  a job cancelled (or a room removed) meanwhile was still sent. The queue now
  checks again before every command, and a robot whose command could not be
  called back is sent home.
- Adding a room for another vacuum while a command was under way broke the
  queue step.
- A slow answer from one robot no longer delays the others.
- "Skip" followed by a wait or a zone sent the robot an empty clean; it also
  went around the battery and wash checks.
- A room that is `blocked` can be added again (`edit_job add`).
- A job ended by its time limit fires `anyvac_run_finished` and
  `anyvac_job_finished`; the rooms left are `blocked` with `timeout`.
- After a Home Assistant restart the job waits up to 10 min for Roborock data
  before it calls a robot offline, and a room called offline is taken over when
  the robot finishes it.

### Fixed — room rules
- **A rule whose entity is `unavailable` / `unknown` now holds the room**
  instead of letting the robot in. A robot already cleaning the room is not
  stopped by it. `plan.skipped` / the queue item say so (`unknown`,
  `rule_unknown`); `ignore_rules: true` still overrides — now for the whole
  job, it used to end with the start.
- With two rules on a room, both must let go.
- Deleting a rule frees the room it held.
- **A job no longer ends while a rule holds one of its rooms:** it stays open
  up to 60 min after the last other room and the robot leaves by itself when
  the rule lets go.

### Fixed — measurement
- `anyvac_room_done` and "last cleaned" came early when the mop was washed in
  the middle of a room (field 2026-12-21: up to 52 min).
- A restart in the middle of a room no longer teaches a short time.
- The next room's number of passes no longer overwrites the previous one's.

### Other
- New sensor attribute `mop_blocked`; `job_progress.item_warnings`.
- Fast-changing attributes (`mop_min_since_wash`, `battery`, …) are no longer
  written to the recorder.

## [1.83.6] - 2026-12-21

Pairs with card 1.83.5 (no card change).

- **Fixed: the second pass of a room was never recognised when the robot
  cannot reach most of its floor.** Pass 1 ended only once 85 % of the
  room's floor was covered and a pass counted as full at 95 %. S8's mop
  reaches ~83 % of the Living room (~65 % of the Bedroom), so the room read
  44 % for the whole second pass (field 2026-12-21). Both fractions are now
  scaled to the robot's usual floor % of that room and kind (the samples of
  docs/55 §9, one finished clean is enough here), read once per run so the
  run's own sample never grades it; never above the old values, never below
  40 % of them. Without a sample nothing changes.

## [1.83.4] - 2026-12-21

Pairs with card 1.83.4.

- **Fixed: a room's live time compared the run against one pass.**
  `rooms_progress.est_s` took the stored estimate, which has been per pass
  since 1.63.0, so on two passes `time_pct` passed 100 % half way through and
  ended near 200 % (field 2026-12-21: S8 Corridor 207 %, S7 Living room
  287 %). It now covers every ordered pass and prefers the mop route's
  estimate on a wet run, like the planner; a value learned before 1.63.0
  (already a whole clean) is not multiplied.

## [1.83.3] - 2026-12-21

Pairs with card 1.83.3.

- **Fixed: a chained room shared its task with the room before it.** When a
  robot takes its next room on the way home, the map keeps naming the
  previous room's segment for ~40 s (field 2026-12-21, `task_log`: segs [17]
  = Bathroom in the first polls of the Corridor task). The task's targets
  took that segment in and keep it for the whole task, so the drive back
  through the previous room could be credited to it instead of the room the
  job sent — the morning's Kitchen → Corridor task gave Corridor 0.5 of
  ~3.5 min. With a room sent by the job, that room alone is the task's target;
  a clean without a job item still follows the map's segments.
- The task log from 1.83.2 stays: the morning's Bathroom that was ignored
  whole did not repeat in a second chained run, so the log waits for it.

## [1.83.2] - 2026-12-21

Card unchanged (1.83.1).

- **Debug: task log.** `coverage_debug` gains `task_log` (last 120 entries per
  vacuum, in memory only): when the job runner set or cleared the room of a
  task, when the job scope changed, when a task began and closed, and for
  every attribution step the robot state, the task's targets, the room the
  runner sent, whether the step was restricted and which rooms the new path
  points fell into; plus `activated`. Field test 2026-12-21: S8 took Bathroom
  on its way home after Corridor, cleaned it for ~3 min, yet every point of
  that task was ignored (`calib_debug.ignored_mm` Bathroom 4202 mm) and the
  job marked Bathroom "could not reach the room". A simulation of the same
  sequence measures the room correctly, so the field cause needs this log.

## [1.83.1] - 2026-12-20

Pairs with card 1.83.1. Review of Home Assistant 2026.12.x / python-roborock
7.26.1 (docs/57 §14): nothing in AnyVac breaks; the full test suite passes
against 7.26.1.

- **Minimum Home Assistant 2026.12.3** (`hacs.json`), the version this release
  is tested on. From now on each release raises it to the version it was
  tested on.
- **Fixed:** `anyvac.probe_map_rate` (debug) lost maps that python-roborock
  7.26 sends in several parts (`MAP_RESPONSE_PART` frames ahead of the last
  `MAP_RESPONSE`); every frame now reaches the library decoder, which joins
  them. Older libraries without split frames work as before.
- **Diagnostics:** `debug_map` shows `raw_blocks` (block types of the raw map),
  `map_nonce` and `nonce_elements` (block 34, the map's nonce table) — own
  parser `mapblocks.py`, independent of the library version.
- **Debug:** `anyvac.probe_map_rate` option `diff_nonce` sends
  `get_dynamic_map_diff` with the nonce of the map the integration holds, to
  test whether S7 MaxV answers with a nonce (it answered
  `full_map_required` without one) and whether the answer stops being taken
  by the Roborock app. The live poller itself is unchanged.

## [1.83.0] - 2026-12-17

Pairs with card 1.83.0. docs/57 §12 (idea from glow-vacuum-map,
ha-vacuum-map and Tasshack/dreame-vacuum).

- **Camera obstacles on the map.** The map sensor publishes what the robot's
  camera saw (S7 MaxV, S8 …): `obstacles` (mm), `obstacles_px` (v2) and
  `obstacles_home_px` (v3), each `{x, y, type, label, confidence, photo}` —
  `label` is the map parser's name for Roborock's obstacle code (cable,
  shoes, pet waste …, None when unknown). Obstacles the user marked as
  ignored in the app stay out; one record per spot; at most 60. Unrecorded,
  like the other map attributes. Photos are not fetched (later).

## [1.82.0] - 2026-12-17

Pairs with card 1.81.0 (card unchanged). docs/57 §11.3, §12 (idea from
Tasshack/dreame-vacuum).

- **New event `anyvac_robot_error`** `{vacuum, name, duid, code, text, room,
  task_rooms, at}` — once per new robot error, with the room the robot is in
  according to the map (the confirmed room of its task, else the map's
  `vacuum_room_name`). Field 2026-12-17: a home automation said S6 was stuck
  "in the kitchen" while it stood in the living room — it took the HA area
  of the vacuum's device. The error code is read on every Roborock status
  push (the AnyVac poll as a fallback); the event fires after the error has
  lasted the new option *Error must last* (default 30 s, filters the dock's
  1–2 s `charging_error` blips). An error already there when HA starts does
  not fire.
- **Optional notification from the integration** (new options, off by
  default): *Notify about robot errors* and *Notification service* (a
  `notify.*` action, or empty for a persistent notification that is dismissed
  once the error clears). Czech or English words by the HA language
  (`robot_error.ERROR_TEXT`), the room in brackets.
- New bundled blueprint "AnyVac — Robot error with room" on the event. The
  old "Vacuum error" blueprint stays as it was (installed copies are never
  replaced).

## [1.81.0] - 2026-12-17

Pairs with card 1.81.0. docs/57 §12 (ideas from Vacuum Orchestrator and
roborock-vacuum-map-card).

- **The mop waits for its water, mop and dock tanks.** Before a wet room is
  sent the runner checks the robot and its dock (new `station.py`): mop not
  attached, water tank not in, robot out of water (only without a refilling
  dock — a washing dock fills the robot before it mops), clean water tank
  empty or not refilling, dirty water tank full or not draining, and the
  water-related dock errors (`water_empty`, `waste_water_tank_full`,
  `dirty_tank_latch_open`, `cleaning_tank_full_or_blocked`). While one holds,
  the wet item stays queued with `held: "station"` and `held_reason`, the
  robot's dry items go on, no pre-wash is started (queue phase `station`), a
  job warning says why — and the item goes on by itself once the state
  clears. Until 1.80 the room was sent, failed and ended blocked as
  `water_shortage`. A signal a robot or dock does not report holds nothing.
- `dock_status` carries `clean_water_box` / `dirty_water_box` (enum names of
  the dock tanks, the fields the core `clean_box_empty` / `dirty_box_full`
  binary sensors read).
- `anyvac.plan` / `anyvac.clean` return `plan.station` `{vacuum: reason}` for
  mop robots that cannot mop right now; `job_progress` rows carry
  `held_reason`.

## [1.80.2] - 2026-12-17

Pairs with card 1.80.0 (card unchanged). docs/55 §9.

- **"Finished or not" follows the robot's usual coverage of the room.** The
  completion % stays geometric (docs/45), but the map can show floor a robot
  never reaches — S7 MaxV always ends the Bathroom at ~70 % (the shower tray
  behind a step). The docs/55 thresholds (80 % after a robot error or a stop,
  50 % for a vacuum pass that turned home early) and the reach-mask record
  threshold (80 %) are now taken of what that robot usually covers in that
  room: the median of its last 5 finished, error-free cleans per kind. A
  changed room takes over within 5 cleans; with fewer than 3 samples the
  thresholds stay as before. New store `.storage/anyvac_typical_cover`;
  `anyvac.reset_learning` (baselines) clears it with the room completion.

## [1.80.1] - 2026-12-17

Pairs with card 1.80.0 (card unchanged). docs/55 §8.

- Field test 2026-12-17 of 1.80.0 passed: S6 sent home from the Kitchen after
  1.5 min → dry pass "stopped early", mop held, job open; the Kitchen started
  again from the Roborock app → taken as done on its turn home, S8 washed and
  mopped 4 s later.
- **Warnings go once the problem is gone.** A job warning tied to a room
  ("left the room unfinished", "stopped on an error", "mopping waits, the
  vacuuming did not finish", …) disappears from `job_progress.warnings` when
  that room is done, queued again or removed. Unrelated warnings stay.
- **A held mop has no time.** The finish of the job leaves it out and is
  "not before" (`open_wait: true`); with only held work left `finish_at` and
  `eta_min_left` are null (the card shows "Cleaning").

## [1.80.0] - 2026-12-16

Pairs with card 1.80.0. docs/55 §8.

- **A mop held by a failed dry pass now waits instead of giving up.** When the
  vacuuming of a room ends on a robot error, interrupted or left mostly undone,
  its wet pass stays in the queue (`held: "dry_failed"` on the `job_progress`
  row, no times) and the job stays open. Until 1.79 the wet pass was blocked as
  "dry pass failed" and the job ended. Ways out: Retry (vacuum again, then
  mop), the robot finishing the room on its own — e.g. freed and started again
  from the Roborock app — which now counts as done and lets the mop go,
  removing the dry pass (mop anyway), or Cancel. A saved job from 1.77–1.79
  restores the old blocked mop as held.
- `_adopt_finished` (was `_adopt_unaccepted`): a blocked room the robot then
  cleaned completely counts as done for the reasons `error`, `interrupted`,
  `stopped early` and `could not reach the room` too, not only "command not
  accepted". A row still `incomplete` never counts.
- Field 2026-12-16: S6 stuck on the vertical bumper (error 21) in the Living
  room, freed by hand; S8's mop of that room waited for it.

## [1.79.0] - 2026-12-16

Pairs with card 1.79.0. docs/56.

- **"Not managed by AnyVac".** New role `ignored` in the options ("Vacuum
  roles") and in `anyvac.set_vacuum_role`. Such a vacuum is left out of
  AnyVac entirely: no map sensor and reach images (existing ones are removed
  from the entity registry), no home frame, no live position, not heard by
  the error recorder, never planned. Its learned data (estimates, history,
  reach masks, presets) stays, so another role brings it back as it was. The
  form still lists it. Changing to or from it reloads the integration once
  (the options flow reloads only when the update listener will not).
- `roles.effective("ignored")` gives no passes; `managed_coords()` is the
  single filter on the Roborock coordinators AnyVac reads.

## [1.78.0] - 2026-12-16

Pairs with card 1.77.1 (card unchanged). docs/55 §7.

- **Error recorder (DEV, off by default).** Turn on "Error recorder (DEV)" in
  the AnyVac options. It listens to what each Roborock V1 robot pushes (local
  and cloud, the same subscriptions as `anyvac.probe_dps`) and to every status
  push of the official integration, and keeps the last 3 minutes in memory.
  When a robot stops in the middle of unfinished work — `paused`, `error` or
  `idle` right after cleaning, `idle` on its way home without docking, or a
  legacy push with the error state — it opens an incident: the buffer, the
  reason, the room, HA's error, and the robot's status asked for at once over
  the local connection (the error code, if the firmware gives one), then one
  more minute and the status at the end. Further stops extend it (5 min max).
  The last 10 incidents are kept in `.storage/anyvac_incidents`.
  - Event `anyvac_incident` when one opens; `last_incident` attribute on the
    map sensor (unrecorded).
  - New service `anyvac.get_incidents` (admin, response only): `records`,
    `limit`, `clear`.
  - Field 2026-12-16: a stuck S6 never reports an error to HA, it pauses. The
    pause is the trigger, so the minute around it is kept for whatever the
    Roborock app shows.

## [1.77.1] - 2026-12-16

Pairs with card 1.77.1. docs/55 §6.

- **A room the robot stopped in is not done.** Field test 2026-12-16
  (`anyvac.probe_dps` on the S6, `roborock.vacuum.a08`): a cliff error shows
  as `state 12` for under a second and then `paused`; the 30 s poll only sees
  the pause and no error code reaches HA. "Dock not found" shows as nothing
  but `returning_home → idle`. A task that ends from `paused`, `idle` or
  `error` (the user sends the robot home from the pause, or stops it) now
  leaves its room `incomplete` / `interrupted` unless 80 % of the floor was
  covered anyway: no `room_done`, the dry item is blocked as `interrupted`
  and the mop waits. Paused, resumed and finished stays done.
- **`anyvac.probe_dps`:** local hello/ping and empty acks are counted as
  `transport`, not written or listed (they buried the notable list). A push
  with the error state (`state 12`) makes the probe ask for the status over
  the local connection at once and record it as `status_on_error`
  (`error_code`, `state`, latency) — whether the error code can be caught
  before the robot pauses.

## [1.77.0] - 2026-12-16

Pairs with card 1.77.0. docs/55.

- **A robot error stops the mop.** Field 2026-12-15: S6 got trapped in the
  Living room at 21 % of its floor, the user freed it, the task ended — and
  the room counted as vacuumed, so S8 mopped it an hour later.
  - The coordinator notes the robot's own error inside a task (code, room,
    time). A room hit by an error that covered less than 80 % of its
    reachable floor afterwards is `incomplete` in `rooms_result` (with
    `error`), fires no `room_done` and stamps no history. `clean_finished`
    carries `errors`.
  - The runner blocks such a dry item as `error` (`job_progress` item
    `error`: the code). A dry pass that did not end done (error, not reached,
    not accepted) keeps the wet gate shut; a wet item that would wait for it
    forever is blocked as `dry pass failed`, so the job can end.
  - A vacuum pass that left a room under 50 % of its reachable floor is
    `incomplete` too, even with no error code (`stopped_early` in the row,
    item reason `stopped early`). Field 2026-12-16: S6 got stuck in the
    Living room, the firmware reported no error, turned home after 7 min at
    40 % and stopped there. Mop passes are judged by errors only (some rooms'
    mop floor reads low on every pass).
  - `edit_job retry` on the dry pass (or on the held wet one) requeues both;
    `edit_job remove` of the failed dry pass (blocked items can be removed
    now) lets the mop go.
- **`anyvac.probe_dps` (debug, admin).** Listens to everything one vacuum
  pushes over the local connection and the Roborock cloud for up to 4 h,
  including what python-roborock drops (legacy JSON-RPC events in data point
  102, unknown data points), and writes it to `anyvac/debug/dps_<vacuum>_<time>.jsonl`
  in the config folder. Answers to requests are only counted
  (`include_rpc` writes them too). Returns at once; a second call returns
  the state and the last 100 notable messages, `stop: true` ends it. Field
  2026-12-16: the app showed "stuck" for the S6 while HA saw no error — this
  shows whether the robot pushes it at all (python-roborock PR #1108).

## [1.76.0] - 2026-12-16

Pairs with card 1.76.0. docs/54 B1.

- **Room rules.** A room is skipped while a Home Assistant entity is in a
  given state (`anyvac.set_room_rule` `{room, entity_id, state, action,
  resume}` / `anyvac.remove_room_rule`; up to 4 per room, by room name, for
  every vacuum; `.storage/anyvac_room_rules`).
  - When a job is built (`anyvac.clean`, `anyvac.plan`, `edit_job add`) a
    room with an active rule is left out; the plan answers `skipped`
    `[{room, entity_id, state, action}]`, a started job carries a warning per
    skipped room. `ignore_rules: true` overrides for one call; a clean whose
    every room is held is refused with the reason.
  - During a job the runner follows the rules' entities: `skip` holds the
    room's waiting passes (blocked, reason `rule`), `stop` also leaves the one
    under way (pause, then the next room or home; nothing is learned from the
    cut room). With `resume` (default) the held passes return to the queue
    when the rule lets go. Each change fires `anyvac_room_rule` `{job_id,
    room, entity_id, state, action, active, items}`. A rule set during a job
    applies at once; a restored job checks the rules again.
  - The map sensor publishes `room_rules` `{room: [rule + active]}` (not
    recorded), republished the moment a rule's entity changes.
- Tests: 5 new, 708 tests.

## [1.75.0] - 2026-12-16

Pairs with card 1.75.0. docs/54 B6.

- **A wait as a queue item.** `anyvac.edit_job` `wait` `{vacuum, minutes?,
  entity_id?, state?, index?}`: when the vacuum is free after the item
  before it, the wait starts — nothing is sent, the robot sits in (or drives
  to) the dock and charges. It ends when its minutes (1–240) are up or the
  entity reaches the state, whichever comes first (the entity is followed by
  its state events, 30 s fallback), or by hand (`end_wait`). A job with a
  wait stays open. The timing model counts the minutes in the dock (travel
  home first); a wait on an entity alone counts 0 and `job_progress` says
  `open_wait: true`.
- **Saved zones as a queue item.** `edit_job` `zones` `{vacuum, names,
  kind?, index?}`: 1–5 saved zones (docs/54 B5) as one item, one
  `app_zoned_clean` with the pass settings of `kind` (default dry). Accepted
  when the robot starts cleaning (no segments to compare), done with the
  task. Rough time = area × passes × 1 min/m², not learned; the zone is
  outside the job's rooms, so nothing is learned from it. Without a running
  job, `zones` starts one. `anyvac_run_finished` lists them as `zones`.
- Waits and zones keep their place in the queue — the re-planning
  (docs/53 §4.4) never moves them. `remove_items` takes any queued item (or a
  running wait) out by id. `job_progress` rows carry `type`, `zones`,
  `wait_min`, `until`, `wait_until`, `ended_by`.
- Tests: 6 new, 703 tests.

## [1.74.0] - 2026-12-15

Pairs with card 1.74.0. docs/54 B5.

- **Saved zones.** Named rectangles per vacuum, kept in the robot's own mm
  (`.storage/anyvac_saved_zones`), like the service points:
  - `anyvac.set_saved_zone` — corners as for `zone_clean` (map % or
    `frame: "home"` px), `name`, `repeat` 1–3; the same name replaces,
    `from_name` renames (no corners) or moves (with corners, keeping the
    passes). Up to 12 per vacuum, at least 100 mm on a side.
  - `anyvac.clean_saved_zones` — `names` (1–5, one `app_zoned_clean`),
    optional `repeat`. Refused while the vacuum still has rooms in a running
    job, as `go_to_service_point`.
  - `anyvac.remove_saved_zone` — one or all.
  - Sensor attribute `saved_zones` (not recorded): mm, `px` (image px, v2),
    `home_px` (v3) and the `room` holding the zone's centre; published right
    after a change.
- A zone as an item of a job's queue comes with docs/54 B6.
- Tests: 6 new, 697 tests.

## [1.73.0] - 2026-12-15

Pairs with card 1.73.0. docs/54 B4.

- **Battery health.** New sensor attribute `battery_health` (not recorded):
  - **cycles** — every drop of the battery level (the Roborock push, the map
    snapshot only for a robot whose pushes do not reach us) adds to a
    discharge counter; charging adds nothing, a jump of more than 10 % (Home
    Assistant down) is a gap. Cycles = counter ÷ 100, from `since` — the
    Roborock API gives no cycle count. The last level is saved, a restart
    counts nothing twice.
  - **health** — the first 5 drain samples of each key (`dry@max`,
    `wet@off`, …) are fixed as the robot's start; with 5 more after it,
    `pct = 100 × start / latest 5` (a worn battery loses its percent
    faster). Overall = weighted by samples; `learning` / `ok` (≥ 85) /
    `worn` (≥ 70) / `replace`. The samples kept since 1.65.0 give the start
    right after the update.
  - **charging** `lo` / `hi` and new `deep`: the part of a charge that
    started below 29 %, measured up to 30 %. Information only, the planner
    still reads `lo` / `hi`.
- `anyvac_run_finished.battery_used` is the growth of the discharge counter
  over the robot's run (it was start − end, which a charge between two rooms
  lowered). `anyvac_job_finished` gains `battery_used` `{vacuum: %}`.
- Tests: 6 new, 691 tests.

## [1.72.0] - 2026-12-15

Pairs with card 1.72.0. docs/54 B3.

- **How far a learned room time can be trusted.** Each time a room's time is
  learned, the new sample is compared with the estimate it replaces; the
  rolling relative error (weight 0.4, like the estimate) and the sample count
  are kept per vacuum, room and key (`dry`, `wet`, `wet@<route>`) in the
  estimate store (`__stats`, no new file). `reset_learning` clears them with
  the estimates.
- **Levels:** `none` without a learned time (50 % error assumed), `low` with
  one sample (30 %), then `high` (≥ 3 samples, ≤ 12 %), `medium` (≤ 25 %) or
  `low`; the error never counts below 5 %.
- **The band:** an item's uncertainty is its minutes × error; a robot's is
  the root of the sum of squares; the job's is that of the robot that ends
  last. `anyvac.plan` / `anyvac.clean` answer with `eta_band_min` and
  `confidence` (weakest level in the plan); queue items carry `confidence`
  and `est_err`. `job_progress` adds `finish_band_min` (from what is left —
  of the room under way only its unfinished part) and `confidence`.
- New sensor attribute `rooms_estimate_confidence`
  `{room: {key: {n, err, level}}}` (not recorded).
- Tests: 5 new, 685 tests.

## [1.71.0] - 2026-12-15

Pairs with card 1.71.0. docs/54 B2.

- **New event `anyvac_room_overrun`.** A room of an AnyVac job that runs
  clearly longer than learned — max(1.5 × its learned time, learned time +
  3 min), passes included — fires once with `job_id`, `vacuum` (name),
  `entity_id`, `duid`, `room`, `rooms`, `kind`, `est_min`, `elapsed_min`,
  `started_at`. Only while the robot actually cleans (not paused, washing
  the mop or in an error, which has its own message), and only for rooms
  with a learned time: the default guess is no yardstick. A timer is set for
  the limit, so it does not wait for the next poll. Retrying a room clears it.
- `job_progress` rows of the room under way carry `overrun: true` and
  `overrun_min` (minutes past the learned time) for the card.
- **New bundled blueprint "AnyVac — Room running long"** (installed like the
  other three; `{{ vacuum }}`, `{{ room }}`, `{{ kind }}`, `{{ est_min }}`,
  `{{ elapsed_min }}`).
- Tests: 6 new, 680 tests.

## [1.70.1] - 2026-12-15

Pairs with card 1.70.0 (no card change). From the field test of 1.70.0
(06:38, S6 living room + S7 MaxV corridor, quiet, card open): the cloud live
map worked on both, 0 failures (S6 ~162 kB / ~230 ms, S7 ~311 kB / ~205 ms).

- **"No local diff" is remembered across restarts.** S7 MaxV answers the
  local diff without data, so the live poller gives up only after 20 such
  answers — a minute into every clean after a restart, and only then did
  the cloud live map take over. The verdict (and its reason) is now stored
  and loaded at start, so the cloud takes over at once. Entries older than
  30 days are probed again, so a firmware update that adds the diff is
  noticed. New store `anyvac_live_unsupported` (removed with the integration
  like the others). `live_stats` shows `unsupported_since`.
- Tests: 1 new, 674 tests.

## [1.70.0] - 2026-12-15

Pairs with card 1.70.0 (the card sends the new `anyvac.live_view`). docs/54
part A: a faster live map for vacuums without the local live position.

- **Live position over the cloud while the card is open.** S6 and S7 MaxV
  have no usable local diff (docs/48 §4.2) and move on the map only with the
  official integration's 30-second snapshot. Measured 2026-12-15: both make a
  new map every 4 s, but always send it over the cloud, also when asked
  locally. While such a vacuum cleans and an AnyVac card showing it is open,
  AnyVac now fetches its full map over the cloud at a set interval and feeds
  the same display-only `live` attribute the local diff uses. Nothing is
  fetched without an open card, and a vacuum with a working local diff (S8)
  stays on it.
- **New service `anyvac.live_view`** (`vacuums`, or none = all): "someone is
  looking at these vacuums". The card calls it every 60 s while visible; the
  signal lasts 90 s. Not an admin service.
- **New options:** "Faster live map over the cloud while the card is open"
  (default on) and its interval, 5–30 s (default 10 s). About 1–2 MB per
  minute per cleaning vacuum at 10 s.
- The map is decoded from its blocks (no image render) and python-roborock's
  map trait is not touched. New points are used only when they continue the
  snapshot's own trace; after a task change (the robot restarts its trace)
  only the position moves. One failed fetch never pauses it (the S7 failed
  once right at a room change); three in a row pause it for 60 s.
- `live_stats` gains `source` (`local` / `cloud`) and `cloud_bytes`.
- `roborock.get_vacuum_current_position` (what another integration pulses)
  does not help here: it refreshes the library's map trait, AnyVac reads the
  home's per-map content (docs/54 A1).
- Tests: 12 new (the decoder against python-roborock's own parser), 673 tests.

## [1.69.1] - 2026-12-10

Pairs with card 1.67.0 (no card change). From the field test of 1.69.0
(2026-12-10 09:04–10:05, presets, S6/S7 dry, S8 wet; Home Assistant restarted
mid-job at 09:28 and the job went on).

- **A task the job sent stays a job task.** After the restart the coordinator
  had no job scope for S8, so its Kitchen task came out once more as a run of
  its own (`run_finished` at 10:05, besides the job's report at 09:59). A task
  is a job task when the job sent its room too, and every send now repeats
  the job's scope to the coordinator.
- **Passes come from the job when the robot does not report them.** S6 and
  S7 MaxV carry no `repeat` in their status: both did 2 passes (Kitchen 16 min,
  Corridor 5 min) and the reports said 1, and the in-room progress assumed one
  pass. The job's requested passes fill in; a robot that reports `repeat`
  (S8) still wins.
- Tests: 4 new (all fail without the fixes, one only on the new signature).
  661 tests.

## [1.69.0] - 2026-12-10

Pairs with card 1.67.0 (no card change). Fixes from the field test of 1.68.0
(2026-12-10, S7 dry + S8 wet over Kitchen, Corridor and Bathroom).

- **The settings guard really watches the new room now.** On its way home the
  S8 takes the next room within a second (fan reset to "balanced"), but the
  blocking `send_command` returns about 11 s later. The room was marked sent
  only after the call, and the guard watches a sent room only — so in 1.68.0
  it never fired and the suction ran ~13 s again (08:24:08 -> 08:24:21,
  08:27:46 -> 08:28:00). The room is marked sent before the call (back to
  queued if the call fails).
- **A firmware reset at the turn home is no longer kept as the user's
  choice.** S7 MaxV resets its mop intensity to "mild" at the very instant it
  turns home; the map snapshot still said "cleaning" and the dry rooms after
  it got "mild". A change counts as the user's only while the vacuum entity
  says it cleans too.
- **The firmware's mid-task mop wash is not the end of the task.** With a
  by-time wash interval the S8 counts mopping across chained tasks and drives
  home in the middle of a room when the interval runs out, washes, and
  finishes the room on its own. AnyVac took the turn home as the end of the
  task: Bathroom was reported "not started", the job ended, and the resumed
  rest came out as two extra `run_finished`. The coordinator now counts what
  the firmware counts (`mop_min_since_wash`: task time with the mop down since
  the last wash) and a turn home within 1.5 min of the interval keeps the task
  open; it closes when the robot turns home again or stops.
- **A wet room that would run past the wash interval waits for the wash.** The
  runner's own count (time in the room) fell 7 min short of the firmware's, so
  S8 chained Bathroom at "8 min" of 15. The runner now uses the coordinator's
  count and sends a wet room on the way home only when it fits before the
  interval; otherwise the robot docks, washes, and gets it from the dock.
- **A job's task learned after the job ended is not a run of its own.** Its
  harvest came after the job had closed and was re-fired as `run_finished`.
- Tests: `test_field_2026_12_10.py` (6; three fail without the fixes),
  `test_mid_task_wash.py` (8; four fail without the fixes), one by-time test
  updated (12 min interval). 657 tests.

## [1.68.0] - 2026-12-10

Pairs with card 1.67.0 (no card change).

- **A settings reset is undone the moment the robot shows it.** S8 took the
  next room on its way home (field 2026-12-06, 15:44 and 16:11): the firmware
  puts its own settings back when it takes a task, so it mopped ~12 s with the
  suction on "balanced" before the preset (suction off) was applied again. The
  runner saw the acceptance only with the next map or its 12 s check. A new
  settings guard watches the job's vacuum entities and mop selects (the
  Roborock push reaches them within about a second): from the command until
  the settings settled, a fan or mop select that differs from the room's
  settings while the robot cleans is set again at once. After that a change is
  still the user's (docs/52 §3.3). At most 4 corrections per room, at least 3 s
  apart, so a setting the robot refuses cannot loop.
- **`job_progress`: a room under way keeps its real start.** Times come from
  the model over what is left, so the active room's `start_at` moved to "now"
  with every update (field test 2026-12-10). It is now the time the robot took
  the room (`accepted_at`, or the send time while it is still being taken).
- Tests: `test_settings_guard.py` (5; three fail with the guard off) and a
  `job_progress` start test (fails without the fix). 643 tests.

## [1.67.0] - 2026-11-28

- **Setting presets live in the integration.** Corridor + Bedroom started from
  a Room Card (field 2026-11-28) ran with the robots' firmware settings — S7 in
  quiet, S8 mopping with the suction on, S6 one pass: a call without
  `settings` sent no suction, no mop mode and `repeat: 1`, and only the AnyVac
  card knew the presets.
  - Each vacuum has up to 8 presets `{id, label, icon?, fan_speed?, mop_mode?,
    mop_intensity?, repeat? (1–3)}` and a chosen one, stored in
    `.storage/anyvac_presets`. New services `anyvac.set_presets {vacuum,
    presets, active?}` (replaces the list; the choice stays while that preset
    is there, else the first) and `anyvac.select_preset {vacuum, preset}` (id
    or label). The choice is shared by every dashboard and caller.
  - The planner uses the chosen preset for every vacuum and pass that the call
    has no `settings` entry for: suction and passes always, mop mode and
    intensity on a wet pass (a dry pass still forces the water off). An
    explicit `settings` entry still wins.
  - `anyvac.clean`, `anyvac.plan` and `anyvac.edit_job` take `preset`: a name
    or id for every vacuum that has it, or `{vacuum: preset}`. It is resolved
    into the job's settings, so a room added later runs with it too. A name no
    vacuum has is an error; a chosen preset that sets nothing sends nothing
    (no fall-back to the chosen one).
  - The map sensor publishes `presets`, `preset_active` and `presets_set` (the
    card uploads its old config only while this is false).
  - `job_progress.queues[*].items[*]` carry `repeat` and `fan_speed`, so a
    running job shows how many passes each room gets.
  - New module `presets.py` (normalize, find, chosen, settings of a pass).
  - Tests: `test_presets.py` (8; the field case and two others fail with the
    planner's fall-back switched off). 637 tests.

## [1.66.0] - 2026-11-28

- **Vacuum roles: the planner's default, for every caller.** `anyvac.clean
  {rooms: ["Bedroom"], mode: "both"}` without `vacuums` gave both passes to
  S8: the planner only knew what the hardware can do (`mop_signal`), while
  the roles (S6 and S7 vacuum, S8 mops) lived in the AnyVac card's config and
  reached the planner only as the card's `vacuums`. Room Card, automations
  and voice assistants got a different plan than the card.
  - Each vacuum has a role `dry` / `wet` / `both` / `auto` (default `auto` =
    the behaviour from before: what the hardware can do), stored in
    `.storage/anyvac_vacuum_roles`. Set with the new service
    `anyvac.set_vacuum_role {vacuum, role}` or in the options (new section
    "Vacuum roles", one choice per vacuum; written to the same store, not to
    the entry's options, so a role change does not reload AnyVac).
  - Without `vacuums` the planner's candidates for a pass are the vacuums
    whose role permits it AND whose hardware can do it. An explicit `vacuums`
    still wins, as does a `pin` (a pin never wins over the hardware or over
    the call's own `vacuums`). The wet pass is gated on the dry pass of the
    room as before. A room added to a running job without `vacuums` follows
    the roles too.
  - The map sensor publishes `role`, `role_set` (the user chose it — the card
    uploads its old `clean_type` config only while this is false) and
    `role_effective` (`{dry, wet}` the planner will use).
  - New module `roles.py` holds the one rule (role AND hardware); the planner's
    `_capable` uses it.
  - Tests: `test_planner_roles.py` (the acceptance case S6 = dry, S7 = dry,
    S8 = wet → dry S6/S7, wet S8; 4 of them fail with the roles switched off),
    `test_options_vacuum_roles.py` (form serializes through `probatio` like
    HA's API, the submit writes the store and not the options). 629 tests.

## [1.65.4] - 2026-11-27

- **S7 vacuumed the Bedroom with the mop down and the water on.** Its
  firmware goes back to its own settings (vacuum and mop, water mild) when a
  task closes, so the runner applies the item's settings again right after the
  robot takes the next room, and checks them. HA restarted a minute after S7
  took the Bedroom (field 2026-11-27, 10:23:23 → 10:24) and that send-again
  never ran: the restored job only marked the room active. After a restart the
  runner now applies and checks the settings of the room under way again (a
  change the user made on the robot was already taken into the item, so that
  is what gets applied).
- **The battery model counts what drains it: the suction.** A clean with the
  fan running is "dry" with or without the mop; "wet" is mopping with the
  suction off. S7's vacuum-and-mop run was learned as "wet" at 0.79 %/min —
  the same as its dry rate — and would have been used for real mopping. The
  kept samples are replayed with the new rule once (S7's "wet" sample becomes
  a "dry@max_plus" one); a wet item with the fan on is timed at the dry rate.
- **A robot that stopped on its own error says so.** New attribute
  `vacuum_error` (the `RoborockErrorCode` name, e.g. `no_dustbin`, field
  2026-11-27: a badly seated dustbin) and `job_progress.queues[*].robot_error`
  while the robot is in the error state. The room under way stays active until
  it is fixed and resumed, as before; the card now shows why the robot waits.

## [1.65.3] - 2026-11-27

- **Queued rooms kept the times from the moment the job started.** A room's
  estimate was written into the queue once, so a job started on old values
  kept showing them (and the finish time built on them) even after the
  learning had changed (field 2026-11-27, ~357 min left with the new values
  already learned). Each queued room now reads the current learned time
  (per pass, × the passes it is cleaned with) whenever the queue changes; a
  room under way or done keeps its value.
- **A run that was already going at a restart no longer teaches a room.** Its
  first part was missed, so the room looked done in a minute (S8 Corridor:
  1 min, 100 %, field 2026-11-27). Such a run still draws the path and
  finishes the job, but it writes no time, no completion % and no reach mask;
  `calib_debug` says "started before a restart".
- **The plan no longer charges a robot for nothing.** Until a robot is
  measured, the plan used 0.65 %/min for mopping — S8 really takes 0.27
  %/min — and put two charging stops (72 + 42 min) into its queue that it
  never needed (field 2026-11-27, ETA 15:07). The starting values are now
  what the field measured: 0.7 %/min vacuuming (S6 0.69, S7 0.81) and 0.3
  %/min mopping. The robot's own measurement replaces them as before.
- **Charging stops are published.** `job_progress.queues[*].planned_stops`
  (docs/52 §9.4) was always empty; it now lists every charge the timing model
  put in: `{type: charge, before_item, est_min, to_pct, start_at, finish_at}`.
  The card shows it above the room it is for.
- **Battery measuring survives a drive and a restart.** The drive to the next
  room of the same clean (`returning_home` between two tasks, up to 2 min) no
  longer ends the measuring segment — S6 cut its clean into one segment per
  room, and none was long enough to teach. The open segment is saved with the
  learned rates, so a restart of Home Assistant no longer loses it (field: 20
  min of S6 lost at 10:25).
- **Mop washes are measured per robot** (new `wash_min` attribute): a wash in
  the dock (the pre-wash) and one inside a task (drive to the dock + wash).
  The timing model uses them instead of the fixed 3 / 2.25 min, and the
  pre-wash starts that long + 30 s before the room is ready, not 4 min (field
  2026-11-27: the S8 pre-wash took 5.2 min and S8 waited 2.6 min for it).
- **A start from the dock costs its real time.** The command reaches the
  robot, it backs out and finds itself: ~1.1 min dock → Bathroom for S6 and
  S8 against ~0.3 min along the floor (S6: 31 s from the command to the first
  cleaning state). Each robot's measured overhead (measured − floor, over the
  rooms it was measured going to from the dock, at most 2 min) is added to its
  starts from the dock into rooms not measured yet.
- **One slow drive no longer sets a travel time.** A transit was an average
  where each new one weighed 40 %, so one drive slowed by another robot (field
  2026-11-27: S8 met S6 in the kitchen, Bedroom → Corridor 1.4 min instead of
  ~0.4) set the time for days. The last 5 drives per pair are kept and the
  lower middle one is used — a drive can only come out longer than the way,
  never shorter. The start overhead from the dock takes the same middle value.
  Stored values from before become the first sample.
- **Device lookup without the deprecated call.** `device_registry.async_get_device`
  (removed in HA 2027.8) is replaced by `async_get_devices`.
- **`anyvac.reset_learning` can convert instead of delete:** `legacy_passes`
  (1–3) divides the estimates learned before 1.63.0 — one value for all passes
  of a clean — by the passes they were cleaned with, so they become per-pass
  values like every estimate learned since. Once only; values learned per pass
  are untouched. Optional `duid` limits it to one robot.

## [1.65.2] - 2026-11-27

- **Travel was empty until the first clean.** The room geometry the travel
  table comes from was built only while a robot cleaned, so `travel_min` was
  empty with every robot docked and the first plan had no travel in it (field
  2026-11-27). It is built when the map changes now, cleaning or not.
- **A room added to a running job ignored the job's roles.** The card starts a
  job with `vacuums` (dry = S6 + S7, wet = S8), but `edit_job add` planned
  without it: an added Bedroom went dry to S8 and wet to S7, which has no mop
  washing (field 2026-11-27). The job now keeps the limit it was started with
  (also across a restart) and plans added rooms with it; `edit_job` accepts its
  own `vacuums` too.
- **The timing model now takes rooms the way the runner does:** the room under
  way first, then the first room in queue order whose dry pass is done, and
  only when none is ready, the one that gets ready first. It used to run each
  queue strictly in order, so after a re-plan S8 was timed to start the
  Bathroom it was already mopping after the Corridor and the Kitchen (field
  2026-11-27, times an hour off in the queue). The plan shows each queue in
  the order it will run; "back home" in the plan score counts from the room
  that ends last in time.
- **Estimates learned before 1.63.0 are no longer multiplied by the passes.**
  They were whole cleans with every pass in one value; 1.63.0 read them as one
  pass and doubled them for a 2-pass preset (field 2026-11-27: "402 min left"
  for about two hours of cleaning — S6 did the Bathroom on 2 passes in 5 min
  against a stored 4). Such values are marked when loaded (store format 2) and
  used as they are; the first per-pass measurement of that room replaces them
  instead of being averaged in. Estimates keep one decimal now (a small room
  takes 2–3 minutes per pass).
- Tests: 605.

## [1.65.1] - 2026-11-26

- **Battery rates are measured between level changes**, not between the ends
  of a segment. The level is a whole number, so a segment starts and ends
  anywhere inside a 1 % step — up to ~1.7 min of error at each end at 0.6 %/min
  (~30 % on a 10-minute segment). Now: the time of each level change, the rate
  from the first change to the last. The change is timed on the Roborock push
  that carried it (the listener runs on every push), with the map snapshot as
  the fallback. Test: 1 % every 100 s with snapshots at their own 45 s phase
  reads 0.600 %/min (the old way: 0.561).
- Tests: 602.

## [1.65.0] - 2026-11-26

Card unchanged (1.62.1). The battery part of docs/53 (§5).

- **AnyVac learns each robot's battery** from ordinary use: the drain in %/min
  while cleaning, per kind (dry / wet) and per fan speed, and the charging speed
  below and above 80 % (charging slows there). Measured in segments of one
  activity (at least 3 min and 2 %); every accepted segment is also kept as a
  sample (date, kind, setting, rate — up to 300) for the battery-health estimate
  planned later. Stored in `.storage/anyvac_battery`; published as
  `battery_model` (`{drain, charge, samples}`). Until measured: 0.55 / 0.65 %/min
  (dry / wet), charging 0.8 / 0.3 %/min.
- **A room is sent only when the battery stays at or above 25 % after it**,
  travel included. Otherwise the robot charges first — to 20 % (the firmware's
  return level) + what the rest of its queue needs + 3 % (P1), at least enough
  for that room — and then goes on; a robot stopped away from the dock is sent
  home. A robot already at full charge goes anyway (the firmware recharges and
  resumes on its own). The 30 % start minimum stays.
- **The timing model knows it too:** a charge stop and its duration are in the
  plan, the order search and the live `job_progress` finish time.
- Tests: 601 (charging speed below / above 80 %, drain per fan speed, P1 target,
  learning from snapshots and too-short segments, a charge stop in the
  timeline, the runner waiting for the charge and sending a stopped robot home).

## [1.64.0] - 2026-11-26

Card unchanged (1.62.1). The order planner of docs/53 (§1–§4); the battery
part (§5) follows in 1.65.0.

- **Travel between rooms.** Each robot gets a travel table from its own map:
  the shortest way along the floor (BFS on the 50 mm room grid) between every
  room and the dock, at ~0.3 m/s; worked out in the executor when the map
  changes. Measured travel replaces it: from the command to the first snapshot
  of the robot cleaning its target room (a mop wash on the way does not count),
  averaged per robot and pair of places, stored in `.storage/anyvac_transit`.
  Published as `travel_min` (`{from: {to: minutes}}`, `dock` included).
- **The timing model counts travel** (`simulate_queues`): to the first room
  from where the robot is, between rooms, and from the dock after a wash or a
  wait. Plans and `job_progress` now include it, so times run a little longer
  than before and closer to reality.
- **The plan searches for the order** that ends the whole job soonest (ties:
  every robot back home soonest, then the earliest finishes): every order up to
  6 rooms per robot and pass, single moves above that, and moving a room to
  another robot that can do it — never a room the user pinned. Each candidate
  is scored by the same model as the ETA. Small dry rooms first, no driving
  back and forth, dry rooms the mop robot needs soon — all of it falls out of
  that one rule instead of hand-written sorting.
- **Re-planning while cleaning** (docs/53 §4.4): when a robot is free, the
  rest of its queue is put in the best order again with the times measured so
  far. Rooms moved by hand (P2) keep their place; batch robots keep the app's
  order.
- Tests: 593 (travel along the floor, measured travel and a wash on the way,
  where the robot is, no zigzag, small dry rooms first, pins, re-planning and
  a room placed by hand).

## [1.63.0] - 2026-11-26

Card unchanged (1.62.1). Two pieces of docs/52 §5a.

- **Pre-wash while waiting.** A wet robot that waits in the dock for the dry
  pass of its next room now washes its mop about 4 minutes before that room is
  expected to be ready (`app_start_wash`), so it leaves as soon as the dry
  robot is out instead of washing first (~3 min). Only when the dock washes
  (a wash mode is known), the job is room by room, and the mop is not clean
  already. The expected time comes from the same model as the plan and
  `job_progress`. The ETA already counted the wait and the wash as
  overlapping; now the robot does it that way.
- **`mop_dirty`** on the sensor: has the mop mopped since the dock last
  washed it (`null` until seen after a restart). A clean mop gets no pre-wash,
  and the plan leaves out the wash before its first wet room.
- **Estimates per pass and per mop route.** A room's learned time is now per
  pass; the plan multiplies it by the item's `repeat`. A wet pass also learns
  per mop route (`wet@deep_plus` next to `wet` in `rooms_estimate`) and the
  plan uses it when the preset's mop mode has a sample. Field: S8 Living room
  on 2 passes was estimated at about half. Values learned before this release
  were whole cleans, mostly of one pass; they are reset with 2.0.0 (docs/52 R4).
  `anyvac.reset_learning` with `kind: wet` also clears the route entries.
- Moved the live robot model of `job_progress` to `planner.live_robot_model`
  (shared with the runner), no change in output.
- Tests: 582 (pre-wash timing / once / clean mop / no washing dock, per-pass
  and per-route estimates and learning).

## [1.62.1] - 2026-11-26

Pairs with card 1.62.1. Field fixes: on 2026-11-26 the queue vanished mid-clean
and new jobs could be started (not the laptop going to sleep).

- **A chained room was blocked as "command not accepted" while the robot
  cleaned it.** S8 took Living room on its way home from Kitchen (22 s), but its
  map kept listing Kitchen's segments for over 45 s. The acceptance check
  wanted the new segments, blocked the room, and — it being the last open item —
  ended the job: no queue in the card, Start enabled again, and the path of the
  job wiped by the next task. Now a robot that was free when it got the command
  and is cleaning while its map still shows the segments it had **before** the
  command counts as having taken it.
- **Safety net:** a room blocked as "command not accepted" that the robot then
  reports cleaned becomes done, and the job does not end while such a robot is
  still cleaning.
- **Runner timers ran in a worker thread** (`async_call_later` with a plain
  function): every acceptance re-check and retry raised `RuntimeError` and was
  lost (12× in the log). They are HA callbacks now.
- **`map_entity`** on the sensor: the Roborock image entity of the robot's
  current map (Roborock keeps one per saved map, all of them live). The card
  uses it.
- Tests: 576 (stale-map acceptance, late completion, callback timers — the
  first two fail without the fix; `map_entity`).

## [1.62.0] - 2026-11-26

Pairs with card 1.62.0 (the queue while cleaning, service points in the robot sheet).

- **`waits_for` on queued wet items** (`job_progress.queues.*.items[]`): the
  vacuums whose dry pass of the same room is not over yet — the wet gate the
  runner already applies (docs/52 §3.1.4), now visible so the card can show
  "after S7". A blocked dry pass opens the gate, as before.
- **`anyvac.edit_job` `retry`**: blocked rooms go back into their vacuum's
  queue where they were (e.g. after filling the water tank) — the card's Retry.
  `mode` picks the pass; without it both. Response lists them in `retried`.
- **`anyvac.set_service_point` `from_name`**: rename a point without giving it
  a new place (no x/y, no `here`), or move it with them. The card never
  computes robot mm, so it could not resend the old point itself.
- Tests: `waits_for`, retry against the fake fleet, rename; 571 in total.

## [1.61.0] - 2026-11-25

Card unchanged (1.60.0); the card's buttons for it come after the mockups.
Contains 1.60.2 when both are published together.

- **Service points** (user request 2026-11-25, docs/52 §5 item 7). A named
  point per vacuum — say S6 parked by the trash bin so it can be emptied,
  then sent home. `anyvac.set_service_point` saves it from a map click (robot
  map % or home-frame px, like `goto`) or from where the robot stands now
  (`here: true`); the same name replaces it, up to 8 points per vacuum.
  `anyvac.go_to_service_point` sends the robot there (`app_goto_target`) and
  is refused while the vacuum still has rooms queued, sent or being cleaned
  in a running job. `anyvac.remove_service_point` deletes one or all. Kept
  in the robot's own mm (`.storage/anyvac_service_points`), so going there
  needs no conversion; valid until the robot re-maps.
- Sensor attribute `service_points`: `[{name, x, y, px, home_px, room}]` —
  the point in the robot's image px (v2) and the home frame (v3), and the
  room whose bbox holds it. Updated as soon as a point is saved. Not
  recorded.
- Tests: 10 for points, parsing, the room lookup, the job check; 568 in total.

## [1.60.2] - 2026-11-25

Pairs with card 1.60.0 (card unchanged). Settings changed during a job.

- **Settings changed on the robot are kept for the rest of the queue** (user
  request 2026-11-25). The presets set each room's start; once the robot took
  a room and its settings were checked, a change of fan, mop intensity or mop
  mode made on the robot (Roborock app, the card, a button) is taken over by
  that room and by every room of the same pass still in the vacuum's queue.
  Only while the robot really cleans — the firmware's own resets come when a
  task closes (S7 MaxV's water on the way home) and are ignored. Items carry
  `watch` (the robot's mop selects) and `baseline` (what was checked).
- **`anyvac.edit_job` `settings` alone** (without `add`) changes the settings of
  the listed vacuums' rooms still to come and of the room each one cleans now,
  applied right away — no remove and add needed.
- Tests: a setting changed on the robot (fails without the fix), a firmware
  reset while returning, `edit_job` settings; 558 in total.

## [1.60.1] - 2026-11-25

Pairs with card 1.60.0 (card unchanged). Fixes from the first field test of the
room-by-room jobs (2026-11-25, S6 Kitchen + S7 Bathroom dry, S8 mopping).

- **Fixed: two robots could be sent into one room.** Corridor's dry pass was
  removed and added again with `anyvac.edit_job`; in between the wet gate
  opened, S8 took Corridor, and the re-added dry pass would have sent S7 into
  the room S8 was mopping. A robot now never gets a room another robot was
  sent to or is cleaning (docs/53 P4); it takes it once that robot is out.
- **Fixed: a room was learned before its last seconds arrived.** S7 MaxV's
  Bathroom read 71 % and was not calibrated: the task closes when the robot
  turns home, but S7's map with the room's last seconds came after that state
  change. The task is still reported (`anyvac_clean_finished`) at once, so the
  next room goes out without delay; calibration and completion % now wait for
  the next map snapshot (or the next room, the dock, at most 60 s), and that
  tail is still counted for the room. `calibrated` moved from
  `anyvac_clean_finished` to the coordinator's `anyvac_run_finished`.
- **Settings are applied again the moment the robot takes the room** (was 6 s
  later). S8 vacuumed the start of Corridor at its default fan in the meantime.
  The check after 20 s still catches the mop mode the firmware resets ~15 s in.
- Tests: two robots in one room, the late tail after the return edge (both
  fail without the fix).

## [1.60.0] - 2026-11-25

Pairs with card 1.60.0. Published as 1.60.0 (1.58.0 was prepared but never reached Home Assistant). First part of 2.0.0: the clean queue is held by AnyVac,
one room per command (docs/52). Based on three hardware tests on S6, S7 MaxV and
S8 MaxV Ultra on 2026-11-25 (docs/52 §6–§8).

**Why.** The firmware silently ignores a new `app_segment_clean` while it cleans
or washes (the service still reports success), restarts the room from zero after
a swap, and goes back to its default settings whenever a task closes. A batch
sent at the start could therefore not be changed, its settings drifted, and a
learned time could mix two rooms.

- **Room-by-room jobs.** `anyvac.clean` builds a queue per vacuum and the new job
  runner (`jobrunner.py`) sends one room at a time: the next room as soon as the
  robot turns home (measured gap ~20 s), a wet room only after the dry pass of the
  same room. Each item goes `queued → sent → active → done | blocked | removed`.
  Interim order until the planner (docs/53): dry rooms shortest first, wet rooms
  in the order their dry pass ends.
- **The command is checked.** A robot must start the sent room within 45 s
  (`target_segments` or an active state); otherwise it is sent once more, then the
  room is `blocked` ("command not accepted") and the queue goes on.
- **Settings are sent again after the robot took the room.** S8 resets fan and mop
  mode when it takes a task, S7 MaxV resets the water at the end of one. Selects and
  fan are applied before the command and again ~6 s after acceptance, then checked
  against `mop_signal` / the select states (fan, water off for a dry pass), with
  one more try; what still differs is a job warning.
- **Mop washing between rooms.** The firmware counts its wash interval inside one
  task only. With the app set to wash after every room (or a washing dock whose
  setting cannot be read) the robot docks and washes after each wet room before
  the next is sent; washing by time, AnyVac counts the mopping across rooms and lets
  it dock once the interval is reached. Read from `dock_status.smart_wash_enabled` /
  `wash_interval_min`.
- **Battery:** a docked robot below 30 % is not sent (the firmware refuses a forced
  start); it goes when charged. The full battery model comes later (docs/53 §5).
- **Rooms the robot could not clean are `blocked` with a reason** (`water_shortage`,
  `error`, `could not reach the room`) and listed in the vacuum's report.
- **`anyvac.edit_job`** (new): `add` / `remove` rooms, `move` a room in its vacuum's
  queue (marked manual), `pin` a room's pass to another vacuum. A queued room just
  changes in the queue; the room a vacuum is cleaning is left right away (`pause`,
  then the next room, or home when nothing is left) and nothing of it is learned.
  Without a running job, `add` starts one. A batch already sent cannot be changed.
- **Batch option:** vacuums listed in `batch` (on `anyvac.clean` / `anyvac.plan`) get
  all their rooms in one command, in the order set in the Roborock app — now read
  from the robot (`get_clean_sequence`, cached for an hour), not kept by hand.
- **Reports per vacuum (docs/52 R6).** `anyvac_run_finished` fires once per vacuum
  when its part of the job is done — `vacuum`, `entity_id`, `duid`, `job_id`, `kind`,
  `started_at`, `finished_at`, `duration_min`, `battery_used`, `rooms`,
  `rooms_result` (per room: kind, active minutes, completion, passes), `blocked`.
  New `anyvac_job_finished` after the last vacuum. Before, reports came only after
  the whole job, with the last robot's data.
- **A job survives a restart (R3).** Saved in `.storage/anyvac_job` on every change
  and resumed: a robot still on its room carries on, a docked one gets the
  unfinished room again (rather than skipping it), a robot running something else
  stops the job with a warning. Jobs older than 6 h are dropped. Unloading or
  reloading the integration keeps the saved job; `anyvac.cancel` and the end of a
  job clear it.
- **One measurement per task (docs/52 O3).** The end of a task is the edge into
  `returning_home` (unless the battery is at 25 % or less — that is the firmware's
  recharge trip) or the fall of `in_cleaning`: field history of 2026-11-25 shows
  `in_cleaning` stays on while the robot drives home and while the dock washes the
  mop. Calibration, completion % and `anyvac_clean_finished` (now with
  `rooms_result`, `battery`, `water_shortage`) happen at every task end, so a
  learned time never mixes two rooms (field: S6 Corridor 5 → 6 min from a swap).
  `anyvac_room_done` for the task's room also fires at its end. The drawn trace
  still stitches across the whole job (docs/27). The deferred harvest of docs/36
  (`_run_pending`) is gone.
- **`job_progress` v2** for the card: `schema: 2`, `job_id`, `queues` per vacuum
  (`mode`, `state`, `items` with `state`, `pct`, `est_min`, `start_at`, `finish_at`,
  `reason`, `manual`, and `wash`). Every time comes from one model,
  `planner.simulate_queues`, used both for the plan and live — so an edit or a slow
  room moves the finish time at once. All v1 fields stay.
- **ETA:** chaining gaps, docking to wash, the wash before the first wet room and
  the washes inside a long room are now in the estimate; by-room washing was
  missing before.
- Fixed: the "asked for 2 passes, the robot reports 1" warning right after a start
  (the status still showed the previous task); passes are only compared while the
  item runs with its own segments.
- Fixed: a mop carriage that is down while the water is off (S7 MaxV dry pass) no
  longer counts as wet evidence (`water_off` from the status).
- Fixed: `services.yaml` did not parse since 1.57.0 (`data:` in a plain description
  of `upload_asset`), so Home Assistant showed no AnyVac service descriptions. New
  test parses it and checks it lists every service.
- The clean-finished blueprint now triggers on `anyvac_run_finished` (one
  notification per vacuum, not per room) and offers `{{ blocked }}`; an unedited
  copy installed by an earlier version is replaced on start.
- **Removed:** `anyvac.set_room_sequence` and its stored order (docs/52 O1;
  `room_sequence` on the sensor stays empty), the progressive pool dispatch of
  docs/23 (`BATCH_WAIT_*`), the 3 h job timeout (now 6 h).
- Tests: fake fleet modelled on the measured firmware (`tests/_fake_robot.py`);
  runner, lifecycle/edit/restart, `job_progress` v2, per-task lifecycle and timing
  model rewritten (files keep their names); 553 in total.

## [1.57.1] - 2026-11-24

Pairs with card 1.57.0 (card unchanged). Reach mask fixes from the first field days.

- **Fixed: the reach images went blank after every Home Assistant restart.** The first poll after a restart read the vacuum from the coordinator's previous data, which does not exist yet; it found nothing to render, stored the render signature anyway and never rendered again until the next recorded clean. The poll now renders from its own fresh device. Live: `image.*_reach_mask` turned `unknown` at each restart (2026-11-21 19:20, 2026-11-23 20:05, 2026-11-24 01:47) although the records were stored.
- **Fixed: records went stale after the robot's next map upload.** 1.57.0 compared the map header's `map_index` as if it were a map slot; it is a counter that moves with every upload (live values 3888 / 1583 / 5905), so only the rooms of the very last clean were ever drawn. Staleness now checks the room's `segment_id` and whether the record still lies on the room's current bbox (at least 60 % of the record's bounding box within the room bbox widened by 300 mm). A map deleted and redrawn at a new origin or rotation is caught even when it reuses the same segment ids; one that lands where the old one was keeps its records, which still fit. Existing records become current again without a new clean.
- Tests: `test_reach.py` +3 (map_index counter, record off its room, first poll after a restart), all three fail on 1.57.0.

Home frame (docs/40) — validated on the four real maps, three fixes:

- **Fixed: a different place was merged into the flat's frame.** The one-room cellar ("S7 Bunker", 68 m2, one open rectangle) registered onto the 53 m2 flat at covered 0.72 / IoU 0.67 — past the floor-only gate (0.6 / 0.4) — and its floor was merged in. Floor blobs cannot tell two places of similar outline apart. New structural gate `homeframe.wall_conflict`: of the walls one map has where the other map also knows the area, the share that lies inside the other map's open floor (both directions, the larger counts; walls the other map never saw are ignored, so partial maps are not penalised). Measured: same flat 0.21–0.31 robot to robot, up to 0.41 against a frame two robots built; cellar vs flat 0.72–0.76. Gate 0.55. Published as `registration.wall_conflict`.
- **Fixed: robots of one flat ended up in private frames.** Registrations ran concurrently, each on a snapshot taken before the others' results landed: on a fresh start every robot saw no frames and founded its own (S8 and S7 MaxV), and continuity then kept each one in its private frame for good (a map always matches itself). Registrations now run one at a time for all robots (a waiting robot retries on the next poll), and a robot alone in its frame joins a shared frame that passes the gate; the frame it leaves empty is marked stale.
- **Registration no longer re-runs on every map upload.** The cache key was the raw map hash plus the header's `map_index` counter — both change with every upload of a cleaning robot (trace, position), so the FFT registration (~1 s per candidate frame) ran every few seconds during a clean. The key is now the decoded floor/wall grid (`homeframe.grid_signature`, ~1 ms to decode); the registration runs only when the floor plan changed.
- **Existing frames are rebuilt once.** Frames stored by 1.57.0 or older may hold the merged-in cellar and the private frames, which do not heal by themselves; they are dropped on load (`gate_rev` in the store, a WARNING in the log) and rebuilt from the current maps within a few polls. Frame ids change: a floorplan snapshotted from a home frame (`crop_box.frame_id`) or calibrated against one (`home_anchors`) needs to be redone; per-vacuum seating is not affected.
- Validated offline on the four real raw maps with the production `_compute_home_frame_result` (orders S6→S8→S7 MaxV→Bunker and Bunker→S7 MaxV→S6→S8, also from the reproduced field state): S6, S8 and S7 MaxV always share one frame, the Bunker always gets its own. Rotations agree with an independent room-name Kabsch fit (S8 onto S6 90.7° vs 90°, S7 MaxV 180.0° vs 180°).
- Tests: `test_home_frame_wall_gate.py` (7, synthetic flat with interior walls vs an open room of the same outline), `test_home_frame_lifecycle.py` cache-key tests rewritten for the grid key and serialisation (+1); 545 in total.

## [1.57.0] - 2026-11-21

Pairs with card 1.57.0. Completes docs/51.

- **Reach mask on the home frame.** A second image entity per vacuum, `image.<vacuum>_reach_mask_home`: the same records on the vacuum's home-frame canvas (the frame's own px space, `*_home_px` / `crop_box.frame_id`), through the same transform as every `*_home_px` attribute (probed as one affine from `mm_to_home_px`). Empty without a registration. `reach` attribute gains `home_entity_id`, `home_frame_id`, `home_ready`. `anyvac.export_map_guide` with `frame: "home"` now draws the `reach` layer for every vacuum of the frame.
- **New service `anyvac.floorplan_scale`** (response-only): mm per floorplan unit (width = 100) from the floorplan's `crop_box` (cut from a vacuum map: crop width over the map's px-per-mm; from a home frame: `cell_mm / scale` per home px) or its `home_anchors` + `aspect` (least-squares similarity scale, no mirroring). `null` for a floorplan with no known scale. Lets the card take furniture sizes in centimetres while the geometry stays in the backend.
- **New service `anyvac.upload_asset`** (administrators only, response-only): stores a base64 image (`.webp`, `.png`, `.svg`, `.jpg`; at most 2 MB; a `data:` URL prefix is accepted) in `config/www/anyvac/furniture/`. The name is reduced to a plain file name; a clash gets `_2`, `_3` … unless `overwrite`. Raster files must decode with Pillow, SVG must contain `<svg`. Returns the same item shape as `list_assets`.
- README: reach mask entities, the `reach` attribute and the new services.
- Tests: `test_floorplan_scale_and_upload.py` (14), `test_reach.py` +4 (home affine, home raster position, no registration, home image entity).

## [1.56.0] - 2026-11-21

Pairs with card 1.56.0.

- **Reach mask (docs/51 §2).** After every finished run, each room the run really cleaned and swept at least 80 % of (the reachable floor from docs/45) gets its mask REPLACED: the robot's swept footprint (175 mm disc along the trajectory) in that clean — the edge is where the body reached, the holes are where it never fitted (under furniture). A cancelled or half-finished clean never overwrites a good mask. Per robot and room, so the masks fill in from ordinary cleans (no more forcing one robot through the whole home on one battery) and one complete clean of a room picks up moved furniture. Stored in `.storage/anyvac_reach_masks` (a packed bitmap per room, a few KB).
- Stale records: each record keeps the room's `segment_id` and the map index. When the map is deleted and redrawn in the Roborock app the new segment ids no longer match, the old record stops being drawn and the next complete clean of the room replaces it.
- New `image` entity per vacuum, `image.<vacuum>_reach_mask` (diagnostic): the union of the current records rendered on the robot's OWN map canvas (same size and pixel space as its Roborock map image), transparent outside. Served through Home Assistant's image entity (access token), deliberately not as a `/local/` file — it is the floor plan of your home. Not attached to the Roborock device, so cards that auto-pick the vacuum's map image are not confused by a second image there. Re-rendered only when the records, their staleness, the calibration or the canvas change, in the executor, only over the window the mask covers.
- Map sensor attribute `reach`: `{entity_id, updated, rooms: {room: {at, floor_pct, kinds, stale}}}` (unrecorded).
- New service `anyvac.reset_reach` (`duid`, `room`, both optional).
- `anyvac.export_map_guide` gets a `reach` layer (one vacuum, same crop as the other layers; ignored with `frame: "home"`, which has no reach rendering yet).
- Tests: `test_reach.py` (16).

## [1.55.0] - 2026-11-21

Pairs with card 1.55.0.

- New service `anyvac.list_assets` (docs/51 §1.4): lists the images in `config/www/anyvac/furniture/` (`.webp`, `.png`, `.svg`, `.jpg`) with their `/local/` URL, size in bytes, modification time and pixel size, for the card's Visual editor Furniture tab. Creates the folder on first use. Non-recursive; hidden files, non-images and links pointing outside the folder are skipped. Administrators only (same rule as the other file services).
- Furniture itself needs no backend change: it is saved inside the card-level `image_base` override of `anyvac.set_floorplan_seat`, which already stores that record as-is.
- Tests: `test_list_assets.py` (7); `test_admin_services.py` updated.

## [1.54.1] - 2026-11-14

- Diagnostics for the passes (`repeat`) of a clean: every dispatched command is logged with its params (INFO), and a couple of polls after the dispatch the robot's reported number of passes is compared with the requested one. A mismatch is a warning on the job (`job_progress.warnings`) - found when S6 ran one pass although `repeat: 2` was sent. A robot that reports nothing is only logged.
- A pre-clean select of a robot that cannot mop (S6 `mop_intensity`, always "unknown") no longer raises a job warning on every start; the same failure on a select that has a value is still reported.
- Tests: `test_run_kind.py` (inert select, repeat verification); job-runner test fakes got `async_create_task`.

## [1.54.0] - 2026-11-14

- G: Czech translation (`translations/cs.json`): config flow, options and the user-facing services (clean, plan, goto, zone_clean, cancel, select_rooms, pin_room, set_layers, set_room_sequence, reset_learning, dock_*) with their fields. Untranslated services/fields fall back to English. Diagnostic services stay English.
- Test: `tests/test_translations.py` (cs covers every en config/options string with the same placeholders; translated services and fields exist in `services.yaml`).

## [1.52.3] - 2026-11-14

Card unchanged (1.52.0). Audit plan 1.51.5, steps D1, D2 and D4.

### Fixed

- **The live position poller no longer writes a database row every 3 seconds.**
  An answer that moved nothing changed only the `live_stats` counters, and
  pushing those was a `state_changed` per answer — 47 recorder rows in 3.5
  minutes on 10 November, every one with the same stored attributes. Such
  answers now ride along with the next real update or the regular poll. The
  counters in the card's debug view therefore refresh a little less often while
  the robot stands still.

### Changed

- **The local-RPC code behind the live poller has its own module,
  `localchannel.py`.** It lived in `localprobe.py`, whose header said "DEBUG ONLY,
  nothing here is used by the pipeline". The module now lists the python-roborock
  internals it touches, and `tests/test_localchannel_contract.py` checks each one
  against the installed library, so an upgrade that moves them fails a test
  instead of silently switching the live poller off. `localprobe.py` keeps the
  measuring tool (`probe_map_rate`).

### Performance

- **The legacy `path` / `mop_path` are only decimated when they are exposed.**
  With the legacy mm attributes off (the default) the RDP pass over them cost
  20–40 ms per vacuum and poll on the event loop, and the result was dropped.

### Not done

- D3 (does polling `get_dynamic_map_diff` every 3 s disturb the live map in the
  Roborock app?) needs a hardware check; nothing changes until it is measured.

## [1.52.2] - 2026-11-14

Card unchanged (1.52.0). Audit plan 1.51.5, step C4.

### Changed

- **Minimum Home Assistant is now 2026.11.0** (`hacs.json`, README). The old
  `2024.1.0` was never true: `sensor.py` imports `AddConfigEntryEntitiesCallback`,
  which Home Assistant 2025.1 does not have, and the roborock integration's
  `properties_api` that AnyVac reads is far newer. 2026.11 is what the test suite
  runs on.
- `requirements_test.txt` lists what the suite really needs: `pytest>=9`,
  `pytest-asyncio`, `homeassistant>=2026.11`, `numpy`, `python-roborock>=7.22`.

## [1.52.1] - 2026-11-14

Card unchanged (1.52.0). Audit plan 1.51.5, step B3.

### Removed

- **`anyvac.run_job` is gone.** It took a raw list of tasks and called any service
  with any data, and without the caller's context, so it sidestepped the permissions
  of whoever called it. The card never used it (it was never in `services.yaml`);
  jobs start through `anyvac.clean`, whose planner builds the tasks. Automations that
  called `anyvac.run_job` directly must switch to `anyvac.clean`.

## [1.52.0] - 2026-11-14

Card 1.52.0. Audit plan 1.51.5, block A (docs/49).

### Fixed

- **A dry run is no longer announced as wet.** The S7 MaxV firmware resets its water
  mode in the very state update that starts `returning_home`, and AnyVac only
  remembered the mode while it knew a room name — so a run without one fell back to
  the already-reset knob. The kind of a run is now decided by its real dry/wet
  footprint, then the job's plan, and only last by the mode knob, captured during
  active cleaning (first value held for two polls, whatever the room name).
  `anyvac_clean_started`, `anyvac_clean_finished` and `anyvac_run_finished` carry
  the corrected `clean_type`; the automation that reads it needs no change.
- **The mop-carriage check works.** AnyVac read `is_water_box_carriage_attached`,
  which python-roborock never had, so "mop pad removed → dry" never ran. It now
  uses `water_box_carriage_status`.
- **A first poll without trajectory points no longer loses the next poll.** The
  dry-trace gate could open before any point existed; the next poll's first points
  then hit an `IndexError`.

### Added

- Map sensor attributes `mode_signal` (the water-mode knob — what `clean_type` used
  to show), `clean_type_source` and `last_run` (`{kind, source, finished_at, rooms}`,
  persisted). **`clean_type` itself now describes the running run and is `null` when
  idle.**
- `clean_type` may be `both` (a combined pass). Events also carry `clean_type_source`,
  `kinds` and `rooms_kinds`; `anyvac_room_done` carries `kind` / `kinds`. The
  "Clean finished" blueprint gains `{{ clean_label }}`.
- A pre-clean setting that does not take (for example `mop_intensity: off`) is checked
  after it is applied: a warning in the log and `job_progress.warnings`. The clean is
  not blocked.

### Tests

- 13 new tests (`tests/test_run_kind.py`), including a contract test that every
  status name the coordinator reads exists in the installed python-roborock.
  Full suite: 481 passed (HA 2026.11.1).

## [1.51.9] - 2026-11-13

Card unchanged (1.51.5). Audit plan 1.51.5, steps C1–C3.

### Security

- **`detect_floorplan_fiducials` can no longer read files outside
  `config/www/`.** Its `/local/...` path was joined without resolving `..`, so
  `/local/../.storage/<file>` reached into `config/.storage/`. The path is now
  resolved (including symlinks) and must stay inside `config/www/`.
- **`dump_raw_map` writes to `config/anyvac/debug/` instead of
  `config/www/anyvac/debug/`.** Everything under `www/` is served at `/local/`
  without authentication, and a raw map is the floor plan of your home. The
  service's response now returns the config-relative path. Delete any old
  dumps from `config/www/anyvac/debug/` by hand.
- **File and diagnostic services are admin-only:**
  `snapshot_map_as_floorplan`, `export_map_guide`, `dump_raw_map`,
  `probe_map_rate` and `detect_floorplan_fiducials`. They read or write files
  in the config directory or are diagnostics, and are only used from setup
  flows (calibration, map guide) or by hand. Calls from automations and
  scripts are unaffected. Everything the card uses in normal operation —
  cleaning, planning, Pin & Go, zones, dock actions, room selection, layers —
  stays open to every user.

## [1.51.8] - 2026-11-13

Card unchanged (1.51.5). Audit plan 1.51.5, steps B2 and B4.

### Fixed

- **Unloading AnyVac now stops a running clean job.** Its event listeners used
  to outlive the config entry, so after disabling or removing the integration
  the next `anyvac_room_done` still sent a robot an `app_segment_clean`. The
  robots finish what they are already doing; rooms still queued are not sent,
  and a warning in the log names the robots involved.
- **Pending data is written on unload instead of after it.** Room history,
  estimates, traces and the other stores are saved with a short delay. On an
  entry reload (any options change) the old coordinator's timers used to fire
  after the new coordinator had loaded the files — overwriting newer data with
  the old snapshot — or the pending write was lost. The coordinator now writes
  every pending store when it shuts down, exactly once.
- **Service calls run under the caller's context.** Everything AnyVac calls on
  your behalf — the job runner's settings and room dispatches (including the
  pool batches sent later from events), `goto`, `zone_clean`, the dock
  actions and `cancel`'s return-to-base — now carries the context of the
  service call that started it. The logbook attributes those actions to the
  user who pressed START, and Home Assistant checks that user's permissions;
  before, each call ran as a new system context.

### Added

- **Removing the last AnyVac entry deletes its `.storage` files**
  (`anyvac_room_history`, `anyvac_paths`, `anyvac_home_frame` and the rest).
  They stay while another AnyVac entry exists. Blueprints are left in place
  because automations may still use them.

### Changed

- The coordinator passes its config entry to Home Assistant explicitly
  instead of relying on the setup context.

## [1.51.7] - 2026-11-13

Card unchanged (1.51.5). Audit plan 1.51.5, step B1.

### Fixed

- **A room could be skipped in a "both" job when two dry robots finished in
  the same poll.** Home Assistant runs every coroutine event listener as its
  own task, so two `anyvac_room_done` events fired back to back ran the job
  runner's handler twice at the same time. Both saw the wet robot free —
  it is only marked busy after `send_command` returns — and both sent it an
  `app_segment_clean`. The robot runs only the last command it receives, so
  the first room was marked dispatched and never mopped. A job's event
  handlers and wait-rechecks now run one at a time, which makes "robot is
  free → dispatch → mark busy" a single step: the second room waits for the
  robot to finish its batch, as it does when the events arrive in separate
  polls. A handler that was queued while the job ended (completed, cancelled
  or timed out) no longer dispatches anything.

### Tests

- The fake event bus in the job runner tests now runs each listener as its
  own task, like Home Assistant. The old fake awaited listeners one after
  another, which is why the race never showed up in the suite.

## [1.51.6] - 2026-11-13

Card unchanged (1.51.5). Audit plan 1.51.5, step A0.

### Added

- **`clean_type_trace` attribute on the AnyVac map sensor (diagnostics).**
  Field report: a dry S7 MaxV run is announced as wet by `anyvac_run_finished`
  and everything built on it. A coordinator simulation found two paths that
  produce this — no room name during the run (so no session clean type is
  captured), or `in_cleaning` still set on the poll where the firmware has
  already reset the water mode for the trip home — and the sensor's attributes
  are not recorded, so which one happens on real hardware cannot be read back
  from history. The attribute keeps the last 8 full polls of a clean, the
  poll where it ends and the 3 after it, then freezes until the next clean
  ends. Each poll lists `in_cleaning`, `status_state`, `transit`,
  `vacuuming`, `room`, `water_mode_name`, `water_box_carriage_status`,
  `fan_speed_name`, the derived `signal`, the session clean type before and
  after the poll, `run_pending` and the dry/wet trace point counts; the edge
  poll also carries `event_clean_type`, the value the finish events were
  built from. `events` lists the `clean_type` of the last 6
  `clean_started` / `clean_finished` / `run_finished` events. Observation
  only — nothing feeds back into tracking, events or learning. Not recorded.

## [1.51.5] - 2026-10-21

Card unchanged (1.51.5).

### Fixed

- **`outline_home_px` of a split room traced only a small island.** Roborock
  marks furniture/obstacle cells inside a segment with an obstacle pixel
  type, so a segment's room cells come back cut into several parts by
  1-cell lines. Measured on a real S8 MaxV Ultra map, every room is split:
  the living room into 23 parts, the kitchen into 16, with the largest part
  holding only 78 % of its cells. The outline tracer walks only the ring its
  seed (topmost, then leftmost cell) lies on; for the kitchen that was a
  15 × 5-cell strip along the top wall, so the outline was a 0.75 × 0.25 m
  rectangle on the top edge of its 3.2 × 4.4 m bbox. The mask is now first
  closed with a 3 × 3 square (bridges gaps up to 2 cells / 10 cm and fills
  the obstacle lines) and then reduced to its largest 4-connected part. On
  that map every room becomes one part whose extent equals its bbox. Pure
  numpy, ~1 ms per room. Fixes the room shape in the card's merged mode, in
  `export_map_guide` (`frame: "home"`) and for every other consumer of
  `outline_home_px`. `bbox_home_px`, `home_room_id` (IoU over the whole
  mask) and room coverage never used the outline and are unchanged.

### Added

- A warning is logged (once per map) when a room's largest connected part
  still holds less than 50 % of its cells after closing, i.e. when one
  outline cannot represent the room.

## [1.51.4] - 2026-10-08

Card unchanged (1.51.0). docs/48 §4.2 — S7 MaxV while cleaning.

### Fixed

- **1.51.3 regression:** the live poller and the probe crashed with
  `KeyError: 'diff'` on the S7 MaxV answer `{"nonce": 0, "result": 2}`.
- **S7 MaxV:** it answers only this, without a `diff`, **also while
  cleaning** — its firmware keeps no diff. Such answers are now counted as
  `live_stats.no_diff`; after 20 in a row (≈ one minute of cleaning) the
  poller stops for that robot until HA restarts
  (`live_stats.unsupported: "no_diff"`). Any real diff resets the count.
  `live_stats.unsupported` is now a reason string (`"method"` for S6) instead
  of `true`.

### Added

- `probe_map_rate`: optional `diff_params` (local transport) — params sent
  with `get_dynamic_map_diff`, to test whether the S7 firmware needs some.
  Diff-less answers are shown raw.

## [1.51.3] - 2026-10-08

Card unchanged (1.51.0). docs/48 §4.2 — S6 and S7 MaxV.

### Fixed

- **S6:** its firmware rejects `get_dynamic_map_diff` ("The method called is
  not recognized by the device"). Such a robot is now marked unsupported and
  never polled again until HA restarts (`live_stats.unsupported: true`);
  before, it retried 3× every 60 s for nothing. Its map keeps the official
  integration's ~30 s.
- **S7 MaxV:** answers `{"nonce": 0, "result": 2}` without a `diff` (seen
  while docked). That is now an empty answer, not a failure — before, three
  of them in a row paused the robot for 60 s.

## [1.51.2] - 2026-10-08

Card unchanged (1.51.0).

### Fixed

- `live_stats` never changed in the browser: the counters were handed to HA by
  reference and mutated in place, so each new state compared equal to the
  previous one. Published as a copy now.

## [1.51.1] - 2026-10-08

Card unchanged (1.51.0). docs/48 §4 — diagnostics for the field report "the
robot still moves every 30 s".

### Added

- `live_stats` on the map sensor: what the live poller's diff requests
  returned (with new points / empty / no local answer / failed), in total and
  since the last full map, plus the last answer's `start`, point count,
  `max_len` and latency.
- `anyvac.probe_map_rate` gets `map_every` (fetch the full map only on every
  N-th sample, 0 = diff only) and, with `transport: local`, a compact diff
  summary per sample instead of the whole answer.

## [1.51.0] - 2026-10-08

Pairs with card **1.51.0**. docs/48. Includes the unreleased 1.50.1 probe.

### Added

- **Live position from the local connection.** While a vacuum cleans and is
  connected locally, AnyVac asks it every 3 s for `get_dynamic_map_diff` —
  measured on the S8 MaxV Ultra to answer locally in 13–142 ms with the
  robot's position and the path points added since the previous request
  (standard Roborock map blocks 8/3/18, decoded in the new `livediff.py`).
  The result is published as the new `live` attribute in px (snapshot and
  home-frame spaces), extending the last full map until the next one
  arrives. The full map (cloud, ~30 s) stays the only source for rooms,
  walls, time attribution, coverage and room confirmation — `live` is
  display-only. A gap in the diff (someone else, e.g. the app, consumed
  points) stops the trace extension but keeps the position; three failures
  in a row pause a robot for 60 s. No cloud traffic: the poller watches only
  the local channel. Option "Live position from the local connection",
  default on.

## [1.50.1] - 2026-10-08

Card unchanged (1.50.0). docs/47 §4.

### Added

- **`anyvac.probe_map_rate`** (debug/diagnostic only). Fetches one vacuum's map
  every `interval_s` (3–60 s, default 10) for `duration_s` (10–300 s, default
  120) and returns per-fetch latency, map size, robot position, trace length and
  whether anything changed, plus a summary (seconds between real changes, new
  trace points and distance moved per change). With `dynamic_diff: true` it also
  sends the undocumented `get_dynamic_map_diff` and reports the shape of the
  answer. Measures whether fetching faster than the official integration's
  30 s is worth building; stores nothing.
- **`transport: local` (default).** python-roborock fetches maps over the
  Roborock cloud only (its map channel is MQTT-only, even with a local
  connection). The probe instead sends `get_map_v1` over the LOCAL connection
  (new `localprobe.py`, reaches into python-roborock's `V1Channel` on purpose,
  guarded) and watches both transports, so each fetch reports whether the
  robot answered locally, uploaded the map to the cloud instead, or not at
  all. `transport: cloud` keeps the official integration's channel. 3 s floor
  and 5 minute cap either way.
  A map that comes back via the cloud is still parsed and measured; every
  sample carries `via`. A JSON answer of `get_dynamic_map_diff` is returned
  whole.

## [1.50.0] - 2026-10-08

Pairs with card **1.50.0**. docs/47. Tested against Home Assistant 2026.10.0
(python-roborock 7.12.0): full suite green.

### Changed

- **The sensor follows the Roborock map instead of its own clock.** AnyVac now
  listens on each Roborock v1 coordinator and refreshes as soon as that
  coordinator's raw map changes. Before, a separate 30 s timer read whatever was
  there, so position and trace lagged the official integration by 0–30 s
  (field-observed 10–30 s). A bare status push does not trigger a refresh: it
  arrives before the new map, and a run end processed against the old map
  would lose the last room's final points (docs/45 §1.2). The 30 s timer stays
  as a fallback.
- **Time attribution and room confirmation count map snapshots, not polls.**
  A poll that sees no new map while the robot is actively cleaning now leaves
  the attribution clock alone, so its time goes to the points the next snapshot
  brings instead of being dropped; in any other state (paused, transit, unknown)
  it is dropped as before. The "same room on two consecutive polls" debounce
  now needs two snapshots — two polls on one map can no longer confirm a room.

### Added

- **`anyvac.dock_resolve_error`** — confirms the dock's latched error, like
  "Resolved" in the Roborock app (a `water_empty` stays latched until then,
  even after the tank is refilled, so the card's attention dot kept showing).
  Uses python-roborock 7.12's `StatusTrait.resolve_error` with the dock code,
  or the raw `resolve_error` command on older libraries; does nothing when the
  dock reports no error.
- `dock_status.dock_error` — the enum name of a set dock error
  (e.g. `water_empty`), `null` otherwise.

## [1.45.0] - 2026-09-30

Pairs with card **1.45.0** (docs/45 — room completion). Version jumps from
1.39.0 to the card's number per the pairing rule.

### Changed

- **A room's % now means "how much of the ordered work is done".** New module
  `coverage.py` replaces the docs/29 method (cells the robot's centre crossed,
  divided by a baseline learned from earlier cleans — which measured "like last
  time", saturated in the first of two passes, and read ~83 % on an empty
  rectangular room). Now:
  - the room is its floor cells from the robot's own raw map (docs/40 decoder),
    only the part a robot body can sweep (morphological opening with the
    robot's footprint) — no learning, furniture changes show up immediately;
  - the numerator is the robot footprint stamped along the trajectory;
  - passes come from the status's `repeat`: pass 1 is measured spatially, every
    further pass as path length relative to pass 1 (pass 1 ends where coverage
    saturates). Verified on a real 2-pass S7 run against the firmware's own
    `clean_percent`: within 10 points throughout.
  - Without a decoded grid (self-test failure) a room falls back to its bounding
    box on the same 50 mm grid.
- **Rooms the robot only drives through never get a number.** The run's
  targets come from the map's `BLOCKS` block (the segments of the running clean,
  present for every segment clean however it was started) united with the job
  scope. A target room becomes the active one only after a dwell — 1.5 m of path
  for the room the configured sequence says is next, 6 m otherwise — so a
  corridor crossed on the way is ignored even in a whole-home clean.
- **The last seconds of a room are no longer dropped.** The firmware refreshes
  the map on the state change, so they arrive in the poll that already reports
  `returning_home` / the end of the run; that poll is now attributed to the
  active room (coverage only, its time stays unattributed as before).
- `rooms_progress[room]`: `dry_pct`/`wet_pct` = completion; new `dry_floor`,
  `wet_floor`, `dry_pass`, `wet_pass`, `passes`, `active`, `done`;
  `*_calibrating` is always `false`; `dry_visited`/`wet_visited`/`total_cells`/
  `*_baseline` removed. Only rooms the run really cleaned appear.
- `rooms_coverage[room]`: `dry`/`wet` = completion of the last run that cleaned
  the room (100 for a room the robot left for the next target, 90+ snaps to 100
  for the room a run ended in), new `dry_floor`/`wet_floor`. New store
  `anyvac_room_completion`; the old `anyvac_coverage_baseline` and
  `anyvac_room_coverage_pct` files are removed at startup (different meaning).
- Time calibration learns only from rooms completed to 100 %; room-done /
  history evidence requires the room to have been really cleaned (≥ 30 % of its
  reachable floor).
- `anyvac.reset_learning`'s `baselines` flag now clears the stored completion %.

### Added

- `coverage_debug` attribute (run targets, active and finished rooms, passes,
  path ignored per room) — replaces `transit_cells`.
- `repeat` and `target_segments` attributes.

### Removed

- The learned coverage baselines (`_learn_coverage`) and `COVERAGE_CELL_MM`.

## [1.39.0] - 2026-09-30

Pairs with card **1.39.0** (docs/44 F2 — the card's hero bar). Version jumps
from 1.31.0 to the card's number per the pairing rule.

### Added

- **`job_progress` attribute** on every AnyVac map sensor (coordinator-wide,
  recorder-excluded). While an `anyvac.clean` job runs it carries `active`,
  `started_at`, `finish_at`, `eta_min_left`, `rooms_total`/`rooms_done` (a room
  is done only when all its passes are), `passes_total`/`passes_done`, one row
  per planned pass (`room`, `kind`, `vacuum`, `state: queued|active|done`,
  `pct`) and a per-vacuum summary (`room`, `kind`, `pct`, `next_room`).
  Without a job it is `{"active": false}`.
  - `eta_min_left` is the larger of the planner's sequence-aware ETA minus
    elapsed time (keeps dry→wet gating in the answer) and the slowest robot's
    own remaining work (its open passes, the active one scaled by live
    coverage) — so a job running late never shows a finish time in the past.
  - `anyvac_room_done` carries no clean type; the first event for a robot and
    room closes its earliest open pass (dry before wet for a both-capable
    robot, which the planner guarantees).
  - Set by `_JobRunner.start()`, marked on `anyvac_room_done`, cleared in
    `finish()` (completion, cancel and timeout alike). Raw `anyvac.run_job`
    task lists carry no plan and never touch it. Not persisted: a job does not
    survive a restart, and neither should its finish time.
- `tests/test_job_progress.py` (9 tests).

### Fixed

- **Restored the `home_room_id` room pairing in `planner.py`** (docs/40 §4.3,
  first shipped as 1.8.0). The working copy's `planner.py` was an older file
  (last changed 2026-08-08) without it, while the rest of 1.8.0 — and its
  tests — were present; `tests/test_planner_home_room_id.py` failed 11/12.
  Rebuilt against those tests: `CleanPlanner.__init__` indexes
  `home_room_owners` (`{home_room_id: {duid: own segment_id}}`) and
  `home_room_id_by_name`; `_duid_owns_room`/`_segment_for` try the robot's own
  room name first and fall back to the pairing, so `assign()`/`build_tasks()`
  consider a robot that knows the same physical room under a different name
  and always dispatch that robot's OWN segment id. Without a home frame
  (no `home_room_id` anywhere) behaviour is unchanged. Also new: a paired
  room's time estimate is looked up under the robot's own room name
  (learned estimates are keyed by it) instead of falling back to the default.
  1 new test; the full suite is green (387 passed).

## [1.31.0] - 2026-09-19

### Added

- **docs/42 §3.3/§9 (fáze I addendum): `anyvac.set_floorplan_seat` /
  `floorplan_seats` gain a card-level-only `room_style` override.** Found
  while implementing the card's Rooms tool (fáze I): the tool's global
  border-width sliders (`room_border_normal`/`room_border_selected`,
  `types.ts`) have no per-vacuum meaning and the Visual editor can be opened
  from a live dashboard, where the card cannot write its own YAML — the same
  reason `appearance`/`rooms` already persist through this service instead
  of a plain config edit. `room_style` is `{border_normal?, border_selected?}`
  (0–12 px, mirroring the editor's existing slider bounds), card-level only
  (`vacuum` omitted; ignored if given — there is no per-vacuum room border
  width), and follows the SAME atomic "no sentinel" contract as
  `image_base`: a dict sets it, `null`/omission clears it. Independent of
  `image_base`/`rooms` within the card-level branch, same posture those two
  already have with each other — a card-level Save that only means to touch
  one of the three must still resend the other two's current draft or they
  get cleared (documented in `AnyVacCoordinator.set_floorplan_seat`'s
  docstring). Defensive re-validation on load (`_parse_stored_room_style`),
  same posture as `appearance`/`rooms`. 20 new tests
  (`test_floorplan_seats.py`), full suite: **365/365 green**
  (`pytest tests/ --ignore=tests/test_planner_home_room_id.py`; that one file
  has its own 11 pre-existing, unrelated failures — see the 1.30.0/1.12.0
  entries below). Purely additive — no breaking change.

## [1.30.0] - 2026-09-19

### Notes

- **Deliberate version jump, no functional changes.** Bumped from 1.13.0
  straight to 1.30.0 at the user's explicit request, purely to leave a
  visible dividing line in the version history at this point in the
  docs/42 rollout (fáze G2/K done, fáze I next on the card) — not a
  release for any code change. This is a one-off exception to the docs/42
  §9 versioning rule ("each phase gets its own version on its own repo,
  card and integration are not paired except at the final 2.0.0 gate") —
  see docs/42 §9 for the note on this exception. Both `anyvac` and
  `anyvac-card` were bumped to the same 1.30.0 together for this one
  marker; normal per-phase, per-repo, non-paired versioning resumes from
  here.

## [1.13.0] - 2026-09-19

### Added

- **docs/42 §4.4/§8 bod 1 (fáze K): `anyvac.set_floorplan_seat` /
  `floorplan_seats` gain a `rooms` override, independent of `map`/
  `appearance`.** A vacuum entry may now also carry a `rooms` key: a map of
  `room_key -> ({map_x?, map_y?, map_w?, map_h?, area_id?} | null)`,
  mirroring the card's `RoomConfig` rect/anchor fields. This is the backend
  half of the upcoming card Rooms tool (docs/42 phase I) — it lets a room's
  position/size/HA-area be dragged and saved from the Visual editor the same
  way seat geometry already is, without waiting on that card work to ship;
  the schema, validation and persistence are usable standalone via the
  service today. `rooms` works both ways `set_floorplan_seat` already
  branches on: `vacuum` given → that vacuum's own rooms (split mode);
  `vacuum` omitted → the card-level shared room list instead (merged mode,
  a sibling of `image_base` on the floorplan entry), same split
  `image_base` already uses.
- **`rooms` has its OWN merge semantics — deliberately NOT the `map`/
  `appearance` "omit the whole field to clear it" convention.** `map` and
  `appearance` are each one atomic override the caller always resends in
  full to keep; `rooms` instead merges per `room_key`: a dict value
  sets/replaces just that one room's override, `null` clears just that one
  room's override, and any room_key not mentioned in a given call is left
  completely untouched — including when the call doesn't mention `rooms` at
  all (e.g. a plain seat-geometry Save from the Seat & Appearance tool never
  touches room overrides). This avoids forcing every room's override to be
  resent on every single-room edit, the same footgun the "no sentinel"
  `map`/`appearance` design has to work around by resending everything.
  Full contract in `AnyVacCoordinator.set_floorplan_seat`'s docstring.
- Defensive load re-validation for `rooms` (`_parse_stored_rooms`/
  `_parse_stored_room`), mirroring the existing `appearance` re-validation —
  a corrupted or hand-edited store drops individual bad rooms/fields rather
  than crashing `_async_setup` or discarding the whole vacuum entry. Applies
  to both the per-vacuum and the card-level `rooms` map.
- 38 new tests in `test_floorplan_seats.py` covering the per-room_key merge/
  clear semantics (per-vacuum AND card-level), schema validation, and reload
  re-validation. Full suite: 345/345 passing.

### Notes

- Purely additive on top of the 1.12.0 nested `{"map": ..., "appearance":
  ...}` per-vacuum shape — not another breaking change. A vacuum entry with
  no `rooms` override behaves exactly as it did in 1.12.0.
- Card support (docs/42 phase I, Rooms tool) has not shipped yet as of this
  release — this version only adds the backend service/schema/persistence.
- **`image_base` and `rooms` are independent of EACH OTHER in a card-level
  call, but neither is exempt from its own resend-to-keep rule.** `image_base`
  keeps its pre-existing atomic "no sentinel" contract (omit or `null` both
  clear it) regardless of whether the same call also sets `rooms`; a
  `rooms`-only card-level Save (e.g. from a future Rooms tool in merged mode)
  will still clear an existing `image_base` override if it isn't resent in
  that same call. `rooms` itself never has this problem (per-room_key merge,
  omission is always "untouched"). See `AnyVacCoordinator
  .set_floorplan_seat`'s docstring for the full reasoning — this note exists
  because the two fields now live side by side on the same card-level entry
  for the first time.

## [1.12.0] - 2026-09-19

### Changed (BREAKING)

- **docs/42 (pre-Phase-H): `anyvac.set_floorplan_seat` / `floorplan_seats`
  now carry an independent `appearance` override alongside `map`, per
  vacuum.** The per-vacuum entry shape changes from a flat seat dict
  (`{rotation, scale, scale_y?, offset_x, offset_y}`) to a nested one -
  `vacuums[entity] = {"map": {...}, "appearance": {...}}` - with `map` and
  `appearance` each independently optional and independently nullable
  (`null`, or simply omitting the key, clears just that half; the other
  is left untouched). This is a breaking change to the store's on-disk
  shape: **there is no migration** - a pre-1.12.0 flat-shaped entry has
  neither a `map` nor an `appearance` key, so it does not match either
  branch and is silently discarded the first time the integration loads
  after this update (same as any other malformed/unrecognised entry -
  the store simply starts empty for any floorplan whose only saved data
  predates this release). Re-aligning after updating is a one-time cost;
  see docs/42 §9 (faze pre-H) for the rationale.
  - New `appearance` schema (all fields optional, 11 total): `hide_map`
    (bool), `overlay_opacity` (0-100), `overlay_blend` (one of `normal`,
    `lighten`, `screen`, `plus-lighter`), `path_color` (hex string or
    `null`), `path_width` (20-300), `mop_path_color` (hex string or
    `null`), `mop_band_opacity` (0-100), `mop_band_width` (20-400),
    `robot_image_on_map` (bool), `robot_size` (40-220),
    `robot_image_rotation` (-180 to 180).
  - `set_floorplan_seat`'s `map` and `appearance` parameters are fully
    independent - a call can set/clear either, both, or neither in one
    request; passing neither leaves both untouched (docs/42 §8 bod 3).
  - `services.yaml` updated with the new `appearance` field.
  - `tests/test_floorplan_seats.py` rewritten in full for the nested
    shape - no old-shape/migration tests remain - with new coverage for
    independent set/clear of `appearance`, `map`+`appearance` together,
    schema validation (including rejecting an invalid `overlay_blend`
    and out-of-range numeric fields), and defensive load-time discarding
    of malformed `map`/`appearance` sub-values (never crashes startup).
  - `schema_version` is unchanged - this is a store-content change, not
    a config-entry migration.

### Added

- Card-side consumer: the `anyvac-card` Visual editor's Seat & Appearance
  tool (card 1.14.0+) saves through this extended service instead of the
  Config editor's Maps tab, which no longer writes these fields directly
  into vacuum config (docs/42 §3/§9).

## [1.11.0] - 2026-09-18

### Added

- **Align mode, Phase B (docs/41 §7): backend override layer for manual
  floorplan seating.** New service `anyvac.set_floorplan_seat` + store
  `anyvac_floorplan_seats` + sensor attribute `floorplan_seats`
  (`_unrecorded_attributes`, `schema_version` unchanged — additive), keyed
  by floorplan identity (`image_base.src`, exactly as the card config has
  it, no normalization) — same precedent as `view_layers`/`room_pins`:
  shared across every dashboard/browser, not per-card state.
  - `vacuum` + `map` sets/clears one vacuum's seat (`{rotation, scale,
    scale_y?, offset_x, offset_y}`, same shape as the card's `vacuums[].map`
    config); `map: null` clears it. `vacuum` omitted targets the
    card-level `image_base` override instead (`image_base: null` clears
    it) — the two never mix in one call (docs/41 §4.6). A `src` entry with
    nothing left in it (no per-vacuum overrides, no `image_base`) is
    pruned from the store automatically.
  - Values are validated (`rotation`/`offset_x`/`offset_y` finite;
    `scale`/`scale_y` finite and > 0 — plain `vol.Coerce(float)`/`vol.Range`
    do not reject NaN/Infinity, so `set_floorplan_seat` gets its own
    `_finite_float`/`_positive_finite_float` validators) and rounded to
    0.01 on save (docs/41 §5 bod 4).
  - `image_base`'s own shape (`crop_box`/`home_anchors`, docs/41 phase G)
    is accepted and stored opaquely — never interpreted at this layer,
    out of scope for this phase.
  - `services.yaml` entry added (a missing entry is a hard integration-load
    ERROR — 0.80.2 lesson).
  - New `tests/test_floorplan_seats.py`: schema validation, set/get
    roundtrip, `_async_setup` reload from a stored value (with malformed
    entries defensively dropped, never crashing startup — same pattern as
    the `room_pins` migration path), `map: null` / `image_base: null`
    clearing (including whole-entry pruning), and publication on
    `extra_state_attributes`.

Card-side wiring (reading this attribute and merging it into the rendered
config) is Phase C, not this phase — nothing changes on the dashboard yet.

Full suite: 286/297 (254 pre-existing + 32 new, 0 regressions from this
phase). The 11 failures are pre-existing and unrelated — all in
`tests/test_planner_home_room_id.py`, reproducible identically against
this repo's own committed source with zero changes from this session
(this sandbox's Python 3.13 / homeassistant 2026.2.3 combination;
not investigated further, out of Phase B's scope). Three pre-existing
test helpers (`test_room_pins.py`, `test_homeframe_persistence.py`,
`test_path_persistence.py`) needed a `_seats_store` fake added to their
bare-coordinator setup, since `_async_setup` now loads one more store —
no behavior change, just keeping their `object.__new__` coordinators
complete.

## [1.10.0] - 2026-09-14

Docs/40 §5.A.2 — fiducial markers, the "cheap hack" hardening path for cesta
A explicitly deferred at ratification time until the canvas-scale tolerance
(§5.A.1, 1.7.1) and cesta B's manual N-point calibration (§5.B, 1.9.0) alone
weren't enough. Paired with anyvac-card 1.9.0.

### Added

**`homeframe.find_fiducial_markers(rgba, colors=None)`** — a vectorised
colour/alpha scan (no per-pixel Python loop, no opencv/scipy/scikit-image)
that locates each of 4 invisible markers in an RGBA image array by centroid:
"low alpha (≤40) AND close to one of 4 highly saturated, mutually distinct
colours" is a safe signature a real photographed/scanned floorplan is
vanishingly unlikely to contain by accident. Colour identity — not
position — is what tells the 4 corners apart, so detection naturally
survives the file being rotated or mirrored after the snapshot was taken.

**`anyvac.snapshot_map_as_floorplan` gained `fiducials: true`** (`frame:
"home"` only, opt-in, off by default) — draws the 4 markers into the
composite's own padding border before cropping (`_embed_fiducial_markers`/
`_fiducial_marker_specs`, `services.py`) at `alpha=1/255`, functionally
invisible once the file is viewed or composited normally (max pixel drift
≤2/255 when flattened onto a solid background — verified by test, not
assumed). The response gains a `fiducials: [{id, home_px}]` list recording
exactly where each marker was placed, in the same absolute home-px space
every other `*_home_px` value already uses.

**New service `anyvac.detect_floorplan_fiducials`** — `{path, fiducials}`
in (`fiducials` is the exact list the snapshot call above returned,
threaded through unmodified), `{home_anchors, found, missing, image_width,
image_height}` back. `path` must be a `/local/anyvac/...` file (the same
snapshot, now possibly cropped/resized/rotated in an external editor, or
any other file already under `config/www/` — `_resolve_local_www_path`
resolves either back to the real filesystem path, rejecting anything else
with a clear error naming what IS supported). `_detect_fiducials` (pure,
unit-tested directly like `_snap_wall_corner`) pairs whatever markers it
finds against the known `home_px` positions to produce `home_anchors` pairs
in EXACTLY the `{home_px, floor_pct}` shape cesta B's own
`image_base.home_anchors` already stores (docs/14 rule 1 — no second anchor
format) — the card writes the result straight into config, calibrated with
zero clicks. Raises a clear `HomeAssistantError` when nothing was found
(most likely cause: the file lost its alpha channel — re-exported as JPEG,
or flattened in an editor) rather than silently writing an empty/degenerate
calibration.

This only works for a non-destructive PNG round-trip — deliberately opt-in
and positioned as a last-resort option in the card's UI, exactly the "cheap
hack" framing from the original docs/40 ratification.

17 new tests: 3 in `tests/test_home_frame_composite.py` (embedding —
byte-identical output with `fiducials=False`, all 4 markers land inside the
crop box at their drawn colour, and the visual-negligibility claim above is
itself asserted, not just described), `tests/test_fiducial_markers.py`
(new, 14 — `find_fiducial_markers` colour/alpha/tolerance/rotation-agnostic
behaviour, `_resolve_local_www_path`'s URL shuttle, `_detect_fiducials`'
home_anchors/floor_pct math and missing-marker handling), plus every
pre-existing `_home_frame_composite_png` call site updated for its new
3-tuple return (`png, box, markers`) with `fiducials` left at its default
elsewhere. Full suite 265/265 (248 + 17 new — see also the housekeeping
note below).

A real bug was caught by the new tests before release: the first version of
`find_fiducial_markers` computed the squared 3-channel colour distance in
`int16`, which overflows (max 32,767) for a genuinely distant colour pair
(up to 3×255² = 195,075) and silently wraps negative — every colour matched
every marker. Fixed by widening to `int32`.

### Fixed (housekeeping)

Three existing, already-passing test files from Fáze 2
(`test_home_frame_composite.py`, `test_home_frame_guide.py`,
`test_home_frame_services.py` — `_home_frame_composite_png`/
`_select_home_frame`, the `export_map_guide` home-frame drawing half, and
`_target_mm_for`/`_target_zone_mm_for`'s `frame: "home"` targeting,
respectively) had never actually been committed to the repository, despite
their test counts being included in every prior CHANGELOG's running total —
a gap from that phase's own closing step, not anything broken. Committed
now alongside this release; no code changes needed, they passed as-is.

## [1.9.0] - 2026-09-14

Docs/40 §5.B ("cesta B" — calibrating a foreign-origin floorplan against the
home frame) — the piece deferred out of Fáze 3's core scope, now delivered
alongside the card's own cesta B support (anyvac-card 1.8.0).

### Added

**`wall_corner_points(wall_mask)` / `nearest_wall_corner_mm(frame, x_mm, y_mm)`
(`homeframe.py`)** — a new home frame corner-detection algorithm: classifies
every grid vertex by how many of its 4 touching cells are wall (a bowtie —
two diagonal wall cells, two diagonal non-wall cells — counts as a corner
too; a straight adjacent-pair run does not), fully vectorised over a padded
boolean array (no per-pixel Python loop). Reuses `outline_from_mask`'s
crack-coordinate CONCEPT (per-cell boundary classification) but is a
genuinely different query — enumerate every corner vs. trace one ring — so
it's a new, documented implementation rather than a duplicate (docs/14 rule
1). `nearest_wall_corner_mm` is a plain vectorised nearest-neighbour lookup
against those corners (no k-d tree — corner counts are small enough),
returning `None` for a frame with no wall data yet.

**`anyvac.snap_wall_corner` service** — `{frame_id?, x_home_px, y_home_px}`
in (response-only), `{frame_id, snapped, x_home_px, y_home_px, distance_px?}`
back. Resolves the frame via the existing shared `_select_home_frame`
policy, converts home px → mm → nearest wall corner → back to home px
(`_snap_wall_corner`, `services.py`, a pure module-level function offloaded
to the executor same as `_home_frame_composite_png`, and unit-tested
directly the same way). `snapped: false` echoes the input point unchanged
when the frame has no wall cells yet, rather than erroring.

13 new tests (`tests/test_wall_corner_snap.py`) — 6 hand-traced geometric
cases for `wall_corner_points` (a single cell, a solid rectangle, an L-shape
with one concave corner, a diagonal "bowtie" touch, a straight run), 4 for
`nearest_wall_corner_mm` (closest-of-several, frame origin offset, no-wall
frame, custom `cell_mm`), 3 for `_snap_wall_corner`'s px↔mm shuttle. Full
suite 248/248 (235 baseline + 13 new). No opencv/scipy/scikit-image; no
second corner-detection or crop-normalisation implementation (docs/14 rule
1) — `nearest_wall_corner_mm` only calls the existing `home_px_to_mm`/
`mm_to_home_px` conversions the rest of the coordinate pipeline already uses.

## [1.8.1] - 2026-09-14

Bugfix, found while designing the card's Fáze 3 ("home frame" identity
rendering, docs/40) — the first real consumer of `vacuum_position_home_px.a`.

### Fixed

**`vacuum_position_home_px.a` (heading) was wrong for any vacuum registered
at a non-zero rotation.** It used to be a naive passthrough of the robot's
own mm-space heading, but `robot_mm_to_frame_mm` (Fáze 1 registration)
applies a real coordinate rotation (`rec["rot_deg"]`) to x/y — a heading
value has to rotate along with it to stay physically consistent, and it
didn't. Fixed via a new `_home_px_heading()` that transforms a heading by
running a short probe vector through the exact same, already-tested
`robot_mm_to_frame_mm` + `mm_to_home_px` pipeline `_home_px_point` uses for
positions, rather than a hand-derived rotation/axis-convention formula
(no parallel re-implementation). This also makes `vacuum_position_home_px.a`
a standard image-px `atan2` angle (0°=+x/right, 90°=+y/down) — its own
self-consistent convention, distinct from the legacy `vacuum_position_px`
contract (where the card negates `sin` to undo a flip baked into that
contract's solved affine); a card consuming the new field uses `+sin`
instead. Positions (`x`/`y`) were never affected — Fáze 0/1's own synthetic-
map/IoU tests only ever verified mask/position alignment, never heading, and
nothing consumed this field until now. 3 new regression tests (hand-verified
expected angles), full suite 235/235.

## [1.8.0] - 2026-09-14

Fáze 2 of docs/40 ("home frame" — automatic multi-vacuum map calibration):
services that actually USE the shared home frame published in 1.7.0's
kontrakt v3. **Card unchanged** (Fáze 3 will adopt this on the card side —
today this is reachable only via direct `anyvac.*` service calls, e.g. from
a script or Developer Tools → Actions).

### Added

**`frame: "home"` on `goto`/`zone_clean`** — both services accept an
alternative `x_home_px`/`y_home_px` (or the four zone-corner equivalents)
target instead of the existing `x_pct`/`y_pct` map-image percentages; the
integration resolves it through the target vacuum's OWN home-frame
registration (`coordinator.home_px_to_mm`, Fáze 1) to that vacuum's real mm
coordinates — same dispatch as today, just a different starting coordinate
space. Raises a clear `HomeAssistantError` (naming exactly which field is
missing, or that the vacuum has no home-frame registration yet) rather than
schema-validator boilerplate.

**`anyvac.snapshot_map_as_floorplan` composite** — `frame: "home"` (+
optional `frame_id`) renders a floorplan PNG directly from a home frame's
own aligned `floor_mask`/`wall_mask` rasters (light-grey floor, dark-grey
wall, transparent background, nearest-neighbour upscaled — a floorplan
background, not a photo) instead of snapshotting one vacuum's own map image;
no `image_entity` involved on this path. `_select_home_frame` (new, shared
with `export_map_guide` below per docs/14 rule 1) picks the frame with the
most registered vacuums when `frame_id` is omitted, skipping any frame
flagged `stale`.

**`anyvac.export_map_guide` on the home frame** — `frame: "home"` draws every
registered vacuum's rooms/dry/wet layers on ONE canvas instead of one
vacuum's own geometry, and the `rooms` layer now draws each room's actual
traced shape (`outline_home_px`, already published in kontrakt v3) rather
than one vacuum's bounding-box rectangle. Rooms are de-duplicated by
`home_room_id` so a room two robots share is drawn once, not twice.

**`clean`/`plan` orchestration via `home_room_id`** — `CleanPlanner` now
also indexes rooms by `home_room_id` (`home_room_owners`:
`{home_room_id: {duid: segment_id}}`, `home_room_id_by_name`:
`{name: home_room_id}`), so a room requested by ONE robot's name for
`assign()`/`build_tasks()` now also considers any OTHER robot that owns the
same physical room under a different name of its own — each robot is still
dispatched to its OWN segment id for that room. Exact-name matching is tried
first and remains the only behaviour when no home frame exists yet (fresh
install, or a robot not yet registered) — nothing changes for a
single-robot setup or a fleet without a home frame.

### Notes

docs/40 §4.3 describes a fourth possible input — `clean` itself taking
home-frame pixel coordinates directly, alongside `goto`/`zone_clean`. Scoped
out this phase: unlike `goto`/`zone_clean`, `clean` takes room names (and
optionally pins), not a point to convert — a coordinate-based `frame: "home"`
input doesn't have a natural shape for it. Its actual home-frame benefit —
letting one `clean` call reach a room regardless of which robot's own name
it uses — is exactly what `home_room_id` orchestration above provides
instead, so it's folded into that piece rather than left as a gap.

42 new tests this phase — `test_home_frame_services.py` (11: `goto`/
`zone_clean` frame dispatch, missing-field errors, no-registration error
message), `test_home_frame_composite.py` (9: composite PNG floor/wall
colours, transparent background, padded crop, `_select_home_frame` id/
most-robots/stale-skip/none-registered), `test_home_frame_guide.py` (10:
`outline_home_px` → crop-local polygon translation and its malformed/
degenerate-input skip cases, polygon drawing, occupied-crop padding) and
`test_planner_home_room_id.py` (12: `__init__`'s `home_room_owners`/
`home_room_id_by_name` population — including the no-home-frame-yet
regression case — `_duid_owns_room`/`_segment_for` exact-name vs.
cross-robot-pairing vs. neither, and end-to-end `assign()`/`build_tasks()`
dispatching each robot's own segment id for a room paired only by
`home_room_id`). Full suite: **232/232 green** (190 Fáze 1 baseline + 42
new). No opencv/scipy/scikit-image; no second crop-box/room-outline/
frame-selection implementation (docs/14 rule 1 —
`_select_home_frame`/`_home_frame_occupied_crop_px` are each written and
tested once, shared by both services that need them).

## [1.7.0] - 2026-09-14

Fáze 1 of docs/40 ("home frame" — automatic multi-vacuum map calibration):
backend home frame, additive kontrakt v3. **Card unchanged** (Fáze 3 will
adopt it on the card side). First `numpy` pip dependency for the integration
(HAOS ships it in wheels; standard install).

### Added

**`custom_components/anyvac/homeframe.py`** — the Fáze 0
`anyvac/tools/homeframe_probe.py` spike promoted into the integration
(`decode_grid`/`register`/`register_with_fallback`/`kabsch_from_names`
carried over unchanged, docs/14 rule 1 — the probe now imports them from
here instead of defining its own copies), plus everything new for Fáze 1:
`grid_self_test` (decoder self-test against the real library parser's own
room bboxes — a mismatch permanently disables home-frame registration for
that vacuum, never a "best effort" geometry); `affine_from_registration`
(turns a raw `register()` result into a clean, persisted `(rot_deg, tx_mm,
ty_mm)` triple — rewritten mid-session to REPLAY `register()`'s own rotation
stage(s) instead of one closed-form formula, after a real pivot/canvas-
convention bug was caught by cross-checking against an actual floor-mask
centroid: `register()`'s coarse pass uses `np.rot90`, which swaps height/
width for a non-square grid at 90°/270°, a different pivot than the fine
pass's own `_rotate_arbitrary`); `robot_mm_to_frame_mm`/`frame_mm_to_robot_mm`/
`mm_to_home_px`/`home_px_to_mm` (the mm↔frame↔px transform chain);
`outline_from_mask` (pixel-exact edge/"crack" boundary tracing — not
pixel-centre Moore tracing, see "Fixed" below — plus the same RDP simplifier
`coordinator.py` already uses for path decimation); `room_identity`
(cross-robot `home_room_id`
assignment via union-find over per-room mask IoU); `merge_robot_into_frame`
(point-based mask merging of a registered robot into the shared frame,
handling growth in every direction including a rare origin-shift-with-
epoch-bump case); and the `.storage/anyvac.home_frame` (de)serialisation
(`pack_mask`/`frame_to_storage`/`frames_from_storage`/`grow_frame_canvas`) —
defensive throughout, a single corrupt frame or robot record is dropped, never
takes the whole store or integration startup down with it.

**Coordinator integration** — a cache key (`map_index`, `map_sequence`, raw
sha1) means an unchanged map never re-triggers registration on a plain 30s
poll; the actual FFT-based work always runs in `hass.async_add_executor_job`
against an immutable snapshot (frames are copy-on-write end to end, never
mutated in place, so a concurrent registration holding an older frame
reference is never corrupted by a later one's result). Full lifecycle per
docs/40 §4.2: the very first vacuum ever seen founds a frame (`reference`,
identity transform); every later map change re-registers against the frame
this vacuum is ALREADY in first (continuity), then, on failure, against
every other known frame; nothing matching anywhere founds a brand-new frame
for that vacuum (`unaligned` — a different floor is the expected reading,
handled automatically, no config); a founder whose own remap stops matching
its own frame ("genuinely a different apartment") gets a new frame while the
old one is kept and flagged `stale` rather than silently discarded. New
persisted Store `.storage/anyvac.home_frame`, debounced (5s) like the
existing path-persistence store — never on every poll.

**Kontrakt v3** (`schema_version: 3`, additive — every existing `*_px`
attribute is untouched): `home_frame` (`{id, cell_mm, scale, width_px,
height_px}`), `registration` (`{status, method, rotation_deg, score, iou}`),
`vacuum_position_home_px`/`charger_home_px`/`path_dry_home_px`/
`path_wet_home_px`, and per room `bbox_home_px`/`outline_home_px`/
`home_room_id` — all `null`/empty for a vacuum with no home-frame assignment
yet, so single-vacuum setups see no change at all. See README.md.

### Fixed

Three real bugs caught during this session's own validation, before any
shipped: `outline_from_mask`'s original Moore-neighbour tracing used the
wrong initial search direction (an opposite-sense off-by-4 in the
8-neighbour list), causing a filled rectangle to trace only 4 points instead
of its full perimeter — the immediate fix surfaced a deeper, second problem
with the same function: tracing pixel *centres* (even with the direction
fixed) cuts a triangle of area off every corner, which for a simple
rectangle cancels out (still traced correctly) but for an L-shaped or
thin-necked "I" room lost 30-40% of the true area — caught by tests written
directly from a real, non-rectangular room shape and fixed by replacing
pixel-centre tracing with pixel-exact edge/"crack" tracing (walks the mask's
actual grid-line boundary, so the resulting polygon's area always equals
`cell_count * cell_mm ** 2` exactly for any rectilinear shape, thin necks and
diagonally-touching regions included); and `affine_from_registration`'s
original closed-form formula assumed one uniform rotation pivot, silently
mis-locating any non-square robot grid registered near a 90°/270° rotation
(see "Added" above for the fix). None of these bugs had shipped in any prior
release — all are internal to Fáze 1 code written and caught within this
same session.

### Notes

28 new tests this phase — `test_home_frame_lifecycle.py` (20: decoder
self-test, registration rotation/threshold, full frame lifecycle including
the stale-frame/origin-shift cases, cache key, kontrakt v3 publication,
`home_room_id` shared-vs-own-id, `home_px_to_mm`/`mm_to_home_px` round trip)
and `test_outline_from_mask.py` (8: rectangle/L-shape/I-shape-with-a-thin-neck/
single-pixel/empty/diagonal-pinch/axis-alignment/RDP-simplification — the
I-shape and diagonal-pinch cases came directly from a user question
mid-session about a non-L-shaped real room, and are what caught the
pixel-centre-tracing area bug above). Full suite: **190/190 green**
(162 pre-existing baseline + 28 new). Every test uses synthetic raw map
blobs built in-process — none depend on real device dumps under `samples/`.
No opencv/scipy/scikit-image; no second RDP/crop-box implementation
(docs/14 rule 1).

Card unchanged — nothing here is read by `anyvac-card` yet. Fáze 2 (services
accepting home-frame coordinates: `goto`/`zone_clean`/`clean` with
`frame: "home"`, snapshot compositing all aligned vacuums, orchestration by
`home_room_id`) and Fáze 3 (card adoption) are separate future sessions —
this integration release changes nothing a user notices day to day beyond
the new read-only sensor attributes above.

## [1.6.2] - 2026-09-13

Fáze 0 of docs/40 ("home frame" — automatic multi-vacuum map calibration): a
verification spike only. **No behaviour change.** Paired with card 1.6.2
(card unchanged).

### Added

**Raw map diagnostic inventory** — `sensor.*`'s `debug_map` attribute gains
`map_index`/`map_sequence` (read defensively from the parser's
`additional_parameters`, docs/40 §2) and `image_top`/`image_left`/
`image_width`/`image_height` (from `map_data.image.dimensions` — recorded
separately from the raw IMAGE block header docs/40 decodes directly from
bytes, since the two can legitimately differ once the library applies its
own trim, and that discrepancy is itself a Fáze 0 finding, not a bug to
reconcile) — plus `raw_len`/`raw_sha1` (a 12-char short hash) for the raw
Roborock map bytes (`MapContent.raw_api_response`), when the piggybacked
Roborock integration/library version exposes them. The raw bytes themselves
are never published on any sensor attribute (`AnyVacCoordinator.
raw_map_for(duid)` re-reads them fresh, on demand, for the service below —
never cached alongside the published device data).

**`anyvac.dump_raw_map`** — DEBUG/DIAGNOSTIC ONLY. Writes one vacuum's raw
map bytes to `config/www/anyvac/debug/<name>_<map_flag>.bin` so they can be
copied into `anyvac/tools/samples/` for the new offline registration probe
below. Same target resolution as `goto`/`zone_clean` (`entity_id` or
`duid`); `ServiceValidationError` when no raw bytes are available yet. New
`services.yaml` entry (a missing one is a startup ERROR — finding 0.80.2).
Not used by the card, not part of any user-facing workflow.

**`anyvac/tools/homeframe_probe.py`** — a pure Python + numpy, non-HA,
runnable-in-a-sandbox offline tool: decodes a raw Roborock map's IMAGE block
directly from bytes into numpy floor/wall/room-id masks (`decode_grid` —
independent of the library's own PIL-rendered image, docs/40 §2), self-tests
that decoder against the real `vacuum_map_parser_roborock` parser's own
`Room.x0..y1` bboxes (`self_test` — must match to the cell), and registers
one robot's floor mask onto another's via coarse 4×90° + fine ±6°/1° FFT
cross-correlation (`register`/`register_with_fallback`, with a 360°@2°
fallback sweep and an independent Kabsch cross-check, `kabsch_from_names`).
Writes a visual overlay PNG per pair. Validated against synthetic maps in
this session (exact rotation recovery at 0/90/180/270/93/86°, `covered`/`iou`
> 0.97 even with 2% noise + partial exploration + an unrelated canvas
offset; a wrong-rotation hypothesis scores visibly lower). No opencv/scipy/
scikit-image (docs/40 §6); `decode_grid`/`register`/`kabsch_from_names` are
written with zero dependency on this tool file specifically so they move
into `custom_components/anyvac/homeframe.py` unchanged in Fáze 1.

7 new tests (`tests/test_dump_raw_map.py`: filename slugification + the "no
raw data available" error path via mock coordinators exposing only
`raw_map_for`, docs/14 rule 1 — no second implementation of the piggyback
walk to mock against). 135/135 in `anyvac/tests/` green (128 pre-existing +
7 new; the previously-documented "119" baseline was stale — the suite had
already grown past it before this session).

### Notes

Card unchanged — nothing here is read by `anyvac-card`. See docs/40 for the
full spec and the Fáze 0 human-verification report (real-device raw map
dumps, decoder self-test, registration numbers for the three-robot setup);
Fáze 1 (backend home frame, contract v3) starts only after that report and
an explicit go-ahead.

## [1.4.0] - 2026-09-10

Paired with card 1.4.0.

### Added

**`anyvac.export_map_guide`** (docs/37) — draws room boundaries and the last
dry/wet path as separate transparent PNGs, cropped to the exact same box
`anyvac.snapshot_map_as_floorplan` produces. Reuses that service's
`_room_union_bbox_px`/`_padded_crop_box` helpers (and fetches the image the
same way, only for its width/height) rather than computing the crop a second,
independent way — exactly the drift class docs/34 finding B4 named. Colours
are fixed and vivid (magenta rooms, lime dry, cyan wet) — a tracing aid, not
decoration; a layer with no data (e.g. no wet pass run yet) is not produced at
all, rather than an empty transparent file, so its key is simply absent from
the response's `paths`. Stroke width defaults to a 300mm robot footprint,
converted to pixels via a new `AnyVacCoordinator.px_per_mm(duid)` — the
coordinator's own calibration affine, same source `pct_to_mm` already uses, so
geometry stays backend-owned (docs/14 §1); falls back to a fixed pixel width
when calibration is unavailable. Draws only — unlike the floorplan snapshot
service, this never writes to card config. New `services.yaml` entry (a
missing/incomplete entry surfaces as a startup ERROR and blank Developer
Tools descriptions — finding 0.80.2). 16 new tests
(`tests/test_export_map_guide.py`: filename slugification, the crop-local
coordinate transform incl. mid-segment breaks at the crop boundary,
`px_per_mm` against a known affine, and a real PIL round-trip verifying the
rendered canvas size/alpha), 119/119 in `anyvac/tests/` green.

## [1.3.0] - 2026-09-02

Home Assistant 2026.9 shipped with `python-roborock` 7.1.1 (up from 5.31.1) and a
new set of native dock switches. Nothing AnyVac reads broke — the piggyback path
(`entry.runtime_data.v1` -> `coord.properties_api.home`) is byte-identical between
core 2026.8.0 and 2026.9.0, and so are the library's `home` and `map_content`
traits. What the release did do is disprove one of our own written assumptions and
show up two gaps. Paired with card 1.3.0.

### Added

**Dock capabilities are now reported, not guessed** — `dock_status.features`
carries `has_dock` / `is_collectable` / `is_washable` / `is_dryable`, read
straight off `properties_api.device_features.dock_features`. `docs/26` §3
concluded that "HA/firmware has no documented way to report which dock
accessories are installed", which is why the card gated dock actions and
dock-mounted consumables on a hand-maintained `dock_type` tier table. HA 2026.9's
own dock switches gate on exactly these flags, so the conclusion was wrong — and
had been since `python-roborock` 5.31.1, we simply never looked. It is the same
object tree as `status`, so this costs no extra poll. Every flag is a computed
property upstream, so each is read defensively: one that disappears or raises
degrades to `null`, which the card reads as "unknown, fall back to the tier",
never as "confirmed absent".

**`dock_status.running`** — whether the dock is emptying, washing or drying right
now, derived from the raw status state and the new `dock_status.dry_status` field,
mirroring what HA 2026.9's `switch.<vacuum>_dust_emptying` / `_mop_washing` /
`_mop_drying` report as `is_on`. The card needs this to turn its Dock sheet
buttons into toggles; deriving it here keeps the card a view (docs/14 rule 1).

**`anyvac.dock_empty` / `dock_wash` / `dock_dry` take `action: start | stop`**
(default `start`, so existing calls are unchanged). These three are cycles the
dock ends on its own, and each has always had a documented stop command
(`app_stop_collect_dust`, `app_stop_wash`, `app_set_dryer_status {"status": 0}`)
that AnyVac never exposed — HA 2026.9's switches send the very same pairs.
`dock_pump` and `dock_self_clean` have no documented stop and are unchanged.

### Fixed

**A mop-only pass no longer counts as vacuuming when the library uses the older
mode name.** `_extract_device` decided the `vacuuming` flag by testing
`fan_speed_name` against an exact set of `("off", "none", "closed")`. On
`python-roborock` 5.31.1 a pure-clean-mop device that can raise its main brush
reported `"off_raise_main_brush"` instead, which that test read as "suction on" —
so a wet clean painted the dry trace layer and fed dry coverage, the docs/16 bug
class. 7.1.1 offers plain `OFF` to those devices and so fixes this by accident;
the check now prefix-matches "off" and is therefore correct on both versions
rather than correct only on the newest one.

### Notes

- `RoborockStateCode` is unchanged between the two library versions, so
  `TRANSIT_STATES` needed no attention. `mop_route_name` and `water_mode_name` now
  resolve through `display_name` rather than `.value`, which only affects
  `DEEP_PLUS_CN`; AnyVac uses both fields for truthiness and debug display only.
- Core removed the deprecated `battery_level` property from the vacuum entity in
  2026.9. AnyVac never read it.

## [1.2.3] - 2026-09-02

Bug-fix release for the per-room coverage percentages, from a field report that
the gauges "still don't return the right numbers". Paired with card 1.2.3; the
version number jumps from 1.1.0 to match the card it was tested against. Written
up in `docs/36-beh-vs-vyjezd-coverage.md`.

### Fixed

**A cleaning RUN is no longer confused with a single OUTING.** A job dispatched
progressively (docs/23) docks between its batches, and the robot comes back for
another pass through the same rooms. Every one of those dock trips raised a fresh
`in_cleaning` edge, and everything that measures the clean — coverage cells,
per-room active time, the run's start time, the set of confirmed rooms — was
reset on it, then harvested as if a whole clean had just ended. Two compounding
consequences, both visible on the card:

- The persisted "last clean covered X %" was written from one batch. A room
  cleaned across a dock trip persisted the partial number (60 % where the run
  actually covered 100 %) and then stopped updating, because the following batch
  no longer had enough cells of its own to clear the evidence floor.
- Worse, that same partial cell count was fed to the coverage-baseline learner.
  Being above the 50 %-of-baseline partial guard, it passed as a genuine sample
  and dragged the learned "full clean" size down towards the size of one batch.
  Measured on a room whose full clean is 120 cells, split 72 + 48: baseline
  120 → 101 → 73 → 63 → 58 over four jobs, after which **every** room reads
  100 %, a normal undivided clean included.

The run's accumulators now follow the same `_sortie_is_new_job` verdict that
docs/27 already uses for the drawn trace, and the harvest (calibration, coverage
%, baseline learning, accumulator reset) waits until the orchestrated job
releases the vacuum. A start with no job scope at all — the Roborock app, the
card's native command, degraded mode — is unchanged: every outing is its own run,
harvested on the docking poll exactly as before. A stuck job scope cannot hold a
run open indefinitely; a safety cap closes it after 3 h 10 min.

**A firmware path reset mid-run no longer throws the measured coverage away.**
When the robot's own trajectory array restarts inside a run, docs/27 stitches the
drawn trace instead of wiping it — but the coverage cells were wiped
unconditionally right next to it, so a room's measured coverage silently dropped
back to whatever came after the reset. The cells now follow the same verdict as
the trace. Outside a job (where a restarted trajectory really is an unrelated new
clean) they still start over, and there is a regression test for each direction.

**The live gauge no longer reports rooms the robot only drove through.** Point
attribution fills a room's cells whenever the trajectory crosses it with the
suction on, and outside an orchestrated job there is no room scope to filter
that, so a corridor crossed on the way somewhere else grew a live % chip on the
card. The persisted % and the calibration always required the room to be
completed; the live gauge now applies the same standard — in the job's scope,
debounce-confirmed as actively cleaned, or listed in the firmware's
`cleaned_rooms`. Cells are still collected for every crossed room (they are what
the trace is made of) and out-of-scope ones stay visible in `transit_cells`.

### Added

**`anyvac_run_finished` event.** `anyvac_clean_finished` keeps its meaning and
its per-outing cadence — `_JobRunner` listens on it to dispatch a pool task's
next batch, so it can never be deferred — and now has a run-level sibling that
fires once per whole job, carrying the run's `rooms`, `duration_min` and the
`calibrated` payload. For a notification that should arrive once per job rather
than once per batch, listen on this one. `anyvac_clean_started` became
run-level for the same reason: it no longer repeats for each batch.

### Tests

Eight new tests in `tests/test_run_vs_sortie.py` (split job vs single outing,
run-level event cadence, the no-job-scope regression guard, path reset in both
directions, drive-through filtering, the stuck-scope cap, and a job releasing a
vacuum while it is still driving home). Seven of them fail against 1.1.0; the
eighth is the guard that has to hold in both directions. Suite: 90/90 green.

## [1.1.0] - 2026-08-08

Completes the bug-fix and optimisation pass started in 1.0.10, closing out
`docs/34-analyza-kodu-2026-08-08.md`. Paired with card 1.1.0. Every number below
was measured before the change was made.

### Added

**Option: "Publish legacy millimetre path attributes"** (Settings → Devices &
Services → AnyVac → Configure), default **off**.

The card stopped reading the mm-space path arrays at Fáze 3 of the canon
(docs/14) when it moved to the px contract, but the backend kept publishing
them — verified by scanning every attribute the card and editor actually touch.
They were pure websocket payload: `path`, `mop_path`, `path_dry` and `path_wet`,
up to `PATH_MAX_POINTS` each, measured at ~224 KiB per vacuum per poll (~670 KiB
every 30 s for a three-vacuum fleet), serialised and pushed to every open browser
tab. They are documented in the README as available for user automations, so this
is opt-in rather than a silent removal.

Turning it off does **not** affect the card, Pin & Go or zone clean: the px
attributes are untouched, and the small mm fields stay published
unconditionally — in particular `calibration_points`, which `pct_to_mm()` reads
back on every goto/zone call. `path_points`/`mop_path_points` also stay (two
integers, read by the editor's debug rows).

### Changed

`_paths_for_save()` now stores RDP-simplified points. The store is a full-file
rewrite and held the raw trajectory: ~378 KiB per write for three vacuums at
3000 points, i.e. roughly 66 MiB rewritten over a three-hour whole-home job —
enough to matter on the SD/eMMC installs this typically runs on. The card only
ever receives a simplified path anyway, and the epsilon is below the robot's own
positioning precision, so a restart restores a visually identical trace. The
debounce also moves from 5 s to 120 s for incremental appends (a wipe keeps the
short delay, so a restart can't restore the previous job's trace as the new
one's). `path_seen` is deliberately left raw — it's a diff cursor into the
robot's own buffer, not geometry.

`_decimate_segments()` memoises the RDP step per closed segment. It re-ran over
the WHOLE accumulated trace every 30 s poll, so cost grew with session length
rather than with new data. Split into `_simplify()` (expensive, budget-
independent, cached) and `_cap()` (an O(n) stride that must stay outside the
cache, since its budget shifts every time the last segment grows — caching the
finished output would have missed on essentially every poll and been dead
weight). Measured on a realistic sweep pattern, 8 closed segments plus a growing
one: **27.4 ms → 4.1 ms per poll**. Output is byte-identical either way.

The map sensor's state reads `path_points` instead of `len(path)` — the raw
count is the better "is this map live" signal anyway (it keeps rising through a
long clean instead of flattening once decimation caps the exposed array), and it
no longer depends on an attribute that is now optional.

### Fixed

`transit_cells` was the one top-level attribute missing from
`_unrecorded_attributes`, so it was written to the recorder database on every
state change (every 30 s during a clean).

### Added (tests)

`tests/test_payload_and_write_reduction.py` — 7 tests: the decimation memo is
output-neutral, actually skips closed segments (counted, not assumed — the
output-neutrality tests pass with the memo disabled by design, so on their own
they would let the optimisation silently regress to a no-op), still tracks a
shifting budget, and saved paths shrink without moving endpoints or touching the
diff cursor, while a path with real corners survives untouched. Suite is now 82
tests.

## [1.0.10] - 2026-08-08

Paired with card 1.0.10 (version follows the card per the pairing convention).
Found by a full code audit (`docs/34-analyza-kodu-2026-08-08.md`) and
reproduced against the real `_JobRunner` before being fixed.

### Fixed

A job whose tasks are all ungated ended the moment its last command was
dispatched, before the robot had even started moving. `_maybe_finish()`
tested `pending`, which only ever tracked tasks not yet DISPATCHED — and
only `mode: both` builds `after` gates or pool tasks, so **every `mode: dry`
job and every `mode: wet` job** emptied `pending` inside `start()` and
immediately called `finish()`. Three things silently depended on the job
still being registered:

- **`anyvac.cancel` did nothing during a dry or wet clean.** `_cancel_jobs()`
  found no job, so it reported no started vacuums and no `return_to_base`
  was sent — the card's CANCEL bar was a no-op for those runs.
- **Plan-scope transit labeling (docs/17 §1.3) never applied to dry/wet
  jobs.** `set_job_rooms(duid, None)` ran before the first poll could use the
  scope, so attribution always fell back to the state-based gate — leaving
  exactly the case plan-scope exists for (robot drives through an unplanned
  room while the firmware still reports "cleaning") uncovered.
- **Cross-sortie path stitching (docs/27) was inactive for dry/wet jobs.**
  With no active scope, `_sortie_is_new_job()` returned True on every sortie
  and wiped the trace instead of stitching it.

`_JobRunner` now tracks `awaiting_finish` — duids dispatched that have not
yet reported `anyvac_clean_finished` — and stays alive until it is empty.
`JOB_TIMEOUT_SECONDS` remains the safety net for a robot that never reports
(and now names it in the warning). A robot whose dispatch raised is never
added, so a failed command cannot pin a job open. Hand-written
`anyvac.run_job` task lists carry no `duid` and therefore keep the previous
dispatch-and-forget behaviour rather than hanging until the timeout.

### Changed

Planner-built static tasks now carry `duid` alongside `vacuum` (pool tasks
already did), which is what lets the runner match a task against the
duid-keyed `anyvac_clean_finished` event. Additive — no existing field
changed.

### Added

`tests/test_job_runner_lifecycle.py` — 7 tests covering job lifetime:
ungated dry and wet jobs staying alive, cancel reporting the started robot,
a multi-vacuum job waiting for every robot, and three non-regression
controls (raw `run_job` without a duid, a failed dispatch, and the timeout
teardown). Five of them fail against the previous `_maybe_finish()`,
verified by reverting it. Suite is now 75 tests.

## [1.0.0] - 2026-08-03

First stable release, paired with card 1.0.0. Version jumps from 0.92.1 to
1.0.0 per the card-pairing convention (release notes for everything in
between live in the card's CHANGELOG history, since most late-cycle work
was card-only). Kontrakt v2 (px-space attributes, `anyvac.clean`/`plan`
services), sequence-aware timeline with mop-wash breaks, progressive wet
dispatch, per-kind room pinning, room coverage %, dock control services,
and path persistence/stitching across sorties are all in place.

## [0.92.1] - 2026-07-31

Card unchanged, still 0.92.0.

### Added

Mop wash breaks are now included in the wet-pass ETA (docs/22 v1.0.0
roadmap item 5 / docs/23 §6). `rooms_estimate` deliberately excludes mop-wash
pauses (coordinator attribution freezes during a wash, docs/16), so
`_estimate_timeline`'s wet branch silently under-counted every wash break a
session took. Live-verified against the user's own S8 MaxV Ultra (config
entry diagnostics via Claude in Chrome, since `vacuum.send_command` doesn't
return response data for `get_smart_wash_params` — docs/26 §2 caveat):
`smart_wash_params.wash_interval` is in **seconds** (900 == the app's
"wash every 15 min" setting), not minutes as first assumed — only present at
all on docks that actually support a wash cycle (e.g. S8 MaxV Ultra; `None`
on an empty-only dock or no dock, same `_dockTier()` split as the 0.77.0
Dock sheet). New `coordinator.py` reads `properties_api.smart_wash_params`
(vrstva A, docs/26 — zero new polls) and exposes `dock_status.wash_interval_min`
/ `dock_status.smart_wash_enabled`. `planner.py`'s `_estimate_timeline` inserts
a `WASH_DURATION_MIN` (2.25 min — field-observed dock positioning + wash,
docs/17) pause into a wet robot's running time every time its cumulative
active wet-cleaning time crosses the interval, independent of the app's
smart/fixed wash mode (best-effort average, no dirt-sensor signal available
to do better). 4 new tests (`tests/test_planner_timeline.py`) — including a
confirmed-fails-without-the-fix regression check — 68/68 tests green.

## [0.92.0] - 2026-07-30

Paired with card 0.92.0 (skips ahead from 0.88.1, per the versioning
convention — this is the card version this release pairs with).

### Added

`anyvac.snapshot_map_as_floorplan`'s response now includes `crop`
(`{x0,y0,x1,y1}`, pixel space) whenever the 0.88.1 content-crop applied —
the exact box used, in the same coordinate space as `rooms[].bbox_px`. Lets
the card place the snapshotted vacuum's own rooms directly onto the cropped
floorplan with no manual dragging (docs/30 §8 "big seating rework"): before
this, identity/no-anchor room placement assumed the floorplan was the full
uncropped canvas, which stopped being true once snapshots got cropped to
content. `_crop_image_to_bbox` now returns this box alongside the image
bytes; 2 new tests confirm it matches `_padded_crop_box`'s output and stays
in the same px space as the room bboxes that produced it (65/65 tests
green).

## [0.88.0] - 2026-07-30

Paired with card 0.88.0 (version synced to the card release it ships with —
skips ahead from 0.82.0 since that's the card version this release pairs
with, per the versioning convention).

### Added

New service `anyvac.snapshot_map_as_floorplan` (docs/30 §4a field follow-up).
Diagnosed live during a new-user onboarding walkthrough: merged mode's
per-vacuum auto-seat fit is hard-disabled without a shared floorplan image
(`_effectiveSeat` bails to manual sliders when `image_base.src` is unset),
but getting one today meant manually saving a map picture out of Home
Assistant and re-uploading it into `config/www/` — real friction, and the
manual rotation/scale/offset sliders it forces in the meantime are close to
impossible to eyeball correctly across vacuums with differently
oriented/cropped/scaled maps.

The new service fetches an image entity's current picture (via
`homeassistant.components.image.async_get_image` — works for ANY image
entity, not just AnyVac's own) and saves it as a static file under
`config/www/anyvac/`, returning its `/local/` URL. The card's Maps tab
(0.88.0) calls this with the SAME map entity it already resolved for
preview (`_mapEntityFor`) and auto-fills `image_base.src` from the result —
turning "find the map URL, save it, upload it, type the path" into one
button. Filename is a slugified vacuum name + extension guessed from the
fetched content type (`_floorplan_filename`, pure/unit-tested). 6 new tests
(`tests/test_snapshot_floorplan.py`), 59/59 in `anyvac/tests/` green.

## [0.88.1] - 2026-07-30

Card unchanged (still 0.88.0) — backend-only follow-up.

### Fixed

Field report right after 0.88.0's first live use: a snapshotted floorplan
came out "4:3 and doesn't crop the empty space" — Roborock's map image
canvas is much larger than the actually-explored area (the surrounding
"unexplored" fill is included as-is in a raw snapshot), so a floorplan
built from one looked mostly empty and wasted crop precision for
auto-seating. `anyvac.snapshot_map_as_floorplan` now crops the snapshot to
the union of the vacuum's own known room bounding boxes
(`rooms[].bbox_px`, already computed by the coordinator from the exact
same image/coordinate space) plus a small cosmetic padding margin — exact,
not a pixel-colour guess. Cropping is best-effort: any failure (no rooms
known yet, Pillow unavailable, corrupt image) falls back to the uncropped
snapshot rather than failing the service call. New pure helpers
`_room_union_bbox_px`/`_padded_crop_box`/`_crop_image_to_bbox`
(HA core's own Pillow dependency, imported lazily). 5 new tests exercising
the box math and an actual PIL crop round-trip, 64/64 in `anyvac/tests/`
green.

## [0.82.0] - 2026-07-29

Paired with card 0.82.0 (version synced to the card release it ships with,
per the versioning convention — see CLAUDE.md).

### Added

Room coverage % (docs/29, spec ratified 2026-07-29). The spatial coverage
math (`dry_pct`/`wet_pct` = visited cells / learned `_cov_baseline`) already
existed in `_build_progress()` for the live debug gauge, but it went stale
the instant `_room_cells` reset at session end — there was no durable
"last clean covered X%" per room. New persistent `Store`
(`custom_components.anyvac_room_coverage_pct`) and `_room_coverage` dict,
keyed by room name like `_history` (shared across the fleet, whichever pass
most recently completed wins) — written once per completed room/kind in
`_track_and_emit`, computed against the baseline as it stood BEFORE that
same session's own `_learn_coverage` update, so it reads consistently with
what the live gauge showed during the clean. No baseline yet (first-ever
clean of a room) leaves the value unset — the card shows "—", never a
misleading 100%. Exposed as `coverage_dry`/`coverage_wet` per room and as
the consolidated `rooms_coverage` attribute (added to `_unrecorded_attributes`
alongside `rooms_progress`). `anyvac.reset_learning(baselines=True)` also
clears the now-stale persisted % for the baseline(s) it wipes. 3 new tests
(`tests/test_room_coverage_pct.py`) — 53/53 tests in `anyvac/tests/` green.

## [0.80.6] - 2026-07-26

No card change — integration-only release.

### Fixed

After a HA restart, a vacuum's dry trace showed nothing at all while its wet
trace showed one giant undifferentiated blob instead of the last clean's real
segmented shape. Reported: "vidím tam jen nějaký historický mop path"
(clarified: the goal is for BOTH traces to survive a restart and keep
showing the last clean exactly as it looked before, resetting only on a
genuinely new job/sortie per the 0.80.5 fix above — never on the restart
itself).

Root cause: `_dry_path`/`_wet_path` (the segmented, already-gated trace) plus
their bookkeeping (`_path_seen`, `_dry_path_open`/`_wet_path_open`) were pure
in-memory state, never persisted. A restart wiped them to empty; the very
first poll afterwards then re-diffed the robot's raw path buffers against a
freshly-empty `_path_seen`, which for wet (no semantic gate) unconditionally
dumped the robot's ENTIRE last-session raw mop path as one undifferentiated
segment, and for dry produced nothing at all unless the robot happened to be
actively vacuuming at that exact poll (its gate requires live state).

Fixed with a new `Store` (`_paths_store`, `custom_components.anyvac_paths`),
loaded in `_async_setup()` and saved (debounced, 5s) from `_attribute_points()`
whenever the trace, its open/closed segment state, or a wipe/stitch decision
actually changes this poll — not on every idle poll, to avoid writing to disk
every `SCAN_INTERVAL` regardless of whether a vacuum is doing anything. The
gate closing with no new points (e.g. the session-end poll) is also treated
as a save-worthy change, not just new points landing — otherwise a restart
right after a session ends but before the next sortie could reload with a
segment incorrectly still marked "open". A genuinely new job/sortie
(`_sortie_is_new_job`, 0.80.5) still wipes and persists the wipe immediately,
independent of the restart-survival fix.

3 new tests (`tests/test_path_persistence.py`): a completed clean's dry+wet
trace round-trips unchanged through a simulated restart (fresh coordinator
instance loading from the same backing store); a new job's wipe is persisted
as empty rather than leaving a stale pre-wipe snapshot on "disk"; a direct
`_paths_for_save()` → `_async_setup()` serialisation round-trip. Two of the
three confirmed to fail when the load side of the fix is disabled (genuine
regression tests, not tautologies). 50/50 tests in `anyvac/tests/` green.

## [0.80.5] - 2026-07-26

No card change — integration-only release (docs/27 correction).

### Fixed

A vacuum's dry/wet trace never got wiped again once it had run inside any
orchestrated job at least once — reported mid-field-test: "path se
neodmazává vůbec", S8 running the same whole-home job repeatedly kept
accumulating trace segments forever instead of starting fresh each run.

Root cause: docs/27's cross-sortie stitching guarded the wipe with
`duid not in self._job_rooms` — true only outside any active job. But
`_JobRunner.start()` calls `coord.set_job_rooms(duid, rooms)` at the start of
EVERY `anyvac.clean` job, so the very first sortie of a brand new, unrelated
job looks identical to a sortie restart within an ALREADY-running job: both
just see `job_rooms` become truthy again. The guard could tell "job scoped
vs. not" but not "same job vs. a new one" — so once a vacuum had ever run
inside an orchestrated job, its trace stitched onto every future job forever.

Fixed with a monotonic per-vacuum job id: `set_job_rooms(duid, rooms)` now
stamps a fresh id on every start call; `_sortie_is_new_job()` (new) wipes only
when the active job's id differs from the one the stored trace was last
stamped with (or when there's no active job scope at all — unchanged
behaviour for degraded mode / manual per-vacuum start / raw `run_job`). A
sortie restart WITHIN the same job (progressive pool dispatch, dock trip
between a dry and wet pass, docs/23) still stitches exactly as docs/27
intended — only genuinely new jobs wipe now. Applied at both call sites that
detect a sortie reset (`_attribute_points`'s lazy path-length check and
`_track_and_emit`'s cleaning-just-started transition), sharing one `bool`
per poll so a dry+wet reset in the same poll doesn't double-consume the
check.

Per-vacuum trace persistence across DIFFERENT vacuums (e.g. S6 finishing
Living room, S7 cleaning it later in a separate job) is unaffected by this
fix and is not considered a bug — each vacuum's own trace is independent and
wipes only on its own next job start, so two vacuums' traces may legitimately
overlap on the map when both have recently visited the same room.

1 new test (`tests/test_coordinator_pipeline.py::test_path_wipes_on_a_
genuinely_new_job`) — confirmed to fail against the pre-fix logic (exactly
reproduces the reported symptom) and pass with the fix. 47/47 tests in
`anyvac/tests/` green.

## [0.80.4] - 2026-07-26

Synced to `anyvac-card` 0.80.4.

### Fixed

Clean settings (fan_speed / mop_mode / mop_intensity / repeat) were a single
object shared by every vacuum doing a given pass — `build_tasks()` read
`settings.get("dry")`/`settings.get("wet")` once per `build_tasks()` call and
reused it for every dry/wet-capable robot in the loop, so whichever vacuum's
preset the card sent (effectively the first dry-capable entry) silently won
for all of them. Field report: S7's `fan_speed: max_plus` preset was ignored,
always running at `max` (S6's preset) instead.

`settings` is now per-vacuum: `{"dry"/"wet": {vacuum_ref: {fan_speed,
mop_mode, mop_intensity, repeat}}}`. New `CleanPlanner._settings_for_duid()`
resolves one vacuum's own settings (by duid or any entity id of its device,
mirroring `_pin_for_kind`'s resolution), used in `build_tasks()` in place of
the old shared per-kind lookup. `CLEAN_SCHEMA`'s `settings` field and
`services.yaml` updated to the new nested shape; the old flat
`{kind: {...}}` payload (e.g. from `_startClean`'s previous single-vacuum
call) is no longer accepted — the card release above updates both call sites
to match. 4 new tests (`tests/test_planner_settings.py`): per-vacuum
resolution by entity/duid, two same-kind vacuums keeping distinct fan_speed
values in the same `build_tasks()` call, and a vacuum with no settings entry
getting no override (not another vacuum's value). 46/46 tests in
`anyvac/tests/` green.

## [0.80.3] - 2026-07-25

Synced to `anyvac-card` 0.80.3 (no card change — integration-only release for
tomorrow's field test observability).

### Added

INFO-level logging for the progressive-dispatch wait-vs-go decision
(docs/23, `_JobRunner._dispatch_pools()`/`_dispatch_pool_batch()`) — there
was previously no log trail for *why* a pool task waited or dispatched, only
the eventual `vacuum.send_command` itself (indistinguishable in the log from
any other command). Ahead of the first live field test of the exact
scenario that motivated docs/23 (2 quick rooms + 1 slow room, one wet-capable
robot for all three), added three log lines: waiting for a soon-ready room
(which room, how long, elapsed vs. the `BATCH_WAIT_CAP_MIN` cap), dispatching
without waiting (nothing due soon / cap reached), and the actual dispatch
(which rooms went out together). Observability only — no behavior change,
42/42 tests still pass.

## [0.80.2] - 2026-07-25

Synced to `anyvac-card` 0.80.2.

### Added

`services.yaml` for all public services (`clean`, `plan`, `goto`,
`zone_clean`, `cancel`, `select_rooms`, `pin_room`, `set_layers`,
`set_room_sequence`, `reset_learning`, `dock_empty`/`dock_wash`/`dock_dry`/
`dock_pump`/`dock_self_clean`). `run_job` intentionally excluded — it's the
internal executor (docs/14 §5, undocumented). Diagnosed from the HA log:
`custom_components.anyvac` registers 16 services in Python but never shipped
a `services.yaml`, so `Integration.has_services` was always `False` and HA's
`async_get_all_descriptions` logged `ERROR: Failed to load services.yaml for
integration: anyvac` every restart — a misleading message for a merely
*missing* file (the older code path logs the same situation as a `WARNING:
Unable to find services.yaml`), but a real gap: Developer Tools → Actions
had no field docs/selectors for any AnyVac service. Validated against HA's
own `_SERVICES_SCHEMA`/`_SERVICE_SCHEMA`/`_FIELD_SCHEMA`.

### Fixed

Room pins (`anyvac.pin_room`) are now per-pass instead of one flat vacuum
per room — `coordinator.room_pins`/`set_room_pin` changed from
`{room: vacuum}` to `{room: {"dry"/"wet": vacuum}}`. Same HA-log
investigation surfaced a repeating `WARNING: AnyVac clean: pin X -> Y not
applicable for Z pass; falling back to automatic assignment` — root cause:
a fleet with no dual-capable robot (dry-only + wet-only, this user's real
setup) pinning a room's dry pass silently overwrote its wet pin and vice
versa, since both passes shared the single stored value. Every `both`-mode
plan/clean for that room then hit the mismatched-pin fallback path.

- `set_room_pin(room, vacuum=None, kind=None)`: `kind` omitted unpins the
  room entirely (both passes, used when a room is deselected on the
  dashboard); `kind` given with no/empty `vacuum` unpins just that pass.
- `anyvac.pin_room` service gained an optional `kind: dry|wet` field.
- `anyvac.clean`/`anyvac.plan`'s `pin` override field changed shape to match
  the stored format: `{room: {dry?: vacuum, wet?: vacuum}}`.
- `planner.CleanPlanner._pin_for_kind()` flattens the per-room map down to
  a single kind before calling `assign()`, which is otherwise unchanged.
- Persisted pin storage auto-migrates: a pre-upgrade flat `{room: vacuum}`
  entry carries no kind info to migrate onto, so it's dropped (equivalent
  to a one-time reset to automatic assignment for any room pinned at the
  moment of upgrade) rather than guessed.
- The room-finished auto-clear (docs/18 §7e) now clears only the pass that
  actually just ran (from the session's evidence-based clean type), not the
  whole room — a still-pending wet pin survives the dry robot finishing
  first in a `both` job.

## [0.78.0] - 2026-07-25

Synced to `anyvac-card` 0.78.0 (docs/27 — trace stitching across a job's
sorties).

### Changed

User report: orchestrated whole-home cleans (progressive dispatch, docs/23)
make a wet-capable robot leave the dock multiple times for one job, and the
map never showed the accumulated result — every sortie restart wiped the
dry trace and the wet trace was never persisted at all (it was read live
from the parser's current `mop_path` each poll).

- Dry/wet trace lifetime is now tied to the orchestrated JOB
  (`set_job_rooms` None↔rooms transition, docs/17 §1.3 — set once by
  `_JobRunner.start()`, cleared once by `finish()`) instead of the
  `in_cleaning` session transition. A sortie restart mid-job now closes the
  current trace segment and starts a new one instead of wiping the trace;
  outside an active job (degraded mode, manual per-vacuum start, raw
  `anyvac.run_job`) behaviour is unchanged — a sortie is still the whole
  clean there.
- New `_wet_path`/`_wet_path_open` coordinator state gives the wet (mop)
  trace the same segmented, persisted shape `path_dry` already had — no
  semantic gate needed (the parser's `mop_path` already only contains
  points while the mop is down), a new segment only opens at a job/session
  boundary so a slow mop pass is never fragmented mid-run.
- `path_wet`/`path_wet_px` change shape from a flat point list to a list of
  segments (matches `path_dry`/`path_dry_px`) — card updated in lockstep
  (`anyvac-card` 0.78.0).
- Coverage/calibration state (`_room_cells`, `_transit_cells`,
  `_room_elapsed`, docs/16) is untouched — still resets per sortie exactly
  as before; this change only affects the visual trace's lifetime.
- 2 new tests in `tests/test_coordinator_pipeline.py`: cross-sortie
  stitching under an active job scope, and a regression pojistka proving
  the degraded-mode (no job scope) wipe-on-restart behaviour still holds.
  26/26 tests green.

Spec: `docs/27-slouceni-trasy-napric-vyjezdy.md`.

## [0.76.0] - 2026-07-24

Synced to `anyvac-card` 0.76.0 — two more dock actions (docs/25 §10 second
follow-up).

### Added

- `anyvac.dock_pump` — sends `app_empty_rinse_tank_water` (undocumented
  `RoborockCommand`, drains the mop-rinse basin). Confirmed live against
  the user's S8 MaxV Ultra: matches the manufacturer app's "Pump" action.
- `anyvac.dock_self_clean` — sends `app_amethyst_self_check` (undocumented
  `RoborockCommand`; "amethyst" appears to be Roborock's internal codename
  for the Fill&Drain plumbing accessory). Confirmed live against the
  user's S8 MaxV Ultra: matches the manufacturer app's "Dock and
  Fill&Drain Element Self-Cleaning" action.

Both follow the exact same `_dock_command` plumbing as `dock_empty`/
`dock_wash`/`dock_dry` (`services.py`) — raw `vacuum.send_command`, target
resolution shared with `goto`/`zone_clean`. No new coordinator/sensor
changes. No command found for the app's third Dock Maintenance item
("Fill&Drain Element Drain" — drains the accessory's own built-in sewage
tank); not implemented.

## [0.74.0] - 2026-07-24

Synced to `anyvac-card` 0.74.0 — new dock control feature (docs/25 §7 field
follow-up).

### Added

- `dock_status` attribute on the map sensor: `dust_collection_status`,
  `auto_dust_collection`, `water_shortage_status`, `wash_phase`,
  `wash_ready`, `dock_error_status`, `dock_type` — all read from the SAME
  `properties_api.status` object already fetched every poll for
  `mop_signal` (docs/26 §1 vrstva A, zero new calls/risk). Coarse status
  flags only — Roborock's API doesn't expose fine-grained tank fill
  percentages (verified against python-roborock's `DeviceProp`/
  `DockSummary` dataclasses).
- Three new services: `anyvac.dock_empty` (`app_start_collect_dust`),
  `anyvac.dock_wash` (`app_start_wash`) — both documented, confirmed
  commands (docs/26 §3) — and `anyvac.dock_dry` (`app_set_dryer_status`,
  `{"status": 1}`). `app_set_dryer_status` is present in python-roborock's
  `RoborockCommand` enum but undocumented; no other "start drying now"
  command exists there (`app_get/set_dryer_setting` only configure the
  scheduled duration). Verified live 2026-07-24 against the user's real S8
  MaxV Ultra (start then stop) — both accepted without error, same
  verification method as docs/26 (no response payload either way for
  action/set commands, matching that document's noted limitation). All
  three resolve their target vacuum the same way `anyvac.goto`/
  `anyvac.zone_clean` do (`entity_id` or `duid`) — no coordinates, no map
  math, just a raw dock command.

## [0.67.0] - 2026-07-22

Fixed path trace quality (synced to `anyvac-card` 0.67.0). Found live: a user
report ("looks great during cleaning, gets rewritten to something jagged
after") turned out not to be a rewrite at all — `path_dry`/`path`/`mop_path`
were re-simplified from the FULL accumulated trajectory on every poll with a
fixed, too-small point budget, so the same trace looked progressively worse
as a session ran longer and more raw points piled up against the same cap.

### Fixed

- **Path simplification now shape-preserving.** `_decimate` (coordinator.py)
  used naive every-Nth-point stride sampling, which disproportionately
  destroys turns (where points cluster) while barely touching long straight
  sweeps. Replaced with Ramer-Douglas-Peucker (`_rdp_simplify`, `_RDP_EPSILON_MM
  = 20mm` — below the robot's own positioning precision, so never a visible
  distortion): a point is dropped only if it doesn't meaningfully change the
  line's shape. `max_points` remains a hard safety cap for pathological (very
  long) sessions, now applied as a uniform-stride fallback on the
  already-simplified points rather than the primary algorithm.
- **`PATH_MAX_POINTS` raised 400 → 2000.** The original comment's rationale
  ("keep the recorder reasonable") is stale — these map attributes are
  already `unrecorded`; the only real constraint is live payload size, and a
  few thousand `{x,y}` points is negligible over a 30s poll. Live field data
  (2026-07-22): a real full-apartment dry session had ~3000 raw points against
  the old 400 cap — an ~8x thinning. With both fixes, that same session now
  simplifies to well under 100 points with corners intact (benchmarked: real
  sweep-pattern data 3000 → 31 points in ~8ms; adversarial dense-zigzag worst
  case 6000 → ~1900 points in ~100ms — comfortably inside a 30s poll even
  across 3 vacuums).

### Tests

- New `tests/test_path_decimation.py` (6 tests): a straight run collapses to
  its two endpoints; a sharp corner survives simplification; the hard
  `max_points` cap is still respected even for pathological zigzag input
  where simplification alone barely helps; a realistic two-leg trajectory at
  today's field-observed scale (3000 points) simplifies via RDP (not the
  naive-stride fallback) with the corner intact; already-small inputs pass
  through untouched; `_decimate_segments`'s per-segment independence (no
  merging across an excluded transit/mop-wash gap, docs/14 §3.9) is
  unchanged.

## [0.66.5] - 2026-07-18

Progressive dispatch for multi-room wet passes (docs/23), synced to
`anyvac-card` 0.66.5. Found in the field: an orchestrated "Both" clean on 3
rooms (2 fast dry rooms on one robot, 1 slow on another; a single wet-capable
robot assigned all 3) left the wet robot idle even after both fast rooms'
dry passes were long done — it wouldn't move until the slow room finished
too, because a wet-capable robot's rooms were always one atomic
all-or-nothing task. Dry cleaning needs no such change (confirmed) — this is
wet-only.

### Added

- **Pool tasks** — `CleanPlanner.build_tasks()` now builds a *pool task*
  instead of a static task for a wet-capable robot with 2+ rooms in a
  `both` job: a per-room gate + an `eta_min` timing hint
  (`_estimate_timeline`'s per-room dry-finish estimate, docs/19), no single
  combined `after` list. A robot with just one room, or a standalone `wet`
  job with no dry pass to gate against at all, keeps the existing static
  task unchanged — nothing to stagger there.
- **Adaptive threshold batching** — `_JobRunner._dispatch_pools()`: when a
  pool task has some rooms with a genuinely met gate (real
  `anyvac_room_done` event, never an estimate alone) and the robot is free,
  it checks whether another of its rooms is estimated ready "soon"
  (`BATCH_WAIT_THRESHOLD_MIN` = 3 min). If so it waits (one recheck
  scheduled via `async_call_later`) to fold both into one dock trip —
  naturally reproducing the old "one big batch for the whole apartment"
  behavior when rooms finish close together. If not, it dispatches
  immediately with whatever's ready. A hard cap (`BATCH_WAIT_CAP_MIN` = 6
  min, measured from the first moment something was ready) forces a
  dispatch even if a promised "soon" room never actually arrives — a bad
  estimate costs at most one extra dock trip, never a wrong/early command.
  Dispatch itself is always gated by the real event, the estimate is only a
  wait-vs-go hint. A second batch for the same robot can only go out after
  its `anyvac_clean_finished` for the first — sending a new
  `app_segment_clean` mid-clean discards whatever the robot is doing
  (confirmed hard constraint, docs/23 §2).
- Neither constant is learned yet (unlike per-room time estimates, docs/16)
  — fixed starting points, revisit from field experience.

### Tests

- New `tests/test_planner_pool_tasks.py` (4 tests): multi-room wet robot
  gets a pool task with correct per-room gates/segments/eta hints;
  single-room and standalone-`wet`-mode robots keep the static task
  (regression guard); a both-capable robot's pool task carries its own
  dry-session gate.
- New `tests/test_job_runner_pool.py` (4 tests): two close-together rooms
  batch into one dispatch; a fast+slow pair splits into two dispatches with
  the second withheld until the robot's own `anyvac_clean_finished`; a bad
  estimate is forced out by the wait cap (fires the actual scheduled
  recheck callback, not just the decision math); a plain static task (no
  `pool` key) bypasses the pool machinery entirely and dispatches
  immediately as before.

## [0.51.0] - 2026-07-16

Fáze 4 kánonu (docs/14), part 1: pytest coverage for the coordinator's core
pipeline, plus plan-scope transit labeling (docs/17 §1.3). No card change
required — pairs with `anyvac-card` 0.65.0.

### Added

- **Plan-scope transit labeling** — `AnyVacCoordinator.set_job_rooms(duid,
  rooms)` records the room-name scope of the currently-running orchestrated
  job per vacuum; `_attribute_points` now reroutes any point landing outside
  that scope into a new `_transit_cells` bucket instead of `_room_cells`,
  even when the vacuum's raw state is NOT a `TRANSIT_STATE` (a robot
  genuinely "cleaning" per firmware state while driving through an
  unselected room on the way to a selected one — the one case the existing
  state-based transit gate cannot see). Stored for debug visibility only
  ("ukládat, ale nepočítat"): never feeds calibration, coverage, or elapsed
  time. Exposed on the map sensor as `transit_cells`
  (`{room_name: cell_count}` or `null`). Wired from `services.py`'s
  `_JobRunner`, which applies the scope (union of a vacuum's dry + wet
  assignment from the plan) on job start and clears it on finish/cancel —
  `anyvac.run_job`'s raw task lists deliberately do NOT carry this (docs/17
  explicitly rules out bolting it on there separately).

### Tests

- New `tests/test_coordinator_pipeline.py` (5 tests): a mid-clean mop wash
  freezing coverage/elapsed-time attribution and room-done detection without
  losing the still-genuinely-cleaning time either side of it; a drive-through
  room correctly rejected at calibration ("not completed (transit only?)")
  despite having attributed cells; a single session calibrating multiple
  rooms independently (docs/16 continuous calibration); plan-scope transit
  labeling catching a drive-through the state-only gate misses; and two
  independently-owned vacuums sharing one coordinator without their per-duid
  learned estimates/sessions cross-contaminating (while documenting that
  `_history`'s cross-vacuum-by-room-name design is a deliberate, unchanged
  tradeoff for a genuine two-household name collision).

## [0.50.0] - 2026-07-15

Sequence-aware orchestration (docs/19). Ships in lockstep with `anyvac-card`
0.50.0 (the consolidated meta bar + landscape cockpit rebuild).

### Added

- **`room_sequence` coordinator state** — `{room_name: 1-based position}`,
  mirroring the room order configured in the Roborock app. Field-confirmed:
  the app's configured sequence is always dominant regardless of what order
  HA sends segment ids in, so this is recorded as ground truth rather than
  something the backend tries to control. Persisted across restarts and
  shared across dashboards, following the same pattern as `room_pins` /
  `view_layers`.
- **`anyvac.set_room_sequence`** — `{rooms: [key, ...]}`: replaces the whole
  sequence; position in the list = the sequence number. The card's new Maps
  tab reorder list calls this on every drag-drop.
- **`room_sequence` sensor attribute** — published on every AnyVac map
  sensor (excluded from the recorder), read by the card's editor.
- **Sequence-aware ETA in `anyvac.plan` / `anyvac.clean`** (`CleanPlanner._estimate_timeline`) —
  per-robot cumulative dry time is now computed in the app's configured
  sequence order (falling back to the end of the queue, flagged in the new
  `unsequenced` plan field, for any room without a configured position), and
  each room's wet pass is gated on that specific room's dry-finish time
  rather than waiting for the whole dry batch. Response now includes
  `eta_min`, `timeline` (per-room dry/wet finish times), and `unsequenced`.
- **`tests/test_planner_timeline.py`** — first pytest suite for this
  integration (5 tests covering single/multi-robot timelines, missing
  sequence fallback, empty plans, and the no-estimate-yet default).

## [0.19.1] - 2026-07-15

### Fixed

- **Finished dry trace looked like a scribble** — `path_dry`/`path_dry_px` was a
  single flat point list. Excluding transit/mop-wash points (docs/14 §3.9) leaves
  gaps in the trajectory; the card drew it as one `<polyline>`, so the point right
  before a gap got joined to the point right after it with a straight line. A live,
  still-single-room trace never hit a gap and looked correct; a finished multi-room
  session had one spurious diagonal line per room transition / mop-wash trip,
  reading as chaos next to the clean in-progress trace. `path_dry`/`path_dry_px`
  are now a **list of contiguous segments** — a new segment starts whenever the
  dry gate (`cleaning and not transit and vacuuming`) closes and reopens — so a
  gap is never bridged. `path_dry_points` now sums across segments.

## [0.19.0] - 2026-07-11

Phase B (backend part) of the responsive rebuild (docs/18 §7e): shared per-room
vacuum pins.

### Added

- **`anyvac.pin_room`** — `{room, vacuum?}`: pin a room to a specific vacuum
  (entity_id or duid); omit `vacuum` to unpin. Pins are stored on the coordinator
  (persisted across restarts) and shared across devices/browsers like the room
  selection.
- **`room_pins` sensor attribute** — the current pins, published on every AnyVac
  map sensor next to `selected_rooms` (excluded from the recorder).
- **Planner default pins:** `anyvac.clean` / `anyvac.plan` use the stored pins when
  the call has no explicit `pin` parameter (an explicit `pin` wins outright). The
  existing pin semantics apply — a pin only holds when the pinned robot knows the
  room and is capable of the pass kind, otherwise assignment falls back with a
  warning.
- **One-shot lifecycle:** a room's pin is auto-cleared when that room's clean
  finishes (same lifecycle as the selection auto-clear).

## [0.18.0] - 2026-07-04

Fáze 2 of the backend-first canon (docs/14 §5): contract v2 on the backend. The card
is intentionally unchanged — v1 (mm) attributes are published in parallel until the
Fáze 3 frontend switch.

### Added

- **px-space geometry (docs/14 §3.6):** the sensor now additionally publishes
  `schema_version: 2`, `vacuum_position_px`, `charger_px`, `path_dry_px`,
  `path_wet_px` and `rooms[].bbox_px` — all in rendered-map-image pixels, computed
  from the parser's calibration points via an exact 3-point affine solve (validated
  against live S6 data with an exact round-trip). mm never needs to leave the
  backend again; the mm attributes remain for the v1 card.
- **`anyvac.clean`** — clean INTENT service: `rooms` + `mode` (dry/wet/both),
  optional `vacuums` restriction (flat list or `{dry: [...], wet: [...]}`), per-room
  pinning `pin: {room: vacuum}` (overrides the planner when the pinned robot knows
  the room and is capable), and `settings: {dry/wet: {fan_speed, mop_mode,
  mop_intensity, repeat}}`. The backend plans server-side: intrinsic capability
  detection (wet = electronic water box present), LPT assignment weighted by the
  learned per-vacuum estimates, segment resolution via `segment_id`, dry→wet gating
  on per-room `anyvac_room_done`, dry passes force the mop intensity off, repeat
  goes to the firmware inside `app_segment_clean` (no dock-restart hacks, §3.8).
  Mirrors the field-proven card planner 1:1, executed by the same job runner.
- **`anyvac.plan`** — response-only preview: returns the planned assignment
  (`{dry: {vacuum: rooms}, wet: {...}, unassigned}`) and the task list without
  executing anything.
- **`anyvac.goto` / `anyvac.zone_clean`** — pin & go and zone cleaning with
  coordinates as PERCENT of the map image (`x_pct`/`y_pct`); pct→px→mm conversion
  happens in the backend (inverse of the calibration affine). Target vacuum by
  `entity_id` or `duid` (resolved through the device registry).
- **`anyvac.cancel`** — tears down all running jobs and (by default) sends the
  robots whose tasks were already dispatched back to the dock. Starting a new
  `anyvac.clean`/`run_job` now also cancels the previous job first (docs/13 C6 —
  no more parallel jobs double-driving the same robots).
- **`pipeline_ok` + `pipeline_error` attributes** (docs/13 B6): the piggyback
  pipeline health is now visible on every sensor, not only in the log.

### Changed

- `anyvac.run_job` is now an INTERNAL executor under `anyvac.clean` (docs/14 §5);
  it stays registered for the v1 card transition and disappears from docs in Fáze 3.
- Pre-clean setting calls (mop selects, fan speed) are best-effort: an unknown
  select option logs a warning instead of aborting the clean command.
- Vacuum entity / mop select entities are resolved server-side from the device &
  entity registries (no card-provided entity plumbing needed in v2).

## [0.17.3] - 2026-07-04

### Fixed

- **Stale live data after docking:** `rooms_progress` kept showing residual
  percentages collected during the drive home (e.g. "Kitchen 9 %" on S6 after the
  2026-07-03 validation run) until the next session started. The per-room session
  accumulators are now cleared right after session-end calibration and baseline
  learning consume them.
- **`transit` / `vacuuming` flags are session-gated:** a docked robot reported
  `transit: true` (charging is a transit state) and `vacuuming: true` (last fan
  speed still set) forever after a clean. Both now read `false` whenever
  `in_cleaning` is false; all internal consumers already conditioned on it, so
  this is purely an observability fix.

## [0.17.2] - 2026-07-03

### Added

- **`debug_map.watermarks`** — goto/predicted navigation paths are transient (cleared
  once the robot arrives), so a manual post-clean dump always shows 0 (confirmed in the
  field). The coordinator now remembers the last non-empty sighting per vacuum
  (point count, timestamp, robot state, sample), so one regular clean definitively
  answers whether the firmware publishes navigation routes usable for transit labeling.
- **`debug_map.carpet_map_sample`** — coordinates of the cells the robot classifies as
  carpet (ultrasonic models; S7 reported 8 in a carpet-free flat, so these are false
  positives — mats, thresholds or glossy tiles — and the positions will identify the
  culprit).

### Field findings (2026-07-03, full-apartment day — no code impact)

- Continuous multi-room calibration validated: one 53-min 4-room dry session calibrated
  3 rooms; transit-only rooms rejected. Estimates converged to the observed times
  (23:09/23:00). Evidence-based typing kept wet timestamps intact through dry cleans;
  the dock-trip gate correctly withheld the Kitchen stamp and room_done during an S8
  wash trip.
- `map_data_fields` inventory identical across S6/S7/S8; `cleaned_areas` does NOT exist
  as a vector field (the "Cleaned area" drawable renders from image pixels);
  `image.data` is a full image object + `additional_layers` — room pixel MASKS are
  feasible via the parser's deterministic segment palette (docs/17 §3). S7 reports
  `carpet_map_count: 8`.

## [0.17.1] - 2026-07-02

### Added

- **`debug_map` probe extended** after cross-checking the roborock integration's map
  Options dialog: `cleaned_areas`, `no_carpet_areas`, `goto` target, and full
  position/type lists for all four obstacle variants (`obstacles`,
  `obstacles_with_photo`, `ignored_obstacles`, `ignored_obstacles_with_photo`).
  Most importantly, `map_data_fields` and `image_fields` list every public field the
  parser actually populates on the given model — the definitive reverse-engineering
  inventory, no more guessing which data sources exist.

## [0.17.0] - 2026-07-02

### Added

- **`debug_map` attribute — reverse-engineering probe of unadopted MapData fields**
  (docs/17). Exposes per vacuum: `goto_path` / `predicted_path` (counts + decimated
  sample — candidates for exact transit labeling of mop-wash trips), `walls` (NOTE:
  user-drawn VIRTUAL walls, not physical structure), `no_go_areas`,
  `no_mopping_areas`, `zones` (candidates for subtracting blocked area from room
  coverage totals), `obstacles` (positions + type), and presence/size probes for
  `blocks`, `carpet_map`, ignored obstacles and the image pixel layer. Visible in the
  card editor's Debug tab under Raw attributes; excluded from the recorder. Field data
  from a regular clean (ideally with a mid-clean mop wash) will decide which of these
  sources get adopted for transit labeling and analytics v2.

## [0.16.0] - 2026-07-02

Refinements from the first full-apartment day of data.

### Fixed

- **A drive-through no longer stamps history or fires `anyvac_room_done`.** Field
  finding: S6 docks in the Kitchen, so leaving/returning collected ~17 cells there —
  enough to pass the old ≥3-cell floor, stamp Kitchen "dry cleaned" and (worse) fire
  `anyvac_room_done`, which in a whole-home orchestration would release the wet robot
  into an uncleaned room. Stamps and room_done now require real evidence: cells ≥30 %
  of a valid baseline, else ≥10 % of the room bbox (always ≥3). Rooms listed by the
  firmware in `cleaned_rooms` keep the lenient floor.

### Added

- **`anyvac.reset_learning` service** (`{room?, kind?, estimates?, baselines?}`):
  prunes learned clean-time estimates and/or coverage baselines — for entries poisoned
  before the evidence-based typing fix (e.g. wet estimates on a dry-only robot), or
  after furniture changes invalidate a room's baseline.

## [0.15.0] - 2026-07-02

### Fixed

- **Dry/wet is now decided by EVIDENCE, not by the water-mode signal.** Field finding:
  an S7 dry pass (orchestrated, mop intensity set to "off") still reported
  `clean_type: wet` — so its room got a WET history stamp (the dry age never updated on
  the card) and 3 minutes of dry cleaning were learned into the WET estimate table.
  History stamps and calibration now derive the kind from the session's coverage cells:
  wet cells only exist while the mop is physically engaged, dry cells only while suction
  is on (0.14.0), so the cells are ground truth. A room stamps/learns "dry" only with
  dry evidence, "wet" only with wet evidence — and a genuine combined pass correctly
  learns the same minutes into both tables. `calib_debug.rooms` is now per-kind
  (`{room: {active_min, dry: {...}, wet: {...}}}`); `anyvac_clean_finished.calibrated`
  is likewise nested per kind, and the legacy single-room fields were dropped.

## [0.14.0] - 2026-07-02

Field-test fixes from the first 0.13.0 runs + shared layer visibility.

### Fixed

- **A mop-only pass no longer paints the dry layer.** The trajectory of a wet clean with
  suction off (observed: S8, `fan_speed_name: off`) was counted into `path_dry` and dry
  coverage, instantly pushing the dry gauge to 100 % during a wet clean. Dry trace and
  dry coverage now require the robot to actually be VACUUMING (new `vacuuming` attribute
  from `fan_speed_name`; falls back to `clean_type` when unknown). Time attribution still
  uses the full trajectory — movement is movement.
- **Poisoned coverage baselines self-heal.** A baseline learned long ago from a partial
  run (observed: 15 cells vs a 221-cell bbox) made gauges jump to 100 % immediately and
  let the calibration gate pass trivially. Baselines below 20 % of the room's bbox are
  now ignored (gauge falls back to raw % with `~`), and a completed clean covering ≥1.5×
  the stored baseline replaces it outright — upward corrections jump, they don't crawl.

### Added

- **`anyvac.set_layers` service + `view_layers` attribute**: the card's dry/wet layer
  toggles are now backend-shared state — they survive page refreshes and stay in sync
  across browsers/devices, exactly like the room selection. Persisted across restarts.

## [0.13.0] - 2026-07-02

Continuous time calibration (docs/16): every clean calibrates, polling stops mattering.

### Changed

- **Point-weighted time attribution.** Per-room elapsed time is no longer "the whole 30 s
  poll goes to the confirmed room" — each poll's delta is split across rooms in proportion
  to where the NEW trajectory points fell (smallest containing bbox wins on overlaps).
  The trajectory is recorded continuously by the firmware, so accuracy no longer depends
  on the 30 s polling interval, and the old 60 s confirmation debounce no longer eats the
  start of every room (small rooms used to under-measure by up to a third). Polls with no
  new points (paused / stuck) attribute nothing, so pauses fall out automatically.
- **Coverage cells are attributed the same way** (point → its room), so the per-room
  gauges start filling from the first poll instead of waiting ~60 s for room confirmation.
  The room-done debounce remains — but only for the `anyvac_room_done` event.
- **Continuous multi-room calibration.** Every COMPLETED room of every session is now a
  calibration sample — a single-room clean is just the trivial case, not a ritual.
  A room qualifies when the firmware lists it in `cleaned_rooms` or it was confirmed
  during the session, its coverage reaches ≥70 % of the learned full-clean baseline
  (partial cleans are rejected), and its point-weighted active time is 1–180 min.
  `anyvac_clean_finished` gains `calibrated: {room: {before, after}}`; the old
  single-room fields are kept when exactly one room calibrated.
- **`calib_debug` v2**: per-room decisions (`{active_min, cells, baseline, accepted,
  reason, before, after}`) so the Debug tab shows exactly why each room did or didn't
  learn.
- Coverage baselines are now learned only from completed rooms — a drive-through room's
  thin trail of cells can no longer seed a poisoned baseline.

### Fixed

- `manifest.json` version now matches the release (0.12.x shipped stating 0.11.0).

## [0.12.0] - 2026-07-02

Phase 1 of the backend-first canon (docs/14): the integration is now the single tracker
of cleaning sessions — pair with anyvac-card ≥0.37.0, which dropped its client-side copy.

### Fixed

- **Mid-clean mop wash corrupted room tracking (docs/13 A2).** During a mop wash the
  robot sits in the dock's room for minutes while `in_cleaning` stays truthy, so that
  room got "confirmed": the previous room fired `anyvac_room_done` prematurely (releasing
  the wet robot too early), the session gained a second confirmed room (single-room time
  calibration then always failed with "2 confirmed rooms"), and elapsed time accrued to
  the dock's room. Room confirmation, per-room elapsed time and coverage attribution now
  freeze while the raw Roborock state is a transit/self-service state (`washing_the_mop`,
  `going_to_wash_the_mop`, `emptying_the_bin`, `returning_home`, `docking`,
  `going_to_target`, air-drying, charging).
- **`clean_type` is now mop-carriage aware (docs/13 B2).** A configured water level with
  the mop pad physically removed no longer records a dry clean as "wet"
  (`is_water_box_carriage_attached` is honoured when the model reports it).

### Added

- **Segmented dry trace `path_dry` (+ `path_dry_points`, alias `path_wet`).** The parser's
  `path` is the robot's FULL trajectory — transit, mop-wash trips and goto driving
  included — which visually mixed into the "dry" layer and inflated dry coverage during
  wet cleans. `path_dry` contains only points recorded while genuinely cleaning; the
  per-room dry coverage now uses the same filter. `path` / `mop_path` remain unchanged
  for older cards.
- **`status_state` and `transit` attributes** (raw Roborock state + transit flag) for
  debugging and automations.
- **Shared room selection auto-clears** the finished rooms on `anyvac_clean_finished`
  (replaces the card's removed client-side clearing).
- **Pipeline observability (docs/13 B6):** one clear warning when a previously seen
  vacuum stops yielding map data (roborock internals changed / reloading), and an info
  log when data returns — instead of silent debug-level degradation.

### Removed

- Dead `_room_coverage` module function (superseded by per-room cell accumulation long
  ago; it was never called).

## [0.11.0] - 2026-06-27

### Added

- **Normalised coverage (learned full-clean baseline).** Because a room's bounding box includes
  unreachable nooks (arches, under furniture), raw coverage plateaus well below 100 %. The integration
  now learns each room's "full clean" cell count per type (dry/wet) and per vacuum, and normalises
  coverage against it so a fully cleaned room reads ~100 %. It is a rolling average (first sample =
  measured, then weighted 0.4 — the same formula as the time estimate), so it adapts over a few cleans
  when furniture changes; a clean covering less than half the baseline is treated as partial and
  ignored; capped at the bounding-box cell count. `rooms_progress` now also carries `dry_calibrating` /
  `wet_calibrating` (true until the first full clean, while raw bbox % is shown) and the learned
  `dry_baseline` / `wet_baseline`.

### Fixed

- **Time estimate now calibrates from active cleaning time, not wall-clock duration.** A clean that
  was paused (manually or by getting stuck) previously inflated the learned room time. Calibration now
  uses the summed in-cleaning poll time (pauses excluded). `anyvac_clean_finished` / `calib_debug` now
  also report `active_min` alongside `duration_min`.

## [0.10.3] - 2026-06-27

### Changed

- **Per-room coverage split into dry and wet.** `rooms_progress` now reports `dry_pct` / `wet_pct`
  (and `dry_visited` / `wet_visited`) separately — the dry value from the vacuum trace, the wet value
  from the mop trace — so the card can show a dry and a wet gauge side by side. `spatial_pct` is kept
  as the max of the two for backward compatibility.

### Fixed

- **Time no longer accrues to rooms merely driven through.** Per-room elapsed time was attributed to
  the raw current room when no room was confirmed yet, so passing through a room (e.g. the kitchen on
  the way to the target) added time to it. Elapsed is now attributed only to the **confirmed** room,
  matching the coverage logic.

## [0.10.2] - 2026-06-27

### Changed

- **Spatial coverage now counts only the room actively being cleaned.** Previously the whole
  trajectory was bucketed against every room's bounding box each poll, so a room the robot merely
  drives through repeatedly (e.g. crossing the hall on its way to wash the mop) filled up to high
  coverage despite never being cleaned. Coverage is now accumulated incrementally: each poll only the
  newly-added path points are attributed, and only to the room the robot is **confirmed to be cleaning**
  (debounced current room), counting only points inside that room's box. Transit through other rooms
  no longer inflates them — a room accumulates coverage only while it is the active target.

## [0.10.1] - 2026-06-27

### Fixed

- **Spatial coverage was always null.** `_room_coverage` ran inside `_extract_map`, before room names
  are merged in, and it skipped any room without a name — so every room was skipped and coverage came
  out empty. Coverage is now keyed by `segment_id` (always present) and mapped onto room names when
  the progress payload is built, so `spatial_pct` / `visited_cells` / `total_cells` now populate.

## [0.10.0] - 2026-06-27

### Added

- **Per-room cleaning progress (`rooms_progress`) — debug/live signal.** A new map-sensor attribute
  exposing, per room, a **spatial coverage %** (the cleaning path bucketed into ~250 mm grid cells vs
  the room's bounding box) and a **time ratio** (elapsed seconds in the room vs the learned estimate):
  `{room: {spatial_pct, visited_cells, total_cells, time_pct, elapsed_s, est_s}}`. Each room dict also
  carries `progress_pct` (= spatial). Lets the card draw a live per-room gauge to verify tracking
  during a clean. Spatial % is approximate (the bounding box includes furniture, so a fully cleaned
  room plateaus below 100 %).

## [0.9.1] - 2026-06-27

### Fixed

- **"Last cleaned" stamped rooms the robot only drove through.** Per-room history was stamped from the
  raw current room (`vacuum_room`) on every poll, so a room the vacuum merely crossed on its way
  elsewhere (e.g. a large central living room) got a fresh "last cleaned" time even though it was not
  cleaned. Presence-based stamping now uses the **debounced confirmation** (a room must be genuinely
  cleaned and then left — the same signal as `anyvac_room_done`), and the firmware's `cleaned_rooms`
  is still unioned in when present. Pass-throughs are no longer recorded as cleaned.

## [0.9.0] - 2026-06-26

### Added

- **Shared room selection (backend-owned).** The set of rooms queued to clean now lives in the
  integration instead of each browser, so phone and PC show the same selection and it can feed the
  orchestrator. Exposed as `selected_rooms` on the map sensor; mutated via the new **`anyvac.select_rooms`**
  service (`{rooms: [...], mode: set | add | remove | toggle | clear}`). Persisted across restarts.

## [0.8.0] - 2026-06-26

### Added

- **Calibration diagnostics + raw path counts on the map sensor.** New attributes: `path_points` /
  `mop_path_points` (the raw, undecimated trajectory point counts, which grow through a clean — a
  better signal than the decimated `path`), and `calib_debug` — the last single-room calibration
  decision (`{confirmed_rooms, clean_type, duration_min, wrote, before, after, reason}`) so it's
  visible why an estimate did or didn't get written.

## [0.7.3] - 2026-06-26

### Fixed

- **Calibration recorded the wrong clean type (dry clean logged as wet).** The clean type was read at
  the finish poll, but the robot resets its settings to its default mode at the end of a clean, so a
  dry clean looked wet by then. The clean type is now captured **while the robot is actually cleaning
  a room** (mid-clean, settings applied) and used for both the estimate and the finish event.

## [0.7.2] - 2026-06-26

### Fixed

- **Version sync / clean re-release.** Aligned the version across `manifest.json`, the README status
  line (was stale at v0.7.0) and the changelog so HACS reports a single consistent version. No code
  change versus 0.7.1 (single-room calibration fix below).

## [0.7.1] - 2026-06-26

### Fixed

- **Single-room calibration now actually fires.** The "is this a single-room clean?" check counted
  every transiently reported room, so a brief boundary cross into a neighbour made it look like a
  multi-room clean and no estimate was written. It now uses the **debounced confirmed** rooms (the
  same signal as `anyvac_room_done`), so a genuine single-room clean calibrates that room's time.

## [0.7.0] - 2026-06-26

### Added

- **`anyvac.run_job` service — the server-side orchestration executor.** The card builds an
  orchestration plan (capability-aware assignment + dry→wet dependencies, since it has the config and
  estimates) and hands it to this service as a list of tasks. The service runs the plan **server-side**
  (survives the dashboard being closed) and **gates each task on `anyvac_room_done` /
  `anyvac_clean_finished`** — so a wet robot is released to follow a dry robot per room without
  colliding. Tasks with no `after` conditions run immediately; a 3 h safety timeout tears down a stuck
  job. Each task may carry pre-clean `selects` (mop mode/intensity) + `fan_speed` before its clean
  `service` call.
- **`duid` exposed on the map sensor** so the card can address `anyvac_room_done` conditions per
  vacuum when building a job.

## [0.6.0] - 2026-06-26

### Added

- **`anyvac_room_done` event — the orchestrator's real-time "room finished" signal.** Fired when a
  vacuum has truly left a room it was cleaning. It does **not** use the raw current room (the robot
  crosses its own room borders mid-clean and briefly reports neighbours): a new room must persist over
  two consecutive polls before it is confirmed, and the previously confirmed room is then reported
  done (`reason: "left"`). The last room is also reported on return-to-dock (`reason: "docked"`).
  Payload: `{ vacuum, duid, room, reason }`. This is the signal a wet robot waits on to follow a dry
  robot per room without colliding.

## [0.5.1] - 2026-06-25

### Fixed

- **Clean-time estimates are now kept per vacuum**, not shared across vacuums. Different models clean
  at different speeds, so a room's learned dry/wet duration is stored under `{duid: {room: {dry, wet}}}`
  and each vacuum's map sensor exposes only its own `rooms_estimate`. (Last-cleaned *freshness* stays
  cross-vacuum by room — that is intentional; only the duration estimates are per-vacuum.)

## [0.5.0] - 2026-06-25

### Added

- **Backend-owned clean-time estimates with single-room calibration.** The integration now learns how
  long each room actually takes, per clean type, and persists it (`{room: {dry, wet}}`, keyed by room
  name across all vacuums). When a cleaning session covers exactly one room, its measured duration
  updates that room+type estimate (first sample = measured, then a rolling average), so estimates
  self-calibrate from real cleans instead of static config guesses. Exposed as `rooms_estimate` on the
  map sensor (and `estimate_dry` / `estimate_wet` per room) for the card to read.
- **Calibration reported on the finish event** — `anyvac_clean_finished` now carries
  `calibrated_room`, `estimate_before` and `estimate_after` when the finished clean was a single-room
  calibration, so a notification can state "estimate for <room> went from X to Y min".

## [0.4.2] - 2026-06-24

### Added

- **`duration_min` on `anyvac_clean_finished`** — the integration times each cleaning session
  (start → end) and reports the elapsed minutes on the finish event, so a fully back-end
  "clean finished" notification can state how long it took without the card being open.

## [0.4.0] - 2026-06-20

### Added

- **Per-room "last cleaned" timestamp sensors** — `sensor.<room>_last_dry` / `_last_wet`
  (`device_class: timestamp`, on an "AnyVac Rooms" device), keyed by room name across vacuums. The
  foundation for "overdue" automations/notifications.
- **Clean events** — `anyvac_clean_started` / `anyvac_clean_finished`
  (`{vacuum, duid, clean_type, rooms}`) fired on cleaning transitions, for clean-finished notifications.
- **Auto-installed notification blueprints** — on setup the integration copies three automation
  blueprints into `config/blueprints/automation/anyvac/` (room overdue, clean finished, vacuum error).
  Create an automation from one, pick your notify service and **write your own message in any
  language** — the integration never composes message text. It never overwrites a blueprint you have
  edited.

## [0.3.1] - 2026-06-19

### Added

- **`mop_path` attribute** — the wet (mop) cleaning path as a separate layer, so the card can draw the
  dry trace (`path`) and the wet trace (`mop_path`) independently.

## [0.3.0] - 2026-06-19

### Changed

- **Room cleaning detected by presence, not `cleaned_rooms`** — on real hardware `cleaned_rooms`
  comes up empty, so tracking now uses `vacuum_room` (where the robot is) while it is cleaning, and
  unions in `cleaned_rooms` when the firmware does provide it.
- **Dry vs wet + cross-vacuum** — history is keyed by room **name** (so it aggregates across all
  vacuums) and records `dry` / `wet` / `any` timestamps. Each room now exposes `last_cleaned`,
  `last_dry`, `last_wet`. Dry/wet is derived from the water mode (best-effort).
- **Raw signals for verification** — the sensor now also exposes `clean_type`, `vacuum_room_name`
  and a `mop_signal` dict (fan power, water mode, mop mode, water-box / carriage state) so the
  dry/wet classification can be confirmed and refined against hardware.

## [0.2.0] - 2026-06-19

### Added

- **Per-room "last cleaned" tracking** (Milestone 3b) — the integration watches
  `MapData.cleaned_rooms` while the vacuum is cleaning and stamps a timestamp per
  room (segment), persisted across restarts. Exposed on the map sensor as the
  `rooms_last_cleaned` attribute and a `last_cleaned` field on each room, plus the
  raw `cleaned_rooms`, `in_cleaning`, `vacuum_room` / `vacuum_room_name` for
  verification. This replaces the fragile helper/automation approach with an
  event-driven, persistent source of truth. (Per-room timestamp sensors + card
  wiring to follow once the `cleaned_rooms` semantics are confirmed on hardware.)
- **No recorder config needed** — the map payload attributes are marked unrecorded
  (`_unrecorded_attributes`), so the large / fast-changing data stays out of the recorder database
  without any `recorder: exclude` in `configuration.yaml`.

## [0.1.1] - 2026-06-19

### Added

- **Room names** — `rooms[].name` is now filled in from the Roborock home trait's
  room mapping (the parsed `MapData.rooms` carries only segment numbers and geometry).

## [0.1.0] - 2026-06-19

Initial release of the companion integration (Milestone 3).

### Added

- **Map data sensor per vacuum** — AnyVac reads the parsed `MapData` (robot
  position, charger, cleaning path, rooms and calibration points) from the
  official Roborock integration's runtime coordinators and exposes it as a sensor
  with the data in its attributes. No second Roborock connection and no manual
  calibration: the pixel↔mm `calibration_points` come straight from the parser.
- **Zero-config setup** — single-step config flow; vacuums are discovered from the
  existing Roborock integration automatically.
- Defensive reads of the Roborock integration's internal structures, so a changed
  upstream layout yields no data rather than an error.
