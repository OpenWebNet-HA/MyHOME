"""Config entry, entity registry, and device registry migration and cleanup helpers."""
from __future__ import annotations

import re
from typing import Any, Protocol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    label_registry as lr,
)

from .const import (
    CONF_COVER_TRAVEL_TIMES,
    CONF_SERIAL_PORT,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    LOGGER,
    SUBENTRY_TYPE_EXPOSE,
    normalize_gateway_mac,
)
from .data import MyHOMEConfigEntry
from .where_grammar import canonical_point_address, canonical_point_spelling


class GatewayProtocol(Protocol):
    """Protocol for gateway instances inspected during device pruning."""

    @property
    def unique_id(self) -> str | None: ...

    @property
    def id(self) -> str | None: ...


def _strip_name_prefix(entity_name: str, prefix: str) -> str | None:
    """Strip ``prefix`` from ``entity_name`` at a separator boundary.

    Returns ``""`` on an exact case-insensitive match, the trimmed suffix
    when separated by whitespace/``-``/``:``, or ``None`` otherwise.
    """
    if (
        not prefix
        or len(entity_name) < len(prefix)
        or entity_name[: len(prefix)].casefold() != prefix.casefold()
    ):
        return None
    tail = entity_name[len(prefix) :]
    stripped = tail.lstrip(" -:")
    if not stripped:
        return ""
    if len(stripped) == len(tail):
        return None
    return stripped


def _strip_name_suffix(entity_name: str, suffix: str) -> str | None:
    """Strip ``suffix`` from ``entity_name`` at a separator boundary."""
    if (
        not suffix
        or len(entity_name) <= len(suffix)
        or entity_name[-len(suffix) :].casefold() != suffix.casefold()
    ):
        return None
    head = entity_name[: -len(suffix)]
    stripped = head.rstrip(" -:")
    if not stripped or len(stripped) == len(head):
        return None
    return stripped


def _can_clear_entity_own_name(
    registry_entry: er.RegistryEntry,
    device: dr.DeviceEntry,
    *,
    allow_area_move: bool,
) -> bool:
    """Return True when clearing the entity's own name satisfies HA 2026.11+ area rules.

    Home Assistant 2026.11+ rejects clearing ``name`` on a device-attached entity
    that still owns a distinct ``area_id`` (``_has_own_area_without_own_name``).
    Clearing is safe when the entity has no own area, matches the device's area,
    or (for sole-entity devices) the device has no area yet so the area moves to
    the device.
    """
    return (
        registry_entry.area_id is None
        or device.area_id == registry_entry.area_id
        or (allow_area_move and device.area_id is None)
    )


def _apply_cleared_own_name(
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    entity_id: str,
    registry_entry: er.RegistryEntry,
    device: dr.DeviceEntry,
    *,
    target_entity_name: str | None,
    target_device_name: str | None = None,
    allow_area_move: bool = False,
) -> tuple[er.RegistryEntry | None, dr.DeviceEntry | None]:
    """Update device and entity registries via public APIs when clearing an entity's name."""
    if not _can_clear_entity_own_name(
        registry_entry, device, allow_area_move=allow_area_move
    ):
        return registry_entry, None

    move_area_to_device = (
        allow_area_move
        and registry_entry.area_id is not None
        and device.area_id is None
    )
    updated_device: dr.DeviceEntry | None = None
    if target_device_name is not None and move_area_to_device:
        updated_device = device_registry.async_update_device(
            device.id,
            name_by_user=target_device_name,
            area_id=registry_entry.area_id,
        )
    elif target_device_name is not None:
        updated_device = device_registry.async_update_device(
            device.id,
            name_by_user=target_device_name,
        )
    elif move_area_to_device:
        updated_device = device_registry.async_update_device(
            device.id,
            area_id=registry_entry.area_id,
        )

    if registry_entry.area_id is not None:
        updated_entry = entity_registry.async_update_entity(
            entity_id,
            name=target_entity_name,
            area_id=None,
        )
    else:
        updated_entry = entity_registry.async_update_entity(
            entity_id,
            name=target_entity_name,
        )
    return updated_entry, updated_device


