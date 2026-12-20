"""Legacy myhome.yaml loader and normalizer for backward compatibility."""
from __future__ import annotations

import copy
import os
from collections.abc import Mapping, Sequence
from typing import Any, cast

from homeassistant.const import CONF_MAC, CONF_NAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_bytes
from homeassistant.util.json import json_loads
from homeassistant.util.yaml import loader as yaml_loader

from . import validate
from .const import (
    BUS_ROUTING,
    CONF_BUS_INTERFACE,
    CONF_CENTRAL,
    CONF_DEVICE_MODEL,
    CONF_EXPOSE,
    CONF_FILE_PATH,
    CONF_MANUFACTURER,
    CONF_MEMBERS,
    CONF_PLATFORMS,
    CONF_WHERE,
    CONF_WHO,
    CONF_ZONE,
    DOMAIN,
    LOGGER,
    PLATFORMS,
    normalize_gateway_mac,
)
from .data import MyHOMEConfigEntry
from .repairs import (
    async_create_legacy_yaml_imported_issue,
    async_create_legacy_yaml_parse_error_issue,
    async_delete_legacy_yaml_parse_error_issue,
)
from .where_grammar import (
    canonical_central_zone,
    canonical_point_address,
    canonical_thermo_zone,
    controlled_zone_parts,
    is_four_zone_central_where,
    split_zone_routing,
    zone_number,
)


def _read_legacy_yaml(
    primary_path: str, fallback_path: str | None = None
) -> tuple[str | None, Any, Exception | None]:
    """Check existence and load YAML off the event loop."""
    target_path = primary_path
    try:
        if not os.path.isfile(target_path) and fallback_path and os.path.isfile(fallback_path):
            target_path = fallback_path
        if not os.path.isfile(target_path):
            return None, None, None
        return target_path, yaml_loader.load_yaml(target_path), None
    except Exception as err:
        return target_path, None, err


# The validated myhome.yaml platforms of a gateway, kept in its entry options so its
# devices keep their configuration once myhome.yaml is gone or unreadable (#733).
CONF_MIGRATED_YAML_PLATFORMS = "migrated_yaml_platforms"


