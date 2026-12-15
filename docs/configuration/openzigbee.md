# OpenZigBee USB / Serial Gateways (`BTicino 3578` / `Legrand 088328`)

The MyHOME integration natively supports **BTicino 3578** / **Legrand 088328** OpenZigBee USB coordinator dongles over a local serial port or a remote serial-to-IP bridge (`socket://` / `rfc2217://`), bringing wireless Legrand / BTicino ZigBee lighting and shutter devices into Home Assistant alongside wired SCS gateways.

---

## 🔌 Supported Hardware & Serial Transport

| Parameter | Specification |
| :--- | :--- |
| **Supported Hardware** | **BTicino 3578** / **Legrand 3578** / **Legrand 088328** OpenZigBee USB interface dongle (`Legrand3578Profile`) |
| **Serial Parameters** | `19200` baud, 8 data bits, no parity, 1 stop bit (`19200 8N1`), exclusive port lock via `serialx` |
| **Session Architecture** | Single shared serial channel (`SharedSerialRuntime`) multiplexing event streaming and paced command execution (`1` worker, `50 ms` pacing); no OpenWebNet password required |
| **Local Connection** | Direct USB connection on the Home Assistant host — automatically resolved to stable `/dev/serial/by-id/...` symlinks so device paths survive reboots |
| **Remote Serial Bridges** | `socket://<host>:<port>` and `rfc2217://<host>:<port>` URLs (e.g. `ser2net` on a Raspberry Pi or remote host) |
| **Connection Handshake** | `*13*60*##` (coordinator readiness) → `*#13**16##` (firmware version) → `*13*66*##` (enable OpenWebNet Supervisor) → `*#13**12##` (8-octet IEEE EUI-64 identity) |
| **Supported Subsystems** | `WHO = 1` (Lighting, Dimmers, Motion Sensors), `WHO = 2` (Automation / Covers), `WHO = 13` (Gateway & Mesh Management) |

> [!IMPORTANT]
> **Single OpenWebNet Supervisor Constraint (`*13*66*##`)**:
> OpenZigBee coordinator firmware forwards unsolicited mesh status events to **only one active OpenWebNet Supervisor** at a time (`*13*66*##`, `ownkb:claim:c001829`).
>
> - **Stop openHAB or any other OpenWebNet bridge** connected to the same ZigBee mesh before starting MyHOME. Running two bridges simultaneously on the same PAN causes competing `*13*66*##` supervisor claims and missing status updates.
> - **Exclusive serial access**: MyHOME opens the USB serial device with `exclusive=True`. Stop any process holding the serial port (such as openHAB, Zigbee2MQTT, or a serial terminal) before setup to avoid `port_busy` errors.
> - **Automatic Supervisor recovery**: Whenever the dongle completes a mesh scan (`*13*65*##`), reports a product count (`Dimension 67`), announces a node join (`WHO = 13`, `WHAT = 33`), resets (`WHAT = 22`), or recovers a previously unreachable node, MyHOME automatically re-asserts `*13*66*##` while honouring ZigBee v4.0 §3.3 broadcast pacing (`<= 1/s` across `*13*65*##` and `*13*66*##`).

---

## 🛠️ Setup & Reconfiguration

### Initial Setup (UI Config Flow)

1. Plug your **BTicino 3578** / **Legrand 088328** USB stick into the Home Assistant host (or start your `socket://` / `rfc2217://` serial bridge).
2. Navigate to **Settings → Devices & Services → Add Integration** and search for **MyHOME**.
3. Select **USB / Serial Gateway (BTicino 3578 / Legrand 088328)**.
4. Fill in the serial connection form:
   - **Serial port or URL** (`serial_port`): Pick your detected USB dongle from the dropdown (local `/dev/...` nodes are automatically resolved to `/dev/serial/by-id/...`) or type a custom serial URL such as `socket://192.168.1.50:4000` or `rfc2217://192.168.1.50:4001`.
   - **Gateway model** (`name`): Choose `Legrand 3578`, `BTicino 3578`, or `Legrand 088328` (catalogue label; all three map to the same OpenZigBee `3578` profile).
5. Click **Submit**. Home Assistant opens the port exclusively, runs the OpenZigBee handshake (`*13*60*##`, `*#13**16##`, `*13*66*##`, `*#13**12##`), validates the coordinator's IEEE EUI-64 address, and registers the gateway (`model_source: "serial"`).

