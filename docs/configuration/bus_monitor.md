# Lovelace Bus Monitor Card & Diagnostics

The MyHOME integration includes an embedded, real-time **OpenWebNet Bus Monitor** Lovelace card for inspecting SCS bus traffic, diagnosing communication issues, and generating trace reports.

---

## 🖥️ Overview & Architecture

Unlike traditional external diagnostic tools that require a separate gateway socket (which can exhaust the gateway's limited socket pool), the MyHOME Bus Monitor operates **completely in-band**:

- **Zero Socket Overhead**: It taps directly into the integration's existing persistent Event Session and Command Session.
- **Bounded Circular Buffer**: Maintains the latest 500 captured bus frames in a lightweight ring buffer in memory.
- **Real-Time WebSocket Streaming**: Frames are streamed live to the Lovelace frontend using Home Assistant's native WebSocket API.

```
┌─────────────────┐       ┌─────────────────┐
│ Event Session   │       │ Command Session │
│   (Bus RX)      │       │   (Bus TX)      │
└────────┬────────┘       └────────┬────────┘
         │                         │
         └───────────┬─────────────┘
                     ▼
       ┌───────────────────────────┐
       │     In-Band Packet Tap    │
       │   (bus_monitor.py: 500)   │
       └─────────────┬─────────────┘
                     ▼
       ┌───────────────────────────┐
       │   WebSocket Subscription  │
       │(myhome/bus_monitor/stream)│
       └─────────────┬─────────────┘
                     ▼
       ┌───────────────────────────┐
       │ Lovelace Dashboard Card   │
       │  (myhome-bus-card.js)     │
       └───────────────────────────┘
```

### WebSocket API Endpoints

All real-time streaming, history backfill, diagnostic frame injection, and cover calibration trace exports run over Home Assistant's native WebSocket API (`custom_components/myhome/websocket.py`):

| WebSocket `type` | Access | Parameters & Limits | Description |
| :--- | :---: | :--- | :--- |
| `myhome/bus_monitor/stream` | **Administrator** | Optional `mac`, `who`, `where`, `direction` (`all`, `rx`, `tx`, `ack`, `nack`) | Live push subscription forwarding matching bus frames as they arrive. |
| `myhome/bus_monitor/history` | **Administrator** | Optional `mac`, `limit` (`1–1000`, default `100`; backend ring holds `500`), `who`, `where`, `direction` | Returns buffered historical frames from the in-memory circular buffer. |
| `myhome/bus_monitor/info` | **Administrator** | Optional `mac` | Returns gateway model (`model` and normalized `model_key`), firmware, host/port, `OWNd` & integration versions, active `crash_protections` summary, and ring-buffer stats. |
| `myhome/bus_monitor/check_frame` | **Administrator** | Required `frame`, optional `mac` | Read-only safety preflight returning whether a candidate OpenWebNet frame is valid, hard-blocked by blanket or active/delegated gateway Firmware Oracle crash rules, or carries a non-blocking caution warning. |
| `myhome/bus_monitor/send` | **Administrator** | Required `frame`, optional `mac` | Transmits a validated raw OpenWebNet frame (enforces single-frame ASCII syntax, blocks signaling frames, and refuses blanket as well as active/delegated gateway Firmware Oracle crash frames). |
| `myhome/bus_monitor/clear` | **Administrator** | Optional `mac` | Clears the backend circular frame buffer and resets RX/TX counters. |
| `myhome/cover/calibration_trace` | **Administrator** | Optional `mac` | Exports recorded cover calibration run traces and timing anchors for the gateway. |

---

## 🎴 Adding the Card to your Lovelace Dashboard

The frontend card is bundled directly with the integration and registered automatically under `custom:myhome-openwebnet-bus-monitor` (with `custom:myhome-bus-card` registered as a backward-compatible alias).

### Method 1: UI Dashboard Editor
1. In Home Assistant, open your dashboard and click the pencil icon (**Edit Dashboard**).
2. Click **Add Card** and choose **Manual** (at the bottom).
3. Paste the following configuration:

```yaml
type: custom:myhome-openwebnet-bus-monitor
# Note: custom:myhome-bus-card is also supported as an alias
title: MyHOME OpenWebNet Bus Monitor
max_frames: 500          # Optional: 50–1000 (step 50, default 500)
# mac: "00:03:50:01:02:03"  # Optional: pin to a specific gateway MAC on multi-gateway plants
```

4. Click **Save**.

---

## 🔍 Card Controls & Features

The card interface provides a live telemetry stream and controls:

### 1. Live Streaming Controls
- **▶️ Resume / ⏸️ Pause**: Pause the live scrolling stream to examine a specific sequence of frames without new telegrams pushing it out of view.
- **🗑️ Clear**: Clears the current frontend display buffer and resets the backend ring buffer and RX/TX counters.

### 2. Powerful Filtering
- **Filter by WHO Subsystem (`<select>` dropdown)**: Choose `All Subsystems` or isolate any of the **21** built-in `WHO` catalog entries (`WHO = 0, 1, 2, 3, 4, 5, 6, 7, 9, 13, 14, 15, 16, 17, 18, 22, 24, 25, 1001, 1004, 1013`), plus any unknown `WHO` codes dynamically learned from live bus traffic.
- **Direction Filter (`<select>` dropdown)**: Switch across **5** direction/signaling options — `All`, `RX` (inbound bus events), `TX` (outbound commands from Home Assistant), `ACK` (`*#*1##`), or `NACK` (`*#*0##`).
- **Substring & Field-Prefix Search**: Case-insensitive substring search across `where`, `what`, `dimension`, and `raw` frame text, or targeted prefix queries using `where:`, `what:`, `dim:`, or `raw:` (also accepts `=`, e.g. `where:12`, `what:1`, `dim:20`, `raw:*#4*`; plain substring matching, not regular expressions).

### 3. Capturing: Start Trace vs Sweep Bus

Two ways to begin a capture. **Both are harmless** — neither can switch a load, move a shutter or touch the alarm.

- **🔴 Start Trace / ⏹ Stop Trace**: clears the buffer and records what the bus says while you reproduce a problem (press a wall switch, run an automation, move a cover); the badge shows **● REC**. Nothing is sent. **Stop Trace** freezes the buffer (same as Pause) so the export is exactly what you reproduced; **Resume** returns to the live view. Use this for bug reports about behaviour.
- **🧹 Sweep Bus**: clears the buffer and invokes `myhome.sweep_bus`, which sends one read-only status request per subsystem; every device answers with its current state, so the buffer becomes a **device inventory**. Use this for "which devices does the integration see" questions (duplicates, missing zones).
- **Clear** returns to trace mode. Without pressing anything, the live buffer is a trace.
- **Across an HA restart**: the card keeps its buffer and, once Home Assistant is back, backfills the new process's ring (up to **Max Frames**, default 500 = the whole ring), so the startup status replies are in the next export. If you set **Max Frames** below 500 in the card config, raise it for this. **Download diagnostics** (integration page → ⋮) right after the restart is the backup: it carries the whole 500-frame ring as well.
- The blue **ⓘ** button in the title row (next to the LIVE / REC / PAUSED badge) opens this explanation inside the card; it turns amber while open.

### 4. Export / Copy
- **💾 Export Trace / Export Sweep**: downloads the frames **currently shown** (active WHO / WHERE / direction filters applied) as a structured `.json` file with timestamps, parsed attributes, direction and ACK/NACK flags. The label follows the capture kind you chose, and so does the file name:

  ```
  myhome_<kind>_<gateway model>_<filter>_<UTC timestamp>.json
  myhome_trace_MH200N_all_2026-09-13T11-52-19.json        passive capture, no filter
  myhome_trace_MH200N_who2-rx_2026-09-13T11-53-07.json    passive capture, WHO=2 + RX filter
  myhome_sweep_MH200N_all_2026-09-13T11-52-19.json        buffer populated by a Sweep Bus click
  ```

  Clear the filters first if you want the whole buffer.

- **📋 Copy Trace / Copy Sweep**: copies the same shown frames as a markdown diagnostic bundle (environment, gateway, capture kind, active filter, frames) to the clipboard and opens the GitHub issue form.

### 5. Transmit frame (⚠️ direct bus command)

The bar at the bottom writes a raw OpenWebNet frame to the SCS bus exactly as typed. That **can** switch loads, move shutters, or arm/disarm the burglar alarm, so it is disabled until you tick **I understand the risk** in the orange bar above it; the bar turns red while armed. The active target gateway model and firmware are shown in the stats bar (refreshed automatically when arming), and as you type the card runs a live read-only preflight check against `myhome/bus_monitor/check_frame` before you can click **Send**. Untick the checkbox when you are done. Start Trace and Sweep Bus never use this path. (The backend additionally refuses the command for non-administrator users.)

> [!NOTE]
> **Gateway-Aware Firmware Oracle Crash Protection**
> - **Blanket crash rules (13 rules, blocked on every gateway)**: Structurally invalid or concatenated multi-frame (`##`) strings, signaling frames (`*#*1##`, `*#*0##`), WHO 4 Dimension 22 frames without a split-unit actuator token (such as `*#4*1*22##`, `*#4*0*22##` or `*#4*#0*22##`; the published split-unit form `*#4*3#Z#N*22##` / `*#4*3#Z#N*#22*...##` remains allowed with OWNd >= 2.0.0b12), WHO 4 `bt_termo` crash vectors (`CRASH-01` bare `#` in `WHERE` or normal-command `WHAT`, `CRASH-03` `>= 5`-char `WHO` / `>= 20`-char `WHAT` / `>= 10`-char primary `WHERE` / `>= 5`-char dimension-write first value including 5-digit Dimension 14 setpoints, and `CRASH-04` missing required values on `#14` and `#7` writes on Gen C & Gen D), WHO 18 Dimension 52 invalid years and non-write WHO 18 dimension requests with `>= 10`-char `DIMENSION` or primary `WHERE` (`bt_supervisione` 10-byte `gr_req`/`dove_req` buffer overflow on `3488`/`F460`/`F461`), WHO 1 empty WHERE (`*#1*##`), bare WHO 22 `WHAT` commands without `#params`, incomplete or empty `#params` on WHO 22 `WHAT`s (`{2, 21, 22, 23, 44, 45}` 1-param forms and empty `#` forms like `*22*36#*3#1#1##`; `0#<mm>` and `1#<mm>` remain allowed), unstructured WHO 22 `WHERE` requests (exempting `WHERE = 6`), and incomplete WHO 22 speaker `WHERE` addresses (`3`, `3#<A>`, `5#3#<A>` missing `#<P>`) are always hard-blocked.
> - **Per-gateway crash rules (blocked for the active gateway model)**: Frames proven by the Firmware Oracle (and bare-metal firmware disassembly) to crash or corrupt specific gateway models are blocked when targeting those models — including WHO 13 network dimensions `10`/`11`/`12` on `H4684`/`MH200`, WHO 13 dimension `50` on `F453`/`F453AV`/`MH200N`, WHO 13 clock-resetting reads, non-`#` value-bearing report forms, and truncated `#0`/`#1` writes (canonical empty-`WHERE` local-dimension reads and report forms such as `*#13**0##` / `*#13**1##` / `*#13**10*200##` on `L4686SDK`, and `WHERE=0`/`#0` (mod `2^32`) frames, leading-zero or non-local empty-`WHERE` reads and report forms such as `*#13**00##` / `*#13**01##` / `*#13**010*200##` / `*#13**66*0##` / `*#13**18*0##` / `*#13**50*200##`, plus bare-metal mod-256 `WHO > 255` and `DIMENSION > 255` aliases such as `*#269**0##` / `*#13**256##` / `*#13**#256*##` on `F455` and `L4686SDK`), bare WHO 22 `WHAT` `33`/`44`/`45` on affected `bt_multi` models, and `MH202` WHO 4 (`001`–`099` all-probes, dimensionless `000`/`100..900`/`0001..0099` numeric status WHERE, and dimensionless actuator-`#` status WHERE forms `Z#N` / 3+-token `...#L#I`) and WHO 1 status WHERE crashes (`1111`, `<addr>#4`, `<addr>#4#19+`).
> - **Shared-bus delegation awareness**: On multi-gateway plants, preflight and send enforcement resolve the effective delegated or failover gateway via a side-effect-free peek path for non-WHO-13/1013 frames (while WHO 13/1013 remain local to the primary gateway) and show both the target and delegating gateway in the card notice when a frame is blocked.
> - **Live UI preflight & non-blocking cautions**: Hard-blocked frames disable **Send** immediately and display an inline red notice naming the target gateway, reason, and Firmware Oracle reference; backend rejections also render inline with `ERR_INVALID_FORMAT` (without browser alert popups). Frames known to stall replies (`no-reply` patterns, including WHO 1 `WHAT = 19` on `H4684`/`MH200`, WHO 14 status/dimension frames and WHO 22 `WHAT` `54`/`60`/`>= 99` or Dimension 6 `>= 33` on `MH202`, and WHO 13 Dimension 27 on `3488`, `MH200`, `MH200N`, and `MyHomeServer1` when unpopulated) and model-specific crash frames on unidentified (`Generic`) or unemulated gateways display a non-blocking amber caution notice while leaving **Send** enabled (requiring an explicit confirmation press when triggered via fast `Enter` before the debounce completes).

### 6. Time stamps

Frames are stamped in **UTC** by the integration (`timestamp` / `iso_time`) and rendered by the card in the **browser's local time zone**, so they line up with the Home Assistant logbook. Exports keep the UTC values. *(#305)*

### 7. Permissions

All seven Bus Monitor and calibration-trace WebSocket endpoints (`stream`, `history`, `info`, `check_frame`, `send`, `clear`, and `myhome/cover/calibration_trace`) require a Home Assistant **administrator** user (`@require_admin`). A non-administrator account (or a kiosk/long-lived token created by one) gets `Unauthorized` for the entire card — both because live SCS bus traffic exposes household presence, burglar-alarm partitions, and door-entry activity, and because a raw `*5*…##` frame can arm or disarm the burglar alarm.

---

## 📄 Exported Capture Format

Every export starts with a `capture` block describing what the file is, so it stays self-explanatory even after it is renamed:

```json
"capture": {
  "kind": "sweep",
  "started_at": "2026-09-13T11:52:15.104Z",
  "filters": { "who": "2", "where": null, "direction": "rx" },
  "window": {
    "first": "2026-09-13T11:49:44.845Z",
    "last": "2026-09-13T11:52:18.911Z",
    "frames": 37,
    "buffer_frames": 200,
    "buffer_depth": 200,
    "truncated": true
  }
}
```

`truncated: true` means the ring buffer had already wrapped when you exported — the first frame of a sequence you are looking for may have been evicted. Then follow `environment`, `gateway`, `telemetry` and `frames`; each frame adheres to the following schema (`direction`, `dimension` and the ACK/NACK flags are included in exports since 2.0.0b13):

```json
{
  "timestamp": 1726085842.123,
  "iso_time": "2026-09-11T20:17:22.123456+00:00",
  "direction": "rx",
  "raw": "*1*1*21##",
  "who": "1",
  "where": "21",
  "what": "1",
  "dimension": null,
  "is_ack": false,
  "is_nack": false
}
```

---

## 💾 Lossless Background Bus Trace Recorder (`myhome_traces/`)

While the Lovelace Bus Monitor card is ideal for interactive debugging and quick captures, its in-memory ring buffer holds the latest **500 frames** (and deduplicates rapid identical frames within 200 ms). For multi-hour or multi-day troubleshooting — such as intermittent climate drops, overnight power/energy polling, rapid dimmer steps, scene bursts, or diagnosing command latency and `ACK`/`NACK` outcomes — use the built-in **lossless background bus trace recorder** (`myhome_bus_trace_v1`):

| Capability | Live Bus Monitor Card (UI Ring Buffer) | Background Bus Trace Recorder (`myhome_traces/`) |
| :--- | :--- | :--- |
| **Capacity & Retention** | Latest `500` frames in RAM | Daily-rotated `.jsonl.gz` files under `<config>/myhome_traces/` (`1`–`500` MB cap, default `50` MB; `0.1`–`720` h, default `168` h = 7 days) |
| **Gateway Socket Usage** | Zero extra sockets (in-band tap) | Zero extra sockets (taps existing event & command sessions in-band) |
| **Rapid Repeats & Command Outcomes** | 200 ms UI dedup window | Tapped **before** deduplication — preserves rapid bursts, dimmer steps, cross-session echoes, and `cmd_done` latency / `ACK` / `NACK` outcomes |
| **Across Home Assistant Restarts** | Backfills up to 500 frames in the open browser card | Persists state in `.active_recording_<entry_id>.json` and **resumes automatically** after restarts until duration or size cap is reached |
| **Disk Flushing** | Manual export from browser | Buffered in RAM and flushed asynchronously off the event loop every `30 s` (or `64 KiB`) in compressed gzip blocks |

### Managing Background Recordings

All three recorder actions are **administrator-only** and documented in full under [Integration Services Reference](services.md):

1. **Start recording** with [`myhome.start_bus_recording`](services.md#18-myhomestart_bus_recording) (`redact: true` by default hashes the gateway MAC tag and scrubs credentials, IP/MAC/hostname network frames, RDS text, and hardware serials while keeping timestamped household bus activity):

```yaml
action: myhome.start_bus_recording
data:
  duration_hours: 168
  max_megabytes: 50
  redact: true
```

2. **Check progress and active segment filenames** with [`myhome.bus_recording_status`](services.md#20-myhomebus_recording_status):

```yaml
action: myhome.bus_recording_status
response_variable: trace_status
```

3. **Stop recording and flush buffered frames cleanly** with [`myhome.stop_bus_recording`](services.md#19-myhomestop_bus_recording):

```yaml
action: myhome.stop_bus_recording
```

> [!NOTE]
> Trace archives in `<config>/myhome_traces/` are included in Home Assistant backups until deleted (or until the gateway config entry is removed, which cleans up its trace segments automatically). Starting a new recording automatically prunes the oldest completed segments when needed to stay within the `500` MB directory quota. Review captures before sharing them publicly because timestamped bus activity (alarm states, locks, motion, power) is preserved.

---

## 🩺 Home Assistant Diagnostics Integration

In addition to the real-time Lovelace card, MyHOME fully supports Home Assistant's native **Download Diagnostics** feature:

1. Navigate to **Settings** -> **Devices & Services** -> **MyHOME**.
2. Click the three-dots menu on your gateway device and select **Download diagnostics**.
3. The generated report includes sanitized gateway connection stats, active entities, latency metrics, and recent bus activity without exposing passwords or private credentials.