def _apply_yaml_platforms(
    yaml_platforms: dict[str, dict[str, dict[str, Any]]],
    configured_platforms: dict[str, dict[str, dict[str, Any]]],
) -> None:
    """Populate configured_platforms from validated YAML platform mappings."""
    # One memo for the whole copy: a device the validator files under several keys
    # (climate zone aliases, the button platform) stays one object.
    memo: dict[int, Any] = {}
    # Keys filed last and without replacing, as in the validator: first the number of a zone
    # written ``#1`` or ``01``, then the bare zone number of a 4-zone central unit (``#0#1`` ->
    # ``1``, ``zone_1``, ``4-1``), also where a saved copy holds the central unit's entry under
    # those keys.
    zone_numbers: list[tuple[str, str, str, Any]] = []
    central_aliases: list[tuple[str, str, Any]] = []
    for plat, devices in yaml_platforms.items():
        if plat in configured_platforms and isinstance(devices, dict):
            for d_id, d_cfg in devices.items():
                runtime_cfg = copy.deepcopy(d_cfg, memo)
                routing = ""
                z_val: str | None = None
                base_z = ""
                eff_routing = ""
                aliases: list[str] = []
                central_keys: set[str] = set()
                if isinstance(runtime_cfg, dict):
                    raw_iface = next(
                        (
                            runtime_cfg[k]
                            for k in (CONF_BUS_INTERFACE, "bus_interface")
                            if k in runtime_cfg and runtime_cfg[k] is not None and runtime_cfg[k] != ""
                        ),
                        None,
                    )
                    if raw_iface is not None:
                        iface_str = str(raw_iface)
                        if (
                            iface_str.isascii()
                            and iface_str.isdigit()
                            and 1 <= len(iface_str) <= 2
                            and int(iface_str) <= 15
                        ):
                            iface_str = iface_str.zfill(2)
                        # A routed device never claims the bare key: that is the local bus's (#408)
                        routing = f"{BUS_ROUTING}{iface_str}"
                    if CONF_ZONE in runtime_cfg or "zone" in runtime_cfg:
                        z_val = str(runtime_cfg.get(CONF_ZONE) or runtime_cfg.get("zone"))
                        base_z, eff_routing = split_zone_routing(z_val, routing)
                        clean_z = base_z.removeprefix("#0#") if base_z.startswith("#0#") else zone_number(base_z)
                        aliases = [f"{clean_z}{eff_routing}"] if eff_routing else [clean_z, f"zone_{clean_z}"]
                        if base_z.startswith("#0#"):
                            central_keys = {*aliases, f"4-{clean_z}{eff_routing}"}
                if d_id in central_keys:
                    central_aliases.append((plat, d_id, runtime_cfg))
                else:
                    configured_platforms[plat][d_id] = runtime_cfg
                if isinstance(runtime_cfg, dict):
                    who, dash, clean_id = d_id.partition("-")
                    is_who4_actuator = (
                        plat in ("switch", "binary_sensor")
                        and str(runtime_cfg.get(CONF_WHO)) == "4"
                    )
                    if dash and who.isascii() and who.isdigit() and not is_who4_actuator:
                        if clean_id in central_keys:
                            central_aliases.append((plat, clean_id, runtime_cfg))
                        else:
                            configured_platforms[plat][clean_id] = runtime_cfg
                    if "where" in runtime_cfg:
                        where_key = (
                            f"4-{runtime_cfg['where']}{routing}"
                            if is_who4_actuator
                            else f"{runtime_cfg['where']}{routing}"
                        )
                        configured_platforms[plat][where_key] = runtime_cfg
                if z_val is not None:
                    configured_platforms[plat][f"{base_z}{eff_routing}"] = runtime_cfg
                    if base_z.startswith("#0#"):
                        central_aliases.extend((plat, alias, runtime_cfg) for alias in aliases)
                    else:
                        configured_platforms[plat].update(dict.fromkeys(aliases, runtime_cfg))
                        # ``1``, ``01`` and ``#1`` are zone 1; ``001`` is all the probes of zone 1, another address.
                        if (
                            (digits := base_z.removeprefix("#")).isascii()
                            and digits.isdigit()
                            and len(digits) <= 2
                            and (canon := canonical_thermo_zone(base_z)) is not None
                        ):
                            bare = f"{canon}{eff_routing}"
                            numbers = [bare, f"4-{bare}"] if eff_routing else [bare, f"4-{bare}", f"zone_{bare}"]
                            zone_numbers.extend((plat, key, bare, runtime_cfg) for key in numbers if key not in aliases)
    for plat, alias, bare, runtime_cfg in zone_numbers:
        # ``4-1`` and ``zone_1`` are whose ``1`` is: one zone under all three.
        configured_platforms[plat].setdefault(alias, configured_platforms[plat].get(bare, runtime_cfg))
    for plat, alias, runtime_cfg in central_aliases:
        configured_platforms[plat].setdefault(alias, runtime_cfg)


