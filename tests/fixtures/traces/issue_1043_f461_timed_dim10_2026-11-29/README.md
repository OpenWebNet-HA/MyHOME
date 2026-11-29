# Issue #1043: BTicino F461 (`FW 2.0.11`) Timed Cover `set_cover_position` on a `Dimension 10`-Speaking Actuator (`2026-11-29`)

Authentic Home Assistant debug log (`home-assistant_myhome_2026-11-29T19-12-47.245Z.log`) contributed by **@Marcojace** in [Issue #1043](https://github.com/OpenWebNet-HA/MyHOME/issues/1043) from a physical BTicino `F461` (`FW 2.0.11`) driving a `Dimension 10`-speaking shutter actuator at `WHERE = 0013` configured with manual `travel_time: 23 s` (`min_motor_pulse: 0.4`, `calibration_source: manual`) on **MyHOME `v2.0.1`** / **Home Assistant `2026.11.3`**.

- **Gateway Model**: BTicino `F461` (Third-Party Integration Server, `coso` `libplug_automation_tr.so`)
- **Firmware Version**: `2.0.11` (`HMAC-SHA256` challenge `*98*2##` on TCP port `20000`)
- **Actuator**: `WHO = 2` shutter actuator at `WHERE = 0013` (`A = 00`, `PL = 13`) reporting `Dimension 10` (`*#2*0013*10*<STATUS>*<LEVEL>*000*0##`) with an internal `33.29 s` full-run duration while physical shutter travel is `23.0 s`
- **Sanitization**:
  - Container startup boilerplate (`s6-overlay`) and third-party integration startup warnings (`bticino_intercom`, `neonplan3d`) are omitted, retaining all `30` `custom_components.myhome` lines verbatim in order.
  - The gateway LAN IPv4 address is replaced with RFC 5737 documentation IP `192.0.2.110` (`findings == []`).
  - All `8` `Message received` OpenWebNet frames, the SHA-256 handshake (`*98*2##`), and outbound `*2*2*0013##` queue/send timestamps are preserved byte-for-byte verbatim.

| File | SHA-256 | Content | Inbound Frames |
|---|---|---|:---:|
| `F461_timed_cover_dim10_2026-11-29.log` | `be7bf3f671536e0c3d4e805a7b68ca6e01c4e0dcd1ce6d765fc74f3f66af2359` | `set_cover_position(50)` from `100%` on `WHERE = 0013`: F461 pre-move `STOP` (`*2*1000#0*0013##`, `*#2*0013*10*10*100*000*0##`, `*2*0*0013##`), `DOWN` start (`*2*1000#2*0013##`, `*#2*0013*10*12*100*000*0##`, `*2*2*0013##`), 15 s idle command-socket close without auto-stop, and actuator cutoff at `+33.29 s` (`*#2*0013*10*10*0*000*0##`, `*2*0*0013##`) | `8` `Message received` (`WHO = 2`) |

---

## Captured Frame Timeline & Root Cause Verified

| Local Time (`+01:00`) | Offset from Queue | Event / Frame | Behaviour Before Fix (`v2.0.1`) | Behaviour With Fix (`v2.0.2`) |
|---|---:|---|---|---|
| `20:12:10.622` | `+0.000 s` | `tx *2*2*0013##` queued | Opens `close` echo window, spawns `_auto_stop()` (`11.5 s`) | Same |
| `20:12:10.687` | `+0.065 s` | `rx *2*1000#0*0013##` | Ignored as stop echo (`_handle_echo`) | Ignored as stop echo (`_handle_echo`) |
| `20:12:10.712` | `+0.090 s` | `rx *#2*0013*10*10*100*000*0##` | Bypassed `_handle_echo` (`position == 100`), cancelled `_auto_stop()`, closed echo window, cleared `is_closing` | Consumed by `_handle_echo` as pre-move stop echo; `_auto_stop()` and echo window stay active |
| `20:12:10.761` | `+0.139 s` | `rx *2*0*0013##` | Handled outside echo window; incremented `_run_generation` | Consumed by `_handle_echo` as pre-move stop echo |
| `20:12:10.808` | `+0.186 s` | `rx *2*1000#2*0013##` + `tx` sent | Ignored translation; `written` resolves | Same |
| `20:12:10.848` | `+0.226 s` | `rx *#2*0013*10*12*100*000*0##` | Treated as external wall close (`in_flight_own_close == False`); armed `_arm_wall_settle(False)` | Matched by `_handle_echo` as motor-start echo; anchors `11.5 s` timed run at `.848` |
| `20:12:10.921` | `+0.299 s` | `rx *2*2*0013##` | Kept external close | Recognized via `in_flight_own_close == True`; `_auto_stop()` continues |
| `20:12:22.348` | `+11.726 s` | `_auto_stop()` (`11.500 s` after `.848`) | Never fired (cancelled at `.712`) | Sends `tx *2*0*0013##`; stop echo `*#2*0013*10*10*65*000*0##` re-anchors timed `50%` without clobbering |
| `20:12:44.134` | `+33.512 s` | `rx *#2*0013*10*10*0*000*0##` + `*2*0*0013##` | Shutter had run all the way to `0%` (`33.29 s` after `.848`) | Motor already stopped at `50%` at `+11.5 s` |

Pinned by `tests/test_issue_1043_timed_cover_dim10_echo.py`.
