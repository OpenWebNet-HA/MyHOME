# Troubleshooting

Symptoms first, then what to check. Every item names the log line or bus frame that identifies it, because the fastest diagnosis is almost always a look at the [bus-monitor card](bus_monitor.md) or the diagnostics download (**Settings → Devices & services → MyHOME → ⋮ → Download diagnostics**). When you open an issue, attach that download: it carries the gateway identity, profile, queue state and the last 500 frames, with credentials redacted.

Enable debug logging while you investigate:

```yaml
logger:
  logs:
    custom_components.myhome: debug
    OWNd: debug
```

## Setup and connection

### "Failed to set up" / entry keeps retrying

Log: `Gateway could not be reached or connection failed at <host>` or `Gateway connection test failed at <host>: <reason>`.

- The gateway must answer on TCP port `20000` (OpenWebNet). Check with `nc -vz <host> 20000` from the Home Assistant host; a router firewall between VLANs is the usual cause.
- Only one client can hold a command session on MH200 / MH200N / MH201. Close the BTicino configuration software (MyHOME_Suite / MyHotelSuite) or another OpenWebNet client, then reload the entry.
- The gateway's OpenWebNet "IP range" setting must include the Home Assistant address, or the gateway silently drops the connection after the handshake.

### "Reauthentication required"

Log at setup: `Gateway rejected the OpenWebNet password (password_error|password_required)`.

Log while Home Assistant runs: `The gateway refused the OpenWebNet password (password_error|password_required) on the event|command session. Both sessions are stopped so that it is not presented again; enter the password in the re-authentication prompt.` Every entity of the gateway is then unavailable and no command is sent until the password is entered and the entry reloads.

Home Assistant opens the reauth flow itself; enter the OpenWebNet password configured on the gateway (not the web-UI password). `MH200`, `MH200N`, `MH201`, `F450`, `F452`, `F453`, `F453AV`, `H4684`, `AM4890` / `H4890`, and `L4686SDK` only support the legacy numeric OPEN password; `F455` supports `HMAC-SHA1` (or numeric OPEN); and `HMAC-SHA256` (alphanumeric) is supported on `F454`, `F459`, `F461`, `3488`, `MH202`, and `MyHomeServer1`. If the gateway has no password, leave the field empty and make sure its IP-range whitelist includes Home Assistant.

### The gateway was discovered with the wrong model, or a repair issue says the model was corrected

The model decides pacing and which subsystems are queried. See [How the gateway model is identified](gateway-identification.md): SSDP is authoritative, a manual choice is corrected when the WHO 13 device type contradicts it with an official code, and a repair issue asks you to confirm otherwise. Open **Configure** (Options Flow) on the integration card to set the hardware `model` explicitly (**⋮ → Reconfigure** updates `host`, `port`, and `password`). If the diagnostics show an unknown `who13_code`, please attach the download to an issue so the code can be documented.

### BTicino F460 connects and authenticates, but discovers no lights, shutters, or climate entities

Log: ``Gateway model `F460` blocks remote LAN OpenWebNet traffic (BlockWho: 0, 1, 2, 4, 9, 14, 15, 18, 22, 29)`` and/or `Gateway rejected status request *#1*0## (NACK, 0 response(s))`; Repair issue: `unsupported_gateway_remote_blocked`.

