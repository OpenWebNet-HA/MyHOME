# Home Assistant Repair Issues Guide

Home Assistant integrations use the **Repairs Framework** (*Settings → System → Repairs*) to present actionable issues directly on the user's dashboard rather than burying them in log files.

The MyHOME integration monitors gateway health, OpenWebNet frames, and hardware consistency. When an issue requires user attention, a Repair issue is raised. When conditions normalize, the integration **automatically resolves and withdraws** the issue.

---

## Unconfigured Timezone

**Repair Key**: `unconfigured_timezone`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes

### What it means
OpenWebNet gateways maintain an internal real-time clock (RTC) queried via WHO=13 dimension 0 (`*#13**0##`) or dimension 22 (`*#13**22##`). When a gateway has never had its timezone configured (or following a firmware factory reset), it emits a sentinel placeholder value `999` in the timezone field:

- Dimension 0: `*#13**0*<HH>*<MM>*<SS>*999##`
- Dimension 22: `*#13**22*<HH>*<MM>*<SS>*999*<DAY>*<MONTH>*<YEAR>##`

*(Note: The F461 gateway is configured via the Home + Project app and its firmware always reports `999` over OpenWebNet; it is automatically exempted from this repair issue).*

### Why it matters
1. **Clock & Timestamp Drift**: Without a configured timezone, scheduled scenario triggers and time broadcasts on the SCS bus may diverge from local daylight saving time or Home Assistant's clock.
2. **Diagnostic Reliability**: Underlying protocol parsers expect a standard UTC offset format (such as `+01:00` or numeric minute offsets).

### How to resolve
1. **Web Interface (F454, F455, MyHomeServer1)**:
    - Log into the gateway web admin interface (`http://<gateway_ip>`).
    - Navigate to **System Configuration** → **Date & Time** (or **Device Settings** → **Clock**).
    - Set the local timezone and enable NTP network time synchronization (e.g. `pool.ntp.org`).
    - Save and reboot.
2. **MyHOME_Suite / MyHotelSuite / TiMyHome (MH200N, MH201, MH202, F452)** *(use **MyHotelSuite** for MH201 firmware updates)*:
    - Connect to the gateway via USB or Ethernet.
    - Open **Gateway Settings** → **Date & Time**.
    - Configure local time, timezone, and automatic DST.
    - Send the configuration and reboot.

### How it clears
Once the gateway broadcasts an updated WHO=13 frame with a valid timezone offset, Home Assistant automatically removes this repair issue. You can also trigger an immediate check via **Developer Tools → Actions** using `myhome.sync_time`.

---

## Unknown Gateway Model

**Repair Key**: `unknown_gateway_model`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes

### What it means
The gateway reported a hardware model code that is unrecognized by the official BTicino specification, by this project's field evidence and by the third-party table taken from Nmap: either a WHO=13 dimension 15 device type (`*#13**15*<code>##`, shown as the bare code) or a WHO=1013 dimension 1 OBJECT_MODEL (`*#1013**1*<code>##`, shown as `1013-1-<code>`; asked automatically after WHO=13 answered a code shared by several models, or manually during `myhome.sweep_bus`).

### How to resolve
Click **Learn More** on the repair issue. This will open a pre-filled GitHub issue template (`device_request.yml`). Attach an exported diagnostic trace (*Settings → Devices & Services → MyHOME → ⋮ → Download diagnostics*) so the community can identify the hardware and add native profiling support.

---

## Gateway Model Mismatch

**Repair Key**: `gateway_identity_mismatch`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes

### What it means
An authoritative hardware model code reported by the gateway over the bus — an official 2006 WHO=13 device type, or a catalogue WHO=1013 OBJECT_MODEL (code `1013-1-<value>`) — contradicts the model discovered over SSDP, and the integration does not overwrite what the device itself announced.

### How to resolve
1. Check the physical hardware label on your gateway unit in the electrical cabinet.
2. Open **Settings → Devices & Services → MyHOME → Configure** (Options Flow; **⋮ → Reconfigure** is for `host`, `port`, and `password`).
3. Select the correct physical **Gateway Hardware Model** (`name`).

---

## Gateway Model Corrected

**Repair Key**: `gateway_identity_corrected`  
**Severity**: `WARNING`  
**Auto-Resolving**: Informational