### Updating the Serial Port or URL (`Reconfigure`)

If you move the USB stick to another port, switch from `/dev/ttyUSB*` to `/dev/serial/by-id/...`, or migrate to a remote `socket://` / `rfc2217://` bridge:

1. Go to **Settings → Devices & Services → MyHOME**.
2. Open the three-dots menu (`⋮`) on your OpenZigBee gateway entry and select **Reconfigure**.
3. Choose or enter the new **Serial port or URL** (`serial_port`) and click **Submit**.

Home Assistant probes the new endpoint and verifies that the coordinator reports the **same IEEE EUI-64** as the existing entry (rejecting a different USB stick with `different_device`), then reloads in place without losing devices, entity IDs, or cached inventory.

### Gateway Options (`Configure`)

Clicking **Configure** on an OpenZigBee gateway entry exposes the options that apply to serial ZigBee coordinators:

- **Event Bus Broadcasting** (`generate_events`): Emit raw OpenWebNet frames as `myhome_message_event` on the Home Assistant event bus.
- **Broadcast Re-sync** (`broadcast_resync`): Re-sync reachable ZigBee lights after broadcast or group light commands.
- **Ignored Bus Addresses** (`ignored_addresses`): Silence specific `WHO/WHERE` addresses from discovery and entity creation.

TCP/SCS-only settings (multi-worker concurrency, IPv4 host/password, SCS dimmer transition mode, `WHO = 14` actuator lock re-apply, audio matrix/decoders, shared-bus topology, and Expose / Thermo-Switch subentries) are hidden automatically on OpenZigBee gateways.

---

## 📡 Zero-RF `.storage` Boot, Mesh Discovery & Unicast Polling

Because 2.4 GHz OpenZigBee scans and product queries traverse a `19200 8N1` serial link and a low-bandwidth RF mesh, MyHOME separates instant startup hydration from background discovery:

1. **Zero-RF `.storage` Boot**:
   - Discovered nodes, endpoints, `DEV_ID` device types, human-readable models, and reachability are cached in Home Assistant's `.storage` under `myhome.zigbee_inventory.<eui64>`.
   - On every restart, MyHOME seeds all previously discovered `WHO = 1` lights and `WHO = 2` covers directly from `.storage` with **zero RF frames** sent on the ZigBee mesh.
2. **Yield-Aware Background Mesh Scan**:
   - After the serial handshake finishes, a lowest-priority background scan refreshes the mesh while continuously yielding whenever Tier-0 interactive commands (light switches, dimmer adjustments, shutter moves) are queued:
     1. Sends `*13*65*##` (network scan) and waits for the `Dimension 67` product count (falling back to `*#13**67##` if needed).
     2. Restores OpenWebNet Supervisor mode (`*13*66*##`).
     3. Queries each product slot `0..N-1` with `*#13**66*<p>##` (using `*` before `<p>` to match USB dongle firmware parsing) to learn each node's unit addresses, `DEV_ID`, model name, and reachability.
     4. Polls each reachable actuator endpoint individually via unicast status requests (`*#1*<ADDR><UNIT>#9##` for `WHO = 1` lights, `*#2*<ADDR><UNIT>#9##` for `WHO = 2` covers).
   - Non-actuator battery controls and switches (`who = None`) are identified by their `DEV_ID` so they never spawn phantom light or cover entities; if an entity was auto-discovered before `Dimension 66` completed, it is automatically pruned once identified as a control.
3. **Live Reachability, Missing-Echo Watchdog & Device Removal**:
   - Live RF frames and `WHO = 13`, `WHAT = 33` join announcements mark a node reachable and passively query `Dimension 66` for newly seen nodes; `WHAT = 34` leave frames and unreachable `Dimension 66` replies mark the node unreachable.
   - After any unicast `WHO = 1` or `WHO = 2` command, a `4.5 s` missing-echo watchdog verifies node reachability via `Dimension 66` and polls the endpoint if no echo arrived.
   - Deleting a ZigBee device from Home Assistant removes it from `.storage` (`async_forget_product`) so retired nodes stay removed unless they transmit live RF traffic again.
