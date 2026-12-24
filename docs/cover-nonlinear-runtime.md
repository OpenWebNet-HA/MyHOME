# Optional slat/roll profiles and nonlinear runtime

The [mathematical foundation](cover-nonlinear-model.md) is connected to profile
storage (**v8**), calibration export (**format v5**), the shared resolver,
revision-bound impact previews, and timed-cover runtime tracking (`CoverMotionTracker`
in `custom_components/myhome/cover_motion_runtime.py`). Existing timing-only
profiles retain their linear behavior (`linear_time`). Guided geometry measurement,
saved-time tape refinement (`keep_times: true`), Basic calibration slat lift-off,
and before-save positioning verification (`action: "check"`, `0.1` cm `check_cm`)
are all shipped in `v2.1.0` (`panel 0.43.0`); see [Guided Geometry](cover-guided-geometry.md)
and the canonical wire reference in [WebSocket API](panel-websocket-api.md).

## Opt-in profile geometry

The existing profile edit section and catalogue editor offer a model selector.
`Linear` leaves existing timing-only profiles unchanged. `Slats and roll` requires
three explicitly supplied values in the optional `geometry` object:

| Key | Meaning | Stored input validation |
| --- | --- | --- |
| `slat_time_s` | Common slat phase, included in each full run | Nonnegative and shorter than both full runs |
| `opening_roll` | Full/empty roll ratio in opening | 1–5 |
| `closing_roll` | Full/empty roll ratio in closing | 1–5 |

Values must be finite numbers; booleans and strings are rejected. The runtime
may produce larger effective rolls when adapting to a taller shutter. Complete
and effective directional times must remain in [1, 600] seconds, including after
personal timing overrides. Validation rejects the whole mutation before saving.
Unused profiles and orphan followers are also validated.

No coefficients are fabricated for existing profiles. Basic guided calibration
(`mode: "guided", slats: true`) measures `slat_time_s` via lift-off with neutral
rolls (`1.0`, unknown roll provenance -> `precision: "basic"`), guided tape
calibration (`mode: "geometry"`, including `keep_times: true`) fits `slat_time_s`
and both roll ratios (`precision: "refined"`, or `"verified"` when saved after a
completed check), and manual geometry entry remains available in the profile
editors. A profile with `slat_time_s = 0` and `opening_roll = closing_roll = 1`
is resolved identically to `linear_time`.

## API and precedence

Existing `save`, shared `preview`/`update_shared`, and catalogue `preview`/`update`
accept `profile.geometry`. For example, the shape is:

```json
{"name":"Measured profile","opening_time":26,"closing_time":20,
 "reference_travel_cm":150,
 "geometry":{"slat_time_s":2,"opening_roll":3,"closing_roll":2}}
```

These are test values, not recommended settings for an installation. Omitting
`geometry` when editing or copying retains the source geometry; explicit null
removes it and selects linear timing. Duplication retains all geometry and its
per-key evidence. Backend-owned `geometry_provenance` follows the same privacy
projection as directional provenance: only changed manual keys acquire a new
manual timestamp, while unchanged/unknown evidence stays unchanged. A browser
cannot submit measurement evidence.

`configured` and `effective` add the three geometry keys when applicable, each
with `value`, `origin`, `provenance` and `scaled`. The runtime consumes those exact
resolved values. Personal opening/closing times retain precedence and are never
scaled. Geometry overrides per cover are not yet exposed (`geometry_overrides:
false`); geometry currently follows the assigned profile.

With both travel distances present, the backend scales slats by the travel ratio,
each roll by its own geometric formula, and both curtain durations by the closing
roll's scale. Missing either dimension leaves the profile unscaled. A shared
**timing-only** measurement removes the target slat phase, undoes the curtain
scale and adds the reference slat phase before saving its directional time.
Geometry and the opposite direction's evidence are preserved.