def _snapshot(
    yaml_platforms: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """The validated platforms as plain JSON, the way entry options store them."""
    return cast(
        "dict[str, dict[str, Any]]",
        json_loads(json_bytes({p: d for p, d in yaml_platforms.items() if isinstance(d, dict)})),
    )


def _restore_shared_devices(
    snapshot: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Make equal device dicts of a stored snapshot one object again.

    JSON storage turns the aliases of a device into separate copies; the live
    myhome.yaml path hands out one object per device.
    """
    seen: dict[bytes, Any] = {}
    restored: dict[str, dict[str, Any]] = {}
    for plat, devices in snapshot.items():
        restored[plat] = {
            d_id: seen.setdefault(json_bytes(d_cfg), d_cfg) if isinstance(d_cfg, dict) else d_cfg
            for d_id, d_cfg in devices.items()
        }
    return restored


def _canonical_scs_point_address(address: str) -> str:
    """Canonicalize SCS 4-digit points while leaving OpenZigBee ``#9`` addresses untouched."""
    if address.endswith("#9") and "#4#" not in address:
        return address
    return canonical_point_address(address)


def _central_snapshot_target(zone: str, cfg: dict[str, Any]) -> tuple[str, str]:
    """Identity on the local bus or behind one F422, however the interface was stored."""
    interface = cfg.get(CONF_BUS_INTERFACE)
    routing = f"{BUS_ROUTING}{str(interface).zfill(2)}" if interface is not None else ""
    return split_zone_routing(zone, routing)


def canonicalise_imported_platforms(
    snapshot: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """The stored copy with WHO 1 / WHO 2 point addresses in their canonical spelling (#147).

    A copy taken by an earlier beta holds ``where: "0004"`` under the key ``1-0004``,
    the spelling the validator rewrites to ``04`` today; applied as stored it would
    recreate the ``0004`` entity next to the migrated ``04`` one on every boot. The
    ``where``, the ``members`` and the device key are rewritten in a new copy (the
    stored one is not touched). When the copy already has a device under the canonical
    key, that one stays and the 4-digit twin is dropped with a WARNING. Returns the new
    copy and one line per rewritten device: ``plat: old -> new`` for a moved key, or
    ``plat: key members [old] -> [new]`` when only a scope cover's members moved.
    """
    rewritten: list[str] = []
    result: dict[str, dict[str, Any]] = {}
    for plat, devices in snapshot.items():
        new_devices: dict[str, Any] = {}
        central_moved: list[str] = []
        moved_central_targets: set[tuple[str, Any]] = set()
        central_zone_rewrites: list[tuple[tuple[str, Any], str]] = []
        # Treat inline and separate interfaces alike. A canonical entry wins
        # regardless of order, but keep settings found only on its bare-zero twin.
        held_centrals: set[tuple[str, str]] = set()
        zero_defaults: dict[tuple[str, str], dict[str, Any]] = {}
        if plat == "climate":
            for cfg in devices.values():
                if not isinstance(cfg, dict) or not isinstance(zone := cfg.get(CONF_ZONE), str):
                    continue
                target = _central_snapshot_target(zone, cfg)
                if target[0] == "0":
                    zero_defaults.setdefault(("#0", target[1]), {}).update({
                        k: v for k, v in cfg.items()
                        if k not in (CONF_ZONE, CONF_BUS_INTERFACE, CONF_CENTRAL) and v not in (None, "None")
                    })
                elif zone.startswith("#0") and canonical_central_zone(zone) == zone:
                    held_centrals.add(target)
        for d_id, cfg in devices.items():
            # Old YAML validators used Coerce(str) even for an explicit null model.
            if isinstance(cfg, dict):
                for field in (CONF_DEVICE_MODEL, CONF_MANUFACTURER):
                    if cfg.get(field) == "None":
                        cfg = {**cfg, field: None}
            who = str(cfg.get(CONF_WHO, "")) if isinstance(cfg, dict) else ""
            stored_zone = cfg.get(CONF_ZONE) if plat == "climate" and isinstance(cfg, dict) else None
            is_central_cfg = False
            if isinstance(stored_zone, str):
                target = _central_snapshot_target(stored_zone, cfg)
                is_central_cfg = bool(
                    cfg.get(CONF_CENTRAL) or is_four_zone_central_where(stored_zone)
                    or target[0] in ("0", "#0")
                )
                if target in zero_defaults:
                    cfg = {**cfg, **{k: v for k, v in zero_defaults[target].items() if cfg.get(k) is None}}
            if is_central_cfg and isinstance(stored_zone, str) and (fixed_zone := canonical_central_zone(stored_zone)) != stored_zone:
                # 2.0.0 stored ``zone: "0"`` with ``central: true`` as ``#0#0`` (and ``#0#1`` as
                # ``#0##0#1``, ``0#4#01`` as ``#0#0#4#01``), and ``zone: "0"`` without
                # ``central: true`` as ``0`` / ``4-0``; the validator gives ``#0``
                # (``#0#1``, ``#0#4#01``) today. The entry is stored under several keys: the
                # ones that spell the zone move, the others keep their key.
                prefix = "4-" if d_id.startswith("4-") else ""
                key = d_id.removeprefix(prefix)
                new_id = d_id
                if key == stored_zone or key.startswith(f"{stored_zone}{BUS_ROUTING}"):
                    new_id = f"{prefix}{fixed_zone}{key[len(stored_zone):]}"
                if _central_snapshot_target(fixed_zone, cfg) in held_centrals or (
                    new_id != d_id and (new_id in devices or new_id in new_devices)
                ):
                    LOGGER.warning(
                        "Imported copy of myhome.yaml, %s: dropping '%s', the copy already has '%s'",
                        plat, d_id, new_id if new_id != d_id else fixed_zone,
                    )
                    continue
                new_devices[new_id] = {**cfg, CONF_ZONE: fixed_zone, CONF_CENTRAL: True}
                target_key = (fixed_zone, cfg.get(CONF_BUS_INTERFACE))
                rewrite_note = f"{plat}: central unit zone {stored_zone} -> {fixed_zone}"
                if new_id != d_id:
                    moved_central_targets.add(target_key)
                    central_moved.append(f"{plat}: {d_id} -> {new_id}")
                elif (target_key, rewrite_note) not in central_zone_rewrites:
                    central_zone_rewrites.append((target_key, rewrite_note))
                continue
            if plat == "climate" and isinstance(cfg, dict) and isinstance(cfg.get(CONF_ZONE), str):
                base, route = split_zone_routing(cfg[CONF_ZONE], "")
                if (parts := controlled_zone_parts(base)) is not None:
                    # Older snapshots also filed #Z#C under C. Never replay that alias
                    # over the actual zone C, even if it is the first key in the copy.
                    if cfg.get(CONF_BUS_INTERFACE) is not None:
                        route = f"{BUS_ROUTING}{str(cfg[CONF_BUS_INTERFACE]).zfill(2)}"
                    if d_id == f"{parts[1]}{route}" or (not route and d_id == f"zone_{parts[1]}"):
                        rewritten.append(f"{plat}: dropped obsolete alias {d_id} for {base}")
                        continue
            if is_central_cfg and not cfg.get(CONF_CENTRAL):
                new_devices[d_id] = {**cfg, CONF_CENTRAL: True}
                central_moved.append(f"{plat}: {d_id} central -> True")
                continue
            if who not in ("1", "2") or not isinstance(cfg.get(CONF_WHERE), str):
                new_devices[d_id] = cfg
                continue
            where = cfg[CONF_WHERE]
            canonical = _canonical_scs_point_address(where)
            members = cfg.get(CONF_MEMBERS)
            new_members = (
                [_canonical_scs_point_address(str(m)) for m in members]
                if isinstance(members, list)
                else members
            )
            if canonical == where and new_members == members:
                new_devices[d_id] = cfg
                continue
            new_cfg = {**cfg, CONF_WHERE: canonical}
            if new_members != members:
                new_cfg[CONF_MEMBERS] = new_members
            old_prefix = f"{who}-{where}"
            new_id = f"{who}-{canonical}{d_id[len(old_prefix):]}" if d_id.startswith(old_prefix) else d_id
            if new_id != d_id and (new_id in devices or new_id in new_devices):
                LOGGER.warning(
                    "Imported copy of myhome.yaml, %s: dropping '%s' (where '%s'), the copy already "
                    "has '%s' under the canonical spelling",
                    plat, d_id, where, new_id,
                )
                continue
            new_devices[new_id] = new_cfg
            if new_id != d_id:
                rewritten.append(f"{plat}: {d_id} -> {new_id}")
            else:
                rewritten.append(f"{plat}: {d_id} members {members} -> {new_members}")
        result[plat] = new_devices
        # One line per moved key; unmoved central units report their zone rewrite once per target.
        rewritten.extend(central_moved)
        rewritten.extend(
            note for target_key, note in central_zone_rewrites if target_key not in moved_central_targets
        )
    return result, rewritten


def _gateway_name(entry: MyHOMEConfigEntry) -> str:
    """Identify the gateway in legacy YAML repairs."""
    return str(entry.data.get(CONF_NAME) or entry.data.get(CONF_MAC) or entry.entry_id)


def migrate_legacy_yaml_to_entry_options(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    yaml_platforms: dict[str, dict[str, dict[str, Any]]],
) -> bool:
    """Keep a copy of the validated myhome.yaml platforms in the entry options.

    The first copy raises the ``legacy_yaml_imported`` notice. Every later boot that
    reads myhome.yaml refreshes the copy when the file changed, so removing the file
    keeps its latest content rather than the one of the upgrade. Returns whether the
    options changed.
    """
    # The validator already spells point addresses canonically; this guards the copy.
    snapshot, _ = canonicalise_imported_platforms(_snapshot(yaml_platforms))
    previous = entry.options.get(CONF_MIGRATED_YAML_PLATFORMS)
    if snapshot == previous or (previous is None and not any(snapshot.values())):
        return False
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_MIGRATED_YAML_PLATFORMS: snapshot}
    )
    if previous is None:
        async_create_legacy_yaml_imported_issue(hass, entry.entry_id, _gateway_name(entry))
    else:
        LOGGER.info(
            "myhome.yaml changed for gateway %s; updated the imported copy",
            entry.data.get(CONF_MAC),
        )
    return True


def _apply_imported_copy(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    configured_platforms: dict[str, dict[str, dict[str, Any]]],
) -> None:
    """Fall back to the copy of myhome.yaml imported into the entry options.

    A copy with 4-digit area-0 points is moved to the canonical spelling before it
    is applied, and the moved copy is stored, so the registry migration that follows
    and the platforms see one and the same address (#147).
    """
    raw_imported = entry.options.get(CONF_MIGRATED_YAML_PLATFORMS)
    if not isinstance(raw_imported, dict) or not any(raw_imported.values()):
        return
    imported, rewritten = canonicalise_imported_platforms(raw_imported)
    if rewritten or imported != raw_imported:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_MIGRATED_YAML_PLATFORMS: imported}
        )
        if rewritten:
            LOGGER.info(
                "Imported copy of myhome.yaml for gateway %s: %d point address(es) moved to the "
                "canonical spelling (%s)",
                entry.data.get(CONF_MAC), len(rewritten), "; ".join(rewritten),
            )
    _apply_yaml_platforms(_restore_shared_devices(imported), configured_platforms)
    LOGGER.info(
        "Using the imported copy of myhome.yaml for gateway %s: the file is missing, "
        "unreadable or has no section for this gateway",
        entry.data.get(CONF_MAC),
    )


