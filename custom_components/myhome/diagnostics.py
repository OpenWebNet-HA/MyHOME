"""Diagnostics support for MyHOME."""
from __future__ import annotations

import collections
import re
from collections.abc import Mapping
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_CODE, CONF_MAC, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .binary_sensor import classify_binary_sensor_registry_entry
from .capability_probe import frame_secrets, scrub_probe_reply
from .const import (
    BUS_ROUTING,
    CONF_ADVANCED_SHUTTER,
    CONF_COVER_TRAVEL_TIMES,
    CONF_DECODER_COMPANION,
    CONF_DECODER_ENTITY,
    CONF_DECODER_SLOTS,
    CONF_FILE_PATH,
    CONF_PIN_CODE,
    CONF_PRIMARY_GATEWAY,
    CONF_SERIAL_PORT,
    CONF_SOURCE_NAME,
    CONF_SOURCE_SLOTS,
    CONF_TUNER_PICTURES,
    DOMAIN,
    INTEGRATION_VERSION,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    TOPOLOGY_SHARED,
    get_ownd_version,
)
from .data import MyHOMEConfigEntry, MyHOMERuntimeData, get_runtime_data
from .device_health import DeviceHealth
from .discovery import COMPANION_SUFFIXES, Address, parse_unique_id
from .gateway import _resolve_model_key
from .legacy_yaml import CONF_MIGRATED_YAML_PLATFORMS
from .topology import (
    _is_serial_entry,
    entry_delegated_whos,
    entry_firmware,
    entry_mac,
    entry_model,
    entry_primary_mac,
    entry_role,
    entry_topology,
    gateway_delegatable_whos,
    gateway_supported_whos,
    gateway_tier,
    infer_shared_bus_topology,
)
from .trace_recorder import _extract_frame_semantics, scrub_bus_frame, trace_recorder_of
from .where_grammar import (
    canonical_central_zone,
    canonical_contact_where,
    canonical_point_spelling,
    canonical_thermo_zone,
)

# A diagnostics download is meant to be attached to a public issue. Secrets go
# without saying; the rest identifies a household - where the gateway lives on
# the LAN, its MAC, the SSDP/UDN identity, the path of the user's config file.
# The bus frames, the model, the firmware and the queue figures are what a bug
# report needs, and they carry none of that.
#
# Scope: these keys are redacted, recursively, in the config entry's ``data``
# and ``options`` only. The gateway, profile, queue, platforms and bus_monitor
# blocks are assembled from named fields below and never pass through the
# redaction, so a frame's ``where`` / ``who`` / ``what`` and the counters stay
# intact. Nothing in the download refers back to a redacted value: ``id`` is
# the gateway's formatted MAC (the same identity as ``mac``), ``friendly_name``
# is the name the gateway advertises over SSDP, and a download describes one
# entry and one gateway - so no anonymized reference is needed to relate them.
# The one user-named value in the options, the media_player behind a decoder
# slot, is the exception: it becomes ``media_player.decoder_<slot>`` so the
# slot -> source / gain mapping stays readable without the room it is named
# after.
TO_REDACT = {
    CONF_PASSWORD,
    "password",
    "pin",
    CONF_PIN_CODE,
    CONF_CODE,
    "token",
    "secret",
    "host",
    "mac",
    "id",
    "UDN",
    "ssdp_location",
    "friendly_name",
    "file_path",
    CONF_FILE_PATH,
    CONF_TUNER_PICTURES,
    CONF_PRIMARY_GATEWAY,
    "primary_mac",
    "secondary_mac",
    "peer_mac",
    "configured_primary",
    "subentry_id",
    CONF_SERIAL_PORT,
    "device",
    "serial_number",
    "ieee_address",
    "eui64",
}

_SERIAL_PATH_RE = re.compile(
    r"(?:/dev/serial/by-(?:id|path)/[^\s\"'<>\]]+"
    r"|(?i:socket|rfc2217|spy|hwgrep|tcp|esphome)://(?:[^\s\"'<>\[\]]*\[[^\s\]\"'<>]+\][^\s\"'<>\]]*|[^\s\"'<>\]]+)"
    r"|/dev/(?:cu|tty)\.[^\s\"'<>\]]+)"
)
_EUI64_HEX_RE = re.compile(
    r"(?<![0-9a-fA-F:-])(?:[0-9a-fA-F]{2}[:-]){7}[0-9a-fA-F]{2}(?![0-9a-fA-F:-])"
)


