"""Runtime helpers for manually declared WHO=1 motion sensors."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from homeassistant.components.binary_sensor import (  # type: ignore[attr-defined, unused-ignore]
    BinarySensorDeviceClass,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    BUS_ROUTING,
    CONF_BUS_INTERFACE,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_MODEL,
    CONF_ENTITIES,
    CONF_INVERTED,
    CONF_MANUFACTURER,
    CONF_TIMEOUT,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    LOGGER,
    MAX_MOTION_TIMEOUT,
    MIN_MOTION_TIMEOUT,
    SUBENTRY_TYPE_MOTION_SENSOR,
    normalize_where,
)
from .data import get_runtime_data
from .discovery import Address, prune_entity
from .myhome_device import gateway_address_family
from .where_grammar import (
    canonical_point_spelling,
    encode_apl_where,
    parse_apl_where,
    parse_zigbee_where,
)

CONF_MOTION_SUBENTRY_ADDRESSES = "motion_subentry_addresses"
_VALID_BUS_INTERFACE_INTS: frozenset[int] = frozenset((*range(1, 10), *range(11, 16)))


def _normalize_bus_interface(raw_interface: Any) -> str | None:
    """Validate and zero-pad an optional F422 bus interface (``01``..``09``, ``11``..``15``)."""
    if raw_interface is None:
        return None
    if isinstance(raw_interface, bool):
        raise ValueError(f"Invalid F422 bus interface: {raw_interface!r}")
    if isinstance(raw_interface, int):
        iface_int = raw_interface
    else:
        clean = str(raw_interface).strip()
        if not clean:
            return None
        if not (clean.isascii() and clean.isdigit() and 1 <= len(clean) <= 2):
            raise ValueError(f"Invalid F422 bus interface: {raw_interface!r}")
        iface_int = int(clean)
    if iface_int not in _VALID_BUS_INTERFACE_INTS:
        raise ValueError(
            f"F422 bus interface must be 01..09 or 11..15 (got {raw_interface!r})"
        )
    return f"{iface_int:02d}"


def parse_motion_sensor_where(
    raw_where: Any, raw_interface: Any = None
) -> tuple[str, str | None]:
    """Parse and canonicalize a WHO=1 motion sensor point-to-point WHERE address.

    Accepts canonical 2-digit and 4-digit SCS APL addresses (plus ``0001``..``0009``
    which canonicalize to ``01``..``09``), optionally routed behind an F422 local bus
    interface (``#4#01``..``#4#09``, ``#4#11``..``#4#15`` inline or via
    ``raw_interface``). Rejects general/broadcast (``0``, ``00``), area, group, and
    PL=0 addresses.

    Returns ``(canonical_where, normalized_interface)``.
    """
    if raw_where is None or isinstance(raw_where, bool):
        raise ValueError(f"Invalid WHO=1 motion sensor WHERE address: {raw_where!r}")

    clean = str(raw_where).strip()
    if not clean:
        raise ValueError("WHO=1 motion sensor WHERE address is required")

    arg_iface = _normalize_bus_interface(raw_interface)
    if BUS_ROUTING in clean:
        parsed = parse_apl_where(clean)
        if parsed is None:
            raise ValueError(f"Invalid WHO=1 motion sensor WHERE address: {raw_where!r}")
        area, point, emb_iface = parsed
        if arg_iface is not None and emb_iface != arg_iface:
            raise ValueError(
                f"Conflicting F422 bus interface in WHERE ({emb_iface}) and interface ({arg_iface})"
            )
        return encode_apl_where(area, point), emb_iface

    candidate = f"{clean}{BUS_ROUTING}{arg_iface}" if arg_iface is not None else clean
    parsed = parse_apl_where(candidate)
    if parsed is None:
        raise ValueError(f"Invalid WHO=1 motion sensor WHERE address: {raw_where!r}")
    area, point, iface = parsed
    return encode_apl_where(area, point), iface


def parse_motion_sensor_timeout(raw_timeout: Any) -> int | None:
    """Parse an optional motion sensor timeout override in seconds (``5``..``3600``).

    Returns ``None`` when unset/blank, or an integer in
    ``[MIN_MOTION_TIMEOUT, MAX_MOTION_TIMEOUT]``. Raises ``ValueError`` for booleans,
    non-integers, non-finite values, or out-of-range numbers.
    """
    if raw_timeout is None:
        return None
    if isinstance(raw_timeout, bool):
        raise ValueError(f"Invalid motion sensor timeout: {raw_timeout!r}")
    if isinstance(raw_timeout, str):
        stripped = raw_timeout.strip()
        if not stripped:
            return None
        if not stripped.isascii():
            raise ValueError(f"Invalid motion sensor timeout: {raw_timeout!r}")
        raw_timeout = stripped
    if isinstance(raw_timeout, float):
        if not math.isfinite(raw_timeout) or not raw_timeout.is_integer():
            raise ValueError(f"Invalid motion sensor timeout: {raw_timeout!r}")
        val = int(raw_timeout)
    else:
        try:
            val = int(raw_timeout)
        except (TypeError, ValueError, OverflowError) as err:
            raise ValueError(
                f"Invalid motion sensor timeout: {raw_timeout!r}"
            ) from err
    if not (MIN_MOTION_TIMEOUT <= val <= MAX_MOTION_TIMEOUT):
        raise ValueError(
            f"Motion sensor timeout must be between {MIN_MOTION_TIMEOUT} and "
            f"{MAX_MOTION_TIMEOUT} seconds (got {val})"
        )
    return val


def load_motion_sensor_subentries(
    config_entry: Any, platforms: dict[str, dict[str, Any]]
) -> None:
    """Populate ``platforms['binary_sensor']`` from ``motion_sensor`` subentries."""
    subentries = getattr(config_entry, "subentries", None) or {}
    if not hasattr(subentries, "items"):
        return

    for sub_id, subentry in subentries.items():
        if getattr(subentry, "subentry_type", None) != SUBENTRY_TYPE_MOTION_SENSOR:
            continue
        data = dict(getattr(subentry, "data", None) or {})
        try:
            norm_where, norm_if = parse_motion_sensor_where(
                data.get(CONF_WHERE), data.get(CONF_BUS_INTERFACE)
            )
        except ValueError as err:
            LOGGER.warning(
                "Skipping invalid motion_sensor subentry %s: %s", sub_id, err
            )
            continue

        try:
            timeout = parse_motion_sensor_timeout(data.get(CONF_TIMEOUT))
        except ValueError as err:
            LOGGER.warning(
                "Skipping invalid timeout on motion_sensor subentry %s: %s",
                sub_id,
                err,
            )
            continue

        target_map = platforms.setdefault("binary_sensor", {})
        dev_key = (
            f"1-{norm_where}{BUS_ROUTING}{norm_if}" if norm_if else f"1-{norm_where}"
        )

        # Do not overwrite an explicit YAML WHO=1 declaration (which may live under
        # any symbolic key such as ``hallway_presence``) or another subentry targeting
        # the same canonical ``(where, interface)`` address.
        conflict = False
        for existing in target_map.values():
            if (
                not isinstance(existing, dict)
                or str(existing.get(CONF_WHO, "25")) != "1"
                or existing.get("subentry_id") == str(sub_id)
            ):
                continue
            try:
                ex_where, ex_if = parse_motion_sensor_where(
                    existing.get(CONF_WHERE), existing.get(CONF_BUS_INTERFACE)
                )
            except ValueError:
                continue
            if (ex_where, ex_if) == (norm_where, norm_if):
                conflict = True
                break
        if conflict:
            continue

        existing_own = target_map.get(dev_key)
        existing_entities = (
            existing_own[CONF_ENTITIES]
            if isinstance(existing_own, dict)
            and isinstance(existing_own.get(CONF_ENTITIES), dict)
            else {}
        )

        suffix = f"{norm_where}I{norm_if}" if norm_if else norm_where
        raw_name = str(data.get(CONF_NAME) or "").strip()
        cfg: dict[str, Any] = {
            CONF_WHO: "1",
            CONF_WHERE: norm_where,
            CONF_NAME: raw_name or f"Motion Sensor {suffix}",
            CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
            CONF_INVERTED: bool(data.get(CONF_INVERTED, False)),
            CONF_MANUFACTURER: "BTicino",
            CONF_DEVICE_MODEL: "Motion Sensor",
            CONF_ENTITIES: existing_entities,
            "subentry_id": str(sub_id),
        }
        if norm_if is not None:
            cfg[CONF_BUS_INTERFACE] = norm_if
        if timeout is not None:
            cfg[CONF_TIMEOUT] = timeout
        target_map[dev_key] = cfg


def has_motion_sensor_subentry(
    config_entry: Any,
    where: str,
    interface: str | None = None,
    *,
    subentry_id: str | None = None,
) -> bool:
    """Return True if ``config_entry`` holds a ``motion_sensor`` subentry for ``(where, interface)``."""
    subentries = getattr(config_entry, "subentries", None) or {}
    if not hasattr(subentries, "items"):
        return False

    try:
        norm_where, norm_if = parse_motion_sensor_where(where, interface)
    except ValueError:
        return False

    for sub_id, subentry in subentries.items():
        if getattr(subentry, "subentry_type", None) != SUBENTRY_TYPE_MOTION_SENSOR:
            continue
        if subentry_id is not None and str(sub_id) != subentry_id:
            continue
        data = dict(getattr(subentry, "data", None) or {})
        try:
            sub_where, sub_if = parse_motion_sensor_where(
                data.get(CONF_WHERE), data.get(CONF_BUS_INTERFACE)
            )
        except ValueError:
            if subentry_id is not None and str(sub_id) == subentry_id:
                return True
            continue
        if (sub_where, sub_if) == (norm_where, norm_if):
            return True
    return False


def motion_sensor_subentry_addresses(
    config_entry: Any,
) -> dict[str, tuple[str, str | None]]:
    """Return ``{subentry_id: (canonical_where, interface)}`` for valid ``motion_sensor`` subentries."""
    subentries = getattr(config_entry, "subentries", None) or {}
    if not hasattr(subentries, "items"):
        return {}
    result: dict[str, tuple[str, str | None]] = {}
    for sub_id, subentry in subentries.items():
        if getattr(subentry, "subentry_type", None) != SUBENTRY_TYPE_MOTION_SENSOR:
            continue
        data = dict(getattr(subentry, "data", None) or {})
        try:
            result[str(sub_id)] = parse_motion_sensor_where(
                data.get(CONF_WHERE), data.get(CONF_BUS_INTERFACE)
            )
        except ValueError:
            continue
    return result


def clear_motion_sensor_subentry_runtime(
    config_entry: Any, subentry_id: str
) -> None:
    """Remove any in-memory ``binary_sensor`` runtime entry owned by ``subentry_id``."""
    runtime = get_runtime_data(config_entry)
    if runtime is None:
        return
    bs_cfgs = runtime.platforms.get("binary_sensor", {})
    for cfg_key, cfg in list(bs_cfgs.items()):
        if isinstance(cfg, Mapping) and cfg.get("subentry_id") == subentry_id:
            bs_cfgs.pop(cfg_key, None)


def _extract_entry_mac_prefixes(config_entry: Any, runtime: Any) -> tuple[str, ...]:
    """Return lowercase colon/compact MAC prefixes belonging to ``config_entry``."""
    entry_data = getattr(config_entry, "data", None)
    data_mac = entry_data.get(CONF_MAC) if isinstance(entry_data, Mapping) else None
    prefixes: list[str] = []
    for raw_mac in (
        data_mac,
        getattr(config_entry, "unique_id", None),
        getattr(runtime, "mac", None) if runtime is not None else None,
        getattr(getattr(runtime, "gateway", None), "mac", None)
        if runtime is not None
        else None,
    ):
        if not isinstance(raw_mac, str) or not raw_mac:
            continue
        low = raw_mac.lower()
        prefixes.append(low)
        compact = low.replace(":", "").replace("-", "")
        if compact and compact != low:
            prefixes.append(compact)
    return tuple(dict.fromkeys(prefixes))


def _strip_entry_mac(unique_id: str, mac_prefixes: tuple[str, ...]) -> str | None:
    """Strip a matching ``{mac}-`` prefix case-insensitively, or return ``None``."""
    uid_lower = unique_id.lower()
    for mac_cand in mac_prefixes:
        prefix = f"{mac_cand}-"
        if uid_lower.startswith(prefix):
            return unique_id[len(prefix) :]
    return None


def _sync_tracked_subentry_addresses(
    hass: Any,
    config_entry: Any,
    active_pairs: set[tuple[str, str | None]],
) -> None:
    """Persist active ``motion_sensor`` subentry addresses in ``config_entry.options``."""
    entry_id = getattr(config_entry, "entry_id", None)
    cfg_entries = getattr(hass, "config_entries", None)
    if (
        not isinstance(entry_id, str)
        or cfg_entries is None
        or getattr(config_entry, "state", None) is ConfigEntryState.LOADED
        or cfg_entries.async_get_entry(entry_id) is None
    ):
        return
    options = dict(getattr(config_entry, "options", None) or {})
    active_keys = sorted(
        f"{w}{BUS_ROUTING}{iff}" if iff else w for w, iff in active_pairs
    )
    if active_keys:
        if options.get(CONF_MOTION_SUBENTRY_ADDRESSES) != active_keys:
            cfg_entries.async_update_entry(
                config_entry,
                options={**options, CONF_MOTION_SUBENTRY_ADDRESSES: active_keys},
            )
    elif CONF_MOTION_SUBENTRY_ADDRESSES in options:
        options.pop(CONF_MOTION_SUBENTRY_ADDRESSES, None)
        cfg_entries.async_update_entry(config_entry, options=options)


def prune_stale_configured_motion_sensors(
    hass: Any,
    config_entry: Any,
    configured_platforms: Mapping[str, Any] | None = None,
) -> bool:
    """Reconcile configured WHO=1 motion sensors and companion illuminance rows at startup.

    Runs after both ``myhome.yaml`` and ``config_entry.subentries`` have been loaded into
    ``configured_platforms``. Prunes stale subentry-created ``{mac}-1-{where}-motion`` rows
    (and any auto-probed ``{mac}-{where}-illuminance`` companion + empty device when no
    bus-discovered motion sensor, active configured motion sensor, or configured YAML WHO=1
    illuminance sensor remains at ``(where, interface)``) while preserving bus-discovered
    ``{mac}-{where}-motion`` entities and YAML-backed ``{mac}-1-{where}-motion`` entities.
    """
    runtime = get_runtime_data(config_entry)
    platforms: Mapping[str, Any] = (
        configured_platforms
        if isinstance(configured_platforms, Mapping)
        else (runtime.platforms if runtime is not None else {})
    )
    active_subentry_pairs = set(motion_sensor_subentry_addresses(config_entry).values())

    raw_options = getattr(config_entry, "options", None)
    stored_raw = (
        raw_options.get(CONF_MOTION_SUBENTRY_ADDRESSES)
        if isinstance(raw_options, Mapping)
        else None
    )
    stored_subentry_pairs: set[tuple[str, str | None]] = set()
    if isinstance(stored_raw, (list, tuple, set, frozenset)):
        for item in stored_raw:
            try:
                stored_subentry_pairs.add(parse_motion_sensor_where(item))
            except ValueError:
                continue

    active_motion_pairs: set[tuple[str, str | None]] = set(active_subentry_pairs)
    bs_cfgs = platforms.get("binary_sensor", {})
    if isinstance(bs_cfgs, Mapping):
        for cfg in bs_cfgs.values():
            if not isinstance(cfg, Mapping) or str(cfg.get(CONF_WHO, "25")) != "1":
                continue
            raw_cls = cfg.get(CONF_DEVICE_CLASS) or cfg.get("device_class")
            if raw_cls not in (None, BinarySensorDeviceClass.MOTION, "motion"):
                continue
            try:
                active_motion_pairs.add(
                    parse_motion_sensor_where(
                        cfg.get(CONF_WHERE), cfg.get(CONF_BUS_INTERFACE)
                    )
                )
            except ValueError:
                continue

    entry_id = getattr(config_entry, "entry_id", None)
    mac_prefixes = _extract_entry_mac_prefixes(config_entry, runtime)
    if not isinstance(entry_id, str) or not mac_prefixes:
        return False

    if (
        not isinstance(config_entry, ConfigEntry)
        and not active_subentry_pairs
        and not stored_subentry_pairs
    ):
        return False

    try:
        ent_reg = er.async_get(hass)
    except (AttributeError, KeyError, RuntimeError):
        return False
    reg_entries = list(er.async_entries_for_config_entry(ent_reg, entry_id))

    stale_bs_by_pair: dict[tuple[str, str | None], list[er.RegistryEntry]] = {}
    surviving_motion_pairs: set[tuple[str, str | None]] = set()
    auto_lux_by_pair: dict[tuple[str, str | None], list[er.RegistryEntry]] = {}

    for reg_entry in reg_entries:
        uid = str(getattr(reg_entry, "unique_id", None) or "")
        after_mac = _strip_entry_mac(uid, mac_prefixes)
        if after_mac is None:
            continue
        if reg_entry.domain == "binary_sensor" and after_mac.lower().endswith("-motion"):
            stem = after_mac[: -len("-motion")]
            if stem.startswith(("4-", "9-", "18-", "25-")):
                continue
            is_configured_uid = stem.startswith("1-")
            raw_addr = stem[2:] if is_configured_uid else stem
            addr = Address.from_device_id(raw_addr)
            try:
                pair = parse_motion_sensor_where(addr.clean_where, addr.interface)
            except ValueError:
                continue
            if not is_configured_uid or pair in active_motion_pairs:
                surviving_motion_pairs.add(pair)
                continue
            entry_sub_id = getattr(reg_entry, "config_subentry_id", None)
            has_sub_link = isinstance(entry_sub_id, str) and bool(entry_sub_id)
            if has_sub_link and has_motion_sensor_subentry(
                config_entry, pair[0], pair[1], subentry_id=entry_sub_id
            ):
                surviving_motion_pairs.add(pair)
                continue
            if pair in stored_subentry_pairs or has_sub_link:
                stale_bs_by_pair.setdefault(pair, []).append(reg_entry)
            else:
                surviving_motion_pairs.add(pair)
        elif reg_entry.domain == "sensor" and after_mac.lower().endswith("-illuminance"):
            stem = after_mac[: -len("-illuminance")]
            if stem.startswith(("1-", "4-", "18-")):
                continue
            addr = Address.from_device_id(stem)
            try:
                pair = parse_motion_sensor_where(addr.clean_where, addr.interface)
            except ValueError:
                continue
            auto_lux_by_pair.setdefault(pair, []).append(reg_entry)

    pruned = False
    stale_pairs = set(stale_bs_by_pair) | (
        (stored_subentry_pairs - active_motion_pairs) & set(auto_lux_by_pair)
    )
    if stale_pairs:
        configured_lux_pairs: set[tuple[str, str | None]] = set()
        sensor_cfgs = platforms.get("sensor", {})
        if isinstance(sensor_cfgs, Mapping):
            for s_key, s_cfg in sensor_cfgs.items():
                if not isinstance(s_cfg, Mapping):
                    continue
                s_cls = s_cfg.get(CONF_DEVICE_CLASS) or s_cfg.get("device_class")
                if str(s_cfg.get(CONF_WHO, "1" if s_cls == "illuminance" else "")) != "1":
                    continue
                s_addr = Address.from_config(str(s_key), dict(s_cfg))
                try:
                    configured_lux_pairs.add(
                        parse_motion_sensor_where(s_addr.clean_where, s_addr.interface)
                    )
                except ValueError:
                    continue

        for pair in stale_pairs:
            if pair not in surviving_motion_pairs and pair not in configured_lux_pairs:
                for lux_entry in auto_lux_by_pair.get(pair, ()):
                    prune_entity(hass, ent_reg, lux_entry, entry_id)
                    pruned = True
            for bs_entry in stale_bs_by_pair.get(pair, ()):
                prune_entity(hass, ent_reg, bs_entry, entry_id)
                pruned = True

    _sync_tracked_subentry_addresses(hass, config_entry, active_subentry_pairs)
    return pruned


_WHO1_CO_RESIDENT_DEFAULTS: dict[str, tuple[str, str]] = {
    "light": ("Light", "Lighting Device"),
    "switch": ("Switch", "Switch / Relay"),
    "binary_sensor": ("Motion Sensor", "Motion Sensor"),
}


def _canonical_who1_pair(raw_where: str, interface: str | None) -> tuple[str, str | None]:
    """Return canonical ``(point_where, interface)`` for a WHO=1 address."""
    addr = Address.from_device_id(raw_where.removeprefix("1-"))
    eff_iface = interface if interface is not None else addr.interface
    norm = normalize_where(addr.clean_where) or addr.clean_where
    return canonical_point_spelling(norm), eff_iface


def shares_who1_device(gateway: Any, device_id: str, norm_where: str) -> bool:
    """Return True when ``device_id`` targets the shared canonical WHO=1 device for ``norm_where``."""
    if (
        parse_zigbee_where(norm_where, address_family=gateway_address_family(gateway))
        is not None
    ):
        return True
    return _canonical_who1_pair(device_id, None) == _canonical_who1_pair(
        norm_where, None
    )


def _lookup_device_by_identifier(
    dev_reg: Any,
    ident: tuple[str, str],
    config_entry_id: str,
) -> dr.DeviceEntry | None:
    """Return the entry's device matching ``ident`` across HA 2026.8+ and fallback registries."""
    if hasattr(dev_reg, "async_get_device_by_identifier"):
        dev = dev_reg.async_get_device_by_identifier(
            ident, config_entry_id=config_entry_id
        )
        return dev if isinstance(dev, dr.DeviceEntry) else None
    dev = dev_reg.async_get_device(identifiers={ident})
    if (
        isinstance(dev, dr.DeviceEntry)
        and getattr(dev, "config_entry_id", None) == config_entry_id
    ):
        return dev
    return None


