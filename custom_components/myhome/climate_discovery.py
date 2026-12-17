"""Which heating zones (WHO 4) a gateway has, and when a zone entity is created.

One place for what used to be spread over the platform's setup:

1. Zones come from the entity registry, from ``myhome.yaml`` and from frames on the bus
   (the platform's ``PlatformDiscovery``, with the rules of ``ZoneDiscovery``). A zone is WHERE 1-99, the central unit ``#0`` / ``#0#1``; WHERE >= 100
   is a temperature probe, which belongs to the sensor platform. Heating frames often carry
   the zone they concern in a parameter rather than in WHERE (``*4*4001#5*0#3##``), so the
   address of a frame is derived here (``_zone_address``, ``_zone_route_keys``).
2. Not every frame of a zone address proves a thermostat (#785): the state of a plain valve,
   a typeless frame or a virtual probe's temperature may belong to an address that has only
   actuators. Such a frame is held (``ZoneDiscovery._held``) and handed to the zone once a
   frame of a thermostat creates it.
3. At start the gateway's sweep asks what its firmware forwards (``gateway._discovery_frames``:
   the general request, or every actuator's state and the central unit's status). A zone
   known only from held actuator frames is then asked for its temperature, which only a
   thermostat answers (``ZoneDiscovery._ask_actuator_only_zones``).

Who runs a zone found this way (the central unit, or nobody: a standalone thermostat) is the
entity's business: ``MyHOMEClimate._standalone``.
"""

import asyncio
import inspect
import re
import time
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

from homeassistant.components.climate.const import HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.restore_state import DATA_RESTORE_STATE
from OWNd.message import MESSAGE_TYPE_ACTION, OWNHeatingEvent

from .const import (
    BUS_ROUTING,
    CONF_BUS_INTERFACE,
    CONF_CENTRAL,
    CONF_DEVICE_MODEL,
    CONF_MANUFACTURER,
    CONF_STANDALONE,
    CONF_STANDALONE_ZONES,
    CONF_WHERE,
    CONF_WHO,
    CONF_ZONE,
    DOMAIN,
    LOGGER,
)
from .discovery import (
    Address,
    DeviceContext,
    config_for,
    default_known_keys,
    is_broadcast_where,
    parse_unique_id,
    prune_entity,
)
from .expose import is_exposed_on_bus
from .gateway import who4_session, who4_stopped
from .gateway_events import ambiguous_central_report
from .migrate import can_remove_entry_device
from .myhome_device import MyHOMEEntity
from .topology import defined_callable
from .where_grammar import (
    canonical_central_zone,
    canonical_thermo_zone,
    controlled_zone_address,
    controlled_zone_parts,
    four_zone_central_where,
    four_zone_central_zone,
    is_central_thermo_where,
    is_central_unit_actuator_status,
    is_four_zone_central_where,
    is_probe,
    is_pump,
    is_split_unit,
    parse_thermo_actuator_where,
    thermo_dim19_status,
    thermo_dim20_status,
    thermo_event_actuator,
    thermo_event_interface,
    validate_standalone_zones,
    zone_number,
)

# Matches OWNd P2's MESSAGE_TYPE_PUMP_CALL and MESSAGE_TYPE_LOCAL_OFFSET_RELEASE
# while staying compatible with OWNd 2.0.2.
_MESSAGE_TYPE_PUMP_CALL = "pump_call"
_MESSAGE_TYPE_LOCAL_OFFSET_RELEASE = "local_offset_release"


def is_local_offset_release(message: Any) -> bool:
    """Return True for unparameterized WHO=4 WHAT 40 (*4*40*Z##) on both OWNd 2.0.2 and OWNd#190."""
    if getattr(message, "message_type", None) == _MESSAGE_TYPE_LOCAL_OFFSET_RELEASE:
        return True
    if getattr(message, "dimension", None) is not None:
        return False
    what_param = getattr(message, "what_param", None) or getattr(message, "_what_param", None)
    if what_param:
        return False
    what = getattr(message, "what", None) or getattr(message, "_what", None)
    return str(what) == "40"


def is_pump_call(message: Any) -> bool:
    """Return True for WHO=4 WHAT 4001/4002 pump calls on both OWNd 2.0.2 and OWNd#190."""
    if getattr(message, "message_type", None) == _MESSAGE_TYPE_PUMP_CALL:
        return True
    if getattr(message, "dimension", None) is not None:
        return False
    what = getattr(message, "what", None) or getattr(message, "_what", None)
    return str(what) in ("4001", "4002")

# How many zones in a row may leave their temperature read unanswered before the zones known
# only from their actuators are left to report by themselves (``_ask_actuator_only_zones``):
# an unanswered read holds a command session for 2.1 s on an F461 and about 9 s on an F455.
ACTUATOR_ONLY_ZONE_MISSES = 2
# Suppress identical raw repeats from gateways like MyHomeServer1 within this window unless
# an active confirmation read is currently in flight for that zone (#966).
CANDIDATE_ECHO_WINDOW = 5.0
# Let a cold-start actuator burst reveal its integrated master before adding zone N.
MASTER_DISCOVERY_GRACE = 0.35
# Maximum lifetime of an unconfirmed candidate zone before its held frame expires (#966).
CANDIDATE_MAX_AGE = 3600.0
# The states of a climate entity that only a thermostat's own frames produce.
# The unique id 2.0.0 gave a central unit configured as ``zone: "0"`` with ``central: true``:
# ``<mac>-4-#0#0``, behind an interface ``<mac>-4-#0#0#4#II``.
# The device part of a central unit as 2.0.0 saved it: ``#0#`` in front of an address typed as
# ``0``, zero-padded ``01``..``09``, ``#1``..``#99``, or with the prefix already (``#0#0`` ->
# ``#0##0#0``, ``#0#1`` -> ``#0##0#1``, ``01`` -> ``#0#01``, ``#1`` -> ``#0##1``).
_SAVED_CENTRAL_DOUBLED = re.compile(
    r"(.+-4-)(?:"
    r"(#0#(?:#?0+|#0#\d{1,2}|0[1-9]|#0?[1-9]\d?))((?:#4#\d{1,2})?)"
    r"|(#0(?:#[1-9]\d?)?)(#4#\d)"
    r")"
)
# Climate entity saved under bare zone 0 (``zone: "0"`` without ``central: true``):
# ``<mac>-4-0`` / ``<mac>-4-0#4#II`` -> canonical ``<mac>-4-#0`` (#F-16(3)).
# ``00`` is broadcast WHERE and stays pruned by ``duplicate`` / ``is_broadcast_where``.
_SAVED_CENTRAL_ZERO = re.compile(r"#?0(?:#4#(?:0?[0-9]|1[0-5]))?")
_ACTUATOR_OUTPUT_SUFFIX_RE = re.compile(
    r"^4-([1-9][0-9]?)#[1-9](?:#4#(0?[0-9]|1[0-5]))?-output-level$",
    re.ASCII,
)

_REAL_HVAC_STATES = frozenset(
    {
        HVACMode.HEAT.value,
        HVACMode.COOL.value,
        HVACMode.HEAT_COOL.value,
        HVACMode.AUTO.value,
        HVACMode.DRY.value,
        HVACMode.FAN_ONLY.value,
    }
)
# A zone as the discovery keys it: its number and the F422 interface it is behind, if any.
ZonePair = tuple[str, str | None]


def _zone_config(configured: dict[str, Any], address: Address, key: str) -> dict[str, Any]:
    """The ``myhome.yaml`` entry of a zone under every spelling older versions accepted.

    A routed zone only matches interface-qualified spellings: zone 1 exists
    on every bus, so the bare ones name the local bus's zone (#408).
    """
    where = address.where
    zone = zone_number(where)
    if address.interface:
        routing = f"{BUS_ROUTING}{address.interface}"
        return _own_entry(
            address, config_for(configured, address, key, f"4-{zone}{routing}", f"4-{key}", f"#{zone}{routing}")
        )
    return _own_entry(
        address,
        config_for(
            configured, address, key, zone,
            f"4-{zone}", f"4-{where}", f"4-{key}", f"4-#{zone}", f"4-#{where}",
            f"#{zone}", f"#{where}", f"zone_{zone}", f"zone_{where}",
        ),
    )


