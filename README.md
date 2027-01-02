# MyHOME — OpenWebNet for Home Assistant

[![Latest Release](https://img.shields.io/github/v/release/OpenWebNet-HA/MyHOME?include_prereleases&label=release&logo=github)](https://github.com/OpenWebNet-HA/MyHOME/releases)
[![HA Marketplace / HACS](https://img.shields.io/badge/HA%20Marketplace%20%2F%20HACS-Default-41BDF5.svg?logo=homeassistant&logoColor=white)](#installation)
[![Marketplace / HACS Validation](https://github.com/OpenWebNet-HA/MyHOME/actions/workflows/validate.yml/badge.svg)](https://github.com/OpenWebNet-HA/MyHOME/actions/workflows/validate.yml)
[![Coverage](coverage.svg)](https://app.codecov.io/gh/OpenWebNet-HA/MyHOME)
[![Quality scale tier](quality_scale.svg)](custom_components/myhome/quality_scale.yaml)
[![Home Assistant 2026.8+](https://img.shields.io/badge/Home%20Assistant-2026.8%2B-blue.svg)](https://www.home-assistant.io/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Local-push, async-native Home Assistant integration for **BTicino / Legrand MyHOME** SCS gateways (TCP/IP) and **3578 / 088328 OpenZigBee** USB coordinators, powered by [`OWNd`](https://github.com/OpenWebNet-HA/OWNd).

[Docs](https://openwebnet-ha.github.io/MyHOME/) • [Install](#installation) • [Quick Start](#quick-start) • [Hardware](#supported-hardware) • [Issues](https://github.com/OpenWebNet-HA/MyHOME/issues) • [Discussions](https://github.com/OpenWebNet-HA/MyHOME/discussions) • [Contributing](CONTRIBUTING.md)

---

## Features

- **Lights, Switches & Covers** — Dimmers, fades, DIN timers, DALI DT8 (`WHO=1`), calibrated shutters & Venetians with nonlinear profiles (`WHO=2`), and impulse gates.
- **Climate, Load Control & Energy** — Thermostats, fancoils, 0–10 V actuators, `3550`/`4695` central units (`WHO=4`), power/energy meters, and `F522`/`F523` load control (`WHO=18`).
- **Audio, Intercom & Door Entry** — `WHO=16`/`22` zones, FM RDS tuners, `MEDIA_ANNOUNCE` / `myhome.announce` intercom, `WHO=6`/`8` strikes/doorbells, and Music Assistant / Spotify Connect proxy.
- **Triggers & Bus Projection** — 15 native UI device triggers (`WHO=1` holds, `WHO=2` centralized shutters, `WHO=15`/`25` CEN/CEN+) plus HA-to-SCS `expose` (`WHO=1, 2, 4, 13, 18`).
- **Admin Sidepanel & Diagnostics** — Built-in [sidepanel](https://openwebnet-ha.github.io/MyHOME/latest/sidepanel/) (inventory, editing, cover calibration, live bus monitor), multi-gateway failover, Repairs, and gzipped trace recording.

---

## Installation

**Requires:** Home Assistant **2026.8+** (Python 3.14).

<!-- ha-marketplace:exclude-start -->
[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=OpenWebNet-HA&repository=MyHOME&category=integration)

- **Marketplace (`2026.11+`) / HACS (`2026.8–2026.10`):** Listed in the official default catalog — click the badge above or search for **MyHOME** in **Settings → Marketplace** (or **HACS → Integrations**), install (or download in HACS), and restart Home Assistant.
- **Manual:** Extract `myhome.zip` from [Releases](https://github.com/OpenWebNet-HA/MyHOME/releases) into `/config/custom_components/myhome/` and restart.
<!-- ha-marketplace:exclude-end -->

> [!WARNING]
> Keep backups outside `/config/custom_components/` (e.g. `/config/myhome_backup/`). Migrating from a manual ZIP install or personal fork to Marketplace? Follow the [safe in-place migration guide](https://openwebnet-ha.github.io/MyHOME/latest/getting-started/installation/#migrating-safely-to-marketplace-without-losing-configuration) — never delete the integration entry or click **Delete and uninstall** (which removes all configured gateways, devices, and entities).

[Install Guide](https://openwebnet-ha.github.io/MyHOME/latest/getting-started/installation/) • [Upgrade Guide](https://openwebnet-ha.github.io/MyHOME/latest/migration/upgrade-from-094/) • [Release Notes](https://github.com/OpenWebNet-HA/MyHOME/releases) • [Clean Uninstall](https://openwebnet-ha.github.io/MyHOME/latest/getting-started/removal/)

## Quick Start

1. Go to **Settings → Devices & Services → Add Integration → MyHOME** and confirm SSDP/UPnP discovery, enter host, port (`20000`), and OpenWebNet / HMAC password, or select a USB serial port for OpenZigBee (`19200 8N1`).
2. Devices auto-discover over command (`*99*0##`) and event (`*99*1##`) sessions with model-aware pacing.
3. Use **Configure** or the **MyHOME** sidepanel for options, cover calibration, and diagnostics; optional physical `#G` groups, `WHO=6` locks, and DALI `lock_features` go in `/config/myhome.yaml` ([docs](https://openwebnet-ha.github.io/MyHOME/latest/configuration/)).

---

## Supported Hardware

- **TCP/IP gateways:** `F454`, `F455`, `F459`, `F461`, `F450`, `F452/F453/F453AV`, `MH200`, `MH200N`, `MH201`, `MH202`, `MyHomeServer1`, `3488`, `H4890/AM4890`, `H4684`.
- **USB / serial OpenZigBee:** `BTicino 3578` / `Legrand 088328` (`WHO=1, 2, 13`).
- **Unsupported over LAN:** **`F460`** blocks remote OpenWebNet subsystems (`BlockWho`, [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)) — replace it with **`F461`** (mutually exclusive with `F460` per `ST-00002702`), or keep the `F460` for **Home + Control** and connect Home Assistant via a coexisting SCS gateway such as a **HOMETOUCH `3488` / `067259`** on port `20000` ([Keeping the F460 with Home Assistant](https://openwebnet-ha.github.io/MyHOME/latest/getting-started/hardware-compatibility/#keeping-the-f460-with-home-assistant)).
- **Domains:** `light`, `switch`, `cover`, `lock`, `climate`, `alarm_control_panel`, `binary_sensor`, `sensor`, `button`, `number`, `media_player`, and `device_trigger`.

<details>
<summary><strong>Gateway Profiles Matrix (16 models)</strong></summary>

<!-- GATEWAY_PROFILES_START -->
| Gateway Model | Protocol Support | Max Command Workers | Inter-Frame Delay | UPnP Discovery | Notes |
|---|---|---|---|---|---|
| **F454** | OpenWebNet / HMAC | 4 workers | 50 ms | ✅ Port 49153 | Full high-speed multi-session support |
| **F459** | OpenWebNet / HMAC | 4 workers | 50 ms | ❌ Manual | Web server gateway (F454 successor; WHO 4 humidity DIM 60, WHO 5/8/16/22) |
| **F455** | OpenWebNet / HMAC | 4 workers | 50 ms | ✅ Port 80 | Basic gateway (single SCS bus; HMAC-SHA1 / numeric OPEN) |
| **F450** | OpenWebNet | 1 worker | 100 ms | ❌ Manual | BACnet / OpenWebNet thermoregulation gateway (WHO 4 only via bacclient) |
| **F460** *(Unsupported over LAN)* | HMAC / identification only | — | — | ❌ Manual | ❌ **Not supported over LAN** — Home + Control only; stock firmware blocks WHO 0, 1, 2, 4, 9, 14, 15, 18, 22, 29 for non-localhost clients (`BlockWho`, confirmed live on fw 2.0.18, #1080). Replace with **F461** (mutually exclusive with F460) or keep F460 for Home + Control and connect HA via a coexisting gateway such as **HOMETOUCH 3488**. |
| **F461** | OpenWebNet / HMAC | 4 workers | 50 ms | ❌ Manual | Compact DIN Ethernet Web Server |
| **3488 / 067259** | OpenWebNet / HMAC | 2 workers | 50 ms | ❌ Manual | 7" HOMETOUCH colour touch screen (SMARTDES, local OpenWebNet server on port 20000; coexists on SCS with F460) |
| **MH202** | OpenWebNet / HMAC | 2 workers | 100 ms | ✅ Port 49153 | Modern scenario programmer gateway |
| **MH201** | OpenWebNet | 1 worker | 100 ms | ✅ Port 80 | Second-generation scenario programmer |
| **MyHomeServer1** | OpenWebNet / HMAC | 4 workers | 20 ms | ✅ SSDP | Cloud/local hybrid gateway |
| **MH200N** | OpenWebNet | 1 worker | 150 ms | ✅ SSDP | Second-generation scenario programmer |
| **MH200** *(Legacy)* | OpenWebNet | 1 worker | 150 ms | ✅ SSDP | Strict single-session pacing; watchdog hardened |
| **H4890 / AM4890** | OpenWebNet | 1 worker | 50 ms | ✅ SSDP | 3.5" Touch screen display IP gateway (Axolute / Livinglight) |
| **F452 / F453 / F453AV** | OpenWebNet | 1 worker | 150 ms | ✅ Port 49153 | Audio/video & web server gateway |
| **H4684 / H/L4684** | OpenWebNet | 1 worker | 50 ms | ✅ SSDP | Colour touch screen IP gateway (Axolute / LivingLight) |
| **Legrand 3578 / BTicino 3578** | Serial (USB) | 1 worker | 50 ms | ❌ Serial (USB) | OpenZigBee USB coordinator (`19200 8N1`, `WHO 1, 2, 13`; `Legrand 088328`) |
<!-- GATEWAY_PROFILES_END -->

</details>

<details>
<summary><strong>Supported Domains & WHO Capabilities (auto-synced)</strong></summary>

<!-- SUPPORTED_DOMAINS_START -->
| Domain | WHO | Capabilities |
|---|---|---|
| **`light`** | WHO=1 | On/Off, Dimmers with brightness control & transitions (stepped & native), DALI DT8 Tunable White (Dimension 14, 2000K–6535K), HS/RGB colour, Hardware-offloaded bus timers (`myhome.turn_on_timed` via `duration` / `hours` / `minutes` / `seconds`) |
| **`switch`** | WHO=1 / 4 / 9 / 25 | Relays & socket actuators (`WHO=1`, switch/outlet device classes), thermoregulation zone/actuator power switches (`WHO=4`), auxiliary & CEN+ contact invert switches (`WHO=9 / 25`), Hardware-offloaded bus timers (`myhome.turn_on_timed` via `duration` / `hours` / `minutes` / `seconds`) |
| **`cover`** | WHO=1 / WHO=2 | Motorized shutters, blinds, roll-ups with state tracking, position-reporting actuators & virtual travel-time positioning; impulse gates & garage doors (`WHO=1`) with sensor feedback and an optional multi-factor approval workflow |
| **`lock`** | WHO=6 | Native video door entry strikes (`WHO=6`, configured in `myhome.yaml`) with constant-time PIN authentication and auto-relock |
| **`climate`** | WHO=4 | Heating, cooling, 4-pipe systems, thermostats, setpoints, fancoil 3-speed modes, 0–10 V proportional actuator output levels (`0..100 %`), offset tracking, Central Unit 3550 (`#0`) & 4695 (`#0#1`) master coordination & seasonal propagation |
| **`alarm_control_panel`** | WHO=5 | Central units (3485/3486), read-only state (disarmed / armed away / triggered), zone 0 broadcast sync; arm/disarm via AUX frames ([docs](docs/configuration/alarm.md)) |
| **`binary_sensor`** | WHO=1 / 4 / 9 / 18 / 25 | Magnetic contacts, door/window sensors, PIR motion, AUX channels (1–9), dry contacts (F482/3477), zone-0 circulation pumps (`WHO=4` `0#1`..`0#9`), F522/F523 load-control disconnected status (`WHO=18` Dimension 71, `71#0`..`763#0`), inverted contacts |
| **`sensor`** | WHO=1 / 4 / 18 | Power meters, energy counters (total/daily/monthly), temperature probes (3475), passive climate zone companion temperature & dynamic humidity sensors (WHO=4 Dimension 0 / 60), 0–10 V proportional actuator output level sensors (`%`, WHO=4 Dimension 20 `100..200`), illuminance / lux sensors, gateway diagnostic sensors (`Connected since` timestamp & disabled-by-default `Event connections` counter) |
| **`button`** | WHO=14 / 16 / 18 / 22 | Hardware actuator lock/unlock for lights, switches & covers (WHO=14), F522/F523 load-control Enable / Force / End-force buttons (WHO=18, `71#0`..`763#0`), F500/F500N FM tuner Seek up / Seek down buttons (WHO=16 / 22) |
| **`number`** | WHO=2 / 16 / 22 | Native cover minimum position step (`1–5 %`, `EntityCategory.CONFIG`, WHO=2), direct manual FM radio frequency input & stepping (`87.50–108.00 MHz`, `0.05 MHz` step) for declared F500/F500N tuner sources (WHO=16 / 22) |
| **`media_player`** | WHO=16 / 22 | F441/F441M (`WHO=16`) and `WHO=22`-only (`MyHomeServer1`, `F461`, `3488`) room audio zones, native `MEDIA_ANNOUNCE` & `myhome.announce` intercom announcements with chime merging and atomic restore, F500/F500N FM radio tuners (presets, RDS, Media Browser, manual frequency & preset storage on WHO=16 & WHO=22), volume normalization, software mute, streaming dynamic proxy (Music Assistant / Spotify Connect) |
| **`device_trigger`** *(Automations)* | WHO=1 / 2 / 15 / 25 | Stateless CEN & CEN+ scenario pushbuttons with string-preserved addressing (`"0001"`), gateway MAC isolation, and 15 native UI device trigger types (3 `WHO=1` wall-control hold triggers with optional `direction` & `min_duration` + 9 CEN/CEN+ press, hold, release & rotary triggers + 3 gateway centralized shutter triggers) |
<!-- SUPPORTED_DOMAINS_END -->

*Auto-synced from code and [`supported_functions.md`](docs/configuration/supported_functions.md).*

</details>

<details>
<summary><strong>Real-Plant Hardware Trace Matrix (CI Corpus)</strong></summary>

<!-- TRACE_MATRIX_START -->
| Gateway Model | WHO 0<br>Scenario | WHO 1<br>Lights | WHO 2<br>Autom. | WHO 3<br>Load | WHO 4<br>Climate | WHO 5<br>Alarm | WHO 6<br>Door | WHO 7<br>Video | WHO 8<br>Intercom | WHO 9<br>Aux | WHO 13<br>Gateway | WHO 14<br>Lock | WHO 15<br>CEN | WHO 16<br>Audio | WHO 17<br>Scenario | WHO 18<br>Energy | WHO 22<br>Audio Diff. | WHO 25<br>CEN+ | WHO 1001<br>Diag | WHO 1004<br>Diag | WHO 1013<br>Diag | WHO 1022<br>Diag |
| :--- |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |  :---:  |
| **F453** |  |  | ✅ |  | ✅ |  |  |  |  |  | ✅ |  |  |  |  |  |  | ✅ |  |  | ✅ |  |
| **F453AV** |  | ✅ | ✅ |  | ✅ | ✅ |  |  |  |  | ✅ |  |  |  |  |  |  |  | ✅ |  |  |  |
| **F454** | ✅ | ✅ | ✅ |  | ✅ | ✅ |  |  |  | ✅ | ✅ | ✅ |  |  |  | ✅ |  | ✅ |  |  | ✅ |  |
| **F455** |  | ✅ | ✅ |  | ✅ |  |  |  |  |  | ✅ |  |  |  |  |  |  | ✅ | ✅ |  | ✅ |  |
| **F459** |  | ✅ | ✅ |  | ✅ |  |  |  |  |  | ✅ |  |  |  |  |  |  | ✅ | ✅ |  | ✅ |  |
| **F461** |  | ✅ | ✅ |  | ✅ |  |  |  |  |  | ✅ | ✅ |  |  |  |  |  | ✅ | ✅ |  | ✅ |  |
| **H4684 / H/L4684** |  | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |  |  | ✅ | ✅ |  |  | ✅ |  |  | ✅ |  | ✅ | ✅ |  |  |
| **H4890 / AM4890** |  | ✅ | ✅ |  | ✅ | ✅ |  |  |  | ✅ | ✅ |  |  | ✅ |  | ✅ | ✅ | ✅ |  |  |  |  |
| **MH200** |  | ✅ | ✅ |  |  | ✅ | ✅ |  | ✅ | ✅ | ✅ |  |  | ✅ | ✅ |  |  |  | ✅ |  | ✅ |  |
| **MH200N** | ✅ | ✅ | ✅ |  | ✅ | ✅ |  |  |  | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |  | ✅ | ✅ |
| **MH201** | ✅ | ✅ | ✅ |  | ✅ |  |  |  |  |  | ✅ |  | ✅ |  |  | ✅ |  | ✅ |  |  |  |  |
| **MH202** |  | ✅ | ✅ |  | ✅ | ✅ | ✅ |  | ✅ | ✅ | ✅ | ✅ |  | ✅ |  | ✅ | ✅ | ✅ |  |  | ✅ |  |
| **MyHomeServer1** |  | ✅ | ✅ |  | ✅ |  |  | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |  |  | ✅ | ✅ | ✅ | ✅ |  | ✅ |  |
<!-- TRACE_MATRIX_END -->

*Anonymized captures in `tests/fixtures/`. See [Trace Availability](https://openwebnet-ha.github.io/MyHOME/latest/trace-availability/) and [Issue #466](https://github.com/OpenWebNet-HA/MyHOME/issues/466) to contribute traces.*

</details>

---

## Administration Sidepanel

Bundled, administrator-only **MyHOME** panel (`/myhome`, responsive, EN/IT, no Lovelace resource or YAML required). Open from the **MyHOME** sidebar shortcut (shown by default), **Configure → MyHOME panel** (also toggles sidebar visibility), or 1-click device (`homeassistant://myhome?...`) and cutoff Repair (`/myhome?...`) deep-links ([sidepanel guide](https://openwebnet-ha.github.io/MyHOME/latest/sidepanel/)):

- **Gateways & Inventory** — Per-gateway status cards with expandable **Details** (host/serial, firmware, counts; offline/disabled entries stay visible), WHO-grouped device/entity inventory (including **Gateway & hub**, disabled entities, and trigger-only CEN/CEN+ devices), WHO/area/entity-type filters plus free-text search (name, entity ID, WHO, or OpenWebNet address such as `A:00 PL:15`, `#4#02`, `#9`), and inline native HA registry name/area editing.
- **Cover Calibration & Profiles (`WHO=2`)** — **Devices | Profiles | Calibration** views supporting guided (full or single-direction), automatic, batch (1–20 covers), and tape-measure nonlinear (`slat_roll`) calibration; reusable gateway-scoped profiles (manual or measured, edit with impact preview, duplicate, atomic assignment up to 200 covers, delete unused, JSON export), personal overrides, travel scaling, multi-tab sync, guarded Stop-first exit, and 10-minute session recovery ([calibration guide](https://openwebnet-ha.github.io/MyHOME/latest/panel-calibration-screens/)).
- **Live Bus Monitor & Diagnostics** — Per-gateway, zero-extra-socket stream (500-frame buffer, preserved across tab switches) with **Pause/Resume**, WHO, `RX/TX/ACK/NACK`, and `where:/what:/dim:/raw:` filtering, **Start Trace / Stop Trace**, **Sweep Bus**, Firmware-Oracle-guarded armed raw frame send, and redacted JSON / Markdown export ([bus monitor](https://openwebnet-ha.github.io/MyHOME/latest/configuration/bus_monitor/)). `custom:myhome-openwebnet-bus-monitor` remains as a compatibility card; use `myhome.start_bus_recording` for lossless multi-day `.jsonl.gz` traces or **⋮ → Download diagnostics** for a redacted config-entry snapshot.

---

## Documentation

Full manual: **[openwebnet-ha.github.io/MyHOME](https://openwebnet-ha.github.io/MyHOME/)**

| Area | Guides |
| :--- | :--- |
| **Setup & Tools** | [Hardware](https://openwebnet-ha.github.io/MyHOME/latest/getting-started/hardware-compatibility/) • [Gateways](https://openwebnet-ha.github.io/MyHOME/latest/configuration/gateways/) • [OpenZigBee](https://openwebnet-ha.github.io/MyHOME/latest/configuration/openzigbee/) • [Sidepanel](https://openwebnet-ha.github.io/MyHOME/latest/sidepanel/) • [Expose](https://openwebnet-ha.github.io/MyHOME/latest/configuration/expose/) • [Services](https://openwebnet-ha.github.io/MyHOME/latest/configuration/services/) |
| **Core Entities** | [Lights](https://openwebnet-ha.github.io/MyHOME/latest/configuration/lights/) • [Covers](https://openwebnet-ha.github.io/MyHOME/latest/configuration/covers/) • [Climate](https://openwebnet-ha.github.io/MyHOME/latest/configuration/climate/) • [Switches](https://openwebnet-ha.github.io/MyHOME/latest/configuration/switches/) • [Sensors](https://openwebnet-ha.github.io/MyHOME/latest/configuration/sensors/) • [Binary Sensors](https://openwebnet-ha.github.io/MyHOME/latest/configuration/binary-sensors/) |
| **Audio & Events** | [Audio](https://openwebnet-ha.github.io/MyHOME/latest/configuration/media_player/) • [Intercom](https://openwebnet-ha.github.io/MyHOME/latest/configuration/intercom/) • [CEN/CEN+](https://openwebnet-ha.github.io/MyHOME/latest/configuration/cen_cenplus/) • [Alarm](https://openwebnet-ha.github.io/MyHOME/latest/configuration/alarm/) |
| **Diagnostics & Specs** | [Repairs](https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/) • [Troubleshooting](https://openwebnet-ha.github.io/MyHOME/latest/configuration/troubleshooting/) • [Limitations](https://openwebnet-ha.github.io/MyHOME/latest/configuration/known_limitations/) • [WHO Specs](https://openwebnet-ha.github.io/MyHOME/latest/openwebnet-who-specifications/) • [Legrand PDFs](https://developer.legrand.com/local-interoperability/#PDF%20documentation) |

---

## Quality, Credits & License

**100%** statement coverage, `mypy --strict`, firmware oracle conformance, and real-plant trace replay — see **[CONTRIBUTING.md](CONTRIBUTING.md)** and **[ROADMAP.md](ROADMAP.md)**.

<details>
<summary><strong>Quality Scale (Platinum) & Per-Module Coverage</strong></summary>

<!-- START_QUALITY_SCALE -->

**Tier reached: 🏆 Platinum**

| Tier | Rules satisfied | Status |
| :--- | :---: | :--- |
| 🥉 Bronze | 20 / 20 | ✅ complete |
| 🥈 Silver | 10 / 10 | ✅ complete |
| 🥇 Gold | 21 / 21 | ✅ complete |
| 🏆 Platinum | 3 / 3 | ✅ complete |

_Self-audit of [`quality_scale.yaml`](custom_components/myhome/quality_scale.yaml) against the official [Integration Quality Scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/rules/); a tier needs every rule of that tier and all lower tiers `done`/`exempt`. Updated by the [Integration Quality Scale workflow](https://github.com/OpenWebNet-HA/MyHOME/actions/workflows/quality-scale.yml); tiers are formally awarded only by Home Assistant core review._

<!-- END_QUALITY_SCALE -->

The integration maintains 13383 automated unit tests (100% line coverage across all modules) verified in CI on every pull request.

<!-- START_COVERAGE_TABLE -->

| Component / Module | Coverage | Notes |
|---|:---:|---|
| [`__init__.py`](custom_components/myhome/__init__.py) | **100%** | Setup/unload lifecycle, static Lovelace card registration & cleanup, and migrations |
| [`access_policy.py`](custom_components/myhome/access_policy.py) | **100%** | Human-in-the-loop approval, pre-warning, and watchdog policy for impulse gates/doors |
| [`actuator_lock.py`](custom_components/myhome/actuator_lock.py) | **100%** | Bidirectional WHO=14 and WHO=2 Dimension 10 actuator lock state tracker with scope resolution |
| [`alarm_control_panel.py`](custom_components/myhome/alarm_control_panel.py) | **100%** | Read-only WHO=5 burglar alarm central unit status (3485/3486) and broadcast sync |
| [`binary_sensor.py`](custom_components/myhome/binary_sensor.py) | **100%** | WHO=1 PIR motion, WHO=4 pumps, WHO=9 AUX, WHO=18 load-control actuators, and WHO=25 dry contacts |
| [`bus_monitor.py`](custom_components/myhome/bus_monitor.py) | **100%** | In-band 500-frame circular ring buffer tap (0 extra gateway sockets) |
| [`button.py`](custom_components/myhome/button.py) | **100%** | WHO=14 actuator lock/unlock, WHO=18 load-control commands, and WHO=16/22 FM tuner seek |
| [`capability_probe.py`](custom_components/myhome/capability_probe.py) | **100%** | Read-only gateway capability checks, command outcomes and advisory diagnostics for sweep_bus |
| [`climate.py`](custom_components/myhome/climate.py) | **100%** | WHO=4 zone thermostats, 4-pipe/fancoil controls, and Central Unit 3550/4695 sync |
| [`climate_discovery.py`](custom_components/myhome/climate_discovery.py) | **100%** | WHO=4 zone discovery: registry, myhome.yaml and bus frames, held actuator-only frames (#785), and the thermostat reads at start |
| [`command_delivery.py`](custom_components/myhome/command_delivery.py) | **100%** | Delivery confirmation for entity actions: translated errors on gateway NACK, lost or unconfirmed commands |
| [`config_flow.py`](custom_components/myhome/config_flow.py) | **100%** | Gateway onboarding, manual/SSDP setup, and subentry flow registration |
| [`config_flow_audio.py`](custom_components/myhome/config_flow_audio.py) | **100%** | Audio matrix sources, FM tuner flags, environment defaults, and decoder slot options |
| [`config_flow_discovery.py`](custom_components/myhome/config_flow_discovery.py) | **100%** | SSDP discovery, connection probing, reauthentication, and reconfiguration steps |
| [`config_flow_expose.py`](custom_components/myhome/config_flow_expose.py) | **100%** | Subentry flow for projecting Home Assistant entities onto the SCS bus |
| [`config_flow_options.py`](custom_components/myhome/config_flow_options.py) | **100%** | Gateway runtime options flow (worker sessions, fades, connection, ignored addresses) |
| [`config_flow_thermo_switch.py`](custom_components/myhome/config_flow_thermo_switch.py) | **100%** | Subentry flow for WHO=4 probe-less thermoregulation / towel-warmer switches |
| [`config_flow_topology.py`](custom_components/myhome/config_flow_topology.py) | **100%** | Shared-bus primary, secondary (delegated WHO), and warm-standby topology flows |
| [`const.py`](custom_components/myhome/const.py) | **100%** | Protocol commands, dimensions, platform definitions, and integration constants |
| [`cover.py`](custom_components/myhome/cover.py) | **100%** | WHO=2 shutters/blinds and WHO=1 impulse gates/garage doors with state tracking |
| [`cover_calibration.py`](custom_components/myhome/cover_calibration.py) | **100%** | Automated on-bus stopwatch travel-time calibration engine for WHO=2 covers |
| [`cover_calibration_automatic.py`](custom_components/myhome/cover_calibration_automatic.py) | **100%** | Automatic open/close/open measurement within an owned panel calibration session |
| [`cover_calibration_batch.py`](custom_components/myhome/cover_calibration_batch.py) | **100%** | Sequential multi-cover measurement with a reviewed atomic profile save |
| [`cover_calibration_check.py`](custom_components/myhome/cover_calibration_check.py) | **100%** | Measured-height verification runs using the active cover motion model |
| [`cover_calibration_fit.py`](custom_components/myhome/cover_calibration_fit.py) | **100%** | Slat and roll geometry fitting from timed travel and tape measurements |
| [`cover_calibration_geometry.py`](custom_components/myhome/cover_calibration_geometry.py) | **100%** | Guided slat and roll measurement phases and geometry review |
| [`cover_calibration_recovery.py`](custom_components/myhome/cover_calibration_recovery.py) | **100%** | Live calibration recovery across panel tabs and connection changes |
| [`cover_calibration_reservation.py`](custom_components/myhome/cover_calibration_reservation.py) | **100%** | Gateway calibration ownership independent of client connection lifetime |
| [`cover_calibration_save.py`](custom_components/myhome/cover_calibration_save.py) | **100%** | Reviewed measurement persistence into local values or shared profiles |
| [`cover_geometry.py`](custom_components/myhome/cover_geometry.py) | **100%** | Validated profile geometry and nonlinear motion model resolution |
| [`cover_motion.py`](custom_components/myhome/cover_motion.py) | **100%** | Pure travel-time position interpolation math and command echo suppression |
| [`cover_motion_runtime.py`](custom_components/myhome/cover_motion_runtime.py) | **100%** | Motor-anchored nonlinear position tracking and remaining travel calculation |
| [`cover_profile_assignment.py`](custom_components/myhome/cover_profile_assignment.py) | **100%** | Atomic multi-cover profile assignment with revision-bound previews |
| [`cover_profile_catalogue.py`](custom_components/myhome/cover_profile_catalogue.py) | **100%** | Gateway-scoped profile catalogue management without motor commands |
| [`cover_profile_export.py`](custom_components/myhome/cover_profile_export.py) | **100%** | Versioned export of committed profiles and per-cover settings |
| [`cover_profile_mutations.py`](custom_components/myhome/cover_profile_mutations.py) | **100%** | Per-cover overrides and confirmed shared-profile changes |
| [`cover_profile_provenance.py`](custom_components/myhome/cover_profile_provenance.py) | **100%** | Backend-owned provenance and measurement evidence for cover settings |
| [`cover_profiles.py`](custom_components/myhome/cover_profiles.py) | **100%** | Gateway-scoped profile storage, atomic transactions and runtime snapshots |
| [`cover_scope.py`](custom_components/myhome/cover_scope.py) | **100%** | Stateless general, area, and group WHERE cover entities (WHO=2) |
| [`cover_settings.py`](custom_components/myhome/cover_settings.py) | **100%** | Per-key resolution of native timings, profiles, overrides and geometry |
| [`cover_settings_api.py`](custom_components/myhome/cover_settings_api.py) | **100%** | Registry-backed gateway overview for cover positioning settings |
| [`cover_strategies/__init__.py`](custom_components/myhome/cover_strategies/__init__.py) | **100%** | Strategy exports and registry for pluggable WHO=2 cover kinematics |
| [`cover_strategies/base.py`](custom_components/myhome/cover_strategies/base.py) | **100%** | Base protocol and shared timing state for WHO=2 cover kinematics strategies |
| [`cover_strategies/native.py`](custom_components/myhome/cover_strategies/native.py) | **100%** | Native percentage position strategy for advanced WHO=2 actuators (Dim 10/11) |
| [`cover_strategies/simple.py`](custom_components/myhome/cover_strategies/simple.py) | **100%** | Open/close/stop strategy for uncalibrated standard WHO=2 actuators |
| [`cover_strategies/timed.py`](custom_components/myhome/cover_strategies/timed.py) | **100%** | Interpolated virtual position strategy for travel-time calibrated WHO=2 shutters |
| [`cover_strategies/venetian.py`](custom_components/myhome/cover_strategies/venetian.py) | **100%** | Combined curtain travel and slat-tilt dead-reckoning strategy for Venetian blinds |
| [`cover_translation.py`](custom_components/myhome/cover_translation.py) | **100%** | Delayed movement fallback for command translations without a bus status |
| [`data.py`](custom_components/myhome/data.py) | **100%** | Typed per-entry runtime_data container and config-entry lookup helpers |
| [`decoder_allocation.py`](custom_components/myhome/decoder_allocation.py) | **100%** | Deterministic decoder slot allocation, LRU eviction, and group topology bookkeeper |
| [`decoder_companion.py`](custom_components/myhome/decoder_companion.py) | **100%** | Cross-integration streaming companion discovery and loop-safe entity filtering |
| [`decoder_pool.py`](custom_components/myhome/decoder_pool.py) | **100%** | Dynamic streaming proxy audio pool coordinating matrix inputs and upstream players |
| [`device_health.py`](custom_components/myhome/device_health.py) | **100%** | Hardware fault telemetry and self-clearing Home Assistant Repair issue lifecycle |
| [`device_trigger.py`](custom_components/myhome/device_trigger.py) | **100%** | Stateless WHO=15 CEN and WHO=25 CEN+ pushbutton and rotary automation triggers |
| [`diagnostics.py`](custom_components/myhome/diagnostics.py) | **100%** | Sanitized config-entry diagnostics export with credential, IP, and MAC redaction |
| [`discovery.py`](custom_components/myhome/discovery.py) | **100%** | Shared entity restore, YAML overlay merge, dynamic bus discovery, and dispatcher |
| [`expose.py`](custom_components/myhome/expose.py) | **100%** | Virtual OpenWebNet responder projecting HA entities and system clock onto SCS |
| [`frame_safety.py`](custom_components/myhome/frame_safety.py) | **100%** | Firmware-Oracle-backed OpenWebNet crash guard, target delegation resolver, and caution evaluator |
| [`gateway.py`](custom_components/myhome/gateway.py) | **100%** | Gateway coordinator, profile capability gates, startup sweeps, and bus lifecycle |
| [`gateway_confirm.py`](custom_components/myhome/gateway_confirm.py) | **100%** | Point-to-point WHO=1 status read-back when a light's status does not follow an acknowledged command |
| [`gateway_events.py`](custom_components/myhome/gateway_events.py) | **100%** | Inbound OpenWebNet frame classification, event bus emission, and doorbell routing |
| [`gateway_resync.py`](custom_components/myhome/gateway_resync.py) | **100%** | Debounced lighting status resync sweeps after group, area, and general broadcasts |
| [`gateway_serial.py`](custom_components/myhome/gateway_serial.py) | **100%** | Shared AsyncSerialTransport runtime and refcounted serial event/command adapters |
| [`gateway_sessions.py`](custom_components/myhome/gateway_sessions.py) | **100%** | Persistent event session watchdog, priority command queue, and paced worker pool |
| [`identity.py`](custom_components/myhome/identity.py) | **100%** | Multi-source gateway model and firmware resolution (SSDP, WHO=13, WHO=1013) |
| [`ignored.py`](custom_components/myhome/ignored.py) | **100%** | WHO/WHERE address parser and filter silencing discovery, entities, and fault alerts |
| [`legacy_yaml.py`](custom_components/myhome/legacy_yaml.py) | **100%** | Backward-compatible myhome.yaml loader, schema validator, and platform normalizer |
| [`light.py`](custom_components/myhome/light.py) | **100%** | WHO=1 relays, dimmers, DALI DT8 tunable white/HSV colour, and DIN bus timers |
| [`light_dali.py`](custom_components/myhome/light_dali.py) | **100%** | DALI DT8 feature-lock and Home Assistant colour-mode mutual exclusion helpers |
| [`light_fade.py`](custom_components/myhome/light_fade.py) | **100%** | Software-stepped dimmer brightness fade interpolation and cancellation engine |
| [`light_group.py`](custom_components/myhome/light_group.py) | **100%** | Declared physical SCS lighting group entities (WHO=1, WHERE=#G) with member rollup |
| [`lighting_discovery.py`](custom_components/myhome/lighting_discovery.py) | **100%** | WHO=1 per-area lighting discovery follow-up recovering actuators dropped by *#1*0## |
| [`load_control.py`](custom_components/myhome/load_control.py) | **100%** | WHO=18 load-control actuator (F522/F523) addressing, Dimension 71 parser, and command builders |
| [`lock.py`](custom_components/myhome/lock.py) | **100%** | WHO=6 video door-entry electric strikes with constant-time PIN verification |
| [`media_player.py`](custom_components/myhome/media_player.py) | **100%** | WHO=16 / WHO=22 F441/F441M audio zones, WHO=16/22 FM RDS tuners, and dynamic streaming proxy |
| [`media_player_announce.py`](custom_components/myhome/media_player_announce.py) | **100%** | Native MEDIA_ANNOUNCE & myhome.announce coordinator, optional ffmpeg merger, ephemeral HTTP audio view, and MA sync_group pause/resume |
| [`media_player_decoder.py`](custom_components/myhome/media_player_decoder.py) | **100%** | Upstream streaming decoder mirroring, fixed pre-gain feed trim, and anti-hiss auto-off |
| [`media_player_group.py`](custom_components/myhome/media_player_group.py) | **100%** | Multi-room audio zone join/unjoin, master hand-over, parking, and group wake |
| [`media_player_pool.py`](custom_components/myhome/media_player_pool.py) | **100%** | Gateway options-to-DecoderPool builder and live pool reconfiguration helpers |
| [`media_player_power.py`](custom_components/myhome/media_player_power.py) | **100%** | Audio zone power-state machine, frame classification, and auto-off delay rules |
| [`media_player_routing.py`](custom_components/myhome/media_player_routing.py) | **100%** | WHO=16 environment/amplifier matrix routing address math |
| [`media_player_source.py`](custom_components/myhome/media_player_source.py) | **100%** | Matrix input source naming, tuner binding, and per-environment default routing |
| [`media_player_zone.py`](custom_components/myhome/media_player_zone.py) | **100%** | Shared state, volume/mute primitives, and DecoderPool access for audio zone mixins |
| [`migrate.py`](custom_components/myhome/migrate.py) | **100%** | Config-entry version upgrades and zero-friction entity/device registry migrations |
| [`myhome_device.py`](custom_components/myhome/myhome_device.py) | **100%** | Base entity class, DeviceInfo registry linkage, and availability lifecycle |
| [`number.py`](custom_components/myhome/number.py) | **100%** | Native WHO=2 cover minimum_position_step (1–5 %) and WHO=16/22 FM radio frequency (87.50–108.00 MHz) number entities |
| [`panel.py`](custom_components/myhome/panel.py) | **100%** | Native MyHOME administration panel registration, assets and sidebar settings |
| [`poll_health.py`](custom_components/myhome/poll_health.py) | **100%** | Adaptive suppression of non-answering bus addresses during background status polls |
| [`repairs.py`](custom_components/myhome/repairs.py) | **100%** | Home Assistant Repair issue builders, interactive fix flows, and cleanup helpers |
| [`router.py`](custom_components/myhome/router.py) | **100%** | O(1) WHO/WHERE frame router dispatching bus telegrams to registered entities |
| [`sensor.py`](custom_components/myhome/sensor.py) | **100%** | WHO=18 active power & total/daily/monthly energy counters, WHO=4 probes, WHO=1 lux |
| [`services.py`](custom_components/myhome/services.py) | **100%** | Domain service registrations, Voluptuous schemas, and gateway/entity action handlers |
| [`sound_source.py`](custom_components/myhome/sound_source.py) | **100%** | F500/F500N FM RDS tuner media_player entity, preset browser, and WHO=16/22 tuning |
| [`switch.py`](custom_components/myhome/switch.py) | **100%** | WHO=1 relay/outlet switches, WHO=4 thermo actuator switches, and WHO=9/25 invert switches |
| [`thermo_switch.py`](custom_components/myhome/thermo_switch.py) | **100%** | Runtime helpers and subentry sync for WHO=4 probe-less thermo actuator switches |
| [`topology.py`](custom_components/myhome/topology.py) | **100%** | Shared-bus role validation, WHO delegation rules, and warm-standby failover logic |
| [`trace_recorder.py`](custom_components/myhome/trace_recorder.py) | **100%** | Lossless gzipped JSONL bus trace recorder with daily rotation, redaction, and restart resume |
| [`tuner_decode.py`](custom_components/myhome/tuner_decode.py) | **100%** | Pure WHO=16 and WHO=22 FM frequency, preset, and RDS text frame decoders |
| [`typing_compat.py`](custom_components/myhome/typing_compat.py) | **100%** | Cross-version Home Assistant typing compatibility shims for strict mypy |
| [`validate.py`](custom_components/myhome/validate.py) | **100%** | Voluptuous schemas for myhome.yaml devices, canonical WHERE rules, and access policies |
| [`websocket.py`](custom_components/myhome/websocket.py) | **100%** | WebSocket API for real-time bus monitor streaming, frame history, and diagnostics |
| [`where_grammar.py`](custom_components/myhome/where_grammar.py) | **100%** | Canonical OpenWebNet APL, F422 #4#bus, and WHO=4 zone/actuator WHERE grammar |
| [`zigbee_inventory.py`](custom_components/myhome/zigbee_inventory.py) | **100%** | Cached OpenZigBee product inventory, yield-aware scanner, and diagnostic probe runner |

<!-- END_COVERAGE_TABLE -->

</details>

Maintained by the **[OpenWebNet-HA](https://github.com/OpenWebNet-HA)** community — **[@anotherjulien](https://github.com/anotherjulien)**, **[@GreenGrassBlueOcean](https://github.com/GreenGrassBlueOcean)**, **[@xtimmy86x](https://github.com/xtimmy86x)**, **[@gdluck](https://github.com/gdluck)**, and all [contributors & trace providers](https://github.com/OpenWebNet-HA/MyHOME/graphs/contributors).

<details>
<summary>Community Contributors & Trace Providers</summary>

- **[@anotherjulien](https://github.com/anotherjulien)** — original MyHOME integration, `OWNd`, and the [OpenWebNet Encyclopedia](https://github.com/OpenWebNet-HA/OpenWebNet-Encyclopedia)
- **[@GreenGrassBlueOcean](https://github.com/GreenGrassBlueOcean)** — async architecture, gateway profiles, streaming proxy, and test suite
- **[@xtimmy86x](https://github.com/xtimmy86x)** — frontend UX, administration panel, cover calibration UI, and diagnostics
- **[@gdluck](https://github.com/gdluck)** — protocol engineering (`MyHOME`, `OWNd`, `own-firmware-oracle`, `openwebnet-mcp`) and multi-gateway lab verification
- **@TheDarkWizard**, **[@wave68runner](https://github.com/wave68runner)**, **[@Interstellar0verdrive](https://github.com/Interstellar0verdrive)**, **[@fedem95](https://github.com/fedem95)**, **[@andreasorbelli](https://github.com/andreasorbelli)**, **[@mantovanellimatteo](https://github.com/mantovanellimatteo)**, **[@lyubomirtraykov](https://github.com/lyubomirtraykov)**, **Cedric Rohou**, **[@GianlucaCh](https://github.com/GianlucaCh)** (`OWN DOC.zip`), **[@nicolacavallo84](https://github.com/nicolacavallo84)**
- **Trace providers & testers:** [@xmavgithub](https://github.com/xmavgithub), [@DinoMesina](https://github.com/DinoMesina), [@SimoneRevool](https://github.com/SimoneRevool), [@flow68000](https://github.com/flow68000), [@manfredgittmaier-afk](https://github.com/manfredgittmaier-afk), [@stefanvitz](https://github.com/stefanvitz), [@eC0y0te](https://github.com/eC0y0te), [@simo72mast-lab](https://github.com/simo72mast-lab), [@lionelser](https://github.com/lionelser), [@caiosweet](https://github.com/caiosweet), [@f18m](https://github.com/f18m), [@gimprota76](https://github.com/gimprota76), [@paoloboatto](https://github.com/paoloboatto), [@andrea-mag](https://github.com/andrea-mag), [@cricri72](https://github.com/cricri72), [@emil-d](https://github.com/emil-d), [@marcob79](https://github.com/marcob79), [@xduss](https://github.com/xduss), [@pakob81](https://github.com/pakob81), [@Depechie](https://github.com/Depechie), [@nce2704](https://github.com/nce2704), [@ricdijk](https://github.com/ricdijk), [@imfreddie](https://github.com/imfreddie), [@theveninjeremy](https://github.com/theveninjeremy), [@Yvan13120](https://github.com/Yvan13120)

</details>

Copyright © 2020–2026 OpenWebNet-HA Community & Contributors. Licensed under the **[Apache License 2.0](LICENSE)**.
