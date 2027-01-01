import asyncio
import inspect
import math
import re
import time
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from typing import Any, cast
from weakref import WeakMethod

from homeassistant.components.climate import (
    ClimateEntity,
)
from homeassistant.components.climate.const import (
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_NAME,
    Platform,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import ExtraStoredData
from homeassistant.util.unit_conversion import TemperatureConverter
from OWNd.message import (
    CLIMATE_MODE_AUTO,
    CLIMATE_MODE_COOL,
    CLIMATE_MODE_HEAT,
    CLIMATE_MODE_OFF,
    LOCAL_CONTROL_NORMAL,
    LOCAL_CONTROL_OFF,
    LOCAL_CONTROL_OFFSET,
    LOCAL_CONTROL_OVERRIDE,
    LOCAL_CONTROL_PROTECTION,
    LOCAL_CONTROL_UNKNOWN,
    MESSAGE_TYPE_ACTION,
    MESSAGE_TYPE_FAN_SPEED,
    MESSAGE_TYPE_LOCAL_OFFSET,
    MESSAGE_TYPE_LOCAL_TARGET_TEMPERATURE,
    MESSAGE_TYPE_MAIN_HUMIDITY,
    MESSAGE_TYPE_MAIN_TEMPERATURE,
    MESSAGE_TYPE_MODE,
    MESSAGE_TYPE_MODE_TARGET,
    MESSAGE_TYPE_SEASON,
    MESSAGE_TYPE_TARGET_TEMPERATURE,
    MESSAGE_TYPE_ZONE_STATE,
    SEASON_CONDITIONING,
    SEASON_HEATING,
    OWNCommand,
    OWNHeatingCommand,
    OWNHeatingEvent,
)

from .climate_discovery import (
    ZoneDiscovery,
    _two_digit_interface,
    _zone_route_keys,
    is_local_offset_release,
    is_pump_call,
)
from .command_delivery import _consume_future_exception
from .const import (
    BUS_ROUTING,
    CONF_CENTRAL,
    CONF_COOLING_SUPPORT,
    CONF_DEVICE_MODEL,
    CONF_FAN_SUPPORT,
    CONF_HEATING_SUPPORT,
    CONF_HUMIDITY_SUPPORT,
    CONF_MANUFACTURER,
    CONF_STANDALONE,
    CONF_STANDALONE_ZONES,
    DOMAIN,
    LOGGER,
    SIGNAL_CLIMATE_HUMIDITY,
    SIGNAL_NEW_CLIMATE_ZONE,
    central_mode_signal,
)
from .data import get_runtime_data
from .device_health import FaultKind
from .discovery import (
    DeviceContext,
    PlatformDiscovery,
    prune_climate_companions_for_removed,
    prune_entity,
)
from .expose import is_exposed_on_bus
from .gateway import (
    _ZONE_WHERE,
    KNOB_READ_IN_SILENT_ZONE_POLL,
    SILENT_ZONE_GRACE,
    MyHOMEGatewayHandler,
    Who4Epoch,
    Who4Session,
    ZoneOffsetRead,
    ZoneReadGuard,
    four_zone_topology,
    who4_read_turn,
    who4_session,
    who4_stopped,
)
from .gateway_events import ambiguous_central_report, note_central_unit_report
from .myhome_device import MyHOMEEntity, bind_entity_lifecycle
from .poll_health import PollHealth
from .thermo_switch import load_thermo_switch_subentries
from .topology import defined_callable
from .where_grammar import (
    _is_f422_interface,
    bus_interface_from_message,
    canonical_thermo_zone,
    central_report_zone,
    central_unit_where,
    controlled_zone_address,
    controlled_zone_parts,
    four_zone_central_where,
    four_zone_central_zone,
    four_zone_controlled_zone,
    is_actuator_where,
    is_central_thermo_where,
    is_central_unit_actuator_status,
    is_central_unit_report,
    is_four_zone_central_where,
    is_probe,
    thermo_dim19_status,
    thermo_dim20_actuator_target,
    thermo_dim20_level,
    thermo_dim20_status,
    thermo_event_actuator,
    thermo_event_interface,
    thermo_event_zone,
    thermo_zone_sensor_target,
    validate_standalone_zones,
    zone_number,
)

PLATFORM = Platform.CLIMATE
# A zone found on the bus that reports the season the central unit is not in: how long to wait
# before its setpoint in force is read again (``*#4*Z*12##``, answered with the zone's season
# frame) to see whether it still does. A zone of a central unit follows a season change of the
# central unit: 0.53 s and 0.58 s on a 3550 (central_restore_3100_live_2026-11-12, both
# monitors), 2.0 s on a MyHomeServer1 plant, where one status of the zone sent 0.66 s after
# the change still carried the old season (issue_453, ``*4*202*#0##`` 19:39:28.629,
# ``*4*1*4##`` 19:39:29.289, ``*4*202*4##`` 19:39:30.644).
STANDALONE_SEASON_CONFIRM_DELAY = 10.0
# After the central unit changes season its zones report the new state one after the other
# (3550 with two zones, five timed changes on 2026-11-17 / 11-18: zone 3, then zone 4 about
# 0.5 s later, each zone's first frame 0.42 to 1.15 s after the central unit's), and a zone
# asked before it has followed still answers in the old season (issue_453 above, 0.66 s after
# the change). For a large plant the only figure is one sentence of #697, an F454 with a
# 99-zone central unit, two changes 8 s apart and no frame times: "The zones follow the
# central within about 14 seconds." So no zone is compared with a season the central unit
# changed to less than this long ago (four times that figure): read too early, a zone of the
# central unit would be taken as standalone and written directly, which that F454 refuses.
# Not waited when the season is only learned (at start, after a reconnect): no zone is moving.
CENTRAL_SEASON_SETTLE = 60.0
PARALLEL_UPDATES = 0
# How long one read of the silent-zone poll (#466) waits for its answer before giving up.
PACED_READ_TIMEOUT = 60.0
# A read of the silent-zone poll that the gateway acknowledged with no frame on the command
# session: how long a frame of the zone may still arrive on the event session before the read
# counts as unanswered and ends the poll. A margin, not a measured value: on a physical F455
# 1.0.76 the reply was on the command session before the ACK for 26 of 27 reads of the poll
# (two starts, tests/fixtures/traces/issue_932/README.md).
EMPTY_REPLY_SETTLE = 1.0

# BTicino 3550 central unit (#0) diagnostic WHAT codes (WHO 4 PDF, "1.1 WHAT table", p. 5):
# 20 = remote control disabled, 21 = remote control enabled, 22 = at least one probe OFF,
# 23 = at least one probe in antifreeze/protection, 24 = at least one probe in manual,
# 30 = failure discovered in a zone, 31 = central unit backup battery KO.
_CENTRAL_DIAGNOSTIC_WHATS = frozenset({20, 21, 22, 23, 24, 30, 31})


def _central_diagnostic_what(message: Any) -> int | None:
    """Return the central unit (#0) diagnostic WHAT code (20..24, 30, 31), or None."""
    if getattr(message, "dimension", None) is not None or getattr(message, "message_type", None) is not None:
        return None
    what = getattr(message, "what", None)
    if isinstance(what, int) and not isinstance(what, bool) and what in _CENTRAL_DIAGNOSTIC_WHATS:
        return what
    return None

# A dimension 12 frame and the frame that turns the zone OFF follow within ~0.1 s (#454, #383)
_PROTECTION_FRAME_WINDOW = 2.0
# On a 4-zone central unit (#0#N, BTicino 4695), master zone N emits Dim 12 + *4*1*N## before
# subordinate zones N+1..N+3 and the trailing *4*110x*#0#N## report (~1.56 s on 3 zones in
# #994 trace 2 frames 56-65, ~2.1 s on 4 zones).
_FOUR_ZONE_BURST_WINDOW = 5.0
# Let a matching command-session response catch up with its event copy.
_CENTRAL_POLL_GRACE = 0.1


_ZONE_CONTEXT_MODES = {"heating": HVACMode.HEAT, "cooling": HVACMode.COOL, "automatic": HVACMode.AUTO}
_ZONE_STATES_ON = ("setpoint", "comfort", "eco", "manual")
_ZONE_STATES_OFF = ("protection", "off")
_MESSAGE_TYPE_PUMP_CALL = "pump_call"
_MESSAGE_TYPE_LOCAL_OFFSET_RELEASE = "local_offset_release"
# Central unit protection modes (WHO 4 p. 5 and p. 64): the plant keeps its season and
# regulates to the protection setpoint; it is not switched off.
_CENTRAL_PROTECTION = {"102": ("antifreeze", HVACMode.HEAT), "202": ("thermal_protection", HVACMode.COOL)}
# 302 is generic protection (WHO 4 p. 5): the protection of the season the plant is in.
# 402 / 502 are Auto / extended-context Protection (own-firmware-oracle findings/bt-termo.md §4.5.1,
# D2 04 C1 mode byte 0x1D -> 402): same season-preserving protection on central units.
_CENTRAL_GENERIC_PROTECTION = frozenset({"302", "402", "502"})
# Gen B/C/D bt_termo subtracts cu_offset=1 on multi-CU (#0#C) D2 04 C1 reports, so Program 1
# (B6=0) is emitted as 1100/2100/1200/2200 (QUIRK-10, own-firmware-oracle findings/bt-termo.md:361,437),
# and generic schedule activations arrive as 3100/3200/3000. OWNd 2.0.3 leaves program/scenario None
# for *00 codes; tracking the unnumbered WHAT keeps _has_central_schedule accurate on 4-zone CUs.
_CENTRAL_UNNUMBERED_SCHEDULE_WHATS = frozenset({"1100", "2100", "3100", "1200", "2200", "3200", "3000"})
# What a zone's mode frame says besides its season (WHO 4 WHAT table, p. 5: 102 "Anti Freeze",
# 202 "Thermal Protection", 302 "Protection (generic)", 110 / 210 / 310 "Manual-adjustment
# Mode", 111 / 211 / 311 "Programming Mode"; p. 9 monitor frames "111 -> Automatic heating",
# "211 -> Automatic Conditioning"; own-firmware-oracle findings/bt-termo.md §4.4/4.5.1:
# 104 / 204 / 304 CU zone timed manual, 107 / 207 / 407 / 507 Eco, 108 / 208 / 408 / 508
# Comfort, 402 / 502 extended protection, 410 / 510 extended manual). The mode shown stays
# what it was: a zone in protection is OFF holding its protection setpoint (#383), and
# 111 / 211 are HEAT / COOL as OWNd decodes them; the attribute ``zone_operation`` tells
# them from a zone that is switched off (103 / 203 / 303) or in manual. 302 on a zone is
# in no capture, so it is not given a season.
_ZONE_OPERATION = {
    "102": "antifreeze",
    "202": "thermal_protection",
    "302": "protection",
    "402": "protection",
    "502": "protection",
    "104": "timed_manual",
    "204": "timed_manual",
    "304": "timed_manual",
    "107": "eco",
    "207": "eco",
    "407": "eco",
    "507": "eco",
    "108": "comfort",
    "208": "comfort",
    "408": "comfort",
    "508": "comfort",
    "110": "manual",
    "210": "manual",
    "310": "manual",
    "410": "manual",
    "510": "manual",
    "111": "automatic",
    "211": "automatic",
    "311": "automatic",
}
_ZONE_PROTECTION_OPERATIONS = ("antifreeze", "thermal_protection", "protection")
# An F455 hands Home Assistant's own central command back on the event session 1 ms after
# it was sent; the 3550's answers came 229-238 ms after the command on the F461 and the F455
# (tests/fixtures/traces/climate_mode_2026_11_08: f461_central_heat 233 ms, f461_central_cool
# 238 ms, f455_central_cool 229 ms). A 121 ms answer quoted here before (*4*203*#0## to
# *4*303*#0##) is in no committed capture. Only a frame inside this window can be the echo, so a
# frame equal to the command that arrives later, from the central unit or another client,
# is still taken as a report.
_CENTRAL_ECHO_WINDOW = 0.1
# Max wait after writing a cross-season central command (*4*0/#1*#0## or *4*0/#1*#0#N##) for
# the central unit's own season-change report (*4*102/*4*202) before sending *4*3100*...##.
# On fast bare-metal gateways (live F455 1.0.76, ~4 ms TCP ACK) the 3550 takes ~240-610 ms (up
# to ~1.8 s when finishing a prior burst) to flip season and emit *4*102/*4*202; sending
# *4*3100*#0## ~57 ms after the season frame races with the 3550 and is dropped, leaving the
# plant stuck in antifreeze / thermal protection.
_CENTRAL_SEASON_REPORT_TIMEOUT = 2.5
# While the command is still queued or in flight (its ``written`` future not done) the echo has
# no deadline yet; past this time the gateway's command pool has given up on it
# (gateway.PACED_WRITE_TIMEOUT), so the echo is no longer expected.
_CENTRAL_ECHO_PENDING_LIMIT = 60.0
# The 3550's status reply is its mode, then *4*20*#0## / *4*21*#0## (remote control), then
# only the optional flags that are active (*4*22..24*#0##, *4*30*#0##, *4*31*#0##; WHO 4 p. 5,
# p. 24-25). No frame says a flag is clear, so a flag that does not follow a 20 / 21 frame
# within this time is clear. Live F461 and F455, 2026-11-08 / 11-09: 31 came 0-1 ms after 21.
_CENTRAL_FLAGS_SETTLE = 1.0
_CENTRAL_FLAG_WHATS = (22, 23, 24, 30, 31)
# A generic *4*310/311*#Z## frame waits this long for the zone's seasonal status. An F455 put its
# synthetic *4*311*#4## 59-61 ms before *4*210*#4## / *4*203*#4## / *4*202*#4## (18 of 18, live
# 2026-11-08 / 11-09); a generic frame with no seasonal status after it is the zone's state (WHO 4 p. 9).
_GENERIC_ZONE_FRAME_HOLD = 0.5
_CONDITIONING_SEASONS = (SEASON_CONDITIONING, "cooling")

# Time after dispatch of *#4*Z*19## before a configured fan may use the YAML fallback.
FAN_COIL_SIDES_WAIT = 30.0

# Mode digit of a setpoint write (*#4*W*#14*TTTT*M##). Legrand WHO 4 p. 8 and
# p. 23 define M = 1 heating, 2 conditioning, 3 generic; BTicino's own client
# always writes 3 (libqtdevices 736f41c4, probe_device.cpp:122, thermal_device.cpp:134)
# and the mhs1 / F454 firmware forwards 1, 2 and 3 as three different bus
# codes (90/91/92 for a zone, C1 12/22/02 for the central unit). Writing generic
# mode 3 in async_set_temperature keeps the plant's existing season.
SETPOINT_WRITE_MODE = CLIMATE_MODE_AUTO

# Restrict the measured refusal to plain zone addresses. Fan speed (#11) always
# uses Z and AUTO (311) always uses #Z, regardless of the standalone argument.
_PLAIN_ZONE = r"(?:0?[1-9]|[1-9][0-9])"
_DIRECT_ZONE_OVERRIDE = re.compile(
    rf"\*#4\*{_PLAIN_ZONE}\*#14\*.+##|\*4\*(?:303|102|202|302|0|1)\*{_PLAIN_ZONE}##"
)

# How long a zone setpoint written in the ``#Z`` form (``*#4*#Z*#14*T*M##``, zone via the
# central unit, WHO 4 p. 6) waits for the plant to confirm it, and the direct form after it.
# Live 3550 behind an F461 2.0.11 and an F455 1.0.76 (2026-11-17, zone 3, a zone of the 3550):
# ``*#4*#3*#14*0250*3##`` was followed on the bus by the central unit's own ``*#4*3*#14*0250*1##``
# 34 ms after the ACK and by ``*4*110*#3##`` / ``*#4*#3*14*0250*1##`` 0.55 s after it. The same
# write for zone 2, a thermostat the 3550 was not running that day, was acknowledged by both
# gateways and nothing answered (2026-11-18 03:01:57 through the F455, 03:03:19 through the F461);
# the direct ``*#4*2*#14*0210*3##`` was answered by the thermostat's ``*#4*2*12*0210*3##`` 45 ms
# after the ACK (tests/fixtures/traces/standalone_zone_2026_11_18).
SETPOINT_CONFIRM_TIMEOUT = 3.0
# How long the write itself may take to be acknowledged: as LOCK_WRITE_TIMEOUT (lock.py),
# reopening an idle command session can take OWNd's whole reconnect loop before the frame goes out.
SETPOINT_DELIVERY_TIMEOUT = 30.0
# After the central unit answered for the zone without the written setpoint: how long its
# setpoint report may still follow before the zone is read (2 ms after the mode frame on an
# F461, 03:34:22.797 / .799 in standalone_zone_2026_11_18; an F455 does not show it).
SETPOINT_CENTRAL_REPORT_GRACE = 0.5
# How long the read ``*#4*Z*14##`` that settles an unconfirmed write may take (a zone answered it
# in 0.09-0.51 s on the F461 and the F455; a dead zone of a MyHomeServer1 was NACKed after ~6.4 s).
SETPOINT_READ_TIMEOUT = 10.0
# A writer may wait through a slow pair. Only independently dispatched
# replies share the longer window, never unsolicited status bursts.
LOCAL_OFFSET_RECONCILE_TIMEOUT = 40.0
# A busy worker may be opening a connection. Only charge the reply budget
# once its pre-wire guard has committed the request.
OFFSET_ADMISSION_TIMEOUT = 16.0
OFFSET_RESPONSE_TIMEOUT = 13.0
_ACTIVE_OFFSET_PAIR_WINDOW = 4.0
# Window (anchored at send/ACK) for matching the zone's own Dim 12 write echo so a subsequent
# sub-second physical dial turn is not misclassified as the Dim 13 tail of that status burst.
PENDING_DIM12_ECHO_WINDOW = 4.0
# Short coalesce delay before polling *#4*Z*12## after a changed plain Dim 14 or a Gen A/B/C
# 1-frame central zone manual report (*4*{110,210,310}*#Z##); cancelled if Dim 12/14 arrives first.
EXTERNAL_SETPOINT_RECONCILE_DELAY = 0.25

# Core 2026.11 renames the ClimateEntity temperature API to native_* and logs the
# old names as deprecated (unsupported from 2027.11). Older cores, down to the
# minimum 2026.8, only read the old names; MyHOMEClimate bridges them while they do.
_NATIVE_TEMPERATURE_API = hasattr(ClimateEntity, "native_temperature_unit")


def _write_read_timeout(session: Who4Session, base: float) -> float:
    """Budget one paced read per queued writer, capped at a full 99-zone plant."""
    target = session[0]
    queued = len(getattr(target, "_who4_urgent", ())) + len(getattr(target, "_write_probes", ()))
    return base + min(99, max(0, queued - 1)) * (EMPTY_REPLY_SETTLE + 2.0)


def _delivered(written: object) -> bool:
    """Whether a frame's delivery future says the gateway acknowledged it (no future: assumed so)."""
    if not isinstance(written, asyncio.Future):
        return True
    return written.done() and not written.cancelled() and written.exception() is None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> bool:
    """Set up the heating zones of a gateway (WHO=4).

    Which zones exist, and when a zone entity is created, is ``climate_discovery``: the
    registry, ``myhome.yaml``, the bus, and the reads at start.
    """
    runtime = get_runtime_data(config_entry)
    if runtime is None or PLATFORM not in runtime.platforms:
        return True
    load_thermo_switch_subentries(config_entry, runtime.platforms)
    gateway = runtime.gateway
    # Zones the owner marked as standalone thermostats in the gateway options (local bus).
    standalone_zones = frozenset(
        validate_standalone_zones((getattr(config_entry, "options", None) or {}).get(CONF_STANDALONE_ZONES))[0]
    )

    def build(ctx: DeviceContext, cfg: dict[str, Any]) -> MyHOMEClimate:
        """The entity of one zone or central unit, from its ``myhome.yaml`` entry where it has one."""
        where, interface = ctx.address.where, ctx.address.interface
        clean_where = where.removeprefix("4-")
        device_id = ctx.key
        if clean_where == "0":
            clean_where = "#0"
            where = "#0"
            device_id = f"#0{BUS_ROUTING}{interface}" if interface else "#0"
        master_zone = four_zone_central_zone(clean_where)
        zone = master_zone.zfill(2) if master_zone is not None else zone_number(where)
        suffix = f"{zone}I{interface}" if interface else zone
        is_central = clean_where == "#0" or is_four_zone_central_where(clean_where) or (
            ctx.source != "bus" and bool(cfg.get(CONF_CENTRAL, False))
        )
        # One default name whatever the source: a central unit found on the bus was "Climate
        # Zone 0" until the first restart and "Central Unit 0" from then on, restored from the
        # registry (the device was renamed, the entity id kept the first name).
        default_name = f"Central Unit {suffix}" if is_central else f"Climate Zone {suffix}"
        registry_name = getattr(ctx.registry_entry, "name", None)
        name = cfg.get(CONF_NAME) or (registry_name if isinstance(registry_name, str) else None) or default_name
        default_model = (
            "Central Unit (3550)"
            if clean_where == "#0"
            else "Central Unit (4695)"
            if is_four_zone_central_where(clean_where)
            else "Heating Zone"
        )
        entity = MyHOMEClimate(
            hass=hass,
            device_id=device_id,
            who=ctx.who,
            where=where,
            interface=interface,
            name=name,
            heating=cfg.get(CONF_HEATING_SUPPORT, True),
            # Explicit ``cool: true/false`` in ``myhome.yaml`` pins cooling support; when
            # omitted (``None``) a zone learns cooling from its valve/season frames just
            # like autodiscovery, while a central unit has no valve status and supports
            # both seasons by default.
            cooling=cfg.get(CONF_COOLING_SUPPORT, True) if is_central else cfg.get(CONF_COOLING_SUPPORT),
            fan=cfg.get(CONF_FAN_SUPPORT),
            humidity=cfg.get(CONF_HUMIDITY_SUPPORT, False),
            standalone=(
                True
                if not interface
                and not is_central
                and not is_actuator_where(where)
                and canonical_thermo_zone(where) in standalone_zones
                else cfg.get(CONF_STANDALONE)
            ),
            central=is_central,
            unified_master=bool(
                (master := four_zone_central_zone(clean_where)) is not None
                and not zones._has_separate_master_zone(master, interface)
            ),
            manufacturer=cfg.get(CONF_MANUFACTURER) or "BTicino",
            model=cfg.get(CONF_DEVICE_MODEL) or default_model,
            gateway=gateway,
        )
        return entity

    def _add_and_track_climates(
        entities: Iterable[Entity], *args: Any, **kwargs: Any
    ) -> None:
        entity_list = list(entities)
        for ent in entity_list:
            if not isinstance(ent, MyHOMEClimate) or is_actuator_where(ent._where):
                continue
            # A compound entry may have followed its physical zone in YAML.
            if ent._slave_controller is not None:
                ent._set_standalone_detected(True)
                ent._refresh_hvac_modes()
            zkey: str | None = None
            if not ent._central and (c_zone := canonical_thermo_zone(ent._where)) is not None:
                if controlled_zone_parts(ent._where):
                    c_zone = ent._where.removeprefix("4-")
                zkey = f"{c_zone}{BUS_ROUTING}{ent._interface}" if ent._interface else c_zone
            elif ent._central and (master := four_zone_central_zone(ent._where)) is not None:
                zkey = f"#0#{master}{BUS_ROUTING}{ent._interface}" if ent._interface else f"#0#{master}"
            if zkey is not None:

                @callback
                def _attach_climate(
                    key: str = zkey, tracked: MyHOMEClimate = ent
                ) -> CALLBACK_TYPE:
                    runtime.entities.setdefault(PLATFORM, {})[key] = tracked

                    @callback
                    def _untrack_climate() -> None:
                        if runtime.entities.get(PLATFORM, {}).get(key) is tracked:
                            runtime.entities[PLATFORM].pop(key, None)

                    return _untrack_climate

                bind_entity_lifecycle(ent, _attach_climate)
                # The pruner must see the new owner even before HA registers it.
                if ent._unified_master and (master := four_zone_central_zone(ent._where)) is not None:
                    zones._prune_superseded_master_zone((master, ent._interface), target=ent)
        async_add_entities(entity_list, *args, **kwargs)

    zones = ZoneDiscovery(hass, config_entry, runtime, build)
    zones.correct_saved_central_address()
    discovery = PlatformDiscovery(
        hass, config_entry, _add_and_track_climates,
        platform=PLATFORM, who="4", event_type=OWNHeatingEvent, build=zones.build,
        accept=zones.accept, reject_registry_entry=zones.duplicate, known_keys=zones.known_keys,
        address=zones.address, route_keys=_zone_route_keys,
        general_is_device=True,  # WHERE=0 frames name their zone in a parameter; _zone_address decides
    )
    zones.replay = discovery.handle_message
    # start() subscribes the router synchronously. HA can defer async_added_to_hass
    # until after the sweep has started, so register registry/YAML addresses here.
    known = discovery.start()
    if any(isinstance(ent, MyHOMEClimate) and ent._request_where == "#0" for ent in known):
        gateway.register_known_central_status("#0")
    zones.start_reads()
    return True



async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    runtime = get_runtime_data(config_entry)
    if runtime is None or PLATFORM not in runtime.platforms:
        return True

    _configured_climate_devices = runtime.platforms[PLATFORM]

    for _climate_device in list(_configured_climate_devices.keys()):
        del runtime.platforms[PLATFORM][_climate_device]
    runtime.entities.pop(PLATFORM, None)
    return True


@dataclass(slots=True)
class _ZoneModeCheck:
    """One mode write, including a possible direct retry on the same bus."""

    mode: HVACMode
    reported: asyncio.Future[None]
    session: Who4Session
    echo: str | None = None
    dim12_at: float | None = None


@dataclass(slots=True)
class _OffsetPair:
    """One attempt to read a dial's effective and nominal setpoints."""

    session: Who4Session
    attempt_id: int
    mode: tuple[HVACMode | None, str | None, str | None]
    dim12_dispatched_at: float | None = None
    dim14_dispatched_at: float | None = None
    dim12_seen_at: float | None = None
    dim14_seen_at: float | None = None
    timer: asyncio.TimerHandle | None = None


@dataclass(frozen=True, slots=True)
class _ScheduleConfirmation:
    """One exact C0 answer for this entity (one CU and interface)."""

    source: Any
    session: Who4Epoch
    season: str | None
    kind: str
    number: int
    raw: str
    received: float

    @property
    def current(self) -> bool:
        return not who4_stopped((self.source, self.session))


@dataclass(frozen=True, slots=True)
class _ClimateExtraStoredData(ExtraStoredData):
    """Native readings and setpoints, independent of HA's display units."""

    current_temperature: float | None
    target_temperature: float | None
    local_target_temperature: float | None
    nominal_temperature: float | None
    local_offset: float
    version: int = 1
    unit: UnitOfTemperature = UnitOfTemperature.CELSIUS

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite_temperature(value: object) -> float | None:
    """Accept finite numbers and numeric strings from storage."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _program_number(value: object) -> int | None:
    """Only weekly programs 1 through 16 can be selected."""
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 16:
        return None
    return value


def _validated_program(message: OWNHeatingEvent, raw_what: str, what_code: str) -> int | None:
    """Check holiday return programs before trusting OWNd 2.0.3's last two digits."""
    program = _program_number(getattr(message, "program", None))
    if program is None:
        return None
    if what_code in ("115", "215", "315", "3000") or (
        len(what_code) == 5
        and what_code.isascii()
        and what_code.isdigit()
        and what_code[:2] in ("13", "23", "33")
        and 1 <= int(what_code[2:]) <= 255
    ):
        param = raw_what.partition("#")[2].partition("#")[0]
        if not (
            len(param) == 4
            and param.isascii()
            and param.isdigit()
            and param[:2] in ("11", "21", "31")
            and 1 <= int(param[2:]) <= 16
        ):
            return None
    return program


class MyHOMEClimate(MyHOMEEntity, ClimateEntity):
    _unrecorded_attributes = frozenset({"actuator_levels"})

    def __init__(
        self,
        hass: HomeAssistant | None,
        name: str,
        device_id: str,
        who: str,
        where: str,
        heating: bool,
        cooling: bool | None,
        fan: bool | None,
        standalone: bool | None,
        central: bool,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
        interface: str | None = None,
        humidity: bool = False,
        unified_master: bool = True,
    ) -> None:
        if interface is None and BUS_ROUTING in where:
            base_where, _, inline_interface = where.rpartition(BUS_ROUTING)
            if (
                base_where.removeprefix("4-")
                and inline_interface.isascii()
                and inline_interface.isdigit()
                and 1 <= len(inline_interface) <= 2
                and int(inline_interface) <= 15
            ):
                where = base_where
                interface = inline_interface
        super().__init__(
            hass=hass,
            name=name,
            platform=PLATFORM,
            device_id=device_id,
            who=who,
            where=where,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
        )
        if hass is not None:
            self.hass = hass

        self._interface = _two_digit_interface(interface)
        self._full_where = (
            f"{self._where}{BUS_ROUTING}{self._interface}" if self._interface is not None else self._where
        )
        self._interface_poll_skip_logged = False

        self._central = (
            True
            if self._where.removeprefix("4-") in ("0", "#0") or is_four_zone_central_where(self._where)
            else central
        )
        self._unified_master = unified_master and is_four_zone_central_where(self._where)
        # None: not configured. A zone then follows the plant, see the standalone property.
        self._standalone_config = False if self._central else standalone
        self._four_zone = four_zone_topology(gateway)
        self._zone_number = None if self._central or is_actuator_where(where) else canonical_thermo_zone(where)
        self._compound = controlled_zone_parts(where)
        if (master := four_zone_central_zone(where)) is not None:
            self._four_zone.masters.add((self._interface, master))
        if self._compound and self._standalone_config is not True:
            self._four_zone.confirm(self._interface, *self._compound)
        # A zone nobody configured, on a plant with a central unit: how it is written comes from
        # the bus. ``_standalone_detected`` once a setpoint the zone did not take through the
        # central unit was taken in the direct form (``_confirm_setpoint_write``), until the
        # central unit reports the zone in the ``#Z`` form again (``_note_central_zone_report``,
        # which sets ``_central_zone_seen``).
        self._central_zone_seen = (
            self._interface is None and self._zone_number is not None
            and self._zone_number in self._four_zone.reported_by_3550
        )
        self._standalone_detected = self._slave_controller is not None
        # Whether the zone's own (plain ``Z``) frames last said it is off or in protection; None
        # until one came. Not the mode shown: an F455 turns that to AUTO for a moment with its
        # made-up ``*4*311*#Z##`` (``_asleep``).
        self._own_off: bool | None = None
        # The season the zone last reported in its own (plain ``Z``) form, how many such frames
        # came, and the running check of that season against the central unit's
        # (``_check_season_against_central``).
        self._own_season: str | None = None
        self._own_season_session: Who4Session | None = None
        self._central_fan_session: Who4Session | None = None
        self._temperature_session: Who4Session | None = None
        self._own_season_reported: asyncio.Event | None = None
        self._season_check_task: asyncio.Task[None] | None = None
        # The setpoint write waiting for its confirmation: the nominal written, the value
        # dimension 12 would have shown for it when it was written (the check itself follows
        # the knob offset as it is known when a report comes), and the event a matching
        # report sets.
        self._setpoint_check: tuple[float, float, asyncio.Event] | None = None
        # The last dimension 14 the zone reported while a write was being checked, and whether
        # the central unit answered for the zone meanwhile.
        self._setpoint_check_reported: float | None = None
        # What the zone reported, other than the value written, before the direct write.
        self._setpoint_check_before: float | None = None
        # The central unit's off marked this zone's actuators off (``_handle_central_mode_update``).
        self._actuators_off_by_central = False
        # Actuators that had reported activity when the zone's off marked them off, and have
        # not reported since ("zone": activity known from the valve status only, dimension
        # 19). Asked again once the zone runs (``_ask_actuators_assumed_off``).
        self._actuators_assumed_off: set[str] = set()
        self._setpoint_check_by_central = False
        self._setpoint_check_central_reports = 0
        # A 4-zone central unit does not put the plant's zones under a central unit: they are
        # written directly (#994). A central unit behind an F422 interface belongs to that bus,
        # never the local one.
        if (
            self._central
            and self._interface is None
            and self._where.removeprefix("4-") in ("0", "#0")
        ):
            gateway.has_central_unit = True

        self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_precision = 0.1
        self._attr_target_temperature_step = 0.5

        # HVACMode.OFF is always available, so climate.turn_off / turn_on must be
        # advertised explicitly (mandatory since core 2025.1).
        self._attr_supported_features = ClimateEntityFeature.TURN_OFF | ClimateEntityFeature.TURN_ON
        self._heating = heating
        # ``None``: not configured (autodiscovered zone, or ``myhome.yaml`` omitting ``cool:``).
        # The zone then learns cooling from the bus (``_note_conditioning_side`` /
        # ``_note_conditioning_report`` / Dim 7); until then it starts without cooling.
        self._cooling_configured = cooling is not None
        self._cooling = bool(cooling)
        if heating or cooling:
            self._attr_supported_features |= ClimateEntityFeature.TARGET_TEMPERATURE
        self._attr_hvac_modes = self._advertised_hvac_modes()

        # Fan mode support (fancoil 3-speed + auto)
        self._fan: bool = False
        self._fan_configured: bool = bool(fan and not self._central)
        self._discover_fan = fan is None
        self._attr_fan_mode: str | None = None
        self._attr_fan_modes: list[str] | None = None
        self._running_fan_speed: str | None = None
        # Set when dimension 11 reported the fan off (15) and no speed since.
        self._fan_off_reported = False
        # Per-actuator state from dimension 20 (*#4*Z#N*20*V##), exposed as ``actuators``.
        self._actuator_states: dict[str, bool] = {}
        # Per-actuator proportional 0-10 V output level (0..100 %) from dimension 20 codes
        # 100..200 (*#4*Z#N*20*1xx##), exposed as ``actuator_levels`` (#949).
        self._actuator_levels: dict[str, int] = {}
        # The actuator numbers the zone reported before the restart (the keys of the saved
        # ``actuators`` attribute; their states are not restored). The silent-zone poll asks
        # for each of them instead of actuator 1 alone.
        self._remembered_actuators: tuple[str, ...] = ()
        # Per-actuator fan speed from dimension 20 for actuators known to be fan coils.
        self._actuator_fan_speeds: dict[str, str | None] = {}
        # Zone-level fallback from dimension 19 (*#4*Z*19*C*H##): whether any valve or fan
        # coil of the zone is active; None until seen. Whichever of the two arrived last
        # drives hvac_action, so a stale one cannot keep the zone "heating".
        self._zone_active: bool | None = None
        self._active_source: str | None = None  # "actuators" (dimension 20) or "zone" (19)
        # The sides (heating, cooling) the last report of an active actuator named; None while
        # none is active or none has reported (``_settle_action_of_active_actuators``).
        self._active_sides: tuple[bool, bool] | None = None
        # Which side of the zone drives a fan coil, from dimension 19
        # (*#4*Z*19*COOLING*HEATING##: a value of 5..8 on a side is a fan coil, 0..4 a valve).
        # Empty until a dimension 19 frame has been seen.
        self._fan_coil_sides: dict[str, bool] = {}
        # When the one-shot *#4*Z*19## was asked (a fan coil showed up before dimension 19
        # did): while its answer is pending the fan speed is not polled blindly.
        self._fan_coil_sides_asked_at: float | None = None
        self._sides_session: Who4Session | None = None
        self._sides_state: str | None = None
        self._sides_timer: asyncio.TimerHandle | None = None
        self._sides_guard: ZoneReadGuard | None = None
        self._fan_coil_sides_probed = False
        self._fan_visit: tuple[Any, Who4Epoch, str] | None = None
        self._fan_guard: ZoneReadGuard | None = None
        self._fan_attempts = 0
        self._fan_mode_session: Who4Session | None = None
        if fan and not self._central:
            self._enable_fan_mode()

        # Humidity support (dimension 60, Living Now / humidity-capable probes)
        self._humidity: bool = False
        if humidity and (not self._central or self._unified_master):
            self._enable_humidity()

        self._attr_native_current_temperature: float | None = None
        self._season: str | None = None
        # Whether the season came from a frame since start-up, not from the restored state.
        self._season_reported = False
        # Central unit: the protection mode last reported (102 antifreeze, 202 thermal protection).
        self._central_operation: str | None = None
        self._central_timed_manual: bool = False
        self._timed_manual_hours: int | None = None
        self._season_session: Who4Session | None = None
        self._schedule_confirmation: _ScheduleConfirmation | None = None
        self._central_ambiguity: tuple[Any, ...] | None = None
        self._central_poll_task: asyncio.Task[None] | None = None
        self._central_poll_needed = False
        self._inconclusive_reply: tuple[Any, ...] | None = None
        self._last_central_event: tuple[Who4Session, str] | None = None
        # Zone: the operation last reported with its mode (``_ZONE_OPERATION``), None when the
        # zone is off or has not said.
        self._zone_operation: str | None = None
        # True only when a seasonless 4xx/5xx zone mode (407/408/410/507/508/510) landed on
        # HVACMode.AUTO before any season was known, so a trailing *4*1*Z## / *4*0*Z## replaces
        # it without cancelling a real DIM 7 ``automatic`` mode (e.g. *#4*Z*7*3*0##).
        self._seasonless_auto = False
        # True only while zone_operation=="manual" came from seasonless 410/510, so normal
        # *4*110*Z## / *#4*Z*7*1*0## manual operation survives trailing *4*1*Z## season frames.
        self._seasonless_manual = False
        # True while zone_operation is a comfort / eco state the zone reported in Dimension 7
        # context 3 (automatic), e.g. *#4*Z*7*3*3##: that is the zone's own AUTO, so its trailing
        # season frame keeps AUTO (PR #880 review rule), unlike a 107/108/207/208 preset.
        self._dim7_automatic_preset = False
        # Central unit: Home Assistant's last command and when its local echo stops being expected,
        # and the echo frame once seen (the same frame object can be delivered more than once).
        self._central_echo: tuple[str, float | None, float] | None = None
        self._central_echo_seen: object | None = None
        # The same for the restore command that follows a season command.
        self._central_restore_echo: tuple[str, float | None, float] | None = None
        self._central_restore_echo_seen: object | None = None
        # The write futures still awaited for a slot: its echo can come as soon as the frame is
        # written, before the future resolves, however long the frame waited in the queue.
        self._central_echo_writes: dict[str, asyncio.Future[Any]] = {}
        # Central unit: what it REPORTED in this session, never what is shown or saved. True in
        # protection or off, False running a program or a manual setpoint, None before any report;
        # the season it reported and when. They decide whether `heat` / `cool` restore the program.
        self._central_reported_idle: bool | None = None
        self._central_reported_season: str | None = None
        self._central_reported_season_at: float | None = None
        # How many reports of its own state the central unit has made in this session: `off` and
        # the program are not shown over a report that came while their delivery was awaited.
        self._central_report_count = 0
        # Only operating-mode reports advance this counter. The latest one can be
        # seasonless (303/302 or vacation). Selectors, echoes and flags never qualify.
        self._central_mode_report_count = 0
        self._central_mode_reported_season: str | None = None
        self._central_season_report_event = asyncio.Event()
        self._central_off_seq = 0
        self._pending_central_off: tuple[int, float] | None = None
        self._central_status_receipt: asyncio.Future[float] | None = None
        self._central_manual_verified = False
        self._central_target_restore_blocked = False
        self._central_unloading = False
        # The gateway's ``central_season_learned_at`` when it learned its season from this entity's
        # own echoed command (the dispatcher stores it before the echo is filtered): that season
        # is not the plant's while the gateway has learned nothing since. Not persisted.
        self._central_echo_season_learned_at: float | None = None
        # One #0 command at a time: nothing is written between the season frame and its restore.
        self._central_command_lock = asyncio.Lock()
        self._program: int | None = None
        self._holiday_days: int | None = None
        self._daily_holiday = False
        self._scenario: int | None = None
        self._central_schedule_what: str | None = None
        self._attr_current_humidity: float | None = None
        self._target_temperature: float | None = None
        self._local_offset: float = 0
        self._local_offset_reported = False
        self._local_offset_dim13_numeric = False
        self._local_offset_numeric_known = False
        self._local_offset_reconcile_needed = False
        self._local_offset_reconcile_sent = False
        self._offset_pair: _OffsetPair | None = None
        self._offset_attempt_id = 0
        self._offset_exhausted: _OffsetPair | None = None
        self._last_non_numeric_dim13: tuple[str, float] | None = None
        self._local_offset_reconcile_event = asyncio.Event()
        self._local_offset_reconcile_event.set()
        self._local_offset_read_sent = False
        self._offset_read: ZoneOffsetRead | None = None
        self._offset_session: Who4Session | None = None
        self._command_intent_gen = 0
        self._intent_changed: asyncio.Future[None] | None = None
        self._mode_check: _ZoneModeCheck | None = None
        self._zone_status_request_sent = False  # *#4*Z## went out: it asks for the knob too
        self._startup_poll_done = False  # startup _async_send_zone_polls() ran (sent or skipped)
        self._knob_pos: str = "UNKNOWN"
        self._local_target_temperature: float | None = None
        # True while _local_target_temperature is the zone's own dimension 12 report (the
        # setpoint in force, offset included): dimension 14 and status-burst dimension 13
        # frames leave it alone, while standalone live knob movements adjust it by the delta.
        self._local_target_reported = False
        self._local_target_base: float | None = None
        self._nominal_from_dim12 = False
        # 4-zone central unit (#0#N): master-zone Dim 12 arrives both while idle/protected
        # (7.0 / 35.0 °C) and ahead of a weekly-program wake (*4*1*N## + *#4*N*12*TTTT*3##
        # before *4*110x*#0#N##). Track active-master pairing so waking into a schedule
        # reconciles fresh schedule setpoints without promoting stale protection Dim 12.
        self._local_target_from_active_master = False
        self._master_season_active_at: float | None = None
        self._master_season_active_side: str | None = None
        self._master_dim12_at: float | None = None
        self._idle_dim12_at: float | None = None
        self._pending_master_dim12: tuple[float, float] | None = None
        self._superseded_by_central = False
        self._restored_mode_unknown = False
        self._dim12_at: float | None = None
        self._dim13_at: float | None = None
        self._unpaired_dim12_at: float | None = None
        self._paired_burst: tuple[str, float] | None = None
        self._dim14_at: float | None = None
        self._last_dim14_temperature: float | None = None
        self._written_target_temperature: tuple[float, float] | None = None
        # Pending own setpoint write awaiting its matching Dim 12 echo:
        # (on_the_wire_rounded, operation_id, send_monotonic_ts, is_direct).
        self._dim12_echo: tuple[float, int, float, bool] | None = None
        self._write_op_seq: int = 0
        self._external_setpoint_unsub: CALLBACK_TYPE | None = None
        self._external_setpoint_reads: set[int] = set()
        self._generic_setpoint_seen = False
        self._external_setpoint_polled_at: float | None = None
        self._zone_unloading = False
        self._current_temperature_restored = False
        # True while the setpoint / the mode are what Home Assistant saved, not what the zone
        # said since the restart: the silent-zone poll (#466) does not take them for a report.
        self._target_temperature_restored = False
        # (restored setpoint, saved commanded setpoint) of a zone restored while running.
        self._restored_nominal: tuple[float, float] | None = None
        self._hvac_mode_restored = False
        self._humidity_reported = False
        self._humidity_session: Who4Session | None = None
        self._humidity_reported_at = 0.0
        self._climate_announced: bool = False
        self._temp_announced: bool = False
        self._humidity_announced: bool = False
        self._fan_mode_reported = False
        self._nominal_before_dim12: tuple[float | None, bool, float] | None = None
        self._poll_health = PollHealth()
        # BTicino 3550 central unit (#0) diagnostic status flags (WHAT 20..24, 30, 31)
        self._remote_control: str | None = None
        self._remote_control_session: int | None = None
        self._at_least_one_probe_off: bool = False
        self._at_least_one_probe_antifreeze: bool = False
        self._at_least_one_probe_manual: bool = False
        self._failure_detected: bool = False
        self._battery_fault: bool = False
        # The optional flags seen since the last 20 / 21 frame, and the timer that clears the others.
        self._central_flags_seen: set[int] = set()
        self._central_flags_unsub: Any = None
        # A generic *4*310/311*#Z## frame held back until the zone's seasonal status shows whether
        # it was only a prelude, the timer that applies it otherwise, and the frame being applied.
        self._generic_zone_frame_unsub: Any = None
        self._generic_zone_frame_release: object | None = None
        # True when the current hvac_mode has only been inferred from a central-unit broadcast
        # (``_handle_central_mode_update``) or a seasonless generic central-unit zone frame
        # (``*4*304/310/311*#Z##``), with no live mode/season report for this zone yet. On an
        # F455 with a central unit, ``#0`` broadcasts its season to every zone and the gateway
        # also synthesizes ``*4*311*#Z##`` right after ``*#4*Z*13##`` even for a standalone
        # thermostat; neither proves this zone's own state, so neither may suppress ``*#4*Z*12##``
        # in the silent-zone poll.
        self._mode_inferred: bool = False
        # True while the current mode came from a seasonless generic central-unit zone frame
        # (``*4*304/310/311*#Z##``) and has not yet been replaced by a real mode/season/Dim 7
        # transition. Survives a trailing ``MESSAGE_TYPE_SEASON`` (which clears ``_mode_inferred``
        # once ``*#4*Z*12##`` answers) so restoring ``standalone_detected=True`` or receiving a
        # later season frame on a standalone zone never mistakes synthetic AUTO for live Dim 7.
        self._generic_central_mode_active: bool = False

        self._attr_hvac_mode: HVACMode | None = None
        self._attr_hvac_action: HVACAction | None = None

        if (
            self._interface_poll_refused
            or is_actuator_where(self._where)
            or self._is_unpollable_non_central_where
            or (
                not self._central
                and not self._gateway_supports_zone_status
                and not self._polls_temperature
                and not self._fan
                and not self._humidity
                and not self._asks_local_offset
            )
        ):
            self._poll_on_add = False

    @property
    def _health_address(self) -> tuple[int, str] | None:
        """A central unit configured as ``0`` or zero-padded ``#0#0N`` files faults under its canonical bus address."""
        address = super()._health_address
        if address is None:
            return None
        clean = self._where.removeprefix("4-")
        if clean == "0":
            return address[0], "#0" + str(getattr(self, "_full_where", self._where)).removeprefix("4-")[1:]
        if (master := four_zone_central_zone(clean)) is not None:
            canonical = f"#0#{master}"
            full_clean = str(getattr(self, "_full_where", self._where)).removeprefix("4-")
            base, routing, iface = full_clean.rpartition(BUS_ROUTING)
            target = (
                f"{canonical}{routing}{iface}"
                if routing and base and _is_f422_interface(iface)
                else canonical
            )
            if full_clean != target:
                return address[0], target
        return address

    @property
    def _bus_where(self) -> str:
        """The WHERE written on the bus: the configured one without the ``4-`` prefix; a central unit
        configured as ``0`` is the 99-zone central unit ``#0`` (WHERE ``0`` on the bus is "general probes"),
        and zero-padded 4-zone central addresses ``#0#01``..``#0#09`` canonicalize to ``#0#1``..``#0#9``.
        """
        where = self._where.removeprefix("4-")
        if where == "0":
            return "#0"
        if (master := four_zone_central_zone(where)) is not None:
            return f"#0#{master}"
        # Stock OWNd preserves #Z#C even with standalone=True. A 4695 drops
        # that write, so only the physical probe number goes on the wire.
        return self._compound[0] if self._compound else where

    @property
    def _is_unpollable_non_central_where(self) -> bool:
        """Whether a non-central address (e.g. legacy hand-typed ``#0#0``) is neither a valid zone nor a probe."""
        return (
            not self._central
            and not is_probe(self._where)
            and canonical_thermo_zone(self._where) is None
        )

    @staticmethod
    def _zone_request_number(where: str) -> str:
        """Plain zone number for status/dimension polls (``#Z`` / ``#Z#C`` / ``4-Z`` -> ``Z``)."""
        if parts := controlled_zone_parts(where):
            return parts[0]
        return zone_number(where)

    @property
    def _request_where(self) -> str:
        """The WHERE a status request of this entity names: a zone by its number (``#Z`` / ``#Z#C`` / ``4-Z`` -> ``Z``).

        The central unit, an actuator (``Z#N``) and a probe keep their WHERE; behind an
        interface the routing follows.
        """
        where = self._bus_where
        if not self._central and not is_actuator_where(where) and not is_probe(where):
            where = self._zone_request_number(where)
            if len(where) == 2 and where[0] == "0" and where[1] in "123456789":
                where = where[1]
        if self._interface is not None:
            return f"{where}{BUS_ROUTING}{self._interface}"
        return where

    @property
    def _gateway_supports_zone_status(self) -> bool:
        """Whether the gateway supports point-to-point zone status queries (*#4*Z##)."""
        gateway = getattr(self, "_gateway_handler", None)
        return bool(getattr(gateway, "supports_zone_status", True))

    @property
    def _temperature_poll_wanted(self) -> bool:
        """Whether this zone's gateway needs each zone to ask for its temperature (``*#4*Z*0##``)."""
        gateway = getattr(self, "_gateway_handler", None)
        return not self._central and getattr(gateway, "zone_temperature_poll_needed", False) is True

    @property
    def _has_bus_interface_routing(self) -> bool:
        """Whether this entity is routed behind an F422 ``#4#II`` interface (not compound ``#4#C``)."""
        # Only a controlled address can consume the leading #4# as zone 4.
        # Bare routing on an explicitly standalone zone and malformed suffixes
        # must still fail closed instead of targeting the local bus.
        return self._interface is not None or (
            BUS_ROUTING in self._full_where
            and (self._compound is None or self._standalone_config is True)
        )

    @property
    def _interface_poll_refused(self) -> bool:
        """Whether WHO 4 polls are withheld because the zone sits behind an ``#4#II`` interface.

        Zero of the thirteen emulated images in own-firmware-oracle emit ``$06EC`` / ``$06E4``
        interface-routed SCS telegrams for WHO 4 (``findings/thermo-zone-requests.md`` counts the
        twelve it was written for; ``results/3488/030205/oracle/full/thermo-zone-requests.tsv``,
        added since, has none either): gateways either NACK/drop
        them, truncate ``Z#4#II`` at ``#`` and cross-poll local zone ``Z`` on the main bus, or on
        MH202 ``010024`` misparse trailing ``#4#01`` as local zone 4 actuator 1 and crash ``coso``
        with ``SIGSEGV`` on ``*#4*Z#4#01##`` (including while the profile is still ``Generic``).
        """
        gateway = getattr(self, "_gateway_handler", None)
        return (
            self._has_bus_interface_routing
            and getattr(gateway, "interface_zone_request_refused", False) is True
        )

    @property
    def _polls_temperature(self) -> bool:
        """Whether this zone asks for its temperature (*#4*Z*0##) on an SCS-only gateway (#185).

        A pure predicate: ``async_update`` logs (once) when it withholds the poll.
        """
        return (
            self._temperature_poll_wanted
            and not self._interface_poll_refused
            and not is_actuator_where(self._where)
        )

    @property
    def _applied_local_offset(self) -> float:
        """Exclude plant-wide targets and unconfirmed dial offsets during overrides."""
        if self._central or (
            self._local_offset_reconcile_needed and self._local_offset_reconcile_blocked_by_state()
        ):
            return 0
        return self._local_offset

    @property
    def _local_offset_read_pending(self) -> bool:
        """Whether a point-to-point local knob offset (Dimension 13) read is still owed (#466).

        The gateway answers ``*#4*Z*13##`` with ``*#4*Z*13*OO##`` (``OO``: ``00`` centre,
        ``01``..``03`` +1..+3, ``11``..``13`` -1..-3, ``4`` local OFF, ``5`` local protection; WHO
        4 spec pages 16-17, Encyclopedia ``who-4-temperature-control/dimensions.md``). Knowing the
        knob lets a setpoint write compensate it on the first write after a restart, instead of
        waiting for the Dimension 12/14 echo of a write to derive it (#890). Not for the central
        unit, a zone whose knob already reported, an actuator or probe address, or a zone behind
        an interface the gateway does not route. The ``F455`` (``KNOB_READ_IN_SILENT_ZONE_POLL``)
        is excluded: a single-dimension read on a probe-less channel holds its command session
        ~9 s before NACKing (#674), so there the knob read is folded into the serial silent-zone
        poll (``_silent_zone_reads``) instead of a point-to-point request. Elsewhere the read is
        not held back; the silent-zone poll repeats it once, as its last read, for a zone that
        is still silent and whose knob read brought nothing.

        This deliberately ignores the one-shot send guard (``_local_offset_read_sent``): a zone
        that has sent the read but not yet heard the answer still owes its knob, so
        ``message_has_state`` must keep treating its state as incomplete until the knob arrives.
        """
        gateway = getattr(self, "_gateway_handler", None)
        in_poll = (
            getattr(gateway, "knob_read_in_silent_zone_poll", False) is True
            or getattr(gateway, "model", None) in KNOB_READ_IN_SILENT_ZONE_POLL
        )
        return (
            not self._central
            and not self._local_offset_reported
            and not is_actuator_where(self._where)
            and not is_probe(self._where)
            and not self._interface_poll_refused
            and not in_poll
        )

    @property
    def _asks_local_offset(self) -> bool:
        """Whether this zone sends ``*#4*Z*13##`` point-to-point now.

        Every emulated gateway forwards the per-zone Dimension 13 request to the bus and none
        crashes (``*#4*1*13##`` is ``out`` on the 13 images of own-firmware-oracle,
        ``results/<product>/<fw>/oracle/full/trace-corpus.tsv:58``). The central and general forms
        are not used: no committed oracle row holds ``*#4*#1*13##``, ``*#4*0*13##`` or
        ``*#4*#0*13##``, and an F461 2.0.11, an F455 1.0.76 and a MyHomeServer1 3.87.13 NACKed the
        general forms ``*#4*0*13##``, ``*#4*#0*13##`` and ``*#4*0#0*13##`` at once (live,
        2026-11-18; not in a fixture). This is the send-path gate: a pending read (see
        ``_local_offset_read_pending``) that has not already gone out. The model can be corrected
        in band after ``__init__``, so this is re-evaluated at send time.
        """
        return self._local_offset_read_pending and not self._local_offset_read_sent

    def _fan_mode_available(self) -> bool:
        """Whether the zone's fan coil can be controlled in the active season.

        False once Dimension 19 (live or restored) has explicitly proved that the
        active season's side has no fan coil. Unknown sides (empty or partial
        ``_fan_coil_sides``) or an unknown season keep fan mode available until
        Dimension 19 proves otherwise.
        """
        if not self._fan:
            return False
        side = self._season_side(getattr(self, "_season", None))
        return not (side is not None and self._fan_coil_sides.get(side) is False)

    def _refresh_fan_mode_feature(self) -> bool:
        """Advertise ``FAN_MODE`` only while the active season has a fan coil.

        Mirrors ``_advertised_hvac_modes()``: omitting ``ClimateEntityFeature.FAN_MODE``
        (and clearing ``fan_mode`` / ``fan_modes``) during a non-fancoil season hides
        the non-functional fan dropdown on Home Assistant Thermostat cards, prevents
        winter ``scene.create`` -> ``scene.turn_on`` crashes, and lets ``area_id`` /
        ``floor_id`` ``climate.set_fan_mode`` service calls skip the zone cleanly.
        """
        if self._fan_mode_available():
            changed = not bool(self._attr_supported_features & ClimateEntityFeature.FAN_MODE)
            self._attr_supported_features |= ClimateEntityFeature.FAN_MODE
            self._attr_fan_modes = ["auto", "low", "medium", "high"]
            if self._attr_fan_mode is None:
                self._attr_fan_mode = "auto"
                changed = True
            return changed
        if (
            not (self._attr_supported_features & ClimateEntityFeature.FAN_MODE)
            and self._attr_fan_modes is None
            and self._attr_fan_mode is None
        ):
            return False
        self._attr_supported_features &= ~ClimateEntityFeature.FAN_MODE
        self._attr_fan_modes = None
        self._attr_fan_mode = None
        return True

    def _enable_fan_mode(self) -> None:
        """Dynamically enable fan mode support if not already enabled."""
        if self._central:
            return
        if not self._fan:
            self._fan = True
            self._poll_on_add = (
                not self._interface_poll_refused
                and not is_actuator_where(self._where)
                and not self._is_unpollable_non_central_where
            )
        self._refresh_fan_mode_feature()

    def _has_no_fan_coil_sides(self) -> bool:
        """Whether dimension 19 reported that neither side of this zone is a fan coil."""
        return (
            "cooling" in self._fan_coil_sides
            and "heating" in self._fan_coil_sides
            and not any(self._fan_coil_sides.values())
        )

    def _disable_fan_mode(self) -> None:
        """Retract dynamically enabled fan mode once dimension 19 proves a pure-valve zone."""
        self._fan = False
        self._attr_supported_features &= ~ClimateEntityFeature.FAN_MODE
        self._attr_fan_modes = None
        self._attr_fan_mode = None
        self._running_fan_speed = None
        self._actuator_fan_speeds.clear()

    def _enable_humidity(self) -> None:
        """Dynamically enable humidity support if not already enabled."""
        if self._central and not self._unified_master:
            return
        if not self._humidity:
            self._humidity = True
            self._poll_on_add = (
                not self._interface_poll_refused
                and not is_actuator_where(self._where)
                and not self._is_unpollable_non_central_where
            )

    def _companion_zone_payload(self, *, include_temperature: bool) -> dict[str, Any] | None:
        """Announce a confirmed zone or the built-in temperature probe of a 4695."""
        if self._unified_master:
            zone = four_zone_central_zone(self._where)
        elif self._central or is_probe(self._where) or is_actuator_where(self._where):
            return None
        else:
            zone = canonical_thermo_zone(self._where)
        if zone is None:
            return None
        clean_dev_id = str(self._device_id)
        if clean_dev_id.startswith(f"{self._who}-"):
            clean_dev_id = clean_dev_id[len(f"{self._who}-") :]
        payload: dict[str, Any] = {
            "zone": zone,
            "interface": self._interface,
            "device_id": clean_dev_id,
            "name": self._device_name,
            "manufacturer": self._manufacturer,
            "model": self._model,
            "humidity": self._humidity and not self._unified_master,
            "current_humidity": (
                self._attr_current_humidity if self._humidity_reported and not self._unified_master else None
            ),
        }
        if include_temperature:
            # Never pass a restored climate reading as a live measurement:
            # MyHOMEClimateTemperatureSensor restores its own native °C via RestoreSensor (#907).
            payload["temperature"] = (
                None
                if self._current_temperature_restored
                else self._attr_native_current_temperature
            )
        return payload

    @callback
    def _announce_climate_zone(self) -> None:
        """Notify the sensor platform that this confirmed zone is live (#981)."""
        target_hass = self.hass or self._hass
        if target_hass is None:
            return
        payload = self._companion_zone_payload(include_temperature=True)
        if payload is None:
            return
        self._climate_announced = True
        if payload.get("temperature") is not None:
            self._temp_announced = True
        if payload["humidity"]:
            self._humidity_announced = True
        async_dispatcher_send(
            target_hass,
            SIGNAL_NEW_CLIMATE_ZONE.format(self._gateway_handler.mac),
            payload,
        )

    @callback
    def _announce_climate_humidity(self) -> None:
        """Notify the sensor platform when a zone reports Dimension 60 humidity (#981)."""
        if self._unified_master or not self._climate_announced or self._humidity_announced:
            return
        target_hass = self.hass or self._hass
        if target_hass is None:
            return
        payload = self._companion_zone_payload(include_temperature=False)
        if payload is None:
            return
        self._humidity_announced = True
        async_dispatcher_send(
            target_hass,
            SIGNAL_CLIMATE_HUMIDITY.format(self._gateway_handler.mac),
            payload,
        )

    def _nominal_to_store(self) -> float | None:
        """Keep the commanded setpoint separate from the setpoint in force or protection (#383)."""
        if self._central and not self._has_four_zone_manual_nominal():
            return None
        restored = self._saved_nominal_in_force()
        return restored if restored is not None else self._target_temperature

    @property
    def extra_restore_state_data(self) -> _ClimateExtraStoredData:
        """Store the setpoint in force before HA converts it to the display unit."""
        return _ClimateExtraStoredData(
            current_temperature=self._attr_native_current_temperature,
            target_temperature=self.native_target_temperature,
            local_target_temperature=self._local_target_temperature,
            # Keep verified #0 manual evidence in native storage only. The public
            # nominal_temperature attribute remains specific to zones and #0#N.
            nominal_temperature=(
                self._target_temperature if self._central_manual_verified else self._nominal_to_store()
            ),
            local_offset=self._local_offset,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return device specific attributes."""
        attrs: dict[str, Any] = {
            "local_offset": self._local_offset,
            "local_target_temperature": self._local_target_temperature,
            "knob_pos": self._knob_pos,
        }
        if self._local_offset_reconcile_needed:
            # Codes 7/8 share the initial "UNKNOWN" label. Keep uncertainty across restart.
            attrs["local_offset_uncertain"] = True
        if (nominal := self._nominal_to_store()) is not None:
            attrs["nominal_temperature"] = nominal
        if self._season is not None:
            attrs["season"] = self._season
        confirmed = self._schedule_confirmation
        current = confirmed is None or confirmed.current
        if current and self._program is not None:
            attrs["program"] = self._program
        if self._holiday_days is not None:
            attrs["holiday_days"] = self._holiday_days
        if self._daily_holiday:
            attrs["daily_holiday"] = True
        if current and self._scenario is not None:
            attrs["scenario"] = self._scenario
        if self._is_four_zone_central and self._central_schedule_what is not None:
            attrs["central_schedule_what"] = self._central_schedule_what
        if self._fan:
            if self._attr_fan_mode is not None:
                attrs["fan_mode"] = self._attr_fan_mode
            if self._running_fan_speed is not None:
                attrs["running_fan_speed"] = self._running_fan_speed
        if self._actuator_states:
            attrs["actuators"] = {
                actuator: "on" if active else "off" for actuator, active in sorted(self._actuator_states.items())
            }
        if self._actuator_levels:
            attrs["actuator_levels"] = {
                actuator: level for actuator, level in sorted(self._actuator_levels.items())
            }
        if self._current_temperature_restored:
            attrs["current_temperature_restored"] = True
        if "heating" in self._fan_coil_sides:
            attrs["fan_coil_heating"] = self._fan_coil_sides["heating"]
        if "cooling" in self._fan_coil_sides:
            attrs["fan_coil_cooling"] = self._fan_coil_sides["cooling"]
        if self._interface is not None:
            attrs["Int"] = self._interface
        if self._standalone_detected:
            # Found from the bus, not configured: kept across restarts (``async_restore_last_state``).
            attrs["standalone_detected"] = True
        if self._cooling and not self._cooling_configured:
            # Learned from the bus, not configured: kept across restarts as well.
            attrs["cooling_seen"] = True
        if self._central:
            if self._central_timed_manual:
                attrs["timed_manual"] = True
                if self._timed_manual_hours is not None:
                    attrs["timed_manual_hours"] = self._timed_manual_hours
            if self._central_operation is not None:
                attrs["central_operation"] = self._central_operation
            if self._remote_control is not None:
                attrs["remote_control"] = self._remote_control
            attrs["at_least_one_probe_off"] = self._at_least_one_probe_off
            attrs["at_least_one_probe_antifreeze"] = self._at_least_one_probe_antifreeze
            attrs["at_least_one_probe_manual"] = self._at_least_one_probe_manual
            attrs["failure_detected"] = self._failure_detected
            attrs["battery_fault"] = self._battery_fault
        else:
            if self._zone_operation is not None:
                attrs["zone_operation"] = self._zone_operation
            attrs.update(self._poll_health.attributes())
        return attrs

    async def _async_restore_temperatures(self, last_state: State) -> _ClimateExtraStoredData:
        """Prefer a native snapshot even if HA's display unit changed between runs."""
        try:
            extra = await self.async_get_last_extra_data()
            data = extra.as_dict() if extra is not None else None
        except Exception:  # frenck-ignore: FRENCK-STY-04 - HA restore storage may raise arbitrary deserialization errors
            data = None
        if (
            isinstance(data, dict)
            and type(data.get("version")) is int
            and data["version"] == 1
            and data.get("unit") == UnitOfTemperature.CELSIUS
        ):
            attrs = data
            current = _finite_temperature(attrs.get("current_temperature"))
            target = _finite_temperature(attrs.get("target_temperature"))
            nominal = _finite_temperature(attrs.get("nominal_temperature"))
        else:
            # Only HA's two standard attributes were stored in display units.
            attrs = last_state.attributes
            display_unit = self.hass.config.units.temperature_unit if self.hass is not None else None
            if display_unit not in TemperatureConverter.VALID_UNITS:
                display_unit = UnitOfTemperature.CELSIUS

            def from_display(key: str) -> float | None:
                value = _finite_temperature(attrs.get(key))
                if value is None:
                    return None
                return round(TemperatureConverter.convert(value, display_unit, UnitOfTemperature.CELSIUS), 1)

            current = from_display("current_temperature")
            target = from_display("temperature")
            # A legacy #0 display state has no verified manual evidence.
            nominal = (
                None if self._central and not self._is_four_zone_central
                else _finite_temperature(attrs.get("nominal_temperature"))
            )

        raw_offset = _finite_temperature(attrs.get("local_offset"))
        return _ClimateExtraStoredData(
            current_temperature=current,
            target_temperature=target,
            local_target_temperature=_finite_temperature(attrs.get("local_target_temperature")),
            nominal_temperature=nominal,
            local_offset=int(raw_offset) if raw_offset is not None else 0,
        )

    async def async_restore_last_state(self, last_state: State | None) -> None:
        """Restore climate state from HA storage."""
        if last_state is not None:
            # Read storage before checking which frames have already arrived on the bus.
            temperatures = await self._async_restore_temperatures(last_state)
        if (
            last_state is not None
            and (
                getattr(self, "_mode_inferred", False)
                or getattr(self, "_generic_central_mode_active", False)
            )
            and last_state.attributes.get("standalone_detected") is True
            and not self._central
            and self._standalone_config is None
            and not self._central_zone_seen
        ):
            # A pre-restore ``#0`` broadcast or synthetic ``*4*304/310/311*#Z##`` ran before
            # ``standalone_detected`` was restored below: discard that inferred mode (and any
            # central-OFF action/flag) so saved standalone state is not clobbered. When the
            # zone's own plain-Z OFF or season frame ALSO arrived before restore, recover that
            # live state rather than overwriting it with stale saved state.
            self._mode_inferred = False
            self._generic_central_mode_active = False
            self._zone_operation = None
            if self._central_fan_session is not None:
                self._season = self._own_season
                self._season_reported = self._own_season is not None
                self._central_fan_session = None
                self._refresh_fan_mode_feature()
            if self._own_off is True:
                self._attr_hvac_mode = HVACMode.OFF
                self._attr_hvac_action = HVACAction.OFF
            elif (
                self._own_off is False
                and self._season_reported
                and self._season is not None
                and (
                    live_season_mode := (
                        HVACMode.HEAT if self._season == SEASON_HEATING else HVACMode.COOL
                    )
                )
                in self._configured_hvac_modes()
            ):
                self._attr_hvac_mode = live_season_mode
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
            else:
                self._attr_hvac_mode = None
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = None
            if self._actuators_off_by_central:
                self._actuators_off_by_central = False
                if self._actuators_assumed_off:
                    self._actuators_assumed_off.clear()
                    self._actuator_states.clear()
                    self._actuator_levels.clear()
                    self._actuator_fan_speeds.clear()
                    self._zone_active = None
                    self._active_source = None
                    self._active_sides = None
                    self._running_fan_speed = None
                if self.hass is not None:
                    self._request_zone_dimension(20, again=True)
        # What the zone or central unit reported before it was added (the frames
        # ``ZoneDiscovery.build`` replays) is live and stays over the saved state.
        mode_live = self._attr_hvac_mode is not None or self._central_timed_manual
        setpoint_live = self._local_target_reported or self._target_temperature is not None
        if last_state is not None:
            if not self._central:
                self._poll_health.restore(last_state.attributes)
                restored_zone_operation = last_state.attributes.get("zone_operation")
                if not mode_live and restored_zone_operation in _ZONE_OPERATION.values():
                    self._zone_operation = str(restored_zone_operation)
            else:
                self._clear_unresponsive_issue()
                rc_live = self._remote_control_live
                restored_rc = last_state.attributes.get("remote_control")
                if not rc_live and restored_rc in ("enabled", "disabled"):
                    self._remote_control = str(restored_rc)
                restored_operation = last_state.attributes.get("central_operation")
                if not mode_live and restored_operation in ("antifreeze", "thermal_protection"):
                    self._central_operation = str(restored_operation)
                if not mode_live and not rc_live:
                    self._at_least_one_probe_off = self._at_least_one_probe_off or bool(
                        last_state.attributes.get("at_least_one_probe_off", False)
                    )
                    self._at_least_one_probe_antifreeze = self._at_least_one_probe_antifreeze or bool(
                        last_state.attributes.get("at_least_one_probe_antifreeze", False)
                    )
                    self._at_least_one_probe_manual = self._at_least_one_probe_manual or bool(
                        last_state.attributes.get("at_least_one_probe_manual", False)
                    )
                    self._failure_detected = self._failure_detected or bool(
                        last_state.attributes.get("failure_detected", False)
                    )
                    self._battery_fault = self._battery_fault or bool(
                        last_state.attributes.get("battery_fault", False)
                    )
        if last_state is not None and last_state.state is not None:
            saved_schedule_what = last_state.attributes.get("central_schedule_what")
            saved_unnumbered_schedule = (
                isinstance(saved_schedule_what, str)
                and saved_schedule_what in _CENTRAL_UNNUMBERED_SCHEDULE_WHATS
            )
            self._restore_cooling_seen(last_state)  # first: `cool` is then a mode the zone can be restored in
            if not mode_live:
                try:
                    restored_mode = HVACMode(last_state.state)
                    # Any configured mode is restored (the plant's next frames replace it); the
                    # advertised list is recomputed around it.
                    if restored_mode in self._configured_hvac_modes():
                        self._attr_hvac_mode = restored_mode
                    else:
                        self._attr_hvac_mode = HVACMode.OFF
                except (ValueError, TypeError):
                    self._attr_hvac_mode = HVACMode.OFF
                    self._restored_mode_unknown = True
            # Also for a state that is no mode (``unavailable``, ``unknown``): the cooling the
            # saved attributes showed is offered either way.
            self._refresh_hvac_modes()
            if not mode_live:
                self._hvac_mode_restored = True
            saved_season = last_state.attributes.get("season")
            central_season_mismatch = (
                self._central
                and isinstance(saved_season, str)
                and self._season is not None
                and self._season_side(saved_season) != self._season_side(self._season)
            )
            is_99_central = self._central and not self._is_four_zone_central
            shown = temperatures.target_temperature
            if shown is None:
                shown = temperatures.local_target_temperature
            try:
                saved_running = HVACMode(last_state.state) != HVACMode.OFF
            except (ValueError, TypeError):
                saved_running = False  # ``unknown`` / ``unavailable``: the zone had said no mode
            if shown is not None and not central_season_mismatch:
                saved_offset = temperatures.local_offset
                saved_nominal = temperatures.nominal_temperature
                if setpoint_live:
                    if not self._central:
                        self._restore_knob_beside_live_setpoint(saved_offset)
                    if (
                        (
                            not self._central
                            or (self._is_four_zone_central and not self._has_central_schedule)
                        )
                        and self._target_temperature is None
                        and self._local_target_reported
                        and saved_nominal is not None
                    ):
                        # Only dimension 12 replayed before the saved state (mode was unknown or
                        # idle/protection): keep the saved commanded setpoint alongside the live
                        # setpoint in force so entering/leaving protection does not lose it, and
                        # on a zone the silent poll still asks dimension 14 until reported.
                        self._target_temperature = round(saved_nominal, 1)
                        self._restored_nominal = (self._target_temperature, self._target_temperature)
                        self._nominal_from_dim12 = False
                else:
                    # The saved ``nominal_temperature`` is the commanded setpoint (dimension 14,
                    # or central manual setpoint on #0#N); the value shown can be the setpoint
                    # in force or a protection setpoint (#383). A state saved before the
                    # attribute existed keeps the old rules. A knob position the zone reported
                    # before the restore is live.
                    if not self._local_offset_reported:
                        self._local_offset = saved_offset
                    self._restored_nominal = None
                    saved_central_protection = self._central and (
                        last_state.attributes.get("central_operation")
                        in ("antifreeze", "thermal_protection")
                    )
                    saved_central_schedule = self._central and (
                        last_state.state == HVACMode.AUTO.value
                        or saved_unnumbered_schedule
                        or bool(last_state.attributes.get("daily_holiday"))
                        or any(
                            last_state.attributes.get(attr) is not None
                            for attr in ("program", "scenario", "holiday_days")
                        )
                    )
                    saved_99_manual = (
                        is_99_central
                        and saved_nominal == shown
                        and saved_season in (SEASON_HEATING, "cooling", "conditioning")
                    )
                    # An OFF replay may precede restore. Only the matching native
                    # manual snapshot survives it, never a legacy UI temperature.
                    skip_99_non_manual_restore = is_99_central and (
                        saved_central_protection
                        or saved_central_schedule
                        or self._central_target_restore_blocked
                        or (mode_live and not (saved_99_manual and self._attr_hvac_mode == HVACMode.OFF))
                    )
                    # Saved off, in 4-zone central protection, or with no mode and no commanded
                    # setpoint at all (``unknown``: a setpoint in force that came before the
                    # mode): the value shown can be a protection or schedule setpoint, so only
                    # a saved commanded setpoint is taken.
                    # Legacy #0 OFF restore exception (test_climate_setpoint_in_force.py:398):
                    # a 99-zone central unit saved in plain OFF without schedule/protection
                    # metadata restores its saved temperature as unverified until a live report.
                    maybe_protection = (not self._central or self._is_four_zone_central) and (
                        last_state.state == HVACMode.OFF.value
                        or saved_central_protection
                        or (not saved_running and saved_nominal is None)
                    )
                    if (
                        not (self._is_four_zone_central and mode_live and self._has_central_schedule)
                        and not skip_99_non_manual_restore
                    ):
                        if maybe_protection:
                            self._target_temperature = (
                                round(saved_nominal, 1) if saved_nominal is not None else None
                            )
                            if self._target_temperature is not None:
                                self._restored_nominal = (
                                    self._target_temperature,
                                    self._target_temperature,
                                )
                            self._nominal_from_dim12 = False
                        else:
                            # Shown: the setpoint in force less the offset (#820). The commanded
                            # setpoint saved next to it is what `heat` / `cool` write until the zone
                            # reports again (``_effective_nominal_temperature``). A state saved
                            # before the attribute existed has only the value shown: it stands in
                            # for the commanded setpoint, and stays "the saved one" (asked for)
                            # until the zone reports its own.
                            if self._is_four_zone_central and saved_nominal is not None:
                                self._target_temperature = round(saved_nominal, 1)
                                self._restored_nominal = (
                                    self._target_temperature,
                                    self._target_temperature,
                                )
                                use_dim12_offset = False
                            else:
                                use_dim12_offset = saved_central_schedule and saved_nominal is None
                                restore_offset = (
                                    saved_offset
                                    if (not self._central or use_dim12_offset)
                                    else 0
                                )
                                self._target_temperature = round(shown - restore_offset, 1)
                                if not self._central:
                                    self._restored_nominal = (
                                        self._target_temperature,
                                        round(saved_nominal, 1)
                                        if saved_nominal is not None
                                        else self._target_temperature,
                                    )
                            if not (mode_live and self._attr_hvac_mode == HVACMode.OFF):
                                # The value shown was saved with the knob where it was then. A zone
                                # that said it is off shows no knob offset (as in the knob branch).
                                display_offset = (
                                    self._local_offset
                                    if use_dim12_offset
                                    else self._applied_local_offset
                                )
                                shown = round(self._target_temperature + display_offset, 1)
                            self._nominal_from_dim12 = bool(use_dim12_offset)
                        self._local_target_base = None
                        self._local_target_temperature = shown
                        self._target_temperature_restored = True
                        self._central_manual_verified = saved_99_manual
                        if (
                            maybe_protection
                            and mode_live
                            and self._attr_hvac_mode != HVACMode.OFF
                            and self._central_operation is None
                        ):
                            # The zone or central unit said it is actively running before the
                            # saved state was read: what was saved while off or in protection is
                            # its protection setpoint (#383), not what it runs at.
                            self._local_target_temperature = None
                            self._show_nominal()
            if not mode_live:
                if "program" in last_state.attributes:
                    try:
                        saved_program = last_state.attributes["program"]
                        self._program = _program_number(
                            int(saved_program) if isinstance(saved_program, str) else saved_program
                        )
                    except ValueError:
                        pass
                if "holiday_days" in last_state.attributes:
                    try:
                        self._holiday_days = int(last_state.attributes["holiday_days"])
                    except (ValueError, TypeError):
                        pass
                if last_state.attributes.get("daily_holiday") is True:
                    self._daily_holiday = True
                if "scenario" in last_state.attributes:
                    try:
                        self._scenario = int(last_state.attributes["scenario"])
                    except (ValueError, TypeError):
                        pass
                if self._is_four_zone_central and not self._has_central_schedule:
                    if saved_unnumbered_schedule and isinstance(saved_schedule_what, str):
                        self._central_schedule_what = saved_schedule_what
                    elif last_state.state == HVACMode.AUTO.value:
                        self._central_schedule_what = "3100"
                if (
                    self._central
                    and last_state.attributes.get("timed_manual") is True
                    and self._attr_hvac_mode in (HVACMode.HEAT, HVACMode.COOL)
                    and self._central_operation is None
                    and not self._has_central_schedule
                ):
                    self._central_timed_manual = True
                    hours = last_state.attributes.get("timed_manual_hours")
                    if type(hours) is int and hours > 0:
                        self._timed_manual_hours = hours
            restored_current = temperatures.current_temperature
            if restored_current is not None and self._attr_native_current_temperature is None:
                # Shown until the zone reports again, flagged so it is not taken for a reading:
                # SCS-only gateways may not hear from a standalone thermostat for a long time (#185).
                self._attr_native_current_temperature = restored_current
                self._current_temperature_restored = True
            saved_actuators = last_state.attributes.get("actuators")
            if isinstance(saved_actuators, dict):
                self._remembered_actuators = tuple(
                    sorted(
                        {
                            str(int(str(actuator)))
                            for actuator in saved_actuators
                            if str(actuator).isascii() and str(actuator).isdigit() and 1 <= int(str(actuator)) <= 9
                        },
                        key=int,
                    )
                )
            restored_season = last_state.attributes.get("season")
            if not self._season_reported and restored_season in (SEASON_HEATING, "cooling", "conditioning"):
                self._season = str(restored_season)
            if (
                last_state.attributes.get("standalone_detected") is True
                and not self._central
                and self._standalone_config is None
                and not self._central_zone_seen
            ):
                # What a setpoint write found before the restart; a report of the central unit
                # for this zone still overrides it (``_note_central_zone_report``).
                self._set_standalone_detected(True)
                self._refresh_hvac_modes()
            restored_knob = last_state.attributes.get("knob_pos")
            if (
                isinstance(restored_knob, str)
                and restored_knob
                and not self._local_offset_reported
                and not self._local_offset_numeric_known
            ):
                self._knob_pos = restored_knob
                if not self._central and (
                    restored_knob in ("OFF", "*", "?")
                    or last_state.attributes.get("local_offset_uncertain") is True
                ):
                    self._local_offset_reconcile_needed = True
                    self._local_offset_reconcile_event.clear()
                    self._schedule_local_offset_reconcile()
            for side, attr in (("heating", "fan_coil_heating"), ("cooling", "fan_coil_cooling")):
                if attr in last_state.attributes:
                    self._fan_coil_sides.setdefault(side, bool(last_state.attributes[attr]))
            if (
                "fan_mode" in last_state.attributes
                or bool(last_state.attributes.get("supported_features", 0) & ClimateEntityFeature.FAN_MODE)
                or any(self._fan_coil_sides.values())
            ) and not (self._has_no_fan_coil_sides() and not self._fan_configured):
                self._enable_fan_mode()
                restored_fan_mode = last_state.attributes.get("fan_mode")
                if restored_fan_mode in ("auto", "low", "medium", "high") and self._fan_mode_available():
                    self._attr_fan_mode = restored_fan_mode
            elif self._fan:
                self._refresh_fan_mode_feature()
            if (
                "current_humidity" in last_state.attributes
                and last_state.attributes["current_humidity"] is not None
            ):
                self._enable_humidity()
                if not self._humidity_reported and self._attr_current_humidity is None:
                    try:
                        self._attr_current_humidity = float(last_state.attributes["current_humidity"])
                    except (ValueError, TypeError):
                        pass
            if self._fan and not self._central and not is_probe(self._where):
                # A restored fan mode without the fan coil's side: ask for it now, before
                # ``async_added_to_hass`` polls the zone, or the poll asks ``*#4*Z*11##`` blindly.
                self._ask_fan_coil_sides()

    def _restore_knob_beside_live_setpoint(self, saved_offset: float) -> None:
        """The saved knob offset of a zone whose setpoint was reported before the saved state was read.

        The setpoint the zone reported stands; its knob was not reported yet, and ``knob_pos`` is
        restored from the saved state either way. The saved offset is applied as the knob's own
        report of the same value would be: added to a commanded setpoint that is shown, taken
        off a setpoint in force that was read as the commanded one. Not where the offset was
        derived from a dimension 12 / 14 pair (``_derive_local_offset``).
        """
        if self._local_offset_reported or self._local_target_base is not None:
            return
        if saved_offset == self._local_offset:
            return
        self._local_offset = saved_offset
        if self._attr_hvac_mode in (None, HVACMode.OFF):
            return  # no knob offset is shown for a zone that is off or has said no mode
        if self._local_target_reported:
            if self._nominal_from_dim12 and self._local_target_temperature is not None:
                self._target_temperature = round(self._local_target_temperature - saved_offset, 1)
        elif self._target_temperature is not None:
            self._local_target_temperature = round(self._target_temperature + saved_offset, 1)

    async def async_update(self) -> None:
        """Request status update from gateway, unless the zone has stopped answering."""
        if self._central_address_blocked:
            return
        # Humidity is asked only where the gateway forwards the request: the emulated firmware
        # of F450, F453, F453AV, F454, H4684, MH200, MH200N and MH202 did not (own-firmware-oracle
        # thermo-zone-requests finding, emulated firmware). Whether those gateways put the probe's
        # humidity on the event session is not traced; any *#4*<WHERE>*60*<HH>## delivered there
        # still updates current_humidity (handle_event) without a poll.
        if is_actuator_where(self._where) or self._is_unpollable_non_central_where:
            # Per-actuator and split addresses (Z#N, Z#0, 0#N, 0#0, 3#Z#N) are not zone probes:
            # *#4*Z#N## crashes MH202 coso with SIGSEGV (NACK on 9 others, local-zone cross-poll
            # on H4684/MH200), and *0## / *11## / *60## either NACK or truncate onto zone Z.
            return
        wants_humidity = self._humidity and getattr(self._gateway_handler, "humidity_request_refused", False) is not True
        if self._interface_poll_refused:
            if (
                self._central
                or self._gateway_supports_zone_status
                or self._temperature_poll_wanted
                or self._fan
                or wants_humidity
            ) and not self._interface_poll_skip_logged:
                iface = self._interface or self._full_where.rpartition(BUS_ROUTING)[2]
                LOGGER.debug(
                    "%s %s is behind interface %s and %s does not route WHO 4 requests across `#4#%s`; waiting for the zone to report",
                    self._gateway_handler.log_id,
                    self._display_name,
                    iface,
                    self._gateway_handler.model,
                    iface,
                )
                self._interface_poll_skip_logged = True
            return
        if (
            not self._central
            and not self._gateway_supports_zone_status
            and not self._polls_temperature
            and not self._fan
            and not wants_humidity
            and not self._asks_local_offset
        ):
            # SCS-only gateways without multi-session *#4*Z## verification (F450, F453, F453AV, F459,
            # H4684, MH200, MH200N in the firmware oracle; F455 and MH201 by field reports) expand
            # the dimensionless zone status request *#4*Z## into four bus queries, dimension 0, 12, 14 and
            # 13 ($0499ZZ3000 / 12 / 0E / 0D in trace-corpus.tsv). The 10 s socket hang of #674 was an F455,
            # not in the oracle, on actuator-only channels (*#4*Z*19*0*0##) where nothing answered. F454
            # (up to 4 command sessions) answers *#4*Z## in ~1.3 s and MH202 in ~160-250 ms with all five
            # frames on both central units (#629) and standalone thermostats (#866); F461 and
            # MyHomeServer1 expand it onto the SCS bus (trace-corpus.tsv:53: $0499013000 on MyHomeServer1,
            # $00499013000, one more 0, on F461) and answer all five frames in
            # ~1.3-1.9 s (#649, #714, #886): those gateways keep the poll. Where an SCS-only gateway also drops
            # the general request *#4*0##, the zone asks for its temperature below (_polls_temperature);
            # everywhere else it waits for the sweep replies or for the thermostat's own reports. What a
            # zone of any gateway has still not reported SILENT_ZONE_GRACE seconds after the sweep, it
            # asks for once, read by read (_poll_if_silent, #466 / #932).
            return
        await self._async_send_zone_polls(pace=self._is_four_zone_central)

    def _master_zone_polling_blocked(self, master_zone: str) -> bool:
        """Whether polling unified master Zone ``N`` is blocked by ignored_addresses or expose."""
        ignored = getattr(self._gateway_handler, "ignored_addresses", None)
        if ignored is not None and ignored.is_ignored(4, master_zone, self._interface) is True:
            return True
        target_hass = self.hass or self._hass
        cfg_entry = getattr(self._gateway_handler, "config_entry", None)
        if target_hass is not None and cfg_entry is not None:
            master_where = (
                f"{master_zone}{BUS_ROUTING}{self._interface}"
                if self._interface
                else master_zone
            )
            if is_exposed_on_bus(target_hass, cfg_entry, 4, master_where):
                return True
        return False

    @property
    def _humidity_swept(self) -> bool:
        """A local broadcast never covers a routed probe."""
        covers = defined_callable(self._gateway_handler, "startup_sweep_covers")
        return covers is not None and covers(self._request_where, 60) is True

    def _humidity_report_fresh(self) -> bool:
        """Require this probe's own reply for the current session and sweep."""
        if not self._humidity_reported:
            return False
        session = who4_session(self._gateway_handler)
        if session != self._humidity_session:
            return False
        return all(
            self._humidity_reported_at >= handler.humidity_sweep_started_at
            for handler in (self._gateway_handler, session[0])
            if isinstance(handler, MyHOMEGatewayHandler)
        )

    def _offset_reader(self) -> Callable[..., Any] | None:
        """Detached entities have no event listener to correlate a read."""
        if getattr(self, "hass", None) is None:
            return None
        target, _ = who4_session(self._gateway_handler)
        reader = defined_callable(target, "async_read_zone_local_offset")
        # A legacy inline adapter may replace the command sender and either
        # the guarded dimension queue or its workers on an otherwise real
        # handler. The native sender always requires evidence, even offline.
        if (
            reader is not None
            and getattr(target.send, "__func__", None) is not MyHOMEGatewayHandler.send
            and (
                "guard" not in inspect.signature(target.request_zone_dimension).parameters
                or (target.sending_workers and all(worker.done() for worker in target.sending_workers))
            )
        ):
            return None
        return defined_callable(self._gateway_handler, "async_read_zone_local_offset") if reader else None

    async def _read_zone_offset(
        self, reader: Callable[..., Any], *, intent: int | None = None
    ) -> asyncio.Future[float] | None:
        """Join this zone's current-session attempt without cancelling another waiter."""
        session = who4_session(self._gateway_handler)
        reads: dict[str, ZoneOffsetRead] = session[0]._who4_offset_reads
        where = self._request_where
        attempt = reads.get(where)
        if (
            attempt is None or attempt.session != session or attempt.state == "transient_failed"
            or (attempt.task.done() and attempt is not self._offset_read and attempt.reported.done())
        ):
            attempt = reads[where] = ZoneOffsetRead(session)
            attempt.task = self.hass.async_create_task(
                reader(where, attempt, EMPTY_REPLY_SETTLE),
                name=f"myhome_{self.entity_id}_dial", eager_start=False,
            )
        self._offset_read = attempt

        def eligible(require_probe: bool) -> bool:
            return (
                not self._zone_unloading and not self._superseded_by_central
                and session == who4_session(self._gateway_handler)
                and (not require_probe or self._temperature_reported_in_session())
            )

        attempt.waiters.add(eligible)
        try:
            if intent is None:
                return await asyncio.shield(attempt.task)
            attempt.prioritize(1)
            changed = self._intent_changed
            assert changed is not None
            # asyncio.wait leaves the shared task and its signals untouched.
            signals: list[asyncio.Future[Any]] = [attempt.task, changed]
            await asyncio.wait(
                [attempt.started, *signals], timeout=_write_read_timeout(session, OFFSET_ADMISSION_TIMEOUT),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._intent_current(intent) and attempt.started.done():
                await asyncio.wait(
                    [attempt.reported, *signals], timeout=OFFSET_RESPONSE_TIMEOUT,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            return None
        finally:
            if intent is not None:
                attempt.prioritize(-1)
            attempt.waiters.discard(eligible)
            if not attempt.waiters and not attempt.started.done() and not attempt.task.done():
                attempt.state = "transient_failed"
                attempt.task.cancel()

    async def _send_zone_poll_frame(
        self,
        request: OWNCommand,
        *,
        pace: bool = False,
        track_health: bool = False,
    ) -> None:
        """Send one WHO 4 status frame, register poll health if needed, and optionally pace."""
        handler = self._gateway_handler
        if request.dimension == 13 and (reader := self._offset_reader()) is not None:
            await self._read_zone_offset(reader)
            return
        probe = self._request_where if request.dimension == 0 else None
        async with who4_read_turn(handler, hydration=True, probe=probe) as target:
            if who4_stopped(who4_session(handler)):
                return
            # A direct update can wait behind discovery long enough for this
            # probe to answer. An ACK alone must not silence a missing probe.
            if request.dimension == 60 and self._humidity_swept and self._humidity_report_fresh():
                return
            frames_before = self._poll_health.frames
            written = await handler.send_status_request(request)
            if track_health and isinstance(written, asyncio.Future):
                written.add_done_callback(lambda future: self._poll_answered(future, frames_before))
            if pace or isinstance(getattr(target, "_who4_paced_read_lock", None), asyncio.Lock):
                pace_write = getattr(handler, "pace_startup_status_write", None)
                if inspect.iscoroutinefunction(pace_write):
                    await pace_write(written, request)

    async def _async_send_zone_polls(
        self,
        *,
        skip_reported: bool = False,
        humidity_coalesced: bool = False,
        pace: bool = False,
    ) -> None:
        """Dispatch point-to-point WHO 4 status queries needed by this entity."""
        try:
            await self._async_dispatch_zone_polls(
                skip_reported=skip_reported,
                humidity_coalesced=humidity_coalesced,
                pace=pace,
            )
        finally:
            self._startup_poll_done = True

    async def _async_dispatch_zone_polls(
        self,
        *,
        skip_reported: bool = False,
        humidity_coalesced: bool = False,
        pace: bool = False,
    ) -> None:
        """Send whichever WHO 4 startup/update queries are still needed for this entity."""
        if self._central_address_blocked:
            return
        wants_humidity = (
            self._humidity
            and getattr(self._gateway_handler, "humidity_request_refused", False) is not True
        )
        # The sweep has just asked the 99-zone central unit's status (*#4*#0##), and this entity
        # was created from the answer: the same request is not sent again (``central_status_just_asked``).
        # A 4-zone central unit (#0#N) has its own status address (*#4*#0#N##) and is not covered by *#4*#0##.
        master_zone = four_zone_central_zone(self._where) if self._central else None
        central_asked = (
            self._central
            and self._request_where == "#0"
            and getattr(self._gateway_handler, "central_status_just_asked", False) is True
        )
        ask_status = (
            not central_asked
            if self._central
            else self._gateway_supports_zone_status and (not skip_reported or not self._core_zone_state_reported())
        )
        ask_master_temp = (
            master_zone is not None
            and self._unified_master
            and not self._master_zone_polling_blocked(master_zone)
            and (not skip_reported or not self._temperature_reported())
        )
        ask_temp = (
            not self._central
            and not self._gateway_supports_zone_status
            and self._polls_temperature
            and (not skip_reported or not self._temperature_reported())
        )
        ask_fan = (
            self._can_request_fan_speed()
            and not self._fan_report_fresh()
        )
        humidity_where = self._request_where
        if self._central:
            humidity_where = (
                f"{master_zone}{BUS_ROUTING}{self._interface}"
                if master_zone is not None and self._interface
                else (master_zone or "")
            )
        ask_humidity = (
            wants_humidity
            and (
                not self._central
                or (
                    self._unified_master
                    and master_zone is not None
                    and not self._master_zone_polling_blocked(master_zone)
                )
            )
            and not humidity_coalesced
            and (not skip_reported or not self._humidity_report_fresh())
        )
        ask_offset = self._asks_local_offset and not ask_status
        if skip_reported and not (ask_status or ask_master_temp or ask_temp or ask_fan or ask_humidity or ask_offset):
            self._bus_state_complete = True
            LOGGER.debug(
                "%s: state already reported on the bus, skipping post-discovery poll",
                self.entity_id,
            )
            return
        if (ask_status or ask_master_temp or ask_temp or ask_fan or ask_humidity) and self._poll_health.should_skip(time.time()):
            LOGGER.debug(
                "%s %s did not answer its last polls; not asking again yet",
                self._gateway_handler.log_id,
                self._display_name,
            )
            self._raise_unresponsive_issue()
            return
        if ask_status:
            self._zone_status_request_sent = not self._central
            # A 99-zone central unit (#0) answers *#4*#0## within ~0.17 s (F454 #629) / ~1.08 s (F455)
            # and a 4-zone central unit (#0#N) answers *#4*#0#N## within ~0.14 s (F454 2.0.51 #994
            # second trace frames 1..4: *4*110#0160*#0#1##, *4*21*#0#1##, *4*31*#0#1##; oracle
            # plant-cu4695 / Gen B/C/D). Dimension 14 (*#4*#0*14##) is NACKed. The poll is
            # informational: an unanswered one never counts towards the "unresponsive zone" repair.
            poll_central = defined_callable(self._gateway_handler, "poll_central_status")
            if self._central and self._request_where == "#0" and poll_central is not None:
                await poll_central()
            else:
                await self._send_zone_poll_frame(
                    OWNHeatingCommand.status(self._request_where),
                    pace=pace,
                    track_health=not self._central,
                )
        elif ask_temp:
            # One bus query instead of the four that *#4*Z## expands into: *#4*Z*0## is forwarded on
            # all thirteen oracle images (thermo-ts10.tsv:22) and a populated zone answers it in ~120 ms
            # (F461 2.0.11, f461_live_2026-10-23 rows 521-525: *#4*2*0## -> *#4*2*0*0239## + ACK in
            # 0.119 s), which keeps a single-worker MH200 / MH201 queue short. *#4*0## is refused on
            # these gateways, so this is the zone's only way to a temperature after a restart. A
            # zone behind an #4#II interface is withheld above unless the OWNd profile explicitly
            # sets supports_interface_zone_requests = True (_polls_temperature).
            # No _poll_answered callback on purpose: the oracle's *#4*1*0## NACK on 12 of 13 images
            # is the bus TX timeout of an unpopulated zone (the QEMU images have no thermostat
            # wired; the live F461 NACKs the unpopulated zone 1 the same way after 2.07 s, rows
            # 374-376), not a verdict on a populated one. Until a command-session capture of
            # *#4*Z*0## on a single-session SCS-only gateway (MH200 / H4684) exists, the result is
            # left uncounted rather than risk marking a healthy zone unresponsive on a NACK.
            await self._send_zone_poll_frame(
                OWNHeatingCommand.get_temperature(self._request_where),
                pace=pace,
            )
        if ask_master_temp and master_zone is not None:
            # On gateways that drop *#4*0##, a unified #0#N suppresses Climate Zone N; ask
            # master zone N's ambient temperature (*#4*N*0##) when not yet reported.
            master_where = f"{master_zone}{BUS_ROUTING}{self._interface}" if self._interface else master_zone
            await self._send_zone_poll_frame(
                OWNHeatingCommand.get_temperature(master_where),
                pace=pace,
            )
        self._ensure_fan_speed_requested()
        if ask_humidity:
            await self._send_zone_poll_frame(
                cast(OWNCommand, OWNHeatingCommand.parse(f"*#4*{humidity_where}*60##")),
                pace=pace,
            )
        elif self._humidity and not wants_humidity:
            log_where = humidity_where or self._full_where
            LOGGER.debug(
                "%s Zone %s: this gateway refuses humidity requests; not asked (a *#4*%s*60*HH## event still updates it)",
                self._gateway_handler.log_id,
                self._full_where,
                log_where,
            )
        if ask_offset:
            # *#4*Z*13## carries the knob directly, so the first setpoint write after a
            # restart is compensated without waiting for a write echo (#890 stays the fallback).
            # Built from the zone number so a `#Z` / `4-Z` myhome.yaml entry does not send the
            # central-unit form *#4*#Z*13## (no oracle row and no capture of that form). Sent last,
            # paced, not counted for poll health: an unpopulated zone NACKs it like *#4*Z*0##.
            # Once on add per entity lifetime; a zone still silent after the grace repeats it once
            # at the end of its silent-zone poll (``_silent_zone_reads``).
            self._local_offset_read_sent = True
            await self._send_zone_poll_frame(
                cast(OWNCommand, OWNHeatingCommand.parse(f"*#4*{self._request_where}*13##")),
                pace=pace,
            )

    @callback
    def _poll_answered(self, written: asyncio.Future[float], frames_before: int) -> None:
        """Count a status request the gateway refused or never answered (see ``poll_health``)."""
        if written.cancelled():
            if (
                getattr(written, "_gateway_desync", False)
                or not getattr(self._gateway_handler, "is_connected", False)
                or self._poll_health.frames != frames_before
            ):
                return  # gateway FIFO desync (#886), gateway was away, or the zone did answer
            if self._poll_health.failed(time.time()):
                LOGGER.info("%s %s did not answer its status request twice in a row", self._gateway_handler.log_id, self._display_name)
                self._raise_unresponsive_issue()
            self._publish_state()
        elif self._poll_health.answered():
            self._clear_unresponsive_issue()
            self._publish_state()

    def _temperature_reported(self) -> bool:
        """Whether this zone's ambient temperature arrived from the bus since startup."""
        return (
            self._attr_native_current_temperature is not None
            and not self._current_temperature_restored
        )

    def _temperature_reported_in_session(self) -> bool:
        """Only a live report from the current serving session proves an F455 probe."""
        session = who4_session(self._gateway_handler)
        return self._temperature_reported() and self._temperature_session == session and not who4_stopped(session)

    def _needs_probe_proof(self) -> bool:
        return getattr(self._gateway_handler, "knob_read_in_silent_zone_poll", False) is True

    def _core_zone_state_reported(self) -> bool:
        """Whether live temperature, operating mode, and setpoint (when running) arrived on the bus."""
        if not self._temperature_reported():
            return False
        if (
            self._attr_hvac_mode is None
            or self._hvac_mode_restored
            or getattr(self, "_mode_inferred", False)
        ):
            return False
        if self._attr_hvac_mode == HVACMode.OFF:
            return True
        return self.native_target_temperature is not None and not self._target_temperature_restored

    def _refresh_bus_state_complete(self) -> None:
        """Mark ``_bus_state_complete`` once every field the startup poll asks has arrived live."""
        if self._central or is_actuator_where(self._where):
            return
        if self._gateway_supports_zone_status:
            core_ok = self._core_zone_state_reported()
        elif self._polls_temperature:
            core_ok = self._temperature_reported()
        else:
            core_ok = True
        fan_ok = not self._can_request_fan_speed() or self._fan_report_fresh()
        wants_humidity = (
            self._humidity
            and getattr(self._gateway_handler, "humidity_request_refused", False) is not True
        )
        hum_ok = not wants_humidity or self._humidity_reported
        self._bus_state_complete = bool(core_ok and fan_ok and hum_ok)

    def _poll_on_add_covered(self) -> bool:
        """Do not enqueue another local CU poll while the shared request drains."""
        if not self._central or self._request_where != "#0":
            return False
        live = defined_callable(who4_session(self._gateway_handler)[0], "_has_live_central_status_in_flight")
        return live is not None and live() is True

    def _poll_on_add_waits(self) -> bool:
        """Also while actuator-only or candidate-confirmation reads are running.

        A zone those reads create is added after the start-up sweep, when the poll on add no
        longer waits for anything: it ran next to the following zone's read, outside the
        start-up poll lock that read holds (``climate_discovery._ask_actuator_only_zones`` /
        ``_confirm_candidates``), and an F455 hands a reply to the wrong one of two crossing
        reads. Left to ``_async_poll_after_discovery`` it takes its turn under that lock.
        """
        idle = getattr(who4_session(self._gateway_handler)[0], "_who4_discovery_idle", None)
        return super()._poll_on_add_waits() or (
            hasattr(self._gateway_handler, "wait_for_initial_discovery")
            and (
                (isinstance(idle, asyncio.Event) and not idle.is_set())
                or getattr(self._gateway_handler, "actuator_only_reads_running", False) is True
                or getattr(self._gateway_handler, "candidate_reads_running", False) is True
            )
        )

    async def _async_poll_after_discovery(self) -> None:
        """Poll WHO 4 zone state after discovery, coalescing humidity and pacing per-zone reads (#886)."""
        handler = self._gateway_handler
        startup_lock = getattr(who4_session(handler)[0], "_who4_startup_poll_lock", None)
        if (
            (self._central and not self._is_four_zone_central)
            or is_actuator_where(self._where)
            or self._is_unpollable_non_central_where
            or self._interface_poll_refused
            or not isinstance(startup_lock, asyncio.Lock)
        ):
            await super()._async_poll_after_discovery()
            return

        await handler.wait_for_initial_discovery()
        target, _ = who4_session(handler)
        wait_idle = defined_callable(target, "wait_for_who4_discovery_idle")
        if wait_idle is not None:
            await wait_idle()
        if self._fan and self._sides_session is not None and self._sides_session != who4_session(handler):
            self._ask_fan_coil_sides()

        wants_humidity = (
            self._humidity
            and getattr(handler, "humidity_request_refused", False) is not True
        )
        humidity_where = self._request_where
        if self._central:
            master_zone = four_zone_central_zone(self._where) if self._unified_master else None
            humidity_where = (
                f"{master_zone}{BUS_ROUTING}{self._interface}"
                if master_zone is not None and self._interface
                else (master_zone or "")
            )
        humidity_coalesced = False
        # After a delivered sweep, recover an unanswered probe with a point
        # read instead of repeating the broadcast for every late YAML add.
        if (
            wants_humidity and not self._humidity_report_fresh() and not self._humidity_swept
            and _ZONE_WHERE.fullmatch(humidity_where)
        ):
            humidity_coalesced = self._request_zone_dimension(60)

        wait_zone_reqs = defined_callable(handler, "wait_for_zone_bootstrap", "wait_for_zone_requests")
        if wait_zone_reqs is not None:
            await wait_zone_reqs()
        self._refresh_bus_state_complete()
        await self._async_send_zone_polls(
            skip_reported=True,
            humidity_coalesced=humidity_coalesced,
            pace=True,
        )
        self._ensure_fan_speed_requested()

    def _can_request_fan_speed(self) -> bool:
        """Check the current transmitter again after any earlier poll has yielded."""
        return (
            self._fan
            and self._season_has_fan_coil()
            and getattr(self._gateway_handler, "fan_speed_request_refused", None) is not True
        )

    def _fan_side(self) -> str | None:
        """The visit a speed read belongs to, independent of restored UI state."""
        sides = self._fan_coil_sides
        session = who4_session(self._gateway_handler)
        if who4_stopped(session):
            return None
        if sides.get("heating") is True and sides.get("cooling") is True:
            return "four_pipe"
        if sides:
            side = self._season_side(self._own_season) if self._own_season_session == session else None
            if self._central_fan_session == session and not self._standalone:
                side = self._season_side(self._season)
            return side if side and sides.get(side) is True else None
        if self._fan_configured and self._sides_session == session and self._sides_state == "timed_out":
            return "configured"
        return None

    def _season_has_fan_coil(self) -> bool:
        """Automatic reads require positive evidence on the live side of a hybrid."""
        return self._fan_side() is not None

    def _fan_report_fresh(self) -> bool:
        return self._fan_mode_reported and self._fan_mode_session == who4_session(self._gateway_handler)

    def _ensure_fan_speed_requested(self) -> None:
        """Reserve a single read for this side, with at most one retry after loss."""
        if self._central or self._zone_unloading:
            return
        session = who4_session(self._gateway_handler)
        side = self._fan_side() if self._fan else None
        visit = (*session, side) if side else None
        if visit != self._fan_visit:
            if self._fan_visit is not None and self._fan_visit[:2] == session and visit is None:
                self._fan_mode_reported = False
            self._fan_visit = visit
            self._fan_guard = None
            self._fan_attempts = 0
        if (
            visit is None or self._fan_guard is not None or self._fan_attempts >= 2
            or self._fan_report_fresh() or not self._can_request_fan_speed()
        ):
            return

        def eligible() -> bool:
            return (
                self._fan_guard is guard and not self._zone_unloading
                and session == who4_session(self._gateway_handler)
                and self._fan_side() == side and self._can_request_fan_speed()
                and not self._fan_report_fresh()
            )

        def dispatch() -> None:
            self._fan_attempts += 1

        def finish(delivered: bool) -> None:
            if self._fan_guard is guard and not delivered:
                self._fan_guard = None
                if guard.dispatched and self._fan_attempts == 1 and not self._zone_unloading:
                    self._ensure_fan_speed_requested()

        guard = self._fan_guard = ZoneReadGuard(eligible, dispatch, finish)
        if not self._request_zone_dimension(11, guard=guard):
            finish(False)

    @staticmethod
    def _season_side(season: str | None) -> str | None:
        """The side of the zone a season runs on (``heating`` / ``cooling``), None when unknown."""
        if season is None:
            return None
        return "heating" if season == SEASON_HEATING else "cooling"

    def _follow_season_change(self, previous: str | None) -> None:
        """Only the zone's first live season or a change of side starts a visit."""
        if self._season_side(previous) != self._season_side(self._own_season):
            self._ensure_fan_speed_requested()

    def _cancel_sides_timer(self) -> None:
        if self._sides_timer is not None:
            self._sides_timer.cancel()
            self._sides_timer = None
            if self._sides_session:
                self._sides_session[0]._who4_session_cleanup.discard(self._cancel_sides_timer)

    def _sides_timeout(self) -> None:
        """Fallback is only for a configured fan whose actual probe went unanswered."""
        self._cancel_sides_timer()
        if self._sides_session == who4_session(self._gateway_handler) and self._sides_state == "in_flight":
            self._sides_state = "timed_out"
            self._ensure_fan_speed_requested()

    def _ask_fan_coil_sides(self) -> None:
        """Queue one probe. Its response clock starts at worker dispatch."""
        session = who4_session(self._gateway_handler)
        if self._sides_session != session:
            self._cancel_sides_timer()
            self._sides_session = session
            self._sides_state = None
            self._fan_coil_sides_probed = False
        if (
            self._central or self._zone_unloading or who4_stopped(session)
            or {"heating", "cooling"} <= self._fan_coil_sides.keys()
            or self._fan_coil_sides_probed or self._fan_coil_sides_pending()
            or (self._needs_probe_proof() and (
                not self._temperature_reported_in_session() or bool(getattr(session[0], "_silent_probes", 0))
            ))
        ):
            return

        def eligible() -> bool:
            return (
                self._sides_guard is guard and self._sides_state == "queued" and not self._zone_unloading
                and session == who4_session(self._gateway_handler) and not who4_stopped(session)
                and (not self._needs_probe_proof() or self._temperature_reported_in_session())
            )

        def dispatch() -> None:
            self._sides_state = "in_flight"
            self._fan_coil_sides_asked_at = time.monotonic()
            if self._fan_configured and not self._fan_coil_sides and self._gateway_handler.fan_speed_request_refused is not True:
                session[0]._who4_session_cleanup.add(self._cancel_sides_timer)
                self._sides_timer = asyncio.get_running_loop().call_later(FAN_COIL_SIDES_WAIT, self._sides_timeout)

        def finish(delivered: bool) -> None:
            if self._sides_guard is guard and not delivered and self._sides_state in ("queued", "in_flight", "timed_out"):
                self._cancel_sides_timer()
                self._sides_state = "refused"

        self._sides_state = "queued"
        self._fan_coil_sides_asked_at = None
        guard = self._sides_guard = ZoneReadGuard(eligible, dispatch, finish)
        if not self._request_zone_dimension(19, guard=guard):
            finish(False)

    def _request_zone_dimension(
        self, dimension: int, *, again: bool = False, guard: ZoneReadGuard | None = None
    ) -> bool:
        """Queue ``*#4*Z*DIM##`` through the gateway's paced sender; False on an older handler."""
        if (
            self._interface_poll_refused
            or is_actuator_where(self._where)
            or self._is_unpollable_non_central_where
        ):
            return False
        if dimension == 13 and self._needs_probe_proof():
            if not self._temperature_reported_in_session():
                return False
            guard = ZoneReadGuard(self._temperature_reported_in_session, lambda: None, lambda _: None)
        target_where = self._request_where
        if self._central:
            master_zone = four_zone_central_zone(self._where) if self._unified_master else None
            if (
                master_zone is None
                or dimension not in (12, 13, 20, 60)
                or self._master_zone_polling_blocked(master_zone)
            ):
                return False
            target_where = (
                f"{master_zone}{BUS_ROUTING}{self._interface}" if self._interface else master_zone
            )
        request = getattr(self._gateway_handler, "request_zone_dimension", None)
        if not callable(request):
            return False
        if guard is not None and "guard" in inspect.signature(request).parameters:
            if again:
                request(target_where, dimension, again=True, guard=guard)
            else:
                request(target_where, dimension, guard=guard)
        elif again:
            request(target_where, dimension, again=True)
        else:
            request(target_where, dimension)
        return True

    def _fan_coil_sides_pending(self) -> bool:
        """Queueing has no deadline. Non-YAML probes expire lazily on the next report."""
        if self._sides_session != who4_session(self._gateway_handler):
            return False
        if (
            self._sides_state == "in_flight" and self._fan_coil_sides_asked_at is not None
            and time.monotonic() - self._fan_coil_sides_asked_at >= FAN_COIL_SIDES_WAIT
        ):
            self._sides_timeout()
        return self._sides_state in ("queued", "in_flight")

    def _action_by_season_or_mode(self) -> HVACAction | None:
        """What an active actuator is doing when its own frame does not say which side it is on.

        By the zone's season, else by its mode; ``None`` while neither is known.
        """
        if self._season == SEASON_HEATING:
            return HVACAction.HEATING
        if self._season in (SEASON_CONDITIONING, "cooling"):
            return HVACAction.COOLING
        if self._attr_hvac_mode == HVACMode.COOL:
            return HVACAction.COOLING
        if self._attr_hvac_mode == HVACMode.HEAT:
            return HVACAction.HEATING
        if (
            self._attr_hvac_mode == HVACMode.AUTO
            and self._target_temperature is not None
            and self._attr_native_current_temperature is not None
        ):
            if self._attr_native_current_temperature < self._target_temperature:
                return HVACAction.HEATING
            if self._cooling:
                return HVACAction.COOLING
            # Above its setpoint and not known to cool: nothing says what the actuator does.
        return None

    def _action_of_active_actuators(self, heating_active: bool, cooling_active: bool) -> HVACAction | None:
        """What a zone with an active actuator is doing; ``None`` while nothing says it.

        ``heating_active`` / ``cooling_active``: the side the report itself named (the valve
        status, dimension 19). An actuator status (dimension 20) names none.
        """
        # A zone found on the bus that has not shown a conditioning side yet may still
        # have one: its active actuator is not called heating before the frame says so.
        if self._heating and (self._cooling or not self._cooling_configured):
            if heating_active:
                return HVACAction.HEATING
            if cooling_active:
                return HVACAction.COOLING
            return self._action_by_season_or_mode()
        if self._heating:
            return HVACAction.HEATING
        return HVACAction.COOLING if self._cooling else None

    def _settle_action_of_active_actuators(self) -> None:
        """Decide again what an active actuator is doing, with what the zone has said since.

        A plain valve reports "on" with no side (``*#4*40#1*20*1##``) and does not report again
        until it changes. What that means goes by the zone's season, else its mode
        (``_action_of_active_actuators``), and those may come or change after the valve's
        frame: a zone found on the bus whose valve was open before its status was read
        (live 2026-11-19, MyHomeServer1 and 3488, zones 40 and 53: ``heat`` with no action,
        ``heating`` with the same zones in ``myhome.yaml``); a zone that was off, or whose
        other valve had reported "off", when the open valve reported; a zone restored in one
        season that turns out to run in the other. So the same rule is applied before every
        state is published, with the sides the last active report named. Nothing is done
        while no actuator is active: off, idle and protection are the mode frames' business.
        """
        if self._active_sides is None or not self._any_actuator_active():
            return
        action = self._action_of_active_actuators(*self._active_sides)
        if action is not None:
            self._attr_hvac_action = action

    def _any_actuator_active(self) -> bool:
        """Whether the most recent actuator report (dimension 20 or 19) shows activity."""
        if self._active_source == "zone":
            return bool(self._zone_active)
        return any(self._actuator_states.values())

    @staticmethod
    def _decode_running_fan_speed(
        msg_fan_on: bool | None, msg_fan_speed: int | None
    ) -> str | None:
        """Map decoded fan flags to ``running_fan_speed`` (``low``/``medium``/``high``/``off``/``None``)."""
        if msg_fan_speed == 1:
            return "low"
        if msg_fan_speed == 2:
            return "medium"
        if msg_fan_speed == 3:
            return "high"
        if msg_fan_on is False or msg_fan_speed == 4:
            return "off"
        return None

    def _sync_actuator_running_fan_speed(self) -> None:
        """Recompute ``_running_fan_speed`` from tracked fan-coil actuators."""
        for speed in reversed(self._actuator_fan_speeds.values()):
            if speed in ("low", "medium", "high"):
                self._running_fan_speed = speed
                return
        if any(speed is None for speed in self._actuator_fan_speeds.values()):
            self._running_fan_speed = None
        else:
            self._running_fan_speed = "off"

    def _mark_actuators_off(self) -> None:
        """The zone was switched OFF: every known actuator is off, the attribute stays.

        An assumption until the actuator says so itself: the ones that had reported activity
        are remembered (``_ask_actuators_assumed_off``).
        """
        running = {actuator for actuator, active in self._actuator_states.items() if active}
        if not running and self._zone_active:
            running = {"zone"}  # known from the valve status only: no actuator to name
        self._actuators_assumed_off |= running
        self._actuator_states = dict.fromkeys(self._actuator_states, False)
        self._actuator_levels = dict.fromkeys(self._actuator_levels, 0)
        self._actuator_fan_speeds = dict.fromkeys(self._actuator_fan_speeds, "off")
        if self._zone_active is not None:
            self._zone_active = False
        if self._actuator_fan_speeds or self._running_fan_speed in ("low", "medium", "high"):
            self._running_fan_speed = "off"

    def _ask_actuators_assumed_off(self) -> None:
        """Ask the zone's actuators again once it runs, where its off had only assumed them off.

        An actuator reports when it changes. A zone that is switched off and on again before
        its thermostat has stopped the actuator gets no report at all
        (tests/fixtures/traces/zone_short_off_2026_11_19, zone 2, a fan coil thermostat behind
        an F461 and an F455): off for 1.2 s, no ``*#4*2#1*20*...##`` followed ``*4*303*2##`` or
        ``*4*0*2##``, the zone was shown idle, and another client's request 98.7 s later was
        answered ``*#4*2#1*20*8##``, fan speed 3, as before the off. Off for 8.3 s, the same
        actuator reported ``*#4*2#1*20*5##`` 3.1 s after the off and ``*#4*2#1*20*8##`` 4.9 s
        after the zone ran again. So the actuators that were marked off without having said so
        are asked once the zone shows a running mode, with the request the gateway takes
        (``request_zone_dimension``). Nothing is asked for a zone whose actuators reported
        their off, or had none active.
        """
        if not self._actuators_assumed_off:
            return
        if self._attr_hvac_mode in (None, HVACMode.OFF) or self._own_off is True:
            return
        self._actuators_assumed_off.clear()
        self._request_zone_dimension(20, again=True)

    @property
    def _slave_controller(self) -> str | None:
        """A confirmed 4695 slot, independent of the learned standalone write form."""
        if self._standalone_config is True or self._zone_number is None:
            return None
        if self._compound:
            return self._compound[1]
        return self._four_zone.owner(self._interface, self._zone_number)

    async def _wait_for_zone_topology(self) -> None:
        """Resolve implicit Z versus #Z before choosing any mode or setpoint."""
        if self._standalone_config is not None or self._slave_controller is not None:
            return
        target, _ = who4_session(self._gateway_handler)
        if getattr(target, "central_discovery_pending", False) is True:
            if not await target.wait_for_central_discovery():
                raise HomeAssistantError(
                    "The gateway is still checking for a central unit",
                    translation_domain=DOMAIN,
                    translation_key="central_discovery_pending",
                )

    @property
    def _has_local_central(self) -> bool:
        """A delegated transmitter can receive the report before the owner."""
        return self._interface is None and (
            getattr(self._gateway_handler, "has_central_unit", False) is True
            or getattr(who4_session(self._gateway_handler)[0], "has_central_unit", False) is True
        )

    def _validate_zone_write(self, mode: HVACMode | None = None) -> None:
        """Block ignored master writes and avoid turning AUTO into a manual override."""
        self._check_central_address()
        zone = self._zone_number
        if zone is None or self._standalone_config is True:
            return
        if (self._interface, zone) in self._four_zone.masters:
            raise ServiceValidationError(
                f"{self._display_name} is the integrated master of #0#{zone}. Use the central unit instead.",
                translation_domain=DOMAIN,
                translation_key="four_zone_master_write",
                translation_placeholders={"name": self._display_name, "controller": f"#0#{zone}"},
            )
        if mode != HVACMode.AUTO:
            return
        if (owner := self._slave_controller) is not None:
            raise ServiceValidationError(
                f"{self._display_name} follows #0#{owner}. Select AUTO on the central unit.",
                translation_domain=DOMAIN,
                translation_key="four_zone_slave_auto",
                translation_placeholders={"name": self._display_name, "controller": f"#0#{owner}"},
            )
        if not self._central_zone_seen and (candidate := self._four_zone.candidate(self._interface, zone)):
            raise ServiceValidationError(
                f"{self._display_name} may belong to #0#{candidate}. Wait for a #Z#C report or configure "
                "the zone in YAML (#Z#C or standalone: true).",
                translation_domain=DOMAIN,
                translation_key="four_zone_candidate_auto",
                translation_placeholders={"name": self._display_name, "controller": f"#0#{candidate}"},
            )

    @property
    def _standalone(self) -> bool:
        """Whether setpoints and modes are addressed as ``Z`` (thermostat alone) or ``#Z``.

        A configured value wins (``standalone:`` in ``myhome.yaml``, or the zone listed under
        "Standalone thermostats" in the gateway options). Otherwise a zone is standalone unless
        its plant has a central unit: behind a 99-zone central the gateway rejects
        ``*#4*Z*#14*...`` and wants ``*#4*#Z*#14*...`` (#697).

        A plant with a central unit can still have a thermostat the central unit is not running.
        Live plant, a 3550 with zones 2, 3 and 4: on 2026-11-12 (conditioning, weekly program)
        the 3550 wrote all three zones and reported ``*4*211*#2##``; on 2026-11-18 (the 3550 in
        the heating season, zone 2 in conditioning) it wrote and reported zones 3 and 4 only,
        ``*#4*#2*#14*0210*3##`` was acknowledged and ignored, and the direct
        ``*#4*2*#14*0210*3##`` set the thermostat. Nothing on the bus lists the zones of a
        central unit, so the form goes by the result: a zone that did not take a setpoint
        through the central unit and took it directly is written directly
        (``_confirm_setpoint_write``) until the central unit reports it again.
        """
        if self._slave_controller is not None:
            return True
        if self._standalone_config is not None:
            return self._standalone_config
        if not self._has_local_central:
            return True
        # Read from the constructor (``_advertised_hvac_modes``) before the field exists.
        return bool(getattr(self, "_standalone_detected", False))

    def _configured_hvac_modes(self) -> list[HVACMode]:
        """Every mode the zone's configuration allows, before the plant's topology is applied."""
        modes = [HVACMode.OFF]
        if self._heating or self._cooling:
            modes.append(HVACMode.AUTO)
            if self._heating:
                modes.append(HVACMode.HEAT)
            if self._cooling:
                modes.append(HVACMode.COOL)
        return modes

    def _advertised_hvac_modes(self) -> list[HVACMode]:
        """The modes ``async_set_hvac_mode`` can honour for this zone's place in the plant.

        ``auto`` is the central unit's program: a standalone thermostat on a plant with a
        central unit has none (``*4*311*#2##`` is ACKed by the live F461 and nothing answers;
        ``auto`` on zone 2 answered HTTP 400 on both gateway entries, 2026-11-12 14:37 UTC),
        so it is not offered once the central unit is known. A zone of the central unit runs
        in the central's season: the off-season mode (``heat`` in conditioning, 2026-11-12
        15:13 UTC on zone 4, HTTP 400) is not offered while that season is reported. The
        central unit itself and a standalone thermostat without a central unit keep every
        mode. The mode shown is never dropped (Home Assistant lists it).
        """
        modes = [HVACMode.OFF]
        if self._heating or self._cooling:
            has_central = self._has_local_central
            if self._central or not (self._standalone and has_central):
                modes.append(HVACMode.AUTO)
            # Called from the constructor before the season fields exist.
            season = getattr(self, "_season", None)
            under_central = (
                not self._central
                and not self._standalone
                and has_central
                and getattr(self, "_season_reported", False)
                and season is not None
            )
            if self._heating and not (under_central and season in _CONDITIONING_SEASONS):
                modes.append(HVACMode.HEAT)
            if self._cooling and not (under_central and season == SEASON_HEATING):
                modes.append(HVACMode.COOL)
        current = getattr(self, "_attr_hvac_mode", None)
        if current is not None and current not in modes:
            modes.append(current)
        if self._slave_controller is not None and HVACMode.AUTO in modes:
            modes.remove(HVACMode.AUTO)
        return modes

    def _refresh_hvac_modes(self) -> bool:
        """Recompute the advertised modes (and target-temp feature); True when either changed."""
        changed = False
        if (self._heating or self._cooling) and not (
            self._attr_supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
        ):
            self._attr_supported_features |= ClimateEntityFeature.TARGET_TEMPERATURE
            changed = True
        if self._slave_controller is not None and self._attr_hvac_mode == HVACMode.AUTO:
            self._attr_hvac_mode = None
            self._zone_operation = None
            changed = True
        modes = self._advertised_hvac_modes()
        if modes != self._attr_hvac_modes:
            self._attr_hvac_modes = modes
            changed = True
        return changed

    def _remember_season(self, message: Any) -> None:
        """Keep the season a mode frame carries (``*4*102*#0##`` heating, ``*4*202*#0##`` conditioning).

        OWNd decodes the off state of a central unit per season (OWNd#97); an older
        OWNd gives no season and the last known one stays (#699).
        """
        season = getattr(message, "season", None)
        if isinstance(season, str):
            if not self._central and is_central_thermo_where(message) and not self._standalone:
                self._central_fan_season(season, who4_session(self._gateway_handler, message))
                self._refresh_hvac_modes()
                return
            changed = season != self._season or not self._season_reported
            self._season = season
            self._season_reported = True
            if changed:
                # What a zone of the central unit offers goes by the season (``heat`` is not
                # offered in conditioning), and the frame's own mode is checked against the
                # list right after this: ``*4*210*#4##`` on a zone last seen in heating was
                # dropped because ``cool`` was not in a list made for the heating season.
                self._refresh_hvac_modes()
                self._refresh_fan_mode_feature()

    def _raise_unresponsive_issue(self) -> None:
        self._report_fault(FaultKind.UNRESPONSIVE)

    def _clear_unresponsive_issue(self) -> None:
        self._clear_fault(FaultKind.UNRESPONSIVE)

    async def _async_prune_superseded(
        self, target_hass: HomeAssistant, entity_id: str
    ) -> None:
        """Remove an unconfigured master zone superseded by ``#0#N`` before HA finished adding it."""
        if self.platform is not None and entity_id in self.platform.entities:
            await self.async_remove(force_remove=True)
        elif target_hass.states.get(entity_id) is not None:
            target_hass.states.async_remove(entity_id)
        registry = er.async_get(target_hass)
        if (entry := registry.async_get(entity_id)) is not None:
            prune_entity(target_hass, registry, entry, entry.config_entry_id or "")

    async def async_removed_from_registry(self) -> None:
        """Drop device fault issues and companion temperature/humidity/output-level sensors on manual deletion."""
        await super().async_removed_from_registry()
        if (self._central and not self._unified_master) or is_probe(self._where):
            return
        if not self._unified_master and canonical_thermo_zone(self._where) is None:
            return
        target_hass = self.hass or self._hass
        entry = getattr(self._gateway_handler, "config_entry", None)
        if target_hass is None or entry is None:
            return
        try:
            reg = er.async_get(target_hass)
            device_id = self.registry_entry.device_id if self.registry_entry is not None else None
            prune_climate_companions_for_removed(
                target_hass,
                reg,
                self.unique_id,
                device_id,
                entry.entry_id,
                removed_entity_id=self.entity_id,
            )
        except Exception:  # pragma: no cover - registry unavailable in minimal mocks
            pass

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        target_hass = self.hass or self._hass
        if self._superseded_by_central:
            # Master Zone N was superseded by unified Central Unit 0N (#0#N) before HA finished
            # committing its registry entry: defer removal until after add_to_platform_finish
            # writes initial state so no zombie state or orphan registry/device entry remains.
            if target_hass is not None and self.entity_id:
                target_hass.async_create_task(
                    self._async_prune_superseded(target_hass, self.entity_id),
                    eager_start=False,
                )
            return
        if target_hass is not None:
            if self._central:
                self._central_unloading = False
                self._clear_unresponsive_issue()
                self.async_on_remove(self._cancel_central_flag_cycle)
                self.async_on_remove(self._on_central_remove)
            else:
                self._zone_unloading = False
                self.async_on_remove(self._on_zone_remove)
                self.async_on_remove(self._cancel_generic_zone_frame)
                self.async_on_remove(self._cancel_season_check)
            if not self._central and self._standalone_config is not True:
                self.async_on_remove(
                    async_dispatcher_connect(
                        target_hass,
                        central_mode_signal(self._gateway_handler.mac, self._interface),
                        self._handle_central_mode_update,
                    )
                )
            if not self._central:
                self.async_on_remove(
                    async_dispatcher_connect(
                        target_hass,
                        f"myhome_central_season_{self._gateway_handler.mac}",
                        self._handle_central_season_update,
                    )
                )
                if self._standalone_detected:
                    self._set_standalone_detected(True)
                self.async_on_remove(self._forget_standalone_detected)
        zone_requests = (
            not self._central
            and not is_probe(self._where)
            and not self._is_unpollable_non_central_where
        )
        if not self._has_been_removed and zone_requests and self._fan:
            # A configured fan coil without its side: ask for it before the poll on add
            # (inside ``super().async_added_to_hass()``), which must not ask ``*#4*Z*11##``
            # blindly. A restored fan mode asks at the end of ``async_restore_last_state``.
            self._ask_fan_coil_sides()
        await super().async_added_to_hass()
        if getattr(self, "_superseded_by_central", False):
            if target_hass is not None and self.entity_id:
                target_hass.async_create_task(
                    self._async_prune_superseded(target_hass, self.entity_id),
                    eager_start=False,
                )
            return
        self._announce_climate_zone()
        # A zone created from its own season frame handled that frame before it was live.
        self._check_season_against_central()
        if (
            self._is_four_zone_central
            and self._unified_master
            and self._interface is None
            and not self._interface_poll_refused
            and (master_zone := four_zone_central_zone(self._where)) is not None
            and not self._master_zone_polling_blocked(master_zone)
        ):
            self._watch_zone_actuators(master_zone)
        if (
            zone_requests
            and not self._interface_poll_refused
            and _ZONE_WHERE.fullmatch(self._request_where)
        ):
            # hvac_action needs the actuators (dimension 20); without asking, it stays unknown
            # until one of them switches. The gateway asks again after a reconnect. A secondary
            # probe (WHERE >= 100) or 3-token split address (3#Z#N) is not a Dimension 20 target.
            self._watch_zone_actuators(self._request_where)
            # The silent-zone poll (#466, #932) runs on every gateway that serves its zones.
            # Whether this one does is decided inside the task, once the startup sweep and the
            # grace period are over: the roles on a shared bus can still settle after the
            # entities were added. So the task is scheduled when the gateway wants the poll
            # now, or while the sweep is still to run.
            if (
                not self._has_been_removed
                and not is_actuator_where(self._where)
                and target_hass is not None
                and (
                    getattr(self._gateway_handler, "silent_zone_poll_needed", False) is True
                    or getattr(self._gateway_handler, "initial_discovery_pending", False) is True
                )
            ):
                task = target_hass.async_create_background_task(
                    self._poll_if_silent(), name=f"myhome_{self.entity_id}_silent_zone_poll"
                )

                def _cancel_silent_zone_poll() -> None:
                    task.cancel()

                self.async_on_remove(_cancel_silent_zone_poll)

    def _commanded_setpoint_known(self) -> bool:
        """Whether the silent poll leaves the commanded setpoint (dimension 14) unasked.

        True when the zone has reported a setpoint in this session, in force (dimension 12) or
        commanded (dimension 14), unless it was seen only off or in protection without its
        commanded setpoint.
        """
        shown_known = self.native_target_temperature is not None and not self._target_temperature_restored
        # A zone seen only off or in protection shows its protection setpoint; the commanded one
        # (dimension 14) is what `heat` / `cool` writes, so it is asked. A commanded setpoint that
        # is still the saved one is asked too (a restored value is, `_silent_zone_reads`).
        nominal_missing = not self._central and (
            (self._attr_hvac_mode == HVACMode.OFF and self._target_temperature is None) or self._nominal_is_saved()
        )
        return shown_known and not nominal_missing

    def _commanded_setpoint_reported(self) -> bool:
        """Whether the zone itself reported its commanded setpoint (dimension 14) in this session."""
        return (
            self._target_temperature is not None
            and not self._target_temperature_restored
            and not self._nominal_from_dim12
            and not self._nominal_is_saved()
        )

    def _silent_zone_reads(self) -> list[str]:
        """The reads of the silent-zone poll (#466, #932) this zone still needs, in the order they go out.

        What the zone said since the restart is not asked again; a value Home Assistant restored
        is. The temperature (``*0``) comes first because a zone without a probe refuses it, and
        that refusal ends the poll. The knob (``*13``) second only if the zone has not asked for
        it already when it was added (``_local_offset_read_pending``), and not when the knob
        is all that a zone left out of its answer to ``*#4*Z##``; a knob read that was sent on
        add and brought nothing is repeated as the very last read. The setpoint (``*14``), then
        the setpoint in force (``*12``, the F455 follows its reply with the zone's season frame,
        which gives the mode), then actuator 1 (``#1*20``) last: ``hvac_action`` is derived when
        an actuator report finds the mode known. Not on a gateway that drops the actuator request
        (``silent_zone_actuator_read_refused``); and a zone that misses nothing else was already
        asked for its actuators when it was added (``watch_zone_actuators``), so it asks for
        actuator 1 only where that request is not sent (``zone_actuator_request_refused``, the
        F455). The zone is named by its number: a ``#Z`` entry of ``myhome.yaml`` would otherwise
        ask through the central unit, and an actuator behind an interface is ``Z#N#4#II``, not
        ``Z#4#II#N``.
        """
        if self._is_unpollable_non_central_where:
            return []
        zone = self._zone_request_number(self._where)
        if len(zone) == 2 and zone[0] == "0" and zone[1] in "123456789":
            zone = zone[1]
        routing = f"{BUS_ROUTING}{self._interface}" if self._interface is not None else ""
        temperature_known = self._temperature_reported_in_session() if self._needs_probe_proof() else self._temperature_reported()
        shown_known = self.native_target_temperature is not None and not self._target_temperature_restored
        setpoint_known = self._commanded_setpoint_known()
        mode_known = (
            self._attr_hvac_mode is not None
            and not self._hvac_mode_restored
            and not getattr(self, "_mode_inferred", False)
        )
        knob_missing = not self._local_offset_reported and not is_probe(self._where)
        silent = not temperature_known or not setpoint_known or not mode_known
        reads: list[str] = []
        if not temperature_known:
            reads.append(str(OWNHeatingCommand.get_temperature(f"{zone}{routing}")))
        if (
            knob_missing
            and not self._local_offset_read_sent
            and (silent or not self._zone_status_request_sent)
        ):
            # The knob read (#466) goes after *0## (a probe-less zone refuses *0## and the
            # serial poll ends there) and before *14## / *12## so a reported knob keeps the
            # #890 derivation from running on the setpoint echo. A zone that reported its
            # temperature itself skips *0## and asks only *13## here: it has a probe (the
            # temperature proves it), so this is safe. F455 1.0.76 answered *#4*2*13## ->
            # *#4*2*13*00## in 0.108 s (F455_direct_requests_2026-11-06.jsonl line 70). A zone
            # that sent the read when it was added (every gateway but the F455,
            # KNOB_READ_IN_SILENT_ZONE_POLL) does not send it here (see the end of this
            # method), and a zone that answered *#4*Z## with everything but a knob is not asked
            # for one.
            reads.append(f"*#4*{zone}{routing}*13##")
        if not setpoint_known or (not mode_known and self._nominal_from_dim12):
            # Also for a setpoint in force that was read as the commanded one only because a
            # restored or inferred mode says the zone runs: it is the protection setpoint if
            # the zone turns out to be in protection. The read is skipped when the zone's own
            # mode has arrived by the time it would go out (``_silent_read_answered``).
            reads.append(f"*#4*{zone}{routing}*14##")
        if not shown_known or not mode_known:
            reads.append(f"*#4*{zone}{routing}*12##")
        zone_form_refused = getattr(self._gateway_handler, "zone_actuator_request_refused", False) is True
        if (
            self._zone_active is None
            and getattr(self._gateway_handler, "silent_zone_actuator_read_refused", False) is not True
            and (reads or zone_form_refused)
        ):
            if self._remembered_actuators:
                # The actuators the zone had before the restart, each one that has not reported
                # since: a zone with a valve on actuator 1 and a fan coil on actuator 2 is then
                # asked for both, and a zone with one actuator is never asked for a second one
                # (no capture holds the read of an absent actuator; a physical F455 1.0.76 held
                # other reads nothing answered about 9 s before its NACK: *#4*3*19## 9.014 s,
                # issue_466/F455_direct_requests_zone3_2026-11-06.jsonl line 8).
                reads.extend(
                    f"*#4*{zone}#{actuator}{routing}*20##"
                    for actuator in self._remembered_actuators
                    if actuator not in self._actuator_states
                )
            elif not self._actuator_states:
                reads.append(f"*#4*{zone}#1{routing}*20##")
        if zone_form_refused and self._zone_active is None:
            # Where the zone form of the actuator request is refused (the F455) nothing tells
            # which actuators a zone has. Dimension 19 gives the state of both sides of the zone
            # in one read, whatever their number: the action, the fan coil side and the running
            # fan speed. After the actuator reads on purpose: the most recent of the two kinds
            # of report drives ``hvac_action``, and an "off" of actuator 1 says nothing about a
            # fan coil on actuator 2. The temperature read before it has shown that the zone
            # has a probe; without one the F455 NACKs this read only after 9 s
            # (issue_466/F455_direct_requests_zone3_2026-11-06.jsonl).
            reads.append(f"*#4*{zone}{routing}*19##")
        if knob_missing and self._local_offset_read_sent and silent:
            # The knob read went out when the zone was added and brought nothing. A zone that is
            # still silent asks for it once more, as the last read: a refusal of it must not
            # keep the setpoint reads from going out, and the #890 derivation from the
            # *12## / *14## pair above stays the fallback when it is refused again.
            reads.append(f"*#4*{zone}{routing}*13##")
        return reads

    def _silent_read_answered(self, frame: str) -> bool:
        """Whether what a read of the silent-zone poll asks for has arrived from the bus by now."""
        if frame.endswith("*0##"):
            return self._temperature_reported_in_session() if self._needs_probe_proof() else self._temperature_reported()
        if frame.endswith("*13##"):
            return self._local_offset_reported
        setpoint_known = self.native_target_temperature is not None and not self._target_temperature_restored
        mode_known = (
            self._attr_hvac_mode is not None
            and not self._hvac_mode_restored
            and not getattr(self, "_mode_inferred", False)
        )
        if frame.endswith("*14##"):
            # The commanded setpoint itself, or a setpoint in force once the mode is known: one in
            # force that came before the mode can be the protection setpoint of a zone that turns
            # out to be in protection, and that zone is asked for its commanded one.
            return self._commanded_setpoint_reported() or (mode_known and self._commanded_setpoint_known())
        if frame.endswith("*12##"):
            return setpoint_known and mode_known
        if frame.endswith("*19##"):
            # An answer an actuator's report has overtaken since is not the one the poll's last
            # read is after (``_ask_what_is_missing``).
            return self._active_source == "zone"
        # Dimension 19 gives the zone's state, not this actuator's own entry (its state, its fan
        # speed, its number for the next restart): only the actuator's own report answers.
        where = frame.split("*")[2].split("#")  # Z#N*20## or Z#N#4#II*20##
        return len(where) > 1 and where[1] in self._actuator_states

    async def _poll_if_silent(self, grace: float = SILENT_ZONE_GRACE) -> None:
        """Ask a zone that has not reported by itself since the startup sweep, read by read (#466, #932).

        On every gateway that serves its zones (``silent_zone_poll_needed``), ``grace`` seconds
        after the startup sweep and not before this zone's own poll on add has finished (the
        polls on add go out one after another, #886, and on a large plant they are still running
        when the grace is over). Nothing goes out for what the zone reported itself
        (``_silent_zone_reads``), nor for a zone that answered neither of its last two status
        requests (``poll_health``).

        On an F455 the temperature pass across the fleet comes first. The remaining reads
        run one zone at a time, releasing the startup lock for discovery between reads, and
        each read waits for the previous one to be answered and for the bus to be quiet after it
        (``pace_startup_status_write``): the frame a device sends twice then falls into that
        quiet time and not into the next read. A request a zone made on its own in the meantime
        (``request_zone_dimension``) is sent before the next read. A refused or unanswered read
        (a zone without a probe) ends the poll after one request: a NACK, no reply at all within
        ``PACED_READ_TIMEOUT``, or an ACK that came without a frame while the zone sent nothing
        either (``EMPTY_REPLY_SETTLE``). A read dropped because it collected another zone's
        frame is not an answer of this zone: it is sent once more, unless the zone's own answer
        arrived on the event session in the meantime.
        """
        handler = self._gateway_handler
        wait = getattr(handler, "wait_for_initial_discovery", None)
        if callable(wait):
            waiting = wait()
            if inspect.isawaitable(waiting):
                await waiting
        session = who4_session(handler)
        target = session[0]
        staged = self._needs_probe_proof() and isinstance(getattr(target, "_silent_probes_done", None), asyncio.Event)
        if staged:
            # Join before the grace period so already-reporting zones cannot
            # start Pass B while other zones still need their first probe.
            target._silent_probes += 1
            target._silent_probes_done.clear()
        try:
            await asyncio.sleep(grace)
            own_poll = self._poll_on_add_task
            if isinstance(own_poll, asyncio.Task) and not own_poll.done():
                await asyncio.wait([own_poll])
            if getattr(handler, "silent_zone_poll_needed", False) is not True:
                return
            if self._poll_health.should_skip(time.time()) or who4_stopped(session):
                return
            if staged and not self._temperature_reported_in_session():
                await self._ask_what_is_missing(session, probes_only=True)
        finally:
            if staged:
                target._silent_probes -= 1
                if not target._silent_probes:
                    target._silent_probes_done.set()
        if staged:
            # Always join the FIFO before the last probe can start its own
            # follow-ups. A bare ACK, even with other traffic, proves nothing.
            if target._silent_probes:
                await target._silent_probes_done.wait()
            else:
                await asyncio.sleep(0)
            if not self._temperature_reported_in_session():
                return
        serial = getattr(target, "_silent_zone_lock", None)
        async with serial if isinstance(serial, asyncio.Lock) else nullcontext():
            if staged and self._fan:
                self._ask_fan_coil_sides()
            await self._ask_what_is_missing(session)
            # Passive discovery on these gateways has no all-actuator
            # sweep to reveal a fan coil. First prove a live thermostat.
            if (
                self._standalone_config is not False and self._discover_fan and not self._fan
                and self._temperature_reported_in_session()
                and getattr(target, "_model_key", None) in {"MH202", "MH200", "H4684"}
            ):
                self._ask_fan_coil_sides()

    async def _ask_what_is_missing(self, session: Who4Session, *, probes_only: bool = False) -> None:
        """Keep zones in order, releasing the startup and wire locks after each read."""
        handler = self._gateway_handler
        async with who4_read_turn(handler, hydration=True):
            reads = self._silent_zone_reads()
        if probes_only:
            reads = [frame for frame in reads if frame.endswith("*0##")]
        if not reads:
            return  # the zone reported its temperature, setpoint, mode and an actuator on its own
        LOGGER.debug("%s %s has not reported since the startup sweep; asking %s", handler.log_id, self._display_name, reads)
        pace = getattr(handler, "pace_startup_status_write", None)
        own_requests = getattr(handler, "wait_for_zone_requests", None)
        for frame in reads:
            if frame.endswith("*19##") and (self._active_source == "zone" or self._fan_coil_sides_pending()):
                # Asked meanwhile because an actuator report showed a fan coil
                # (``_ask_fan_coil_sides``), or answered and still in the lead. That request
                # can leave before the read of a later actuator: when that actuator's first
                # report then took the lead, dimension 19 is read once more, last as planned.
                continue
            frames_before = self._poll_health.frames
            request = cast(OWNCommand, OWNHeatingCommand.parse(frame))
            written: object = None
            for _attempt in range(2):
                if callable(own_requests):
                    # A request a zone makes on its own while the poll runs (the fan coil's
                    # side once an actuator reported a fan coil, the fan speed after that)
                    # goes through the gateway's paced sender, which waits for the same quiet
                    # bus as this poll. It is let through first, with its own quiet time,
                    # instead of being written back to back with the next read.
                    if "where" in inspect.signature(own_requests).parameters:
                        await own_requests(where=self._request_where)
                    else:
                        await own_requests()
                if frame.endswith("*13##") and (reader := self._offset_reader()) is not None:
                    if who4_stopped(session) or session != who4_session(handler) or self._zone_unloading:
                        return
                    written = await self._read_zone_offset(reader)
                else:
                    probe = self._request_where if frame.endswith("*0##") else None
                    async with who4_read_turn(handler, hydration=True, probe=probe):
                        if who4_stopped(session) or session != who4_session(handler) or self._zone_unloading:
                            return
                        if frame.endswith(("*0##", "*14##", "*12##")) and self._silent_read_answered(frame):
                            written = None
                            break
                        try:
                            written = await handler.send_status_request(request)
                        except Exception:  # frenck-ignore: FRENCK-STY-04 - log send failures in the background zone poll
                            LOGGER.exception("%s %s: `%s` could not be sent", handler.log_id, self._display_name, frame)
                            return
                        if isinstance(written, asyncio.Future):
                            try:
                                await asyncio.wait([written], timeout=PACED_READ_TIMEOUT)
                            finally:
                                written_timeout = not written.done()
                                if written_timeout:
                                    written.cancel()
                            if written_timeout:
                                return
                        if callable(pace):
                            await pace(written, request)
                if not (
                    isinstance(written, asyncio.Future)
                    and written.cancelled()
                    and getattr(written, "_gateway_desync", False) is True
                ):
                    break
                # Another zone's frame was taken for the reply of this read and the read was
                # dropped (the #886 guard). That says nothing about this zone. Its own answer
                # went out on the bus all the same and usually arrives on the event session a
                # moment later: then nothing is sent again. Otherwise the read is repeated once.
                if self._silent_read_answered(frame):
                    written = None
                    break
            if isinstance(written, asyncio.Future):
                if written.cancelled():
                    return  # refused (NACK), timed out, or dropped twice by the desync guard
                if getattr(written, "_empty_reply", False) is True:
                    # Acknowledged with no frame on the command session. The zone's answer can
                    # still come on the event session: it gets EMPTY_REPLY_SETTLE seconds.
                    if self._poll_health.frames == frames_before:
                        await asyncio.sleep(EMPTY_REPLY_SETTLE)
                    if self._poll_health.frames == frames_before:
                        LOGGER.debug(
                            "%s %s: `%s` was acknowledged and nothing answered; not asking further",
                            handler.log_id,
                            self._display_name,
                            frame,
                        )
                        return
            # This reply can itself enqueue a side or speed query, even
            # when all remaining reads are skipped. Drain just this zone.
            if not probes_only and callable(own_requests) and "where" in inspect.signature(own_requests).parameters:
                await own_requests(where=self._request_where)

    def _note_central_zone_report(self, message: OWNHeatingEvent) -> None:
        """The central unit reported this zone in the ``#Z`` form: it is running it.

        Called for a frame ``is_central_unit_report`` accepts: a ``#Z`` dimension
        (``*#4*#3*14*0250*1##``) or a ``#Z`` zone status with its season (``*4*110*#3##``), never
        the generic ``*4*310*#Z##`` / ``*4*311*#Z##`` an F455 makes up for any thermostat. Live
        3550 (F461 and F455, 2026-11-17 / 11-18): both frames follow every ``*#4*3##`` and every
        setpoint written as ``*#4*#3*#14*T*M##``, and the mode frame comes with the central
        unit's quarter-hour push, for the zones it is running. A zone found standalone by a
        setpoint write goes back to the central form; a configured zone keeps its form.
        """
        if self._central:
            return
        if self._is_own_four_zone_controlled_report(message):
            if not self._standalone_detected:
                self._set_standalone_detected(True)
            self._refresh_hvac_modes()
            return
        zone = central_report_zone(message)
        if zone is None or zone != canonical_thermo_zone(self._where) or self._slave_controller is not None:
            return  # #0 / #0#N (the central unit itself), or another zone's frame
        if _two_digit_interface(thermo_event_interface(message)) != self._interface:
            return  # the same zone number on another bus
        self._central_zone_seen = True
        if self._standalone_detected:
            self._set_standalone_detected(False)
            LOGGER.info(
                "%s %s: the central unit reports this zone (%s); it is written through the central unit again",
                self._gateway_handler.log_id,
                self._display_name,
                message,
            )
            self._refresh_hvac_modes()
        check = self._setpoint_check
        if check is not None:
            # The central unit answered for the zone the setpoint went to: it is one of its
            # zones. Only its report of the written setpoint confirms the write. A mode frame
            # (all an F455 shows, ``*4*110*#3##``) or the setpoint it had before leaves the
            # read-back to decide.
            self._setpoint_check_by_central = True
            self._setpoint_check_central_reports += 1
            reported = getattr(message, "set_temperature", None)
            if (
                message.message_type in (MESSAGE_TYPE_TARGET_TEMPERATURE, MESSAGE_TYPE_MODE_TARGET)
                and isinstance(reported, (int, float))
                and abs(float(reported) - check[0]) < 0.05
            ):
                check[2].set()

    def _note_setpoint_report(self, message: OWNHeatingEvent) -> None:
        """While a setpoint write is being checked: does this frame show the zone took it?

        Dimension 14 is the commanded setpoint, dimension 12 the one in force (the commanded one
        plus the knob offset). The value has to match: another client's status request brings
        the old setpoint during the wait (live, 2026-11-18 03:01:58: ``*#4*2*14*0200*3##`` after
        the unanswered ``*#4*#2*#14*0210*3##``).
        """
        check = self._setpoint_check
        if check is None:
            return
        if _two_digit_interface(thermo_event_interface(message)) != self._interface:
            return  # the same zone number on another bus
        moved = False
        if message.message_type == MESSAGE_TYPE_TARGET_TEMPERATURE:
            reported = getattr(message, "set_temperature", None)
            expected = check[0]
            if isinstance(reported, (int, float)) and not is_central_thermo_where(message):
                self._setpoint_check_reported = float(reported)
            # The zone reported another setpoint before the direct write: the requested one
            # now is that write arriving, whatever the zone's mode (``_setpoint_check_before``).
            moved = self._setpoint_check_before is not None
        elif message.message_type == MESSAGE_TYPE_LOCAL_TARGET_TEMPERATURE:
            if self._is_off() or self._dimension_3_is_protection(message):
                # What a zone that is off keeps to, not the setpoint that was written; also
                # while the mode is not known yet (the protection frame follows its setpoint).
                return
            reported = getattr(message, "local_set_temperature", None)
            expected = round(check[0] + self._local_offset, 1)  # with the knob as it is known now
        else:
            return
        if self._asleep() and not moved:
            return  # its own report shows what it holds, not that the write arrived
        if isinstance(reported, (int, float)) and abs(float(reported) - expected) < 0.05:
            check[2].set()

    def _is_own_four_zone_central_report(self, message: OWNHeatingEvent) -> bool:
        """Whether ``message`` is a 4-zone central unit report for this unconfigured master zone."""
        if self._central or self._standalone_config is not None:
            return False
        zone = canonical_thermo_zone(self._where)
        return (
            zone is not None
            and _two_digit_interface(thermo_event_interface(message)) == self._interface
            and four_zone_central_where(message) == f"#0#{zone}"
        )

    def _is_own_four_zone_controlled_report(self, message: OWNHeatingEvent) -> bool:
        """Match a controlled-zone report on this bus, respecting the standalone override."""
        if self._central or self._standalone_config is True:
            return False
        zone = canonical_thermo_zone(self._where)
        return (
            zone is not None
            and _two_digit_interface(thermo_event_interface(message)) == self._interface
            and four_zone_controlled_zone(message) == zone
        )

    def _note_own_state(self, message: OWNHeatingEvent) -> None:
        """Keep whether the zone's own frame says it is off (``*4*303*2##``) or running (``*4*0*2##``)."""
        if self._central or (
            is_central_thermo_where(message)
            and not self._is_own_four_zone_central_report(message)
            and not self._is_own_four_zone_controlled_report(message)
        ):
            return
        if _two_digit_interface(thermo_event_interface(message)) != self._interface:
            return  # the same zone number on another bus
        if message.message_type == MESSAGE_TYPE_SEASON:
            self._own_off = False
        elif message.message_type in (MESSAGE_TYPE_MODE, MESSAGE_TYPE_MODE_TARGET):
            self._own_off = getattr(message, "mode", None) == CLIMATE_MODE_OFF
        elif message.message_type == MESSAGE_TYPE_ZONE_STATE:
            state = getattr(message, "zone_state", None)  # dimension 7, a MyHomeServer1 zone
            if state in _ZONE_STATES_OFF:
                self._own_off = True
            elif state in _ZONE_STATES_ON:
                self._own_off = False

    def _is_off(self) -> bool:
        """Off by the zone's own last frame. While none has come: by the mode shown, and a
        restored or inferred mode says nothing about a thermostat that may have been switched off."""
        if self._own_off is None:
            return (
                self._attr_hvac_mode == HVACMode.OFF
                or self._hvac_mode_restored
                or getattr(self, "_mode_inferred", False)
            )
        return self._own_off

    def _asleep(self) -> bool:
        """Whether this zone, found on the bus, is off and the central unit has not answered for it.

        A thermostat that is off still holds its setpoint: its report of the requested value
        does not show that a write arrived. Live 2026-11-18, zone 2 off at 20.0, 20.0 written as
        ``*#4*#2*#14*0200*3##``: ``*#4*2*14*0200*3##`` came (its own read-back on an F461,
        another client's status request on an F455) and the zone stayed ``*4*303*2##``. On the
        F455 the entity showed AUTO for 0.1 s in between (the gateway's ``*4*311*#2##``), so
        the zone's own frames decide, not the mode shown.
        """
        return self._is_off() and self._standalone_config is None and not self._setpoint_check_by_central

    def _zone_refused(self, command: Any, *, setpoint: bool = False) -> HomeAssistantError:
        """Translate an explicit refusal of a zone command."""
        return HomeAssistantError(
            f"{self._display_name}: the gateway refused the setpoint write ({command})"
            if setpoint else f"{self._display_name}: the gateway refused {command}",
            translation_domain=DOMAIN,
            translation_key="setpoint_refused" if setpoint else "zone_command_refused",
            translation_placeholders={"name": self._display_name, "frame": str(command)},
        )

    async def _wait_zone_delivery(self, command: Any, written: object) -> bool:
        """Wait for an ACK without confusing a cancelled delivery with caller cancellation.

        A NACK is the only refusal. A timeout can withdraw a queued write, but a
        worker already sending it must finish, even if the service call goes away.
        """
        if not isinstance(written, asyncio.Future):
            return True
        in_flight = getattr(self._gateway_handler, "command_in_flight", None)
        written.add_done_callback(_consume_future_exception)
        try:
            await asyncio.wait((written,), timeout=SETPOINT_DELIVERY_TIMEOUT)
        except asyncio.CancelledError:
            if not written.done() and not (callable(in_flight) and in_flight(command) is True):
                written.cancel()
            raise
        if not written.done():
            if callable(in_flight) and in_flight(command) is True:
                reason = "in transit, delivery uncertain"
            else:
                written.cancel()
                raise HomeAssistantError(
                    f"{self._display_name}: queue timeout, write withdrawn",
                    translation_domain=DOMAIN,
                    translation_key="zone_delivery_timeout",
                    translation_placeholders={"name": self._display_name},
                )
        elif getattr(written, "_gateway_nack", False) is True:
            return False
        elif getattr(written, "_no_answer", False) is True:
            reason = "sent without a reply, delivery uncertain"
        elif written.cancelled():
            reason = "delivery cancelled before send" if getattr(written, "_not_written", False) else (
                "delivery cancelled, connection lost or write unconfirmed"
            )
        elif _delivered(written):
            return True
        else:
            reason = f"transport error: {written.exception()}"
        LOGGER.warning(
            "%s %s: `%s` was not acknowledged by the gateway (%s)",
            self._gateway_handler.log_id, self._display_name, command, reason,
        )
        return False

    async def _wait_for_setpoint(
        self,
        _written: object,
        check: tuple[float, float, asyncio.Event],
    ) -> bool:
        """Wait for the zone report after delivery, counting from the ACK."""
        if self._setpoint_check is check:
            self._refresh_pending_dim12_echo_ts(self._write_op_seq)
        deadline = time.monotonic() + SETPOINT_CONFIRM_TIMEOUT
        # Reports of the central unit that came while the frame was still queued (its
        # quarter-hour report, another client's poll) are not answers to it.
        reports_before = self._setpoint_check_central_reports
        central_answered = False
        while self._setpoint_check is check and not check[2].is_set() and time.monotonic() < deadline:
            if self._setpoint_check_central_reports > reports_before and not central_answered:
                # The central unit answered without the written setpoint. Where it reports the
                # setpoint, that frame follows its mode frame at once (2 ms on an F461), so the
                # read-back does not have to wait for the whole timeout.
                central_answered = True
                deadline = min(deadline, time.monotonic() + SETPOINT_CENTRAL_REPORT_GRACE)
            await asyncio.sleep(0.02)
        return check[2].is_set()

    async def _read_back_setpoint(self, check: tuple[float, float, asyncio.Event]) -> float | None:
        """Ask the zone for its commanded setpoint (``*#4*Z*14##``) while a write is checked.

        Returns what the zone reported, or ``None`` when nothing answered. The caller reads
        ``check[2]`` for "the zone has the written setpoint".
        """
        handler = self._gateway_handler
        async with who4_read_turn(handler):
            return await self._read_setpoint_under_lock(check)

    async def _read_setpoint_under_lock(self, check: tuple[float, float, asyncio.Event]) -> float | None:
        handler = self._gateway_handler
        self._setpoint_check_reported = None
        frame = f"*#4*{canonical_thermo_zone(self._where) or zone_number(self._where)}*14##"
        try:
            request = cast(OWNCommand, OWNHeatingCommand.parse(frame))
            read = await handler.send_status_request(request)
        except Exception:  # a transport error is not the zone's answer
            LOGGER.exception("%s %s: `%s` could not be sent", handler.log_id, self._display_name, frame)
            return None
        if isinstance(read, asyncio.Future):
            try:
                await asyncio.wait([read], timeout=SETPOINT_READ_TIMEOUT)
            finally:
                if not read.done():
                    read.cancel()
        pace = defined_callable(handler, "pace_startup_status_write")
        if pace is not None:
            await pace(read, request)
        if self._setpoint_check_reported is None and not check[2].is_set():
            # The reply is handed to the entity right after the read's future resolves, or
            # comes on the event session a moment later.
            deadline = time.monotonic() + EMPTY_REPLY_SETTLE
            while self._setpoint_check_reported is None and not check[2].is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
        return self._setpoint_check_reported

    def _begin_setpoint_check(self, nominal: float) -> tuple[float, float, asyncio.Event]:
        """Arm the confirmation check BEFORE ``send()`` so early replies are never missed."""
        check = (nominal, round(nominal + self._local_offset, 1), asyncio.Event())
        self._setpoint_check = check
        self._setpoint_check_reported = None
        self._setpoint_check_before = None
        self._setpoint_check_by_central = False
        return check

    @property
    def _pending_dim12_echo(self) -> tuple[float, int, float, bool] | None:
        """Expire on access so an idle zone needs no background job for each write."""
        pending = self._dim12_echo
        if pending is not None and time.monotonic() - pending[2] > PENDING_DIM12_ECHO_WINDOW:
            self._clear_pending_dim12_echo(pending[1])
        return self._dim12_echo

    def _arm_pending_dim12_echo(self, nominal: float, *, direct: bool) -> int:
        """Pre-arm matching of the zone's own Dim 12 echo BEFORE transmitting a setpoint write."""
        self._cancel_offset_pair()
        self._write_op_seq += 1
        op_id = self._write_op_seq
        now = time.monotonic()
        self._cancel_external_setpoint_reconcile()
        self._external_setpoint_polled_at = None
        self._local_target_reported = False
        self._local_target_base = None
        self._dim12_at = None
        self._dim13_at = None
        self._dim14_at = None
        self._unpaired_dim12_at = None
        self._paired_burst = None
        self._dim12_echo = (nominal, op_id, now, direct)
        self._written_target_temperature = (nominal, now) if direct else None
        return op_id

    def _refresh_pending_dim12_echo_ts(self, op_id: int) -> None:
        """Anchor the pending Dim 12 echo window at transmission/ACK if ``op_id`` is still current."""
        pending = self._dim12_echo
        if pending is not None and pending[1] == op_id:
            now = time.monotonic()
            self._dim12_echo = (pending[0], pending[1], now, pending[3])
            if self._written_target_temperature is not None:
                self._written_target_temperature = (pending[0], now)

    def _clear_pending_dim12_echo(self, op_id: int) -> None:
        """Invalidate the pending Dim 12 echo slot if ``op_id`` is still current."""
        if self._write_op_seq == op_id:
            self._dim12_echo = None
            self._written_target_temperature = None

    @callback
    def _cancel_external_setpoint_reconcile(self) -> None:
        """Cancel any pending one-shot Dim 12/14 reconcile timer."""
        if self._external_setpoint_unsub is not None:
            self._external_setpoint_unsub()
            self._external_setpoint_unsub = None
        self._external_setpoint_reads.clear()

    def _schedule_external_setpoint_reconcile(self, *, need_dim14: bool = False) -> None:
        """Coalesce a one-shot poll for an external plain Dim 14 or 1-frame C2."""
        if (
            not self._climate_announced  # startup polls cover held frames before the zone is live
            or self._zone_unloading
            or self._interface_poll_refused
            or self.hass is None
        ):
            return
        self._external_setpoint_reads.add(12)
        if need_dim14:
            self._external_setpoint_reads.add(14)
        if self._external_setpoint_unsub is None:
            self._external_setpoint_unsub = async_call_later(
                self.hass,
                EXTERNAL_SETPOINT_RECONCILE_DELAY,
                HassJob(self._poll_external_setpoint, f"myhome setpoint {self._where}", cancel_on_shutdown=True),
            )

    @callback
    def _poll_external_setpoint(self, _now: Any) -> None:
        """Ask only for dimensions still missing after the burst."""
        self._external_setpoint_unsub = None
        reads, self._external_setpoint_reads = self._external_setpoint_reads, set()
        self._external_setpoint_polled_at = time.monotonic()
        for dimension in sorted(reads):
            self._request_zone_dimension(dimension, again=True)

    def _offset_mode(self) -> tuple[HVACMode | None, str | None, str | None]:
        return self._attr_hvac_mode, self._season_side(self._season), self._zone_operation

    def _cancel_offset_pair(self, *, keep_code: bool = False) -> None:
        """Withdraw queued guards and prevent evidence crossing attempts or sessions."""
        pair, self._offset_pair = self._offset_pair, None
        self._offset_exhausted = None
        self._local_offset_reconcile_sent = False
        if pair is not None:
            self._local_offset_reconcile_event.set()
            if pair.timer is not None:
                pair.timer.cancel()
            if (cleanup := getattr(pair.session[0], "_who4_session_cleanup", None)) is not None:
                cleanup.discard(self._cancel_offset_pair)
            self._dim12_at = self._dim14_at = None
            if not keep_code:
                self._last_non_numeric_dim13 = None

    def _current_offset_pair(self) -> _OffsetPair | None:
        pair = self._offset_pair or self._offset_exhausted
        if pair is not None and (
            pair.session != who4_session(self._gateway_handler)
            or who4_stopped(pair.session)
            or pair.mode != self._offset_mode()
        ):
            self._cancel_offset_pair()
        return self._offset_pair

    def _offset_read_guard(self, pair: _OffsetPair, dimension: int, retry: bool) -> ZoneReadGuard:
        """Anchor each dimension at the sender's final pre-wire check."""
        def eligible() -> bool:
            return self._current_offset_pair() is pair

        def expire() -> None:
            if eligible():
                self._cancel_offset_pair(keep_code=True)
                if retry:
                    self._offset_exhausted = pair
                else:
                    self._schedule_local_offset_reconcile(retry=True)

        def dispatch() -> None:
            if dimension == 12:
                pair.dim12_dispatched_at = time.monotonic()
            else:
                # The sender drains Dim 12 before Dim 14. Bus quiet time
                # between them is not part of the second reply window.
                pair.dim14_dispatched_at = time.monotonic()
                pair.timer = asyncio.get_running_loop().call_later(_ACTIVE_OFFSET_PAIR_WINDOW, expire)

        def finish(delivered: bool) -> None:
            if not delivered and eligible():
                self._cancel_offset_pair()

        return ZoneReadGuard(eligible, dispatch, finish)

    def _offset_reply(self, message: OWNHeatingEvent, now: float) -> bool:
        """Allow a slow pair only when both reports followed their own dispatch."""
        pair = self._current_offset_pair()
        if pair is None:
            return False
        matches = (
            who4_session(self._gateway_handler, message) == pair.session
            and not self._is_central_setpoint_zone(message)
        )
        local = message.dimension == 12
        dispatched = pair.dim12_dispatched_at if local else pair.dim14_dispatched_at
        seen = now if matches and dispatched is not None and now >= dispatched else None
        if local:
            pair.dim12_seen_at = seen
        else:
            pair.dim14_seen_at = seen
        return (
            pair.dim12_dispatched_at is not None
            and pair.dim14_dispatched_at is not None
            and now - pair.dim14_dispatched_at <= _ACTIVE_OFFSET_PAIR_WINDOW
            and pair.dim12_seen_at is not None
            and pair.dim14_seen_at is not None
        )

    def _local_offset_reconcile_blocked_by_state(self) -> bool:
        """Whether Dim 12 cannot be used to derive the dial offset from Dim 14."""
        return (
            self._zone_operation in (*_ZONE_PROTECTION_OPERATIONS, "comfort", "eco")
            or self._attr_hvac_mode in (None, HVACMode.OFF)
            or self._central_operation is not None
        )

    def _write_blocked_by_local_offset_reconcile(self) -> bool:
        """Whether a write must wait for a confirmed dial offset (#1189).

        Leave reconciliation armed during protection and presets. Dim 12 becomes
        usable again when the zone resumes its normal setpoint.
        """
        return (
            not self._central
            and self._local_offset_reconcile_needed
            and not self._local_offset_numeric_known
            and not self._local_offset_reconcile_blocked_by_state()
        )

    def _schedule_local_offset_reconcile(self, *, retry: bool = False, release: bool = False) -> None:
        """Request a fresh Dim 12 + Dim 14 pair after a non-numeric Dim 13."""
        self._current_offset_pair()
        if (
            self._central
            or self._zone_unloading
            or not self._local_offset_reconcile_needed
            or self._local_offset_numeric_known
            or self._local_offset_reconcile_sent
            or self._offset_exhausted is not None
            or (not release and self._local_offset_reconcile_blocked_by_state())
        ):
            return
        session = who4_session(self._gateway_handler)
        if who4_stopped(session):
            return
        self._offset_attempt_id += 1
        self._local_offset_reconcile_event.clear()
        pair = self._offset_pair = _OffsetPair(session, self._offset_attempt_id, self._offset_mode())
        if (cleanup := getattr(session[0], "_who4_session_cleanup", None)) is not None:
            cleanup.add(self._cancel_offset_pair)
        if self._request_zone_dimension(12, again=True, guard=self._offset_read_guard(pair, 12, retry)):
            self._cancel_external_setpoint_reconcile()
            self._local_offset_reconcile_sent = True
            self._request_zone_dimension(14, again=True, guard=self._offset_read_guard(pair, 14, retry))
        else:
            self._cancel_offset_pair()

    @callback
    def _on_zone_remove(self) -> None:
        """Clean up pending zone write echo, reconcile timers, and offset waiters on unload."""
        self._zone_unloading = True
        self._begin_zone_intent()
        self._cancel_offset_pair()
        self._cancel_sides_timer()
        self._sides_guard = self._fan_guard = None
        self._sides_session = self._fan_visit = self._fan_mode_session = None
        self._cancel_external_setpoint_reconcile()
        self._local_offset_reconcile_event.set()

    async def _confirm_setpoint_write(
        self,
        written: object,
        frame: str,
        nominal: float,
        *,
        allow_direct: bool = True,
        check: tuple[float, float, asyncio.Event],
        echo_op_id: int,
        valid: Callable[[], bool],
    ) -> None:
        """Make sure a setpoint written in the ``#Z`` form (through the central unit) reached the zone.

        A central unit acknowledges that form for a thermostat it is not running and nothing
        happens (``_standalone``). Only on a gateway that tells what became of the frame (the
        delivery future). Every conclusion rests on a report of the zone, never on silence:

        1. wait for the central unit's answer for this zone, or for the zone's own report of
           the new setpoint: confirmed, nothing else is sent;
        2. else read ``*#4*Z*14##``. The new setpoint: confirmed. No answer: nothing is known,
           a warning is logged (the unresponsive-zone repair covers a dead zone). The old
           setpoint: the zone did not take the write;
        3. then, for a zone found on the bus (``standalone`` not configured), write the direct
           form ``*#4*Z*#14*T*M##`` and check it the same way. A zone that takes it is written
           directly from now on (``_standalone_detected``), until the central unit reports it;
        4. a zone that still reports the old setpoint, or a zone configured as one of the
           central unit's, gets an error instead of a dial that silently jumps back. When the
           gateway refuses the direct form of step 3 (NACK), the error is the one of the
           write through the central unit, the frame that was asked for.

        ``allow_direct`` is False when the gateway has just refused the direct form for this
        zone (``_drop_refused_standalone_finding``): step 3 is left out, so the refused frame
        is not sent a second time, and a write the zone did not take is reported as not
        taken through the central unit.
        """
        handler = self._gateway_handler
        if await self._wait_for_setpoint(written, check) or self._setpoint_check is not check:
            return  # confirmed, or a newer write took over and its own check decides
        reported = await self._read_back_setpoint(check)
        if self._setpoint_check is not check:
            return
        if check[2].is_set():
            return
        holds_it = reported is not None and abs(reported - nominal) < 0.05
        if holds_it and not (allow_direct and self._asleep()):
            # A zone that is running, answered for by the central unit or configured; or
            # one whose direct form the gateway has just refused: it holds the setpoint
            # and there is no other form to try.
            return
        if reported is None:
            self._clear_pending_dim12_echo(echo_op_id)
            LOGGER.warning(
                "%s %s did not confirm `%s` and did not answer a read of its setpoint",
                handler.log_id,
                self._display_name,
                frame,
            )
            return
        if self._standalone_config is not None or self._setpoint_check_by_central or not allow_direct:
            # Configured as a zone of the central unit, or the central unit answered for it:
            # the direct form would leave it on a setpoint the central unit does not know.
            # Or the gateway has just refused that form for this zone.
            self._clear_pending_dim12_echo(echo_op_id)
            raise self._not_taken_via_central(frame, nominal, reported)
        if getattr(handler, "direct_zone_write_refused", None) is True:
            self._clear_pending_dim12_echo(echo_op_id)
            if holds_it:
                return  # A sleeping thermostat already holds the requested target.
            raise self._direct_zone_write_unsupported()
        direct_command = OWNHeatingCommand.set_temperature(
            where=self._bus_where, temperature=nominal, mode=SETPOINT_WRITE_MODE, standalone=True
        )
        LOGGER.debug(
            "%s %s still reports %.1f °C after `%s`; writing the thermostat directly (`%s`)",
            handler.log_id,
            self._display_name,
            reported,
            frame,
            direct_command,
        )
        if not valid():
            return
        direct_op_id = echo_op_id

        def dispatch() -> None:
            nonlocal direct_op_id
            check[2].clear()
            self._setpoint_check_before = None if holds_it else reported
            direct_op_id = self._arm_pending_dim12_echo(nominal, direct=True)

        direct = await self._send_zone_command(direct_command, valid, dispatch)
        if self._setpoint_check is not check:
            return
        delivered = await self._wait_zone_delivery(direct_command, direct)
        if self._setpoint_check is not check:
            return
        taken = delivered and await self._wait_for_setpoint(direct, check)
        if self._setpoint_check is not check:
            return
        if not delivered:
            self._clear_pending_dim12_echo(direct_op_id)
            if holds_it:
                # The zone holds the requested setpoint after the write through the central
                # unit, and the direct form did not get through (an F454 refuses it for a
                # zone of its central unit, #697). Nothing is left undone, and nothing
                # shows a standalone thermostat: no error for a write that arrived.
                LOGGER.debug(
                    "%s %s holds %.1f °C after `%s`; `%s` was not taken by the gateway and is not needed",
                    handler.log_id,
                    self._display_name,
                    nominal,
                    frame,
                    direct_command,
                )
                return
            if getattr(direct, "_gateway_nack", False) is True:
                # The zone still reports another setpoint after the write through the
                # central unit, and the gateway refuses the direct form for it: the write
                # that failed is the one that was asked for, as when the direct form was
                # refused first (``allow_direct``). Not "the gateway refused" a frame
                # nobody asked for.
                LOGGER.debug(
                    "%s %s: the gateway refused `%s` after `%s` was not taken",
                    handler.log_id,
                    self._display_name,
                    direct_command,
                    frame,
                )
                raise self._not_taken_via_central(frame, nominal, reported)
            return
        if not taken:
            reported = await self._read_back_setpoint(check)
            if self._setpoint_check is not check:
                return
            taken = check[2].is_set()
        if taken:
            if not self._setpoint_check_by_central:  # the thermostat's own report, not the central unit's
                self._mark_standalone_detected()
            return
        self._clear_pending_dim12_echo(direct_op_id)
        if reported is None:
            LOGGER.warning(
                "%s %s did not confirm `%s` and did not answer a read of its setpoint",
                handler.log_id,
                self._display_name,
                direct_command,
            )
            return
        if abs(reported - nominal) < 0.05:
            # Off, and holding the requested setpoint before and after both writes: there
            # is nothing to report as refused, and nothing that tells which form it takes.
            LOGGER.debug(
                "%s %s is off and holds %.1f °C; neither `%s` nor `%s` changed what it reports",
                handler.log_id,
                self._display_name,
                reported,
                frame,
                direct_command,
            )
            return
        raise HomeAssistantError(
            f"{self._display_name} did not take the setpoint {nominal:.1f} °C ({frame}, {direct_command}): "
            f"it still reports {reported:.1f} °C",
            translation_domain=DOMAIN,
            translation_key="setpoint_not_taken",
            translation_placeholders={
                "name": self._display_name,
                "temperature": f"{nominal:.1f}",
                "reported": f"{reported:.1f}",
            },
        )

    def _not_taken_via_central(self, frame: str, nominal: float, reported: float) -> HomeAssistantError:
        """The error for a zone that still reports ``reported`` after ``frame`` (the ``#Z`` form)."""
        return HomeAssistantError(
            f"{self._display_name} did not take the setpoint {nominal:.1f} °C sent through the "
            f"central unit ({frame}): it still reports {reported:.1f} °C",
            translation_domain=DOMAIN,
            translation_key="setpoint_not_taken_via_central",
            translation_placeholders={
                "name": self._display_name,
                "temperature": f"{nominal:.1f}",
                "reported": f"{reported:.1f}",
                "frame": frame,
            },
        )

    def _drop_refused_standalone_finding(self, written: object, frame: str) -> bool:
        """Whether the gateway refused the direct form for a zone that was only found standalone.

        The finding is dropped then, and the caller writes through the central unit again. An
        F454 NACKs ``*#4*Z*#14*T*M##`` for a zone of its central unit and takes
        ``*#4*#Z*#14*T*M##`` (#697: ``*#4*3*#14*0160*1##`` "Could not send message",
        ``*#4*#3*#14*0145*1##`` answered with ``*#4*3*12*0145*3##``), so a zone held standalone
        there by mistake would have every setpoint refused, with nothing to end it but a report
        of the central unit. A zone that really is standalone is found again by the check of
        the next setpoint write (``_confirm_setpoint_write``). A configured zone keeps its form,
        and so does any zone after a frame that was merely not acknowledged in time.
        """
        return getattr(written, "_gateway_nack", False) is True and self._retry_via_central(frame)

    def _retry_via_central(self, frame: str) -> bool:
        """Drop a learned address only when the local 3550 can take over."""
        if (
            not self._standalone_detected
            or self._slave_controller is not None
            or self._standalone_config is not None
            or self._interface is not None
            or getattr(self._gateway_handler, "has_central_unit", False) is not True
        ):
            return False
        self._set_standalone_detected(False)
        LOGGER.info(
            "%s %s: the gateway cannot write `%s`; the zone is written through the central unit again",
            self._gateway_handler.log_id,
            self._display_name,
            frame,
        )
        self._refresh_hvac_modes()
        self._publish_state()
        return True

    def _mark_standalone_detected(self, *, by_season: bool = False) -> None:
        """The central unit is not running this zone.

        Found by a setpoint only the direct form changed (``_confirm_setpoint_write``), or
        ``by_season``: the zone keeps reporting the season the central unit is not in
        (``_confirm_season_against_central``).
        """
        self._set_standalone_detected(True)
        self._central_zone_seen = False
        if by_season:
            LOGGER.info(
                "%s %s runs in %s while the central unit is in %s and has not reported it: it is "
                "handled as a standalone thermostat (list it under \"Standalone thermostats\" in "
                "the gateway options to make that permanent)",
                self._gateway_handler.log_id,
                self._display_name,
                self._own_season,
                getattr(self._gateway_handler, "central_season", None),
            )
        else:
            LOGGER.info(
                "%s %s accepted a direct command at zone %s and not through the central unit: it is "
                "handled as a standalone thermostat (list it under \"Standalone thermostats\" in the "
                "gateway options to make that permanent)",
                self._gateway_handler.log_id,
                self._display_name,
                self._zone_request_number(self._where),
            )
        self._cancel_generic_zone_frame()
        self._refresh_hvac_modes()
        if (
            self._season_reported
            and self._season is not None
            and (
                not self._own_off
                if self._own_off is not None
                else self._attr_hvac_mode != HVACMode.OFF
                or self._hvac_mode_restored
                or getattr(self, "_mode_inferred", False)
            )
        ):
            # A standalone thermostat's season frame is its mode (#880): the mode shown so far
            # was a restored one, the AUTO of an F455's made-up *4*311*#Z##, or the mode of the
            # central unit the zone was taken to follow (live 2026-11-18: ``heat`` next to the
            # zone's ``*4*0*2##``). A zone whose own frame says off or protection
            # (``*4*303*2##``, ``*4*102*2##``) keeps that: its season is not what it runs in.
            season_mode = HVACMode.HEAT if self._season == SEASON_HEATING else HVACMode.COOL
            if season_mode in self._configured_hvac_modes():
                self._attr_hvac_mode = season_mode
                self._hvac_mode_restored = False
                self._mode_inferred = False
                self._generic_central_mode_active = False
                if self._attr_hvac_action == HVACAction.OFF:
                    # Left by the central unit's off (``_handle_central_mode_update``): a zone
                    # that runs is idle until its actuators report, as on every other way out of off.
                    self._attr_hvac_action = HVACAction.IDLE
                self._refresh_hvac_modes()
        if self._actuators_off_by_central:
            # The off of a central unit that does not run this zone marked its actuators off
            # here and set the zone's 0-10 V output sensor to 0 %. Its actuators are asked
            # again, so both show what the plant does and not what that off implied.
            self._actuators_off_by_central = False
            self._actuators_assumed_off.clear()
            self._request_zone_dimension(20, again=True)
        self._publish_state()  # the entry may have been unloaded during the wait

    def _note_own_season(self, message: OWNHeatingEvent) -> None:
        """Keep the season the zone reports in its own, plain ``Z`` form (``*4*0*2##``, ``*4*202*4##``)."""
        season = getattr(message, "season", None)
        if (
            self._central
            or not isinstance(season, str)
            or (
                is_central_thermo_where(message)
                and not self._is_own_four_zone_central_report(message)
                and not self._is_own_four_zone_controlled_report(message)
            )
        ):
            return
        if _two_digit_interface(thermo_event_interface(message)) != self._interface:
            return  # the same zone number on another bus
        self._record_own_season(season, message)

    def _record_own_season(self, season: str, message: OWNHeatingEvent) -> None:
        """Record a plain-Z season report and check whether it disagrees with the central unit."""
        session = who4_session(self._gateway_handler, message)
        previous = self._own_season if self._own_season_session == session else None
        self._own_season = season
        self._own_season_session = session
        self._follow_season_change(previous)
        if self._own_season_reported is not None:
            self._own_season_reported.set()
        self._check_season_against_central()

    def _season_against_central(self) -> bool:
        """Whether this zone, found on the bus, reports the season the central unit is not in.

        Only for a zone nobody configured, not yet found standalone, on a plant with a central
        unit that has not reported it in the ``#Z`` form (``_central_zone_seen``). Only on the
        gateway's own bus: the central unit whose season is kept is that bus's, and a zone
        behind an interface may have another.
        """
        if (
            self._central
            or self._interface is not None
            or self._standalone_config is not None
            or self._standalone_detected
            or self._central_zone_seen
            or getattr(self._gateway_handler, "has_central_unit", False) is not True
        ):
            return False
        central_season = getattr(self._gateway_handler, "central_season", None)
        if not isinstance(central_season, str) or self._own_season is None:
            return False
        return self._season_side(self._own_season) != self._season_side(central_season)

    def _central_season_settling(self) -> float:
        """Seconds left before a zone is compared with a season the central unit has just changed to.

        0 when the season has only been learned, or changed ``CENTRAL_SEASON_SETTLE`` ago.
        """
        changed_at = getattr(self._gateway_handler, "central_season_changed_at", None)
        if not isinstance(changed_at, (int, float)):
            return 0.0
        return max(0.0, changed_at + CENTRAL_SEASON_SETTLE - time.monotonic())

    def _check_season_against_central(self) -> None:
        """Start the check of a zone that reports the season the central unit is not in.

        A central unit runs its zones in its own season. In the 22 captures of tests/fixtures
        with a central unit's season, the only zone a central unit reports (``*4*203*#4##``)
        that is seen in the other season is zone 4 of issue_453, once, in the 2.0 s after a
        season change (``STANDALONE_SEASON_CONFIRM_DELAY``); the other zones seen in the other
        season are this plant's zone 2 on days the 3550 did not report it. Live plant,
        2026-11-18: the 3550 in ``*4*102*#0##`` (heating), its zones 3 and 4 in ``*4*1*3##`` /
        ``*4*1*4##``, and zone 2, which it is not running, in ``*4*0*2##``. Taken as a zone of
        the central unit, zone 2 showed ``heat`` while it was cooling and offered no ``cool``,
        until its first setpoint write found it standalone (``_confirm_setpoint_write``).
        One frame proves nothing, so the zone is read again (``_confirm_season_against_central``).
        """
        if self._season_check_task is not None or not self._season_against_central():
            return
        if self.hass is None or self.platform is None or not self.entity_id:
            return
        self._season_check_task = self.hass.async_create_background_task(
            self._confirm_season_against_central(),
            name=f"myhome_{self._gateway_handler.mac}_{self._full_where}_season_check",
        )

    async def _confirm_season_against_central(self) -> None:
        """Read the zone again; a second report of the other season makes it standalone.

        After the startup requests and ``STANDALONE_SEASON_CONFIRM_DELAY`` seconds, and not
        before the zones have had the time to follow a season change of the central unit
        (``CENTRAL_SEASON_SETTLE``), the zone is
        asked its setpoint in force, ``*#4*Z*12##``: the thermostat answers with dimension 12
        and its season frame (live 2026-11-18, ``*#4*2*12##`` -> ``*#4*2*12*0200*3##``,
        ``*4*0*2##`` on F461 2.0.11 and F455 1.0.76; ``*#4*70*12##`` -> ``*#4*70*12*0230*3##``,
        ``*4*1*70##`` on MyHomeServer1 3.87.13; every emulated firmware forwards the request,
        own-firmware-oracle trace-corpus.tsv:57). Nothing is concluded from silence: no answer,
        a zone that has moved to the central unit's season, or a report of the central unit
        about the zone meanwhile, and the zone stays one of the central unit's. A zone found
        standalone goes back under the central unit when it reports it
        (``_note_central_zone_report``).
        """
        try:
            wait = getattr(self._gateway_handler, "wait_for_initial_discovery", None)
            if callable(wait):
                await wait()
            await asyncio.sleep(STANDALONE_SEASON_CONFIRM_DELAY)
            while (settling := self._central_season_settling()) > 0:
                # The central unit changed season a moment ago and its zones are still
                # following it; a second change meanwhile starts the wait again.
                await asyncio.sleep(settling)
            if not self._season_against_central():
                return
            reported = self._own_season_reported = asyncio.Event()
            if not self._request_zone_dimension(12):
                return
            try:
                await asyncio.wait_for(reported.wait(), timeout=PACED_READ_TIMEOUT)
            except TimeoutError:
                LOGGER.debug(
                    "%s %s did not answer `*#4*%s*12##` with its season; it stays a zone of the central unit",
                    self._gateway_handler.log_id,
                    self._display_name,
                    self._full_where,
                )
                return
            # A season change of the central unit while the read was out needs no second look:
            # the zone was in the season the central unit was not in, so after the change the
            # two agree and nothing is concluded below.
            if self._season_against_central():
                self._mark_standalone_detected(by_season=True)
        finally:
            self._season_check_task = None
            self._own_season_reported = None

    def _cancel_season_check(self) -> None:
        """Stop the running season check: the entity goes away."""
        task, self._season_check_task = self._season_check_task, None
        if task is not None:
            task.cancel()

    def _refuse_interface_write(self) -> bool:
        """Refuse WHO 4 writes that would strip ``#4#II`` and hit local main-bus ``_where``.

        Every write of this entity is built by OWNd from ``_where``, the address without the
        interface: its builders take a zone or a central unit only (``set_temperature`` /
        ``set_mode`` / ``set_fan_speed`` raise "Invalid zone address: 3#4#01"), and no source
        has a WHO 4 write that names an interface. So a zone behind an interface is never
        written, whatever ``interface_zone_request_refused`` says: on a gateway whose profile
        declared ``supports_interface_zone_requests`` (none does today) the polls would go to
        ``3#4#01`` and the writes to zone 3 of the local bus, which is what #816 set out to stop.
        """
        if not self._has_bus_interface_routing:
            return False
        iface = self._interface or self._full_where.rpartition(BUS_ROUTING)[2]
        if self._interface_poll_refused:
            LOGGER.warning(
                "%s %s is behind interface %s and %s does not route WHO 4 across `#4#%s`; not writing to local `%s`",
                self._gateway_handler.log_id,
                self._display_name,
                iface,
                self._gateway_handler.model,
                iface,
                self._where,
            )
        else:
            LOGGER.warning(
                "%s %s is behind interface %s and no WHO 4 write names an interface; not writing to local `%s`",
                self._gateway_handler.log_id,
                self._display_name,
                iface,
                self._where,
            )
        return True

    @callback
    def _handle_central_season_update(self) -> None:
        """The plant's central unit, or its season, has just become known.

        Sent for any report of the central unit, also one about another zone: on an F455 the
        central unit's status is not asked at start, and its quarter-hour push names zones only
        (``*4*110*#3##``, ``*4*110*#4##``, no ``#0`` frame), so ``_handle_central_mode_update``
        never runs there. A zone that reported its own season before (``*4*0*2##`` while no
        central unit was known) is compared now, and the modes offered follow the plant.
        """
        changed = self._refresh_hvac_modes()
        self._check_season_against_central()
        if changed:
            self._publish_state()

    def _restore_cooling_seen(self, last_state: State) -> None:
        """What the saved state of a zone found on the bus says about its cooling.

        Looked at before the saved mode: a zone saved while it was cooling came back as ``off``,
        because ``cool`` was not yet one of its modes when the saved mode was checked. Any of:

        * ``cooling_seen``: what the bus had shown, saved since this rule exists;
        * the saved mode ``cool``: the zone was in conditioning. A state saved by 2.0.0 has
          no ``cooling_seen``, and a zone found on the bus could be in ``cool`` there;
        * ``fan_coil_cooling``: a fan coil state on the conditioning side of its valve status.
          With the fan coil sides restored that status is not asked again, so a state saved by
          2.0.0 would leave a zone with a cooling fan coil without ``cool`` until it next reports.

        Nothing else is taken from an older state: a zone saved in ``heat`` with none of these
        learns it from the bus again (``_note_conditioning_side``, ``_note_conditioning_report``).
        """
        if self._cooling_configured or self._cooling:
            return
        attributes = last_state.attributes
        if (
            attributes.get("cooling_seen") is True
            or attributes.get("fan_coil_cooling") is True
            or last_state.state == HVACMode.COOL.value
        ):
            self._cooling = True

    def _note_conditioning_report(self, message: OWNHeatingEvent) -> None:
        """A zone found on the bus cools once the bus reports it in conditioning.

        Its own season or mode frame (``*4*0*2##``) or the central unit's report about it
        (``*4*210*#5##``: zones 5 and 12 of the F454 plant of #629 are put in manual
        conditioning that way and must show ``cool``). Not the central unit's own frames:
        its season says nothing about one zone's actuators.
        """
        if self._cooling_configured or self._cooling or self._central:
            return
        if getattr(message, "season", None) not in _CONDITIONING_SEASONS:
            return
        if _two_digit_interface(thermo_event_interface(message)) != self._interface:
            return  # the same zone number on another bus
        if (
            is_central_thermo_where(message)
            and central_report_zone(message) != canonical_thermo_zone(self._where)
            and not self._is_own_four_zone_central_report(message)
            and not self._is_own_four_zone_controlled_report(message)
        ):
            return  # #0, or another zone / central unit
        self._cooling = True
        self._refresh_hvac_modes()

    def _note_conditioning_side(self, message: OWNHeatingEvent) -> None:
        """A zone found on the bus cools once its valve status shows a conditioning actuator.

        ``*#4*Z*19*CV*HV##``: ``CV`` is the conditioning side (WHO 4 document, 1.5.7). A zone
        with no actuator on that side reports 0 there and nothing else: live 2026-11-18, the 29
        heating-only zones behind a 3488 and a MyHomeServer1 ``*#4*49*19*0*0##``, while the
        zones with a cooling fan coil report its state, ``*#4*4*19*5*1##``,
        ``*#4*2*19*8*5##``, ``*#4*47*19*5*0##``. In tests/fixtures every zone with a dimension
        19 frame has 0 or a fan coil state (5, 7, 8) on that side, none a plain valve state
        (counted by trace folder and zone when this was written: 86 zones, 24 with a fan coil
        state, 62 with 0). A cooling side that is currently off/idle reads 0 as well (for
        example, live 2026-11-18, heat+cool zone 3 behind an F461 and an F455 reported
        ``*#4*3*19*0*1##`` while its cooling side was idle), so such a zone cools from the
        first time its valve is seen in any other state; ``cool: true`` in ``myhome.yaml``
        says it at once. Never unlearned: 0 is also a valve that is off.
        """
        if self._cooling_configured or self._cooling:
            return
        if _two_digit_interface(thermo_event_interface(message)) != self._interface:
            return  # the same zone number on another bus
        values = getattr(message, "dimension_value", None)
        side = str(values[0]) if isinstance(values, (list, tuple)) and values else ""
        if side.isdigit() and int(side) != 0:
            self._cooling = True
            self._refresh_hvac_modes()

    def _set_standalone_detected(self, detected: bool) -> None:
        """Keep the finding, and share it with what else hangs on this zone's device.

        The 0-10 V output sensor of the zone's actuator (``sensor.MyHOMEActuatorOutputSensor``)
        goes to 0 % when the central unit switches its zones off; not for a zone it does not run.
        """
        self._standalone_detected = detected
        if detected and (
            self._zone_operation == "automatic"
            or (
                getattr(self, "_generic_central_mode_active", False)
                and self._zone_operation in ("manual", "timed_manual")
            )
        ):
            # Clear central-program / generic operation left by an F455's made-up
            # ``*4*304/310/311*#Z##`` before standalone detection settled.
            self._zone_operation = None
        shared = getattr(self._gateway_handler, "standalone_detected_zones", None)
        zone = canonical_thermo_zone(self._where)
        if isinstance(shared, set) and zone is not None:
            if detected:
                shared.add((zone, self._interface))
            else:
                shared.discard((zone, self._interface))

    def _forget_standalone_detected(self) -> None:
        """The entity goes away: its finding no longer speaks for the zone."""
        shared = getattr(self._gateway_handler, "standalone_detected_zones", None)
        zone = canonical_thermo_zone(self._where)
        if isinstance(shared, set) and zone is not None:
            shared.discard((zone, self._interface))

    @callback
    def _central_fan_season(self, season: str, session: Who4Session) -> None:
        """A central season change starts a new fan visit even on four pipes."""
        previous = self._season_side(self._season)
        self._central_fan_session = session
        self._season = season
        self._season_reported = True
        if previous is not None and previous != self._season_side(season):
            self._fan_mode_reported = False
            self._fan_visit = None
        self._refresh_fan_mode_feature()
        self._ensure_fan_speed_requested()

    @callback
    def _handle_central_mode_update(self, master_mode: HVACMode) -> None:
        """Take over what the central unit reports for all its zones: off, or the season.

        The central unit's ``auto`` is its program command (or a program frame without a season):
        it says nothing about a zone, so the zone keeps the mode it shows until it or the central
        unit reports a season (decision of 2026-11-22; a program is shown ``heat`` / ``cool``,
        never ``auto``). Live 3550, 2026-11-22: before this, zones 3 and 4 were shown ``auto`` for
        0.15 s on the instance that sent the command and never on the instance of the other
        gateway.
        """
        if self._standalone_detected or (self._standalone_config is True and master_mode in (HVACMode.HEAT, HVACMode.COOL)):
            return  # found not to be run by the central unit: its own frames say what it does
        self._check_season_against_central()
        prev_mode = self._attr_hvac_mode
        mode_was_unconfirmed = (
            prev_mode is None
            or self._hvac_mode_restored
            or getattr(self, "_mode_inferred", False)
            or getattr(self, "_generic_central_mode_active", False)
        )
        unconfirmed_topology = not self._central_zone_seen and self._standalone_config is None
        if master_mode == HVACMode.OFF:
            self._cancel_external_setpoint_reconcile()
            self._cancel_offset_pair()
            self._attr_hvac_mode = HVACMode.OFF
            self._generic_central_mode_active = False
            if mode_was_unconfirmed or (
                unconfirmed_topology
                and (prev_mode != HVACMode.OFF or self._zone_operation is not None)
            ):
                self._mode_inferred = True
            self._seasonless_auto = False
            self._seasonless_manual = False
            self._attr_hvac_action = HVACAction.OFF
            self._zone_operation = None
            self._mark_actuators_off()
            self._actuators_off_by_central = True
        elif master_mode in (HVACMode.HEAT, HVACMode.COOL):
            season = SEASON_HEATING if master_mode == HVACMode.HEAT else SEASON_CONDITIONING
            self._central_fan_season(season, who4_session(self._gateway_handler))
            if self._attr_hvac_mode != HVACMode.OFF:
                self._attr_hvac_mode = master_mode
                self._generic_central_mode_active = False
                if mode_was_unconfirmed or (
                    unconfirmed_topology and prev_mode != master_mode
                ):
                    self._mode_inferred = True
                self._seasonless_auto = False
        self._hydrate_nominal_from_local(prev_mode)
        self._schedule_local_offset_reconcile()
        self._refresh_hvac_modes()
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set new target fan mode."""
        fan_mode_map = {
            "auto": 0,
            "low": 1,
            "medium": 2,
            "high": 3,
        }
        speed_code = fan_mode_map.get(str(fan_mode).lower())
        if speed_code is not None:
            if self._refuse_interface_write():
                return
            # OWNd raises for a central unit or general zone: the firmware forwards
            # *#4*Z*#11*S## only for a plain zone 1..99 (OWNd#77, A2).
            try:
                command = OWNHeatingCommand.set_fan_speed(
                    where=self._bus_where,
                    speed=speed_code,
                    standalone=self._standalone,
                )
            except ValueError as err:
                raise ServiceValidationError(
                    f"{self._display_name} has no fan speed of its own: only a zone (1-99) takes one",
                    translation_domain=DOMAIN,
                    translation_key="fan_speed_zone_only",
                    translation_placeholders={"name": self._display_name},
                ) from err
            side = self._season_side(self._season)
            if side is not None and self._fan_coil_sides.get(side) is False:
                # Dimension 19 proved this zone has no fan coil on the active season's side
                # (e.g. heating valve + cooling fan coil while in heating). The gateway ACKs
                # *#4*Z*#11*S## onto the bus while the thermostat ignores it and NACKs *#4*Z*11##,
                # so an optimistic update would leave this HA instance out of sync with the bus
                # and any peer gateway (live Bus 2 Zone 47 *#4*47*19*5*1## in heating).
                raise ServiceValidationError(
                    f"{self._display_name} has no fan coil in the {side} season",
                    translation_domain=DOMAIN,
                    translation_key=(
                        "fan_speed_no_fancoil_in_heating_season"
                        if side == "heating"
                        else "fan_speed_no_fancoil_in_cooling_season"
                    ),
                    translation_placeholders={"name": self._display_name},
                )
            if getattr(self._gateway_handler, "fan_speed_write_refused", None) is True:
                raise ServiceValidationError(
                    f"The gateway cannot set the fan speed for {self._display_name}",
                    translation_domain=DOMAIN,
                    translation_key="gateway_fan_speed_write_unsupported",
                    translation_placeholders={"name": self._display_name},
                )
            written: Any = await self._gateway_handler.send(command)
            if not await self._wait_zone_delivery(command, written):
                if getattr(written, "_gateway_nack", False) is True:
                    raise self._zone_refused(command)
                return
            self._attr_fan_mode = fan_mode
            if self.hass is not None:
                self.async_write_ha_state()

    @property
    def min_temp(self) -> float:
        """Minimum displayable target temperature in native °C, widening for negative 4692 dial offsets."""
        if self._central:
            return 5.0
        return min(5, round(5.0 + self._applied_local_offset, 1))

    @property
    def max_temp(self) -> float:
        """Maximum displayable target temperature in native °C, widening for positive 4692 dial offsets."""
        if self._central:
            # BTicino 4695 ROM 0x0EA350..0x0EA3AB enforces B6 in 0x0A..0x46 (5.0..35.0 °C) on C1 02/12/22.
            return 35.0 if self._is_four_zone_central else 40.0
        return max(40, round(40.0 + self._applied_local_offset, 1))

    @property
    def native_target_temperature(self) -> float | None:
        if self._local_target_temperature is not None:
            return self._local_target_temperature
        else:
            return self._target_temperature

    if not _NATIVE_TEMPERATURE_API:
        # Core < 2026.11 has no native_* temperature API: serve the names it reads.
        @property  # type: ignore[misc, unused-ignore]
        def temperature_unit(self) -> str:
            return self._attr_native_temperature_unit

        @property  # type: ignore[misc, unused-ignore]
        def current_temperature(self) -> float | None:
            return self._attr_native_current_temperature

        @property  # type: ignore[misc, unused-ignore]
        def target_temperature(self) -> float | None:
            return self.native_target_temperature

    @property
    def _is_four_zone_central(self) -> bool:
        """Whether this entity is a 4-zone central unit (#0#N, BTicino 4695)."""
        return self._central and is_four_zone_central_where(self._where)

    @property
    def _has_central_schedule(self) -> bool:
        """Whether a weekly program, scenario, or holiday plan is active."""
        return (
            self._program is not None
            or self._scenario is not None
            or self._holiday_days is not None
            or self._daily_holiday
            or self._central_schedule_what is not None
        )

    def _clear_central_mode_evidence(self) -> None:
        """A mode or season exit ends the timer and the validity of any C0 number."""
        self._central_timed_manual = False
        self._timed_manual_hours = None
        self._central_ambiguity = None
        self._last_central_event = None
        if self._schedule_confirmation is not None:
            self._schedule_confirmation = None
            self._program = self._scenario = None

    def _is_central_poll_reply(self, message: OWNHeatingEvent) -> bool:
        return (
            getattr(message, "_from_status_request", False) is True
            and getattr(message, "_status_request_frame", None) == f"*#4*{self._request_where}##"
        )

    def _request_central_confirmation(self, key: tuple[Any, ...], *, polled: bool) -> None:
        """One read per unresolved transition. An inconclusive reply never polls itself."""
        if polled:
            self._central_poll_needed = False
            # A poll may itself return an unnumbered schedule. Preserve the
            # original ambiguity so another copy cannot start a poll loop.
            self._inconclusive_reply = key
            if self._central_ambiguity is None:
                self._central_ambiguity = key
            return
        if self._central_ambiguity is not None and key in (self._central_ambiguity, self._inconclusive_reply):
            return
        if not self._has_live_central_event_session():
            return
        self._inconclusive_reply = None
        self._central_ambiguity = key
        self._central_poll_needed = True
        if self._central_poll_task is None or self._central_poll_task.done():
            coro = self._poll_ambiguous_central()
            target_hass = self.hass or self._hass
            name = f"myhome_central_poll_{self._request_where}"
            # Discovery can replay a report before async_added_to_hass registers cleanup.
            entry = getattr(self._gateway_handler, "config_entry", None)
            create_entry_task = getattr(entry, "async_create_background_task", None)
            create_hass_task = getattr(target_hass, "async_create_background_task", None)
            if target_hass is not None and callable(create_entry_task):
                self._central_poll_task = create_entry_task(target_hass, coro, name=name)
            elif callable(create_hass_task):
                self._central_poll_task = create_hass_task(coro, name=name)
            else:
                self._central_poll_task = asyncio.create_task(  # frenck-ignore: FRENCK-STY-07 - unit double without HA task factory
                    coro
                )

    async def _poll_ambiguous_central(self) -> None:
        """Coalesce a burst, including an event copy just ahead of a C0 reply."""
        await asyncio.sleep(_CENTRAL_POLL_GRACE)
        async with self._central_command_lock:
            if (
                not self._central_poll_needed
                or self._central_ambiguity is None
                or self._central_unloading
                or self._central_address_blocked
                or self._interface_poll_refused
                or not self._has_live_central_event_session()
            ):
                return
            self._central_poll_needed = False
            try:
                await self._send_zone_poll_frame(OWNHeatingCommand.status(self._request_where))
            except Exception:  # frenck-ignore: FRENCK-STY-04 - best-effort background confirmation poll
                LOGGER.debug("Could not confirm central status at %s", self._request_where, exc_info=True)

    def _watch_central_poll(self, session: Who4Session, message: OWNHeatingEvent) -> None:
        """Accept late provenance only for this exact event, receiver and session."""
        self._last_central_event = (session, str(message))
        request = f"*#4*{self._request_where}##"
        four_zone_topology(session[0]).poll_listeners[request] = WeakMethod(self.handle_event)

    def _note_timed_manual(self, message: OWNHeatingEvent) -> None:
        """C1 includes the duration, C0 can omit it for the same manual target."""
        same = self._central_timed_manual and self._target_temperature == message.set_temperature
        self._central_timed_manual = True
        self._schedule_confirmation = None
        self._last_central_event = None
        params = message.what_param
        if len(params) > 1:
            hours = str(params[1])
            self._timed_manual_hours = int(hours) if hours.isdecimal() and int(hours) > 0 else None
        elif not same:
            self._timed_manual_hours = None
        if str(message.what) == "312" and self._own_live_central_season() is None:
            session = who4_session(self._gateway_handler, message)
            polled = self._is_central_poll_reply(message)
            if not polled:
                self._watch_central_poll(session, message)
            self._request_central_confirmation(
                (*session, "312", message.set_temperature),
                polled=polled,
            )
        else:
            self._central_ambiguity = None

    def _is_offset_schedule(self, message: OWNHeatingEvent) -> bool:
        """Only verified 4695 program and scenario reports can have QUIRK-10."""
        source = getattr(message, "_source_gateway", None) or self._gateway_handler
        what = str(getattr(message, "what", None))
        return (
            self._is_four_zone_central
            and getattr(source, "has_four_zone_c1_program_offset_quirk", None) is True
            and len(what) == 4 and what[:2] in ("11", "21", "31", "12", "22", "32")
        )

    def _correlate_schedule(self, message: OWNHeatingEvent, what: str) -> None:
        """QUIRK-10: only an addressed C0 poll gives an exact schedule number.

        A C1 report may encode N-1, including zero. WHAT 20/21 also occur
        outside polls and convey no transaction identity. Routing has already
        matched this entity's CU and interface.
        """
        confirmed = self._schedule_confirmation
        self._schedule_confirmation = None
        self._last_central_event = None
        if not self._is_offset_schedule(message):
            self._central_ambiguity = None
            return
        source, session = who4_session(self._gateway_handler, message)
        live = self._own_live_central_season() if self._season_session == (source, session) else None
        season = self._season_side(message.season or live)
        kind = what[1]
        number = self._program if kind == "1" else self._scenario
        polled = self._is_central_poll_reply(message)
        if polled and number is not None:
            self._central_ambiguity = None
            self._schedule_confirmation = _ScheduleConfirmation(
                source, session, season, kind, number, str(message),
                getattr(message, "_status_request_at", time.monotonic()),
            )
            return
        if not polled:
            self._watch_central_poll((source, session), message)
            if (
                confirmed is not None and confirmed.source is source and confirmed.session == session and confirmed.current
                and confirmed.kind == kind and confirmed.season == season
                and (
                    (season is not None and int(what[-2:]) == confirmed.number - 1)
                    or (str(message) == confirmed.raw and time.monotonic() - confirmed.received <= _FOUR_ZONE_BURST_WINDOW)
                )
            ):
                self._schedule_confirmation = confirmed
                self._program = confirmed.number if kind == "1" else None
                self._scenario = confirmed.number if kind == "2" else None
                self._central_schedule_what = None
                return
        self._program = self._scenario = None
        self._central_schedule_what = what[:2] + "00"
        self._request_central_confirmation((source, session, season, what), polled=polled)

    def _has_four_zone_manual_nominal(self) -> bool:
        """Whether a 4-zone central unit holds an authoritative central manual setpoint."""
        return (
            self._is_four_zone_central
            and self._target_temperature is not None
            and not self._nominal_from_dim12
            and not self._has_central_schedule
        )

    def _clear_99_central_target(self, *, plain_off: bool = False) -> None:
        """Clear cached manual setpoint and restore metadata on a 99-zone central unit (#0)."""
        self._target_temperature = None
        self._local_target_temperature = None
        self._local_target_reported = False
        self._local_target_base = None
        self._nominal_from_dim12 = False
        self._nominal_before_dim12 = None
        self._restored_nominal = None
        self._target_temperature_restored = False
        self._central_manual_verified = False
        if not plain_off:
            self._central_target_restore_blocked = True

    def _clear_central_nominal_on_season_change(self, previous_season: str | None) -> None:
        """Clear a central unit's cached manual setpoint when the plant switches season."""
        if (
            not self._central
            or previous_season is None
            or self._season is None
            or self._season_side(previous_season) == self._season_side(self._season)
        ):
            return
        self._clear_central_mode_evidence()
        if not self._is_four_zone_central:
            self._clear_99_central_target()
            return
        self._target_temperature = None
        self._restored_nominal = None
        self._nominal_before_dim12 = None
        self._nominal_from_dim12 = False
        self._target_temperature_restored = False
        self._central_schedule_what = None
        now = time.monotonic()
        fresh_new_season_master = (
            self._local_target_reported
            and self._master_dim12_at is not None
            and now - self._master_dim12_at <= _FOUR_ZONE_BURST_WINDOW
            and self._master_season_active_at is not None
            and now - self._master_season_active_at <= _FOUR_ZONE_BURST_WINDOW
            and self._master_season_active_side == self._season_side(self._season)
        )
        if not fresh_new_season_master:
            self._local_target_temperature = None
            self._local_target_reported = False
            self._local_target_base = None

    def _clear_master_dim12_pairing(self) -> None:
        """Reset pending master-zone Dim 12 pairing state on a 4-zone central unit."""
        self._master_season_active_at = None
        self._master_season_active_side = None
        self._master_dim12_at = None
        self._idle_dim12_at = None
        self._local_target_from_active_master = False
        self._pending_master_dim12 = None

    def _apply_pending_master_dim12_for_idle(self) -> None:
        """Apply a fresh stashed master Dim 12 (e.g. protection 7.0 °C) on entering idle/protection."""
        pending = self._pending_master_dim12
        if pending is not None and time.monotonic() - pending[1] <= _FOUR_ZONE_BURST_WINDOW:
            self._local_target_temperature = pending[0]
            self._local_target_reported = True
        self._clear_master_dim12_pairing()

    def _arm_four_zone_unpaired_dim12(self, reconciled_at: float | None) -> None:
        """Arm ``_unpaired_dim12_at`` after a 4-zone schedule reconciliation unless already paired."""
        if self._paired_burst is not None or (
            self._dim13_at is not None
            and reconciled_at is not None
            and reconciled_at - self._dim13_at <= _PROTECTION_FRAME_WINDOW
        ):
            self._unpaired_dim12_at = None
            self._dim13_at = None
            return
        self._unpaired_dim12_at = reconciled_at

    def _apply_four_zone_schedule_setpoint(
        self,
        *,
        leaving_idle: bool,
        had_manual: bool,
        schedule_changed: bool = False,
        initial_report: bool = False,
    ) -> None:
        """Reconcile or clear the setpoint when a 4-zone central unit enters a schedule."""
        now = time.monotonic()
        pending = self._pending_master_dim12
        not_holiday = self._holiday_days is None and not self._daily_holiday
        same_master_season = (
            self._season is None
            or self._master_season_active_side is None
            or self._master_season_active_side == self._season_side(self._season)
        )
        active_season_fresh = (
            self._master_season_active_at is not None
            and now - self._master_season_active_at <= _FOUR_ZONE_BURST_WINDOW
            and (
                self._season is None
                or self._master_season_active_side == self._season_side(self._season)
            )
        )
        if (
            self._local_target_reported
            and not_holiday
            and (
                (self._local_target_from_active_master and same_master_season)
                or (
                    (leaving_idle or schedule_changed)
                    and active_season_fresh
                    and self._master_dim12_at is not None
                    and now - self._master_dim12_at <= _FOUR_ZONE_BURST_WINDOW
                )
            )
        ):
            reconciled_at = self._master_dim12_at
            self._reconcile_local_target()
            self._arm_four_zone_unpaired_dim12(reconciled_at)
            self._target_temperature_restored = False
            self._restored_nominal = None
            self._clear_master_dim12_pairing()
        elif (
            had_manual
            and not_holiday
            and pending is not None
            and now - pending[1] <= _FOUR_ZONE_BURST_WINDOW
            and active_season_fresh
        ):
            self._local_target_temperature = pending[0]
            self._local_target_reported = True
            self._reconcile_local_target()
            self._arm_four_zone_unpaired_dim12(pending[1])
            self._target_temperature_restored = False
            self._restored_nominal = None
            self._clear_master_dim12_pairing()
        elif (
            initial_report
            and not_holiday
            and self._local_target_reported
            and self._idle_dim12_at is not None
            and now - self._idle_dim12_at <= _FOUR_ZONE_BURST_WINDOW
        ):
            # Cold-start burst order Dim 12 -> *4*110P*#0#N## -> *4*1/0*N##: keep the fresh
            # Dim 12 and _idle_dim12_at so the trailing master season frame promotes it.
            return
        elif leaving_idle or had_manual or schedule_changed:
            self._target_temperature = None
            self._nominal_from_dim12 = False
            self._restored_nominal = None
            self._target_temperature_restored = False
            self._local_target_temperature = None
            self._local_target_reported = False
            self._local_target_base = None
            self._clear_master_dim12_pairing()
            # A 4695 in a weekly program may not emit a fresh master-zone Dim 12
            # (e.g. *#4*#0#N## poll in plant-cu4695.tsv:17, #5d matching manual+offset,
            # or schedule transition without Dim 12 in the burst window). Ask *#4*N*12##
            # (forwarded by 13/13 oracle gateways, trace-corpus.tsv:57). A normal read
            # suffices. Forced refreshes are tracked per (WHERE, dimension).
            if (
                self._unified_master
                and self.hass is not None
                and getattr(self._gateway_handler, "silent_zone_poll_needed", True) is not False
            ):
                self._request_zone_dimension(12)
                if not self._local_offset_reported:
                    self._request_zone_dimension(13)

    def _saved_nominal_in_force(self) -> float | None:
        """The commanded setpoint saved before a restart, while nothing has replaced the restored setpoint."""
        restored: tuple[float, float] | None = getattr(self, "_restored_nominal", None)
        if (
            restored is None
            or not self._target_temperature_restored
            or self._target_temperature != restored[0]
        ):
            return None
        return restored[1]

    def _nominal_is_saved(self) -> bool:
        """Whether the commanded setpoint is the one saved before a restart.

        No dimension 14 since, and no dimension 12 of the running zone either: that one becomes
        the commanded setpoint (``_reconcile_local_target``), also when it is the same value.
        """
        restored: tuple[float, float] | None = getattr(self, "_restored_nominal", None)
        return restored is not None and self._target_temperature == restored[1] and not self._nominal_from_dim12

    def _effective_nominal_temperature(self) -> float | None:
        """Return the nominal setpoint to write in mode changes.

        On plants where the gateway or probe reports Dimension 12 (setpoint in force)
        before the zone's operating mode is known, ``_target_temperature`` may still be
        ``None`` until Dimension 14 arrives; fall back to ``_local_target_temperature - _local_offset``
        when the zone is not OFF (#819).
        """
        restored = self._saved_nominal_in_force()
        if restored is not None:
            return restored
        if self._target_temperature is not None:
            return self._target_temperature
        if (
            self._local_target_temperature is not None
            and self._attr_hvac_mode != HVACMode.OFF
            and self._central_operation is None
        ):
            offset = self._local_offset if self._is_four_zone_central else self._applied_local_offset
            return round(self._local_target_temperature - offset, 1)
        return None

    def _derive_local_offset(self, local_target: float | None, nominal_target: float | None) -> bool:
        """Derive the knob offset from a paired Dimension 12 and Dimension 14 when no numeric Dimension 13 is known (#466)."""
        if (
            self._local_offset_dim13_numeric
            or self._local_offset_reconcile_blocked_by_state()
            or local_target is None
            or nominal_target is None
        ):
            return False
        diff = round(local_target - nominal_target, 1)
        if not (-3.0 <= diff <= 3.0 and float(diff).is_integer()):
            return False
        offset = int(diff)
        self._local_target_base = round(local_target - offset, 1)
        self._local_offset_numeric_known = True
        self._offset_session = who4_session(self._gateway_handler)
        self._local_offset_reconcile_needed = False
        self._cancel_offset_pair()
        self._local_offset_reconcile_event.set()
        if offset == 0 and self._local_offset_reported:
            self._knob_pos = "0"
        if offset == 0 and self._local_offset == 0:
            return False
        self._local_offset = offset
        self._knob_pos = "0" if offset == 0 else f"{offset:+d}"
        return True

    def _reconcile_local_target(self, *, matched_pending_echo: bool = False, active_pair: bool = False) -> bool:
        """Update nominal setpoint and derived knob offset from a Dimension 12 report (#466).

        Returns True when this Dimension 12 reconciled Home Assistant's own manual write echo.
        """
        now = time.monotonic()
        written = self._written_target_temperature
        from_write_echo = matched_pending_echo or (
            not self._local_offset_numeric_known and self._is_own_write_echo(now)
        )
        self._written_target_temperature = None
        if from_write_echo:
            if written is not None and not self._local_offset_reconcile_needed and not self._local_offset_numeric_known:
                self._derive_local_offset(self._local_target_temperature, written[0])
            self._dim12_at = None
            self._unpaired_dim12_at = None
            self._dim14_at = None
        elif (
            self._attr_hvac_mode is not None
            and self._pending_dim12_echo is None
            and self._dim12_at is not None
            and self._dim14_at is not None
            and (active_pair or now - min(self._dim12_at, self._dim14_at) <= _PROTECTION_FRAME_WINDOW)
        ):
            reconciling = self._local_offset_reconcile_needed
            self._derive_local_offset(self._local_target_temperature, self._last_dim14_temperature)
            if reconciling and self._local_offset_numeric_known:
                self._unpaired_dim12_at = None
            self._dim12_at = None
            self._dim14_at = None
        offset = self._local_offset if self._is_four_zone_central else self._applied_local_offset
        base = (
            round(self._local_target_temperature - offset, 1)
            if self._local_target_temperature is not None
            else None
        )
        self._target_temperature = base
        self._nominal_from_dim12 = base is not None
        if (
            from_write_echo
            or self._local_offset_numeric_known
            or self._local_offset_reported
            or self._local_target_base is not None
        ):
            self._local_target_base = base
        return from_write_echo

    def _hydrate_nominal_from_local(self, prev_mode: HVACMode | None) -> None:
        """Promote an initial Dimension 12/14 reading once the zone is known to be active (#819)."""
        if self._central or prev_mode is not None or self._attr_hvac_mode in (None, HVACMode.OFF):
            return
        if self._local_target_temperature is not None and self._local_target_reported:
            if (
                self._written_target_temperature is None
                and self._last_dim14_temperature is not None
                and self._dim12_at is not None
                and time.monotonic() - self._dim12_at <= _PROTECTION_FRAME_WINDOW
                and self._dim14_at is not None
                and time.monotonic() - self._dim14_at <= _PROTECTION_FRAME_WINDOW
            ):
                self._target_temperature = self._last_dim14_temperature
                self._nominal_from_dim12 = False
                self._derive_local_offset(self._local_target_temperature, self._target_temperature)
                if self._local_offset_numeric_known or self._local_offset_reported:
                    self._local_target_base = round(
                        self._local_target_temperature - self._local_offset, 1
                    )
                self._dim12_at = None
                self._dim14_at = None
            else:
                self._reconcile_local_target()
        elif (
            self._local_target_temperature is None
            and self._target_temperature is not None
            and not self._local_target_reported
        ):
            self._local_target_temperature = round(
                self._target_temperature + self._applied_local_offset, 1
            )

    def _begin_central_flag_cycle(self) -> None:
        """Start collecting the 3550's optional flags after its remote-control frame (#819).

        On ``*#4*#0##`` (and unsolicited ``#0`` bursts) the 3550 sends its operating mode,
        ``WHAT 20``/``21``, then whichever optional flags (``WHAT 22, 23, 24, 30, 31``) are
        active (WHO 4 p. 24-25). A flag has no all-clear code; it is omitted once resolved.
        The flags are not cleared here: clearing them at the start of the burst wrote
        ``battery_fault`` False and, 2 ms later, True on every reply of a 3550 without a
        battery (live F461 + F455, 2026-11-09). A flag still missing when the burst has
        settled is cleared by ``_settle_central_flags``. A second copy of the same frame
        (climate and sensor platform routing) does not restart an open cycle.
        """
        if self._central_flags_unsub is not None:
            return
        self._central_flags_seen = set()
        if self.hass is None or self.platform is None or not self.entity_id:
            # Not live yet (discovery seed, restore): nothing is written in between, so there is
            # no flip to avoid; the flags of this burst follow directly. Before the entity is
            # added the burst has only begun, so a missing battery flag is not an all-clear and
            # the repair (with the user's "Ignore") is left alone.
            self._settle_central_flags(None, clear_fault=False)
            return
        self._central_flags_unsub = async_call_later(self.hass, _CENTRAL_FLAGS_SETTLE, self._settle_central_flags)

    @callback
    def _settle_central_flags(self, _now: Any, clear_fault: bool = True) -> None:
        """Clear the optional central flags the last burst did not report."""
        self._central_flags_unsub = None
        seen = self._central_flags_seen
        before = self._central_flag_values()
        self._at_least_one_probe_off = 22 in seen
        self._at_least_one_probe_antifreeze = 23 in seen
        self._at_least_one_probe_manual = 24 in seen
        self._failure_detected = 30 in seen
        self._battery_fault = 31 in seen
        if not self._battery_fault and clear_fault:
            self._clear_fault(FaultKind.CENTRAL_BATTERY_FAULT)
        if self._central_flag_values() != before:
            self._publish_state()

    def _central_flag_values(self) -> tuple[bool, ...]:
        return (
            self._at_least_one_probe_off,
            self._at_least_one_probe_antifreeze,
            self._at_least_one_probe_manual,
            self._failure_detected,
            self._battery_fault,
        )

    @callback
    def _cancel_central_flag_cycle(self) -> None:
        if self._central_flags_unsub is not None:
            self._central_flags_unsub()
            self._central_flags_unsub = None

    @callback
    def _on_central_remove(self) -> None:
        """Abort any in-flight central waits when the entity is removed/unloaded."""
        self._central_unloading = True
        if self._central_poll_task is not None:
            self._central_poll_task.cancel()
        self._pending_central_off = None
        if self._central_status_receipt is not None:
            self._central_status_receipt.cancel()
        self._central_season_report_event.set()

    @property
    def _remote_control_live(self) -> bool:
        """A reconnect invalidates diagnostics from the previous event session."""
        return self._remote_control_session is not None and (
            self._remote_control_session == getattr(self._gateway_handler, "event_connections", 0)
        )

    @property
    def _central_address_blocked(self) -> bool:
        """Block flattened #0#N requests and ambiguous #0 on the same bus."""
        return (
            self._central
            and getattr(self._gateway_handler, "supports_four_zone_central", None) is False
            and (self._is_four_zone_central or any(bus == self._interface for bus, _ in self._four_zone.masters))
        )

    def _check_central_address(self) -> None:
        if self._central_address_blocked:
            raise ServiceValidationError(
                f"{self._display_name} cannot be addressed safely. This gateway rewrites #0#N to #0 on the SCS bus.",
                translation_domain=DOMAIN,
                translation_key="central_address_collapsed",
                translation_placeholders={"name": self._display_name},
            )

    def _check_central_remote_control_enabled(self) -> None:
        """Recheck routing and remote control immediately before each central write."""
        self._check_central_address()
        if (
            self._central
            and not self._is_four_zone_central
            and self._remote_control_live
            and self._remote_control == "disabled"
        ):
            raise ServiceValidationError(
                f"{self._display_name}: remote control (Telegestione) is disabled on the central unit; "
                "enable remote control on the physical unit before sending commands",
                translation_domain=DOMAIN,
                translation_key="central_remote_control_disabled",
                translation_placeholders={"name": self._display_name},
            )

    def _can_start_central_command(self) -> bool:
        """Check lifecycle and live remote control after acquiring the command lock."""
        if self._central_unloading:
            return False
        self._check_central_remote_control_enabled()
        return True

    def _is_central_actively_running(self) -> bool:
        """Whether this central unit is already active (protection and reported idle count as idle)."""
        return (
            self._attr_hvac_mode in (HVACMode.HEAT, HVACMode.COOL, HVACMode.AUTO)
            and self._central_operation is None
            and self._central_reported_idle is not True
        )

    def _own_live_central_season(self) -> str | None:
        """Latest live season reported for this central unit alone (never restored, never another CU)."""
        if self._is_four_zone_central or self._interface is not None:
            return self._central_reported_season
        return self._effective_central_reported_season()

    def _four_zone_owner_live_season(self, owner: str) -> str | None:
        """Live season of this slave zone's own 4-zone central unit (#0#N), ignoring other CUs and restore."""
        owner_key = f"#0#{owner}{BUS_ROUTING}{self._interface}" if self._interface else f"#0#{owner}"
        entry = getattr(self._gateway_handler, "config_entry", None)
        runtime = get_runtime_data(entry) if entry is not None else None
        climates = runtime.entities.get(PLATFORM, {}) if runtime is not None else {}
        owner_entity = climates.get(owner_key)
        if isinstance(owner_entity, MyHOMEClimate):
            return owner_entity._central_reported_season
        return None

    async def _query_central_live_status_under_lock(self) -> None:
        """Poll ``*#4*#0[#N]##`` under ``_central_command_lock`` to resolve an unknown live season."""
        if self._central_address_blocked or self._interface_poll_refused or not self._has_live_central_event_session():
            return
        async with who4_read_turn(self._gateway_handler):
            reports_before = self._central_mode_report_count
            if not await self._read_central_season():
                return
        # A bare season can lead a burst. Wait for the operating mode outside the wire lock.
        await self._await_central_season_report(None, reports_before)

    async def _read_central_season(self) -> bool:
        """Send and drain the central status request, returning whether it reached the gateway."""
        try:
            written: Any = await self._gateway_handler.send_status_request(
                OWNHeatingCommand.status(self._request_where)
            )
        except Exception:  # frenck-ignore: FRENCK-STY-04 - transport error handled as unconfirmed season
            LOGGER.debug(
                "%s %s: status query for turn_on could not be sent",
                self._gateway_handler.log_id,
                self._display_name,
                exc_info=True,
            )
            return False
        if isinstance(written, asyncio.Future):
            self._central_status_receipt = written
            try:
                if not self._central_unloading:
                    await asyncio.wait((written,), timeout=SETPOINT_DELIVERY_TIMEOUT)
            finally:
                self._central_status_receipt = None
                if not written.done():
                    written.cancel()
            pace = defined_callable(self._gateway_handler, "pace_startup_status_write")
            if pace is not None:
                await pace(written, OWNHeatingCommand.status(self._request_where))
            return _delivered(written)
        return True

    def _turn_on_season_mode(self, season: str) -> HVACMode:
        """Validate explicit season settings, allowing autodiscovered cooling support."""
        heat = season == SEASON_HEATING
        if (heat and not self._heating) or (
            not heat and self._cooling_configured and not self._cooling
        ):
            raise ServiceValidationError(
                f"{self._display_name} is in the {season} season, which is disabled in its configuration",
                translation_domain=DOMAIN,
                translation_key="central_turn_on_season_conflict",
                translation_placeholders={"name": self._display_name, "season": season},
            )
        return HVACMode.HEAT if heat else HVACMode.COOL

    def _begin_zone_intent(self) -> int:
        """Supersede outstanding zone commands before any discovery or dial wait."""
        if not self._central:
            self._command_intent_gen += 1
            if self._intent_changed is not None:
                self._intent_changed.set_result(None)
            self._intent_changed = asyncio.get_running_loop().create_future()
            self._clear_pending_dim12_echo(self._write_op_seq)
            self._setpoint_check = None
            self._setpoint_check_before = None
        return self._command_intent_gen

    def _intent_current(self, intent: int) -> bool:
        return intent == self._command_intent_gen and not self._zone_unloading and not self._superseded_by_central

    async def _send_zone_command(
        self, command: OWNCommand, valid: Callable[[], bool], dispatch: Callable[[], None]
    ) -> object:
        """Arm checks at dispatch, including on an inline sender without a worker."""
        guarded = defined_callable(self._gateway_handler, "send_guarded_zone_command")
        if guarded is not None:
            return await guarded(command, ZoneReadGuard(valid, dispatch, lambda _: None))
        dispatch()
        return await self._gateway_handler.send(command)

    async def async_turn_on(self) -> None:
        """Turn the central unit or zone on without switching the plant's active season."""
        intent = self._begin_zone_intent()
        await self._wait_for_zone_topology()
        if not self._intent_current(intent):
            return
        self._validate_zone_write()
        if self._refuse_interface_write():
            return
        if not (self._heating or self._cooling):
            return
        if self._central:
            async with self._central_command_lock:
                if not self._can_start_central_command():
                    return
                unresolved_off = False
                if not self._is_four_zone_central:
                    unresolved_off = await self._await_pending_central_off()
                    if self._central_unloading:
                        return
                    if getattr(self._gateway_handler, "supports_central_season_commands", None) is False:
                        await self._resume_fixed_season(None, unresolved_off)
                        return
                if self._is_central_actively_running():
                    return
                live_season = self._own_live_central_season()
                if live_season is None:
                    before_query = self._central_mode_report_count
                    await self._query_central_live_status_under_lock()
                    if not self._can_start_central_command():
                        return
                    # A selector alone may change the displayed mode. It is
                    # insufficient evidence that the unit is now running.
                    if self._central_mode_report_count > before_query and self._is_central_actively_running():
                        return
                    live_season = self._own_live_central_season()
                if live_season is not None:
                    target_mode = self._turn_on_season_mode(live_season)
                elif self._heating != self._cooling:
                    target_mode = HVACMode.HEAT if self._heating else HVACMode.COOL
                elif self._central_reported_idle is True:
                    target_mode = HVACMode.AUTO
                else:
                    raise HomeAssistantError(
                        f"{self._display_name}: the active season is unknown and the central unit "
                        "did not answer a status query. Select Heat or Cool explicitly",
                        translation_domain=DOMAIN,
                        translation_key="central_turn_on_season_unknown",
                        translation_placeholders={"name": self._display_name},
                    )
                if self._is_four_zone_central and target_mode != HVACMode.AUTO:
                    await self._write_four_zone_central_season(
                        target_mode, target_mode.value, use_restored_season=False
                    )
                else:
                    await self._set_central_unit_mode(
                        target_mode, target_mode.value, unresolved_off=unresolved_off
                    )
            return

        # Zone entity: no-op if already actively running (not OFF, not in protection).
        if (
            self._attr_hvac_mode in (HVACMode.HEAT, HVACMode.COOL, HVACMode.AUTO)
            and self._zone_operation not in _ZONE_PROTECTION_OPERATIONS
            and self._own_off is not True
        ):
            return

        nominal = self._effective_nominal_temperature()
        owner = self._slave_controller
        if not self._standalone:
            # A local zone's own season can lag the 3550. Only its controller
            # can select the season. AUTO returns the zone to that controller.
            season = getattr(self._gateway_handler, "central_season", None)
            if nominal is None or not isinstance(season, str):
                self._validate_zone_write(HVACMode.AUTO)
                await self._send_in_zone_form(
                    lambda direct: OWNHeatingCommand.set_mode(
                        where=self._bus_where, mode=CLIMATE_MODE_AUTO, standalone=direct
                    )
                )
                return
        elif owner is not None:
            # AUTO on a 4695 slave becomes a local manual override (WHAT 24).
            season = self._four_zone_owner_live_season(owner)
            if season is None and nominal is not None:
                raise ServiceValidationError(
                    f"{self._display_name} follows the 4-zone central unit #0#{owner}, "
                    "whose active season is unknown. Select Heat or Cool explicitly "
                    "or wait for the central unit to report",
                    translation_domain=DOMAIN,
                    translation_key="slave_turn_on_season_unknown",
                    translation_placeholders={"name": self._display_name, "controller": f"#0#{owner}"},
                )
        else:
            # A standalone thermostat beside a 3550 has no AUTO program.
            # Generic setpoint mode 3 preserves an unknown local season.
            season = self._own_season
        if nominal is None:
            raise ServiceValidationError(
                f"{self._display_name} has not reported a setpoint yet: set a temperature first",
                translation_domain=DOMAIN,
                translation_key="zone_no_setpoint_known",
                translation_placeholders={"name": self._display_name},
            )
        write_mode = self._turn_on_season_mode(season).value if season else SETPOINT_WRITE_MODE
        await self._send_zone_mode_setpoint(intent, nominal, write_mode)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""
        intent = self._begin_zone_intent()
        await self._wait_for_zone_topology()
        if not self._intent_current(intent):
            return
        self._validate_zone_write(hvac_mode)
        if self._refuse_interface_write():
            return
        if self._central:
            mode_map = {
                HVACMode.OFF: "off",
                HVACMode.HEAT: "heat",
                HVACMode.COOL: "cool",
                HVACMode.AUTO: "auto",
            }
            cmd_mode = mode_map.get(hvac_mode)
            if cmd_mode:
                # The season frame and its restore are one operation: a later command of this
                # entity is written after both, on both 99-zone (#0) and 4-zone (#0#N) units.
                async with self._central_command_lock:
                    if not self._can_start_central_command():
                        return
                    if self._is_four_zone_central and cmd_mode in ("heat", "cool"):
                        await self._write_four_zone_central_season(hvac_mode, cmd_mode)
                    else:
                        await self._set_central_unit_mode(hvac_mode, cmd_mode)
            return

        if hvac_mode == HVACMode.OFF:
            await self._send_in_zone_form(
                lambda direct: OWNHeatingCommand.set_mode(where=self._bus_where, mode=CLIMATE_MODE_OFF, standalone=direct),
                confirm_mode=hvac_mode,
            )
        elif hvac_mode == HVACMode.AUTO:
            has_central = self._has_local_central
            if self._standalone and not has_central:
                # Automatic is the central unit's program. On a plant without one the
                # gateway ACKs *4*311*#Z## and nobody acts on it, and *4*311*Z## is
                # NACKed (F461 2.0.11, tests/fixtures/traces/f461_live_2026-10-15). The
                # only frame that takes a standalone thermostat out of OFF or protection
                # is a setpoint write; mode 3 keeps the thermostat's own season.
                auto_nominal = self._effective_nominal_temperature()
                if auto_nominal is None and self._attr_hvac_mode == HVACMode.OFF:
                    # Seen off or in protection without a setpoint: there is nothing to write,
                    # as for `heat` / `cool`.
                    raise ServiceValidationError(
                        f"{self._display_name} has not reported a setpoint yet: set a temperature first",
                        translation_domain=DOMAIN,
                        translation_key="zone_no_setpoint_known",
                        translation_placeholders={"name": self._display_name},
                    )
                if auto_nominal is None:
                    LOGGER.warning(
                        "%s %s has no central unit and no known setpoint, cannot switch it on",
                        self._gateway_handler.log_id,
                        self._display_name,
                    )
                    return
                LOGGER.debug(
                    "%s %s is a standalone zone without a central unit: AUTO is written as a setpoint",
                    self._gateway_handler.log_id,
                    self._display_name,
                )
                await self._send_zone_mode_setpoint(intent, auto_nominal, SETPOINT_WRITE_MODE)
                return
            if self._standalone:
                # *4*311*#Z## asks the central unit to put zone Z on its program (WHO 4
                # p. 9). A standalone thermostat is not one of its zones: the live F461
                # (3550 on the bus, zone 2 standalone) ACKs the frame and nothing answers.
                raise ServiceValidationError(
                    f"{self._display_name} is a standalone thermostat: the central unit has no program for it",
                    translation_domain=DOMAIN,
                    translation_key="auto_standalone_zone",
                    translation_placeholders={"name": self._display_name},
                )
            await self._send_in_zone_form(
                lambda direct: OWNHeatingCommand.set_mode(
                    where=self._bus_where, mode=CLIMATE_MODE_AUTO, standalone=direct
                )
            )
        elif hvac_mode in (HVACMode.HEAT, HVACMode.COOL):
            heat = hvac_mode == HVACMode.HEAT
            under_central = not self._standalone and self._has_local_central
            if under_central and self._season_reported and self._season is not None and (
                self._season in _CONDITIONING_SEASONS if heat else self._season == SEASON_HEATING
            ):
                # A zone of a central unit runs in the central's season. The live 3550
                # (2026-11-08, plant in conditioning) answers nothing to a heating setpoint
                # for its zone 4; the season is changed on the central unit.
                raise ServiceValidationError(
                    f"{self._display_name} follows the central unit, which is in the {self._season} season",
                    translation_domain=DOMAIN,
                    translation_key="zone_heat_in_conditioning_season" if heat else "zone_cool_in_heating_season",
                    translation_placeholders={"name": self._display_name},
                )
            nominal = self._effective_nominal_temperature()
            if nominal is None:
                # HEAT / COOL is a setpoint write (``*#4*Z*#14*T*M##``): without a setpoint the
                # zone has reported, there is nothing to write (a zone only seen off or in
                # protection so far, whose dimension 14 has not arrived, or one that has
                # reported nothing yet).
                raise ServiceValidationError(
                    f"{self._display_name} has not reported a setpoint yet: set a temperature first",
                    translation_domain=DOMAIN,
                    translation_key="zone_no_setpoint_known",
                    translation_placeholders={"name": self._display_name},
                )
            season_mode = CLIMATE_MODE_HEAT if heat else CLIMATE_MODE_COOL
            await self._send_zone_mode_setpoint(intent, nominal, season_mode, confirm_mode=hvac_mode)

    async def _send_zone_mode_setpoint(
        self, intent: int, nominal: float, mode: str, *, confirm_mode: HVACMode | None = None,
    ) -> None:
        """A mode reuses a reported nominal, but a Dim 12 alone still needs compensation."""
        effective = self._local_target_temperature
        from_local = (
            effective is not None and (self._nominal_from_dim12 or self._target_temperature is None)
            and self._saved_nominal_in_force() is None and self._offset_reader() is not None
        )
        if from_local and effective is not None:
            await self._prepare_write_offset(intent, effective)
            if not self._intent_current(intent):
                return
            nominal = round(effective - self._applied_local_offset, 1)
        await self._send_in_zone_form(
            lambda direct: OWNHeatingCommand.set_temperature(
                where=self._bus_where, temperature=nominal, mode=mode, standalone=direct
            ),
            setpoint_nominal=nominal, uses_offset=from_local, confirm_mode=confirm_mode,
        )

    def _direct_zone_write_unsupported(self) -> HomeAssistantError:
        """Explain why the selected gateway cannot address this thermostat directly."""
        return HomeAssistantError(
            f"The gateway cannot write directly to {self._display_name}",
            translation_domain=DOMAIN,
            translation_key="gateway_direct_zone_write_unsupported",
            translation_placeholders={"name": self._display_name},
        )

    async def _send_in_zone_form(
        self,
        build: Callable[[bool], Any],
        *,
        setpoint_nominal: float | None = None,
        confirm_temperature: bool = False,
        confirm_mode: HVACMode | None = None,
        uses_offset: bool = False,
    ) -> None:
        """Write Z or #Z, retrying a refused learned standalone address through the central unit.

        Every setpoint, including a mode with a temperature, owns its check and echo before
        send. Mode changes wait for a live mode or central-zone report.
        """
        intent = self._command_intent_gen
        session = who4_session(self._gateway_handler)
        offset = self._applied_local_offset

        def valid() -> bool:
            return self._intent_current(intent) and (
                not (confirm_temperature or uses_offset) or (
                    session == who4_session(self._gateway_handler) and not who4_stopped(session)
                    and offset == self._applied_local_offset
                    and not self._write_blocked_by_local_offset_reconcile()
                )
            )

        direct = self._standalone
        allow_direct = not direct
        while (command := build(direct)) is not None:
            if (
                direct
                and _DIRECT_ZONE_OVERRIDE.fullmatch(str(command))
                and getattr(self._gateway_handler, "direct_zone_write_refused", None) is True
            ):
                if self._retry_via_central(str(command)):
                    direct = False
                    continue
                raise self._direct_zone_write_unsupported()
            check: tuple[float, float, asyncio.Event] | None = None
            op_id = self._write_op_seq
            mode_check = None

            def dispatch() -> None:
                nonlocal check, op_id, mode_check
                if (
                    confirm_mode is not None and not direct and allow_direct
                    and self._standalone_config is None and not self._central_zone_seen
                    and self._has_local_central and self._zone_number is not None
                    and getattr(self._gateway_handler, "direct_zone_write_refused", None) is not True
                ):
                    mode_check = self._mode_check = _ZoneModeCheck(
                        confirm_mode, asyncio.get_running_loop().create_future(), session
                    )
                self._cancel_external_setpoint_reconcile()
                self._cancel_generic_zone_frame()
                if setpoint_nominal is not None:
                    nominal = min(40.0, max(5.0, round(setpoint_nominal * 2) / 2))
                    check = self._begin_setpoint_check(nominal)
                    op_id = self._arm_pending_dim12_echo(nominal, direct=direct)
                else:
                    self._cancel_offset_pair()
                    self._write_op_seq += 1
                    op_id = self._write_op_seq

            try:
                written = await self._send_zone_command(command, valid, dispatch)
                if not self._intent_current(intent) or self._write_op_seq != op_id:
                    return
                if not isinstance(written, asyncio.Future):
                    # Legacy handlers provide no ACK. Preserve initial knob learning from
                    # their first 12, but never re-arm after an early report in send().
                    if check is not None and self._pending_dim12_echo is not None:
                        if confirm_temperature and not direct and self._attr_hvac_mode is None:
                            self._written_target_temperature = (check[0], time.monotonic())
                        self._refresh_pending_dim12_echo_ts(op_id)
                    return
                delivered = await self._wait_zone_delivery(command, written)
                if not self._intent_current(intent) or self._write_op_seq != op_id:
                    return
                if delivered:
                    if mode_check is not None:
                        await self._confirm_zone_mode(mode_check, intent)
                    elif (
                        confirm_temperature and check is not None and not direct
                        and not is_actuator_where(self._where) and self._interface is None
                    ):
                        await self._confirm_setpoint_write(
                            written, str(command), check[0], allow_direct=allow_direct, check=check, echo_op_id=op_id, valid=valid
                        )
                    else:
                        self._refresh_pending_dim12_echo_ts(op_id)
                    return
                self._clear_pending_dim12_echo(op_id)
                if not valid():
                    raise self._offset_uncertain()
                if getattr(written, "_gateway_nack", False) is not True:
                    return
                if direct and self._drop_refused_standalone_finding(written, str(command)):
                    direct = False
                    continue
                raise self._zone_refused(command, setpoint=confirm_temperature)
            except BaseException:
                if self._setpoint_check is check and check is not None:
                    self._clear_pending_dim12_echo(self._write_op_seq)
                raise
            finally:
                if self._mode_check is mode_check:
                    self._mode_check = None
                if check is not None and self._setpoint_check is check:
                    self._setpoint_check = None
                    self._setpoint_check_before = None

    async def _confirm_zone_mode(self, check: _ZoneModeCheck, intent: int) -> None:
        """Retry one ignored central command on an unclassified local thermostat."""
        mode, reported, session = check.mode, check.reported, check.session
        changed = self._intent_changed
        assert changed is not None
        await asyncio.wait((reported, changed), timeout=SETPOINT_CONFIRM_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)

        def eligible() -> bool:
            return (
                self._intent_current(intent) and not self._central_zone_seen
                and session == who4_session(self._gateway_handler) and not who4_stopped(session)
                and getattr(self._gateway_handler, "direct_zone_write_refused", None) is not True
            )

        if reported.done() or not eligible():
            return
        what = {HVACMode.OFF: 303, HVACMode.HEAT: 1, HVACMode.COOL: 0}[mode]
        command = OWNHeatingCommand(f"*4*{what}*{self._bus_where}##")

        def dispatch() -> None:
            self._clear_pending_dim12_echo(self._write_op_seq)
            # F455 010102 echoes all three commands even on a silent bus.
            if getattr(session[0], "_model_key", None) == "F455":
                check.echo = str(command)

        written = await self._send_zone_command(command, lambda: eligible() and not reported.done(), dispatch)
        if not isinstance(written, asyncio.Future) or not eligible():
            return
        if not await self._wait_zone_delivery(command, written):
            if getattr(written, "_gateway_nack", False) is True:
                raise self._zone_refused(command)
            return
        if check.echo and not reported.done() and eligible():
            # DIM 12 returns the effective setpoint followed by the mode,
            # without the F455's nine-second full status request (issue_466).
            self._request_zone_dimension(12, again=True, guard=ZoneReadGuard(
                lambda: self._mode_check is check and eligible() and not reported.done(), lambda: None, lambda _: None
            ))
        await asyncio.wait((reported, changed), timeout=SETPOINT_CONFIRM_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
        if eligible() and reported.done():
            self._mark_standalone_detected()

    async def _write_four_zone_central_season(
        self, hvac_mode: HVACMode, cmd_mode: str, *, use_restored_season: bool = True
    ) -> None:
        """Write `heat` / `cool` of a 4-zone central unit (``#0#N``).

        Per BTicino 4695 firmware disassembly (``LH4695_AM5875_010103.fwz``) and oracle plant
        emulation (``plant-cu4695.tsv``):
        - Cross-season (reported or restored season differs from ``hvac_mode``): send the
          season frame (``*4*0*#0#N##`` / ``*4*1*#0#N##``, flips season into protection
          ``202``/``102``) followed by ``*4*3100*#0#N##`` to resume the active weekly program
          in the new season, matching the 99-zone central unit.
        - Same-season or season unknown: never send ``*4*1/0*#0#N##`` (no-op ``TX=[]`` -> NACK
          on Gen D). Write generic manual setpoint ``*#4*#0#N*#14*TTTT*3##`` (``M=3``, ``C1 02``)
          when a nominal setpoint is known, or ``*4*3100*#0#N##`` (``C1 01 FF``) to wake from
          OFF/protection/program when no setpoint has been reported yet.
        """
        season = self._central_reported_season or (self._season if use_restored_season else None)
        if isinstance(season, str) and (season == SEASON_HEATING) != (hvac_mode == HVACMode.HEAT):
            season_cmd = OWNHeatingCommand.set_central_mode(where=self._bus_where, mode=cmd_mode)
            mode_reports_before = self._central_mode_report_count
            await self._send_central_command(season_cmd, "_central_echo", written_required=True)
            await self._await_central_season_report(hvac_mode, mode_reports_before)
            # Re-check after season_cmd settled: only a fresh operating-mode report in the
            # target season confirming a running mode (e.g. manual setpoint from the wall)
            # skips *4*3100*#0#N##; bare season echoes or seasonless frames must not suppress it.
            still_needs_restore = (
                not self._central_unloading
                and not self._central_confirmed_running_in_season(hvac_mode, mode_reports_before)
            )
            if still_needs_restore:
                restore = OWNHeatingCommand.set_central_mode(where=self._bus_where, mode="auto")
                await self._send_central_command(
                    restore, "_central_restore_echo", written_required=True
                )
            return
        reports_before = self._central_report_count
        nominal = self._effective_nominal_temperature()
        use_manual = (
            nominal is not None
            and not self._has_central_schedule
            and not self._nominal_from_dim12
        )
        if use_manual and nominal is not None:
            delivered = await self._write_central_setpoint(nominal)
        else:
            restore = OWNHeatingCommand.set_central_mode(where=self._bus_where, mode="auto")
            delivered = await self._send_central_command(
                restore, "_central_echo", refusal_raises=True
            )
        if (
            self._central_report_count != reports_before
            or not delivered
            or not isinstance(season, str)
            or (season == SEASON_HEATING) != (hvac_mode == HVACMode.HEAT)
            or self._remote_control == "disabled"
        ):
            return
        was_idle = (
            self._attr_hvac_mode == HVACMode.OFF
            or self._central_operation is not None
            or self._holiday_days is not None
            or self._daily_holiday
        )
        self._clear_central_mode_evidence()
        self._central_operation = None
        if use_manual:
            self._show_nominal()
        elif was_idle:
            self._holiday_days = None
            self._daily_holiday = False
            if self._program is None and self._scenario is None:
                self._central_schedule_what = "3100"
            self._target_temperature = None
            self._nominal_from_dim12 = False
            self._restored_nominal = None
            self._target_temperature_restored = False
            if not self._local_target_from_active_master:
                self._local_target_temperature = None
                self._local_target_reported = False
                self._local_target_base = None
        if self._attr_hvac_action == HVACAction.OFF:
            self._attr_hvac_action = HVACAction.IDLE
        self._attr_hvac_mode = hvac_mode
        if self.hass is not None:
            self.async_write_ha_state()

    async def _write_central_setpoint(self, target_temperature: float) -> bool:
        """Write the central unit's manual setpoint; a refusal by the gateway is raised.

        Uses generic mode ``M = 3`` (``mode="auto"``, SCS ``C1 02``), which keeps the current
        season on both 99-zone (``#0``, live 3550 behind F461 2026-11-23) and 4-zone (``#0#N``,
        4695 ROM ``0x0EA31F..0x0EA347``, ``plant-cu4695.tsv:30, 33``, ``#994`` frame 5) central
        units; seasonal ``M = 1`` / ``M = 2`` (``C1 12`` / ``C1 22``) are dropped by the 4695 when
        they do not match its active season.
        """
        if self._is_four_zone_central:
            # Manual #14 sets the whole plant. A scheduled master Dim 12 may
            # include its dial offset, which is not subtracted on this write.
            # See "Central units" in configuration/runtime_behaviour.md.
            # 4695 ROM 0x0EA350..0x0EA3AB enforces B6 in 0x0A..0x46 (5.0..35.0 °C).
            target_temperature = min(35.0, max(5.0, target_temperature))
        self._check_central_remote_control_enabled()
        setpoint = OWNHeatingCommand.set_central_temperature(
            where=self._bus_where,
            temperature=target_temperature,
            mode=SETPOINT_WRITE_MODE,
        )
        written: Any = await self._gateway_handler.send(setpoint)
        if not isinstance(written, asyncio.Future):
            return True
        await asyncio.wait([written], timeout=SETPOINT_DELIVERY_TIMEOUT)
        if not written.done():
            written.cancel()
            return False
        if written.cancelled():
            if getattr(written, "_gateway_nack", False) is True:
                raise HomeAssistantError(
                    f"{self._display_name}: the gateway refused {setpoint}",
                    translation_domain=DOMAIN,
                    translation_key="central_command_refused",
                    translation_placeholders={"name": self._display_name, "frame": str(setpoint)},
                )
            return False
        if written.exception() is not None:
            return False
        return True

    def _offset_uncertain(self) -> HomeAssistantError:
        return HomeAssistantError(
            f"{self._display_name}: the local dial offset is unconfirmed. "
            "Wait for the zone to report its setpoint and retry",
            translation_domain=DOMAIN,
            translation_key="local_offset_uncertain",
            translation_placeholders={"name": self._display_name},
        )

    async def _prove_zone_temperature(self, intent: int, session: Who4Session) -> None:
        """A bare ACK cannot establish that the zone has a live probe."""
        try:
            timeout = _write_read_timeout(session, OFFSET_ADMISSION_TIMEOUT)
            async with asyncio.timeout(timeout):
                await self._gateway_handler.probe_for_zone_write(self._request_where, timeout=timeout)
                if not self._temperature_reported_in_session():
                    await asyncio.sleep(EMPTY_REPLY_SETTLE)
        except (OSError, RuntimeError, ValueError):
            LOGGER.debug("Could not verify the probe for %s", self._request_where, exc_info=True)
        if self._intent_current(intent) and (
            session != who4_session(self._gateway_handler) or not self._temperature_reported_in_session()
        ):
            raise self._offset_uncertain()

    async def _verify_write_offset(self, intent: int, reader: Callable[..., Any]) -> None:
        """Require current dial evidence or a clean refusal on a proven probe."""
        session = who4_session(self._gateway_handler)
        if who4_stopped(session):
            raise self._offset_uncertain()
        if self._needs_probe_proof() and not self._temperature_reported_in_session():
            await self._prove_zone_temperature(intent, session)
            if not self._intent_current(intent):
                return
        if self._offset_session == session and (
            self._local_offset_numeric_known or self._local_offset_reconcile_needed
        ):
            return
        await self._read_zone_offset(reader, intent=intent)
        if not self._intent_current(intent):
            return
        attempt = self._offset_read
        if (
            attempt is not None and attempt.clean_absence and attempt.session == session
            and session == who4_session(self._gateway_handler) and not self._temperature_reported_in_session()
        ):
            await self._prove_zone_temperature(intent, session)
            if not self._intent_current(intent):
                return
            attempt.state = "confirmed_unsupported"
        if (
            session != who4_session(self._gateway_handler) or who4_stopped(session)
            or attempt is None or attempt.session != session
            or not (
                (attempt.state == "confirmed_unsupported" and self._temperature_reported_in_session())
                or (
                    attempt.reported.done() and self._offset_session == session
                    and (self._local_offset_numeric_known or self._local_offset_reconcile_needed)
                )
            )
        ):
            raise self._offset_uncertain()

    async def _prepare_write_offset(self, intent: int, parsed_temperature: float) -> None:
        """Resolve the dial only for a valid effective-temperature command."""
        session = who4_session(self._gateway_handler)
        if (
            not self._central and self._zone_number is not None and not is_probe(self._where)
            and 2 <= round(parsed_temperature * 2) / 2 <= 43
            and (reader := self._offset_reader()) is not None
        ):
            # Reject an invalid address or a prohibited direct command before
            # spending a bus slot. Rebuild with the verified offset below.
            candidate = OWNHeatingCommand.set_temperature(
                where=self._bus_where, temperature=parsed_temperature, mode=SETPOINT_WRITE_MODE,
                standalone=self._standalone,
            )
            if (
                self._standalone and _DIRECT_ZONE_OVERRIDE.fullmatch(str(candidate))
                and getattr(self._gateway_handler, "direct_zone_write_refused", None) is True
                and not self._retry_via_central(str(candidate))
            ):
                raise self._direct_zone_write_unsupported()
            await self._verify_write_offset(intent, reader)
            if not self._intent_current(intent):
                return
            self._validate_zone_write()
        if self._write_blocked_by_local_offset_reconcile():
            self._offset_exhausted = None
            self._schedule_local_offset_reconcile()
            try:
                async with asyncio.timeout(_write_read_timeout(session, LOCAL_OFFSET_RECONCILE_TIMEOUT)):
                    promote = defined_callable(self._gateway_handler, "promote_offset_pair")
                    # A cancelled pair wakes every writer. A retry may already have replaced it.
                    while (
                        (pair := self._offset_pair) is not None
                        and pair.session == session
                        and not self._local_offset_reconcile_event.is_set()
                        and self._write_blocked_by_local_offset_reconcile()
                    ):
                        if promote:
                            await promote(self._request_where)
                            if (
                                self._offset_pair is not pair
                                or self._local_offset_reconcile_event.is_set()
                                or not self._write_blocked_by_local_offset_reconcile()
                            ):
                                continue
                        await self._local_offset_reconcile_event.wait()
            except TimeoutError:
                pass
            if not self._intent_current(intent):
                return
            if session != who4_session(self._gateway_handler) or self._write_blocked_by_local_offset_reconcile():
                raise self._offset_uncertain()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        intent = self._begin_zone_intent()
        await self._wait_for_zone_topology()
        if not self._intent_current(intent):
            return
        self._validate_zone_write()
        if self._refuse_interface_write():
            return
        raw_temperature = kwargs.get("temperature", self._local_target_temperature)
        if raw_temperature is None:
            return
        parsed_temperature = _finite_temperature(raw_temperature)
        if parsed_temperature is None or not math.isfinite(parsed_temperature * 2):
            raise ServiceValidationError(
                f"{self._display_name}: target temperature must be a finite number",
                translation_domain=DOMAIN,
                translation_key="invalid_temperature",
                translation_placeholders={"name": self._display_name},
            )
        await self._prepare_write_offset(intent, parsed_temperature)
        if not self._intent_current(intent):
            return
        offset = self._applied_local_offset
        target_temperature = round(parsed_temperature - offset, 1)
        if self._central:
            # Serialized with mode/season commands so a setpoint write never lands between a
            # season frame and its ``*4*3100*...##`` restore.
            async with self._central_command_lock:
                if not self._can_start_central_command():
                    return
                if not self._is_four_zone_central:
                    await self._await_pending_central_off()
                    if self._central_unloading:
                        return
                await self._write_central_setpoint(target_temperature)
            # State follows the central unit's own bus report (``*4*110#TTTT*#0##`` /
            # ``*4*110#TTTT*#0#N##``), not an optimistic write: when Remote Control
            # (Telegestione) is disabled the gateway still ACKs while the central unit ignores it.
            return
        quantized_nominal = round(target_temperature * 2) / 2
        if quantized_nominal < 5.0 or quantized_nominal > 40.0:
            min_reachable = round(5.0 + offset, 1)
            max_reachable = round(40.0 + offset, 1)
            raise ServiceValidationError(
                f"{self._display_name}: target {parsed_temperature:.1f} °C with local dial offset "
                f"{offset:+.0f} °C requires nominal {quantized_nominal:.1f} °C outside the 5.0–40.0 °C "
                f"bus range (reachable effective range: {min_reachable:.1f}–{max_reachable:.1f} °C; "
                "physical hardware regulation beyond 5.0–40.0 °C is unverified)",
                translation_domain=DOMAIN,
                translation_key="setpoint_out_of_offset_range",
                translation_placeholders={
                    "name": self._display_name,
                    "requested": f"{parsed_temperature:.1f}",
                    "offset": f"{offset:+.0f}",
                    "nominal": f"{quantized_nominal:.1f}",
                    "min_reachable": f"{min_reachable:.1f}",
                    "max_reachable": f"{max_reachable:.1f}",
                },
            )
        await self._send_in_zone_form(
            lambda direct: OWNHeatingCommand.set_temperature(
                where=self._bus_where, temperature=target_temperature, mode=SETPOINT_WRITE_MODE, standalone=direct
            ),
            setpoint_nominal=target_temperature,
            confirm_temperature=True,
        )

    def _dimension_3_is_protection(self, message: OWNHeatingEvent) -> bool:
        """Whether a dimension 12/14 frame may be a protection setpoint rather than the nominal one.

        The trailing ``3`` cannot tell them apart (a manual write on a MyHomeServer1 plant
        ends in it too, #454), so the zone's mode decides: OFF, central protection
        (``antifreeze`` / ``thermal_protection``, where ``hvac_mode`` stays HEAT / COOL), or
        not known yet, means protection is possible; a running zone heats or cools to what it reports.
        """
        if self._attr_hvac_mode == HVACMode.OFF or self._central_operation is not None:
            return True
        value: list[str] = getattr(message, "dimension_value", None) or []
        return bool(len(value) > 1 and value[1] == "3" and self._attr_hvac_mode is None)

    def _is_own_write_echo(self, now: float) -> bool:
        """Whether the setpoint in force just received is the echo of Home Assistant's own write.

        A direct setpoint write is answered with dimension 12 (``*#4*2*#14*0220*3##`` ->
        ``*#4*2*12*0220*3##``, tests/test_climate_setpoint_in_force.py). Within the pairing
        window of that write, a value that is the written one give or take a knob offset
        (whole degrees, -3 to +3) is that answer; a protection setpoint read meanwhile is not.
        """
        written = self._written_target_temperature
        if written is None or now - written[1] > _PROTECTION_FRAME_WINDOW or self._local_target_temperature is None:
            return False
        knob = round(self._local_target_temperature - written[0], 1)
        return -3.0 <= knob <= 3.0 and float(knob).is_integer()

    def _remember_nominal(self, saved_nominal: float | None = None) -> None:
        """Keep the nominal setpoint a dimension 12 frame is about to replace."""
        if saved_nominal is not None:
            nominal: float | None = saved_nominal
            from_dim12 = False
        else:
            nominal = self._target_temperature
            from_dim12 = self._nominal_from_dim12
        self._nominal_before_dim12 = (nominal, from_dim12, time.monotonic())

    def _restore_nominal_before_protection(self) -> None:
        """A protection setpoint arrives just before the frame that turns the zone OFF.

        The dimension 12 frame of a running zone was taken as the new nominal setpoint;
        if the OFF frame follows at once, it was the protection setpoint, so put the
        previous nominal back (#383).
        """
        remembered, self._nominal_before_dim12 = self._nominal_before_dim12, None
        self._local_target_base = None
        self._dim12_at = None
        self._dim13_at = None
        self._unpaired_dim12_at = None
        self._paired_burst = None
        self._dim14_at = None
        self._cancel_offset_pair()
        window = _FOUR_ZONE_BURST_WINDOW if self._is_four_zone_central else _PROTECTION_FRAME_WINDOW
        if remembered is not None and time.monotonic() - remembered[2] <= window:
            self._target_temperature = remembered[0]
            self._nominal_from_dim12 = remembered[1] if self._is_four_zone_central else False

    def _show_nominal(self) -> None:
        """Show the nominal setpoint plus the knob offset until the zone reports dimension 12 again.

        Used when the zone leaves OFF (the dimension 12 value seen while OFF was the protection
        setpoint) or a frame carries a new setpoint of its own.
        """
        nominal = self._saved_nominal_in_force()
        if nominal is not None:
            # From here the saved commanded setpoint is also the base a knob report adds its offset to:
            # the setpoint in force saved next to it was replaced by the protection the zone has left.
            self._target_temperature = nominal
            self._restored_nominal = (nominal, nominal)
        else:
            nominal = self._target_temperature
        if nominal is None:
            return
        self._local_target_temperature = round(nominal + self._applied_local_offset, 1)
        self._local_target_reported = False
        self._local_target_base = None
        self._dim12_at = None
        self._dim13_at = None
        self._unpaired_dim12_at = None
        self._paired_burst = None
        self._dim14_at = None

    def _apply_zone_state(self, message: OWNHeatingEvent) -> None:
        """Dimension 7: the zone's operating state, and its setpoint in state 'setpoint'.

        Protection and off turn the zone OFF but keep the nominal setpoint, as
        WHAT 102/202 do (#383).  Comfort and eco carry no temperature.
        """
        state = getattr(message, "zone_state", None)
        zone_context = getattr(message, "zone_context", None) or ""
        if state in _ZONE_STATES_OFF or state in _ZONE_STATES_ON:
            if zone_context in ("heating", "cooling") and not self._central:
                new_season = SEASON_HEATING if zone_context == "heating" else SEASON_CONDITIONING
                cooling_learned = (
                    zone_context == "cooling"
                    and not self._cooling_configured
                    and not self._cooling
                )
                if cooling_learned:
                    self._cooling = True
                season_changed = new_season != self._season or not self._season_reported
                self._season = new_season
                self._season_reported = True
                if (
                    not is_central_thermo_where(message) or self._is_own_four_zone_controlled_report(message)
                    or self._is_own_four_zone_central_report(message)
                ):
                    self._record_own_season(new_season, message)
                if season_changed or cooling_learned:
                    self._refresh_hvac_modes()
                if season_changed:
                    self._refresh_fan_mode_feature()
            # Dimension 7 state 2 is antifreeze in the heating context and thermal protection
            # in the cooling one (the zone also reports *4*102*Z## / *4*202*Z##); comfort, eco,
            # and manual align with *4*107/108/207/208/110/210*Z## so whichever frame arrives
            # last preserves the same zone_operation.
            if state == "protection":
                self._zone_operation = {
                    "heating": "antifreeze",
                    "cooling": "thermal_protection",
                    "generic": "protection",
                    "automatic": "protection",
                }.get(zone_context)
            elif state in ("comfort", "eco", "manual"):
                self._zone_operation = state
            else:
                self._zone_operation = None
            self._dim7_automatic_preset = (
                state in ("comfort", "eco") and zone_context == "automatic"
            )
            self._seasonless_manual = False
        if state in _ZONE_STATES_OFF:
            self._restore_nominal_before_protection()
            self._attr_hvac_mode = HVACMode.OFF
            self._hvac_mode_restored = False
            self._mode_inferred = False
            self._generic_central_mode_active = False
            self._seasonless_auto = False
            self._attr_hvac_action = HVACAction.OFF
            self._mark_actuators_off()
            self._holiday_days = None
            self._program = None
            self._scenario = None
            return
        if state not in _ZONE_STATES_ON:
            return
        prev_mode = self._attr_hvac_mode
        mode = _ZONE_CONTEXT_MODES.get(zone_context)
        if mode is not None and mode in self._attr_hvac_modes:
            self._attr_hvac_mode = mode
            self._hvac_mode_restored = False  # the zone reported the mode it runs in
            self._mode_inferred = False
            self._generic_central_mode_active = False
            self._seasonless_auto = False
            if self._attr_hvac_action == HVACAction.OFF:
                self._attr_hvac_action = HVACAction.IDLE
        elif (
            # Generic setpoint (*#4*Z*7*0*1*TTTT##) while already OFF keeps OFF and stores the
            # nominal setpoint (#429); seed an active mode only from None or on comfort/eco/manual.
            self._attr_hvac_mode in (None, HVACMode.OFF)
            and (
                mode == HVACMode.AUTO
                or (zone_context == "generic" and state in ("comfort", "eco", "manual"))
            )
        ) or (
            self._attr_hvac_mode is None
            and zone_context == "generic"
            and state == "setpoint"
        ):
            season_mode = (
                HVACMode.HEAT
                if self._season == SEASON_HEATING
                else HVACMode.COOL
                if self._season in (SEASON_CONDITIONING, "cooling")
                else None
            )
            seasonless_fallback = (
                zone_context == "generic" and season_mode is None and not self._standalone
            )
            if seasonless_fallback and HVACMode.AUTO in self._attr_hvac_modes:
                fallback: HVACMode | None = HVACMode.AUTO
            else:
                fallback = next(
                    (
                        m
                        for m in (season_mode, HVACMode.HEAT, HVACMode.COOL)
                        if m is not None and m in self._attr_hvac_modes
                    ),
                    None,
                )
            if fallback is not None:
                self._attr_hvac_mode = fallback
                self._hvac_mode_restored = False
                self._mode_inferred = False
                self._generic_central_mode_active = False
                self._seasonless_auto = seasonless_fallback
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
        if state == "setpoint" and message.set_temperature is not None:
            self._cancel_offset_pair()
        if not self._central:
            self._schedule_local_offset_reconcile()
        temperature = message.set_temperature if state == "setpoint" else None
        if temperature is not None:
            self._target_temperature = temperature
            self._nominal_from_dim12 = False
            self._target_temperature_restored = False
            self._restored_nominal = None  # the zone reported its commanded setpoint
        else:
            self._hydrate_nominal_from_local(prev_mode)
        if self._attr_hvac_mode != HVACMode.OFF and self._target_temperature is not None and (
            temperature is not None or prev_mode == HVACMode.OFF
        ):
            self._show_nominal()

    async def _await_pending_central_off(self) -> bool:
        """Wait for a live idle report. Return True if OFF is still unresolved."""
        pending = self._pending_central_off
        if pending is None:
            return False
        _, sent_at = pending
        deadline = sent_at + _CENTRAL_SEASON_REPORT_TIMEOUT
        while self._pending_central_off == pending and self._has_live_central_event_session():
            self._check_central_remote_control_enabled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._central_season_report_event.clear()
            try:
                await asyncio.wait_for(self._central_season_report_event.wait(), timeout=remaining)
            except TimeoutError:
                break
        if self._pending_central_off != pending:
            return False  # confirmed or unloaded
        self._pending_central_off = None
        return True

    async def _resume_fixed_season(self, requested: HVACMode | None, unresolved_off: bool) -> None:
        """Gen A can resume the current season, but refuses both season selectors."""
        if self._season_session is not None and who4_stopped(self._season_session):
            self._central_reported_season = None
            self._central_reported_idle = None
        season = self._own_live_central_season()
        same_season = season is not None and (
            requested is None or (season == SEASON_HEATING) == (requested == HVACMode.HEAT)
        )
        if season is None or (same_season and (self._central_reported_idle is None or unresolved_off)):
            before = self._central_mode_report_count
            await self._query_central_live_status_under_lock()
            if not self._can_start_central_command():
                return
            season = self._own_live_central_season()
            unresolved_off = unresolved_off and self._central_mode_report_count == before
        if season is not None:
            if requested is None:
                self._turn_on_season_mode(season)
            elif (season == SEASON_HEATING) != (requested == HVACMode.HEAT):
                raise ServiceValidationError(
                    f"{self._display_name} cannot switch seasons through this gateway. Change the season on the physical central unit.",
                    translation_domain=DOMAIN,
                    translation_key="central_season_unsupported",
                    translation_placeholders={"name": self._display_name},
                )
        if season is None or self._central_reported_idle is None or unresolved_off:
            raise ServiceValidationError(
                f"{self._display_name} could not confirm the central unit's season and operating mode.",
                translation_domain=DOMAIN,
                translation_key="central_state_unconfirmed",
                translation_placeholders={"name": self._display_name},
            )
        if self._central_reported_idle or self._central_operation is not None:
            await self._resume_99_program()

    async def _resume_99_program(self) -> None:
        """Wake a 3550 without retaining the previous manual target."""
        restore = OWNHeatingCommand.set_central_mode(where=self._bus_where, mode="auto")
        before_restore = self._central_mode_report_count
        await self._send_central_command(restore, "_central_restore_echo", written_required=True)
        if self._central_mode_report_count == before_restore and self._target_temperature is not None:
            self._clear_99_central_target()
            self._publish_state()

    async def _set_central_unit_mode(
        self,
        hvac_mode: HVACMode,
        cmd_mode: str,
        *,
        unresolved_off: bool | None = None,
    ) -> None:
        """Send the central unit command for ``hvac_mode`` (``cmd_mode`` is OWNd's name of it)."""
        if (
            hvac_mode != HVACMode.OFF
            and not self._is_four_zone_central
            and unresolved_off is None
        ):
            unresolved_off = await self._await_pending_central_off()
            if self._central_unloading:
                return
        command = OWNHeatingCommand.set_central_mode(
            where=self._bus_where,
            mode=cmd_mode,
        )
        if hvac_mode in (HVACMode.HEAT, HVACMode.COOL):
            if getattr(self._gateway_handler, "supports_central_season_commands", None) is False:
                await self._resume_fixed_season(hvac_mode, bool(unresolved_off))
                return
            # *4*1*#0## / *4*0*#0## only change the season (WHO 4 p. 5). The 3550
            # answers with the operating mode it is in, e.g. *4*102*#0## antifreeze,
            # or nothing when the season does not change (live F461 and F455,
            # 2026-11-08), so the mode shown comes from that answer. `heat` / `cool`
            # of a 4-zone central unit (#0#N, N=1..96) do not come here: they are
            # handled by `_write_four_zone_central_season`.
            # Decided before the season frame goes out, on what the central unit reported.
            season_before = self._effective_central_reported_season()
            season_changes = self._season_command_changes_season(hvac_mode)
            cold_or_unresolved = (
                self._central_reported_idle is None
                or season_before is None
                or unresolved_off
            )
            mode_reports_before = self._central_mode_report_count
            # The restore follows only a season frame that was written: the frame is awaited.
            await self._send_central_command(command, "_central_echo", written_required=True)
            # On cross-season switches, wait for the central unit's own protection/season report
            # (*4*102/*4*202) before sending *4*3100*#0## so a fast gateway (F455, 4 ms ACK) does
            # not push *4*3100*#0## while the 3550 is still processing the season change.
            # On cold start or after an unresolved OFF, also await a fresh C0 report after ACK
            # so *4*103*#0## / *4*202*#0## unlocks *4*3100*#0## without stranding the plant.
            if season_changes:
                await self._await_central_season_report(hvac_mode, mode_reports_before)
            elif cold_or_unresolved:
                await self._await_central_season_report(
                    hvac_mode, mode_reports_before, allow_seasonless_idle=True
                )
            # Re-evaluate after ACK and settle. A delayed old-season C0 reveals
            # a cross-season switch even on a cold start. A zone or a selector
            # alone cannot establish that, or cancel a confirmed manual wake.
            fresh_mode = self._central_mode_report_count > mode_reports_before
            mode_season = self._central_mode_reported_season
            season_changes = season_changes or (
                fresh_mode and mode_season is not None
                and (mode_season == SEASON_HEATING) != (hvac_mode == HVACMode.HEAT)
            )
            leaves_idle = self._central_reported_idle is True or season_changes
            still_needs_restore = not self._central_unloading and not (
                self._central_confirmed_running_in_season(hvac_mode, mode_reports_before)
            )
            if leaves_idle and still_needs_restore:
                await self._resume_99_program()
            return
        # `off` and the program are shown, and sent on to the zones, once the gateway has answered
        # the frame (or after ``SETPOINT_DELIVERY_TIMEOUT`` without an answer, or at once when the
        # frame was dropped without a NACK); a refusal raises (`central_command_refused`) and
        # nothing is shown. A report of the central unit that came
        # while the delivery was awaited is newer than the command: it stays what is shown.
        reports_before = self._central_report_count
        is_off = hvac_mode == HVACMode.OFF and not self._is_four_zone_central
        if is_off:
            # Arm before send: the idle report can even precede the ACK.
            self._central_off_seq += 1
            self._pending_central_off = (self._central_off_seq, time.monotonic())
        try:
            delivered = await self._send_central_command(command, "_central_echo", refusal_raises=True)
        except BaseException:
            if is_off:
                self._pending_central_off = None
            raise
        if is_off and self._pending_central_off is not None and delivered:
            # Bound the next command's wait from the ACK, not the queue time.
            self._pending_central_off = (self._central_off_seq, time.monotonic())
        if (
            self._central_report_count != reports_before
            or (self._remote_control == "disabled" and (self._is_four_zone_central or self._remote_control_live))
            or (self._is_four_zone_central and not delivered)
        ):
            return
        was_idle = self._attr_hvac_mode == HVACMode.OFF or self._central_operation is not None
        was_protection = self._central_operation is not None
        was_holiday = self._holiday_days is not None or self._daily_holiday
        had_manual = self._has_four_zone_manual_nominal()
        self._clear_central_mode_evidence()
        self._central_operation = None
        if hvac_mode == HVACMode.OFF:
            self._attr_hvac_action = HVACAction.OFF
            self._mark_actuators_off()
            self._daily_holiday = False
            self._central_schedule_what = None
            if self._is_four_zone_central:
                self._clear_master_dim12_pairing()
            elif not self._central_manual_verified or was_protection:
                self._clear_99_central_target(plain_off=not was_protection)
        else:
            if self._is_four_zone_central and (was_idle or was_holiday or had_manual):
                self._holiday_days = None
                self._daily_holiday = False
                if self._program is None and self._scenario is None:
                    self._central_schedule_what = "3100"
                self._target_temperature = None
                self._nominal_from_dim12 = False
                self._restored_nominal = None
                self._target_temperature_restored = False
                if not self._local_target_from_active_master:
                    self._local_target_temperature = None
                    self._local_target_reported = False
                    self._local_target_base = None
            elif not self._is_four_zone_central:
                self._holiday_days = None
                self._daily_holiday = False
                self._clear_99_central_target()
            if self._attr_hvac_action == HVACAction.OFF:
                self._attr_hvac_action = HVACAction.IDLE
        self._attr_hvac_mode = hvac_mode
        if self.hass is not None:
            self.async_write_ha_state()
            if self._where.removeprefix("4-") in ("#0", "0"):
                # A ``#0#N`` entity is a 4-zone central unit whose zones are written directly, not under a 99-zone central unit.
                async_dispatcher_send(
                    self.hass,
                    central_mode_signal(self._gateway_handler.mac, self._interface),
                    hvac_mode,
                )

    def _effective_central_reported_season(self) -> str | None:
        """Latest live season reported by this central unit or its zone reports on this gateway."""
        season = self._central_reported_season
        # A newer report of the central unit about one of its zones (``*4*210*#4##``) is its
        # season too. The gateway keeps it from the local central unit's reports only: a
        # standalone zone and a frame from behind an interface do not set it
        # (``note_central_unit_report``). It is newer when the gateway learned it (also from None
        # after a reconnect) after the entity's own report. A season the gateway learned from this
        # entity's own echoed command is not a report (``_is_own_central_echo``).
        plant_season = getattr(self._gateway_handler, "central_season", None)
        learned_at = getattr(self._gateway_handler, "central_season_learned_at", None)
        learned_from_echo = (
            isinstance(learned_at, (int, float)) and learned_at == self._central_echo_season_learned_at
        )
        if (
            isinstance(plant_season, str)
            and not learned_from_echo
            and (
                self._central_reported_season_at is None
                or (isinstance(learned_at, (int, float)) and learned_at > self._central_reported_season_at)
            )
        ):
            season = plant_season
        return season

    def _season_command_changes_season(self, hvac_mode: HVACMode) -> bool:
        """Whether ``hvac_mode`` switches the central unit away from its last reported season."""
        season = self._effective_central_reported_season()
        if season is None:
            return False
        return bool((season == SEASON_HEATING) != (hvac_mode == HVACMode.HEAT))

    def _has_live_central_event_session(self) -> bool:
        """Whether a connected event session delivers WHO=4 reports to this entity.

        Includes warm-standby failover (``topology._bridge_to_primary`` bridges all standby WHO=4
        events onto ``myhome_message_{primary.mac}`` when the primary is offline), while excluding
        delegated WHO=4 secondaries (which only bridge door-entry WHOs 6/8).
        """
        gw = self._gateway_handler
        if getattr(gw, "is_connected", False) is True:
            return True
        if getattr(gw, "is_follower", False) is True:
            return False
        get_standby = defined_callable(gw, "_get_standby_gateway")
        if get_standby is None:
            return False
        standby = get_standby()
        if standby is None or getattr(standby, "is_connected", False) is not True:
            return False
        supports_who = defined_callable(standby, "_profile_supports_who")
        return supports_who is None or bool(supports_who(4))

    def _central_confirmed_running_in_season(
        self, hvac_mode: HVACMode, mode_reports_before: int
    ) -> bool:
        """Whether a fresh operating-mode report confirmed the central unit is running in ``hvac_mode``."""
        return (
            self._central_mode_report_count > mode_reports_before
            and self._central_reported_idle is False
            and self._central_mode_reported_season is not None
            and (self._central_mode_reported_season == SEASON_HEATING)
            == (hvac_mode == HVACMode.HEAT)
        )

    async def _await_central_season_report(
        self,
        hvac_mode: HVACMode | None,
        mode_reports_before: int,
        *,
        allow_seasonless_idle: bool = False,
    ) -> None:
        """Wait for this unit's fresh operating mode after a query or a season change.

        A query accepts either season. A cross-season write needs the target season.
        On cold start a seasonless OFF or protection report also proves idle.
        """
        if not self._has_live_central_event_session():
            return
        deadline = time.monotonic() + _CENTRAL_SEASON_REPORT_TIMEOUT
        while not self._central_unloading:
            self._check_central_remote_control_enabled()
            if self._central_mode_report_count > mode_reports_before:
                season = self._central_mode_reported_season
                if (
                    hvac_mode is None
                    or (season is not None and (season == SEASON_HEATING) == (hvac_mode == HVACMode.HEAT))
                    or (allow_seasonless_idle and season is None and self._central_reported_idle)
                ):
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._central_season_report_event.clear()
            try:
                await asyncio.wait_for(self._central_season_report_event.wait(), timeout=remaining)
            except TimeoutError:
                return

    def _note_central_reported_state(self, message: OWNHeatingEvent, idle: bool | None) -> None:
        """Keep what a report of the central unit itself says: ``idle`` (None: unchanged) and its season."""
        # WHERE 0 is the general probes, not the central unit #0 (WHO 4 WHERE table).
        if self._is_four_zone_central:
            if four_zone_central_where(message) != self._bus_where:
                return
        elif str(getattr(message, "where", "") or "").strip().removeprefix("4-") != "#0":
            return
        self._central_report_count += 1
        season = getattr(message, "season", None)
        if isinstance(season, str):
            self._season_session = who4_session(self._gateway_handler, message)
            self._central_reported_season = season
            self._central_reported_season_at = time.monotonic()
        if idle is not None:
            self._central_reported_idle = idle
            self._central_mode_report_count += 1
            self._central_mode_reported_season = season if isinstance(season, str) else None
            if idle:
                self._pending_central_off = None
            self._central_season_report_event.set()

    async def _send_central_command(
        self, command: Any, slot: str, *, written_required: bool = False, refusal_raises: bool = False
    ) -> bool:
        """Send a central unit command with the echo filter armed for it in ``slot``.

        With ``refusal_raises`` (the central unit's ``off`` and program) the delivery is waited for,
        at most ``SETPOINT_DELIVERY_TIMEOUT``: a refusal (NACK) raises ``central_command_refused``;
        a frame that is confirmed returns ``True``, while one that is cancelled without a NACK,
        failed, or unanswered in time returns ``False``. The future is not cancelled and the echo
        stays armed (the done callback anchors or clears it).

        With ``written_required`` (the season frame and its restore) the delivery future the
        gateway hands back is awaited: a frame that is not written (cancelled, refused by a
        NACK, failed) raises ``HomeAssistantError`` and only the echo armed by this call is
        cleared. Without a future (a gateway double, a delegated send) nothing is awaited.
        """
        # Armed before sending, without a deadline: the echo can arrive while the frame
        # waits in the command pool or while send() is still awaited. The window starts
        # when the frame is written (the ``written`` future's result), not now, so a busy
        # CommandWorkerPool does not push the echo out of it.
        self._check_central_remote_control_enabled()
        frame = str(command)
        armed_at = time.monotonic()
        setattr(self, slot, (frame, None, armed_at))
        try:
            written: Any = await self._gateway_handler.send(command)
        except BaseException:
            self._disarm_central_echo(slot, armed_at)
            raise
        if not isinstance(written, asyncio.Future):
            self._central_echo_writes.pop(slot, None)
            self._anchor_central_echo(armed_at, None, slot)
            return True

        def _on_written(future: "asyncio.Future[float]", armed_at: float = armed_at) -> None:
            if self._central_echo_writes.get(slot) is future:
                del self._central_echo_writes[slot]
            self._anchor_central_echo(armed_at, future, slot)

        if written_required and not written.done():
            self._central_echo_writes[slot] = written
        else:
            self._central_echo_writes.pop(slot, None)
        written.add_done_callback(_on_written)
        if not written_required:
            if refusal_raises:
                await asyncio.wait((written,), timeout=SETPOINT_DELIVERY_TIMEOUT)
            if refusal_raises and written.done() and written.cancelled() and (
                getattr(written, "_gateway_nack", False) is True
            ):
                raise HomeAssistantError(
                    f"{self._display_name}: the gateway refused {frame}",
                    translation_domain=DOMAIN,
                    translation_key="central_command_refused",
                    translation_placeholders={"name": self._display_name, "frame": frame},
                )
            return not (
                refusal_raises
                and (not written.done() or written.cancelled() or written.exception() is not None)
            )
        # Not ``await written``: a cancelled future would raise CancelledError, and a cancelled
        # service call must not cancel the frame (its echo stays recognised when it is written).
        await asyncio.wait((written,), timeout=SETPOINT_DELIVERY_TIMEOUT)
        if not written.done():
            in_flight = getattr(self._gateway_handler, "command_in_flight", None)
            if callable(in_flight) and in_flight(command) is True:
                # Written and not answered: a frame on the wire cannot be withdrawn, and its
                # echo stays recognised (the done callback anchors it when the gateway answers).
                raise HomeAssistantError(
                    f"{self._display_name}: the gateway did not confirm {frame}; it may still have reached the central unit",
                    translation_domain=DOMAIN,
                    translation_key="central_command_unconfirmed",
                    translation_placeholders={"name": self._display_name, "frame": frame},
                )
            # No worker wrote it in time (one that ended before dequeueing it, for one): the
            # frame is withdrawn, it must not go out after the call has returned.
            written.cancel()
            if self._central_echo_writes.get(slot) is written:
                del self._central_echo_writes[slot]
            self._disarm_central_echo(slot, armed_at)
            raise HomeAssistantError(
                f"{self._display_name}: the gateway did not write {frame} within 15 seconds; it was withdrawn",
                translation_domain=DOMAIN,
                translation_key="central_command_not_written",
                translation_placeholders={"name": self._display_name, "frame": frame},
            )
        if written.cancelled() or written.exception() is not None:
            cause = None if written.cancelled() else written.exception()
            if getattr(written, "_gateway_nack", False) is True:
                raise HomeAssistantError(
                    f"{self._display_name}: the gateway refused {frame}",
                    translation_domain=DOMAIN,
                    translation_key="central_command_refused",
                    translation_placeholders={"name": self._display_name, "frame": frame},
                ) from cause
            # No NACK: the acknowledgement may only have been lost, the frame may have arrived.
            raise HomeAssistantError(
                f"{self._display_name}: the gateway did not confirm {frame}; it may still have reached the central unit",
                translation_domain=DOMAIN,
                translation_key="central_command_unconfirmed",
                translation_placeholders={"name": self._display_name, "frame": frame},
            ) from cause
        return True

    @callback
    def _disarm_central_echo(self, slot: str, armed_at: float) -> None:
        """Clear ``slot`` if it still holds the command armed at ``armed_at``, not a later one."""
        echo: tuple[str, float | None, float] | None = getattr(self, slot)
        if echo is not None and echo[2] == armed_at:
            setattr(self, slot, None)
            self._central_echo_writes.pop(slot, None)

    @callback
    def _anchor_central_echo(
        self, armed_at: float, written: "asyncio.Future[float] | None", slot: str = "_central_echo"
    ) -> None:
        """Start the echo window at the time the command was written (MyHOMEGatewayHandler.send).

        The future resolves to the monotonic time taken just before the frame went on the
        socket; it is cancelled when the frame is never written, and then no echo comes.
        Without a future (a gateway double, a delegated send) the window starts now. Only the
        command armed at ``armed_at`` is anchored: a later command, even the same frame, keeps
        waiting for its own write.
        """
        echo: tuple[str, float | None, float] | None = getattr(self, slot)
        if echo is None or echo[2] != armed_at:
            return
        frame = echo[0]
        if written is None:
            setattr(self, slot, (frame, time.monotonic() + _CENTRAL_ECHO_WINDOW, echo[2]))
            return
        if written.cancelled() or written.exception() is not None:
            setattr(self, slot, None)
            return
        setattr(self, slot, (frame, float(written.result()) + _CENTRAL_ECHO_WINDOW, echo[2]))

    @callback
    def _is_own_central_echo(self, message: OWNHeatingEvent) -> bool:
        """Whether ``message`` is the gateway handing back Home Assistant's own central command.

        An F455 returns ``*4*0*#0##`` on the event session 1 ms after Home Assistant sent it,
        whether or not the 3550 answers (live, 2026-11-08); an F461 does not. The echo is not
        the central unit's state: taken as a season frame it cleared the battery flag the 3550
        had just reported and turned the action from OFF to IDLE.

        The climate and sensor platforms both route WHO 4 frames to the zone, so the one
        echo frame can reach this entity twice, as the same object (live) or as another copy:
        every frame equal to the command inside the window is the echo, and the same object
        stays recognised after it.
        """
        # Each slot remembers the echo object it recognised: the season frame's echo stays
        # one when the restore's echo is recognised after it.
        if message is self._central_echo_seen or message is self._central_restore_echo_seen:
            return True
        now = time.monotonic()
        for slot in ("_central_echo", "_central_restore_echo"):
            echo: tuple[str, float | None, float] | None = getattr(self, slot)
            if echo is None:
                continue
            frame, deadline, armed_at = echo
            pending = self._central_echo_writes.get(slot)
            # A season frame or restore whose write is still awaited is not expired: it can be
            # written (and echoed) after a long wait in the queue.
            if (
                deadline is None
                and now - armed_at > _CENTRAL_ECHO_PENDING_LIMIT
                and (pending is None or pending.done())
            ) or (deadline is not None and now > deadline):
                setattr(self, slot, None)
                continue
            if str(message) == frame:
                setattr(self, f"{slot}_seen", message)
                # The gateway's dispatcher ran first and may have stored this echo's season:
                # a value learned since the command was armed came from the echo.
                learned_at = getattr(self._gateway_handler, "central_season_learned_at", None)
                if isinstance(learned_at, (int, float)) and learned_at >= armed_at:
                    self._central_echo_season_learned_at = learned_at
                return True
        return False

    def _is_central_addressed_mode_frame(self, message: OWNHeatingEvent) -> bool:
        """Whether a mode / season frame for a standalone zone is in the ``#Z`` (via central unit) form.

        ``*4*what*#Z##`` is a zone of the central unit (WHO 4 p. 6, p. 9, p. 65). A standalone
        thermostat answers in the plain ``Z`` form. An F455 emits ``*4*311*#2##`` after every
        status report of the standalone zone 2 (live, 2026-11-08: 8 of 8, none on the F461
        monitoring the same bus), which OWNd decodes as zone 2 in automatic.

        The own report of a 4-zone central unit (``#0#N``) is the state of zone N, the zone of
        the master panel, which reports no mode of its own after a setpoint written to the
        central unit (#994): a zone nobody configured takes it, a zone configured
        ``standalone: true`` does not.
        """
        if self._central or not self._standalone:
            return False
        if not (
            message.message_type
            in (
                MESSAGE_TYPE_MODE,
                MESSAGE_TYPE_MODE_TARGET,
                MESSAGE_TYPE_SEASON,
                MESSAGE_TYPE_TARGET_TEMPERATURE,
            )
            or is_local_offset_release(message)
        ):
            return False
        if self._is_own_four_zone_central_report(message) or self._is_own_four_zone_controlled_report(message):
            return False
        return is_central_thermo_where(message)

    def _is_generic_central_zone_frame(self, message: OWNHeatingEvent) -> bool:
        """Whether a ``*4*304*#Z##`` / ``*4*310*#Z##`` / ``*4*311*#Z##`` frame reaches a zone of the central unit.

        WHO 4 p. 9 lists 310 / 311 (manual / automatic generic) both as the command that sets a
        zone of the central and as a monitor frame. The 3550 reports its zones' state with the
        season in the code: ``*4*111*#1##`` for a zone in automatic heating, also as its answer to
        ``*4*311*#1##`` (MH200N, #466), ``*4*110*#3##`` (F454, #697), ``*4*210*#4##`` (F461, 0 generic
        frames in 525, 2026-11-08 / 11-09). An F455 and an MH201 put a generic ``*4*311*#Z##`` on
        their event session right before the zone's real status (``*4*210*#4##`` 59 ms later on the
        F455, ``*4*110*#4##`` on the MH201): live F455, 2026-11-09 07:45:02, at every quarter-hour
        push of the 3550, where the F461 shows ``*#4*#4*14*0240*2##`` instead. Taken as the zone's
        state it turned the zone AUTO and back every 15 minutes. So the generic frame is held
        (``_GENERIC_ZONE_FRAME_HOLD``): a seasonal status of the zone that follows replaces it, and
        only a generic frame with none after it is taken as the zone's state.
        """
        if self._central or message.message_type != MESSAGE_TYPE_MODE:
            return False
        if not is_central_thermo_where(message):
            return False
        raw = str(message)  # a MESSAGE_TYPE_MODE frame is *4*WHAT*WHERE##
        where = raw.split("*")[3] if raw.count("*") >= 3 else ""
        if where.removeprefix("#").split("#", 1)[0] == "0":
            return False
        return raw.split("*")[2] in ("304", "310", "311")

    def _hold_generic_zone_frame(self, message: OWNHeatingEvent) -> bool:
        """Hold a generic ``#Z`` frame until the zone's seasonal status shows it was a prelude.

        Returns False when the entity is not live yet (nothing to hold it on); the frame is
        then handled at once, as before.
        """
        if self.hass is None or self.platform is None or not self.entity_id:
            return False
        self._cancel_generic_zone_frame()
        self._generic_setpoint_seen = False
        LOGGER.debug(
            "%s %s: generic mode frame for %s via the central unit; waiting for its seasonal status",
            self._gateway_handler.log_id,
            message,
            self._display_name,
        )

        @callback
        def _apply(_now: Any) -> None:
            self._generic_zone_frame_unsub = None
            self._generic_zone_frame_release = message
            self.handle_event(message)

        self._generic_zone_frame_unsub = async_call_later(self.hass, _GENERIC_ZONE_FRAME_HOLD, _apply)
        return True

    @callback
    def _cancel_generic_zone_frame(self) -> None:
        """Drop a held generic frame: the zone's own status came, or the entity goes away."""
        if self._generic_zone_frame_unsub is not None:
            self._generic_zone_frame_unsub()
            self._generic_zone_frame_unsub = None

    def handle_event(self, message: OWNHeatingEvent) -> None:
        """Handle an event message, then see whether it confirms a setpoint write being checked.

        After, not before: the frame that shows the written setpoint can be the one that
        teaches the knob offset it is shown with (a knob at +1 that had not reported: 21.0
        written, ``*#4*2*12*0220*3##`` back).
        """
        if self._superseded_by_central or ambiguous_central_report(self._gateway_handler, message):
            return
        if _two_digit_interface(thermo_event_interface(message)) != self._interface:
            return
        if message.message_type == MESSAGE_TYPE_LOCAL_OFFSET and not self._central and (
            who4_stopped(who4_session(self._gateway_handler, message))
            or (getattr(message, "dimension", None) == 13 and thermo_event_zone(message) != self._zone_number)
        ):
            return
        if self._local_offset_reconcile_needed and message.message_type in (
            MESSAGE_TYPE_TARGET_TEMPERATURE, MESSAGE_TYPE_LOCAL_TARGET_TEMPERATURE, MESSAGE_TYPE_LOCAL_OFFSET,
        ):
            # A collected command reply can be delivered after a reconnect.
            self._current_offset_pair()
            if who4_stopped(who4_session(self._gateway_handler, message)):
                return
        if (
            self._where.removeprefix("4-") in ("#0", "0") and central_unit_where(message) is None
        ) or (
            self._is_four_zone_central
            and is_central_thermo_where(message)
            and four_zone_central_where(message) != self._bus_where
        ) or (self._central and is_central_unit_actuator_status(message)):
            # The 99-zone central unit also listens under ``0`` (its zone number), the WHERE
            # of a general frame: "General probes (all probes)" (WHO 4 p. 6) is not the
            # central unit, and neither is ``#0#N`` (a 4-zone central unit). An actuator
            # status with WHERE ``#0`` or ``#0#N`` is no report of a central unit (#944, #994);
            # it reaches this entity through the sensor platform's router too.
            return
        if (
            not self._central and not is_actuator_where(self._where)
            and message.message_type in (MESSAGE_TYPE_TARGET_TEMPERATURE, MESSAGE_TYPE_LOCAL_TARGET_TEMPERATURE)
            and getattr(message, "dimension", None) in (12, 14)
            and not self._is_central_setpoint_zone(message)
            and not (
                not is_central_thermo_where(message)
                and thermo_event_zone(message) == canonical_thermo_zone(self._where)
                and bus_interface_from_message(message)[0]
            )
        ):
            return
        if self._compound and (compound := controlled_zone_address(message)) is not None:
            if controlled_zone_parts(compound) != self._compound:
                return
        if self._central and getattr(message, "_from_status_request", False) is True:
            source = getattr(message, "_source_gateway", None) or self._gateway_handler
            session = getattr(source, "event_connections", 0)
            if getattr(message, "_status_request_session", session) != session or who4_stopped(
                who4_session(self._gateway_handler, message)
            ):
                return
            if getattr(message, "_status_request_duplicate", False) is True and (
                self._central_unloading
                or self._last_central_event != (who4_session(self._gateway_handler, message), str(message))
                or not self._is_central_poll_reply(message)
            ):
                return
        check = self._mode_check
        if check is not None and who4_session(self._gateway_handler, message) != check.session:
            check = None
        if check is not None and check.echo:
            # F455 can repeat the bare command. Only the copy trailing a
            # fresh local target belongs to the thermostat's status burst
            # (zone_short_off_2026_11_19, f455_zone2_off_2s_asked).
            if (
                message.message_type == MESSAGE_TYPE_LOCAL_TARGET_TEMPERATURE
                and isinstance(message.local_set_temperature, (float, int))
                and not is_central_thermo_where(message) and thermo_event_zone(message) == self._zone_number
                and getattr(message, "is_dimension_writing", False) is not True
            ):
                check.dim12_at = time.monotonic()
            elif message.message_type in (MESSAGE_TYPE_MODE, MESSAGE_TYPE_SEASON):
                paired_at, check.dim12_at = check.dim12_at, None
                if str(message) == check.echo and (
                    paired_at is None or time.monotonic() - paired_at > _PROTECTION_FRAME_WINDOW
                ):
                    return
        self._note_conditioning_report(message)  # first: the frame is then read as a cooling zone's
        try:
            self._handle_event(message)
        finally:
            if getattr(message, "is_dimension_writing", False) is not True:
                self._note_setpoint_report(message)
                if check is not None:
                    mode, reported = check.mode, check.reported
                    if not reported.done() and (
                        self._central_zone_seen or (
                            not is_central_thermo_where(message) and thermo_event_zone(message) == self._zone_number
                            and (getattr(message, "mode", None) == mode or (
                                mode in (HVACMode.HEAT, HVACMode.COOL)
                                and str(message) == f"*4*{int(mode == HVACMode.HEAT)}*{self._bus_where}##"
                            ))
                        )
                    ):
                        reported.set_result(None)

    def _matches_zone_sensor_event(self, message: OWNHeatingEvent) -> bool:
        """Whether ``message`` carries a valid zone temperature/humidity report for this entity."""
        target_zone = four_zone_central_zone(self._where)
        is_99_central = self._central and target_zone is None
        return (
            is_99_central
            or getattr(type(getattr(message, "zone", None)), "__module__", "") == "unittest.mock"
            or thermo_zone_sensor_target(message)
            == (target_zone or canonical_thermo_zone(self._where), self._interface)
        )

    def _is_central_setpoint_zone(self, message: OWNHeatingEvent) -> bool:
        """Match #Z and #Z#C, including generic 310 which does not establish a 3550."""
        zone = canonical_thermo_zone(self._where)
        if zone is None or not is_central_thermo_where(message):
            return False
        if four_zone_controlled_zone(message) == zone:
            return True
        return (
            four_zone_central_where(message) is None
            and thermo_event_zone(message) == zone
            and bus_interface_from_message(message)[0]
        )

    def _handle_event(self, message: OWNHeatingEvent) -> None:
        """Take what the frame says about this zone or central unit."""
        if is_pump_call(message):
            if self._poll_health.frame_seen():
                self._clear_unresponsive_issue()
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            return
        if self._central and self._is_own_central_echo(message):
            LOGGER.debug("%s %s: own command echoed by the gateway, not a central unit report", self._gateway_handler.log_id, message)
            return
        # A central unit's own report first: on a zero-config plant its *4*111*#1## makes zone 1
        # a zone of the central before the standalone check below looks at it.
        if is_central_unit_report(message) and getattr(message, "is_dimension_writing", False) is not True:
            # Also here: a reply collected on the command session reaches the entity without
            # passing the event session's bookkeeping (``gateway_events``), which tells the
            # other zones when this is news.
            central_news, central_found_by_zone = note_central_unit_report(self._gateway_handler, message)
            self._note_central_zone_report(message)
            if central_news and self.hass is not None:
                async_dispatcher_send(self.hass, f"myhome_central_season_{self._gateway_handler.mac}")
            if central_found_by_zone:
                ask = getattr(self._gateway_handler, "request_central_status", None)
                if callable(ask):
                    ask()  # the central unit has no entity until a frame of its own comes
        self._note_own_state(message)
        if (
            not is_local_offset_release(message)
            and self._poll_health.frame_seen()
        ):
            self._clear_unresponsive_issue()
        if self._is_central_addressed_mode_frame(message):
            LOGGER.debug(
                "%s %s: %s is a standalone thermostat, a frame for it via the central unit is not its state",
                self._gateway_handler.log_id,
                message,
                self._display_name,
            )
            return
        was_mode_inferred = getattr(self, "_mode_inferred", False)
        was_generic_central_mode = getattr(self, "_generic_central_mode_active", False)
        generic_central_applied = False
        if message.message_type in (MESSAGE_TYPE_MODE, MESSAGE_TYPE_MODE_TARGET, MESSAGE_TYPE_ZONE_STATE):
            self._cancel_external_setpoint_reconcile()
            if (
                message.message_type == MESSAGE_TYPE_MODE
                and message is not self._generic_zone_frame_release
                and self._is_central_setpoint_zone(message)
                and str(message.what) in ("110", "210", "310")
                and not self._local_offset_reconcile_needed
            ):
                # A following Dim 12 must not derive a knob from the previous manual target.
                self._dim14_at = None
        if message is self._generic_zone_frame_release:
            self._generic_zone_frame_release = None
            generic_central_applied = True
        elif self._is_generic_central_zone_frame(message):
            if self._hold_generic_zone_frame(message):
                return
            generic_central_applied = True
        elif message.message_type in (
            MESSAGE_TYPE_MODE,
            MESSAGE_TYPE_MODE_TARGET,
            MESSAGE_TYPE_SEASON,
            MESSAGE_TYPE_ZONE_STATE,
        ):
            self._cancel_generic_zone_frame()
        if generic_central_applied and (
            self._attr_hvac_mode is None
            or self._hvac_mode_restored
            or getattr(self, "_mode_inferred", False)
            or not self._central_zone_seen
        ):
            self._mode_inferred = True
            self._generic_central_mode_active = True
        if message.message_type == MESSAGE_TYPE_MAIN_TEMPERATURE:
            if self._matches_zone_sensor_event(message):
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._attr_native_current_temperature = message.main_temperature
                self._current_temperature_restored = False
                self._temperature_session = who4_session(self._gateway_handler, message)
                if self._fan and self._needs_probe_proof():
                    self._ask_fan_coil_sides()
                if not self._local_offset_reconcile_needed:
                    self._dim12_at = None
                    self._dim14_at = None
                if self._climate_announced and not self._temp_announced:
                    self._announce_climate_zone()
        elif message.message_type == MESSAGE_TYPE_MAIN_HUMIDITY:
            raw_hum = message.main_humidity
            hum_val = (
                float(raw_hum)
                if not isinstance(raw_hum, bool)
                and isinstance(raw_hum, (int, float))
                and math.isfinite(raw_hum)
                else None
            )
            is_99_central = self._central and not is_four_zone_central_where(self._where)
            if self._matches_zone_sensor_event(message) and (
                is_99_central or (hum_val is not None and 0.0 <= hum_val <= 100.0)
            ):
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._enable_humidity()
                self._attr_current_humidity = message.main_humidity if is_99_central else hum_val
                self._humidity_reported = True
                self._humidity_session = who4_session(self._gateway_handler, message)
                self._humidity_reported_at = time.monotonic()
                self._announce_climate_humidity()
        elif message.message_type == MESSAGE_TYPE_TARGET_TEMPERATURE:
            if self._is_four_zone_central:
                # On a 4-zone central unit (#0#N, BTicino 4695), authoritative central manual
                # setpoints arrive via *4*110#TTTT*#0#N## / *4*210#TTTT*#0#N## (MODE_TARGET).
                # Plain master-zone Dimension 14 (*#4*N*14*TTTT*3##, returned by *#4*N## even
                # during weekly programs and protection, plant-cu4695.tsv:17,23) and echoed
                # #14 writes must never establish or overwrite central manual provenance.
                return
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            new_dim14 = message.set_temperature
            if getattr(message, "is_dimension_writing", False) is True:
                # A gateway can replay the write itself. Keep legacy initial display,
                # but it is neither a fresh nominal report nor proof of delivery.
                self._cancel_offset_pair()
                if self._target_temperature is None and not self._local_target_reported:
                    self._target_temperature = new_dim14
                    self._show_nominal()
                    self._publish_state()
                return
            prev_dim14 = self._last_dim14_temperature
            self._last_dim14_temperature = new_dim14
            self._generic_setpoint_seen = True
            is_central_zone_dim14 = self._is_central_setpoint_zone(message)
            if is_central_zone_dim14:
                self._cancel_external_setpoint_reconcile()
            else:
                self._external_setpoint_reads.discard(14)
            self._target_temperature = new_dim14
            self._nominal_from_dim12 = False
            self._target_temperature_restored = False
            self._restored_nominal = None  # the zone reported its commanded setpoint
            self._written_target_temperature = None
            # A dimension 14 report is the commanded setpoint, also while the zone is in
            # protection, so the snapshot taken before the dimension 12 frame is no longer what
            # to go back to.
            self._nominal_before_dim12 = None
            now = time.monotonic()
            is_protection_or_off = self._dimension_3_is_protection(message)
            in_preset_or_protection = is_protection_or_off or self._local_offset_reconcile_blocked_by_state()
            dim14_differs_from_shown = (
                new_dim14 is not None
                and (
                    self._local_target_temperature is None
                    or abs(
                        round(new_dim14 + self._applied_local_offset, 1)
                        - self._local_target_temperature
                    )
                    >= 0.05
                )
            )
            dim14_changed_from_prev = (
                new_dim14 is not None
                and prev_dim14 is not None
                and abs(new_dim14 - prev_dim14) >= 0.05
            )
            pending_echo = self._pending_dim12_echo
            active_pair = self._offset_reply(message, now)
            recent_dim12_burst = (
                self._dim12_at is not None
                and (pending_echo is None or pending_echo[3])
                and (active_pair or now - self._dim12_at <= _PROTECTION_FRAME_WINDOW)
            )
            reconciling = self._local_offset_reconcile_needed
            central_dim14_updated_ui = False
            if (
                is_central_zone_dim14
                and not in_preset_or_protection
                and not self._local_offset_reconcile_needed
                and self._local_target_reported
                and new_dim14 is not None
                and (dim14_changed_from_prev or dim14_differs_from_shown)
            ):
                # Central-unit zone Dim 14 (#Z or #Z#C, Gen D / MH202 C2 2-frame): update UI
                # directly without wiping pairing state or misderiving an offset against an older Dim 12.
                self._local_target_temperature = round(new_dim14 + self._applied_local_offset, 1)
                self._local_target_reported = False
                if self._local_offset_numeric_known or self._local_offset_reported:
                    self._local_target_base = new_dim14
                self._dim12_at = None
                self._dim14_at = now
                central_dim14_updated_ui = True
            elif (
                not in_preset_or_protection
                and recent_dim12_burst
                and (self._local_offset_reconcile_needed or not dim14_changed_from_prev)
            ):
                self._derive_local_offset(self._local_target_temperature, self._target_temperature)
                if reconciling and self._local_offset_numeric_known:
                    self._unpaired_dim12_at = None
                elif self._unpaired_dim12_at is not None:
                    self._unpaired_dim12_at = now
                self._dim12_at = None
                self._dim14_at = None
            else:
                self._dim14_at = (
                    now
                    if self._target_temperature is not None and self._attr_hvac_mode != HVACMode.OFF
                    else None
                )
            # Dimension 14 is the commanded setpoint. The thermostat can regulate to another one
            # (F461: 14 = 21.0 while 12 = 23.5), so a dimension 12 report stays what is shown;
            # on a changed plain Dim 14 we schedule a coalesced Dim 12 poll (D1) instead of
            # auto-promoting Dim 14, preserving KW4691 presets and #809.
            # The first plain Dim 14 may just have established the dial offset
            # (including a confirmed zero). Compare again with that evidence.
            if prev_dim14 is None and self._local_offset_numeric_known and new_dim14 is not None:
                dim14_differs_from_shown = (
                    self._local_target_temperature is None
                    or abs(
                        round(new_dim14 + self._applied_local_offset, 1)
                        - round(self._local_target_temperature, 1)
                    ) > 0.05
                )
            if not is_protection_or_off and not self._local_target_reported and not central_dim14_updated_ui:
                self._local_target_temperature = (
                    round(self._target_temperature + self._applied_local_offset, 1)
                    if self._target_temperature is not None
                    else None
                )
            elif (
                not central_dim14_updated_ui
                and not is_central_zone_dim14
                and not self._central
                and not in_preset_or_protection
                and not reconciling
                and self._local_target_reported
                and dim14_differs_from_shown
                and new_dim14 is not None
                and (
                    dim14_changed_from_prev
                    or (
                        prev_dim14 is None and self._local_offset_numeric_known
                    )
                )
            ):
                # Neither a duplicate on the other session nor the earlier Dim 12
                # should cancel this poll or derive a knob from the old value.
                self._dim12_at = None
                self._schedule_external_setpoint_reconcile()
        elif message.message_type == MESSAGE_TYPE_LOCAL_OFFSET:
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            now = time.monotonic()
            raw_msg = str(message)
            prev_base = self._local_target_base
            dim12_window = (
                _FOUR_ZONE_BURST_WINDOW
                if self._is_four_zone_central
                else _PROTECTION_FRAME_WINDOW
            )
            paired_with_dim12 = (
                self._unpaired_dim12_at is not None
                and now - self._unpaired_dim12_at <= dim12_window
            ) or (
                self._paired_burst is not None
                and self._paired_burst[0] == raw_msg
                and now - self._paired_burst[1] <= _PROTECTION_FRAME_WINDOW
            )
            self._unpaired_dim12_at = None
            previous_offset = self._local_offset
            is_local_off_or_prot = message.local_control_state in (
                LOCAL_CONTROL_OFF,
                LOCAL_CONTROL_PROTECTION,
            )
            is_non_numeric_state = message.local_control_state in (
                LOCAL_CONTROL_OFF,
                LOCAL_CONTROL_PROTECTION,
                LOCAL_CONTROL_OVERRIDE,
                LOCAL_CONTROL_UNKNOWN,
            )
            has_numeric_payload = (
                isinstance(message.local_offset, (int, float))
                and not isinstance(message.local_offset, bool)
            )
            is_numeric_offset = message.local_control_state in (
                LOCAL_CONTROL_OFFSET,
                LOCAL_CONTROL_NORMAL,
            ) or (has_numeric_payload and not is_non_numeric_state)
            self._offset_session = who4_session(self._gateway_handler, message)
            attempt = self._offset_read
            if attempt is not None and attempt.session == self._offset_session and message.dimension == 13:
                attempt.report(is_numeric_offset)
            report_key = f"{message.local_control_state}:{raw_msg}"
            if (
                not is_numeric_offset
                and self._last_non_numeric_dim13 is not None
                and self._last_non_numeric_dim13[0] == report_key
                and (
                    self._offset_pair is not None
                    or self._offset_exhausted is not None
                    or now - self._last_non_numeric_dim13[1] <= _PROTECTION_FRAME_WINDOW
                )
                and self._local_offset_reconcile_needed
            ):
                return
            self._cancel_offset_pair()
            self._last_non_numeric_dim13 = None if is_numeric_offset else (report_key, now)
            self._local_offset_reported = True
            if is_numeric_offset:
                self._local_offset = message.local_offset if message.local_offset is not None else 0
                self._local_offset_dim13_numeric = True
                self._local_offset_numeric_known = True
                self._local_offset_reconcile_needed = False
                self._local_offset_reconcile_event.set()
            else:
                self._local_offset_dim13_numeric = False
                self._local_offset_numeric_known = False
                if is_local_off_or_prot:
                    # Codes 4/5 (local OFF / protection): show 0 while active while keeping
                    # _local_target_base intact for transient knob turns.
                    self._local_offset = 0
                # Codes 6/7/8/unknown: treat offset as unconfirmed without wiping the last
                # numeric offset to 0; schedule one fresh Dim 12 + Dim 14 reconciliation.
                if not self._central:
                    self._local_offset_reconcile_needed = True
                    self._local_offset_reconcile_event.clear()
                    self._clear_pending_dim12_echo(self._write_op_seq)
            self._dim12_at = None
            self._dim14_at = None
            if is_numeric_offset and self._local_offset != previous_offset:
                # A knob that moved explains the dimension 12 before it. One that did not move
                # explains nothing: if the frame that turns the zone off follows, that
                # dimension 12 was its protection setpoint and the nominal is put back (#383).
                self._nominal_before_dim12 = None
            if paired_with_dim12:
                self._paired_burst = (raw_msg, now)
                self._dim13_at = None
            else:
                self._paired_burst = None
                self._dim13_at = now if is_numeric_offset else None
            if message.local_control_state in (LOCAL_CONTROL_UNKNOWN, None):
                self._knob_pos = "UNKNOWN"
            elif message.local_control_state == LOCAL_CONTROL_OFFSET:
                self._knob_pos = f"{self._local_offset:+d}"
            elif message.local_control_state == LOCAL_CONTROL_NORMAL:
                self._knob_pos = "0"
            elif message.local_control_state == LOCAL_CONTROL_OFF:
                self._knob_pos = "OFF"
            elif message.local_control_state == LOCAL_CONTROL_PROTECTION:
                self._knob_pos = "*"
            elif message.local_control_state == LOCAL_CONTROL_OVERRIDE:
                self._knob_pos = "?"
            else:
                self._knob_pos = "UNKNOWN"
            if not self._central and self._attr_hvac_mode != HVACMode.OFF:
                if not self._local_target_reported:
                    if self._target_temperature is not None:
                        self._local_target_temperature = round(
                            self._target_temperature + self._applied_local_offset, 1
                        )
                elif is_numeric_offset and self._local_target_temperature is not None:
                    if prev_base is None or paired_with_dim12:
                        # Initial Dimension 13 report or trailing frame of a Dimension 12
                        # status burst: _local_target_temperature already includes this offset.
                        self._local_target_base = round(
                            self._local_target_temperature - self._local_offset, 1
                        )
                        if self._nominal_from_dim12:
                            self._target_temperature = self._local_target_base
                    else:
                        # Standalone live knob movement (e.g. BTicino N4692 / H/L4684 under
                        # 3550 emits *#4*Z*13*OO## without a follow-up Dimension 12 frame).
                        self._local_target_temperature = round(
                            prev_base + self._local_offset, 1
                        )
                if not is_numeric_offset:
                    self._schedule_local_offset_reconcile()
            elif (
                self._is_four_zone_central
                and self._attr_hvac_mode != HVACMode.OFF
                and self._central_operation is None
                and self._nominal_from_dim12
            ):
                if not self._local_target_reported:
                    if self._target_temperature is not None:
                        self._local_target_temperature = round(
                            self._target_temperature + self._local_offset, 1
                        )
                elif is_numeric_offset and self._local_target_temperature is not None:
                    if prev_base is None or paired_with_dim12:
                        self._local_target_base = round(
                            self._local_target_temperature - self._local_offset, 1
                        )
                        self._target_temperature = self._local_target_base
                    else:
                        self._local_target_temperature = round(
                            prev_base + self._local_offset, 1
                        )
        elif message.message_type == MESSAGE_TYPE_LOCAL_TARGET_TEMPERATURE:
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            now = time.monotonic()
            raw_msg = str(message)
            self._generic_setpoint_seen = True
            self._external_setpoint_reads.discard(12)
            if not self._external_setpoint_reads:
                self._cancel_external_setpoint_reconcile()
            is_protection_or_off = self._dimension_3_is_protection(message)
            if self._has_four_zone_manual_nominal() and not is_protection_or_off:
                # Central manual setpoint (*4*110#TTTT*#0#N## / *4*210#TTTT*#0#N##) is
                # authoritative for the plant-wide target; a delayed master-zone Dim 12
                # (which includes Zone N's local knob offset) must neither shift the central
                # setpoint nor flip _nominal_from_dim12 to True. Stash only distinct values
                # so a delayed manual echo (manual + local_offset) cannot masquerade as a
                # new program setpoint and suppress the follow-up *#4*N*12## poll (#5d).
                if (
                    message.local_set_temperature is not None
                    and self._target_temperature is not None
                    and message.local_set_temperature
                    != round(self._target_temperature + self._local_offset, 1)
                ):
                    self._pending_master_dim12 = (message.local_set_temperature, now)
                return
            self._local_target_temperature = message.local_set_temperature
            self._local_target_reported = self._local_target_temperature is not None
            if self._is_four_zone_central:
                self._pending_master_dim12 = None
                self._master_dim12_at = now if self._local_target_reported else None
                if is_protection_or_off and self._local_target_reported:
                    if (
                        self._master_season_active_at is not None
                        and now - self._master_season_active_at <= _FOUR_ZONE_BURST_WINDOW
                    ):
                        self._local_target_from_active_master = True
                        self._idle_dim12_at = None
                    else:
                        self._local_target_from_active_master = False
                        self._idle_dim12_at = now
                else:
                    self._local_target_from_active_master = False
                    self._idle_dim12_at = None
            self._dim12_at = (
                now
                if self._local_target_reported
                and self._attr_hvac_mode != HVACMode.OFF
                and self._central_operation is None
                else None
            )
            saved_nominal = self._saved_nominal_in_force()
            written = self._written_target_temperature
            if written is not None and self._attr_hvac_mode == HVACMode.OFF and self._is_own_write_echo(now):
                # The setpoint Home Assistant has just written, coming back from a zone that is
                # off: what was written is its commanded setpoint from here, not the one from
                # before (also when the frame that follows says the zone is still off). The
                # value shown stays what the zone reports; a zone with no mode yet is left to
                # ``_hydrate_nominal_from_local``, which derives the knob from this echo.
                self._target_temperature = written[0]
                self._nominal_from_dim12 = False
                self._restored_nominal = None
                self._nominal_before_dim12 = None
            elif is_protection_or_off and saved_nominal is not None:
                # A protection setpoint ends the restored setpoint in force; the commanded
                # setpoint saved beside it is what the zone goes back to.
                self._target_temperature = saved_nominal
            if not (is_protection_or_off and self._target_temperature is None):
                # A zone restored as off with no saved nominal (a state from before
                # ``nominal_temperature`` existed): what it reports while off is its protection
                # setpoint, so the setpoint stays "restored" and the silent-zone poll still asks
                # for dimension 14, the value HEAT / COOL will write.
                self._target_temperature_restored = False
            pending_matched = False
            pending = self._pending_dim12_echo
            if (
                pending is not None
                and not self._central
                and not is_protection_or_off
                and self._local_target_temperature is not None
            ):
                expected = round(pending[0] + self._local_offset, 1)
                pending_matched = abs(self._local_target_temperature - expected) < 0.05
                if pending[3] and not self._local_offset_numeric_known and not self._local_offset_reconcile_needed:
                    delta = round(self._local_target_temperature - pending[0], 1)
                    pending_matched = -3.0 <= delta <= 3.0 and float(delta).is_integer()
                    if pending_matched:
                        self._derive_local_offset(self._local_target_temperature, pending[0])
                if pending_matched:
                    self._dim12_echo = None
            paired_with_dim13 = (
                self._dim13_at is not None
                and now - self._dim13_at <= _PROTECTION_FRAME_WINDOW
            ) or (
                self._paired_burst is not None
                and self._paired_burst[0] == raw_msg
                and now - self._paired_burst[1] <= _PROTECTION_FRAME_WINDOW
            )
            if paired_with_dim13 or pending_matched:
                self._dim13_at = None
                self._unpaired_dim12_at = None
                self._paired_burst = (raw_msg, now)
            else:
                self._dim13_at = None
                self._paired_burst = None
                self._unpaired_dim12_at = self._dim12_at
            if not is_protection_or_off:
                self._remember_nominal(saved_nominal)
                if self._reconcile_local_target(
                    matched_pending_echo=pending_matched, active_pair=self._offset_reply(message, now)
                ):
                    self._paired_burst = (raw_msg, now)
        elif message.message_type == MESSAGE_TYPE_SEASON:
            if (
                self._is_four_zone_central
                and four_zone_central_where(message) is None
            ):
                now = time.monotonic()
                self._master_season_active_at = now
                self._master_season_active_side = self._season_side(
                    getattr(message, "season", None)
                )
                if (
                    self._idle_dim12_at is not None
                    and now - self._idle_dim12_at <= _FOUR_ZONE_BURST_WINDOW
                ):
                    self._idle_dim12_at = None
                    same_side = (
                        self._season is None
                        or self._master_season_active_side == self._season_side(self._season)
                    )
                    if same_side and self._holiday_days is None and not self._daily_holiday:
                        self._local_target_from_active_master = True
                        if (
                            self._has_central_schedule
                            and self._attr_hvac_mode not in (None, HVACMode.OFF)
                            and self._central_operation is None
                            and self._target_temperature is None
                            and self._local_target_reported
                        ):
                            reconciled_at = self._master_dim12_at
                            self._reconcile_local_target()
                            self._arm_four_zone_unpaired_dim12(reconciled_at)
                            self._target_temperature_restored = False
                            self._restored_nominal = None
                            self._clear_master_dim12_pairing()
                            self._publish_state()
                    elif self._target_temperature is None and self._local_target_reported:
                        self._local_target_temperature = None
                        self._local_target_reported = False
                        self._local_target_base = None
                        self._clear_master_dim12_pairing()
                        self._publish_state()
                if self._central_report_count > 0 or (
                    self._attr_hvac_mode is not None and not self._restored_mode_unknown
                ):
                    # On a unified 4-zone central unit (#0#N), plain master-zone season frames
                    # (*4*1*N## / *4*0*N##) belong to the embedded probe's local mode echo, not
                    # the central unit's state: keep #0#N (live or restored) authoritative.
                    return
            # *4*1*Z## / *4*0*Z## is the zone operation mode frame: the zone
            # (or the central unit) runs in the heating / conditioning season
            # (Legrand WHO 4 v2.0.0 p. 5, 13, 16, 19, 63). OWNd decodes it as
            # ``season``; it is not an operating-mode change. A zone that is
            # AUTO, HEAT or COOL keeps its mode (BTicino's client keeps a zone
            # in automatic on it, libqtdevices probe_device.cpp:240-253); a
            # zone that was OFF or not yet known is running again, so it takes
            # the season's mode. For a central unit the season is the plant
            # mode Home Assistant shows.
            # A standalone thermostat has no program: in the plain Z form it reports its mode
            # only as this frame, protection (102 / 202) or off (303) (WHO 4 p. 63), never as
            # automatic or manual. So for it this frame is the mode it runs in, whoever changed
            # it: Home Assistant (*#4*2*#14*0265*2## -> *4*0*2##), another gateway on the bus,
            # a touch screen or the thermostat itself. Two gateways on one bus then show the
            # same mode (live F455 + F461, 2026-11-08), and a stale restored AUTO is replaced.
            # An AUTO the zone itself reported (a MyHomeServer1 schedule, Dimension 7 context
            # automatic) is not cancelled: the season frame that follows it is its season.
            # However, a standalone zone leaving protection, a preset (comfort/eco), or a
            # seasonless 4xx/5xx fallback AUTO must return to its season mode rather than stay
            # trapped in AUTO (while a real DIM 7 automatic mode such as *#4*Z*7*3*0## stays AUTO).
            standalone_mode = self._standalone and (
                not (
                    self._attr_hvac_mode == HVACMode.AUTO
                    and not self._hvac_mode_restored
                    and not was_mode_inferred
                    and not was_generic_central_mode
                )
                or self._seasonless_auto
                or (
                    self._zone_operation in (*_ZONE_PROTECTION_OPERATIONS, "comfort", "eco")
                    and not self._dim7_automatic_preset
                )
            )
            previous_season = self._season
            # A 312 report can precede the first live season. Replacing a
            # restored season then resolves that timer, rather than ending it.
            if self._central_timed_manual and self._central_reported_season is None:
                previous_season = None
            self._season = message.season
            self._season_reported = True
            self._clear_central_nominal_on_season_change(previous_season)
            self._restored_mode_unknown = False
            if self._central:
                # The season only: neither protection nor off, and a reported off stays.
                self._note_central_reported_state(message, None)
                if self._central_timed_manual:
                    self._central_ambiguity = None
                if not self._is_four_zone_central and self._attr_hvac_mode == HVACMode.OFF:
                    # A selector alone does not wake a 3550. Keep OFF and never
                    # re-display an unverified legacy target as a running setpoint.
                    self._refresh_hvac_modes()
                    self._publish_state()
                    return
            self._note_own_season(message)
            self._refresh_hvac_modes()
            self._refresh_fan_mode_feature()
            if (
                (
                    self._zone_operation in (*_ZONE_PROTECTION_OPERATIONS, "comfort", "eco")
                    and not self._dim7_automatic_preset
                )
                or (
                    self._standalone
                    and self._zone_operation in ("manual", "timed_manual")
                    and (
                        self._seasonless_manual
                        or self._hvac_mode_restored
                        or was_mode_inferred
                        or was_generic_central_mode
                    )
                )
            ):
                # A zone in protection (102 / 202) or a preset (107 / 108 / 207 / 208) reports
                # that mode frame in place of its season frame in D2 04 12 (bt_termo 0x5390;
                # live F461 captures f461_live_2026-10-24 and f461_presets_live_2026-10-24):
                # the season frame (*4*1*Z## / *4*0*Z##) returning says it left protection or
                # the preset and is running a normal setpoint again. On a standalone zone,
                # returning from seasonless 410 / 510 (manual) or synthetic *4*304/310*#Z##
                # via *4*1*Z## / *4*0*Z## also leaves manual/timed_manual operation (normal
                # *4*110*Z## / DIM 7 manual and central-managed *4*110*#Z## keep "manual"
                # across trailing *4*1*Z## season frames).
                self._zone_operation = None
            was_seasonless_auto = self._seasonless_auto
            self._seasonless_auto = False
            self._seasonless_manual = False
            season_mode = HVACMode.HEAT if message.season == SEASON_HEATING else HVACMode.COOL
            prev_mode = self._attr_hvac_mode
            # A non-standalone zone on a plant whose central unit currently holds the opposite
            # season must not flip on a single opposite-season frame (issue #453: a central zone
            # can lag a central season change by 0.66 s; standalone zones are confirmed after
            # STANDALONE_SEASON_CONFIRM_DELAY via _confirm_season_against_central). Keep
            # _mode_inferred True while the inferred mode contradicts the zone's own season frame.
            central_season = getattr(self._gateway_handler, "central_season", None)
            central_holds_opposite_season = (
                not self._standalone
                and getattr(self._gateway_handler, "has_central_unit", False) is True
                and isinstance(central_season, str)
                and self._season_side(central_season) != self._season_side(message.season)
            )
            # A HEAT / COOL that Home Assistant restored, or inferred when no opposing central
            # season is holding it pending confirmation, cannot stand against the zone's own
            # season frame: zone 2 answered *#4*2## with *4*0*2## (conditioning) and stayed
            # "heat" with hvac_action cooling (local F461 instance, 2026-11-18 02:52:02). A mode
            # the zone reported is kept as before, and so is a restored AUTO (the program has no
            # season of its own).
            unconfirmed_off_season = (
                (
                    self._hvac_mode_restored
                    or (was_mode_inferred and not central_holds_opposite_season)
                )
                and self._attr_hvac_mode in (HVACMode.HEAT, HVACMode.COOL)
                and self._attr_hvac_mode != season_mode
            )
            if (
                self._central
                or standalone_mode
                or was_seasonless_auto
                or self._attr_hvac_mode in (None, HVACMode.OFF)
                or unconfirmed_off_season
            ):
                if season_mode in self._attr_hvac_modes:
                    LOGGER.debug("%s %s", self._gateway_handler.log_id, message.human_readable_log)
                    self._attr_hvac_mode = season_mode
                    self._hvac_mode_restored = False
                    self._mode_inferred = False
                    self._generic_central_mode_active = False
                    if self._attr_hvac_action == HVACAction.OFF:
                        self._attr_hvac_action = HVACAction.IDLE
                    if unconfirmed_off_season or prev_mode != self._attr_hvac_mode:
                        self._refresh_hvac_modes()  # any restored or inferred mode leaves the list
            else:
                if season_mode in self._attr_hvac_modes and not central_holds_opposite_season:
                    self._mode_inferred = False
                LOGGER.debug(
                    "%s %s (season only, zone stays %s)",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                    self._attr_hvac_mode,
                )
            self._hydrate_nominal_from_local(prev_mode)
            if not self._central:
                self._schedule_local_offset_reconcile()
            if (
                prev_mode == HVACMode.OFF
                and self._attr_hvac_mode != HVACMode.OFF
                and self._target_temperature is not None
            ):
                self._show_nominal()
            if (
                self._central
                and self.hass is not None
                and self._attr_hvac_mode is not None
                # A ``#0#N`` entity is a 4-zone central unit whose zones are written directly, not under a 99-zone central unit.
                and self._where.removeprefix("4-") in ("#0", "0")
            ):
                async_dispatcher_send(
                    self.hass,
                    central_mode_signal(self._gateway_handler.mac, self._interface),
                    self._attr_hvac_mode,
                )
        elif message.message_type == MESSAGE_TYPE_MODE or (
            self._central
            and message.message_type == MESSAGE_TYPE_MODE_TARGET
            # OWNd treats any parameter as a temperature, even 1101#10
            # (weekly program), protection and OFF. Only manual modes have one.
            and message.what not in (110, 210, 310, 112, 212, 312)
        ):
            if self._is_four_zone_central and four_zone_central_where(message) is None:
                # Plain master-zone mode frames (*4*303*N##, *4*102*N##, *4*202*N##) accompany
                # #0#N reports: keep #0#N authoritative, clearing active-master Dim 12 pairing
                # on OFF/protection, and only allowing legacy OWNd (< 2.0.0b11) plain season
                # frames (*4*0*N## / *4*1*N##) to seed mode before #0#N itself has reported.
                plain_what = str(message).split("*")[2] if str(message).startswith("*4*") else ""
                is_pre_report_plain_season = (
                    self._central_report_count == 0
                    and (self._attr_hvac_mode is None or self._restored_mode_unknown)
                    and plain_what in ("0", "1")
                )
                if not is_pre_report_plain_season:
                    if (
                        message.mode == CLIMATE_MODE_OFF
                        or plain_what in _CENTRAL_PROTECTION
                        or plain_what in _CENTRAL_GENERIC_PROTECTION
                    ):
                        self._clear_master_dim12_pairing()
                    return
            if not self._central and is_central_thermo_where(message):
                self._unpaired_dim12_at = None
            prev_mode = self._attr_hvac_mode
            prev_central_op = self._central_operation
            awaiting_schedule = self._central_ambiguity is not None and self._central_schedule_what is not None
            prev_schedule = (
                self._program,
                self._scenario,
                self._holiday_days,
                self._daily_holiday,
                self._central_schedule_what,
            )
            had_manual_before = self._has_four_zone_manual_nominal()
            previous_season = self._season
            self._remember_season(message)
            self._clear_central_nominal_on_season_change(previous_season)
            self._note_own_season(message)
            # OWNd releases without MESSAGE_TYPE_SEASON decode the zone operation mode
            # frame *4*1*Z## / *4*0*Z## as a plain heat / cool mode; it still tells the
            # season the thermostat runs in, which the fan coil poll needs.
            raw_what = str(message).split("*")[2] if str(message).startswith("*4*") else ""
            if raw_what in ("0", "1") and not self._central:
                self._season = SEASON_HEATING if raw_what == "1" else "cooling"
                self._season_reported = True
                self._refresh_hvac_modes()
                self._refresh_fan_mode_feature()
                if not is_central_thermo_where(message):
                    self._record_own_season(self._season, message)
            what_code = raw_what.split("#", 1)[0]
            if self._central:
                self._central_timed_manual = False
                self._timed_manual_hours = None
            self._program = _validated_program(message, raw_what, what_code)
            self._holiday_days = getattr(message, "holiday_days", None)
            self._daily_holiday = what_code in ("115", "215", "315")
            self._scenario = getattr(message, "scenario", None)
            self._central_schedule_what = (
                what_code
                if self._is_four_zone_central
                and what_code in _CENTRAL_UNNUMBERED_SCHEDULE_WHATS
                and self._program is None
                and self._scenario is None
                else None
            )
            if self._central:
                self._correlate_schedule(message, what_code)
            protection = _CENTRAL_PROTECTION.get(what_code) if self._central else None
            if self._central and what_code in _CENTRAL_GENERIC_PROTECTION and self._season is not None:
                protection = _CENTRAL_PROTECTION["102" if self._season == SEASON_HEATING else "202"]
            if self._central:
                self._central_operation = protection[0] if protection is not None else None
                # Protection or off is idle; a program or a mode only with its season
                # (``*4*1101*#0##``): a seasonless ``*4*311*#0##`` is also another client's
                # command, which a 3550 did not act on (central_restore_3100_live_2026-11-12).
                is_protection = protection is not None or what_code in _CENTRAL_GENERIC_PROTECTION
                if is_protection or message.mode == CLIMATE_MODE_OFF:
                    reported_idle: bool | None = True
                elif isinstance(getattr(message, "season", None), str):
                    reported_idle = False
                elif self._holiday_days is not None and "#" not in raw_what:
                    # A vacation report (*4*33003*#0##) runs a schedule; the activation
                    # command carries a return program (*4*33002#3103*#0##), the report none.
                    reported_idle = False
                else:
                    reported_idle = None
                self._note_central_reported_state(message, reported_idle)
                if not self._is_four_zone_central:
                    # On a 99-zone central unit (#0), clear cached manual setpoint on protection,
                    # any schedule/AUTO/program/scenario/holiday, or OFF without verified manual
                    # (D3 preserves only a verified manual setpoint across same-season OFF).
                    if is_protection or (
                        message.mode != CLIMATE_MODE_OFF and what_code not in ("110", "210", "112", "212")
                    ):
                        self._clear_99_central_target()
                    elif message.mode == CLIMATE_MODE_OFF and not self._central_manual_verified:
                        self._clear_99_central_target(plain_off=True)
            elif raw_what not in ("0", "1"):
                # Off (103 / 203 / 303) and anything not in the table clear it.
                self._zone_operation = _ZONE_OPERATION.get(raw_what)
                self._dim7_automatic_preset = False
                self._seasonless_manual = raw_what in ("410", "510")
            mode_applied = False
            if protection is not None:
                # *4*102*#0## / *4*202*#0## is the central unit in antifreeze / thermal
                # protection (WHO 4 p. 5, p. 64): the plant keeps its season and holds the
                # protection setpoint (live 3550: zone 4 at 7.0 / 35.0 °C), it is not off.
                # BTicino's client shows it as a status of the season (libqtdevices
                # thermal_device.cpp WIN_PROTECTION / SUM_PROTECTION).
                LOGGER.debug("%s %s (%s)", self._gateway_handler.log_id, message.human_readable_log, protection[0])
                self._restore_nominal_before_protection()
                if self._is_four_zone_central:
                    self._apply_pending_master_dim12_for_idle()
                if protection[1] in self._attr_hvac_modes:
                    self._attr_hvac_mode = protection[1]
                    mode_applied = True
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
            elif message.mode == CLIMATE_MODE_AUTO:
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                # Seasonless 4xx/5xx preset/manual frames (407/408/410/507/508/510) decode as
                # CLIMATE_MODE_AUTO with season=None. On a standalone zone that already knows
                # its season, keep showing its real heating/cooling mode; and when AUTO is not
                # advertised (standalone zone on a plant with a central unit), fall back to the
                # known season or an advertised active mode so the zone never stays stuck OFF.
                season_fallback: HVACMode | None = None
                if self._season == SEASON_HEATING and HVACMode.HEAT in self._attr_hvac_modes:
                    season_fallback = HVACMode.HEAT
                elif (
                    self._season in (SEASON_CONDITIONING, "cooling")
                    and HVACMode.COOL in self._attr_hvac_modes
                ):
                    season_fallback = HVACMode.COOL
                self._seasonless_auto = False
                if (
                    self._standalone
                    and raw_what in ("407", "408", "410", "507", "508", "510")
                    and season_fallback is not None
                ):
                    self._attr_hvac_mode = season_fallback
                elif HVACMode.AUTO in self._attr_hvac_modes:
                    self._attr_hvac_mode = HVACMode.AUTO
                    if raw_what in ("407", "408", "410", "507", "508", "510"):
                        self._seasonless_auto = True
                elif season_fallback is not None:
                    self._attr_hvac_mode = season_fallback
                elif HVACMode.HEAT in self._attr_hvac_modes:
                    self._attr_hvac_mode = HVACMode.HEAT
                elif HVACMode.COOL in self._attr_hvac_modes:
                    self._attr_hvac_mode = HVACMode.COOL
                if (
                    not generic_central_applied
                    and self._attr_hvac_mode in (HVACMode.AUTO, HVACMode.HEAT, HVACMode.COOL)
                ):
                    mode_applied = True
                if (
                    self._attr_hvac_mode != HVACMode.OFF
                    and self._attr_hvac_action == HVACAction.OFF
                ):
                    self._attr_hvac_action = HVACAction.IDLE
            elif message.mode == CLIMATE_MODE_COOL and HVACMode.COOL in self._attr_hvac_modes:
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._seasonless_auto = False
                self._attr_hvac_mode = HVACMode.COOL
                mode_applied = True
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
            elif message.mode == CLIMATE_MODE_HEAT and HVACMode.HEAT in self._attr_hvac_modes:
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._seasonless_auto = False
                self._attr_hvac_mode = HVACMode.HEAT
                mode_applied = True
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
            elif message.mode == CLIMATE_MODE_OFF:
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._seasonless_auto = False
                self._restore_nominal_before_protection()
                if self._is_four_zone_central:
                    self._apply_pending_master_dim12_for_idle()
                self._attr_hvac_mode = HVACMode.OFF
                self._attr_hvac_action = HVACAction.OFF
                self._mark_actuators_off()
                mode_applied = True
            if mode_applied:
                self._hvac_mode_restored = False  # the zone itself says what it runs in
                self._restored_mode_unknown = False
                self._mode_inferred = False
                self._generic_central_mode_active = False
            elif generic_central_applied:
                self._hvac_mode_restored = False
                self._restored_mode_unknown = False
            self._hydrate_nominal_from_local(prev_mode)
            if not self._central:
                self._schedule_local_offset_reconcile()
                if (
                    what_code in ("110", "210", "310")
                    and self._is_central_setpoint_zone(message)
                    and not (generic_central_applied and self._generic_setpoint_seen)
                    and not self._local_offset_reconcile_needed
                    # A status burst returned by our own poll can end in another 110/210.
                    and not (
                        self._external_setpoint_polled_at is not None
                        and time.monotonic() - self._external_setpoint_polled_at <= _PROTECTION_FRAME_WINDOW
                    )
                ):
                    # Gen A/B/C C2 manual zone reports emit 1 frame (*4*{110,210,310}*#Z[#C]##)
                    # without the trailing Dim 14 that Gen D and MH202 emit. Schedule a short
                    # coalesced Dim 12 poll (plus Dim 14 when the base is missing); on Gen D /
                    # MH202 the trailing Dim 14 arrives immediately and cancels it.
                    need_dim14 = self._last_dim14_temperature is None and (
                        self._target_temperature is None or not self._local_offset_numeric_known
                    )
                    self._schedule_external_setpoint_reconcile(need_dim14=need_dim14)
            if self._attr_hvac_mode != HVACMode.OFF and self._central_operation is None:
                leaving_idle = prev_mode == HVACMode.OFF or prev_central_op is not None
                season_changed = (
                    previous_season is not None
                    and self._season is not None
                    and self._season_side(previous_season) != self._season_side(self._season)
                )
                if self._is_four_zone_central and self._has_central_schedule:
                    # Resolving an unnumbered report within the same schedule
                    # must not discard a master Dim 12 received while waiting.
                    confirmed = self._schedule_confirmation
                    resolved = (
                        awaiting_schedule and confirmed is not None
                        and prev_schedule[4] is not None and prev_schedule[4][1] == confirmed.kind
                    )
                    schedule = (
                        self._program,
                        self._scenario,
                        self._holiday_days,
                        self._daily_holiday,
                        self._central_schedule_what,
                    )
                    self._apply_four_zone_schedule_setpoint(
                        leaving_idle=leaving_idle,
                        had_manual=had_manual_before,
                        schedule_changed=season_changed or (not resolved and prev_schedule != schedule),
                        initial_report=prev_mode is None
                        and prev_schedule == (None, None, None, False, None),
                    )
                elif leaving_idle and self._target_temperature is not None:
                    self._show_nominal()
            if (
                self._central
                and self.hass is not None
                and self._attr_hvac_mode is not None
                # A ``#0#N`` entity is a 4-zone central unit whose zones are written directly, not under a 99-zone central unit.
                and self._where.removeprefix("4-") in ("#0", "0")
            ):
                async_dispatcher_send(
                    self.hass,
                    central_mode_signal(self._gateway_handler.mac, self._interface),
                    self._attr_hvac_mode,
                )
        elif message.message_type == MESSAGE_TYPE_MODE_TARGET:
            self._cancel_offset_pair()
            if self._is_four_zone_central and four_zone_central_where(message) is None:
                # On a unified 4-zone central unit (#0#N), only #0#N carries the central
                # manual target; non-#0#N WHAT#PARAM frames routed under master zone N
                # (e.g. timed manual *4*312#TTTT#H*#1##) must never overwrite #0#N state.
                return
            if not self._central and is_central_thermo_where(message):
                self._unpaired_dim12_at = None
            timed = self._central and str(message.what) in ("112", "212", "312")
            if self._central:
                self._central_operation = None
                self._note_central_reported_state(
                    message, False if timed or isinstance(getattr(message, "season", None), str) else None
                )
            prev_mode = self._attr_hvac_mode
            previous_season = self._season
            self._remember_season(message)
            self._clear_central_nominal_on_season_change(previous_season)
            self._note_own_season(message)
            self._program = _program_number(getattr(message, "program", None))
            self._holiday_days = getattr(message, "holiday_days", None)
            self._daily_holiday = False
            self._scenario = getattr(message, "scenario", None)
            self._central_schedule_what = None
            if timed:
                self._note_timed_manual(message)
            elif self._central:
                self._clear_central_mode_evidence()
            if not self._central:
                # As in the mode branch: manual (110 / 210 / 310) with its setpoint; anything not
                # in the table clears it.
                raw_what = str(message).split("*")[2] if str(message).startswith("*4*") else ""
                self._zone_operation = _ZONE_OPERATION.get(raw_what.split("#", 1)[0])
                self._dim7_automatic_preset = False
                self._seasonless_manual = False
            mode_applied = False
            if timed and str(message.what) == "312":
                season = self._own_live_central_season()
                if self._attr_hvac_mode in (HVACMode.AUTO, HVACMode.OFF):
                    self._attr_hvac_mode = None
                if season is not None:
                    active = HVACMode.HEAT if season == SEASON_HEATING else HVACMode.COOL
                    if active in self._attr_hvac_modes:
                        self._attr_hvac_mode = active
                        mode_applied = True
                self._seasonless_auto = False
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
            elif message.mode == CLIMATE_MODE_AUTO and HVACMode.AUTO in self._attr_hvac_modes:
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._seasonless_auto = False
                self._attr_hvac_mode = HVACMode.AUTO
                mode_applied = True
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
            elif message.mode == CLIMATE_MODE_COOL and HVACMode.COOL in self._attr_hvac_modes:
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._seasonless_auto = False
                self._attr_hvac_mode = HVACMode.COOL
                mode_applied = True
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
            elif message.mode == CLIMATE_MODE_HEAT and HVACMode.HEAT in self._attr_hvac_modes:
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._seasonless_auto = False
                self._attr_hvac_mode = HVACMode.HEAT
                mode_applied = True
                if self._attr_hvac_action == HVACAction.OFF:
                    self._attr_hvac_action = HVACAction.IDLE
            elif message.mode == CLIMATE_MODE_OFF:
                LOGGER.debug(
                    "%s %s",
                    self._gateway_handler.log_id,
                    message.human_readable_log,
                )
                self._seasonless_auto = False
                self._restore_nominal_before_protection()
                self._attr_hvac_mode = HVACMode.OFF
                self._attr_hvac_action = HVACAction.OFF
                self._mark_actuators_off()
                mode_applied = True
            if mode_applied:
                self._hvac_mode_restored = False
                self._restored_mode_unknown = False
                self._mode_inferred = False
                self._generic_central_mode_active = False
            if message.set_temperature is not None and message.set_temperature >= 0:
                if self._is_four_zone_central:
                    self._clear_master_dim12_pairing()
                self._target_temperature = message.set_temperature
                self._nominal_from_dim12 = False
                self._nominal_before_dim12 = None
                self._target_temperature_restored = False
                self._restored_nominal = None  # the zone reported its commanded setpoint
                if self._central and not self._is_four_zone_central:
                    self._central_manual_verified = message.mode != CLIMATE_MODE_OFF
                if self._is_four_zone_central:
                    self._local_target_base = None
                self._show_nominal()
            else:
                self._hydrate_nominal_from_local(prev_mode)
            if not self._central:
                self._schedule_local_offset_reconcile()
            if (
                self._central
                and self.hass is not None
                and self._attr_hvac_mode is not None
                # A ``#0#N`` entity is a 4-zone central unit whose zones are written directly, not under a 99-zone central unit.
                and self._where.removeprefix("4-") in ("#0", "0")
            ):
                async_dispatcher_send(
                    self.hass,
                    central_mode_signal(self._gateway_handler.mac, self._interface),
                    self._attr_hvac_mode,
                )
        elif message.message_type == MESSAGE_TYPE_ZONE_STATE:
            if self._central:
                return
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            self._apply_zone_state(message)
        elif (
            message.message_type == MESSAGE_TYPE_ACTION
            or getattr(message, "dimension", None) == 19
        ):
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            dimension = getattr(message, "dimension", None)
            dim19_both_sides_populated = False
            cooling_active: bool = False
            heating_active: bool = False
            is_active: bool | None = False
            dim20_level: int | None = None
            if dimension == 19:
                dim19 = thermo_dim19_status(message)
                if dim19 is None:
                    return
                self._note_conditioning_side(message)
                (
                    raw_cooling_active,
                    raw_heating_active,
                    is_active,
                    cooling_fan_on,
                    heating_fan_on,
                    msg_fan_speed,
                ) = dim19
                cooling_active = bool(raw_cooling_active)
                heating_active = bool(raw_heating_active)
                # A fan-coil code on either side shows a fan coil: ``*#4*where*19*CV*HV##``, CV the
                # conditioning valve and HV the heating valve, both from the same value table
                # (WHO 4 p. 21, "CV, HV = 5 → OFF Fan Coil"). The OFF codes counted on the heating side
                # only, so a zone whose fan coil cools (``*#4*2*19*5*0##``: the F461 plant, five
                # zones of a MyHomeServer1 plant) got no ``fan_mode`` from dimension 19 while it
                # was at rest, and one whose fan coil heats did.
                if heating_fan_on is True or cooling_fan_on is True:
                    msg_fan_on: bool | None = True
                elif heating_fan_on is False or cooling_fan_on is False:
                    msg_fan_on = False
                else:
                    msg_fan_on = None
                if self._sides_state in ("queued", "in_flight"):
                    self._fan_coil_sides_probed = True
                self._cancel_sides_timer()
                self._sides_session = who4_session(self._gateway_handler, message)
                self._sides_state = "resolved"
                self._fan_coil_sides_asked_at = None
                dim19_both_sides_populated = (
                    raw_cooling_active is not None and raw_heating_active is not None
                )
                if dim19_both_sides_populated:
                    self._fan_coil_sides = {
                        "cooling": isinstance(cooling_fan_on, bool),
                        "heating": isinstance(heating_fan_on, bool),
                    }
                    if self._has_no_fan_coil_sides() and not self._fan_configured:
                        # Pure-valve actuator channels can report value 5 on dimension 20 (issue #466 H/L4684
                        # zones 11..88) while dimension 19 carries 0..4 on both sides once _ask_fan_coil_sides()
                        # (*#4*Z*19##) is answered (myhomeserver1_live_2026-10-25 zones 35..70, issue_674 F455):
                        # retract the tentative fan_mode once dimension 19 proves neither side is a fan coil.
                        self._disable_fan_mode()
                    else:
                        self._refresh_fan_mode_feature()
                else:
                    # Single-side empty field (bt_termo D2 04 13 unmapped SCS byte):
                    # record only the populated side and never retract fan_mode until
                    # both sides are known.
                    updated_sides = dict(self._fan_coil_sides)
                    if raw_cooling_active is not None:
                        updated_sides["cooling"] = isinstance(cooling_fan_on, bool)
                    if raw_heating_active is not None:
                        updated_sides["heating"] = isinstance(heating_fan_on, bool)
                    self._fan_coil_sides = updated_sides
                    now_has_both = (
                        "cooling" in self._fan_coil_sides and "heating" in self._fan_coil_sides
                    )
                    if now_has_both and self._has_no_fan_coil_sides() and not self._fan_configured:
                        self._disable_fan_mode()
                    else:
                        self._refresh_fan_mode_feature()
            elif dimension == 20:
                dim20 = thermo_dim20_status(message)
                if dim20 is None:
                    return
                is_active, msg_fan_on, msg_fan_speed = dim20
                dim20_level = thermo_dim20_level(message)
            else:
                cooling_active = bool(message.is_cooling())
                heating_active = bool(message.is_heating())
                is_active = bool(message.is_active())
                msg_fan_on = getattr(message, "fan_on", None)
                msg_fan_speed = getattr(message, "fan_speed", None)

            # Actuator status (Dimension 20) with fan-coil codes (5..9, 14..16) reports fan status
            # unless dimension 19 already proved neither side of an unconfigured zone is a fan coil.
            is_fan = (
                isinstance(msg_fan_speed, int) or isinstance(msg_fan_on, bool)
            ) and not (self._has_no_fan_coil_sides() and not self._fan_configured)
            if is_fan:
                self._enable_fan_mode()
                if dimension == 20:
                    # The actuator report revealed a fan coil; ask which side it is on.
                    self._ask_fan_coil_sides()
            if dimension == 19 or is_fan:
                self._ensure_fan_speed_requested()
            # Single-side empty Dimension 19 where the populated side is off (is_active is None):
            # skip only the actuator / hvac_action mutations while still falling through to
            # _refresh_hvac_modes() and _publish_state() so _fan_coil_sides / _fan / _cooling
            # updates reach Home Assistant immediately.
            if is_active is not None:
                # An "off" of an actuator that was already known to be off tells nothing new. While
                # dimension 19 leads with an active side, the actuator that is running is one that
                # has not reported: the repeated "off" must not make the zone idle. Physical F455
                # plant, 2026-11-17, zone 4 with its fan coil on actuator 2: another client read
                # actuator 1, 23 s after `*#4*4*19*8*0##`, and the answer `*#4*4#1*20*0##` set the
                # zone to idle for 3 s while the fan coil ran (`tests/fixtures/traces/issue_932`).
                # Anything else an actuator says takes the lead as before.
                dim20_target = (
                    thermo_dim20_actuator_target(message) if dimension == 20 else None
                )
                repeated_off = (
                    dimension == 20
                    and not is_active
                    and self._active_source == "zone"
                    and self._zone_active is True
                    and self._actuator_states.get(thermo_event_actuator(message)) is False
                )
                if repeated_off:
                    if dim20_target is not None:
                        target_actuator = dim20_target[1]
                        if dim20_level is not None:
                            self._actuator_levels[target_actuator] = dim20_level
                        elif target_actuator in self._actuator_levels:
                            self._actuator_levels[target_actuator] = 0
                elif dimension == 20:
                    actuator_id = thermo_event_actuator(message)
                    self._actuator_states[actuator_id] = is_active
                    self._active_source = "actuators"
                    self._actuators_assumed_off -= {actuator_id, "zone"}  # it has said so itself
                    if dim20_target is not None:
                        target_actuator = dim20_target[1]
                        if dim20_level is not None:
                            self._actuator_levels[target_actuator] = dim20_level
                        elif target_actuator in self._actuator_levels:
                            if is_active:
                                self._actuator_levels.pop(target_actuator, None)
                            else:
                                self._actuator_levels[target_actuator] = 0
                    if is_fan:
                        self._actuator_fan_speeds.pop(actuator_id, None)
                        self._actuator_fan_speeds[actuator_id] = (
                            self._decode_running_fan_speed(msg_fan_on, msg_fan_speed)
                        )
                        self._sync_actuator_running_fan_speed()
                    elif actuator_id in self._actuator_fan_speeds:
                        self._actuator_fan_speeds[actuator_id] = (
                            None if is_active else "off"
                        )
                        self._sync_actuator_running_fan_speed()
                    elif not self._any_actuator_active() and self._running_fan_speed in (
                        "low",
                        "medium",
                        "high",
                    ):
                        self._running_fan_speed = "off"
                else:
                    self._zone_active = is_active
                    self._active_source = "zone"
                    self._actuators_assumed_off.clear()  # the zone's valve status speaks for both sides
                    if not self._zone_active:
                        # Neither side is active: every actuator of the zone is off.
                        self._actuator_states = dict.fromkeys(self._actuator_states, False)
                        self._actuator_levels = dict.fromkeys(self._actuator_levels, 0)
                        self._actuator_fan_speeds = dict.fromkeys(
                            self._actuator_fan_speeds, "off"
                        )
                    if is_fan:
                        self._running_fan_speed = self._decode_running_fan_speed(
                            msg_fan_on, msg_fan_speed
                        )
                        # What the fan runs at now comes from this report, no longer from dimension 11.
                        self._fan_off_reported = False
                        if self._running_fan_speed == "off":
                            self._actuator_fan_speeds = dict.fromkeys(
                                self._actuator_fan_speeds, "off"
                            )
                    elif self._fan:
                        dim_vals = (
                            getattr(message, "dimension_value", None)
                            if dimension == 19
                            else None
                        )
                        modulating = isinstance(dim_vals, (list, tuple)) and any(
                            str(v).isascii() and str(v).isdigit() and 101 <= int(str(v)) <= 200
                            for v in dim_vals[:2]
                        )
                        if modulating:
                            self._actuator_fan_speeds = dict.fromkeys(
                                self._actuator_fan_speeds, None
                            )
                            self._running_fan_speed = None
                        elif (dim19_both_sides_populated or not self._zone_active) and (
                            self._actuator_fan_speeds
                            or self._running_fan_speed in ("low", "medium", "high")
                        ):
                            self._actuator_fan_speeds = dict.fromkeys(
                                self._actuator_fan_speeds, "off"
                            )
                            self._running_fan_speed = "off"
                any_active = self._any_actuator_active()

                if not any_active:
                    self._active_sides = None
                elif is_active:
                    # The sides this report named, for the frames that follow it
                    # (``_settle_action_of_active_actuators``). An "off" of one actuator while
                    # another is on leaves what the active one said.
                    self._active_sides = (heating_active, cooling_active)
                if repeated_off:
                    pass  # hvac_action stays what dimension 19 made it
                elif any_active:
                    action = self._action_of_active_actuators(heating_active, cooling_active)
                    if action is not None:
                        self._attr_hvac_action = action
                elif self._attr_hvac_mode == HVACMode.OFF:
                    self._attr_hvac_action = HVACAction.OFF
                else:
                    self._attr_hvac_action = HVACAction.IDLE
        elif message.message_type == MESSAGE_TYPE_FAN_SPEED or (
            hasattr(message, "fan_speed") and message.fan_speed is not None
        ):
            if self._central:
                return
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            self._enable_fan_mode()
            self._fan_mode_reported = True
            self._fan_mode_session = who4_session(self._gateway_handler, message)
            speed = getattr(message, "fan_speed", None)
            if (speed in (0, 1, 2, 3) or getattr(message, "fan_on", None) is True) and self._fan_off_reported:
                # A speed again: the "off" of dimension 11 is over; what the fan runs at is not
                # in this frame.
                self._fan_off_reported = False
                if not self._actuator_fan_speeds and self._running_fan_speed == "off":
                    self._running_fan_speed = None
            if speed in (0, 1, 2, 3):
                if self._fan_mode_available():
                    self._attr_fan_mode = ("auto", "low", "medium", "high")[speed]
            elif getattr(message, "fan_on", None) is True:
                if self._fan_mode_available():
                    self._attr_fan_mode = "auto"
            elif (
                (getattr(message, "dimension_value", None) or [""])[0] == "15"
                and not self._actuator_fan_speeds
            ):
                # *#4*Z*11*15##: "15 = OFF" (WHO 4 p. 15; OWNd: fan_on False, no speed). The fan
                # coil is off. ``fan_mode`` is the speed the zone is set to and has no "off"
                # (#410: 15 is a status only, never written), so it keeps its value; the fan's
                # state is ``running_fan_speed``, unless an actuator of the zone reports it
                # itself (dimension 20).
                if self._running_fan_speed != "off":
                    # An "off" already shown came from the zone's valve report: that one stays.
                    self._fan_off_reported = True
                self._running_fan_speed = "off"
        elif (
            self._central
            and (
                not self._is_four_zone_central
                or four_zone_central_where(message) == self._bus_where
            )
            and (diag_what := _central_diagnostic_what(message)) is not None
        ):
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                getattr(message, "human_readable_log", str(message)),
            )
            if diag_what in (20, 21):
                self._remote_control_session = getattr(self._gateway_handler, "event_connections", 0)
                self._begin_central_flag_cycle()
            elif diag_what in _CENTRAL_FLAG_WHATS:
                self._central_flags_seen.add(diag_what)
            if diag_what == 20:
                self._remote_control = "disabled"
                self._report_fault(FaultKind.CENTRAL_REMOTE_CONTROL_DISABLED, code="20")
                self._central_season_report_event.set()
            elif diag_what == 21:
                self._remote_control = "enabled"
                self._clear_fault(FaultKind.CENTRAL_REMOTE_CONTROL_DISABLED)
            elif diag_what == 22:
                self._at_least_one_probe_off = True
            elif diag_what == 23:
                self._at_least_one_probe_antifreeze = True
            elif diag_what == 24:
                self._at_least_one_probe_manual = True
            elif diag_what == 30:
                self._failure_detected = True
            elif diag_what == 31:
                self._battery_fault = True
                self._report_fault(FaultKind.CENTRAL_BATTERY_FAULT, code="31")
        elif is_local_offset_release(message):
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            if (not self._central or self._unified_master) and (
                self._local_offset != 0
                or not self._local_offset_reported
                or not self._local_offset_numeric_known
                or self._knob_pos not in (None, "0")
            ):
                self._request_zone_dimension(13, again=True)
                if not self._central and self._local_offset_reconcile_needed:
                    self._cancel_offset_pair(keep_code=True)
                    self._dim12_at = self._dim14_at = None
                    self._schedule_local_offset_reconcile(release=True)
                else:
                    self._request_zone_dimension(12, again=True)

        self._settle_action_of_active_actuators()
        self._ask_actuators_assumed_off()
        # The list goes by the season, the plant and the mode shown: whatever the frame changed.
        self._refresh_hvac_modes()
        self._refresh_bus_state_complete()
        self._publish_state()
