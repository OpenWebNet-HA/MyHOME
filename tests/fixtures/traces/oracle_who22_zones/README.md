# Synthetic Trace: WHO 22-Only Amplifier Zones, Area-4 Addressing, 2-Frame Routing & Standby Guard

> [!NOTE]
> **Why this trace is synthetic**:
> This directory contains a **100% synthetic** trace (`"synthetic": true`, `"source": "firmware-oracle-contract"`). It is **not** a capture from a physical installation; it is deterministically synthesized from static disassembly and live QEMU SCS bus replay of BTicino's `bt_multi` daemon (`MyHomeServer1` firmware `2.82.6`, `028206`) in `own-firmware-oracle`.
>
> Real hardware captures of a physical `MyHomeServer1 + F500 + F441 + H4562` installation are stored separately in:
>
> - `tests/fixtures/traces/who22_myhomeserver1_f500_h4562/` (hand-transcribed debug-log excerpts contributed by `@bboykaos` in [OpenWebNet-HA/OWNd#103](https://github.com/OpenWebNet-HA/OWNd/pull/103#issuecomment-6113362654))

## What Gaps This Synthetic Trace Covers

Modern `WHO = 22`-only gateways (`MyHomeServer1`, `F461`, `3488`, plus loopback-emulated `F460` — stock `F460` blocks `WHO = 22` over LAN via `BlockWho`) ship `bt_multi` only (`bt_difson` is absent) and NACK all `WHO = 16` zone traffic. This deterministic contract trace verifies the full `WHO = 22` room-amplifier lifecycle without any missing or elided frames:

1. **Per-Zone Status & Volume Poll**: `*#22*3#1#1*12##` and `*#22*3#1#1*1##` answered by `*#22*3#1#1*12*1*4##` (Dimension 12 `STATE=1, TYPE=4` Stereo — must turn zone ON **without** inferring source 4) and `*#22*3#1#1*1*17##` (volume 17).
2. **Area-4 Address Collision Safety (`3#4#1`)**: `*#22*3#4#1*12*1*4##` and `*#22*3#4#1*1*6##` must normalize to canonical zone `41` (`#22`), never an F422 `#4#` bus-interface suffix.
3. **2-Frame Immediate-ACK Matrix Routing & Active-Source Echoes**: `*22*0#4#1*6##` (all-sources disconnect on area 1 — must only evict routing cache, never power off or blank zones) followed by `*22*1#4#1*2#1##` and `*22*23#4#1*5#2#1##` (source 1), then `*22*21#4#1*5#2#2##` (source 2).
4. **Explicit Volume Commands**: `*#22*3#1#1*#1*20##` (absolute level 20), `*22*3#1*3#1#1##` (`+1` rocker), `*22*4#1*3#1#1##` (`-1` rocker).
5. **Atomic Power OFF, Standby & `#669` Dimension 1 Guard**: `*22*1#4#2*3#2#1##` → `*22*0#4#0*3#2#1##` → `*#22*3#2#1*12*0*10##` (standby OFF), followed by `*#22*3#2#1*1*17##` (volume report while OFF must NOT wake the amplifier), plus Area-0 speaker `3#0#6` preserving canonical leading zero `"06"`.

## Files

| File | Synthetic Scenario | Gateway Target |
|---|---|---|
| `myhome_trace_oracle_myhomeserver1_who22_zones.json` | **Synthetic**: WHO 22-only amplifier discovery (`3#1#1`, Area-4 `3#4#1`, Area-0 `3#0#6`), Dimension 12 `12*1*4` non-source rule, 2-frame routing + active-source notifications, volume steps & absolute set, atomic OFF + standby, and `#669` Dim 1 OFF guard | `MyHomeServer1` (`2.82.6`, `bt_multi` SHA-256 `a4167794...`) |
