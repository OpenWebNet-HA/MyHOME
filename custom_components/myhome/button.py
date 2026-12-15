"""Support for MyHome buttons (WHO=14 actuator lock/unlock, cover calibration, FM tuner seek, and WHO=18 load-control actuators)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from OWNd.message import OWNCommand

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_MAC,
    CONF_NAME,
    STATE_UNAVAILABLE,
    EntityCategory,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .command_delivery import async_send_confirmed
from .const import (
    CONF_BUS_INTERFACE,
    CONF_DEVICE_MODEL,
    CONF_MANUFACTURER,
    CONF_SOURCE_NAME,
    CONF_SOURCE_SLOTS,
    CONF_SOURCE_TUNER,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    LOGGER,
    SERVICE_CALIBRATE_COVER,
)
from .cover import (
    _panel_session_holds_bus,
    is_explicit_simple_cover,
    is_native_point_cover,
)
from .cover_calibration import (
    CalibrationCutoff,
    CalibrationInterrupted,
    get_calibration_hub,
)
from .cover_profiles import DATA_KEY as COVER_PROFILES_DATA_KEY
from .cover_scope import CoverScope
from .data import MyHOMEConfigEntry, get_runtime_data
from .discovery import (
    Address,
    actuator_only_on_primary,
    parse_unique_id,
    prune_entity,
    prune_orphaned_companions,
)
from .expose import is_exposed_on_bus
from .ignored import IgnoredAddresses
from .load_control import (
    SIGNAL_NEW_LOAD_CONTROL_ACTUATOR,
    build_enable_actuator,
    build_end_force_actuator,
    build_force_actuator,
    normalize_load_control_where,
    parse_load_control_button_unique_id,
    resolve_load_control_device_name,
    wire_load_control_where,
)
from .myhome_device import MyHOMEEntity, gateway_address_family
from .repairs import (
    async_create_cover_cutoff_issue,
    async_delete_cover_cutoff_issue,
    cover_calibration_notification_id,
    resolve_cover_label,
)
from .services import normalize_gateway_mac
from .sound_source import source_address, tuner_source, uses_who22_commands
from .where_grammar import is_zigbee_where, parse_zigbee_where

PARALLEL_UPDATES = 0
PLATFORM = Platform.BUTTON


def prune_who14_lock_buttons(
    hass: HomeAssistant,
    config_entry: Any,
    gateway: Any,
) -> int:
    """Remove stale WHO=14 Lock/Unlock buttons when a gateway cannot send WHO=14."""
    if getattr(gateway, "supports_who14_commands", True) is not False:
        return 0
    registry = er.async_get(hass)
    if not hasattr(registry, "entities") or registry.entities is None:
        return 0
    mac = str(getattr(gateway, "mac", "") or "")
    data = getattr(config_entry, "data", None)
    raw_mac = str(data.get(CONF_MAC, mac) if isinstance(data, Mapping) else mac)
    mac_prefixes = tuple(p for p in dict.fromkeys((f"{mac}-".lower(), f"{raw_mac}-".lower())) if p != "-")
    removed = 0
    for registered in list(er.async_entries_for_config_entry(registry, config_entry.entry_id)):
        if registered.domain != "button" or registered.platform != DOMAIN:
            continue
        uid_lower = registered.unique_id.lower()
        reg_id = ""
        for prefix in mac_prefixes:
            if uid_lower.startswith(prefix):
                reg_id = registered.unique_id[len(prefix) :]
                break
        if reg_id.startswith(("1-", "2-")) and reg_id.endswith(("-disable", "-enable")):
            prune_entity(hass, registry, registered, config_entry.entry_id)
            removed += 1
    return removed


def prune_who18_actuator_buttons(
    hass: HomeAssistant,
    config_entry: Any,
    gateway: Any,
) -> int:
    """Remove stale WHO=18 load-control buttons when a gateway cannot send WHO=18 actuator commands."""
    if getattr(gateway, "supports_who18_actuator_commands", True) is not False:
        return 0
    registry = er.async_get(hass)
    if not hasattr(registry, "entities") or registry.entities is None:
        return 0
    mac = str(getattr(gateway, "mac", "") or "")
    data = getattr(config_entry, "data", None)
    raw_mac = str(data.get(CONF_MAC, mac) if isinstance(data, Mapping) else mac)
    removed = 0
    for registered in list(er.async_entries_for_config_entry(registry, config_entry.entry_id)):
        if registered.domain != "button" or registered.platform != DOMAIN:
            continue
        if parse_load_control_button_unique_id(registered.unique_id, mac, raw_mac) is not None:
            prune_entity(hass, registry, registered, config_entry.entry_id)
            removed += 1
    return removed


def _valid_device_address(address: str, address_family: str | None = "zigbee") -> bool:
    """Accept numeric WHERE, optional bus routing, or OpenZigBee #9 addresses."""
    return (
        re.fullmatch(r"[0-9]+(?:#4#[0-9]+)?", address) is not None
        or is_zigbee_where(address, address_family=address_family)
    )


def _is_multi_unit_zigbee_cover(
    hass: HomeAssistant | None,
    config_entry: MyHOMEConfigEntry | None,
    gateway: Any,
    zb_addr: str,
    zb_unit: str,
) -> bool:
    """Return True when ZigBee node ``zb_addr`` hosts multiple shutter units."""
    if int(zb_unit) > 1:
        return True
    products = getattr(getattr(gateway, "zigbee_inventory", None), "products", None)
    units = products.get(zb_addr, {}).get("units") if isinstance(products, dict) else None
    if isinstance(units, dict) and len([u for u in units if u != "00"]) > 1:
        return True
    runtime = (
        get_runtime_data(config_entry)
        if isinstance(config_entry, ConfigEntry)
        else None
    )
    if runtime is not None:
        cov_units = {
            parts[1]
            for key, cfg in runtime.platforms.get("cover", {}).items()
            for parts in (
                parse_zigbee_where(
                    str(cfg.get(CONF_WHERE, key))
                    if isinstance(cfg, Mapping)
                    else str(key),
                    address_family="zigbee",
                ),
            )
            if parts is not None and parts[0] == zb_addr
        }
        if len(cov_units) > 1:
            return True
    if hass is not None and isinstance(config_entry, ConfigEntry):
        reg = er.async_get(hass)
        entry_mac = str(config_entry.data.get(CONF_MAC, getattr(gateway, "mac", "")))
        gw_mac = str(getattr(gateway, "mac", ""))
        reg_units = {
            parts[1]
            for e in er.async_entries_for_config_entry(reg, config_entry.entry_id)
            if e.domain == "cover" and e.unique_id
            for _who, dev in (parse_unique_id(e.unique_id, gw_mac, entry_mac),)
            for parts in (parse_zigbee_where(dev, address_family="zigbee"),)
            if parts is not None and parts[0] == zb_addr
        }
        if len(reg_units) > 1:
            return True
    return False


