# Sensors & Energy (WHO = 18, WHO = 4, WHO = 1)

The **MyHOME** integration provides monitoring for electrical energy meters, ambient temperature probes, and light sensors across OpenWebNet **WHO = 18**, **WHO = 4**, and **WHO = 1**.

In v2, setup and management are **100% UI-first**: sensors are automatically discovered from bus telemetry without manual YAML configuration files.

---

## ⚡ Power & Energy Meters (WHO = 18)

The integration natively interfaces with Legrand / BTicino DIN power management actuators:

* **BTicino F520**: Single-phase power and energy meter (`WHERE = 51` through `5255`).
* **BTicino F522 / F523**: Energy and load-control actuators (`WHERE = 71#0` through `763#0` on real gateway firmware; normalized to `71`..`763` as device IDs).

### Auto-Discovered Entities
When an energy meter or load-control actuator is detected on the SCS bus, the integration creates entities only for the measurements and statuses the device actually reports:

1. **Instantaneous Power Sensor** (`device_class: power`): Real-time active power consumption in Watts (**W**).
2. **Total Energy Counter** (`device_class: energy`, `state_class: total_increasing`): Cumulative electrical energy consumption in Watt-hours (**Wh**).
3. **Periodic Energy Counters**: Daily and monthly energy sub-counters (created disabled by default in the entity registry; enable them in Home Assistant if needed).
4. **Load-Control Status & Commands (`F522` / `F523`, `Dimension 71`)**: When an actuator reports `Dimension 71` (`*#18*7N#0*71*...##`), the integration creates a `binary_sensor` (`Load disconnected`, `device_class: problem`, exposing `forced`, `below_threshold` — boolean on `advanced` current-sensing `F522` units and `null` on non-sensing `basic` `F523` units — `protection`, `local_phase`, `advanced`, `advanced_mode`, and `where` attributes) alongside **Enable** (`*18*71*7N#0##`), **Force** (`*18*73*7N#0##`), and **End force** (`*18*74*7N#0##`) `button` entities on the WHO 18 device (grouping automatically with any `F522` power/energy sensors on the same `7N#0` address, while leaving independent WHO 1 `light` entities untouched). See [Binary Sensors & Contacts](binary-sensors.md#5-load-control-actuators-who-18).

### Home Assistant Energy Dashboard Integration
Because energy entities implement standard `state_class: total_increasing` and `device_class: energy`:

1. Navigate to **Settings → Dashboards → Energy**.
2. Under **Electricity Grid → Add Consumption**, select your discovered MyHOME total energy sensor (e.g. `sensor.total_power_energy`).
3. Home Assistant automatically generates hourly, daily, and monthly solar/grid tracking graphs.

### Live High-Frequency Power Streaming
To instruct a power meter to stream high-frequency instantaneous power updates (`Dimension 113`) to Home Assistant, call `myhome.start_sending_instant_power` targeting the power sensor entity (optional `duration`: `1–255` minutes, default `65`), and call `myhome.stop_sending_instant_power` to stop streaming early:

```yaml
action: myhome.start_sending_instant_power
target:
  entity_id: sensor.general_power
data:
  duration: 65   # Optional: 1–255 minutes (default: 65)
```

```yaml
action: myhome.stop_sending_instant_power
target:
  entity_id: sensor.general_power
```

> [!TIP]
> **Projecting Smart Meters or Solar Inverters onto the SCS Bus**:
> To publish non-MyHOME power and energy measurements (such as Shelly EM, SolarEdge, Enphase, or utility smart meters) onto SCS meter addresses for display on wall touchscreens, see the [Expose to Bus Guide](expose.md).

---

## 🌡️ Temperature, Humidity & 0–10 V Proportional Actuator Output Sensors (WHO = 4)

Temperature, humidity, and actuator-level telemetry on `WHO = 4` are exposed as standard `sensor` entities:

* **Standalone & Secondary Probes (`WHERE ≥ 100`, i.e. `0101`–`0999` / `101`–`899`, or `Dimension 15`)**: Auto-discovered passively from SCS bus traffic (including battery-powered wireless probes such as BTicino `3455` behind `L4577` radio interfaces, and outdoor/slave probes `3475`/`3476`). To prevent a single bit-flipped zone frame on the 2-wire SCS bus (for example zone `1` corrupted to `129`) from registering a permanent phantom probe sensor, an unconfigured bus probe is created only on its **second independent reading** — either a distinct frame/value or a repeated reading received at least `5 s` later and within `1 h` (`3600 s`) — with **zero active polling** (`#308`, `#938`; real probes push periodically on their own and NACK explicit status requests). Probes configured in `/config/myhome.yaml` or already present in the Home Assistant entity registry are created immediately at startup.
* **Climate Zone Companion Temperature Sensors (`WHERE = 1..99`)**: Every confirmed non-central `WHO = 4` climate zone automatically exposes an enabled, strictly passive (`should_poll = False`) `sensor.<zone>_temperature` entity (`device_class: temperature`, `state_class: measurement`, native unit `°C`, `RestoreSensor` native-unit preservation) attached to the same Home Assistant device as its `climate` entity — unlocking Home Assistant Long-Term Statistics without adding any bus polling. The 4695’s built-in probe appears on the unified `#0#N` device and keeps zone `N`’s temperature entity ID and history, including behind an F422 interface. It has no humidity companion. The 99-zone central unit (`#0`), probe-less thermo switches, exposed virtual probes, ignored addresses, and unconfirmed zones are excluded. Existing `sensor:` entries for zones `1..99` in `/config/myhome.yaml` continue to take precedence without duplicates; removing a legacy `where: "<Z>"` YAML temperature entry seamlessly transfers the same `{mac}-4-<Z>-temperature` entity ID and its Long-Term Statistics history to the passive companion sensor.
* **Climate Zone Companion Humidity Sensors (`Dimension 60`)**: Dynamically created as an enabled, passive (`should_poll = False`) `sensor.<zone>_humidity` entity (`device_class: humidity`, `state_class: measurement`, unit `%`) on the zone's Home Assistant device only when the zone reports `Dimension 60` humidity (`*#4*<WHERE>*60*<HH>##`), restores prior humidity state, or declares `humidity: true` in `myhome.yaml`.
* **0–10 V Proportional Actuator Output Level (`*#4*Z#N*20*100..200##`, `1 <= Z <= 99`, `1 <= N <= 9`)**: Whenever an explicit zone actuator address `Z#N` (`1 <= Z <= 99`, `1 <= N <= 9`) reports a proportional 0–10 V output code (`Dimension 20` values `100..200` → `0..100 %`, e.g. Sabiana 0–10 V fan coils or modulating valves), the integration automatically creates an enabled `sensor` entity (`MyHOMEActuatorOutputSensor` — `Actuator <N> output level`, unit `%`, `state_class: measurement`, `mdi:gauge`) attached to the same Home Assistant Device as the zone's `climate` entity — with `generate_events` disabled. Bare zone (`Z`) and `Z#0` Dimension 20 frames never create or spread output levels onto proportional sensors, and standard discrete `0..22` valve and 3-speed fan-coil actuators never spawn extra entities.
  * **Restart behaviour (`SensorEntity`, no stale state restoration)**: `MyHOMEActuatorOutputSensor` inherits directly from `SensorEntity` (not `RestoreSensor`), so its state starts `unknown` after a Home Assistant restart until the first bus report arrives rather than replaying stale values alongside the live `climate` entity.
  * **When `*#4*Z#N*20##` is polled**: Each sensor registers its `Z#N` address with `watch_zone_actuators` when added (unless routed behind a local interface `#4#IF` where `interface_zone_request_refused` is `True`), triggering polls after startup discovery completes and after every event-session reconnect. Depending on the gateway, that poll is coalesced into `*#4*0#0*20##` on `3488`, `F461`, and `MyHomeServer1`, sent as `*#4*Z#N*20##` on `F450`, `F453`, `F453AV`, `F454`, `F455`, `F459`, `MH200N`, and `MH202`, and skipped on `ACTUATOR_FORM_REQUEST_REFUSED` gateways (`H4684`, `MH200`) as well as behind `#4#IF` (`interface_zone_request_refused`). Calling `homeassistant.update_entity` (`async_update`) also sends `*#4*Z#N*20##` whenever neither `actuator_read_refused(where)` nor `interface_zone_request_refused` is `True`.

---

## ☀️ Illuminance Lux Sensors (WHO = 1)

Light intensity sensors operating on WHO 1 report ambient lux levels (`DIMENSION 6`) in both **Scenarios** and **Stand-alone** modes:

* **Entity**: `sensor.<name>_illuminance`
* **Device Class**: `illuminance` (unit: `lx`)
* **Use Case**: Drive automated curtain/blind closing when solar glare exceeds threshold, or trigger dusk lighting.
* **Scenarios-mode detectors** (e.g. BTicino `K4659` in *Scenarios daylight and presence sensor* mode, Legrand `048822`): Push unsolicited `*#1*<WHERE>*6*<LUX>##` frames automatically every few minutes and on lux changes. Background polling is suppressed for `15 min` (`900 s`) after each addressed reading so Scenarios-mode sensors generate zero periodic bus traffic.
* **Stand-alone detectors** (e.g. BTicino `K4659` in *Stand-alone daylight and presence sensor* mode, Legrand `067226`, `#1096`): Do not push unsolicited `DIMENSION 6` frames and answer point-to-point `*#1*<WHERE>*6##` queries with an anonymous `WHERE = 0` / `00` (local bus, and `MH202` even behind `#4#IF`) or `WHERE = 00#4#<IF>` (behind an F422 interface) reply on the event session ~140–170 ms after transmission — either before a ~2 s command-session NACK (`3488`, `F453`, `F453AV`, `F454`, `F455`, `F459`, `F461`, `MH200N`, `MyHomeServer1`) or shortly after an immediate command-session ACK (`L4686SDK`, `MH201`, `MH202`). On gateways that forward `DIMENSION 6` reads (excluding `F450`, `H4684`, and `MH200`, where firmware drops `*#1*<WHERE>*6##`), the integration probes `DIMENSION 6` once for each discovered or restored WHO 1 motion sensor that has no illuminance entity yet, spaces immediate-ACK status queries in the command worker pool so multi-sensor replies never collide, correlates the anonymous reply, creates `sensor.<name>_illuminance` on the same device, and refreshes it every `5 min` (`300 s`, or via `homeassistant.update_entity`). If a poll produces no event-session reading, polling pauses until reconnect, failover, or a bus report.
* **Address & F422 routing**: A WHO 1 point address, optionally behind an F422 bus interface (`where: "41"` + `interface: "02"` or `where: "41#4#02"` in `myhome.yaml`). An area-0 point with PL 1..9 is spelled in two digits (`04`), so `where: "0004"` in `myhome.yaml` is resolved to `04` and a `…-1-0004-illuminance` entity is moved to `…-1-04-illuminance` at startup (#147).

---

## 🩺 Gateway Diagnostic Sensors

Every configured MyHOME gateway device (standalone LAN, shared-bus primary/secondary/warm standby, and USB/serial OpenZigBee `3578`) automatically exposes two `EntityCategory.DIAGNOSTIC` event-session telemetry sensors directly on the gateway device (zero OpenWebNet bus frames are sent or parsed):

* **`Connected since`** (`sensor.<gateway>_connected_since`, `device_class: timestamp`, **enabled by default**): UTC timestamp of when *this* gateway's event session last connected (updated on initial connect, brief `< 60 s` reconnects, OWNd in-band reconnects, and post-outage reconnects). Follows *this* gateway's own grace-filtered availability independently of warm-standby masking, turning `unavailable` on sustained disconnects (`> 60 s`), auth refusal, or boot-time `ConfigEntryNotReady`.
* **`Event connections`** (`sensor.<gateway>_event_connections`, `state_class: total_increasing`, **disabled by default**): Monotonically increasing count of event-session connections (`1` on initial connect, incremented on every reconnect; resets on entry reload or restart). Enable in Home Assistant's Entity Registry to graph reconnect stability.

For shared-bus behavior and a ready-to-use gateway outage/recovery notification automation, see [Gateways & Connection → Gateway Diagnostic Sensors](gateways.md#gateway-diagnostic-sensors).

---

## 🔄 Legacy YAML Note

> [!NOTE]
> `WHO = 18` energy meters, `WHO = 4` standalone probes (`WHERE ≥ 100` or `Dimension 15`), passive `WHO = 4` climate zone companion temperature & dynamic humidity sensors, and `WHO = 1` illuminance sensors are discovered dynamically from the bus; explicit `sensor:` entries in `/config/myhome.yaml` remain supported for custom naming or polling standalone zone sensors without duplicating companion entities. For migrating pre-v0.9 `configuration.yaml` files, see the [Legacy YAML Migration Guide](../migration/legacy-yaml.md).