Reads report the active `model` (`linear_time` or `slat_roll`), separate
`configured_model`, `position_known`, `pending`, `precision` (`none` / `basic` /
`refined` / `verified`), `travel_edit`, and `slats_state`. An unbound cover has
no active model/effective values. `myhome/cover_profiles/overview` declares
`storage_version: 8`, `model: "per_cover"`, `models: ["linear_time", "slat_roll"]`,
`scaling: "optional_height"`, `capabilities.nonlinear: true`, and
`capabilities.nonlinear_calibration: true` (`nonlinear_calibration_modes:
["basic_new_profile"]`), while each cover entry carries `precision` and any
saved `check_cm` (`0.1` cm) / `check_measured_cm` / `check_expected_cm` /
`check_at` fields (see [WebSocket API](panel-websocket-api.md)). Profile rows
identify their own `model` and `slats` boolean (`true` when `slat_time_s > 0`,
`false` when `0`, `null` without geometry).

Shared-profile previews contain `geometry_changes` and `model_before`/
`model_after` for the reference profile and each affected follower. Assignment
previews include them per target. A roll-only edit is visible even when full-run
times stay identical. Revision-bound confirmation includes the exact geometry;
changing a model or coefficient invalidates the UI preview. Existing admin,
availability, gateway, calibration ownership and revision guards still apply.

## Runtime and restart

A running cover keeps an immutable effective model until it stops, including its
scheduled target duration. Geometry, height, assignment and timing edits expose
configured versus active values and defer activation until Stop.

The tracker keeps bottom-edge height and slat separation separately. Stops and
reversals preserve the fractional phase. A new queued direction retains the old
movement until its write/motor anchor. A failed new direction does not claim that
an already-running motor stopped. External direction/Stop frames use the same
tracker. Position duration is computed after the motor anchor; a queued target
already passed results in an immediate Stop request. The estimate continues
until Stop is actually written, including queue delay, rather than snapping to
the requested percentage.

