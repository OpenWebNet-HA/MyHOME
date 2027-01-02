# Gateways & Connection Architecture (`WHO = 13`)

This guide details the connection, authentication, and resilience architecture for Legrand / BTicino OpenWebNet TCP/IP SCS gateways and USB/serial OpenZigBee gateways (`BTicino 3578` / `Legrand 088328`) in Home Assistant.

---

## 🏛️ Supported Gateway Hardware

The MyHOME integration communicates with SCS bus gateways over TCP/IP and OpenZigBee USB coordinators over serial (`19200 8N1`):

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

> [!WARNING]
> **BTicino F460 is NOT supported over LAN**: Although TCP port `20000`, HMAC-SHA256 authentication, and `WHO=13` / `WHO=1013` model identification (`OBJECT_MODEL = 132`) succeed, BTicino restricts the **F460** exclusively to the **Home + Control** app and blocks remote LAN OpenWebNet subsystems (`BlockWho=0,1,2,9,4,14,15,18,22,29`, confirmed live on firmware `2.0.18`, [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)). When MyHOME recognizes an F460 on a LAN IP, the Config Flow displays an explicit warning step before creating the entry, and runtime startup/identification raises an `unsupported_gateway_remote_blocked` Repair issue. Use a **BTicino F461** (incompatible alongside F460 on the same installation per BTicino `ST-00002702`) or another supported OpenWebNet gateway instead.

> [!TIP]
> **Keeping the F460 with Home Assistant**: If your installation already includes a **HOMETOUCH 3488** (Legrand `067259`, or equivalent supported OpenWebNet gateway other than `F461`), you can use the touchscreen as the OpenWebNet gateway for Home Assistant on port `20000` while leaving the **F460** in place on the SCS bus for the official **Home + Control** app. Configure the MyHOME integration with the `3488`'s IP address and OpenWebNet password — this also opens the door to controlling Home Assistant entities from the touchscreen via [Expose to Bus](expose.md) (see [Keeping the F460 with Home Assistant](../getting-started/hardware-compatibility.md#keeping-the-f460-with-home-assistant)).