### What it means
A manually selected model was contradicted by an authoritative code: an official 2006 BTicino device code (e.g. you selected `F454` but the gateway reported code `6`, which is an `F452`), or a catalogue WHO=1013 OBJECT_MODEL (e.g. you selected `F454`, WHO=13 answered the shared code `200`, and WHO=1013 answered `67`, which is a `MyHomeServer1`; shown as `1013-1-67`). The integration automatically updated your gateway profile and device registry to match.

### How to resolve
No action is required unless the correction was incorrect. If your physical hardware truly differs, verify the model label on the device.

---

## Unsupported Gateway Blocks LAN OpenWebNet (BTicino F460)

**Repair Key**: `unsupported_gateway_remote_blocked`  
**Severity**: `ERROR`  
**Auto-Resolving**: Yes

### What it means
The gateway was recognized (via `WHO=1013` `OBJECT_MODEL = 132` or manual configuration) as a model whose stock firmware blocks remote LAN OpenWebNet clients — specifically the **BTicino F460 (MyHOME Server)**.

Although TCP port `20000`, HMAC-SHA256 authentication (`*98*2##`), and gateway identification (`*#13**15##`, `*#13**16##`, `*#1013**1##`) succeed, stock F460 firmware configures `cfg/openserver` with `BlockWho=0,1,2,9,4,14,15,18,22,29` for every non-localhost client (verified on emulated firmware `2.0.12` and confirmed live on physical firmware `2.0.18` in [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)). As a result:

- Status requests such as `*#1*0##` are immediately rejected with `*#*0##` (`NACK`).
- Lighting (`WHO 1`), automation/shutters (`WHO 2`), thermoregulation (`WHO 4`), auxiliary (`WHO 9`), actuator lock (`WHO 14`), CEN (`WHO 15`), energy (`WHO 18`), and sound diffusion (`WHO 22`) events are hidden from the monitor session.
- Home Assistant cannot discover or control devices through this gateway over LAN.

### Why this happens
Per BTicino official documentation and developer support, the **F460** is exclusively for the **Home + Control** app and does not support third-party OpenWebNet integration over LAN.

### How to resolve
1. **Option A — Keep the F460 with a coexisting SCS gateway (e.g. HOMETOUCH 3488, F454, F455, F459, or MH202)**: If your installation already includes a coexisting SCS OpenWebNet gateway — such as a **HOMETOUCH `3488`** (Legrand `067259`), `F454`, `F455`, `F459`, or `MH202` — leave the **F460** in place on the SCS bus for the official **Home + Control** app and configure MyHOME with that gateway's IP address (port `20000`) and its own OpenWebNet password (see [Keeping the F460 with Home Assistant](../getting-started/hardware-compatibility.md#keeping-the-f460-with-home-assistant) and [Expose to Bus](../configuration/expose.md) for SCS exposure support and `3488` caveats).
2. **Option B — Replace the F460**: Replace the **F460** with a **BTicino F461** (the dedicated DIN-rail MyHOME server for local third-party OpenWebNet integration) or use another supported OpenWebNet IP gateway (`F454`, `F455`, `F459`, `MyHomeServer1`, `MH202`, `MH201`, `MH200N`, etc.).
   - **Important hardware constraint**: Per BTicino's F461 technical sheet (`ST-00002702`), **F460 and F461 are mutually exclusive and cannot be installed together on the same installation**.
3. Remove the F460 gateway entry from **Settings → Devices & Services → MyHOME** (or update its host/model if you switched to a `3488` or replaced the unit at the same IP).

### How it clears
Automatically, once the F460 entry is removed, or when its configured gateway model is updated to a supported OpenWebNet gateway.

---

## Gateway Authentication Failed

**Repair Key**: `gateway_authentication_failed`  
**Severity**: `ERROR`  
**Auto-Resolving**: Yes

### What it means
The gateway rejected the OpenWebNet password or HMAC SHA-negotiation credentials.

This also happens while Home Assistant runs: the gateway's password was changed, or the gateway refuses the stored one on a reconnect. Then both sessions (event and command) stop, every entity of the gateway becomes unavailable, no command is sent, and the password is not presented again until you enter one.

### How to resolve
1. Open the **Reauthentication required** prompt of the gateway entry (**Settings → Devices & Services → MyHOME**) and enter the OpenWebNet numeric password or HMAC secret configured on the gateway. The entry reloads by itself.
2. Or open **Settings → Devices & Services → MyHOME**, click **Reconfigure** on the gateway card and enter the correct password. A Reconfigure dialog that is already open takes the place of the prompt (Home Assistant starts no reauth while one is open): finish it with the right password, or close it and reload the entry.