def _is_non_calibratable_cover(
    hass: HomeAssistant | None,
    config_entry: MyHOMEConfigEntry | None,
    gateway_mac: str,
    device_id: str,
    entity_id: str | None = None,
) -> bool:
    """Return True when a WHO=2 cover is known not to support timed travel-time calibration."""
    address = Address.from_device_id(device_id)
    if CoverScope.of(address.where, address.interface) is not None:
        return True
    if is_explicit_simple_cover(config_entry, device_id):
        return True
    return is_native_point_cover(
        hass, config_entry, gateway_mac, device_id, entity_id=entity_id
    )


def _resolve_cover_device_id(
    hass: HomeAssistant,
    entity_id: str,
    gateway_mac: str,
    config_entry: MyHOMEConfigEntry | None,
) -> str | None:
    """Resolve the WHO=2 device_id for a cover entity_id."""
    reg_entry = er.async_get(hass).async_get(entity_id)
    if reg_entry is None or not reg_entry.unique_id:
        return None
    entry_data = getattr(config_entry, "data", None)
    entry_mac = (
        str(entry_data.get(CONF_MAC, gateway_mac))
        if isinstance(entry_data, Mapping)
        else gateway_mac
    )
    _who, dev_id = parse_unique_id(reg_entry.unique_id, gateway_mac, entry_mac)
    return dev_id or None


def _is_gateway_calibration_busy(
    hass: HomeAssistant,
    entry_id: str | None,
    hub: Any,
) -> bool:
    """Return True if another cover calibration (native, Repairs, or panel) owns the gateway."""
    if (
        hub.active_cover is not None
        or hub.is_calibrating
        or bool(hub.queued_covers)
        or hub.has_manual_timing()
    ):
        return True
    stores = hass.data.get(COVER_PROFILES_DATA_KEY)
    store = (
        stores.get(entry_id)
        if entry_id and isinstance(stores, Mapping)
        else None
    )
    if store is None:
        return False
    if _panel_session_holds_bus(getattr(store, "calibration", None)):
        return True
    covers = getattr(store, "covers", None)
    return isinstance(covers, Mapping) and any(
        getattr(cover, "_manual_timing_owner", None) is not None
        or _panel_session_holds_bus(getattr(cover, "_calibration", None))
        for cover in covers.values()
    )