def migrate_legacy_entity_name(
    hass: HomeAssistant,
    entity_id: str,
    registry_entry: er.RegistryEntry | None,
    legacy_name: str | None,
    *,
    is_primary_entity: bool | None = None,
    allow_device_rename: bool = True,
) -> tuple[er.RegistryEntry | None, dr.DeviceEntry | None]:
    """Migrate a pre-v2 ``has_entity_name=False`` custom entity name via public APIs.

    Pre-v2 entities stored their full friendly name in ``entry.name`` while their
    auto-generated device carried a default name (e.g. ``Light 21``). When v2
    attaches the entity to its device with ``has_entity_name = True``, Home
    Assistant 2026.11+ dynamically computes ``"{device_name} {entry.name}"``.
    Moving the legacy name onto ``device.name_by_user`` (for primary or standalone
    single-entity devices) and clearing or unprefixing ``entry.name`` via public
    ``DeviceRegistry.async_update_device`` and ``EntityRegistry.async_update_entity``
    preserves the exact user-visible name across Home Assistant 2026.8 through
    2026.12+ without calling private registry internals.
    """
    if (
        not legacy_name
        or registry_entry is None
        or not registry_entry.device_id
        or registry_entry.name != legacy_name
    ):
        return registry_entry, None

    device_registry = dr.async_get(hass)
    device = device_registry.async_get(registry_entry.device_id)
    if not isinstance(device, dr.DeviceEntry):
        return registry_entry, None

    entity_registry = er.async_get(hass)
    is_primary = (
        not registry_entry.original_name
        if is_primary_entity is None
        else is_primary_entity
    )
    is_sole_entity = allow_device_rename and (
        is_primary
        or not any(
            other.entity_id != entity_id and other.entity_category is None
            for other in er.async_entries_for_device(
                entity_registry, device.id, include_disabled_entities=True
            )
        )
    )

    if is_sole_entity and device.name_by_user is None:
        original_name = registry_entry.original_name
        if is_primary:
            target_device_name = legacy_name
            target_entity_name: str | None = None
        elif original_name and (
            base_name := _strip_name_suffix(legacy_name, original_name)
        ):
            target_device_name = base_name
            target_entity_name = None
        else:
            target_device_name = legacy_name
            target_entity_name = ""

        return _apply_cleared_own_name(
            entity_registry,
            device_registry,
            entity_id,
            registry_entry,
            device,
            target_entity_name=target_entity_name,
            target_device_name=target_device_name,
            allow_area_move=True,
        )

    effective_device_name = device.name_by_user or device.name or ""
    stripped = _strip_name_prefix(legacy_name, effective_device_name)
    if stripped is None:
        return registry_entry, None

    if stripped == "":
        return _apply_cleared_own_name(
            entity_registry,
            device_registry,
            entity_id,
            registry_entry,
            device,
            target_entity_name=None if is_primary else "",
            allow_area_move=is_sole_entity,
        )

    # On HA 2026.11+ (dynamic naming), strip the device-name prefix from entry.name
    # so "{device_name} {entry.name}" keeps the legacy friendly name.
    # On HA 2026.8-2026.10, entry.name is rendered verbatim without prefixing.
    if hasattr(registry_entry, "compat_name") and registry_entry.area_id is None:
        updated_entry = entity_registry.async_update_entity(
            entity_id,
            name=stripped,
        )
        return updated_entry, None

    return registry_entry, None


def _device_for_identifier(
    device_registry: dr.DeviceRegistry, entry: ConfigEntry, identifier: tuple[str, str]
) -> dr.DeviceEntry | None:
    """Return the entry's device carrying ``identifier``.

    Identifiers are only unique per config entry since core 2026.8, so the
    lookup is scoped to this entry (``async_get_device`` is deprecated).
    """
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        if identifier in device.identifiers:
            return device
    return None


def can_remove_entry_device(
    device: object,
    config_entry_id: str,
) -> bool:
    """Return True when ``device`` is non-composite and owned solely by ``config_entry_id``.

    Since Home Assistant 2026.8, each non-composite device belongs to a single
    config entry (``device.config_entry_id``) and ``async_update_device(...,
    remove_config_entry_id=...)`` is deprecated (breaks in 2027.8.0). Checking
    non-composite status and ownership before ``async_remove_device`` ensures a
    pre-migration composite device or a device belonging to another config entry
    is never removed.
    """
    if device is None or getattr(device, "is_composite_device", False) is True:
        return False
    owner_entry_id = getattr(device, "config_entry_id", None)
    if owner_entry_id is not None:
        return bool(owner_entry_id == config_entry_id)
    entries = getattr(device, "config_entries", None)
    return not (
        isinstance(entries, (set, frozenset))
        and not (entries <= {config_entry_id})
    )


