# Supported Functions

What the integration does — and does not — do for each OpenWebNet subsystem (`WHO`) and Home Assistant platform. Hardware and gateway models are listed in [Hardware Compatibility](../getting-started/hardware-compatibility.md); the wire-level conformance corpus is in the [Protocol Conformance Matrix](../protocol_conformance_matrix.md). Things that are deliberately *not* supported, and why, are in [Known Limitations](known_limitations.md).

Legend: ✅ supported · 👁️ read-only · ⚙️ via a service, not an entity · ❌ not supported

## Subsystems

| WHO | Subsystem | Platform(s) | Status | Notes |
| :---: | :--- | :--- | :---: | :--- |
| 0 | Scenarios (scenario modules) | — | ⚙️ | Send `*0*<what>*<where>##` with `myhome.send_message`; no entity is created. |
| 1 | Lighting | `light`, `switch`, `cover`, `binary_sensor`, `sensor`, device triggers | ✅ | Lighting actuators, declared relay switches & impulse covers, motion/lux sensors, and wall-control hold device triggers (`light_hold`, `light_hold_repeat`, `light_hold_release` / `myhome_light_hold_event`); see the platform tables below. |
| 2 | Automation (shutters, blinds) | `cover`, `number`, device triggers | ✅ | Timed, position-reporting (with `minimum_position_step` config `number`), and Venetian slat-tilt actuators, plus gateway-level centralized shutter device triggers. |
| 3 | Load control (legacy) | — | ❌ | F421 load disconnection; not implemented. |
| 4 | Thermoregulation | `climate`, `switch`, `binary_sensor`, `sensor` | ✅ | Zone thermostats, central units 3550 (`#0`) and 4695 (`#0#1`), probe-less thermo actuator switches, zone-0 circulation pump binary sensors (`0#1`..`0#9`), probes. |
| 5 | Burglar alarm | `alarm_control_panel` | 👁️ | Central unit status (read-only) plus `myhome_alarm_event` on the event bus; arm/disarm through installer-programmed AUX frames — see [alarm](alarm.md#arming-and-disarming). |
| 6 | Door entry | `lock`, event bus | ✅ | Door strikes (`*6*10*<where>##`), lock release status, and `myhome_doorbell_event`. Requires a gateway whose firmware routes `WHO 6` and that sees the door-entry riser: `MH200`, `MH202`, `F453` (firmware-verified); `F453AV`, `F452`, `F452V`, `H4684`, `H4890`, `MH201`, `MH200N` (unverified). Not routed by `F454` / `F459` (`WHO 8` only) or by `MyHomeServer1`, `F455`, `F461`, `F450`, and `F460`. |
| 7 | Video door entry / multimedia | — | ❌ | F453AV video session routing; not implemented. |
| 8 | Video door entry / intercom | event bus | 👁️ | Entrance panel `myhome_doorbell_event` (`*8*1#<1..4>#<mm>*<where>##`) from a gateway that sees the door-entry riser: `F454`, `F459`; `F453AV`, `F452`, `F452V` (unverified); or `MH200` / `MH200N` / `MH202` when the riser reaches their bus (e.g. through an `F422`). |
| 9 | Auxiliary channels | `binary_sensor`, `switch` | ✅ | AUX 0–9 binary sensors (configured in `myhome.yaml`) and per-device **Invert state** configuration switches. |
| 13 | Gateway management | — | ⚙️ | Clock sync (`myhome.sync_time`), firmware / model / identity for the device registry and diagnostics. |
| 14 | Actuator lock | `button` | ✅ | Lock / unlock buttons on every light, switch and cover device. |
| 15 | CEN scenario pushbuttons | device triggers | ✅ | Short / long press and short / long release (buttons `00..31`), `myhome_cen_event`. |
| 16 | Sound system | `media_player`, `number`, `button` | ✅ | F441 / F441M matrices, F500 / F500N FM radio tuners, streaming proxy for network decoders, native audio announcements (`MEDIA_ANNOUNCE` & `myhome.announce`). |
| 17 | Scenario programmer (scenes) | — | 👁️ | Fires `myhome_scene_event` on scene start/stop/enable/disable; no entity is created. |
| 18 | Energy management | `sensor`, `binary_sensor`, `button` | ✅ | Instantaneous active power (W), total / daily / monthly energy counters (Wh), and F522 / F523 load-control actuator Dimension 71 status (`binary_sensor`) + Enable / Force / End-force buttons (`71#0`..`763#0`). |
| 22 | Sound diffusion (audio matrix & FM tuner) | `media_player`, `number`, `button` | ✅ | Full room amplifier zone discovery (`3#A#P` / `5#3#A#P`), power, volume, 2-frame immediate-ACK matrix routing, Dynamic Proxy streaming, speaker groups, and native announcements (`MEDIA_ANNOUNCE` & `myhome.announce`) on `WHO 22`-only gateways (`MyHomeServer1`, `F461`, `3488`; stock `F460` blocks `WHO 22` over LAN via `BlockWho`), F500 / F500N FM tuner control and telemetry (`5#2#S` / `2#S`) across `WHO 22`-only and dual-stack gateways, plus active-source area routing (`4#<area>`) on dual-stack plants. |
| 24 | Lighting management (commercial) | — | ❌ | BMNE500 / BMview controllers; not implemented. |
| 25 | CEN+ pushbuttons and dry contacts | device triggers, `binary_sensor`, `switch` | ✅ | Short / long press, hold repeat, release, rotary dials (`myhome_cenplus_event`), Scenario Plus actions `WHAT = 11..15` (`myhome_scenario_plus_event` + `CEN+ Scenario Plus Control` devices), F482 / 3477 dry contacts, and per-device **Invert state** configuration switches. |

## Platforms

### `light` (WHO 1)

| Function | Status | Notes |
| :--- | :---: | :--- |
| On / off | ✅ | Relay and dimmer actuators, including F422 private-bus addresses (`#4#<interface>`). |
| Brightness | ✅ | Dimmers (`dimmable: true` or learned from a level frame). |
| Transitions | ✅ | `software_stepped` (default, up to 25 steps) or the actuator's native fade speed parameter — gateway option. |
| Flash | ✅ | |
| Colour temperature (DALI DT8) | ✅ | Dimension 14, 2000–6535 K; learned from the first colour frame. |
| HS / RGB colour | ✅ | Learned from the first colour frame; modes accumulate, they never replace each other. |
| Hardware timer | ✅ | `myhome.turn_on_timed`: the actuator switches off by itself. |
| Group / area / general commands from wall switches | ✅ | `LightingResyncManager` runs a `500 ms` debounced status sweep (`broadcast_resync`, enabled by default), updates declared `light:` group entities (`where: '#1'`..`'#255'` with optional `members:`), and fires `myhome_group_light_event` / `myhome_area_light_event` / `myhome_general_light_event`. On OpenZigBee USB gateways, wireless `WHAT 32` toggle senders fire `myhome_zigbee_light_event` (`message`, `where`, `event: "toggle"`, `gateway_mac`, and `entry_id`). |
| Wall-control hold device triggers & bus event | ✅ | Wired SCS point-to-point `WHO = 1` lights (and switches) expose `light_hold`, `light_hold_repeat`, and `light_hold_release` device triggers (with optional `direction` and `min_duration`) driven by `myhome_light_hold_event` — see [Wall-Control Hold Device Triggers](lights.md#wall-control-hold-triggers). |

### `switch` (WHO 1 / 4 / 9 / 25)

| Function | Status | Notes |
| :--- | :---: | :--- |
| On / off (lighting relays, WHO 1) | ✅ | Declared under `switch:` in `myhome.yaml` (`class: switch` or `outlet`; `WHO 1` bus traffic otherwise auto-discovers as `light`). |
| Thermoregulation zone / actuator / pump power switch (WHO 4) | ✅ | Probe-less thermo actuator / towel-warmer relays (`Z` or `Z#N`) and zone-0 circulation pumps (`0#1`..`0#9`, paired custom trigger commands required), configured via subentry flow or `myhome.yaml`. |
| Auxiliary / CEN+ contact invert switch (WHO 9 / 25) | ✅ | Per-device **Invert state** configuration switch (`EntityCategory.CONFIG`) paired with WHO 9 and WHO 25 binary sensors. |
| Hardware timer (WHO 1) | ✅ | `myhome.turn_on_timed` (`duration` or `hours` / `minutes` / `seconds`, individual `WHO 1` point addresses only). |
| Wall-control hold device triggers (WHO 1) | ✅ | Wired SCS point-to-point `WHO = 1` switches expose `light_hold`, `light_hold_repeat`, and `light_hold_release` device triggers (excluding `WHO = 4`, `WHO = 9 / 25`, `#9` OpenZigBee, and `expose` virtual addresses). |

### `cover` (WHO 1 / WHO 2)

| Function | Status | Notes |
| :--- | :---: | :--- |
| Open / close / stop | ✅ | Standard WHO 2 shutter actuators. |
| Impulse cover (WHO 1) | ✅ | Pulse-driven gates and garage doors: direct pulses with deadband and sensor feedback by default, and an optional `access:` workflow with phone approval, pre-warning (`myhome_access_prewarning`), and watchdog. |
| Position (position-reporting actuators) | ✅ | Auto-detected on eligible point covers from usable `Dimension 10` levels (`0..100` including [clamped end stops](covers.md#end-stop-drift)), or explicit `advanced: true` / `advanced_shutter: true` in `myhome.yaml` (commands via `Dimension 11`, status via `Dimension 10`; area/general `set_cover_position` requires `interface` `#4#II` or configured `members:`). |
| Position (timed actuators) | ✅ | Virtual position from the travel time: `travel_time` in YAML, measured with `myhome.calibrate_cover`, or set by hand with `myhome.set_cover_travel_time`. |
| Tilt (Venetian blinds) | ✅ | Timed slat rotation (`slat_tilt: true` in `myhome.yaml`, calibrated with `slat_time` in `myhome.set_cover_travel_time`; estimated from `slat_time` on every actuator, including `advanced_shutter: true`, as `WHO 2` carries no slat-angle field on the bus), with opt-in 180° / custom slat tilt geometry (`open_tilt_position`, `closed_tilt_positions`, `tilt_start_angle`, `tilt_end_angle` in `myhome.yaml`) and Home Assistant 2026.12+ live Venetian visual drawing support. |
| Echo suppression | ✅ | The gateway's relay of our own command is not mistaken for a keypad press. |

### `lock` (WHO 6)

| Function | Status | Notes |
| :--- | :---: | :--- |
| Door entry lock (WHO 6) | ✅ | Door entry strikes from `myhome.yaml` with optional constant-time PIN authentication and auto-relock. Never created from bus traffic; `who: "1"` relays are rejected (motorized gates and garage doors are impulse covers). Requires a gateway that routes `WHO 6` and sees the door-entry riser, or **Shared Bus → Secondary** `WHO 6` delegation to one (such as an `MH202` on the riser); `F454` / `F459` route only `WHO 8`. If the gateway rejects `*6*10*<where>##` with `*#*0##` (e.g. `MyHomeServer1`, `F455`, `F461`, `F454`), `lock.unlock` raises `HomeAssistantError` and leaves the entity locked; an unlock not confirmed within 15 s is withdrawn if it has not been sent yet. |
| Doorbell event (WHO 6 / WHO 8) | ✅ | `myhome_doorbell_event` for an entrance panel ringing (WHO 8 call kinds 1-4, WHO 6 call), not for handset-to-handset calls or pager broadcasts. Fired by the gateway that owns the subsystem only (delegatable via `WHO 6` / `WHO 8` on a shared bus). The WHO 6 chime (WHAT 20) is unverified: it is not in the published WHO 6 table and has no capture. |

### `climate` (WHO 4)

| Function | Status | Notes |
| :--- | :---: | :--- |
| Current temperature | ✅ | |
| Target temperature | ✅ | Manual set-point. |
| HVAC modes | ✅ | `heat`, `cool`, `auto`, `off`; heating / cooling support per zone from YAML. |
| Fan speed (3-speed fancoil) | ✅ | Auto-detected from dimension 11/20 frames, or explicit `fan: true`. |
| Proportional 0–10 V output level (`100..200`) | 👁️ | Exposed on `Dimension 20` strictly for explicit `Z#N` (`1 <= Z <= 99`, `1 <= N <= 9`) point actuators as `actuator_levels` (`0..100 %`, excluded from recorder history via `_unrecorded_attributes`) while keeping `actuators` `"on"` / `"off"`, alongside an auto-discovered `%` `sensor` entity per proportional actuator. |
| Current humidity | ✅ | Auto-detected from dimension 60 frames, restored across restarts, or explicit `humidity: true`; dynamically attaches a passive companion `%` `sensor` entity on the zone device. |
| Central unit modes | ✅ | Central unit 3550 (`#0`, with HA-side seasonal propagation) and 4695 (`#0#1`..`#0#96`, with on-bus propagation) as `central: true` zones. 99-zone `#0` is polled via `*#4*#0##` and 4-zone `#0#N` via `*#4*#0#N##` (informational, never raising unresponsive-zone repairs). |
| Weekly programs / scenarios | ❌ | Program selection frames (`*4*11xx*#0##`) can be sent with `myhome.send_message`. |
| Temperature-only probes | 👁️ | `sensor` platform (see below). |

### `alarm_control_panel` (WHO 5)

| Function | Status | Notes |
| :--- | :---: | :--- |
| State (disarmed / armed away / triggered) | 👁️ | Central units 3485 / 3486. |
| Event bus notifications | ✅ | Every `WHO 5` status and zone frame fires `myhome_alarm_event` (`where`, `state`, `state_code`, `is_alarm`, `message`). |
| Arm away / arm home / disarm | ❌ | The central unit rejects WHO 5 arm/disarm over SCS (#564); send the AUX frames it is programmed for with `myhome.send_message`, e.g. from a template alarm panel ([alarm](alarm.md#arming-and-disarming)). |
| Trigger (panic) | ❌ | Not sent; no capture shows the central unit accepting it. |
| Zone status | 👁️ | The panel follows the central unit and the zone-0 broadcast; individual zones are not entities (limitations). |

### `binary_sensor` (WHO 1 / 4 / 9 / 18 / 25)

| Function | Status | Notes |
| :--- | :---: | :--- |
| Dry contacts (CEN+, WHO 25) | ✅ | F428 / 3477 / 3480 / F482 (`3xxx` addresses auto-discover); device class selectable in UI (**Show As**) or YAML. |
| Auxiliary channels (WHO 9) | ✅ | AUX 0–9 (declared under `binary_sensor:` in `myhome.yaml`; not auto-discovered from bus traffic). |
| Motion / presence (WHO 1) | ✅ | Motion frames of lighting sensors (auto-discovered); a timeout restores `off`. |
| Zone-0 circulation pump actuators (WHO 4) | 👁️ | `F430/2` / `F430/4` zone-0 circulation pump relays (`0#1`..`0#9`, configured via UI subentry flow with blank commands or `myhome.yaml`; `device_class: running`, live Dimension 20 state, and `requesting_zones` from `WHAT 4001`/`4002`). |
| Load-control actuator disconnected status (WHO 18) | ✅ | BTicino `F522` / `F523` load-control actuators (`71#0`..`763#0`, auto-discovered from `Dimension 71` frames or declared under `binary_sensor:` in `myhome.yaml`; `device_class: problem`, `on` = load disconnected/shed by load control, with `forced`, `below_threshold` — boolean on `advanced` `F522` units, `null` on non-sensing `basic` `F523` units — `protection`, `local_phase`, `advanced`, `advanced_mode`, and `where` attributes). Independent from WHO 1 `light` entities. |
| Inverted contacts | ✅ | Per-device **Invert state** configuration switch (`EntityCategory.CONFIG`) on WHO 25 and WHO 9 devices, or `inverted: true` in `myhome.yaml`. |

### `sensor` (WHO 1 / 4 / 18)

| Function | Status | Notes |
| :--- | :---: | :--- |
| Instantaneous power (W) | ✅ | Push-driven; `myhome.start_sending_instant_power` requests a burst of readings (`myhome.stop_sending_instant_power` stops it). |
| Energy total / today / month (Wh) | ✅ | Today and month are **disabled by default**. |
| Temperature (zones and probes) | ✅ | Confirmed `WHO = 4` climate zones (`1..99` and 4-zone `4695` central units `#0#1`..`#0#96`; 99-zone `#0` has no room probe) automatically expose a strictly passive (`should_poll = False`) companion temperature `sensor` (`°C`, `state_class: measurement`, `RestoreSensor`) attached to the zone/central-unit device for Long-Term Statistics; standalone probes (`WHERE ≥ 100` or Dimension 15) auto-discover independently (polled only when silent), and explicit `sensor:` entries in `myhome.yaml` remain supported without duplicates. |
| Proportional 0–10 V actuator output level (`%`) | ✅ | Auto-discovered strictly for explicit `Z#N` (`1 <= Z <= 99`, `1 <= N <= 9`) `Dimension 20` reports (`*#4*Z#N*20*100..200##`) and attached to the zone's `climate` device; inherits `SensorEntity` (`unknown` after restart until the first bus report) and registers `watch_zone_actuators` (startup/reconnect) plus `homeassistant.update_entity` where supported. Discrete `0..22` actuators create no extra entities. |
| Illuminance (lux) | ✅ | WHO 1 light sensors. |
| Humidity | ✅ | Dynamically created passive companion `sensor` (`%`, `state_class: measurement`) attached to the zone's `climate` device only when the zone reports `Dimension 60` humidity, restores prior humidity state, or configures `humidity: true`; never polls `*#4*Z*60##`. |
| Gateway diagnostic sensors (`Connected since`, `Event connections`) | ✅ | Integration-level event-session telemetry on every gateway device (`EntityCategory.DIAGNOSTIC`, zero bus frames): `Connected since` (`device_class: timestamp`, enabled by default, tracks this gateway's own grace-filtered availability independently of warm standby) and `Event connections` (`state_class: total_increasing`, **disabled by default**). |

### `button` (WHO 14 / 16 / 18 / 22)

| Function | Status | Notes |
| :--- | :---: | :--- |
| Lock / unlock actuator | ✅ | On every light, switch and cover device (`EntityCategory.CONFIG`) on gateways that accept outbound `WHO = 14` commands. Omitted and pruned on `F450`, `F455`, and `L4686SDK` (whose firmware rejects outbound `*14*0/1*<WHERE>##` before the bus with `*#*0##` NACK, unless backed by a `WHO = 14`-capable shared-bus secondary), while passive `*14*0/1*<WHERE>##` event tracking stays active on `F455` and `L4686SDK`. A press waits for the gateway's answer and raises an error when the gateway rejects the frame with NACK (`command_rejected`, e.g. an unpopulated address `*14*0*99##` on `F461` / `MyHomeServer1`, `tests/fixtures/traces/f461_who14_live_2026-10-18/README.md`), when the frame could not be delivered (`command_not_delivered`), or when it was not confirmed within 15 s (`command_not_confirmed`). |
| Load-control actuator Enable / Force / End force | ✅ | On every discovered or configured `WHO = 18` `F522` / `F523` load-control actuator (`71#0`..`763#0`): **Enable** (`*18*71*7N#0##`), **Force** (`*18*73*7N#0##`, device default forcing duration), and **End force** (`*18*74*7N#0##`). Omitted and pruned on gateways without WHO 18 actuator support (`F450`, `F453`, `H4684`, `MH200`). Each press waits for gateway confirmation and raises `HomeAssistantError` on NACK or delivery failure. |
| FM tuner seek up / down | ✅ | Companion *Seek up* and *Seek down* buttons on every declared F500 / F500N `Audio Source` device (`WHO 16` `*16*5000/5100*10S##` or `WHO 22` `*22*5/6*2#S##`). |

### `number` (WHO 2 / 16 / 22)

| Function | Status | Notes |
| :--- | :---: | :--- |
| Native cover minimum position step | ✅ | `number.<cover>_minimum_position_step` (`1–5 %`, step `1 %`, `NumberMode.BOX`, `EntityCategory.CONFIG`) on every point-to-point native WHO 2 cover device (persists in config entry options and overrides `myhome.yaml` `min_position_delta`). |
| FM tuner manual frequency | ✅ | `number.<source>_frequency` (`87.50–108.00 MHz`, `0.05 MHz` step, `NumberMode.BOX`) on every declared F500 / F500N `Audio Source` device (`*#16*10S*#6*0*<kHz>##` or `*#22*2#S*#5*1*<10kHz>##`). |

### `media_player` (WHO 16 / 22)

| Function | Status | Notes |
| :--- | :---: | :--- |
| On / off, volume, mute, source 1–4 | ✅ | Per zone / amplifier (`WHO 16` on `WHO 16` / dual-stack gateways; native `WHO 22` `3#A#P` commands and 2-frame matrix routing on `WHO 22`-only gateways `MyHomeServer1`, `F461`, `3488`; stock `F460` blocks `WHO 22` over LAN via `BlockWho`). |
| FM radio tuner sources (F500 / F500N) | ✅ | Power on/off, stored presets (`Station 1`–`5` by default, dynamically expanding up to `Station 1`–`15` on `WHO 22`), RDS programme text, custom `tuner_pictures` (`MHz=URL`), Media Browser (`BROWSE_MEDIA`), direct frequency tuning (`myhome.tuner_set_frequency` / `play_media`), hardware seek (`myhome.tuner_seek_up` / `tuner_seek_down`), and preset storage (`myhome.tuner_store_station`). |
| Streaming (play, pause, next, previous) | ✅ | Only when decoders are mapped in the options flow: the zone becomes a Music Assistant / Spotify target and routes the matrix (`WHO 16` or `WHO 22`) to a free decoder. |
| Media metadata | 👁️ | Mirrored from the decoder while a stream is active, or decoded from live FM RDS on tuner sources. |
| Speaker groups | ✅ | Home Assistant `join` / `unjoin`, optional `auto_join_streaming`, and Music Assistant sync groups: rooms of a group share one decoder and one source (Environment `0` zones `01`–`09` omit `GROUPING` unless an explicit `WHO 22` `output_area` `1`–`9` is known/configured). See [Multi-Room Audio Grouping](media_player.md#multi-room-audio-grouping-music-assistant-home-assistant). |
| Audio announcements (`MEDIA_ANNOUNCE` & `myhome.announce`) | ✅ | Available on both `WHO 16` and `WHO 22`-only room zones once at least one streaming decoder is mapped in Options: supports standard `play_media(..., announce=True)` (with 50 ms `tts.speak` multi-zone coalescing and active group-leader expansion) and `myhome.announce` (optional `ffmpeg` single-stream chime + `lead_in_ms` merge, Music Assistant `sync_group` zero-dissolution pause/resume, and atomic hardware/volume/group restore). See [Native Announcements & Intercom](media_player.md#native-announcements-intercom). |

### Device triggers (WHO 1 / 2 / 15 / 25)

| Trigger | CEN (`WHO = 15`) | CEN+ (`WHO = 25`) |
| :--- | :---: | :---: |
| Short press (`pushbutton_short_press`) | ✅ | ✅ |
| Short release (`pushbutton_short_release`) | ✅ | ❌ |
| Long press (`pushbutton_long_press`) | ✅ | ✅ |
| Long press repeat while held (`pushbutton_long_press_repeat`) | ❌ | ✅ |
| Long release (`pushbutton_long_release`) | ✅ | ✅ |
| Rotary dial clockwise / counter-clockwise, slow & fast (`rotary_cw_slow`, `rotary_cw_fast`, `rotary_ccw_slow`, `rotary_ccw_fast`) | ❌ | ✅ |

Buttons `0`–`31` (`button_0`..`button_31`) per device for both CEN and CEN+; every trigger carries the gateway MAC so multi-gateway plants do not cross-fire.

In addition to the 9 CEN / CEN+ pushbutton and rotary trigger types above (which are suppressed on USB/serial `3578` OpenZigBee gateway devices), every MyHOME gateway device exposes **3 centralized shutter (`WHO = 2`) device triggers** driven by general automation broadcasts (`myhome_general_automation_event`, covering `WHERE = 0`, `0#4#<interface>`, and `0#9` on `3578` OpenZigBee gateways):

| Gateway Trigger | Bus Broadcast (`WHO = 2`) | Notes |
| :--- | :--- | :--- |
| Centralized shutter open (`centralized_shutter_open`) | `*2*1*0##` | Scoped to the parent gateway MAC. |
| Centralized shutter close (`centralized_shutter_close`) | `*2*2*0##` | Scoped to the parent gateway MAC. |
| Centralized shutter stop (`centralized_shutter_stop`) | `*2*0*0##` | Scoped to the parent gateway MAC. |

Every wired SCS point-to-point `WHO = 1` `light` and `switch` device (excluding collective scopes, `#9` OpenZigBee, and `expose` virtual addresses) also exposes **3 wall-control hold (`WHO = 1`) device triggers** driven by `myhome_light_hold_event`, each with optional **`direction`** (`any` / `up` / `down`) and **`min_duration`** (`0.0–60.0 s`, step `0.5 s`) UI filters — see [Wall-Control Hold Device Triggers](lights.md#wall-control-hold-triggers):

| Light / Switch Trigger (`WHO = 1`) | Bus Event (`myhome_light_hold_event`) | Options & Notes |
| :--- | :--- | :--- |
| Wall control held (`light_hold`) | `hold_start` / `hold_repeat` | Fires **once per hold session** once `hold_duration >= min_duration` (`direction`: `any` / `up` / `down`, `min_duration`: `0.0–60.0 s`). |
| Wall control held (repeating) (`light_hold_repeat`) | `hold_repeat` | Fires on every subsequent ~0.5 s step while `hold_duration >= min_duration` (`direction` & `min_duration`). |
| Wall control released after hold (`light_hold_release`) | `hold_release` | Fires once when released (`1.2 s` silence or `#30` ↔ `#31` reversal) if `hold_duration >= min_duration` (`direction` & `min_duration`). |

## Bus Events

| Event | WHO | Source & Notes |
| :--- | :---: | :--- |
| `myhome_light_hold_event` | 1 | Wired SCS point-to-point dimmer-mode wall-control holds (`hold_start`, `hold_repeat`, `hold_release`, with `direction`, `repeat_count`, `hold_duration`, `step_elapsed`, `where`, `what`, `gateway_mac`, `entry_id`, `message`). |
| `myhome_group_light_event` / `myhome_area_light_event` / `myhome_general_light_event` | 1 | Collective `on` / `off` lighting commands from wall controls (`#G`, area, or general `0`). |
| `myhome_zigbee_light_event` | 1 | Wireless OpenZigBee `WHAT = 32` toggle senders (`*1*32*<ADDR><UNIT>#9##`) on `3578` / `088328` USB gateways. |
| `myhome_group_automation_event` / `myhome_area_automation_event` / `myhome_general_automation_event` | 2 | Collective `open` / `close` / `stop` shutter commands (`#G`, area, or general `0`, backing gateway centralized shutter triggers). |
| `myhome_alarm_event` | 5 | Burglar alarm central unit and zone status updates (`where`, `state`, `state_code`, `is_alarm`, `message`). |
| `myhome_doorbell_event` | 6 / 8 | Entrance-panel doorbell calls (`WHO = 6` call and `WHO = 8` call kinds `1..4`). |
| `myhome_cen_event` | 15 | CEN pushbutton press / release events (`object`, `pushbutton`, `event`, `where`, `gateway_mac`, `entry_id`). |
| `myhome_scene_event` | 17 | Scenario programmer lifecycle notifications (start, stop, enable, disable). |
| `myhome_cenplus_event` / `myhome_scenario_plus_event` | 25 | CEN+ pushbutton / rotary dial events and Scenario Plus (`WHAT = 11..15`) actions. |
| `myhome_access_prewarning` / `myhome_cover_calibration` | 1 / 2 | Impulse gate access pre-warning notifications and `WHO = 2` cover calibration progress events. |
| `myhome_message_event` | All | Raw OpenWebNet frame stream (opt-in via **Generate Events** in gateway options). |

## Services

All services are documented in the [Services Reference](services.md): `send_message`, `turn_on_timed`, `sync_time`, `start_sending_instant_power`, `stop_sending_instant_power`, `sweep_bus`, `calibrate_cover`, `stop_cover_calibration`, `set_cover_travel_time`, `reset_cover_travel_time`, `tuner_seek_up`, `tuner_seek_down`, `tuner_set_frequency`, `tuner_store_station`, `send_scenario_plus_command`, `cancel_cover_request`, `acknowledge_cover_fault`, `start_bus_recording`, `stop_bus_recording`, `bus_recording_status`, `announce`.

## Diagnostics and tooling

| Function | Status | Notes |
| :--- | :---: | :--- |
| Config-entry diagnostics download | ✅ | Gateway identity, profile, queue depth, bus-monitor ring buffer; credentials redacted. |
| Bus monitor Lovelace card | ✅ | Live trace, sweep, export, raw send (administrators only). |
| Repair issues | ✅ | 22 self-clearing and interactive repair issues across gateway identity/auth/timezone/F460 LAN block, shared-bus topology & warm-standby failover, heating central units & unresponsive zones, unmapped actuator statuses, bus collision storms, audio decoder companions, legacy YAML import, and cover calibration cutoffs — see [Home Assistant Repairs](../diagnostics/repair-issues.md). |
| Gateway connection diagnostic sensors (`Connected since`, `Event connections`) | ✅ | `EntityCategory.DIAGNOSTIC` sensors on every gateway device (`Connected since` timestamp enabled by default; `Event connections` `total_increasing` counter disabled by default). Latency and frame traces remain in the diagnostics download and Bus Monitor card. |
