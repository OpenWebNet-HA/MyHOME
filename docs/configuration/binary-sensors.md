# Binary Sensors & Contacts (WHO = 25, WHO = 1, WHO = 9, WHO = 4, WHO = 18)

The **MyHOME** integration provides monitoring for dry contact interfaces, PIR motion sensors, security auxiliary contacts, zone-0 thermoregulation circulation pump actuators, and energy load-control actuators across OpenWebNet **WHO = 25**, **WHO = 1**, **WHO = 9**, **WHO = 4**, and **WHO = 18**.

`WHO = 25` dry contacts (`3xxx`), `WHO = 1` motion detectors, and `WHO = 18` load-control actuators (`71#0`..`763#0`) are **automatically discovered from SCS bus traffic** (`WHO = 1` motion sensors can also be declared upfront or given a per-entity timeout override via the UI subentry flow or `/config/myhome.yaml`), whereas `WHO = 9` auxiliary channels (`WHERE = 0..9`) require declaration in `/config/myhome.yaml` and `WHO = 4` zone-0 circulation pumps (`WHERE = 0#1`..`0#9`) are configured via the UI subentry flow or `/config/myhome.yaml`. Device presentation (such as choosing between a door sensor, window contact, or motion detector) can be configured directly in Home Assistant's UI settings.

---

## 🚀 Supported Binary Sensor Types

### 1. Dry Contact Interfaces (WHO = 25)
* **Hardware**: BTicino `3477` / `F428` / `3480` contact interfaces, magnetic reed switches, mechanical window switches, technical alarm contacts.
* **Addresses**: `WHERE = 31` through `3201` (or `3<A><PL>` alarm/IR contacts).
* **Auto-Discovery**: Automatically discovered from SCS bus events and registered `3xxx` startup sweeps (`*#25*3xxx##`).
* **Address spelling**: an F455 (firmware 1.0.76) writes contacts 1 and 2 as `301` / `302` where an F461 (firmware 2.0.11) on the same bus and the WHO 25 specification write `31` / `32`; captures of an F454, an MH200N and an MH202 carry the short form, and the other gateway models have no capture of these contacts. `30N` is read as `3N`: new contacts are created as `31`, and a contact an F455 registered earlier as `301` keeps its entity and follows both spellings. On a shared bus a standby F455 therefore updates the primary's contact during a failover, and a follower's `301` that duplicates the primary's `31` is pruned at startup like any other duplicate. The status request is always written with the short spelling (`*#25*31##`), because the F461 answered the padded one with NACK while the F455 relays the short one.