def migrate_entry_and_registries(
    hass: HomeAssistant,
    entry: ConfigEntry,
    configured_platforms: dict[str, dict[str, dict[str, Any]]],
) -> None:
    """Migrate config entry, entity registry, and device registry to modern canonical identifiers."""
    # Migrating the config entry's unique_id if it was not formatted to the recommended hass standard
    normalized_uid = normalize_gateway_mac(entry.unique_id)
    if normalized_uid is not None and entry.unique_id != normalized_uid:
        hass.config_entries.async_update_entry(entry, unique_id=normalized_uid)
        LOGGER.warning("Migrating config entry unique_id to %s", entry.unique_id)

    entity_registry = er.async_get(hass)
    _mac = normalize_gateway_mac(entry.data[CONF_MAC]) or str(entry.data[CONF_MAC])

    _domain_to_who = {
        "light": "1",
        "cover": "2",
        "switch": "1",
        "media_player": "16",
        "climate": "4",
        "lock": "6",
    }

    registry_entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    for reg_entry in registry_entries:
        parts = reg_entry.unique_id.split("-")
        # Old unique_id format: MAC-WHERE (MAC may be formatted with colons or raw hex)
        is_matching_mac = False
        mac_prefix = parts[0] if parts else ""
        if mac_prefix == _mac or mac_prefix == entry.data[CONF_MAC]:
            is_matching_mac = True
        elif mac_prefix:
            try:
                is_matching_mac = normalize_gateway_mac(mac_prefix) == _mac
            except Exception:
                is_matching_mac = False

        if not is_matching_mac:
            continue

        after_mac = reg_entry.unique_id[len(mac_prefix) + 1 :]

        if reg_entry.domain == "button":
            btn_type = (
                "disable"
                if after_mac.endswith("-disable")
                else "enable"
                if after_mac.endswith("-enable")
                else None
            )
            if btn_type:
                raw_where = after_mac[: -len(btn_type) - 1]
                subparts = raw_where.split("-")
                if len(subparts) == 1:
                    # Missing WHO (2.0b3 unique_id format {mac}-{where}-{btn_type})
                    who = None
                    device_registry = dr.async_get(hass)
                    if reg_entry.device_id:
                        dev = device_registry.async_get(reg_entry.device_id)
                        if dev:
                            for ident in dev.identifiers:
                                if len(ident) == 2 and ident[0] == DOMAIN:
                                    id_parts = str(ident[1]).split("-")
                                    if len(id_parts) >= 3 and id_parts[1].isdigit():
                                        who = id_parts[1]
                                        break
                    if not who:
                        gw_platforms = configured_platforms
                        if "cover" in gw_platforms and (
                            raw_where in gw_platforms["cover"]
                            or f"2-{raw_where}" in gw_platforms["cover"]
                        ):
                            who = "2"
                        else:
                            who = "1"

                    target_unique_id = f"{_mac}-{who}-{raw_where}-{btn_type}"
                    existing_canonical_id = entity_registry.async_get_entity_id(
                        "button", DOMAIN, target_unique_id
                    )
                    if existing_canonical_id and existing_canonical_id != reg_entry.entity_id:
                        try:
                            entity_registry.async_remove(reg_entry.entity_id)
                            LOGGER.info(
                                "Pruned duplicate button entity %s in favor of %s",
                                reg_entry.entity_id,
                                existing_canonical_id,
                            )
                        except Exception as err:
                            LOGGER.warning(
                                "Could not prune duplicate button entity %s: %s",
                                reg_entry.entity_id,
                                err,
                            )
                    else:
                        try:
                            if reg_entry.entity_id.endswith(
                                "_2"
                            ) and not entity_registry.async_get(reg_entry.entity_id[:-2]):
                                entity_registry.async_update_entity(
                                    reg_entry.entity_id,
                                    new_unique_id=target_unique_id,
                                    new_entity_id=reg_entry.entity_id[:-2],
                                )
                            else:
                                entity_registry.async_update_entity(
                                    reg_entry.entity_id,
                                    new_unique_id=target_unique_id,
                                )
                            reloaded_entry = entity_registry.async_get(reg_entry.entity_id)
                            if reloaded_entry is not None:
                                reg_entry = reloaded_entry
                            LOGGER.info(
                                "Migrated button entity %s to canonical unique_id %s",
                                reg_entry.entity_id,
                                target_unique_id,
                            )
                        except ValueError as err:
                            LOGGER.warning(
                                "Could not auto-migrate button entity %s: %s",
                                reg_entry.entity_id,
                                err,
                            )
                elif mac_prefix != _mac:
                    target_unique_id = f"{_mac}-{after_mac}"
                    if not entity_registry.async_get_entity_id(
                        "button", DOMAIN, target_unique_id
                    ):
                        try:
                            entity_registry.async_update_entity(
                                reg_entry.entity_id, new_unique_id=target_unique_id
                            )
                            reloaded_entry = entity_registry.async_get(reg_entry.entity_id)
                            if reloaded_entry is not None:
                                reg_entry = reloaded_entry
                        except ValueError:
                            pass
            continue

        # Other platforms (light, cover, switch, media_player, climate)
        subparts = after_mac.split("-")
        if len(subparts) == 1:
            where_part = subparts[0]
            who = _domain_to_who.get(reg_entry.domain)
            if who:
                new_unique_id = f"{_mac}-{who}-{where_part}"
                if not entity_registry.async_get_entity_id(
                    reg_entry.domain, DOMAIN, new_unique_id
                ):
                    try:
                        entity_registry.async_update_entity(
                            reg_entry.entity_id, new_unique_id=new_unique_id
                        )
                        reloaded_entry = entity_registry.async_get(
                            reg_entry.entity_id
                        )  # reload
                        if reloaded_entry is not None:
                            reg_entry = reloaded_entry
                        LOGGER.info(
                            "Resurrecting orphaned MyHOME entity %s to new unique_id %s",
                            reg_entry.entity_id,
                            new_unique_id,
                        )
                    except ValueError as e:
                        LOGGER.warning(
                            "Could not auto-migrate entity %s to %s: %s",
                            reg_entry.entity_id,
                            new_unique_id,
                            e,
                        )

                # Also migrate matching device in device_registry if present so custom device names and areas are preserved
                device_registry = dr.async_get(hass)
                old_device = (
                    _device_for_identifier(
                        device_registry, entry, (DOMAIN, f"{_mac}-{where_part}")
                    )
                    or _device_for_identifier(
                        device_registry,
                        entry,
                        (DOMAIN, f"{entry.data[CONF_MAC]}-{where_part}"),
                    )
                    or (
                        device_registry.async_get(reg_entry.device_id)
                        if reg_entry.device_id
                        else None
                    )
                )
                if old_device:
                    try:
                        device_registry.async_update_device(
                            old_device.id,
                            new_identifiers={(DOMAIN, f"{_mac}-{who}-{where_part}")},
                        )
                    except Exception as e:
                        LOGGER.warning(
                            "Could not auto-migrate device %s to new identifier: %s",
                            old_device.id,
                            e,
                        )
        elif mac_prefix != _mac:
            new_unique_id = f"{_mac}-{after_mac}"
            if not entity_registry.async_get_entity_id(
                reg_entry.domain, DOMAIN, new_unique_id
            ):
                try:
                    entity_registry.async_update_entity(
                        reg_entry.entity_id, new_unique_id=new_unique_id
                    )
                    reloaded_entry = entity_registry.async_get(reg_entry.entity_id)
                    if reloaded_entry is not None:
                        reg_entry = reloaded_entry
                except ValueError:
                    pass

    try:
        migrate_canonical_point_addresses(hass, entry)
    except Exception as err:  # pylint: disable=broad-except  # a registry problem must not block the setup
        LOGGER.warning("Could not migrate 4-digit point addresses to their canonical spelling: %s", err)

    prune_removed_cover_calibration_buttons(hass, entry)


