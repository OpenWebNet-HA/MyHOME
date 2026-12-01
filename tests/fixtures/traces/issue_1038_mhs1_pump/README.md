# #1038 MyHomeServer1 with zone-0 circulation pump (`0#1`)

Bus Monitor exports from a physical **BTicino MyHomeServer1** gateway (firmware `2.87.13`, Home Assistant `2026.10.0`, MyHOME `2.0.1`, OWNd `2.0.2`) on a heating plant with 8 standalone `H4691` thermostats (zones `1`–`8`), motorized zone valves (`3#1`, `5#1`, `6#1`), and a zone-0 circulation pump actuator at `0#1`.

Contributed by **@blackne0n** on [#1038](https://github.com/OpenWebNet-HA/MyHOME/issues/1038). Thank you!

| File | Content |
|---|---|
| `myhome_trace_MyHomeServer1_all_2026-11-28T21-16-50.json` | 47 frames (`47` rx, `0` tx, `truncated: false`, SHA-256 `3e22c63e24e85bfe4016429355cda8e9115f06bb192c70e9dc9ed4f03c558da0`): all 8 zones switch to Frost Guard (`*4*102*Z##`, `7.0 °C`), zones `5`, `6`, `3` release pump `0#1`, pump `0#1` turns OFF (`*#4*0#1*20*0##`), and zone valves close (`*#4*{5,6,3}#1*20*3##`). |
| `myhome_trace_MyHomeServer1_all_2026-11-28T21-19-14.json` | 45 frames (`45` rx, `0` tx, `truncated: false`, SHA-256 `9f3d64e3d2d3b5780c641e75a21e04622ab1bf5fd97b1f7e84d0d0186fb23af5`): all 8 zones return to Heating (`*4*1*Z##`), zone valves open (`*#4*{5,6,3}#1*20*2##`), zone `5` requests pump `0#1` (`*4*4001#5*0#1##`), pump `0#1` turns ON (`*#4*0#1*20*1##`), and zones `6` and `3` also request pump `0#1`. |

## What it shows

### Pump release & OFF (`myhome_trace_MyHomeServer1_all_2026-11-28T21-16-50.json`, 1-based)

| Frame | Time (UTC) | Raw frame | Meaning |
|---|---|---|---|
| 1–34 | `21:16:27.114`–`28.940` | `*#4*Z*7*1*2##`, `*4*102*Z##`, `*#4*Z*12*0070*3##`, `*#4*Z*0*TTTT##` | Zones `1`–`8` switch to Frost Guard (`7.0 °C`). |
| 35–36 | `21:16:30.849`–`31.052` | `*4*4002#5*0#1##`, `*4*4002*5##` | Zone `5` releases pump `0#1` (both pump-addressed and zone-level release). |
| 37–38 | `21:16:31.054`–`31.056` | `*4*4002#6*0#1##`, `*4*4002*6##` | Zone `6` releases pump `0#1`. |
| 39 | `21:16:32.461` | `*4*4002#3*0#1##` | Zone `3` (last active zone) releases pump `0#1`. |
| 40 | `21:16:32.742` | `*#4*0#1*20*0##` | Pump `0#1` actuator reports **OFF** (`Dimension 20 = 0`). |
| 41 | `21:16:32.743` | `*4*4002*3##` | Zone `3` zone-level pump release arrives 1 ms after `Dimension 20 = 0`. |
| 42–47 | `21:16:32.896`–`35.648` | `*#4*{5,6,3}#1*#20*3##`, `*#4*{5,6,3}#1*20*3##` | Zone valves `5#1`, `6#1`, `3#1` close (`Dimension 20 = 3`). |

### Pump demand & ON (`myhome_trace_MyHomeServer1_all_2026-11-28T21-19-14.json`, 1-based)

| Frame | Time (UTC) | Raw frame | Meaning |
|---|---|---|---|
| 1–35 | `21:18:56.156`–`58.129` | `*#4*Z*7*1*1*TTTT##`, `*4*1*Z##`, `*#4*Z*12*TTTT*3##`, `*#4*Z*0*TTTT##` | Zones `1`–`8` return to Heating mode; zones `3` (`16.7 < 17.0 °C`), `5` (`17.4 < 18.0 °C`), and `6` (`17.9 < 18.0 °C`) are below setpoint. |
| 36–41 | `21:18:59.013`–`19:01.197` | `*#4*{5,6,3}#1*#20*2##`, `*#4*{5,6,3}#1*20*2##` | Zone valves `5#1`, `6#1`, `3#1` open (`Dimension 20 = 2`). |
| 42 | `21:19:01.831` | `*4*4001#5*0#1##` | Zone `5` requests pump `0#1` (`WHAT 4001`). |
| 43 | `21:19:02.321` | `*#4*0#1*20*1##` | Pump `0#1` actuator reports **ON** (`Dimension 20 = 1`). |
| 44–45 | `21:19:02.323`–`02.788` | `*4*4001#6*0#1##`, `*4*4001#3*0#1##` | Zones `6` and `3` also request pump `0#1`. |
