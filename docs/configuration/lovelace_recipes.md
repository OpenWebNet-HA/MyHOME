# 🎨 Lovelace Dashboard Recipes & Showcase

A curated collection of production-tested Home Assistant dashboard recipes, dynamic cards, and templates designed specifically for Legrand & BTicino **MyHOME (OpenWebNet)** installations.

Because MyHOME bus installations typically encompass dozens of lighting actuators, cover interfaces, heating zones, and multiroom audio zones, maintaining clean, mobile-friendly dashboards is critical. These recipes showcase modern UI patterns like auto-collapsing active groups, auto-entities filtering, and live diagnostic monitoring.

---

## 💡 Recipe 1: Dynamic Auto-Collapsing Active Lights Card

When you have 30 to 80+ light actuators across your home, showing a static list of all lights clutters your screen. This card automatically stays hidden when all lights are off, and dynamically expands to show **only the lights currently turned ON**.

```yaml
type: conditional
conditions:
  - condition: state
    entity: light.all_lights   # Or any group representing all lights
    state_not: 'off'
card:
  type: custom:auto-entities
  card:
    type: entities
    title: 💡 Active Lights
    show_header_toggle: true
    state_color: true
  filter:
    include:
      # Automatically captures ANY light created by the MyHOME integration that is ON
      - integration: myhome
        domain: light
        state: 'on'
    exclude:
      - entity_id: light.all_lights
      - entity_id: light.group_*
  show_empty: false
```

> [!TIP]
> **Why `integration: myhome` is best practice:**  
> Using `integration: myhome` makes the card completely independent of entity naming. Whether your lights are named `light.sdomoticabticino2`, `light.keuken_spots`, or renamed in the UI, this card never breaks!

---

## 🔊 Recipe 2: Dynamic Multiroom Audio Zone Player

For installations equipped with BTicino `WHO = 16` / `WHO = 22` sound systems (F441, F441M audio matrices, F500/F500N tuners, 3484 amplifier nodes). This showcase provides three dashboard patterns:

1. **Auto-Collapsing Active Speakers Card**: A dynamic overview panel that automatically stays hidden when music is off and expands into interactive player cards whenever any room starts playing.
2. **Dedicated Multi-Room Audio View (Sections Layout)**: A comprehensive whole-home audio control page organized by floor/zone with 1-tap matrix source selector chips (`Radio`, `Streamer`) and master power toggles.
3. **Stock Lovelace Alternative**: Built-in Home Assistant cards requiring zero custom components.

---

### Pattern A: Dynamic Auto-Collapsing Active Speakers Card

Add this card to your main overview dashboard. It uses `custom:auto-entities` to monitor all MyHOME audio zones and automatically renders a compact tile card per zone, named after the zone, with transport buttons and a live volume slider whenever a zone is `playing` or `on`:

```yaml
type: custom:auto-entities
card:
  type: vertical-stack
  title: 🔊 Active Speakers
card_param: cards
show_empty: false
filter:
  include:
    - integration: myhome
      domain: media_player
      state: '/^(playing|on)$/'
      options:
        type: tile
        icon: mdi:speaker
        state_content:
          - state
          - media_title
          - volume_level
        features_position: bottom
        features:
          - type: media-player-playback
            controls:
              - media_previous_track
              - media_play_pause
              - media_next_track
          - type: media-player-volume-slider
```

