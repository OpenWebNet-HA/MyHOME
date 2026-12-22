"""Support for MyHome binary sensors (dry contacts, auxiliary channels, motion sensors, WHO=4 circulation pumps, and WHO=18 load-control actuators)."""
from __future__ import annotations

import inspect
import math
import re
import types
import typing
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, cast

from homeassistant.components.binary_sensor import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as PLATFORM,
)
from homeassistant.components.binary_sensor import (  # type: ignore[attr-defined, unused-ignore]
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_MAC,
    CONF_NAME,
    STATE_ON,
)
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData
from homeassistant.util import dt as dt_util
from OWNd.message import (
    MESSAGE_TYPE_MOTION,
    MESSAGE_TYPE_MOTION_TIMEOUT,
    MESSAGE_TYPE_PIR_SENSITIVITY,
    OWNAuxEvent,
    OWNCommand,
    OWNDryContactCommand,
    OWNDryContactEvent,
    OWNEnergyEvent,
    OWNHeatingCommand,
    OWNHeatingEvent,
    OWNLightingCommand,
    OWNLightingEvent,
)

from .const import (
    BUS_ROUTING,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_MODEL,
    CONF_ENTITY_NAME,
    CONF_ICON,
    CONF_INVERTED,
    CONF_INVERTED_BINARY_SENSORS,
    CONF_MANUFACTURER,
    CONF_TIMEOUT,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    LOGGER,
    SIGNAL_BINARY_SENSOR_INVERTED,
    SIGNAL_NEW_BINARY_SENSOR,
    SIGNAL_NEW_MOTION_SENSOR,
    normalize_where,
)
from .discovery import (
    Address,
    DeviceContext,
    PlatformDiscovery,
    is_broadcast_where,
    is_motion_end,
    prune_companions_for_removed_entity,
)
from .gateway import MyHOMEGatewayHandler, actuator_status_frame
from .load_control import (
    SIGNAL_NEW_LOAD_CONTROL_ACTUATOR,
    LoadControlStatus,
    build_request_actuator_status,
    extract_load_control_where,
    normalize_load_control_where,
    parse_actuator_status,
    resolve_load_control_device_name,
    wire_load_control_where,
)
from .motion_sensor import (
    load_motion_sensor_subentries,
    parse_motion_sensor_timeout,
    prune_stale_configured_motion_sensors,
    resolve_who1_device_meta,
    shares_who1_device,
)
from .myhome_device import MyHOMEEntity, extra_where_attributes, gateway_address_family
from .thermo_switch import has_thermo_switch_subentry, load_thermo_switch_subentries
from .where_grammar import (
    bus_interface_from_message,
    canonical_contact_where,
    canonical_point_spelling,
    contact_where_aliases,
    effective_message_where,
    padded_contact_where,
    parse_thermo_actuator_where,
    parse_zigbee_where,
    thermo_dim20_is_active,
    thermo_dim20_level,
    thermo_pump_call_info,
    thermo_pump_dim20_target,
    where_param,
)

PARALLEL_UPDATES = 0
ZIGBEE_MOTION_DEV_IDS: frozenset[int] = frozenset({259, 268, 269, 270})

# Grace margin above the detector's reported DIMENSION 7 timeout so continuous
# motion re-triggers (e.g. K4659 in Scenarios mode, ~0.55 s jitter) do not flap.
MOTION_TIMEOUT_GRACE = timedelta(seconds=3)
DEFAULT_MOTION_TIMEOUT = timedelta(seconds=300) + MOTION_TIMEOUT_GRACE
# Safety-net hold for Stand-alone detectors known to emit WHAT 39 (#777):
# those detectors may stay silent for several minutes during continuous occupancy
# (243.3 s observed on Legrand 067226) before emitting WHAT 39 at actual vacancy.
MOTION_END_SAFETY_TIMEOUT = timedelta(minutes=10)
# Window after a timer-driven clear within which a fresh WHAT 34 indicates the
# device's configured Time delay is longer than our cached _timeout.
STALE_TIMEOUT_RETRIGGER_WINDOW = timedelta(seconds=60)
PIR_SENSITIVITY = ["low", "medium", "high", "very high"]

ALL_DEVICE_CLASS_SUFFIXES = tuple(
    sorted(
        list(
            {
                f"-{getattr(dc, 'value', dc)}"
                for dc in BinarySensorDeviceClass
            }
            | {
                "-opening",
                "-door",
                "-garage_door",
                "-window",
                "-moving",
                "-motion",
                "-safety",
                "-moisture",
                "-smoke",
                "-gas",
                "-heat",
                "-cold",
                "-light",
                "-lock",
                "-occupancy",
                "-plug",
                "-power",
                "-presence",
                "-problem",
                "-running",
                "-sound",
                "-tamper",
                "-update",
                "-vibration",
                "-battery",
                "-battery_charging",
                "-connectivity",
            }
        ),
        key=len,
        reverse=True,
    )
)


