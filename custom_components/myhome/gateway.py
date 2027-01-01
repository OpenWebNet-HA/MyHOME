"""Code to handle a MyHome Gateway."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import inspect
import re
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from datetime import datetime
from typing import Any, Literal
from weakref import WeakMethod

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
)
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from OWNd.connection import OWNCommandSession, OWNEventSession, OWNGateway, OWNSession
from OWNd.message import OWNCommand, OWNHeatingCommand
from OWNd.profiles import GenericGatewayProfile, get_gateway_profile

from .actuator_lock import ActuatorLockManager, actuator_locks_of
from .bus_monitor import BusMonitor
from .const import (
    BUS_ROUTING,
    CONF_BAUDRATE,
    CONF_DEVICE_TYPE,
    CONF_FIRMWARE,
    CONF_MANUFACTURER,
    CONF_MANUFACTURER_URL,
    CONF_REAPPLY_ACTUATOR_LOCKS,
    CONF_SERIAL_PORT,
    CONF_SSDP_LOCATION,
    CONF_SSDP_ST,
    CONF_UDN,
    DEFAULT_BAUDRATE,
    DOMAIN,
    LOGGER,
    normalize_gateway_mac,
    redact_serial_port_for_log,
)
from .device_health import DeviceHealth
from .gateway_confirm import LightEchoWatchdog
from .gateway_events import GatewayEventDispatcher
from .gateway_resync import LightingResyncManager
from .gateway_serial import SharedSerialRuntime
from .gateway_sessions import (
    _UNSET_INTERFACE,
    COMMAND_SESSION_IDLE_TIMEOUT,
    EVENT_INACTIVITY_TIMEOUT,
    EVENT_READY_TIMEOUT,
    EVENT_RESTART_BACKOFF_MAX,
    EVENT_RESTART_BACKOFF_MIN,
    EVENT_STALL_TIMEOUT,
    STATUS_TIMEOUT_BACKOFF,
    CommandPriorityQueue,
    CommandWorkerPool,
    EventSessionRunner,
    FrameScheduler,
    _cancel_written,
    _resolve_written,
    _session_is_open,
    _sync_event_session_trace,
)
from .identity import (
    GatewayIdentityEvidence,
    GatewayIdentityMixin,
    GatewayIdentityResolution,
    read_who13,
    read_who1013,
    resolve_gateway_identity,
)
from .light_hold import LightHoldTracker, light_hold_tracker_of
from .lighting_discovery import async_sweep_who1_areas, observe_who1_scopes, who1_area_target
from .repairs import (
    async_create_identity_corrected_issue,
    async_create_identity_issue,
    async_create_unconfigured_timezone_issue,
    async_create_unknown_model_issue,
    async_create_unsupported_gateway_issue,
    async_delete_identity_issue,
    async_delete_unconfigured_timezone_issue,
    async_delete_unknown_model_issue,
    async_delete_unsupported_gateway_issue,
)
from .sound_source import who22_zones_enabled
from .topology import (
    DOOR_ENTRY_AV_MODELS,
    DOOR_ENTRY_MH_BRIDGE_AV_MODELS,
    DOOR_ENTRY_UNSUPPORTED_MODELS,
    DOOR_ENTRY_WHO6_ONLY_MODELS,
    DOOR_ENTRY_WHO8_ONLY_MODELS,
    GatewayTopologyMixin,
    defined_callable,
    entry_for_mac,
    peer_handles_who_tx,
)
from .trace_recorder import BusTraceRecorder, trace_recorder_of
from .zigbee_inventory import ZigbeeInventoryManager, zigbee_frame_proves_reachability

__all__ = [
    "AVAILABILITY_GRACE",
    "BusTraceRecorder",
    "COMMAND_SESSION_IDLE_TIMEOUT",
    "COVER_DIM10_ALL_LEVELS_FORWARDED",
    "COVER_PRE_MOVE_STOP_EMITTED",
    "COVER_PRE_MOVE_STOP_OMITTED",
    "CommandPriorityQueue",
    "CommandWorkerPool",
    "EVENT_INACTIVITY_TIMEOUT",
    "EVENT_READY_TIMEOUT",
    "EVENT_RESTART_BACKOFF_MAX",
    "EVENT_RESTART_BACKOFF_MIN",
    "EVENT_STALL_TIMEOUT",
    "EventSessionRunner",
    "FrameScheduler",
    "FourZoneTopology",
    "GatewayEventDispatcher",
    "GatewayIdentityEvidence",
    "GatewayIdentityMixin",
    "GatewayIdentityResolution",
    "GatewayTopologyMixin",
    "GenericGatewayProfile",
    "LightingResyncManager",
    "MyHOMEGatewayHandler",
    "OWNCommandSession",
    "OWNEventSession",
    "OWNGateway",
    "OWNSession",
    "STATUS_TIMEOUT_BACKOFF",
    "WHO4_RECOVERY_QUIET_WINDOWS",
    "WHO22_GENERAL_STATUS_REQUEST",
    "_cancel_written",
    "_resolve_written",
    "_session_is_open",
    "async_call_later",
    "async_create_identity_corrected_issue",
    "async_create_identity_issue",
    "async_create_unconfigured_timezone_issue",
    "async_create_unknown_model_issue",
    "async_create_unsupported_gateway_issue",
    "async_delete_identity_issue",
    "async_delete_unconfigured_timezone_issue",
    "async_delete_unknown_model_issue",
    "async_delete_unsupported_gateway_issue",
    "async_dispatcher_send",
    "command_session_default",
    "command_session_limit",
    "dr",
    "er",
    "four_zone_topology",
    "gateway_emits_cover_pre_move_stop",
    "gateway_remote_blocked_whos",
    "get_gateway_profile",
    "is_remote_tcp_host",
    "read_who13",
    "read_who1013",
    "resolve_gateway_identity",
    "time",
]


def _who4_firmware(version: object) -> tuple[int, int, int] | None:
    """Parse a reported V.R.B or a six-digit firmware image identifier."""
    if not isinstance(version, str):
        return None
    version = version.strip()
    if re.fullmatch(r"[0-9]{6}", version):
        return int(version[:2]), int(version[2:4]), int(version[4:])
    if re.fullmatch(r"[0-9]{1,3}(?:[.][0-9]{1,3}){2}", version):
        major, release, build = version.split(".")
        return int(major), int(release), int(build)
    return None


def _call_get_gateway_profile(
    model: str | None, firmware: str | None = None, *, lookup: Any = None
) -> Any:
    """Call ``get_gateway_profile`` with optional firmware, tolerating 1-arg mocks."""
    fn = lookup if lookup is not None else get_gateway_profile
    if firmware:
        try:
            return fn(model, firmware)
        except TypeError:  # pragma: no cover - fallback for 1-arg mocks or older OWNd
            return fn(model)
    return fn(model)


def _profile_for_model(
    model: str | None, firmware: str | None = None, *, lookup: Any = None
) -> Any:
    """Resolve ``model`` to an OWNd profile (firmware-aware, e.g. the H4684's WHO 22 from 6.0.0).

    SSDP spellings such as ``H/L4684`` / ``HL4684`` / ``HC4684`` are aliased by the pinned OWNd
    itself (OWNd#147, in OWNd 2.0.0b13). Touch screen family spellings (067292, etc.) are mapped
    via ``_MODEL_SPELLINGS`` (#832), rejecting MAC/IP/decimal/hyphen/slash-delimited numeric
    fragments so they never bypass OWNd's delimiter guard.
    """
    if model:
        raw_model = str(model)
        if any(ch in raw_model for ch in _NUMERIC_BOUNDARY_CHARS) or _DIGIT_SEP_RE.search(raw_model):
            cleaned = _NETWORK_ADDR_RE.sub(" : ", raw_model)
            cleaned = _LEGRAND_SPACED_SKU_SPAN_RE.sub(r"\1\2\3", cleaned)
            alnum = _alnum(cleaned)
            if not alnum or (
                alnum.isdigit()
                and not any(
                    _is_isolated_numeric_span(cleaned, m.start(), m.end())
                    for m in re.finditer(re.escape(alnum), cleaned)
                )
            ):
                return GenericGatewayProfile(model_name=raw_model)
            stripped_net = _NETWORK_ADDR_RE.sub(" ", raw_model)
            if any(ch in stripped_net for ch in _NUMERIC_BOUNDARY_CHARS) or _DIGIT_SEP_RE.search(
                stripped_net
            ):
                return GenericGatewayProfile(model_name=raw_model)
            mapped = _MODEL_SPELLINGS.get(alnum)
            candidate = _call_get_gateway_profile(
                mapped or stripped_net.strip(), firmware, lookup=lookup
            )
            if isinstance(candidate, GenericGatewayProfile):
                return GenericGatewayProfile(model_name=raw_model)
            return candidate
    profile = _call_get_gateway_profile(model, firmware, lookup=lookup)
    if isinstance(profile, GenericGatewayProfile) and model:
        cleaned = _NETWORK_ADDR_RE.sub(" : ", str(model))
        cleaned = _LEGRAND_SPACED_SKU_SPAN_RE.sub(r"\1\2\3", cleaned)
        alnum = _alnum(cleaned)
        if not alnum.isdigit() or any(
            _is_isolated_numeric_span(cleaned, m.start(), m.end())
            for m in re.finditer(re.escape(alnum), cleaned)
        ):
            mapped = _MODEL_SPELLINGS.get(alnum)
            if mapped is not None:
                return _call_get_gateway_profile(mapped, firmware, lookup=lookup)
    return profile


def command_session_limit(model: str | None) -> int | None:
    """Return how many command sessions a known gateway model accepts at once."""
    profile = _profile_for_model(model)
    max_sessions = getattr(profile, "max_command_sessions", None)
    if isinstance(profile, GenericGatewayProfile) or max_sessions is None:
        return None
    return int(max_sessions)


def command_session_default(model: str | None) -> int:
    """Return how many command sessions a new entry should start with."""
    profile = _profile_for_model(model)
    default = int(getattr(profile, "default_command_sessions", 1))
    limit = command_session_limit(model)
    return max(1, min(default, limit) if limit is not None else 1)


def is_remote_tcp_host(host: str | None) -> bool:
    """Return True when ``host`` is a non-loopback LAN address."""
    cleaned = str(host or "").strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return bool(cleaned) and cleaned not in ("127.0.0.1", "::1", "localhost")


def gateway_remote_blocked_whos(
    model: str | None,
    host: str | None,
    firmware: str | None = None,
    *,
    profile: Any = None,
) -> tuple[int, ...]:
    """Return sorted WHO codes blocked over non-loopback LAN TCP (e.g. F460 ``BlockWho``)."""
    if not is_remote_tcp_host(host):
        return ()
    resolved_profile = profile
    if resolved_profile is None or isinstance(resolved_profile, GenericGatewayProfile):
        model_key = _resolve_model_key(model, profile=resolved_profile)
        lookup_model = model_key if model_key in _ZONE_REQUEST_MODELS else model
        resolved_profile = _profile_for_model(lookup_model, firmware)
    remote_blocked = getattr(resolved_profile, "remote_blocked_who", ())
    if not isinstance(remote_blocked, (tuple, list, set, frozenset)) or not remote_blocked:
        return ()
    return tuple(sorted(int(w) for w in remote_blocked))


AVAILABILITY_GRACE = 60
BUS_QUIET_PERIOD = 0.75
BUS_QUIET_CAP = 15.0
PACED_WRITE_TIMEOUT = 60.0
# Extra BUS_QUIET_CAP windows waited by _wait_for_who4_recovery() when a WHO 4 status read
# times out or desyncs while event frames are still actively streaming on the bus (#886).
# On MyHomeServer1 (028206), /home/bticino/cfg/openserver routes WHO 4 to a single-threaded
# bt_termo daemon (127.0.0.1:30004, 9 s timeout) while bt_thermo_manager periodically walks
# its internal thermo.conf zone list (5-15 min DIMENSION 7 + DIMENSION 0 or 5-frame *#4*Z##
# sweeps taking 6 s on fast buses up to 65-115 s across multi-riser plants; zones omitted
# from thermo.conf such as Zone 59 in #886 never appear in those sweeps). Intentionally
# bounded at 4 extra windows (up to (1 + 4) * 15 s = 75 s total) so a typical 65-75 s
# internal sweep can finish and drain the buffered query without stalling forever on a
# permanently chattering bus.
WHO4_RECOVERY_QUIET_WINDOWS = 4
# How long a zone request waits for others once the startup sweep is over: zones discovered
# from incoming frames arrive over 1-2 s, and each would otherwise start its own all-zone
# sweep (*#4*0#0*20##) on an F461.
ZONE_REQUEST_COALESCE = 0.1
DISCOVERY_REQUESTS: tuple[tuple[int, str], ...] = (
    (1, "*#1*0##"),
    (2, "*#2*0##"),
    (4, "*#4*0##"),
    (5, "*#5*0##"),
    (16, "*#16*0*5##"),
    (18, "*#18*51*51##"),
    (18, "*#18*51*113##"),
)
# General speaker status query for WHO=22-only gateways (MyHomeServer1, 3488, F461).
# QEMU-verified across 6 firmwares: emits $04B500808F\r (byte-identical to *#16*0*5##).
# Kept outside DISCOVERY_REQUESTS so WHO=16/dual-stack gateways and profile tables stay unchanged.
WHO22_GENERAL_STATUS_REQUEST = "*#22*5#3#0#0*12##"
# Startup requests the firmware drops instead of forwarding them to the bus (own-firmware-oracle,
# results/mcp_index.json at 53f9514; "silent" verdicts). Read from the OWNd profile first
# (``supports_general_heating_status``, ``supports_who(16)``); these tables are the fallback
# until the flags exist there. Gateways not listed keep sending the request.
GENERAL_ZONE_REQUEST_REFUSED = frozenset(
    {
        "3488", "F450", "F453", "F453AV", "F454", "F455", "F459",
        "F460", "F461", "H4684", "L4686SDK", "MH200", "MH200N", "MH201", "MH202", "MYHOMESERVER1",
    }
)  # *#4*0## (trace-corpus.tsv); Gen B (F453, F453AV, MH200N) forwards *#4*0## only because
# its zone check omits zone > 0, emitting point-to-point $04 99 00 30 {00,12,0E,0D} to
# non-existent zone 0 (thermo-four-zone-central.tsv:41, findings/bt-termo.md QUIRK-15) and
# stalling 1.3-8.8 s with 0 replies on physical plants (discussion_856, issue_466, issue_619).
# L4686SDK (PIC18 012001) also unicasts to absent zone 0. Its per-zone status returns
# temperature alone, so request dimension 0 explicitly.
# The MH201 is not in the oracle: a physical MH201 3.3.6 sent *#4*0## and got no zone frame
# back although zones 2, 3 and 4 report on that plant (tests/fixtures/traces/issue_466,
# sweep 19-11-35 frame 11 against trace 19-05-42 frames 0-10). The F455 is not in the oracle
# either: a physical F455 1.0.76 ACKed *#4*0## after 9.1 s with no frame on either session, on
# a plant whose zones answer every single read (tests/fixtures/traces/issue_466/F455_direct_requests_2026-11-06.jsonl),
# and again after about 9 s with no frame at every start on 2026-11-17 (#932); the request
# holds a command session for those 9 s.
SOUND_STATUS_REQUEST_REFUSED = frozenset(
    {"3488", "F450", "F455", "F460", "F461", "MH201", "MYHOMESERVER1"}
)  # *#16*0*5## (MH202 and F459 ship & route bt_difson, verified in own-firmware-oracle#102; F455/MH201 have no WHO 16)
# Zones of these SCS-only gateways report nothing after the startup sweep, so each zone asks
# for its temperature (*#4*Z*0##, one bus query answered in ~120 ms on a populated zone): the
# single-session or uncaptured models refusing *#4*0## whose *#4*Z## is expanded into four bus
# queries ($0499ZZ3000 / 12 / 0E / 0D in trace-corpus.tsv), Gen B models whose *#4*0## polls
# non-existent zone 0 (F453, F453AV, MH200N), and the MH201, whose standalone thermostats
# stayed unknown after every restart (#185; its *#4*0## refusal is the issue_466 sweep trace,
# the MH201 is not in the oracle). F454, MH202, 3488, F461 and MyHomeServer1 refuse
# *#4*0## too but answer *#4*Z## themselves (F454 supports up to 4 command sessions and answers
# all five frames in ~1.3 s on both central-unit #629 and standalone #866 plants; MH202 answers
# all five frames in ~160-250 ms, #866; 3488, F461 and MyHomeServer1 expand it into
# $0499013000 in trace-corpus.tsv and answer all five frames on the SCS bus in ~1.3-1.9 s,
# #649 / #714 / #886), so their zones keep the zone status poll and are not listed here.
ZONE_TEMPERATURE_POLL = frozenset(
    {"F450", "F453", "F453AV", "F459", "H4684", "L4686SDK", "MH200", "MH200N", "MH201"}
)
# The silent-zone poll (#466, #932), on every gateway. Whether a gateway answers the general
# request (*#4*0##) or the zone status request (*#4*Z##) with the state of a zone is known for
# the models in the tables above and unknown for any other, and a zone whose thermostat nobody
# touches pushes nothing by itself. So the rule goes by the result, not by a model list: a zone
# that has not reported its temperature, setpoint and mode SILENT_ZONE_GRACE seconds after the
# startup sweep, and after its own startup poll, asks for what is missing, read by read: its
# temperature (*#4*Z*0##), and only if that was answered its knob (*#4*Z*13##, unless the zone
# already asked for it when it was added), its setpoint (*#4*Z*14##), its setpoint in force
# (*#4*Z*12##, followed by the zone's season frame) and actuator 1 (*#4*Z#1*20##, not where the
# gateway drops the actuator request, ``silent_zone_actuator_read_refused``). A knob read that
# was sent when the zone was added and brought nothing is repeated once, as the last read. A
# value Home Assistant restored from before the restart is not a report. A zone that got everything from
# the sweep, from its status request or from its thermostat sends nothing; its actuators were
# asked for when it was added (``watch_zone_actuators``), so a zone that only misses them asks
# for actuator 1 here only where that request is not sent (``zone_actuator_request_refused``,
# the F455). A zone that answered neither of its last two status requests is left alone
# (``poll_health``). The grace only lets the frames of the sweep and of the thermostats arrive;
# the poll then waits for the zone's own startup poll, however long that takes on a large plant
# (#886), before it looks at what is missing. The zones are asked one after another (the poll
# holds ``_who4_startup_poll_lock``) and every read waits for the bus to be quiet after the one
# before (``pace_startup_status_write``, BUS_QUIET_PERIOD): on a physical F455 plant the state
# of an actuator came twice, 0.09-0.27 s apart, and the next read took the second copy for its
# reply, which the #886 guard drops (tests/fixtures/traces/issue_932/README.md). A read the
# guard still drops is sent once more, unless the zone's own answer arrived in the meantime.
# Evidence:
# - F455 1.0.76 (physical): answers each read in ~0.1 s and ACKs *#4*Z## only after ~9 s
#   (issue_466/F455_direct_requests_2026-11-06.jsonl); its standalone zone 2 (that entry ran as a
#   standby on a shared bus, so it had skipped the startup sweep) reported nothing on its own in
#   four minutes (issue_466/F455_full_debug_log_2026-11-06T16-24-46.log). On a zone without a
#   probe the same F455 NACKs *#4*Z*0## (and *14##, *12##, *19##) only after ~9 s, with no frame
#   (issue_466/F455_direct_requests_zone3_2026-11-06.jsonl): the one refused read that ends the
#   poll holds a command session for those ~9 s, once per zone added. *#4*Z#1*20## answers in
#   0.09 s there.
# - MH201 3.6.43 (physical, #932; catalogued but not emulated in the oracle): standalone zones
#   1-4 showed no target temperature after a restart until a thermostat published a change. It
#   answered *#4*2*12## with *#4*2*12*0200*3## and *#4*#2*14## with *#4*2*14*0200*3##, and with
#   this poll all four zones had their setpoint after a full restart without anyone touching a
#   thermostat.
# - own-firmware-oracle (main 3c1634b): all thirteen emulated gateways put *#4*Z*0##,
#   *#4*Z*12##, *#4*Z*13## and *#4*Z*14## on the bus (verdict "out" in thermo-ts10.tsv,
#   thermo-zone-requests.tsv and trace-corpus.tsv). No physical capture of the poll exists for
#   F450, F453, F453AV, F459, H4684, MH200 and MH200N.
# The gate is read when the poll runs and through the gateway that serves WHO 4
# (``silent_zone_poll_needed``).
SILENT_ZONE_GRACE = 30.0
# Gateways whose zones do not send the knob read (*#4*Z*13##) when they are added; it goes out
# inside the silent-zone poll instead, after the temperature read (``_local_offset_read_pending``
# in climate.py). The F455: its zones ask nothing on add (#674, sixteen *#4*Z## polls timing out
# one after another), and a single-dimension read on a probe-less channel holds a command
# session ~9 s before the NACK.
KNOB_READ_IN_SILENT_ZONE_POLL = frozenset({"F455"})
# Zones behind an F422 bus interface (WHERE Z#4#II): zero of the thirteen emulated gateways in
# own-firmware-oracle (findings/thermo-zone-requests.md) emit $06EC / $06E4 interface-routed SCS
# frames for WHO 4. Gateways either NACK/drop Z#4#II queries, truncate Z#4#II at # and cross-poll
# local main-bus zone Z (3488, F450, F454, F459, F461, H4684, MH200, MyHomeServer1), or on MH202
# 010024 misparse trailing #4#01 as local zone 4 actuator 1 and crash coso with SIGSEGV on
# *#4*Z#4#01## (including while the profile is still Generic). ``interface_zone_request_refused``
# therefore defaults to True across all models unless ``profile.supports_interface_zone_requests``
# is explicitly True.

# Gateways whose firmware drops the per-zone actuator request (``*#4*Z*20##``) instead of
# forwarding it to the bus: own-firmware-oracle ``results/<P>/<V>/oracle/full/thermo-actuator.tsv``
# (``*#4*1*20##`` "silent" on these six, "out" on 3488, F450, F454, F459, F461, MyHomeServer1).
# Read from the OWNd profile first (``supports_heating_actuator_status``, OWNd#168 in 2.0.0b14);
# this table is the fallback for ``GenericGatewayProfile`` / brand-prefixed model strings and
# ``None`` (unverified) profile flags.
ACTUATOR_REQUEST_REFUSED = frozenset({"F453", "F453AV", "H4684", "MH200", "MH200N", "MH202"})
# Of those six, the gateways whose firmware drops the actuator form too (``*#4*Z#N*20##``): the
# same suite's ``*#4*1#1*20##`` row is "silent" on H4684 and MH200 only. F453, F453AV and MH200N
# put it on the bus (``$0499813110``, "nack / out": no device on the emulated bus) and the MH202
# acknowledges it ("ack / out"); thermo-zone-requests.tsv has the same split for ``*#4*2#1*20##``.
# Emulated firmware only: no physical capture of that read exists for those four, so a read
# they leave unanswered ends the silent-zone poll like any other (it is the poll's last read).
ACTUATOR_FORM_REQUEST_REFUSED = frozenset({"H4684", "MH200"})
# Gateways whose firmware drops direct zone-0 circulation-pump actuator reads (``*#4*0#N*20##``)
# before the bus (own-firmware-oracle thermo-four-zone-central.tsv:42: ``reply=nack verdict=silent
# bus=-`` on F450 020010, F454 020051, F459 020105, H4684 020054, MH200 020102). Gen C gateways
# (F450, F454, F459) still forward the plant-wide ``*#4*0#0*20##`` sweep (thermo-zone-requests.tsv:17,
# verified live on F459 in f459_full_debug_log_2026-11-26:1378-1382), so local pump watches on those
# three fall back to ``*#4*0#0*20##`` instead of emitting guaranteed-NACKed ``*#4*0#N*20##`` frames.
PUMP_ACTUATOR_REQUEST_REFUSED = frozenset({"F450", "F454", "F459", "H4684", "MH200"})
# Gateways that refuse the zone form of that request at once (``*#4*Z*20##`` requires 2 `#`-parts)
# while answering ``*#4*Z#N*20##`` and ``*#4*0#0*20##``: physical F455 1.0.76 + 1.1.2 (0x08023814)
# and bare-metal MH201 3.6.44 (0x08044eb2: cmp r1, #2 -> B9 00 30 10 for 0#0, 99 for Z#N).
# PIC18 L4686SDK also requires an explicit actuator or the all-actuator form.
ZONE_ACTUATOR_REQUEST_REFUSED = frozenset({"F455", "L4686SDK", "MH201"})
# One request for every zone, by dimension.
# Actuators (dimension 20): the published form, ``*#4*0#0*20##`` ("All the actuators [0#0]",
# WHO 4 p. 22 and p. 62). 2.0.0 asked the F461 and the MyHomeServer1 with ``*#4*#0*20##``,
# the form their captures were taken with (the live F461 2.0.11 answered it
# with the actuators of each zone; the MyHomeServer1 3.87.13 of myhomeserver1_live_2026-10-24
# in 0.39 s with 43 actuator frames for its 34 zones, where asking each zone through the paced
# sender takes about 32 s). The two forms are answered alike wherever both were tried, and
# ``#0`` is not a WHERE of dimension 20 in the document:
# - own-firmware-oracle, thermo-zone-requests.tsv:16 and :17, all 13 images: the same row for
#   both (10 images put the same telegram on the bus for either form; H4684, MH200 and MH202
#   drop both);
# - live 2026-11-18, three rounds with a monitor session, the two forms in turn: F461 2.0.11
#   the same 5 actuators of its plant after each; MyHomeServer1 3.87.13 the same 43 actuators
#   after each (ACK after 0.37-0.47 s on both, the first 8 frames on the command session and
#   the rest on the event session);
# - the F455 1.0.76 refuses ``*#4*#0*20##`` at once (NACK) and answers ``*#4*0#0*20##`` with the
#   five actuators of its plant (ACK after 1.34-1.47 s), where the zone form
#   (``ZONE_ACTUATOR_REQUEST_REFUSED``) and ``*#4*Z#0*20##`` name no actuator; bare-metal MH201
#   3.6.44 translates ``*#4*0#0*20##`` to the same ``B9 00 30 10`` broadcast (0x08044eb2).
# For humidity (dimension 60), four gateways in own-firmware-oracle
# (thermo-zone-requests: 3488, F459, F461, MyHomeServer1) translate ``*#4*0*60##`` into the
# broadcast SCS query ``$06D200030308000000`` ("out"); the live MyHomeServer1 3.87.13 ACKed it
# in 0.50 s with all 17 humidity-probe zones answering (myhomeserver1_live_2026-10-24, #886),
# and the live F461 2.0.11 answered it in 2.13 s (f461_live_2026-10-23).
ALL_ACTUATORS_REQUEST = "*#4*0#0*20##"
ALL_HUMIDITY_REQUEST = "*#4*0*60##"
ALL_ZONE_REQUESTS: dict[str, dict[int, str]] = {
    "3488": {20: ALL_ACTUATORS_REQUEST, 60: ALL_HUMIDITY_REQUEST},
    "F455": {20: ALL_ACTUATORS_REQUEST},
    "F459": {60: ALL_HUMIDITY_REQUEST},
    "F461": {20: ALL_ACTUATORS_REQUEST, 60: ALL_HUMIDITY_REQUEST},
    "L4686SDK": {20: ALL_ACTUATORS_REQUEST},
    "MH201": {20: ALL_ACTUATORS_REQUEST},
    "MYHOMESERVER1": {20: ALL_ACTUATORS_REQUEST, 60: ALL_HUMIDITY_REQUEST},
}
# What a gateway that drops the general request (``GENERAL_ZONE_REQUEST_REFUSED``) is asked at
# start instead. Without it nothing asks a thermostat on those gateways, and a freshly added
# gateway shows no zone until one speaks by itself (a temperature change, a key, the central
# unit's quarter-hour push): a new F461 entry sent no WHO 4 frame and had no climate entity two
# minutes later; twelve seconds after ``*#4*#0##`` and the zones were read from another client
# it had its central unit and three zones (2026-11-18).
# - The all-actuator request, where the firmware forwards it: live on 3488, F455, F461 and
#   MyHomeServer1 (above); F450, F453, F453AV, F454, F459 and MH200N by the oracle
#   row above (`thermo-zone-requests.tsv:17` -> `$04B9003010\r` on F450/F453/F453AV/F454/F459/MH200N,
#   `$104B9003010\r` on 3488; findings/bt-termo.md §7; F450/F453/F453AV/
#   F454/F459/MH200N not tried on a plant) and bare-metal MH201 (3.6.44, 0x08044eb2). Not
#   sent where the oracle shows it dropped (H4684, MH200, MH202). Every actuator answers as
#   ``Z#N``: a fan coil creates its zone at once, a plain valve is kept until the zone is known
#   to be a thermostat (#785), see ``climate._ask_actuator_only_zones``.
# - Central status runs inline or in the background according to the cost of a
#   missing CU. On MH202 (010024), *#4*#0## after a cold boot on an empty bus
#   returned only *#*1## in 2.018 s. With a 3550 it returned *4*1101*#0## and
#   *4*21*#0## before the ACK in 116 ms. After removal, coso replayed #0 state
#   retained in RAM (*4*1100*#0## and *4*21*#0##, then ACK in 106 ms).
#   Keep automatic #0 probing disabled. Still poll known units and follow up
#   independent evidence of a central unit.
# Note on Gen B (`F453`, `F453AV`, `MH200N`): per own-firmware-oracle `findings/bt-termo.md` §7.2
# (`plant-cu4695.tsv:47`), Gen B executes `*#4*0#0*20##` in Mode `0` (`cmd:` NACKs after ~7-8 s
# without a `0#N` pump, or ACKs immediately after `0#1` dropping `1..99` from `cmd:`). That is safe
# for this one-shot startup sweep (actuators `1..99` arrive on `evt:` and `send_paced()` drains
# late replies), but Gen B must NOT be added to `ALL_ZONE_REQUESTS[20]`.
STARTUP_ALL_ACTUATORS_REQUEST = frozenset(
    {
        "3488", "F450", "F453", "F453AV", "F454", "F455", "F459", "F461",
        "L4686SDK", "MH200N", "MH201", "MYHOMESERVER1",
    }
)
# Gen B gateways execute ``*#4*0#0*20##`` in Mode 0, stalling ``cmd:`` for ~8 s -> NACK when
# no zone-0 pump is present (Phase 0.5 MH200N 010108: 8.02 s). Defer it behind critical startup
# readiness so platforms and status polls unblock immediately while actuator-only discovery
# still awaits its completion (``wait_for_actuator_sweep``).
DEFERRED_STARTUP_ALL_ACTUATORS_REQUEST = frozenset({"F453", "F453AV", "MH200N"})
# Startup coverage says nothing about the cost of an unanswered per-zone read.
UNANSWERED_ZONE_READ_CHEAP = frozenset({"3488", "F461", "MYHOMESERVER1"})
# F454 before 2.0 defers central status. H4684 from 6.0 has no verified
# automatic central probe.
STARTUP_CENTRAL_STATUS_REQUEST = frozenset(
    {"3488", "F450", "F454", "F459", "F461", "L4686SDK", "MH201", "MYHOMESERVER1"}
)
DEFERRED_STARTUP_CENTRAL_STATUS_REQUEST = frozenset({"F453", "F453AV", "F455", "H4684", "MH200", "MH200N"})
# A zone created from the answers to the sweep's all-actuator request asks for its actuators as
# it is added (``watch_zone_actuators``). For this long after the sweep sent that request the
# zone is taken as served: on a live F461 the zones found that way put the same request on the
# bus again 18 s after the sweep (2026-11-18), and on a MyHomeServer1 each one is 43 actuators.
ALL_ACTUATORS_SWEEP_FRESH = 30.0
CENTRAL_STATUS_REQUEST = "*#4*#0##"
# Gateways whose emulated or bare-metal firmware does not forward the zone humidity request
# (``*#4*Z*60##``): own-firmware-oracle thermo-zone-requests plus bare-metal F455/MH201/L4686SDK.
# The four humidity-forwarding gateways are 3488, F459, F461, and MyHomeServer1 (confirmed live on 3488/F461/MyHomeServer1).
# Read from the OWNd profile first (``supports_heating_humidity_request``: ``True`` / ``False``
# wins, ``None`` = unverified); this table is the fallback for generic or unverified profiles.
HUMIDITY_REQUEST_REFUSED = frozenset(
    {"F450", "F453", "F453AV", "F454", "F455", "H4684", "L4686SDK", "MH200", "MH200N", "MH201", "MH202"}
)
# The F455 is not in the oracle: a physical F455 1.0.76 NACKed *#4*2*60## in 19 ms with nothing on
# the bus (issue_466/F455_direct_requests_2026-11-06.jsonl, t=68.6).
# Every gateway model the request tables can be keyed on: the thirteen images the oracle emulates
# (results/<P>/<V>, refusing and forwarding alike) and the other models OWNd profiles, so a
# forwarding model named with a brand prefix ("BTicino F461") is keyed as itself (``F461``)
# and not left as the whole string. The same key on every table of #792 / #793 / #794.
KNOWN_GATEWAY_MODELS = frozenset(
    {
        "3488", "3578", "F450", "F452", "F452V", "F453", "F453AV", "F454", "F455", "F459", "F460", "F461",
        "H4684", "H4890", "L4686SDK", "MH200", "MH200N", "MH201", "MH202", "MYHOMESERVER1",
    }
)
# WHO 2 SCS pre-move STOP behavior (#959): the supported Linux gateways listed below
# (bt_luci or coso libplug_automation_tr.so) plus live-verified F455 (fw 1.0.76,
# Bus 1 capture 2026-11-25) synthesize a 2-telegram SCS sequence
# ($03<W>00120A STOP + $03<W>001208/1209 UP/DOWN) for *2*1*W## / *2*2*W## (firmware_oracle.json
# and mcp_index.json). MH202 (010024, older coso without pre-STOP), bare-metal MH201 (3.3.6
# live plant trace; also confirmed on 3.6.44), and bare-metal L4686SDK (012001, 0x781C) emit
# only the single direction telegram, so energized timed relay actuators (L4671/2, F411/2,
# F411/4, F411U2) stop instead of reversing unless HA stops first.
COVER_PRE_MOVE_STOP_EMITTED = frozenset(
    {"3488", "F453", "F453AV", "F454", "F455", "F459", "F461", "H4684", "MH200", "MH200N", "MYHOMESERVER1"}
)
COVER_PRE_MOVE_STOP_OMITTED = frozenset({"L4686SDK", "MH201", "MH202"})
# Gateways verified across two firmware oracle sweeps (an 8-gateway 256-level
# stopped sweep 0..255, plus a 15-gateway live sweep testing 13 stopped levels
# 0/50/100/101/102/125/126/150/230/231/252/254/255, moving states 11..14 at
# 102/150/252/255, and SHUTTER_INFO 12..15 at 102/252): F454, MH201 (D2),
# MH202, and L4686SDK forwarded all tested outlier levels, whereas F459,
# MyHomeServer1, F461, and 3488 (channel 1) dropped 101..254 on stopped,
# moving, and SHUTTER_INFO frames (remaining 7 gateways were silent on 409),
# so an advanced cover starting from 102/252 emits only plain *2*1*W## /
# *2*2*W## on OpenWebNet.
COVER_DIM10_ALL_LEVELS_FORWARDED = frozenset({"F454", "L4686SDK", "MH201", "MH202"})
# Gateways confirmed to reject outbound WHO=14 actuator lock/unlock commands (*14*0/1*W##)
# before the bus:
# - F450 (020010): nack silent on *14*0*32##, *14*1*32##, *14*0*31#4#01##, *14*0*31#4#02##
#   (own-firmware-oracle results/F450/020010/oracle/full/trace-corpus.tsv:67-68 and
#   interface-routing.tsv:18-19; other models may still block WHO 14 over LAN).
# - F455 (1.0.76): NACK (*#*0## in 4 ms) on live *14*0*05## and *14*1*05## (2026-11-27),
#   while still receiving *14*0/1*W## passively on the event session.
# - L4686SDK (012001): PIC18 bare-metal disassembly (4686SDK_012001.HEX) proves WHO 14 is
#   RX-only (SCS -> UART event decode only; outbound *14*...## is rejected).
WHO14_COMMANDS_REFUSED = frozenset({"F450", "F455", "L4686SDK"})
# Gateways confirmed not to support WHO=18 load-control actuator commands (*18*71/73/74*7N#0##)
# or Dimension 71 status reads (*#18*7N#0*71##) in own-firmware-oracle (`energy-actuators`):
# - F450, H4684, MH200: WHO 18 absent (NACK/silent on all WHO 18 actuator frames).
# - F453 (Gen 1A): NACKs *#18*7N#0*71##, ignores #0, and corrupts WHAT 73 forcing bytes
#   (73 -> 01 00, 73#15 -> 01 3C overflow).
# The following emulated gateways (F453AV, MH200N, MH202, F454, F459, MyHomeServer1, 3488,
# F461, F455, MH201, L4686SDK) support DIM 71 + WHAT 71/73/74 on 7N#0 (N=1..63).
WHO18_ACTUATOR_COMMANDS_REFUSED = frozenset({"F450", "F453", "H4684", "MH200"})
# Gateways that hold a WHO 18 dimension read that nothing answers (``*#18*52*51##``,
# ``*#18*52*113##``, ``*#18*71#0*71##``) for 10 s before the NACK: F455, per-WHO bus timeout
# table ``0x08045f74`` = 10,000 ms for WHO 18 (own-firmware-oracle
# ``findings/backtraces/baremetal/f455_baremetal_backtrace.md``) and live F455 1.0.76, where
# the 43 unanswered reads of one ``myhome.sweep_bus`` held the command queue for 430 s. The
# Linux gateways (``bt_supervisione``) ACK within 2 s (3 s for dimension 71), the MH201 at once.
# Listed here, a gateway is not asked for an unknown address at all. One that is not listed and as
# slow is found out by the sweep at its first unanswered read (``services.py``).
SLOW_ENERGY_SCAN_GATEWAYS = frozenset({"F455"})
# Gateways confirmed to forward WHO=2 Dimension 10 (*#2*WHERE*10##) shutter status reads:
# - 6 Linux coso automation gateways in own-firmware-oracle (3488, F454, F459, F461,
#   MH202, MyHomeServer1: verdict=out on *#2*31*10## and *#2*11#4#02*10##).
# - Bare-metal MH201 (OPEN_SERVICE) and L4686SDK (012001 PIC18 disassembly: WHO 2 DIM 10/#11).
# Excludes F455 (stalls command workers ~10 s per cover before NACK), F450 (no WHO 2), and
# legacy bt_luci-only gateways (H4684, MH200, F453, F453AV, MH200N).
WHO2_DIM10_REQUEST_SUPPORTED = frozenset(
    {"3488", "F454", "F459", "F461", "L4686SDK", "MH201", "MH202", "MYHOMESERVER1"}
)
# Gateways confirmed across all 16 emulated targets in own-firmware-oracle
# (who1-motion-detector and who1-standalone-illuminance, own-firmware-oracle#118 /
# MyHOME#1096) to drop WHO=1 DIMENSION 6 illuminance reads (*#1*<WHERE>*6##) with
# reply=nack and verdict=silent on both local and F422-routed (#4#IF) addresses.
# The following emulated gateways (3488, F453, F453AV, F454, F455, F459, F461,
# L4686SDK, MH200N, MH201, MH202, MyHomeServer1) forward D1 <ADDR> <SUBBUS> 43 10.
ILLUMINANCE_REQUEST_REFUSED = frozenset({"F450", "H4684", "MH200"})
# The models the tables know, longest first so ``MH200N`` is not read as ``MH200``.
_ZONE_REQUEST_MODELS = sorted(
    KNOWN_GATEWAY_MODELS | ACTUATOR_REQUEST_REFUSED | HUMIDITY_REQUEST_REFUSED | set(ALL_ZONE_REQUESTS)
    | GENERAL_ZONE_REQUEST_REFUSED | SOUND_STATUS_REQUEST_REFUSED | ZONE_TEMPERATURE_POLL
    | KNOB_READ_IN_SILENT_ZONE_POLL
    | ZONE_ACTUATOR_REQUEST_REFUSED
    | WHO14_COMMANDS_REFUSED
    | WHO18_ACTUATOR_COMMANDS_REFUSED
    | SLOW_ENERGY_SCAN_GATEWAYS
    | WHO2_DIM10_REQUEST_SUPPORTED
    | ILLUMINANCE_REQUEST_REFUSED
    | COVER_PRE_MOVE_STOP_EMITTED
    | COVER_PRE_MOVE_STOP_OMITTED,
    key=len,
    reverse=True,
)
# Legrand 067292 Céliane 3.5" touch screen family (issue #832) and 3488 HOMETOUCH
# catalogue/firmware spellings mapped until OWNd aliases them upstream.
_MODEL_SPELLINGS = {
    "067292": "H4890",
    "67292": "H4890",
    "573958": "H4890",
    "078479": "H4890",
    "78479": "H4890",
    "HW4890": "H4890",
    "HOMETOUCH": "3488",
    "067259": "3488",
    "67259": "3488",
    "SMARTDES": "3488",
    "LGRF452": "F452",
    "LGRMH200": "MH200",
    "LGRMH200N": "MH200N",
    "H4684IP": "H4684",
    "003597": "F450",
    "03597": "F450",
    "003599": "F458",
    "4686SDK": "L4686SDK",
    "L4686USB": "L4686SDK",
    "N4686SDK": "L4686SDK",
    "NT4686SDK": "L4686SDK",
    "3559": "L4686SDK",
    "03559": "L4686SDK",
    "003559": "L4686SDK",
    "088230": "L4686SDK",
}

_NUMERIC_BOUNDARY_CHARS = (".", ":")
_DIGIT_SEP_RE = re.compile(r"[0-9][-/][0-9]", re.ASCII)
_LEGRAND_SPACED_SKU_SPAN_RE = re.compile(
    r"(?<![A-Za-z0-9.:-])([0-9])\s+([0-9]{3})\s+([0-9]{2})(?![A-Za-z0-9.:-])",
    re.ASCII,
)
_MODEL_SPELLINGS_SORTED = tuple(
    sorted(_MODEL_SPELLINGS.items(), key=lambda kv: len(kv[0]), reverse=True)
)
_NETWORK_ADDR_RE = re.compile(
    r"\[[0-9A-Fa-f:]+\](?::[0-9]+)?"
    r"|(?:[0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f:]*"
    r"|[0-9A-Fa-f]{2}(?:(?:-[0-9A-Fa-f]{2}){7}|(?:-[0-9A-Fa-f]{2}){5})"
    r"|[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?::[0-9]+)?",
    re.ASCII,
)


# These models pass fan speed reads and writes even when they reject direct
# thermostat overrides. Unmeasured capabilities must remain unknown.
_DIRECT_ZONE_REFUSED = frozenset({"F453", "F453AV", "MH200N", "L4686SDK"})
_DIRECT_ZONE_SUPPORTED = frozenset(
    {"3488", "F450", "F455", "F459", "F461", "MH201", "MH202", "MYHOMESERVER1"}
)


def who4_capability(
    handler: MyHOMEGatewayHandler,
    flag: Literal[
        "supports_central_season_commands", "supports_four_zone_central",
        "direct_zone_write_refused",
        "fan_speed_read_refused", "fan_speed_write_refused",
    ],
) -> bool | None:
    """Resolve one flag on this physical receiver or transmitter, without re-routing."""
    profile = getattr(handler, "profile", None)
    value = getattr(profile, flag, None)
    if type(value) is bool:
        return value
    model = _resolve_model_key(getattr(handler, "model", None), profile=profile)
    version = _who4_firmware(getattr(handler, "firmware", None) or getattr(profile, "firmware_version", None))
    gen_a = model == "MH200" or (model == "H4684" and (version is None or version < (6, 0, 0)))
    if flag in ("supports_central_season_commands", "supports_four_zone_central"):
        return False if gen_a else None
    if gen_a:
        return True
    if flag == "direct_zone_write_refused":
        if model == "F454" and version is not None:
            return version < (2, 0, 0)
        if model in _DIRECT_ZONE_REFUSED:
            return True
    elif model in _DIRECT_ZONE_REFUSED or model in ("F454", "H4684"):
        return False
    return False if model in _DIRECT_ZONE_SUPPORTED else None


def _alnum(name: object) -> str:
    """A model string reduced to its upper-case letters and digits (``"BTicino F461"`` -> ``BTICINOF461``)."""
    return "".join(character for character in str(name).upper() if character.isalnum())


def _is_isolated_numeric_span(raw: str, start: int, end: int) -> bool:
    """True when ``raw[start:end]`` is not adjacent to digits, ``.``, ``:``, or digit-bound ``-``/``/``."""
    before = raw[start - 1] if start > 0 else ""
    after = raw[end] if end < len(raw) else ""
    if (
        before in _NUMERIC_BOUNDARY_CHARS
        or after in _NUMERIC_BOUNDARY_CHARS
        or before.isdigit()
        or after.isdigit()
    ):
        return False
    if before in ("-", "/") and start >= 2 and raw[start - 2].isdigit():
        return False
    return not (after in ("-", "/") and end + 1 < len(raw) and raw[end + 1].isdigit())


def _resolved_model(word: str) -> str | None:
    """The model OWNd resolves one word of a model string to, or ``None`` for a word it does not know.

    ``L4684`` -> ``H4684``, ``HL4684`` / ``HC4684`` -> ``H4684`` (OWNd#147), ``003598`` -> ``F454``,
    ``03565`` -> ``MH200N`` (OWNd's aliases and catalogue item numbers); spellings OWNd has no
    alias for are mapped first via ``_MODEL_SPELLINGS``.
    """
    alnum = _alnum(word)
    mapped = _MODEL_SPELLINGS.get(alnum)
    key = mapped if mapped is not None else word
    profile = get_gateway_profile(key)
    if isinstance(profile, GenericGatewayProfile):
        if mapped is not None:
            return mapped
        return alnum if alnum in KNOWN_GATEWAY_MODELS else None
    return _alnum(profile.model_name)


def _resolve_model_key(model: str | None, *, profile: Any = None) -> str:
    """Resolve a gateway model string and optional OWNd profile to a table key (``F461``, ``MH201``)."""
    if profile is not None and not isinstance(profile, GenericGatewayProfile):
        name: object = getattr(profile, "model_name", None) or model or ""
    else:
        name = model or ""
    raw = str(name)
    cleaned = _NETWORK_ADDR_RE.sub(" : ", raw)
    cleaned = _LEGRAND_SPACED_SKU_SPAN_RE.sub(r"\1\2\3", cleaned)
    for match in re.finditer(r"[A-Za-z0-9]+", cleaned):
        word = match.group(0)
        if word.isdigit() and not _is_isolated_numeric_span(cleaned, match.start(), match.end()):
            continue
        resolved = _resolved_model(word)
        if resolved is not None:
            return resolved
    alnum = _alnum(raw)
    searchable = "".join(
        ch for ch in cleaned.upper() if ch.isalnum() or ch in _NUMERIC_BOUNDARY_CHARS
    )
    for spelling, target in _MODEL_SPELLINGS_SORTED:
        if spelling.isdigit():
            if any(
                _is_isolated_numeric_span(cleaned, m.start(), m.end())
                for m in re.finditer(re.escape(spelling), cleaned)
            ):
                return target
        elif spelling in searchable:
            return target
    for known in _ZONE_REQUEST_MODELS:
        if known.isdigit():
            if any(
                _is_isolated_numeric_span(cleaned, m.start(), m.end())
                for m in re.finditer(re.escape(known), cleaned)
            ):
                return known
        elif known in searchable:
            return known
    if (
        alnum in _ZONE_REQUEST_MODELS
        or alnum in _MODEL_SPELLINGS
        or (alnum.isdigit() and _resolved_model(alnum) is not None)
    ):
        return ""
    return alnum


def gateway_emits_cover_pre_move_stop(model: str | None, *, profile: Any = None) -> bool | None:
    """Return whether a gateway injects an SCS STOP (120A) ahead of UP/DOWN (1208/1209) (#959).

    Read from the OWNd profile first when present; otherwise from the firmware-oracle and
    live-trace tables (``True`` on 12/13 emulated Linux automation gateways, ``False`` on
    ``MH201`` and ``MH202``, ``None`` when unmeasured).
    """
    emits = getattr(profile, "emits_cover_pre_move_stop", None)
    if isinstance(emits, bool):
        return emits
    key = _resolve_model_key(model, profile=profile)
    if key in COVER_PRE_MOVE_STOP_EMITTED:
        return True
    if key in COVER_PRE_MOVE_STOP_OMITTED:
        return False
    return None


def gateway_forwards_all_dim10_levels(model: str | None, *, profile: Any = None) -> bool:
    """Return True when the gateway forwards WHO 2 Dimension 10 levels 0..255 on moving frames."""
    return _resolve_model_key(model, profile=profile) in COVER_DIM10_ALL_LEVELS_FORWARDED


# A WHO 4 zone address: ``Z`` (0..99), ``#Z``, ``Z#N`` (actuator 0..9), each optionally behind
# an interface of exactly two digits (``Z#4#01``): the grammar of OWNd#140's builder
# (``OWNHeatingCommand.actuators_status``).
_ZONE_WHERE = re.compile(rf"^#?[0-9]{{1,2}}(?:#[0-9])?(?:{re.escape(BUS_ROUTING)}[0-9]{{2}})?$")


def _validate_zone_where(where: str) -> str:
    """The WHO 4 zone address as it goes into ``*#4*WHERE*DIM##``, or ``ValueError``.

    A one-digit interface is written with two (``3#4#1`` -> ``3#4#01``), as the frames on
    the wire and the configuration validator spell it. Anything else would change the
    frame's grammar: ``2*22`` would turn a dimension 20 request into ``*#4*2*22*20##``, a
    dimension 22 write; ``2##`` ends the frame early. Same grammar as the builder of OWNd#140
    (``OWNHeatingCommand.actuators_status``), with two differences on purpose: the builder
    refuses the one-digit interface this function completes (``3#4#1``), and it strips
    surrounding whitespace, which is refused here (`` 2``, and ``2\n``: the whole string has
    to match, ``$`` alone would let a trailing newline into the frame).
    """
    zone, routing, interface = (where or "").rpartition(BUS_ROUTING)
    if routing and len(interface) == 1 and interface.isdigit():
        where = f"{zone}{routing}{interface.zfill(2)}"
    if not _ZONE_WHERE.fullmatch(where or ""):
        raise ValueError(f"Invalid zone address: {where!r}")
    return where


def _zone_request_frame(where: str, dimension: int) -> str:
    """The dimension request of one zone (``*#4*WHERE*DIM##``), validated like a builder.

    Dimension 20 is built by OWNd (``OWNHeatingCommand.actuators_status``, OWNd#140, in the
    pinned 2.0.1), as #792 planned once it was released. Dimensions 11, 19 and 60 have no OWNd
    builder that takes a zone behind an interface, so they keep the string and this module's
    copy of the address grammar.
    """
    where = _validate_zone_where(where)
    if dimension == 0:
        zone_part, routing, iface = where.partition(BUS_ROUTING)
        if len(zone_part) == 2 and zone_part[0] == "0" and zone_part[1] in "123456789":
            where = f"{zone_part[1]}{routing}{iface}"
        return str(OWNHeatingCommand.get_temperature(where))
    if dimension == 20:
        return str(OWNHeatingCommand.actuators_status(where))
    return f"*#4*{where}*{dimension}##"


def _strip_f422_routing(where: str) -> str:
    """Strip a trailing valid F422 bus interface suffix (``#4#00``..``#4#15``)."""
    base, routing, iface = where.rpartition(BUS_ROUTING)
    if routing and base and iface.isascii() and iface.isdigit() and 1 <= len(iface) <= 2 and int(iface) <= 15:
        return base
    return where


def _is_zone_level_where(where: str) -> bool:
    """A zone or central-addressed target (``Z``, ``#Z``, ``#0#C``, ``#Z#C``, ``Z#4#II``), not an actuator (``Z#N``, ``0#N``)."""
    where = _strip_f422_routing(where)
    return where.startswith("#") or "#" not in where


def _is_pump_actuator_where(where: str) -> bool:
    """A zone-0 circulation-pump actuator (``0#1``..``0#9`` / ``00#1``..``00#9``, optionally behind ``#4#II``)."""
    base = _strip_f422_routing(where)
    zone, sep, actuator = base.partition("#")
    return sep == "#" and zone in ("0", "00") and len(actuator) == 1 and "1" <= actuator <= "9"


class FourZoneTopology:
    """Evidence per F422 bus and 4695 controller. Adjacent slots can be disabled."""

    def __init__(self) -> None:
        self.masters: set[tuple[str | None, str]] = set()
        # One listener per canonical CU status request (including the interface).
        # The receiver may be a standby serving an entity on the primary.
        self.poll_listeners: dict[str, WeakMethod[Callable[[Any], None]]] = {}
        # A local 3550's #Z report resolves a candidate even before discovery.
        self.reported_by_3550: set[str] = set()
        self.slaves: dict[tuple[str | None, str], set[str]] = {}

    def confirm(self, interface: str | None, zone: str, controller: str) -> None:
        """Only explicit compound addresses identify an enabled slot."""
        self.slaves.setdefault((interface, controller), set()).add(zone)

    def owner(self, interface: str | None, zone: str) -> str | None:
        """Return the controller reporting this zone, independent of any 3550."""
        return next((cu for (bus, cu), zones in self.slaves.items() if bus == interface and zone in zones), None)

    def candidate(self, interface: str | None, zone: str) -> str | None:
        """The nearest observed master whose optional slots could include this zone."""
        for offset in range(1, 4):
            controller = str(int(zone) - offset)
            if (interface, controller) in self.masters:
                return controller
        return None


def four_zone_topology(gateway: Any) -> FourZoneTopology:
    """Share the topology across entities, also for handlers created before climate setup."""
    topology = getattr(gateway, "four_zone_topology", None)
    if not isinstance(topology, FourZoneTopology):
        gateway.four_zone_topology = topology = FourZoneTopology()
    return topology


type Who4Epoch = int | tuple[int, Any, int]
type Who4Session = tuple[Any, Who4Epoch]


def who4_session(handler: Any, message: Any = None) -> Who4Session:
    """Identity and connection generation of the serving or reporting gateway."""
    route = defined_callable(handler, "_who4_target")
    metadata = getattr(message, "__dict__", {})
    if (collected := metadata.get("_who4_read_session")) is not None:
        return collected[0], collected[1]
    target = route() if route else handler
    source = metadata.get("_source_gateway") or target
    epoch = metadata.get("_status_request_session", getattr(source, "event_connections", 0))
    # Standby events retain their physical provenance. On a delegated bus
    # either live receiver can supply the report for the secondary's write.
    if source is not target and (source is not handler or getattr(target, "is_standby", False) is True):
        return source, epoch
    primary = handler if handler is not target else None
    if getattr(target, "is_secondary", False) is True:
        primary = target._get_primary_gateway() or primary
    if primary is not None and primary.event_connections and getattr(target, "is_standby", False) is not True:
        tx = epoch if source is target else target.event_connections
        rx = epoch if source is primary else primary.event_connections
        return target, (tx, primary, rx)
    return target, epoch


def actuator_status_frame(handler: Any, where: str) -> str | None:
    """Resolve a local actuator refresh, including Gen C's pump broadcast."""
    read_refused = getattr(handler, "actuator_read_refused", None)
    refused = read_refused(where) if callable(read_refused) else None
    if not isinstance(refused, bool):
        refused = getattr(handler, "actuator_request_refused", False) is True
    if not refused:
        return f"*#4*{where}*20##"
    target, _ = who4_session(handler)
    all_zones = defined_callable(target, "all_zone_request")
    if BUS_ROUTING not in where and (
        (all_zones and all_zones(20) == ALL_ACTUATORS_REQUEST)
        or (getattr(target, "_model_key", None) in {"F450", "F454", "F459"} and _is_pump_actuator_where(where))
    ):
        return ALL_ACTUATORS_REQUEST
    return None


def who4_stopped(session: Who4Session) -> bool:
    """A disconnected, replaced or stopped event session cannot confirm another read."""
    target, epoch = session
    if isinstance(epoch, tuple):
        epoch, primary, rx = epoch
        if who4_stopped((primary, rx)):
            return True
    return (
        getattr(target, "event_connections", 0) != epoch
        or getattr(target, "_terminate_listener", False) is True
        or any(
            isinstance(event, asyncio.Event) and event.is_set()
            for event in (getattr(target, "_sender_stop", None), getattr(target, "_startup_catchup_abort", None))
        )
    )


class ZoneOffsetRead:
    """One dial observation, shared by a zone's pollers and service calls."""

    def __init__(self, session: Who4Session) -> None:
        self.session = session
        self.state: Literal[
            "queued", "in_flight", "resolved_numeric", "resolved_nonnumeric",
            "confirmed_unsupported", "transient_failed",
        ] = "queued"
        loop = asyncio.get_running_loop()
        self.started: asyncio.Future[None] = loop.create_future()
        self.reported: asyncio.Future[None] = loop.create_future()
        self.task: asyncio.Task[asyncio.Future[float] | None]
        # A delegated owner may leave while another owner of the same
        # physical zone is still waiting. Only live waiters can vouch for it.
        self.waiters: set[Callable[[bool], bool]] = set()
        self.writers = 0
        self.clean_absence = False

    def dispatch(self) -> None:
        """Only evidence after the worker's final check belongs to this read."""
        self.state = "in_flight"
        self.started.set_result(None)

    def report(self, numeric: bool) -> None:
        """Wake writers immediately, leaving the paced sender to drain the reply."""
        if self.state == "in_flight":
            self.state = "resolved_numeric" if numeric else "resolved_nonnumeric"
            self.reported.set_result(None)

    def prioritize(self, delta: int) -> None:
        """Promote even an already queued startup read while a writer needs it."""
        self.writers += delta
        target = self.session[0]
        if self.writers:
            target._who4_urgent.add(self)
        else:
            target._who4_urgent.discard(self)
        target._who4_priority_changed.set()
        target._who4_priority_changed = asyncio.Event()


@contextlib.asynccontextmanager
async def who4_read_turn(
    handler: Any, *, hydration: bool = False, extra: bool = False,
    offset: ZoneOffsetRead | None = None, probe: str | None = None,
) -> AsyncIterator[Any]:
    """Hold the serving gateway through one reply and its quiet window.

    Discovery can arrive while a poll waits on either lock. Drop both before
    waiting for it. The dimension sender and read-backs take only the wire lock.
    """
    while True:
        target, _ = who4_session(handler)
        startup = getattr(target, "_who4_startup_poll_lock", None)
        wire = getattr(target, "_who4_paced_read_lock", None)
        defer = (hydration or extra) and isinstance(wire, asyncio.Lock)
        if defer:
            if target._who4_urgent and offset not in target._who4_urgent:
                await target._who4_priority_changed.wait()
                continue
            if offset is None:
                await target.wait_for_who4_discovery_idle()
            elif not offset.writers and target._who4_discovery_active:
                # A writer can join this startup dial read while discovery is busy.
                async with asyncio.TaskGroup() as group:
                    idle = group.create_task(target.wait_for_who4_discovery_idle())
                    changed = group.create_task(target._who4_priority_changed.wait())
                    _, pending = await asyncio.wait((idle, changed), return_when=asyncio.FIRST_COMPLETED)
                    for waiter in pending:
                        waiter.cancel()
                continue

        def deferred() -> bool:
            return defer and (
                (bool(target._who4_urgent) and offset not in target._who4_urgent)
                or (bool(target._who4_discovery_active) and not (offset and offset.writers))
            )

        use_startup = hydration and not (offset is not None and offset.writers)
        async with startup if use_startup and isinstance(startup, asyncio.Lock) else contextlib.nullcontext():
            if deferred():
                continue
            async with wire if isinstance(wire, asyncio.Lock) else contextlib.nullcontext():
                if target is not who4_session(handler)[0] or deferred():
                    continue
                if isinstance(wire, asyncio.Lock):
                    target._who4_wire_owner = asyncio.current_task()
                    if probe is not None:
                        target._who4_probe = (probe, who4_session(handler), asyncio.Event())
                try:
                    yield target
                finally:
                    if isinstance(wire, asyncio.Lock):
                        target._who4_wire_owner = None
                        if probe is not None:
                            target._who4_probe[2].set()
                            target._who4_probe = None
                return


class ZoneReadGuard:
    """Separate the worker's pre-connect check from actual wire dispatch."""

    required: bool = False

    def __init__(
        self, eligible: Callable[[], bool], dispatch: Callable[[], None], finish: Callable[[bool], None]
    ) -> None:
        self.dispatched = False
        self.pre_check = eligible
        self.dispatch = dispatch
        self.finish = finish

    def __call__(self) -> bool:
        if not self.pre_check():
            return False
        self.dispatched = True
        self.dispatch()
        return True


class _RequiredZoneReadGuard(ZoneReadGuard):
    """Keep an unguarded read mandatory while its observer can still withdraw."""

    required = True

    def __init__(self, inner: ZoneReadGuard) -> None:
        self.inner = inner

        def dispatch() -> None:
            inner()

        super().__init__(lambda: True, dispatch, lambda delivered: inner.finish(delivered and inner.dispatched))


class MyHOMEGatewayHandler(GatewayTopologyMixin, GatewayIdentityMixin):
    """Manages a single MyHOME Gateway."""

    device_registry_id: str | None = None
    # Behind the ``central_season`` property. Class defaults, so that a handler built without
    # ``__init__`` reads them too.
    _central_season: str | None = None
    central_season_changed_at: float | None = None
    central_season_learned_at: float | None = None
    _auth_refused: bool = False
    _auth_refused_session: str | None = None
    _cancel_listener_handle: asyncio.Handle | None = None
    _event_trace_open: bool = False
    _event_trace_disconnects: int = 0
    _remote_blocked_warned: bool = False
    # Whether a ``myhome.sweep_bus`` of this gateway is running (``services._sweep_in_flight``).
    _sweep_bus_in_flight: bool = False
    connected_since: datetime | None = None
    event_connections: int = 0

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        generate_events: bool = False,
        broadcast_resync: bool = True,
        reapply_actuator_locks: bool = False,
    ) -> None:
        """Initialize the MyHOME Gateway handler."""
        raw_serial_port = config_entry.data.get(CONF_SERIAL_PORT)
        serial_port: str | None = (
            raw_serial_port
            if isinstance(raw_serial_port, str) and raw_serial_port.strip()
            else None
        )
        raw_host = config_entry.data.get(CONF_HOST)
        has_host = isinstance(raw_host, str) and bool(raw_host.strip())
        build_info = {
            "address": config_entry.data.get(CONF_HOST),
            "port": config_entry.data.get(CONF_PORT, 20000),
            "password": config_entry.data.get(CONF_PASSWORD),
            "ssdp_location": config_entry.data.get(CONF_SSDP_LOCATION, ""),
            "ssdp_st": config_entry.data.get(CONF_SSDP_ST, ""),
            "deviceType": config_entry.data.get(CONF_DEVICE_TYPE, ""),
            "friendlyName": config_entry.data.get(CONF_FRIENDLY_NAME, ""),
            "manufacturer": config_entry.data.get(CONF_MANUFACTURER, ""),
            "manufacturerURL": config_entry.data.get(CONF_MANUFACTURER_URL, ""),
            "modelName": config_entry.data.get(CONF_NAME)
            or ("3578" if serial_port and not has_host else "Generic"),
            "modelNumber": config_entry.data.get(CONF_FIRMWARE, ""),
            "serialNumber": config_entry.data.get(CONF_MAC, ""),
            "UDN": config_entry.data.get(CONF_UDN, ""),
        }
        self.hass = hass
        self.config_entry = config_entry
        self.generate_events = generate_events
        self.serial_port: str | None = serial_port
        raw_baudrate = config_entry.data.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)
        self.baudrate: int = (
            int(raw_baudrate)
            if isinstance(raw_baudrate, (int, float))
            and not isinstance(raw_baudrate, bool)
            else DEFAULT_BAUDRATE
        )
        self.gateway = OWNGateway(build_info)
        if isinstance(self.gateway.profile, GenericGatewayProfile):
            self.gateway.profile = _profile_for_model(self.gateway.model_name, self.gateway.firmware)
        if self.serial_port and not has_host:
            self.gateway.log_id = (
                f"[{self.gateway.model_name} - {redact_serial_port_for_log(self.serial_port)}]"
            )
        self.is_connected = False
        self._available = False
        self._failover_active = False
        self._setup_at = time.monotonic()
        self._unavailable_timer: CALLBACK_TYPE | None = None
        # Set when the gateway refused the stored password while the entry was loaded.
        self._auth_refused = False
        self._auth_refused_session: str | None = None
        self._remote_blocked_warned: bool = False
        self._cancel_listener_handle: asyncio.Handle | None = None
        self.listening_worker: asyncio.Task[None] | None = None
        is_serial = (
            bool(self.serial_port)
            or getattr(self.gateway.profile, "transport_type", "tcp") == "serial"
        )
        self.bus_monitor = BusMonitor(dedup_window=0.0 if is_serial else 0.2)
        self.trace_recorder = BusTraceRecorder(self)
        self.device_health = DeviceHealth(self)
        self.device_registry_id = None
        self.broadcast_resync = broadcast_resync
        self.reapply_actuator_locks = bool(reapply_actuator_locks)
        self._lock_resync_task: asyncio.Task[None] | None = None
        self._lock_resync_startup: bool | None = None
        self._lock_resync_catchup_only: bool | None = None
        self._deferred_startup_lock_keys: set[tuple[str, str | None]] = set()
        self._startup_reapplied_keys: set[tuple[str, str | None]] = set()
        self._awaiting_startup_event_session: bool = False
        self._startup_reapply_in_progress: bool = False
        self._startup_catchup_abort: asyncio.Event = asyncio.Event()
        self._startup_sweep_in_progress: bool = False
        self._startup_sweep_disconnected: bool = False
        self._failover_locks_resynced: bool = False
        self.has_central_unit = False
        self.four_zone_topology = FourZoneTopology()
        # The season the central unit last reported about itself (``*4*102*#0##`` heating,
        # ``*4*202*#0##`` conditioning); None until it reports one. A thermostat that keeps
        # reporting the other season is not following it (climate ``_check_season_against_central``).
        self._central_season = None
        # When that season last changed from one to the other (``time.monotonic()``); None while
        # it has only been learned. Its zones follow a change one after the other, so none is
        # compared with the new season at once (climate ``CENTRAL_SEASON_SETTLE``).
        self.central_season_changed_at = None
        # When a season was last stored that differs from the one held (``time.monotonic()``):
        # learned from None (also after a reconnect) or changed; None until the first one. It
        # tells the central unit's entity which of its own report and this season is newer.
        self.central_season_learned_at = None

        self._who13: dict[str, Any] = {
            "code": None, "model": None, "model_official": None, "model_observed": None,
            "firmware": None, "kernel": None, "distribution": None,
            "pending_code": False, "pending_firmware": False,
        }
        self._who1013: dict[str, Any] = {
            "code": None, "model": None, "names": (), "pending": False,
            "n_conf": None, "brand": None, "line": None,
        }
        self.last_capability_probe: dict[str, Any] | None = None
        self._capability_probe_in_flight = False
        self._identity_conflict: str | None = None
        self._identity_resolution: GatewayIdentityResolution | None = None

        self._event_dispatcher = GatewayEventDispatcher(self)
        self._resync_manager = LightingResyncManager(self)
        self._echo_watchdog = LightEchoWatchdog(self)
        self._actuator_locks = ActuatorLockManager(self)
        self._light_hold_tracker = LightHoldTracker(self)
        self._who14_buttons_enabled: bool | None = None
        self._event_runner = EventSessionRunner(self)
        self._command_pool = CommandWorkerPool(
            self,
            event_session_ready=self._event_runner.event_session_ready,
        )

        self._cen_devices: set[tuple[int, Any]] = self._event_dispatcher.cen_devices
        self._resync_timers: dict[str, CALLBACK_TYPE] = self._resync_manager.resync_timers
        self._resync_group_echoes: dict[str, int] = self._resync_manager.resync_group_echoes
        self._recent_ptp: collections.deque[tuple[float, str, str | None]] = self._resync_manager.recent_ptp
        self._sender_stop: asyncio.Event = self._command_pool.sender_stop
        self._initial_discovery_done: asyncio.Event = asyncio.Event()
        self._actuator_sweep_done: asyncio.Event = asyncio.Event()
        self._actuator_sweep_done.set()  # No pending actuator read until a discovery starts.
        self._deferred_actuator_sweep_task: asyncio.Task[None] | None = None
        # Told of every automation (WHO 2) status request sent through this handler, once queued, so that a
        # calibration run can tell the actuator's reply to a request from the motor stopping.
        self.automation_status_listeners: set[Callable[[OWNCommand], None]] = set()
        # Event sessions opened so far (counted when the session comes up after being down).
        self.event_connections = 0
        # UTC timestamp of when this gateway's event session last connected.
        self.connected_since: datetime | None = None
        # Paced sweeps in flight; close_listener() bumps the epoch so a sweep that was
        # running at the time cannot end one started after the reconnect.
        self._active_sweeps: int = 0
        self._sweep_epoch: int = 0
        self._sweep_idle: asyncio.Event = asyncio.Event()
        self._sweep_idle.set()
        self._last_event_frame_at: float = 0.0
        # Heating zones whose actuators are asked after the startup sweep and every reconnect,
        # and the (zone, dimension) requests waiting for the next paced run.
        self._actuator_zones: dict[str, int] = {}
        self._zone_requests: set[tuple[str, int]] = set()
        # Forced refreshes bypass a recent sweep for this address and dimension only.
        self._zone_requests_again: set[tuple[str, int]] = set()
        self._zone_request_task: asyncio.Task[None] | None = None
        self._central_status_task: asyncio.Task[None] | None = None
        self._setup_while_running: bool | None = None
        self._who1_area_sweep_task: asyncio.Task[Any] | None = None
        self._who1_area_followup_epoch: int | None = None
        self._who1_area_followup_task: asyncio.Task[None] | None = None
        self._who4_startup_poll_lock: asyncio.Lock = asyncio.Lock()
        self._who4_paced_read_lock = asyncio.Lock()
        self._who4_probe: tuple[str, Who4Session, asyncio.Event] | None = None
        self._write_probes: dict[tuple[str, Who4Session], asyncio.Task[bool | None]] = {}
        self._who4_offset_reads: dict[str, ZoneOffsetRead] = {}
        self._who4_urgent: set[ZoneOffsetRead] = set()
        self._who4_priority_changed = asyncio.Event()
        self._who4_wire_owner: asyncio.Task[Any] | None = None
        self._who4_discovery_active = 0
        self._who4_discovery_idle = asyncio.Event()
        self._who4_discovery_idle.set()
        self._silent_zone_lock = asyncio.Lock()
        self._silent_probes = 0
        self._silent_probes_done = asyncio.Event()
        self._silent_probes_done.set()
        self._zone_bootstrap_idle = asyncio.Event()
        self._zone_bootstrap_idle.set()
        self._zone_batch_done = asyncio.Event()
        self._zone_batch: set[tuple[str, int]] = set()
        self._promoted_zone_pairs: set[tuple[str, asyncio.Event]] = set()
        self._zone_followups: set[str] = set()
        self._zone_guards: dict[str, ZoneReadGuard] = {}
        self._batch_guards: dict[str, ZoneReadGuard] = {}
        self._who4_session_cleanup: set[Callable[[], object]] = set()
        # When the startup sweep last asked every actuator (monotonic), 0 before it did.
        self._all_actuators_swept_at: float = 0.0
        # A Gen C pump fallback is not a new startup sweep of zones 1..99.
        self._pump_fallback_at = 0.0
        # The last delivered local #0 status read, shared by discovery and entity polls.
        self._central_status_swept_at: float = 0.0
        self._central_discovery_done = asyncio.Event()
        self._central_discovery_done.set()
        self._central_status_in_flight: asyncio.Task[Any] | None = None
        self._central_status_in_flight_session: Who4Session | None = None
        self._all_humidity_swept_at = 0.0
        self.humidity_sweep_started_at = 0.0
        # Known local #0 central unit (from registry or YAML) to poll once ahead of the sweep.
        self._known_central_status = False
        # Zones (number, interface) found not to be run by the plant's central unit
        # (``climate._mark_standalone_detected``), for what else hangs on the zone's device.
        self.standalone_detected_zones: set[tuple[str, str | None]] = set()
        # While ``climate_discovery`` creates the zones known only from their actuators.
        self._actuator_only_reads_running = False
        # While ``climate_discovery`` confirms unconfigured candidate zones (#966 / #971).
        self._candidate_reads_running = False
        self.serial_runtime: SharedSerialRuntime | None = (
            SharedSerialRuntime(self, self.serial_port, self.baudrate, LOGGER)
            if self.serial_port
            else None
        )
        self.zigbee_inventory: ZigbeeInventoryManager | None = (
            ZigbeeInventoryManager(self) if self.is_zigbee_address_family else None
        )

    @property
    def central_season(self) -> str | None:
        """The season the central unit of this gateway's own bus last reported, None until it does."""
        return self._central_season

    @central_season.setter
    def central_season(self, season: str | None) -> None:
        if season is not None and self._central_season is not None and season != self._central_season:
            self.central_season_changed_at = time.monotonic()
        if season is not None and season != self._central_season:
            self.central_season_learned_at = time.monotonic()
        self._central_season = season

    @property
    def send_buffer(self) -> FrameScheduler | asyncio.Queue[Any]:
        """Return the send queue."""
        return self._command_pool.send_buffer

    @send_buffer.setter
    def send_buffer(self, value: FrameScheduler | asyncio.Queue[Any]) -> None:
        self._command_pool.send_buffer = value

    @property
    def sending_workers(self) -> list[asyncio.Task[None]]:
        """Return the sending workers list."""
        return self._command_pool.sending_workers

    @sending_workers.setter
    def sending_workers(self, value: list[asyncio.Task[None]]) -> None:
        self._command_pool.sending_workers = value

    @property
    def _terminate_listener(self) -> bool:
        """Whether the listener task is terminating."""
        return self._event_runner._terminate_listener

    @_terminate_listener.setter
    def _terminate_listener(self, value: bool) -> None:
        self._event_runner._terminate_listener = value

    @property
    def _terminate_sender(self) -> bool:
        """Whether the sender task is terminating."""
        return self._command_pool._terminate_sender

    @_terminate_sender.setter
    def _terminate_sender(self, value: bool) -> None:
        self._command_pool._terminate_sender = value

    @property
    def _event_session_ready(self) -> asyncio.Event:
        """Event set when the event session is established."""
        return self._event_runner._event_session_ready

    def _ensure_cen_device(self, who: int, object_id: int | str, model: str | None = None) -> None:
        """Ensure CEN/CEN+ scenario unit is registered in device registry."""
        self._event_dispatcher.ensure_cen_device(who, object_id, model=model)

    @property
    def mac(self) -> str:
        """Return normalized MAC or EUI-64 address."""
        serial = self.gateway.serial
        if serial:
            return normalize_gateway_mac(serial) or str(serial)
        return ""

    @property
    def unique_id(self) -> str:
        """Return gateway unique ID."""
        return self.mac

    @property
    def id(self) -> str | None:
        """Return gateway ID."""
        return self.mac

    @property
    def log_id(self) -> str:
        """Return logging prefix."""
        return str(self.gateway.log_id)

    @property
    def manufacturer(self) -> str:
        """Return manufacturer name."""
        mfg = self.gateway.manufacturer
        if isinstance(mfg, (list, tuple)):
            return str(mfg[0]) if mfg else "BTicino S.p.A."
        return str(mfg) if mfg else "BTicino S.p.A."

    @property
    def name(self) -> str:
        """Return gateway name."""
        return f"{self.gateway.model_name} Gateway"

    @property
    def model(self) -> str:
        """Return gateway model name."""
        return str(self.gateway.model_name)

    @property
    def firmware(self) -> str | None:
        """Return gateway firmware version."""
        firmware: str | None = self.gateway.firmware
        return firmware

    @staticmethod
    def _own_supports_zone_status(handler: MyHOMEGatewayHandler) -> bool:
        """Whether ``handler`` itself supports point-to-point zone status queries (*#4*Z##)."""
        profile = getattr(getattr(handler, "gateway", None), "profile", None)
        supported = getattr(profile, "supports_heating_zone_status", None)
        if type(supported) is bool:
            return supported
        # Check the configured model string, its alphanumeric form (so "BTicino H/L4684" matches
        # "HL4684"), and the profile model _profile_for_model resolves it to (L4684, NT4684,
        # H/L4684, HL4684, HC4684, and MyHOME_Suite catalogue codes such as 003598).
        names = (
            handler.model.upper(),
            _alnum(handler.model),
            str(_profile_for_model(handler.model).model_name).upper(),
        )
        return not any(
            k in norm
            for norm in names
            for k in (
                "F450",
                "F455",
                "HL4684",  # "BTicino H/L4684" resolves to no profile and "H4684" is not a substring of it
                "MH200",
                "MH201",
                "F452",
                "F453",
                "F458",
                "F459",
                "H4684",
                "L4686SDK",
            )
        )

    @property
    def supports_zone_status(self) -> bool:
        """Whether the gateway serving WHO 4 supports point-to-point zone status queries (*#4*Z##)."""
        target = self._who4_target()
        if target is not self and isinstance(getattr(target, "model", None), str):
            return MyHOMEGatewayHandler._own_supports_zone_status(target)
        return MyHOMEGatewayHandler._own_supports_zone_status(self)

    @property
    def _model_key(self) -> str:
        """The gateway model the request tables are keyed on (``F461``, ``MYHOMESERVER1``).

        A known OWNd profile names the model; a ``GenericGatewayProfile`` (also what
        ``get_gateway_profile("BTicino F461")`` returns) falls back to the configured name.
        There a brand-prefixed alias or catalogue number is resolved word by word through
        OWNd (``"BTicino L4684"`` -> ``H4684``, ``"Legrand 003598"`` -> ``F454``, the SSDP
        spelling ``HL4684`` -> ``H4684``), and otherwise a known model is looked up as
        a substring, longest first (``supports_zone_status`` style), so ``MH200N`` stays
        distinct from ``MH200``. The words are the alphanumeric runs of the string, so
        ``"BTicino-L4684"`` and ``"F454 (003598)"`` resolve too.
        """
        profile = getattr(self.gateway, "profile", None)
        return _resolve_model_key(self.model, profile=profile)

    def _who2_target(self) -> MyHOMEGatewayHandler:
        """The gateway a WHO 2 command goes through (delegated or failover peer when active)."""
        probe = OWNCommand.parse("*2*0*0##")
        if probe is None:  # pragma: no cover - a fixed, well-formed frame
            return self
        return self._delegated_target(probe) or self._failover_target(probe) or self

    @property
    def emits_cover_pre_move_stop(self) -> bool | None:
        """Whether the gateway serving WHO 2 injects an SCS STOP (120A) before UP/DOWN (1208/1209)."""
        target = self._who2_target()
        return gateway_emits_cover_pre_move_stop(
            target.model,
            profile=getattr(target.gateway, "profile", None),
        )

    @property
    def forwards_all_dim10_levels(self) -> bool:
        """Whether the gateway serving WHO 2 forwards Dimension 10 levels 101..254 on moving frames."""
        target = self._who2_target()
        return gateway_forwards_all_dim10_levels(
            target.model,
            profile=getattr(target.gateway, "profile", None),
        )

    @property
    def supports_central_season_commands(self) -> bool | None:
        """Season selectors on the actual WHO 4 transmitter, if verified."""
        return who4_capability(self._who4_target(), "supports_central_season_commands")

    @property
    def supports_four_zone_central(self) -> bool | None:
        """Whether the transmitter preserves #0#N on the SCS bus."""
        return who4_capability(self._who4_target(), "supports_four_zone_central")

    @property
    def fan_speed_request_refused(self) -> bool | None:
        """Whether the serving gateway drops dimension 11 reads."""
        return who4_capability(self._who4_target(), "fan_speed_read_refused")

    @property
    def fan_speed_write_refused(self) -> bool | None:
        """Whether the serving gateway drops dimension #11 writes."""
        return who4_capability(self._who4_target(), "fan_speed_write_refused")

    @property
    def direct_zone_write_refused(self) -> bool | None:
        """Whether the transmitter rejects direct setpoint, mode and season changes."""
        return who4_capability(self._who4_target(), "direct_zone_write_refused")

    @property
    def has_four_zone_c1_program_offset_quirk(self) -> bool | None:
        """QUIRK-10 belongs to the receiver, even on warm standby."""
        quirk = getattr(self.profile, "has_four_zone_c1_program_offset_quirk", None)
        return quirk if isinstance(quirk, bool) else None

    def _who4_target(self) -> MyHOMEGatewayHandler:
        """The gateway a WHO 4 status request goes through, the way ``send_status_request`` routes it.

        On a shared bus WHO 4 may be delegated to a secondary gateway, or served by the warm
        standby while this primary is down: that gateway's refusal and all-zone tables apply.
        """
        probe = OWNCommand.parse(ALL_ACTUATORS_REQUEST)
        if probe is None:  # pragma: no cover - a fixed, well-formed frame
            return self
        return self._delegated_target(probe) or self._failover_target(probe) or self

    def _who1_target(self) -> MyHOMEGatewayHandler:
        """The gateway a WHO 1 status request goes through, the way ``send_status_request`` routes it."""
        probe = OWNCommand.parse("*#1*0##")
        if probe is None:  # pragma: no cover - a fixed, well-formed frame
            return self
        return self._delegated_target(probe) or self._failover_target(probe) or self

    def _who18_target(self) -> MyHOMEGatewayHandler:
        """The gateway a WHO 18 status request goes through, the way ``send_status_request`` routes it."""
        probe = OWNCommand.parse("*#18*51*113##")
        if probe is None:
            return self
        return self._peek_delegated_target(probe) or self._peek_failover_target(probe) or self

    @property
    def actuator_request_refused(self) -> bool:
        """Whether this gateway drops the zone actuator request (``*#4*Z*20##``).

        The OWNd profile flag wins when it exists; otherwise the oracle-derived table.
        """
        supported = getattr(getattr(self.gateway, "profile", None), "supports_heating_actuator_status", None)
        if isinstance(supported, bool):
            return not supported
        return self._model_key in ACTUATOR_REQUEST_REFUSED

    @property
    def actuator_form_request_refused(self) -> bool:
        """Whether this gateway drops the actuator form of the request too (``*#4*Z#N*20##``)."""
        return self._model_key in ACTUATOR_FORM_REQUEST_REFUSED

    @property
    def pump_actuator_request_refused(self) -> bool:
        """Whether this gateway drops direct zone-0 pump reads (``*#4*0#N*20##``)."""
        return self._model_key in PUMP_ACTUATOR_REQUEST_REFUSED

    def actuator_read_refused(self, where: str) -> bool:
        """Whether the dimension 20 read of ``where`` is not sent, by the form ``where`` takes.

        A zone (``Z``) is the zone form, refused where ``actuator_request_refused`` or
        ``zone_actuator_request_refused`` says so; a zone-0 pump (``0#N``) is refused where
        ``pump_actuator_request_refused`` says so; any other actuator (``Z#N``) is refused only
        where ``actuator_form_request_refused`` does. Decided by the gateway the read goes through.
        """
        target = self._who4_target()
        if _is_zone_level_where(where):
            return target.actuator_request_refused or target.zone_actuator_request_refused
        if _is_pump_actuator_where(where):
            return target.pump_actuator_request_refused
        return target.actuator_form_request_refused

    def all_zone_request(self, dimension: int) -> str | None:
        """The single request this gateway answers with every zone's ``dimension``, if any."""
        return ALL_ZONE_REQUESTS.get(self._model_key, {}).get(dimension)

    @callback
    def watch_zone_actuators(self, where: str, *, poll: bool = True) -> CALLBACK_TYPE:
        """Ask for a heating zone's actuators (dimension 20) now and after every reconnect.

        Returns the callback that stops it. The zone is always recorded: whether the gateway
        refuses the request is decided when it is sent, once the in-band identity (WHO 13 /
        WHO 1013) has settled, so a model corrected after the entities were added is honoured.
        Set ``poll=False`` on rename re-adds so the reconnect watch stays active without
        emitting a redundant bus-wide Dimension 20 sweep.
        """
        where = _validate_zone_where(where)  # before the zone is counted: no phantom watch
        self._actuator_zones[where] = self._actuator_zones.get(where, 0) + 1
        if poll:
            self.request_zone_dimension(where, 20)

        @callback
        def _unwatch() -> None:
            count = self._actuator_zones.get(where, 0) - 1
            if count > 0:
                self._actuator_zones[where] = count
            else:
                self._actuator_zones.pop(where, None)

        return _unwatch

    def reserve_who4_discovery(self) -> Callable[[], None]:
        """Reserve priority synchronously, including the interval before task start."""
        self._who4_discovery_active += 1
        self._who4_discovery_idle.clear()
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                self._who4_discovery_active -= 1
                if not self._who4_discovery_active:
                    self._who4_discovery_idle.set()

        return release

    async def wait_for_who4_discovery_idle(self) -> None:
        """Wait outside the startup lock, including deferred actuator discovery."""
        while self._who4_discovery_active:
            await self._who4_discovery_idle.wait()

    def _reset_who4_session(self) -> None:
        """Withdraw guarded reads and retire timers when the reporting session ends."""
        self._all_humidity_swept_at = 0.0
        self._all_actuators_swept_at = self._pump_fallback_at = 0.0
        self._central_status_swept_at = 0.0
        self._who4_offset_reads.clear()
        for cancel in tuple(self._who4_session_cleanup):
            cancel()

    @callback
    def request_zone_dimension(
        self, where: str, dimension: int, *, again: bool = False, guard: ZoneReadGuard | None = None
    ) -> None:
        """Ask a heating zone for one dimension once the startup sweep is over.

        Zones asking together share one paced run; where the gateway answers one request
        for every zone (``all_zone_request``), that frame replaces the local zones' own.
        ``again``: the zone lost what it knew (its actuators, wiped by the off of a central
        unit that turned out not to run it), so the request is not taken as served by the one
        that asked every actuator a moment ago.
        """
        if dimension == 22:
            # A zone WHERE has no actuator token, so *#4*Z*22## is the crash form:
            # it kills the thermostat daemon (bt_termo) and a live F461 rebooted.
            # The published split form *#4*3#Z#N*22## goes through send_message once
            # the installed OWNd (>= 2.0.0b12) can tell the forms apart.
            raise ValueError("WHO 4 dimension 22 is never requested for a zone")
        where = _validate_zone_where(where)
        if not again and self.startup_sweep_covers(where, dimension):
            if (where, dimension) not in self._zone_requests_again:
                self._finish_swept_read(where, dimension)
            if guard is not None:
                guard.finish(False)
            return
        self._merge_zone_guard(where, dimension, guard)
        self._zone_requests.add((where, dimension))
        if again:
            self._zone_requests_again.add((where, dimension))
        if self._bootstrap_read(where, dimension):
            self._zone_bootstrap_idle.clear()
        if self._zone_request_task is None or self._zone_request_task.done():
            self._zone_batch_done = asyncio.Event()
            self._zone_request_task = self.hass.async_create_background_task(
                self._send_zone_requests(), name=f"myhome_{self.mac}_zone_requests"
            )
            self._zone_request_task.add_done_callback(self._finish_zone_requests)

    def _merge_zone_guard(self, where: str, dimension: int, guard: ZoneReadGuard | None) -> None:
        """Coalesce one observer with any unconditional caller in the pending queue."""
        frame = _zone_request_frame(where, dimension)
        previous = self._zone_guards.get(frame)
        observer = previous.inner if isinstance(previous, _RequiredZoneReadGuard) else previous
        if guard is None:
            if observer is None:
                return
            if not observer.pre_check():
                self._zone_guards.pop(frame).finish(False)
            elif previous is observer:
                self._zone_guards[frame] = _RequiredZoneReadGuard(observer)
            return

        # A queued key without a guard already has an unconditional caller.
        required = previous.required if previous is not None else (where, dimension) in self._zone_requests
        self._zone_guards[frame] = _RequiredZoneReadGuard(guard) if required else guard
        if observer is not None and observer is not guard:
            observer.finish(False)

    def _finish_zone_requests(self, task: asyncio.Task[None]) -> None:
        """Wake scoped waiters even on cancellation before the first batch."""
        if self._zone_request_task is task:
            if task.cancelled():
                # A cancelled run may never have taken its first snapshot.
                # Retire queued observers without dropping unrelated pending reads.
                for where, dim in tuple(self._zone_requests):
                    if guard := self._zone_guards.pop(_zone_request_frame(where, dim), None):
                        if not guard.required:
                            self._zone_requests.remove((where, dim))
                            self._zone_requests_again.discard((where, dim))
                        guard.finish(False)
            self._zone_bootstrap_idle.set()
            self._zone_batch_done.set()

    def _all_zone_coalesced(self, where: str, dimension: int) -> bool:
        """Whether one broadcast can serve this local zone read."""
        return (
            dimension in (20, 60) and BUS_ROUTING not in where
            and (dimension == 60 or _is_zone_level_where(where))
            and self._who4_target().all_zone_request(dimension) is not None
        )

    def _bootstrap_read(self, where: str, dimension: int) -> bool:
        """Only startup sweeps hold back point-to-point hydration (#886)."""
        return (
            (where, dimension) not in self._zone_requests_again
            and self._all_zone_coalesced(where, dimension)
        )

    def _next_zone_batch(self) -> set[tuple[str, int]]:
        """Prioritize startup sweeps, dial pairs, runtime sweeps, then bounded extras."""
        bootstrap = {key for key in self._zone_requests if self._bootstrap_read(*key)}
        if bootstrap:
            return bootstrap
        self._zone_bootstrap_idle.set()
        core = {key for key in self._zone_requests if key[1] in (12, 14)}
        if core:
            where, _ = min(core)
            batch = {key for key in core if key[0] == where}
            # WHAT 40 asks for the dial first. Match the entire routed WHERE.
            if len(batch) == 2 and (where, 13) in self._zone_requests:
                batch.add((where, 13))
            return batch
        coalesced = {key for key in self._zone_requests if self._all_zone_coalesced(*key)}
        if coalesced:
            return coalesced
        followups = {key for key in self._zone_requests if key[0] in self._zone_followups}
        # If both are pending for one zone, its side probe precedes speed.
        extras = sorted(followups or self._zone_requests, key=lambda key: (key[0], key[1] == 11, key[1]))
        return set(extras[:4])

    async def promote_offset_pair(self, where: str) -> None:
        """Move a queued writer's pair past discovery without duplicating either read."""
        keys = {(where, 12), (where, 14)}
        frames = [_zone_request_frame(where, dim) for dim in (12, 14)]
        if not keys <= self._zone_requests or not set(frames) <= self._zone_guards.keys():
            return  # already dispatched or withdrawn
        self._zone_requests.difference_update(keys)
        self._zone_requests_again.difference_update(keys)
        guards = {frame: self._zone_guards.pop(frame) for frame in frames}
        entry = (where, asyncio.Event())
        self._promoted_zone_pairs.add(entry)
        try:
            await self.send_paced(frames, hold_sweep=False, urgent_guards=guards)
        finally:
            for guard in guards.values():
                guard.finish(False)
            self._promoted_zone_pairs.discard(entry)
            entry[1].set()

    async def _send_zone_requests(self) -> None:
        """Send the waiting zone requests through the paced sender, until none is left."""
        coalesce = self._initial_discovery_done.is_set()
        await self.wait_for_initial_discovery()
        while self._zone_requests:
            await asyncio.sleep(ZONE_REQUEST_COALESCE if coalesce else 0)
            await self._who4_target().wait_for_who4_discovery_idle()
            if not self._zone_requests:
                break
            pending = self._next_zone_batch()
            self._zone_batch = pending
            self._zone_requests.difference_update(pending)
            coalesce = not self._zone_requests
            again = self._zone_requests_again.intersection(pending)
            self._zone_requests_again.difference_update(again)
            for where, dim in pending:
                try:
                    frame = _zone_request_frame(where, dim)
                except ValueError:
                    # The batch sender logs rejected addresses and continues.
                    continue
                if guard := self._zone_guards.pop(frame, None):
                    self._batch_guards[frame] = guard
            try:
                await self._send_zone_batch(pending, again)
            finally:
                for guard in self._batch_guards.values():
                    guard.finish(False)
                self._batch_guards.clear()
                self._zone_batch = set()
                self._zone_batch_done.set()
                self._zone_batch_done = asyncio.Event()
                if not any(self._bootstrap_read(*key) for key in self._zone_requests):
                    self._zone_bootstrap_idle.set()

    async def _send_zone_batch(self, pending: set[tuple[str, int]], again: set[tuple[str, int]]) -> None:
        """Apply the serving gateway's coalescing and refusal rules to this batch."""
        frames: list[str] = []
        target = self._who4_target()
        dimensions = {dim for _where, dim in pending}
        for dimension in ([13, 12, 14] if dimensions == {12, 13, 14} else sorted(dimensions)):
            # Recheck at snapshot time, before Gen C rewrites local pumps into a
            # broadcast. The serving gateway may have swept since enqueue.
            wheres = sorted(
                where for where, dim in pending
                if dim == dimension and ((where, dim) in again or not self.startup_sweep_covers(where, dim))
            )
            if not wheres:
                continue
            if target.interface_zone_request_refused:
                routed = [where for where in wheres if BUS_ROUTING in where]
                if routed:
                    LOGGER.debug(
                        "%s Zones %s: %s does not route WHO 4 dimension %s behind an interface; not asking",
                        self.log_id,
                        routed,
                        target.model,
                        dimension,
                    )
                    wheres = [where for where in wheres if BUS_ROUTING not in where]
                    if not wheres:
                        continue
            if dimension == 20 and target.actuator_request_refused:
                # The zone form is dropped; an actuator named by a thermo switch (``Z#N``)
                # is still asked where the firmware forwards that form.
                asked = (
                    []
                    if target.actuator_form_request_refused
                    else [where for where in wheres if not _is_zone_level_where(where)]
                )
                LOGGER.debug(
                    "%s Zones %s: %s refuses the actuator request; not asking",
                    self.log_id,
                    [where for where in wheres if where not in asked],
                    target.model,
                )
                if not asked:
                    continue
                wheres = asked
            if dimension == 11 and self.fan_speed_request_refused is True:
                continue
            if dimension == 60 and target.humidity_request_refused:
                LOGGER.debug(
                    "%s Zones %s: %s refuses the humidity request; not asking", self.log_id, wheres, target.model
                )
                continue
            # The one request for every zone first: it also serves a gateway that refuses
            # the zone form (the F455 and MH201 answer *#4*0#0*20## with every actuator).
            # Keep normal Gen D coalescing outside startup. An explicit Z#N
            # after a sweep remains a point read, never a second broadcast.
            all_zones = target.all_zone_request(dimension)
            own_actuators = dimension == 20 and (
                target.zone_actuator_request_refused or self._recent_sweep(target, 20)
            )
            served = [
                where for where in wheres
                if BUS_ROUTING not in where
                and not (own_actuators and not _is_zone_level_where(where))
                and not (dimension == 20 and _is_pump_actuator_where(where))
            ]
            # Gen C gateways (F450, F454, F459) drop direct ``*#4*0#N*20##`` before the bus
            # (thermo-four-zone-central.tsv:42) and do not coalesce regular zone queries into
            # ``*#4*0#0*20##``, yet forward ``*#4*0#0*20##`` (thermo-zone-requests.tsv:17).
            # Serve local zone-0 pumps via ``*#4*0#0*20##`` without coalescing regular zones.
            if (
                all_zones is None
                and dimension == 20
                and target.pump_actuator_request_refused
                and target._model_key in STARTUP_ALL_ACTUATORS_REQUEST
            ):
                served = [
                    where
                    for where in wheres
                    if BUS_ROUTING not in where and _is_pump_actuator_where(where)
                ]
                if served:
                    all_zones = ALL_ACTUATORS_REQUEST
            if all_zones is not None and served:
                frames.append(all_zones)
                wheres = [where for where in wheres if where not in served]
            if dimension == 20 and target.zone_actuator_request_refused:
                zones = [where for where in wheres if _is_zone_level_where(where)]
                if zones:
                    LOGGER.debug(
                        "%s Zones %s: %s refuses the zone form of the actuator request; asking only actuators",
                        self.log_id,
                        zones,
                        target.model,
                    )
                    wheres = [where for where in wheres if not _is_zone_level_where(where)]
            if dimension == 20 and target.pump_actuator_request_refused:
                pumps = [where for where in wheres if _is_pump_actuator_where(where)]
                if pumps:
                    LOGGER.debug(
                        "%s Pumps %s: %s drops direct zone-0 pump actuator requests; not asking",
                        self.log_id,
                        pumps,
                        target.model,
                    )
                    wheres = [where for where in wheres if not _is_pump_actuator_where(where)]
            if not wheres:
                continue
            for where in wheres:
                # One zone the builder rejects must not drop the others of the batch.
                try:
                    frames.append(_zone_request_frame(where, dimension))
                except ValueError as err:
                    LOGGER.warning("%s Zone %s: dimension %s not requested: %s", self.log_id, where, dimension, err)
        if not frames:
            return  # every item skipped (refusing gateway): no empty sweep
        if any(dim == 19 for _, dim in pending):
            frames.sort(key=lambda frame: frame.endswith("*11##"))
        try:
            if target._last_event_frame_at > 0:
                await target._wait_for_bus_quiet(target._last_event_frame_at)
            delivered = await self.send_paced(frames)
            if isinstance(delivered, list) and ALL_ACTUATORS_REQUEST in delivered:
                # Asked for every zone: the zones added in the next moments are served too.
                if target.all_zone_request(20) == ALL_ACTUATORS_REQUEST:
                    self._all_actuators_swept_at = target._all_actuators_swept_at = time.monotonic()
                else:
                    self._pump_fallback_at = target._pump_fallback_at = time.monotonic()
        except Exception:  # frenck-ignore: FRENCK-STY-04 - keep later zone batches running after a send failure (#593)
            LOGGER.exception("%s Zone requests %s could not be sent", self.log_id, frames)

    async def read_zone_temperature(
        self, where: str, *, before_send: Callable[[], None] | None = None,
        eligible: Callable[[], bool] | None = None,
    ) -> bool | None:
        """Ask one heating zone for its temperature (``*#4*Z*0##``) once the bus is quiet.

        ``True``: the gateway acknowledged the read; the zone's frame, if any, was dispatched.
        ``False``: the gateway answered with a NACK: nothing answers for that zone (2.1 s on an
        F461, about 9 s on an F455).
        ``None``: not known. The read timed out, came back out of step or was not written. A
        MyHomeServer1 walks its own zone list every few minutes through a single-threaded
        daemon (see ``WHO4_RECOVERY_QUIET_WINDOWS``); a read sent meanwhile waits behind it. On
        2026-11-18 ``*#4*47*0##`` and ``*#4*70*0##`` got no ACK or NACK within 12.5 s while
        54-89 WHO 4 frames per 5 s were on the bus, and were acknowledged in 0.14 s and 0.21 s
        once it had been quiet for 4 s. So the bus is given time to go quiet before the read
        and after one that failed, and the caller may ask again.
        """
        cmd = OWNCommand.parse(_zone_request_frame(where, 0))
        if cmd is None:  # pragma: no cover - a validated, well-formed frame
            return None
        session = who4_session(self)
        async with who4_read_turn(self, probe=where) as target:
            if target._last_event_frame_at > 0:
                await target._wait_for_bus_quiet(target._last_event_frame_at)

            def valid() -> bool:
                return session == who4_session(self) and not who4_stopped(session) and (eligible is None or eligible())

            guard = ZoneReadGuard(valid, before_send or (lambda: None), lambda _: None)
            written = await self.send_guarded_status(cmd, guard)
            await self._await_resync_write(written, cmd)
            if not isinstance(written, asyncio.Future):
                return None
            await target._wait_for_bus_quiet(time.monotonic())
            if not written.cancelled() and written.exception() is None:
                return True
            if getattr(written, "_gateway_nack", False):
                return False
            await target._wait_for_who4_recovery(written)
            return None

    async def probe_for_zone_write(self, where: str, *, timeout: float) -> None:
        """Join a live Pass A read or request a single urgent temperature read."""
        session = who4_session(self)
        target = session[0]
        active = target._who4_probe
        if active is not None and active[:2] == (where, session):
            await active[2].wait()
            return
        if not target.is_connected:
            return
        key = (where, session)
        probes = target._write_probes
        if key not in probes:
            async def probe() -> bool | None:
                async with asyncio.timeout(timeout):
                    return await self.read_zone_temperature(where, eligible=lambda: session == who4_session(self))

            def finish(done: asyncio.Task[bool | None]) -> None:
                target._who4_session_cleanup.discard(done.cancel)
                if probes.get(key) is done:
                    probes.pop(key, None)
                # The last shielded waiter may already have timed out.
                if not done.cancelled() and (exc := done.exception()) is not None:
                    LOGGER.debug("%s Zone %s temperature probe failed", self.log_id, where, exc_info=exc)

            task = self.hass.async_create_task(
                probe(),
                name=f"myhome_write_probe_{where}", eager_start=False,
            )
            probes[key] = task
            target._who4_session_cleanup.add(task.cancel)
            task.add_done_callback(finish)
        await asyncio.shield(probes[key])

    async def async_read_zone_local_offset(
        self, where: str, attempt: ZoneOffsetRead, settle: float,
    ) -> asyncio.Future[float] | None:
        """Read a dial once. Delivery and even a bare ACK are not dial reports."""
        session = attempt.session

        def valid(require_probe: bool = False) -> bool:
            return (
                who4_session(self) == session and not who4_stopped(session)
                and session[0]._who4_offset_reads.get(where) is attempt
                and any(eligible(require_probe or self.knob_read_in_silent_zone_poll) for eligible in attempt.waiters)
            )

        try:
            async with who4_read_turn(self, hydration=True, offset=attempt):
                if not valid():
                    return None
                cmd = OWNHeatingCommand(_zone_request_frame(where, 13))
                guard = ZoneReadGuard(valid, attempt.dispatch, lambda _: None)
                written = await self.send_guarded_status(cmd, guard)
                if isinstance(written, asyncio.Future) and (attempt.writers or self._has_status_consumer(cmd)):
                    await self._await_resync_write(written, cmd)
                await self.pace_startup_status_write(written, cmd)
                # thermo-dim13-forms.tsv: these gateways ACK an unanswered
                # zone read. Allow its event-channel report to arrive first.
                empty = (
                    session[0]._model_key in {"MH202", "MH201", "L4686SDK"}
                    and isinstance(written, asyncio.Future) and written.done()
                    and not written.cancelled() and written.exception() is None
                    and getattr(written, "_empty_reply", False) is True
                    and not any(getattr(written, flag, False) is True for flag in (
                        "_dial_interrupted", "_gateway_busy", "_gateway_desync", "_command_timeout",
                    ))
                )
                if not attempt.reported.done() and (attempt.writers or empty):
                    await asyncio.wait([attempt.reported], timeout=settle)
                if (
                    not attempt.reported.done() and guard.dispatched and valid()
                    and isinstance(written, asyncio.Future)
                    and (empty or (written.cancelled() and getattr(written, "_clean_refusal", False) is True))
                    and getattr(written, "_written_under", None) in (
                        session, (session[0], session[0].event_connections)
                    )
                ):
                    attempt.clean_absence = True
                    if valid(require_probe=True):
                        attempt.state = "confirmed_unsupported"
                return written
        except (OSError, RuntimeError, ValueError):
            LOGGER.exception("%s Zone %s: dial read failed", self.log_id, where)
            return None
        finally:
            if attempt.state in ("queued", "in_flight"):
                attempt.state = "transient_failed"

    async def send_guarded_zone_command(
        self, message: OWNCommand, guard: ZoneReadGuard
    ) -> asyncio.Future[float] | None:
        """Carry the intent to the serving worker, or dispatch inline for custom senders."""
        if getattr(self.send, "__func__", None) is not MyHOMEGatewayHandler.send:
            return await self.send(message) if guard() else None
        target = self._who4_target()
        if target is not self:
            setattr(message, "_myhome_handed_to", target)
        return await target._command_pool.send(message, guard=guard)

    async def send_guarded_status(self, cmd: OWNCommand, guard: ZoneReadGuard) -> asyncio.Future[float] | None:
        """Use the command worker's pre-connect and pre-wire guards for a status read."""
        target = self._who4_target()
        if getattr(self.send_status_request, "__func__", None) is not MyHOMEGatewayHandler.send_status_request:
            return await self.send_status_request(cmd) if guard() else None
        if not guard.pre_check() or target._auth_refused:
            return None
        written = await target._command_pool._enqueue(cmd, is_status_request=True, guard=guard)
        target._who4_session_cleanup.add(written.cancel)
        written.add_done_callback(lambda _: target._who4_session_cleanup.discard(written.cancel))
        return written

    async def wait_for_zone_bootstrap(self) -> None:
        """Let same-turn humidity and actuator watches join the bootstrap sweeps."""
        await asyncio.sleep(0)
        await self._zone_bootstrap_idle.wait()

    async def wait_for_zone_requests(self, *, where: str | None = None) -> None:
        """Let same-turn zone dimension requests coalesce and wait for their paced run.

        The run is shared by every zone, so a waiter only watches it: ``asyncio.wait`` leaves
        the task alone when the waiter is cancelled (a climate entity removed during its
        startup poll), where ``asyncio.gather`` cancels what it awaits and would drop the
        other zones' frames with it. Same form as ``_wait_for_write``.
        """
        await asyncio.sleep(0)
        while True:
            task = self._zone_request_task
            if task is not None and not task.done():
                if where is None:
                    await asyncio.wait({task})
                    continue
                if any(zone == where for zone, _ in self._zone_requests | self._zone_batch):
                    self._zone_followups.add(where)
                    try:
                        await self._zone_batch_done.wait()
                    finally:
                        self._zone_followups.discard(where)
                    continue
            promoted = next(
                (done for zone, done in self._promoted_zone_pairs if where is None or zone == where),
                None,
            )
            if promoted is None:
                return
            await promoted.wait()

    def _has_status_consumer(self, message: OWNCommand) -> bool:
        """Whether ``send_status_request(message)`` has an active worker, target, or test double."""
        if self.sending_workers:
            return True
        if self._delegated_target(message) is not None or self._failover_target(message) is not None:
            return True
        bound = getattr(self.send_status_request, "__func__", None)
        return bound is not MyHOMEGatewayHandler.send_status_request

    async def pace_startup_status_write(self, written: Any, message: OWNCommand) -> None:
        """Wait for a startup WHO 4 status query and bus quiet when a consumer is active."""
        if not self._has_status_consumer(message):
            return
        target = self._who4_target()
        await self._await_resync_write(written, message)
        await target._wait_for_bus_quiet(time.monotonic())
        await target._wait_for_who4_recovery(written)

    @property
    def humidity_request_refused(self) -> bool:
        """Whether this gateway drops humidity requests (``*#4*Z*60##``) instead of forwarding them.

        The request goes where ``send_status_request`` sends it: a secondary gateway WHO 4 is
        delegated to, or the warm standby while this primary is down, decides with its own
        profile and table. The OWNd profile flag wins when it exists; otherwise the
        oracle-derived table.
        """
        target = self._who4_target()
        if target is not self:
            return target.humidity_request_refused
        supported = getattr(getattr(self.gateway, "profile", None), "supports_heating_humidity_request", None)
        if isinstance(supported, bool):
            return not supported
        return self._model_key in HUMIDITY_REQUEST_REFUSED

    @property
    def general_zone_request_refused(self) -> bool:
        """Whether this gateway drops the general heating status request (``*#4*0##``)."""
        target = self._who4_target()
        if target is not self:
            return target.general_zone_request_refused
        supported = getattr(getattr(self.gateway, "profile", None), "supports_general_heating_status", None)
        if isinstance(supported, bool):
            return not supported
        return self._model_key in GENERAL_ZONE_REQUEST_REFUSED

    @property
    def sound_status_request_refused(self) -> bool:
        """Whether this gateway drops the sound status request (``*#16*0*5##``)."""
        if not self._profile_supports_who_tx(16):
            return True
        return self._model_key in SOUND_STATUS_REQUEST_REFUSED

    @property
    def illuminance_request_refused(self) -> bool:
        """Whether this gateway drops WHO 1 illuminance reads (``*#1*<WHERE>*6##``) before the bus."""
        target = self._who1_target()
        if (
            getattr(target, "is_zigbee_address_family", False) is True
            or target._profile_supports_who_tx(1) is False
        ):
            return True
        return target._model_key in ILLUMINANCE_REQUEST_REFUSED

    @property
    def _own_supports_who14_commands(self) -> bool:
        """Whether this gateway itself accepts outbound WHO=14 lock/unlock commands."""
        if (
            self._model_key == "3578"
            or self._model_key in WHO14_COMMANDS_REFUSED
            or getattr(self, "is_zigbee_address_family", False) is True
        ):
            return False
        profile = self._effective_profile()
        remote_blocked = getattr(profile, "remote_blocked_who", ())
        return not (
            self._is_remote_tcp()
            and isinstance(remote_blocked, (tuple, list, set, frozenset))
            and 14 in remote_blocked
        )

    @property
    def supports_who14_commands(self) -> bool:
        """Whether this gateway (or a capable shared-bus secondary) accepts outbound WHO=14 lock/unlock commands."""
        if self._who14_secondary() is not None:
            return True
        if self._own_supports_who14_commands:
            return True
        return self._has_pending_who14_secondary()

    @property
    def _own_supports_who18_actuator_commands(self) -> bool:
        """Whether this gateway itself supports WHO=18 actuator commands and Dimension 71 reads."""
        if self.is_zigbee_address_family or self._model_key in WHO18_ACTUATOR_COMMANDS_REFUSED:
            return False
        return self._profile_supports_who_tx(18)

    @property
    def supports_who18_actuator_commands(self) -> bool:
        """Whether the configured WHO 18 gateway supports load-control entities.

        Button creation and pruning must survive disconnects and temporary failover.
        """
        target = self._get_secondary_for_who(18) or self
        return target._own_supports_who18_actuator_commands

    @property
    def live_supports_who18_actuator_commands(self) -> bool:
        """Whether the current WHO 18 route accepts actuator commands and Dimension 71."""
        return self._who18_target()._own_supports_who18_actuator_commands

    @property
    def slow_energy_scan(self) -> bool:
        """Whether each WHO 18 read of an empty address holds the gateway that serves it for 10 s (F455)."""
        return self._who18_target()._model_key in SLOW_ENERGY_SCAN_GATEWAYS

    @property
    def zone_actuator_request_refused(self) -> bool:
        """Whether this gateway refuses the zone form of the actuator request (``*#4*Z*20##``) only.

        Decided by the gateway the request goes through, like ``humidity_request_refused``.
        """
        target = self._who4_target()
        if target is not self:
            return target.zone_actuator_request_refused
        return self._model_key in ZONE_ACTUATOR_REQUEST_REFUSED

    @property
    def silent_zone_poll_needed(self) -> bool:
        """Whether a zone still silent after the startup sweep asks its own state once.

        On every gateway that serves its zones, whatever its model: what a zone is asked when
        it is added differs per gateway, and the poll only asks for what none of that brought
        (#466 on an F455, #932 on an MH201). A passive follower (a standby, or a secondary
        without WHO 4) has no zones of its own to ask.
        """
        return not (self.is_follower and 4 not in self.delegated_whos)

    @property
    def knob_read_in_silent_zone_poll(self) -> bool:
        """Whether the knob read (``*#4*Z*13##``) waits for the silent-zone poll (``KNOB_READ_IN_SILENT_ZONE_POLL``).

        Decided like ``silent_zone_poll_needed``: by the gateway the reads go through, and a
        passive follower has no zones of its own to ask.
        """
        if self.is_follower and 4 not in self.delegated_whos:
            return False
        return self._who4_target()._model_key in KNOB_READ_IN_SILENT_ZONE_POLL

    @property
    def silent_zone_actuator_read_refused(self) -> bool:
        """Whether the silent-zone poll leaves the actuator read (``*#4*Z#1*20##``) out.

        ``actuator_form_request_refused`` of the gateway the reads go through (``_who4_target``):
        the read is the actuator form, which more gateways forward than the zone form.
        """
        return self._who4_target().actuator_form_request_refused

    @property
    def zone_temperature_poll_needed(self) -> bool:
        """Whether each zone must ask for its temperature (``*#4*Z*0##``) itself.

        Only on SCS-only gateways (no ``*#4*Z##``) whose startup sweep brings no zone
        temperature; elsewhere the zone status poll or the sweep reports it.
        """
        target = self._who4_target()
        if target is not self:
            return target.zone_temperature_poll_needed
        if self.supports_zone_status:
            return False
        if self._model_key in KNOB_READ_IN_SILENT_ZONE_POLL:
            # The F455: its zones ask nothing when they are added and nothing every five minutes
            # (#674: a read on a channel without a probe holds its command session ~9 s before
            # the NACK). Its temperature read goes out once, inside the silent-zone poll. Stated
            # before the profile flag on purpose: the F455 refuses *#4*0## too, so a profile
            # that says ``supports_general_heating_status = False`` must not turn this poll on.
            return False
        supported = getattr(getattr(self.gateway, "profile", None), "supports_general_heating_status", None)
        if isinstance(supported, bool):
            # The OWNd profile wins when it states the flag: a sweep the gateway answers makes
            # the per-zone poll pointless, whatever the fallback table says.
            return not supported
        return self._model_key in ZONE_TEMPERATURE_POLL

    @property
    def interface_zone_request_refused(self) -> bool:
        """Whether WHO 4 requests behind an ``#4#II`` interface are dropped, misrouted, or crash the gateway.

        Zero of the thirteen emulated gateways in own-firmware-oracle (``findings/thermo-zone-requests.md``)
        emit ``$06EC`` / ``$06E4`` interface-routed SCS frames for WHO 4: gateways either NACK/drop them,
        truncate ``Z#4#II`` at ``#`` and cross-poll local zone ``Z`` on the main bus, or on MH202 ``010024``
        misparse trailing ``#4#01`` as local zone 4 actuator 1 and crash ``coso`` with ``SIGSEGV`` on
        ``*#4*Z#4#01##`` (including before WHO 13 settles while the profile is still ``Generic``).
        Delegates through ``_who4_target()``; an explicit bool ``supports_interface_zone_requests`` on the
        OWNd profile overrides this default.
        """
        target = self._who4_target()
        if target is not self:
            return target.interface_zone_request_refused
        supported = getattr(getattr(self.gateway, "profile", None), "supports_interface_zone_requests", None)
        if isinstance(supported, bool):
            return not supported
        return True

    @property
    def profile(self) -> Any:
        """Return gateway profile."""
        return self.gateway.profile

    @property
    def is_serial_transport(self) -> bool:
        """Return True when this gateway uses a serial/USB transport."""
        return (
            isinstance(self.serial_port, str) and bool(self.serial_port)
        ) or getattr(self.profile, "transport_type", "tcp") == "serial"

    @property
    def is_zigbee_address_family(self) -> bool:
        """Return True when this gateway uses OpenZigBee ``#9`` addressing."""
        gateway = getattr(self, "gateway", None)
        profile = getattr(gateway, "profile", None)
        return getattr(profile, "address_family", "scs") == "zigbee"

    @property
    def command_session_idle_timeout(self) -> float | None:
        """Idle timeout before releasing the command session socket (``None`` disables idle close)."""
        if self.is_serial_transport:
            return None
        profile = getattr(self.gateway, "profile", None)
        profile_timeout = getattr(profile, "command_session_idle_timeout", None) if profile else None
        idle_timeout_default = float(COMMAND_SESSION_IDLE_TIMEOUT)
        return float(profile_timeout) if profile_timeout is not None else idle_timeout_default

    def _sync_serial_transport_firmware(self) -> None:
        """Sync coordinator firmware read during ``AsyncSerialTransport`` handshake."""
        if self.serial_runtime is None:
            return
        fw = getattr(self.serial_runtime.transport, "firmware_version", None)
        if not isinstance(fw, str) or not fw:
            return
        self._who13["firmware"] = fw
        if fw != self.gateway.firmware:
            self.gateway.firmware = fw
            self.gateway.profile = _profile_for_model(self.gateway.model_name, fw)
            self.serial_runtime.transport.gateway = self.gateway.profile
            if self.config_entry is not None:
                new_data = dict(self.config_entry.data)
                if new_data.get(CONF_FIRMWARE) != fw:
                    new_data[CONF_FIRMWARE] = fw
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )
            if self.device_registry_id:
                dev_reg = dr.async_get(self.hass)
                dev_reg.async_update_device(self.device_registry_id, sw_version=fw)

    async def test(self) -> dict[str, Any]:
        """Test gateway connection."""
        if self.serial_runtime is not None:
            res = await self.serial_runtime.test_connection()
            if res.get("Success"):
                self._sync_serial_transport_firmware()
            return res
        result: dict[str, Any] = await OWNSession(gateway=self.gateway, logger=LOGGER).test_connection()
        return result

    @callback
    def _on_event_connection_state_change(self, connected: bool) -> None:
        """Gate commands and publish sustained event-session availability."""
        if connected and (self._auth_refused or self._terminate_listener):
            # A late reconnect callback arriving after auth refusal or shutdown must not
            # flip availability back on while sessions are torn down.
            self.is_connected = False
            self._event_runner.is_connected = False
            return
        was_connected = self.is_connected
        self.is_connected = connected
        self._event_runner.is_connected = connected
        self._update_event_watchdog(progress=False)
        if connected:
            self._failover_locks_resynced = False
            self._sync_serial_transport_firmware()
            if self._failover_active:
                self._clear_failover()
                LOGGER.info(
                    "%s Primary gateway reconnected; warm standby failover deactivated, returning to primary gateway.",
                    self.log_id,
                )
            self._startup_catchup_abort.clear()
            self._event_session_ready.set()
            self._who1013["pending"] = False
            self._who13["pending_code"] = False
            self._who13["pending_firmware"] = False
            if self._unavailable_timer is not None:
                self._unavailable_timer()
                self._unavailable_timer = None
            became_available = not self._available
            if not was_connected:
                # Frames may have been missed while the event session was down: the zones'
                # actuator requests that follow are not taken as served by the startup sweep,
                # and the central unit's season is not known until it reports again (a zone is
                # not compared with a season that may have changed meanwhile).
                self.central_season = None
                self._reset_who4_session()
                self.event_connections += 1
                self.connected_since = dt_util.utcnow()
            if became_available:
                self._available = True
                LOGGER.info("%s Gateway available again", self.log_id)
                self._notify_availability()
            if became_available or not was_connected:
                self._notify_connection_state()
            _sync_event_session_trace(self, True)
            if not was_connected and self._initial_discovery_done.is_set():
                self._cancel_who1_area_followup()
                if self.zigbee_inventory is not None and self.is_zigbee_address_family:
                    self.zigbee_inventory.schedule_background_refresh()
                self._resync_event_consumers()
                if getattr(self, "is_zigbee_address_family", False) is not True:
                    self._schedule_actuator_lock_resync(startup=False)
            elif (
                not was_connected
                and getattr(self, "is_zigbee_address_family", False) is not True
                and not self._awaiting_startup_event_session
                and (self._deferred_startup_lock_keys or self._startup_sweep_disconnected)
            ):
                reconnected_mid_sweep = self._startup_sweep_disconnected
                self._startup_sweep_disconnected = False
                self._schedule_actuator_lock_resync(startup=not reconnected_mid_sweep)
            return

        _sync_event_session_trace(self, False)
        self._event_session_ready.clear()
        self._reset_who4_session()
        self._startup_catchup_abort.set()
        self._cancel_deferred_actuator_sweep()
        self._cancel_who1_area_followup()
        if was_connected and self._startup_sweep_in_progress:
            self._startup_sweep_disconnected = True
        lock_resync_task = getattr(self, "_lock_resync_task", None)
        if lock_resync_task is not None and not lock_resync_task.done():
            lock_resync_task.cancel()
        self._lock_resync_task = None
        self._lock_resync_startup = None
        self._lock_resync_catchup_only = None
        if self._terminate_listener:
            return
        if was_connected and self.is_primary:
            standby = self._get_standby_gateway()
            if (
                standby is not None
                and standby.is_connected
                and not self._failover_locks_resynced
                and (standby._initial_discovery_done.is_set() or standby._startup_sweep_in_progress)
            ):
                self._failover_locks_resynced = True
                standby._schedule_actuator_lock_resync(startup=False)
        if self._available and self._unavailable_timer is None:
            LOGGER.warning(
                "%s Gateway connection lost; marking unavailable in %ss if not recovered.",
                self.log_id,
                AVAILABILITY_GRACE,
            )
            self._unavailable_timer = async_call_later(
                self.hass,
                AVAILABILITY_GRACE,
                self._mark_unavailable,
            )
        on_ssdp_disconnect = getattr(self, "_on_ssdp_host_recovery_disconnect", None)
        if not self._auth_refused and callable(on_ssdp_disconnect):
            on_ssdp_disconnect()

    def _resync_event_consumers(self) -> None:
        """Restore state that may have changed during an event stream gap."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        expose_mgr = getattr(runtime, "expose_manager", None)
        sync_fn = getattr(expose_mgr, "async_sync_all", None)
        if inspect.iscoroutinefunction(sync_fn):
            self.hass.async_create_task(sync_fn())
        # Actuators that switched while the session was down sent their frame to nobody.
        for where in list(self._actuator_zones):
            self.request_zone_dimension(where, 20)

    @callback
    def _on_event_inband_reconnect(self) -> None:
        """Handle an in-band OWNd event-session reconnect where ``is_connected`` stayed True."""
        if self._auth_refused or self._terminate_listener:
            return
        self._reset_who4_session()
        self.event_connections += 1
        self.connected_since = dt_util.utcnow()
        self._notify_connection_state()
        self._cancel_deferred_actuator_sweep()
        self._cancel_who1_area_followup()
        self.central_season = None
        if self._initial_discovery_done.is_set():
            self._resync_event_consumers()
        if self._initial_discovery_done.is_set() or self._startup_sweep_in_progress:
            self._schedule_actuator_lock_resync(startup=False)
        elif not self._awaiting_startup_event_session and (
            self._startup_reapply_in_progress
            or bool(self._deferred_startup_lock_keys)
            or (self._lock_resync_task is not None and not self._lock_resync_task.done())
        ):
            self._startup_reapplied_keys.clear()
            self._schedule_actuator_lock_resync(startup=True)

    @callback
    def _on_auth_refused(self, reason: str | None, session: str) -> None:
        """The gateway refused the stored password while the entry is loaded.

        Setup answers this with ``ConfigEntryAuthFailed``; here the entry is already
        loaded, so the reauth flow is started by hand (OWNd's ``on_auth_error`` was
        added for this, OpenWebNet-HA/OWNd#132). Both sessions stop for good: a refused
        password is never presented again, by either session, until the user has
        entered a new one and the entry reloads. An HMAC gateway disables its
        authentication service after 3 failed handshakes in 60 s
        (OpenWebNet Encyclopedia ``protocol/authentication.md``, HMAC Simple
        Authentication Mode).
        """
        if self._auth_refused or self._terminate_listener:
            return
        self._auth_refused = True
        self._reset_who4_session()
        self._cancel_who1_area_followup()
        self._auth_refused_session = session
        LOGGER.error(
            "%s The gateway refused the OpenWebNet password (%s) on the %s session. "
            "Both sessions are stopped so that it is not presented again; "
            "enter the password in the re-authentication prompt.",
            self.log_id,
            reason or "password_error",
            session,
        )
        self._command_pool.stop_after_auth_refusal()
        self._event_runner.close()
        listener = self.listening_worker
        # The hook can run inside the listener itself: it is then cancelled from the loop.
        reported_by_listener = listener is asyncio.current_task()
        if listener is not None and not listener.done():
            # Blocked in get_next() on a session that may still be open (a refusal on the
            # command session only): a drop would make OWNd log in again from inside it.
            # Repeated: OWNd suppresses one CancelledError while it recycles a socket.
            if reported_by_listener:
                listener.add_done_callback(self._clear_cancel_listener_handle)
                self._cancel_listener_handle = self.hass.loop.call_soon(
                    self._cancel_listener, listener
                )
            else:
                self._cancel_listener(listener)
        # Nothing recovers without the user, so no reconnect grace period.
        _sync_event_session_trace(self, False)
        self.is_connected = False
        self._event_runner.is_connected = False
        self._startup_catchup_abort.set()
        self._cancel_deferred_actuator_sweep()
        self._mark_unavailable(None, auth_refused=True)
        entry = getattr(self, "config_entry", None)
        if entry is None or entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS:
            return
        entry.async_start_reauth(self.hass)

    @callback
    def _clear_cancel_listener_handle(self, _task: Any = None) -> None:
        """Cancel any pending listener-cancel repeat timer."""
        if self._cancel_listener_handle is not None:
            self._cancel_listener_handle.cancel()
            self._cancel_listener_handle = None

    @callback
    def _cancel_listener(self, listener: asyncio.Task[None], attempt: int = 0) -> None:
        """Cancel the stopped event listener until it has ended or entered session cleanup (bounded)."""
        if listener.done() or self._event_runner._closing_session or attempt >= 60:
            self._clear_cancel_listener_handle()
            return
        if attempt == 0 and self._cancel_listener_handle is None:
            listener.add_done_callback(self._clear_cancel_listener_handle)
        listener.cancel()
        if attempt < 10:
            self._cancel_listener_handle = self.hass.loop.call_soon(
                self._cancel_listener, listener, attempt + 1
            )
        else:
            self._cancel_listener_handle = self.hass.loop.call_later(
                0.1, self._cancel_listener, listener, attempt + 1
            )

    @callback
    def _mark_unavailable(self, _now: Any, *, auth_refused: bool = False) -> None:
        """Mark the gateway unavailable after the reconnect grace period or an auth refusal."""
        if self._unavailable_timer is not None:
            self._unavailable_timer()
            self._unavailable_timer = None
        if self.is_connected or not self._available:
            return
        self._available = False
        self._notify_connection_state()
        self._evaluate_failover()
        if self.available:  # carried by the warm standby; refresh entities whose standby coverage differs
            async_dispatcher_send(self.hass, self.availability_signal)
            return
        if not (auth_refused or self._auth_refused):
            LOGGER.warning(
                "%s Gateway unavailable (outage exceeded %ss).",
                self.log_id,
                AVAILABILITY_GRACE,
            )
        self._notify_availability()

    @callback
    def _notify_connection_state(self) -> None:
        """Notify diagnostic entities bound to this gateway's own connection state."""
        if getattr(self, "hass", None) is not None:
            async_dispatcher_send(self.hass, self.connection_state_signal)

    @callback
    def _update_event_watchdog(self, *, progress: bool) -> None:
        """Arm the stall deadline while disconnected, disarm it while connected."""
        self._event_runner._update_event_watchdog(progress=progress)

    async def listening_loop(self) -> None:
        """Run the event session, recreating it whenever it dies or stalls."""
        try:
            await self._event_runner.listening_loop()
        except asyncio.CancelledError:
            if not self._ended_by_auth_refusal():
                raise

    def _is_remote_tcp(self) -> bool:
        """Return True when the gateway is reached over a non-loopback LAN address."""
        host = getattr(self.gateway, "host", None) or getattr(self, "host", None)
        return is_remote_tcp_host(str(host) if host is not None else None)

    def profile_supports_who(self, who: int) -> bool:
        """Return whether this gateway's profile supports receiving/handling ``who``."""
        return self._profile_supports_who(who)

    def profile_supports_who_tx(self, who: int) -> bool:
        """Return whether this gateway's profile supports standard command TX for ``who``."""
        return self._profile_supports_who_tx(who)

    def _effective_profile(self) -> Any:
        """Return the effective OWNd profile without mutating ``self.gateway.profile``.

        Brand-prefixed or compound model strings (e.g. ``"BTicino F460"``, ``"HomeTouch 3488"``,
        ``"BTicino H/L4684"``, ``"Legrand 0 035 97"``) keep ``self.gateway.profile`` as a
        ``GenericGatewayProfile`` while ``self._model_key`` resolves the canonical model key.
        Resolve that canonical profile here so WHO support, ``rx_only_who``, and
        ``remote_blocked_who`` checks stay aligned with ``topology._profile_and_model()``.
        """
        profile = getattr(self.gateway, "profile", None)
        if isinstance(profile, GenericGatewayProfile) and self._model_key in _ZONE_REQUEST_MODELS:
            fw = getattr(self.gateway, "firmware", None)
            return _profile_for_model(self._model_key, fw if isinstance(fw, str) else None)
        return profile

    def _profile_supports_who(self, who: int) -> bool:
        """Return whether the gateway profile advertises a WHO subsystem for RX/general use (True when unknown).

        The H4684's WHO 22 from firmware 6.0.0 comes from the firmware-aware OWNd profile
        (``_profile_for_model(model, firmware)``, refreshed on ``*#13**16*V*R*B##``).
        """
        profile = self._effective_profile()
        if who in (6, 8):
            if self._model_key in DOOR_ENTRY_AV_MODELS or self._model_key in DOOR_ENTRY_MH_BRIDGE_AV_MODELS:
                return True
            if self._model_key in DOOR_ENTRY_WHO6_ONLY_MODELS:
                return who == 6
            if self._model_key in DOOR_ENTRY_WHO8_ONLY_MODELS:
                return who == 8
            if self._model_key in DOOR_ENTRY_UNSUPPORTED_MODELS:
                return False
            if isinstance(profile, GenericGatewayProfile):
                return True
        supports_rx = defined_callable(profile, "supports_who_rx")
        if supports_rx is not None:
            try:
                return bool(supports_rx(who, remote=self._is_remote_tcp()))
            except TypeError:  # pragma: no cover - tolerate mocks without remote kwarg
                pass
            except Exception:  # pragma: no cover - defensive against foreign profile objects
                return True
        supports = defined_callable(profile, "supports_who")
        if supports is None:
            return True
        try:
            return bool(supports(who))
        except Exception:  # pragma: no cover - defensive against foreign profile objects
            return True

    def _profile_supports_who_tx(self, who: int) -> bool:
        """Return whether the gateway profile supports standard command TX for ``who``.

        Excludes RX-only subsystems (e.g. WHO 8 on ``HlsNeeded=8`` gateways such as 3488/F453AV,
        WHO 9 on H4684, WHO 15 on MH201) and non-loopback ``BlockWho`` subsystems on F460.
        """
        if not self._profile_supports_who(who):
            return False
        profile = self._effective_profile()
        rx_only = getattr(profile, "rx_only_who", ())
        if isinstance(rx_only, (tuple, list, set, frozenset)) and who in rx_only:
            return False
        remote_blocked = getattr(profile, "remote_blocked_who", ())
        if (
            self._is_remote_tcp()
            and isinstance(remote_blocked, (tuple, list, set, frozenset))
            and who in remote_blocked
        ):
            return False
        return True

    def _natively_hears_who(self, who: int) -> bool:
        """Return whether this gateway hears ``who`` on its local bus without an external F422 bridge."""
        if who in (6, 8):
            if self._model_key in DOOR_ENTRY_AV_MODELS:
                return True
            return who == 8 and self._model_key in DOOR_ENTRY_WHO8_ONLY_MODELS
        return self._profile_supports_who(who)

    async def _process_message(self, message: Any) -> None:
        """Process a received message and dispatch to Home Assistant."""
        if self.zigbee_inventory is not None:
            zb_addr = zigbee_frame_proves_reachability(message)
            if zb_addr is not None:
                self.zigbee_inventory.mark_reachable(zb_addr, source_message=message)
        await self._event_dispatcher.process_message(message)

    async def sending_loop(self, worker_id: int) -> None:
        """Run sending loop for worker."""
        try:
            await self._command_pool.sending_loop(worker_id)
        except asyncio.CancelledError:
            if not self._ended_by_auth_refusal():
                raise

    def _ended_by_auth_refusal(self) -> bool:
        """A listener or worker cancelled by ``_on_auth_refused`` ends normally.

        The refusal stops both sessions by cancelling their tasks; that is the
        intended end of the task, not an outside cancellation, so whoever awaits
        it sees it finish instead of a ``CancelledError``.
        """
        if not self._auth_refused:
            return False
        task = asyncio.current_task()
        if task is None or (task is not self.listening_worker and task not in self.sending_workers):
            return False
        while task.cancelling():
            task.uncancel()
        return True

    @property
    def initial_discovery_pending(self) -> bool:
        """Whether the startup sweep is still running."""
        return not self._initial_discovery_done.is_set()

    @property
    def sweep_active(self) -> bool:
        """Whether a paced bus sweep is currently running."""
        return self._active_sweeps > 0

    def _begin_sweep(self) -> int:
        """Mark a paced sweep as active so newly discovered entities defer polls.

        Returns the epoch to hand back to ``_end_sweep``.
        """
        self._active_sweeps += 1
        self._sweep_idle.clear()
        return self._sweep_epoch

    def _end_sweep(self, epoch: int | None = None) -> None:
        """Mark a paced sweep as completed and unblock deferred polls when idle.

        A sweep begun before close_listener() reset the count (an older ``epoch``)
        no longer counts.
        """
        if epoch is not None and epoch != self._sweep_epoch:
            return
        self._active_sweeps = max(0, self._active_sweeps - 1)
        if self._active_sweeps == 0:
            self._sweep_idle.set()

    def note_event_frame(self) -> None:
        """Record that a frame just arrived on the event session."""
        self._last_event_frame_at = time.monotonic()

    async def _wait_for_bus_quiet(self, since: float) -> None:
        """Wait until no event frame arrived for BUS_QUIET_PERIOD since ``since``, at most BUS_QUIET_CAP."""
        deadline = time.monotonic() + BUS_QUIET_CAP
        while True:
            now = time.monotonic()
            if now >= deadline:
                LOGGER.debug("%s Bus still busy after %.0fs; sending the next request", self.log_id, BUS_QUIET_CAP)
                return
            quiet_since = max(since, self._last_event_frame_at)
            remaining = quiet_since + BUS_QUIET_PERIOD - now
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, deadline - now))

    async def _wait_for_write(self, written: Any, message: OWNCommand) -> None:
        """Wait, at most PACED_WRITE_TIMEOUT, until a queued frame was written or dropped."""
        if not isinstance(written, asyncio.Future):
            return
        await asyncio.wait({written}, timeout=PACED_WRITE_TIMEOUT)
        if not written.done():
            # Withdraw the queued frame so a worker that has not started on it skips it
            # (matching command_delivery.async_confirm_delivery).
            written.cancel()
            LOGGER.warning(
                "%s `%s` not written after %.0fs; sending the next request anyway",
                self.log_id,
                message,
                PACED_WRITE_TIMEOUT,
            )

    async def _wait_for_who4_recovery(self, written: Any) -> None:
        """Wait for an active bus sweep to finish when a WHO 4 status read timed out or desynced (#886).

        Bounded to ``WHO4_RECOVERY_QUIET_WINDOWS`` extra bus-quiet waits so an external
        ``bt_thermo_manager`` sweep can drain ``bt_termo``'s single-threaded SCS queue
        without blocking indefinitely when autonomous bus traffic never goes quiet.
        """
        if not isinstance(written, asyncio.Future):
            return
        if not (
            getattr(written, "_gateway_desync", False)
            or getattr(written, "_command_timeout", False)
        ):
            return
        for _ in range(WHO4_RECOVERY_QUIET_WINDOWS):
            if (
                self._last_event_frame_at <= 0
                or (time.monotonic() - self._last_event_frame_at) >= BUS_QUIET_PERIOD
            ):
                return
            await self._wait_for_bus_quiet(self._last_event_frame_at)

    async def send_paced(
        self,
        frames: Iterable[str],
        *,
        status_request: bool = True,
        hold_sweep: bool = True,
        urgent_guards: dict[str, ZoneReadGuard] | None = None,
    ) -> list[str]:
        """Send general requests one at a time, each once the bus finished answering the last.

        Returns the frames the gateway did not refuse or lose: acknowledged, or written through
        a sender that tells nothing about the delivery. When ``hold_sweep`` is False, the paced
        drain runs in the background without blocking ``wait_for_initial_discovery``.
        """
        # A low-priority slice must never hold the initial-discovery barrier.
        zone_batch = asyncio.current_task() is self._zone_request_task
        if zone_batch:
            # Bootstrap has its own barrier. Discovery must never be waiting
            # on a sweep that is itself yielding to a discovery reservation.
            hold_sweep = False
        epoch = self._begin_sweep() if hold_sweep else None
        delivered: list[str] = []
        # _next_zone_batch groups one WHERE's 12+14 and optional leading
        # dial read. Hold the serving gateway through the entire group.
        pair = urgent_guards is not None or (zone_batch and {12, 14} <= {dim for _, dim in self._zone_batch})
        guards = urgent_guards if urgent_guards is not None else self._batch_guards if zone_batch else {}
        try:
            async with who4_read_turn(self, extra=not guards) if pair else contextlib.nullcontext(self) as owner:
                for frame in frames:
                    cmd = OWNCommand.parse(frame, gateway=self.profile)
                    if cmd is None:
                        continue
                    who4 = cmd.who == 4 and status_request
                    turn = (
                        who4_read_turn(self, extra=zone_batch)
                        if who4 and not pair else contextlib.nullcontext(owner)
                    )
                    async with turn as target:
                        if who4 and cmd.dimension == 11 and cmd.is_request and self.fan_speed_request_refused is True:
                            continue
                        guard = guards.get(frame)
                        written: object
                        if guard is not None:
                            written = await self.send_guarded_status(cmd, guard)
                            if written is None and not guard.dispatched:
                                continue
                        else:
                            written = await (self.send_status_request(cmd) if status_request else self.send(cmd))
                        await self._await_resync_write(written, cmd)
                        if not isinstance(written, asyncio.Future) or (
                            written.done() and not written.cancelled() and written.exception() is None
                        ):
                            delivered.append(frame)
                        # Drain replies beyond bt_termo's eight-reply command-session cap.
                        await target._wait_for_bus_quiet(time.monotonic())
                        if who4:
                            await target._wait_for_who4_recovery(written)
                        if guard is not None:
                            # A command timeout after dispatch is still an unanswered
                            # probe. Only explicit refusal or withdrawal forbids fallback.
                            unanswered = cmd.dimension == 19 and getattr(written, "_command_timeout", False) is True
                            empty_speed = cmd.dimension == 11 and getattr(written, "_empty_reply", False) is True
                            guards.pop(frame).finish((frame in delivered and not empty_speed) or unanswered)
        finally:
            if epoch is not None:
                self._end_sweep(epoch)
        return delivered

    def _refused_by_gateway(self, frame: str) -> bool:
        """Whether this gateway's firmware drops the startup request instead of forwarding it."""
        if frame == "*#4*0##":
            return self.general_zone_request_refused
        if frame == "*#16*0*5##":
            return self.sound_status_request_refused
        return False

    @property
    def unanswered_zone_read_is_cheap(self) -> bool:
        """Whether a WHO 4 read nothing answers costs about 2 s here.

        An F461 and a MyHomeServer1 NACK it after 2.1 s; an F455 holds the command session for
        about 9 s; the other models were not measured.
        """
        return self._who4_target()._model_key in UNANSWERED_ZONE_READ_CHEAP

    @property
    def asks_every_actuator_at_start(self) -> bool:
        """Whether the startup sweep asks every actuator in place of the general request it drops.

        Only there are the zones known from their actuators alone asked for their temperature
        (``climate_discovery.ZoneDiscovery.start_reads``): where the general request is
        forwarded every thermostat has answered it, and an address still known only from its
        actuator has none.
        """
        return self._who4_target()._model_key in STARTUP_ALL_ACTUATORS_REQUEST

    @property
    def central_status_just_asked(self) -> bool:
        """Whether the startup sweep asked the central unit's status in the last ``ALL_ACTUATORS_SWEEP_FRESH`` s.

        The central unit's entity is created from the answer and would ask the same again as
        it is added (live F461, 2026-11-18: ``*#4*#0##`` at 16:00:58.889 and at 16:01:08.227).
        """
        asked_at = self._central_status_swept_at
        return asked_at > 0 and time.monotonic() - asked_at < ALL_ACTUATORS_SWEEP_FRESH

    @property
    def actuator_only_reads_running(self) -> bool:
        """While ``climate_discovery`` reads the zones known only from their actuators."""
        return self._actuator_only_reads_running

    def actuator_only_reads(self, running: bool) -> None:
        """``climate_discovery`` starts or ends its reads of the zones known only from their actuators.

        Each zone it creates takes the actuator frames kept since the sweep's all-actuator
        request, so none of them asks for every actuator again, however long the run takes.
        Live on a MyHomeServer1 with 34 zones, 2026-11-18, before this: the sweep's request
        at 21:02:44.195, then one more for each zone created later than
        ``ALL_ACTUATORS_SWEEP_FRESH``, 15 between 21:04:05.313 and 21:04:45.393. At the end
        the sweep counts as fresh once more, for the zones the last reads created.
        """
        self._actuator_only_reads_running = running
        if not running and self._all_actuators_swept_at > 0:
            self._all_actuators_swept_at = time.monotonic()

    @property
    def candidate_reads_running(self) -> bool:
        """While ``climate_discovery`` actively confirms unconfigured candidate zones."""
        return self._candidate_reads_running

    def candidate_reads(self, running: bool) -> None:
        """Start or end candidate confirmation reads without refreshing ``_all_actuators_swept_at``."""
        self._candidate_reads_running = running

    def _has_live_central_status_in_flight(self) -> bool:
        """A waiter from an expired session cannot serve the current gateway."""
        task = self._central_status_in_flight
        session = self._central_status_in_flight_session
        return (
            task is not None and not task.done() and not task.cancelling()
            and (session is None or not who4_stopped(session))
        )

    @callback
    def request_central_status(self) -> None:
        """Ask the central unit's status once a report about one of its zones shows it is there.

        On a plant with no known central status, a report about a zone can be
        the first evidence of a CU. Share the request with startup and poll-on-add.
        """
        target = self._who4_target()
        if target._has_live_central_status_in_flight():
            return
        # A task still waiting for discovery can serve this request. A poll
        # already waiting on the lock for an expired session cannot.
        task = self._central_status_task
        if task is None or task.done() or task is target._central_status_in_flight:
            run = self._ask_central_status()
            scheduled: object = self.hass.async_create_background_task(run, name=f"myhome_{self.mac}_central_status")
            if isinstance(scheduled, asyncio.Task):
                self._central_status_task = scheduled
            else:
                run.close()  # a hass double that schedules nothing

    async def _ask_central_status(self) -> None:
        """After the sweep, under the start-up poll lock (an F455 mixes up crossing WHO 4 reads)."""
        await self.wait_for_initial_discovery()
        await self.poll_central_status()

    async def poll_central_status(self) -> None:
        """Share the serving gateway's local #0 read with discovery and entity adds."""
        target = self._who4_target()
        if (
            target._has_live_central_status_in_flight() or target.central_status_just_asked
            or self.central_status_just_asked or target._refused_by_gateway(CENTRAL_STATUS_REQUEST)
        ):
            return
        session = who4_session(self)
        current = asyncio.current_task()
        target._central_status_in_flight = current
        target._central_status_in_flight_session = session
        try:
            async with target._who4_startup_poll_lock:
                if who4_stopped(session):
                    return
                delivered = await self.send_paced([CENTRAL_STATUS_REQUEST], hold_sweep=False)
                if CENTRAL_STATUS_REQUEST in delivered and not who4_stopped(session):
                    target._central_status_swept_at = time.monotonic()
        finally:
            # A replacement poll may have inherited the cancelled startup read's barrier.
            target._finish_central_discovery(current)

    @property
    def central_discovery_pending(self) -> bool:
        """Whether implicit zone addressing still awaits the local CU probe."""
        return not self._central_discovery_done.is_set()

    def central_unit_reported(self) -> None:
        """A validated local report resolves routing even while the read drains."""
        self._central_discovery_done.set()

    async def wait_for_central_discovery(self, timeout: float | None = None) -> bool:
        """Wait for evidence or terminal drain, independently of Gen B actuators."""
        if timeout is None:
            timeout = PACED_WRITE_TIMEOUT + (1 + WHO4_RECOVERY_QUIET_WINDOWS) * BUS_QUIET_CAP
        try:
            async with asyncio.timeout(timeout):
                while self.central_discovery_pending:
                    await self._central_discovery_done.wait()
        except TimeoutError:
            return False
        return True

    @property
    def _defer_central_status(self) -> bool:
        """Apply firmware exceptions before partitioning the gated startup schedule."""
        target = self._who4_target()
        version = _who4_firmware(target.firmware or getattr(target.profile, "firmware_version", None))
        if target._model_key == "F454":
            return version is not None and version < (2, 0, 0)
        if target._model_key == "H4684" and version is not None and version >= (6, 0, 0):
            return False
        return target._model_key in DEFERRED_STARTUP_CENTRAL_STATUS_REQUEST

    def _heating_startup_requests(self) -> list[str]:
        """What replaces *#4*0## before slow probes are moved to the background."""
        frames: list[str] = []
        target = self._who4_target()
        if target._model_key in STARTUP_CENTRAL_STATUS_REQUEST or self._defer_central_status:
            frames.append(CENTRAL_STATUS_REQUEST)
        if self.asks_every_actuator_at_start:
            frames.append(ALL_ACTUATORS_REQUEST)
        if target.all_zone_request(60) == ALL_HUMIDITY_REQUEST and not target.humidity_request_refused:
            frames.append(ALL_HUMIDITY_REQUEST)
        return frames

    def _should_discover_who22_zones(self) -> bool:
        """Return True when the startup sweep should query WHO=22 speaker amplifiers."""
        if not who22_zones_enabled(self):
            return False
        return not (
            getattr(self, "is_follower", False) is True
            and 22 not in getattr(self, "delegated_whos", set())
        )

    def _discovery_frames(self) -> list[str]:
        """The startup general requests this gateway sends, after topology and profile gates."""
        frames: list[str] = []
        for who, frame in DISCOVERY_REQUESTS:
            if getattr(self, "is_follower", False) is True and who not in getattr(self, "delegated_whos", set()):
                LOGGER.debug("%s Skipping WHO=%s discovery: follower gateway on shared bus.", self.log_id, who)
                continue
            if who in getattr(self, "delegated_away_whos", set()):
                LOGGER.debug("%s Skipping WHO=%s discovery: delegated to a secondary gateway.", self.log_id, who)
                continue
            if not self._profile_supports_who_tx(who):
                LOGGER.debug(
                    "%s Skipping WHO=%s discovery: not supported for TX by %s profile.",
                    self.log_id,
                    who,
                    self.gateway.model_name,
                )
                continue
            refused = self._refused_by_gateway(frame)
            if frame == "*#4*0##":
                replacements = self._heating_startup_requests() if refused else []
                if (
                    (self._known_central_status or CENTRAL_STATUS_REQUEST in replacements)
                    and not self.central_status_just_asked
                    and not self._has_live_central_status_in_flight()
                    and not self._refused_by_gateway(CENTRAL_STATUS_REQUEST)
                ):
                    if self._known_central_status:
                        frames.insert(0, CENTRAL_STATUS_REQUEST)
                    else:
                        frames.append(CENTRAL_STATUS_REQUEST)
                frames.extend(
                    request for request in replacements
                    if request != CENTRAL_STATUS_REQUEST and not self._refused_by_gateway(request)
                )
            if refused:
                LOGGER.debug("%s Skipping `%s`: %s firmware refuses it.", self.log_id, frame, self.gateway.model_name)
                continue
            frames.append(frame)
        if self._should_discover_who22_zones():
            frames.append(WHO22_GENERAL_STATUS_REQUEST)
        return frames

    @callback
    def register_known_central_status(self, where: str) -> None:
        """Record a known local #0 central unit (registry/YAML) to poll once ahead of the sweep."""
        clean = where.strip().removeprefix("4-")
        if clean in ("#0", "0"):
            self._known_central_status = True

    def startup_sweep_covers(self, where: str, dimension: int) -> bool:
        """Whether a recent broadcast already served this local zone request.

        A DIM 60 broadcast covers the queued broadcast only. A configured
        probe without a live value can still ask for its own humidity.
        """
        if dimension not in (20, 60) or BUS_ROUTING in where:
            return False
        target = self._who4_target()
        pump = dimension == 20 and _is_pump_actuator_where(where)
        if dimension == 20:
            if target._model_key in DEFERRED_STARTUP_ALL_ACTUATORS_REQUEST:
                return False  # Mode 0 does not guarantee replies from zones 1..99.
            if not _is_zone_level_where(where) and not (pump and target.pump_actuator_request_refused):
                return False
        return self._recent_sweep(target, dimension, pump=pump)

    def _recent_sweep(self, target: MyHOMEGatewayHandler, dimension: int, *, pump: bool = False) -> bool:
        """Both gateway entries can receive the same broadcast on a shared bus."""
        if dimension == 60:
            swept_at = max(self._all_humidity_swept_at, target._all_humidity_swept_at)
        else:
            swept_at = max(self._all_actuators_swept_at, target._all_actuators_swept_at)
            if pump:
                swept_at = max(swept_at, self._pump_fallback_at, target._pump_fallback_at)
        return swept_at > 0 and (
            self._actuator_only_reads_running or target._actuator_only_reads_running
            or time.monotonic() - swept_at < ALL_ACTUATORS_SWEEP_FRESH
        )

    def _finish_swept_read(self, where: str, dimension: int) -> None:
        """Release an observer whose point read was replaced by a sweep."""
        self._zone_requests.discard((where, dimension))
        if guard := self._zone_guards.pop(_zone_request_frame(where, dimension), None):
            guard.finish(False)

    def _note_startup_sweeps(self, delivered: list[str]) -> None:
        """Prune only covered dimensions, leaving explicit refreshes in the queue."""
        if ALL_ACTUATORS_REQUEST in delivered:
            self._all_actuators_swept_at = time.monotonic()
        if ALL_HUMIDITY_REQUEST in delivered:
            self._all_humidity_swept_at = time.monotonic()
        for key in self._zone_requests - self._zone_requests_again:
            if self.startup_sweep_covers(*key):
                self._finish_swept_read(*key)
        if not self._zone_requests:
            self._zone_bootstrap_idle.set()

    def _cancel_deferred_actuator_sweep(self) -> None:
        """Withdraw a pending read, even when the task has not started yet."""
        if (task := self._deferred_actuator_sweep_task) is not None:
            task.cancel()

    def _finish_central_discovery(self, task: asyncio.Task[Any] | None) -> None:
        """Release only the generation that owns the pending central read."""
        if self._central_status_in_flight is task:
            self._central_status_in_flight = None
            self._central_status_in_flight_session = None
            self._central_discovery_done.set()

    @callback
    def _finish_actuator_sweep(self, task: asyncio.Task[None]) -> None:
        """Also runs on cancellation before the first background turn."""
        if self._deferred_actuator_sweep_task is task:
            self._deferred_actuator_sweep_task = None
            self._finish_central_discovery(task)
            self._actuator_sweep_done.set()

    def _start_deferred_sweep(self, frames: list[str]) -> None:
        """Reserve discovery before opening the initial barrier, including on slow F455."""
        release = self._who4_target().reserve_who4_discovery()
        run = self._run_deferred_actuator_sweep(frames)
        task: object = None
        try:
            task = self.hass.async_create_background_task(
                run, name=f"myhome_{self.mac}_deferred_who4", eager_start=False
            )
        finally:
            if isinstance(task, asyncio.Task):
                self._deferred_actuator_sweep_task = task
                if CENTRAL_STATUS_REQUEST in frames:
                    self._central_status_in_flight = task
                    self._central_status_in_flight_session = who4_session(self)
                task.add_done_callback(self._finish_actuator_sweep)
                task.add_done_callback(lambda _: release())
            else:
                release()
                run.close()

    async def _run_deferred_actuator_sweep(self, frames: list[str]) -> None:
        """Drain central status first. Its failure must not suppress the actuator read."""
        task = asyncio.current_task()
        for frame in frames:
            if (
                task is None or task is not self._deferred_actuator_sweep_task
                or task.cancelling() or who4_stopped(who4_session(self))
            ):
                return
            try:
                delivered = await self.send_paced([frame], hold_sweep=False)
                if task is not self._deferred_actuator_sweep_task or task.cancelling():
                    return
                if isinstance(delivered, list) and frame in delivered:
                    if frame == CENTRAL_STATUS_REQUEST:
                        self._central_status_swept_at = time.monotonic()
                    else:
                        self._note_startup_sweeps(delivered)
            except Exception:  # frenck-ignore: FRENCK-STY-04 - independent background read boundary
                LOGGER.exception("%s Deferred WHO 4 read %s failed", self.log_id, frame)
            finally:
                if frame == CENTRAL_STATUS_REQUEST:
                    self._finish_central_discovery(task)

    def _release_who1_area_followup(self, task: asyncio.Task[Any] | None) -> None:
        """Release only this task's reservation, even when replaced within the same epoch."""
        if task is self._who1_area_followup_task and self._who1_area_followup_epoch is not None:
            self._end_sweep(self._who1_area_followup_epoch)
            self._who1_area_followup_epoch = None

    def _cancel_who1_area_followup(self) -> None:
        """Cancel any active background WHO=1 per-area discovery follow-up task."""
        task = self._who1_area_followup_task
        if task is not None:
            if not task.done():
                task.cancel()
            self._release_who1_area_followup(task)
            self._who1_area_followup_task = None

    def _schedule_who1_area_followup(
        self, observed_scopes: set[str], *, restart_subbus: tuple[str, ...] | None = None,
    ) -> None:
        """Schedule single-flight background WHO=1 area probes when lights answered or F422 scopes exist."""
        if not observed_scopes and not restart_subbus and not any(
            BUS_ROUTING in scope for scope in self._known_light_areas()
        ):
            return
        self._cancel_who1_area_followup()
        snapshot = frozenset(observed_scopes)

        async def _run_followup() -> None:
            try:
                # A deferred central-only read can outlive _actuator_sweep_done.
                # Wait only for this task, since other WHO 4 readers wait for our
                # sweep to finish. Cancelling the follow-up must leave WHO 4 running.
                if (deferred := self._deferred_actuator_sweep_task) is not None:
                    await asyncio.wait({deferred})
                await async_sweep_who1_areas(
                    self, observed_scopes=snapshot, restart_subbus=restart_subbus,
                )
            finally:
                self._release_who1_area_followup(asyncio.current_task())

        run = _run_followup()
        task: object = self.hass.async_create_background_task(
            run,
            name=f"myhome_{self.mac}_who1_area_followup",
            eager_start=False,
        )
        if isinstance(task, asyncio.Task):
            # Reserve the bus before discovery wakes zone requests and entity polls.
            self._who1_area_followup_epoch = self._begin_sweep()
            self._who1_area_followup_task = task
            # HA can cancel the task before the coroutine enters its try/finally.
            task.add_done_callback(self._release_who1_area_followup)
        else:
            run.close()  # a hass double that schedules nothing

    async def async_sweep_who1_areas(
        self,
        *,
        observed_scopes: Iterable[str] = (),
        force: bool = False,
    ) -> list[str]:
        """Run the WHO=1 per-area follow-up sweep on demand (cancelling any startup copy)."""
        self._cancel_who1_area_followup()
        return await async_sweep_who1_areas(
            self,
            observed_scopes=observed_scopes,
            force=force,
        )

    async def initial_discovery(self) -> None:
        """Send the startup sweep that discovers devices missing from the config."""
        setup_while_running = self._setup_while_running
        if setup_while_running is None:
            setup_while_running = getattr(self.hass, "state", None) is CoreState.running
        if self.zigbee_inventory is not None:
            try:
                runtime = getattr(self.config_entry, "runtime_data", None)
                platforms = getattr(runtime, "platforms", None)
                if isinstance(platforms, dict):
                    self.zigbee_inventory.seed_configured_platforms(platforms)
            finally:
                self._initial_discovery_done.set()
            self.zigbee_inventory.schedule_background_refresh()
            return
        self._cancel_deferred_actuator_sweep()
        self._cancel_who1_area_followup()
        if self._central_status_in_flight is self._deferred_actuator_sweep_task:
            self._central_status_in_flight = None
            self._central_status_in_flight_session = None
        self._deferred_actuator_sweep_task = None  # Disown the cancelled task's done callback.
        self._actuator_sweep_done.clear()
        self._initial_discovery_done.clear()
        self._all_actuators_swept_at = self._all_humidity_swept_at = self._pump_fallback_at = 0.0
        self.humidity_sweep_started_at = time.monotonic()
        self._startup_reapplied_keys.clear()
        current = asyncio.current_task()
        defer_actuators = False
        unsub_who1: CALLBACK_TYPE | None = None
        try:
            await self._run_startup_lock_reapply()
            frames = self._discovery_frames()
            # The general sweep itself can register lights on a blank installation.
            known_lights = (
                self._known_light_areas() if "*#1*0##" in frames and not setup_while_running else []
            )
            # A general request cannot reach the lights behind an F422 interface.
            restart_subbus = (
                tuple(scope for scope in known_lights if BUS_ROUTING in scope)
                if known_lights
                else None
            )
            observed_who1_scopes: set[str] = set()
            unsub_who1 = (
                observe_who1_scopes(self, observed_who1_scopes)
                if "*#1*0##" in frames and restart_subbus is None
                else None
            )
            deferred: list[str] = []
            if CENTRAL_STATUS_REQUEST in frames:
                self._central_status_in_flight = current
                self._central_status_in_flight_session = None
                self._central_discovery_done.clear()
                if self._defer_central_status:
                    deferred.append(CENTRAL_STATUS_REQUEST)
            defer_actuators = (
                self._who4_target()._model_key in DEFERRED_STARTUP_ALL_ACTUATORS_REQUEST
                and ALL_ACTUATORS_REQUEST in frames
            )
            if defer_actuators:
                deferred.append(ALL_ACTUATORS_REQUEST)
            self._startup_sweep_in_progress = True
            session = who4_session(self)
            start_connections = self.event_connections
            delivered = await self.send_paced([frame for frame in frames if frame not in deferred])
            # A serial sweep can be queued before its first listener opens.
            active = who4_session(self)
            if (session == active or (session[1] == 0 and active == (session[0], 1))) and not who4_stopped(active):
                if isinstance(delivered, list):
                    self._note_startup_sweeps(delivered)
                    if CENTRAL_STATUS_REQUEST in delivered:
                        self._central_status_swept_at = time.monotonic()
                if deferred:
                    self._start_deferred_sweep(deferred)
            # A reconnect consumes the disconnect flag for lock resync, so also
            # allow the first connection but reject every subsequent reconnect.
            startup_disconnected = self._startup_sweep_disconnected
            if (
                (unsub_who1 is not None or restart_subbus)
                and not startup_disconnected
                and (
                    self.event_connections == start_connections
                    or (start_connections == 0 and self.event_connections == 1)
                )
                and isinstance(delivered, list)
                and ("*#1*0##" in delivered or bool(observed_who1_scopes))
                and who1_area_target(self) is not None
            ):
                self._schedule_who1_area_followup(
                    observed_who1_scopes, restart_subbus=restart_subbus,
                )
        finally:
            if unsub_who1 is not None:
                unsub_who1()
            self._startup_sweep_in_progress = False
            self._startup_sweep_disconnected = False
            self._finish_central_discovery(current)
            if not self._has_live_central_status_in_flight():
                self._central_discovery_done.set()
            if not defer_actuators or self._deferred_actuator_sweep_task is None:
                self._actuator_sweep_done.set()
            self._initial_discovery_done.set()
        runtime = getattr(self.config_entry, "runtime_data", None)
        expose_mgr = getattr(runtime, "expose_manager", None)
        sync_fn = getattr(expose_mgr, "async_sync_all", None)
        if inspect.iscoroutinefunction(sync_fn):
            await sync_fn()

    async def _run_startup_lock_reapply(self) -> None:
        """Re-apply restored WHO=14 actuator locks before the startup discovery sweep."""
        if (
            getattr(self, "is_zigbee_address_family", False) is True
            or not self._reapply_actuator_locks_enabled()
        ):
            return
        mgr = actuator_locks_of(self)
        if mgr is None:
            return
        whos, include_unregistered = self._actuator_lock_reapply_scope()
        startup_keys = (
            mgr.locked_keys(whos=whos, include_unregistered=include_unregistered)
            if whos is None or bool(whos)
            else []
        )
        if startup_keys:
            self._deferred_startup_lock_keys.update(startup_keys)
            if not self.is_connected and not self._terminate_listener:
                self._awaiting_startup_event_session = True
                try:
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(PACED_WRITE_TIMEOUT):
                            await self._event_session_ready.wait()
                finally:
                    self._awaiting_startup_event_session = False
            if self._terminate_listener:
                self._deferred_startup_lock_keys.clear()
                return
        resync_task: asyncio.Task[None] | None = None
        self._startup_reapply_in_progress = self.is_connected
        try:
            if startup_keys and self.is_connected:
                resync_task = self._launch_lock_resync_task(startup=True)
            while True:
                while (
                    not self._terminate_listener
                    and self.is_connected
                    and self._lock_resync_task is not None
                    and not self._lock_resync_task.done()
                ):
                    resync_task = self._lock_resync_task
                    await asyncio.wait({resync_task})
                if self.is_primary and not self._terminate_listener:
                    await self._await_secondary_startup_lock_catchup(mgr)
                if (
                    self._terminate_listener
                    or not self.is_connected
                    or self._lock_resync_task is None
                    or self._lock_resync_task.done()
                ):
                    break
        except asyncio.CancelledError:
            if resync_task is not None and not resync_task.done():
                resync_task.cancel()
            current = self._lock_resync_task
            if current is not None and not current.done():
                current.cancel()
            raise
        finally:
            self._startup_reapply_in_progress = False

    def _loaded_secondaries(self) -> list[MyHOMEGatewayHandler]:
        """Return loaded shared-bus secondary gateways bound to this primary."""
        if self.is_follower or not getattr(self, "hass", None):
            return []
        secondaries: list[MyHOMEGatewayHandler] = []
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            gw: MyHOMEGatewayHandler | None = getattr(
                getattr(entry, "runtime_data", None), "gateway", None
            )
            if (
                gw is not None
                and gw is not self
                and gw.is_secondary
                and gw.primary_gateway_mac == self.mac
            ):
                secondaries.append(gw)
        return secondaries

    def _prepare_secondary_startup_catchup(
        self, mgr: ActuatorLockManager
    ) -> list[asyncio.Task[None]]:
        """Schedule startup lock catch-up on secondaries that already began/finished discovery."""
        tasks: list[asyncio.Task[None]] = []
        for sec in self._loaded_secondaries():
            if sec._terminate_listener or not (
                sec._initial_discovery_done.is_set() or sec._startup_sweep_in_progress
            ):
                continue
            sec_whos, sec_unreg = sec._actuator_lock_reapply_scope()
            if sec_whos is not None and not sec_whos:
                continue
            pending_keys = [
                key
                for key in mgr.locked_keys(
                    whos=sec_whos, include_unregistered=sec_unreg
                )
                if key not in sec._startup_reapplied_keys
            ]
            if not pending_keys:
                continue
            sec._deferred_startup_lock_keys.update(pending_keys)
            if sec.is_connected:
                task = sec._launch_lock_resync_task(startup=True, catchup_only=True)
                tasks.append(task)
        return tasks

    async def _await_secondary_startup_lock_catchup(
        self, mgr: ActuatorLockManager
    ) -> None:
        """Await startup lock catch-up tasks on already-discovered shared-bus secondaries."""
        self._prepare_secondary_startup_catchup(mgr)
        while not self._terminate_listener and self.is_connected:
            active_tasks = [
                sec._lock_resync_task
                for sec in self._loaded_secondaries()
                if not sec._terminate_listener
                and sec.is_connected
                and sec._lock_resync_task is not None
                and not sec._lock_resync_task.done()
            ]
            if not active_tasks:
                return
            self._startup_catchup_abort.clear()
            abort_task = asyncio.create_task(self._startup_catchup_abort.wait())
            try:
                await asyncio.wait(
                    [*active_tasks, abort_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not abort_task.done():
                    abort_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await abort_task

    @callback
    def _schedule_secondary_startup_lock_catchup(self) -> None:
        """Schedule startup lock catch-up on secondaries after primary discovery finished."""
        if not self.is_primary or not self._reapply_actuator_locks_enabled():
            return
        mgr = actuator_locks_of(self)
        if mgr is not None:
            self._prepare_secondary_startup_catchup(mgr)

    def _reapply_actuator_locks_enabled(self) -> bool:
        """Return True when active WHO=14 actuator locks should be re-applied on reconnect."""
        if self.is_follower:
            primary = self._get_primary_gateway()
            if primary is not None:
                return primary._reapply_actuator_locks_enabled()
            primary_entry = (
                entry_for_mac(self.hass, self.primary_gateway_mac)
                if getattr(self, "hass", None) and self.primary_gateway_mac
                else None
            )
            if primary_entry is not None:
                return bool(primary_entry.options.get(CONF_REAPPLY_ACTUATOR_LOCKS, False))
            return False
        opts = getattr(getattr(self, "config_entry", None), "options", None)
        if isinstance(opts, Mapping) and CONF_REAPPLY_ACTUATOR_LOCKS in opts:
            return bool(opts[CONF_REAPPLY_ACTUATOR_LOCKS])
        return bool(getattr(self, "reapply_actuator_locks", False))

    def _secondary_handles_who14_for(
        self,
        who: int,
        *,
        connected_only: bool = False,
    ) -> bool:
        """Return True if a WHO 14-capable secondary owns ``who`` on this primary's bus."""
        if who not in self.delegated_away_whos:
            return False
        sec = self._get_secondary_for_who(who)
        if sec is None or (connected_only and not sec.is_connected):
            return False
        return peer_handles_who_tx(sec, who) and peer_handles_who_tx(sec, 14)

    def _actuator_lock_reapply_scope(self) -> tuple[frozenset[int] | None, bool]:
        """Return ``(whos, include_unregistered)`` for outbound ``*14*0*WHERE##`` lock re-apply."""
        if not self._own_supports_who14_commands:
            return frozenset(), False
        if self.is_standby:
            primary = self._get_primary_gateway()
            if (
                primary is None
                or primary.is_connected
                or primary._get_standby_gateway() is not self
                or primary._who14_secondary(connected_only=True) is not None
            ):
                return frozenset(), False
            candidates = {
                w
                for w in (1, 2)
                if not primary._secondary_handles_who14_for(w, connected_only=True)
            }
            include_unregistered = True
        elif self.is_secondary:
            primary = self._get_primary_gateway()
            owns_who14 = 14 in self.delegated_whos or (
                primary is not None and primary._who14_secondary() is self
            )
            if owns_who14:
                candidates = {
                    w
                    for w in (1, 2)
                    if w in self.delegated_whos
                    or primary is None
                    or not primary._secondary_handles_who14_for(w)
                }
                include_unregistered = True
            else:
                candidates = {w for w in self.delegated_whos if w in (1, 2)}
                include_unregistered = primary is None
        else:
            if self._who14_secondary() is not None:
                return frozenset(), False
            candidates = {
                w for w in (1, 2) if not self._secondary_handles_who14_for(w)
            }
            include_unregistered = True
        active = frozenset(w for w in candidates if self._profile_supports_who_tx(w))
        if not active:
            return frozenset(), False
        return (None if active == frozenset({1, 2}) else active), include_unregistered

    def _actuator_lock_resync_whos(self) -> frozenset[int] | None:
        """Return WHOs this gateway should re-apply WHO=14 locks for, None for all, or empty for none."""
        whos, _ = self._actuator_lock_reapply_scope()
        return whos

    def _can_poll_dim10_locks(self) -> bool:
        """Return True if this gateway owns WHO=2 and supports ``*#2*WHERE*10##`` status polls."""
        if (
            self._model_key not in WHO2_DIM10_REQUEST_SUPPORTED
            or not self._profile_supports_who_tx(2)
        ):
            return False
        if self.is_standby:
            primary = self._get_primary_gateway()
            if (
                primary is None
                or primary.is_connected
                or primary._get_standby_gateway() is not self
            ):
                return False
            return not primary._secondary_handles_who2_tx(connected_only=True)
        if self.is_secondary:
            return 2 in self.delegated_whos
        return not self._secondary_handles_who2_tx(connected_only=False)

    def _secondary_handles_who2_tx(self, *, connected_only: bool) -> bool:
        """Return True if a WHO 2-capable secondary handles WHO 2 TX on this primary."""
        if 2 not in self.delegated_away_whos:
            return False
        sec = self._get_secondary_for_who(2)
        if sec is None or (connected_only and not sec.is_connected):
            return False
        return peer_handles_who_tx(sec, 2)

    def _launch_lock_resync_task(
        self,
        *,
        startup: bool,
        catchup_only: bool = False,
    ) -> asyncio.Task[None]:
        """Cancel any active lock-resync task and launch a replacement preserving full scope."""
        prev = getattr(self, "_lock_resync_task", None)
        if prev is not None and not prev.done():
            if self._lock_resync_startup is False:
                startup = False
            if self._lock_resync_catchup_only is False:
                catchup_only = False
            prev.cancel()
        self._lock_resync_startup = startup
        self._lock_resync_catchup_only = catchup_only
        task = self.hass.async_create_task(
            self.async_resync_actuator_locks(startup=startup, catchup_only=catchup_only)
        )
        self._lock_resync_task = task

        def _clear_mode(finished: asyncio.Task[None]) -> None:
            if self._lock_resync_task is finished:
                self._lock_resync_startup = None
                self._lock_resync_catchup_only = None

        task.add_done_callback(_clear_mode)
        return task

    @callback
    def _schedule_actuator_lock_resync(self, *, startup: bool = False) -> None:
        """Schedule post-reconnect WHO=14 lock re-apply and Dimension 10 lock re-read."""
        if (
            self._terminate_listener
            or not self.is_connected
            or getattr(self, "is_zigbee_address_family", False) is True
        ):
            return
        mgr = actuator_locks_of(self)
        if mgr is None:
            return
        _, include_unregistered = self._actuator_lock_reapply_scope()
        whos = self._actuator_lock_resync_whos()
        can_reapply = whos is None or bool(whos)
        has_reapply = (
            can_reapply
            and self._reapply_actuator_locks_enabled()
            and (
                bool(mgr.locked_keys(whos=whos, include_unregistered=include_unregistered))
                or bool(self._deferred_startup_lock_keys)
            )
        )
        has_dim10 = (
            not startup
            and self._can_poll_dim10_locks()
            and bool(mgr.dim10_lock_poll_targets())
        )
        if not has_reapply and not has_dim10:
            return
        self._launch_lock_resync_task(startup=startup)

    def _can_resync_actuator_locks(self) -> bool:
        """Return True while the gateway listener is still active and connected."""
        return (
            not self._terminate_listener
            and self.is_connected
            and getattr(self, "is_zigbee_address_family", False) is not True
        )

    async def _await_resync_write(self, written: Any, message: OWNCommand) -> None:
        """Wait for a resync frame to finish on the wire, withdrawing it if cancelled."""
        try:
            await self._wait_for_write(written, message)
        except asyncio.CancelledError:
            if isinstance(written, asyncio.Future) and not written.done():
                written.cancel()
            raise

    async def async_resync_actuator_locks(
        self,
        *,
        startup: bool = False,
        catchup_only: bool = False,
    ) -> None:
        """Reconcile tracked WHO=14 locks after reconnect (or startup when re-apply is enabled).

        OpenWebNet gateways reject ``*#14*<WHERE>##`` status requests with ``*#*0##`` NACK
        (or stall ~8 s without replying on ``MH202``), so standard actuators cannot be queried
        for lock state. On reconnect we therefore:
        1. Re-apply ``*14*0*<WHERE>##`` for every tracked locked actuator when the opt-in
           ``reapply_actuator_locks`` gateway option is enabled and this gateway supports
           outbound WHO 14 TX (idempotent if still locked, restores volatile actuator RAM locks
           wiped by an SCS bus power loss).
        2. Re-read ``*#2*<WHERE>*10##`` for locked Dimension 10 covers (``F401`` / ``K4672M2S``)
           on gateways that support WHO 2 Dimension 10 so ``SHUTTER_INFO`` (``12/13`` vs ``0/15``)
           and position immediately reflect hardware.
        """
        if not self._can_resync_actuator_locks():
            return
        mgr = actuator_locks_of(self)
        if mgr is None:
            return
        _, include_unregistered = self._actuator_lock_reapply_scope()
        whos = self._actuator_lock_resync_whos()
        if (whos is None or bool(whos)) and self._reapply_actuator_locks_enabled():
            keys_to_reapply = list(
                mgr.locked_keys(whos=whos, include_unregistered=include_unregistered)
            )
            if self._deferred_startup_lock_keys:
                keys_to_reapply = sorted(
                    {*keys_to_reapply, *self._deferred_startup_lock_keys},
                    key=lambda item: (item[1] or "", item[0]),
                )
            for where, iface in keys_to_reapply:
                key = (where, iface)
                if catchup_only and key in self._startup_reapplied_keys:
                    self._deferred_startup_lock_keys.discard(key)
                    continue
                if key not in self._deferred_startup_lock_keys and mgr.is_locked(where, iface) is not True:
                    continue
                full_where = f"{where}#4#{iface}" if iface is not None else where
                cmd = OWNCommand.parse(f"*14*0*{full_where}##")
                if cmd is None:
                    self._deferred_startup_lock_keys.discard(key)
                    continue
                LOGGER.debug(
                    "%s Re-applying WHO=14 actuator lock to %s (%s).",
                    self.log_id,
                    full_where,
                    "startup" if startup else "reconnect",
                )
                delivered_ok = False
                try:
                    written: Any = await self.send(cmd)
                    await self._await_resync_write(written, cmd)
                    delivered_ok = not isinstance(written, asyncio.Future) or (
                        written.done()
                        and not written.cancelled()
                        and written.exception() is None
                    )
                except Exception as err:
                    LOGGER.debug(
                        "%s Failed to re-apply WHO=14 lock to %s: %s",
                        self.log_id,
                        full_where,
                        err,
                    )
                if not self._can_resync_actuator_locks():
                    return
                if delivered_ok:
                    self._startup_reapplied_keys.add(key)
                    self._deferred_startup_lock_keys.discard(key)
        if not startup and self._can_poll_dim10_locks():
            for where, iface in mgr.dim10_lock_poll_targets():
                if not self._can_resync_actuator_locks():
                    return
                if mgr.is_locked(where, iface) is not True:
                    continue
                full_where = f"{where}#4#{iface}" if iface is not None else where
                req = OWNCommand.parse(f"*#2*{full_where}*10##")
                if req is None:
                    continue
                LOGGER.debug(
                    "%s Re-reading WHO=2 Dimension 10 lock/position for %s after reconnect.",
                    self.log_id,
                    full_where,
                )
                try:
                    written = await self.send_status_request(req)
                    await self._await_resync_write(written, req)
                except Exception as err:
                    LOGGER.debug(
                        "%s Failed to re-read Dimension 10 for %s: %s",
                        self.log_id,
                        full_where,
                        err,
                    )

    async def wait_for_initial_discovery(self, timeout: float | None = None) -> None:
        """Wait until startup initial discovery and any active paced sweep finish."""
        if self._initial_discovery_done.is_set() and self._sweep_idle.is_set():
            return
        if timeout is None:
            timeout = len(DISCOVERY_REQUESTS) * (PACED_WRITE_TIMEOUT + BUS_QUIET_CAP)
        try:
            async with asyncio.timeout(timeout):
                if not self._initial_discovery_done.is_set():
                    await self._initial_discovery_done.wait()
                # An explicit area sweep can start after send_paced sets the
                # event but before this waiter resumes.
                while not self._sweep_idle.is_set():
                    await self._sweep_idle.wait()
        except TimeoutError:
            LOGGER.debug("%s Timed out waiting for initial discovery", self.log_id)

    async def wait_for_actuator_sweep(self, timeout: float | None = None) -> None:
        """Wait until critical initial discovery AND any deferred startup actuator sweep finish."""
        if timeout is None:
            # Both deferred reads can incur a full write and recovery drain.
            timeout = (len(DISCOVERY_REQUESTS) + 2) * (PACED_WRITE_TIMEOUT + BUS_QUIET_CAP)
            timeout += 2 * WHO4_RECOVERY_QUIET_WINDOWS * BUS_QUIET_CAP
        try:
            async with asyncio.timeout(timeout):
                await self.wait_for_initial_discovery()
                # A restart may clear the event again before a woken waiter runs.
                while not self._actuator_sweep_done.is_set():
                    await self._actuator_sweep_done.wait()
        except TimeoutError:
            LOGGER.debug("%s Timed out waiting for startup actuator sweep", self.log_id)

    async def close_listener(self) -> bool:
        """Close event listener and cancel pending actions."""
        LOGGER.info("%s Closing event listener", self.log_id)
        if self._unavailable_timer is not None:
            self._unavailable_timer()
        self._clear_cancel_listener_handle()
        self._resync_manager.cancel_all()
        self._echo_watchdog.cancel_all()
        if (tracker := light_hold_tracker_of(self)) is not None:
            tracker.cancel_all()
        if isinstance(self._actuator_locks, ActuatorLockManager):
            self._actuator_locks.evacuate_secondary_entities()
            self._actuator_locks.clear()
        if self._zone_request_task is not None:
            self._zone_request_task.cancel()
            self._zone_request_task = None
        if self._central_status_task is not None:
            self._central_status_task.cancel()
            self._who4_target()._finish_central_discovery(self._central_status_task)
            self._central_status_task = None
        pending_actuators = self._deferred_actuator_sweep_task
        self._cancel_deferred_actuator_sweep()
        self._cancel_who1_area_followup()
        lock_resync_task = getattr(self, "_lock_resync_task", None)
        if lock_resync_task is not None:
            lock_resync_task.cancel()
            self._lock_resync_task = None
        self._lock_resync_startup = None
        self._lock_resync_catchup_only = None
        self._deferred_startup_lock_keys.clear()
        self._startup_reapplied_keys.clear()
        self._awaiting_startup_event_session = False
        self._startup_reapply_in_progress = False
        self._startup_sweep_in_progress = False
        self._startup_sweep_disconnected = False
        self._failover_locks_resynced = False
        self._reset_who4_session()
        self._zone_requests.clear()
        self._zone_requests_again.clear()
        for guard in self._zone_guards.values():
            guard.finish(False)
        self._zone_guards.clear()
        self._zone_bootstrap_idle.set()
        self._zone_batch_done.set()
        self._unavailable_timer = None
        self.is_connected = False
        self._startup_catchup_abort.set()
        was_available = self._available
        self._available = False
        if was_available:
            self._notify_connection_state()
        self._clear_failover()
        self._active_sweeps = 0
        self._sweep_epoch += 1
        self._sweep_idle.set()
        self._central_discovery_done.set()
        self._actuator_sweep_done.set()
        self._initial_discovery_done.set()
        if self.is_standby:
            primary = self._get_primary_gateway()
            if primary is not None and not primary._available:
                primary._evaluate_failover()
                async_dispatcher_send(self.hass, primary.availability_signal)
        elif self.is_secondary and (
            self.delegated_whos
            or getattr(self, "_own_supports_who14_commands", True) is True
        ):
            primary = self._get_primary_gateway()
            if primary is not None:
                async_dispatcher_send(self.hass, primary.availability_signal)

        if self.zigbee_inventory is not None:
            self.zigbee_inventory.cancel()
        self._event_runner.close()
        self._command_pool.close()
        if pending_actuators is not None:
            await asyncio.wait({pending_actuators})
        if (recorder := trace_recorder_of(self)) is not None:
            await recorder.async_suspend()
        if self.serial_runtime is not None:
            await self.serial_runtime.shutdown()
        return True

    def async_queue_calibration(
        self,
        message: OWNCommand,
        guard: Callable[[], bool],
        command_lock: asyncio.Lock,
    ) -> asyncio.Future[float]:
        """Queue a calibration command with a guard checked at write time."""
        delegated = self._delegated_target(message)
        if delegated is not None:
            setattr(message, "_myhome_handed_to", delegated)
            return delegated.async_queue_calibration(message, guard, command_lock)
        standby = self._failover_target(message)
        if standby is not None:
            setattr(message, "_myhome_handed_to", standby)
            return standby.async_queue_calibration(message, guard, command_lock)
        written: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        self.send_buffer.put_nowait(
            {
                "message": message,
                "is_status_request": False,
                "guard": guard,
                "command_lock": command_lock,
                "written": written,
            }
        )
        return written

    async def send(
        self, message: OWNCommand, *, is_cancel: bool = False, guard: Callable[[], bool] | None = None
    ) -> asyncio.Future[float]:
        """Queue a command with an optional last-moment check on the writing gateway."""
        options: dict[str, Any] = {}
        if guard is not None:
            options = {"is_cancel": is_cancel, "guard": guard}
        elif is_cancel:
            options = {"is_cancel": True}
        target = self._delegated_target(message)
        if target is None:
            target = self._failover_target(message)
        if target is not None:
            # Read by command_in_flight even if the routing options subsequently change.
            setattr(message, "_myhome_handed_to", target)
            return await target.send(message, **options)
        tracker = light_hold_tracker_of(self)
        tx_guard = tracker.arm_outbound_command(message) if tracker is not None else []
        queued = False
        try:
            written = await self._command_pool.send(message, **options)
            queued = True
        finally:
            if not queued and tracker is not None and tx_guard:
                tracker.disarm_outbound_guard(tx_guard)
        if tracker is not None and tx_guard:
            tracker.attach_outbound_future(tx_guard, written)
        return written

    async def send_fade_step(self, message: OWNCommand) -> asyncio.Future[float]:
        """Queue an intermediate software fade step; superseded by newer steps or commands."""
        delegated = self._delegated_target(message)
        if delegated is not None:
            return await delegated.send_fade_step(message)
        standby = self._failover_target(message)
        if standby is not None:
            return await standby.send_fade_step(message)
        return await self._command_pool.send_fade_step(message)

    async def send_status_request(self, message: OWNCommand) -> asyncio.Future[float]:
        """Queue a status request; the returned future resolves to the monotonic write time."""
        if getattr(message, "who", None) == 4:
            target = self._who4_target()
            current = asyncio.current_task()
            if (
                target._who4_wire_owner is not current
                and target.sending_workers
                and current not in target.sending_workers
            ):
                # Direct actuator sensor and switch updates have no outer paced caller.
                async with who4_read_turn(self):
                    written = await self._send_status_request(message)
                    await self.pace_startup_status_write(written, message)
                    return written
        written = await self._send_status_request(message)
        if getattr(message, "who", None) == 2:
            for listener in tuple(self.automation_status_listeners):
                listener(message)
        return written

    async def _send_status_request(self, message: OWNCommand) -> asyncio.Future[float]:
        delegated = self._delegated_target(message)
        if delegated is not None:
            return await delegated.send_status_request(message)
        standby = self._failover_target(message)
        if standby is not None:
            return await standby.send_status_request(message)
        return await self._command_pool.send_status_request(message)

    def command_in_flight(self, message: Any) -> bool:
        """Whether ``message`` is being written right now (it may be on the wire).

        By this gateway's command pool, or by the pool of the gateway ``send`` handed it to (the
        secondary of a delegated WHO, the warm standby). Both are looked at whatever is connected
        now: the command was routed when it was sent, and the same object is in no other pool.
        """
        pools = [getattr(self, "_command_pool", None)]
        # The gateway ``send`` handed it to, whatever the options say by now.
        pools.append(getattr(getattr(message, "_myhome_handed_to", None), "_command_pool", None))
        who = getattr(message, "who", getattr(message, "_who", None))
        if who is not None and who not in (13, 1013):
            if who in self.delegated_away_whos:
                pools.append(getattr(self._get_secondary_for_who(who), "_command_pool", None))
            pools.append(getattr(self._get_standby_gateway(), "_command_pool", None))
        return any(sent is message for pool in pools for sent in getattr(pool, "_in_flight_messages", ()))

    def claim_in_flight_dimension_where(
        self,
        who: int,
        dimension: int,
        *,
        interface: Any = _UNSET_INTERFACE,
        request_frame: str | None = None,
    ) -> str | None:
        """Claim the sole point-to-point WHERE with an in-flight dimension request (#777, #1096, #1158)."""
        pool = self._command_pool
        if who not in (13, 1013) and who in self.delegated_away_whos:
            sec = self._get_secondary_for_who(who)
            if sec is not None and sec.is_connected and peer_handles_who_tx(sec, int(who)):
                pool = sec._command_pool
        elif who not in (13, 1013) and not self.is_connected:
            standby = self._get_standby_gateway()
            tx_check = defined_callable(
                standby, "_profile_supports_who_tx", "_profile_supports_who"
            )
            if standby is not None and standby.is_connected and (tx_check is None or tx_check(int(who))):
                pool = standby._command_pool
        if request_frame is None:
            if interface is _UNSET_INTERFACE:
                return pool.claim_in_flight_dimension_where(who, dimension)
            return pool.claim_in_flight_dimension_where(who, dimension, interface=interface)
        if interface is _UNSET_INTERFACE:
            return pool.claim_in_flight_dimension_where(
                who, dimension, request_frame=request_frame
            )
        return pool.claim_in_flight_dimension_where(
            who, dimension, interface=interface, request_frame=request_frame
        )

    def _known_light_areas(self) -> list[str]:
        """Return list of known light areas."""
        return self._resync_manager.known_light_areas()

    def _schedule_resync(self, message: Any) -> None:
        """Schedule a debounced resync."""
        self._resync_manager.schedule_resync(message)

    async def _resync_broadcast(self, where: str) -> None:
        """Execute a resync broadcast."""
        await self._resync_manager.execute_resync(where)

    _execute_resync = _resync_broadcast