4. **On-Demand Mesh Scan (`myhome.sweep_bus`)**:
   - Calling [`myhome.sweep_bus`](services.md#6-myhomesweep_bus) on an OpenZigBee gateway runs a full yield-aware mesh scan (`*13*65*##` → `*#13**66*<p>##` → unicast `WHO = 1 / 2` status polls) plus read-only coordinator diagnostic probes (`*#13**16##`, `*#13**17##`, `*#13**26##`, `*#13**71##`, `*#13**73#0##`).

---

## 🏷️ `#9` OpenZigBee Addressing & Supported Subsystems

### OpenZigBee `#9` Address Grammar

OpenZigBee frames identify wireless endpoints with a trailing `#9` suffix (strictly scoped to ZigBee gateways so wired SCS group `#9` or heating actuator `Z#N` addresses never collide):

| Scope | Format | Example | Meaning |
| :--- | :--- | :--- | :--- |
| **Unicast Endpoint** | `<ADDR><UNIT>#9` | `701234501#9` | Node ID (`1–10` decimal digits, 32-bit unsigned range `1`–`4294967295`) + 2-digit unit (`01`, `02`, …; `00` addresses the node itself) + `#9` |
| **ZigBee Group** | `#<G>#9` | `#10#9` | ZigBee group `G` (`1`–`65535`) |
| **ZigBee Broadcast** | `0#9` / `0#<UNIT>#9` | `0#9`, `0#01#9` | All units on the PAN, or unit `<UNIT>` across all nodes |

### Supported Subsystems (`WHO = 1, 2, 13`)

#### `WHO = 1` — Lights, Dimmers & Motion Sensors

- **On/Off Switch Actuators** (`DEV_ID` `256` On/Off Switch, `261` SCS On/Off Switch, `264` Waterproof 1-Gang Switch, `275` Auxiliary On/Off 1-Gang Switch): Discovered as `light` entities (`turn_on` / `turn_off`).
- **Dimmer Actuators** (`DEV_ID` `258` Dimmer Switch, `263` SCS Dimmer Switch, `265` Automatic Dimmer Switch): Automatically promoted to brightness control once `Dimension 66` identifies the `DEV_ID`. OpenZigBee dimmers use coarse `WHAT = 2..10` brightness levels (`5, 10, 20, 30, 40, 50, 60, 75, 100 %`; status `WHAT = 1` maps to `1 %`), with a `0.9 s` debounce for physical `+` / `-` button taps.
- **Combo Switch + Motion Actuators** (`DEV_ID` `259` Switch Motion Detector, `269` Switch Motion Detector II): Own a built-in `WHO = 1` relay load alongside a motion sensor (`ownkb:claim:c001899` / `c001919`), exposing **both** a controllable `light` entity (`turn_on` / `turn_off`) **and** a `binary_sensor` motion entity (`WHO = 1`, `WHAT = 32` occupancy keepalives refresh motion occupancy).
- **Pure Motion Sensors** (`DEV_ID` `268` Motion Detector, `270` Motion Detector II): Sensor-only (`who = None`), exposed strictly as `binary_sensor` motion entities. `WHO = 1`, `WHAT = 32` occupancy keepalives keep occupancy active without creating phantom `light` entities.

#### `WHO = 2` — Shutters & Multi-Unit Cover Devices

- **Shutter Actuators** (`DEV_ID` `513` Shutter Switch, `515` SCS Shutter Switch): Discovered as `cover` entities with a widened `4.0 s` command-echo window (`ZIGBEE_ECHO_WINDOW = 4.0`) tuned for `19200 8N1` serial + 2.4 GHz ZigBee RF latency (observed up to `~2.4 s` on live hardware).
- **Multi-Unit Grouping & Calibration Deep-Links**: All endpoints belonging to the same physical ZigBee node `<ADDR>` share a single Home Assistant device (`<eui64>-zigbee-<ADDR>`). A single-unit timed shutter deep-links from its device page directly to that cover's **Calibration** screen in the [MyHOME administration panel](../sidepanel.md); a multi-unit cover device with multiple timed shutters deep-links to the gateway's **Calibration** tab (`homeassistant://myhome?entry_id=<entry_id>&tab=calibration`).

#### `WHO = 13` — Coordinator Info & Diagnostics

- Handles serial handshake (`*13*60*##`), firmware (`*#13**16##`), IEEE EUI-64 (`*#13**12##`), mesh scan (`*13*65*##`), supervisor mode (`*13*66*##`), product count (`*#13**67##`), product inventory (`*#13**66*<p>##`), and node join/leave events (`WHAT = 33 / 34`).
- **Gateway Diagnostic Sensors**: Exposes **`Connected since`** (enabled by default) and **`Event connections`** (disabled by default) session diagnostic sensors on the coordinator device with zero extra serial or RF frames (see [Gateway Diagnostic Sensors](gateways.md#gateway-diagnostic-sensors)).
- **Download diagnostics** includes a redacted `zigbee_inventory` section (product count, reachable/unreachable totals, `last_scan_at`, and per-node `dev_id`, model, and unit counts) with the gateway EUI-64, local serial port paths, and remote serial bridge URIs (`socket://`, `rfc2217://`, `tcp://`, `esphome://`) scrubbed automatically.

---

## 🔘 Wireless Toggle Switches (`myhome_zigbee_light_event`, `WHAT = 32`)

Battery-powered wireless ZigBee toggle controls (`DEV_ID` `266` Toggle Control, `267` SCS Toggle Control, `271` Auxiliary Toggle Control, `272` SCS Auxiliary Toggle Control) transmit `WHO = 1`, `WHAT = 32` toggle frames (`*1*32*<ADDR><UNIT>#9##`). Instead of spawning phantom `light` entities, MyHOME fires a Home Assistant bus event named `myhome_zigbee_light_event`:

| Event Field | Example | Description |
| :--- | :--- | :--- |
| `message` | `"*1*32*701234501#9##"` | Raw OpenWebNet frame received from the ZigBee mesh |
| `where` | `"701234501#9"` | OpenZigBee `<ADDR><UNIT>#9` address of the wireless toggle switch |
| `event` | `"toggle"` | Toggle action emitted on `WHAT = 32` |
| `gateway_mac` | `"00:03:50:00:00:00:00:01"` | Normalized IEEE EUI-64 identifier of the receiving OpenZigBee gateway |
| `entry_id` | `"01J..."` | Home Assistant Config Entry ID of the gateway (present when attached to a config entry) |

### Example Automation

```yaml
alias: "Toggle Living Room Lamp from ZigBee Wireless Switch"
triggers:
  - trigger: event
    event_type: myhome_zigbee_light_event
    event_data:
      where: "701234501#9"
      event: "toggle"
actions:
  - action: light.toggle
    target:
      entity_id: light.living_room_lamp
```

---

## ⏱️ Timed-ON Presets (`WHAT = 11..18`) & Protocol Limits

### Fixed Timed-ON Presets Only (No Variable `Dimension 2`)

OpenZigBee lighting (`WHO = 1`) implements **only the 8 fixed timed-ON `WHAT` presets** (`ownkb:claim:c001487`). Variable SCS `Dimension 2` timers (`*#1*WHERE*#2*H*M*S##`) are **not supported** on OpenZigBee:

| Duration | `WHAT` Code | Frame Sent |
| :---: | :---: | :--- |
| `0.5 s` | `18` | `*1*18*<ADDR><UNIT>#9##` |
| `30 s` | `17` | `*1*17*<ADDR><UNIT>#9##` |
| `1 min` (`60 s`) | `11` | `*1*11*<ADDR><UNIT>#9##` |
| `2 min` (`120 s`) | `12` | `*1*12*<ADDR><UNIT>#9##` |
| `3 min` (`180 s`) | `13` | `*1*13*<ADDR><UNIT>#9##` |
| `4 min` (`240 s`) | `14` | `*1*14*<ADDR><UNIT>#9##` |
| `5 min` (`300 s`) | `15` | `*1*15*<ADDR><UNIT>#9##` |
| `15 min` (`900 s`) | `16` | `*1*16*<ADDR><UNIT>#9##` |

Calling [`myhome.turn_on_timed`](services.md#2-myhometurn_on_timed) with any duration that matches one of the 8 presets sends the corresponding `*1*<WHAT>*<ADDR><UNIT>#9##` frame; passing any other duration (such as `90 s` or `10 min`) raises a `ServiceValidationError` (`zigbee_timed_dim2_unsupported`):

```yaml
action: myhome.turn_on_timed
target:
  entity_id: light.hallway_zigbee
data:
  duration: 120   # Fixed preset WHAT=12 (2 min); arbitrary durations raise an error
```

### SCS Features Not Present on OpenZigBee

- **No `WHO = 14` Actuator Locks**: OpenZigBee actuators do not support SCS `WHO = 14` lock/unlock frames. Lock and Unlock `button` entities are omitted (and pruned if stale), and **Re-apply Actuator Locks on Reconnect** is hidden from gateway options.
- **No `WHO = 13` Real-Time Clock (RTC)**: BTicino `3578` / Legrand `088328` coordinators have no internal RTC and do not implement SCS/TCP `WHO = 13` clock dimensions (`0`, `1`, `22`; `ownkb:claim:c001851`). Calling [`myhome.sync_time`](services.md#3-myhomesync_time) automatically skips OpenZigBee gateways without queueing frames or raising errors, and no unconfigured-timezone Repair Issue is raised.

---

## 🔍 Troubleshooting & Contributing Live ZigBee Traces

### Common Errors & Fixes

| Symptom / Error | Likely Cause | Resolution |
| :--- | :--- | :--- |
| **`port_busy`** during setup or reconfigure | Another process or integration holds an exclusive lock on the serial device | Stop openHAB, Zigbee2MQTT, serial consoles, or duplicate entries using the dongle and retry. |
| **`no_zigbee_interface`** during setup | Wrong serial port, unsupported baudrate/bridge settings, or non-OpenZigBee USB device (`*13*60*##` / `*#13**12##` failed) | Confirm the bridge is set to `19200 8N1` raw serial, verify the `/dev/serial/by-id/...` path, and replug the dongle if wedged. |
| **`different_device`** during Reconfigure | The selected serial port answered with a different IEEE EUI-64 than the existing gateway entry | Select the original coordinator's port, or add the second dongle as a new MyHOME integration entry. |
| **Commands work, but physical wall presses do not update Home Assistant** | A second OpenWebNet bridge claimed `*13*66*##` Supervisor mode on the same ZigBee mesh | Stop all other OpenWebNet bridges on the PAN, then reload the gateway or run [`myhome.sweep_bus`](services.md#6-myhomesweep_bus) to re-assert `*13*66*##`. |
| **A node stays `unavailable`** | Mains power cut, RF out of range, or the node left the PAN (`WHAT = 34`) | Restore power / RF link, operate the switch once, or run [`myhome.sweep_bus`](services.md#6-myhomesweep_bus) to re-probe `Dimension 66` reachability. |

### Contributing Live ZigBee Traces (`#233` & `#466`)

Live community traces from real BTicino `3578` / Legrand `088328` plants directly improve device-type coverage, dimming curves, motion sensors, and multi-unit shutter handling:

1. Open the in-band [Lovelace Bus Monitor Card](bus_monitor.md), click **🧹 Sweep Bus** (or **🔴 Start Trace** while operating your ZigBee switches, dimmers, shutters, and motion sensors), and click **💾 Export Trace** / **Export Sweep**.
2. For multi-hour or overnight captures (especially intermittent RF drops or rapid dimmer bursts), use the [Lossless Background Bus Trace Recorder (`myhome_traces/`)](bus_monitor.md#lossless-background-bus-trace-recorder-myhome_traces) with `redact: true` (the default).
3. Download sanitized gateway diagnostics (**Settings → Devices & Services → MyHOME → ⋮ → Download diagnostics** — your IEEE EUI-64, local serial port paths, and remote serial bridge URIs such as `socket://`, `rfc2217://`, `tcp://`, and `esphome://` are redacted automatically).
4. Attach the trace and diagnostics to the OpenZigBee tracking issue ([#233](https://github.com/OpenWebNet-HA/MyHOME/issues/233)) or the hardware trace registry ([#466](https://github.com/OpenWebNet-HA/MyHOME/issues/466)).

---

## 📚 Related Guides

- [Gateways & Connection Architecture](gateways.md)
- [Hardware Compatibility Matrix](../getting-started/hardware-compatibility.md)
- [Lovelace Bus Monitor & Lossless Trace Recorder](bus_monitor.md)
- [Lights & Dimmers (`WHO = 1`)](lights.md)
- [Covers & Shutters (`WHO = 2`)](covers.md)
- [Known Limitations](known_limitations.md)
