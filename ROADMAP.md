# MyHOME for Home Assistant — Project Roadmap & Community Consultation

Welcome to the development roadmap and community consultation for the **MyHOME for Home Assistant** integration.

Our overarching mission is to provide the most reliable, complete, and high-performance integration between Home Assistant and the BTicino / Legrand SCS OpenWebNet ecosystem. We adhere to strict standards: **zero-latency asynchronous architecture**, **hardware-level protocol fidelity**, **100% automated test coverage**, and **full Home Assistant Core 2025/2026 compatibility**.

---

## 🗺️ Current Delivery Status (v2.1.0 Stable on `master`)

Through intense community collaboration and engineering, the major architectural milestones originally planned across Phases 1 through 4 shipped across **`v2.0.0` – `v2.0.4`**, and **`v2.1.0`** on `master` (shipped with `OWNd 2.1.0`) delivers the dedicated **MyHOME Administration Sidepanel**, **Native Intercom (`MEDIA_ANNOUNCE` / `myhome.announce`) & `WHO = 22`-only Room Audio Zones**, **USB/Serial OpenZigBee Gateways (`BTicino 3578` / `Legrand 088328`)**, **`WHO = 18` `F522`/`F523` Load Control**, **`WHO = 4` Central-Unit & Dial Hardening**, **Firmware-Aware `WHO = 1` Area Discovery**, and **Read-Only Gateway Capability Probing** — all validated with **100% statement test coverage**. Furthermore, **Phase 5 (Home Assistant Integration Quality Scale)** remains satisfied at the **🏆 Platinum Quality Scale** with strict `mypy` typing enforced with zero errors across all modules.

```mermaid
gantt
    title MyHOME Integration Status & Roadmap
    dateFormat  YYYY-MM-DD
    section Delivered in v2.0.0b13
    Phase 1 - Async TCP Transport, Core Features & Bus Monitor      :done, 2026-08-01, 2026-09-01
    Phase 2 - Standalone OWNd Library (P1) & CEN Triggers (P2)      :done, 2026-09-01, 2026-09-11
    Phase 2 - Native DIN Bus Timers (WHO 1)                         :done, 2026-09-01, 2026-09-11
    Phase 3 - Central Unit 3550/4695 (P4) & Multi-Gateway (P6)      :done, 2026-09-01, 2026-09-11
    Phase 4 - Real-World Trace Replay CI Fixture Engine (P5)        :done, 2026-09-01, 2026-09-11
    DALI Tunable White & Native HSV Color                           :done, 2026-09-01, 2026-09-11
    WHO 18 Energy Power/Meters & WHO 16 Audio Matrix Proxy          :done, 2026-09-01, 2026-09-11
    P7 Lighting Groups & Debounced Resync (#367/#376/#377/#391)     :done, 2026-09-12, 2026-09-17
    Phase 5 - Platinum Quality Scale (IQS) & Strict Typing          :done, 2026-09-15, 2026-09-17
    OWNd 2.0.0b8 Engine (PEP 561 py.typed & HMAC Refactor)          :done, 2026-09-16, 2026-09-18
    Physical MH201 Plant Trace Replay Fixture (#390)                :done, 2026-09-16, 2026-09-17
    Repairs Framework Expansion (Timezone 999 & Unknown Model #387/#388) :done, 2026-09-16, 2026-09-17
    Versioned Documentation Platform (MkDocs & Mike #399)           :done, 2026-09-17, 2026-09-17
    section Delivered in v2.0.0b14 – b16
    Multi-Gateway Plant Isolation (#453) & Climate Zone State (#457) :done, 2026-09-19, 2026-09-30
    Device Fault Repairs (#593) & Ignored Addresses (#621)          :done, 2026-10-01, 2026-10-07
    Cover Start-Up Floor & Full Runs (#702, #707, #708)             :done, 2026-10-08, 2026-10-17
    Venetian Blind Slat Tilt (#508) & Impulse Gate Covers (#667)    :done, 2026-10-08, 2026-10-19
    WHO 22 Tuner RDS (#695) & WHO 25 Scenario Plus (#671)           :done, 2026-10-08, 2026-10-16
    Expose HA Entities to the Bus (#750)                            :done, 2026-10-14, 2026-10-21
    section Delivered in v2.0.0b17
    Cover End-Stop Settle (#834, #847) & Min Delta (#778)           :done, 2026-10-22, 2026-11-04
    Central Unit 3550 Hydration & Actuator Switch (#817, #846)       :done, 2026-10-25, 2026-11-04
    OWNd 2.0.0b13 Pin & Legrand 067292 Alias (#848, #854)           :done, 2026-10-26, 2026-11-04
    F500 FM Tuner Controls & Station Range Bounds (#839, #844)       :done, 2026-10-28, 2026-11-04
    Dimmer Preset Echo & Coarse Curve Alignment (#828, #852)         :done, 2026-10-28, 2026-11-04
    section Delivered in v2.0.0b18
    Live Cover Animation (~1 s) & Venetian Tilt on Dim 10 Stops (#870, #900) :done, 2026-11-05, 2026-11-14
    WHO 4 Startup Pacing, Offset Reads & 3100 Auto (#887, #902, #909) :done, 2026-11-05, 2026-11-14
    Expose Virtual Dimmer Hold-Up & Firmware Gates (#883, #904)      :done, 2026-11-09, 2026-11-14
    OWNd 2.0.0b14 Pin & BTicino F453 Identity (#901, #909)           :done, 2026-11-13, 2026-11-14
    section Delivered in v2.0.0
    RestoreSensor kWh Fix, Dim 19/20 Idle & N4692 Knob (#913, #914, #921) :done, 2026-11-14, 2026-11-15
    Marketplace 2026.11, Apache-2.0 Docs & Golden Corpus (#906, #922, #923) :done, 2026-11-14, 2026-11-15
    Dim 10 Auto-Detect, Silent-Zone Poll, Motion Timer & OWNd 2.0.1 (#927, #931, #933, #935, #938–#940, #942) :done, 2026-11-16, 2026-11-17
    section Delivered in v2.0.1 – v2.0.4
    WHO 14 Lock Tracking, 4695 4-Zone CU & Climate Companions (#977, #995, #1000) :done, 2026-11-18, 2026-11-26
    Lossless Gzipped Bus Trace Recorder, 3488 Gateway & Zone-0 Pumps (#1039, #1040, #1046) :done, 2026-11-27, 2026-12-02
    HA 2026.12 Cover Slat Tilt Geometry & Security Hardening (#1072, v2.0.4) :done, 2026-12-03, 2026-12-08
    section Delivered in v2.1.0
    MyHOME Administration Sidepanel & Cover Deep-Links (#374, #1077, #1085, #1109, #1159) :done, 2026-11-22, 2026-12-20
    Native Intercom (MEDIA_ANNOUNCE / myhome.announce) & WHO 22 Room Zones (#1078, #1079, #1081) :done, 2026-12-08, 2026-12-14
    USB / Serial OpenZigBee Gateways — BTicino 3578 / Legrand 088328 (#233, #956) :done, 2026-12-08, 2026-12-14
    WHO 18 F522/F523 Load Control, F460 LAN Guard & Standalone Lux (#1083, #1099, #1100, #1152) :done, 2026-12-09, 2026-12-19
    section Release Milestones
    Stable v2.0.0 – v2.0.4 on master (PR #232)                      :done, 2026-11-17, 2026-12-08
    Stable v2.1.0 on master (PR #1082)                              :done, 2026-12-09, 2026-12-20
```