def _same_mac(first: Any, second: Any) -> bool:
    """Whether two MAC or EUI-64 spellings (colons, hyphens, dots, raw hex) name the same gateway.

    ``normalize_gateway_mac`` falls back via ``dr.format_mac`` and never raises on string inputs,
    so two equal malformed strings still compare equal.
    """
    first_str, second_str = str(first), str(second)
    return (normalize_gateway_mac(first_str) or first_str) == (
        normalize_gateway_mac(second_str) or second_str
    )


def _log_mac_mismatch(hass: HomeAssistant, entry: MyHOMEConfigEntry, keys: list[Any]) -> None:
    """Warn when myhome.yaml has gateway sections but none under this gateway's MAC (#106).

    Sections that belong to another configured gateway are not a mismatch.
    """
    # Disabled entries count as well: the entry still exists and owns its section, so a
    # file keyed only by a disabled gateway stays at DEBUG. This differs from the
    # top-level-platforms path of _load_live_yaml, which counts enabled gateways only.
    # Entries without a MAC are skipped rather than compared against "None".
    other_macs: list[str] = []
    for other in hass.config_entries.async_entries(DOMAIN):
        if other is entry or getattr(other, "entry_id", None) == entry.entry_id:
            continue
        other_data = getattr(other, "data", None)
        if not isinstance(other_data, Mapping):
            continue
        other_mac = other_data.get(CONF_MAC)
        if other_mac is None:
            uid = getattr(other, "unique_id", None)
            if isinstance(uid, str) and uid:
                other_mac = uid
        if other_mac is not None:
            other_macs.append(str(other_mac))
    orphans = [k for k in keys if not any(_same_mac(k, mac) for mac in other_macs)]
    if not orphans:
        LOGGER.debug(
            "myhome.yaml has no section for gateway %s; its sections belong to other gateways",
            entry.data.get(CONF_MAC),
        )
        return
    LOGGER.warning(
        "myhome.yaml has no section for gateway %s; sections found under %s match no configured "
        "gateway. Rename the section to this gateway's MAC to load it",
        entry.data.get(CONF_MAC),
        ", ".join(str(k) for k in orphans),
    )