---

## Heating Zone No Longer Answers

**Repair Key**: `unresponsive_zone`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes

### What it means
A heating zone (or its central unit) did not answer its startup status request on two restarts in a row, so MyHOME stopped asking for it at startup. A request for a zone that is not on the bus keeps the command queue waiting (about 6 s per request in a MyHomeServer1 capture), and the queue is serial, so a few such zones delay every light command sent during startup.

### How to resolve
If the zone no longer exists (for example a leftover entity), remove its device or entity in Home Assistant; the issue disappears with it. If it exists, no action is needed: the issue clears as soon as the zone sends any frame, and the zone is asked again after a week.

---

## Central Unit Remote Control Disabled

**Repair Key**: `central_remote_control_disabled`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes  
**Fixable via UI**: No

### What it means
A thermoregulation central unit (99-zone `WHERE = #0` such as a BTicino `3550`, `MyHOME_Screen 10`, or `MyHOME_Screen 3.5`, or 4-zone `WHERE = #0#N` such as a BTicino `4695`) reported OpenWebNet status `*4*20*<where>##` (`Remote control disabled` / *Telegestione disabilitata*).

When *Telegestione* (Remote Control) is disabled in the physical central unit's settings menu, the OpenWebNet gateway still acknowledges central-unit commands (`*4*1*<where>##`, `*4*3100*<where>##`, `*#4*<where>*#14*...##`) with `*#*1##` at the TCP command session layer, **but the central unit itself ignores remote mode and setpoint writes from Home Assistant**.

### How to resolve
1. On the physical BTicino `3550` / `4695` (or central unit display panel), open the **Settings / Impostazioni** menu.
2. Set **Remote Control / Telegestione** to **Enabled / Abilitata**.
3. The central unit will emit `*4*21*<where>##` (`Remote control enabled`) on the next status query or mode broadcast, and this repair issue will clear automatically.

---

## Central Unit Battery Fault

**Repair Key**: `central_battery_fault`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes  
**Fixable via UI**: No

### What it means
A thermoregulation central unit (99-zone `WHERE = #0` such as a BTicino `3550`, or 4-zone `WHERE = #0#N` such as a BTicino `4695`) reported OpenWebNet status `*4*31*<where>##` (`Central unit battery KO`) during its status report burst (`*#4*<where>##`).

### How to resolve
1. Check or replace the backup battery inside the physical central unit (`3550` / `4695`) so weekly programs and internal clock settings are preserved across mains power interruptions.
2. Once the battery fault is resolved on the hardware, the central unit omits `*4*31*<where>##` from its next status burst (`*#4*<where>##`), and this repair issue clears automatically, one second after the burst's remote-control frame (`*4*20*<where>##` / `*4*21*<where>##`).

### If the central unit has no backup battery
A central unit fitted without a battery repeats `*4*31*<where>##` in every status burst. Use **Ignore** on the repair: the issue is left untouched while the flag keeps coming, so the Ignore holds through every burst and every reload until Home Assistant restarts: the first burst after a restart shows the repair again, as a reminder, and it can be ignored again. The repair itself ends only when a burst arrives without the flag.

---

## Unmapped Device Status

**Repair Key**: `unmapped_device_status`  
**Repair Key**: `unmapped_device_status_autodiag` (when an autodiagnostic report came with the status)  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes  
**Fixable via UI**: No