---

## 📦 What is Shipped & Operational (v2.0.x & v2.1.0)

The following table summarizes the completed architectural features and protocol subsystems verified across the `v2.0.x` and `v2.1.0` stable releases:

| Priority / Feature | Subsystem | Implementation Status | Highlights |
|---|---|---|---|
| **MyHOME Administration Sidepanel & Deep-Links** | Frontend / WHO=2 | ✅ **Shipped (v2.1.0)** (#374, #1077, #1085, #1091, #1101, #1109) | Built-in administrator panel ([guide](docs/sidepanel.md)) with gateway cards, searchable WHO-grouped inventory, inline name/area editing, embedded per-gateway Bus Monitor with tab-persistent tracing, guided WHO=2 cover calibration (basic + nonlinear tape refinement + reusable shared profiles), and device (`homeassistant://`) & cutoff Repair (`/myhome?...`) deep-links. |
| **Native Intercom & `WHO = 22` Room Audio Zones** | WHO=16 / 22 | ✅ **Shipped (v2.1.0)** (#1078, #1079, #1081) | Full `WHO = 22`-only room amplifier zone support (`MyHomeServer1`, `F461`, `3488`), native `MediaPlayerEntityFeature.MEDIA_ANNOUNCE` (`tts.speak`, Assist, Music Assistant), `myhome.announce` with FFmpeg chime + TTS merging and atomic matrix restore, and ready-to-use doorbell blueprints ([guide](docs/configuration/intercom.md)). |
| **USB / Serial OpenZigBee Gateways (`3578` / `088328`)** | Serial / WHO=1, 2, 13 | ✅ **Shipped (v2.1.0)** (#233, #956) | Native `19200 8N1` USB/serial and remote `socket://` / `rfc2217://` coordinator transport ([guide](docs/configuration/openzigbee.md)), zero-RF `.storage` boot, yield-aware mesh discovery (`*13*65*##`, `*#13**66*<p>##`), `#9` lights/dimmers/shutters/motion sensors, and `myhome_zigbee_light_event` wireless toggle events. |
| **Lossless Background Bus Trace Recorder** | Core / Diagnostics | ✅ **Shipped (v2.0.2)** (#1046) | Admin-only `myhome.start_bus_recording`, `myhome.stop_bus_recording`, and `myhome.bus_recording_status` writing daily-rotated, privacy-scrubbed `.jsonl.gz` traces with zero extra gateway sockets. |
| **Cover Live Animation, Tilt Geometry & Calibration** | WHO=2 | ✅ **Shipped** (#778, #834, #847, #870, #900, #1072) | ~1 s interpolated live position during timed runs, drift-bounded full-run settle, `min_position_delta` (`1–5 %` `number`), HA 2026.12 opt-in slat tilt geometry (`-90°..+90°`, two-step homing), and Venetian slat-tilt tracking across intermediate `Dimension 10` stops. |
| **Expose HA Entities to the Bus** | Core / WHO=1, 2, 4, 13, 18 | ✅ **Shipped** (#750, #883, #904, #993) | Declarative `expose` engine with 2-step `A`/`PL` wizard: virtual WHO 1 / WHO 2 actuators (with `H4652/2` hold-up step-up, retry dedup, and UI action selectors), firmware-gated WHO 4 / WHO 18 virtual probes, and event-loop-safe WHO 13 bus clock. |
| **Venetian Blinds, Impulse Gates & Cover Start-Up Floor** | WHO=2 / WHO=1 | ✅ **Shipped** (#508, #667, #702, #707, #708) | Slat tilt as timed slat pulses (`slat_tilt`, `slat_time`); impulse garage / gate covers on WHO 1 relays with optional safety approval; per-cover `min_motor_pulse`, full runs at 0 % / 100 %, and timed runs ended at the actuator's stop status. |
| **Standalone Protocol Engine (P1)** | Core | ✅ **Shipped** (`OWNd==2.1.2`) | Extracted into an independent, strongly typed Python library on PyPI; PEP 561 `py.typed` compliance, firmware-oracle-aligned gateway profiles (including `3488` and `3578`), `WHO = 18` load-control builders, and `WHO = 22` sound-diffusion support. |
| **Lighting Groups & General Debounced Resync (P7)** | WHO=1 | ✅ **Shipped** (#367, #376, #377, #391, #964, #1013) | Declared groups under `light:` in `myhome.yaml` (`where: '#G'`, optional `members:`) with aggregate status or `assumed_state`; 500 ms debounced sweep with echo-loop protection, point-to-point read-back confirmation, and centralized `FrameRouter` integration. |
| **Strict Typing & Platinum Quality Seal** | Core / IQS | ✅ **Shipped** (`quality_scale.yaml`) | 100% compliance across all Bronze, Silver, Gold, and Platinum rules; strict `mypy` typing with 0 errors across all integration modules. |
| **CEN / CEN+ UI Device Triggers (P2)** | WHO=15 / 25 | ✅ **Shipped** | First-class Home Assistant UI device triggers with string-preserved addressing (`"0001"`), gateway MAC isolation, and all 8 press/held/release actions. |
| **Native Hardware Bus Timers** | WHO=1 | ✅ **Shipped** | Offloaded countdown timers on Legrand DIN actuators (F411) via the dedicated `myhome.turn_on_timed` service action (`0.5–918,000` seconds). |
| **Central Unit Coordination (P4)** | WHO=4 | ✅ **Shipped** (#817, #846, #983, #1000, #1067) | Dedicated master coordination for 99-zone Central Unit (`#0`, model 3550) and unified 4-zone Central Unit (`#0#1..#0#96`, model 4695), zone-0 circulation pumps (`0#1..0#9`), passive companion temperature/humidity & 0–10 V actuator output sensors, and cross-season program restore. |
| **Multi-Gateway Isolation (P6)** | Core / Dispatcher | ✅ **Shipped** (#453, #1032) | Namespaced event dispatchers (`f"myhome_cen_event_{mac}"`), device trigger filtering by parent gateway MAC (`via_device`), shared-bus secondary delegation (including `WHO = 6 / 8 / 14 / 16`), and warm-standby failover. |
| **Real-World CI Trace Replay (P5)** | Testing / CI | ✅ **Shipped** | Automated pytest fixture engine (`tests/test_trace_replay.py`) replaying frozen on-wire bus captures across 12 physical gateway families directly against HA state machines. |
| **DALI Tunable White & Dimmers** | WHO=1 | ✅ **Shipped** | DALI DT8 tunable white (Kelvin 2000K–6535K / mireds, Dimension 14), HSV color auto-promotion (Dimension 12), standalone illuminance sensors (`Dimension 6`, #1100), and dimming speed curves. |
| **Fancoil Thermoregulation & Antifreeze Target** | WHO=4 | ✅ **Shipped** (#383, #952, #1045) | 3-speed fancoil control (`auto`, `low`, `medium`, `high`) using dimension 11, off-season fan hiding, 0–10 V proportional output sensors (`Dim 20`), temperature offset tracking, and active antifreeze target preservation across sweeps. |
| **Cover Virtual Positioning, WHO=14 Lock Tracking & Delivery Protection** | WHO=2 / WHO=14 | ✅ **Shipped** (#302, #319, #380, #977, #1059) | Virtual travel-time positioning, 60 s hardware cutoff safety guard, bidirectional `WHO = 14` actuator lock tracking with reconnect re-apply, live bus calibration via the MyHOME sidepanel and `myhome.calibrate_cover`, and delivery failure motion abort. |
| **Sound System 2.0, WHO 22 RDS Tuners & Streaming Proxy** | WHO=16 / 22 | ✅ **Shipped** (#695, #839, #844, #1078, #1079, #1081) | Multi-room matrix amplifier control (`F441`/`F441M` over `WHO = 16` and `WHO = 22`-only zones on `MyHomeServer1`/`F461`/`3488`), `F500`/`F500N` FM RDS tuner controls (`media_player`, `number`, `button`), `4#<area>` active-source tracking, native `MEDIA_ANNOUNCE` / `myhome.announce` intercom, and Dynamic Streaming Proxy (`DecoderPool`) for Music Assistant / Spotify. |
| **Door Entry Locks & Intercom Events** | WHO=6 / 8 | ✅ **Shipped** (#667) | Door lock release entities (`lock.py`, configurable hold pulse and optional PIN confirmation), `myhome_doorbell_event` call triggers, and ready-to-use doorbell notification/announcement blueprints ([guide](docs/configuration/intercom.md)). |
| **Energy Management, Metering & Load Control** | WHO=18 | ✅ **Shipped** (#494, #913, #1099) | Instantaneous active power (`W`), unit-safe cumulative total/daily/monthly energy counters (`Wh`/`kWh`) for `F520` / `F521` / `3522`, plus `F522` / `F523` load-control `Dimension 71` disconnected `binary_sensor` and Enable / Force / End-force `button` entities (`v2.1.0`). |
| **Burglar Alarm** | WHO=5 | ✅ **Shipped** | Armed / disarmed / triggered state (read-only panel), zone 0 synchronization, `myhome_alarm_event` notifications, and optional AUX (`WHO = 9`) arming/disarming bridge for central units (`3485`/`3486`). |
| **Dry Contacts & Technical Alarms** | WHO=25 | ✅ **Shipped** | Dynamic discovery, inverted contact states, `F455` `301–309` canonical normalization, and event dispatching for Legrand 3477 binary sensors. |
| **Gateway Session Supervisor & Latency Tuning** | Core / Gateway | ✅ **Shipped** (#378, #1012, #1083) | Profile-driven `command_session_idle_timeout`, runtime re-authentication protection, `F460` unsupported-LAN detection, and `L4686SDK` clock-read safety guards. |
| **Lovelace Bus Monitor Card** | Frontend | ✅ **Shipped** (`<myhome-openwebnet-bus-monitor>`) | Live scrolling stream, color-coded WHO badges, Firmware Oracle crash guards, syntax injector, privacy-scrubbed **`🔴 Start Trace` / `⏹ Stop Trace`** session recording, and 1-click **`📋 Copy Trace`** / **`💾 Export Trace`** export. |

---

## 🗳️ Community RFC: How Should We Deal With the Last Remaining Items?

With the foundational architecture and primary subsystems delivered, only a small set of specialized protocol capabilities remains from the original RFC #248 gap analysis.

We invite community members, certified installers, and power users to review the options below and share their input in [**RFC Discussion #248**](https://github.com/orgs/OpenWebNet-HA/discussions/248):

---

### 1. 💡 P7: Lighting Groups & General Sync (`WHO = 1`) — ✅ Resolved & Shipped

#### The Technical Context:
In OpenWebNet, lighting actuators can be triggered individually (`WHERE=10`), by group (`WHERE=#1` through `#255`), by environment/room (`WHERE=room`), or generally across the whole plant (`WHERE=0`).
In ideal installations, actuators broadcast individual status frames (`*1*0*10##`, `*1*0*11##`) after executing a group or general command. However, on older gateways or specific actuator configurations, actuators do **not** emit individual status messages, leaving Home Assistant entities out of sync with the physical lights.

#### Delivered Architecture (PRs #367, #376, #377, #391):
Community consensus and engineering converged on a robust two-tier hybrid approach, fully delivered and validated in **v2.0.0b12**:

1. **Truthful Broadcast Event Dispatching (#367)**: `myhome_group_light_event`, `myhome_area_light_event`, and `myhome_general_light_event` report a truthful `event` — strictly `on`/`off` for knowable WHATs, never firing a false `off` for speed, dimming, or toggle frames.
2. **Declared Groups (#376)**: Groups are declared in `myhome.yaml` directly under `light:` (`where: '#G'`, optional `members:`), co-located with `lock_features` (#364). When `members` is specified, state is derived dynamically from member lights like `light.group`; otherwise, it operates as an `assumed_state` light.
3. **Centralized FrameRouter Integration (#391)**: `MyHOMELightGroup` implements the standardized `FrameRouter` interface (`handle_event`), enforced by type checking in `MyHOMEEntity` and an automated PR checklist.
4. **Bidirectional Debounced Fallback Sweep (#377)**: A group, area, or general command arms a 500 ms debounce window (`RESYNC_DEBOUNCE_S = 0.5`) with per-address cancellation. If individual member statuses echo spontaneously (as confirmed on F461, F429G, F454, and physical MH200 captures), the sweep is cancelled. If individual replies do not arrive within the window, a targeted status sweep (`*#1*#G##` / `*#1*A##`) fires, ensuring complete synchronization without bus congestion.

---

### 2. 🪟 P3: Cover Calibration & Dedicated Administration Panel (`WHO = 2`) — ✅ Shipped (v2.1.0)

#### The Technical Context:
Home Assistant provides **virtual travel-time positioning** for standard `WHO = 2` covers (calculating percentage open/closed from calibrated opening and closing durations).
Legrand advanced shutter actuators (such as the `067557`, `LN4672M2`, and `F401`) also support native hardware positioning via `Dimension 10` (`*#2*WHERE*10*BS*LEVEL*...##`), reporting `LEVEL = 255` before physical *Push&Learn* end-stop learning has been completed on the actuator.

#### Shipped Foundation:

* **Interactive Live Bus Calibration Engine (#302, #319, #1035, #1077, #1109)**: Built-in `myhome.calibrate_cover` and `myhome.stop_cover_calibration` service actions with automatic stopwatch timing directly from on-wire frames, 1-click device (`homeassistant://`) and cutoff Repair (`/myhome?...`) deep-links straight into the MyHOME panel's **Calibration** view (replacing the legacy calibration `button` entities retired in `#1109`), reusable cover travel profiles across identical shutters, and a 60-second hardware cutoff safety guard with built-in Repairs fallback.
* **Delivery Failure Motion Abort (#380)**: Immediately stops virtual movement and prevents phantom position advance when a cover frame is rejected or unconfirmed by the gateway.

#### Delivered Administration Panel (#374, #1077, #1085, #1091, #1101, #1109, #1137, #1151, #1159):
The dedicated **MyHOME Administration Sidepanel** is shipped in **`v2.1.0`** on `master`. See the [MyHOME Administration Sidepanel guide](docs/sidepanel.md) and [panel implementation status](docs/panel-status.md).

* **Asymmetric & Nonlinear Travel Profiles**: Configurable independent opening and closing durations plus optional tape-measure nonlinear curve refinement per cover or shared profile.
* **Guided Calibration & Profiles**: Guided **Basic calibration**, tape refinement using saved times, reusable shared profiles with impact previews before saving, and unified wizard exit handling with 10-minute suspended-session retention (`#1101`).
* **Integrated Diagnostics & Bus Monitor**: Embedded per-gateway live Bus Monitor with tab-persistent trace recording (`#1085`), frame filtering, Firmware Oracle crash guards, and diagnostic export directly inside the administration panel.
* **WHO Category Inventory**: Categorized gateway entity inventory with search, live states, and native Home Assistant name/area editing.

---

### 3. 🔒 WHO 14: Actuator Maintenance Locks & Relay Cycle Counters — ✅ Community Consensus

#### The Technical Context:
OpenWebNet WHO 14 handles actuator diagnostics, relay cycle counters, and hardware maintenance locks (preventing physical buttons from toggling a relay during maintenance or security states).

#### Community Resolution:

* **Diagnostic Buttons Preserved (#353)**: Actuator lock and unlock controls are exposed as configuration buttons (`button.py`) under `EntityCategory.CONFIG`, allowing maintenance commands without creating cluttering lock entities.
* **Bus Monitor Visibility**: WHO 14 frames remain fully visible, parsed, and color-coded in the Lovelace Bus Monitor card for diagnostic troubleshooting.

---

### 4. 🏢 WHO 24: Legrand Commercial Lighting Management Room Controllers — ✅ Resolved Scope

#### The Technical Context:
WHO 24 is designed for commercial Legrand Lighting Management controllers (**BMNE500**, **BMview**, **002645**) used in office buildings and schools. Residential MyHOME plants almost universally use standard WHO=1 lighting and DALI gateways (F429).

#### Community Resolution:

* **Scope Deferred**: WHO 24 is deferred as an optional standalone extension, keeping core integration scope focused on residential and commercial SCS bus systems.

---

### 5. 🎵 WHO 22: Sound Diffusion (`bt_multi`), FM RDS Tuners & Active-Source Tracking — ✅ Resolved & Shipped

#### The Technical Context:
In OpenWebNet (`WHO_22.pdf` v1.1.0), `WHO = 22` (*Diffusione Sonora Avanzata*, implemented by `bt_multi` in gateway firmware) is the modern multi-room sound diffusion protocol — **not** an obsolete legacy dialect. Modern `bt_multi`-only gateways (`MyHomeServer1`, `F461`, `3488`; stock `F460` blocks `WHO = 22` over remote LAN via `BlockWho`) implement **only `WHO = 22`** and drop `WHO = 16` frames on the command session, whereas dual-stack gateways (`MH200N`, `MH202`, `F454`, `F459`, `H4890`, `H/L4684` FW ≥ `6.0.0`) bridge both `WHO = 16` and `WHO = 22`.

#### Delivered Architecture (PRs #695, #839, #844, #1078, #1079, #1081):

* **First-Class FM RDS Tuner Entities (`WHO = 16` & `WHO = 22`)**: Full hardware support for declared `F500` / `F500N` / `F500COAX` RDS stereo tuners across `media_player` (live RDS station name, radio text, MHz readout, preset selection via Media Browser & source list, and seek controls), `number` (`87.50–108.00 MHz` manual frequency tuning in `0.05 MHz` / `50 kHz` steps), and `button` (hardware `Seek up` and `Seek down`), plus dedicated `myhome.tuner_seek_up`, `myhome.tuner_seek_down`, `myhome.tuner_set_frequency`, and `myhome.tuner_store_station` service actions.
* **Full `WHO = 22`-Only & Dual-Stack Room Amplifier Support**: Automatic protocol selection per gateway profile so both `F500` / `F500N` FM RDS tuners (`2#S` / `5#2#S`) and multi-room amplifier zones operate natively on `WHO = 22`-only gateways (`MyHomeServer1`, `F461`, `3488`) as well as `WHO = 16` / dual-stack gateways (`MH200`, `MH200N`, `MH202`, `F454`, `F459`, `H4890`, `H/L4684`), including native `MediaPlayerEntityFeature.MEDIA_ANNOUNCE` and `myhome.announce` house intercom orchestration with atomic power, source, volume, and group restore ([Intercom Guide](docs/configuration/intercom.md)).
* **Active-Source Area Tracking & Streaming Proxy Coexistence**: Dual-stack and `WHO = 22`-only gateways track `4#<area>` active-source broadcasts alongside the `DecoderPool` **Dynamic Streaming Proxy**, allowing digital streams from **Music Assistant**, **Spotify Connect**, and **AirPlay** to coexist cleanly with physical `F500` tuners and wall amplifiers.

---

## 🏆 Phase 5 Achieved: Home Assistant Platinum Quality Scale

Originally planned as an extended post-beta milestone, all requirements for the **Home Assistant Integration Quality Scale** have been **fully implemented and verified ahead of schedule**, elevating MyHOME directly to the **🏆 Platinum Quality Scale** ([Home Assistant Integration Quality Scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/)).

Under Home Assistant Core architecture, achieving Platinum requires 100% strict compliance across all Bronze, Silver, and Gold criteria without exception.

### 📊 Quality Scale Compliance & Architecture

```mermaid
graph LR
    subgraph DeliveredTiers["🏆 Delivered Quality Tiers (100% Verified in CI)"]
        B["🥉 Bronze Tier (20/20)<br/>has_entity_name, runtime_data,<br/>async_setup services, config_flow"]
        S["🥈 Silver Tier (10/10)<br/>100% Test Coverage, Translated Exceptions,<br/>PARALLEL_UPDATES=0, Reauth"]
        G["🥇 Gold Tier (21/21)<br/>async_step_reconfigure, strings/icons.json,<br/>Repairs Framework, Complete Docs"]
        P["🏆 Platinum Tier (3/3)<br/>100% Async OWNd, Strict Typing<br/>(0 mypy errors across all modules)"]
        B --> S --> G --> P
    end

    subgraph Release["🌐 Release Lines"]
        U2["Stable v2.0.0 – v2.0.4 on master<br/>(Marketplace & HACS)"]
        U3["Stable v2.1.0 on master<br/>(Sidepanel, Intercom, OpenZigBee 3578)"]
        P --> U2 --> U3
    end

    classDef done fill:#2e7d32,stroke:#1b5e20,color:#ffffff;
    class B,S,G,P,U2,U3 done;
```

### 📋 Detailed Quality Scale Audit Summary

#### 1. 🥉 Bronze Architectural Alignments — ✅ 100% Complete (20/20)

* **`has-entity-name = True`**: Fully implemented across all entity platforms (`MyHOMEEntity` in `custom_components/myhome/myhome_device.py`). Primary entities inherit device naming (`_attr_name = None`), and manual `entity_id` assignment has been eliminated in favor of core registry naming (`tests/test_entity_naming.py`).
* **`runtime-data`**: Replaced all legacy `hass.data[DOMAIN]` global state with typed `ConfigEntry.runtime_data` (`MyHOMERuntimeData` in `data.py`), enforced statically by `scripts/verify_ha_standards.py`.
* **`action-setup`**: Service action registrations (`sync_time`, `send_message`, `sweep_bus`, `turn_on_timed`, etc.) are centralized in `services.py` and registered once in `async_setup`, preventing listener teardown during entry reloads.

#### 2. 🥈 Silver Robustness & Quality Hardening — ✅ 100% Complete (10/10)

* **`test-coverage` (100.0% Strict Statement Coverage)**: Surpasses the core >95% requirement. MyHOME enforces strict 100.0% statement coverage across all integration modules (guarded by `tests/test_coverage_enforcer.py` and CI).
* **`action-exceptions`**: Service actions validate all inputs and raise `homeassistant.exceptions.ServiceValidationError` or `HomeAssistantError` mapped directly to localized translation keys under `exceptions` in `strings.json`.
* **`parallel-updates`**: Declares explicit `PARALLEL_UPDATES = 0` across all 11 platform modules (`light.py`, `switch.py`, `cover.py`, `climate.py`, `sensor.py`, `binary_sensor.py`, `media_player.py`, `button.py`, `number.py`, `alarm_control_panel.py`, `lock.py`) for non-blocking local push stream processing.

#### 3. 🥇 Gold User Experience & Framework Features — ✅ 100% Complete (21/21)

* **`reconfiguration-flow`**: Supports `async_step_reconfigure` in `config_flow.py` (**Reconfigure**) to update gateway IP address (`host`), `port`, or `password` in place, while **Configure** (Options Flow) updates the gateway hardware `model` and runtime options without deleting devices or breaking entity IDs.
* **`strings.json` & `icon-translations`**: `custom_components/myhome/strings.json` and `icons.json` serve as the canonical source of truth for all entity states, configuration forms, device classes, and service actions.
* **`repair-issues`**: Active integration of Home Assistant's Repairs framework (`async_create_issue`):
    - `gateway_identity_mismatch` & `gateway_identity_corrected`: Proactively informs users if configured model conflicts with WHO=13 hardware telemetry.
    - `unconfigured_timezone` (PR #387): Automatically flags legacy gateway timezone sentinel `999` with remediation guidance.
    - `unknown_gateway_model` (PR #388): Captures unmapped WHO=13 hardware codes (`999`) and directs users to diagnostic trace submission.
* **Complete Core Documentation Suite**: Comprehensive Gold standard documentation across `docs/configuration/`, `docs/getting-started/`, `docs/diagnostics/`, and `docs/architecture/`.
* **`quality_scale.yaml`**: Official compliance manifest actively tracked at `custom_components/myhome/quality_scale.yaml` and verified by `scripts/quality_scale_report.py`.

#### 4. 🏆 Platinum Engineering Tier — ✅ 100% Complete (3/3)

* **`async-dependency`**: The underlying `OWNd` protocol engine (`OWNd==2.1.2`, pinned in `manifest.json`) is a 100% non-blocking asyncio library with zero synchronous blocking socket calls.
* **`inject-websession`**: Formally exempt (all communication operates over raw OpenWebNet binary/text TCP streams; no HTTP websession required).
* **`strict-typing`**: Enforces `mypy --strict` with **0 errors across all integration modules**. Cascading type errors were eliminated alongside `OWNd`'s PEP 561 `py.typed` marker (PR #393), guarded in CI by `scripts/typing_ratchet.py`.

#### 5. 🌐 Release Status: Stable v2.1.0 on `master`

* **Branding Assets (`brands`)**: Already in place. Light and dark local brand assets (`icon.png`, `icon@2x.png`, `logo.png`, `logo@2x.png`, and `dark_*.png`) are bundled in `custom_components/myhome/brand/` for Home Assistant 2026.8+ and the Home Assistant Marketplace (2026.11+), and the MyHOME icon and logo were also merged into `home-assistant/brands` in [`#2052`](https://github.com/home-assistant/brands/pull/2052); nothing is pending.
* **Stable `v2.0.x` & `v2.1.0` (`master`)**: `PR #232` merged v2 into `master` for `v2.0.0` (`2026-11-17`), followed by `v2.0.1`–`v2.0.4` stability, protocol, and security releases. **`v2.1.0`** (`PR #1082`, `OWNd 2.1.0`; requires Home Assistant 2026.8 or newer / Python 3.14) ships on `master` with the MyHOME Administration Sidepanel, Native Intercom & `WHO = 22` room zones, USB/Serial OpenZigBee (`3578` / `088328`), `WHO = 18` `F522`/`F523` load control, `WHO = 4` central-unit/dial hardening, firmware-aware `WHO = 1` area discovery, legacy `myhome.yaml` Repair diagnostics, and read-only gateway capability probing.

---

## 📊 Real-World Trace Coverage Schematic (What We Have vs. What We Need)

To eliminate regression risks and verify complex timing constraints, our **Trace Replay Engine** (`tests/test_trace_replay.py`) replays authentic on-wire captures against the Home Assistant integration.

Below is the definitive schematic of which gateways and subsystems are **already covered by real-world captures in CI**, and where we **still need community recordings**.

### 🗺️ System Coverage Overview

<!-- ROADMAP_COVERAGE_MERMAID_START -->
```mermaid
graph TD
    subgraph Gateways["🏛️ Gateways & Transports"]
        GW_MHS1["🟢 MyHomeServer1<br/>(61 captures · 8,706 rx)"]
        GW_F454["🟢 F454<br/>(28 captures · 4,882 rx)"]
        GW_F455["🟢 F455<br/>(17 captures · 823 rx)"]
        GW_F459["🟢 F459<br/>(2 captures · 2,052 rx)"]
        GW_F450["🔴 F450<br/>(Physical capture needed)"]
        GW_F460["⛔ F460<br/>(Unsupported over LAN · #1080)"]
        GW_F461["🟢 F461<br/>(28 captures · 3,474 rx)"]
        GW_MH202["🟢 MH202<br/>(9 captures · 672 rx)"]
        GW_MH201["🟢 MH201<br/>(10 captures · 976 rx)"]
        GW_MH200N["🟢 MH200N<br/>(20 captures · 1,901 rx)"]
        GW_MH200["🟢 MH200<br/>(13 captures · 1,341 rx)"]
        GW_F453["🟢 F452 / F453 / F453AV<br/>(10 captures · 1,065 rx)"]
        GW_H4890["🟢 H4890 / AM4890 / 067292<br/>(5 captures · 983 rx)"]
        GW_H4684["🟢 H4684 / H/L4684<br/>(11 captures · 1,179 rx)"]
        GW_3578["🟡 Legrand 3578<br/>(Shipped v2.1.0 · trace needed)"]
    end

    subgraph Subsystems["⚙️ Protocol Subsystems & Edge Scenarios"]
        SUB_LIGHT["🟢 Lighting & Dimmers (WHO 1)<br/>(6,668 rx · 99 captures)"]
        SUB_DALI["🟢 DALI DT8 & HSV (WHO 1)<br/>(18 rx · 2 captures)"]
        SUB_TIMER["🟢 DIN Bus Timers (WHO 1)<br/>(8 rx · 5 captures)"]
        SUB_GRP["🟢 Lighting Groups (WHO 1)<br/>(39 rx · 11 captures)"]
        SUB_COV_V["🟢 Covers Timed & Calibrated (WHO 2)<br/>(1,693 rx · 62 captures)"]
        SUB_COV_H["🟢 Covers Dim 10 / 11 (WHO 2)<br/>(542 rx · 28 captures)"]
        SUB_COV_255["🟡 Uncalibrated Dim 10=255 (WHO 2)<br/>(Unit tests only)"]
        SUB_THERMO_ZONES["🟢 Zone Thermostats & Probes (WHO 4)<br/>(10,264 rx · 96 captures)"]
        SUB_CU3550["🟢 Central Unit 3550 (WHO 4)<br/>(291 rx · 23 captures)"]
        SUB_CU4695["🟢 Central Unit 4695 (WHO 4)<br/>(22 rx · 3 captures)"]
        SUB_FANCOIL["🟢 Fancoils Dim 11/20 (WHO 4)<br/>(445 rx · 28 captures)"]
        SUB_ALARM["🟢 Burglar Alarm (WHO 5)<br/>(273 rx · 12 captures)"]
        SUB_DOOR["🟢 Door Entry (WHO 6/8)<br/>(42 rx · 5 captures)"]
        SUB_DRY["🟢 AUX & Dry Contacts (WHO 9/25)<br/>(217 rx · 17 captures)"]
        SUB_CEN["🟢 CEN / CEN+ Triggers (WHO 15/25)<br/>(95 rx · 20 captures)"]
        SUB_SCENARIOS["🟢 Scenarios (WHO 0/17)<br/>(34 rx · 8 captures)"]
        SUB_LOCK14["🟢 Actuator Locks (WHO 14)<br/>(27 rx · 7 captures)"]
        SUB_WHO16["🟢 Audio Matrix (WHO 16)<br/>(439 rx · 23 captures)"]
        SUB_WHO22["🟢 Sound Diffusion & RDS (WHO 22)<br/>(412 rx · 19 captures)"]
        SUB_ENERGY["🟢 Energy Metering (WHO 18)<br/>(1,446 rx · 29 captures)"]
        SUB_DIAG["🟢 Gateway Identity (WHO 13/1013)<br/>(1,272 rx · 88 captures)"]
        SUB_ROUTER["🟢 F422 Cross-Bus (#4#bus)<br/>(749 rx · 17 captures)"]
    end

    subgraph Engine["🧪 CI Replay & Regression Suite"]
        HARNESS["tests/test_trace_replay.py & fixture tests<br/>(Deterministic On-Wire Replay)"]
    end

    GW_MHS1 --> HARNESS
    GW_F454 --> HARNESS
    GW_F455 --> HARNESS
    GW_F459 --> HARNESS
    GW_F461 --> HARNESS
    GW_MH202 --> HARNESS
    GW_MH201 --> HARNESS
    GW_MH200N --> HARNESS
    GW_MH200 --> HARNESS
    GW_F453 --> HARNESS
    GW_H4890 --> HARNESS
    GW_H4684 --> HARNESS
    SUB_LIGHT --> HARNESS
    SUB_DALI --> HARNESS
    SUB_TIMER --> HARNESS
    SUB_GRP --> HARNESS
    SUB_COV_V --> HARNESS
    SUB_COV_H --> HARNESS
    SUB_THERMO_ZONES --> HARNESS
    SUB_CU3550 --> HARNESS
    SUB_CU4695 --> HARNESS
    SUB_FANCOIL --> HARNESS
    SUB_ALARM --> HARNESS
    SUB_DOOR --> HARNESS
    SUB_DRY --> HARNESS
    SUB_CEN --> HARNESS
    SUB_SCENARIOS --> HARNESS
    SUB_LOCK14 --> HARNESS
    SUB_WHO16 --> HARNESS
    SUB_WHO22 --> HARNESS
    SUB_ENERGY --> HARNESS
    SUB_DIAG --> HARNESS
    SUB_ROUTER --> HARNESS

    classDef covered fill:#2e7d32,stroke:#1b5e20,color:#ffffff;
    classDef partial fill:#f57f17,stroke:#e65100,color:#ffffff;
    classDef needed fill:#c62828,stroke:#b71c1c,color:#ffffff;
    class GW_MHS1,GW_F454,GW_F455,GW_F459,GW_F461,GW_MH202,GW_MH201,GW_MH200N,GW_MH200,GW_F453,GW_H4890,GW_H4684,SUB_LIGHT,SUB_DALI,SUB_TIMER,SUB_GRP,SUB_COV_V,SUB_COV_H,SUB_THERMO_ZONES,SUB_CU3550,SUB_CU4695,SUB_FANCOIL,SUB_ALARM,SUB_DOOR,SUB_DRY,SUB_CEN,SUB_SCENARIOS,SUB_LOCK14,SUB_WHO16,SUB_WHO22,SUB_ENERGY,SUB_DIAG,SUB_ROUTER covered;
    class GW_3578,SUB_COV_255 partial;
    class GW_F450,GW_F460 needed;
```
<!-- ROADMAP_COVERAGE_MERMAID_END -->

---

### 🏛️ Table 1: Gateway Models & Hardware Transports

<!-- ROADMAP_GATEWAY_TABLE_START -->
| Gateway Model | Status | Current Evidence / Fixture | Community Trace Needed / Target Scenario |
| :--- | :--- | :--- | :--- |
| **MyHomeServer1 (MHS1)** | 🟢 **Covered** | 61 physical captures (8,706 `rx` frames; `WHO = 1, 2, 4, 7, 8, 9, 13, 14, 15, 18, 22, 25, 1000, 1001, 1013`) — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/who4_four_gateways_2026_11_18/` | *None needed — cloud/local hybrid gateway plant active in CI.* |
| **F454** | 🟢 **Covered** | 28 physical captures (4,882 `rx` frames; `WHO = 0, 1, 2, 4, 5, 9, 13, 14, 18, 25, 1013`) — e.g. `tests/fixtures/traces/issue_429/`, `tests/fixtures/traces/issue_466/` | *None needed — high-speed multi-session IP webserver active in CI.* |
| **F455** | 🟢 **Covered** | 17 physical captures (823 `rx` frames; `WHO = 1, 2, 4, 13, 25, 1001, 1013`) — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/central_restore_3100_live_2026-11-12/` | *None needed — single-bus DIN IP gateway active in CI.* |
| **F459** | 🟢 **Covered** | 2 physical captures (2,052 `rx` frames; `WHO = 1, 2, 4, 13, 25, 1001, 1013`) — e.g. `tests/fixtures/traces/f459_full_debug_log_2026-11-26/`, `tests/fixtures/traces/issue_466/` | *None needed — WHO 1013 code 65 & WHO 4 capture active in CI.* |
| **F450** | 🔴 **Needed** | Unit / profile tests only (0 physical captures in `tests/fixtures/`) | **Production plant trace**: Physical WHO 4 & WHO 1013 capture from an F450 gateway (oracle-verified on `020010`). |
| **F460 Web Server** *(Unsupported over LAN)* | ⛔ **Unsupported (LAN)** | Home + Control only — stock `cfg/openserver` sets `BlockWho` on all non-localhost LAN clients (emulated `020012` & live fw `2.0.18`, [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)) | *Not applicable — replace with BTicino **F461** (mutually exclusive with F460 per `ST-00002702`), or keep F460 for Home + Control and connect via a coexisting gateway such as **HOMETOUCH 3488**.* |
| **F461 Web Server** | 🟢 **Covered** | 28 physical captures (3,474 `rx` frames; `WHO = 1, 2, 4, 13, 14, 25, 1001, 1013`) — e.g. `tests/fixtures/traces/f461_live_2026-10-24/`, `tests/fixtures/traces/f461_live_2026-10-15/` | *None needed — DIN Ethernet Web Server (DALI DT8 & fancoils) active in CI.* |
| **MH202** | 🟢 **Covered** | 9 physical captures (672 `rx` frames; `WHO = 1, 2, 4, 5, 6, 8, 9, 13, 14, 16, 18, 22, 25, 1013`) — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/mh202_sound_intercom_ducking/` | *None needed — modern scenario programmer plant active in CI.* |
| **MH201** | 🟢 **Covered** | 10 physical captures (976 `rx` frames; `WHO = 0, 1, 2, 4, 13, 15, 18, 25`) — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/mh201-fresh-discovery-20260930.log` | *None needed — single-worker scenario programmer plant active in CI.* |
| **MH200N** | 🟢 **Covered** | 20 physical captures (1,901 `rx` frames; `WHO = 0, 1, 2, 4, 5, 9, 13, 14, 15, 16, 17, 18, 22, 25, 1001, 1013, 1022`) — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/f500_tuner/` | *None needed — second-generation scenario programmer active in CI.* |
| **MH200** *(Legacy)* | 🟢 **Covered** | 13 physical captures (1,341 `rx` frames; `WHO = 1, 2, 5, 6, 8, 9, 13, 16, 17, 1001, 1013`) — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/mh200_sound_f441m/` | *None needed — legacy single-session plant & F441M audio active in CI.* |
| **F452 / F453 / F453AV** | 🟢 **Covered** | Traced `F453AV, F453`: 10 physical captures (1,065 `rx` frames; `WHO = 1, 2, 4, 5, 13, 25, 1001, 1013`) — e.g. `tests/fixtures/traces/issue_619/`, `tests/fixtures/traces/discussion_770_f453_n4692/` | *Family covered by physical `F453AV` & `F453` captures; optional legacy `F452 / F452V` captures welcomed.* |
| **H4890 / AM4890 / 067292** | 🟢 **Covered** | Traced `H4890, 067292`: 5 physical captures (983 `rx` frames; `WHO = 1, 2, 4, 5, 9, 13, 16, 18, 22, 25`) — e.g. `tests/fixtures/traces/issue_832/`, `tests/fixtures/traces/issue_466/` | *None needed — 3.5" touchscreen IP gateways (BTicino & Legrand) active in CI.* |
| **H4684 / H/L4684** | 🟢 **Covered** | Traced `H/L4684`: 11 physical captures (1,179 `rx` frames; `WHO = 1, 2, 3, 4, 5, 6, 9, 13, 16, 22, 1001, 1004`) — e.g. `tests/fixtures/traces/issue_466/` | *None needed — colour touchscreen IP gateway (FW 2.x & 6.x) active in CI.* |
| **Legrand 3578 / BTicino 3578 (088328) USB/Serial** | 🟡 **Shipped (v2.1.0 · Trace Needed)** | Shipped in `v2.1.0` ([#956](https://github.com/OpenWebNet-HA/MyHOME/pull/956), [#233](https://github.com/OpenWebNet-HA/MyHOME/issues/233)) — unit & mock-serial tests only (0 physical captures in `tests/fixtures/`) | **Live OpenZigBee mesh trace**: Physical USB/serial Bus Monitor or trace-recorder capture ([Issue #233](https://github.com/OpenWebNet-HA/MyHOME/issues/233), [Issue #466](https://github.com/OpenWebNet-HA/MyHOME/issues/466)) from a `BTicino 3578` / `Legrand 088328` installation (`WHERE=<id>#9`). |

*Table 1 is automatically generated and verified from physical bus captures in `tests/fixtures/` and supported models in `custom_components/myhome/const.py` by `scripts/sync_documentation.py`.*
<!-- ROADMAP_GATEWAY_TABLE_END -->

---

### ⚙️ Table 2: Subsystems, Dimensions & Edge Scenarios

<!-- ROADMAP_SUBSYSTEM_TABLE_START -->
| Subsystem & Domain | Status | Current Evidence / Fixture | Community Trace Needed / Target Scenario |
| :--- | :--- | :--- | :--- |
| **Lighting (WHO = 1) — Relays & Dimmers** | 🟢 **Covered** | 6,668 physical `rx` frames across 99 captures on 13 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/f459_full_debug_log_2026-11-26/` | *Baseline covered across standard, 4-digit, and F418/F418U2 dimmers.* |
| **Lighting (WHO = 1) — DALI Tunable White & HSV Color** | 🟢 **Covered** | 18 physical `rx` frames across 2 captures on 1 gateway model — e.g. `tests/fixtures/plants/issue_288_f461_dali_dt8/`, `tests/fixtures/traces/issue_466/` | *Baseline covered (`Dimension 12` HSV & `Dimension 14` Kelvin/mireds).* |
| **Lighting (WHO = 1) — Native DIN Timers** | 🟢 **Covered** | 8 physical `rx` frames across 5 captures on 3 gateway models — e.g. `tests/fixtures/plants/issue_311_f454/`, `tests/fixtures/traces/f461_live_2026-10-15/` | *Preset temporization & `Dimension 2` replies covered; optional mid-countdown `*#1*WHERE*2*H*M*S##` (`H/M/S > 0`) trace welcomed.* |
| **Lighting (WHO = 1) — Groups & General Broadcasts (P7)** | 🟢 **Covered** | 39 physical `rx` frames across 11 captures on 6 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/f459_full_debug_log_2026-11-26/` | *None needed — group (`#G`) and general (`WHERE=0`) resync engine active in CI.* |
| **Covers (WHO = 2) — Travel-Time Positioning & On-Bus Calibration** | 🟢 **Covered** | 1,693 physical `rx` frames across 62 captures on 13 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/f459_full_debug_log_2026-11-26/`; plus 23 calibrated `cover_travel_times` profiles in `tests/fixtures/traces/discussion_856/`, `tests/fixtures/traces/mh200_sound_f441m/` | *Baseline covered (stopwatch `myhome.calibrate_cover` runs, `cover_travel_times` profiles, and timed slat pulses active in CI).* |
| **Covers (WHO = 2) — Advanced Position (`Dim 10 / 11`)** | 🟢 **Covered** | 542 physical `rx` frames across 28 captures on 6 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/discussion_770_f454_f401/` | *Baseline covered (`F401` / `LN4661M2` percentage position; the slat angle is not on the bus).* |
| **Covers (WHO = 2) — Uncalibrated Hardware Sentinel (`Dim 10` `LEVEL=255`)** | 🟡 **Synthetic** | Unit tests for `*#2*WHERE*10*BS*255*...##` in `tests/test_cover.py` (0 physical `LEVEL=255` `rx` frames in `tests/fixtures/`) | **Uncalibrated actuator trace**: Bus capture of an uncalibrated `F401`, `LN4672M2`, or `067557` reporting `*#2*WHERE*10*BS*255*...##` prior to *Push&Learn* end-stop learning. |
| **Thermoregulation (WHO = 4) — Zone Thermostats, Probes & Humidity** | 🟢 **Covered** | 10,264 physical `rx` frames across 96 captures on 13 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/issue_429/` | *Baseline covered (zone temperature `Dim 0`, setpoints `Dim 12/14`, knob offsets `Dim 13` & `Dim 60` humidity).* |
| **Thermoregulation (WHO = 4) — 99-Zone Central Unit 3550 (`#0`)** | 🟢 **Covered** | 291 physical `rx` frames across 23 captures on 8 gateway models — e.g. `tests/fixtures/traces/central_restore_3100_live_2026-11-12/`, `tests/fixtures/traces/issue_466/` | *Baseline covered (`#0` master modes, `*4*3100*#0##` auto restore, & zone sync).* |
| **Thermoregulation (WHO = 4) — 4-Zone Central Unit 4695 (`#0#1`)** | 🟢 **Covered** | 22 physical `rx` frames across 3 captures on 1 gateway model — e.g. `tests/fixtures/traces/issue_994/` | *4-zone Central Unit 4695 (`#0#1`) verified from physical hardware.* |
| **Thermoregulation (WHO = 4) — Fancoils (`Dim 11 / 20`)** | 🟢 **Covered** | 445 physical `rx` frames across 28 captures on 4 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/f461_live_2026-10-15/` | *Baseline covered (`Dimension 11` fan speeds & `Dimension 20` fan-coil states `5`–`8`).* |
| **Burglar Alarm (WHO = 5)** | 🟢 **Covered** | 273 physical `rx` frames across 12 captures on 7 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/plants/issue_311_f454/` | *Baseline covered (physical `3486` / `MH202` partition & zone captures active in CI).* |
| **Door Entry & Intercom Locks (WHO = 6 / 8)** | 🟢 **Covered** | 42 physical `rx` frames across 5 captures on 4 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/mh202_sound_intercom_ducking/` | *Baseline covered (door lock release & video intercom call events active in CI).* |
| **AUX & Dry Contacts (WHO = 9 / 25)** | 🟢 **Covered** | 217 physical `rx` frames across 17 captures on 11 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/mh202_sound_intercom_ducking/` | *Baseline covered (`WHO = 9` auxiliary channels & `3477` / `F428` contact sensors).* |
| **CEN / CEN+ Pushbuttons & Rotary Triggers (WHO = 15 / 25)** | 🟢 **Covered** | 95 physical `rx` frames across 20 captures on 6 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/issue_434/` | *Baseline covered (short, long-press, repeat & release active in CI); a `WHO = 25` rotary capture (`WHAT = 25..28`) is welcome.* |
| **Scenarios & Schedulers (WHO = 0 / 17)** | 🟢 **Covered** | 34 physical `rx` frames across 8 captures on 3 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/f500_tuner/` | *Baseline covered (`WHO = 0` activation on an F454, `WHO = 17` frames on MH200 / MH200N).* |
| **Actuator Maintenance Locks (WHO = 14)** | 🟢 **Covered** | 27 physical `rx` frames across 7 captures on 5 gateway models — e.g. `tests/fixtures/plants/issue_247_myhomeserver1/`, `tests/fixtures/traces/f461_who14_live_2026-10-18/` | *Baseline covered (hardware pushbutton lock/unlock status frames active in CI).* |
| **Sound System (WHO = 16) — Matrix & Streaming Proxy** | 🟢 **Covered** | 439 physical `rx` frames across 23 captures on 5 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/mh200_sound_f441m/` | *Baseline covered (`F441` / `F441M` matrix routing, group takeover & ducking).* |
| **Sound Diffusion (WHO = 22) — FM RDS Tuners & Active-Source Sync** | 🟢 **Covered** | 412 physical `rx` frames across 19 captures on 5 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/f500_tuner/` | *Baseline covered (`F500` / `F500N` FM RDS tuners on `WHO = 22`-only & dual-stack gateways, `4#<area>` active-source tracking, and `H4562` `WHO = 22` zone captures).* |
| **Energy Management & Metering (WHO = 18)** | 🟢 **Covered** | 1,446 physical `rx` frames across 29 captures on 6 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/issue_907/` | *Baseline covered (`F520` / `F521` / `3522` active power `W` & `Wh` energy counters, plus `F523` `Dimension 71` load-control state).* |
| **Gateway Clock, Identity & Diagnostics (WHO = 13 / 1001–1022)** | 🟢 **Covered** | 1,272 physical `rx` frames across 88 captures on 13 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/mh200_sound_f441m/` | *Baseline covered (`WHO = 13` device type/firmware/clock & `WHO = 1013` `OBJECT_MODEL`).* |
| **F422 Cross-Bus Router (`#4#<bus>`)** | 🟢 **Covered** | 749 physical `rx` frames across 17 captures on 4 gateway models — e.g. `tests/fixtures/traces/issue_466/`, `tests/fixtures/traces/f459_full_debug_log_2026-11-26/` | *None needed — physical F422 local-bus routing (`#4#01`, `#4#02`, ...) active in CI.* |

*Table 2 is automatically generated and verified from inbound (`rx`) OpenWebNet frames and calibration bundles in `tests/fixtures/` by `scripts/sync_documentation.py`.*
<!-- ROADMAP_SUBSYSTEM_TABLE_END -->

---

### 📋 Dual-Track Guide: How Community Testers Can Submit a Trace

We offer **two simple ways** to contribute real-world bus traces, tailored to your technical setup:

#### 🏷️ Track A: Zero-CLI via Home Assistant UI (Fastest & Easiest)
Ideal for standard users running Home Assistant with the MyHOME integration:

1. **Sweep the Bus**: In Home Assistant, go to **Developer Tools** > **Services** and call `myhome.sweep_bus` (or trigger it from the Lovelace Bus Monitor Card). This actively queries all lighting, cover, HVAC, and gateway diagnostic states in under 3 seconds.
2. **Download Diagnostics**: Navigate to **Settings** > **Devices & Services** > **MyHOME** > click the three dots (`⋮`) > **Download diagnostics** (or click **`💾 Export Trace`** / **`📋 Copy Trace`** on the Bus Monitor card).
3. **Submit**: Attach the downloaded `.json` file to [**RFC Discussion #248**](https://github.com/orgs/OpenWebNet-HA/discussions/248) or open a GitHub Issue.
4. *Privacy Guarantee*: Home Assistant and MyHOME automatically redact all passwords, authentication tokens, and private credentials before exporting.

#### 💻 Track B: Standalone Python Tool (Test Benches & Integrators)
Ideal for installers, bench testers, and developers testing isolated gateways without Home Assistant installed:

1. **Run the Trace Recorder**:
    ```bash
    python scripts/record_gateway_trace.py --host 192.0.2.35 --password 12345 --model MH202
    ```
2. **Active Sweep & Listen**: The script automatically executes the diagnostic status sweep, listens for ambient button presses or scenario bursts, and scrubs sensitive credentials.
3. **Drop & Commit**: The tool writes a complete ready-to-test fixture folder in `tests/fixtures/plants/<model>_plant/`.
4. **Instant CI Verification**: Run `pytest tests/test_trace_replay.py` — our parameterized test runner automatically discovers and tests your plant with zero additional test code required! Submit a Pull Request.

---

## 💬 How to Participate

Please share your feedback, real-world bus captures, and advice in our GitHub discussions:

👉 **[User Manual & Documentation](https://openwebnet-ha.github.io/MyHOME/)**  
👉 **[Join the Community Discussion on RFC #248](https://github.com/orgs/OpenWebNet-HA/discussions/248)**  
👉 **[Report Issues or Submit Bus Traces](https://github.com/OpenWebNet-HA/MyHOME/issues)**
