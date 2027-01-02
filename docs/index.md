# MyHOME for Home Assistant

Welcome to the official documentation for the **MyHOME** Home Assistant integration.

This integration connects your BTicino / Legrand MyHOME SCS bus systems via OpenWebNet TCP/IP gateways (such as **F454**, **F455**, **F459**, **F461**, **MH200**, **MH200N**, **MH201**, **MH202**, **MyHomeServer1**, or **3488**) and USB/serial OpenZigBee gateways (**BTicino 3578** / **Legrand 088328**) directly into Home Assistant.

---

## 🌟 Next-Gen Architecture: v2.1

The v2.1 architecture builds on the modernized v2 foundation with integrated administration tooling, native audio intercom, USB OpenZigBee gateways, and expanded energy load control:

- **UI-First Configuration & MyHOME Administration Sidepanel**: Streamlined gateway setup, automatic on-wire bus discovery, and an integrated administrator [MyHOME Sidepanel](sidepanel.md) featuring gateway status, searchable WHO-grouped inventory, inline name/area editing, guided WHO=2 cover calibration with reusable travel profiles and `homeassistant://` device deep-links, and an embedded per-gateway Bus Monitor (with backward compatibility for existing `myhome.yaml` files and SCS groups).
- **Native Intercom, `MEDIA_ANNOUNCE` & `WHO = 22` Room Audio Zones**: Door-entry call events (`WHO = 8`), electric strike locks (`WHO = 6`), native `MediaPlayerEntityFeature.MEDIA_ANNOUNCE` (`tts.speak`, Assist, Music Assistant) and `myhome.announce` chime/TTS orchestration with atomic power/source/volume/group restore, plus full `WHO = 22`-only room amplifier zone support (`MyHomeServer1`, `F461`, `3488`) alongside `WHO = 16` F441/F441M matrices, F500/F500N FM RDS tuners, and `DecoderPool` streaming proxy with anti-hiss gain staging.
- **USB / Serial OpenZigBee Gateways (`BTicino 3578` / `Legrand 088328`)**: Native `19200 8N1` serial transport (direct USB or remote `socket://` / `rfc2217://`), zero-RF `.storage` startup, yield-aware mesh discovery, and `#9` lighting, cover, motion, and wireless switch support.
- **Energy Metering & `WHO = 18` Load Control**: Instantaneous power and cumulative energy sensors (`F520` / `F521` / `3522`) plus `F522` / `F523` load-control `Dimension 71` disconnected status (`binary_sensor`) and Enable / Force / End-force buttons (`WHO = 18`).
- **Native Automation Device Triggers & Bus Projection (`expose`)**: Automate physical CEN (`WHO = 15`) and CEN+ (`WHO = 25`) scenario pushbuttons directly in Home Assistant's automation builder (Short press, Long press, Release, and Rotary Encoder dials), and project HA entities back onto the SCS bus.
- **In-Band Diagnostic Bus Monitor & Lossless Trace Recorder**: Real-time Lovelace card (`custom:myhome-openwebnet-bus-monitor`) and admin-only gzipped background trace recorder (`myhome.start_bus_recording`) providing live frame monitoring, filtering, bus sweeping, and trace export without consuming extra gateway sockets.
- **Decoupled OWNd Engine**: Clean async protocol abstraction preventing drift, backed by strict typing, Platinum Quality Scale alignment, and 100% statement test coverage.

---

## 🧭 Navigation & Quick Links

<div class="grid cards" markdown>

-   :material-rocket-launch: __[Getting Started](configuration/README.md)__

    ---

    Step-by-step setup, adding your gateway via Config Flow, and initial bus scan.

-   :material-router-wireless: __[Gateways & Connection](configuration/gateways.md)__

    ---

    F454, F461, MyHomeServer1, MH200N, HMAC authentication, keep-alive, and worker tuning.

-   :material-usb-port: __[OpenZigBee USB Gateways](configuration/openzigbee.md)__

    ---

    `BTicino 3578` / `Legrand 088328` USB/serial setup, `#9` mesh discovery, and wireless devices.