### What it means
A lighting actuator (a light or a switch) answered with a status code (`WHAT`) that is not in the published WHO 1 table (`WHAT 0..10, 11..18, 20..31`). Statuses outside that table that are documented as events (ZigBee OpenWebNet spec: `32` Toggle, `34` movement detected, `39` end of movement detected) or recognized device states (dimmer open circuit / no load: `19`, [#619](https://github.com/OpenWebNet-HA/MyHOME/issues/619)) are handled directly by light entities and never raise or clear this issue. For `WHAT 19`, the entity reports as OFF and exposes `no_load: true` in its extra attributes. Truly unmapped statuses outside the table do not allow Home Assistant to determine the current device state; a light entity keeps whatever state it had before, and carries the code in its `unknown_state` attribute.

The issue is raised for every address on the bus, including addresses with no entity in Home Assistant, and names the device once its entity exists. If you remove the device's entity, the issue goes with it, but the next odd status frame from that address raises it again.

`WHO 1001` dimensions 7 and 11 carry a 24-bit autodiagnostic mask. No source documents what the individual bits mean, so the integration does not decode the mask: when one arrives within 10 seconds of an unmapped status (before or after it), it is shown in the issue exactly as received, as evidence for whoever looks at the device.

### How to resolve
1. Find the actuator in the electrical cabinet (the issue gives its address).
2. Look at its status LED.
3. Check the load connected to it and the wiring of that load.
4. If the device works normally, the code may be a status this integration does not know yet: open an issue with a diagnostics download attached, so it can be mapped.

### If the actuator will not be repaired soon
You can leave a faulty actuator in the cabinet and stop seeing it in Home Assistant, without touching the installation. What each step does and does not do:

| Goal | What to do | What to expect |
| --- | --- | --- |
| Remove it from cards and dashboards | Open the device's entity settings and **disable** the entity. Do not delete it. | A disabled entity is kept in the entity registry, so discovery treats the address as known and does not create it again. A *deleted* entity is created again by the next frame from that address. |
| Stop the repair issue for now | Use **Ignore** on the repair. | Only temporary. The ignore is forgotten when the issue clears (any on, off or level frame for the address, for example a wall-button press), and the next odd status raises the issue again. A reload or restart alone keeps it. |
| Stop the repair issue and silence the device for good | Add the address (e.g. `1/74` or `1/74#4#01`) to **Ignored addresses** in the gateway's **Configure** dialog (**Settings → Devices & Services → MyHOME**). | Permanent. The integration deletes any existing entities and button helpers from the registry, clears existing repair issues, and ignores any future status or autodiagnostic frames from that address completely. |

Disabling the entity is the simple option if you still want to retain the entity entry in disabled state. When you want to completely silence a faulty device, configuring **Ignored addresses** in the gateway options permanently suppresses discovery, prunes the entity registry, and stops fault tracking. When the hardware is eventually fixed or replaced, removing the address restores normal discovery.

### How it clears
Automatically, as soon as an on, off or brightness-level frame for this address is seen on the bus. The bus cannot tell the actuator's own status from a command sent by a wall button or by Home Assistant, which produces the same frame: on a faulty actuator a command can clear the issue early, and the next status request raises it again.

It also disappears when you remove the device's entity (see above). After a restart or reload it is raised again if the device still reports the code, which is guaranteed only for addresses that have an entity (their status is requested at startup); for any other address it comes back the next time the device sends a frame by itself, or when a bus sweep queries it.

With a warm standby gateway, the primary's config entry owns the issue: the standby hands what it sees on the bus to the primary's tracker while the primary is offline, so a recovery seen during a failover or after the failback clears it.

---

## High SCS Bus Collision Rate

**Repair Key**: `bus_collision_storm`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes

### What it means
An unusually high rate of NACK frames or bus collisions was detected on the SCS physical bus.

### How to resolve
1. Verify physical bus wiring and ensure proper line termination (line end-resistors).
2. Ensure multiple command sessions or third-party gateways are not flooding the bus simultaneously.
3. Check the **Lovelace Bus Monitor Card** to identify which device address (`WHERE`) is generating frequent NACKs.


---

## Incompatible Streaming Decoder Platform

**Repair Key**: `incompatible_decoder_platform`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes  
**Fixable via UI**: Yes (Interactive Repair Flow)

### What it means
A configured streaming decoder belongs to an integration that does not accept direct HTTP streaming URLs via Home Assistant's `media_player.play_media` service. This prevents multi-room streaming engines from routing audio to that player.

### How to resolve
1. **Interactive Repair Flow (Recommended)**:
    - Click **Submit** on the Repair issue card.
    - If Home Assistant detects an active **DLNA Digital Media Renderer (DMR)** companion entity for the same physical player, confirming the repair flow keeps your primary decoder slot intact and reloads the gateway entry so the dynamic companion bridge attaches the DLNA companion automatically in 1 click.
2. **Manual Configuration**:
    - If the DLNA companion is not yet discovered or configured:
        - Enable UPnP / DLNA in the streamer's mobile app settings.
        - In Home Assistant, go to **Settings → Devices & Services → Add Integration** and add the **DLNA Digital Media Renderer** integration for your device.
        - Return to the Repair issue and click **Submit**, or update the entity mapping in **Settings → Devices & Services → MyHOME → Configure**.

### How it clears
The repair issue automatically withdraws and deletes once the decoder entity is updated to a streaming-compatible entity (e.g. DLNA DMR), or when the decoder is removed from the MyHOME Options Flow.

---

## Unconfigured Shared Bus Detected

**Repair Key**: `shared_bus_detected_{gw1}_{gw2}`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes (when configured or when secondary role is saved)  
**Fixable via UI**: Yes (1-Click Repair Flow)

### What it means
The integration passively detected that two configured OpenWebNet gateways share the same physical SCS bus wiring, but are not configured on the same bus (neither points at the other as its primary). Three correlated point-to-point frames within the evidence window raise the issue via strict **TX-to-RX Echoes** (a gateway received a frame on its event session that another gateway transmitted on its command session within 1.5 seconds).

### Automated Capability Inference
Home Assistant automatically inspects the hardware models, command concurrency, queue pacing, and supported OpenWebNet subsystems (`WHO` dimensions) of both gateways:

- **Tier 1 (High Throughput / Multi-Session)**: `F454`, `F455`, `F461`, `MyHomeServer1`.
- **Tier 2 (Modern Scenario & Touchscreen Gateways)**: `MH201`, `MH202`, `H4890` / `AM4890` / `LN4890` (and Legrand catalogue equivalents `067292`, `573958`, `078479`).
- **Tier 3 (Legacy & Single-Session Gateways)**: `MH200N`, `MH200`, `F452`, `F452V`, `F453`, `F453AV`, `H4684` / `H/L4684`, and `Generic`.

The integration designates the higher-tier or broader-subsystem-coverage gateway as **Primary** (ranking by hardware tier, supported WHO count, and deterministic MAC address tie-break), and calculates the capability delta for the follower (`Δ = S_sec \ S_pri`):

- **Empty Delta (`Δ = ∅`)**: Both gateways have equivalent or subordinate capability (e.g. F454 + MH202). The follower is configured as **Warm Standby** for high-availability failover without entity duplication.
- **Non-Empty Delta (`Δ ≠ ∅`)**: The follower gateway provides specialized hardware subsystems not supported by the primary (e.g. MyHomeServer1 + H4890, where H4890 provides Burglar Alarm WHO 5, Auxiliary WHO 9, and Multi-room Sound WHO 16/22). The follower is assigned as **Secondary** with delegated subsystems `Δ`.

### Why it matters
Without configuration, each gateway discovers the same physical devices and registers duplicate entities in Home Assistant (e.g. `light.kitchen_light` and `light.kitchen_light_2`), and simultaneous startup sweeps cause SCS bus collisions and NACK storms.

### How to resolve
1. **1-Click Repair Flow (Recommended)**:
    - Click **Submit** on the Repair issue card (*Settings → System → Repairs*).
    - Home Assistant displays the inferred topology dialog showing the assigned Primary, Follower, Role, and Delegated Subsystems with full rationale.
    - Click **Submit** to apply the configuration automatically and reload both gateways.
2. **Manual Configuration (Options Flow)**:
    - Navigate to **Settings → Devices & Services → MyHOME**.
    - On the primary gateway card, click **Configure** and set **Bus Topology** to `shared` and **Gateway Role** to `primary`.
    - On the follower gateway card, click **Configure**:
        - Set **Bus Topology** to `shared`.
        - Select the primary gateway under **Primary Gateway**.
        - Notice that **Gateway Role** and **Delegated Subsystems** are automatically pre-populated with the inferred smart defaults.
        - Click **Submit**. The gateway reloads with its new role, prunes duplicate entities, and stops redundant sweeps.

> [!TIP]
> **Diagnostic Logging**: To inspect the exact hardware tier comparison, supported WHOs, and capability delta calculated by Home Assistant, enable debug logging for `custom_components.myhome.topology` and `custom_components.myhome.repairs`. When opening a GitHub issue, attach the diagnostics download (**Settings → Devices & Services → MyHOME → ⋮ → Download diagnostics**) which captures the topology state and recent bus echoes.

---

## Gateway Failover Active (Warm Standby High Availability)

**Repair Key**: `gateway_failover_active_{primary_mac}`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes (clears when the primary gateway reconnects, when the standby goes offline too, or when either unloads)

### What it means
The primary OpenWebNet gateway (e.g. an F454) has been offline for longer than the 60-second reconnect grace period, and Home Assistant has automatically failed over all bus operations to its warm-standby gateway (e.g. an MH202). A brief reconnect of the primary's event session does not raise this issue, although commands sent during those seconds already go through the standby.

While failover is active:

- Outbound device commands and status polls are seamlessly routed through the standby gateway.
- Inbound physical bus frames received by the standby gateway are bridged to primary entities, keeping your dashboards, states, and automations fully functional.
- The primary gateway's entities remain available in Home Assistant UI.

If the standby goes offline as well, this issue clears and the primary's entities become unavailable.

### How to resolve
1. Check the network connectivity and power supply of the offline primary gateway.
2. Once the primary gateway re-establishes its event session with Home Assistant, the integration automatically fails back to the primary gateway and resolves this repair issue.

---

## Primary Gateway Missing

**Repair Key**: `primary_gateway_missing_{entry_id}`
**Severity**: `WARNING`
**Auto-Resolving**: Yes (when the gateway points at a valid primary again, or is set to standalone)

### What it means
A gateway configured as **Secondary** or **Warm Standby** points at a primary gateway that is no longer configured as a shared primary: it was removed from Home Assistant, or reconfigured. The secondary keeps suppressing discovery of the subsystems it leaves to that primary, so devices on those subsystems get no new entities.

### How to resolve
1. Navigate to **Settings → Devices & Services → MyHOME** and click **Configure** on the gateway named in the issue.
2. Either select another gateway (configured as **Shared** / **Primary**) under **Primary Gateway**, or set **Bus Topology** to `standalone` if it is now the only gateway on its bus.
3. If the gateway named in the issue is the only MyHOME gateway left in Home Assistant, its **Configure** form shows **Bus Topology** and no other topology field: set it to `standalone` and save. The gateway is reloaded as its own primary and the issue is cleared. Nothing changes until you save, and saving with `shared` is refused there, because the primary it points at has no entry.

---

## Decoder Is A MyHOME Or Music Assistant Entity

**Repair Key**: `invalid_decoder`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes  
**Fixable via UI**: No

### What it means
A decoder slot points at a `myhome` zone or a Music Assistant (`mass`) player. Routing a zone back into itself would loop the audio, so MyHOME leaves that slot out of the decoder pool. The options flow already refuses these entities; this issue catches a slot saved before that check, imported, or whose entity later changed platform.

### How to resolve
Open **Settings → Devices & Services → MyHOME → Configure** and pick the physical streamer that is plugged into the matrix (Squeezelite, WiiM, Cambridge Audio, Cast, ...).

### How it clears
Automatically, on the next reload after the slot points at a hardware entity or is emptied.

---

## Several Streaming Companions Found

**Repair Key**: `ambiguous_companion`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes  
**Fixable via UI**: No

### What it means
A decoder whose integration refuses stream URLs (Cambridge Audio) needs a DLNA / UPnP / Cast renderer of the same box, and more than one device matched at the same detection step. MyHOME does not guess, because gluing the wrong streamer to the wrong box plays the wrong room. Until you choose, the decoder does not take streams.

### How to resolve
Open **Settings → Devices & Services → MyHOME → Configure** and set **Streaming companion** for that decoder slot to the right entity.

### How it clears
Automatically, once the slot has an explicit companion or detection finds a single candidate.

---

## More Than One Gateway Serves Sound Zones

**Repair Key**: `multiple_audio_gateways`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes  
**Fixable via UI**: No

### What it means
Sound zones exist on several gateways. Sound addressing does not yet carry the bus interface (issue [#426](https://github.com/OpenWebNet-HA/MyHOME/issues/426)), so zones of two audio matrices can collide on the same room number, entity and environment.

### How to resolve
Keep the audio matrix on one gateway until #426 is fixed, and remove the sound zones of the other gateway.

### How it clears
Automatically, when only one gateway has sound zones.

---

## Legacy YAML Configuration Imported

**Repair Key**: `legacy_yaml_imported`  
**Severity**: `WARNING`  
**Auto-Resolving**: Informational  
**Fixable via UI**: No

### What it means
The first time the integration reads a valid `myhome.yaml` section for a gateway, it copies the validated device definitions into the gateway's config entry options (`migrated_yaml_platforms`) and raises this notice once.

- While `myhome.yaml` exists, the file stays in charge. On every start the copy is refreshed if the file changed; an empty section for the gateway (`<mac>: {}`) empties it.
- If the file is removed, cannot be parsed, fails validation, or no longer has a section for this gateway, the gateway's devices load from the last copy instead, including their travel times and feature flags.

### How to resolve
This notice is informational. Once you have verified your entities in Home Assistant, you can archive or remove `myhome.yaml` and dismiss the notice. If you later want to clear the gateway's persisted `myhome.yaml` snapshot as well, open **Settings → Devices & Services → MyHOME → Configure → Gateway settings**, tick **Clear saved myhome.yaml configuration** (`clear_migrated_yaml`), and save (see [Clear a gateway’s saved YAML configuration](../migration/legacy-yaml.md#clear-a-gateways-saved-yaml-configuration)).

---

## Legacy YAML Load Error

**Repair Key**: `legacy_yaml_parse_error`<br>
**Severity**: `WARNING`<br>
**Auto-Resolving**: Yes<br>
**Fixable via UI**: No

### What it means
MyHOME could not read or validate `myhome.yaml`. The warning shows the gateway, file path and error. Home Assistant ignores the whole file, even when only one device has an invalid option. Existing entities may still appear, and the gateway uses its [last imported copy](#legacy-yaml-configuration-imported) if it has one.

### How to resolve
1. Check the path in the warning. A custom `config_file_path` may point to a different file than `/config/myhome.yaml`. Make sure Home Assistant can read it.
2. Correct the reported YAML syntax or option. For example, remove `open_time` and `close_time` from `cover:` and use [cover calibration](../configuration/covers.md) to set travel times. Configure the gateway host, port and password in Home Assistant. If several gateways are enabled, put each gateway's platforms under its MAC address.
3. Under **Settings → Devices & Services → MyHOME**, open the affected gateway's menu and select **Reload**. If another error appears, correct it and reload again.

### How it clears
On the next reload or restart, the warning clears if the file validates, is empty or has been removed. A valid file with sections only for other gateways also clears the warning. Removing the file leaves the saved copy in use.

---

## Cover Actuator Run-Time Cutoff

**Repair Key**: `cover_calibration_cutoff`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes (clears automatically once travel times are saved, reset, or re-calibrated)  
**Fixable via UI**: Yes (Guided Start → Stop Repair Flow)

### What it means
During automated on-bus travel-time calibration (`myhome.calibrate_cover`), the cover actuator did not report a stop frame at the physical end stop and instead ran until its hardware run-time cutoff timer expired (for example `~60 s` at factory default `M=0`, `~120 s` at `M=1`, or another whole-minute configurator step).

Because saving the actuator's relay cutoff as the cover's travel time would produce inaccurate position estimates, MyHOME rejects the measurement, logs a clean warning, posts a persistent notification, and creates this fixable Repair Issue.

### How to resolve
1. **MyHOME Panel (Covers · WHO 2 → Calibration) (Recommended)**:
   - Open the [**MyHOME** administration panel](../sidepanel.md) (the link in the Repair dialog deep-links straight to that cover's **Covers · WHO 2 → Calibration** view, or open it from the cover device's configuration link, the **MyHOME** sidebar, or **Settings → Devices & Services → MyHOME → Configure → MyHOME panel**) for guided basic calibration, optional tape-measure refinement, and reusable shared cover profiles across identical covers (see the [Calibration UI overview](../panel-calibration-screens.md#current-behaviour)).
2. **Guided Start → Stop Repair Flow (Native Fallback)**:
   - Open **Settings → System → Repairs** and click **Fix** on the issue card.
   - Choose one of the available options:
     - **Guided Start → Stop measurement**: Verifies the cover is available, unlocked (`WHO = 14`), calibratable (not a native `Dimension 10`, scope, or explicit `strategy: simple` cover), and not already calibrating (including queued or sequential batch runs), then times **closing and opening separately** (because lifting the cover's weight against gravity is usually slower than closing): first driving the cover closed and then driving it back open using dedicated **Start closing** / **Start opening** and **Stop** buttons (disabling early timer settle under a `330 s` — `CALIBRATION_MAX_RUN + 30 s` — failsafe so tall covers up to `300 s` never settle prematurely, while automatically stopping the motor if the dialog is closed or abandoned). Each timed run stops immediately when you click **Stop** at the physical end stop; if the cover stops on its own before **Stop** (for example at its `60 s` / `120 s` actuator run-time cutoff or due to an external command) or the measured duration falls outside `1.0–300.0 s`, the run is automatically discarded into a retry prompt. After each valid run, the wizard asks you to confirm that the cover physically reached its end stop before keeping the time, then lets you review and click **Save** (`1.0–300.0 s`, `calibration_source: manual`) and anchors the cover at `100 %` open. Closing the dialog mid-run automatically stops the motor.
     - **Enter travel times manually**: Enter known `travel_time_down` and `travel_time_up` values (`1.0–300.0 s`) and click **Save**.
     - **Reset to default travel time** *(shown when stored travel times exist)*: Click **Reset** to clear stored calibration and return to `myhome.yaml` or the `25 s` default.
3. **Manual Service Action**:
   - Time a closing and opening run manually using the cover's `last_run_seconds` attribute and call `myhome.set_cover_travel_time` (see [Covers → Method 3](../configuration/covers.md#method-3-set-explicit-travel-time-via-service-action)).

### How it clears
Automatically deleted (along with the cover's calibration persistent notification) as soon as you save a calibration, assign a shared cover profile, or set complete directional (opening and closing) travel-time overrides in the **MyHOME** panel (**Covers · WHO 2 → Calibration**), or when travel times are saved via the Repair Flow or `myhome.set_cover_travel_time`, reset via `myhome.reset_cover_travel_time`, or replaced by a subsequent successful calibration.

---

## Legacy Cover Cutoff Travel Time Detected

**Repair Key**: `cover_legacy_calibration_cutoff`  
**Severity**: `WARNING`  
**Auto-Resolving**: Yes (clears automatically once travel times are saved, reset, or re-calibrated)  
**Fixable via UI**: Yes (Guided Start → Stop Repair Flow)

### What it means
At startup or entry reload, MyHOME inspects persisted `cover_travel_times` entries whose `source` is unset (saved by an older release before the cutoff guard) or `"measured"`. When a stored closing (`down`) or opening (`up`) duration matches a whole-minute actuator cutoff window (such as `59–65 s` for factory `M=0` `60 s` or `119–130 s` for `M=1` `120 s`), the saved duration is likely the actuator's hardware relay timer rather than the cover's real physical travel time.

Entries governed by an assigned **MyHOME** panel profile or complete directional (opening and closing) panel overrides, entries saved with `source: "manual"` or `source: "copied"`, native `Dimension 10` position-reporting covers, explicit `strategy: simple` covers, disabled or deleted entities, ignored addresses, and `slat_time`- or `min_motor_pulse`-only records are never flagged.

### How to resolve
1. **MyHOME Panel (Covers · WHO 2 → Calibration) (Recommended)**: Open the [**MyHOME** administration panel](../sidepanel.md) (the link in the Repair dialog deep-links straight to that cover's **Covers · WHO 2 → Calibration** view, see [Calibration UI overview](../panel-calibration-screens.md#current-behaviour)) for guided basic calibration, optional tape-measure refinement, and reusable shared cover profiles across identical covers.
2. **Guided Start → Stop Repair Flow (Native Fallback)**: Open **Settings → System → Repairs** and click **Fix** on the issue card to launch the built-in **Guided Start → Stop** Repair Flow (times closing and opening separately using dedicated **Start closing** / **Start opening** and **Stop** buttons under a `330 s` failsafe with pre-Stop cutoff/interruption rejection, post-run end-stop confirmation, `WHO = 14` actuator lock and active/queued calibration checks, and `100 %` open anchoring on **Save** — or lets you enter exact manual travel times or click **Reset** to return to default).
3. Alternatively, call `myhome.set_cover_travel_time` with the cover's measured travel times or `myhome.reset_cover_travel_time`.

### How it clears
Automatically deleted (and any calibration persistent notification dismissed) as soon as you save a calibration, assign a shared cover profile, or set complete directional (opening and closing) travel-time overrides in the **MyHOME** panel (**Covers · WHO 2 → Calibration**), or as soon as the cover's travel times are saved manually (`source: "manual"`), re-calibrated cleanly, reset to default, or when the cover entity is removed, promoted to native `Dimension 10` positioning, or added to **Ignored addresses**.


