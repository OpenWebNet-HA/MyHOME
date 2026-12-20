# Use Cases

End-to-end scenarios that show what the integration is for, each with the configuration or automation that makes it work. Dashboard-side examples are in [Lovelace Recipes](lovelace_recipes.md); the service reference is in [Services](services.md).

## 1. Bring an existing MyHOME plant into Home Assistant without reprogramming it

The usual starting point: a house wired with SCS actuators and a gateway (F454, MyHOMEServer1, MH200N…) that was configured years ago by an installer.

1. Add the integration; the gateway is found by SSDP or entered by IP. Enter the OpenWebNet password.
2. Lights, covers, thermostats and audio zones are created from the bus as they report. Press **Sweep Bus** on the [bus-monitor card](bus_monitor.md) to hydrate everything at once.
3. Give the discovered entities their names in `myhome.yaml` (optional): the file only adds names, device classes and options — it never replaces discovery.

```yaml
# /config/myhome.yaml
"00:03:50:81:22:33":
  light:
    living_room:
      where: "12"
      name: "Living Room"
      dimmable: true
  switch:
    garden_socket:
      where: "34"
      name: "Garden socket"
      class: outlet
  cover:
    kitchen_blind:
      where: "25"
      name: "Kitchen Blind"
      travel_time: 22
```

Nothing on the gateway changes; the installer's scenarios keep working alongside Home Assistant.

## 2. Physical scenario buttons drive non-MyHOME devices

A CEN+ wall pushbutton (for example an L4652/2 with a 3477 interface) toggles a Zigbee lamp and, on a long press, starts a vacuum. CEN / CEN+ devices are stateless, so this uses **device triggers** — no YAML beyond the automation.

```yaml
automation:
  - alias: Hall button - short press toggles the floor lamp
    trigger:
      - platform: device
        domain: myhome
        device_id: <device id of the CEN+ module>
        type: pushbutton_short_press
        subtype: button_1
    action:
      - service: light.toggle
        target:
          entity_id: light.floor_lamp_zigbee

  - alias: Hall button - long press starts the vacuum
    trigger:
      - platform: device
        domain: myhome
        device_id: <device id of the CEN+ module>
        type: pushbutton_long_press
        subtype: button_1
    action:
      - service: vacuum.start
        target:
          entity_id: vacuum.ground_floor
```

Rotary dials (`rotary_cw_slow`, `rotary_ccw_fast`, …) work the same way — see [CEN & CEN+](cen_cenplus.md) for the nine CEN / CEN+ trigger types (plus the three gateway-level centralized shutter triggers) and the dimming example.

## 3. Shutters that report a real position

Timed shutter actuators (F411/4, LN4661M2 without encoder) do not know where the shutter is. The integration estimates the position from the travel time, so the estimate is only as good as the number.

- Open the cover's **Calibration** view in the **MyHOME** panel (via the timed cover device's configuration link or **MyHOME → Covers · WHO 2 → Calibration**), or run `myhome.calibrate_cover`. The two travel times are stored and shown as `travel_time_down` / `travel_time_up` attributes.
- On an MH200 / MH200N, or when the actuator is at a configurator run-time cut-off (60 s, 120 s, …), measure the travel times with a stopwatch and save the numbers with `myhome.set_cover_travel_time`.

With the times right, `cover.set_cover_position` and the position slider behave like a positional actuator:

```yaml
automation:
  - alias: Sun shading - half close the south blinds at noon
    trigger:
      - platform: sun
        event: sunrise
        offset: "06:00:00"
    condition:
      - condition: numeric_state
        entity_id: sensor.outdoor_temperature
        above: 26
    action:
      - service: cover.set_cover_position
        target:
          entity_id:
            - cover.living_room_south
            - cover.kitchen_south
        data:
          position: 50
```

Position-reporting actuators (dimension 10, `advanced: true`) skip all of this: they are exact out of the box.

## 4. Lights that switch off by themselves — even if Home Assistant is down

`myhome.turn_on_timed` programs the actuator's own timer, so the light goes out on the bus without a Home Assistant `delay:` that a restart would lose.

```yaml
automation:
  - alias: Cellar light - 10 minutes after the door opens
    trigger:
      - platform: state
        entity_id: binary_sensor.cellar_door
        to: "on"
    action:
      - service: myhome.turn_on_timed
        target:
          entity_id: light.cellar
        data:
          duration: 600
```

The same service accepts `switch` entities (a socket, a fan).

## 5. Whole-house multiroom audio with Music Assistant { #music-assistant }

The F441 / F441M analog matrix plays whatever is on its inputs. Map one or more network decoders (a Squeezelite, WiiM, or Cambridge Audio DLNA DMR player per input) in the options flow (**Configure**, one row per decoder: entity, source input, pre-gain), and name the sources wired to the matrix. Every audio zone advertises `GROUPING` and (with decoders configured) `PLAY_MEDIA`:

- **Synchronized Multi-Room Grouping**: In Music Assistant, grouping multiple MyHOME zones streams once to the leader, while the integration automatically routes the other rooms' physical matrix environments to the leader's source and powers on their room amplifiers.
- **Hardware-level zero latency**: Because all grouped rooms listen to the same analog source on the matrix, there is zero audio drift or echo between rooms.
- **Independent stream isolation**: Two decoders allow two independent streams at once in different environments. Starting a stream or joining a zone in an environment already occupied by another stream is cleanly prevented with an environment isolation error.
- **Backend Stream Compatibility (DLNA DMR)**: Cambridge Audio streamers (CXN, CXN V2, Edge NQ, Evo, etc.) reject direct HTTP stream URLs when using the native `cambridge_audio` integration. Configure them via Home Assistant's built-in **DLNA Digital Media Renderer** integration for smooth streaming.
- **Passive Stream & Metadata Tracking**: Start Spotify Connect or internet radio directly in the streamer's mobile app; any zone switched on to that source automatically mirrors track title, artist, album art, and transport state.

Details, gain-staging notes, and protocol reference frames are in [Sound System](media_player.md).

## 6. Heating with a central unit, controlled from Home Assistant

A 3550 (`#0`) or 4695 (`#0#1`) central unit is exposed as a `climate` entity with `central: true`; its zones are individual climates. Set the season or switch everything off from an automation while the wall unit keeps its weekly program:

```yaml
automation:
  - alias: Heating off when everyone has left
    trigger:
      - platform: state
        entity_id: group.family
        to: not_home
        for: "00:30:00"
    action:
      - service: climate.set_hvac_mode
        target:
          entity_id: climate.central_unit
        data:
          hvac_mode: "off"

  - alias: Bathroom warmer before the alarm clock
    trigger:
      - platform: time
        at: "06:15:00"
    action:
      - service: climate.set_temperature
        target:
          entity_id: climate.bathroom
        data:
          temperature: 22.5
```

External probes (3455 behind an L4577, `WHERE ≥ 100`) appear as temperature sensors and push their readings on their own; nothing polls them.

## 7. Arm the alarm when the house is empty