def _redact_serial_paths(obj: Any, *, extra_tokens: tuple[str, ...] = ()) -> Any:
    """Replace serial paths, serial bridge URIs, and 8-octet EUI-64s anywhere in diagnostics."""
    if isinstance(obj, str):
        out = _SERIAL_PATH_RE.sub(REDACTED, obj)
        out = _EUI64_HEX_RE.sub(REDACTED, out)
        for token in extra_tokens:
            if token:
                out = re.sub(re.escape(token), REDACTED, out, flags=re.IGNORECASE)
        return out
    if isinstance(obj, list):
        return [_redact_serial_paths(item, extra_tokens=extra_tokens) for item in obj]
    if isinstance(obj, Mapping):
        return {
            k: _redact_serial_paths(v, extra_tokens=extra_tokens)
            for k, v in obj.items()
        }
    return obj


def _build_zigbee_inventory_diagnostics(inventory: Any) -> dict[str, Any] | None:
    """Summarize ZigBee node inventory for diagnostics with gateway EUI-64 redacted."""
    if inventory is None:
        return None
    diag_fn = getattr(inventory, "as_diagnostics", None)
    if not callable(diag_fn):
        diag_fn = getattr(inventory, "get_summary", None)
    if callable(diag_fn):
        diag_res = diag_fn()
        if isinstance(diag_res, Mapping):
            return async_redact_data(dict(diag_res), TO_REDACT)
    raw_data = getattr(inventory, "data", None)
    if not isinstance(raw_data, Mapping):
        raw_data = getattr(inventory, "_data", None)
    if isinstance(raw_data, Mapping):
        products_raw = raw_data.get("products")
        last_scan_at = raw_data.get("last_scan_at")
        product_count_raw = raw_data.get("product_count")
    else:
        products_raw = getattr(inventory, "products", None)
        last_scan_at = getattr(inventory, "last_scan_at", None)
        product_count_raw = getattr(inventory, "product_count", None)
    if not isinstance(products_raw, Mapping):
        return None
    products_summary: dict[str, dict[str, Any]] = {}
    reachable_count = 0
    unreachable_count = 0
    for addr, prod in products_raw.items():
        if not isinstance(prod, Mapping):
            continue
        reachable = bool(prod.get("reachable", False))
        if reachable:
            reachable_count += 1
        else:
            unreachable_count += 1
        units_raw = prod.get("units")
        units_map = units_raw if isinstance(units_raw, Mapping) else {}
        first_unit = next(
            (u for u in units_map.values() if isinstance(u, Mapping)),
            {},
        )
        products_summary[str(addr)] = {
            "reachable": reachable,
            "unit_count": len(units_map),
            "dev_id": prod.get("dev_id", first_unit.get("dev_id")),
            "model": prod.get("model", first_unit.get("model")),
        }
    product_count = (
        product_count_raw
        if isinstance(product_count_raw, int) and not isinstance(product_count_raw, bool)
        else len(products_summary)
    )
    return {
        "eui64": REDACTED,
        "product_count": product_count,
        "reachable_count": reachable_count,
        "unreachable_count": unreachable_count,
        "last_scan_at": last_scan_at if isinstance(last_scan_at, str) or last_scan_at is None else None,
        "products": products_summary,
    }

_SAFE_DEVICE_KEY_RE = re.compile(r"^(?:\d+-)?#?\d+(?:#\d+)*(?:#4#\d+)?$|^zone_\d+$")
_WHO_PREFIX_RE = re.compile(r"^(\d+)-")
_PLATFORM_DEFAULT_WHO: dict[str, str] = {
    "alarm_control_panel": "5",
    "binary_sensor": "25",
    "climate": "4",
    "cover": "2",
    "light": "1",
    "lock": "6",
    "media_player": "16",
    "switch": "1",
}


def _unique_key(plat_out: Mapping[str, Any], base: str) -> str:
    """Return ``base`` if unused in ``plat_out``, otherwise ``{base}_{n}``."""
    if base not in plat_out:
        return base
    suffix = 2
    while f"{base}_{suffix}" in plat_out:
        suffix += 1
    return f"{base}_{suffix}"


def _device_identity(
    cfg: Mapping[str, Any],
    *,
    platform_name: str = "",
    raw_key: str = "",
) -> tuple[str, str, str, str, str] | None:
    """Return canonical (who, where_or_zone, interface, device_class, subentry_id) for a device dict."""
    if "where" not in cfg and "zone" not in cfg:
        return None
    base_addr = str(cfg["where"] if "where" in cfg else cfg["zone"])
    iface = str(cfg.get("interface") or cfg.get("bus_interface") or "")
    if not iface and BUS_ROUTING in base_addr:
        base_addr, _, iface = base_addr.rpartition(BUS_ROUTING)
    raw_who = str(cfg.get("who") or "")
    if not raw_who:
        prefix_match = _WHO_PREFIX_RE.match(raw_key)
        if prefix_match is not None:
            raw_who = prefix_match.group(1)
        elif "zone" in cfg:
            raw_who = "4"
        else:
            raw_who = _PLATFORM_DEFAULT_WHO.get(platform_name, "")
    return (
        raw_who,
        base_addr,
        iface,
        str(cfg.get("class") or cfg.get("device_class") or ""),
        str(cfg.get("subentry_id") or ""),
    )