> [!NOTE]
> **Home + Control Weekly Climate Schedules (`MyHomeServer1` / `F460`)**: When **Home + Control** is used (`MyHomeServer1`, or `F460` alongside another OpenWebNet gateway — note `F460` blocks LAN OpenWebNet per [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)), weekly thermostat schedules and the per-zone *"Manual until changed"* mode are managed by the **Legrand / Netatmo Home + Control cloud** outside OpenWebNet `WHO = 4`. Local OpenWebNet setpoint writes (`climate.set_temperature`) act as overrides until the next scheduled transition; see [Home + Control Weekly Schedules](climate.md#home-control-weekly-schedules).

> [!NOTE]
> **MH201 Configuration & Firmware Updates**: Because the **MH201** belongs to Legrand / BTicino's hotel product line (*MH201 hotel room scenario manager*), updating its firmware (for example to `3.6.44`) requires **MyHotelSuite** — plain **MyHOME_Suite** fails with a null-reference error when attempting to update an MH201.

> [!TIP]
> **OpenZigBee USB / Serial Coordinators (`BTicino 3578` / `Legrand 088328`)**: For dedicated setup, `/dev/serial/by-id/...` and `socket://` / `rfc2217://` transport configuration, the single `*13*66*##` Supervisor rule, zero-RF `.storage` boot, `#9` addressing, and wireless toggle events, see the [OpenZigBee USB / Serial Gateways Guide](openzigbee.md).

---

## 🔌 Connection Setup via Config Flow

### Step 1: Initial Discovery
- On local networks, MyHOME gateways announce themselves via **SSDP / UPnP** (mDNS / `.local` hostnames are not used by OpenWebNet gateways).
- If discovered automatically over SSDP, Home Assistant displays a discovery card prompting you to **Configure** the gateway, or lists discovered gateways in the setup picker alongside **"Custom (IP Gateway)"** and **"USB / Serial Gateway (BTicino 3578 / Legrand 088328)"**.
- If configuring manually: Go to **Settings** -> **Devices & Services** -> **Add Integration** -> search **MyHOME** -> choose **Custom (IP Gateway)** (or **USB / Serial Gateway** for `19200 8N1` OpenZigBee USB sticks and `socket://` / `rfc2217://` bridges; only one OpenWebNet Supervisor may be active on the ZigBee mesh at a time per `ownkb:claim:c001829`).
- A later announcement of a configured gateway that was found over SSDP updates its address (and keeps `ssdp_location` in sync) when that changed, and the change reloads the entry. The port is not announced and stays as configured. The friendly name, the UDN and the firmware are stored only while the entry has none: the firmware kept is the version the gateway reports over `WHO=13` dimension 16, not the announced UPnP `modelNumber`. A gateway added by hand (**Custom (IP Gateway)**) and an ignored gateway are not updated by SSDP.
- Every SSDP-capable gateway in `manifest.json` is matched by `manufacturer` and `modelName` without restricting on `st`/`nt`, so both `M-SEARCH` replies (including bare-metal `MH201` and `F455` gateways that echo `ST: ssdp:all`) and unsolicited `NOTIFY` announcements (`NT: upnp:rootdevice` and sibling advertisements) are matched reliably regardless of packet order. An `F455` is matched under both `BTicino S.p.A.` and `Legrand S.p.A.`.

### Step 2: Installation Parameters Reference

| Step | Parameter | Key | Type | Default | Description |
| :--- | :--- | :--- | :---: | :---: | :--- |
| `custom` | **IPv4 Address** | `address` *(stored as `host`)* | IPv4 String | `192.168.1.100` | Strict numeric IPv4 address of the OpenWebNet gateway (`.local` mDNS hostnames and IPv6 literals are rejected). A static IP or DHCP reservation is strongly advised. |
| `custom` | **Port** | `port` | Integer | `20000` | TCP port for the OpenWebNet service (`1–65535`, standard default `20000`). Home Assistant then attempts a UPnP `get_gateway` metadata lookup at that IP. |
| `custom_manual` *(only if UPnP lookup fails)* | **MAC Address** | `serialNumber` *(stored as `mac`)* | String | `00:03:50:00:00:00` | Gateway MAC address (`unique_id`). Automatically replaced after authentication if the gateway safely answers `*#13**12##` (`F461`, `MyHomeServer1`). |
| `custom_manual` *(only if UPnP lookup fails)* | **Device Type** | `modelName` *(stored as `name`)* | Select | `MyHomeServer1` | Hardware model (`SUPPORTED_GATEWAY_MODELS`, including `"Generic"`). Probed and refined post-auth via `*#13**15##`, `*#13**16##`, and `*#1013**1##`. |
| `password` *(only when required by gateway)* | **Password** | `password` | Password | — | Numeric OPEN password (`MH200`, `MH200N`, `MH201`, `F452`, `F453`, `F453AV`, `H4684`) or alphanumeric SHA-256 HMAC password (`3488`, `F454`, `F455`, `F461`, `MH202`, `MyHomeServer1`). |

---

## ⚡ Dual-Session Architecture

OpenWebNet gateways manage communication using two distinct connection modes:

```
┌────────────────────────────────────────────────────────┐
│                   Home Assistant                       │
└──────────────┬──────────────────────────▲──────────────┘
               │                          │
        Command Session             Event Session
          (*99*0##)                   (*99*1##)
               │                          │
        Transactional              Persistent Stream
     (Sends WHAT/DIMENSION)     (Listens to Bus Traffic)
               │                          │
               ▼                          ▼
┌────────────────────────────────────────────────────────┐
│               MyHOME OpenWebNet Gateway                │
│                 (F454 / MHS1 / MH201)                  │
└──────────────────────────┬─────────────────────────────┘
                           │
                     SCS 2-Wire Bus
```

1. **Event Session (`*99*1##`)**:
    - Long-lived persistent TCP socket opened at startup.
    - Listens passively for all telegrams occurring on the physical SCS bus (e.g. wall switch presses, sensor readings, actuator confirmations).
    - Feeds the in-band **Bus Monitor** and updates Home Assistant entity states immediately.

2. **Command Session (`*99*0##`)**:
    - Dedicated transactional channel used to dispatch actions (e.g. turning on a light, opening a shutter, syncing gateway time).
    - Manages request queueing, rate limiting, and response verification (`*#*1##` ACK vs. `*#*0##` NACK).

---

## ⚙️ Gateway Runtime Options Flow

You can adjust integration runtime parameters at any time without re-adding the gateway:

1. Navigate to **Settings → Devices & Services → MyHOME**.
2. Click **Configure** on the gateway integration card and select **Gateway settings**.

<!-- GATEWAY_OPTIONS_START -->
| Option | Key | Selector / Type | Default | Session / Model Limits | Description |
| :--- | :--- | :---: | :---: | :--- | :--- |
| **Command Worker Concurrency** | `command_worker_count` | Integer | `1` (`2` on F455 and MyHomeServer1, via `command_session_default`) | Range 1–4 capped by model (`1` on single-session models, `2` on 3488/MH202, `4` on F454/F455/F459/F461/MyHomeServer1; `1–10` on Generic) | Number of concurrent asynchronous command sessions (`*99*0##`) dispatched to the gateway. |
| **Dimmer Transition Mode** | `transition_mode` | Select | `software_stepped` | `software_stepped`, `native`, `auto` | Home Assistant software-stepped fade interpolation vs native hardware speed parameter (`auto` aliases `software_stepped`). |
| **Event Bus Broadcasting** | `generate_events` | Boolean | `False` | All gateways | Emits raw OpenWebNet bus frames onto the Home Assistant event bus as `myhome_message_event`. |
| **Broadcast Re-sync** | `broadcast_resync` | Boolean | `True` | All gateways | Sweeps group (`#G`), area, and general (`WHERE = 0`) light addresses for status after a debounced silence window. |
| **Re-apply Actuator Locks on Reconnect** | `reapply_actuator_locks` | Boolean | `False` | `WHO = 14` TX-capable primary / standalone gateways (excludes standalone `F450`, `F455`, `L4686SDK`, and remote-LAN `F460`; inherited by shared-bus followers) | Re-sends `*14*0*<WHERE>##` on startup (before the initial bus sweep) and every event-session reconnect for actuators tracked as locked in Home Assistant (restores volatile actuator RAM locks cleared by SCS bus power cuts). |
| **Gateway Host Address** | `address` *(writes `entry.data["host"]`)* | IPv4 String | Current `host` | Valid IPv4 | In-place update of the gateway IPv4 address (`host`) without deleting the config entry. |
| **Gateway Password** | `password` *(writes `entry.data["password"]`)* | Password | Blank *(keeps current)* | OPEN numeric / HMAC-SHA1 (F455) / HMAC-SHA256 | In-place update of the OpenWebNet password without deleting the config entry (leave blank to keep the current password; re-enter if another field fails validation). |
| **Clear Stored Password** | `clear_password` *(clears `entry.data["password"]` to `None`; not persisted)* | Boolean | `False` | Shown only when a password is stored; cannot be combined with a new password | Removes the stored OpenWebNet password (for example after adding Home Assistant to the gateway's open-LAN IP whitelist) without reflecting the credential. |
| **Gateway Hardware Model** | `name` *(writes `entry.data["name"]` / model)* | Select | Current model | `SUPPORTED_GATEWAY_MODELS` | In-place override of the gateway hardware model and active OWNd profile (`model_source = "manual"`). |
| **Ignored Bus Addresses** | `ignored_addresses` | Multiline Text | `[]` | All gateways | Newline- or comma-separated `WHO/WHERE` addresses (e.g. `1/74`, `1/74#4#01`) silenced from discovery, entity creation, and fault tracking. |
| **Standalone Thermostats** | `standalone_zones` | Text | `[]` | Zones `1`..`99` (local bus) | Comma-separated thermostat zones (e.g. `2, 7`) that are not managed by the central unit of a plant that has one: written as `*#4*Z*#14*...` instead of `*#4*#Z*#14*...`. Empty: found from the bus (see [Climate](climate.md)). Same as `standalone: true` in `myhome.yaml`. The emulated firmware of F453, F453AV, H4684, MH200 and MH200N refuses that direct form (own-firmware-oracle `trace-corpus.tsv:55`; not yet seen on a real gateway): a refused write fails the service call. |
| **Clear saved myhome.yaml configuration** | `clear_migrated_yaml` *(one-time action)* | Boolean | `False` | Gateways with a saved YAML configuration | Clears the cached copy and reloads this gateway. Delete or rename the file or this gateway’s section first to prevent automatic re-import. Registered entities remain until you remove them from the Home Assistant entity registry. |
| **Bus Topology** | `bus_topology` | Select | `standalone` | `standalone`, `shared` *(multi-gateway setups)* | Declares whether this gateway operates on an independent SCS bus (`standalone`) or shares a physical SCS bus with another configured gateway (`shared`). |
| **Gateway Role** | `gateway_role` | Select | `primary` | `primary`, `secondary`, `standby` *(shared bus)* | Shared-bus coordination role: `primary` owns general bus discovery, `secondary` handles delegated `WHO` subsystems, and `standby` stays passive for hot failover. |
| **Primary Gateway** | `primary_gateway` | Select | First peer gateway | Configured non-follower gateways | Target primary gateway MAC address paired with a `secondary` or `standby` follower on a shared SCS bus. |
| **Delegated Subsystems** | `delegated_whos` | Multi-Select | Auto-inferred (`[]`) | Delegatable `WHO` codes (`secondary` role) | OpenWebNet `WHO` subsystems delegated to a `secondary` gateway on a shared bus (for example `WHO = 6` / `WHO = 8` door entry or `WHO = 16` audio). |
| **Auto-Join Streaming Groups** | `auto_join_streaming` | Boolean | `True` | WHO 16 audio zones | Automatically joins an active streaming decoder group when turning on a room amplifier or adjusting volume from a physical wall control. |
| **FM Tuner Station Pictures** | `tuner_pictures` | Multiline Text | `""` | `<MHz>=<URL>` lines | Custom station artwork mapping (`MHz=URL` per line, e.g. `96.2=/local/radio/one.png`) displayed while an F500/F500N tuner is tuned to that frequency. |
| **Audio Matrix Source Names** | `source_1_name`..`source_4_name` | Text | `""` | 4 matrix inputs (`S1`–`S4`) | Friendly labels for physical sound sources wired to F441/F441M matrix inputs `S1`–`S4` (blank hides unconfigured inputs from source selection). |
| **Audio Source FM Tuner Flag** | `source_1_tuner`..`source_4_tuner` | Boolean | `False` | 4 matrix inputs (`S1`–`S4`) | Declares whether matrix input `S1`–`S4` is an F500/F500N RDS FM tuner, creating its radio `media_player`, frequency `number`, and seek `button` entities. |
| **Audio Environment Default Source** | `default_source_env_1`..`default_source_env_9` *(stored in `source_defaults`)* | Select | `none` | Active audio environments `1`–`9` (`none`, `1`–`4`) | Per-environment default matrix input (`S1`–`S4`) selected when turning on a two-digit room amplifier (`EA`) from Home Assistant (`none` leaves routing unchanged). |
| **Streaming Decoder Entity** | `decoder_1_entity`..`decoder_4_entity` | Entity (`media_player`) | `""` | 4 decoder slots (excludes MyHOME & MA clones) | Upstream hardware `media_player` entity (e.g. Squeezelite, WiiM, Cambridge Audio) whose analog line-out feeds one of the matrix inputs. |
| **Streaming Decoder Matrix Input** | `decoder_1_source`..`decoder_4_source` | Select | Slot index (`1`–`4`) | Unique matrix input `1`–`4` per active decoder | Physical F441/F441M matrix source input (`S1`–`S4`) wired to each streaming decoder's line-out. |
| **Streaming Decoder Pre-Gain** | `decoder_1_pre_gain`..`decoder_4_pre_gain` | Integer (`%`) | `0` | `0–100%` integer (`step: 1`) | Fixed line-level feed trim (`0–100%` integer: `0%` leaves upstream volume untouched; `1–100%` sets upstream volume to `min(1.0, 0.75 + pre_gain / 100)`). |
| **Streaming Decoder Companion** | `decoder_1_companion`..`decoder_4_companion` | Entity (`media_player`) | `""` *(auto-detect)* | 4 decoder slots (optional companion player) | Optional companion `media_player` entity receiving stream URLs (`play_media`) on behalf of the hardware decoder when left blank for auto-detection. |
<!-- GATEWAY_OPTIONS_END -->

### 1. Command Worker Concurrency (`command_worker_count`)
- **Range**: `1` to `4` on profiled gateways (`1` to `10` on `Generic`).
- Dynamically capped and validated against the gateway model's hardware limit:
    - **1 worker**: `MH200`, `MH200N`, `MH201`, `F450`, `F452`, `F452V`, `F453`, `F453AV`, `H4684`, `AM4890` / `H4890` / `LN4890`, `L4686SDK`, `3578`.
    - **Up to 2 workers**: `3488` / `067259`, `MH202` (default `1`).
    - **Up to 4 workers**: `F454`, `F459`, `F461` (default `1`); `F455`, `MyHomeServer1` (default `2`).
- Prevents socket flooding and gateway CPU exhaustion while maximizing throughput on modern multi-session gateways.

### 2. Dimmer Transition Mode (`transition_mode`)
- `software_stepped` *(Default & Recommended)*: Home Assistant calculates and dispatches smooth software-stepped brightness interpolation (up to **25 steps**, `SOFTWARE_TRANSITION_MAX_STEPS = 25`). Guarantees consistent fade behavior across all BTicino dimmer generations (`F418`, `F418U2`, DALI interfaces).
- `native`: Passes the transition duration directly to the gateway using OpenWebNet hardware fade speed parameters (rather than fixed `WHAT = 2`–`9` brightness steps). Only recommended when your physical dimmers honour native hardware fade speed parameters.
- `auto`: Alias for `software_stepped`.

### 3. Event Bus Broadcasting (`generate_events`)
- Boolean switch (Default: `False`).
- When enabled, raw OpenWebNet bus telegrams are emitted onto Home Assistant's event bus as `myhome_message_event` events for custom automations.

### 4. Broadcast Re-sync (`broadcast_resync`)
- Boolean switch (Default: `True`).
- When enabled, detecting group (`#G`), area, or general (`WHERE = 0`) light broadcast commands arms a **500 ms** (`RESYNC_DEBOUNCE_S = 0.5`) debounce window and sweeps only addresses whose actuators did not echo spontaneously.

### 5. Re-apply Actuator Locks on Reconnect (`reapply_actuator_locks`)
- Boolean switch (Default: `False`; shown on standalone and shared-bus primary gateways, and inherited automatically by `secondary` and `standby` followers).
- Because BTicino/Legrand actuators store `WHO = 14` locks in volatile RAM and gateways do not support `*#14*<WHERE>##` status queries (`F461`, `MH200`, `MH201`, `MH200N`, `F450`, and `F455` return `*#*0##` `NACK`, while `MH202` silently stalls for `~8 s` without replying), cutting SCS bus power clears physical locks without notifying Home Assistant.
- When enabled on a gateway with `WHO = 14` command TX support (standalone `F450`, `F455`, `L4686SDK`, and LAN-blocked `F460` refuse outbound `WHO = 14` and never emit NACK bursts unless delegated to a capable shared-bus secondary), the integration re-sends `*14*0*<WHERE>##` on startup (before the initial bus sweep) and on every event-session reconnect for every non-exposed actuator tracked as `actuator_locked: true` (idempotent when the actuator stayed locked across a gateway-only restart, and re-locks actuators that lost power). Leave off if external clients unlock actuators while Home Assistant is disconnected.

### 6. Multi-Room Audio Routing, Tuners & Dynamic Proxy Decoders (`WHO = 16` / `WHO = 22`)
- **Audio Source Names & Tuner Flags (`source_1_name`..`source_4_name`, `source_1_tuner`..`source_4_tuner`)**: Assign friendly names for the physical inputs on the F441/F441M audio matrix (e.g. "Living Room HiFi", "FM Tuner"). Enable `source_1_tuner`..`source_4_tuner` on F500/F500N inputs so FM frequency, preset, and RDS controls are created across `WHO = 16` and `WHO = 22` (including `WHO = 22`-only gateways).
- **Default Source per Environment (`default_source_env_1`..`default_source_env_9`)**: Declares which matrix input (`S1`–`S4`) is selected when a two-digit `WHO = 16` amplifier in that environment is switched on.
- **Dynamic Proxy Decoders (`decoder_1_entity`..`decoder_4_entity`, `decoder_1_source`..`decoder_4_source`, `decoder_1_pre_gain`..`decoder_4_pre_gain`, `decoder_1_companion`..`decoder_4_companion`)**: Map external streaming players (e.g. Music Assistant, Squeezelite, WiiM, DLNA DMR) to physical matrix inputs (`WHO = 16`), with integer pre-gain trim (`0–100%`).

### 7. Reconfigure vs Configure (Options Flow)
- **Reconfigure (`⋮ → Reconfigure`)**: Updates connection transport settings in place — `host` (IPv4), `port`, and `password` on TCP gateways, or `serial_port` on USB/serial OpenZigBee gateways — verifying connectivity before saving.
- **Configure (`Configure` button / Options Flow)**: Changes the gateway hardware **model** (`name`), runtime worker/fade/audio options, shared-bus topology, or `address` / `password` in place without deleting devices or breaking entity IDs.

---

## 🛡️ Reliability & Watchdogs

The integration includes enterprise-grade connection reliability safeguards:

- **OS-Level TCP Socket Keepalive**: OWNd enables OS-level TCP socket keepalive probes (`SO_KEEPALIVE`) on the event session socket to detect half-open NAT/router drops. On `F454`, `F461`, `MH200` and `MH200N` it also writes the keepalive frame `*#*1##` on the event session every 90 s; on the other models that session carries no periodic application frames.
- **Backoff & Auto-Reconnect**: If a network glitch or gateway reboot occurs, the event and command workers automatically cycle through an exponential backoff reconnect loop.
- **Availability Grace Period**: An entity availability grace timer (60 seconds) prevents entities from rapidly toggling to `Unavailable` during brief gateway reconnections or WiFi dropouts.
- **Silent Reconnect Cycles**: The read cycle in which OWNd re-establishes the event socket produces no frame and is skipped at `DEBUG` level; `Event connection lost, reconnecting...` is OWNd's own log line and is normal on gateways that close idle sockets (MH200/MH201).
- **Profile-Gated Discovery**: The startup status requests (`*#2*0##`, `*#4*0##`, `*#16*0*5##`) are only sent for subsystems the gateway profile advertises, and `*#4*0##` / `*#16*0*5##` are left out on the models whose firmware drops them (see [runtime behaviour](runtime_behaviour.md)).
- **Reauthentication**: A rejected OpenWebNet password raises `ConfigEntryAuthFailed`; Home Assistant shows *Reauthentication required* and opens the reauth flow. Other connection failures are retried with backoff (`ConfigEntryNotReady`).
- **Bus Monitor Tap**: Zero-overhead in-band packet tap that copies incoming and outgoing frames directly to the diagnostic Lovelace bus card without opening additional sockets.

See [Runtime Behaviour Notes](runtime_behaviour.md) for the reasoning behind each of these.

---

## 🩺 Gateway Diagnostic Sensors

Every configured MyHOME gateway device — standalone LAN gateways, shared-bus primary, secondary, and warm-standby gateways, and USB/serial OpenZigBee (`BTicino 3578` / `Legrand 088328`) gateways — exposes two integration-level `EntityCategory.DIAGNOSTIC` sensors derived purely from Home Assistant's event-session lifecycle (zero extra OpenWebNet bus frames are sent or parsed; this is distinct from `WHO = 13` Dimension 19 gateway hardware uptime):

| Entity | Device / State Class | Default | Semantics |
| :--- | :--- | :---: | :--- |
| **`Connected since`** (`sensor.<gateway>_connected_since`) | `device_class: timestamp` | **Enabled** | UTC timestamp of when *this* gateway's event session last connected. Updates immediately on initial connect, brief reconnects shorter than the 60 s grace window, OWNd in-band reconnects, and recovery after an outage. |
| **`Event connections`** (`sensor.<gateway>_event_connections`) | `state_class: total_increasing` | **Disabled** | Monotonically increasing count of event-session connections (`1` on initial connect, incremented on every reconnect including brief `< 60 s` and OWNd in-band reconnects; resets across config-entry reload or Home Assistant restart). Enable in **Settings → Devices & Services → Entities** to monitor reconnect frequency and network stability trends. |

### Availability & Shared-Bus Independence

- **Own grace-filtered availability**: Both sensors follow *this* gateway's own event-session availability (`60 s` reconnect grace) — **never** standby-masked availability. They turn `unavailable` uniformly across all failure modes:
  1. A sustained runtime disconnect lasting longer than the `60 s` grace period.
  2. A runtime authentication refusal (immediately, with zero grace).
  3. Boot-time connection failures retrying via `ConfigEntryNotReady`.
- **Shared-bus visibility**: On a shared bus with a warm standby, when the primary gateway drops past `60 s`, the primary's `Connected since` turns `unavailable` even while bus child entities stay available via failover. Conversely, the warm-standby gateway owns zero child bus entities yet still exposes its own `Connected since` (and optional `Event connections`) sensor so you can monitor standby health directly.

> [!NOTE]
> **Why there is no `connectivity` binary sensor or gateway-offline Repair issue**: Following Home Assistant's Integration Quality Scale conventions (similar to Home Assistant Core's `knx` integration), gateway reachability is modeled through standard entity `unavailable` states rather than a duplicate `connectivity` `binary_sensor` or transient outage Repair issue. `Connected since` provides both uptime visibility and a clean outage/reconnect trigger in a single diagnostic entity.

### Example: Gateway Outage & Recovery Notification

Trigger directly on `sensor.<gateway>_connected_since` becoming `unavailable` (with an optional `for:` buffer on top of the built-in `60 s` reconnect grace) and recovering from `unavailable`. Include a `homeassistant` `start` trigger so an already-offline gateway is still reported after a Home Assistant restart, and guard the recovery branch with the same `60 s` outage threshold so short `unavailable` transitions (such as reloading the integration) do not send a false "back online" alert:

```yaml
automation:
  - alias: "MyHOME Gateway Offline / Reconnected Alert"
    id: myhome_gateway_offline_alert
    mode: parallel
    triggers:
      - trigger: state
        entity_id: sensor.f454_gateway_connected_since
        to: "unavailable"
        for: "00:01:00"
        id: offline
      - trigger: homeassistant
        event: start
        id: start
      - trigger: state
        entity_id: sensor.f454_gateway_connected_since
        from: "unavailable"
        not_to:
          - "unavailable"
          - "unknown"
        id: online
    actions:
      - choose:
          - conditions:
              - condition: trigger
                id: offline
            sequence:
              - action: notify.mobile_app_phone
                data:
                  title: "MyHOME gateway offline"
                  message: "The F454 gateway has been unreachable for over 2 minutes."
          - conditions:
              - condition: trigger
                id: start
            sequence:
              - delay: "00:01:00"
              - condition: state
                entity_id: sensor.f454_gateway_connected_since
                state: "unavailable"
              - action: notify.mobile_app_phone
                data:
                  title: "MyHOME gateway offline"
                  message: "The F454 gateway is still unreachable 1 minute after Home Assistant started."
          - conditions:
              - condition: trigger
                id: online
              - condition: template
                value_template: >-
                  {{ trigger.from_state is not none and
                     (now() - trigger.from_state.last_changed).total_seconds() >= 60 }}
            sequence:
              - action: notify.mobile_app_phone
                data:
                  title: "MyHOME gateway back online"
                  message: >-
                    The F454 gateway reconnected at
                    {{ as_local(states('sensor.f454_gateway_connected_since') | as_datetime).strftime('%H:%M:%S') }}.
```

---

## 🕒 Gateway Timezone Configuration

OpenWebNet gateways manage an internal real-time clock (RTC) queried via WHO=13 dimension 0 (`*#13**0##`) or dimension 22 (`*#13**22##`). When the timezone has not been configured in the gateway's management interface, the gateway emits a placeholder sentinel value `999` in the timezone field (e.g. `*#13**0*<HH>*<MM>*<SS>*999##` or `*#13**22*...*999*...##`).

This placeholder can cause date and time parsing failures or dropped gateway diagnostic messages. When the integration detects this sentinel, it registers a Home Assistant Repair issue advising that the gateway requires configuration. (See [Unconfigured Timezone](../diagnostics/repair-issues.md#unconfigured-timezone) in the Repair Issues Guide).

> [!NOTE]
> The **F461** gateway is configured exclusively via the Home + Project app and maintains its clock via NTP. Its firmware always reports `999` over OpenWebNet even when configured; the integration recognizes this and automatically exempts the F461 from this warning.

### How to resolve:
1. Log into the gateway's web administration interface, or open **MyHOME_Suite** / **MyHotelSuite** (for `MH201`) / **TiMyHome** / **MyHOME_Up**.
2. Navigate to the **Date & Time** or **Clock** settings.
3. Configure the correct local time and timezone (or enable NTP synchronization if supported by your gateway).
4. Save the configuration and reboot or restart the gateway.

Once the gateway responds with a valid timezone offset, the repair issue automatically resolves and clears from your Home Assistant Repairs dashboard.

---

## 🔍 How the Gateway Model is Identified

The model label decides the gateway profile (command sessions, pacing, queue size, which subsystems are queried) and appears in the entry title, the device registry, diagnostics and every bus-monitor export — so it must be right, and it must say *how* it was established.

| Source | Meaning | Trust |
| :--- | :--- | :--- |
| `ssdp` | The gateway announced its own `modelName` over UPnP/SSDP | Authoritative |
| `manual` | You picked the model in the config flow | Trusted, but correctable by certain evidence |
| `serial` | Probed over USB/serial (`Legrand 3578` / `BTicino 3578` / `Legrand 088328`) | Authoritative |
| `who13` | No model was configured; labelled from the WHO=13 device-type reply | Best effort |

**WHO=13 dimension 15 ("MODEL REQUEST", `*#13**15*<code>##`)** is the only in-band identity signal. Its official table — BTicino `OpenWebNet_Community_2_device` v1.0.0, 13 June 2006, §1.2.6 — is complete at six entries: `2` MHServer, `4` MH200, `6` F452, `7` F452V, `11` MHServer2, `13` H4684. Every gateway sold since (F454, F455, MH200N, MH202, MyHOMEServer1…) is absent and reuses or invents codes, so the reply can **corroborate** an identity but never establish one for a modern gateway. Field evidence: code `200` is reported by both the F454 (#370) and MyHOMEServer1 (#292/#297), corroborating modern gateway models without uniquely identifying either.

Rules applied when the reply arrives:

- **Compatible model** (e.g. configured MH200 with code `4`, or configured F454 / MyHOMEServer1 with code `200`): consistent, nothing changes. A model the tables list by name must match by name or brand variant: an MH200N has a code of its own (`44`), so code `4` contradicts it. Only a variant suffix no table lists is compared by family and never downgraded.
- **`ssdp` contradicted**: model kept; a repair issue *asks* you to confirm.
- **`manual` contradicted by an official code**: model, profile and device registry are corrected and a repair issue tells you (the old manual flow defaulted to F454, which is how mislabelled entries came to exist).
- **`manual` contradicted by an observed-only code**: model kept; a repair issue asks you to confirm.
- **No model configured**: labelled from an official code; ambiguous codes (such as `200`) do not auto-label and keep the gateway as generic.
- **Unknown code**: recorded, nothing changes — please attach a trace to an issue so the code can be documented.

Every diagnostics download and bus-monitor export carries an `identification` block: the model, its `source`, the raw `who13_code`, what the specification (`who13_model_official`) and field evidence (`who13_model_observed`) say it means, the `WHO=1013` reply when one was needed (`who1013_code`, `who1013_model`, and the `who1013_n_conf` / `who1013_brand` / `who1013_line` metadata that comes with it), firmware / kernel / distribution from dimensions 16 / 23 / 24, the active profile, and any `conflict`. A trace can therefore never hide a mislabelled gateway.

---

## 📦 Manual Installation Pitfalls

When installing a release `myhome.zip` by hand, the archive must be extracted **into** `/config/custom_components/myhome/` — never into `/config/custom_components/` itself:

```bash
unzip -q myhome.zip -d /config/custom_components/myhome     # correct
unzip -q myhome.zip -d /config/custom_components            # wrong
```

A stray `__init__.py` / `manifest.json` in the root of `custom_components` turns that folder into a regular Python package whose init is the integration code. On Home Assistant 2026.9+ the loader then imports **no custom integration at all** — every custom integration shows *Not loaded*, the bus-monitor card 404s, and nothing is logged at `warning` level.

Likewise keep backups **outside** `custom_components` (e.g. `/config/myhome_backup/`). A copy such as `custom_components/myhome_backup_2026…/` registers a second `myhome` domain: the loader logs *We found a custom integration myhome* twice and may load the backup instead of the real one (duplicate CEN units, stale code).

---

## 🔗 Multi-Gateway & Shared Bus Support

In complex installations, multiple OpenWebNet gateways may exist in Home Assistant under two primary architectures:

```text
                      +-------------------------------------------------+
                      |              HOME ASSISTANT CORE                |
                      |                                                 |
                      |   +-------------------+   +-----------------+   |
                      |   | Primary Entities  |   | Secondary Ent.  |   |
                      |   |{prim_mac}-WHO-ADDR|   |{sec_mac}-WHO-ADDR|   |
                      |   +---------^---------+   +--------^--------+   |
                      +-------------|----------------------|------------+
                                    |                      |
            +-----------------------+                      |
            |                       |                      |
   [Normal Operation]      [Failover Active]               |
            |                       |                      |
            v                       v                      v
    +---------------+       +---------------+      +---------------+
    |    PRIMARY    |       | WARM STANDBY  |      |   SECONDARY   |
    |    GATEWAY    |       |    GATEWAY    |      |    GATEWAY    |
    |  (F454 / etc) |       |  (MH202 / etc)|      | (Audio/Cover) |
    +-------+-------+       +-------+-------+      +-------+-------+
            |                       |                      |
            |     TX Echo Filter    | Inbound Bridging     | Delegated WHOs
            |     (1.5s window)     | (CEN, Events, Cmds)  | (e.g. WHO 2, 16)
            |                       |                      |
    ========+=======================+======================+========
                     PHYSICAL SCS BUS (Twisted Pair)
    ========+=======================+======================+========
            |                       |                      |
    +-------+-------+       +-------+-------+      +-------+-------+
    | Light Actuator|       | Shutter Switch|      | Audio F441    |
    | (WHO 1)       |       | (WHO 2)       |      | (WHO 16)      |
    +---------------+       +---------------+      +---------------+
```

### 1. Independent Bus Segments (`standalone`)
Each gateway is connected to its own separate physical SCS bus segment (for example, separate apartment units, outbuildings, or dedicated subsystems connected via galvanically isolated interfaces).

- **Behavior**: Every gateway independently discovers, polls, and creates entities.
- **Entity Unique IDs**: Scoped as `{mac}-{who}-{where}`, guaranteeing uniqueness across different gateways without conflicts.

### 2. Shared Bus (`shared`)
Two or more gateways are wired to the **same physical SCS wiring** (for example, a modern **MH201** handling general automation alongside a legacy **MH200N** running complex logic scenarios or a **3486** burglar alarm interface).

Without proper coordination on a shared bus:

- Both gateways observe the same bus traffic, causing duplicate Home Assistant entities for every physical light, cover, or thermostat.
- Startup discovery sweeps (`*#2*0##`, `*#4*0##`, etc.) sent simultaneously by multiple gateways collide on the SCS bus, triggering NACK storms and rate-limiting timeouts.
- Ambiguous service calls (such as `myhome.sweep_bus`) query all gateways redundantly.

#### Shared Bus Configuration:
- **Primary Gateway** (configure it first):
    - Set `bus_topology: shared` and `gateway_role: primary`.
    - Performs active startup sweeps and entity discovery for every subsystem not delegated to a secondary.
    - Cannot leave the primary role while a secondary or standby still points at it.
- **Secondary Gateway (Subsystem Offloading)**:
    - Set `bus_topology: shared` and `gateway_role: secondary`.
    - Select the **Primary Gateway** in the dropdown.
    - Active startup sweeps for non-delegated subsystems are automatically suppressed.
    - Automatic entity discovery on bus events is suppressed for non-delegated WHOs.
    - Any pre-existing duplicate secondary entities matching the primary gateway are pruned on startup.
    - Changing the role reloads the gateway once the options are saved.
- **Warm Standby Gateway (High Availability Failover)**:
    - Set `bus_topology: shared` and `gateway_role: standby`.
    - Select the **Primary Gateway** in the dropdown.
    - Functions as a warm backup (e.g. an MH202 or secondary F454 standing by behind a main F454).
    - While the primary gateway is healthy, duplicate entity discovery and startup sweeps are suppressed. Both the primary and the warm-standby gateway still expose their own independent `Connected since` (and disabled-by-default `Event connections`) diagnostic sensors (see [Gateway Diagnostic Sensors](#gateway-diagnostic-sensors)).
    - **Transparent Failover**: If the primary gateway loses connection or becomes unresponsive:
        - Outbound commands and status polls are seamlessly dispatched via the standby gateway, and so are their replies.
        - Inbound bus frames received by the standby gateway are bridged to primary entities (only from the standby, so a secondary on the same bus does not deliver them twice).
        - Scenario control events (CEN `WHO=15` and CEN+ `WHO=25`) are bridged with the primary's MAC address and entry ID to both the HA event bus and dispatcher listeners, allowing device triggers to fire transparently.
        - Once the outage outlasts the 60-second reconnect grace, a **Repair Issue** (`gateway_failover_active`) is raised alerting you to the offline primary unit while keeping your home fully functional.
        - When the primary gateway reconnects, Home Assistant automatically performs failback and clears the repair issue.

```text
+-------------------------------------------------------------------------------+
|                      STANDBY FAILOVER STATE MACHINE                           |
+-------------------------------------------------------------------------------+
|                                                                               |
|   +------------------------+                    +-------------------------+   |
|   |     PRIMARY ONLINE     |  Primary Session   |    FAILOVER ACTIVE      |   |
|   |                        |  Drops (> 60s)     |                         |   |
|   |  - Standby silent      | -----------------> |  - Outbound via Standby |   |
|   |  - No duplicate ent.   |                    |  - Inbound bridged to   |   |
|   |  - Primary routes cmds | <----------------- |    primary entities     |   |
|   +------------------------+   Primary Returns  |  - CEN events mapped    |   |
|                                                 |  - Repair issue raised  |   |
|                                                 +------------+------------+   |
|                                                              |                |
|                                                Standby Drops | Standby        |
|                                                Too           | Reconnects     |
|                                                              v                |
|                                                 +-------------------------+   |
|                                                 |   FULL BUS OUTAGE       |   |
|                                                 |  - Primary entities     |   |
|                                                 |    marked UNAVAILABLE   |   |
|                                                 +-------------------------+   |
+-------------------------------------------------------------------------------+
```

- **Delegated Subsystems**:
    - If the secondary gateway is a specialized unit (such as a 3486 for `WHO=5` Burglar Alarm or an MH200N dedicated to `WHO=16`/`22` Audio), select those subsystems under **Delegated Subsystems**.
    - New devices of a delegated subsystem are discovered by the secondary only; the primary stops sweeping and discovering that subsystem.
    - Devices the primary already had before the delegation stay on the primary, so no entity is renamed or loses its settings. To move one to the secondary, delete it from the primary gateway's device page; the secondary discovers it on its next bus frame.

#### Automated Topology & Subsystem Delegation Inference
Rather than requiring users to manually calculate subsystem overlaps and gateway tiers, Home Assistant automatically infers the optimal shared bus configuration based on gateway hardware models, performance tiers, and OpenWebNet command capabilities.

```text
                      +------------------------------------------+
                      |   Two Gateways on Shared Physical Bus    |
                      |          (Gateway A & Gateway B)         |
                      +--------------------+---------------------+
                                           |
                                           v
                      +------------------------------------------+
                      |   1. Compare Hardware Performance Tiers  |
                      |   - Tier 1: F454, F455, F461, MHS1       |
                      |   - Tier 2: MH201, MH202, H4890/Touch    |
                      |   - Tier 3: MH200N/200, F452/453, H4684  |
                      +--------------------+---------------------+
                                           |
                                           v
                      +-----------------------------------------------+
                      |   Rank by (Tier ASC, WHO Count DESC, MAC ASC) |
                      |   Higher Tier / More WHOs    = PRIMARY        |
                      |   Remaining Gateway          = FOLLOWER       |
                      +-----------------------+-----------------------+
                                           |
                                           v
                      +------------------------------------------+
                      |   2. Compute Capability Delta Formula    |
                      |          Δ = S_follower \ S_primary      |
                      +--------------------+---------------------+
                                           |
                    +----------------------+----------------------+
                    |                                             |
            Δ = ∅ (Empty Delta)                         Δ ≠ ∅ (Subsystems in Δ)
                    |                                             |
                    v                                             v
     +------------------------------+             +-------------------------------+
     |   Assign ROLE_STANDBY        |             |   Assign ROLE_SECONDARY       |
     |   (Warm Standby HA Failover) |             |   (Subsystem Offloading)      |
     +--------------+---------------+             +---------------+---------------+
                    |                                             |
                    | - 0 duplicate entities                      | - Delegate WHOs in Δ
                    | - Suppress secondary sweeps                 | - Auto-couple WHO 16 & 22
                    | - Transparent failover on                   | - Primary stops sweeping
                    |   primary disconnect                        |   delegated subsystems
                    |                                             |
                    +----------------------+----------------------+
                                           |
                                           v
                      +------------------------------------------+
                      |   3. Automated Execution & Deployment    |
                      |   - 1-Click UI: SharedBusRepairFlow      |
                      |   - Options Flow: Smart Pre-population   |
                      +------------------------------------------+
```

##### Gateway Performance Tiers & Pacing
1. **Tier 1 (High Throughput / Multi-Session, 20–50 ms pacing)**: `F454`, `F455`, `F459`, `F461`, `MyHomeServer1`.
2. **Tier 2 (Modern Scenario & Touchscreen Gateways, 50–100 ms pacing)**: `3488` / `067259`, `MH201`, `MH202`, `H4890` / `AM4890` / `LN4890` (and Legrand catalogue equivalents `067292`, `573958`, `078479`).
3. **Tier 3 (Legacy, Remote-Blocked & Single-Session Gateways)**: `F450`, `F460`, `L4686SDK`, `MH200N`, `MH200`, `F452`, `F452V`, `F453`, `F453AV`, `H4684` / `H/L4684`, and `Generic`.

When two gateways are paired on a shared bus, the integration ranks them by performance tier (Tier 1 > Tier 2 > Tier 3), supported OpenWebNet subsystem coverage (more supported WHO dimensions wins), and deterministic MAC address ordering (`pri_mac <= sec_mac`) as a final tie-breaker. The broader, more performant gateway is assigned as the **Primary**.

##### Capability Delta Formula
The follower gateway's role and delegated subsystems are calculated by evaluating the set difference of supported OpenWebNet subsystems (`S`):

```text
Δ = S_sec \ S_pri
```

- **Empty Delta (`Δ = ∅`)**:
    - When the primary already covers all subsystems supported by the secondary (e.g. **F454 + MH202**), the secondary is assigned the **Warm Standby (`standby`)** role.
    - No duplicate entities are created, and the secondary transparently takes over bus communication if the primary fails.
- **Non-Empty Delta (`Δ ≠ ∅`)**:
    - When the secondary supports specialized subsystems absent from the primary (e.g. **MyHomeServer1 + H4890**, where H4890 provides Burglar Alarm `WHO=5`, Auxiliary `WHO=9`, and Sound Diffusion `WHO=16`/`22`), the secondary is assigned the **Secondary (`secondary`)** role with delegated subsystems `Δ`.
    - In addition, audio subsystems (`WHO=16` Matrix and `WHO=22` Sound Diffusion) are automatically coupled so both route through the dedicated audio hardware.

##### Smart Defaults & 1-Click Repair
- **Options Flow**: Selecting `bus_topology: shared` and picking a Primary gateway dynamically pre-populates the inferred **Gateway Role** and **Delegated Subsystems** multi-select options.
- **Repair Flow**: When an unconfigured shared bus is detected via TX-to-RX echoes (`shared_bus_detected`), Home Assistant generates a 1-click repair issue displaying the inferred topology, assigned roles, and rationale. Submitting the repair dialog automatically applies the topology to both gateways and reloads them.

#### Automatic Shared Bus Detection
The integration passively compares the traffic of every pair of gateways that is not configured on the same bus. Due to false positives with external automation platforms, concurrent RX triggers are ignored. The only accepted evidence is a strict **TX-to-RX echo**:

- Gateway B receives a physical point-to-point frame on the bus that Gateway A transmitted less than 1.5 seconds prior (`SHARED_BUS_TX_ECHO_S = 1.5`).
- General lighting (`WHERE=0`), general automation (`WHERE=0`), area commands (`WHERE` starting with `#` or area codes), and group commands (`WHERE=#0`) are filtered out to prevent false correlations when automations trigger synchronized broadcast scenes across separate physical buses.
- Three correlated frames within an evidence window of 10 minutes (`SHARED_BUS_EVIDENCE_WINDOW_S = 600.0`) raise an actionable **Home Assistant Repair Issue** (`shared_bus_detected`), alerting you to configure the shared bus relationship. Gateway-local `WHO=13` / `WHO=1013` frames are ignored. Configuring the pair on one bus dismisses the issue.

#### Multi-Gateway Logging & Diagnostic Traces
When commissioning or diagnosing multi-gateway installations, Home Assistant logs every step of the topology evaluation and failover lifecycle.

Enable debug logging in `configuration.yaml` or via the Home Assistant UI (**Settings → Devices & Services → MyHOME → ⋮ → Enable debug logging**):

```yaml
logger:
  logs:
    custom_components.myhome: debug
    custom_components.myhome.topology: debug
    custom_components.myhome.repairs: debug
    OWNd: debug
```

##### What to Look for in the Logs:
- **Topology Inference & Subsystem Delegation**:
  ```text
  DEBUG: Evaluating shared bus topology between F454 (Tier 1, WHOs [1, 2, 4, ...]) and MH202 (Tier 2, WHOs [1, 2, 4, ...]). Primary selection: F454 (Tier 1 < Tier 2). Secondary capability delta: [] (audio coupled: False)
  INFO: Inferred shared bus topology: Primary=F454 (00:03:50:aa:bb:01, Tier 1), Follower=MH202 (00:03:50:aa:bb:02, Tier 2, role=standby, delegated=[]). F454 (Tier 1) selected as Primary (Tier 1 < Tier 2). MH202 capabilities are fully covered by Primary; configured as Warm Standby for failover.
  ```
- **Smart Options Flow Pre-Population**:
  ```text
  DEBUG: Inferred shared-bus smart defaults for 00:03:50:aa:bb:02: role=standby, delegated_whos=[] (selected primary 00:03:50:aa:bb:01)
  ```
- **1-Click Repair Execution**:
  ```text
  INFO: Applied recommended shared bus topology via 1-click repair: Primary=F454 (00:03:50:aa:bb:01), Follower=MH202 (00:03:50:aa:bb:02, role=standby, delegated WHOs=[])
  ```
- **Shared-Bus Detection (TX-to-RX Echoes)**:
  ```text
  DEBUG: Recorded shared bus TX echo #1/3 between 00:03:50:aa:bb:01 and 00:03:50:aa:bb:02 (delta 24ms, frame *1*1*12##)
  ```
- **Delegated Command Routing**:
  ```text
  DEBUG: Routing delegated WHO 16 command *#16*1*0*1## from Primary (F454) to Secondary (H4890)
  ```
- **Warm Standby Failover & Inbound Bridging**:
  ```text
  WARNING: Primary gateway F454 event session offline (> 60s); engaging warm standby failover via MH202
  DEBUG: Bridging inbound bus frame *1*1*11## from standby MH202 to primary F454 entities
  ```

##### Opening an Issue on GitHub:
When reporting behavior relating to shared buses, failover, or inference:

1. Navigate to **Settings → Devices & Services → MyHOME**.
2. Click **⋮ → Download diagnostics** on both gateway cards. The downloaded JSON includes full `bus_topology`, `gateway_role`, `delegated_whos`, failover state, command queue pacing, and the rolling 500-frame buffer (with credentials redacted).
3. Attach both diagnostic JSON files to your GitHub issue.