def prune_removed_cover_calibration_buttons(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    gateway_mac: str | None = None,
) -> int:
    """Remove retired cover calibration button entities from the entity registry.

    v2.1.0 replaced ``button.<cover>_calibrate_travel_time`` and
    ``button.<gateway>_calibrate_all_covers`` with device ``configuration_url``
    deep-links to the MyHOME panel while keeping ``myhome.calibrate_cover`` and
    ``myhome.stop_cover_calibration`` for automations.
    """
    entity_registry = er.async_get(hass)
    if getattr(entity_registry, "entities", None) is None:
        return 0
    raw_mac = str(entry.data.get(CONF_MAC, "") or "")
    candidates = [m for m in (raw_mac, gateway_mac or "") if m]
    if not candidates:
        return 0
    formatted_macs: set[str] = set()
    raw_macs: set[str] = set()
    for candidate in candidates:
        raw_macs.add(candidate.lower())
        formatted = normalize_gateway_mac(candidate) or dr.format_mac(candidate)
        formatted_macs.add(formatted.lower())
        raw_macs.add(formatted.lower())

    removed = 0
    empty_device_candidates: set[str] = set()
    for reg_entry in list(er.async_entries_for_config_entry(entity_registry, entry.entry_id)):
        if (
            reg_entry.domain != "button"
            or reg_entry.platform != DOMAIN
            or not reg_entry.unique_id
        ):
            continue
        uid = reg_entry.unique_id
        is_gateway_btn = False
        is_cover_btn = False
        if uid.endswith("-calibrate-all-covers"):
            mac_part = uid[: -len("-calibrate-all-covers")]
            if mac_part:
                norm_mac = (normalize_gateway_mac(mac_part) or dr.format_mac(mac_part)).lower()
                is_gateway_btn = mac_part.lower() in raw_macs or norm_mac in formatted_macs
        elif uid.endswith("-calibrate"):
            stem = uid[: -len("-calibrate")]
            mac_part, sep, dev_part = stem.partition("-2-")
            if sep and mac_part and dev_part:
                norm_mac = (normalize_gateway_mac(mac_part) or dr.format_mac(mac_part)).lower()
                is_cover_btn = mac_part.lower() in raw_macs or norm_mac in formatted_macs
        if is_gateway_btn or is_cover_btn:
            entity_registry.async_remove(reg_entry.entity_id)
            if is_cover_btn and reg_entry.device_id:
                empty_device_candidates.add(reg_entry.device_id)
            LOGGER.info(
                "Removed retired cover calibration button %s (%s)",
                reg_entry.entity_id,
                reg_entry.unique_id,
            )
            removed += 1
    if empty_device_candidates:
        device_registry = dr.async_get(hass)
        for dev_id in empty_device_candidates:
            dev = device_registry.async_get(dev_id)
            if not can_remove_entry_device(dev, entry.entry_id):
                continue
            if er.async_entries_for_device(
                entity_registry, dev_id, include_disabled_entities=True
            ):
                continue
            device_registry.async_remove_device(dev_id)
    return removed


