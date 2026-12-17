# Integration Services Reference

This document provides a comprehensive reference for all custom services registered by the **MyHOME** integration in Home Assistant.

---

## 📋 Services Summary

<!-- SERVICES_TABLE_START -->
| Service | Target | Description |
| :--- | :--- | :--- |
| [`myhome.send_message`](#1-myhomesend_message) | Gateway | Send an arbitrary (but valid) OpenWebNet message to the gateway (administrators only). |
| [`myhome.turn_on_timed`](#2-myhometurn_on_timed) | `light`, `switch` | Turn on a light or switch with a hardware-offloaded SCS bus timer that turns off automatically even if Home Assistant restarts. |
| [`myhome.sync_time`](#3-myhomesync_time) | Gateway | Synchronize gateway's time to HA local time (administrators only). |
| [`myhome.start_sending_instant_power`](#4-myhomestart_sending_instant_power) | `sensor` | Get automatic instant power draw updates for a sensor. |
| [`myhome.stop_sending_instant_power`](#5-myhomestop_sending_instant_power) | `sensor` | Stop automatic instant power draw updates for a sensor. |
| [`myhome.sweep_bus`](#6-myhomesweep_bus) | Gateway | Triggers an active read-only status query across all bus subsystems (lighting, covers, thermoregulation, clock, and gateway diagnostics) to populate the diagnostic bus monitor ring buffer (administrators only). |
| [`myhome.calibrate_cover`](#7-myhomecalibrate_cover) | `cover` | Measures a timed cover's up and down travel times on the SCS bus and stores them. The cover is driven fully up, then fully down (timed), then fully up again (timed). Covers are calibrated one at a time per gateway. Do not run while the cover must stay put (administrators only). |
| [`myhome.stop_cover_calibration`](#8-myhomestop_cover_calibration) | Gateway | Stops the running travel-time calibration and cancels the queued ones. The moving cover is stopped; nothing is stored. Without a gateway every gateway is stopped. |
| [`myhome.set_cover_travel_time`](#9-myhomeset_cover_travel_time) | `cover` | Stores the physical travel times of a timed cover by hand instead of calibrating on the bus. Values are kept in the config entry, survive restarts and apply to discovered covers without YAML (administrators only). |
| [`myhome.reset_cover_travel_time`](#10-myhomereset_cover_travel_time) | `cover` | Forgets the measured or manually set travel times of a timed cover and returns to the myhome.yaml travel_time or the 25 s default (administrators only). |
| [`myhome.tuner_seek_up`](#11-myhometuner_seek_up) | `media_player` | Seek forward to the next receivable FM radio frequency on an F500 tuner source. |
| [`myhome.tuner_seek_down`](#12-myhometuner_seek_down) | `media_player` | Seek backward to the previous receivable FM radio frequency on an F500 tuner source. |
| [`myhome.send_scenario_plus_command`](#13-myhomesend_scenario_plus_command) | Gateway | Send a WHO 25 scenario plus command (on, off, increase, decrease, stop) to an addressed scenario plus object (administrators only). |
| [`myhome.cancel_cover_request`](#14-myhomecancel_cover_request) | `cover` | Cancels a pending approval request or a running pre-warning of an impulse gate or garage door. Cancelling is always safe; nothing moves. |
| [`myhome.acknowledge_cover_fault`](#15-myhomeacknowledge_cover_fault) | `cover` | Clears the fault latched when a gate or garage door did not reach the expected state after a pulse (possible obstacle or reversal). Only an allowed user who is at home may acknowledge it; until then closing from Home Assistant stays blocked. |
| [`myhome.tuner_set_frequency`](#16-myhometuner_set_frequency) | `media_player` | Tune directly to a manual FM radio frequency (87.50–108.00 MHz) on an F500 / F500N tuner source. |
| [`myhome.tuner_store_station`](#17-myhometuner_store_station) | `media_player` | Memorise the currently tuned FM radio frequency into a preset station slot (1–15) on an F500 / F500N tuner source. |
| [`myhome.start_bus_recording`](#18-myhomestart_bus_recording) | Gateway | Starts a lossless, daily-rotated gzipped JSONL bus trace capture (myhome_bus_trace_v1) under myhome_traces/ using existing gateway sessions without opening extra sockets, preserving rapid repeats and command outcomes across Home Assistant restarts. |
| [`myhome.stop_bus_recording`](#19-myhomestop_bus_recording) | Gateway | Stops an active lossless OpenWebNet bus trace recording, flushes remaining buffered frames to disk, and clears the auto-resume state file. |
| [`myhome.bus_recording_status`](#20-myhomebus_recording_status) | Gateway | Returns the active or most recent lossless bus trace recording status, segment filenames, byte usage, and frame counters. |
| [`myhome.announce`](#21-myhomeannounce) | `media_player` | Plays a TTS message or audio clip across one or more MyHOME audio zones, optionally prepending a chime merged into a single gapless stream, then atomically restores prior amplifier power, matrix sources, volumes, and groups. |
<!-- SERVICES_TABLE_END -->

---

## 1. `myhome.send_message`

Sends an arbitrary, valid OpenWebNet message through the gateway command session. The integration validates syntax, dispatches the frame, and logs the transaction to the Bus Monitor. Interactive calls require a Home Assistant **administrator** account (matching the `myhome/bus_monitor/send` WebSocket command): non-administrator users receive `Unauthorized`, while automations and system calls without a user context remain allowed.

> [!WARNING]
> **`WHO = 4` Dimension 22 Firmware Crash Guard (`is_refused_dimension_22`)**:
> Non-split `WHO = 4` Dimension 22 frames whose `WHERE` carries no actuator token (such as a zone `*#4*1*22##`, the general address `*#4*0*22##`, or the central unit `*#4*#0*22##`) kill the thermostat daemon on Linux IP gateways (`F461`, `F454`, `MH200N`, etc.) and are **strictly refused** before reaching the socket. Published split-unit forms (`*#4*3#Z#N*22##` and `*#4*3#Z#N*#22*MOD*SP*VEL*SWING##`) are safe across all thirteen emulated gateway firmwares and are permitted.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `gateway` | string | No | The MAC address of the target gateway (defaults to the `is_primary` gateway, or the first loaded gateway if none is primary). Unknown keys such as `gw_mac` are rejected. | `"00:03:50:20:00:01"` |
| `message` | string | **Yes** | Valid OpenWebNet frame ending with `##`. | `"*1*0*0##"` |

> [!NOTE]
> **Nothing sent means an error, not a log line.** An empty `message` is refused by the service schema. The action raises `ServiceValidationError` and queues nothing when `message` is not a frame (characters other than `0-9`, `*` and `#`, no leading `*` or trailing `##`, or not parsable: `send_message_invalid_frame`), when it is a refused destructive/crash frame (`WHO = 4` Dimension 22 crash forms, `WHO = 18` Dimension 52 crash forms, or bare `WHO = 22` power frames: `send_message_refused_frame`), when `gateway` matches no loaded gateway (`gateway_not_found`), or when no MyHOME gateway is set up (`no_gateway_loaded`). A frame that was queued and that the gateway later answers with `NACK` is still only logged.

### Example YAML Call
```yaml
action: myhome.send_message
data:
  gateway: "00:03:50:20:00:01"
  message: "*1*0*0##" # General turn off all lights
```

---

## 2. `myhome.turn_on_timed`

Turns on an individual `WHO = 1` light or switch actuator with a **hardware-offloaded SCS timer**.

> [!TIP]
> **Why use this service?** Standard Home Assistant timers (e.g. `delay: 00:02:00` followed by `light.turn_off`) will fail if Home Assistant restarts or crashes during the delay. `myhome.turn_on_timed` programs the hardware actuator itself to count down and power off autonomously on the physical bus.

> [!NOTE]
> **Supported Entities**: `myhome.turn_on_timed` applies only to individual point-to-point `WHO = 1` light and switch actuators (`0.5–918,000` seconds via preset `WHAT` codes or `Dimension 2` `*#1*WHERE*#2*H*M*S##`). On OpenZigBee USB gateways (`Legrand 3578` / `BTicino 3578`), only the fixed `WHO = 1` timed-ON presets (`0.5 s`, `30 s`, `1–5 min`, `15 min`; `WHAT = 11..18`) exist in the ZigBee protocol (`ownkb:claim:c001487`), so arbitrary `Dimension 2` durations raise a `ServiceValidationError`. Calling it on an SCS group light (`#G`, `group_no_timer`), a `WHO = 4` probe-less thermo switch (`thermo_switch_no_timer`), or a `WHO = 9/25` **Invert state** configuration switch (`invert_switch_no_timer`) also raises a `ServiceValidationError`.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `duration` | float | No | Total duration in seconds (`0.5` to `918,000` s — `0.5` s impulse preset up to `255` hours via `Dimension 2`). | `120` |
| `hours` | integer | No | Hours component (`0`–`255`). | `0` |
| `minutes` | integer | No | Minutes component (`0`–`59`). | `5` |
| `seconds` | float | No | Seconds component (`0`–`59`). | `30` |
| `brightness` | integer | No | Brightness level (`1`–`255`) for dimmable lights. | `200` |
| `brightness_pct`| integer | No | Brightness percentage (`1`–`100%`) for dimmable lights. | `80` |

*(Note: Specify `duration` directly, or specify custom `hours`/`minutes`/`seconds`.)*

### Example YAML Call
```yaml
action: myhome.turn_on_timed
target:
  entity_id: light.hallway_staircase
data:
  minutes: 3
  seconds: 30
  brightness_pct: 70
```

---

## 3. `myhome.sync_time`

Asks the gateway to set its real-time clock (RTC) to Home Assistant's local time: it queues the `WHO = 13` dimension frames on the named gateway, or on every primary gateway when `gateway` is omitted. It does not wait for the gateway's answer and does not verify the clock afterwards. The clock matters for scheduled events programmed directly inside physical gateways (e.g. MH200N/MH202 schedules). Interactive calls require a Home Assistant **administrator** account (non-administrator users receive `Unauthorized`; automations and system calls without a user context remain allowed).

> [!NOTE]
> - **Shared-Bus Topology**: When `gateway` is omitted, follower (`secondary` / `standby`) gateways on a shared SCS bus are automatically skipped so only primary gateways broadcast clock updates.
> - **OpenZigBee Serial Gateways (`3578`)**: OpenZigBee USB coordinators (`Legrand 3578` / `BTicino 3578`) have no real-time clock and do not implement SCS/TCP `WHO = 13` clock dimensions (`0`, `1`, `22`; `ownkb:claim:c001851`), so they are automatically skipped.
> - **Unknown or Missing Gateway**: A `gateway` MAC that matches no loaded gateway raises `ServiceValidationError` (`gateway_not_found`), and calling the action while no MyHOME gateway is set up raises `no_gateway_loaded`; no frame is queued in either case.
> - **Whole-Hour UTC Offset Requirement**: Because the OpenWebNet `WHO = 13` timezone offset field (`0HH` / `1HH`) only encodes whole hours, calling `myhome.sync_time` when Home Assistant is configured in a fractional-hour timezone (such as `Asia/Kolkata` `+05:30`) raises `ServiceValidationError` (`sync_time_unsupported_offset`) rather than transmitting a truncated offset.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `gateway` | string | No | Target gateway MAC address (defaults to all primary gateways). | `"00:03:50:20:00:01"` |

### Example YAML Call
```yaml
action: myhome.sync_time
data:
  gateway: "00:03:50:20:00:01"
```

---

## 4. `myhome.start_sending_instant_power`

By default, MyHOME energy meters (`F520`, `F521`, `F522`, `F523`, `3522`) transmit energy readings periodically to conserve bus bandwidth. Calling this entity service instructs the targeted power sensor's meter to stream high-frequency instant power updates (`Dimension 113`) for a bounded window (`1–255` minutes, default `65`). To stop streaming early, call [`myhome.stop_sending_instant_power`](#5-myhomestop_sending_instant_power) (`duration: 0` is rejected by schema validation).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | **Yes** | Target MyHOME `sensor` entity (`device_class: power`). | `sensor.general_power` |
| `duration` | integer | No | Duration in minutes (`1`–`255`, default `65`) to keep streaming instant power; call `myhome.stop_sending_instant_power` to stop early. | `65` |

### Example YAML Call
```yaml
action: myhome.start_sending_instant_power
target:
  entity_id: sensor.heat_pump_power
data:
  duration: 65
```

---

## 5. `myhome.stop_sending_instant_power`

Stops active high-frequency instant power streaming from an energy meter, returning the meter to its default periodic transmission mode.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | **Yes** | Target MyHOME `sensor` entity (`device_class: power`). | `sensor.general_power` |

### Example YAML Call
```yaml
action: myhome.stop_sending_instant_power
target:
  entity_id: sensor.heat_pump_power
```

---

## 6. `myhome.sweep_bus`

Actively queries status across all configured subsystems (lighting, automation, thermoregulation, and gateway diagnostics). It is used to refresh entity states and populate the in-band **Bus Monitor** with fresh data for troubleshooting. Interactive calls require a Home Assistant **administrator** account (non-administrator users receive `Unauthorized`; automations and system calls without a user context remain allowed).

On a connected SCS lighting gateway, **`myhome.sweep_bus` always follows a delivered or answered `*#1*0##` with per-area WHO=1 requests**, even if no light replied. The follow-up stops if the transmitting gateway disconnects or shuts down. The service does not require a blank start or a reload.

[Automatic lighting discovery](runtime_behaviour.md#lighting-area-discovery) skips these extra requests on a normal Home Assistant restart with registered lights. On a blank start (no pre-existing lights), or when you reload the integration or add a gateway while Home Assistant is running, the follow-up requires a point-to-point lighting reply or a delivered general request with known `#4#<Int>` sub-bus lights.

With `force: false`, the service sends the same general requests as startup. The lighting follow-up checks `*#1*00##`, `*#1*1##` through `*#1*9##`, `*#1*100##`, and known or observed `#4#<Int>` scopes. It skips `00` and `100` on `H4684` and `MH200`, skips sub-bus scopes on `H4684`, and stops probing unseen areas after the first empty read that takes at least 5 seconds or times out. Set `force: true` to override these firmware and timing limits.

> [!NOTE]
> On the gateways whose firmware drops or misroutes `*#4*0##` (3488, F450, F453, F453AV, F454, F455, F459, F461, H4684, MH200, MH200N, MH201, MH202 and MyHomeServer1) it sends **no WHO 4 frame at all**: the general request is left out and the service triggers no per-zone `*#4*<WHERE>##` or `*#4*<WHERE>*0##` poll (those belong to the climate entities' own polling, see [climate](climate.md)). `*#16*0*5##` is left out the same way on 3488, F450, F459, F461, MH202 and MyHomeServer1; on `WHO = 22`-only gateways (`MyHomeServer1`, `F461`, `3488`), `myhome.sweep_bus` instead sends the `WHO = 22` general sound status and volume polls (`*#22*5#3#0#0*12##` and `*#22*5#3#0#0*1##`, unless `WHO = 16` or `WHO = 22` is delegated away on a shared bus). See [Energy devices (WHO 18)](#energy-devices-who-18) for the addresses and dimensions queried on each gateway. With `force: true` the requests (including `WHO = 22` general sound polls and all WHO=1 area probes) are sent, and any unsupported general frames are still dropped by the gateway firmware before they reach the bus (a NACK on the command session, nothing on the event session).

### Gateway capabilities

The sweep automatically runs 28 additional read-only checks on SCS gateways whose firmware has not been emulated. These include F452, F452V, F458, H4890, Generic and unidentified models. The sweep skips the clock read on all of them and on the L4686SDK (including its 3559 and 088230 aliases), even with `force: true`.

For emulated models (3488, F450, F453, F453AV, F454, F455, F459, F461, H4684, L4686SDK, MH200, MH200N, MH201, MH202 and MyHomeServer1), set `probe_capabilities: true` to run the checks, for example after a firmware update. This option is independent of `force`. ZigBee gateways (3578) use their existing inventory scan.

The checks run after the general sweep and before the energy point queries. They cover gateway identity, heating controls, one local heating zone (zone 1 if none is known), lighting, automation, alarm, sound and energy. Each request has up to 15 seconds for queuing and a response. Waiting for a heating read turn and for the bus to settle after multi-frame replies, including central unit replies, can take additional time. Allow several minutes. Entities discovered meanwhile are polled once the checks are over.

`timeout` means that the gateway received the request and did not answer. A request that never left the send queue, or that is routed to a different gateway, is marked `not_sent`. A dropped or interrupted command session can leave a request marked `cancelled`. The checks stop without publishing results if the gateway is unloaded or reloaded, refuses the password, or refuses all command connections. Reloading also clears the results of earlier runs, so download Diagnostics first.

After the completion message in the log, download **Diagnostics** for the gateway from **Settings → Devices & services → MyHOME**. Attach the file to a GitHub issue with the gateway model, firmware and connected device types. The latest `capability_probe` contains per-frame outcomes, latency in milliseconds, reply counts, up to three scrubbed samples and advisory `inferred_hints`. A NACK can also mean that no device answered: the gateway then replies after about 1.3 to 9 seconds, while a request that the firmware refuses takes about 15 ms, so compare `latency_ms`. The hints never change the active gateway profile.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `gateway` | string | No | Target gateway MAC address. By default, the sweep skips followers on a shared bus. Specify a follower explicitly to include it. | `"00:03:50:20:00:01"` |
| `force` | boolean | No | Force probe across all subsystems regardless of gateway profile restrictions, including the general requests the gateway firmware drops (`*#4*0##`, `*#16*0*5##` on most models; see [runtime behaviour](runtime_behaviour.md)). Defaults to `false`, which sends the same general requests as the startup sweep. | `true` |
| `probe_capabilities` | boolean | No | Include read-only checks on emulated SCS gateways. Defaults to `false`. Other SCS gateways always run the checks. | `true` |

### Energy devices (WHO 18)
Independent gateways run their sweeps in parallel. Each gateway sends one WHO 18 query at a time so commands and other polls can run between queries. The action waits for the last sweep to finish. With `force: false`, the sweep selects queries in three steps.

1. **Known devices first.** Every meter and load-control actuator with an enabled entity in Home Assistant is queried, also outside the default addresses (`Dimension 71` only for the actuators).
2. **Then the remaining default addresses.** The sweep asks for power (`Dimension 113`) first so it can find meters that report power alone. For actuators it also asks for status (`Dimension 71`) when supported. It skips total energy (`Dimension 51`) only if each of those reads went unanswered for at least 0.75 seconds and the device sent no event. A Linux gateway without energy devices takes about 40 seconds for this.
3. **Stop scanning on a slow gateway.** If an unanswered read at one of these addresses takes 5 seconds or more, or OWNd reports a command timeout, the sweep logs the delay and skips the remaining addresses. This also applies to unidentified and `Generic` gateways.

The `F455` is known to take 10 seconds for each query that nothing answers. It skips step 2 and queries only known devices, or the factory meter address `51` when there are none.

`force: true` queries all 18 default addresses and any known meters or actuators outside that range, such as `510`, `911` or `710#0`. Run it once to find new devices on an `F455` or another slow gateway. An `F455` needs about nine minutes for the default addresses. Commands still go out in between.

With either setting, two consecutive transport failures stop the WHO 18 sweep on that gateway alone. These include requests that cannot be sent, lose their connection or still have no result after 25 seconds in the command worker. A busy reply resets the count.

While a gateway is being swept, another `myhome.sweep_bus` call does not start a second sweep of it.

### Example YAML Call
```yaml
action: myhome.sweep_bus
data:
  gateway: "00:03:50:20:00:01"
  probe_capabilities: true
```

---

## 7. `myhome.calibrate_cover`

Measures a timed cover's travel times **on the bus** and stores them, replacing the guessed `travel_time`. The cover is driven fully **up** (so its position is known), then fully **down** (timed), then fully **up** again (timed). Covers of one gateway are calibrated **one at a time** — a single-session gateway cannot drive two motors reliably and overlapping runs would confuse the timing. The cover moves for about three full travels; do not run it while the cover must stay put. Interactive calls require a Home Assistant **administrator** account (non-administrator users receive `Unauthorized`; automations and system calls without a user context remain allowed).

The measured values are the actuator's run times (motor start → actuator stop status). They equal the physical travel when the installer calibrated the actuator's run-time parameter to closely match the real travel (e.g. by setting the `M` configurator or virtual configuration in MyHOME_Suite). An actuator left at its factory default **60 s run-time limit** (reported with `M=0`, `last_run_seconds` ~60–61 s) stops itself, not at the end stop: such a run ends at about 60–61 s and is **refused** (`failed`, nothing stored) as soon as it ends, whoever called the service, and creates a fixable [`cover_calibration_cutoff`](../diagnostics/repair-issues.md#cover-actuator-run-time-cutoff) Repair Issue in **Settings → System → Repairs**. For that cover, we recommend the [**MyHOME** administration panel](../sidepanel.md) (**Covers · WHO 2 → Calibration**, see [Calibration UI overview](../panel-calibration-screens.md#current-behaviour)) for guided basic calibration, tape-measure refinement, and reusable shared cover profiles; you can also use the built-in Repairs **Start → Stop** fallback flow, adjust the actuator's timed stop setting in MyHOME_Suite (to a couple of seconds above the real travel when the cover takes under ~58 s; above 60 s only whole-minute steps exist), or without touching the actuator, stop a run by hand (wall switch or the cover's Stop) once it reaches the end stop, read `last_run_seconds` from the cover's attributes and store it with `myhome.set_cover_travel_time`.

The guard catches **only the configurator's whole-minute limits**: a run ending from 1 s before a limit to 5 s per minute after it — 59–65 s at 60 s, 119–130 s at 120 s (the `M=1` setting a 60–86 s cover needs on an `F411/2` or `F411/4`, and ~125.5–127.1 s observed on `4672` actuators in #433), 179–195 s at 180 s, and so on up to 10 min. The failed event then carries `actuator_limit` (the limit in seconds). Limits above 3 min (and a 3 min stop arriving after the 180 s wait) fail first on the 180 s wait for the stop status. An actuator whose run-time parameter the installer set significantly longer than the physical travel stops itself when its timer expires, and that duration is stored as the travel time: nothing on the bus tells it apart from a real end stop, only manual timing can. If the stored time is longer than the cover visibly takes to move, calibrate it in the **MyHOME** panel (**Covers · WHO 2 → Calibration**), time a run stopped by hand (`last_run_seconds`), or set `travel_time` manually with `myhome.set_cover_travel_time`.

Results are stored in the config entry options (`cover_travel_times`), survive restarts and reinstalls, apply to discovered covers without any YAML, and show up as entity attributes: `travel_time_down`, `travel_time_up`, `calibration_source` (`measured` / `manual` / `copied` / `yaml` / `default`), `calibrated_at` (and `copied_from` when copied). Every run of a timed cover is measured the same way, calibration or not: `motion_started_at` is the motor-start anchor of the current run and `last_run_seconds` / `last_run_direction` / `last_run_ended_at` describe the last completed run (motor start → stop frame written, re-anchored to the stop status when relayed, or actuator stop status), so a run stopped by hand at the end stop gives the physical travel without the calibration service. Advanced covers (which report their position natively) are refused (`cover_reports_position`), and group, area, general, and explicit `strategy: simple` covers are refused (`cover_not_calibratable`); covers configured only with `travel_time: 0` without `strategy: simple` remain calibratable. Progress is published on the event bus as `myhome_cover_calibration` (`phase`: `queued`, `start`, `run`, `done`, `failed`).

For interactive calibration from the UI, open the timed cover's **Calibration** view directly from its device page configuration link (`homeassistant://myhome?entry_id=...&tab=calibration&cover=...`) or via the **MyHOME** sidebar panel (**Covers · WHO 2 → Calibration**). The legacy `button.<cover>_calibrate_travel_time` and `button.<gateway>_calibrate_all_covers` entities were removed in `v2.1.0`; `myhome.calibrate_cover` and `myhome.stop_cover_calibration` remain available for automations and scripts (including targeting multiple covers or `all`).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | One or more MyHOME cover entities (`all` for every cover). | `cover.bedroom_shutter` |

### Example YAML Call
```yaml
action: myhome.calibrate_cover
target:
  entity_id:
    - cover.bedroom_shutter
    - cover.kitchen_shutter
```

---

## 8. `myhome.stop_cover_calibration`

Stops the calibration that is running and cancels every cover still queued behind it. The moving cover receives a stop command, its calibration event reports `phase: failed` with *Calibration stopped by user*, and nothing is stored. This is a domain-level action (not a cover entity service) accepting an optional `gateway` MAC address; when `gateway` is omitted, every gateway's calibration queue is cleared.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `gateway` | string | No | Gateway MAC address; all gateways when omitted. | `00:03:50:20:00:01` |

### Example YAML Call
```yaml
action: myhome.stop_cover_calibration
```

---

## 9. `myhome.set_cover_travel_time`

Stores the physical travel times of a timed cover **by hand** — the manual fallback to `calibrate_cover` and the [**MyHOME** panel](../sidepanel.md) (**Covers · WHO 2 → Calibration**) for gateways that cannot calibrate reliably (MH200 / MH200N single-session pacing, or actuators at a configurator run-time limit such as 60 s or 120 s). Time the closing and opening runs (via the cover's `last_run_seconds` attribute, the built-in Repairs **Start → Stop** flow, or a stopwatch) and pass them here. `travel_time` fills whichever direction has no explicit value; note that `travel_time_down` on its own also sets the up time (the two are assumed equal unless `travel_time_up` is given), whereas `travel_time_up` on its own leaves the stored down time untouched — pass both when you only want to change one. Travel times must lie between 1 s and 300 s. The motor start-up floor (`min_motor_pulse`) can also be configured here (0.0 to 5.0 s, 0.0 disables). When setting travel times, the result is stored like a measured calibration (`calibration_source: manual`); when only `slat_time` and/or `min_motor_pulse` are specified, existing travel times, source, and calibration timestamps remain untouched. On position-reporting Venetian blinds (`advanced: true` / `advanced_shutter: true` with `slat_tilt: true`, such as `F401` / `K4672M2S`), `slat_time` and/or `min_motor_pulse` are accepted while `travel_time*` fields are rejected; other position-reporting covers refuse the service. Interactive calls require a Home Assistant **administrator** account (non-administrator users receive `Unauthorized`; automations and system calls without a user context remain allowed).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | One or more MyHOME timed cover entities (or position-reporting Venetian blinds with `slat_tilt: true` when setting `slat_time` and/or `min_motor_pulse`). | `cover.bedroom_shutter` |
| `travel_time` | float | No* | Seconds for a full travel, both directions. | `24.5` |
| `travel_time_down` | float | No* | Seconds for a full closing run. | `24.5` |
| `travel_time_up` | float | No* | Seconds for a full opening run. | `26.0` |
| `slat_time` | float | No* | Seconds a Venetian blind (`slat_tilt: true`) needs for a full slat rotation, 0.5-10 s. Stored on its own it does not touch the stored travel times, and it also works on covers that report their position. It survives restarts, also for covers declared in `myhome.yaml` (where it wins over the yaml `slat_time`); `reset_cover_travel_time` returns it to the yaml value or the 2 s default. | `2.0` |
| `copied_from` | entity id | No | The cover the times were taken from; `calibration_source` becomes `copied` and `copied_from` is exposed as an attribute. | `cover.living_room_west` |
| `min_motor_pulse` | float | No* | Minimum duration in seconds (0.0–5.0) of a motor pulse to overcome mechanical deadband and brake inertia. Defaults to 0.4 s (0.0 disables). Stored on its own (or alongside `slat_time`), it leaves existing travel times untouched and also works on position-reporting Venetian blinds (`advanced: true` + `slat_tilt: true`, e.g. `F401` / `K4672M2S`); it survives restarts and `reset_cover_travel_time` returns it to the YAML value or 0.4 s default. On Venetian blinds (`slat_tilt: true`), the effective values must satisfy `slat_time × min_span / 100 >= min_motor_pulse` (where `min_span` is the smallest open-to-closed tilt span, e.g. `100` for 90° and `50` for 180°; exact equality and `0.0` are allowed, and violations raise `ServiceValidationError` without mutating stored values). | `0.4` |

\* at least one of `travel_time`, `travel_time_down`/`travel_time_up`, `slat_time`, or `min_motor_pulse` is required.

### Example YAML Call
```yaml
action: myhome.set_cover_travel_time
target:
  entity_id: cover.bedroom_shutter
data:
  travel_time_down: 24.5
  travel_time_up: 26.0
  min_motor_pulse: 0.3
```

---

## 10. `myhome.reset_cover_travel_time`

Forgets the measured or manually set travel times of a timed cover. The cover returns to the `travel_time` from `myhome.yaml` when one is configured, otherwise to the 25 s default, and `calibration_source` reports `yaml` / `default` again. Stored `slat_time` and `min_motor_pulse` overrides return to their YAML values or defaults (`2.0 s` / `0.4 s`) as well. On a position-reporting Venetian blind (`advanced_shutter` and `slat_tilt`) the service resets `slat_time` and `min_motor_pulse`; other position-reporting covers refuse it. Interactive calls require a Home Assistant **administrator** account (non-administrator users receive `Unauthorized`; automations and system calls without a user context remain allowed).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | One or more MyHOME timed cover entities (or position-reporting Venetian blinds with `slat_tilt: true`). | `cover.bedroom_shutter` |

### Example YAML Call
```yaml
action: myhome.reset_cover_travel_time
target:
  entity_id: cover.bedroom_shutter
```

---

## 11. `myhome.tuner_seek_up`

Commands an F500 / F500N sound source tuner entity (`WHERE` 101–109 / `WHO 22` `2#S`) to seek forward to the next receivable FM radio frequency on the SCS bus, dispatching `*16*5000*10S##` on `WHO = 16` gateways or `*22*5*2#S##` on `WHO = 22`-only gateways (`MyHomeServer1`, `F461`, `3488`).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | Target MyHOME tuner source `media_player` entity. | `media_player.audio_source_1` |

### Example YAML Call
```yaml
action: myhome.tuner_seek_up
target:
  entity_id: media_player.audio_source_1
```

---

## 12. `myhome.tuner_seek_down`

Commands an F500 / F500N sound source tuner entity (`WHERE` 101–109 / `WHO 22` `2#S`) to seek backward to the previous receivable FM radio frequency on the SCS bus, dispatching `*16*5100*10S##` on `WHO = 16` gateways or `*22*6*2#S##` on `WHO = 22`-only gateways (`MyHomeServer1`, `F461`, `3488`).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | Target MyHOME tuner source `media_player` entity. | `media_player.audio_source_1` |

### Example YAML Call
```yaml
action: myhome.tuner_seek_down
target:
  entity_id: media_player.audio_source_1
```

---

## 13. `myhome.send_scenario_plus_command`

Sends a WHO 25 scenario plus command (`on`, `off`, `increase`, `decrease`, or `stop`) to an addressed scenario plus object on the SCS bus. Interactive calls require a Home Assistant **administrator** account (non-administrator users receive `Unauthorized`; automations and system calls without a user context remain allowed).

> [!NOTE]
> For `increase` and `decrease` actions, step and speed parameters are fixed to standard Legrand protocol defaults (`#0#5`, as confirmed by physical gateway traces); they are not user-configurable in this service.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `gateway` | string | No | The MAC address of the target gateway (defaults to primary). | `"00:03:50:20:00:01"` |
| `where` | string | **Yes** | The scenario plus object address on the bus. | `"11"` |
| `action` | string | **Yes** | The scenario plus action (`on`, `off`, `increase`, `decrease`, `stop`). Step and speed for `increase`/`decrease` are fixed to standard defaults (`#0#5`). | `"on"` |

### Example YAML Call
```yaml
action: myhome.send_scenario_plus_command
data:
  where: "11"
  action: "on"
```

---

## 14. `myhome.cancel_cover_request`

Cancels an active or pending approval request or a running 5-second pre-warning countdown of an impulse gate or garage door (`type: impulse_relay`). Cancelling is always safe: no bus impulse is sent, no relay energizes, and nothing moves. Only meaningful for a cover with an `access:` block; on a cover without one the service raises an error.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | Target MyHOME impulse cover entity. | `cover.garage_door_1` |

### Example YAML Call
```yaml
action: myhome.cancel_cover_request
target:
  entity_id: cover.garage_door_1
```

---

## 15. `myhome.acknowledge_cover_fault`

Clears the safety fault latched when a gate or garage door did not reach its expected state after a pulse (indicating a physical obstacle, safety trip, or reversal). Only an allowed user who is physically at home may clear the fault. Until acknowledged, all remote and automated closing commands from Home Assistant remain strictly blocked. The fault survives a restart or reload of Home Assistant. Only meaningful for a cover with an `access:` block.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | Target MyHOME impulse cover entity currently in fault. | `cover.garage_door_1` |

### Example YAML Call
```yaml
action: myhome.acknowledge_cover_fault
target:
  entity_id: cover.garage_door_1
```

---

## 16. `myhome.tuner_set_frequency`

Tunes an F500 / F500N sound source tuner entity (`WHERE` 101–109 / `WHO 22` `2#S`) directly to an explicit FM radio frequency (`87.50–108.00 MHz`, `0.05 MHz` step), dispatching `*#16*10S*#6*0*<kHz>##` on `WHO 16` gateways or `*#22*2#S*#5*1*<10kHz>##` on `WHO 22`-only gateways (`MyHomeServer1`, `F461`). You can also adjust this directly in the UI via the companion `number.<source>_frequency` entity.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | Target MyHOME tuner source `media_player` entity. | `media_player.audio_source_1` |
| `frequency` | float | **Yes** | Target FM radio frequency in MHz (`87.5`–`108.0`, `0.05` MHz step). | `105.3` |

### Example YAML Call
```yaml
action: myhome.tuner_set_frequency
target:
  entity_id: media_player.audio_source_1
data:
  frequency: 105.3
```

---

## 17. `myhome.tuner_store_station`

Memorises the currently tuned FM radio frequency into a hardware preset slot (`1–5` on F500, up to `1–15` on F500N), dispatching `*#16*10S*#10*<station>##` for slots `1–5` on `WHO 16` gateways (`bt_difson` ceiling) and `*22*33#<station>*2#S##` for extended slots `6–15` on dual-stack gateways or all slots `1–15` on `WHO 22`-only gateways (`WHO 16`-only gateways such as `MH200` reject slots `6–15`).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | Yes | Target MyHOME tuner source `media_player` entity. | `media_player.audio_source_1` |
| `station` | integer | **Yes** | Preset memory slot number (`1`–`5` on `WHO 16`-only gateways, `1`–`15` when `WHO 22` is available). | `5` |

### Example YAML Call
```yaml
action: myhome.tuner_store_station
target:
  entity_id: media_player.audio_source_1
data:
  station: 5
```

---

## 18. `myhome.start_bus_recording`

Starts an in-band, lossless, daily-rotated gzipped JSONL bus trace recording (`myhome_bus_trace_v1`) under `<config>/myhome_traces/` without opening any extra TCP sockets on the gateway. Both the persistent event session (`channel: "event"`) and the command worker pool (`channel: "cmd"` TX, RX replies, connect/disconnect transitions, and `cmd_done` latency/outcomes) are tapped **before** `BusMonitor`'s 200 ms deduplication window so rapid scene bursts, dimmer steps, and cross-session echoes are preserved intact.

Buffered records are flushed off the event loop in compressed gzip blocks every 30 seconds (or at 64 KiB), and active multi-day recordings automatically resume across Home Assistant restarts until `duration_hours` elapses or `max_megabytes` is reached. Supports optional response data (`SupportsResponse.OPTIONAL`): when called with `return_response: true` (or `response_variable:` in an automation or script), the action returns the active recorder status dictionary (identical schema to `myhome.bus_recording_status`).

> [!IMPORTANT]
> **Privacy & Backups**:
> - **Administrator-Only Access**: `myhome.start_bus_recording`, `myhome.stop_bus_recording`, and `myhome.bus_recording_status` are registered as administrator-only actions (`async_register_admin_service`); non-administrator Home Assistant users cannot start, inspect, or stop bus recordings (automations and scripts continue to work normally).
> - **What `redact: true` Scrubs vs. Preserves**: When `redact: true` (the default), the recorder hashes the gateway MAC tag (`8`-hex SHA-256) and scrubs network addresses (`WHO 13` IP/netmask/MAC/gateway/DNS, IPv4/IPv6, SSDP URLs), credentials (`*98*` negotiation, OPEN/HMAC authentication frames, `WHO 5` `#<code>` alarm password/PIN parameters, passwords, PINs, UDNs, ULIDs, serial ports, and OS user paths), gateway hostnames (`WHO 13` Dimension 27), RDS station text (`WHO 16` Dimension 8 and `WHO 22` Dimension 10), and factory hardware serials (`WHO 10xx` Dimension 12/13 and `#<DeviceID>`). However, trace files **intentionally preserve timestamped household bus activity**—including burglar alarm arm/disarm states, door lock actuations, room occupancy/motion events, power load readings, and `WHO 13` local timezone offset frames. Always review trace files before sharing them publicly.
> - **Home Assistant Backups & Directory Quota**: Compressed trace archives under `<config>/myhome_traces/` reside inside the Home Assistant configuration directory and are **included in Home Assistant backups** until deleted or until the MyHOME config entry is removed (which automatically purges matching trace segments and state files). Starting a new recording automatically prunes the oldest completed trace segments when needed to keep `<config>/myhome_traces/` within a 500 MB directory quota.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `gateway` | string | No | Target gateway MAC address (defaults to primary gateway). | `"00:03:50:00:00:01"` |
| `duration_hours` | float | No | Recording duration in hours (`0.1`–`720`, default `168` = 7 days). | `168` |
| `max_megabytes` | integer | No | Hard disk cap in megabytes across compressed trace segments (`1`–`500` MB, default `50` MB). | `50` |
| `redact` | boolean | No | Hash gateway MAC tag (`8`-hex SHA-256) and scrub network, credential, hostname, RDS, and hardware-serial payloads while preserving timestamped household bus activity; `<config>/myhome_traces/` is included in Home Assistant backups until deleted (default `true`). | `true` |

### Example YAML Call
```yaml
action: myhome.start_bus_recording
data:
  duration_hours: 168
  max_megabytes: 50
  redact: true
```

---

## 19. `myhome.stop_bus_recording`

Stops an active lossless OpenWebNet bus trace recording, flushes any remaining buffered frames to the `.jsonl.gz` segment on disk, and removes the auto-resume state file. Supports optional response data (`SupportsResponse.OPTIONAL`): when called with `return_response: true` (or `response_variable:` in an automation or script), the action returns the final recorder status dictionary (for the targeted `gateway`, or for the primary / first active stopped gateway when `gateway` is omitted).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `gateway` | string | No | Target gateway MAC address (defaults to all active gateways). | `"00:03:50:00:00:01"` |

### Example YAML Call
```yaml
action: myhome.stop_bus_recording
```

---

## 20. `myhome.bus_recording_status`

Returns the runtime status of the lossless bus trace recorder (`SupportsResponse.ONLY`), including whether recording is active, segment basenames, compressed bytes written, remaining duration, and per-channel frame counters.

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `gateway` | string | No | Target gateway MAC address (defaults to primary gateway). | `"00:03:50:00:00:01"` |

### Example YAML Call
```yaml
action: myhome.bus_recording_status
response_variable: trace_status
```

---

## 21. `myhome.announce`

Plays a text-to-speech (`message`) or audio clip (`media_content_id`) announcement across one or more MyHOME `WHO = 16` or `WHO = 22` room amplifier zones (using native `WHO = 16` commands on `WHO = 16` / dual-stack gateways, and immediate-ACK `WHO = 22` power, volume, and 2-frame matrix routing commands on `WHO = 22`-only gateways such as `MyHomeServer1`, `F461`, and `3488`; stock `F460` blocks `WHO = 22` over LAN via `BlockWho`), optionally prepending a chime (`pre_announce_url`) and leading DAC wake-up silence (`lead_in_ms`) merged into a single gapless MP3 stream, then atomically restores prior amplifier power states, matrix source routing, hardware volumes (including previously-OFF rooms), and `DecoderPool` groups.

Announcements on each gateway are serialized by a per-gateway `AnnouncementCoordinator` with a bounded FIFO queue (up to `5` pending announcements; exceeding the queue raises `announce_queue_full`). Before starting playback on the backend decoder, the coordinator suspends anti-hiss auto-off and auto-join timers, pauses any active owning Music Assistant player or `sync_group` without reporting `off` (preventing `sync_group` dissolution), silences any non-targeted ON rooms on the decoder's source, runs media preparation, IP decoder waking, and SCS bus framing concurrently (skipping redundant routing on bus-confirmed environments and querying unknown target volumes best-effort before applying `volume`), awaits deterministic SCS bus delivery (`written` futures) with smart relay-settle overlap, and guarantees silent-first restore (`Volume → Power OFF → Matrix Routing → Wake active silenced listeners`, never waking parked, paused, or stray silent rooms back ON) in a `finally` block even on error or cancellation.

> [!NOTE]
> - **Source Selection (`message` XOR `media_content_id`)**: Provide **either** `message` **or** `media_content_id`, never both and never neither (`announce_invalid_source`).
> - **Target Filtering & Multi-Gateway Support**: Any Home Assistant target (`entity_id`, `area_id`, `device_id`, `floor_id`, `label_id`) is supported. `MyHOMESoundSource` FM tuner entities are automatically skipped when mixed with room amplifier zones; if zero valid room zones remain, the action raises `ServiceValidationError` (`announce_no_target_zones`). Targets spanning multiple gateways run concurrently per gateway.
> - **Decoder Prerequisite**: At least one streaming decoder must be configured in the gateway's integration Options (**Configure → Decoders**); otherwise the action raises `ServiceValidationError` (`announce_no_decoders`).
> - **Single-Stream `ffmpeg` Merge**: When `pre_announce_url` is provided (or `lead_in_ms > 0` during merging), the integration merges the silence pad, optional chime, and speech into a single 192 kbps stereo MP3 served over an ephemeral cryptographic token URL (`/api/myhome/announce/<token>.mp3`). If `ffmpeg` is not available on the host, the integration logs a warning and falls back to sequential playback.
> - **Music Assistant Sync Groups**: Because Music Assistant Sync Groups bypass HA's native `announce=True` route, call `myhome.announce` (or `tts.speak` / `media_player.play_media(..., announce=True)`) directly against your MyHOME room targets for multi-room native chime/TTS announcements with full snapshot/restore. See [Music Assistant Announcement Behavior & Recommended Settings](media_player.md#music-assistant-announcement-behavior-recommended-settings).

### Fields
| Parameter | Type | Required | Description | Example |
| :--- | :---: | :---: | :--- | :--- |
| `entity_id` | target | **Yes** | One or more MyHOME `media_player` room amplifier entities (also accepts `area_id`, `device_id`, `floor_id`, or `label_id`). | `media_player.living_room_sound` |
| `message` | string | No* | Text to synthesize via Home Assistant text-to-speech (mutually exclusive with `media_content_id`). | `"Dinner is ready!"` |
| `tts_entity` | entity id | No | Target `tts.*` entity used to synthesize `message` (required when `message` is set and no default TTS engine is configured). | `tts.piper` |
| `language` | string | No | Optional language override passed to the TTS engine (e.g. `en-US`, `nl-NL`, `fr-FR`, `it-IT`). | `"en-US"` |
| `tts_options` | mapping | No | Optional engine-specific TTS options dictionary (for example a voice name). | `{"voice": "en_US-lessac-medium"}` |
| `media_content_id` | string | No* | Audio URL, `/local/...` path, or `media-source://` URI to play (mutually exclusive with `message`). | `"media-source://media_source/local/alerts/doorbell.mp3"` |
| `media_content_type` | string | No | Media MIME or Home Assistant content type for `media_content_id` (default `music`). | `"music"` |
| `pre_announce_url` | string | No | Optional chime URL, `/local/...` path, or `media-source://` URI merged ahead of the announcement into a single gapless stream. | `"/local/sounds/chime.mp3"` |
| `volume` | float | No | Temporary amplifier volume (`0.0`–`1.0`) applied to targeted zones during the announcement. | `0.65` |
| `restore` | boolean | No | Restore pre-announcement amplifier power, matrix sources, volumes, and groups after playback (default `true`). | `true` |
| `lead_in_ms` | integer | No | Optional leading silence (`0`–`2000` ms; automatic `500` ms warm / `1800` ms cold when omitted) prepended before the chime/speech when merging audio so Cast/network DAC output unmute never clips the opening of the announcement. | `500` |
| `timeout` | float | No | Maximum seconds to wait for announcement playback to finish before restoring hardware state (`5`–`300` s, default `60` s). | `60` |

\* Exactly one of `message` or `media_content_id` must be provided.

### Example YAML Call
```yaml
action: myhome.announce
target:
  entity_id:
    - media_player.living_room_sound
    - media_player.kitchen_sound
data:
  message: "Dinner is ready!"
  tts_entity: tts.piper
  language: "en-US"
  pre_announce_url: "/local/sounds/chime.mp3"
  volume: 0.65
  lead_in_ms: 500
  restore: true
  timeout: 60
```