def _count_unique_devices(devices: Mapping[str, Any], platform_name: str = "") -> int:
    """Count distinct configured devices in a platform mapping, ignoring lookup aliases."""
    seen_ids: set[int] = set()
    seen_identities: set[tuple[str, str, str, str, str]] = set()
    count = 0
    for raw_key, cfg in devices.items():
        if id(cfg) in seen_ids:
            continue
        seen_ids.add(id(cfg))
        if isinstance(cfg, Mapping):
            identity = _device_identity(cfg, platform_name=platform_name, raw_key=str(raw_key))
            if identity is not None:
                if identity in seen_identities:
                    continue
                seen_identities.add(identity)
        count += 1
    return count


def _redact_yaml_device_config(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of a migrated YAML device config with household/entity names redacted."""
    redacted = dict(cfg)
    if redacted.get(CONF_ADVANCED_SHUTTER) is True and redacted.get("advanced_shutter") is False:
        redacted.pop("advanced_shutter", None)
    for name_key in ("name", "entity_name", "state_sensor", "subentry_id"):
        if name_key in redacted and redacted[name_key] is not None:
            redacted[name_key] = REDACTED
    access = redacted.get("access")
    if isinstance(access, Mapping):
        clean_access = dict(access)
        for access_key in ("allowed_users", "approvers", "camera", "prewarn_light", "close_block_entity"):
            if access_key in clean_access and clean_access[access_key] not in (None, [], {}):
                clean_access[access_key] = REDACTED
        redacted["access"] = clean_access
    return redacted


def _redact_migrated_yaml_platforms(migrated: Mapping[str, Any]) -> dict[str, Any]:
    """Deduplicate alias keys and redact user-chosen names in migrated_yaml_platforms."""
    out: dict[str, Any] = {}
    for platform_name, devices in migrated.items():
        plat_str = str(platform_name)
        if not isinstance(devices, Mapping):
            out[plat_str] = devices
            continue
        seen_ids: set[int] = set()
        seen_identities: set[tuple[str, str, str, str, str]] = set()
        plat_out: dict[str, Any] = {}
        for raw_key, cfg in devices.items():
            key_str = str(raw_key)
            if not isinstance(cfg, Mapping):
                safe_key = (
                    _unique_key(plat_out, key_str)
                    if _SAFE_DEVICE_KEY_RE.match(key_str)
                    else _unique_key(plat_out, "value")
                )
                plat_out[safe_key] = REDACTED if isinstance(cfg, str) else cfg
                continue
            if id(cfg) in seen_ids:
                continue
            seen_ids.add(id(cfg))
            identity = _device_identity(cfg, platform_name=plat_str, raw_key=key_str)
            if identity is not None:
                if identity in seen_identities:
                    continue
                seen_identities.add(identity)
                who, base_addr, iface, klass, _ = identity
                addr_with_routing = f"{base_addr}{BUS_ROUTING}{iface}" if iface else base_addr
                canon_key = f"{who}-{addr_with_routing}" if who else addr_with_routing
                if canon_key in plat_out and klass:
                    canon_key = f"{canon_key}-{klass}"
                canon_key = _unique_key(plat_out, canon_key)
            else:
                canon_key = _unique_key(
                    plat_out,
                    key_str if _SAFE_DEVICE_KEY_RE.match(key_str) else f"device_{len(plat_out) + 1}",
                )
            plat_out[canon_key] = _redact_yaml_device_config(cfg)
        out[plat_str] = plat_out
    return out


_SENSOR_SUFFIX_MAP: dict[str, str] = {
    "total-energy": "energy",
    "daily-energy": "energy",
    "monthly-energy": "energy",
    "output-level": "output-level",
    "temperature": "temperature",
    "illuminance": "illuminance",
    "humidity": "humidity",
    "energy": "energy",
    "power": "power",
}
_SENSOR_CLASS_WHO: dict[str, str] = {
    "power": "18",
    "energy": "18",
    "temperature": "4",
    "humidity": "4",
    "illuminance": "1",
    "output-level": "4",
}


def _canonical_match_where(
    platform_name: str,
    who: str,
    where: str,
    *,
    central: bool = False,
) -> str:
    """Return canonical WHERE spelling for matching YAML entries against registry entities."""
    clean = where.split("-")[-1]
    if platform_name == "climate":
        if central or clean.startswith("#0"):
            return canonical_central_zone(clean)
        return canonical_thermo_zone(clean) or clean
    if who == "25":
        norm = clean.lstrip("0") or "0" if clean.isascii() and clean.isdigit() else clean
        return canonical_contact_where(norm)
    if who in ("1", "2"):
        return canonical_point_spelling(clean)
    return clean


def _redact_cover_travel_times(
    hass: HomeAssistant,
    entry: ConfigEntry,
    travel_times: Mapping[str, Any],
    runtime: MyHOMERuntimeData | None,
) -> dict[str, Any]:
    """Copy cover_travel_times and replace user-named copied_from entity IDs with bus addresses or REDACTED."""
    try:
        ent_reg: er.EntityRegistry | None = er.async_get(hass)
    except Exception:
        ent_reg = None
    entry_data = getattr(entry, "data", None) or {}
    entry_mac = str(entry_data.get(CONF_MAC) or "")
    gw_mac = str(getattr(runtime, "mac", "") or entry_mac)
    out: dict[str, Any] = {}
    for raw_key, record in travel_times.items():
        key_str = str(raw_key)
        safe_key = (
            _unique_key(out, key_str)
            if _SAFE_DEVICE_KEY_RE.match(key_str)
            else _unique_key(out, f"cover_{len(out) + 1}")
        )
        if not isinstance(record, Mapping):
            out[safe_key] = REDACTED if isinstance(record, str) else record
            continue
        clean = dict(record)
        copied_from = clean.get("copied_from")
        if isinstance(copied_from, str) and copied_from:
            alias: str = REDACTED
            if ent_reg is not None:
                reg_entry = ent_reg.async_get(copied_from)
                if (
                    reg_entry is not None
                    and reg_entry.platform == DOMAIN
                    and reg_entry.unique_id
                ):
                    _who, dev_id = parse_unique_id(reg_entry.unique_id, gw_mac, entry_mac)
                    addr = Address.from_device_id(dev_id)
                    if addr.clean_key and _SAFE_DEVICE_KEY_RE.match(addr.clean_key):
                        alias = f"cover.{addr.clean_key}"
            clean["copied_from"] = alias
        out[safe_key] = clean
    return out


def _registry_device_key(
    reg_entry: er.RegistryEntry,
    gw_mac: str,
    entry_mac: str,
) -> tuple[str, str, str, str] | None:
    """Return canonical (who, base_addr, iface, klass) for a registered MyHOME entity."""
    uid = getattr(reg_entry, "unique_id", None)
    if not isinstance(uid, str) or not uid:
        return None
    who: str | None
    dev_id: str
    klass = ""
    if reg_entry.domain == "binary_sensor":
        classified = classify_binary_sensor_registry_entry(reg_entry, gw_mac, entry_mac)
        if classified is not None:
            who, dev_id = classified
        else:
            who, dev_id = parse_unique_id(uid, gw_mac, entry_mac)
    else:
        who, dev_id = parse_unique_id(uid, gw_mac, entry_mac)
        if reg_entry.domain == "sensor":
            if dev_id in _SENSOR_SUFFIX_MAP and who:
                klass = _SENSOR_SUFFIX_MAP[dev_id]
                dev_id = who
                who = _SENSOR_CLASS_WHO.get(klass)
            else:
                for suffix, canonical_class in _SENSOR_SUFFIX_MAP.items():
                    tail = f"-{suffix}"
                    if dev_id.endswith(tail):
                        dev_id = dev_id[: -len(tail)]
                        klass = canonical_class
                        break
        elif reg_entry.domain == "button":
            for suffix in COMPANION_SUFFIXES:
                if dev_id.endswith(suffix):
                    dev_id = dev_id[: -len(suffix)]
                    break
    if reg_entry.domain == "media_player":
        key_suffix = "#22" if dev_id.endswith("#22") else "#16"
    else:
        key_suffix = ""
    addr = Address.from_device_id(dev_id, key_suffix)
    raw_who = who or _PLATFORM_DEFAULT_WHO.get(reg_entry.domain, "")
    clean_where = _canonical_match_where(reg_entry.domain, raw_who, addr.clean_where)
    return (raw_who, clean_where, addr.interface or "", klass)


def _build_platforms_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: MyHOMERuntimeData | None,
) -> dict[str, int]:
    """Count entities/devices per platform from the entity registry and runtime.platforms."""
    if runtime is None:
        return {}
    entry_id = getattr(entry, "entry_id", None)
    by_domain: dict[str, list[er.RegistryEntry]] = {}
    if isinstance(entry_id, str) and entry_id:
        try:
            ent_reg = er.async_get(hass)
            for reg_entry in er.async_entries_for_config_entry(ent_reg, entry_id):
                by_domain.setdefault(reg_entry.domain, []).append(reg_entry)
        except Exception:
            by_domain = {}

    entry_data = getattr(entry, "data", None) or {}
    entry_mac = str(entry_data.get(CONF_MAC) or "")
    gw_mac = str(getattr(runtime, "mac", "") or entry_mac)

    platforms_info: dict[str, int] = {}
    platforms_map: Mapping[str, Any] = runtime.platforms
    all_domains = list(dict.fromkeys([*platforms_map.keys(), *by_domain.keys()]))
    for platform_name in all_domains:
        plat_str = str(platform_name)
        devices: Any = platforms_map.get(platform_name)
        reg_entries = by_domain.get(plat_str, [])
        if not reg_entries:
            if devices is None:
                platforms_info[plat_str] = 0
            elif isinstance(devices, Mapping):
                platforms_info[plat_str] = _count_unique_devices(devices, plat_str)
            else:
                platforms_info[plat_str] = len(devices)
            continue
        if not devices:
            platforms_info[plat_str] = len(reg_entries)
            continue
        if not isinstance(devices, Mapping):
            platforms_info[plat_str] = max(len(reg_entries), len(devices))
            continue
        reg_addrs: set[tuple[str, str, str]] = set()
        reg_typed: set[tuple[str, str, str, str]] = set()
        for reg_entry in reg_entries:
            parsed = _registry_device_key(reg_entry, gw_mac, entry_mac)
            if parsed is not None:
                reg_typed.add(parsed)
                reg_addrs.add(parsed[:3])
        extra = 0
        seen_ids: set[int] = set()
        seen_identities: set[tuple[str, str, str, str, str]] = set()
        for raw_key, cfg in devices.items():
            if id(cfg) in seen_ids:
                continue
            seen_ids.add(id(cfg))
            if isinstance(cfg, Mapping):
                identity = _device_identity(cfg, platform_name=plat_str, raw_key=str(raw_key))
                if identity is not None:
                    if identity in seen_identities:
                        continue
                    seen_identities.add(identity)
                    who, base_addr, iface, klass, _ = identity
                    if plat_str == "sensor" and not who and klass:
                        who = _SENSOR_CLASS_WHO.get(klass, "")
                    clean_base = _canonical_match_where(
                        plat_str, who, base_addr, central=bool(cfg.get("central"))
                    )
                    if plat_str == "sensor" and klass:
                        if (who, clean_base, iface, klass) in reg_typed:
                            continue
                    elif (who, clean_base, iface) in reg_addrs:
                        continue
            extra += 1
        platforms_info[plat_str] = len(reg_entries) + extra
    return platforms_info


def _redact_expose_diagnostics(bindings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anonymize user-named entity_ids and redact subentry_ids in expose diagnostics."""
    out: list[dict[str, Any]] = []
    for item in bindings:
        clean = dict(item)
        entity_id = clean.get("entity_id")
        if isinstance(entity_id, str) and entity_id:
            domain = entity_id.partition(".")[0]
            who = clean.get("who")
            where = clean.get("where")
            suffix = f"who{who}_{where}" if where else f"who{who}"
            clean["entity_id"] = f"{domain}.exposed_{suffix}"
        if clean.get("subentry_id"):
            clean["subentry_id"] = REDACTED
        out.append(clean)
    return async_redact_data(out, TO_REDACT)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a MyHOME config entry."""
    runtime = get_runtime_data(entry)
    raw_options = dict(entry.options)
    if isinstance(raw_options.get(CONF_MIGRATED_YAML_PLATFORMS), Mapping):
        raw_options[CONF_MIGRATED_YAML_PLATFORMS] = _redact_migrated_yaml_platforms(
            raw_options[CONF_MIGRATED_YAML_PLATFORMS]
        )
    if isinstance(raw_options.get(CONF_COVER_TRAVEL_TIMES), Mapping):
        raw_options[CONF_COVER_TRAVEL_TIMES] = _redact_cover_travel_times(
            hass, entry, raw_options[CONF_COVER_TRAVEL_TIMES], runtime
        )
    entry_data = async_redact_data(dict(entry.data), TO_REDACT)
    entry_options = async_redact_data(raw_options, TO_REDACT)
    for slot in range(1, CONF_DECODER_SLOTS + 1):
        key = CONF_DECODER_ENTITY.format(slot)
        if entry_options.get(key):  # an empty slot stays empty: configured or not is diagnostics
            entry_options[key] = f"media_player.decoder_{slot}"
        comp_key = CONF_DECODER_COMPANION.format(slot)
        if entry_options.get(comp_key):
            entry_options[comp_key] = f"media_player.decoder_{slot}_companion"
    for slot in range(1, CONF_SOURCE_SLOTS + 1):
        src_key = CONF_SOURCE_NAME.format(slot)
        if str(entry_options.get(src_key) or "").strip():
            entry_options[src_key] = f"Source {slot}"

    gateway_handler = runtime.gateway if runtime is not None else None

    gw_info: dict[str, Any] = {}
    profile_info: dict[str, Any] = {}
    queue_info: dict[str, Any] = {}
    bus_monitor_info: dict[str, Any] = {}
    trace_recorder_info: dict[str, Any] = {}
    zigbee_inventory_info: dict[str, Any] | None = None
    capability_probe: dict[str, Any] | None = None
    unparsed_raw_frames: list[str] | None = None

    if gateway_handler is not None:
        gw = getattr(gateway_handler, "gateway", None)
        if gw is not None:
            gw_info = {
                "model_name": getattr(gw, "model_name", None),
                "manufacturer": getattr(gw, "manufacturer", None),
                "firmware": getattr(gw, "firmware", None),
                "is_connected": getattr(gateway_handler, "is_connected", False),
                "send_workers": len(getattr(gateway_handler, "sending_workers", [])),
            }
            bus_topology = getattr(gateway_handler, "bus_topology", None)
            if isinstance(bus_topology, str):
                gw_info["bus_topology"] = bus_topology
                gw_info["gateway_role"] = str(getattr(gateway_handler, "gateway_role", "primary"))
                gw_info["is_follower"] = bool(getattr(gateway_handler, "is_follower", False))
                gw_info["is_standby"] = bool(getattr(gateway_handler, "is_standby", False))
                gw_info["failover_active"] = bool(getattr(gateway_handler, "failover_active", False))
                gw_info["primary_gateway"] = REDACTED if getattr(gateway_handler, "primary_gateway_mac", None) else None
                gw_info["delegated_whos"] = list(getattr(gateway_handler, "delegated_whos", set()))
            identification = getattr(gateway_handler, "identification", None)
            if callable(identification):
                gw_info["identification"] = async_redact_data(identification(), TO_REDACT)
            if hasattr(gw, "profile") and gw.profile:
                profile = gw.profile
                t_type = getattr(profile, "transport_type", None)
                a_fam = getattr(profile, "address_family", None)
                # OWNd GatewayProfile fields; keepalive None means OS TCP keepalive only.
                profile_info = {
                    "name": getattr(profile, "model_name", "Generic"),
                    "display_name": getattr(profile, "display_name", None),
                    "command_queue_delay": getattr(profile, "command_queue_delay", 0.0),
                    "max_queue_size": getattr(profile, "max_queue_size", 250),
                    "keepalive_interval": getattr(profile, "event_keepalive_interval", None),
                    "keepalive_summary": getattr(profile, "keepalive_summary", None),
                    "transport_type": t_type if isinstance(t_type, str) else "tcp",
                    "address_family": a_fam if isinstance(a_fam, str) else "scs",
                }

        send_buffer = getattr(gateway_handler, "send_buffer", None)
        if send_buffer is not None:
            queue_info = {
                "queue_depth": send_buffer.qsize(),
                "max_size": send_buffer.maxsize,
            }

        health = getattr(gateway_handler, "device_health", None)
        if isinstance(health, DeviceHealth):
            gw_info["device_faults"] = health.faults

        entry_secrets = frame_secrets(entry.data)
        probe = getattr(gateway_handler, "last_capability_probe", None)
        if isinstance(probe, Mapping):
            capability_probe = dict(probe)
            capability_probe["frames"] = {
                frame: {
                    **reading,
                    "sample_replies": [
                        scrub_probe_reply(reply, entry_secrets)
                        for reply in reading.get("sample_replies", ())
                    ],
                }
                for frame, reading in probe.get("frames", {}).items()
            }
        bus_monitor = getattr(gateway_handler, "bus_monitor", None)
        if bus_monitor is not None:
            recent_frames: list[dict[str, Any]] = []
            for raw_frame in bus_monitor.get_recent_frames(limit=bus_monitor.maxlen):
                frame_dict = dict(raw_frame)
                orig_raw = str(frame_dict.get("raw", "")).strip()
                scrubbed_raw = scrub_bus_frame(orig_raw, secrets=entry_secrets)
                frame_dict["raw"] = scrubbed_raw
                if scrubbed_raw != orig_raw:
                    who_s, where_s, what_s, dim_s = _extract_frame_semantics(
                        scrubbed_raw, None
                    )
                    frame_dict["who"] = who_s
                    frame_dict["where"] = where_s
                    frame_dict["what"] = what_s
                    frame_dict["dimension"] = dim_s
                    if scrubbed_raw == "*#REDACTED##":
                        frame_dict["is_ack"] = False
                        frame_dict["is_nack"] = False
                recent_frames.append(frame_dict)
            bus_monitor_info = {
                "stats": bus_monitor.get_stats(),
                # The whole ring: the startup status sweep alone can exceed 100 frames
                "recent_frames": recent_frames,
            }

        trace_recorder = trace_recorder_of(gateway_handler)
        if trace_recorder is not None:
            trace_recorder_info = trace_recorder.as_diagnostics()
        zigbee_inventory_info = _build_zigbee_inventory_diagnostics(
            getattr(gateway_handler, "zigbee_inventory", None)
        )
        serial_runtime = getattr(gateway_handler, "serial_runtime", None)
        raw_unparsed = (
            getattr(serial_runtime, "unparsed_raw_frames", None)
            if serial_runtime is not None
            else None
        )
        if isinstance(raw_unparsed, (collections.deque, list, tuple)):
            unparsed_raw_frames = [
                scrub_bus_frame(str(f).strip(), secrets=entry_secrets)
                for f in raw_unparsed
            ]

    platforms_info = _build_platforms_diagnostics(hass, entry, runtime)

    topology_inference = _build_topology_inference_diagnostics(hass, entry, profile_info)

    result: dict[str, Any] = {
        "integration_version": INTEGRATION_VERSION,
        "ownd_version": await hass.async_add_executor_job(get_ownd_version),
        "config_entry": {
            # The entry id and the user's title are identity, not diagnostics
            "entry_id": "**REDACTED**",
            "version": entry.version,
            "domain": entry.domain,
            "title": f"{gw_info.get('model_name') or 'MyHOME'} Gateway",
            "data": entry_data,
            "options": entry_options,
        },
        "gateway": gw_info,
        "profile": profile_info,
        "queue": queue_info,
        "platforms": platforms_info,
        "expose": (
            _redact_expose_diagnostics(runtime.expose_manager.as_diagnostics())
            if runtime is not None and runtime.expose_manager is not None
            else []
        ),
        "audio": _build_audio_diagnostics(hass, entry, runtime),
        "bus_monitor": bus_monitor_info,
        "trace_recorder": trace_recorder_info,
        "topology_inference": topology_inference,
    }
    if zigbee_inventory_info is not None:
        result["zigbee_inventory"] = zigbee_inventory_info
    if capability_probe is not None:
        result["capability_probe"] = capability_probe
    if unparsed_raw_frames is not None:
        result["unparsed_raw_frames"] = unparsed_raw_frames
    raw_entry_mac = str(entry.data.get("mac") or "").replace(":", "").replace("-", "").strip()
    extra_eui_tokens: tuple[str, ...] = (
        (raw_entry_mac,) if len(raw_entry_mac) == 16 else ()
    )
    return dict(_redact_serial_paths(result, extra_tokens=extra_eui_tokens))


def _build_audio_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: MyHOMERuntimeData | None,
) -> dict[str, Any]:
    """Describe the WHO=16 / WHO=22 sound system: zones, decoders, groups and what is parked.

    Rooms and decoders are user-named, so they never appear by entity id: a zone
    is ``zone_<WHERE>`` (its bus address) and a decoder is ``decoder_<slot>``,
    the same alias the options block uses. What a report needs is which zone is
    on which source, who leads which group, and whether the anti-hiss auto-off
    has parked a room, not what the rooms are called.
    """
    if runtime is None:
        return {}

    zones = {
        entity_id: player for entity_id, player in runtime.media_players.items() if hasattr(player, "diagnostics_state")
    }
    alias: dict[str, str] = {entity_id: f"zone_{player.where}" for entity_id, player in zones.items()}
    slots: dict[str, int] = {}
    for slot in range(1, CONF_DECODER_SLOTS + 1):
        decoder = str(entry.options.get(CONF_DECODER_ENTITY.format(slot)) or "").strip()
        if decoder:
            slots[decoder] = slot
            alias[decoder] = f"decoder_{slot}"

    pool = runtime.decoder_pool
    for decoder, companion in (pool.companion_map if pool is not None else {}).items():
        if decoder in slots:
            alias[companion] = f"decoder_{slots[decoder]}_companion"

    def name(entity_id: str | None) -> str | None:
        return None if entity_id is None else alias.get(entity_id, "unknown")

    audio: dict[str, Any] = {
        "zones": {alias[entity_id]: player.diagnostics_state() for entity_id, player in zones.items()},
    }
    if pool is None or not pool.is_configured:
        audio["decoder_pool"] = None
        return audio

    books = pool.books()
    decoders: dict[str, Any] = {}
    for decoder, slot in slots.items():
        state = hass.states.get(decoder)
        decoders[f"decoder_{slot}"] = {
            "source": pool.decoder_source(decoder),
            "pre_gain_pct": pool.get_pre_gain(decoder),
            "stream_incompatible": decoder in pool.stream_incompatible,
            "companion": name(pool.companion_map.get(decoder)),
            "companion_chosen_by_user": bool(str(entry.options.get(CONF_DECODER_COMPANION.format(slot)) or "").strip()),
            "state": state.state if state is not None else None,
            "held_by": name(next((zone for dec, zone in books["assignments"].items() if dec == decoder), None)),
        }
    audio["decoder_pool"] = {
        "decoders": decoders,
        "groups": {name(leader): [name(member) for member in members] for leader, members in books["groups"].items()},
        "environments": {name(zone): environment for zone, environment in books["environments"].items()},
        "unconfirmed": sorted(name(zone) or "unknown" for zone in pool.unconfirmed),
    }
    return audio


def _build_topology_inference_diagnostics(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    profile_info: dict[str, Any],
) -> dict[str, Any]:
    """Assemble structured topology inference audit data."""

    def _is_serial_or_zigbee_entry(
        cand_entry: Any, cand_profile: Mapping[str, Any] | None = None
    ) -> bool:
        if _is_serial_entry(cand_entry):
            return True
        if cand_profile is not None and (
            cand_profile.get("transport_type") == "serial"
            or cand_profile.get("address_family") == "zigbee"
        ):
            return True
        rt = get_runtime_data(cand_entry)
        if rt is not None and (
            getattr(rt.gateway, "is_serial_transport", False) is True
            or getattr(rt.gateway, "is_zigbee_address_family", False) is True
        ):
            return True
        cand_model = entry_model(cand_entry)
        return bool(cand_model and _resolve_model_key(cand_model) == "3578")

    my_mac = entry_mac(entry) or ""
    my_model = entry_model(entry)
    my_fw = entry_firmware(entry)
    my_tier = gateway_tier(my_model)
    my_whos = gateway_supported_whos(my_model, my_fw)
    my_delegatable = gateway_delegatable_whos(my_model, my_fw)
    configured_topology = entry_topology(entry)
    configured_role = entry_role(entry)
    configured_primary = entry_primary_mac(entry)
    configured_whos = entry_delegated_whos(entry)

    target_diag: dict[str, Any] = {
        "mac": my_mac,
        "model": my_model,
        "hardware_tier": my_tier,
        "command_queue_delay": profile_info.get("command_queue_delay"),
        "supported_whos": sorted(my_whos),
        "delegatable_whos": sorted(my_delegatable),
        "configured_topology": configured_topology,
        "configured_role": configured_role,
        "configured_primary": configured_primary,
        "configured_delegated_whos": sorted(configured_whos),
    }

    evaluations: list[dict[str, Any]] = []
    if _is_serial_or_zigbee_entry(entry, profile_info):
        peer_entries: list[MyHOMEConfigEntry] = []
    else:
        peer_entries = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id and not _is_serial_or_zigbee_entry(e)
        ]

    for peer in peer_entries:
        peer_mac = entry_mac(peer) or ""
        peer_model = entry_model(peer)
        peer_fw = entry_firmware(peer)
        peer_tier = gateway_tier(peer_model)
        peer_whos = gateway_supported_whos(peer_model, peer_fw)
        peer_delegatable = gateway_delegatable_whos(peer_model, peer_fw)
        rec = infer_shared_bus_topology(entry, peer)

        is_target_primary = rec.primary_mac == my_mac
        expected_role = ROLE_PRIMARY if is_target_primary else rec.role
        expected_whos = set() if is_target_primary else rec.delegated_whos
        expected_pri_mac = None if is_target_primary else rec.primary_mac

        role_aligned = (configured_role == expected_role) if configured_topology == TOPOLOGY_SHARED else None
        whos_aligned = (configured_whos == expected_whos) if configured_topology == TOPOLOGY_SHARED else None
        whos_supported = (
            (configured_whos <= my_delegatable)
            if (configured_topology == TOPOLOGY_SHARED and configured_role == ROLE_SECONDARY)
            else None
        )
        primary_aligned = (configured_primary == expected_pri_mac) if (configured_topology == TOPOLOGY_SHARED and not is_target_primary) else None

        evaluations.append({
            "peer_model": peer_model,
            "peer_mac": peer_mac,
            "peer_tier": peer_tier,
            "peer_supported_whos": sorted(peer_whos),
            "peer_delegatable_whos": sorted(peer_delegatable),
            "peer_topology": entry_topology(peer),
            "peer_role": entry_role(peer),
            "primary_mac": rec.primary_mac,
            "secondary_mac": rec.secondary_mac,
            "recommended_primary_model": my_model if is_target_primary else peer_model,
            "recommended_secondary_model": peer_model if is_target_primary else my_model,
            "recommended_role": rec.role,
            "delegated_whos": sorted(rec.delegated_whos),
            "capability_delta": sorted(rec.capability_delta),
            "audio_coupled": rec.audio_coupled,
            "rationale": rec.rationale,
            "alignment": {
                "configured_shared_bus": configured_topology == TOPOLOGY_SHARED,
                "is_recommended_primary": is_target_primary,
                "role_aligned": role_aligned,
                "delegated_whos_aligned": whos_aligned,
                "delegated_whos_supported": whos_supported,
                "primary_aligned": primary_aligned,
            },
        })

    raw_audit: dict[str, Any] = {
        "target_gateway": target_diag,
        "peer_count": len(peer_entries),
        "evaluations": evaluations,
    }
    return async_redact_data(raw_audit, TO_REDACT)