-   :material-lightbulb: __[Lighting & Dimming](configuration/lights.md)__

    ---

    SCS on/off relays, dimmers, DALI DT8 tunable white, and RGB colour modes.

-   :material-window-shutter: __[Covers & Shutters](configuration/covers.md)__

    ---

    Timed-cover positioning model, full-run calibration, nonlinear profiles, and hardware status tracking.

-   :material-thermostat: __[Climate & Probes](configuration/climate.md)__

    ---

    Thermoregulation zones, 4-pipe fan-coils, push-driven temperature probes (`WHERE ≥ 100`).

-   :material-speaker: __[Sound System / Audio](configuration/media_player.md)__

    ---

    F441/F441M (`WHO = 16`) & `WHO = 22`-only room zones, F500/F500N FM RDS tuners, multiroom streaming proxy, and decoder pooling.

-   :material-doorbell-video: __[Intercom & Door Entry](configuration/intercom.md)__

    ---

    2-wire door entry (`WHO = 6 / 8`), electric strikes, `MEDIA_ANNOUNCE` / `myhome.announce` house intercom, and ready-to-use blueprints.

-   :material-gesture-tap-button: __[CEN & CEN+ Triggers](configuration/cen_cenplus.md)__

    ---

    Physical wall buttons, scenario triggers, and ready-to-use blueprints.

-   :material-view-dashboard-edit: __[Administration Panel](sidepanel.md)__

    ---

    Built-in MyHOME sidepanel for gateway inventory, guided cover calibration, reusable travel profiles, and live bus monitoring.

-   :material-monitor-dashboard: __[Bus Monitor & Tools](configuration/bus_monitor.md)__

    ---

    Real-time Lovelace bus monitor card, lossless trace recorder, and bus sweep utility.

-   :material-wrench: __[Repairs & Diagnostics](diagnostics/repair-issues.md)__

    ---

    Comprehensive resolution guide for Home Assistant Repairs and diagnostic telemetry.

-   :material-arrow-up-bold-circle: __[Upgrade from v0.9.4](migration/upgrade-from-094.md)__

    ---

    Step-by-step roadmap to migrate from legacy v0.9.4 YAML plants to the v2 architecture.

</div>

---

## 📦 Supported Gateways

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

See [Hardware Compatibility](getting-started/hardware-compatibility.md) for per-gateway startup discovery capabilities and firmware details.

> [!WARNING]
> **BTicino F460 is NOT supported over LAN**: BTicino restricts the **F460** exclusively to the **Home + Control** app and blocks remote LAN OpenWebNet subsystems (`BlockWho` on WHO `0, 1, 2, 4, 9, 14, 15, 18, 22, 29`, confirmed live on firmware `2.0.18`, [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)). Use a **BTicino F461** (not compatible alongside F460 on the same installation per BTicino `ST-00002702`) or another supported OpenWebNet gateway.

> [!TIP]
> **Keeping the F460 with Home Assistant**: If your installation already includes a coexisting SCS OpenWebNet gateway — such as a **HOMETOUCH `3488`** (Legrand `067259`), `F454`, `F455`, `F459`, or `MH202` — you can use that gateway for Home Assistant on port `20000` while leaving the **F460** in place for the official **Home + Control** app. Configure MyHOME with that gateway's IP address and its own OpenWebNet password — see [Keeping the F460 with Home Assistant](getting-started/hardware-compatibility.md#keeping-the-f460-with-home-assistant).

---

## 🛠️ Need Help?

- 💬 Join community discussions on the [OpenWebNet-HA GitHub Organization](https://github.com/OpenWebNet-HA/MyHOME/discussions).
- 🐛 Report bugs or submit diagnostic traces via [GitHub Issues](https://github.com/OpenWebNet-HA/MyHOME/issues).
- 📖 Inspect OpenWebNet protocol specifications in the [WHO Catalog](openwebnet-who-specifications.md).