def _check_cover_ready_for_calibration(
    hass: HomeAssistant,
    config_entry: MyHOMEConfigEntry | None,
    gateway: MyHOMEGatewayHandler,
    entity_id: str,
    device_id: str | None,
    label: str,
) -> str | None:
    """Return an error message if the target cover is unloaded or unavailable, else None."""
    if not bool(getattr(gateway, "available", True)):
        return f"{label}: gateway is unavailable"
    state = hass.states.get(entity_id)
    if state is not None and state.state == STATE_UNAVAILABLE:
        return f"{label}: cover is unavailable"
    runtime = get_runtime_data(config_entry) if isinstance(config_entry, ConfigEntry) else None
    has_source = False
    live_cover: Any = None
    if runtime is not None and "cover" in runtime.entities:
        has_source = True
        live_cover = runtime.entities["cover"].get(device_id) if device_id else None
    else:
        entity_comp = hass.data.get(DATA_INSTANCES, {}).get("cover")
        if entity_comp is not None and hasattr(entity_comp, "get_entity"):
            has_source = True
            live_cover = entity_comp.get_entity(entity_id)
    if has_source:
        if live_cover is None:
            return f"{label}: cover entity is not loaded"
        if not bool(getattr(live_cover, "available", True)):
            return f"{label}: cover is unavailable"
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyHOMEConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> bool:
    """Set up the buttons of a gateway: lock / unlock per actuator, calibrate per timed cover.

    Buttons have no bus address of their own: they are created for every
    actuator of the other platforms - from the registry at start, from
    ``myhome.yaml``, and from the ``myhome_new_device`` announcements the
    light, switch and cover platforms send when they discover one.
    """
    runtime = get_runtime_data(config_entry)
    if runtime is None or PLATFORM not in runtime.platforms:
        return True
    mac = runtime.mac
    if runtime.is_follower and runtime.primary_gateway_mac:
        prune_orphaned_companions(hass, config_entry.entry_id, mac, runtime.primary_gateway_mac)

    _buttons: list[ButtonEntity] = []
    _configured_buttons = runtime.platforms[PLATFORM]
    gateway = runtime.gateway

    known_button_actuators: set[str] = set()
    known_calibration_covers: set[str] = set()
    known_load_control_actuators: set[str] = set()
    zb_calibration_buttons: dict[str, list[CalibrateCoverButtonEntity]] = {}
    ignored_actuators = IgnoredAddresses.from_config_entry(config_entry)

    @callback
    def _prune_deleted_button_keys() -> None:
        """Drop tracking keys for actuators whose companion buttons were removed from the registry."""
        reg = er.async_get(hass)
        prefixes = {gateway.mac, mac}
        for act_key in list(known_button_actuators):
            act_who, _, act_addr = act_key.partition("-")
            clean_addr = Address.from_device_id(act_addr).clean_key
            if not any(
                reg.async_get_entity_id("button", DOMAIN, f"{p}-{act_who}-{clean_addr}{suf}")
                for p in prefixes
                for suf in ("-disable", "-enable")
            ):
                known_button_actuators.discard(act_key)
        for cov_dev in list(known_calibration_covers):
            if not any(
                reg.async_get_entity_id("button", DOMAIN, f"{p}-2-{cov_dev}-calibrate")
                for p in prefixes
            ):
                known_calibration_covers.discard(cov_dev)
                for btns in zb_calibration_buttons.values():
                    btns[:] = [b for b in btns if b._device_id != cov_dev]

    def _calibration_button_for_cover(device_id: str | int, name: str | None) -> list[ButtonEntity]:
        """One 'Calibrate travel time' button per timed cover, on the cover's device."""
        dev_str = str(device_id)
        if not dev_str or dev_str in known_calibration_covers:
            return []
        address = Address.from_device_id(dev_str)
        if ignored_actuators.is_ignored(2, address.where, address.interface):
            return []
        if is_exposed_on_bus(hass, config_entry, 2, dev_str):
            return []
        if _is_non_calibratable_cover(hass, config_entry, gateway.mac, dev_str):
            reg = er.async_get(hass)
            for prefix_mac in {gateway.mac, mac}:
                if old_entity_id := reg.async_get_entity_id(
                    "button", DOMAIN, f"{prefix_mac}-2-{dev_str}-calibrate"
                ):
                    reg.async_remove(old_entity_id)
            return []
        known_calibration_covers.add(dev_str)
        cal_btn = CalibrateCoverButtonEntity(
            hass=hass,
            platform=PLATFORM,
            device_id=dev_str,
            where=address.where,
            interface=address.interface,
            name=name or f"Cover {address.suffix}",
            gateway=gateway,
            config_entry=config_entry,
        )
        if cal_btn._zb_parts is not None:
            siblings = zb_calibration_buttons.setdefault(cal_btn._zb_parts[0], [])
            siblings.append(cal_btn)
            if len(siblings) > 1:
                for btn in siblings:
                    btn._qualify_zigbee_unit()
        cal_btn.async_on_registry_remove(_prune_deleted_button_keys)
        return [cal_btn]

    # Covers already in the entity registry (restored before the cover platform re-announces them)
    try:
        registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        for reg_entry in er.async_entries_for_config_entry(registry, config_entry.entry_id):
            if reg_entry.domain != "cover" or not reg_entry.unique_id:
                continue
            who, device_id = parse_unique_id(reg_entry.unique_id, gateway.mac, mac)
            if who == "2" and device_id:
                # The cover *is* its device, so its name lives on the device entry.
                device = device_registry.async_get(reg_entry.device_id) if reg_entry.device_id else None
                cover_name = (device.name_by_user or device.name) if device else None
                _buttons.extend(_calibration_button_for_cover(device_id, cover_name or reg_entry.name))
    except Exception as err:  # pragma: no cover - registry unavailable in some test harnesses
        LOGGER.debug("Could not enumerate covers for calibration buttons: %s", err)

    if gateway is not None:
        _buttons.append(CalibrateAllCoversButtonEntity(hass=hass, config_entry=config_entry, gateway=gateway))
        options = getattr(config_entry, "options", None)
        if isinstance(options, Mapping) and not (
            runtime.is_follower and 16 not in runtime.delegated_whos and 22 not in runtime.delegated_whos
        ):
            for slot in range(1, CONF_SOURCE_SLOTS + 1):
                if options.get(CONF_SOURCE_TUNER.format(slot)) is not True:
                    continue
                where = source_address(slot)
                src_name = str(options.get(CONF_SOURCE_NAME.format(slot), "") or "").strip()
                tuner_name = src_name or f"Audio Source {slot}"
                for button_cls in (TunerSeekUpButtonEntity, TunerSeekDownButtonEntity):
                    _buttons.append(
                        button_cls(
                            hass=hass,
                            config_entry=config_entry,
                            where=where,
                            name=tuner_name,
                            gateway=gateway,
                        )
                    )

    def _supports_who14() -> bool:
        return getattr(gateway, "supports_who14_commands", True) is not False

    def _supports_who18_actuators() -> bool:
        return getattr(gateway, "supports_who18_actuator_commands", True) is not False

    if gateway is not None:
        gateway._who14_buttons_enabled = _supports_who14()

    def _create_load_control_buttons(
        where_raw: Any,
        info: Mapping[str, Any] | None = None,
    ) -> list[ButtonEntity]:
        """Enable, Force, and End-force buttons for one WHO=18 load-control actuator (71#0..763#0)."""
        if not _supports_who18_actuators():
            return []
        norm = normalize_load_control_where(where_raw)
        if norm is None or norm in known_load_control_actuators:
            return []
        wire = wire_load_control_where(norm) or f"{norm}#0"
        if ignored_actuators.is_ignored(18, norm) or ignored_actuators.is_ignored(18, wire):
            return []
        if is_exposed_on_bus(hass, config_entry, 18, wire) or is_exposed_on_bus(
            hass, config_entry, 18, norm
        ):
            return []
        if runtime.is_follower and 18 not in runtime.delegated_whos:
            return []
        known_load_control_actuators.add(norm)
        meta = info or {}
        dev_name = resolve_load_control_device_name(
            hass,
            config_entry.entry_id,
            str(gateway.mac),
            norm,
            meta.get("name") or meta.get(CONF_NAME),
        )
        mfg = str(meta.get("manufacturer") or meta.get(CONF_MANUFACTURER) or "BTicino")
        model = str(meta.get("model") or meta.get(CONF_DEVICE_MODEL) or "Load Control Actuator")
        return [
            button_cls(
                hass=hass,
                name=dev_name,
                device_id=norm,
                where=norm,
                manufacturer=mfg,
                model=model,
                gateway=gateway,
            )
            for button_cls in (
                LoadControlEnableButtonEntity,
                LoadControlForceButtonEntity,
                LoadControlEndForceButtonEntity,
            )
        ]

    def _create_buttons_for_device(dev_id: str | int, cfg: dict[str, Any]) -> list[ButtonEntity]:
        """Lock and unlock buttons for one actuator (a yaml entry or an announcement)."""
        if not _supports_who14():
            return []
        who = str(cfg.get(CONF_WHO, "1"))
        if who not in ("1", "2"):
            return []
        address = Address.from_config(str(dev_id), cfg)
        if (
            not address.where
            or address.where.startswith("#")
            or is_zigbee_where(address.where, address_family="zigbee")
        ):
            return []  # groups / general / OpenZigBee actuators have no WHO 14 lock
        if ignored_actuators.is_ignored(int(who), address.where, address.interface):
            return []
        if is_exposed_on_bus(hass, config_entry, who, address.key):
            return []

        actuator_key = f"{who}-{address.key}"
        clean_actuator_key = f"{who}-{address.clean_key}"
        if actuator_key in known_button_actuators or clean_actuator_key in known_button_actuators:
            return []
        known_button_actuators.add(actuator_key)
        known_button_actuators.add(clean_actuator_key)

        common = dict(
            hass=hass,
            platform=PLATFORM,
            device_id=address.clean_key,
            who=who,
            where=address.where,
            interface=address.interface,
            name=cfg.get(CONF_NAME, f"Device {address.where}"),
            manufacturer=cfg.get(CONF_MANUFACTURER, "BTicino"),
            model=cfg.get(CONF_DEVICE_MODEL, "Actuator"),
            gateway=gateway,
        )
        pair: list[ButtonEntity] = [
            DisableCommandButtonEntity(**common),
            EnableCommandButtonEntity(**common),
        ]
        for btn in pair:
            if isinstance(btn, MyHOMEEntity):
                btn.async_on_registry_remove(_prune_deleted_button_keys)
        return pair

    def _pruned_in_favour_of_primary(dev_id: str | int, cfg: dict[str, Any]) -> bool:
        """A follower's ``myhome.yaml`` actuator that lives on the primary gateway only.

        ``PlatformDiscovery`` does not create such an actuator again (#453), and
        ``prune_orphaned_companions`` has just removed its buttons: creating them here
        would bring them back at every start, on a device that has nothing else
        (live F455 standby next to an F461, 2026-11-14: 20 lock / unlock buttons on
        10 otherwise empty devices).
        """
        primary_mac = runtime.primary_gateway_mac
        if not runtime.is_follower or not primary_mac:
            return False
        who = str(cfg.get(CONF_WHO, "1"))
        address = Address.from_config(str(dev_id), cfg)
        return actuator_only_on_primary(
            er.async_get(hass), f"{gateway.mac}-{who}-{address.clean_key}", mac, primary_mac
        )

    for _button in list(_configured_buttons.keys()):
        if _pruned_in_favour_of_primary(_button, _configured_buttons[_button]):
            continue
        _buttons.extend(_create_buttons_for_device(_button, _configured_buttons[_button]))

    # Discovered actuators are restored by their platforms from the registry.
    # They no longer emit a new-device signal, so rebuild their buttons here too.
    # Use parent actuators rather than stale button entries: a deleted actuator
    # must not be resurrected just because its old buttons remain registered.
    registry = er.async_get(hass)
    registered_entries = er.async_entries_for_config_entry(registry, config_entry.entry_id)
    # Registry ids may carry the config entry's MAC spelling as well as the gateway's
    entry_mac = str(config_entry.data.get(CONF_MAC, mac) or "")

    def _registered_id(registered: er.RegistryEntry) -> str:
        if registered.platform != DOMAIN or not registered.unique_id:
            return ""
        who, dev_id = parse_unique_id(registered.unique_id, gateway.mac, entry_mac, mac)
        if who is None:
            return dev_id if dev_id != registered.unique_id else ""
        rebuilt = f"{who}-{dev_id}"
        return rebuilt if rebuilt != registered.unique_id else ""

    if prune_who14_lock_buttons(hass, config_entry, gateway) + prune_who18_actuator_buttons(
        hass, config_entry, gateway
    ):
        registered_entries = er.async_entries_for_config_entry(registry, config_entry.entry_id)

    addr_family = gateway_address_family(gateway)

    # Platform setup order is not guaranteed. Determine sensor/switch ownership
    # before restoring any lights, rather than waiting for light.py's cleanup.
    # Include the interface in every key: equal WHEREs on different buses differ.
    non_light_addresses: set[str] = set()
    for registered in registered_entries:
        registered_id = _registered_id(registered)
        if registered.domain == "switch" and registered_id.startswith("1-"):
            address = registered_id[2:]
        elif registered.domain in ("sensor", "binary_sensor"):
            if registered_id.startswith("1-"):
                address = registered_id[2:].split("-", 1)[0]
            elif registered_id.endswith(("-motion", "-illuminance")):
                # Legacy sensor IDs omitted WHO; other WHO prefixes remain
                # non-numeric and fail validation below.
                address = registered_id.rsplit("-", 1)[0]
            else:
                continue
        else:
            continue
        if _valid_device_address(address, address_family=addr_family):
            non_light_addresses.add(address)

    configured_platforms = runtime.platforms
    for domain, default_who in (("switch", "1"), ("sensor", "1"), ("binary_sensor", "25")):
        for dev_id, cfg in configured_platforms.get(domain, {}).items():
            if str(cfg.get(CONF_WHO, default_who)) != "1":
                continue
            address = str(cfg.get(CONF_WHERE, dev_id)).removeprefix("1-")
            interface = cfg.get(CONF_BUS_INTERFACE) if CONF_BUS_INTERFACE in cfg else cfg.get("interface")
            if interface is not None and "#4#" not in address:
                address = f"{address}#4#{interface}"
            if _valid_device_address(address, address_family=addr_family):
                non_light_addresses.add(address)

    devices: dr.DeviceRegistry | None = None
    for registered in registered_entries:
        who = {"light": "1", "switch": "1", "cover": "2"}.get(registered.domain)
        if who is None:
            continue
        registered_id = _registered_id(registered)
        if not registered_id.startswith(f"{who}-"):
            continue
        device_id = registered_id[len(who) + 1:]
        # Do not turn corrupted IDs such as MAC-1-1-06 into command WHERE=1-06.
        if not _valid_device_address(device_id, address_family=addr_family):
            continue
        if registered.domain == "light" and device_id in non_light_addresses:
            continue
        where, _, interface = device_id.partition("#4#")
        if is_exposed_on_bus(hass, config_entry, int(who), device_id):
            continue
        default_suffix = f"{where}I{interface}" if interface else where
        if registered.device_id and devices is None:
            devices = dr.async_get(hass)
        device = devices.async_get(registered.device_id) if registered.device_id and devices is not None else None
        _buttons.extend(_create_buttons_for_device(device_id, {
            CONF_WHO: who,
            CONF_WHERE: where,
            CONF_BUS_INTERFACE: interface or None,
            CONF_NAME: (getattr(device, "name_by_user", None) or getattr(device, "name", None) if device else None) or registered.original_name
            or f"{registered.domain.title()} {default_suffix}",
            CONF_MANUFACTURER: getattr(device, "manufacturer", None) or "BTicino",
            CONF_DEVICE_MODEL: getattr(device, "model", None) or "Actuator",
        }))

    # Restore WHO=18 load-control actuator buttons from registered or configured binary_sensors.
    from .binary_sensor import classify_binary_sensor_registry_entry  # noqa: PLC0415

    configured_bs = configured_platforms.get("binary_sensor", {})
    for bs_dev_id, bs_cfg in configured_bs.items():
        if isinstance(bs_cfg, Mapping) and str(bs_cfg.get(CONF_WHO) or "") == "18":
            _buttons.extend(
                _create_load_control_buttons(bs_cfg.get(CONF_WHERE, bs_dev_id), bs_cfg)
            )

    for registered in registered_entries:
        if registered.domain != "binary_sensor" or not registered.unique_id:
            continue
        classified_bs = classify_binary_sensor_registry_entry(
            registered, gateway.mac, entry_mac, configured=configured_bs
        )
        if classified_bs is None or classified_bs[0] != "18":
            continue
        bs_where = normalize_load_control_where(classified_bs[1])
        if bs_where is None:
            continue
        if registered.device_id and devices is None:
            devices = dr.async_get(hass)
        device = (
            devices.async_get(registered.device_id)
            if registered.device_id and devices is not None
            else None
        )
        _buttons.extend(
            _create_load_control_buttons(
                bs_where,
                {
                    CONF_NAME: (
                        getattr(device, "name_by_user", None) or getattr(device, "name", None)
                        if device
                        else None
                    )
                    or f"Load Control Actuator {bs_where}",
                    CONF_MANUFACTURER: getattr(device, "manufacturer", None) or "BTicino",
                    CONF_DEVICE_MODEL: getattr(device, "model", None) or "Load Control Actuator",
                },
            )
        )

    # Prune registered lock/unlock and calibrate buttons whose address is explicitly
    # ignored (without touching un-ignored buttons whose parent platform may load later).
    for reg_entry in list(registered_entries):
        if reg_entry.domain != "button" or not reg_entry.unique_id:
            continue
        reg_id = _registered_id(reg_entry)
        if not reg_id:
            continue
        if reg_id.startswith(("1-", "2-")) and reg_id.endswith(("-disable", "-enable")):
            act_key = reg_id.rsplit("-", 1)[0]
            who_str, _, dev_str = act_key.partition("-")
            where, _, iface = dev_str.partition("#4#")
            if ignored_actuators.is_ignored(int(who_str), where, iface or None):
                prune_entity(hass, registry, reg_entry, config_entry.entry_id)
        elif reg_id.endswith("-calibrate") and reg_id.startswith("2-"):
            dev_str = reg_id[2 : -len("-calibrate")]
            where, _, iface = dev_str.partition("#4#")
            if dev_str and ignored_actuators.is_ignored(2, where, iface or None):
                prune_entity(hass, registry, reg_entry, config_entry.entry_id)
        elif (norm_lc := parse_load_control_button_unique_id(reg_id)) is not None:
            if ignored_actuators.is_ignored(18, norm_lc) or ignored_actuators.is_ignored(
                18, f"{norm_lc}#0"
            ):
                prune_entity(hass, registry, reg_entry, config_entry.entry_id)

    if _buttons:
        async_add_entities(_buttons)

    @callback
    def _async_new_device_listener(dev_info: dict[str, Any]) -> None:
        """Add lock/unlock (and, for covers, calibration) buttons for newly discovered or configured devices."""
        new_btns = _create_buttons_for_device(dev_info.get("device_id", ""), dev_info)
        if str(dev_info.get("who", "")) == "2":
            new_btns.extend(_calibration_button_for_cover(dev_info.get("device_id", ""), dev_info.get("name")))
        if new_btns:
            async_add_entities(new_btns)

    @callback
    def _async_new_load_control_listener(dev_info: dict[str, Any]) -> None:
        """Add Enable / Force / End-force buttons for a newly discovered WHO=18 actuator."""
        new_btns = _create_load_control_buttons(
            dev_info.get("where", dev_info.get("device_id", "")), dev_info
        )
        if new_btns:
            async_add_entities(new_btns)

    @callback
    def _on_button_registry_updated(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if event.data.get("action") == "remove" and str(event.data.get("entity_id", "")).startswith("button."):
            _prune_deleted_button_keys()

    if hasattr(config_entry, "async_on_unload"):
        config_entry.async_on_unload(
            async_dispatcher_connect(
                hass,
                f"myhome_new_device_{normalize_gateway_mac(mac) or mac}",
                _async_new_device_listener,
            )
        )
        if gateway is not None:
            config_entry.async_on_unload(
                async_dispatcher_connect(
                    hass,
                    SIGNAL_NEW_LOAD_CONTROL_ACTUATOR.format(str(gateway.mac)),
                    _async_new_load_control_listener,
                )
            )
        if hasattr(hass, "bus"):
            config_entry.async_on_unload(
                hass.bus.async_listen(
                    er.EVENT_ENTITY_REGISTRY_UPDATED,
                    _on_button_registry_updated,
                )
            )

    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: MyHOMEConfigEntry) -> bool:
    runtime = get_runtime_data(config_entry)
    if runtime is None or PLATFORM not in runtime.platforms:
        return True

    _configured_buttons = runtime.platforms[PLATFORM]

    for _button in list(_configured_buttons.keys()):
        del runtime.platforms[PLATFORM][_button]
    return True