- **Cause**: BTicino's **F460** is exclusively for the **Home + Control** app and does **not** support OpenWebNet over LAN ([#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)). Even though TCP port `20000`, HMAC-SHA256 authentication, and gateway identification (`WHO=1013` `OBJECT_MODEL = 132`, firmware `2.0.12` / `2.0.18`) succeed, stock F460 firmware blocks `WHO 0, 1, 2, 4, 9, 14, 15, 18, 22, 29` (`BlockWho`) for every non-localhost client, so the gateway rejects status queries with `*#*0##` and suppresses bus events.
- **Resolution**: There is no software setting or profile change that enables LAN OpenWebNet on a stock F460. You have two options:
  1. **Keep the F460 for Home + Control**: If your installation already includes a **HOMETOUCH 3488** (Legrand `067259`) or another supported OpenWebNet gateway (other than `F461`), leave the F460 in place on the SCS bus for the official **Home + Control** app and configure MyHOME with the `3488`'s IP address (port `20000`) and OpenWebNet password. The two devices coexist on the SCS bus, and connecting via the `3488` also lets you control Home Assistant entities from the touchscreen via [Expose to Bus](expose.md) (see [Keeping the F460 with Home Assistant](../getting-started/hardware-compatibility.md#keeping-the-f460-with-home-assistant)).
  2. **Replace the F460**: Replace the F460 with a **BTicino F461** (the dedicated third-party OpenWebNet server — note that per BTicino `ST-00002702`, **F460 and F461 cannot coexist on the same installation**) or another supported OpenWebNet gateway (`F454`, `F455`, `F459`, `MyHomeServer1`, `MH202`, etc.). See [Hardware Compatibility](../getting-started/hardware-compatibility.md).

### `No module named 'custom_components.myhome.backup'`

A backup folder inside `/config/custom_components/` is loaded as an integration. Move it out:

```bash
mv /config/custom_components/myhome.backup /config/myhome_backup
ha core restart
```

The same applies to any stray `*.py` file placed directly in `/config/custom_components/`.

### The bus-monitor card does not appear in the card picker

The resource `/myhome_static/myhome-bus-card.js?v=<hash>` is registered automatically. If the picker spins or the card is missing: hard-refresh the browser (`Ctrl+F5`); check **Settings → Dashboards → Resources** for the entry; and look in the browser console (`F12`) for another custom card throwing a `CustomElementRegistry` error before ours loads — a duplicate card (for example two schedule cards) blocks every card after it.

## Entities

### Lights are `unknown` after a restart

Lighting states are queried at startup via `*#1*0##`. If a specific light remains `unknown`, it may not have answered the general status request or is on an unrouted bus interface. Run `myhome.sweep_bus` (or press **Sweep Bus** on the card), or operate the light from its physical switch to report state.

### Entities go unavailable for about a minute, then recover

Log: `Event connection lost, reconnecting...` (OWNd) followed by a reconnect. This is normal on gateways that close idle event sockets (MH200 / MH201); the 60 s grace period keeps entities available across short drops. Check the gateway device's **`Connected since`** diagnostic sensor (`sensor.<gateway>_connected_since`) to see when the last reconnect occurred (it updates even on brief `< 60 s` and in-band reconnects), or enable its disabled-by-default **`Event connections`** diagnostic counter (`sensor.<gateway>_event_connections`) to track reconnect frequency over time (see [Gateway Diagnostic Sensors](gateways.md#gateway-diagnostic-sensors)). If reconnects happen every few minutes, check the network path (Wi-Fi bridge, DHCP lease renewals, a second client stealing the session).

### A wall switch turned a light on, but Home Assistant still shows it off

Watch the card: if the actuator's own status frame (`*1*1*<where>##`) is missing after the press, the command was a group / area / general command that this actuator does not echo. See [Known Limitations](known_limitations.md#lighting-who-1) for the workaround.

### Toggling a single light (or pressing a button) unexpectedly triggers an entire scenario / other lights

- **Log / Bus trace**:
    `Message *1*1*61## was successfully sent.` followed within ~20–65 ms by `Message received: *15*03*61##` → `Message received: *17*1*1##` (`Scene 1 is started`) → multiple other lights switching on.