def _supports_config_subentry_id(cb: Any) -> bool:
    """Return True if ``async_add_entities`` accepts ``config_subentry_id``."""
    target = inspect.unwrap(getattr(cb, "func", cb))
    code = getattr(target, "__code__", None)
    if not isinstance(code, types.CodeType):
        return False
    n_args = code.co_argcount + code.co_kwonlyargcount
    return "config_subentry_id" in code.co_varnames[:n_args]


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Set up the binary sensors of a gateway: dry contacts (WHO=25), auxiliary
    channels (WHO=9), motion sensors (WHO=1), and WHO=4 circulation pumps (``0#N``),
    each restored from the registry, then created from myhome.yaml / subentries,
    then discovered from the bus (WHO 1/25 only).

    Unique ids carry the device class (``{mac}-25-31-opening``), and the same
    contact may be spelled ``0031`` or ``31``: every entity is remembered under
    all of its spellings, and frames are routed under all of theirs. A dry contact
    an F455 spells ``301`` is the ``31`` of every other gateway: its frames are read
    as ``31``, and an entity already registered as ``301`` keeps its unique id and
    answers to both.
    """
    runtime = config_entry.runtime_data
    load_thermo_switch_subentries(config_entry, runtime.platforms)
    load_motion_sensor_subentries(config_entry, runtime.platforms)
    prune_stale_configured_motion_sensors(hass, config_entry, runtime.platforms)
    gateway = runtime.gateway
    mac = config_entry.data[CONF_MAC]
    configured = runtime.platforms.get(PLATFORM, {})

    def registry_address(who: str):  # type: ignore
        def address_of(entry) -> Address | None:  # type: ignore
            classified = _classify_registry_entry(entry, gateway.mac, mac, configured=configured)
            if classified is None or classified[0] != who:
                return None
            return Address.from_device_id(classified[1])

        return address_of

    def duplicate(entry, ctx: DeviceContext) -> bool:  # type: ignore
        # A second registry entry for a contact already restored under another spelling
        return any(key in ctx_discovery[ctx.who].known for key in _spellings_for(ctx.who)(ctx.address.key))

    ctx_discovery: dict[str, PlatformDiscovery] = {}

    def _matching_who_cfg(cfg: dict[str, Any], who: str) -> dict[str, Any]:
        return cfg if cfg and str(cfg.get(CONF_WHO, who)) == who else {}

    # ── WHO 25: dry contacts ────────────────────────────────────────────
    def build_dry_contact(ctx: DeviceContext) -> MyHOMEDryContact:
        if ctx.source == "yaml":
            cfg, where = ctx.cfg, ctx.address.key
            device_id, device_class = ctx.config_id or ctx.key, cfg.get(CONF_DEVICE_CLASS) or cfg.get("device_class")
            name, model = cfg[CONF_NAME], "Dry Contact"
        elif ctx.source == "registry":
            candidate = ctx.address.key
            cfg = _matching_who_cfg(ctx.cfg, "25") or _first_config(
                configured, *dry_contact_config_keys(candidate)
            )
            where = Address.from_config(candidate, cfg).key if cfg else candidate
            norm_where, clean_norm = normalize_where(where), normalize_where(where.split("-")[-1])
            device_id = candidate if candidate in configured else (norm_where or clean_norm or where.split("-")[-1])
            reg_dev_id = getattr(ctx.registry_entry, "device_id", None)
            if isinstance(reg_dev_id, str) and reg_dev_id:
                existing_dev = dr.async_get(hass).async_get(reg_dev_id)
                if existing_dev is not None:
                    for dom, ident in existing_dev.identifiers:
                        if dom == DOMAIN and "-25-" in ident:
                            device_id = ident.split("-25-", 1)[1]
                            break
            device_class = cfg.get(CONF_DEVICE_CLASS, getattr(ctx.registry_entry, "original_device_class", None) or BinarySensorDeviceClass.OPENING)
            where_addr = Address.from_device_id(where.split("-")[-1])
            norm_base = normalize_where(where_addr.clean_where) or where_addr.clean_where
            default_label = Address(norm_base, where_addr.interface).suffix
            name, model = cfg.get(CONF_NAME, f"Dry Contact {default_label}"), "Dry Contact Interface"
        else:
            cfg, where = {}, ctx.address.key
            device_id, device_class = where, BinarySensorDeviceClass.OPENING
            name, model = f"Dry Contact {ctx.address.suffix}", "Dry Contact Interface"
        contact = MyHOMEDryContact(
            hass=hass,
            device_id=device_id,
            who="25",
            where=normalize_where(where) or where,
            name=name,
            entity_name=cfg.get(CONF_ENTITY_NAME),
            inverted=resolve_binary_sensor_inverted(config_entry, "25", where, cfg),
            device_class=device_class or BinarySensorDeviceClass.OPENING,
            manufacturer=cfg.get(CONF_MANUFACTURER) or "BTicino",
            model=cfg.get(CONF_DEVICE_MODEL) or model,
            gateway=gateway,
        )
        if ctx.registry_entry is not None:
            contact._attr_unique_id = ctx.registry_entry.unique_id
        return contact

    # ── WHO 9: auxiliary channels (configured or restored, never discovered) ──
    def build_auxiliary(ctx: DeviceContext) -> MyHOMEAuxiliary:
        if ctx.source == "yaml":
            cfg, where, device_id = ctx.cfg, ctx.address.where, ctx.config_id or ctx.key
            device_class, name = cfg.get(CONF_DEVICE_CLASS) or cfg.get("device_class"), cfg[CONF_NAME]
        else:
            candidate = ctx.address.where
            clean_candidate = candidate.removeprefix("9-")
            cfg = _matching_who_cfg(ctx.cfg, "9") or _first_config(
                configured, f"9-{clean_candidate}", f"9-{candidate}", candidate, clean_candidate
            )
            where = str(cfg.get(CONF_WHERE, clean_candidate or candidate))
            clean_where = where.removeprefix("9-")
            device_id = clean_where or clean_candidate or candidate
            device_class = cfg.get(CONF_DEVICE_CLASS) or getattr(ctx.registry_entry, "original_device_class", None)
            name = cfg.get(CONF_NAME, f"Auxiliary Channel {clean_where}")
        auxiliary = MyHOMEAuxiliary(
            hass=hass,
            device_id=device_id,
            who="9",
            where=where,
            name=name,
            entity_name=cfg.get(CONF_ENTITY_NAME),
            inverted=resolve_binary_sensor_inverted(config_entry, "9", where, cfg),
            device_class=device_class,
            manufacturer=cfg.get(CONF_MANUFACTURER) or "BTicino",
            model=cfg.get(CONF_DEVICE_MODEL) or "Auxiliary Channel",
            gateway=gateway,
        )
        if ctx.registry_entry is not None:
            auxiliary._attr_unique_id = ctx.registry_entry.unique_id
        return auxiliary

    # ── WHO 1: motion sensors ───────────────────────────────────────────
    def _motion_config_for(raw: str) -> tuple[str | None, dict[str, Any]]:
        """Find a configured WHO=1 motion sensor entry (YAML or subentry) matching ``raw``."""
        norm_raw = binary_sensor_canonical_where("1", raw)
        for key in _motion_config_keys(raw):
            cand = configured.get(key)
            if isinstance(cand, Mapping) and str(cand.get(CONF_WHO, "25")) == "1":
                return key, dict(cand)
        for cfg_key, cand in configured.items():
            if not isinstance(cand, Mapping) or str(cand.get(CONF_WHO, "25")) != "1":
                continue
            cand_addr = Address.from_config(str(cfg_key), dict(cand))
            if binary_sensor_canonical_where("1", cand_addr.key) == norm_raw:
                return str(cfg_key), dict(cand)
        return None, {}

    def build_motion(ctx: DeviceContext) -> MyHOMEMotionSensor:
        if ctx.source == "yaml":
            cfg, where, device_id = ctx.cfg, ctx.address.key, ctx.config_id or ctx.key
            name = str(cfg.get(CONF_NAME) or f"Motion Sensor {ctx.address.suffix}")
        elif ctx.source == "registry":
            raw = ctx.address.key
            norm_raw = binary_sensor_canonical_where("1", raw)
            cfg = _matching_who_cfg(ctx.cfg, "1")
            if not cfg:
                _, cfg = _motion_config_for(raw)
            where = Address.from_config(raw, cfg).key if cfg else (norm_raw or raw)
            device_id = raw if raw in configured else (norm_raw or raw)
            reg_dev_id = getattr(ctx.registry_entry, "device_id", None)
            if isinstance(reg_dev_id, str) and reg_dev_id:
                existing_dev = dr.async_get(hass).async_get(reg_dev_id)
                if existing_dev is not None:
                    for dom, ident in existing_dev.identifiers:
                        if dom == DOMAIN and "-1-" in ident:
                            device_id = ident.split("-1-", 1)[1]
                            break
            default_label = Address.from_device_id(norm_raw or raw).suffix
            name = str(cfg.get(CONF_NAME) or f"Motion Sensor {default_label}")
        else:
            cfg, where, device_id = {}, ctx.address.key, ctx.address.key
            name = f"Motion Sensor {ctx.address.suffix}"
        default_mfg = (
            "Legrand / BTicino"
            if gateway_address_family(gateway) == "zigbee"
            else "BTicino"
        )
        timeout_override: int | None = None
        if CONF_TIMEOUT in cfg and cfg.get(CONF_TIMEOUT) is not None:
            try:
                timeout_override = parse_motion_sensor_timeout(cfg.get(CONF_TIMEOUT))
            except ValueError as err:
                LOGGER.warning(
                    "Ignoring invalid motion sensor timeout for %s: %s",
                    where,
                    err,
                )
        raw_sub_id = cfg.get("subentry_id")
        subentry_id = str(raw_sub_id) if raw_sub_id else None
        norm_where = binary_sensor_canonical_where("1", where) or where
        mfg = cfg.get(CONF_MANUFACTURER) or default_mfg
        model = cfg.get(CONF_DEVICE_MODEL) or "Motion Sensor"
        if not cfg or shares_who1_device(gateway, device_id, norm_where):
            name, mfg, model = resolve_who1_device_meta(
                hass,
                gateway,
                runtime.platforms,
                norm_where,
                config_entry_id=config_entry.entry_id,
                default_name=name,
                default_manufacturer=mfg,
                default_model=model,
                include_motion=False,
                require_registry_co_resident=bool(cfg),
            )
        motion = MyHOMEMotionSensor(
            hass=hass,
            device_id=device_id,
            who="1",
            where=norm_where,
            name=name,
            entity_name=cfg.get(CONF_ENTITY_NAME),
            inverted=bool(cfg.get(CONF_INVERTED, False)),
            device_class=BinarySensorDeviceClass.MOTION,
            manufacturer=mfg,
            model=model,
            gateway=gateway,
            timeout=timeout_override,
            subentry_id=subentry_id,
        )
        if ctx.registry_entry is not None:
            motion._attr_unique_id = ctx.registry_entry.unique_id
        return motion

    def yaml_who(who: int, device_class=None):  # type: ignore
        def accept(ctx: DeviceContext) -> bool:
            if ctx.source == "yaml":
                cfg = ctx.cfg
                raw_cls = cfg.get(CONF_DEVICE_CLASS) or cfg.get("device_class")
                return int(cfg[CONF_WHO]) == who and (
                    device_class is None
                    or raw_cls == device_class
                    or (who == 1 and raw_cls is None)
                )
            return ctx.source == "registry" or who != 9  # aux channels are never discovered

        return accept

    def known_keys(ctx: DeviceContext) -> list[str]:
        """Every spelling of the contact: the frame's, the configured, the normalized, the entity's."""
        spellings = _spellings_for(ctx.who)
        keys = [ctx.key, ctx.config_id or "", *spellings(ctx.address.key)]
        if ctx.source != "bus":
            if ctx.source == "registry" and ctx.who == "25":
                cfg = _matching_who_cfg(ctx.cfg, "25") or _first_config(
                    configured, *dry_contact_config_keys(ctx.address.key)
                )
            elif ctx.source == "registry" and ctx.who == "1":
                cfg = _matching_who_cfg(ctx.cfg, "1")
                if not cfg:
                    matched_key, cfg = _motion_config_for(ctx.address.key)
                    if matched_key:
                        keys.append(matched_key)
            else:
                cfg = ctx.cfg
            if cfg.get(CONF_WHERE):
                keys.extend(spellings(Address.from_config(ctx.key, cfg).key))
        return [k for k in keys if k]

    def route_keys(message, address: Address | None) -> list[str]:  # type: ignore
        return _spellings_for(str(getattr(message, "who", "")))(address.key) if address is not None else []

    def motion_subscribe_keys(ctx: DeviceContext) -> list[str]:
        """Namespace WHO 1 motion/PIR router subscriptions away from lights, switches, and illuminance."""
        return [f"light_motion:{k}" for k in dict.fromkeys(known_keys(ctx))]

    def motion_route_keys(message: typing.Any, address: Address | None) -> list[str]:
        """Route WHO 1 motion/PIR frames onto the dedicated ``light_motion:`` namespace."""
        if address is None:
            return []
        return [f"light_motion:{k}" for k in dict.fromkeys(_motion_spellings(address.key))]

    @callback
    def anonymous_sensor_reply(message: typing.Any) -> None:
        """Route a WHERE=0 / 00#4#IF PIR dimension reply to the sensor whose request is in flight (#777, #1096, #1158)."""
        dimension = getattr(message, "dimension", None)
        if dimension not in (5, 7):
            return
        valid_iface, reply_iface = _bus_interface_from_message(message)
        if not valid_iface:
            return
        claim = getattr(gateway, "claim_in_flight_dimension_where", None)
        if not callable(claim):
            return
        raw_req_frame = getattr(message, "_status_request_frame", None)
        request_frame = (
            raw_req_frame if isinstance(raw_req_frame, str) and raw_req_frame else None
        )
        try:
            where = claim(1, dimension, interface=reply_iface, request_frame=request_frame)
        except TypeError:
            try:
                where = claim(1, dimension, interface=reply_iface)
            except TypeError:
                where = claim(1, dimension)
        if not isinstance(where, str) or not where:
            return
        target = Address.from_device_id(where)
        if reply_iface is not None and target.interface != reply_iface:
            return
        if any(k in ctx_discovery["1"].known for k in _motion_spellings(where)):
            ctx_discovery["1"].route(message, target)

    # ── WHO 4: zone-0 circulation pump binary sensors (``0#1``..``0#9``) ──
    def who4_pump_registry_address(entry: Any) -> Address | None:
        classified = _classify_registry_entry(entry, gateway.mac, mac)
        if classified is None or classified[0] != "4":
            return None
        base = Address.from_device_id(classified[1])
        return Address(f"4-{base.clean_where}", base.interface)

    def stale_thermo_pump(entry: Any, ctx: DeviceContext) -> bool:
        if str(ctx.cfg.get(CONF_WHO) or "") == "4":
            return False
        return not has_thermo_switch_subentry(
            config_entry,
            ctx.address.clean_where,
            ctx.address.interface,
            subentry_id=getattr(entry, "config_subentry_id", None),
            platform="binary_sensor",
        )

    def build_thermo_pump(ctx: DeviceContext) -> MyHOMEThermoPumpBinarySensor | None:
        cfg = ctx.cfg
        try:
            norm_where, zone, actuator, norm_if = parse_thermo_actuator_where(
                ctx.address.clean_where, ctx.address.interface
            )
        except ValueError:
            return None
        if zone != "0" or actuator is None:
            return None
        suffix = f"{norm_where}I{norm_if}" if norm_if else norm_where
        name_val = cfg.get(CONF_NAME)
        name = str(name_val) if name_val else f"Thermo Pump {suffix}"
        raw_entity_name = cfg.get(CONF_ENTITY_NAME)
        entity_name = str(raw_entity_name) if raw_entity_name is not None else None
        raw_icon = cfg.get(CONF_ICON)
        icon = str(raw_icon) if raw_icon is not None else None
        device_class = (
            cfg.get(CONF_DEVICE_CLASS)
            or cfg.get("device_class")
            or BinarySensorDeviceClass.RUNNING
        )
        manufacturer = str(cfg.get(CONF_MANUFACTURER) or "BTicino S.p.A.")
        model = str(cfg.get(CONF_DEVICE_MODEL) or "Thermo Pump Actuator")
        device_id = f"{norm_where}{BUS_ROUTING}{norm_if}" if norm_if else norm_where
        raw_sub_id = cfg.get("subentry_id")
        subentry_id = str(raw_sub_id) if raw_sub_id else None
        return MyHOMEThermoPumpBinarySensor(
            hass=hass,
            name=name,
            entity_name=entity_name,
            icon=icon,
            device_id=device_id,
            where=norm_where,
            actuator=actuator,
            interface=norm_if,
            device_class=str(device_class),
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            subentry_id=subentry_id,
        )

    def thermo_pump_known_keys(ctx: DeviceContext) -> list[str]:
        norm_where, _zone, _act, norm_if = parse_thermo_actuator_where(
            ctx.address.clean_where, ctx.address.interface
        )
        pump_key = f"{norm_where}{BUS_ROUTING}{norm_if}" if norm_if else norm_where
        bus_key = norm_if or "local"
        return [
            k
            for k in (
                ctx.key,
                f"4-{ctx.address.clean_key}",
                ctx.config_id or "",
                f"thermo_pump:{pump_key}",
                f"thermo_pump_bs_bus:{bus_key}",
            )
            if k
        ]

    def thermo_pump_bus_address(message: Any) -> Address | None:
        dim20_target = thermo_pump_dim20_target(message)
        if dim20_target is not None:
            pump_id, iface = dim20_target
            return Address(f"4-0#{pump_id}", iface)
        call = thermo_pump_call_info(message)
        if call is not None and call[2] is not None:
            return Address(f"4-0#{call[2]}", call[3])
        return None

    def thermo_pump_route_keys(message: Any, address: Address | None) -> list[str]:
        dim20_target = thermo_pump_dim20_target(message)
        if dim20_target is not None:
            pump_id, iface = dim20_target
            pump_key = f"0#{pump_id}{BUS_ROUTING}{iface}" if iface else f"0#{pump_id}"
            return [f"thermo_pump:{pump_key}"]
        call = thermo_pump_call_info(message)
        if call is not None:
            _active, _calling_zone, call_pump, call_iface = call
            if call_pump is not None:
                pump_key = (
                    f"0#{call_pump}{BUS_ROUTING}{call_iface}"
                    if call_iface
                    else f"0#{call_pump}"
                )
                return [f"thermo_pump:{pump_key}"]
            return [f"thermo_pump_bs_bus:{call_iface or 'local'}"]
        return []

    # ── WHO 18: load-control actuators (F522 / F523, Dimension 71, 71#0..763#0) ──
    def _who18_load_control_config(norm: str) -> tuple[str | None, dict[str, Any]]:
        """Return ``(cfg_key, cfg)`` for a WHO=18 YAML entry matching ``norm``, or ``(None, {})``."""
        for cand_key in (f"18-{norm}", f"18-{norm}#0", norm, f"{norm}#0"):
            raw_cfg = configured.get(cand_key)
            if isinstance(raw_cfg, Mapping) and str(raw_cfg.get(CONF_WHO) or "") == "18":
                return cand_key, dict(raw_cfg)
        for cfg_key, raw_cfg in configured.items():
            if not isinstance(raw_cfg, Mapping) or str(raw_cfg.get(CONF_WHO) or "") != "18":
                continue
            if normalize_load_control_where(raw_cfg.get(CONF_WHERE, cfg_key)) == norm:
                return str(cfg_key), dict(raw_cfg)
        return None, {}

    def who18_load_control_registry_address(entry: Any) -> Address | None:
        classified = _classify_registry_entry(entry, gateway.mac, mac, configured=configured)
        if classified is None or classified[0] != "18":
            return None
        norm = normalize_load_control_where(classified[1])
        return Address(norm) if norm is not None else None

    def duplicate_load_control(entry: Any, ctx: DeviceContext) -> bool:
        norm = ctx.address.clean_where
        return norm in ctx_discovery["18"].known or f"load_control:{norm}" in ctx_discovery["18"].known

    def accept_load_control(ctx: DeviceContext) -> bool:
        if getattr(gateway, "is_zigbee_address_family", False) is True:
            return False
        if ctx.source == "yaml":
            return str(ctx.cfg.get(CONF_WHO) or "") == "18"
        return True

    def build_load_control(ctx: DeviceContext) -> MyHOMELoadControlBinarySensor | None:
        norm = normalize_load_control_where(ctx.address.clean_where)
        if norm is None:
            return None
        if isinstance(ctx.cfg, Mapping) and str(ctx.cfg.get(CONF_WHO) or "") == "18":
            cfg: dict[str, Any] = dict(ctx.cfg)
        else:
            _, cfg = _who18_load_control_config(norm)
        name = resolve_load_control_device_name(
            hass,
            config_entry.entry_id,
            str(gateway.mac),
            norm,
            cfg.get(CONF_NAME),
        )
        raw_entity_name = cfg.get(CONF_ENTITY_NAME)
        entity_name = str(raw_entity_name) if raw_entity_name is not None else None
        raw_cls = cfg.get(CONF_DEVICE_CLASS) or cfg.get("device_class")
        device_class = (
            BinarySensorDeviceClass(str(raw_cls))
            if raw_cls is not None and str(raw_cls) in BinarySensorDeviceClass._value2member_map_
            else BinarySensorDeviceClass.PROBLEM
        )
        manufacturer = str(cfg.get(CONF_MANUFACTURER) or "BTicino")
        model = str(cfg.get(CONF_DEVICE_MODEL) or "Load Control Actuator")
        sensor = MyHOMELoadControlBinarySensor(
            hass=hass,
            name=name,
            entity_name=entity_name,
            device_id=norm,
            where=norm,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            device_class=device_class,
        )
        if ctx.registry_entry is not None:
            sensor._attr_unique_id = ctx.registry_entry.unique_id
        return sensor

    def load_control_known_keys(ctx: DeviceContext) -> list[str]:
        norm = normalize_load_control_where(ctx.address.clean_where) or ctx.address.clean_where
        cfg_key, _ = _who18_load_control_config(norm)
        return [
            k
            for k in dict.fromkeys(
                (
                    ctx.key,
                    norm,
                    f"{norm}#0",
                    f"18-{norm}",
                    ctx.config_id or "",
                    cfg_key or "",
                    f"load_control:{norm}",
                )
            )
            if k
        ]

    def load_control_subscribe_keys(ctx: DeviceContext) -> list[str]:
        norm = normalize_load_control_where(ctx.address.clean_where) or ctx.address.clean_where
        return [f"load_control:{norm}"]

    def load_control_bus_address(message: Any) -> Address | None:
        if getattr(gateway, "is_zigbee_address_family", False) is True:
            return None
        if parse_actuator_status(message) is None:
            return None
        norm = extract_load_control_where(message)
        return Address(norm) if norm is not None else None

    def load_control_route_keys(message: Any, address: Address | None) -> list[str]:
        norm = extract_load_control_where(message)
        return [f"load_control:{norm}"] if norm is not None else []

    def motion_bus_address(message: Any) -> Address | None:
        if _is_zigbee_motion_keepalive(message):
            zb_where = effective_message_where(message, address_family="zigbee") or ""
            if (
                zb_where
                and not is_broadcast_where(zb_where)
                and not zb_where.startswith("#")
                and (
                    any(k in ctx_discovery["1"].known for k in _motion_spellings(zb_where))
                    or _is_zigbee_inventory_motion_sensor(gateway, zb_where)
                )
            ):
                return Address(zb_where, None)
            return None
        return _motion_address(message)

    common = dict(hass=hass, config_entry=config_entry, async_add_entities=async_add_entities, platform=PLATFORM)
    ctx_discovery["25"] = PlatformDiscovery(
        who="25", event_type=OWNDryContactEvent, build=build_dry_contact,
        registry_address=registry_address("25"), reject_registry_entry=duplicate, accept=yaml_who(25),
        known_keys=known_keys, route_keys=route_keys, address=_contact_address,
        peer_spellings=_contact_peer_spellings, **common,  # type: ignore
    )
    ctx_discovery["9"] = PlatformDiscovery(
        who="9", event_type=OWNAuxEvent, build=build_auxiliary,
        registry_address=registry_address("9"), reject_registry_entry=duplicate, accept=yaml_who(9),
        known_keys=known_keys, route_keys=route_keys, address=_aux_address, **common,  # type: ignore
    )
    ctx_discovery["1"] = PlatformDiscovery(
        who="1", event_type=OWNLightingEvent, build=build_motion,
        registry_address=registry_address("1"), reject_registry_entry=duplicate,
        accept=yaml_who(1, BinarySensorDeviceClass.MOTION),
        known_keys=known_keys, subscribe_keys=motion_subscribe_keys,
        route_keys=motion_route_keys, address=motion_bus_address,
        peer_spellings=_motion_peer_spellings,
        on_general=anonymous_sensor_reply, **common,  # type: ignore
    )
    ctx_discovery["4"] = PlatformDiscovery(
        who="4", event_type=None, build=build_thermo_pump,
        announce=False, general_is_device=True,
        registry_address=who4_pump_registry_address, reject_registry_entry=stale_thermo_pump,
        accept=lambda ctx: ctx.source != "bus" and str(ctx.cfg.get(CONF_WHO) or "") == "4",
        known_keys=thermo_pump_known_keys, route_keys=thermo_pump_route_keys,
        address=thermo_pump_bus_address,
        yaml_device_id=lambda address: f"4-{address.clean_key}", **common,  # type: ignore
    )
    ctx_discovery["18"] = PlatformDiscovery(
        who="18", event_type=OWNEnergyEvent, build=build_load_control,
        announce=False,
        registry_address=who18_load_control_registry_address,
        reject_registry_entry=duplicate_load_control,
        accept=accept_load_control,
        known_keys=load_control_known_keys,
        subscribe_keys=load_control_subscribe_keys,
        route_keys=load_control_route_keys,
        address=load_control_bus_address,
        **common,  # type: ignore[arg-type]
    )

    entities: list[Entity] = []
    for discovery in ctx_discovery.values():
        entities.extend(discovery.start(listen=False, add=False))
    if entities:
        if _supports_config_subentry_id(async_add_entities):
            by_subentry: defaultdict[str | None, list[Entity]] = defaultdict(list)
            for ent in entities:
                by_subentry[getattr(ent, "_subentry_id", None)].append(ent)
            add_cb = cast(Any, async_add_entities)
            for sub_id, group in by_subentry.items():
                if sub_id is None:
                    async_add_entities(group)
                else:
                    add_cb(group, config_subentry_id=sub_id)
        else:
            async_add_entities(entities)

    @callback
    def _handle_binary_sensor_message(msg: typing.Any) -> None:
        """Forward incoming bus messages to binary sensor entities."""
        for discovery in ctx_discovery.values():
            discovery.handle_message(msg)

    config_entry.async_on_unload(
        async_dispatcher_connect(hass, f"myhome_message_{mac}", _handle_binary_sensor_message)
    )
    return True  # type: ignore


def _spellings(where: str) -> list[str]:
    """``0031`` may also appear as ``31``, ``04#4#1`` as ``04#4#01``, and a legacy ``25-0031`` as either."""
    head, dash, tail = where.partition("-")
    clean = tail if dash and head.isascii() and head.isdigit() and "-" not in tail else where
    base, sep, iface = clean.partition(BUS_ROUTING)
    norm_clean = normalize_where(clean)
    if sep:
        norm_base = normalize_where(base) or base
        norm_iface = (
            iface.zfill(2)
            if iface.isascii() and iface.isdigit() and 1 <= len(iface) <= 2 and int(iface) <= 15
            else iface
        )
        norm_clean = f"{norm_base}{BUS_ROUTING}{norm_iface}"
    return list(
        dict.fromkeys(
            k for k in (where, normalize_where(where), clean, normalize_where(clean), norm_clean) if k
        )
    )


def _contact_spellings(where: str) -> list[str]:
    """:func:`_spellings` of a WHO 25 contact, plus both ``31`` and ``301`` forms (a WHERE or legacy ``25-`` id only)."""
    head, sep, _tail = where.rpartition("-")
    if sep and head != "25":
        return [where]
    keys = _spellings(where)
    return list(dict.fromkeys([*keys, *(alias for key in keys for alias in contact_where_aliases(key))]))


def _contact_peer_spellings(unique_id: str) -> list[str]:
    """Symmetric peer spellings for WHO 25 dry contacts (``301`` <-> ``31``, with or without ``-25-``)."""
    stem = _strip_class_suffix(unique_id)
    head, sep, where = stem.rpartition("-")
    if not sep or not head:
        return []
    # Only rewrite gateway-MAC or gateway-MAC + "-25" stems; never touch named YAML keys like "{mac}-gate-301-opening".
    if head.endswith("-25"):
        mac_part = head[:-3]
        if not mac_part or "-" in mac_part:
            return []
        alt_heads = (head, mac_part)
    elif "-" not in head:
        alt_heads = (head, f"{head}-25")
    else:
        return []
    aliases = contact_where_aliases(where)
    suffix = unique_id[len(stem) :]
    peers = [
        f"{h}-{alias}{suffix}"
        for h in alt_heads
        for alias in aliases
        if f"{h}-{alias}{suffix}" != unique_id
    ]
    return list(dict.fromkeys(peers))


def _motion_peer_spellings(unique_id: str) -> list[str]:
    """Symmetric peer spellings for WHO 1 motion sensors (``0004`` <-> ``04``, with or without ``-1-``)."""
    stem = _strip_class_suffix(unique_id)
    head, sep, where = stem.rpartition("-")
    if not sep or not head:
        return []
    if head.endswith("-1"):
        mac_part = head[:-2]
        if not mac_part or "-" in mac_part:
            return []
        alt_heads = (head, mac_part)
    elif "-" not in head:
        alt_heads = (head, f"{head}-1")
    else:
        return []
    aliases = _motion_spellings(where)
    suffix = unique_id[len(stem) :]
    return list(
        dict.fromkeys(
            f"{h}-{alias}{suffix}"
            for h in alt_heads
            for alias in aliases
            if f"{h}-{alias}{suffix}" != unique_id
        )
    )


def _motion_spellings(where: str) -> list[str]:
    """Spellings of a WHO 1 motion address, unifying Area-00 ``0001..0009`` with ``01..09``
    and symmetric ``#4#01`` <-> ``#4#1`` F422 interface spellings."""
    head, sep, _tail = where.rpartition("-")
    if sep and head != "1":
        return [where]
    keys = _spellings(where)
    extra: list[str] = []
    for key in keys:
        clean = key.split("-")[-1]
        base, has_iface, iface = clean.partition(BUS_ROUTING)
        iface_forms: tuple[str, ...] = ("",)
        if has_iface:
            if iface.isascii() and iface.isdigit() and 1 <= len(iface) <= 2 and int(iface) <= 15:
                iface_forms = tuple(dict.fromkeys((iface, iface.zfill(2), str(int(iface)))))
            else:
                iface_forms = (iface,)
        base_forms = [base]
        if base.isascii() and base.isdigit():
            if len(base) == 4 and base.startswith("000") and base[3] != "0":
                base_forms.append(base[2:])
            elif len(base) == 2 and base.startswith("0") and base[1] != "0":
                base_forms.append(f"00{base}")
        for b in base_forms:
            for iff in iface_forms:
                extra.append(f"{b}{BUS_ROUTING}{iff}" if has_iface else b)
    return list(dict.fromkeys([*keys, *extra]))


def _spellings_for(who: str) -> typing.Callable[[str], list[str]]:
    """The spellings of an address of ``who``: contacts carry 301/31 aliases and motion carries 0001..0009/01..09."""
    if str(who) == "25":
        return _contact_spellings
    if str(who) == "1":
        return _motion_spellings
    return _spellings


def dry_contact_config_keys(candidate: str) -> tuple[str, ...]:
    """Lookup keys in ``configured`` for a WHO 25 registry entry.

    Custom hyphenated YAML keys (such as ``gate-301``) are matched only under their
    exact key, never stripped to ``301`` or expanded to contact aliases.
    """
    head, sep, _tail = candidate.rpartition("-")
    if sep and head != "25":
        return (f"25-{candidate}", candidate)
    clean_candidate = candidate.split("-")[-1]
    contact_aliases = contact_where_aliases(clean_candidate)
    return tuple(
        dict.fromkeys(
            k
            for k in (
                f"25-{candidate}",
                candidate,
                *(f"25-{alias}" for alias in contact_aliases),
                clean_candidate,
                *contact_aliases,
                normalize_where(candidate),
                normalize_where(clean_candidate),
            )
            if k
        )
    )


def _first_config(configured: dict[str, Any], *keys: str) -> dict[str, Any]:
    for key in keys:
        cfg = configured.get(key)
        if cfg:
            return dict(cfg)
    return {}


def _motion_config_keys(candidate: str) -> tuple[str, ...]:
    """Config lookup keys for a WHO 1 motion sensor across canonical and raw spellings."""
    norm = binary_sensor_canonical_where("1", candidate)
    return tuple(
        dict.fromkeys(
            k
            for s in (norm, candidate, *_motion_spellings(candidate))
            if s
            for k in (f"1-{s}", s)
        )
    )


def binary_sensor_canonical_where(who: str, where: str) -> str:
    """Return canonical WHERE key for binary sensor options without normalizing WHO=9."""
    raw = str(where).removeprefix(f"{who}-")
    if str(who) == "9":
        return raw
    if str(who) == "18":
        return normalize_load_control_where(raw) or raw.removesuffix("#0")
    base, sep, iface = raw.partition(BUS_ROUTING)
    if str(who) == "25" and base.isascii() and base.isdigit():
        norm_base = base.lstrip("0") or "0"
    else:
        norm_base = normalize_where(base) or base
        if str(who) == "1":
            norm_base = canonical_point_spelling(norm_base)
    if sep:
        norm_iface = (
            iface.zfill(2)
            if iface.isascii() and iface.isdigit() and 1 <= len(iface) <= 2 and int(iface) <= 15
            else iface
        )
        combined = f"{norm_base}{BUS_ROUTING}{norm_iface}"
    else:
        combined = norm_base
    return canonical_contact_where(combined) if str(who) == "25" else combined


def binary_sensor_option_key(who: str, where: str) -> str:
    """Return the ``inverted_binary_sensors`` option key ``"{who}-{canonical_where}"``."""
    return f"{who}-{binary_sensor_canonical_where(who, where)}"


def resolve_binary_sensor_inverted(
    config_entry: Any,
    who: str,
    where: str,
    cfg: Mapping[str, Any] | None = None,
) -> bool:
    """Resolve effective ``inverted`` polarity (UI options override YAML ``inverted``)."""
    options = getattr(config_entry, "options", None)
    if isinstance(options, Mapping):
        stored = options.get(CONF_INVERTED_BINARY_SENSORS)
        if isinstance(stored, Mapping):
            opt_key = binary_sensor_option_key(who, where)
            if opt_key in stored:
                return bool(stored[opt_key])
            if str(who) == "25":
                padded = padded_contact_where(binary_sensor_canonical_where(who, where))
                legacy_key = f"25-{padded}"
                if legacy_key in stored:
                    return bool(stored[legacy_key])
    return bool(cfg.get(CONF_INVERTED, False)) if cfg else False


def _strip_class_suffix(candidate: str) -> str:
    for suffix in ALL_DEVICE_CLASS_SUFFIXES:
        if candidate.endswith(suffix):
            return candidate[: -len(suffix)]
    return candidate


def _strip_mac_prefix(unique_id: str, *macs: str) -> str:
    """Strip a leading ``{mac}-`` prefix case-insensitively (colon or compact hex form)."""
    uid_lower = unique_id.lower()
    candidates: list[str] = []
    for m in macs:
        if not m:
            continue
        candidates.append(m)
        compact = m.replace(":", "").replace("-", "")
        if compact and compact != m:
            candidates.append(compact)
    for mac_cand in candidates:
        prefix = f"{mac_cand.lower()}-"
        if uid_lower.startswith(prefix):
            return unique_id[len(prefix) :]
    return unique_id


_FOREIGN_MAC_PREFIX_RE = re.compile(
    r"^(?:"
    r"[0-9a-f]{2}(?::[0-9a-f]{2}){7}|"
    r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}|"
    r"[0-9a-f]{2}(?:-[0-9a-f]{2}){7}|"
    r"[0-9a-f]{2}(?:-[0-9a-f]{2}){5}|"
    r"[0-9a-f]{16}|"
    r"[0-9a-f]{12}"
    r")-",
    re.ASCII | re.IGNORECASE,
)