The MyHOME `alarm_control_panel` is read-only: the central unit rejects WHO 5 arm/disarm frames, so arming goes through the AUX frame your installer programmed it to act on. Wrap the two in a template alarm panel (see [alarm](alarm.md#arming-and-disarming)) and arm that one. The frames carry no user code; the central unit's own code stays on the keypad. Central units refuse to arm with an open zone; watch the bus-monitor card if an automation seems to do nothing.

```yaml
automation:
  - alias: Arm away when the last person leaves
    trigger:
      - platform: state
        entity_id: group.family
        to: not_home
        for: "00:10:00"
    action:
      - service: alarm_control_panel.alarm_arm_away
        target:
          entity_id: alarm_control_panel.home_alarm
```

## 8. Energy dashboard from the F520 / F521 meters

Energy meters (WHO 18) create an instantaneous power sensor and a total energy sensor (today / month counters exist but are disabled by default). Add the total energy sensor to **Settings → Dashboards → Energy** as grid consumption; the state class `total_increasing` gives the dashboard everything it needs. For a live power gauge, `myhome.start_sending_instant_power` requests a burst of readings from a meter that otherwise reports slowly.

## 9. Diagnose a plant remotely

Someone reports "the kitchen light does not react". Ask them for:

1. **Sweep Bus** then **`💾 Export Trace`** / **`📋 Copy Trace`** on the card, or **Download diagnostics** on the integration — both carry the last 500 frames, the gateway identity and the queue state, with passwords redacted.
2. A raw command sent from the card's **Send frame** bar (administrators only) — `*1*1*12##` — while watching whether the actuator answers with `*1*1*12##` or the gateway with a NACK.

The [troubleshooting guide](troubleshooting.md) maps the usual symptoms to what the trace shows.

## 10. Whole-house & secondary bus shutter automations (the BTicino way)

When closing many shutters together at sunset, targeting a dozen individual cover entities causes Home Assistant to dispatch commands concurrently. Behind an F422 interface, sending rapid consecutive point-to-point commands overloads the interface FIFO buffer, causing un-acknowledged shutters to stall open.

Instead, declare a **General scope cover** (`where: "0"`, with `interface:` if on a secondary bus) in `myhome.yaml`:

```yaml
# /config/myhome.yaml
"00:03:50:81:22:33":
  cover:
    all_shutters_east:
      where: "0"
      interface: "02"
      name: "All East Shutters"
```

In your automation, trigger this single entity:

```yaml
automation:
  - alias: Close Windows at Sunset
    triggers:
      - trigger: sun
        event: sunset
        offset: "00:30:00"
    actions:
      - action: cover.close_cover
        target:
          entity_id: cover.all_shutters_east
```

The integration emits a single native OpenWebNet broadcast frame (`*2*2*0#4#02##`). All actuators energize simultaneously in total synchrony with zero bus queue latency and zero dropped frames. No artificial `delay:` or manual `cover.stop_cover` is needed—actuators stop cleanly on their own limit switches.

## 11. Decoupled bathroom extractor fan with smart overrun & humidity boost (single F411 contact)

In traditional BTicino MyHome wiring, bathroom extractor fans are often configured as hardware slaves (`M=SLA` or off-delay `M=1..4`) sharing the exact same `A` and `PL` address as the bathroom light actuator. While this turns the fan on whenever the light turns on, an actuator in `M=SLA` cannot be commanded independently by Home Assistant without also turning the light on, because both physical relays listen to the identical OpenWebNet `A*PL` broadcast telegram.

Instead of wasting a second contact and wiring two relays in parallel, **decouple the fan contact on your F411** by giving it its own distinct Point address:

- **Output 1 (Light)**: `A=1, PL1=1`, `M = [empty]` (Address `11`, auto-discovered as `light.bathroom_light`).
- **Output 2 (Fan)**: `A=1, PL2=2`, `M = [empty]` (Address `12`, declared under `switch:` in `/config/myhome.yaml` as `switch.bathroom_fan` — unconfigured `WHO = 1` addresses auto-discover as `light.*` — and optionally shown as a Fan via Home Assistant's **Show As** setting).

Home Assistant now coordinates the master/slave link with far more flexibility than hardware configurators:

- When the bathroom light is turned on at the wall switch, Home Assistant immediately turns on the fan.
- When the light is turned off, Home Assistant engages an overrun timer (e.g. 10 minutes) using `myhome.turn_on_timed` so the fan automatically switches off at the bus hardware level even if Home Assistant restarts.
- Because the fan has its own address, Home Assistant can also trigger high-humidity purges or boost ventilation independently without turning on the ceiling light.

```yaml
automation:
  - alias: "Bathroom Fan - Follow Light with Overrun"
    id: bathroom_fan_follow_light
    mode: restart
    triggers:
      - trigger: state
        entity_id: light.bathroom_light
        to: "on"
      - trigger: state
        entity_id: light.bathroom_light
        to: "off"
    actions:
      - choose:
          # Light turned ON -> Start Fan
          - conditions:
              - condition: state
                entity_id: light.bathroom_light
                state: "on"
            sequence:
              - action: switch.turn_on
                target:
                  entity_id: switch.bathroom_fan

          # Light turned OFF -> Run fan for 10 min using native bus timer, then turn OFF
          - conditions:
              - condition: state
                entity_id: light.bathroom_light
                state: "off"
            sequence:
              - action: myhome.turn_on_timed
                target:
                  entity_id: switch.bathroom_fan
                data:
                  duration: 600

  - alias: "Bathroom Fan - High Humidity Purge"
    id: bathroom_fan_humidity_purge
    triggers:
      - trigger: numeric_state
        entity_id: sensor.bathroom_humidity
        above: 70
    actions:
      - action: switch.turn_on
        target:
          entity_id: switch.bathroom_fan
```

## 12. Alert when a MyHOME gateway goes offline or reconnects

Every MyHOME gateway device (standalone LAN, shared-bus primary, secondary, warm standby, and USB/serial OpenZigBee `3578`) exposes an enabled-by-default **`Connected since`** diagnostic timestamp sensor (`sensor.<gateway>_connected_since`). Because it follows *that* gateway's own grace-filtered availability — never masked by a warm standby — it transitions to `unavailable` whenever the gateway drops past the 60-second grace period, refuses authentication, or fails to come up at boot, and updates to the new UTC connection time as soon as the session reconnects (including brief `< 60 s` reconnects).

The example below also handles a Home Assistant restart while the gateway is already offline (via a `homeassistant` `start` trigger) and guards the recovery branch against short `< 60 s` `unavailable` transitions such as an integration reload:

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

On a shared bus, add a matching trigger for your warm standby's `Connected since` sensor so you know if the backup gateway drops before you ever need failover. To track how often a gateway reconnects over time (even across short `< 60 s` drops), enable the gateway device's disabled-by-default **`Event connections`** diagnostic counter (`sensor.<gateway>_event_connections`). See [Gateways & Connection → Gateway Diagnostic Sensors](gateways.md#gateway-diagnostic-sensors).