def _own_entry(address: Address, cfg: dict[str, Any]) -> dict[str, Any]:
    """``cfg`` unless it is the entry of a 4-zone central unit and ``address`` is a plain zone.

    ``zone: "1"`` with ``central: true`` is filed under the keys of zone 1 as well, and zone 1
    found on the bus is a zone of its own (#994). The entry's address is read as
    ``Address.from_config`` reads it, so a 99-zone central unit behind an interface written in
    the zone (``#0#4#01``) is not taken for a 4-zone one.
    """
    raw_central = Address.from_config("", cfg).clean_where
    central = canonical_central_zone(raw_central) if bool(cfg.get(CONF_CENTRAL, False)) else raw_central
    if (cu := four_zone_central_zone(central)) is not None and four_zone_central_zone(address.clean_where) != cu:
        return {}
    return cfg


def _bus_zone(message: Any) -> int | None:
    """OWNd's zone of a frame, or ``None`` where the frame names no heating zone.

    Two different cases end in ``None``.

    Not a zone's frame, though OWNd decodes it correctly: a bare WHERE >= 100 is
    ``PZZ``, probe ``P`` (1-8) of zone ``ZZ`` (probe 105 -> sensor 1, zone 5).
    Read as the zone's it was delivered to that zone and, where the zone is not a
    heating zone (an external probe 105 beside zones 1-4), it discovered a
    phantom one (#549). Probes belong to the sensor platform.

    Misread by OWNd <= 2.0.0b8: on an unhashed WHERE ``0#<p>`` OWNd reports ``p`` as the zone, but ``p`` is
    never one: ``0#<n>`` is actuator ``n`` of zone 0, the pump the zones call
    with ``*4*4001#<zone>*0#<n>##`` (zones 1, 2, 3, 5 and 6 of one plant all
    call ``0#3``: #303, #333, #404), and ``0#4#<if>`` is WHERE=0 behind an
    F422 interface. Taken as zones, pump 2 switched zone 2 (#431) and the F422
    form became zone 4. ``#0#<n>`` (4-zone central unit) keeps OWNd's zone.

    Not a zone's frame either: an actuator status with WHERE ``#0`` (``*#4*#0*20*V##``, an
    F461's answer to the all-zone request ``*#4*#0*20##`` of 2.0.0, #944). OWNd reports zone 0 and
    actuator 1 for it. Taken as the central unit's, a fan coil value (``*#4*#0*20*5##``)
    discovered a central unit on a plant that has none, and on a plant that has one the
    frame became an actuator of the central unit.

    Nor ``3#Z#N`` under DIMENSION 22: split unit ``N`` of zone ``Z``
    (``where_grammar.is_split_unit``), which OWNd reports as zone 3.
    """
    if is_pump(message) or is_split_unit(message) or is_central_unit_actuator_status(message):
        return None
    if is_probe(str(getattr(message, "where", None))):
        return None  # probe P of zone ZZ (105 = probe 1 of zone 5), not the zone's own frame
    zone: int | None = getattr(message, "zone", None)
    return zone


def _two_digit_interface(interface: str | None) -> str | None:
    """The F422 interface as the bus and the configuration validator spell it (``01``)."""
    if interface is None:
        return None
    interface = str(interface)
    return interface.zfill(2) if interface.isdigit() else interface


def _calling_zones(message: Any) -> tuple[list[str], str | None]:
    """Zones a heating frame concerns, and the F422 interface it came through."""
    raw_where = getattr(message, "where", None)
    zone = _bus_zone(message)
    interface = thermo_event_interface(message)
    if is_split_unit(message):
        return [], interface  # a split unit's report is no zone's, and its WHERE ``3`` no zone 3
    # OWNHeatingEvent keeps WHAT only as ``_what``; it has no ``what`` property.
    what = getattr(message, "what", None) or getattr(message, "_what", None)
    what_param = getattr(message, "what_param", None) or getattr(message, "_what_param", None) or []

    zones: list[str] = []
    # WHERE ``<zone>#<n>`` names actuator <n> of the zone (``*#4*2#1*20*1##``
    # = zone 2, actuator 1 is on), never zone <n>: routing it there made zone 1
    # "heat" whenever any zone's actuator 1 opened (#333), and pump 2 (``0#2``)
    # switch zone 2 (#431).
    if zone is not None and zone > 0:
        zones.append(str(zone))
    if what in ("4001", "4002", 4001, 4002):
        if four_zone_central_where(message) is not None:
            return [], interface
        if not zones and len(what_param) == 1:
            param_str = str(what_param[0])
            if param_str.isascii() and param_str.isdigit() and len(param_str) <= 2:
                calling_zone = int(param_str)
                if 0 < calling_zone <= 99:
                    zones.append(str(calling_zone))
    clean_raw = str(raw_where).split("-")[-1] if raw_where is not None else ""
    if (
        not zones
        and raw_where
        and not is_broadcast_where(clean_raw)
        and clean_raw != ""
        and not is_probe(str(raw_where))
        and not is_central_unit_actuator_status(message)
    ):
        zones.append(str(raw_where))
    return zones, interface


def _zone_address(message: Any) -> Address | None:
    """The zone a frame discovers; ``None`` for broadcasts and probes.

    A non-dimension report of a 4-zone central unit (``*4*WHAT*#0#N##``) discovers the central
    unit, not zone N (#994). Dimension frames on ``#0#N`` (``*#4*#0#N*DIM*...##``) are never
    emitted by 4695 hardware (``plant-cu4695.tsv:19-21``) and discover neither ``#0#N`` nor Zone N.
    """
    zones, interface = _calling_zones(message)
    if not zones:
        return None
    if (central := four_zone_central_where(message)) is not None:
        return None if getattr(message, "dimension", None) is not None else Address(central, interface)
    return Address(zones[0], interface)


def _zone_route_keys(message: Any, address: Address | None) -> list[str]:
    """Every key a heating frame is delivered under: the zone, WHERE, and the calling zones.

    A frame that came through an interface is delivered under interface-qualified keys only
    (``4#4#01``): zone 4 exists on every bus, and the bare key is the local bus's zone (#408).
    Under both, the temperature, the mode and the valve status of the zone behind the
    interface were written into the local zone with the same number.
    """
    if address is not None and controlled_zone_parts(address.clean_where):
        return [address.clean_key]
    zones, interface = _calling_zones(message)
    zone = _bus_zone(message)
    keys: list[str] = []
    if zone is not None and zone != 0:
        keys.append(str(zone))
    elif zone == 0 and is_central_thermo_where(message):
        # OWNd's zone 0 is both ``#0``, the central unit, and ``0``, "General probes (all
        # probes)" (WHO 4 p. 6). Only the first is the central unit's frame: a general
        # ``*4*303*0##`` under the key ``#0`` switched the central unit's entity off.
        keys.append("#0")
    # WHERE "0" with a parameter is pump ``0#N``, not the general "0" (#431); an actuator
    # status with WHERE ``#0`` is not the central unit's (#944).
    if getattr(message, "where", None) and not is_probe(str(message.where)) and not (
        is_pump(message) or is_split_unit(message) or is_central_unit_actuator_status(message)
    ):
        # ``#0#N`` is a 4-zone central unit; OWNd reports its WHERE as ``#0``, the
        # 99-zone central unit's key, under which no ``#0#N`` entity listens.
        keys.append(four_zone_central_where(message) or str(message.where))
    keys.extend(zones)
    if interface:
        return list(dict.fromkeys(f"{key}{BUS_ROUTING}{interface}" for key in keys))
    return keys


def _zone_pair(address: Address) -> ZonePair | None:
    """The zone and interface of an address, ``None`` where it names no zone 1-99."""
    zone = canonical_thermo_zone(address.where)
    if zone is None:
        return None
    return (zone, _two_digit_interface(address.interface))