- **Root causes**:
    1. **A Basic CEN (`WHO = 15`) control shares an `A`/`PL` address with a physical light or shutter actuator ([#612](https://github.com/OpenWebNet-HA/MyHOME/issues/612), [#773](https://github.com/OpenWebNet-HA/MyHOME/issues/773))**:  
       A control device configured in Basic CEN mode (`M = CEN`) has been given the same `A`/`PL` address (e.g. `61`) as a physical light actuator (`WHO = 1`). When Home Assistant sends a command (`*1*1*61##`) or status request (`*#1*61##`) to address `61`, the CEN control at `61` reacts on the SCS bus by emitting `*15*<BUTTON>*61##`, which triggers the scenario programmed on your `MH200N` / `MH201` / `MH202` / `F420` (`*17*1*<SCENE>##`). Per BTicino's scenario-programmer manuals, `CEN` controls must use dedicated `A`/`PL` addresses that never duplicate any actuator address.
    2. **A `CEN` / `CEN+` button is bound in both the MyHome app/programmer and Home Assistant ([Discussion #770](https://github.com/orgs/OpenWebNet-HA/discussions/770#discussioncomment-19121695))**:  
       Home Assistant passively observes `WHO = 15` / `WHO = 25` button frames on the bus and cannot suppress native scenario execution. If a physical button is already configured in **MyHome_Up** (`MyHomeServer1`) or **MyHOME_Suite / TiMH200N** to run a bus scenario, attaching a Home Assistant automation to the same button will run both simultaneously.
- **Resolution**:
    - Reassign the `M = CEN` control (or the actuator) to a free `A`/`PL` address not used by any actuator, or remove/update the scenario trigger in **TiMH200N / MyHOME_Suite / MyHome_Up**. See [Scenario Controls & Pushbuttons](cen_cenplus.md#native-home-assistant-device-triggers).
    - As a temporary software-only workaround until the plant configuration is updated, add the colliding address (e.g. `1:61`) to **Settings → Devices & Services → MyHOME → Configure → Ignored addresses** so Home Assistant does not address it.

### Changes to `myhome.yaml` have no effect

Check **Settings → System → Repairs** for a [Legacy YAML Load Error](../diagnostics/repair-issues.md#legacy-yaml-load-error). One unsupported option can prevent the entire file from loading while existing devices keep their last imported settings. Check the file path in the warning, correct the error and reload the affected MyHOME gateway.

### A light or cover shows up twice, or as the wrong platform

Discovery creates a `light` for every WHO 1 actuator unless the address is configured as a `switch`, `binary_sensor` or `sensor` in `myhome.yaml`, and a `cover` for every WHO 2 address. If you have a relay driving a socket, declare it under `switch:` so no light is created; the stale light entity can then be removed from its device page.

### A device I deleted came back

Devices are discovered from bus traffic. Deleting is meant for devices that are physically gone; one that still exists reappears on its next status frame.

### Temperature sensor shows `NACK` errors every 5 minutes

Log: `Could not send message *#4*<ZPP>*15##`. An external probe (`N00`, e.g. a 3455 behind an L4577 at `100`) refuses the explicit poll, and so did a slave probe (`PZZ`) while it was asked for dimension 15 instead of `*#4*<PZZ>*0##`. Probes are receive-only and are only polled when no reading arrived in the last interval (fixed after 2.0.0b12, issue #308); if you still see it, update the integration.

### "Heating zone unresponsive" repair alert on central unit (3550 / 4695) or phantom "Climate Zone 99"

- **Central Unit (`#0` / `#0#N`) status polling**: In older releases, central units were polled with Dimension 14 status requests (`*#4*#0*14##`), which physical gateways (e.g. F454) reject with fast NACK because OpenWebNet specifies Dimension 14 status queries only for subordinate zones `1..99`. This repeatedly failed polls and triggered a false-positive `"unresponsive zone"` repair alert. Physical bus traces confirmed that 99-zone central units (`#0`, issue #629) answer `*#4*#0##` (within ~0.17 s on F454, ~1.08 s on F455 1.0.76, ~0.13 s on F461) and 4-zone central units (`#0#N`, issue #994) answer `*#4*#0#N##` (within ~0.14 s on F454 2.0.51), returning their operating mode and status flags. The integration now polls `#0` via `*#4*#0##` and `#0#N` via `*#4*#0#N##` (never blindly during a plant sweep without a 4-zone entity) at startup and on `homeassistant.update_entity`; Home Assistant does not poll them on an interval. An unanswered central-unit poll never raises the repair, and a stale alert from an older release is cleared on startup.
- **"Centrale termoregolazione 99 zone" vs "Climate Zone 99" / "Central Unit 0"**: The BTicino 3550 is commercially marketed as the *"Centrale termoregolazione 99 zone"* because it can manage up to 99 subordinate zones, but its OpenWebNet central unit address is strictly `#0`.
    - **Ghost Zone 99**: If a user configured `zone: 99` or `zone: "99"` in `myhome.yaml` based on the commercial product name, Home Assistant created and persisted `<mac>-4-99` in the Entity Registry. Because zone 99 does not physically exist on that bus, its Dimension 14 query (`*#4*99*14##`) failed, raising an `unresponsive_zone` repair alert.
    - **Resolution**: Delete the phantom entity in **Settings → Devices & services → Entities**. Removing the entity deletes its entry from Home Assistant's Entity Registry; Home Assistant then invokes `async_will_remove_from_hass()`, which confirms the registry entry is gone and permanently clears the repair issue from the Issue Registry. Because physical 3550 traffic is addressed to `#0`, bus sweeps will never resurrect or invent Zone 99. (If an installation physically contains a 99th zone thermostat, genuine traffic addressed to zone 99 will discover and manage it normally).
    - **YAML & Bus Coalescing**: When configured in `myhome.yaml` (e.g. `zone: "#0"` named `Centrale termoregolazione`), the YAML device and bus discovery coalesce cleanly on address `#0`, routing all broadcast traffic to the configured entity without creating a duplicate `Central Unit 0` entity (the default name of a central unit found on the bus; older versions called it `Climate Zone 0` until the first restart, and an entity created then keeps the id `climate.climate_zone_0`).

### Thermostat setpoint reverts to a weekly schedule (or resets every Monday) on Home + Control (`MyHomeServer1` / `F460`)

- **Cause**: On plants configured with the **Home + Control** app (`MyHomeServer1` or `F460`), weekly thermostat schedules are **managed by the Legrand / Netatmo Home + Control cloud**, not by OpenWebNet `WHO = 4`. Calling `climate.set_temperature` writes `*#4*Z*#14*TTTT*M##` to the SCS thermostat, which stays active only until Home + Control's scheduler pushes its next scheduled slot or weekly reset. OpenWebNet `WHO = 4` has no command to switch Home + Control zones into *"Manual until changed"* or to write/edit weekly schedules.
- **Resolution**:
    - **Recommended**: Keep a safe fallback weekly schedule in **Home + Control** and send temporary overrides from Home Assistant (if Home Assistant goes offline, the plant still follows the weekly schedule instead of freezing at the last manual setpoint).
    - **Permanent manual control**: Switch each thermostat individually to *"Manual until changed"* in the **Home + Control** app, or manage schedule/manual state through the **Legrand / Netatmo Home + Control cloud API**. See [Home + Control Weekly Schedules](climate.md#home-control-weekly-schedules).

### Cover position is wrong

- **Timed covers (`F411/2`, `F411/4`, `F411U2`, standard `F401`)**: Timed covers estimate position from the travel time. Calibrate it in the **MyHOME** panel (**Covers · WHO 2 → Calibration**, reachable directly from the timed cover device's configuration link), run `myhome.calibrate_cover`, or measure it with a stopwatch and save it with `myhome.set_cover_travel_time`. A full open or close resynchronises the estimate.
- **Cover stuck at `50%`, no `travel_time_down` / `travel_time_up` attributes, and calibration fails with `"{name} reports its position"`**: The cover has `advanced: true` (or `advanced_shutter: true` / `strategy: native`) set in `/config/myhome.yaml` on a standard actuator (such as an `F411/2` or `F411/4`) that does not support OpenWebNet Dimension 10 position reporting (`*#2*<WHERE>*10##` times out at startup). Remove `advanced: true` / `advanced_shutter: true` from `/config/myhome.yaml` and reload the MyHOME integration so the cover uses the timed position engine and accepts travel-time calibration ([#761](https://github.com/OpenWebNet-HA/MyHOME/issues/761)).
- **Position-reporting actuators (Dimension 10)**: Unconfigured point covers that report their own position (`67557`, `H4661M2`, `LN4661M2`, `F401` in advanced mode) auto-promote to `native` (`advanced: true`) on a usable point `Dimension 10` reply (`0..100` including [clamped end stops](covers.md#end-stop-drift)) and persist across restarts. If yours remains in timed mode, check whether it reports `LEVEL = 255` (unknown position) or whether `myhome.yaml` / saved `cover_travel_times` calibration is pinning it to timed mode; you can also set `advanced: true` (`advanced_shutter: true`) explicitly in `myhome.yaml`.

### Calibration fails with "no stop status from the actuator"

The actuator did not report its stop within 180 s, or an MH200 / MH200N delayed the frame. See [Covers](known_limitations.md#covers-who-2); use the manual travel time instead.

### Cover more-info dialog still shows "Requested ..." (Home Assistant 2026.12+)

Home Assistant 2026.12+'s cover more-info dialog shows a `"Requested ..."` header after a command until the entity reports a changed position or tilt, starts or stops moving, rejects the service call synchronously, or receives a **Stop** command. Three normal MyHOME situations leave `"Requested ..."` visible without an error:

1. **Sub-threshold Venetian slat tilt step**: A slider drag, keyboard arrow-key step, or favorite pill smaller than the cover's tilt deadband (`min_motor_pulse / slat_time × 100 %`, `20 %` at the default `0.4 s / 2.0 s`) skips the motor pulse and logs at `DEBUG` so the motor is not pulsed without moving the slats. The same applies on a scope cover whose tiltable members sit at `[0, 1]` (reporting `1 %`, enabling **Close Tilt**) or `[99, 100]` (reporting `99 %`, enabling **Open Tilt**), where Close Tilt / Open Tilt requests a `1 %` step below `min_motor_pulse`.
2. **Locked actuator (`WHO = 14`, `actuator_locked: true`)**: While an actuator is locked, no motor-start echo arrives and the cover stays idle to prevent phantom position drift. The header clears automatically once the actuator is unlocked and echoes motion.
3. **Impulse cover (`WHO = 1`) with `access:` after an asynchronous outcome**: Synchronous refusals (such as an immediate `AccessDenied`) clear the header immediately, whereas asynchronous outcomes — approval denied, approval timeout/expiry, wrong PIN, `myhome.cancel_cover_request`, wall-button cancel, or a delayed execution `AccessDenied` — only transition `access_phase` without toggling cover motion state.

- **Remedy**: Press **Stop** in the more-info dialog (which also cancels any pending `access:` request; on an unsupervised `WHO = 1` impulse cover without `access:`, or on an open/unknown impulse door, **Stop** pulses the relay, so close and reopen the dialog instead), or simply close and reopen the dialog. See [Covers & Shutters](covers.md#venetian-blinds-slat-tilt-positioning-timed-slat-inching).

### Music Assistant does not offer the audio zone as a player

Two conditions must be met for a MyHOME room to appear and accept playback in Music Assistant:

1. **Home Assistant Player Provider in Music Assistant:** Music Assistant does not expose Home Assistant media players automatically. In Music Assistant, navigate to **Settings → Providers → Add Provider → Home Assistant (Player Provider)**, connect to your Home Assistant instance, and ensure the MyHOME room amplifier entities (`media_player.<room>`) are selected and enabled.
2. **Dynamic Proxy Decoders mapped in MyHOME:** A MyHOME room entity only advertises `play_media` (streaming support) when at least one streaming decoder is mapped in the integration options (**Settings → Devices & Services → MyHOME → Configure → Decoders**). Without a decoder, zones operate in standalone WHO 16 mode (power, volume, source only). After mapping a decoder, reload Music Assistant's player list. See [Sound System](media_player.md).

### Playing music to a room vs. backend streamer (Why you should never group them)

- **Question / Misconception:** *"The streamer plugged into the matrix is `Livingroom 1_3519`, but I want to hear music in `Bathroom`. Should I create a group containing `Livingroom 1_3519` and `Bathroom` so both play?"*
- **Solution:** **No! Never group your backend streamer with a destination room.**
    - Map `Livingroom 1_3519` as a **Decoder** in MyHOME options (**Configure → Decoders**).
    - In Music Assistant, target and play directly to **`Bathroom`**.
    - Behind the scenes, MyHOME automatically claims the streamer from the pool, wakes the Bathroom amplifier, routes the F441/F441M matrix to that input, and forwards the stream URL to the streamer.
    - Grouping the streamer and the room causes Music Assistant to stream to both the physical streamer and the virtual proxy at the same time, leading to stream collisions, desynchronization, or audio loops.
    - Groups in Music Assistant are **only** for multi-room playback across **multiple destination rooms** (e.g., Bathroom + Living Room). Never add the backend streamer to that group.

### How can you have stereo with only 2 wires? / Do I need an L4561N interface?

- **The 2-wire SCS bus carries both control and audio.** In BTicino MyHOME *Diffusion Sonore 2 Fils*, the 2-wire SCS bus simultaneously carries 27V DC power, OpenWebNet digital control frames (WHO 16: power, volume, input routing), and high-frequency modulated stereo audio over the same pair of conductors. There is no separate analog audio cabling running to room amplifiers.
- **Why you need an audio source interface for external streamers.** External streamers, DACs, or phones output standard baseband analog stereo line-level audio (via RCA or 3.5mm jack). They cannot connect directly to SCS bus terminals. An audio source interface module—such as the Legrand / BTicino **L4561N** (4 DIN stereo source interface with RCA inputs and IR control), **L4560 / HS4560 / N4560 / NT4560 / HC4560** (modular flush-mount RCA sockets), or **3482** (auxiliary line preamplifier)—is required to modulate the line-level audio onto the 2-wire SCS bus into one of the matrix source inputs (S1–S4).
- **Ground isolation (art. 3495):** When connecting external Class I (earthed) equipment or multiple audio sources, install the **3495** source isolator between the streamer and the interface to provide 1500 Vrms galvanic isolation, preserving SELV bus compliance and eliminating ground hum.
- **Stereo vs. mono:** The F441/F441M matrix and L4561N interface support true stereo (L/R) distribution. Whether you hear stereo in a given room depends on the amplifier installed in that room (e.g. H4562, F502, or 3484/3487 stereo amplifiers) and whether two speakers (L + R) are wired to it. See the [official wiring schematic in the Sound System Guide](media_player.md#official-bticino-2-wire-sound-system-wiring-schematic).

### "All audio matrix inputs are currently in use"

Every playing zone claims one decoder; map more decoders or stop playback in another room.

### Announcements succeed without error, but no audio plays from the speaker (or fails after a power outage)

Log: `MyHOME announce (<gateway>): decoder <entity_id> (state=<state>) did not start playback within 8.0s for http://<host>:8123/api/myhome/announce/[REDACTED].mp3 (origin=http://<host>:8123; ephemeral clip was never fetched from Home Assistant).`

- **Cold-boot power-outage self-healing**: When Home Assistant boots faster than your router or DHCP server and **Internal URL** is left on *Automatic*, Home Assistant Core can freeze its internal IP onto a container bridge (`172.30.232.1` / `172.30.32.1`), link-local (`169.254.x.x`), or loopback (`127.0.0.1`) address. MyHOME automatically detects non-LAN automatic addresses and resolves the live outbound LAN IP toward your streamer or MyHOME gateway at announcement time.
- **If the warning still appears**:
  1. Check the `origin=http://<host>:<port>` printed in the warning and verify that your network streamer (Google Cast, DLNA DMR, WiiM, Squeezelite) can reach that address and TCP port (`8123` by default) across VLANs and host firewalls.
  2. If Home Assistant runs behind a TLS reverse proxy or custom hostname, set **Settings → System → Network → Home Assistant URL → Local Network** (`internal_url`) explicitly to a URL your speakers trust and can reach on the LAN.
  3. If `state=unavailable` or `state=off`, check that the backend streamer integration reconnected after the router assigned DHCP leases (for two-entity streamers such as Cambridge Audio, pairing its Google Cast or DLNA DMR **Streaming companion** lets streams recover via mDNS/SSDP).

### Reporting an audio problem

Download the MyHOME diagnostics (*Devices & services → MyHOME → ⋮ → Download diagnostics*) and attach it to the issue; its `audio` block shows every zone, decoder and group without room names. Add the Music Assistant log only if the problem is on the Music Assistant side. See [Reporting an audio problem](media_player.md#reporting-an-audio-problem).

## Bus and gateway behaviour

### `Could not send message *#16*0##` (or `*#2*0##`, `*#4*0##`) at every start

Startup discovery only asks for subsystems the gateway profile advertises. The bare `*#16*0##` was the wrong frame and every gateway NACKs it; current versions send `*#16*0*5##`. If a status request is still rejected, check that the gateway model is right and correct it via **Configure** (Options Flow).

### The gateway stops answering after a burst of commands

Single-session gateways (MH200 / MH200N / MH201) need the inter-frame pacing of their profile. If you raised the worker count in the options flow, put it back to the default. The card shows the NACKs; the diagnostics download shows the queue depth.

### Frames appear in the card with the wrong time

The card renders in the browser's local time zone; a difference to the logbook means the browser and Home Assistant have different zones (the 2 h offset of 2.0.0b12 was issue #305 and is fixed).

### The Bus Monitor card shows `Unauthorized`, or `Send frame` is greyed out

All Bus Monitor WebSocket endpoints (`stream`, `history`, `info`, `check_frame`, `send`, `clear`, and `myhome/cover/calibration_trace`) require an **administrator** user (`@require_admin`), because raw SCS traffic exposes household security/presence activity and a raw `*5*…##` frame can arm or disarm the alarm. Kiosk and long-lived tokens created by non-admins are refused by design. For **Send frame**, an administrator must also tick the **I understand the risk** checkbox first (and the frame must pass Firmware Oracle crash preflight).

### Multi-Gateway & Shared-Bus Behaviour

#### Unconfigured Shared Bus Detected (`shared_bus_detected`)
- **Symptoms**: Repair issue `shared_bus_detected` appears in **Settings → System → Repairs**, duplicate entities are created, or startup sweeps trigger bus collisions.
- **Log lines**:
    `Recorded shared bus TX echo #1/3 between <mac_a> and <mac_b> (delta <N>ms)`
- **What to check**:
    1. Open the Repair issue and review the automated recommendation.
    2. Click **Submit** to apply the inferred topology automatically (1-click repair).
    3. If configuring manually in **Configure**, set `bus_topology: shared` on both gateways, designate one as `primary`, and point the follower at the primary.

#### How to inspect automated topology inference decisions
- **Log lines**:
    `Evaluating shared bus topology between <Model A> and <Model B>...`
    `Inferred shared bus topology: Primary=<Model> (<MAC>), Follower=<Model> (<MAC>, role=<role>, delegated=<whos>)...`
- **What it tells you**:
    The log details the exact hardware tiers, supported WHOs, capability delta formula (`Δ = S_sec \ S_pri`), and tie-breaking rule used to assign the primary and follower roles.

#### Gateway Failover Active (`gateway_failover_active`)
- **Symptoms**: The primary gateway is offline, but entities remain controllable and dashboard states still update.
- **Log lines**:
  `Primary gateway event session offline (> 60s); engaging warm standby failover via <standby_mac>`
- **What it tells you**:
  The primary gateway has been offline past the 60-second grace period. The standby gateway has seamlessly assumed outbound command routing and inbound frame bridging. Inspect the primary gateway's network connectivity or power supply.

## Getting help

1. Reproduce with debug logging on (or click **`🔴 Start Trace`** and **`⏹ Stop Trace`** on the Bus Monitor card).
2. Press **Sweep Bus** on the card, then **Download diagnostics** (or click **`💾 Export Trace`** / **`📋 Copy Trace`** on the card).
3. Open an issue with the structured form and attach the download; mention the gateway model, firmware and the exact frames you expected. For protocol questions, [RFC #248](https://github.com/orgs/OpenWebNet-HA/discussions/248) is the place.