async def load_legacy_myhome_yaml(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    configured_platforms: dict[str, dict[str, dict[str, Any]]],
    platforms: Sequence[Platform | str] = PLATFORMS,
    configured_expose: list[dict[str, Any]] | None = None,
) -> None:
    """Load legacy myhome.yaml if present for seamless backward-compatibility.

    When the file yields no section for this gateway (missing, empty, unparsable,
    invalid, or without this gateway's MAC), the copy imported into the entry
    options takes its place.
    """
    if not await _load_live_yaml(
        hass, entry, configured_platforms, platforms, configured_expose
    ):
        _apply_imported_copy(hass, entry, configured_platforms)


async def _load_live_yaml(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    configured_platforms: dict[str, dict[str, dict[str, Any]]],
    platforms: Sequence[Platform | str],
    configured_expose: list[dict[str, Any]] | None = None,
) -> bool:
    """Apply this gateway's section of myhome.yaml; whether the file had one."""
    _opt_path = entry.options.get(CONF_FILE_PATH) or entry.options.get("file_path")
    primary_path = str(_opt_path) if _opt_path else hass.config.path("myhome.yaml")
    fallback_path = "/config/myhome.yaml" if primary_path != "/config/myhome.yaml" else None

    resolved_path: str | None = primary_path
    try:
        resolved_path, raw_yaml, parse_err = await hass.async_add_executor_job(
            _read_legacy_yaml, primary_path, fallback_path
        )
        if parse_err is not None:
            raise parse_err
        if resolved_path is None or raw_yaml is None or raw_yaml == {}:
            async_delete_legacy_yaml_parse_error_issue(hass, entry.entry_id)
            return False
        if not isinstance(raw_yaml, dict):
            raise ValueError("Expected a mapping of gateway MAC addresses or platforms at the top level")

        # Support single-gateway config without MAC address header at root level
        if any(plat in raw_yaml for plat in platforms) or CONF_EXPOSE in raw_yaml:
            configured_gateways = [
                e
                for e in hass.config_entries.async_entries(DOMAIN)
                if not getattr(e, "disabled_by", None)
            ]
            if len(configured_gateways) <= 1:
                raw_yaml = {entry.data[CONF_MAC]: raw_yaml}
            else:
                raise ValueError(
                    "myhome.yaml contains top-level platform configurations without a gateway MAC, "
                    f"but {len(configured_gateways)} gateways are configured. "
                    "Please specify the gateway MAC address header in myhome.yaml."
                )

        # Ensure every gateway has mac and every device has where set if omitted
        for gw_key, gw_val in raw_yaml.items():
            if isinstance(gw_val, dict):
                if CONF_MAC not in gw_val:
                    gw_val[CONF_MAC] = str(gw_key)
                for plat, devs in gw_val.items():
                    # climate devices are addressed by `zone` (default "#0") and expose
                    # entries use named slugs (or WHO=13 with no `where`).
                    if plat in ("climate", CONF_EXPOSE) or not isinstance(devs, dict):
                        continue
                    for d_key, d_val in devs.items():
                        if isinstance(d_val, dict) and "where" not in d_val and "zone" not in d_val:
                            d_val["where"] = str(d_key)

        _validated = validate.config_schema(raw_yaml)
        raw_entry_mac = entry.data[CONF_MAC]
        formatted_entry_mac = normalize_gateway_mac(raw_entry_mac) or str(raw_entry_mac)
        mac_key = None
        if formatted_entry_mac in _validated:
            mac_key = formatted_entry_mac
        elif raw_entry_mac in _validated:
            mac_key = raw_entry_mac
        else:
            for k in _validated:
                if normalize_gateway_mac(k) == formatted_entry_mac:
                    mac_key = k
                    break
        if mac_key is None:
            _log_mac_mismatch(hass, entry, list(_validated))
            async_delete_legacy_yaml_parse_error_issue(hass, entry.entry_id)
            return False
        if configured_expose is not None:
            yaml_expose = _validated[mac_key].get(CONF_EXPOSE, [])
            if isinstance(yaml_expose, list):
                configured_expose.extend(yaml_expose)
        yaml_platforms = _validated[mac_key].get(CONF_PLATFORMS, {})
        _apply_yaml_platforms(yaml_platforms, configured_platforms)
        migrate_legacy_yaml_to_entry_options(hass, entry, yaml_platforms)
        LOGGER.info(
            "Loaded legacy myhome.yaml configuration for gateway %s (%s platforms)",
            entry.data[CONF_MAC],
            len(yaml_platforms),
        )
    except Exception as e:
        path = resolved_path or primary_path
        LOGGER.error("Failed to parse myhome.yaml from %s: %s", path, e)
        async_create_legacy_yaml_parse_error_issue(
            hass, entry.entry_id, _gateway_name(entry), path, str(e) or type(e).__name__
        )
        return False
    async_delete_legacy_yaml_parse_error_issue(hass, entry.entry_id)
    return True
