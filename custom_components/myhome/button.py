"""Support for MyHome buttons (WHO=14 actuator lock/unlock, FM tuner seek, and WHO=18 load-control actuators)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from OWNd.message import OWNCommand

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

from homeassistant.components.button import ButtonEntity
from homeassistant.const import (
    CONF_MAC,
    CONF_NAME,
    EntityCategory,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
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
    normalize_gateway_mac,
)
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
from .migrate import prune_removed_cover_calibration_buttons
from .myhome_device import MyHOMEEntity, gateway_address_family
from .sound_source import source_address, tuner_source, uses_who22_commands
from .where_grammar import is_zigbee_where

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


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyHOMEConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> bool:
    """Set up the buttons of a gateway: WHO=14 lock / unlock, FM tuner seek, and WHO=18 load control.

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
    known_load_control_actuators: set[str] = set()
    ignored_actuators = IgnoredAddresses.from_config_entry(config_entry)

    @callback
    def _prune_deleted_button_keys() -> None:
        """Drop tracking keys for actuators whose companion buttons were removed from the registry."""
        reg = er.async_get(hass)
        entry_mac_pref = str(config_entry.data.get(CONF_MAC, mac) or "")
        prefixes = {p for p in (gateway.mac, entry_mac_pref, mac) if p}
        for act_key in list(known_button_actuators):
            act_who, _, act_addr = act_key.partition("-")
            clean_addr = Address.from_device_id(act_addr).clean_key
            if not any(
                reg.async_get_entity_id("button", DOMAIN, f"{p}-{act_who}-{clean_addr}{suf}")
                for p in prefixes
                for suf in ("-disable", "-enable")
            ):
                known_button_actuators.discard(act_key)
        for lc_where in list(known_load_control_actuators):
            if not any(
                reg.async_get_entity_id("button", DOMAIN, f"{p}-18-{lc_where}{suf}")
                for p in prefixes
                for suf in ("-enable", "-force", "-end-force")
            ):
                known_load_control_actuators.discard(lc_where)
    if gateway is not None:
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
        lc_buttons: list[ButtonEntity] = [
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
        for btn in lc_buttons:
            if isinstance(btn, MyHOMEEntity):
                btn.async_on_registry_remove(_prune_deleted_button_keys)
        return lc_buttons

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
            manufacturer=cfg.get(CONF_MANUFACTURER) or "BTicino",
            model=cfg.get(CONF_DEVICE_MODEL) or "Actuator",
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

    if (
        prune_who14_lock_buttons(hass, config_entry, gateway)
        + prune_who18_actuator_buttons(hass, config_entry, gateway)
        + prune_removed_cover_calibration_buttons(
            hass, config_entry, gateway_mac=getattr(gateway, "mac", None)
        )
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

    # Prune registered lock/unlock and load-control buttons whose address is explicitly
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
        elif (norm_lc := parse_load_control_button_unique_id(reg_id)) is not None:
            if ignored_actuators.is_ignored(18, norm_lc) or ignored_actuators.is_ignored(
                18, f"{norm_lc}#0"
            ):
                prune_entity(hass, registry, reg_entry, config_entry.entry_id)

    if _buttons:
        async_add_entities(_buttons)

    @callback
    def _async_new_device_listener(dev_info: dict[str, Any]) -> None:
        """Add lock/unlock buttons for newly discovered or configured devices."""
        new_btns = _create_buttons_for_device(dev_info.get("device_id", ""), dev_info)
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
            and getattr(self._gateway_handler, "live_supports_who18_actuator_commands", True) is not False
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