def _match_configured_who1_meta(
    platforms: Mapping[str, Any] | None,
    domains: tuple[str, ...],
    target_pair: tuple[str, str | None],
    suffix: str,
    default_manufacturer: str,
) -> tuple[str, str, str] | None:
    """Return ``(name, manufacturer, model)`` for the first configured WHO=1 entry in ``domains``."""
    if not isinstance(platforms, Mapping):
        return None
    for dom in domains:
        dom_cfgs = platforms.get(dom)
        if not isinstance(dom_cfgs, Mapping):
            continue
        default_who = "25" if dom == "binary_sensor" else "1"
        prefix, fallback_model = _WHO1_CO_RESIDENT_DEFAULTS[dom]
        for cfg_key, cfg in dom_cfgs.items():
            if not isinstance(cfg, Mapping) or str(cfg.get(CONF_WHO) or default_who) != "1":
                continue
            if dom == "binary_sensor":
                raw_cls = cfg.get(CONF_DEVICE_CLASS) or cfg.get("device_class")
                if raw_cls not in (None, BinarySensorDeviceClass.MOTION, "motion"):
                    continue
            cfg_addr = Address.from_config(str(cfg_key), dict(cfg))
            if _canonical_who1_pair(cfg_addr.clean_where, cfg_addr.interface) != target_pair:
                continue
            raw_name = cfg.get(CONF_NAME)
            name = (
                str(raw_name).strip()
                if isinstance(raw_name, str) and raw_name.strip()
                else f"{prefix} {suffix}"
            )
            raw_mfg = cfg.get(CONF_MANUFACTURER)
            mfg = (
                str(raw_mfg).strip()
                if isinstance(raw_mfg, str) and raw_mfg.strip()
                else default_manufacturer
            )
            raw_model = cfg.get(CONF_DEVICE_MODEL)
            model = (
                str(raw_model).strip()
                if isinstance(raw_model, str) and raw_model.strip()
                else fallback_model
            )
            return name, mfg, model
    return None