# Platforms whose unique ids may carry a WHO 1 / WHO 2 point address:
# {mac}-{who}-{where}[#4#{iface}][-{suffix}]. The WHO in the id is the predicate: a WHO 1
# motion / illuminance sensor ({mac}-1-0004-motion) is a point, a WHO 25 CEN button
# ({mac}-25-0004) or a WHO 4 probe ({mac}-4-0004-temperature) is not and does not match.
_POINT_ADDRESS_DOMAINS = ("light", "switch", "cover", "button", "binary_sensor", "sensor")
_POINT_ADDRESS_ID = re.compile(r"^(?P<who>[12])-(?P<where>\d{4})(?P<tail>(?:[#-].*)?)$")
# A WHO 1 area-0 point already in its canonical spelling (1-04, 1-09#4#01).
_CANONICAL_AREA0_ID = re.compile(r"^1-0[1-9](?:#.*)?$")
# A WHO 1 motion / illuminance entity at an area-0 point, after the rename or already canonical
# (1-04-motion, 1-04#4#01-illuminance). Bus discovery spells the same sensor without the WHO:
# {mac}-04-motion / {mac}-04-illuminance (only its device identifier carries {mac}-1-04).
_WHO1_SENSOR_ID = re.compile(r"^1-(?P<where>0[1-9](?:#[^-]*)?)(?P<suffix>-.+)$")


def _canonical_point_id(after_mac: str) -> str | None:
    """``1-0004`` -> ``1-04`` (also ``2-0009#4#01``, ``1-0004-disable``); None when nothing is rewritten."""
    if (match := _POINT_ADDRESS_ID.match(after_mac)) is None:
        return None
    if match["tail"].startswith("#9"):
        return None
    # Silent: the registry spelling is not something the user can fix in myhome.yaml;
    # validate.py warns once about the yaml spelling itself.
    canonical = canonical_point_spelling(match["where"])
    if canonical == match["where"]:
        return None
    return f"{match['who']}-{canonical}{match['tail']}"