def _thermo_switch_zones(
    platforms: dict[str, Any], configured: dict[str, Any]
) -> tuple[set[ZonePair], set[ZonePair]]:
    """The zones a WHO 4 thermo switch is configured on, with no climate entry of their own (#785).

    First the zones switched as a whole (``Z``): no climate entity is created for them.
    Then the zones with a switch on one actuator (``Z#N``): a climate entity only once a
    thermostat shows itself.
    """
    whole: set[ZonePair] = set()
    actuators: set[ZonePair] = set()
    for sw_cfg in platforms.get("switch", {}).values():
        if not isinstance(sw_cfg, dict) or str(sw_cfg.get(CONF_WHO)) != "4":
            continue
        try:
            _nw, sw_zone, sw_act, sw_if = parse_thermo_actuator_where(
                sw_cfg.get(CONF_WHERE), sw_cfg.get(CONF_BUS_INTERFACE)
            )
        except ValueError:
            continue
        if sw_zone == "0":
            continue
        zone_addr = Address(sw_zone, sw_if)
        zpad_addr = Address(f"0{sw_zone}", sw_if) if len(sw_zone) == 1 else None
        has_explicit_climate = bool(
            _zone_config(configured, zone_addr, zone_addr.key)
            or (zpad_addr is not None and _zone_config(configured, zpad_addr, zpad_addr.key))
        )
        if not has_explicit_climate:
            (whole if sw_act is None else actuators).add((sw_zone, sw_if))
    return whole, actuators


def _thermo_hold_slot(message: Any) -> str:
    """Held-frame slot key for an unconfirmed candidate zone.

    Uses ``dimension`` and ``message_type`` rather than reading ``message.where``
    (enforced by ``test_where_usage_guard.py``), and never uses ``act:`` so
    ``_read_actuator_only_zones`` never treats a candidate frame as a plain valve.
    """
    dim = getattr(message, "dimension", None)
    if dim == 20:
        return f"fancoil:{thermo_event_actuator(message)}"
    if dim is not None:
        return f"dim:{dim}"
    msg_type = getattr(message, "message_type", None)
    if msg_type:
        return f"type:{msg_type}"
    return f"raw:{message}"


def _entity_live_and_restored_states(hass: HomeAssistant, entity_id: str) -> tuple[Any, Any]:
    """Return ``(live_state, restored_state)`` for ``entity_id`` across HA 2026.10 and 2026.11+."""
    states_obj = getattr(hass, "states", None)
    live = states_obj.get(entity_id) if states_obj is not None else None
    hass_data = getattr(hass, "data", None)
    restore_obj = hass_data.get(DATA_RESTORE_STATE) if isinstance(hass_data, dict) else None
    # HA 2026.11+ (core#183906) indexes stored states by entity registry ID and
    # exposes async_get_stored_state(entity_id); HA <= 2026.10 stores a dict on
    # RestoreStateData.last_states keyed by entity_id.
    get_stored = getattr(restore_obj, "async_get_stored_state", None)
    if callable(get_stored):
        stored = get_stored(entity_id)
    else:
        last_states = getattr(restore_obj, "last_states", None)
        stored = last_states.get(entity_id) if isinstance(last_states, dict) else None
    restored = getattr(stored, "state", None)
    return live, restored