def resolve_who1_device_meta(
    hass: Any,
    gateway: Any,
    platforms: Mapping[str, Any] | None,
    primary: str,
    *,
    config_entry_id: str | None = None,
    default_name: str,
    default_manufacturer: str,
    default_model: str,
    include_motion: bool = True,
    require_registry_co_resident: bool = False,
) -> tuple[str, str, str]:
    """Resolve shared WHO=1 device ``(name, manufacturer, model)`` without clobbering co-residents (#1158).

    Precedence:
    1. Configured ``light`` / ``switch`` (WHO=1) matching ``primary``'s canonical
       ``(where, interface)``.
    2. An existing device in Home Assistant's ``DeviceRegistry`` that hosts a
       bus-discovered or registry-restored ``light`` / ``switch`` entity in
       ``EntityRegistry`` (preserving its non-generic metadata, or healing a
       previously clobbered ``Light Sensor`` / ``Motion Sensor`` device back to
       ``Light`` / ``Switch``).
    3. When ``include_motion`` is True, a configured ``WHO=1`` ``binary_sensor``
       motion entry (YAML or UI ``motion_sensor`` subentry).
    4. When ``require_registry_co_resident`` is False, an existing non-generic
       device in ``DeviceRegistry`` (never inheriting generic ``"Illuminance ..."``
       / ``"Light Sensor"``, or generic ``"Motion Sensor ..."`` when
       ``include_motion`` is False), or healing a previously clobbered device
       hosting a co-resident entity in ``EntityRegistry``.
    5. Caller defaults (``default_name``, ``default_manufacturer``, ``default_model``).
    """
    target_addr = Address.from_device_id(primary)
    target_pair = _canonical_who1_pair(target_addr.clean_where, target_addr.interface)
    suffix = target_addr.suffix
    primary_domains: tuple[str, ...] = ("light", "switch")

    configured_primary = _match_configured_who1_meta(
        platforms, primary_domains, target_pair, suffix, default_manufacturer
    )
    if configured_primary is not None:
        return configured_primary

    existing_dev: dr.DeviceEntry | None = None
    domains_on_device: set[str] = set()
    mac = getattr(gateway, "mac", None)
    if isinstance(mac, str) and mac and config_entry_id:
        zb_parts = parse_zigbee_where(
            primary, address_family=gateway_address_family(gateway)
        )
        if zb_parts is not None:
            candidate_idents: tuple[tuple[str, str], ...] = (
                (DOMAIN, f"{mac}-zigbee-{zb_parts[0]}"),
            )
        else:
            raw_ident = (DOMAIN, f"{mac}-1-{primary.removeprefix('1-')}")
            canon_key = (
                f"{target_pair[0]}{BUS_ROUTING}{target_pair[1]}"
                if target_pair[1]
                else target_pair[0]
            )
            canon_ident = (DOMAIN, f"{mac}-1-{canon_key}")
            candidate_idents = (
                (raw_ident,) if canon_ident == raw_ident else (raw_ident, canon_ident)
            )
        try:
            dev_reg = dr.async_get(hass)
            for cand_ident in candidate_idents:
                existing_dev = _lookup_device_by_identifier(
                    dev_reg, cand_ident, config_entry_id
                )
                if existing_dev is not None:
                    break
        except (AttributeError, KeyError, RuntimeError):
            existing_dev = None

        if existing_dev is not None:
            try:
                ent_reg = er.async_get(hass)
                device_entities = er.async_entries_for_device(
                    ent_reg, existing_dev.id, include_disabled_entities=True
                )
            except (AttributeError, KeyError, RuntimeError):
                device_entities = []
            domains_on_device = {ent.domain for ent in device_entities}

    dev_name: str | None = None
    dev_mfg = default_manufacturer
    dev_model: str | None = None
    if existing_dev is not None:
        dev_name = (
            existing_dev.name
            if isinstance(existing_dev.name, str) and existing_dev.name
            else None
        )
        dev_mfg = (
            existing_dev.manufacturer
            if isinstance(existing_dev.manufacturer, str) and existing_dev.manufacturer
            else default_manufacturer
        )
        dev_model = (
            existing_dev.model
            if isinstance(existing_dev.model, str) and existing_dev.model
            else None
        )
        primary_reg_dom = next(
            (dom for dom in primary_domains if dom in domains_on_device), None
        )
        if primary_reg_dom is not None:
            if dev_model not in ("Light Sensor", "Motion Sensor") and (
                dev_name is not None or dev_model is not None
            ):
                return dev_name or default_name, dev_mfg, dev_model or default_model
            prefix, fallback_model = _WHO1_CO_RESIDENT_DEFAULTS[primary_reg_dom]
            return f"{prefix} {suffix}", dev_mfg, fallback_model

    if include_motion:
        configured_motion = _match_configured_who1_meta(
            platforms, ("binary_sensor",), target_pair, suffix, default_manufacturer
        )
        if configured_motion is not None:
            return configured_motion

    if existing_dev is not None and not require_registry_co_resident:
        is_generic_illum = dev_model == "Light Sensor" and (
            dev_name is None or dev_name == f"Illuminance {suffix}"
        )
        is_generic_motion = (
            not include_motion
            and dev_model == "Motion Sensor"
            and (dev_name is None or dev_name == f"Motion Sensor {suffix}")
        )
        if not is_generic_illum and not is_generic_motion and (
            dev_name is not None or dev_model is not None
        ):
            return dev_name or default_name, dev_mfg, dev_model or default_model
        if include_motion and "binary_sensor" in domains_on_device:
            prefix, fallback_model = _WHO1_CO_RESIDENT_DEFAULTS["binary_sensor"]
            return f"{prefix} {suffix}", dev_mfg, fallback_model

    return default_name, default_manufacturer, default_model
