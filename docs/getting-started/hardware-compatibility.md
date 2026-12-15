# Hardware Compatibility Matrix

The MyHOME integration supports official BTicino and Legrand OpenWebNet SCS bus gateways communicating via TCP/IP sockets, as well as USB/serial OpenZigBee coordinators (`BTicino 3578` / `Legrand 088328` — see the [OpenZigBee Guide](../configuration/openzigbee.md)).

---

## Supported Gateways

<!-- GATEWAY_PROFILES_START -->
| Gateway Model | Protocol Support | Max Command Workers | Inter-Frame Delay | UPnP Discovery | Notes |
|---|---|---|---|---|---|
| **F454** | OpenWebNet / HMAC | 4 workers | 50 ms | ✅ Port 49153 | Full high-speed multi-session support |
| **F459** | OpenWebNet / HMAC | 4 workers | 50 ms | ❌ Manual | Web server gateway (F454 successor; WHO 4 humidity DIM 60, WHO 5/8/16/22) |
| **F455** | OpenWebNet / HMAC | 4 workers | 50 ms | ✅ Port 80 | Basic gateway (single SCS bus; HMAC-SHA1 / numeric OPEN) |
| **F450** | OpenWebNet | 1 worker | 100 ms | ❌ Manual | BACnet / OpenWebNet thermoregulation gateway (WHO 4 only via bacclient) |
| **F460** *(Unsupported over LAN)* | OpenWebNet / HMAC | 4 workers | 50 ms | ❌ Manual | ❌ **Not supported over LAN** — Home + Control only; stock firmware blocks WHO 0, 1, 2, 4, 9, 14, 15, 18, 22, 29 for non-localhost clients (`BlockWho`, confirmed live on fw 2.0.18, #1080). Use **F461** instead (F460 & F461 are mutually exclusive). |
| **F461** | OpenWebNet / HMAC | 4 workers | 50 ms | ❌ Manual | Compact DIN Ethernet Web Server |
| **3488 / 067259** | OpenWebNet / HMAC | 2 workers | 50 ms | ❌ Manual | 7" HOMETOUCH colour touch screen (SMARTDES, local OpenWebNet server on port 20000) |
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
> **BTicino F460 (`MyHOME Server`) is NOT supported over LAN**: Per BTicino official documentation and developer support, the **F460** is exclusively for the **Home + Control** app and is incompatible with third-party OpenWebNet over LAN. Stock F460 firmware configures `cfg/openserver` with `BlockWho=0,1,2,9,4,14,15,18,22,29` for all non-localhost TCP clients (verified on emulated firmware `2.0.12` and confirmed live on physical firmware `2.0.18` in [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)). Even though TCP port `20000`, HMAC-SHA256 authentication, and gateway identification (`WHO=1013` `OBJECT_MODEL = 132`) succeed, all lighting, shutter, climate, energy, and audio requests are rejected with `*#*0##` (`NACK`) and omitted from the event stream. When MyHOME recognizes an F460 over LAN, it shows a setup warning and raises the `unsupported_gateway_remote_blocked` repair issue. For Home Assistant, replace it with a **BTicino F461** (third-party OpenWebNet server — per BTicino `ST-00002702`, **F460 and F461 are mutually exclusive and cannot be used together on the same installation**) or another supported OpenWebNet gateway.

> [!NOTE]
> Gateways with only **1 concurrent command session** (such as the MH200N, MH200, or MH201) are automatically tuned with command pacing (100–150 ms) to avoid queue flooding. Modern multi-session gateways (F454, F455, MyHomeServer1) use 20–50 ms pacing with worker pools (up to 4 workers).

---

## Supported Bus Subsystems (`WHO`)

| Subsystem | WHO Code | Home Assistant Platform | Typical Hardware Modules |
| :--- | :---: | :--- | :--- |
| **Lighting** | `1` | `light`, `switch` | F411/1, F411/2, F411/4, F418 (dimmer), F429 (DALI), 3560, L4652 |
| **Automation / Covers** | `2` | `cover` | F401, F411, LN4672M2, 67557 |
| **Thermoregulation** | `4` | `climate`, `sensor` | 3550, 4695 (Central Units), 3455, L4691, L4577, F430/2, F430/4 |
| **Burglar Alarm** | `5` | `alarm_control_panel` | 3485, 3486 (Central Units), 3480 |
| **Door Entry** | `6` | `lock`, event bus | Entrance panel door locks (`4000`–`4099`) and indoor-unit releases — *requires a gateway that routes `WHO 6` and sees the door-entry riser (`MH200`, `MH202`, `F453`, `F453AV`, `H4684`, `MH200N`, `L4686SDK`; unverified: `F452`, `F452V`, `H4890`); `F454` / `F459` / `3488` route only `WHO 8`; `F450` / `F455` / `F460` / `F461` / `MH201` / `MyHomeServer1` lack WHO 6* |
| **Video Door Entry / Intercom** | `8` | event bus | 2-wire entrance panels (`PE1`–`PE4`) — *requires a gateway that sees the door-entry riser (`F454`, `F459`, `3488`; unverified: `F453AV`, `F452`, `F452V`; or `MH200`/`MH200N`/`MH202` when the riser reaches their bus)* |
| **Gateway Diagnostics** | `13` | `diagnostics`, `repair` | Gateway internal RTC clock, firmware, uptime, device types |
| **Scenario Control (CEN)** | `15` | `device_trigger`, `event` | 3477, L4651/2, L4652/2 (Short / Long press) |
| **Sound System** | `16` | `media_player`, `number`, `button` | F441, F441M (Audio matrix), L4561N / L4561, L4560, 3482, 3495 (Audio source interfaces & isolator), H4562, L4562, F502, 3484, 3487 (Room amplifiers), F500, F500N, F500COAX (FM RDS Tuners) |
| **Energy Management** | `18` | `sensor`, `binary_sensor`, `button` | F520, F521, F522, F523, 3522 (including F522/F523 load-control `Dimension 71` status `binary_sensor` and Enable/Force/End-force `button` controls) |
| **Sound Diffusion** | `22` | `media_player`, `number`, `button` | Full room amplifier zone discovery, control, Dynamic Proxy streaming, speaker groups, and announcements on `WHO 22`-only gateways (`MyHomeServer1`, `F461`, `3488`), plus F500/F500N/F500COAX FM RDS tuners (`5#2#S` / `2#S`) and active-source area tracking (`4#<area>`) |
| **Scenario Control (CEN+)** | `25` | `device_trigger`, `event` | L4652/3, LN4652, H4652 (Rotary dials, pushbuttons) |

> [!IMPORTANT]
> **Door Entry & Intercom (`WHO = 6 / 8`) — `MH` vs `AV` Bus Separation**: BTicino 2-wire door entry (`AV` SCS riser) and home automation (`MH` SCS bus) are physically separate buses unless bridged through an `F422` SCS/SCS interface; an A/V gateway (`F454`, `F459`, `F453AV`) connects to the `AV` riser itself. Dual-bus indoor touchscreens such as **HomeTouch `3488`** (Legrand `067259`, `SMARTDES` firmware) have isolated `MH SCS BUS` and `AV SCS BUS` terminals (they do **not** bridge door-entry frames onto `MH`); while `3488` does run a local HMAC-authenticated OpenWebNet server on TCP port `20000` for `MH` automation, climate, energy, and `WHO 22` (`IsGateway=1`, `ForceHMAC=1`, verified live on firmware `3.2.5`), its `bt_vct` translator handles `WHO 8` only and rejects `WHO 6`. Gateways without the `bt_vct` door-entry translator (**`MyHomeServer1`**, **`F455`**, **`F461`**, **`F450`**, **`F460`**) NACK `*6*10*<where>##` with `*#*0##`, and so do **`3488`**, **`F454`**, and **`F459`**, whose `bt_vct` handles `WHO 8` only. On such plants, either drive gates/strikes via an `MH`-bus dry-contact relay (`F411/2`, `F411/1N`, or `F411/4` with interposing relays; `WHO = 1` impulse cover) or add a gateway that routes `WHO 6` and sees the riser (`MH200`, `MH202`, `F453`) in **Shared Bus → Secondary** mode with `WHO 6` (and `WHO 8` for doorbells) delegated to it.

> [!NOTE]
> **Sound System (`WHO = 16` / `WHO = 22`) Wiring**: The 2-wire SCS bus carries both digital commands (amplifier power, volume, and input routing via OpenWebNet `WHO = 16`, plus FM tuner control and active-source area telemetry on `WHO = 16` / `WHO = 22`) and modulated stereo audio simultaneously over the same 2-wire bus. External audio streamers connect their stereo analog line-out to an audio source interface (e.g. Legrand / BTicino L4561N, L4560, or 3482), which modulates the audio onto the 2-wire SCS bus into the F441/F441M matrix inputs S1–S4. For full details and the official wiring schematic, see the [Sound System / Media Player Guide](../configuration/media_player.md).

---

## Gateway Startup Discovery Capabilities

During startup initial discovery, status queries are gated by the gateway profile (the WHOs it advertises) and then by what the gateway firmware actually forwards: a general request the firmware drops before the bus (`*#4*0##`, `*#16*0*5##` on the models noted below) is left out even though the profile advertises its WHO, and the climate zones of the SCS-only models among them ask `*#4*<WHERE>*0##` themselves. The second column is the profile, the third what the sweep sends:

<!-- GATEWAY_DISCOVERY_START -->
| Gateway Model | Profile Subsystems (advertised) | Startup Sweep Requests (sent) | Profile Support Notes |
| :--- | :--- | :--- | :--- |
| **MH202** | WHO 1, 2, 4, 5, 16, 18 | WHO 1, 2, 5, 16, 18 (firmware drops `*#4*0##`) | Burglar Alarm (`*#5*0##`), Sound (`bt_difson` firmware-verified, own-firmware-oracle), and Energy (`*#18*51*...`) queries. The `010024` firmware drops `*#4*0##` (own-firmware-oracle), so climate zones are polled with `*#4*<WHERE>##` (#866). |
| **H4890 / AM4890** | WHO 1, 2, 4, 5, 16, 18 | WHO 1, 2, 4, 5, 16, 18 | Supports Burglar Alarm, Sound (`*#16*0*5##`), and Energy meter 51 queries. |
| **F454** | WHO 1, 2, 4, 5, 16, 18 | WHO 1, 2, 5, 16, 18 (firmware drops `*#4*0##`; `*#4*0#0*20##` sent in place of `*#4*0##`) | Full lighting, cover, burglar alarm (`cosoai` on `scsai:21001`, confirmed in live corpus), sound (`bt_difson` firmware-verified), and energy meter 51 queries. The `020051` firmware drops `*#4*0##` (own-firmware-oracle), so the sweep asks every actuator in its place (`*#4*0#0*20##`); zones are polled with `*#4*<WHERE>##` (#629, #866). |
| **F459** | WHO 1, 2, 4, 5, 16, 18 | WHO 1, 2, 5, 16, 18 (firmware drops `*#4*0##`; `*#4*0#0*20##` sent in place of `*#4*0##`) | Lighting, cover, burglar alarm (`cosoai` on `scsai:21001`), sound (`bt_difson` firmware-verified, own-firmware-oracle), and energy meter 51 queries. The `020105` firmware drops `*#4*0##` (own-firmware-oracle), so the sweep asks every actuator in its place (`*#4*0#0*20##`); zones are polled with `*#4*<WHERE>*0##`. |
| **F452 / F452V** | WHO 1, 2, 4, 16, 18 | WHO 1, 2, 4, 16, 18 | Lighting, cover, climate, sound (unmeasured class default), and energy meter 51 queries. Alarm query omitted. |
| **F453 / F453AV** | WHO 1, 2, 4, 5, 16, 18 | WHO 1, 2, 5, 16, 18 (firmware drops `*#4*0##`; `*#4*0#0*20##` sent in place of `*#4*0##`) | Lighting, cover, climate, burglar alarm (`bt_alarm` firmware-verified on F453/F453AV), sound (`bt_difson` firmware-verified on F453/F453AV), and energy meter 51 queries. On Gen B (`F453`/`F453AV`), `*#4*0##` polls non-existent zone 0 point-to-point (own-firmware-oracle `findings/bt-termo.md` QUIRK-15) and stalls with 0 replies on physical plants, so the sweep asks every actuator in its place (`*#4*0#0*20##`) and each climate zone asks `*#4*<WHERE>*0##` itself. |
| **3488 / 067259** | WHO 1, 2, 4, 18 | WHO 1, 2, 18 (firmware drops `*#4*0##`; `*#4*#0##`, `*#4*0#0*20##` sent in place of `*#4*0##`) | HOMETOUCH 7" touch screen (SMARTDES, local HMAC OpenWebNet server on TCP port 20000): lighting, cover, climate, and energy meter 51 queries. Sound is WHO 22 only (no `bt_difson`; WHO 16 refused, own-firmware-oracle `030205`). The firmware drops `*#4*0##`, so the sweep asks the central unit's status (`*#4*#0##`) and every actuator (`*#4*0#0*20##`) in its place; zones are polled with `*#4*<WHERE>##` (confirmed live on fw 3.2.5). Alarm query omitted. |
| **F460** *(Unsupported over LAN)* | WHO 1, 2, 4, 18 | WHO 1, 2, 18 (firmware drops `*#4*0##`; `*#4*#0##`, `*#4*0#0*20##` sent in place of `*#4*0##`) | ❌ **Not supported over LAN**: BTicino restricts F460 exclusively to Home + Control — stock `cfg/openserver` sets `BlockWho=0,1,2,9,4,14,15,18,22,29` on all non-localhost TCP clients (confirmed live on fw 2.0.18, #1080), so no startup sweep runs and no lights, shutters, climate, energy, or audio devices are discovered or controlled over LAN (the WHO list above applies to localhost/`127.0.0.1` emulation only). Replace with **F461** (mutually exclusive with F460 per `ST-00002702`) or another supported OpenWebNet gateway. |
| **F461** | WHO 1, 2, 4, 18 | WHO 1, 2, 18 (firmware drops `*#4*0##`; `*#4*#0##`, `*#4*0#0*20##` sent in place of `*#4*0##`) | Lighting, cover, and energy meter 51 queries. Sound is WHO 22 only (no `bt_difson`; every WHO 16 frame refused, own-firmware-oracle `020011`, confirmed live on 2.0.11). The firmware also drops `*#4*0##`, so the sweep asks the central unit's status (`*#4*#0##`) and every actuator (`*#4*0#0*20##`) in its place; zones are polled with `*#4*<WHERE>##`. Alarm query omitted. |
| **F455** | WHO 1, 2, 4, 18 | WHO 1, 2, 18 (firmware drops `*#4*0##`; `*#4*0#0*20##` sent in place of `*#4*0##`) | Entry-level bare-metal gateway (`F455_1_1_2.bin` disassembly + live 1.0.76): lighting, cover, and energy meter 51 queries. A physical F455 1.0.76 ACKed `*#4*0##` after 9.1 s with no zone frame although its zones answer single reads (`tests/fixtures/traces/issue_466`), so the sweep asks every actuator in its place (`*#4*0#0*20##`); a climate zone that stays silent is asked read by read after the sweep (#466, #932). Sound (WHO 16/22) absent; Alarm (WHO 5) omitted from sweep. |
| **F450** | WHO 4 | none (firmware drops `*#4*0##`; `*#4*0#0*20##` sent in place of `*#4*0##`) | BACnet / OpenWebNet thermoregulation gateway (`020010` via `bacclient`): routes WHO 4 (`bt_termo`) and WHO 13/10xx (`bt_device`) only. Drops `*#4*0##` (own-firmware-oracle), so the sweep asks every actuator (`*#4*0#0*20##`) in its place; lighting, cover, alarm, sound, and energy are absent. |
| **MyHomeServer1** | WHO 1, 2, 4, 18 | WHO 1, 2, 18 (firmware drops `*#4*0##`; `*#4*#0##`, `*#4*0#0*20##` sent in place of `*#4*0##`) | Lighting, cover, and energy meter 51 queries. Sound is WHO 22 only (no `bt_difson`; every WHO 16 frame refused, own-firmware-oracle `028206`, confirmed live on 3.87.13). The firmware also drops `*#4*0##`, so the sweep asks the central unit's status (`*#4*#0##`) and every actuator (`*#4*0#0*20##`) in its place; zones are polled with `*#4*<WHERE>##`. Alarm query omitted. |
| **MH201** | WHO 1, 2, 4, 18 | WHO 1, 2, 18 (firmware drops `*#4*0##`; `*#4*0#0*20##` sent in place of `*#4*0##`) | Bare-metal scenario programmer (`MH201_3_6_44_signed.bin` disassembly + live 3.3.6 / 3.6.43): lighting, cover, climate, and energy meter 51 queries. `*#4*0##` returns no zone frames (`tests/fixtures/traces/issue_466`), so the sweep asks every actuator in its place (`*#4*0#0*20##`, `0x08044eb2`) and each climate zone asks `*#4*<WHERE>*0##` itself. Sound (WHO 16/22) and Alarm (WHO 5) are absent from firmware. |
| **MH200** *(Legacy)* | WHO 1, 2, 4, 5, 16 | WHO 1, 2, 5, 16 (firmware drops `*#4*0##`) | Lighting, cover, climate, burglar alarm (`bt_alarm` firmware-verified), and sound queries (`bt_difson` hardware and firmware-verified). The `020102` firmware drops `*#4*0##` (own-firmware-oracle), so its climate zones ask `*#4*<WHERE>*0##` themselves. Energy query omitted. |
| **MH200N** | WHO 1, 2, 4, 5, 16, 18 | WHO 1, 2, 5, 16, 18 (firmware drops `*#4*0##`; `*#4*0#0*20##` sent in place of `*#4*0##`) | Lighting, cover, climate, burglar alarm (`bt_alarm` firmware-verified), sound (`bt_difson` hardware and firmware-verified), and energy meter 51 queries (`bt_supervisione` in the `010108` image; a physical MH200N 1.1.8 answers `*#18*51*51##`, `tests/fixtures/traces/issue_466`). On Gen B (`MH200N`), `*#4*0##` polls non-existent zone 0 point-to-point (own-firmware-oracle `findings/bt-termo.md` QUIRK-15) and stalls with 0 replies on physical plants, so the sweep asks every actuator in its place (`*#4*0#0*20##`) and each climate zone asks `*#4*<WHERE>*0##` itself. |
| **H4684 / H/L4684** | WHO 1, 2, 4, 5, 16 | WHO 1, 2, 5, 16 (firmware drops `*#4*0##`) | Lighting, cover, climate, burglar alarm (`bt_alarm` firmware-verified), and sound queries (`bt_multi` WHO 22 also enabled on firmware >= `6.0.0`). Both `020054` (own-firmware-oracle) and live `6.0.11` (`tests/fixtures/traces/issue_466`) drop `*#4*0##`, so each climate zone asks `*#4*<WHERE>*0##` itself; the SSDP spellings `H/L4684` and `HL4684` resolve to `H4684Profile`. Energy (WHO 18) is absent (`bt_supervisione` not shipped). |
| **Legrand 3578 / BTicino 3578** | WHO 1, 2 | WHO 1, 2 | OpenZigBee USB coordinator (`WHO 1, 2, 13`): boots from cached `.storage` inventory (`0` RF frames) and runs yield-aware `*13*65*##` / `*#13**66*<p>##` mesh scans with unicast `WHO 1 / 2` polling. |
<!-- GATEWAY_DISCOVERY_END -->