def _is_configured_symbolic_who_key(
    who: str,
    raw_with_who: str,
    configured: Mapping[str, Any] | None,
) -> bool:
    """Return True when ``"{who}-{rem}"`` is a symbolic (non-numeric) key present in ``configured``."""
    if not configured or not raw_with_who.startswith(f"{who}-"):
        return False
    rem = raw_with_who[len(who) + 1 :]
    rem_where = Address.from_device_id(rem).where
    if not rem_where or (rem_where.isascii() and rem_where.isdigit()):
        return False
    addr = Address.from_device_id(raw_with_who)
    return raw_with_who in configured or addr.where in configured


def classify_binary_sensor_registry_entry(
    entry: Any,
    gateway_mac: str,
    entry_mac: str,
    *,
    configured: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """``(who, candidate id)`` of a registry entry, from its unique id or device class.

    WHO=4 zone-0 pumps (``4-0#N``) first, then auxiliary channels (an aux channel
    may carry the motion class), then dry contacts, then motion sensors.
    """
    unique_id = str(entry.unique_id or "")
    after_mac = _strip_mac_prefix(unique_id, gateway_mac, entry_mac)
    if (gateway_mac or entry_mac) and after_mac == unique_id and _FOREIGN_MAC_PREFIX_RE.match(unique_id):
        return None
    if after_mac.startswith("4-0#"):
        return "4", _strip_class_suffix(after_mac[2:])
    if after_mac.startswith("9-"):
        clean_rem = _strip_class_suffix(after_mac[2:])
        full_cand = f"9-{clean_rem}"
        if _is_configured_symbolic_who_key("9", full_cand, configured):
            return "9", full_cand
        return "9", clean_rem
    if after_mac.startswith("18-"):
        rem = after_mac[3:]
        if rem.endswith("-load-control"):
            return "18", rem[: -len("-load-control")]
        if rem.endswith("-problem") or entry.original_device_class == BinarySensorDeviceClass.PROBLEM:
            cand_18 = normalize_load_control_where(rem.removesuffix("-problem"))
            if cand_18 is not None:
                return "18", cand_18
    if (
        after_mac.startswith("25-")
        or entry.original_device_class in (
            BinarySensorDeviceClass.OPENING,
            BinarySensorDeviceClass.DOOR,
            BinarySensorDeviceClass.GARAGE_DOOR,
            BinarySensorDeviceClass.WINDOW,
            BinarySensorDeviceClass.MOVING,
        )
        or any(unique_id.endswith(s) for s in ALL_DEVICE_CLASS_SUFFIXES if s != "-motion")
    ):
        if after_mac.startswith("25-"):
            clean_rem = _strip_class_suffix(after_mac[3:])
            full_cand = f"25-{clean_rem}"
            if _is_configured_symbolic_who_key("25", full_cand, configured):
                return "25", full_cand
            return "25", clean_rem
        return "25", _strip_class_suffix(after_mac)
    if unique_id.endswith("-motion") or entry.original_device_class == BinarySensorDeviceClass.MOTION:
        where = after_mac.removesuffix("-motion")
        if where.startswith("1-") and not _is_configured_symbolic_who_key("1", where, configured):
            return "1", where[2:]
        return "1", where
    return None


_classify_registry_entry = classify_binary_sensor_registry_entry


def _primary(where: str) -> str:
    clean = where.split("-")[-1]
    return normalize_where(where) or normalize_where(clean) or clean


_bus_interface_from_message = bus_interface_from_message


def _contact_address(message) -> Address | None:  # type: ignore
    # An F455 pads the contact number (301), every other gateway and the WHO 25 PDF do not (31).
    # OWNd leaves F422 routing (``301#4#01``) in ``where_param == ["4", "01"]`` for WHO 25.
    if not message.where:
        return None
    valid_iface, interface = _bus_interface_from_message(message)
    if not valid_iface:
        return None
    return Address(canonical_contact_where(_primary(str(message.where))), interface)


def _aux_address(message) -> Address | None:  # type: ignore
    if not message.channel:
        return None
    raw_params = where_param(message)
    if isinstance(raw_params, (list, tuple)) and raw_params:
        return None
    return Address(str(message.channel))


def _is_zigbee_motion_keepalive(message: Any) -> bool:
    """Return True when ``message`` is a ZigBee WHO=1 WHAT 32 occupancy keepalive."""
    return getattr(message, "is_zigbee", False) is True and (
        getattr(message, "is_toggle", False) is True
        or getattr(message, "what", None) in (32, "32")
    )


def _is_zigbee_inventory_motion_sensor(gateway: Any, zb_where: str) -> bool:
    """Return True when ``gateway.zigbee_inventory`` marks ``zb_where`` as 259/268/269/270."""
    zb_parts = parse_zigbee_where(zb_where, address_family="zigbee")
    if zb_parts is None:
        return False
    products = getattr(getattr(gateway, "zigbee_inventory", None), "products", None)
    units = (
        products.get(zb_parts[0], {}).get("units")
        if isinstance(products, dict)
        else None
    )
    unit_rec = units.get(zb_parts[1]) if isinstance(units, dict) else None
    return (
        isinstance(unit_rec, dict)
        and unit_rec.get("dev_id") in ZIGBEE_MOTION_DEV_IDS
    )


def _motion_address(message) -> Address | None:  # type: ignore
    """Motion / PIR frames of a WHO=1 sensor; ``None`` for anything else on WHO=1."""
    # Do not check ``message.is_sensor`` here: OWNLightingEvent.is_sensor is also True
    # for WHO 1 illuminance (DIMENSION 6 / MESSAGE_TYPE_ILLUMINANCE), which is owned by
    # sensor.py; matching it here spawns a phantom Motion Sensor that races with the
    # Illuminance device name and queues unsolicited PIR sensitivity/timeout polls.
    is_motion = (
        getattr(message, "motion", False) is True
        or getattr(message, "message_type", None) in (MESSAGE_TYPE_MOTION, MESSAGE_TYPE_MOTION_TIMEOUT, MESSAGE_TYPE_PIR_SENSITIVITY)
        or getattr(message, "dimension", None) in (5, 7)
        or getattr(message, "_state", None) == 34
        or is_motion_end(message)
    )
    raw_where = getattr(message, "where", None)
    if getattr(message, "is_zigbee", False) is True:
        zb_where = getattr(message, "zigbee_where", None)
        zb_str = str(zb_where).strip() if isinstance(zb_where, str) and zb_where else ""
        if (
            not is_motion
            or not zb_str
            or is_broadcast_where(zb_str)
            or zb_str.startswith("#")
        ):
            return None
        return Address(zb_str, None)
    where_str = str(raw_where).strip() if raw_where is not None else ""
    if not is_motion or not where_str:
        return None
    valid_iface, interface = _bus_interface_from_message(message)
    if not valid_iface:
        return None
    return Address(canonical_point_spelling(_primary(where_str)), interface)


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:  # type: ignore
    runtime = config_entry.runtime_data

    if PLATFORM not in runtime.platforms:
        return True

    _configured_binary_sensors = runtime.platforms[PLATFORM]

    for _binary_sensor in list(_configured_binary_sensors.keys()):
        del runtime.platforms[PLATFORM][_binary_sensor]


def cleanup_removed_binary_sensor_options(
    hass: HomeAssistant | None,
    entry: ConfigEntry | None,
    who: str,
    where: str,
) -> None:
    """Idempotently drop persisted polarity option for a deleted dry contact or aux channel."""
    if (
        entry is None
        or not isinstance(getattr(entry, "entry_id", None), str)
        or hass is None
        or not hasattr(hass, "config_entries")
        or str(who) not in ("25", "9")
    ):
        return
    options = dict(getattr(entry, "options", None) or {})
    stored = options.get(CONF_INVERTED_BINARY_SENSORS)
    if not isinstance(stored, Mapping):
        return
    opt_key = binary_sensor_option_key(str(who), str(where))
    keys_to_drop = {opt_key}
    if str(who) == "25":
        padded = padded_contact_where(binary_sensor_canonical_where("25", str(where)))
        keys_to_drop.add(f"25-{padded}")
    if any(k in stored for k in keys_to_drop):
        updated = {k: v for k, v in stored.items() if k not in keys_to_drop}
        if updated:
            options[CONF_INVERTED_BINARY_SENSORS] = updated
        else:
            options.pop(CONF_INVERTED_BINARY_SENSORS, None)
        if (
            not callable(getattr(hass.config_entries, "async_get_entry", None))
            or hass.config_entries.async_get_entry(entry.entry_id) is not None
        ):
            hass.config_entries.async_update_entry(entry, options=options)


class _MyHOMEInvertibleBinarySensor(MyHOMEEntity, BinarySensorEntity):
    """Shared base for WHO=25 dry contacts and WHO=9 auxiliary binary sensors."""

    _name_from_device_class = True
    _inverted: bool
    _raw_is_on: bool | None

    async def async_restore_last_state(self, last_state: typing.Any) -> None:
        """Restore binary sensor state and reconstruct raw contact polarity."""
        if (
            self._raw_is_on is None
            and last_state is not None
            and last_state.state not in ("unknown", "unavailable")
        ):
            restored_on = last_state.state == "on"
            self._attr_is_on = restored_on
            self._raw_is_on = restored_on != self._inverted

    @callback
    def set_inverted(self, inverted: bool) -> None:
        """Update contact inversion polarity and recompute live state."""
        self._inverted = inverted
        if self._raw_is_on is not None:
            self._attr_is_on = self._raw_is_on != self._inverted
        self._publish_state()

    @callback
    def _handle_inverted_signal(
        self, who: str, canonical_where: str, inverted: bool
    ) -> None:
        """Apply an invert-state toggle targeting this contact."""
        if (
            who == self._who
            and canonical_where == binary_sensor_canonical_where(self._who, self._where)
        ):
            self.set_inverted(inverted)

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self._register_entity_ref(self._attr_device_class)  # type: ignore
        target_hass = self.hass or self._hass
        if target_hass is not None:
            gw_mac = str(self._gateway_handler.mac)
            self.async_on_remove(
                async_dispatcher_connect(
                    target_hass,
                    SIGNAL_BINARY_SENSOR_INVERTED.format(gw_mac),
                    self._handle_inverted_signal,
                )
            )
            async_dispatcher_send(
                target_hass,
                SIGNAL_NEW_BINARY_SENSOR.format(gw_mac),
                {
                    "who": self._who,
                    "where": self._where,
                    "device_id": self._device_id,
                    "name": self._device_name,
                    "manufacturer": self._manufacturer,
                    "model": self._model,
                    "inverted": self._inverted,
                },
            )
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        """When entity is removed from hass."""
        self._unregister_entity_ref(self._attr_device_class)  # type: ignore

    async def async_removed_from_registry(self) -> None:
        """Drop device fault issues, inverted option, and companion invert switch on manual deletion."""
        await super().async_removed_from_registry()
        entry = getattr(self._gateway_handler, "config_entry", None)
        target_hass = self.hass or self._hass
        cleanup_removed_binary_sensor_options(target_hass, entry, self._who, self._where)
        prune_companions_for_removed_entity(self)

    @callback
    def handle_event(self, message: typing.Any) -> None:
        """Handle an event message."""
        LOGGER.debug(
            "%s %s",
            self._gateway_handler.log_id,
            message.human_readable_log,
        )
        self._raw_is_on = bool(message.is_on)
        self._attr_is_on = self._raw_is_on != self._inverted
        self._publish_state()


class MyHOMEDryContact(_MyHOMEInvertibleBinarySensor):
    def __init__(  # type: ignore
        self,
        hass,
        name: str,
        entity_name: str | None,
        device_id: str,
        who: str,
        where: str,
        inverted: bool,
        device_class: str,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
    ):
        norm_where = normalize_where(where) or where
        super().__init__(
            hass=hass,
            name=name,
            platform=PLATFORM,
            device_id=device_id,
            who=who,
            where=norm_where,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            entity_name=entity_name,
        )

        self._inverted = inverted
        self._raw_is_on = None

        self._attr_device_class = device_class  # type: ignore

        self._attr_unique_id = f"{gateway.mac}-{self._device_id}-{self._attr_device_class}"

        self._attr_is_on = False
        sensor_attr = f"({self._where[0]}){self._where[1:]}" if self._where else ""
        self._attr_extra_state_attributes = {"Sensor": sensor_attr}

    async def async_update(self) -> None:
        """Update the entity.

        Only used by the generic entity update service.
        """
        await self._gateway_handler.send_status_request(
            OWNDryContactCommand.status(binary_sensor_canonical_where("25", self._where))
        )


class MyHOMEAuxiliary(_MyHOMEInvertibleBinarySensor):
    def __init__(  # type: ignore
        self,
        hass,
        name: str,
        entity_name: str | None,
        device_id: str,
        who: str,
        where: str,
        inverted: bool,
        device_class: str | None,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
    ):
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
            entity_name=entity_name,
        )

        self._inverted = inverted
        self._raw_is_on = None

        self._attr_device_class = device_class  # type: ignore
        if not device_class and not entity_name:
            self._attr_name = None  # no class to name it after: the entity is the device

        if self._attr_device_class:
            self._attr_unique_id = f"{gateway.mac}-{self._device_id}-{self._attr_device_class}"
        else:
            self._attr_unique_id = f"{gateway.mac}-{self._device_id}"

        self._attr_is_on = False
        self._attr_extra_state_attributes = {"Auxiliary channel": self._where}

    async def async_update(self) -> None:
        """AUX sensors are read only and cannot be queried, no async_update implementation."""


