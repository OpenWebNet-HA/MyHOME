# Lights & Dimmers (WHO = 1)

The **MyHOME** integration provides full control for on/off actuators, dimmers, and tunable white / RGB fixtures operating on OpenWebNet **WHO = 1**.

In v2, setup and management are **100% UI-first**: lighting fixtures are automatically discovered over the SCS bus, and capabilities such as dimming, colour temperature, and colour modes are learned dynamically from bus telemetry.

---

## 🚀 Auto-Discovery

When your gateway connects to Home Assistant:

1. **Dynamic Bus Discovery**: The integration listens to OpenWebNet `WHO = 1` frames and scans active addresses.
2. **Device & Entity Creation**: Each physical lighting actuator (`WHERE = 1..99` or area/point addresses `WHERE = 01..9999`) is registered as a Home Assistant `light` entity linked to the gateway device. An area-0 point with PL 1..9 is addressed in two digits (`04` for A=0 PL=4): the gateways refuse the 4-digit spelling `0004` and report the point as `04`, so `where: "0004"` in `myhome.yaml` is resolved to `04` with a one-time warning, and an entity created under `0004` is moved to `04` at startup (#147). Other 4-digit addresses (`0015`, `0209`, `1015`) are used as typed.
3. **UI Customization**: Rename lights, assign them to Areas (e.g. *Kitchen*, *Living Room*), or customize icons directly in the Home Assistant UI (**Settings → Devices & Services → Entities**).

---

## 🎨 Dynamic Capability Learning (v2 Engine)

Unlike legacy configurations that required manual flags (such as `dimmable: True`), v2 dynamically learns each fixture's capabilities directly from OpenWebNet bus traffic:

* **On / Off**: All discovered fixtures initially support standard switching (`turn_on`, `turn_off`).
* **Brightness / Dimming**: When the actuator reports a brightness frame (`Dimension = 1`) or a coarse dimmer preset (`WHAT = 2..10`, mapped to BTicino's non-linear `1, 10, 20, 30, 40, 50, 60, 75, 100 %` curve), the integration unlocks the brightness slider in Home Assistant.
* **A dimmer that is on at exact level 0**: a dimmer can be on and report level `0` (live, an `F418` behind an `F461` and an `F455`: status `*1*2*0010##`, level `*#1*0010*1*100*10##`). The same frame is how an `MH200` reports an off with a ramp (`*#1*62*1*100*2##` and no off status; asked for its status it answers `*1*0*62##`). So a `Dimension 1` level `0` that follows an "on" status of the light is verified with one status request (`*#1*<where>##`): answered "on" (`*1*1*<where>##` or `*1*2*<where>##`), the dimmer is shown **on at the lowest level (1 %)** and stays so at every later level `0`, verified again in the background at most every 30 s; a request closed without an "on" status means off; a request that could not be made (not written, refused with a NACK, or not closed within 20 s) leaves a dimmer already confirmed on as it is, and any other level `0` off. Until the answer the level `0` is shown on only when the "on" status is at most 2 s old. At most 3 such requests in 30 s for one light; beyond that a level `0` is off, as before. Unchanged: the off status (`*1*0*<where>##`), a `Dimension 4` level `0` (`*#1*0010*4*100*5##`) and a `Dimension 1` level `0` with no "on" status before it mean off. A switch-off from Home Assistant ends the "on" status. A plain "on" (`*1*1*<where>##`) that answers the status request confirms the dimmer **on at 1 %**; an "on" status that arrives after the request has ended is the light's own status: it shows the light on, at the last known level instead of 0 % for a plain "on", and the next level `0` is asked about again. Captures: `tests/fixtures/traces/dimmer_on_at_level_0_2026_11_20`.
* **Colour Temperature (Tunable White)**: When a DALI or SCS gateway reports colour temperature telemetry (`Dimension = 14`), Home Assistant exposes mireds/Kelvin colour temperature control.
* **HSV / RGB Colour**: Telemetry reporting hue and saturation (`Dimension = 12`) dynamically enables the Home Assistant colour picker.
* **Additive Retention**: Capabilities are **added, never removed**. A DALI DT8 driver reporting both dimensions `12` and `14` ends up with `supported_color_modes: [hs, color_temp]`, and its active `color_mode` smoothly tracks incoming bus frames.

---

## ⚙️ Dimmer Transition Modes (UI Options)

You can customize how dimming transitions are executed globally via the integration's UI Options:

1. Navigate to **Settings → Devices & Services → MyHOME**.
2. Click **Configure**.
3. Select your preferred **Dimmer Transition Mode**:
    - **`software_stepped`** (*Default / Recommended*): Home Assistant manages incremental step fading, providing smooth transitions across all actuators.
    - **`native`**: Lets the physical hardware dimmer module perform its internal hardware fade ramp.

---

## ⏱️ Native Bus Timers (Temporized Lights)

MyHOME light actuators feature built-in hardware timers on the SCS bus. Running timers directly in hardware guarantees lights turn off even if Home Assistant restarts, reloads, or experiences network interruptions.

You can trigger native hardware timers using the `myhome.turn_on_timed` service in automations or Developer Tools:

```yaml
action: myhome.turn_on_timed
target:
  entity_id: light.hallway_light
data:
  duration: 120   # Turn on and automatically turn off after 2 minutes (0.5–918000 s)
```

---

## 🔒 Actuator Lock (`WHO = 14`) & Echo-Confirmed State

Each point-to-point `WHO = 1` light and switch on gateways that accept outbound `WHO = 14` commands includes **Lock** (`*14*0*<WHERE>##`) and **Unlock** (`*14*1*<WHERE>##`) configuration buttons on its device page (omitted and pruned on `F450` and `F455`, which reject outbound `WHO = 14` before the bus, unless delegated to a capable shared-bus secondary) and stays synchronized with physical bus state even when locked ([#976](https://github.com/OpenWebNet-HA/MyHOME/issues/976)):

* **Bidirectional `actuator_locked` Tracking**: Because tested OpenWebNet gateways reject `*#14*<WHERE>##` status queries with NACK (or stall silently on `MH202`) and several gateways/actuators (`MH201` `3.3.6`, `H4684`, `MH200`, `F453`, `F453AV`, legacy `MH200N` relays, `F422` `#4#II` local-bus interfaces) do not echo inbound `WHO = 14` on `*99*1##`, Home Assistant tracks `actuator_locked` from both inbound non-translation `*14*0/1*...##` events (including passive reception on `F455`) and `*#*1##`-acknowledged outbound `*14*0/1*...##` commands (`button.<name>_lock` / `unlock`, `myhome.send_message`, scenes, and automations, across published `WHO_1.pdf` §4.2 point, Area `00` / `1`–`9` / `100`, and General `0` scopes — plus defensive resolution of configured `#G` groups — isolated per `#4#<Int>` local-bus interface per §2.3). Once observed, `actuator_locked: true | false` is exposed in `extra_state_attributes` and soft-restored across Home Assistant restarts, including when saved while `unavailable` (`*#*0##` NACKs are ignored).
* **Non-Optimistic Parameterized Confirmation**: Plain `turn_on` / `turn_off` as well as parameterized writes — brightness (`Dimension 1` and coarse `WHAT = 2..10`), HSV/RGB colour (`Dimension 12`), colour temperature (`Dimension 14`), native hardware transitions, `myhome.turn_on_timed`, and step 1 of `software_stepped` fades (which anchors its `2.5 s` first-echo window on socket delivery rather than queue enqueue so `LightEchoWatchdog`'s `1.5 s` read-back can confirm dropped echoes, and sends a single target write when `actuator_locked: true`) — update Home Assistant state only when confirmed by the actuator's bus echo (`~90–330 ms`). Moving a brightness/colour slider on a locked dimmer produces **zero UI bounce** and fires **zero `state_changed` events** to automations or `expose:` follower entities, even on cold boot before `WHO = 14` has been seen.
* **Dimension-Aware Read-Back (`LightEchoWatchdog`)**: If an acknowledged point-to-point command receives no matching event echo within `1.5 s` (e.g. under `F455` burst load) and the endpoint is not known to be locked, the gateway reads back `*#1*<WHERE>##` together with any written dimension (`Dimension 1` brightness, `Dimension 12` HSV, or `Dimension 14` colour temperature), recovering dropped echoes without leaving stale slider values ([#964](https://github.com/OpenWebNet-HA/MyHOME/pull/964), [#976](https://github.com/OpenWebNet-HA/MyHOME/issues/976)).
* **State-Diff Self-Healing & Poll/Sweep Preservation**: Outbound commands still transmit when `actuator_locked: true` because physical actuator lock RAM resets on a mains power cycle. Since locked 2nd-gen actuators (`F411/4`, `F418U2`) continue answering `*#1*<WHERE>##` / `*#1*<WHERE>*1##` status reads (including `F418` `Dimension 4` replies while OFF) with their frozen state, startup sweeps (`*#1*0##`), shared-bus peer sweeps, and status polls preserve a restored `actuator_locked: true` even when the reported state differs from stale restored state. `actuator_locked` clears to `false` only on live (non-poll, non-sweep) point-to-point non-translation `WHO = 1` state changes — including live `F418` coarse-preset → `Dimension 1` brightness refreshes.

---

## 💡 Lighting Groups (SCS & DALI Groups)

In MyHOME systems, lighting actuators can be grouped physically via configurators or MyHOME Suite into **SCS Groups** (`WHERE = #1` through `#255`), which is also the standard mechanism used to group fixtures on DALI gateway interfaces such as the **F429G**.

### Approach 1: Home Assistant Native Light Groups (Recommended)
For Home Assistant installations, **managing lighting groups software-side using Home Assistant's native Light Group helper (`light.group`) is the officially recommended approach**:

1. **No Protocol Discovery**: The OpenWebNet protocol provides no mechanism to query the gateway for group memberships (there is no command to ask *"which lights belong to Group #1?"*).
2. **Preventing Desynchronization**: On many physical gateways and area configurations, individual actuators do not emit status updates after executing group commands on the bus. Exposing hardware groups directly would cause individual entity states in Home Assistant to drift out of sync. Home Assistant Light Groups avoid this by maintaining 100% accurate aggregate state tracking across all members.
3. **Cross-Technology Support**: Home Assistant Light Groups allow combining DALI fixtures, standard F411 relays, F418 dimmers, and third-party smart bulbs (Zigbee, Hue, etc.) into a unified group entity.

#### How to Configure in Home Assistant
1. In Home Assistant, go to **Settings → Devices & Services → Helpers**.
2. Click **Create Helper → Group → Light Group**.
3. Name your group (e.g. *Living Room DALI Lights*) and select all discovered member lights.

---

### Approach 2: Physical SCS Hardware Groups (`where: '#G'`) via `myhome.yaml`
If your actuators are physically configured into an SCS group (e.g. `WHERE = #1` programmed via physical configurators or MyHOME_Suite) and you prefer Home Assistant to transmit single group frames directly on the bus, declare the group under `light:` in `/config/myhome.yaml` (nested under your gateway's `<MAC>:` key on multi-gateway setups):

```yaml
# /config/myhome.yaml
light:
  living_room_group:
    where: '#1'
    name: Living Room Group
    members:
      - '11'
      - '12'
      - '13'
```

* **With `members:` list**: Home Assistant tracks individual member states and calculates an accurate aggregate state (on/off and brightness).
* **Without `members:` list**: The entity operates in `assumed_state: true`, rendering separate On and Off buttons.

---

### Synchronizing Physical Wall Switches (SCS Group Buttons)
If you have physical BTicino wall switches configured to trigger an SCS group (e.g. `WHERE = #1`), the integration automatically dispatches a bus event named `myhome_group_light_event` whenever a group frame with a state (`on` / `off`) is intercepted on the SCS bus; `myhome_area_light_event` and `myhome_general_light_event` do the same for an area and the general address. A relative dim step to the scope (`*1*30*#1##` / `*1*31*#1##`, also `*1*30#2#100*#1##`) fires no event, as it does not say whether the lights are on; it only triggers the member re-sync. The WHO 2 counterparts for shutters are described under [Bus Events for Scope Commands](covers.md#bus-events-for-scope-commands-myhome__automation_event). You can keep your Home Assistant Light Group perfectly synchronized with a simple automation:

```yaml
alias: "Sync MyHOME Group 1 Wall Switch"
trigger:
  - platform: event
    event_type: myhome_group_light_event
    event_data:
      group: 1
action:
  - service: light.turn_{{ trigger.event.data.event }}
    target:
      entity_id: light.living_room_dali_lights
```

### Wireless OpenZigBee Toggle Senders (`myhome_zigbee_light_event`)
On USB OpenZigBee gateways (`BTicino 3578` / `Legrand 088328`), battery-powered wireless switches and senders emit `WHO = 1`, `WHAT = 32` toggle events (`*1*32*<ADDR><UNIT>#9##`) when pressed (`ownkb:record:r000288`). Because wireless senders are not controllable actuators and may sleep, they are never auto-discovered as `light` entities or polled. Instead, the integration fires `myhome_zigbee_light_event` onto the Home Assistant event bus with `message`, `where`, `event: "toggle"`, `gateway_mac`, and (when attached to a config entry) `entry_id`:

```yaml
alias: "React to OpenZigBee wireless toggle"
trigger:
  - platform: event
    event_type: myhome_zigbee_light_event
    event_data:
      where: "32818401#9"
      event: "toggle"
action:
  - service: light.toggle
    target:
      entity_id: light.hallway
```

### Simultaneous Hardware Broadcasts (Eliminating Sequential Pacing)
If you have a large DALI group and want to broadcast a simultaneous color temperature or dimming level across all ballasts in a single on-wire frame (avoiding sequential command pacing), you can send an OpenWebNet frame directly using `myhome.send_message`:

```yaml
# Example: Broadcast 153 mireds (6500K) to SCS Group #1 via DALI interface
action: myhome.send_message
data:
  message: "*#1*#1*#14*153##"
```

---

## ☀️ Adaptive & Circadian Lighting

MyHOME seamlessly supports circadian and adaptive lighting automations using the [Adaptive Lighting](https://github.com/basnijholt/adaptive-lighting) custom integration.

Because OpenWebNet operates over a 9,600-baud SCS physical bus, running automated circadian dimmers requires tuning transition steps and adaptation intervals to avoid bus saturation.

For detailed configuration recommendations, DALI-2 tunable white setup, and group handling, see the [Adaptive Lighting Recipe](../recipes/adaptive_lighting.md).

---

## 🌙 Hardware-Coupled Sensors & Twilight Curfew Control

Physical twilight sensors or contact interfaces (e.g. BTicino 3477) configured with the same SCS address as an actuator relay switch on automatically at dusk on the wire.

To add intelligent bedtime curfews, companion light synchronization, or decouple the sensor into Home Assistant, see the [Hardware-Coupled Sensors Guide](../guides/hardware-coupled-sensors.md).

---

## 🔄 Legacy YAML Note

> [!NOTE]
> If you are upgrading from legacy v0.9 installations and still have manual `light:` blocks in `/config/myhome.yaml`, please refer to the [v0.9.4 Legacy Light Documentation](https://openwebnet-ha.github.io/MyHOME/0.9.4/configuration/lights/) or the [Legacy YAML Migration Guide](../migration/legacy-yaml.md). In v2, all lights are managed dynamically via Home Assistant's native registry.

