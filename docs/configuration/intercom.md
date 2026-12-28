# Intercom, Door Entry & Audio Announcements (WHO = 6 / 8 / 16 / 22)

In a BTicino / Legrand MyHOME installation, "intercom" spans two distinct but complementary subsystems — both supported natively by this integration:

1. **[2-Wire Door Entry & Video Intercom (`WHO = 6` / `WHO = 8`)](#part-1-2-wire-door-entry-video-intercom)**: Entrance-panel doorbell events (`myhome_doorbell_event`), pedestrian electric door strikes (`lock` entities), hardware intercom audio ducking protection, and entrance camera pairing.
2. **[Whole-House Room-to-Room Audio Intercom & Doorbell Chimes (`WHO = 16` / `WHO = 22`)](#part-2-whole-house-room-to-room-audio-intercom-doorbell-chimes)**: Native announcements (`MediaPlayerEntityFeature.MEDIA_ANNOUNCE` and `myhome.announce`) across `F441` / `F441M` room amplifiers with single-stream `ffmpeg` chime merging, automatic DAC lead-in silence, and atomic hardware restore.
3. **[Ready-to-Use Intercom Blueprints](#part-3-ready-to-use-intercom-blueprints)**: One-click importable Home Assistant blueprints for actionable mobile doorbell notifications (with camera snapshot and biometric door-strike release) and multi-room spoken/chime doorbell alerts.
4. **[Troubleshooting & Protocol Quick Reference](#troubleshooting-protocol-quick-reference)**: Verified `WHO = 6` / `WHO = 8` OpenWebNet frames and quick diagnostics.

---

<a id="part-1-2-wire-door-entry-video-intercom"></a>
## Part 1: 2-Wire Door Entry & Video Intercom (`WHO = 6` / `WHO = 8`)

### Physical Bus Architecture: `MH` Bus vs. `AV` Riser, `F422`, and `HomeTouch 3488`

BTicino 2-wire door entry (**`AV` SCS riser**) and home automation (**`MH` SCS bus**) are **physically separate 2-wire buses** unless explicitly bridged:

```text
  [ MH SCS BUS (Automation) ]                    [ AV SCS RISER (Door Entry) ]
  Lights, Shutters, Climate,                     Entrance Panels (PE1..PE4),
  Audio (F441/F441M), F411 Relays                Electric Strike (S+/S-), Handsets
               │                                               │
               ├──► MH Gateways (MyHomeServer1, F461,          ├──► A/V Gateways
               │    F455, MH201) — NO bt_vct / NO WHO 6/8      │    - F454 / F459 (WHO 8 only)
               │                                               │    - F453AV (WHO 6 + 8)
               │                                               │
               ├──► [ HomeTouch 3488 (067259) — Dual-Bus ] ◄───┤
               │      MH SCS BUS  ║ (isolated) ║  AV SCS BUS   │
               │      TCP 20000 HMAC: MH + WHO 22 + WHO 8 RX   │
               │      (does NOT bridge WHO 6 onto MH)          │
               │                                               │
               └─────────────[ F422 SCS/SCS Bridge ]───────────┘
                                       │
                                       ▼
                        Bridged MH Gateways with bt_vct
                        (MH200, MH202, H4684, F453, MH200N)
                        — WHO 6 locks + WHO 8 doorbell events
```

Key hardware realities to verify before configuring door entry:

- **Physical separation**: Connecting an IP gateway only to the `MH` automation bus lets it control lights, shutters, climate, and audio, but it will **not** see `AV` door-entry telegrams unless the `AV` riser is bridged to that bus (for example through an **`F422`** SCS/SCS interface) or the gateway itself connects directly to the `AV` riser (`F454`, `F459`, `F453AV`, `3488`).
- **`HomeTouch 3488` (`067259`, `SMARTDES` firmware)**: The `3488` indoor video display has physically isolated `MH SCS BUS` and `AV SCS BUS` terminals and **never** bridges `AV` door-entry `WHO = 6` unlock frames onto the `MH` bus. Its local HMAC-authenticated OpenWebNet server on TCP port `20000` (`IsGateway=1`, `ForceHMAC=1`, verified live on firmware `3.2.5`) controls `MH` lights, shutters, climate, energy, and `WHO = 22` audio, while its `bt_vct` translator emits `WHO = 8` monitor doorbell events only and NACKs `*6*10*<WHERE>##` with `*#*0##` — identical to `F454` and `F459`.
- **Gateways without `bt_vct`**: Modern automation-only gateways (`MyHomeServer1`, `F461`, `F455`, `MH201`, `F450`, `F460`) ship no `bt_vct` door-entry translator at all, so they neither emit `WHO = 6 / 8` doorbell events nor accept `*6*10*<WHERE>##` unlock commands.

---

<a id="gateway-compatibility-who-6-8"></a>
### Gateway Compatibility Matrix (`WHO = 6` & `WHO = 8`)

| Gateway Models | `WHO = 6` Door Strikes (`*6*10*<WHERE>##`) | `WHO = 8` Doorbell Events (`myhome_doorbell_event`) | Verification & Bus Notes |
| :--- | :---: | :---: | :--- |
| **`MH200`**, **`MH202`**, **`H4684`** (`H/L4684`) | ✅ Supported | ✅ Supported | **Firmware-verified & live-capture confirmed.** Routes `<chi>6.7</chi>` via `bt_vct` and emits `WHO = 8` monitor calls when the door-entry riser reaches its bus (e.g. via an `F422`). |
| **`F453`**, **`MH200N`**, **`F453AV`** | ✅ Supported | ✅ Supported | **Firmware-verified** (`own-firmware-oracle`: `*6*10*4001##` → `ACK`/`OUT`, `WHO = 8` monitor RX; live physical lock-release captures still welcomed). `F453AV` attaches to the `AV` riser directly; `F453` and `MH200N` need riser bridging (e.g. `F422`). |
| **`F452`**, **`F452V`** | ⚠️ Unverified | ⚠️ Unverified | Dedicated A/V product line; no firmware oracle image or live bus capture yet. |
| **`L4686SDK`** | ✅ Supported | ❌ No | **Firmware-verified** (`012001` native `WHO = 6` TX/RX, zero `WHO = 8`). |
| **`H4890` / `AM4890`** | ⚠️ Unverified | ❌ No | Unverified firmware; profile stays permissive for `WHO = 6` locks without raising false warnings. |
| **`F454`**, **`F459`**, **`HomeTouch 3488`** (`067259`) | ❌ NACK (`*#*0##`) | ✅ Supported | **`WHO = 8`-only.** `bt_vct` handles `WHO = 8` (doorbell calls) with no `WHO = 6` program, so `*6*10*<WHERE>##` is always NACKed. (`3488` emits `WHO = 8` monitor events only; inbound `*8*...##` command TX is NACKed.) |
| **`MyHomeServer1`**, **`F461`**, **`F455`**, **`MH201`**, **`F450`**, **`F460`** | ❌ NACK (`*#*0##`) | ❌ No | **No `bt_vct` door-entry support.** (`F455` bare-metal `010102` omits `WHO = 8` and NACKs `WHO = 6` `WHAT 10/11/12`; `MH201` `030644` has zero `WHO = 6/8` handlers; `F460` is unsupported over LAN via stock `BlockWho` — see [Known Limitations](known_limitations.md#door-entry-and-intercom-who-6-who-8).) |
| **`BTicino 3578` / `Legrand 088328`** *(USB OpenZigBee)* | ❌ No | ❌ No | OpenZigBee USB coordinator covers `WHO = 1, 2, 13` only. |

> [!TIP]
> **Shared-Bus Secondary Delegation (`WHO = 6` / `WHO = 8`)**:
> If your primary automation gateway lacks door-entry support (for example a **`MyHomeServer1`** or **`F461`** primary on the `MH` bus, or an **`F454`** that only supports `WHO = 8`), you can add a capable gateway wired to the bridged bus (such as an **`MH202`**, **`MH200`**, or **`F453`**) in **Configure → Bus Topology: Shared → Gateway Role: Secondary** and delegate **`WHO = 6`** and **`WHO = 8`** to it.
>
> - Outbound `lock.unlock` commands automatically route through the delegated `WHO = 6` secondary.
> - On a shared bus, **only the active gateway owning `WHO = 6` / `WHO = 8`** emits `myhome_doorbell_event`, preventing duplicate rings when multiple gateways see the same frame.
> - During warm-standby failover, the standby gateway bridges `myhome_doorbell_event` with the primary gateway's `gateway_mac` and `entry_id` only if the standby gateway's own profile supports that `WHO`.
> - See [Multi-Gateway & Shared Bus Support](gateways.md#multi-gateway-shared-bus-support) for step-by-step topology setup.

---

<a id="doorbell-events-myhome_doorbell_event"></a>
### Doorbell Events (`myhome_doorbell_event`)

Whenever an entrance panel rings on a `WHO = 6` or `WHO = 8`-capable gateway, MyHOME fires a Home Assistant event of type **`myhome_doorbell_event`** on the event bus.

#### Event Payload Reference

| Field | Type | Description | Example |
| :--- | :---: | :--- | :--- |
| `where` | string | Target indoor station / handset or entrance address carried in the frame (`4100` for a `WHO = 6` broadcast call). | `"11"`, `"74"`, `"4100"` |
| `event` | string | Call category: `"call"` (standard `WHO = 8` entrance panel call or `WHO = 6` `WHAT = 6` incoming call), `"broadcast_call"` (`*6*6*4100##`), or `"chime"` (`*6*20*<WHERE>##` — **unverified**, see note below). | `"call"` |
| `is_broadcast` | boolean | `true` for a `WHO = 6` broadcast call (`*6*6*4100##`), `false` otherwise. | `false` |
| `gateway_mac` | string | Normalized MAC address of the owning gateway (or primary gateway MAC during standby failover). | `"00:03:50:11:22:33"` |
| `entry_id` | string | Home Assistant config entry ID of the owning gateway (included when available). | `"01J..."` |

#### `WHO = 8` Entrance Panel Filtering (`PE1`–`PE4`)

In `WHO = 8`, `WHAT = 1` starts *every* intercom session (`*8*1#<kind>#<mm>[#<caller>]*<callee>##`), including internal room-to-room handset calls. To prevent internal conversations from triggering doorbell automations, MyHOME inspects `<kind>` strictly and fails closed when unreadable:

- **Fires `myhome_doorbell_event` (`event: "call"`)**: Entrance panel call kinds **`1`, `2`, `3`, and `4`** (`PE1`–`PE4`), such as `*8*1#1#4*74##` (audio+video call from `PE1` to `74`) or `*8*1#1#4#20*11##` (`PE1` panel `20` calling indoor unit `11`).
- **Filtered out (never fire `myhome_doorbell_event`)**:
  - Internal handset-to-handset intercom calls (`kind = 6`, e.g. `*8*1#6#2#11*16##`)
  - External intercom calls across SCS interfaces (`kind = 7`, e.g. `*8*1#7#2#11*16##`)
  - Pager broadcasts (`kind = 14`, e.g. `*8*1#14#2#11*4##`)
  - Follow-up caller-address notifications (`*8*9#1#4*20##`) and command translation frames (`is_translation = true`), so a single doorbell press fires **exactly one** event.

> [!NOTE]
> **`WHO = 6` Chime (`WHAT = 20`) Is Unverified**: Although `OWNd` parses `*6*20*<WHERE>##` as `event: "chime"`, `WHAT = 20` is absent from the published BTicino `WHO = 6` command table (`WHAT = 0, 6, 9, 10, 11, 12, 18, 22`) and no live plant capture of it exists in this repository. Real-world 2-wire entrance panels typically emit `WHO = 8` (`*8*1#<1..4>#<mm>...##`) or `WHO = 6` `WHAT = 6` (`*6*6*<WHERE>##` / `*6*6*4100##`).

#### Minimal Custom Automation Trigger

If you prefer writing your own automation instead of using the [bundled blueprints](#part-3-ready-to-use-intercom-blueprints), trigger directly on `myhome_doorbell_event` (optionally filtering by `where`):

```yaml
alias: "Front Doorbell Logbook Alert"
mode: single
triggers:
  - trigger: event
    event_type: myhome_doorbell_event
    event_data:
      where: "11"
actions:
  - action: logbook.log
    data:
      name: "Intercom"
      message: "Visitor ringing entrance panel (target {{ trigger.event.data.where }})"
```

---

<a id="door-strike-locks-vs-motorized-gates"></a>
### Door Strike Locks (`lock` on `WHO = 6`) vs. Motorized Gates (`cover` on `WHO = 1`)

#### Security-First Design: Never Auto-Discovered

`WHO = 6` door-entry locks are **never auto-discovered from bus traffic**, and stale entity-registry entries removed from `/config/myhome.yaml` are never resurrected. Creating a lock entity automatically whenever someone presses an indoor door-release button would expose a code-less `lock` entity that anyone with dashboard access could unlock.

#### Configuring a `WHO = 6` Pedestrian Door Strike Lock

Declare pedestrian electric door strikes (*elettroserrature*) explicitly under `lock:` in `/config/myhome.yaml` (flat top-level on single-gateway installs, or nested under the gateway MAC address on multi-gateway installs):

```yaml
# /config/myhome.yaml
"00:03:50:01:02:03":
  lock:
    front_door_strike:
      who: "6"                  # Only "6" is accepted; WHO 1 relays must be impulse covers
      where: "4001"             # 1-99 or 4000-4099; append #2 on riser setups (e.g. "4001#2")
      name: "Front Door Strike"
      code: "1234"              # Optional digit-only PIN checked in constant time on every unlock
      pulse_duration: 5.0       # Optional: seconds before auto-relock in HA (0.1-10.0, default 5.0)
```

| Key | Required | Default | Description |
| :--- | :---: | :---: | :--- |
| `who` | No | `"6"` | Must be `"6"` (unquoted `6` is coerced to `"6"`). `who: "1"` is strictly rejected so motorized gates cannot bypass cover safety policies. |
| `where` | **Yes** | — | Entrance panel or lock address: `1`–`99` or `4000`–`4099`, optionally suffixed with `#2` on riser installations (`"4001#2"`). General (`"0"`) and broadcast (`"4100"`) addresses are rejected. |
| `interface` | No | — | Optional `F422` local-bus interface ID (`"01"`–`"09"` or `"11"`–`"15"`) when the lock sits behind a routed interface (sends `*6*10*<WHERE>#4#<interface>##`). |
| `name` | **Yes** | — | Friendly device/entity name shown in Home Assistant. |
| `code` | No | — | Optional digit-only PIN (`^\d+$`). Validated on every `lock.unlock` / `lock.open` call using constant-time comparison (`hmac.compare_digest`); an incorrect or missing code raises `ServiceValidationError`. |
| `pulse_duration` | No | `5.0` | Seconds (`0.1`–`10.0`) that the entity remains `unlocked` after an unlock command or inbound `*6*10*<WHERE>##` / `*6*22*<WHERE>##` release frame before automatically returning to `locked`. |

#### Unlock Confirmation, Auto-Relock & NACK Error Handling

- **Supported actions**: `MyHOMELock` supports `lock.unlock`, `lock.open` (`LockEntityFeature.OPEN`, which delegates to `lock.unlock`), and `lock.lock` (which immediately cancels the auto-relock timer and resets state to `locked`).
- **Gateway confirmation (`15 s` timeout)**: Calling `lock.unlock` transmits `*6*10*<WHERE>##` and waits up to `15 s` for gateway delivery confirmation before flipping state to `unlocked` and starting the `pulse_duration` auto-relock timer.
- **Explicit error reporting on NACK or unsupported gateway**:
  - If the effective gateway does not support `WHO = 6` (such as `F454`, `F459`, `3488`, `MyHomeServer1`, `F461`, `F455`, `MH201`, `F450`, or `F460` without a delegated `WHO = 6` secondary), MyHOME logs a startup warning once and raises `HomeAssistantError` (`lock_gateway_who6_unsupported`) on unlock while leaving the lock `locked`.
  - If the gateway NACKs or drops the frame (`lock_command_rejected`) or fails to confirm delivery within `15 s` (`lock_command_timeout`, withdrawing any unsent queued frame so the door never buzzes open unexpectedly later), `lock.unlock` raises `HomeAssistantError` and keeps the entity `locked`.

#### Motorized Gates & Garage Doors Belong on `cover` (`WHO = 1`), Never `lock`

> [!CAUTION]
> **Never model a motorized sliding/swing gate or garage door as a `lock` entity.**
> Heavy kinetic machinery requires ground-truth position feedback (`state_sensor`), deadband protection (`min_cycle_time`), and — where remote supervision is desired — human-in-the-loop phone approval, pre-warning lights, and anti-stuck fault latching.
>
> Wire motorized gates and garage doors via an **`MH`-bus dry-contact relay** (`F411/2`, `F411/1N`, or `F411/4` with interposing relays since `F411/4` shares a common `C` terminal across all four channels) configured as a `WHO = 1` `type: impulse_relay` `cover`. See:
>
> - [Impulse Covers: Motorized Gates & Garage Doors (`WHO = 1`)](covers.md#impulse-covers-motorized-gates-garage-doors-who-1)
> - [Optional Human-in-the-Loop Access Policy (`access:`)](covers.md#optional-human-in-the-loop-access-policy-access)
> - [Strict Distinction: Covers vs. Locks](covers.md#strict-distinction-covers-vs-locks)

---

<a id="intercom-ducking-and-entrance-camera"></a>
### Hardware Intercom Audio Ducking & Pairing an Entrance Camera

#### Hardware Intercom Audio Ducking (`WHO = 16` / `WHO = 22` Dimension 1)

On installations equipped with both 2-wire video door entry and BTicino Sound Diffusion (`F441` / `F441M`), an incoming door call triggers hardware audio ducking so the chime and voice call remain audible over music. The gateway broadcasts Dimension 1 volume status frames (`*#16*<WHERE>*1*<LEVEL>##`, alongside `WHO = 22` mirrors `*#22*3#A#P*1*<LEVEL>##`) across the SCS bus — including to **OFF** amplifiers whose non-volatile volume registers receive the broadcast.

MyHOME strictly classifies Dimension 1 volume reports as `PowerTransition.NO_CHANGE`, guaranteeing that:

- **OFF room amplifiers stay OFF** — ringing the doorbell never falsely wakes silent rooms across the house.
- **Active rooms duck and restore seamlessly** with accurate volume synchronization in Home Assistant.

For the complete power-transition table and golden trace details, see [Video Door Entry (Intercom Ducking) & Sound Diffusion Interaction](media_player.md#video-door-entry-intercom-ducking-sound-diffusion-interaction).

#### Pairing an Entrance Camera Entity

OpenWebNet `WHO = 6` (`*6*0*<WHERE>##` / `*6*9##`) and `WHO = 7` do not expose an IP/RTSP video stream inside Home Assistant (`WHO = 7` is not implemented). To include live video or snapshots when the doorbell rings:

1. Add any IP camera pointing at your entrance to Home Assistant (ONVIF, Generic Camera/RTSP, Frigate, UniFi Protect, Reolink, SIP/IP door station, etc.) so it exposes a `camera.*` entity.
2. Select that `camera.*` entity in the [Intercom & Doorbell Press Notification Blueprint](#blueprint-1-intercom-doorbell-press-notification) — every doorbell push notification automatically attaches a live snapshot via `/api/camera_proxy/<camera_entity>`.

---

<a id="part-2-whole-house-room-to-room-audio-intercom-doorbell-chimes"></a>
## Part 2: Whole-House Room-to-Room Audio Intercom & Doorbell Chimes (`WHO = 16` / `WHO = 22`)

You can turn your BTicino `F441` / `F441M` ceiling and wall speakers into a synchronized whole-home intercom and doorbell chime system — **without writing hundreds of lines of custom snapshot/restore YAML scripts**.

### Prerequisites

1. **Map at least one streaming backend decoder** in **Settings → Devices & Services → MyHOME → Configure → Decoders** (for example WiiM, Squeezelite, DLNA DMR, Google Cast, or Cambridge Audio paired with a Google Cast / DLNA DMR **Streaming companion** — never select a `music_assistant` shadow player; see [Backend Stream Compatibility](media_player.md#backend-stream-compatibility-dlna-dmr-cambridge-audio-wiim-squeezelite)).
2. **Supported gateways**: Works identically on both **`WHO = 16` / dual-stack gateways** (`MH200`, `MH200N`, `MH202`, `F454`, `F459`, `H4684`, etc.) and **`WHO = 22`-only gateways** (`MyHomeServer1`, `F461`, `HomeTouch 3488`; stock `F460` blocks `WHO = 22` over LAN via `BlockWho`) using immediate-ACK `WHO = 22` power, volume, and 2-frame matrix routing (`*22*0#4#<E>*6##` → `*22*1#4#<E>*2#<S>##`).
3. **Optional `ffmpeg`**: Installed automatically on Home Assistant OS / Container images; used asynchronously to merge lead-in silence, an optional chime, and spoken TTS into a single gapless MP3 stream (if `ffmpeg` is absent, MyHOME logs a warning and falls back to sequential playback).

### Three Supported Entry Points

Once a streaming decoder is mapped, every MyHOME room amplifier entity automatically advertises `MediaPlayerEntityFeature.MEDIA_ANNOUNCE`:

1. **Standard Home Assistant `MEDIA_ANNOUNCE` (`tts.speak`, Assist, `media_player.play_media(..., announce=True)`)**: Concurrent calls targeting multiple MyHOME rooms from the same context are automatically coalesced within a `50 ms` window into **one** synchronized multi-room broadcast.
2. **Music Assistant (`play_announcement`)**: Targeting an active MyHOME group leader expands the broadcast to all active group members. For native single-bus MyHOME restore, set **`announce_volume_strategy: "none"`** on your MyHOME player in Music Assistant, and target MyHOME room entities directly rather than a Music Assistant Sync Group (see [Music Assistant Announcement Behavior & Recommended Settings](media_player.md#music-assistant-announcement-behavior-recommended-settings)).
3. **`myhome.announce` Action**: Purpose-built multi-zone intercom action supporting:
   - **Single-stream `ffmpeg` chime merging**: Concatenates `[lead_in_ms silence] + [pre_announce_url chime] + [200 ms gap] + [TTS speech] + [400 ms trail]` into one gapless 192 kbps 44.1 kHz stereo MP3 served over an ephemeral cryptographic token (`/api/myhome/announce/<token>.mp3`).
   - **Automatic `lead_in_ms` DAC wake padding**: Defaults to `500 ms` (warm decoder) or `1800 ms` (cold decoder) when omitted, or accepts an explicit `0`–`2000 ms` value so Cast and network DAC output unmuting never clips the opening chime.
   - **Temporary volume override & atomic silent-first restore**: Applies `volume` (`0.0`–`1.0`) for the announcement and guarantees restore in strict silent order inside a `finally:` block (**Restore original hardware volumes including previously-OFF amps → Power OFF rooms that belong OFF/parked → Restore matrix environment routing → Wake active silenced listeners**), pausing and resuming Music Assistant `sync_group` queues without dissolution and never waking parked, paused, or stray silent rooms back ON.

### Practical `myhome.announce` Examples

#### Spoken Room-to-Room Announcement with Pre-Announce Chime

```yaml
action: myhome.announce
target:
  entity_id:
    - media_player.living_room_sound
    - media_player.kitchen_sound
data:
  message: "Dinner is ready!"
  tts_entity: tts.piper
  language: "en-US"
  pre_announce_url: "/local/sounds/chime.mp3"
  volume: 0.65
  restore: true
```

#### Chime-Only Doorbell Alert (No TTS Required)

```yaml
action: myhome.announce
target:
  entity_id:
    - media_player.living_room_sound
    - media_player.hallway_sound
data:
  media_content_id: "media-source://media_source/local/alerts/doorbell.mp3"
  volume: 0.7
  lead_in_ms: 500
  restore: true
```

### Deep-Dive Cross-Links

- **Architecture, state machine & resume boundaries**: [Native Announcements & Intercom](media_player.md#native-announcements-intercom) and [Platform Resume Boundaries](media_player.md#platform-resume-boundaries)
- **Full `myhome.announce` parameter schema**: [`myhome.announce` Service Reference](services.md#21-myhomeannounce)
- **Ready-made Lovelace intercom dashboard (stock cards only)**: [Recipe 8: House Intercom Panel](lovelace_recipes.md#recipe-8-house-intercom-panel)
- **`WHO = 22`-only plants (`MyHomeServer1`, `F461`, `3488`)**: [WHO = 22 Room Amplifier Zones](media_player.md#who-22-room-amplifier-zones-myhomeserver1-f461-3488)

---

<a id="part-3-ready-to-use-intercom-blueprints"></a>
## Part 3: Ready-to-Use Intercom Blueprints

Two official automation blueprints are bundled with the integration so you can wire up mobile notifications, entrance camera snapshots, pedestrian door-strike release, and whole-house speaker chimes in minutes.

> [!TIP]
> Click either badge below, or copy the blueprint GitHub URL into **Settings → Automations & Scenes → Blueprints → Import Blueprint**.

---

<a id="blueprint-1-intercom-doorbell-press-notification"></a>
### Blueprint 1: Intercom & Doorbell Press Notification

[![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FOpenWebNet-HA%2FMyHOME%2Fblob%2Fmaster%2Fblueprints%2Fautomation%2Fmyhome%2Fdoorbell_intercom_notification.yaml)

- **Source File**: `blueprints/automation/myhome/doorbell_intercom_notification.yaml`
- **Trigger**: `myhome_doorbell_event` (`WHO = 6` or `WHO = 8`, `mode: restart`)
- **What it does**:
  - Sends an actionable mobile app push notification (`notify_service`) with a chime sound (`chime.caf`) and built-in translations in **English, Italiano, Nederlands, Deutsch, and Français** (or custom title/message overrides).
  - Optionally attaches a live snapshot from your entrance `camera.*` entity (`/api/camera_proxy/<camera_entity>`).
  - Optionally adds a biometric-gated one-tap **Release Lock** action button (`authenticationRequired: true`, randomized per-ring action nonce, 60-second response window) calling `lock.unlock` on a `lock.*` entity with optional `lock_code` PIN.
- **Safety boundary**: The target entity selector is intentionally restricted to `domain: lock` (pedestrian electric door strikes). **Motorized gates and garage doors (`cover.*`) are explicitly excluded** so heavy kinetic machinery cannot bypass Home Assistant's interactive `access:` approval and sensor-validation policy.

#### Example Automation Configuration

```yaml
alias: "Front Doorbell - Mobile Notification & Strike Release"
use_blueprint:
  path: myhome/doorbell_intercom_notification.yaml
  input:
    notify_service: notify.mobile_app_phone
    camera_entity: camera.front_entrance
    door_entity: lock.front_door_strike
    lock_code: "1234"
    language: en
```

---

<a id="blueprint-2-doorbell-audio-announcement"></a>
### Blueprint 2: Doorbell Audio Announcement

[![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FOpenWebNet-HA%2FMyHOME%2Fblob%2Fmaster%2Fblueprints%2Fautomation%2Fmyhome%2Fdoorbell_audio_announcement.yaml)

- **Source File**: `blueprints/automation/myhome/doorbell_audio_announcement.yaml`
- **Trigger**: `myhome_doorbell_event` (`WHO = 6` or `WHO = 8`, `mode: single` — ignores rapid repeat bell presses while an announcement is already playing)
- **What it does**:
  - Optionally filters by entrance panel / indoor target `WHERE` address (`entrance_where`, e.g. `"4000"` or `"74"`), or triggers on any entrance panel when left blank.
  - Supports **Spoken TTS mode** (`announcement_mode: tts`, with built-in phrases in `en`/`it`/`nl`/`de`/`fr` or `custom_message`, optional `tts_entity`, `tts_language`, and gapless `pre_announce_url` chime) or **Audio clip / chime-only mode** (`announcement_mode: media` via `media_content_id`).
  - Broadcasts over any selected MyHOME `WHO = 16` / `WHO = 22` room amplifier `media_player` entities (or Home Assistant areas/labels) advertising `MEDIA_ANNOUNCE` using `myhome.announce`, with configurable `volume` (default `0.65`), `lead_in_ms` (default `500` ms), `restore` (default `true`), and `timeout` (default `60` s).

#### Example Automation Configuration

```yaml
alias: "Front Doorbell - Whole-House Speaker Chime & TTS"
use_blueprint:
  path: myhome/doorbell_audio_announcement.yaml
  input:
    target_zones:
      entity_id:
        - media_player.living_room_sound
        - media_player.kitchen_sound
    entrance_where: ""
    announcement_mode: tts
    tts_entity: tts.piper
    language: en
    pre_announce_url: "/local/sounds/chime.mp3"
    volume: 0.65
    lead_in_ms: 500
    restore: true
    timeout: 60
```

---

<a id="troubleshooting-protocol-quick-reference"></a>
## Troubleshooting & Protocol Quick Reference

### Verified `WHO = 6` & `WHO = 8` OpenWebNet Frame Reference

Every frame below has been verified against `OWNd`, `tests/golden/frames/` (`who06_door_entry.yaml`, `who08_intercom.yaml`), and `own-firmware-oracle`:

| Frame Pattern | Direction | Meaning | Home Assistant Handling |
| :--- | :---: | :--- | :--- |
| `*6*10*<WHERE>##`<br>*(e.g. `*6*10*4000##`, `*6*10*4001#2##`)* | TX / RX | Release door strike lock at `<WHERE>` (`WHO = 6`, `WHAT = 10`). | Sent by `lock.unlock` / `lock.open`. On RX, sets matching configured `lock` to `unlocked` for `pulse_duration` seconds (never creates a new lock entity). |
| `*6*22*<WHERE>##`<br>*(e.g. `*6*22*1##`)* | RX | Door lock released during active conversation (`WHO = 6`, `WHAT = 22`). | Sets matching configured `lock` to `unlocked` for `pulse_duration` seconds. |
| `*6*6*<WHERE>##` | RX | Incoming `WHO = 6` door-entry call to handset `<WHERE>`. | Fires `myhome_doorbell_event` (`event: "call"`, `is_broadcast: false`). |
| `*6*6*4100##` | RX | Incoming `WHO = 6` broadcast call (`WHERE = 4100`). | Fires `myhome_doorbell_event` (`event: "broadcast_call"`, `is_broadcast: true`). |
| `*6*20*<WHERE>##` | RX | `WHO = 6` chime *(unverified — absent from published WHO 6 table; no capture)*. | Parsed as `myhome_doorbell_event` (`event: "chime"`). |
| `*6*0*<WHERE>##` / `*6*9##` / `*6*9**##` | TX / RX | Entrance camera ON (`WHAT = 0`) / free audio-video channel (`WHAT = 9`). | Logged on bus monitor; no HA video stream entity. |
| `*6*12*<WHERE>##` / `*6*11*<WHERE>##` | TX / RX | Door-entry staircase light ON (`WHAT = 12`) / OFF (`WHAT = 11`). | Logged on bus monitor. |
| `*8*1#<1..4>#<mm>[#<caller>]*<callee>##`<br>*(e.g. `*8*1#1#4*74##`, `*8*1#1#4#20*11##`)* | RX | Entrance panel (`PE1`–`PE4`) call start (`<mm>`: `2` audio, `3` video, `4` audio+video). | Fires `myhome_doorbell_event` (`event: "call"`, `where: "<callee>"`). |
| `*8*1#6#...##`, `*8*1#7#...##`, `*8*1#14#2#<caller>*4##` | RX | Internal handset call (`kind = 6`), external SCS intercom (`kind = 7`), pager (`kind = 14`). | **Filtered out** — never fires `myhome_doorbell_event`. |
| `*8*9#<kind>#<mm>*<caller>##`<br>*(e.g. `*8*9#1#4*20##`)* | RX | Caller-address / session notification following a `WHO = 8` call. | Logged; **does not** fire a second `myhome_doorbell_event`. |

For `WHO = 16` and `WHO = 22` amplifier power, volume (`Dimension 1` ducking), and 2-frame matrix routing frames, see [OpenWebNet WHO = 16 & WHO = 22 Reference Frames](media_player.md#openwebnet-who-16-who-22-reference-frames).

### Quick Diagnostic Checklist

- **Ringing the doorbell fires no `myhome_doorbell_event`**:
  1. Open the [Bus Monitor](bus_monitor.md) (or **Developer Tools → Events → Listen to events** for `myhome_doorbell_event`) and press the outdoor bell button.
  2. If zero `WHO = 6` or `WHO = 8` frames appear, check the [Gateway Compatibility Matrix](#gateway-compatibility-who-6-8) and verify that your gateway is connected to the `AV` riser (or bridged to it via an `F422`).
  3. On a multi-gateway shared bus, confirm that `WHO = 6` / `WHO = 8` is delegated to the gateway that actually sees the door-entry frames.
- **`lock.unlock` fails with *"gateway rejected WHO=6 door-entry unlock"* or NACK (`*#*0##`)**:
  - `F454`, `F459`, `HomeTouch 3488`, `MyHomeServer1`, `F461`, `F455`, `MH201`, `F450`, and `F460` all reject `*6*10*<WHERE>##` with `*#*0##`. Either delegate `WHO = 6` to a capable shared-bus secondary (`MH202`, `MH200`, `F453`, `H4684`, `MH200N`, `F453AV`) on the door-entry bus, or wire an `MH`-bus dry-contact relay (`F411/2` / `F411/1N`) as a `WHO = 1` impulse `cover`.
  - If your gateway *does* support `WHO = 6`, verify the panel address (`4000`–`4099` vs `1`–`99`), whether a `#2` riser suffix is required (`"4001#2"`), or whether the lock sits behind an `F422` (`interface: "01"`).
- **Configured `lock:` entity does not appear in Home Assistant**:
  - Verify `myhome.yaml` formatting (nested under the gateway MAC address on multi-gateway installs), confirm `who: "6"` and a single-endpoint `where` (never `"0"` or `"4100"`), reload the integration, and check **Settings → System → Logs** for validation messages.
- **Doorbell fires two notifications on a multi-gateway installation**:
  - Two gateways wired to the same bus are still configured as `standalone`. Switch them to [Shared Bus topology](gateways.md#multi-gateway-shared-bus-support) so only the active subsystem owner emits `myhome_doorbell_event`.
- **`myhome.announce` fails with `announce_no_decoders`, plays no audio after a power outage, or clips the start of the chime**:
  - Ensure at least one streaming backend decoder is mapped in **Configure → Decoders**.
  - Check **Settings → System → Logs** for `MyHOME announce (...): decoder ... did not start playback within ...`: MyHOME automatically self-heals cold-boot container/loopback Home Assistant URLs onto the live LAN interface when `internal_url` is *Automatic*, so a remaining timeout warning indicates a VLAN/firewall block or an explicit `internal_url` / reverse-proxy mismatch (see [Troubleshooting — Announcements succeed without error, but no audio plays](troubleshooting.md#announcements-succeed-without-error-but-no-audio-plays-from-the-speaker-or-fails-after-a-power-outage)).
  - Increase `lead_in_ms` (or omit it to use the automatic `500 ms` warm / `1800 ms` cold padding).
  - On **Cambridge Audio / StreamMagic** players that drop short DLNA DMR clips, select the player's **Google Cast (`cast`)** entity in **Streaming companion** (see [Native Announcements & Intercom](media_player.md#native-announcements-intercom)).
- **Further help**: See [Troubleshooting](troubleshooting.md), [Known Limitations — Door Entry & Intercom](known_limitations.md#door-entry-and-intercom-who-6-who-8), and [Hardware Compatibility Matrix](../getting-started/hardware-compatibility.md#supported-bus-subsystems-who).