def migrate_canonical_point_addresses(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move entities and devices of 4-digit point spellings (``0004``) to the canonical one (``04``).

    myhome.yaml now resolves ``0004`` to ``04`` (#147). The entity created under the old
    spelling keeps its entity_id, name and area under the new unique id; a duplicate that bus
    discovery created under the canonical spelling in this config entry is removed in its favour,
    and only once the rename has succeeded (the registry refuses a rename to a unique id in use,
    so the duplicate is taken out first and put back if the rename fails). A duplicate held by
    another config entry is a collision: nothing is touched and a WARNING says so. Running the
    migration again finds nothing to do.
    """
    if CONF_SERIAL_PORT in entry.data:
        return
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)
    label_registry = lr.async_get(hass)
    mac = normalize_gateway_mac(entry.data[CONF_MAC]) or str(entry.data[CONF_MAC])
    prefix = f"{mac}-"

    for reg_entry in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        if reg_entry.domain not in _POINT_ADDRESS_DOMAINS or not reg_entry.unique_id.startswith(prefix):
            continue
        if (new_tail := _canonical_point_id(reg_entry.unique_id[len(prefix):])) is None:
            # Already canonical (an earlier run renamed it, or the yaml said 04 from the start):
            # the twin cleanups below still apply.
            if reg_entry.domain in ("switch", "cover") and _CANONICAL_AREA0_ID.match(reg_entry.unique_id[len(prefix):]):
                _remove_ghost_light(entity_registry, entry, reg_entry.entity_id, reg_entry.unique_id)
            elif reg_entry.domain in ("binary_sensor", "sensor"):
                _merge_bus_sensor_twin(entity_registry, entry, reg_entry.domain, reg_entry.entity_id, prefix, reg_entry.unique_id)
            continue
        new_unique_id = f"{prefix}{new_tail}"
        duplicate_id = entity_registry.async_get_entity_id(reg_entry.domain, DOMAIN, new_unique_id)
        duplicate = entity_registry.async_get(duplicate_id) if duplicate_id else None
        if duplicate is not None and duplicate.config_entry_id != entry.entry_id:
            LOGGER.warning(
                "Not migrating %s to unique_id %s: %s of another config entry already holds it",
                reg_entry.entity_id, new_unique_id, duplicate.entity_id,
            )
            continue
        if duplicate is not None:
            # The bus-created twin of this config entry: out of the way for the rename.
            entity_registry.async_remove(duplicate.entity_id)
        try:
            entity_registry.async_update_entity(reg_entry.entity_id, new_unique_id=new_unique_id)
        except ValueError as err:
            LOGGER.warning("Could not migrate %s to unique_id %s: %s", reg_entry.entity_id, new_unique_id, err)
            if duplicate is not None:
                # Put the twin back as it was (the registry restores a removed entity's
                # entity_id, name, icon, area and labels on re-creation).
                entity_registry.async_get_or_create(
                    duplicate.domain,
                    duplicate.platform,
                    duplicate.unique_id,
                    config_entry=entry,
                    device_id=duplicate.device_id,
                    original_name=duplicate.original_name,
                )
            continue
        LOGGER.info("Migrated %s to unique_id %s", reg_entry.entity_id, new_unique_id)
        if duplicate is not None:
            _carry_entity_customisations(entity_registry, reg_entry.entity_id, duplicate)
            LOGGER.info("Removed %s, a duplicate of %s under the canonical address", duplicate.entity_id, reg_entry.entity_id)
        if new_tail.startswith("1-") and reg_entry.domain in ("switch", "cover"):
            _remove_ghost_light(entity_registry, entry, reg_entry.entity_id, new_unique_id)
        elif reg_entry.domain in ("binary_sensor", "sensor"):
            _merge_bus_sensor_twin(entity_registry, entry, reg_entry.domain, reg_entry.entity_id, prefix, new_unique_id)

    _migrate_expose_subentries(hass, entry)
    _migrate_cover_travel_times(hass, entry)

    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        identifiers = set(device.identifiers)
        renamed = {
            ident: (DOMAIN, f"{prefix}{new_tail}")
            for ident in identifiers
            if ident[0] == DOMAIN
            and str(ident[1]).startswith(prefix)
            and (new_tail := _canonical_point_id(str(ident[1])[len(prefix):])) is not None
        }
        if not renamed:
            continue
        colliding = [
            other
            for new_ident in renamed.values()
            if (other := _device_for_identifier(device_registry, entry, new_ident)) is not None
            and other.id != device.id
        ]
        if any(not can_remove_entry_device(other, entry.entry_id) for other in colliding):
            LOGGER.warning(
                "Could not migrate device %s to the canonical address: target identifier is held by a non-removable device",
                device.id,
            )
            continue
        twins = list({other.id: other for other in colliding}.values())
        # The registry refuses an identifier another device holds, so the bus-created twin
        # goes first: its entities move to the surviving device and it is removed, to come
        # back as it was (same id, area, labels, user-given name) if the rename is refused.
        handed_over: dict[str, list[str]] = {}
        for other in twins:
            handed_over[other.id] = [
                other_entity.entity_id
                for other_entity in er.async_entries_for_device(entity_registry, other.id, include_disabled_entities=True)
            ]
            for entity_id in handed_over[other.id]:
                entity_registry.async_update_entity(entity_id, device_id=device.id)
            device_registry.async_remove_device(other.id)
        try:
            device_registry.async_update_device(
                device.id, new_identifiers=(identifiers - set(renamed)) | set(renamed.values())
            )
        except Exception as err:  # pylint: disable=broad-except
            LOGGER.warning("Could not migrate device %s to the canonical address: %s", device.id, err)
            for other in twins:
                via_device_id = (
                    other.via_device_id
                    if other.via_device_id
                    and device_registry.async_get(other.via_device_id) is not None
                    else None
                )
                restored = device_registry.async_get_or_create(
                    config_entry_id=entry.entry_id,
                    config_subentry_id=other.config_subentry_id,
                    connections=set(other.connections),
                    identifiers=set(other.identifiers),
                    manufacturer=other.manufacturer,
                    model=other.model,
                    name=other.name,
                    via_device_id=via_device_id,
                )
                for entity_id in handed_over[other.id]:
                    entity_registry.async_update_entity(entity_id, device_id=restored.id)
            continue
        for other in twins:
            # The twin's area, labels and user-given name survive on the configured device.
            # Skip dangling area_id / label_id values whose area or label was deleted earlier
            # (HA 2026.12+ _validate_area_and_labels rejects unknown IDs on update).
            carried: dict[str, Any] = {}
            if (
                device.area_id is None
                and other.area_id is not None
                and area_registry.async_get_area(other.area_id) is not None
            ):
                carried["area_id"] = other.area_id
            if device.name_by_user is None and other.name_by_user is not None:
                carried["name_by_user"] = other.name_by_user
            valid_new_labels = {
                lid
                for lid in set(other.labels) - set(device.labels)
                if label_registry.async_get_label(lid) is not None
            }
            if valid_new_labels:
                carried["labels"] = set(device.labels) | valid_new_labels
            if carried:
                device = device_registry.async_update_device(device.id, **carried) or device
            LOGGER.info("Removed device %s, a duplicate of %s under the canonical address", other.id, device.id)


def _carry_entity_customisations(
    entity_registry: er.EntityRegistry, survivor_entity_id: str, removed: er.RegistryEntry
) -> None:
    """The user's customisations of the working bus entity survive where the surviving one has none."""
    survivor = entity_registry.async_get(survivor_entity_id)
    if survivor is None:
        return
    area_registry = ar.async_get(entity_registry.hass)
    label_registry = lr.async_get(entity_registry.hass)
    carried: dict[str, Any] = {}
    if (
        survivor.area_id is None
        and removed.area_id is not None
        and area_registry.async_get_area(removed.area_id) is not None
    ):
        carried["area_id"] = removed.area_id
    if survivor.icon is None and removed.icon is not None:
        carried["icon"] = removed.icon
    if survivor.name is None and removed.name is not None:
        carried["name"] = removed.name
    if not survivor.labels and removed.labels:
        valid_labels = {
            lid
            for lid in removed.labels
            if label_registry.async_get_label(lid) is not None
        }
        if valid_labels:
            carried["labels"] = valid_labels
    if carried:
        entity_registry.async_update_entity(survivor_entity_id, **carried)


def _merge_bus_sensor_twin(
    entity_registry: er.EntityRegistry, entry: ConfigEntry, domain: str, owner_entity_id: str, prefix: str, unique_id: str
) -> None:
    """Remove this entry's bus-discovered twin of a WHO 1 motion / illuminance entity at an area-0 point.

    The yaml entity is `{mac}-1-04-motion` (the device key); the one bus discovery created for
    the frames on `04` is `{mac}-04-motion` (binary_sensor.py `build_motion`, sensor.py
    `build_illuminance`: the WHO only sits in its device identifier). Both answer to the
    address `04`, so the platform's restore keeps whichever the registry lists first and
    removes the other as a duplicate, which could be the user's configured entity. The yaml
    entity is the one to keep; the twin's unset customisations are carried over first.
    """
    if (match := _WHO1_SENSOR_ID.match(unique_id[len(prefix):])) is None:
        return
    twin_unique_id = f"{prefix}{match['where']}{match['suffix']}"
    twin_id = entity_registry.async_get_entity_id(domain, DOMAIN, twin_unique_id)
    twin = entity_registry.async_get(twin_id) if twin_id else None
    if twin is None or twin.config_entry_id != entry.entry_id:
        return
    _carry_entity_customisations(entity_registry, owner_entity_id, twin)
    entity_registry.async_remove(twin.entity_id)
    LOGGER.info("Removed %s, the bus-discovered twin of %s (unique_id %s)", twin.entity_id, owner_entity_id, twin_unique_id)


def _remove_ghost_light(
    entity_registry: er.EntityRegistry, entry: ConfigEntry, owner_entity_id: str, unique_id: str
) -> None:
    """Remove this entry's light at the canonical address of a migrated WHO 1 switch or cover.

    The yaml device only knew `0004`, so frames on `04` discovered a light there, with
    its lock / unlock buttons. A switch or cover address never holds a light (light.py
    removes it at setup, but with `registry.async_remove`, which would leave the
    buttons orphaned on the merged device); the same-domain duplicate lookup above
    does not see it because unique ids are scoped per domain.
    """
    ghost_id = entity_registry.async_get_entity_id("light", DOMAIN, unique_id)
    ghost = entity_registry.async_get(ghost_id) if ghost_id else None
    if ghost is None or ghost.config_entry_id != entry.entry_id:
        return
    # discovery imports myhome_device, which imports this module: resolved at call time.
    from .discovery import COMPANION_SUFFIXES  # noqa: PLC0415

    entity_registry.async_remove(ghost.entity_id)
    removed = 0
    for suffix in COMPANION_SUFFIXES:
        button_id = entity_registry.async_get_entity_id("button", DOMAIN, f"{unique_id}{suffix}")
        if button_id is not None:
            entity_registry.async_remove(button_id)
            removed += 1
    LOGGER.info(
        "Removed %s and %d button(s): a light bus discovery created at the address of %s",
        ghost.entity_id, removed, owner_entity_id,
    )


def _migrate_expose_subentries(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move WHO 1 / WHO 2 ``expose`` subentries at ``0001``..``0009`` to ``01``..``09`` (#147).

    `normalize_expose_where()` spells them canonically at load time as well; the
    stored data and the title follow so the UI shows the address the bus uses.
    """
    expose_subentries = [
        subentry for subentry in getattr(entry, "subentries", {}).values() if subentry.subentry_type == SUBENTRY_TYPE_EXPOSE
    ]
    taken = {
        (str(sub.data.get(CONF_WHO)), str(sub.data.get(CONF_WHERE))): sub
        for sub in expose_subentries
        if str(sub.data.get(CONF_WHO)) in ("1", "2")
    }
    for subentry in expose_subentries:
        data = dict(subentry.data)
        if str(data.get(CONF_WHO)) not in ("1", "2") or not isinstance(data.get(CONF_WHERE), str):
            continue
        canonical = canonical_point_address(data[CONF_WHERE])
        if canonical == data[CONF_WHERE]:
            continue
        if (holder := taken.get((str(data[CONF_WHO]), canonical))) is not None:
            # Two bindings for one bus address: the canonical one is the one that worked.
            LOGGER.warning(
                "Removing expose subentry %s (%s): %s (%s) already exposes WHO %s WHERE %s",
                subentry.subentry_id, subentry.title, holder.subentry_id, holder.title, data[CONF_WHO], canonical,
            )
            hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
            continue
        title = subentry.title.replace(f"WHERE {data[CONF_WHERE]} ", f"WHERE {canonical} ")
        hass.config_entries.async_update_subentry(
            entry, subentry, data={**data, CONF_WHERE: canonical}, title=title
        )
        LOGGER.info("Migrated expose subentry %s from WHERE %s to %s", subentry.subentry_id, data[CONF_WHERE], canonical)


def _migrate_cover_travel_times(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Re-key persisted cover calibrations from ``0004`` / ``0004#4#01`` to ``04`` / ``04#4#01`` (#147).

    `entry.options["cover_travel_times"]` is keyed by the cover's device id; once the
    cover is addressed canonically its measured travel times and `slat_time` would be
    orphaned. A record already stored under the canonical key belongs to the cover
    that worked on the bus and wins; the 4-digit one is then dropped.
    """
    stored = entry.options.get(CONF_COVER_TRAVEL_TIMES)
    if not isinstance(stored, dict):
        return
    rekeyed = {key: record for key, record in stored.items() if canonical_point_address(str(key)) == str(key)}
    changed = False
    for key, record in stored.items():
        canonical = canonical_point_address(str(key))
        if canonical == str(key):
            continue
        changed = True
        if canonical in rekeyed:
            LOGGER.info(
                "Dropping the cover calibration stored under %s: %s already has one under the canonical address",
                key, canonical,
            )
            continue
        rekeyed[canonical] = record
        LOGGER.info("Migrated the cover calibration of %s to the canonical address %s", key, canonical)
    if changed:
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_COVER_TRAVEL_TIMES: rekeyed})


def prune_stale_devices(
    hass: HomeAssistant,
    entry: ConfigEntry,
    gateway_device_entry: dr.DeviceEntry | None = None,
    gateway: GatewayProtocol | None = None,
) -> None:
    """Prune orphaned devices with 0 entities from the device registry."""
    try:
        device_registry = dr.async_get(hass)
        entity_registry = er.async_get(hass)
        gateway_dev_id = getattr(gateway_device_entry, "id", None)
        gateway_handler = gateway
        gateway_unique_id = getattr(gateway_handler, "unique_id", None)
        gateway_id = getattr(gateway_handler, "id", None)
        for dev in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
            if dev.id == gateway_dev_id:
                continue
            if gateway_unique_id and (DOMAIN, gateway_unique_id) in dev.identifiers:
                continue
            if gateway_id and (DOMAIN, gateway_id) in dev.identifiers:
                continue
            # Do not prune scenario devices (CEN / CEN+) that intentionally have no entities
            is_scenario_device = (
                (dev.model and ("Scenario Control" in dev.model or dev.model.startswith("CEN")))
                or (dev.name and (dev.name.startswith("CEN") or "Scenario" in dev.name))
                or any(
                    isinstance(ident[1], str)
                    and (
                        "-15-" in ident[1]
                        or ident[1].startswith("cen")
                        or ident[1].startswith("cenplus")
                    )
                    for ident in dev.identifiers
                    if ident[0] == DOMAIN
                )
            )
            if is_scenario_device:
                continue
            if not can_remove_entry_device(dev, entry.entry_id):
                continue
            dev_entries = er.async_entries_for_device(
                entity_registry, dev.id, include_disabled_entities=True
            )
            if len(dev_entries) == 0:
                LOGGER.info(
                    "Pruning empty orphaned MyHOME device from registry: %s (%s)",
                    dev.name,
                    dev.id,
                )
                device_registry.async_remove_device(dev.id)
    except Exception as err:
        LOGGER.debug("Error during empty device pruning: %s", err)


# Backwards compatibility aliases
async def async_migrate_entry_and_registries(
    hass: HomeAssistant,
    entry: ConfigEntry,
    configured_platforms: dict[str, dict[str, dict[str, Any]]],
) -> None:
    """Async wrapper for migrate_entry_and_registries for backwards compatibility."""
    migrate_entry_and_registries(hass, entry, configured_platforms)


async_prune_stale_devices = prune_stale_devices