class MyHOMEMotionSensor(MyHOMEEntity, BinarySensorEntity):
    _name_from_device_class = True

    def __init__(  # type: ignore
        self,
        hass,
        name: str,
        entity_name: str | None,
        device_id: str,
        who: str,
        where: str,
        inverted: bool,
        device_class: str,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
        timeout: int | None = None,
        subentry_id: str | None = None,
    ):
        norm_where = binary_sensor_canonical_where("1", where) or where
        super().__init__(
            hass=hass,
            name=name,
            platform=PLATFORM,
            device_id=device_id,
            who=who,
            where=norm_where,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            entity_name=entity_name,
        )

        self._inverted = inverted
        # Store as metadata only (not ``_subentry_id``): WHO=1 devices (``{mac}-1-{where}``)
        # are shared across motion, illuminance, and optional #777 lights, so all WHO=1
        # entities stay on the parent gateway config entry (``config_subentry_id=None``)
        # to comply with HA 2026.10+ single-subentry-per-device ownership.
        self._motion_subentry_id: str | None = subentry_id
        self._timeout_override: timedelta | None = (
            timedelta(seconds=timeout) if timeout is not None else None
        )
        self._attr_force_update = False
        self._last_updated: datetime | None = None
        self._last_motion_at: datetime | None = None
        self._cleared_by_timeout_at: datetime | None = None
        self._last_timeout_query_at: datetime | None = None
        self._supports_motion_end: bool = False
        self._timeout = DEFAULT_MOTION_TIMEOUT
        self._timeout_unsub: CALLBACK_TYPE | None = None

        self._attr_device_class = device_class  # type: ignore

        self._attr_unique_id = f"{gateway.mac}-{self._device_id}-{self._attr_device_class}"
        self._attr_should_poll = False
        self._attr_is_on = self._inverted
        where_base, has_iface, iface_str = str(self._where).partition(BUS_ROUTING)
        addr_attrs = extra_where_attributes(
            where_base,
            iface_str if has_iface and iface_str else None,
            gateway,
        )
        self._attr_extra_state_attributes = {
            **addr_attrs,
            "Timeout": (
                self._timeout_override.total_seconds()
                if self._timeout_override is not None
                else self._timeout.total_seconds()
            ),
        }
        if not self._is_zigbee:
            self._attr_extra_state_attributes["Sensitivity"] = PIR_SENSITIVITY[1]

    @property
    def _effective_timeout(self) -> timedelta:
        """Hold duration before fallback clear (explicit override wins over Dim 7 and safety hold)."""
        if self._timeout_override is not None:
            return self._timeout_override
        if self._supports_motion_end:
            return max(self._timeout, MOTION_END_SAFETY_TIMEOUT)
        return self._timeout

    @callback
    def _cancel_timeout_timer(self) -> None:
        """Cancel any pending motion-clear timer."""
        if self._timeout_unsub is not None:
            self._timeout_unsub()
            self._timeout_unsub = None

    @callback
    def _schedule_timeout_timer(self, delay_seconds: float | None = None) -> None:
        """Schedule (or reschedule) the fallback off-timer."""
        self._cancel_timeout_timer()
        target_hass = self.hass or self._hass
        if target_hass is None:
            return
        delay = max(
            0.0,
            self._effective_timeout.total_seconds() if delay_seconds is None else delay_seconds,
        )
        self._timeout_unsub = async_call_later(
            target_hass,
            delay,
            HassJob(
                self._async_timeout_expired,
                f"myhome motion timeout {self._where}",
                cancel_on_shutdown=True,
            ),
        )

    @callback
    def _sync_active_timeout(self, now: datetime, *, schedule_on_expire: bool = False) -> None:
        """Clear immediately if the active hold has elapsed, otherwise re-arm for the remainder."""
        if self._attr_is_on == self._inverted or self._last_updated is None:
            return
        remaining = (self._last_updated + self._effective_timeout) - now
        if remaining <= timedelta(0):
            self._cancel_timeout_timer()
            self._attr_is_on = self._inverted
            self._last_updated = now
            self._cleared_by_timeout_at = now
            if schedule_on_expire:
                self.async_schedule_update_ha_state()
        else:
            self._schedule_timeout_timer(remaining.total_seconds())

    @callback
    def _write_motion_state(self, *, force_update: bool = False) -> None:
        """Publish the current motion sensor state to Home Assistant."""
        self._attr_force_update = force_update
        try:
            self.async_write_ha_state()
        except Exception as err:
            LOGGER.debug("Direct state write deferred for %s: %s", self._where, err)
            try:
                self.async_schedule_update_ha_state()
            except Exception as sched_err:
                LOGGER.debug("Scheduled state update skipped for %s: %s", self._where, sched_err)
        self._attr_force_update = False

    @callback
    def _async_timeout_expired(self, _now: Any = None) -> None:
        """Clear motion when the occupancy hold timer expires without WHAT 39 (#941)."""
        self._timeout_unsub = None
        if self._attr_is_on == self._inverted:
            return
        now = dt_util.utcnow()
        LOGGER.debug(
            "%s Motion sensor %s cleared after %ss timeout expiry",
            self._gateway_handler.log_id,
            self._where,
            self._effective_timeout.total_seconds(),
        )
        self._attr_is_on = self._inverted
        self._last_updated = now
        self._cleared_by_timeout_at = now
        self._write_motion_state()

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Persist configured polarity and learned Dim 7 timeout across reloads and restarts."""
        return RestoredExtraData(
            {
                "inverted": self._inverted,
                "timeout": self._timeout.total_seconds(),
            }
        )

    async def async_restore_last_state(self, last_state: typing.Any) -> None:
        """Restore motion sensor state, polarity, learned timeout, and remaining hold timer."""
        if last_state is not None and last_state.state not in ("unknown", "unavailable"):
            self._last_updated = last_state.last_updated
            extra_dict: Mapping[str, Any] = {}
            if self.hass is not None and self.entity_id:
                extra_data = await self.async_get_last_extra_data()
                if extra_data is not None:
                    extra_dict = extra_data.as_dict()
            extra_inverted = extra_dict.get("inverted")
            prev_inverted = (
                extra_inverted if isinstance(extra_inverted, bool) else self._inverted
            )
            attrs = getattr(last_state, "attributes", None)
            if isinstance(attrs, Mapping) and attrs.get("Supports motion end") is True:
                self._supports_motion_end = True
                self._attr_extra_state_attributes["Supports motion end"] = True
            if self._timeout_override is None:
                raw_timeout = extra_dict.get("timeout")
                if raw_timeout is None and isinstance(attrs, Mapping):
                    raw_timeout = attrs.get("Timeout")
                if (
                    isinstance(raw_timeout, (int, float))
                    and not isinstance(raw_timeout, bool)
                    and math.isfinite(raw_timeout)
                    and float(raw_timeout) > 0
                ):
                    self._timeout = timedelta(seconds=float(raw_timeout))
                    self._attr_extra_state_attributes["Timeout"] = (
                        self._timeout.total_seconds()
                    )
            raw_active = (last_state.state == STATE_ON) != prev_inverted
            self._attr_is_on = raw_active != self._inverted
            self._sync_active_timeout(dt_util.utcnow(), schedule_on_expire=True)

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self._register_entity_ref(self._attr_device_class)  # type: ignore
        self.async_on_remove(self._cancel_timeout_timer)
        await super().async_added_to_hass()
        if self._has_been_removed:
            self._sync_active_timeout(dt_util.utcnow(), schedule_on_expire=True)
            return
        if not self._is_zigbee:
            await self._gateway_handler.send_status_request(
                OWNLightingCommand.get_pir_sensitivity(self._where)
            )
            await self._gateway_handler.send_status_request(
                OWNLightingCommand.get_motion_timeout(self._where)
            )
            self._last_timeout_query_at = dt_util.utcnow()
            target_hass = self.hass or self._hass
            if target_hass is not None:
                async_dispatcher_send(
                    target_hass,
                    SIGNAL_NEW_MOTION_SENSOR.format(str(self._gateway_handler.mac)),
                    self._where,
                )

    async def async_will_remove_from_hass(self) -> None:
        """When entity is removed from hass."""
        self._cancel_timeout_timer()
        self._unregister_entity_ref(self._attr_device_class)  # type: ignore

    async def async_update(self) -> None:
        """Clear expired motion state or arm the timer for restored active state."""
        self._sync_active_timeout(dt_util.utcnow(), schedule_on_expire=True)

    @callback
    def _maybe_adapt_stale_timeout(self, now: datetime) -> None:
        """Adapt _timeout and re-query DIMENSION 7 if a WHAT 34 repeat arrives right after a timer clear."""
        if (
            self._timeout_override is not None
            or self._supports_motion_end
            or self._cleared_by_timeout_at is None
            or self._last_motion_at is None
        ):
            return
        since_clear = now - self._cleared_by_timeout_at
        observed_cycle = now - self._last_motion_at
        if timedelta(0) < since_clear <= STALE_TIMEOUT_RETRIGGER_WINDOW and observed_cycle > self._timeout:
            previous_timeout = self._timeout.total_seconds()
            self._timeout = observed_cycle + MOTION_TIMEOUT_GRACE
            self._attr_extra_state_attributes["Timeout"] = self._timeout.total_seconds()
            LOGGER.debug(
                "%s Motion sensor %s adapted timeout from %ss to %ss after post-clear retrigger",
                self._gateway_handler.log_id,
                self._where,
                previous_timeout,
                self._timeout.total_seconds(),
            )
            target_hass = self.hass or self._hass
            if (
                not self._is_zigbee
                and target_hass is not None
                and (
                    self._last_timeout_query_at is None
                    or (now - self._last_timeout_query_at) >= STALE_TIMEOUT_RETRIGGER_WINDOW
                )
            ):
                self._last_timeout_query_at = now
                target_hass.async_create_task(
                    self._gateway_handler.send_status_request(
                        OWNLightingCommand.get_motion_timeout(self._where)
                    )
                )

    @callback
    def handle_event(self, message: OWNLightingEvent) -> None:
        """Handle an event message."""
        motion_end = is_motion_end(message)
        motion_keepalive = self._is_zigbee and (
            getattr(message, "is_toggle", False) is True
            or getattr(message, "what", None) in (32, "32")
        )
        if (
            not motion_end
            and not motion_keepalive
            and message.message_type
            not in [
                MESSAGE_TYPE_MOTION,
                MESSAGE_TYPE_MOTION_TIMEOUT,
                MESSAGE_TYPE_PIR_SENSITIVITY,
            ]
        ):
            return True  # type: ignore

        LOGGER.debug(
            "%s %s",
            self._gateway_handler.log_id,
            message.human_readable_log,
        )
        now = dt_util.utcnow()
        if motion_end:
            # WHAT 39: the detector's occupancy timer ran out (#777).
            self._supports_motion_end = True
            self._attr_extra_state_attributes["Supports motion end"] = True
            self._cancel_timeout_timer()
            self._cleared_by_timeout_at = None
            self._attr_is_on = self._inverted
            self._last_updated = now
        elif motion_keepalive or (
            message.message_type == MESSAGE_TYPE_MOTION and message.motion
        ):
            is_active = True if motion_keepalive else bool(message.motion)
            self._maybe_adapt_stale_timeout(now)
            self._cleared_by_timeout_at = None
            self._attr_is_on = is_active != self._inverted
            self._last_updated = now
            self._last_motion_at = now
            self._schedule_timeout_timer()
        elif message.message_type == MESSAGE_TYPE_MOTION_TIMEOUT:
            if message.motion_timeout is not None:
                self._timeout = message.motion_timeout + MOTION_TIMEOUT_GRACE
                if self._timeout_override is not None:
                    self._attr_extra_state_attributes["Device timeout"] = (
                        message.motion_timeout.total_seconds()
                    )
                else:
                    self._attr_extra_state_attributes["Timeout"] = (
                        self._timeout.total_seconds()
                    )
                    self._sync_active_timeout(now)
        elif message.message_type == MESSAGE_TYPE_PIR_SENSITIVITY:
            if message.pir_sensitivity is not None and 0 <= message.pir_sensitivity < len(PIR_SENSITIVITY):
                self._attr_extra_state_attributes["Sensitivity"] = PIR_SENSITIVITY[message.pir_sensitivity]
        self._write_motion_state(force_update=True)


class MyHOMEThermoPumpBinarySensor(MyHOMEEntity, BinarySensorEntity):
    """Read-only binary sensor for a WHO=4 zone-0 circulation pump actuator (``0#1``..``0#9``).

    Tracks pump running state from Dimension 20 frames (``*#4*0#N*20*0/1##``) and
    active calling zones from ``WHAT 4001`` / ``4002`` pump demand calls
    (``*4*4001#Z*0#N##``, ``*4*4002#Z*0#N##``, ``*4*4002*Z##``, ``*4*4002*0#N##``).
    """

    _name_from_device_class = True
    _unrecorded_attributes = frozenset({"output_level"})

    def __init__(
        self,
        hass: HomeAssistant | None,
        name: str,
        entity_name: str | None,
        icon: str | None,
        device_id: str,
        where: str,
        actuator: str,
        interface: str | None,
        device_class: str | None,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
        subentry_id: str | None = None,
    ) -> None:
        super().__init__(
            hass=hass,
            name=name,
            platform=PLATFORM,
            device_id=device_id,
            who="4",
            where=where,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            entity_name=entity_name,
        )
        self._actuator = actuator
        self._interface = interface
        self._subentry_id = subentry_id
        self._full_where = (
            f"{self._where}{BUS_ROUTING}{self._interface}"
            if self._interface is not None
            else self._where
        )
        self._requesting_zones: set[int] = set()
        self._output_level: int | None = None
        if device_class:
            try:
                self._attr_device_class = BinarySensorDeviceClass(device_class)
            except ValueError:
                self._attr_device_class = BinarySensorDeviceClass.RUNNING
        else:
            self._attr_device_class = BinarySensorDeviceClass.RUNNING
        if icon is not None:
            self._attr_icon = icon
        self._attr_is_on = None
        interface_refused = self._interface is not None and (
            getattr(gateway, "interface_zone_request_refused", False) is True
        )
        self._poll_on_add = not interface_refused and not callable(
            getattr(gateway, "watch_zone_actuators", None)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return pump addressing, requesting zones, and optional proportional output."""
        attrs: dict[str, Any] = {
            "zone": 0,
            "pump": int(self._actuator),
            "actuator": int(self._actuator),
            "requesting_zones": sorted(self._requesting_zones),
        }
        if self._output_level is not None:
            attrs["output_level"] = self._output_level
        if self._interface is not None:
            attrs["Int"] = self._interface
        return attrs

    async def async_restore_last_state(self, last_state: State) -> None:
        """Restore pump ON/OFF state and (while ON) active requesting zones across restarts."""
        if (
            self._attr_is_on is None
            and last_state is not None
            and last_state.state not in ("unknown", "unavailable")
        ):
            self._attr_is_on = last_state.state == STATE_ON
            if self._attr_is_on and not self._requesting_zones:
                raw_zones = last_state.attributes.get("requesting_zones")
                if isinstance(raw_zones, (list, tuple)):
                    self._requesting_zones = {
                        z
                        for z in raw_zones
                        if isinstance(z, int) and not isinstance(z, bool) and 1 <= z <= 99
                    }

    async def async_added_to_hass(self) -> None:
        """Subscribe to gateway Dimension 20 polling and reconnect resyncs."""
        await super().async_added_to_hass()
        interface_refused = self._interface is not None and (
            getattr(self._gateway_handler, "interface_zone_request_refused", False)
            is True
        )
        if not interface_refused:
            self._watch_zone_actuators(self._full_where)

    async def async_update(self) -> None:
        """Request Dimension 20 status of this pump (``*#4*0#N*20##``) when forwarded."""
        if (
            self._interface is not None
            and getattr(self._gateway_handler, "interface_zone_request_refused", False)
            is True
        ):
            return
        frame = actuator_status_frame(self._gateway_handler, self._full_where)
        if frame is None:
            return
        cmd = cast(OWNCommand, OWNCommand.parse(frame))
        await self._gateway_handler.send_status_request(cmd)

    @callback
    def handle_event(self, message: OWNHeatingEvent | OWNHeatingCommand) -> None:
        """Update pump state from Dimension 20 frames or requesting zones from WHAT 4001/4002."""
        if getattr(message, "is_translation", None) is True:
            return

        dim20_target = thermo_pump_dim20_target(message)
        if dim20_target is not None:
            pump_id, iface = dim20_target
            if pump_id != self._actuator or iface != self._interface:
                return
            dim20_active = thermo_dim20_is_active(message)
            if dim20_active is None:
                return
            dim20_level = thermo_dim20_level(message)
            self._attr_is_on = dim20_active
            if dim20_level is not None:
                self._output_level = dim20_level
            elif self._output_level is not None:
                if dim20_active:
                    self._output_level = None
                else:
                    self._output_level = 0
            if not dim20_active:
                self._requesting_zones.clear()
            self._bus_state_complete = True
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            self._publish_state()
            return

        call = thermo_pump_call_info(message)
        if call is None:
            return
        active, calling_zone, call_pump, call_iface = call
        if call_iface != self._interface:
            return
        changed = False
        if active:
            if call_pump == self._actuator and calling_zone is not None:
                if calling_zone not in self._requesting_zones:
                    self._requesting_zones.add(calling_zone)
                    changed = True
        else:
            if call_pump is None and calling_zone is not None:
                if calling_zone in self._requesting_zones:
                    self._requesting_zones.discard(calling_zone)
                    changed = True
            elif call_pump == self._actuator:
                if calling_zone is not None:
                    if calling_zone in self._requesting_zones:
                        self._requesting_zones.discard(calling_zone)
                        changed = True
                elif self._requesting_zones:
                    self._requesting_zones.clear()
                    changed = True
        if changed:
            LOGGER.debug(
                "%s %s",
                self._gateway_handler.log_id,
                message.human_readable_log,
            )
            self._publish_state()


class MyHOMELoadControlBinarySensor(MyHOMEEntity, BinarySensorEntity):
    """WHO=18 Dimension 71 load-control actuator status (F522 / F523, ``71#0``..``763#0``).

    Reports ``is_on = True`` (Problem) when the actuator is disabled/shed by the
    load control unit (e.g. F521), and ``is_on = False`` (OK) when enabled.
    Exposes ``forced``, ``below_threshold`` (``bool`` when ``advanced=True``,
    ``None`` on non-sensing ``basic`` actuators such as F523), ``protection``,
    ``local_phase``, ``advanced``, and ``advanced_mode`` as state attributes.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self,
        hass: HomeAssistant | None,
        name: str,
        entity_name: str | None,
        device_id: str,
        where: str,
        manufacturer: str | None,
        model: str | None,
        gateway: MyHOMEGatewayHandler,
        device_class: BinarySensorDeviceClass = BinarySensorDeviceClass.PROBLEM,
    ) -> None:
        norm_where = normalize_load_control_where(where) or str(where).removesuffix("#0")
        norm_dev = normalize_load_control_where(device_id) or str(device_id).removesuffix("#0")
        super().__init__(
            hass=hass,
            name=name,
            platform=PLATFORM,
            device_id=norm_dev,
            who="18",
            where=norm_where,
            manufacturer=manufacturer or "BTicino",
            model=model or "Load Control Actuator",
            gateway=gateway,
            entity_name=entity_name,
            translation_key=None if entity_name else "load_disconnected",
        )
        if entity_name:
            self._attr_name = entity_name
        self._attr_device_class = device_class
        self._wire_where: str = wire_load_control_where(norm_where) or f"{norm_where}#0"
        self._attr_unique_id = f"{gateway.mac}-18-{norm_dev}-load-control"
        self._attr_is_on: bool | None = None
        self._status: LoadControlStatus | None = None
        self._poll_on_add = getattr(gateway, "supports_who18_actuator_commands", True) is not False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return Dimension 71 diagnostic flags and wire address."""
        attrs: dict[str, Any] = {"where": self._wire_where}
        if self._status is not None:
            attrs.update(
                {
                    "forced": self._status.forced,
                    "below_threshold": (
                        self._status.below_threshold if self._status.advanced else None
                    ),
                    "protection": self._status.protection,
                    "local_phase": self._status.local_phase,
                    "advanced": self._status.advanced,
                    "advanced_mode": self._status.advanced_mode,
                }
            )
        return attrs

    async def async_restore_last_state(self, last_state: State) -> None:
        """Restore last known disconnected state and Dimension 71 flags across restarts."""
        if (
            self._status is None
            and self._attr_is_on is None
            and last_state is not None
            and last_state.state not in ("unknown", "unavailable")
        ):
            disabled = last_state.state == STATE_ON
            self._attr_is_on = disabled
            attrs = last_state.attributes
            adv_flag = bool(attrs.get("advanced", False))
            below_raw = attrs.get("below_threshold")
            if all(
                isinstance(attrs.get(k), bool)
                for k in ("forced", "protection", "local_phase")
            ) and (isinstance(below_raw, bool) or (not adv_flag and below_raw is None)):
                adv_mode = attrs.get("advanced_mode")
                if not isinstance(adv_mode, str) or not adv_mode:
                    adv_mode = "advanced" if adv_flag else "basic"
                self._status = LoadControlStatus(
                    disabled=disabled,
                    forced=bool(attrs["forced"]),
                    below_threshold=below_raw if isinstance(below_raw, bool) else False,
                    protection=bool(attrs["protection"]),
                    local_phase=bool(attrs["local_phase"]),
                    advanced=adv_flag,
                    advanced_mode=adv_mode,
                    advanced_raw=1 if adv_flag else 0,
                )

    async def async_added_to_hass(self) -> None:
        """Announce this actuator to the button platform and start lifecycle."""
        self._register_entity_ref("load-control")
        target_hass = self.hass or self._hass
        if target_hass is not None:
            gw_mac = str(self._gateway_handler.mac)
            async_dispatcher_send(
                target_hass,
                SIGNAL_NEW_LOAD_CONTROL_ACTUATOR.format(gw_mac),
                {
                    "who": "18",
                    "where": self._where,
                    "device_id": self._device_id,
                    "name": self._live_device_name,
                    "manufacturer": self._manufacturer,
                    "model": self._model,
                },
            )
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        """Clean up runtime entity reference on removal."""
        self._unregister_entity_ref("load-control")

    async def async_removed_from_registry(self) -> None:
        """Prune companion Enable / Force / End force buttons when deleted."""
        await super().async_removed_from_registry()
        prune_companions_for_removed_entity(self)

    async def async_update(self) -> None:
        """Request Dimension 71 status (``*#18*7N#0*71##``) when supported by the gateway."""
        if getattr(self._gateway_handler, "live_supports_who18_actuator_commands", True) is False:
            return
        cmd = build_request_actuator_status(self._where)
        if cmd is not None:
            await self._gateway_handler.send_status_request(cmd)

    @callback
    def handle_event(self, message: OWNEnergyEvent) -> None:
        """Update disconnected state and flags from a Dimension 71 status event."""
        status = parse_actuator_status(message)
        if status is None:
            return
        LOGGER.debug(
            "%s %s",
            self._gateway_handler.log_id,
            getattr(message, "human_readable_log", str(message)),
        )
        self._status = status
        self._attr_is_on = status.disabled
        self._bus_state_complete = True
        self._publish_state()