class DisableCommandButtonEntity(ButtonEntity, MyHOMEEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        platform: str,
        name: str,
        device_id: str,
        who: str,
        where: str,
        interface: str | None,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
    ) -> None:
        super().__init__(
            hass=hass,
            name=name,
            platform=platform,
            device_id=device_id,
            who=who,
            where=where,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            translation_key="lock",
        )
        self._attr_entity_category = EntityCategory.CONFIG

        self._attr_unique_id = f"{gateway.mac}-{self._who}-{self._device_id}-disable"
        self._interface = interface
        self._full_where = (
            f"{self._where}#4#{self._interface}"
            if self._interface is not None
            else self._where
        )

        self._attr_extra_state_attributes: dict[str, Any] = {
            "A": where[: len(where) // 2],
            "PL": where[len(where) // 2 :],
        }
        if self._interface is not None:
            self._attr_extra_state_attributes["Int"] = self._interface

    @property
    def available(self) -> bool:
        """WHO=14 lock buttons follow WHO=14 availability, not the parent actuator WHO."""
        return self._gateway_handler.is_who_available(14)

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self._register_availability_listener()
        self._register_entity_ref("disable")

    async def async_will_remove_from_hass(self) -> None:
        """When entity is removed from hass."""
        self._unregister_entity_ref("disable")

    async def async_press(self) -> None:
        """Press the button; raise when the gateway rejects or never receives the frame."""
        cmd = OWNCommand.parse(f"*14*0*{self._full_where}##")
        if cmd is not None:
            # F450/F455 reject outbound WHO=14 before the bus, and F461/MyHomeServer1 NACK
            # unpopulated addresses: the press must fail visibly, not return success.
            await async_send_confirmed(self._gateway_handler, cmd, name=self._display_name)


class EnableCommandButtonEntity(ButtonEntity, MyHOMEEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        platform: str,
        name: str,
        device_id: str,
        who: str,
        where: str,
        interface: str | None,
        manufacturer: str,
        model: str,
        gateway: MyHOMEGatewayHandler,
    ) -> None:
        super().__init__(
            hass=hass,
            name=name,
            platform=platform,
            device_id=device_id,
            who=who,
            where=where,
            manufacturer=manufacturer,
            model=model,
            gateway=gateway,
            translation_key="unlock",
        )
        self._attr_entity_category = EntityCategory.CONFIG

        self._attr_unique_id = f"{gateway.mac}-{self._who}-{self._device_id}-enable"
        self._interface = interface
        self._full_where = (
            f"{self._where}#4#{self._interface}"
            if self._interface is not None
            else self._where
        )

        self._attr_extra_state_attributes: dict[str, Any] = {
            "A": where[: len(where) // 2],
            "PL": where[len(where) // 2 :],
        }
        if self._interface is not None:
            self._attr_extra_state_attributes["Int"] = self._interface

    @property
    def available(self) -> bool:
        """WHO=14 unlock buttons follow WHO=14 availability, not the parent actuator WHO."""
        return self._gateway_handler.is_who_available(14)

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self._register_availability_listener()
        self._register_entity_ref("enable")

    async def async_will_remove_from_hass(self) -> None:
        """When entity is removed from hass."""
        self._unregister_entity_ref("enable")

    async def async_press(self) -> None:
        """Press the button; raise when the gateway rejects or never receives the frame."""
        cmd = OWNCommand.parse(f"*14*1*{self._full_where}##")
        if cmd is not None:
            # F450/F455 reject outbound WHO=14 before the bus, and F461/MyHomeServer1 NACK
            # unpopulated addresses: the press must fail visibly, not return success.
            await async_send_confirmed(self._gateway_handler, cmd, name=self._display_name)


class CalibrateCoverButtonEntity(ButtonEntity, MyHOMEEntity):
    """Measure a timed cover's up/down travel times on the bus (myhome.calibrate_cover)."""

    def __init__(
        self,
        hass: HomeAssistant,
        platform: str,
        device_id: str,
        where: str,
        interface: str | None,
        name: str,
        gateway: MyHOMEGatewayHandler,
        config_entry: MyHOMEConfigEntry | None = None,
        *,
        qualify_unit: bool = False,
    ) -> None:
        default_mfg = (
            "Legrand / BTicino"
            if gateway_address_family(gateway) == "zigbee"
            else "BTicino"
        )
        super().__init__(
            hass=hass,
            name=name,
            platform=platform,
            device_id=device_id,
            who="2",
            where=where,
            manufacturer=default_mfg,
            model="Shutter / Cover",
            gateway=gateway,
            translation_key="calibrate_travel_time",
        )
        self._attr_entity_category = EntityCategory.CONFIG
        self._attr_unique_id = f"{gateway.mac}-2-{device_id}-calibrate"
        self._interface = interface
        self._poll_on_add = False
        self._config_entry: MyHOMEConfigEntry | None = (
            config_entry if config_entry is not None else getattr(gateway, "config_entry", None)
        )
        if self._zb_parts is not None and (
            qualify_unit
            or _is_multi_unit_zigbee_cover(
                hass,
                self._config_entry,
                gateway,
                self._zb_parts[0],
                self._zb_parts[1],
            )
        ):
            self._qualify_zigbee_unit()

    def _qualify_zigbee_unit(self) -> None:
        """Qualify button translation key with ``Unit N`` on multi-unit ZigBee shutters."""
        if self._zb_parts is None:
            return
        unit = str(int(self._zb_parts[1]))
        if (
            getattr(self, "_attr_translation_key", None) == "calibrate_travel_time_unit"
            and getattr(self, "_attr_translation_placeholders", None) == {"unit": unit}
        ):
            return
        self._attr_translation_key = "calibrate_travel_time_unit"
        self._attr_translation_placeholders = {"unit": unit}
        self.__dict__.pop("_attr_name", None)
        for cached_attr in (
            "translation_key",
            "translation_placeholders",
            "_name_translation_key",
            "name",
        ):
            self.__dict__.pop(cached_attr, None)
        if self.hass is not None and self.entity_id:
            reg = er.async_get(self.hass)
            if reg.async_get(self.entity_id) is not None:
                resolved = (
                    self.name
                    if getattr(self, "platform_data", None) is not None
                    else None
                )
                if isinstance(resolved, str):
                    reg.async_update_entity(
                        self.entity_id,
                        translation_key="calibrate_travel_time_unit",
                        original_name=resolved,
                    )
                else:
                    reg.async_update_entity(
                        self.entity_id,
                        translation_key="calibrate_travel_time_unit",
                    )
            if self.platform is not None and self.enabled:
                self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Unavailable if disconnected or if the cover reports native Dimension 10 position."""
        return bool(super().available) and not _is_non_calibratable_cover(
            self.hass or self._hass,
            self._config_entry,
            self._gateway_handler.mac,
            self._device_id,
        )

    async def async_added_to_hass(self) -> None:
        """Register listeners when entity is added to Home Assistant."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"myhome_cover_promoted_{self._gateway_handler.mac}",
                self._handle_cover_promoted,
            )
        )

    @callback
    def _handle_cover_promoted(self, device_id: str) -> None:
        """Refresh availability when this cover auto-promotes to Dimension 10."""
        if device_id == self._device_id:
            self.async_write_ha_state()

    async def async_update(self) -> None:
        """Buttons have no state to request."""

    async def async_press(self) -> None:
        registry = er.async_get(self.hass)
        cfg_entry = self._config_entry
        cover_entity_id = registry.async_get_entity_id(
            "cover", DOMAIN, f"{self._gateway_handler.mac}-2-{self._device_id}"
        )
        if not cover_entity_id and cfg_entry is not None:
            entry_data = getattr(cfg_entry, "data", None)
            entry_mac = entry_data.get(CONF_MAC) if isinstance(entry_data, Mapping) else None
            if entry_mac and entry_mac != self._gateway_handler.mac:
                cover_entity_id = registry.async_get_entity_id(
                    "cover", DOMAIN, f"{entry_mac}-2-{self._device_id}"
                )
        if not cover_entity_id:
            LOGGER.warning("No cover entity found for %s; cannot calibrate.", self._device_id)
            return

        entry_id = (
            cfg_entry.entry_id
            if cfg_entry is not None and isinstance(getattr(cfg_entry, "entry_id", None), str)
            else None
        )
        notification_id = cover_calibration_notification_id(entry_id, self._device_id)

        async def _run_calibration() -> None:
            cover_name = resolve_cover_label(
                self.hass, cover_entity_id, self._device_name
            )
            unready_msg = _check_cover_ready_for_calibration(
                self.hass,
                cfg_entry,
                self._gateway_handler,
                cover_entity_id,
                self._device_id,
                cover_name,
            )
            if unready_msg is not None:
                LOGGER.warning(
                    "%s Cover calibration for %s skipped: %s",
                    self._gateway_handler.log_id,
                    cover_entity_id,
                    unready_msg,
                )
                persistent_notification.async_create(
                    self.hass,
                    unready_msg,
                    title=f"Cover calibration failed: {cover_name}",
                    notification_id=notification_id,
                )
                return
            try:
                await self.hass.services.async_call(
                    DOMAIN,
                    SERVICE_CALIBRATE_COVER,
                    {"entity_id": cover_entity_id},
                    blocking=True,
                )
            except CalibrationCutoff as err:
                LOGGER.warning(
                    "%s Cover calibration for %s hit actuator cutoff: %s",
                    self._gateway_handler.log_id,
                    cover_entity_id,
                    err,
                )
                cover_name = resolve_cover_label(
                    self.hass, cover_entity_id, self._device_name
                )
                if entry_id is not None:
                    async_create_cover_cutoff_issue(
                        self.hass,
                        entry_id,
                        self._device_id,
                        cover_entity_id,
                        cover_name,
                        err.limit,
                        err.seconds,
                    )
                persistent_notification.async_create(
                    self.hass,
                    f"{err}\n\n[Open guided timing dialog](/config/repairs)",
                    title=f"Cover calibration needs manual timing: {cover_name}",
                    notification_id=notification_id,
                )
            except HomeAssistantError as err:
                LOGGER.warning(
                    "%s Cover calibration for %s could not complete: %s",
                    self._gateway_handler.log_id,
                    cover_entity_id,
                    err,
                )
                cover_name = resolve_cover_label(
                    self.hass, cover_entity_id, self._device_name
                )
                persistent_notification.async_create(
                    self.hass,
                    str(err),
                    title=f"Cover calibration failed: {cover_name}",
                    notification_id=notification_id,
                )
            else:
                if entry_id is not None:
                    async_delete_cover_cutoff_issue(
                        self.hass, entry_id, self._device_id, cover_entity_id
                    )
                else:
                    persistent_notification.async_dismiss(self.hass, notification_id)

        task_name = f"myhome_calibrate_cover_{self._device_id}"
        if isinstance(cfg_entry, ConfigEntry) and hasattr(
            cfg_entry, "async_create_background_task"
        ):
            cfg_entry.async_create_background_task(
                self.hass, _run_calibration(), name=task_name
            )
        else:
            self.hass.async_create_background_task(_run_calibration(), name=task_name)


class CalibrateAllCoversButtonEntity(ButtonEntity):
    """Run myhome.calibrate_cover for every timed cover of this gateway, one after another."""

    _attr_has_entity_name = True
    _attr_translation_key = "calibrate_all_covers"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: MyHOMEConfigEntry,
        gateway: MyHOMEGatewayHandler,
    ) -> None:
        self.hass = hass
        self._config_entry = config_entry
        self._gateway_handler = gateway
        self._attr_unique_id = f"{gateway.mac}-calibrate-all-covers"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, gateway.unique_id)})

    async def async_added_to_hass(self) -> None:
        """Register listeners when entity is added to Home Assistant."""
        await super().async_added_to_hass()
        if hasattr(self._gateway_handler, "availability_signal"):
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    self._gateway_handler.availability_signal,
                    self._handle_availability_update,
                )
            )
        self.async_on_remove(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED,
                self._handle_registry_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"myhome_cover_promoted_{self._gateway_handler.mac}",
                self._handle_cover_promoted,
            )
        )

    @callback
    def _handle_availability_update(self) -> None:
        """Write state when gateway availability changes."""
        self.async_write_ha_state()

    @callback
    def _handle_cover_promoted(self, _device_id: str) -> None:
        """Refresh availability when any cover on this gateway auto-promotes."""
        self.async_write_ha_state()

    @callback
    def _handle_registry_update(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        """Write state when covers are added, removed, or modified."""
        entity_id = event.data.get("entity_id", "")
        if entity_id.startswith("cover."):
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Unavailable if disconnected or if gateway has no covers to calibrate (#525, #565)."""
        return bool(getattr(self._gateway_handler, "available", True)) and bool(self._cover_entity_ids())

    def _cover_entity_ids(self) -> list[str]:
        registry = er.async_get(self.hass)
        entry_mac = str(self._config_entry.data.get(CONF_MAC, self._gateway_handler.mac))
        ignored = IgnoredAddresses.from_config_entry(self._config_entry)
        result: list[str] = []
        for e in er.async_entries_for_config_entry(registry, self._config_entry.entry_id):
            if e.domain != "cover" or e.disabled:
                continue
            who, device_id = parse_unique_id(
                e.unique_id or "", self._gateway_handler.mac, entry_mac
            )
            if who is not None and who != "2":
                continue
            if not device_id:
                continue
            address = Address.from_device_id(device_id)
            if ignored.is_ignored(2, address.where, address.interface):
                continue
            if is_exposed_on_bus(self.hass, self._config_entry, 2, device_id):
                continue
            if _is_non_calibratable_cover(
                self.hass,
                self._config_entry,
                self._gateway_handler.mac,
                device_id,
                entity_id=e.entity_id,
            ):
                continue
            result.append(e.entity_id)
        return sorted(result)

    async def async_press(self) -> None:
        if not self.available:
            LOGGER.warning("%s Cannot calibrate covers: gateway unavailable or no covers present.", self._gateway_handler.log_id)
            return
        notification_id = (
            f"{DOMAIN}_calibrate_all_covers_{re.sub(r'[^a-zA-Z0-9_-]', '_', self._gateway_handler.mac)}"
        )
        hub = get_calibration_hub(self._gateway_handler)
        cfg_entry = self._config_entry
        entry_id = (
            cfg_entry.entry_id
            if cfg_entry is not None and isinstance(getattr(cfg_entry, "entry_id", None), str)
            else None
        )
        if hub.is_batch_running:
            LOGGER.warning(
                "%s Batch cover calibration is already running; ignoring duplicate press.",
                self._gateway_handler.log_id,
            )
            persistent_notification.async_create(
                self.hass,
                "A batch cover calibration is already in progress on this gateway.",
                title="Cover calibration already running",
                notification_id=notification_id,
            )
            return
        if _is_gateway_calibration_busy(self.hass, entry_id, hub):
            LOGGER.warning(
                "%s Another cover calibration is already running on this gateway; ignoring batch press",
                self._gateway_handler.log_id,
            )
            persistent_notification.async_create(
                self.hass,
                "Another cover calibration is already in progress on this gateway. "
                "Finish or stop it before calibrating all covers.",
                title="Cover calibration already running",
                notification_id=notification_id,
            )
            return
        entity_ids = self._cover_entity_ids()
        LOGGER.info("%s Calibrating %d covers sequentially.", self._gateway_handler.log_id, len(entity_ids))
        gen = hub.begin_batch()

        async def _run_batch() -> None:
            succeeded: list[str] = []
            failed: list[tuple[str, str]] = []
            stopped_remaining: list[str] = []
            any_cutoff = False
            try:
                for idx, entity_id in enumerate(entity_ids):
                    if hub.is_batch_stopped(gen):
                        stopped_remaining = list(entity_ids[idx:])
                        break
                    label = resolve_cover_label(self.hass, entity_id, entity_id)
                    dev_id = _resolve_cover_device_id(
                        self.hass,
                        entity_id,
                        self._gateway_handler.mac,
                        cfg_entry,
                    )
                    unready_msg = _check_cover_ready_for_calibration(
                        self.hass,
                        cfg_entry,
                        self._gateway_handler,
                        entity_id,
                        dev_id,
                        label,
                    )
                    if unready_msg is not None:
                        LOGGER.warning(
                            "%s Batch calibration for %s skipped: %s",
                            self._gateway_handler.log_id,
                            entity_id,
                            unready_msg,
                        )
                        failed.append((label, unready_msg))
                        continue
                    try:
                        await self.hass.services.async_call(
                            DOMAIN,
                            SERVICE_CALIBRATE_COVER,
                            {"entity_id": entity_id},
                            blocking=True,
                        )
                    except CalibrationCutoff as err:
                        any_cutoff = True
                        LOGGER.warning(
                            "%s Batch calibration for %s hit actuator cutoff: %s",
                            self._gateway_handler.log_id,
                            entity_id,
                            err,
                        )
                        if entry_id is not None and dev_id is not None:
                            async_create_cover_cutoff_issue(
                                self.hass,
                                entry_id,
                                dev_id,
                                entity_id,
                                label,
                                err.limit,
                                err.seconds,
                            )
                        failed.append((label, str(err)))
                    except CalibrationInterrupted as err:
                        LOGGER.warning(
                            "%s Batch calibration for %s interrupted: %s",
                            self._gateway_handler.log_id,
                            entity_id,
                            err,
                        )
                        if hub.is_batch_stopped(gen):
                            stopped_remaining = list(entity_ids[idx:])
                            break
                        failed.append((label, str(err)))
                    except HomeAssistantError as err:
                        LOGGER.warning(
                            "%s Batch calibration for %s failed: %s",
                            self._gateway_handler.log_id,
                            entity_id,
                            err,
                        )
                        failed.append((label, str(err)))
                    else:
                        succeeded.append(label)
                        if entry_id is not None and dev_id is not None:
                            async_delete_cover_cutoff_issue(
                                self.hass, entry_id, dev_id, entity_id
                            )
            finally:
                hub.end_batch(gen)

            lines = [
                f"Succeeded: {len(succeeded)}",
                f"Failed: {len(failed)}",
            ]
            if stopped_remaining:
                lines.append(f"Stopped / remaining: {len(stopped_remaining)}")
            if failed:
                lines.append("")
                for cover_label, reason in failed:
                    lines.append(f"- **{cover_label}**: {reason}")
            if any_cutoff:
                lines.append("")
                lines.append("[Open guided timing dialog](/config/repairs)")
            persistent_notification.async_create(
                self.hass,
                "\n".join(lines),
                title="Cover calibration summary",
                notification_id=notification_id,
            )

        task_name = f"myhome_calibrate_all_covers_{self._gateway_handler.mac}"
        cfg_entry.async_create_background_task(
            self.hass, _run_batch(), name=task_name
        )


class _TunerSeekButtonBase(ButtonEntity, MyHOMEEntity):
    """Companion button for FM radio hardware seek up / down on an Audio Source."""

    _translation_key: str
    _unique_suffix: str

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: MyHOMEConfigEntry,
        where: str,
        name: str,
        gateway: MyHOMEGatewayHandler,
    ) -> None:
        super().__init__(
            hass=hass,
            name=name,
            platform=PLATFORM,
            device_id=f"{where}#16",
            who="16",
            where=where,
            manufacturer="BTicino",
            model="Audio Source",
            gateway=gateway,
            translation_key=self._translation_key,
        )
        self._config_entry = config_entry
        self._attr_unique_id = f"{gateway.mac}-16-{where}#16-{self._unique_suffix}"
        self._poll_on_add = False

    async def async_update(self) -> None:
        """Buttons have no state to request."""

    @property
    def available(self) -> bool:
        """Return True if this tuner's active WHO subsystem is available."""
        who = "22" if uses_who22_commands(self._gateway_handler) else self._who
        return self._gateway_handler.is_who_available(who)


class TunerSeekUpButtonEntity(_TunerSeekButtonBase):
    """Seek forward to the next receivable FM radio station on an F500 / F500N tuner."""

    _translation_key = "tuner_seek_up"
    _unique_suffix = "seek-up"

    async def async_press(self) -> None:
        """Seek forward on the tuner."""
        await tuner_source(self._config_entry, self._where, self.entity_id).async_seek_up()


class TunerSeekDownButtonEntity(_TunerSeekButtonBase):
    """Seek backward to the previous receivable FM radio station on an F500 / F500N tuner."""

    _translation_key = "tuner_seek_down"
    _unique_suffix = "seek-down"

    async def async_press(self) -> None:
        """Seek backward on the tuner."""
        await tuner_source(self._config_entry, self._where, self.entity_id).async_seek_down()


class _LoadControlButtonBase(ButtonEntity, MyHOMEEntity):
    """Base button for WHO=18 load-control actuator commands (F522 / F523, ``71#0``..``763#0``)."""

    _translation_key: str
    _unique_suffix: str

    def __init__(
        self,
        hass: HomeAssistant | None,
        name: str,
        device_id: str,
        where: str,
        manufacturer: str | None,
        model: str | None,
        gateway: MyHOMEGatewayHandler,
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
            translation_key=self._translation_key,
        )
        self._wire_where: str = wire_load_control_where(norm_where) or f"{norm_where}#0"
        self._attr_unique_id = f"{gateway.mac}-18-{norm_dev}-{self._unique_suffix}"
        self._attr_extra_state_attributes = {"where": self._wire_where}
        self._poll_on_add = False

    async def async_update(self) -> None:
        """Buttons have no state to request."""

    @property
    def available(self) -> bool:
        """Return True when WHO=18 is available and the gateway supports WHO=18 actuator commands."""
        return (
            self._gateway_handler.is_who_available(18)
            and getattr(self._gateway_handler, "supports_who18_actuator_commands", True) is not False
        )

    async def async_added_to_hass(self) -> None:
        """Register availability listener and entity reference."""
        self._register_availability_listener()
        self._register_entity_ref(self._unique_suffix)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister entity reference on removal."""
        self._unregister_entity_ref(self._unique_suffix)

    def _build_command(self) -> OWNCommand | None:
        """Build the OpenWebNet WHO=18 actuator command frame."""
        raise NotImplementedError  # pragma: no cover

    async def async_press(self) -> None:
        """Send the WHO=18 actuator command and raise visibly if rejected or undelivered."""
        cmd = self._build_command()
        if cmd is not None:
            await async_send_confirmed(self._gateway_handler, cmd, name=self._display_name)


class LoadControlEnableButtonEntity(_LoadControlButtonBase):
    """Re-enable a shed WHO=18 load-control actuator (``*18*71*7N#0##``)."""

    _translation_key = "load_control_enable"
    _unique_suffix = "enable"

    def _build_command(self) -> OWNCommand | None:
        return build_enable_actuator(self._where)


class LoadControlForceButtonEntity(_LoadControlButtonBase):
    """Force a WHO=18 load-control actuator for its default duration (``*18*73*7N#0##``)."""

    _translation_key = "load_control_force"
    _unique_suffix = "force"

    def _build_command(self) -> OWNCommand | None:
        return build_force_actuator(self._where)


class LoadControlEndForceButtonEntity(_LoadControlButtonBase):
    """End forcing on a WHO=18 load-control actuator (``*18*74*7N#0##``)."""

    _translation_key = "load_control_end_force"
    _unique_suffix = "end-force"

    def _build_command(self) -> OWNCommand | None:
        return build_end_force_actuator(self._where)