An actuator's stopped `Dimension 10` level is linear motor time on the actuator's
own clock, not height, so an intermediate one (`1..99`) never replaces a known
model position ([#1178](https://github.com/OpenWebNet-HA/MyHOME/issues/1178)).
While the cover moves it is a plain Stop. At rest the first level after a run is
kept as the reference that goes with the model position (`last_dim10_level` in the
restore record, not a state attribute). A later level within 2 % of it changes
nothing; a larger difference is a movement Home Assistant did not see, and that
level is adopted. A record saved before `v2.1.2` has no reference: at a fully closed
or fully open position it is taken as `0` or `100`, otherwise the first level sets it.
A full run that settles on its timer, or on the late Stop of a scope move, sets it to
its end as well. On Venetian blinds the slats turn the way the level went.
When the event session was down during a run, a Stop made meanwhile reached nobody: the
first level after such a run is adopted instead of becoming its reference. A Stop that
was relayed on the session the run started on settles the question.
A command that never moved the motor puts the earlier reference back. The level that
proves it came to nothing (`SHUTTER_INFO = 14`, the reply to the status request after
the echo window, or a Stop in the echo window without a motor start) is compared with
that reference at once, so an earlier unseen movement does not wait for another report.

The actuator counts a slat pulse as travel too. A stopped level during the pulse, or the
first one after it, belongs to the pulse when it lies between the reference and the
pulse's own motor time since its write, as a share of the travel time, in its direction
(2 % either way). It then only becomes the new reference. Any other level is another
movement ([#868](https://github.com/OpenWebNet-HA/MyHOME/issues/868)): it ends the pulse
and is adopted. So is a second level right after the pulse's own one, which ends its claim.
Before the pulse's motor has started, an intermediate one changes the
height only and the automatic Stop stays armed. A pulse without a reference takes the
first stopped level reported under it, such as the one of the gateway's pre-move Stop or
of the pulse it replaced.

`100` confirms the open end. `0` confirms the closed end, unless the model has open
slats on the sill, the reference did not change, and the motor was not closing. With
actuator lock tracking only a confirmed closing run counts, not a requested one. At rest
an end level equal to the reference changes nothing either: after a partial close the
actuator's clock can reach `100` before the shutter does. The Stop and its level may
arrive in either order within the echo window.

Some gateways drop the drifted end levels `102` and `252`, so a full run ends with a plain
`*2*0*WHERE##` alone. On the cover's own address, up to 0.5 s before the model's remaining
motor time, it is the limit stop and confirms that end. A partial target, a command
translation, an area, group or general Stop, a run shorter than 0.5 s, or a level more
than 2 % from that end does not. When such a level follows the Stop within the echo
window, the cover returns to where the model had it.

A reversal that does not start ends the earlier run at the time of the Stop, lock or
refusal (`SHUTTER_INFO = 14`, also with the unknown level `255`), or when the status
request after the echo window stays unanswered. The same goes for any command that still
waits for the bus: a Stop relayed for the cover meanwhile ends the earlier run there. A
reversal that never reached the bus, or was refused while the motor still ran, leaves the earlier run in progress
with its original anchor and end-of-run timer.

After first enabling geometry or restarting HA, a saved integer percentage does
not establish the hidden slat state. Intermediate position requests are refused
with an actionable message until a complete opening/closing run establishes an
estimated endpoint, or an explicit calibration endpoint/actual position report
establishes a state. Open, Close and Stop remain available. An early Stop during
an unknown run leaves the state unknown. There is no automatic homing movement
on startup, model edits or assignment.

The existing bus-write/movement echo anchoring and Stop delivery behavior remain
in use, hardened in `#1116` for nonlinear state restoration across Home Assistant
restarts and gateway outages (preserving `slat_tilt` `is_closed` and relay-hold
tracking) and pre-move `STOP` (`stop_before_move`) injection ahead of nonlinear
moves on single-telegram gateways (`MH201`, `MH202`, or explicit
`stop_before_move: true`). Profile-specific start delay and stop-latency settings
are not exposed as profile fields; the mathematical model's delay fields alone do
not imply per-profile latency configuration.

## Storage, export and rollback

Storage advances to **v8**. Migration from v7 backs up the exact original payload
as `myhome.cover_profiles.<entry_id>.pre_nonlinear` before replacing the main file;
revision, assignments, timings, overrides and dimensions are preserved. Backup
failure aborts and can be retried. Earlier migration paths remain available.
Entry removal also removes the new backup.

Export advances to **format 5**, adding geometry and sanitized per-key geometry
evidence to committed profiles. Internal MAC-bearing identities, credentials and
provisional calibration values are not exported. Export is not a restore API.
For rollback, stop HA and restore a compatible full backup or the original v7
`.pre_nonlinear` payload under the main-store key; subsequent edits are lost.
Fresh v8 installations have no pre-upgrade backup to restore.

## Checks

Automated checks exercise real HA storage/WebSockets, migration failure/retry,
public evidence, per-key retention, shared and assignment previews, nonlinear
normalization of partial measurements, invalid/atomic writes, gateway isolation,
Stop delay, in-flight edits, unknown state, restart, slat-phase reversal, external
frames and command failure. Frontend tests cover manual values, validation,
explicit opt-out and geometry-only preview invalidation in both editors.

Installation checks:

1. Existing profiles remain linear, with the same times and assignments.
2. With previously measured geometry, save and reopen the profile; both editors
   and the profile list show the model and values consistently.
3. Complete one opening or closing run before commanding an intermediate position.
   Check Stop/resume and confirm that returning to Linear restores timing-only
   behavior. A profile changed during motion becomes active only after Stop.

Physical positioning can be checked directly during guided tape calibration via
step-8 model verification (`action: "check"`, `0.1` cm `deviation_cm` / `check_cm`
against `CHECK_THRESHOLD_CM = 4` cm; see [Guided Geometry](cover-guided-geometry.md));
real-hardware verification remains recommended on each installation.