def has_thermostat_state(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether Home Assistant holds a state of ``entity_id`` that only a thermostat produces."""
    # MyHOMEClimate.async_restore_last_state coerces STATE_UNKNOWN /
    # STATE_UNAVAILABLE into HVACMode.OFF ("off"), which HA then persists in
    # .storage/core.restore_state across restarts (#263). Bare state == "off"
    # without thermostat telemetry is therefore not evidence of a physical
    # thermostat (#785).
    for st in _entity_live_and_restored_states(hass, entity_id):
        if st is None:
            continue
        attrs = getattr(st, "attributes", None) or {}
        if (
            attrs.get("current_temperature") is not None
            or attrs.get("temperature") is not None
            or attrs.get("current_humidity") is not None
            or attrs.get("season") is not None
            or attrs.get("program") is not None
            or attrs.get("holiday_days") is not None
            or attrs.get("scenario") is not None
            or attrs.get("knob_pos") not in (None, "UNKNOWN")
            or attrs.get("fan_coil_cooling") is True
            or attrs.get("fan_coil_heating") is True
            or getattr(st, "state", None) in _REAL_HVAC_STATES
        ):
            return True
    return False


def has_humidity_state(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether ``entity_id`` holds a live or restored ``current_humidity`` attribute."""
    for st in _entity_live_and_restored_states(hass, entity_id):
        if st is None:
            continue
        attrs = getattr(st, "attributes", None) or {}
        if attrs.get("current_humidity") is not None:
            return True
    return False


class ZoneDiscovery:
    """The heating zones of one gateway: what creates a zone entity, and the reads at start.

    The platform hands ``build``, ``accept``, ``duplicate`` and ``known_keys`` to its
    ``PlatformDiscovery`` and calls ``start_reads`` once that runs. ``build_zone(ctx, cfg)``
    makes the entity for a discovery context and its ``myhome.yaml`` entry; the platform
    supplies it, so this module does not know the entity class.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        runtime: Any,
        build_zone: Callable[[DeviceContext, dict[str, Any]], MyHOMEEntity],
    ) -> None:
        self._hass = hass
        self._config_entry = config_entry
        self._runtime = runtime
        self._gateway = runtime.gateway
        self._runtime_mac = str(getattr(runtime, "mac", self._gateway.mac))
        self._configured: dict[str, Any] = runtime.platforms.get(Platform.CLIMATE, {})
        self._standalone_zones = frozenset(
            validate_standalone_zones((getattr(config_entry, "options", None) or {}).get(CONF_STANDALONE_ZONES))[0]
        )
        self._build_zone = build_zone
        self._switch_zones, self._switch_actuator_zones = _thermo_switch_zones(runtime.platforms, self._configured)
        # Frames of a zone that is not created yet, by slot (``dim0``, ``dim19``, ``dim19_off``,
        # ``act:<N>``, ``fancoil:<N>``, ``dim:<D>``, ``type:<T>``, ``raw:<S>``): the newest frame
        # of a slot replaces the older one.
        self._held: dict[ZonePair, dict[str, OWNHeatingEvent]] = {}
        # First-seen candidate zones (1..99, unconfigured) awaiting a second frame or active
        # temperature confirmation (#966): ``pair -> (first_seen_monotonic, first_raw)``.
        self._candidates: dict[ZonePair, tuple[float, str]] = {}
        self._confirming_pair: ZonePair | None = None
        self._candidate_task: asyncio.Future[Any] | None = None
        # Candidates whose confirmation read nothing answered (a NACK, or an ACK without a frame of
        # the zone): not read again; they wait for a second frame or CANDIDATE_MAX_AGE.
        self._candidates_unanswered: set[ZonePair] = set()

        # Compound YAML/registry identities stay distinct from both Z and C. A
        # bare telemetry frame can be assigned only when there is a single owner.
        self._compound: dict[ZonePair, dict[str, Address]] = {}
        self._plain: set[ZonePair] = set()
        self.replay: Callable[[Any], None] | None = None
        self._deferred: dict[ZonePair, asyncio.Task[None]] = {}

    def _cancel_deferred(self) -> None:
        """Withdraw outstanding discovery callbacks on unload."""
        for task in self._deferred.values():
            task.cancel()

    def address(self, message: Any) -> Address | None:
        """Route #Z#C to its exact configured identity, or learn it on plain Z."""
        if ambiguous_central_report(self._gateway, message):
            return None
        address = _zone_address(message)
        if address is None or (pair := _zone_pair(address)) not in self._compound:
            return address
        choices = self._compound[pair]
        if (compound := controlled_zone_address(message)) is not None:
            return choices.get(compound, address)
        if pair not in self._plain and len(choices) == 1:
            return next(iter(choices.values()))
        return address

    async def _release_zone(self, pair: ZonePair, slot: str) -> None:
        """Replay the latest confirmation once, unless #0#N already consumed it."""
        try:
            await asyncio.sleep(MASTER_DISCOVERY_GRACE)
            if (
                self.replay is not None
                and (message := self._held.get(pair, {}).pop(slot, None)) is not None
            ):
                self.replay(message)
        finally:
            # Registry removal can start a new grace period before cancellation runs.
            if self._deferred.get(pair) is asyncio.current_task():
                del self._deferred[pair]

    def start_reads(self) -> None:
        """Ask the zones known only from their actuators, once the start-up sweep is over.

        Which gateways are asked is decided when the sweep is over (``_ask_actuator_only_zones``),
        as the sweep's own frames are: the model may be corrected in band after the entities
        were set up.
        """
        self._config_entry.async_on_unload(self._cancel_deferred)
        if inspect.iscoroutinefunction(getattr(self._gateway, "read_zone_temperature", None)):
            self._schedule_reads(candidates=False)

    def _schedule_reads(self, *, candidates: bool) -> None:
        """Reserve the serving target before scheduling, even before the startup barrier opens."""
        target, _ = who4_session(self._gateway)
        reserve = defined_callable(target, "reserve_who4_discovery")
        release = reserve() if reserve else lambda: None

        def finish(task: asyncio.Future[Any] | None) -> None:
            # Each generation closes over its own idempotent reservation. A late
            # callback from a cancelled generation cannot disown a new one.
            release()
            if candidates and self._candidate_task is task:
                self._candidate_task = None

        async def run() -> None:
            try:
                if candidates:
                    await self._confirm_candidates()
                else:
                    await self._ask_actuator_only_zones()
            finally:
                finish(asyncio.current_task())

        pending = run()
        suffix = "confirm_zones" if candidates else "actuator_only_zones"
        task: object = None
        try:
            task = self._config_entry.async_create_background_task(
                self._hass, pending, name=f"myhome_{self._gateway.mac}_{suffix}"
            )
        finally:
            if isinstance(task, asyncio.Future):
                if candidates:
                    self._candidate_task = task
                task.add_done_callback(finish)  # includes cancellation before coroutine entry
            else:
                pending.close()
                release()

    def _has_separate_master_zone(self, zone: str, interface: str | None) -> bool:
        """Whether master zone ``zone`` (on ``interface``) stays separate from ``#0#N``.

        True when ``zone`` is listed in ``standalone_zones`` gateway options or has its own
        explicit non-central entry in ``myhome.yaml`` (independent of YAML key order).
        """
        norm_if = _two_digit_interface(interface)
        if norm_if is None and zone in self._standalone_zones:
            return True
        for dev_id, cfg in self._configured.items():
            if (
                not isinstance(cfg, dict)
                or bool(cfg.get(CONF_CENTRAL, False))
                or is_four_zone_central_where(str(cfg.get(CONF_ZONE, "")))
            ):
                continue
            addr = Address.from_config(dev_id, cfg)
            if (
                canonical_thermo_zone(addr.clean_where) == zone
                and _two_digit_interface(addr.interface) == norm_if
            ):
                return True
        return False

    def _four_zone_central_pairs(self) -> set[ZonePair]:
        """``(N, interface)`` pairs for every 4-zone central unit in ``myhome.yaml`` or the registry."""
        pairs: set[ZonePair] = set()
        for dev_id, cfg in self._configured.items():
            if not isinstance(cfg, dict):
                continue
            addr = Address.from_config(dev_id, cfg)
            clean = (
                canonical_central_zone(addr.clean_where)
                if bool(cfg.get(CONF_CENTRAL, False))
                else addr.clean_where
            )
            if (zone := four_zone_central_zone(clean)) is not None:
                pairs.add((zone, _two_digit_interface(addr.interface)))
        try:
            registry = er.async_get(self._hass)
            entries = er.async_entries_for_config_entry(registry, self._config_entry.entry_id)
        except Exception:
            return pairs
        gw_mac = str(self._gateway.mac)
        for entry in entries:
            if entry.domain != Platform.CLIMATE or not entry.unique_id:
                continue
            _who, device_id = parse_unique_id(entry.unique_id, self._runtime_mac, gw_mac)
            addr = Address.from_device_id(device_id)
            if (zone := four_zone_central_zone(addr.clean_where)) is not None:
                pairs.add((zone, _two_digit_interface(addr.interface)))
        return pairs

    def build(self, ctx: DeviceContext) -> MyHOMEEntity:
        """The zone's entity, with the frames that were held for it."""
        entity = self._build_zone(
            ctx, _zone_config(self._configured, ctx.address, ctx.key) or _own_entry(ctx.address, ctx.cfg or {})
        )
        pair = _zone_pair(ctx.address)
        if pair is not None:
            if parts := controlled_zone_parts(ctx.address.clean_where):
                self._compound.setdefault(pair, {})[f"#{parts[0]}#{parts[1]}"] = ctx.address
            else:
                self._plain.add(pair)
        if pair is None and (master := four_zone_central_zone(ctx.address.clean_where)) is not None:
            if self._has_separate_master_zone(master, ctx.address.interface):
                address = Address(master, ctx.address.interface)
                if (address.interface or master not in self._standalone_zones) and not _zone_config(
                    self._configured, address, address.key
                ).get(CONF_STANDALONE):
                    LOGGER.warning(
                        "Zone %s is the integrated master of %s; its separate climate entity is read-only "
                        "for temperature and mode, use the central unit for these writes",
                        master, ctx.address.key,
                    )
            else:
                pair = (master, _two_digit_interface(ctx.address.interface))
        if pair is not None:
            deferred = self._deferred.pop(pair, None)
            if deferred is not None and deferred is not asyncio.current_task():
                deferred.cancel()
            self._candidates.pop(pair, None)
            self._candidates_unanswered.discard(pair)
            for held in self._held.pop(pair, {}).values():
                entity.handle_event(held)
        return entity

    @staticmethod
    def _seed_master_zone_telemetry(src: Any, dst: Any) -> None:
        """Carry live master-zone telemetry from a superseded ``Climate Zone N`` onto ``#0#N``."""
        temp = getattr(src, "_attr_native_current_temperature", None)
        if (
            getattr(dst, "_attr_native_current_temperature", None) is None
            and temp is not None
            and not getattr(src, "_current_temperature_restored", True)
        ):
            dst._attr_native_current_temperature = temp
            dst._current_temperature_restored = False
        if (
            not getattr(dst, "_humidity_reported", False)
            and getattr(src, "_humidity_reported", False)
            and getattr(src, "_attr_current_humidity", None) is not None
        ):
            if hasattr(dst, "_enable_humidity"):
                dst._enable_humidity()
            dst._attr_current_humidity = src._attr_current_humidity
            dst._humidity_reported = True
        if (
            not getattr(dst, "_local_offset_reported", False)
            and not getattr(dst, "_local_offset_numeric_known", False)
            and (getattr(src, "_local_offset_reported", False) or getattr(src, "_local_offset_numeric_known", False))
        ):
            dst._local_offset = src._local_offset
            dst._local_offset_reported = src._local_offset_reported
            dst._local_offset_dim13_numeric = getattr(src, "_local_offset_dim13_numeric", False)
            dst._local_offset_numeric_known = getattr(src, "_local_offset_numeric_known", False)
            dst._local_offset_reconcile_needed = getattr(src, "_local_offset_reconcile_needed", False)
            dst._local_offset_reconcile_sent = getattr(src, "_local_offset_reconcile_sent", False)
            dst._knob_pos = src._knob_pos
            if dst._local_offset_reconcile_needed:
                dst._local_offset_reconcile_event.clear()
        if (
            not getattr(dst, "_local_target_reported", False)
            and getattr(src, "_local_target_reported", False)
            and getattr(src, "_local_target_temperature", None) is not None
            and not getattr(src, "_target_temperature_restored", False)
        ):
            dst._local_target_temperature = src._local_target_temperature
            dst._local_target_reported = True
            if getattr(src, "_attr_hvac_mode", None) not in (None, HVACMode.OFF) and getattr(
                src, "_zone_operation", None
            ) not in ("antifreeze", "thermal_protection"):
                dst._local_target_from_active_master = True
        src_actuators = getattr(src, "_actuator_states", None)
        if not getattr(dst, "_actuator_states", None) and (src_actuators or getattr(src, "_zone_active", None) is not None):
            dst._actuator_states = dict(src_actuators or {})
            dst._actuator_levels = dict(getattr(src, "_actuator_levels", {}))
            dst._actuator_fan_speeds = dict(getattr(src, "_actuator_fan_speeds", {}))
            dst._zone_active = getattr(src, "_zone_active", None)
            dst._active_source = getattr(src, "_active_source", None)
            dst._active_sides = getattr(src, "_active_sides", None)
            if (
                getattr(dst, "_attr_hvac_action", None) is None
                and getattr(src, "_attr_hvac_action", None) is not None
            ):
                dst._attr_hvac_action = src._attr_hvac_action

    def _rehome_master_output_sensors(
        self,
        registry: er.EntityRegistry,
        pair: ZonePair,
        target: Any = None,
        *,
        source_device_id: str | None = None,
        hand_over_settings: bool = False,
    ) -> None:
        """Rebind live master sensors and move registered actuator outputs onto ``#0#N``."""
        routing = f"{BUS_ROUTING}{pair[1]}" if pair[1] else ""
        cu_dev_id = f"#0#{pair[0]}{routing}"
        default_name = (
            f"Central Unit {pair[0].zfill(2)}I{pair[1]}"
            if pair[1]
            else f"Central Unit {pair[0].zfill(2)}"
        )
        cu_cfg: dict[str, Any] = {}
        if target is None:
            cu_addr = Address(f"#0#{pair[0]}", pair[1])
            cu_cfg = _zone_config(self._configured, cu_addr, cu_addr.key)
        cu_name = str(getattr(target, "_device_name", "") or cu_cfg.get(CONF_NAME) or default_name)
        cu_mfg = str(
            getattr(target, "_manufacturer", "") or cu_cfg.get(CONF_MANUFACTURER) or "BTicino"
        )
        cu_model = str(
            getattr(target, "_model", "") or cu_cfg.get(CONF_DEVICE_MODEL) or "Central Unit (4695)"
        )
        live_sensors = getattr(self._runtime, "entities", {}).get(Platform.SENSOR)
        if isinstance(live_sensors, dict):
            for sensor in list(live_sensors.values()):
                if (
                    hasattr(sensor, "rehome_to_four_zone_central")
                    and getattr(sensor, "_zone", None) == pair[0]
                    and _two_digit_interface(getattr(sensor, "_interface", None)) == pair[1]
                ):
                    sensor.rehome_to_four_zone_central(
                        device_id=cu_dev_id,
                        name=cu_name,
                        manufacturer=cu_mfg,
                        model=cu_model,
                        central_where=f"#0#{pair[0]}",
                    )
        devices = dr.async_get(self._hass)
        cu_uid = f"{self._gateway.mac}-4-{cu_dev_id}"
        gw_mac = str(self._gateway.mac)
        output_entries: list[er.RegistryEntry] = []
        source_device_ids: set[str] = set()
        if source_device_id:
            source_device_ids.add(source_device_id)
        for cand in er.async_entries_for_config_entry(registry, self._config_entry.entry_id):
            uid = cand.unique_id or ""
            if cand.domain != Platform.SENSOR or not uid.endswith("-output-level"):
                continue
            who, dev_id = parse_unique_id(uid, self._runtime_mac, gw_mac)
            if who != "4":
                continue
            match = _ACTUATOR_OUTPUT_SUFFIX_RE.fullmatch(f"4-{dev_id}")
            if match is None:
                continue
            m_zone, m_iface = match.groups()
            norm_iface = m_iface.zfill(2) if m_iface is not None else None
            if (m_zone, norm_iface) == pair:
                output_entries.append(cand)
                if cand.device_id:
                    source_device_ids.add(cand.device_id)
        source_dev = devices.async_get(source_device_id) if source_device_id else None
        needs_handover = bool(
            hand_over_settings
            and source_dev is not None
            and (source_dev.name_by_user or source_dev.area_id)
        )
        if not output_entries and not needs_handover:
            return
        via_id = getattr(self._gateway, "device_registry_id", None)
        cu_device = (
            devices.async_get_or_create(
                config_entry_id=self._config_entry.entry_id,
                identifiers={(DOMAIN, cu_uid)},
                name=cu_name,
                manufacturer=cu_mfg,
                model=cu_model,
                via_device_id=via_id,
            )
            if via_id
            else devices.async_get_or_create(
                config_entry_id=self._config_entry.entry_id,
                identifiers={(DOMAIN, cu_uid)},
                name=cu_name,
                manufacturer=cu_mfg,
                model=cu_model,
            )
        )
        if needs_handover and source_device_id:
            self._hand_over_device_settings(source_device_id, cu_device.id)
        for out_ent in output_entries:
            if out_ent.device_id != cu_device.id:
                registry.async_update_entity(out_ent.entity_id, device_id=cu_device.id)
        for src_dev_id in source_device_ids:
            if src_dev_id == cu_device.id:
                continue
            src_dev = devices.async_get(src_dev_id)
            if can_remove_entry_device(
                src_dev, self._config_entry.entry_id
            ) and not er.async_entries_for_device(
                registry, src_dev_id, include_disabled_entities=True
            ):
                devices.async_remove_device(src_dev_id)

    def _prune_superseded_master_zone(self, pair: ZonePair, target: Any = None) -> None:
        """Remove an existing unconfigured master zone entity once unified Central Unit 0N arrives."""
        zone_addr = Address(pair[0], pair[1])
        zone_cfg = _zone_config(self._configured, zone_addr, zone_addr.key)
        if not _own_entry(zone_addr, zone_cfg or {}):
            live_climates = getattr(self._runtime, "entities", {}).get(Platform.CLIMATE)
            superseded = live_climates.pop(zone_addr.key, None) if isinstance(live_climates, dict) else None
            if superseded is not None and superseded is not target:
                superseded._superseded_by_central = True
                if target is not None:
                    self._seed_master_zone_telemetry(superseded, target)
            live_sensors = getattr(self._runtime, "entities", {}).get(Platform.SENSOR)
            if isinstance(live_sensors, dict):
                comp = live_sensors.pop(f"4-{zone_addr.key}-humidity", None)
                if comp is not None and hasattr(comp, "supersede_by_central"):
                    comp.supersede_by_central()
        try:
            registry = er.async_get(self._hass)
            entries = list(er.async_entries_for_config_entry(registry, self._config_entry.entry_id))
        except Exception:  # pragma: no cover - registry unavailable in minimal unit doubles
            return
        if not _own_entry(zone_addr, zone_cfg or {}):
            self._rehome_master_output_sensors(registry, pair, target=target)
        gw_mac = str(self._gateway.mac)
        for entry in entries:
            if entry.domain != Platform.CLIMATE or not entry.unique_id:
                continue
            _who, device_id = parse_unique_id(entry.unique_id, self._runtime_mac, gw_mac)
            addr = Address.from_device_id(device_id)
            if _zone_pair(addr) != pair:
                continue
            cfg = _zone_config(self._configured, addr, addr.key)
            if _own_entry(addr, cfg or {}):
                continue
            self._rehome_master_output_sensors(
                registry,
                pair,
                target=target,
                source_device_id=entry.device_id,
                hand_over_settings=True,
            )
            LOGGER.info(
                "climate: pruning live master zone %s unified into 4-zone central unit #0#%s (#994)",
                entry.entity_id,
                pair[0],
            )
            prune_entity(self._hass, registry, entry, self._config_entry.entry_id)

    def _drop_candidate_held(self, pair: ZonePair) -> None:
        """Drop held non-actuator candidate frames for ``pair``, keeping valve/virtual-probe slots."""
        held = self._held.get(pair)
        if not held:
            return
        for slot in [s for s in held if not s.startswith(("act:", "dim19")) and s != "dim0"]:
            held.pop(slot, None)
        if not held:
            self._held.pop(pair, None)

    def _accept_candidate_actuator(self, zone_pair: ZonePair) -> bool:
        """Confirm a non-expired candidate on an actuator frame, or prune an expired one."""
        if zone_pair not in self._candidates:
            return False
        if time.monotonic() - self._candidates[zone_pair][0] <= CANDIDATE_MAX_AGE:
            self._candidates.pop(zone_pair, None)
            self._candidates_unanswered.discard(zone_pair)
            return True
        self._candidates.pop(zone_pair, None)
        self._candidates_unanswered.discard(zone_pair)
        self._drop_candidate_held(zone_pair)
        return False

    def accept(self, ctx: DeviceContext) -> bool:
        """Whether this frame, registry entry or configuration entry creates a zone now.

        A frame that does not is kept (``_held``) where the zone may still turn out to be a
        thermostat, and handed to the zone when it is created. An unconfigured zone found on
        the bus is held as a candidate until confirmed by a second independent frame or an
        active temperature read so a single bit-flipped frame cannot create a phantom zone
        (#966).
        """
        if is_probe(ctx.address.where):
            LOGGER.debug("Skipping non-zone address %s for climate platform", ctx.address.where)
            return False
        if _zone_pair(ctx.address) in self._switch_zones:
            LOGGER.debug(
                "Skipping climate zone %s: configured as WHO=4 thermo switch (#785)",
                ctx.address.key,
            )
            return False
        if (
            not ctx.cfg
            and ctx.source == "bus"
            and getattr(ctx.message, "dimension", None) == 0
        ):
            full_where = (
                f"{ctx.address.where}#4#{ctx.address.interface}"
                if ctx.address.interface
                else ctx.address.where
            )
            if is_exposed_on_bus(self._hass, self._config_entry, 4, full_where):
                zone_pair = _zone_pair(ctx.address)
                if zone_pair is not None:
                    self._held.setdefault(zone_pair, {})["dim0"] = ctx.message
                LOGGER.debug(
                    "Deferring climate zone %s creation on exposed WHO=4 virtual probe Dimension 0 frame",
                    ctx.address.key,
                )
                return False
        msg_type = getattr(ctx.message, "message_type", None)
        zone_pair = _zone_pair(ctx.address)
        if ctx.source == "bus" and (
            is_local_offset_release(ctx.message)
            or (
                is_pump_call(ctx.message)
                and zone_pair is not None
                and (
                    zone_pair in self._switch_actuator_zones
                    or any(
                        s.startswith(("act:", "dim19"))
                        for s in self._held.get(zone_pair, ())
                    )
                )
            )
        ):
            LOGGER.debug(
                "Deferring climate zone %s creation on non-telemetry WHO=4 frame (%s)",
                ctx.address.key,
                ctx.message,
            )
            return False
        if (
            ctx.source == "bus"
            and _zone_pair(ctx.address) in self._switch_actuator_zones
            and msg_type is None
        ):
            LOGGER.debug(
                "Deferring climate zone %s creation on typeless WHO=4 frame (%s) for thermo switch zone (#785)",
                ctx.address.key,
                ctx.message,
            )
            return False
        if (
            ctx.source == "bus"
            and _zone_pair(ctx.address) in self._switch_actuator_zones
            and getattr(ctx.message, "message_type", None) == MESSAGE_TYPE_ACTION
            and getattr(ctx.message, "dimension", None) == 19
        ):
            dim19 = thermo_dim19_status(ctx.message)
            if dim19 is None or (
                not isinstance(dim19[3], bool) and not isinstance(dim19[4], bool)
            ):
                zone_pair = _zone_pair(ctx.address)
                if dim19 is not None and zone_pair is not None:
                    if self._accept_candidate_actuator(zone_pair):
                        return True
                    if dim19[2] is True:
                        events = self._held.setdefault(zone_pair, {})
                        events.pop("dim19", None)
                        events["dim19"] = ctx.message
                    elif dim19[2] is False:
                        events = self._held.setdefault(zone_pair, {})
                        events.pop("dim19", None)
                        events.pop("dim19_off", None)
                        events["dim19_off"] = ctx.message
                LOGGER.debug(
                    "Deferring climate zone %s creation on Dimension 19 valve-only frame (#785)",
                    ctx.address.key,
                )
                return False
        if (
            ctx.source == "bus"
            and getattr(ctx.message, "message_type", None) == MESSAGE_TYPE_ACTION
            and getattr(ctx.message, "dimension", None) == 20
        ):
            dim20 = thermo_dim20_status(ctx.message)
            if dim20 is None or (
                not isinstance(dim20[2], int) and not isinstance(dim20[1], bool)
            ):
                zone_pair = _zone_pair(ctx.address)
                if dim20 is not None and zone_pair is not None:
                    if self._accept_candidate_actuator(zone_pair):
                        return True
                    slot = f"act:{thermo_event_actuator(ctx.message)}"
                    events = self._held.setdefault(zone_pair, {})
                    events.pop(slot, None)
                    events[slot] = ctx.message
                LOGGER.debug(
                    "Deferring climate zone %s creation on Dimension 20 actuator-only frame (#785)",
                    ctx.address.key,
                )
                return False
        if (
            ctx.source != "bus"
            or _own_entry(ctx.address, ctx.cfg or {})
            or _zone_config(self._configured, ctx.address, ctx.key)
            or (pair := _zone_pair(ctx.address)) is None
        ):
            return True
        now = time.monotonic()
        for expired in [
            cand for cand, (first_at, _raw) in self._candidates.items() if now - first_at > CANDIDATE_MAX_AGE
        ]:
            self._candidates.pop(expired, None)
            self._candidates_unanswered.discard(expired)
            self._drop_candidate_held(expired)
        raw = "" if ctx.message is None else str(ctx.message)
        held = self._held.get(pair, {})
        if pair in self._deferred:
            if self._deferred[pair] is asyncio.current_task():
                return True  # the grace period elapsed after an independent confirmation
            held[_thermo_hold_slot(ctx.message)] = ctx.message
            return False
        if pair in self._candidates:
            first_at, first_raw = self._candidates[pair]
            if (
                self._confirming_pair != pair
                and raw == first_raw
                and (now - first_at) < CANDIDATE_ECHO_WINDOW
            ):
                return False
            self._candidates.pop(pair, None)
            self._candidates_unanswered.discard(pair)
            return self._accept_confirmed(pair, ctx.message)
        if any(s.startswith(("act:", "dim19")) for s in held):
            return self._accept_confirmed(pair, ctx.message)
        self._held.setdefault(pair, {})[_thermo_hold_slot(ctx.message)] = ctx.message
        self._candidates_unanswered.discard(pair)
        self._candidates[pair] = (now, raw)
        self._start_candidate_reads(pair)
        LOGGER.debug(
            "Deferring unconfigured climate zone %s creation pending confirmation (#966)",
            ctx.address.key,
        )
        return False

    def _accept_confirmed(self, pair: ZonePair, message: OWNHeatingEvent) -> bool:
        """Briefly defer an actuator-first zone, only after it passes the echo guard."""
        held = self._held[pair]
        if (
            self.replay is None
            or pair in self._switch_actuator_zones
            or getattr(self._gateway, "initial_discovery_pending", None) is False
            or not any(s.startswith(("act:", "fancoil:")) for s in held)
        ):
            return True
        slot = _thermo_hold_slot(message)
        held[slot] = message
        self._deferred[pair] = self._hass.async_create_task(self._release_zone(pair, slot))
        return False

    def correct_saved_central_address(self) -> None:
        """Give a central unit saved as ``0`` or ``#0#0`` its address ``#0`` back.

        ``zone: "0"`` with ``central: true`` was filed under ``#0#0`` (``#0#0#4#II`` behind an
        interface), an address the WHERE table does not have (WHO 4 PDF p. 6: ``#0`` Central
        Unit; a 4-zone central unit is ``#0#1`` to ``#0#96``). The saved entity keeps its entity
        id and its settings under ``#0``. Where a ``#0`` entity is saved too (the one found on
        the bus), that one stays and the ``#0#0`` one is removed: both would now be the same
        central unit. An address the configuration still names (``zone: "#0#0"`` typed by hand
        without ``central``) is left alone: that entity is built under ``#0#0`` again.
        """
        try:
            registry = er.async_get(self._hass)
            entries = list(er.async_entries_for_config_entry(registry, self._config_entry.entry_id))
        except Exception:  # registry not loaded in some harnesses (as ``PlatformDiscovery.registry_entries``)
            return
        configured = {Address.from_config(key, cfg).key for key, cfg in self._configured.items() if isinstance(cfg, dict)}
        mac = str(self._gateway.mac)
        # Normalize a saved #0's MAC before folding bare zero into it, in either registry order.
        climates = (e for e in entries if e.domain == Platform.CLIMATE and e.platform == DOMAIN)
        for entry in sorted(climates, key=lambda e: not e.unique_id.rpartition("-4-")[2].startswith("#0")):
            uid = entry.unique_id
            prefix, _, raw_addr = uid.rpartition("-4-")
            if dr.format_mac(prefix) != dr.format_mac(mac):
                continue
            if not _SAVED_CENTRAL_ZERO.fullmatch(raw_addr) and (
                raw_addr in configured or not _SAVED_CENTRAL_DOUBLED.fullmatch(uid)
            ):
                continue
            fixed_addr = canonical_central_zone(raw_addr)
            corrected = f"{mac}-4-{fixed_addr}"
            if corrected == uid:
                continue
            kept = registry.async_get_entity_id(entry.domain, entry.platform, corrected)
            kept_entry = registry.async_get(kept) if kept else None
            if kept_entry is not None and kept_entry.config_entry_id != self._config_entry.entry_id:
                continue
            devices = dr.async_get(self._hass)
            target = devices.async_get_device_by_identifier(
                (DOMAIN, corrected), config_entry_id=self._config_entry.entry_id
            )
            target_id = target.id if target else kept_entry.device_id if kept_entry else None
            updates: dict[str, Any] = {}
            if kept_entry is not None:
                for field in ("name", "icon", "area_id", "disabled_by", "hidden_by"):
                    value = getattr(entry, field)
                    if value and not getattr(kept_entry, field):
                        updates[field] = value
                # HA seeds new entries with a computed name, not a user alias.
                if any(isinstance(alias, str) for alias in entry.aliases) and not any(
                    isinstance(alias, str) for alias in kept_entry.aliases
                ):
                    updates["aliases"] = entry.aliases
            else:
                updates["new_unique_id"] = corrected
            if target_id is None:
                target_id = self._move_device_identifier(entry.device_id, uid, corrected)
            elif target_id != entry.device_id:
                self._hand_over_device_settings(entry.device_id, target_id)
            survivor = kept_entry or entry
            # For a bare zero, a device can already own #0 even before its entity is restored.
            if target_id and target_id != survivor.device_id and (not survivor.device_id or raw_addr.startswith("0")):
                updates["device_id"] = target_id
            if updates:
                registry.async_update_entity(survivor.entity_id, **updates)
            if kept_entry is not None:
                registry.async_remove(entry.entity_id)
                LOGGER.info(
                    "climate: %s was saved as central unit %s next to the central unit %s; removed",
                    entry.entity_id, raw_addr, fixed_addr,
                )
            else:
                LOGGER.info(
                    "climate: %s was saved as central unit %s; it is the central unit %s",
                    entry.entity_id, raw_addr, fixed_addr,
                )
            if entry.device_id and can_remove_entry_device(
                devices.async_get(entry.device_id), self._config_entry.entry_id
            ) and not er.async_entries_for_device(
                registry, entry.device_id, include_disabled_entities=True
            ):
                devices.async_remove_device(entry.device_id)

    def _hand_over_device_settings(self, removed_id: str | None, kept_id: str | None) -> None:
        """The name and the area the user gave a removed central unit go to the one that stays.

        Only where the device that stays has none of its own: what the user set there is kept.
        """
        devices = dr.async_get(self._hass)
        removed = devices.async_get(removed_id) if removed_id else None
        kept = devices.async_get(kept_id) if kept_id else None
        if removed is None or kept is None or removed.id == kept.id:
            return
        if removed.name_by_user and not kept.name_by_user:
            devices.async_update_device(kept.id, name_by_user=removed.name_by_user)
        if removed.area_id and not kept.area_id:
            devices.async_update_device(kept.id, area_id=removed.area_id)

    def _move_device_identifier(self, device_id: str | None, old: str, new: str) -> str | None:
        """Keep the original device and settings even if its MAC spelling differs from the entity's."""
        devices = dr.async_get(self._hass)
        device = devices.async_get(device_id) if device_id else None
        if device is None or not can_remove_entry_device(device, self._config_entry.entry_id):
            return None
        mac, _, address = old.rpartition("-4-")
        matching = {
            (domain, identifier)
            for domain, identifier in device.identifiers
            if domain == DOMAIN and identifier.endswith(f"-4-{address}")
            and dr.format_mac(identifier.rpartition("-4-")[0]) == dr.format_mac(mac)
        }
        if not matching:
            return None
        devices.async_update_device(device.id, new_identifiers=(set(device.identifiers) - matching) | {(DOMAIN, new)})
        return device.id

    def duplicate(self, entry: er.RegistryEntry, ctx: DeviceContext) -> bool:
        """Whether a registry entry is not a zone of its own and is removed."""
        pair = _zone_pair(ctx.address)
        if pair is not None and (
            pair in self._switch_zones
            or (pair in self._switch_actuator_zones and not self._has_thermostat_state(entry.entity_id))
        ):
            LOGGER.info(
                "climate: pruning probe-less zone %s claimed by WHO=4 thermo switch (#785)",
                entry.entity_id,
            )
            return True
        if (
            pair is not None
            and not _own_entry(ctx.address, ctx.cfg or {})
            and not self._has_separate_master_zone(pair[0], pair[1])
            and pair in self._four_zone_central_pairs()
        ):
            self._rehome_master_output_sensors(
                er.async_get(self._hass),
                pair,
                source_device_id=entry.device_id,
                hand_over_settings=True,
            )
            LOGGER.info(
                "climate: pruning master zone %s unified into 4-zone central unit #0#%s (#994)",
                entry.entity_id,
                pair[0],
            )
            return True
        if ctx.cfg:
            return False
        return is_broadcast_where(ctx.address.clean_where)

    def known_keys(self, ctx: DeviceContext) -> list[str]:
        """Every key a zone may be stored under in the registry and in ``myhome.yaml``.

        A zone behind an interface is known under its interface-qualified keys only: under the
        bare zone number it took the frames of the local zone with that number, and where it
        was seen first no local zone was ever created.

        A 4-zone central unit (``#0#N``, BTicino 4695) owns its built-in master zone ``N``
        (which rejects direct zone writes in firmware) unless zone ``N`` is explicitly
        configured ``standalone: true``: claiming zone ``N``'s keys routes master telemetry
        (ambient temperature, knob, actuators) onto ``Central Unit 0N`` without creating a
        separate dead ``Climate Zone N`` entity (#994).
        """
        keys = [*default_known_keys(ctx), ctx.config_id or ""]
        routing = f"{BUS_ROUTING}{ctx.address.interface}" if ctx.address.interface else ""
        if ctx.address.interface and ctx.address.clean_where in ("0", "#0"):
            # The same central unit behind an interface, whichever of the two was there first:
            # its frames come under ``#0#4#II``, ``myhome.yaml`` may call it ``0``.
            keys += [f"#0{routing}", f"0{routing}"]
        if (master := four_zone_central_zone(ctx.address.clean_where)) is not None:
            keys.append(f"#0#{master}{routing}")
            if not self._has_separate_master_zone(master, ctx.address.interface):
                keys += [
                    f"{spelling}{routing}"
                    for spelling in (master, f"#{master}", master.zfill(2), f"#{master.zfill(2)}")
                ]
        if "#" not in ctx.address.clean_where.removeprefix("#") and (
            number := canonical_thermo_zone(ctx.address.clean_where)
        ):
            # ``1``, ``#1`` and ``01`` are one zone: the entity saved under one spelling is the
            # zone ``myhome.yaml`` writes in another, on the local bus and behind an interface.
            keys += [f"{spelling}{routing}" for spelling in (number, f"#{number}", number.zfill(2), f"#{number.zfill(2)}")]
        if not ctx.address.interface:
            keys += [ctx.address.where, ctx.address.clean_where]
            if ctx.address.clean_where == "0":
                # A central unit configured as `0` is the 99-zone central unit: its frames come under `#0`.
                keys.append("#0")
            if "#" not in ctx.address.clean_where.removeprefix("#"):
                keys.append(zone_number(ctx.address.where))
        return [k for k in keys if k]

    def _has_thermostat_state(self, entity_id: str) -> bool:
        """Whether Home Assistant holds a state of this entity that only a thermostat produces."""
        return has_thermostat_state(self._hass, entity_id)


    async def _ask_actuator_only_zones(self) -> None:
        """Ask each zone known only from its actuators whether it is a thermostat.

        The start-up sweep asks every actuator for its state (``gateway.ALL_ACTUATORS_REQUEST``)
        where the gateway drops the general request. A fan coil's answer creates its zone; a
        plain valve's is kept in ``_held``, because that address may be a towel
        warmer with no thermostat (#785). A thermostat tells the two apart: it answers a
        read of its temperature (``*#4*Z*0##``: 0.09-0.25 s on an F461, an F455 and a
        MyHomeServer1, 2026-11-18), and that frame creates the zone, which then takes the kept
        actuator frames. An address with no thermostat answers nothing and stays as it is.

        One zone at a time, each read after the bus went quiet and under the gateway's start-up
        poll lock, so it does not cross the status polls of the zones being added (on an F455
        a read crossing one got the other zone's reply, 2026-11-18 16:01:05). Where a read
        nothing answers is cheap (``unanswered_zone_read_is_cheap``) every such zone is asked.
        Elsewhere the run ends after two zones in a row that did not answer; it also ends when
        a read could not be told from a busy gateway twice. What is left waits for its own
        report, as before. Not asked: a zone behind an
        interface, and a zone that has a thermo switch configured.
        """
        await self._read_actuator_only_zones()

    async def _read_actuator_only_zones(self) -> None:
        """Wait for late actuator events even if the deferred Gen B request NACKs."""
        gateway = self._gateway
        session = who4_session(gateway)
        wait_actuators = defined_callable(gateway, "wait_for_actuator_sweep")
        if wait_actuators is not None:
            await wait_actuators()
        else:
            await gateway.wait_for_initial_discovery()
        # Generation zero may advance once as the initial event session opens.
        if (session[1] and session != who4_session(gateway)) or who4_stopped(who4_session(gateway)):
            return
        if getattr(gateway, "asks_every_actuator_at_start", False) is not True:
            # Only where the sweep asks every actuator in place of the general request the
            # firmware drops. Where that request is forwarded every thermostat has answered it,
            # so a read of an address known only from its actuator would be one nothing
            # answers, at a cost nobody measured on those models.
            return
        running = getattr(gateway, "actuator_only_reads", lambda _running: None)  # absent on a bare double
        running(True)  # the zones created here take the kept actuator frames: no second request
        try:
            await self._scan_held_zones()
        finally:
            running(False)

    async def _scan_held_zones(self) -> None:
        """Re-scan held actuator-only addresses after every reply."""
        gateway = self._gateway
        asked: set[tuple[str, str | None]] = set()
        silent = 0
        every_zone = getattr(gateway, "unanswered_zone_read_is_cheap", False) is True
        session = who4_session(gateway)
        lock = getattr(session[0], "_who4_startup_poll_lock", None)

        def eligible(key: ZonePair) -> bool:
            events = self._held.get(key)
            return (
                key not in self._candidates and key[1] is None
                and key not in self._switch_zones and key not in self._switch_actuator_zones
                and not is_exposed_on_bus(self._hass, self._config_entry, 4, key[0])
                and events is not None and bool(events) and all(slot.startswith(("act:", "dim19")) for slot in events)
            )

        while every_zone or silent < ACTUATOR_ONLY_ZONE_MISSES:
            pair = next((key for key in self._held if key not in asked and eligible(key)), None)
            if pair is None:
                return
            asked.add(pair)
            answered: bool | None = None
            for _attempt in range(2):
                async with lock if isinstance(lock, asyncio.Lock) else nullcontext():
                    if who4_stopped(session) or session != who4_session(gateway):
                        return
                    if not eligible(pair):
                        break
                    read = gateway.read_zone_temperature
                    if "eligible" in inspect.signature(read).parameters:
                        answered = await read(pair[0], eligible=lambda key=pair: eligible(key))
                    else:
                        answered = await read(pair[0])
                if who4_stopped(session) or session != who4_session(gateway):
                    return
                if answered is not None or not eligible(pair):
                    break
            if pair not in self._held:
                silent = 0  # built from its answer
                continue
            if not eligible(pair):
                continue
            if answered is None:
                LOGGER.debug(
                    "%s Zone %s: its temperature could not be read while the gateway was busy; "
                    "leaving it and the remaining actuator-only zones to their own reports",
                    gateway.log_id,
                    pair[0],
                )
                return
            LOGGER.debug("%s Zone %s has actuators and no thermostat answered", gateway.log_id, pair[0])
            silent += 1

    def _start_candidate_reads(self, pair: ZonePair) -> None:
        """Schedule active temperature confirmation for an unrouted, unexposed candidate zone."""
        if (
            pair[1] is not None
            or self._candidate_task is not None
            or is_exposed_on_bus(self._hass, self._config_entry, 4, pair[0])
            or not inspect.iscoroutinefunction(getattr(self._gateway, "read_zone_temperature", None))
        ):
            return
        self._schedule_reads(candidates=True)

    async def _read_under_confirm(self, pair: ZonePair) -> bool | None:
        """Read ``pair``'s temperature while allowing identical reply frames to confirm it.

        The exposure check is made here, with the startup lock held, because the address can
        become exposed on the bus while the read waits for the lock. ``_confirming_pair`` is
        armed after the pre-read quiet wait when the gateway supports ``before_send`` so a
        duplicate echo arriving before the read goes out cannot falsely confirm the candidate.
        """
        candidate = self._candidates.get(pair)

        def eligible() -> bool:
            return candidate is not None and self._candidates.get(pair) is candidate and not is_exposed_on_bus(
                self._hass, self._config_entry, 4, pair[0]
            )

        if not eligible():
            return None
        read_fn = self._gateway.read_zone_temperature

        def _arm() -> None:
            self._confirming_pair = pair

        try:
            if "eligible" in inspect.signature(read_fn).parameters:
                result: bool | None = await read_fn(pair[0], before_send=_arm, eligible=eligible)
            elif "before_send" in inspect.signature(read_fn).parameters:
                result = await read_fn(pair[0], before_send=_arm)
            else:
                self._confirming_pair = pair
                result = await read_fn(pair[0])
            return result
        finally:
            self._confirming_pair = None

    async def _confirm_candidates(self) -> None:
        """Read each unrouted candidate zone once, when the bus is quiet.

        A zone that answers is created by its own frame. One that nothing answers stays a candidate,
        is not read again, and is created by its next independent frame (``accept``) or expires.
        """
        gateway = self._gateway
        running = getattr(gateway, "candidate_reads", lambda _running: None)
        session = who4_session(gateway)
        started_reads = False
        try:
            await asyncio.sleep(0)
            if not any(
                cand[1] is None
                and not is_exposed_on_bus(self._hass, self._config_entry, 4, cand[0])
                and cand not in self._candidates_unanswered
                for cand in self._candidates
            ):
                return
            wait = getattr(gateway, "wait_for_initial_discovery", None)
            if callable(wait):
                waiting = wait()
                if inspect.isawaitable(waiting):
                    await waiting
            if session[1] and session != who4_session(gateway):
                return
            session = who4_session(gateway)
            running(True)
            started_reads = True
            asked: set[ZonePair] = set()
            lock = getattr(session[0], "_who4_startup_poll_lock", None)
            while not who4_stopped(session) and session == who4_session(gateway):
                candidate = next(
                    (
                        (cand_pair, data[0])
                        for cand_pair, data in self._candidates.items()
                        if cand_pair not in asked
                        and cand_pair[1] is None
                        and cand_pair not in self._candidates_unanswered
                        and not is_exposed_on_bus(self._hass, self._config_entry, 4, cand_pair[0])
                    ),
                    None,
                )
                if candidate is None:
                    return
                pair, first_at = candidate
                asked.add(pair)
                if inspect.iscoroutinefunction(getattr(gateway, "_wait_for_bus_quiet", None)):
                    await gateway._wait_for_bus_quiet(first_at)
                    if pair not in self._candidates or is_exposed_on_bus(
                        self._hass, self._config_entry, 4, pair[0]
                    ):
                        continue
                answered: bool | None = None
                for _attempt in range(2):
                    async with lock if isinstance(lock, asyncio.Lock) else nullcontext():
                        if who4_stopped(session) or session != who4_session(gateway):
                            return
                        if self._candidates.get(pair, (None,))[0] != first_at:
                            break
                        answered = await self._read_under_confirm(pair)
                    if who4_stopped(session) or session != who4_session(gateway):
                        return
                    if (
                        pair not in self._candidates
                        or answered is not None
                        or is_exposed_on_bus(self._hass, self._config_entry, 4, pair[0])
                    ):
                        break
                if pair not in self._candidates or is_exposed_on_bus(
                    self._hass, self._config_entry, 4, pair[0]
                ):
                    continue
                if answered in (False, True):
                    self._candidates_unanswered.add(pair)
                    LOGGER.debug(
                        "%s Zone %s: nothing answered its temperature read; it stays a candidate "
                        "for its next frame and is not read again",
                        getattr(gateway, "log_id", gateway.mac),
                        pair[0],
                    )
                else:
                    LOGGER.debug(
                        "%s Zone %s: temperature could not be read while gateway was busy; "
                        "leaving it to confirm on its next frame",
                        getattr(gateway, "log_id", gateway.mac),
                        pair[0],
                    )
                    return
        finally:
            if started_reads:
                running(False)
            self._confirming_pair = None