> [!TIP]
> **Why tile cards?** Each card is named after its zone (the entity's friendly name), so several playing zones are easy to tell apart. `use_media_info` on the Mushroom media player card replaces the zone name with the track title, so two zones playing the same source look identical. Tile cards and their features are built into Home Assistant, so only `custom:auto-entities` is required. To use your own room names, replace the single `include` entry with one entry per zone (`entity_id: media_player.<zone>`) and add `name:` to its `options`.

> [!TIP]
> **Why `show_empty: false` matters:**  
> When no music is playing throughout your home, this entire card collapses and takes up zero vertical screen space.

---

### Pattern B: Dedicated Multi-Room Audio Control View (Sections Layout)

For a dedicated whole-home music dashboard (e.g. `/lovelace/audio`), Home Assistant's modern **Sections** layout allows organizing zones by floor or area.

Each section includes:

* **Interactive Source Selector Chips**: Tap to route the BTicino matrix to physical sources (e.g. `Radio`, `Streamer`). The chip illuminates amber when that source is active.
* **All-Off Master Chip**: A one-tap red power button to turn off all amplifiers on that floor.
* **Full-Width Room Players**: Independent volume adjustments and transport controls for every amplifier.

```yaml
type: sections
title: Audio
path: audio
icon: mdi:speaker-multiple
max_columns: 3
sections:
  # ==========================================
  # Ground Floor Section
  # ==========================================
  - type: grid
    cards:
      - type: heading
        heading: Ground Floor
        icon: mdi:home-floor-0

      # Quick Source Selector & All-Off Action Bar
      - type: custom:mushroom-chips-card
        alignment: justify
        chips:
          # Matrix Source 1: Tuner / Radio
          - type: template
            entity: media_player.kitchen_sound
            icon: mdi:radio
            content: Radio
            icon_color: >-
              {{ 'amber' if state_attr(entity, 'source') == 'Radio' else 'disabled' }}
            tap_action:
              action: perform-action
              perform_action: media_player.select_source
              target:
                entity_id: media_player.kitchen_sound
              data:
                source: Radio

          # Matrix Source 2: Hi-Fi Streamer
          - type: template
            entity: media_player.kitchen_sound
            icon: mdi:cast-audio
            content: Streamer
            icon_color: >-
              {{ 'amber' if state_attr(entity, 'source') == 'Streamer' else 'disabled' }}
            tap_action:
              action: perform-action
              perform_action: media_player.select_source
              target:
                entity_id: media_player.kitchen_sound
              data:
                source: Streamer

          # Master Power Off for this floor
          - type: template
            icon: mdi:power
            icon_color: red
            tap_action:
              action: perform-action
              perform_action: media_player.turn_off
              target:
                entity_id:
                  - media_player.kitchen_sound
                  - media_player.dining_room_sound
                  - media_player.living_room_sound

      # Ground Floor Room Players
      - type: custom:mushroom-media-player-card
        entity: media_player.kitchen_sound
        name: Kitchen
        icon: mdi:speaker
        use_media_info: true
        show_volume_level: true
        media_controls:
          - on_off
          - previous
          - play_pause_stop
          - next
        volume_controls:
          - volume_mute
          - volume_set
          - volume_buttons
        grid_options:
          columns: full

      - type: custom:mushroom-media-player-card
        entity: media_player.dining_room_sound
        name: Dining Room
        icon: mdi:speaker
        use_media_info: true
        show_volume_level: true
        media_controls:
          - on_off
          - previous
          - play_pause_stop
          - next
        volume_controls:
          - volume_mute
          - volume_set
          - volume_buttons
        grid_options:
          columns: full

      - type: custom:mushroom-media-player-card
        entity: media_player.living_room_sound
        name: Living Room
        icon: mdi:speaker
        use_media_info: true
        show_volume_level: true
        media_controls:
          - on_off
          - previous
          - play_pause_stop
          - next
        volume_controls:
          - volume_mute
          - volume_set
          - volume_buttons
        grid_options:
          columns: full

  # ==========================================
  # First Floor Section
  # ==========================================
  - type: grid
    cards:
      - type: heading
        heading: First Floor
        icon: mdi:home-floor-1

      - type: custom:mushroom-chips-card
        alignment: justify
        chips:
          - type: template
            entity: media_player.master_bedroom_sound
            icon: mdi:radio
            content: Radio
            icon_color: >-
              {{ 'amber' if state_attr(entity, 'source') == 'Radio' else 'disabled' }}
            tap_action:
              action: perform-action
              perform_action: media_player.select_source
              target:
                entity_id: media_player.master_bedroom_sound
              data:
                source: Radio

          - type: template
            entity: media_player.master_bedroom_sound
            icon: mdi:cast-audio
            content: Streamer
            icon_color: >-
              {{ 'amber' if state_attr(entity, 'source') == 'Streamer' else 'disabled' }}
            tap_action:
              action: perform-action
              perform_action: media_player.select_source
              target:
                entity_id: media_player.master_bedroom_sound
              data:
                source: Streamer

          - type: template
            icon: mdi:power
            icon_color: red
            tap_action:
              action: perform-action
              perform_action: media_player.turn_off
              target:
                entity_id:
                  - media_player.master_bedroom_sound
                  - media_player.master_bathroom_sound

      - type: custom:mushroom-media-player-card
        entity: media_player.master_bedroom_sound
        name: Master Bedroom
        icon: mdi:speaker
        use_media_info: true
        show_volume_level: true
        media_controls:
          - on_off
          - previous
          - play_pause_stop
          - next
        volume_controls:
          - volume_mute
          - volume_set
          - volume_buttons
        grid_options:
          columns: full

      - type: custom:mushroom-media-player-card
        entity: media_player.master_bathroom_sound
        name: Master Bathroom
        icon: mdi:speaker
        use_media_info: true
        show_volume_level: true
        media_controls:
          - on_off
          - previous
          - play_pause_stop
          - next
        volume_controls:
          - volume_mute
          - volume_set
          - volume_buttons
        grid_options:
          columns: full
```

---

### Pattern C: Stock Lovelace Alternative (Zero Custom Cards)

If you prefer not to install custom frontend cards via the Home Assistant Marketplace or HACS, you can use Home Assistant's built-in cards:

#### Option 1: Native Tile Card with Controls
```yaml
type: tile
entity: media_player.kitchen_sound
name: Kitchen Audio
features:
  - type: media-player-volume-slider
  - type: media-player-playback
```

#### Option 2: Native Media Control Card
```yaml
type: media-control
entity: media_player.kitchen_sound
```

#### Option 3: F500 / F500N FM Radio Tuner Control Card (Stock Cards Only)
When *Source N is a tuner* is ticked in the gateway Options, you get a `media_player`, a manual MHz `number` input, and `Seek up` / `Seek down` buttons on the `Audio Source` device:

```yaml
type: vertical-stack
cards:
  - type: media-control
    entity: media_player.fm_radio
  - type: entities
    title: 📻 FM Radio Tuning
    entities:
      - entity: number.fm_radio_frequency
        name: Frequency (MHz)
      - entity: button.fm_radio_seek_down
        name: Seek down
      - entity: button.fm_radio_seek_up
        name: Seek up
```

---

## 🚪 Recipe 3: Active Perimeter & Safety Status Center

Consolidate all door/window magnetic contacts (F428 / 3477 interfaces) and motion sensors into an auto-collapsing status center:

```yaml
type: vertical-stack
cards:
  # Green "All Secure" indicator shown when everything is closed
  - type: conditional
    conditions:
      - condition: state
        entity: binary_sensor.deur_en_raam_contacten_group
        state: 'off'
      - condition: state
        entity: binary_sensor.pir_sensor_group
        state: 'off'
    card:
      type: markdown
      title: Security Status
      content: "🟢 **All Perimeter Contacts Closed & Secure**"

  # Dynamic alert card expanding when any window or door is opened
  - type: conditional
    conditions:
      - condition: state
        entity: binary_sensor.deur_en_raam_contacten_group
        state_not: 'off'
    card:
      type: custom:auto-entities
      card:
        type: entities
        title: 🚪 Open Doors & Windows
        show_header_toggle: false
      filter:
        include:
          - domain: binary_sensor
            attributes:
              device_class: door
            state: 'on'
          - domain: binary_sensor
            attributes:
              device_class: window
            state: 'on'
        exclude:
          - entity_id: binary_sensor.*_group

  # Dynamic alert card expanding when motion is detected
  - type: conditional
    conditions:
      - condition: state
        entity: binary_sensor.pir_sensor_group
        state_not: 'off'
    card:
      type: custom:auto-entities
      card:
        type: entities
        title: 🔔 Active Motion Sensors
        show_header_toggle: false
      filter:
        include:
          - domain: binary_sensor
            attributes:
              device_class: motion
            state: 'on'
        exclude:
          - entity_id: binary_sensor.pir_sensor_group
```

---

## 🔍 Recipe 4: Live OpenWebNet Diagnostic Bus Monitor

Every MyHOME installation includes the native, in-band **OpenWebNet Bus Monitor** card. It connects directly to the gateway streaming engine without external dependencies:

```yaml
type: custom:myhome-openwebnet-bus-monitor
title: MyHOME SCS Bus Monitor
max_frames: 200
```

### Features
- Real-time frame inspection (timestamp, direction, raw syntax, human-readable translation).
- Subsystem filtering (Lighting `*1*`, Automation `*2*`, Heating `*4*`, CEN/CEN+ `*15*`/`*25*`, Sound `*16*`).
- Built-in diagnostic frame injector: directly transmit test frames (e.g. `*#13**0##` or `*1*1*12##`) with instant ACK feedback.

---

## 📈 Recipe 5: Equipment Runtime & History Tracker (ApexCharts)

For auxiliary bus switches controlling hot water recirculation pumps, pond pumps, or garden irrigation relays:

```yaml
type: vertical-stack
cards:
  - type: entities
    title: Warmwater Recirculation Pump
    entities:
      - entity: switch.sdomoticabticino62
        name: Recirculation Pump
        icon: mdi:pump
      - entity: sensor.pomp_automatiseringstoestand
        name: Automation Mode

  - type: custom:apexcharts-card
    header:
      title: Pump Duty Cycle (24 Hours)
      show: true
    graph_span: 24h
    span:
      start: hour
    series:
      - entity: switch.sdomoticabticino62
        name: Pump Active
        type: area
        color: '#FF7F00'
        group_by:
          func: max
          duration: 5min
        transform: "return x === 'on' ? 1 : 0;"
```

---

## 🪟 Recipe 6: Cover Travel-Time Workbench (stock cards only)

Timed covers measure **every** run they make: after any open or close that you stop by hand, the cover exposes `last_run_seconds` and `last_run_direction` as entity attributes (see [Covers → Method 3](covers.md#method-3-set-explicit-travel-time-via-service-action)). Alongside the built-in **Guided Start → Stop** Repair Flow in **Settings → System → Repairs**, this recipe puts those attributes, the stored travel times, and a one-click **Save** on the dashboard using only built-in cards — useful for actuators at a configurator run-time cutoff (60 s, 120 s, …), where on-bus calibration is refused, or for MH200 / MH200N gateways.

Add a small script to `scripts.yaml` once (it saves the last run into the matching direction and keeps the other one):

```yaml
save_cover_run:
  alias: Save the cover's last run as its travel time
  fields:
    cover:
      description: The timed MyHOME cover
      selector:
        entity:
          domain: cover
          integration: myhome
  sequence:
    - variables:
        seconds: "{{ state_attr(cover, 'last_run_seconds') }}"
        direction: "{{ state_attr(cover, 'last_run_direction') }}"
    - condition: template
      value_template: "{{ seconds is number and direction in ['open', 'close'] }}"
    - action: myhome.set_cover_travel_time
      target:
        entity_id: "{{ cover }}"
      data:
        travel_time_down: "{{ seconds if direction == 'close' else state_attr(cover, 'travel_time_down') }}"
        travel_time_up: "{{ seconds if direction == 'open' else state_attr(cover, 'travel_time_up') }}"
```

Then one card per cover you want to time:

```yaml
type: entities
title: 🪟 Living Room Cover — Travel Time
entities:
  - entity: cover.living_room_cover          # Open / Stop / Close controls
  - type: attribute
    entity: cover.living_room_cover
    attribute: last_run_seconds
    name: Last run
    suffix: " s"
    icon: mdi:timer-outline
  - type: attribute
    entity: cover.living_room_cover
    attribute: last_run_direction
    name: Last run direction
    icon: mdi:swap-vertical
  - type: button
    name: Store last run as travel time
    icon: mdi:content-save
    action_name: Save
    tap_action:
      action: perform-action
      perform_action: script.save_cover_run
      data:
        cover: cover.living_room_cover
  - type: divider
  - type: attribute
    entity: cover.living_room_cover
    attribute: travel_time_down
    name: Stored down time
    suffix: " s"
  - type: attribute
    entity: cover.living_room_cover
    attribute: travel_time_up
    name: Stored up time
    suffix: " s"
  - type: attribute
    entity: cover.living_room_cover
    attribute: min_motor_pulse
    name: Motor floor
    suffix: " s"
  - type: attribute
    entity: cover.living_room_cover
    attribute: calibration_source
    name: Source
  - type: button
    name: Auto-calibrate on bus
    icon: mdi:ruler-square-compass
    action_name: Calibrate
    tap_action:
      action: perform-action
      perform_action: myhome.calibrate_cover
      target:
        entity_id: cover.living_room_cover
```

**Workflow**: if your cover takes longer than the `25 s` default (e.g. a `60–90 s` cover), first set a temporary larger `travel_time` (such as `180` s) via `myhome.set_cover_travel_time` so the cover does not settle before you press **Stop**. Then press **Close** on the first row, press **Stop** the instant the cover physically reaches the bottom, check *Last run* / *Last run direction*, and press **Save** (never click **Save** after an unattended `~60 s` `M=0` or `~120 s` `M=1` actuator hardware cutoff). Repeat with **Open**. `calibration_source` flips to `manual` and the position slider follows the new times immediately.

> [!TIP]
> Only want the number at a glance? A Markdown card does it in one line:
>
> ```yaml
> type: markdown
> content: "Last run: **{{ state_attr('cover.living_room_cover', 'last_run_seconds') }} s** ({{ state_attr('cover.living_room_cover', 'last_run_direction') }})"
> ```
>
> The measurement itself is done by the integration — the clock starts at the real motor start on the bus, so the queue delay is never in the number; only your reaction time on **Stop** is.

---

## 🔥 Recipe 7: BTicino 3550 Central Unit & Multi-Zone Heating Control

For plants with a **BTicino 3550** (99-zone central unit at `WHERE = #0`) and subordinate room zones (`WHERE = 1..99`), this recipe combines:

1. A **Central Unit status & health header** displaying the active weekly program (`program`), remote-control state (`remote_control`), battery health (`battery_fault`), and manual-override status (`at_least_one_probe_manual`).
2. **Per-room thermostat cards** with instant setpoint override and a one-tap **Return All Zones to 3550 Schedule (`Auto`)** button.

```yaml
type: vertical-stack
cards:
  - type: conditional
    conditions:
      - condition: state
        entity: climate.central_unit_0
        attribute: remote_control
        state: disabled
    card:
      type: markdown
      content: >-
        ⚠️ **BTicino 3550 Remote Control Disabled (`*4*20*#0##`)**: Enable *Telegestione*
        on the physical 3550 panel so Home Assistant commands are applied on the bus.

  - type: tile
    entity: climate.central_unit_0
    name: Central Heating Unit (3550)
    icon: mdi:thermostat-box
    features:
      - type: climate-hvac-modes
        hvac_modes:
          - auto
          - heat
          - cool
          - "off"

  - type: markdown
    content: >-
      **Season:** {{ state_attr('climate.central_unit_0', 'season') | default('unknown') }} |
      **Program:** {{ state_attr('climate.central_unit_0', 'program') | default('—') }} |
      **Remote Control:** {{ state_attr('climate.central_unit_0', 'remote_control') | default('unknown') }} |
      **Manual Override Active:** {{ 'Yes' if state_attr('climate.central_unit_0', 'at_least_one_probe_manual') else 'No' }} |
      **Battery Fault:** {{ '⚠️ KO' if state_attr('climate.central_unit_0', 'battery_fault') else 'OK' }}

  - type: grid
    columns: 2
    square: false
    cards:
      - type: thermostat
        entity: climate.climate_zone_1
        name: Living Room (Zone 1)
        features:
          - type: climate-hvac-modes
            hvac_modes:
              - auto
              - heat
              - "off"
      - type: thermostat
        entity: climate.climate_zone_2
        name: Master Bedroom (Zone 2)
        features:
          - type: climate-hvac-modes
            hvac_modes:
              - auto
              - heat
              - "off"
      - type: thermostat
        entity: climate.climate_zone_3
        name: Study (Zone 3)
        features:
          - type: climate-hvac-modes
            hvac_modes:
              - auto
              - heat
              - "off"
      - type: thermostat
        entity: climate.climate_zone_4
        name: Bathroom (Zone 4)
        features:
          - type: climate-hvac-modes
            hvac_modes:
              - auto
              - heat
              - "off"

  - type: button
    name: Return All Zones to 3550 Weekly Program (Auto)
    icon: mdi:calendar-sync
    tap_action:
      action: perform-action
      perform_action: climate.set_hvac_mode
      target:
        entity_id:
          - climate.climate_zone_1
          - climate.climate_zone_2
          - climate.climate_zone_3
          - climate.climate_zone_4
      data:
        hvac_mode: auto
```

---

<a id="recipe-8-house-intercom-panel"></a>
## 📢 Recipe 8: House Intercom Panel

Turn any Home Assistant dashboard into a whole-home intercom for your BTicino `WHO = 16` / `WHO = 22` speakers using [`myhome.announce`](services.md#21-myhomeannounce) and built-in stock Lovelace cards (zero custom cards required). When you broadcast a message, MyHOME silences stray rooms on the streamer source, wakes sleeping rooms and the backend decoder in parallel, routes only environments that need switching, merges an optional chime with automatic lead-in silence, plays your TTS announcement, and atomically restores every room's original volume (before powering OFF), power state, source (FM Radio or Music Assistant), and speaker group — without ever turning paused, parked, or stray silent rooms back ON.

> [!TIP]
> **No 400-line YAML snapshot/restore script required**: Everything complex — Music Assistant `sync_group` pause/resume, true `_parked` state handling, pre-off hardware volume restoration, stray-room silencing, and parallel bus/decoder waking — runs natively inside `myhome.announce` (and `media_player.play_media` with `announce: true`). The small script below only reads your dashboard room toggles and forwards the target list to `myhome.announce`. If you have fixed room presets, you can call `myhome.announce` directly from a dashboard button with zero helper scripts.

### Before You Start / Adapting to Your Setup

- **Prerequisite**: Map at least one streaming decoder in **Settings → Devices & Services → MyHOME → Configure → Audio** (plus a DLNA DMR or Google Cast **Streaming companion** if your primary streamer such as `cambridge_audio` cannot play direct URLs — see [Backend Stream Compatibility](media_player.md#backend-stream-compatibility-dlna-dmr-cambridge-audio-wiim-squeezelite); never pick a `music_assistant` shadow player).
- **Room entities**: Replace `media_player.living_room_sound`, `media_player.kitchen_sound`, and `media_player.hallway_sound` below with your own MyHOME room entities — this pattern scales to any number of rooms or floors on both `WHO = 16` and `WHO = 22`.
- **TTS engine & voice**: The script uses local `tts.piper` by default; uncomment the **Home Assistant Cloud (Nabu Casa)** lines (`tts_entity: tts.home_assistant_cloud`, `language`, `tts_options`) or substitute any other Home Assistant TTS integration.
- **Optional chime & chime-only**: `pre_announce_url` is optional — omit it for speech-only announcements, or point to a file at `/local/sounds/chime.mp3` (stored in `/config/www/sounds/chime.mp3`) or `media-source://media_source/local/chime.mp3` (stored in `/media/chime.mp3`). For chime-only alerts or fixed-room dashboard buttons without a script, see [Step 4](#4-quick-variations-chime-only-zero-script-button).

### 1. Helpers (`configuration.yaml` or **Settings → Devices & Services → Helpers**)

```yaml
input_text:
  intercom_message:
    name: Intercom message
    icon: mdi:message-text-outline
    max: 255

input_number:
  intercom_volume:
    name: Intercom volume
    icon: mdi:volume-high
    min: 0.1
    max: 1.0
    step: 0.05
    initial: 0.65

input_boolean:
  intercom_living_room:
    name: Living Room
    icon: mdi:sofa
    initial: true
  intercom_kitchen:
    name: Kitchen
    icon: mdi:silverware-fork-knife
    initial: true
  intercom_hallway:
    name: Hallway
    icon: mdi:door
    initial: false
```

### 2. Broadcast Script (`scripts.yaml`)

```yaml
send_house_announcement:
  alias: Send house intercom announcement
  mode: queued
  max: 2
  max_exceeded: silent
  fields:
    message:
      description: Optional preset message (falls back to input_text.intercom_message)
      selector:
        text:
  sequence:
    - variables:
        text: >-
          {{ message if message is defined and message | trim != '' else states('input_text.intercom_message') | trim }}
        targets: >-
          {% set ns = namespace(rooms=[]) %}
          {% if is_state('input_boolean.intercom_living_room', 'on') %}
            {% set ns.rooms = ns.rooms + ['media_player.living_room_sound'] %}
          {% endif %}
          {% if is_state('input_boolean.intercom_kitchen', 'on') %}
            {% set ns.rooms = ns.rooms + ['media_player.kitchen_sound'] %}
          {% endif %}
          {% if is_state('input_boolean.intercom_hallway', 'on') %}
            {% set ns.rooms = ns.rooms + ['media_player.hallway_sound'] %}
          {% endif %}
          {{ ns.rooms }}
    - condition: template
      value_template: "{{ text != '' and targets | length > 0 }}"
    - action: myhome.announce
      target:
        entity_id: "{{ targets }}"
      data:
        message: "{{ text }}"
        tts_entity: tts.piper
        # Home Assistant Cloud (Nabu Casa) or any other HA TTS integration:
        # tts_entity: tts.home_assistant_cloud
        # language: "en-US"
        # tts_options: { voice: "JennyNeural" }
        pre_announce_url: "/local/sounds/chime.mp3"   # Optional: omit for speech-only, or use media-source://media_source/local/chime.mp3
        volume: "{{ states('input_number.intercom_volume') | float(0.65) }}"
        # Omit lead_in_ms to automatically select 500 ms (warm) / 1800 ms (cold)
        # lead-in silence for both fast DLNA/WiiM and cold-waking Cast/Cambridge streamers.
        restore: true
    - if:
        - condition: template
          value_template: "{{ message is not defined or message | trim == '' }}"
      then:
        - action: input_text.set_value
          target:
            entity_id: input_text.intercom_message
          data:
            value: ""
```

### 3. Dashboard Card (Stock Lovelace Cards Only)

```yaml
type: vertical-stack
cards:
  - type: entities
    title: 📢 House Intercom
    show_header_toggle: false
    entities:
      - entity: input_text.intercom_message
        name: Message
      - entity: input_number.intercom_volume
        name: Announcement volume
      - type: divider
      - entity: input_boolean.intercom_living_room
      - entity: input_boolean.intercom_kitchen
      - entity: input_boolean.intercom_hallway
      - type: button
        name: Broadcast message
        icon: mdi:bullhorn-outline
        action_name: Announce
        tap_action:
          action: perform-action
          perform_action: script.send_house_announcement

  - type: grid
    columns: 2
    square: false
    cards:
      - type: button
        name: Dinner is ready
        icon: mdi:silverware-fork-knife
        tap_action:
          action: perform-action
          perform_action: script.send_house_announcement
          data:
            message: "Dinner is ready!"
      - type: button
        name: Leaving in 5 minutes
        icon: mdi:car-outline
        tap_action:
          action: perform-action
          perform_action: script.send_house_announcement
          data:
            message: "We are leaving in five minutes."
```

<a id="4-quick-variations-chime-only-zero-script-button"></a>
### 4. Quick Variations (Chime-Only & Zero-Script Button)

**Chime-Only alert** (pass `media_content_id` without `message` or `tts_entity`):

```yaml
action: myhome.announce
target:
  entity_id:
    - media_player.living_room_sound
    - media_player.kitchen_sound
data:
  media_content_id: "media-source://media_source/local/chime.mp3"   # Or "/local/sounds/chime.mp3"
  volume: 0.65
  restore: true
```

**Zero-Script Fixed-Room Button** (stock Lovelace button calling `myhome.announce` directly, no helper script required):

```yaml
type: button
name: Dinner is ready (Downstairs)
icon: mdi:silverware-fork-knife
tap_action:
  action: perform-action
  perform_action: myhome.announce
  target:
    entity_id:
      - media_player.living_room_sound
      - media_player.kitchen_sound
  data:
    message: "Dinner is ready!"
    tts_entity: tts.piper
    volume: 0.65
    restore: true
```

> [!TIP]
> **Doorbell Chime Automation**: To automatically broadcast a doorbell chime or spoken alert across your BTicino speakers whenever the `WHO = 6` / `WHO = 8` entrance panel rings, import the bundled `blueprints/automation/myhome/doorbell_audio_announcement.yaml` automation blueprint.

---

## 🤝 Join In & Share Your Creations!

Every MyHOME installation is unique! Do you have a custom card layout, Mushroom card setup, floorplan SVG, or automation dashboard that you are proud of?

**We invite all community members to share their setups:**

- 💬 **GitHub Discussions**: Post your screenshot and YAML in the [Discussions Forum](https://github.com/OpenWebNet-HA/MyHOME/discussions)!
- 📝 **Contribute a Recipe**: Open a Pull Request adding your recipe to this page in `docs/configuration/lovelace_recipes.md`.
- 🏷️ **Tag Your Setup**: Share what gateway (F454, MH200N, MyHOMEServer1, F461) and actuator models you are using.

Let's build the best collection of home automation dashboards together!
