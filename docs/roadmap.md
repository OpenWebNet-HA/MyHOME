# MyHOME for Home Assistant — Project Roadmap & Architectural Status

Welcome to the development roadmap and architectural status overview for the **MyHOME for Home Assistant** integration.

Our overarching mission is to provide the most reliable, complete, and high-performance integration between Home Assistant and the BTicino / Legrand SCS OpenWebNet ecosystem. We adhere to strict standards: **zero-latency asynchronous architecture**, **hardware-level protocol fidelity**, **100% automated test coverage**, and **full Home Assistant Core 2025/2026 compatibility**.

> [!TIP]
> For release-by-release changelogs, download assets, and direct GitHub compare links across published versions, see [**GitHub Releases**](https://github.com/OpenWebNet-HA/MyHOME/releases).

---

## 🗺️ Current Delivery Status (v2.1.0 Stable on `master`)

The major architectural milestones originally planned across Phases 1 through 4 shipped across **`v2.0.0` – `v2.0.4`**, and **`v2.1.0`** on `master` (shipped with `OWNd 2.1.0`) delivers the dedicated **MyHOME Administration Sidepanel**, **Native Intercom (`MEDIA_ANNOUNCE` / `myhome.announce`) & `WHO = 22`-only Room Audio Zones**, **USB/Serial OpenZigBee Gateways (`BTicino 3578` / `Legrand 088328`)**, **`WHO = 18` `F522`/`F523` Load Control**, **`WHO = 4` Central-Unit & Dial Hardening**, **Firmware-Aware `WHO = 1` Area Discovery**, and **Read-Only Gateway Capability Probing** — all validated with **100% statement test coverage**.

```mermaid
gantt
    title MyHOME Integration Status & Roadmap
    dateFormat  YYYY-MM-DD
    section Delivered in Phase 1 & 2 (b1 – b8)
    Async TCP Transport & Core Architecture (P1)     :done, 2026-08-01, 2026-09-01
    Lovelace In-Band Bus Monitor Card (<myhome-bus-card>) :done, 2026-08-15, 2026-09-10
    Standalone OWNd Library & Master WHO Catalog     :done, 2026-09-01, 2026-09-10
    section Delivered in Phase 3 & 4 (b9 – b13)
    Command Translation (WHAT=1000) Frame Filtering   :done, 2026-09-10, 2026-09-11
    CEN/CEN+ UI Device Triggers & Pruning Exemption  :done, 2026-09-10, 2026-09-11
    DALI HSV Color (Dim 12) & Tunable White (Dim 14) :done, 2026-09-10, 2026-09-11
    Central Unit Coordination 3550 / 4695            :done, 2026-09-10, 2026-09-11
    Hardware Gateway Profiles (F454, MHS1, MH200)   :done, 2026-09-10, 2026-09-11
    Deterministic Plant Trace Replay Engine (P5)     :done, 2026-09-10, 2026-09-11
    Engine Upgrade: OWNd 2.0.0b8 (HMAC SHA-1/SHA-256) :done, 2026-09-12, 2026-09-18
    Climate Fan Mode Persistence (#404)              :done, 2026-09-15, 2026-09-18
    Home Assistant Platinum Quality Scale Alignment  :done, 2026-09-15, 2026-09-18
    section Released in v2.0.0b14 (2026-09-30)
    Multi-Gateway Plant Isolation Architecture (#453) :done, 2026-09-19, 2026-09-24
    Climate Zone HVAC Action & State Diagnostics (#457) :done, 2026-09-20, 2026-09-25
    F500 FM Tuner Dimension Reports & RDS Decoding   :done, 2026-09-21, 2026-09-26
    Touchscreen Profiles (AM4890, H4890, LN4890)     :done, 2026-09-22, 2026-09-27
    F520 Proactive Energy Meter Bus Sweeps (#494)    :done, 2026-09-24, 2026-09-30
    section Released in v2.0.0b15 (2026-10-07)
    CEN/CEN+ Trigger Isolation (#601) & Phantom Illuminance Fix (#604) :done, 2026-10-01, 2026-10-02
    Read-Only Alarm Panel with AUX Arm/Disarm (#564)  :done, 2026-10-01, 2026-10-03
    Device Fault Repairs (#593) & Blank-Start Discovery (#578) :done, 2026-10-01, 2026-10-03
    Ignored Addresses Option (#611) & Dimmer No-Load WHAT 19 (#619) :done, 2026-10-03, 2026-10-04
    Firmware-Aware Gateway Profiles (OWNd#80)         :done, 2026-10-04, 2026-10-05
    section Released in v2.0.0b16
    WHO 4 Seasons, Holiday Programs & Humidity (#657, #689, #712) :done, 2026-10-08, 2026-10-14
    WHO 22 Tuner RDS (#695) & WHO 25 Scenario Plus (#671) :done, 2026-10-08, 2026-10-16
    Cover Start-Up Floor & Full Runs (#702, #707, #708) :done, 2026-10-08, 2026-10-17
    Venetian Blind Slat Tilt (#492, #508)             :done, 2026-09-23, 2026-10-18
    Impulse Gate & Garage Covers, Intercom Events (#667) :done, 2026-10-08, 2026-10-19
    Expose HA Entities to the Bus (#750)              :done, 2026-10-14, 2026-10-21
    section Released in v2.0.0b17
    Cover End-Stop Settle (#834, #847) & Min Delta (#778) :done, 2026-10-22, 2026-11-04
    Central Unit 3550 Hydration & Actuator Switch (#817, #846) :done, 2026-10-25, 2026-11-04
    OWNd 2.0.0b13 Pin & Legrand 067292 Alias (#848, #854) :done, 2026-10-26, 2026-11-04
    F500 FM Tuner Controls & Station Range Bounds (#839, #844) :done, 2026-10-28, 2026-11-04
    Dimmer Preset Echo & Coarse Curve Alignment (#828, #852) :done, 2026-10-28, 2026-11-04
    section Released in v2.0.0b18
    Live Cover Animation (~1 s) & Venetian Tilt on Dim 10 Stops (#870, #900) :done, 2026-11-05, 2026-11-14
    WHO 4 Startup Pacing, Offset Reads & 3100 Auto (#887, #902, #909) :done, 2026-11-05, 2026-11-14
    Expose Virtual Dimmer Hold-Up & Firmware Gates (#883, #904) :done, 2026-11-09, 2026-11-14
    OWNd 2.0.0b14 Pin & BTicino F453 Identity (#901, #909) :done, 2026-11-13, 2026-11-14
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
    Stable v2.0.0 – v2.0.4 on master :done, 2026-11-17, 2026-12-08
    Stable v2.1.0 on master (PR #1082) :done, 2026-12-09, 2026-12-20
```

---

## 📦 What is Shipped & Operational (v2.0.x & v2.1.0)

The following table summarizes the completed architectural features and protocol subsystems verified across the `v2.0.x` and `v2.1.0` stable releases:

| Priority / Feature | Subsystem | Implementation Status | Highlights |
|---|---|---|---|
| **MyHOME Administration Sidepanel & Deep-Links** | Frontend / WHO=2 | ✅ **Shipped (v2.1.0)** (#374, #1077, #1085, #1091, #1101, #1109) | Built-in administrator panel ([guide](sidepanel.md)) with gateway cards, searchable WHO-grouped inventory, inline name/area editing, embedded per-gateway Bus Monitor with tab-persistent tracing, guided WHO=2 cover calibration (basic + nonlinear tape refinement + reusable shared profiles), and device (`homeassistant://`) & cutoff Repair (`/myhome?...`) deep-links. |
| **Native Intercom & `WHO = 22` Room Audio Zones** | WHO=16 / 22 | ✅ **Shipped (v2.1.0)** (#1078, #1079, #1081) | Full `WHO = 22`-only room amplifier zone support (`MyHomeServer1`, `F461`, `3488`), native `MediaPlayerEntityFeature.MEDIA_ANNOUNCE` (`tts.speak`, Assist, Music Assistant), `myhome.announce` with FFmpeg chime + TTS merging and atomic matrix restore, and ready-to-use doorbell blueprints ([guide](configuration/intercom.md)). |
| **USB / Serial OpenZigBee Gateways (`3578` / `088328`)** | Serial / WHO=1, 2, 13 | ✅ **Shipped (v2.1.0)** (#233, #956) | Native `19200 8N1` USB/serial and remote `socket://` / `rfc2217://` coordinator transport ([guide](configuration/openzigbee.md)), zero-RF `.storage` boot, yield-aware mesh discovery (`*13*65*##`, `*#13**66*<p>##`), `#9` lights/dimmers/shutters/motion sensors, and `myhome_zigbee_light_event` wireless toggle events. |
| **Lossless Background Bus Trace Recorder** | Core / Diagnostics | ✅ **Shipped (v2.0.2)** (#1046) | Admin-only `myhome.start_bus_recording`, `myhome.stop_bus_recording`, and `myhome.bus_recording_status` writing daily-rotated, privacy-scrubbed `.jsonl.gz` traces with zero extra gateway sockets. |
| **Standalone Protocol Engine (P1)** | Core | ✅ **Shipped** (`OWNd==2.1.2`) | Fully decoupled, strongly typed async engine on PyPI; supports legacy clear-text, numeric, and modern HMAC-SHA1 / HMAC-SHA256 session handshakes plus firmware-aware gateway profiles (including `3488` and `3578`). |
| **Expose HA Entities to the Bus** | Core / WHO=1, 2, 4, 13, 18 | ✅ **Shipped** (#750, #883, #904, #993) | Declarative `expose` engine with 2-step `A`/`PL` wizard: virtual WHO 1 / WHO 2 actuators, firmware-gated WHO 4 / WHO 18 virtual probes, and event-loop-safe WHO 13 bus clock. |
| **Multi-Gateway Isolation Architecture** | Core / Routing | ✅ **Shipped** (#453, #1032) | Namespaced dispatchers, independent session queues, shared-bus secondary delegation (including `WHO = 6 / 8 / 14 / 16`), warm-standby failover, and cross-gateway bus protection. |
| **CEN / CEN+ UI Device Triggers (P2)** | WHO=15 / 25 | ✅ **Shipped** | Native Home Assistant UI device triggers with preserved 4-digit addressing (`"0001"`), parent gateway isolation, and all 9 CEN/CEN+ press, hold-repeat, release, and rotary trigger types (plus 3 gateway-level centralized shutter triggers) with repeat debouncing. |
| **In-Place Gateway Reconfiguration** | Config / Options | ✅ **Shipped** | Update IP address (`host`), `port`, `serial_port`, or masked `password` via **Reconfigure**, and change hardware `model` or runtime options via **Configure** (Options Flow) without deleting devices or breaking entity IDs. |
| **Dynamic Command Worker Concurrency** | Transports | ✅ **Shipped** | User-configurable (1–4 workers) command concurrency automatically capped to hardware-safe limits per gateway model (e.g. 1 for MH200/MH201, 4 for F454/MHS1). |
| **Native Hardware Bus Timers** | WHO=1 | ✅ **Shipped** | Offloaded countdown timers on Legrand DIN actuators (F411) via the dedicated `myhome.turn_on_timed` service action (`0.5–918,000` seconds). |
| **Central Unit Coordination (P4)** | WHO=4 | ✅ **Shipped** (#817, #846, #909, #983, #1000, #1067) | Dedicated master coordination for 99-zone Central Unit (`#0`, model 3550, including `*4*3100*#0##` auto restore) and unified 4-zone Central Unit (`#0#1..#0#96`, model 4695), plus zone-0 circulation pumps (`0#1..0#9`). |
| **Climate Zone State Diagnostics** | WHO=4 | ✅ **Shipped** (#404, #457, #908, #914, #921, #933, #940, #952, #995, #1045) | Dynamic HVAC action deduction (`heating`, `cooling`, `idle` incl. Dimension 19/20 codes), passive companion temperature/humidity & 0–10 V actuator output sensors, off-season fan hiding, `Dimension 11` / `20` fancoils, `Dimension 13` knob detents, and paced startup/silent-zone sweeps. |
| **Real-World CI Trace Replay Engine (P5)** | Testing / CI | ✅ **Shipped** | Automated pytest fixture engine (`tests/test_trace_replay.py`) replaying authentic on-wire captures across 12 physical gateway families directly against Home Assistant state machines. |
| **DALI Tunable White & Color** | WHO=1 | ✅ **Shipped** (#1100) | DALI DT8 tunable white (Kelvin 2000K–6535K / mireds, Dimension 14), native HSV color promotion (Dimension 12), standalone illuminance sensors (`Dimension 6`), and smooth dimming speed curves. |
| **Declared Groups & Assumed State** | WHO=1 | ✅ **Shipped** (#368, #376, #377, #964, #1013) | Lighting groups declared under `light:` (`where: '#G'`, optional `members:`) with aggregate/assumed-state inference, point-to-point read-back confirmation, and 500 ms debounced targeted status sweeps (`broadcast_resync`) with echo-loop protection. |
| **Cover Live Animation, Tilt Geometry, WHO=14 Locks & Calibration** | WHO=2 / WHO=14 | ✅ **Shipped** (#433, #870, #900, #977, #1072, #1109) | ~1 s interpolated live travel-time positioning, `Dimension 10` / `11` position feedback, HA 2026.12 opt-in slat tilt geometry, bidirectional `WHO = 14` actuator lock tracking with reconnect re-apply, and travel-time calibration via the **MyHOME** panel (**Calibration** tab with device/Repairs deep-links) and `myhome.calibrate_cover`. |
| **Sound System 2.0, WHO 22 RDS Tuners & Streaming Proxy** | WHO=16 / 22 | ✅ **Shipped** (#695, #839, #844, #1078, #1079, #1081) | Multi-room matrix amplifier control (`F441`/`F441M` over `WHO = 16` and `WHO = 22`-only zones on `MyHomeServer1`/`F461`/`3488`), `F500`/`F500N` FM RDS tuner controls (`media_player`, `number`, `button`), `4#<area>` active-source tracking, native `MEDIA_ANNOUNCE` / `myhome.announce` intercom, and Dynamic Proxy Decoders for Music Assistant / Spotify. |
| **Door Entry Locks & Intercom Events** | WHO=6 / 8 | ✅ **Shipped** (#667) | Door lock release entities (`lock.py`, configurable hold pulse and optional PIN confirmation), `myhome_doorbell_event` call triggers, and ready-to-use doorbell blueprints ([guide](configuration/intercom.md)). |
| **Energy Management, Metering & Load Control** | WHO=18 | ✅ **Shipped** (#494, #907, #913, #1099) | Instantaneous active power (`W`), unit-safe `RestoreSensor` cumulative total/daily/monthly Wh/kWh counters for `F520` / `F521` / `3522`, plus `F522` / `F523` load-control `Dimension 71` disconnected `binary_sensor` and Enable / Force / End-force `button` entities (`v2.1.0`). |
| **Burglar Alarm** | WHO=5 | ✅ **Shipped** (#564) | Armed / disarmed / triggered state (read-only panel), zone 0 synchronization, `myhome_alarm_event` notifications, and optional AUX (`WHO = 9`) arming/disarming bridge for central units (`3485`/`3486`). |
| **Dry Contacts & Technical Alarms** | WHO=25 | ✅ **Shipped** | Dynamic discovery, device class suffix stripping (#247), `F455` `301–309` canonical normalization, inverted contact states, and event dispatching for Legrand 3477 binary sensors. |
| **Lovelace Bus Monitor Card** | Frontend | ✅ **Shipped** (`<myhome-openwebnet-bus-monitor>`) | Live scrolling stream, color-coded WHO badges, Firmware Oracle crash guards, scoped custom element registry self-healing (#277), syntax injector, privacy-scrubbed **`🔴 Start Trace` / `⏹ Stop Trace`** recording, and **`📋 Copy Trace`** / **`💾 Export Trace`** export. |

---

## 🏆 Integration Quality Scale (IQS) Alignment

MyHOME is engineered to achieve the **official Home Assistant 🥇 Platinum Quality Seal** ([Home Assistant Integration Quality Scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/)) for potential Core inclusion, ensuring the highest architectural standards regardless of distribution model.

> [!NOTE]
> **Community Consultation on Upstream Core Inclusion vs. Independent Distribution**:  
> While the integration strictly adheres to 100% of Home Assistant Core Platinum standards, the maintainers and community have **not decided** on upstream Core inclusion. As discussed in community channels (see [RFC Discussion #248](https://github.com/orgs/OpenWebNet-HA/discussions/248)), there are important trade-offs:
>
> - **Benefits of Core inclusion**: Automatic out-of-the-box discovery for new Home Assistant users without requiring Marketplace / HACS installation; official documentation on `home-assistant.io`.
> - **Drawbacks & Advantages of remaining an independent custom component**:
>     - **Release Agility**: Rapid deployment of bugfixes, firmware quirk workarounds, and new WHO dimension features without waiting for monthly Home Assistant Core release windows.
>     - **Dedicated Diagnostic Frontend**: Continued bundling and rapid iteration of the in-band `<myhome-bus-card>` Lovelace tool and live bus monitors, which are constrained within Core repository guidelines.
>     - **Community Traces & Plant Fixtures**: Fast, unencumbered additions of real-world captures and experimental protocol options.
>
> Feedback from installers and users is actively welcomed in our Discussions.

All 54 quality scale rules are tracked in `custom_components/myhome/quality_scale.yaml` and continuously validated by `scripts/verify_ha_standards.py`:

```mermaid
graph LR
    subgraph Bronze["🥉 Bronze Tier (100% Satisfied)"]
        B1["has_entity_name = True"]
        B2["entry.runtime_data Mapping"]
        B3["async_setup Action Registration"]
        B4["Config Entry Unique IDs"]
    end

    subgraph Silver["🥈 Silver Tier (100% Satisfied)"]
        S1["100.0% Strict Test Coverage"]
        S2["ServiceValidationError Handlers"]
        S3["PARALLEL_UPDATES = 0 Declarations"]
        S4["No Blocking Event Loop Calls"]
    end

    subgraph Gold["🥇 Gold Tier (100% Satisfied)"]
        G1["async_step_reconfigure"]
        G2["strings.json & en.json Translations"]
        G3["icons.json Translatable Icons"]
        G4["Home Assistant Repairs Framework"]
        G5["diagnostics.py Platform"]
    end

    subgraph Platinum["💎 Platinum Tier (100% Satisfied)"]
        P1["Async Client Library (OWNd)"]
        P2["Zero HA Imports in Client Engine"]
        P3["Strict Anti-Drift Sentinels"]
    end

    Bronze --> Silver --> Gold --> Platinum
```

### 📋 Quality Scale Audit Highlights

1. **Bronze Tier**:
    - `has-entity-name`: All entity implementations inherit device names cleanly without manual `self.entity_id` overrides.
    - `runtime-data`: 100% single-source access via `entry.runtime_data` (`MyHOMERuntimeData`); zero legacy `hass.data[DOMAIN]` global lookups.
    - `action-setup`: Service actions registered once in `async_setup` and preserved across individual entry reloads.

2. **Silver Tier**:
    - `test-coverage`: Enforced strict 100.0% statement coverage across all integration modules (verified by `tests/test_coverage_enforcer.py` and `scripts/verify_ownd_coverage.py`).
    - `parallel-updates`: Explicit `PARALLEL_UPDATES = 0` declared across all 11 platform files to guarantee event-driven thread safety.

3. **Gold Tier**:
    - `reconfiguration-flow`: In-place gateway IP address (`host`), `port`, and `password` updates via **Reconfigure**, with hardware `model` and runtime options configurable via **Configure** (Options Flow).
    - `repair-issues`: Built-in repairs platform (`repairs.py`) raising user-actionable diagnostics (e.g. unconfigured gateway timezone sentinel `999`, unknown gateway model `999`, model conflicts, device faults).
    - `diagnostics`: Comprehensive diagnostics export with automatic redaction of passwords and tokens.

4. **Platinum Tier**:
    - `async-dependency`: Zero blocking network calls; standalone asynchronous client engine (`OWNd==2.1.2`) on PyPI.
    - `clean-separation`: OWNd engine imports zero Home Assistant symbols and runs independently on Linux/Windows/macOS.

---

## 📊 Real-World Trace Coverage Schematic (What We Have vs. What We Need)

To eliminate regression risks and verify complex timing constraints, our **Trace Replay Engine** (`tests/test_trace_replay.py`) replays authentic on-wire captures against the Home Assistant integration.

Below is the live, automatically synchronized status of real-world captures in CI, and remaining niche plant scenarios where community traces are welcomed:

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

## 💬 Community Links & Resources

Please share your feedback, real-world bus captures, and questions in our community channels:

👉 **[GitHub Releases & Changelogs](https://github.com/OpenWebNet-HA/MyHOME/releases)** — Release notes and download archives  
👉 **[Join the Community Discussion on RFC #248](https://github.com/orgs/OpenWebNet-HA/discussions/248)**  
👉 **[Report Issues or Submit Bus Traces](https://github.com/OpenWebNet-HA/MyHOME/issues)**