### 2. Motion / PIR Sensors (WHO = 1 — Auto-Discovered, UI Subentry, or `myhome.yaml`)
* **Hardware**: BTicino `HS4659` / `HC4659` / `HD4659` / `L4659N` / `N4659N` / `NT4659N` / `AM5659` / `K4659` (`OWN-DEV-0016`), `BMSE1001`, Legrand `048822` / `067225` / `067226` / `078485`, or standard SCS ceiling/wall motion sensors.
* **Auto-Discovery**: Automatically discovered when movement broadcasts an event frame on `WHO = 1` (`*1*34*WHERE##` / `*1*39*WHERE##`).
* **Standalone Motion Sensors on Dedicated Unused Addresses (#1158)**: A PIR sensor such as a BTicino `HS4659` / `HC/HS/HD4659` / `L/N/NT4659N` configured in MyHOME_Suite as a *local presence sensor* (*Sensore di presenza locale* / *Stand alone presence sensor*) can be pointed point-to-point to an unused `WHO = 1` address where no light actuator exists (for example `A=10, PL=15` → `WHERE = 1015`) so it acts purely as a Home Assistant motion trigger. You can declare it upfront (or attach a custom timeout override to an already bus-discovered `WHO = 1` motion sensor) in two ways:
  * **UI Configuration (Recommended)**: Navigate to **Settings → Devices & Services → MyHOME**, select your IP SCS gateway entry (**Add motion sensor (WHO 1)** is available on IP SCS gateways, not OpenZigBee USB serial sticks), and click **Add motion sensor (WHO 1)**. Enter the `WHERE` address (e.g. `1015`, or `1015#4#02` behind an F422 bus interface), an optional friendly `name`, an optional `timeout` override in seconds (`5–3600`; leave blank for automatic device/fallback timing), and optional `inverted` polarity. Use **Reconfigure** on the subentry at any time to adjust or clear `timeout`. Entities are registered directly on the parent gateway entry (grouped under the sensor's WHO 1 device alongside any companion illuminance sensor), and adding a subentry for an address that was already auto-discovered from the bus attaches the configuration to the existing entity without duplicating it.
  * **YAML Configuration (`/config/myhome.yaml`)**: Declare the sensor under `binary_sensor:` (`class: motion` is optional and defaulted automatically when `who: "1"`):

```yaml
# /config/myhome.yaml
binary_sensor:
  hallway_presence:
    who: "1"
    where: "1015"
    name: Hallway Presence
    class: motion
    timeout: 60      # Optional: 5–3600 s override (wins over Dim 7 and fallback timers)
    inverted: false  # Optional: default false
```

* **Occupancy Clearing & Timeout Precedence**:
  * **Explicit `timeout` override (`5–3600` s)**: When set via the UI subentry or `myhome.yaml`, the configured `timeout` always wins over the device's `DIMENSION 7` value (`+3 s`), over the 10-minute `WHAT = 39` safety timeout, and over the 5-minute (`303 s`) default fallback — serving as a deterministic safety net if an end-of-movement frame is missed. When the detector reports `DIMENSION 7` while an explicit override is active, its raw hardware delay (in seconds) is exposed as the diagnostic `Device timeout` state attribute alongside the active `Timeout` override. If the gateway emits `WHAT = 39` (`*1*39*WHERE##`), the sensor still clears immediately without waiting for the override timer.
  * **Stand-alone mode (`WHAT = 39`, no override)**: Detectors that emit end-of-movement (`*1*39*WHERE##`, #777) clear immediately on `WHAT = 39` and use a 10-minute safety fallback during continuous occupancy so multi-minute gaps between `WHAT = 34` frames do not drop the state early.
  * **Scenarios mode (no `WHAT = 39`, no override)**: Detectors configured in Scenarios mode (such as the BTicino `K4659` Object `128`/`165`, #941) repeat `*1*34*WHERE##` once per configured `DIMENSION 7` time delay and go silent when movement stops; they clear via an exact timer at `DIMENSION 7 + 3 s` (default `303 s` before `DIMENSION 7` is reported) and adapt automatically if a longer repeat cycle is observed.
* **Discovery Exclusion & `WHERE = 0` / `00` Replies on Unused Addresses**:
  * Once a `WHO = 1` address is configured as a motion sensor (via the UI subentry or `myhome.yaml`), light discovery never proposes that address as a new `light` entity (unless a `light:` entry is also explicitly declared at the same address in `myhome.yaml`, preserving shared-address light + detector setups #777).
  * Stand-alone PIR sensors on an address with no actuator answer point-to-point `DIMENSION 5` (PIR sensitivity), `DIMENSION 6` (illuminance), and `DIMENSION 7` (motion timeout) queries on the event session with an anonymous `WHERE = 0` or `WHERE = 00` address (or `00#4#<IF>` behind an F422 interface; `MH202` strips `#4#<IF>` and emits bare `WHERE = 0`), while the gateway returns an expected `NACK` (`*#*0##`) on the command session (or an immediate `ACK` on `L4686SDK`, `MH201`, and `MH202` before the ~140–170 ms event-session reply arrives). MyHOME attributes those anonymous replies back to the queried sensor, never treats them as general or area light on/off events, and handles the expected `NACK` at debug level without retries or error logs.
* **Gateway & Hardware Caveats**:
  * Legacy gateways `F453` and `F453AV` emit `WHAT = 34` (movement detected) without `WHAT = 39` (end of movement), making an explicit `timeout` override especially useful on those gateways.
  * `MH200` emits `WHAT = 32` instead of `WHAT = 34` / `39` (not routed as a wired SCS motion trigger) and drops outbound `DIMENSION 6` and `DIMENSION 7` queries while shifting outbound `DIMENSION 5`; `F450` and `H4684` emit no OpenWebNet presence frames and drop `DIMENSION 5`, `DIMENSION 6`, and `DIMENSION 7` queries.
  * An `HS4659` (`OWN-DEV-0016`) configured specifically as a *local presence sensor* (Object `119`, without daylight sensing) reports `0 lx` for `DIMENSION 6` (`*#1*0*6*0##`), creating a companion `0 lx` illuminance `sensor` entity. When using Object `119` on an unused address, disable that auto-created `0 lx` illuminance entity in Home Assistant to avoid periodic 5-minute `DIMENSION 6` empty-address `NACK` polls (`~2 s` on single-worker gateways like `MyHomeServer1`). If you also need live lux readings from the same sensor, configure it as a *Stand-alone daylight and presence sensor* (Object `168`) or *Scenarios daylight and presence sensor* (Object `128`); see [Sensors & Energy → Illuminance Lux Sensors](sensors.md#illuminance-lux-sensors-who-1).
* **Address**: A `WHO = 1` point address (`APL`, or `APL#4#<IF>` behind an F422 bus interface); an area-0 point with PL `1..9` is spelled in two digits (`04`), so `where: "0004"` in `myhome.yaml` is resolved to `04` and a `…-1-0004-motion` entity is moved to `…-1-04-motion` at startup (#147). Broadcast addresses (`0` / `00`) are rejected.

### 3. Auxiliary Alarm Channels (WHO = 9 — Requires `myhome.yaml`)
* **Hardware**: Auxiliary channels (`AUX 0`–`AUX 9`), technical transmitters (water leak, methane gas), or peripheral contacts linked to the burglar alarm central unit.
* **Addresses**: `WHERE = 0` through `9`.
* **Configuration**: `WHO = 9` frames do **not** auto-discover entities from bus traffic (`WHO = 13` also never dynamically discovers entities). Declare auxiliary channels under `binary_sensor:` in `/config/myhome.yaml`:

```yaml
# /config/myhome.yaml
binary_sensor:
  aux_water_leak:
    who: "9"
    where: "1"
    name: Utility Water Leak
    class: moisture
```

### 4. Zone-0 Circulation Pump Actuators (WHO = 4 — UI Subentry or `myhome.yaml`)
* **Hardware**: BTicino `F430/2` (`OWN-DEV-0147`, which supports physical zone `00` circulation-pump configuration with interlocking excluded) or `F430/4` (`OWN-DEV-0148`) thermoregulation actuators configured on zone `0` (`0#1`..`0#9`) as central circulation pumps or boiler enable relays requested by zone thermostats via `WHAT 4001` / `4002`. *(Note per OpenWebNet Encyclopedia `OWN-DEV-0148` / `ST-00000903-EN`: `F430/4` physical `ZA=0, ZB=0` zone-`00` configurators are prohibited in the technical sheet; MyHOME_Suite software configuration is separate from physical configurator setup.)*
* **Addresses**: `WHERE = 0#1` through `0#9` (optionally behind an F422 bus interface: `0#1#4#01`).
* **Configuration**: Add via **Settings → Devices & Services → MyHOME → Add thermo actuator / pump / towel-warmer (WHO 4)** with `WHERE = 0#1` and blank trigger commands (creates a read-only `binary_sensor` with `device_class: running`, live Dimension 20 state, and `requesting_zones` attribute), or declare under `binary_sensor:` in `/config/myhome.yaml`:

```yaml
# /config/myhome.yaml
binary_sensor:
  heating_pump:
    who: "4"
    where: "0#1"
    name: Heating Pump
    class: running
```

### 5. Load-Control Actuators (WHO = 18)
* **Hardware**: BTicino `F522` and `F523` actuators managed by an `F521` load-control central unit in the *Energy Management / Load Control* system.
* **Addresses**: `WHERE = 71#0` through `763#0` (`N = 1..63`, firmware-enforced ceiling; independent from the actuator's WHO 1 lighting `A`/`PL` address).
* **Auto-Discovery & Companion Controls**: Automatically discovered whenever an actuator emits a `Dimension 71` status frame (`*#18*7N#0*71*<disabled>*<forcing>*<threshold>*<protection>*<phase>*<advanced>##`) or replies to `myhome.sweep_bus` (which probes `71#0`..`79#0`, on an `F455` or another [slow gateway](services.md#energy-devices-who-18) only with `force: true`; higher actuator IDs `710#0`..`763#0` discover passively on their first `Dimension 71` bus frame or poll at startup when declared in `myhome.yaml`). Creates:
  * A `binary_sensor` (`Load disconnected`, default `device_class: problem`) where `on` (`Problem`) means the load was disconnected/shed by the load-control unit and `off` (`OK`) means enabled, with `forced`, `below_threshold`, `protection`, `local_phase`, `advanced`, `advanced_mode`, and `where` state attributes (neither `below_threshold` nor `protection` represents the `F521` central unit's apartment-wide contractual limit: `below_threshold` is a per-actuator local current-sensor flag — exposed as a boolean only on `advanced: true` current-sensing `F522` actuators and as `null` on non-sensing `basic` actuators such as `F523` and `*4672N`, which report `advanced: false` and leave the threshold bit unpopulated at `0` — while `protection` reports the per-actuator `Dimension 71` load-protection status bit, distinct from an `F522`'s optional `3523` external toroid for residual-current diagnostic measurement on `Dimension 73`, which is not a protective breaker).
  * Three companion `button` entities on the same WHO 18 device (grouped automatically with any `F522` power/energy sensors on the same `7N#0` address): **Enable** (`*18*71*7N#0##`), **Force** (`*18*73*7N#0##`, device default forcing duration), and **End force** (`*18*74*7N#0##`). Omitted on gateways that do not support WHO 18 actuator commands (`F450`, `F453`, `H4684`, `MH200`).

> [!IMPORTANT]
> Pressing **Force** (`*18*73*7N#0##`) immediately overrides active `F521` load shedding for the actuator's configured default forcing window (typically 4 hours on `F522`/`F523`) without a secondary confirmation dialog. Use **End force** (`*18*74*7N#0##`) to return the actuator to normal `F521` priority management early.
* **Optional YAML Declaration**: You can also declare an actuator upfront under `binary_sensor:` in `/config/myhome.yaml` (e.g. with a custom name) so it is polled at startup (`*#18*72#0*71##`) before any load shedding occurs:

```yaml
# /config/myhome.yaml
binary_sensor:
  oven_load_control:
    who: "18"
    where: "72#0"
    name: Oven Load Control
```

---

## 🚪 Selecting Device Classes in the UI ("Show As")

In legacy versions, specifying whether a contact was a door, garage door, or window required manual YAML `class:` keys. In v2, this is configured directly in Home Assistant's UI:

1. Navigate to **Settings → Devices & Services → Entities**.
2. Select your binary sensor (e.g. `binary_sensor.garage_entry_door`).
3. Click the **Settings (gear)** icon.
4. Under **Show As**, select the appropriate device class:
    - **Door**: Entry doors, interior doors.
    - **Window**: Opening windows, skylights.
    - **Garage Door**: Motorized or monitored garage gates.
    - **Motion**: PIR motion and occupancy detectors.
    - **Moisture**: Water leak detectors.
    - **Gas / Smoke**: Technical safety sensors.
    - **Lock / Tamper**: Anti-tampering switches on enclosures.
5. Click **Update**. Home Assistant immediately applies appropriate dynamic icons (e.g. open/closed doors, motion waves) and integrates the sensor into Area security summaries.

---

## 🔁 Inverting Normally-Closed Contacts in the UI ("Invert state")

Third-party wired motion sensors, alarm reed switches, and twilight switches connected to a dry contact interface (`F428` / `3477` / `3480` / `F482`, **WHO = 25**) or auxiliary channel (**WHO = 9**) frequently use **normally-closed (NC)** contacts: the loop stays closed (`WHAT = 31`, `on`) at rest and opens (`WHAT = 32`, `off`) on detection or tamper.

Every WHO = 25 dry contact and WHO = 9 auxiliary device exposes a per-device **Invert state** toggle under **Configuration** (`EntityCategory.CONFIG`), with no `myhome.yaml` needed:

1. Navigate to **Settings → Devices & Services → MyHOME → Devices** and open your dry contact or auxiliary device.
2. Under **Configuration**, toggle **Invert state** on.
3. The binary sensor flips its live state immediately (without reloading the gateway or polling the SCS bus) and persists the setting in Home Assistant's config entry options across restarts.

> [!TIP]
> If an existing `myhome.yaml` entry specifies `inverted: true`, **Invert state** starts enabled automatically, and toggling it off or on from the UI takes precedence over `myhome.yaml`.

---

## 🔄 Legacy YAML Note

> [!NOTE]
> `WHO = 25` dry contacts, `WHO = 1` motion sensors, and `WHO = 18` load-control actuators (`Dimension 71`) are discovered dynamically from the SCS bus (`WHO = 1` motion sensors can also be added or configured with a custom timeout override via the **Add motion sensor (WHO 1)** UI subentry flow or under `binary_sensor:` in `/config/myhome.yaml`), `WHO = 9` auxiliary channels are declared under `binary_sensor:` in `/config/myhome.yaml` (and cached into the gateway's config entry options on startup), and `WHO = 4` zone-0 circulation pumps (`0#1`..`0#9`) are added via the UI subentry flow or under `binary_sensor:` in `/config/myhome.yaml`. For migrating pre-v0.9 `configuration.yaml` files, see the [Legacy YAML Migration Guide](../migration/legacy-yaml.md).