"""Support for common values for MyHome devices."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.restore_state import RestoreEntity

from .actuator_lock import (
    ActuatorLockManager,
    actuator_locks_of,
    apply_actuator_lock_state,
    is_lockable_entity,
)
from .const import CONF_ENTITIES, DOMAIN, LOGGER
from .data import get_runtime_data
from .device_health import DeviceHealth, Fault, FaultKind
from .migrate import migrate_legacy_entity_name
from .typing_compat import UNDEFINED
from .where_grammar import parse_zigbee_where

__all__ = [
    "Entity",
    "MyHOMEEntity",
    "bind_entity_lifecycle",
    "extra_where_attributes",
    "gateway_address_family",
]


@dataclass
class _LifecycleBinding:
    """Platform-level binding attached at build time and re-attached after an entity_id rename."""

    attach: Callable[[], CALLBACK_TYPE | None]
    unsub: CALLBACK_TYPE | None = None
    active: bool = False


def bind_entity_lifecycle(
    entity: Any,
    attach: Callable[[], CALLBACK_TYPE | None],
) -> None:
    """Attach a platform resource to ``entity`` so it detaches on remove and re-attaches on rename.

    Falls back to immediate attach + ``async_on_remove`` for lightweight test doubles
    that do not inherit from :class:`MyHOMEEntity`.
    """
    if isinstance(entity, MyHOMEEntity):
        entity.bind_lifecycle(attach)
        return
    unsub = attach()
    if unsub is not None and hasattr(entity, "async_on_remove"):
        entity.async_on_remove(unsub)


_AUTO_ZIGBEE_NAME_PREFIXES = (
    "Light ",
    "Cover ",
    "Gate ",
    "Switch ",
    "Motion Sensor ",
    "Dry Contact ",
    "Auxiliary Channel ",
    "Illuminance ",
    "Energy Meter ",
)


def gateway_address_family(gateway: Any) -> str | None:
    """Return ``'zigbee'`` when ``gateway`` explicitly selects OpenZigBee addressing."""
    if gateway is None:
        return None
    if getattr(gateway, "is_zigbee_address_family", False) is True:
        return "zigbee"
    profile = getattr(gateway, "profile", None)
    if getattr(profile, "address_family", None) == "zigbee":
        return "zigbee"
    inner_gw = getattr(gateway, "gateway", None)
    inner_profile = getattr(inner_gw, "profile", None)
    if getattr(inner_profile, "address_family", None) == "zigbee":
        return "zigbee"
    return None


def extra_where_attributes(
    where: str,
    interface: str | None,
    gateway: Any,
) -> dict[str, Any]:
    """Return ZigBee node/unit or SCS A/PL extra state attributes for an entity."""
    zb_parts = parse_zigbee_where(where, address_family=gateway_address_family(gateway))
    if zb_parts is not None:
        attrs: dict[str, Any] = {
            "zigbee_device_id": zb_parts[0],
            "zigbee_unit": zb_parts[1],
        }
    else:
        attrs = {
            "A": where[: len(where) // 2],
            "PL": where[len(where) // 2 :],
        }
    if interface is not None:
        attrs["Int"] = interface
    return attrs


class MyHOMEEntity(RestoreEntity):
    """Base of every MyHOME entity.

    Naming follows Home Assistant's device/entity model (``has_entity_name``):
    ``name`` names the *device* (the actuator, probe or zone on the bus). The
    entity's own name is the ``translation_key`` a subclass passes (buttons,
    energy counters), or - for sensors and binary sensors - ``entity_name`` from
    ``myhome.yaml`` and otherwise the device class, resolved by Home Assistant.
    Every other entity *is* its device and carries no name of its own. Entity
    ids are assigned by the entity registry; existing entries keep theirs.
    """

    # Whether to request a status update from the bus right after being added.
    # Push-only devices set this to False to avoid a useless (NACKed) query.
    _poll_on_add: bool = True
    # The deferred poll on add, while the startup sweep is still to run (``_async_poll_if_needed``).
    _poll_on_add_task: asyncio.Task[None] | None = None
    _bus_state_complete: bool = False
    # Sensors / binary sensors: let Home Assistant name the entity after its device class.
    _name_from_device_class: bool = False
    _legacy_entity_name: str | None = None
    _legacy_entity_name_applied: bool = False
    _owns_legacy_device_name: bool = True
    _actuator_locked: bool | None = None
    _actuator_lock_registered: bool = False
    _has_been_removed: bool = False
    _lifecycle_bindings: list[_LifecycleBinding] | None = None
    _registry_removal_callbacks: tuple[Callable[[], None], ...] = ()

    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant | None,
        name: str,
        platform: str,
        device_id: str,
        who: str,
        where: str,
        manufacturer: str | None,
        model: str | None,
        gateway: MyHOMEGatewayHandler,
        entity_name: str | None = None,
        translation_key: str | None = None,
    ):
        self._hass = hass
        self._platform = platform
        self._who = who
        self._where = where
        self._device_id = device_id
        clean_dev_id = str(self._device_id)
        if clean_dev_id.startswith(f"{self._who}-"):
            clean_dev_id = clean_dev_id[len(f"{self._who}-") :]

        self._attr_unique_id = f"{gateway.mac}-{self._who}-{clean_dev_id}"
        self._manufacturer = manufacturer or "BTicino S.p.A."
        self._model = model
        self._gateway_handler = gateway
        self._availability_listener_registered = False
        self._has_been_removed = False
        self._lifecycle_bindings = None

        zb_parts = parse_zigbee_where(
            self._where,
            address_family=gateway_address_family(gateway),
        )
        self._zb_parts: tuple[str, str] | None = zb_parts
        self._is_zigbee: bool = zb_parts is not None
        self._zb_addr: str | None = zb_parts[0] if zb_parts is not None else None
        if zb_parts is not None:
            zb_addr, _zb_unit = zb_parts
            name_clean = str(name).strip() if isinstance(name, str) else ""
            is_auto_name = not name_clean or (
                name_clean.startswith(_AUTO_ZIGBEE_NAME_PREFIXES)
                and str(self._where) in name_clean
            )
            device_name = f"ZigBee {zb_addr}" if is_auto_name else name_clean
            identifiers = {(DOMAIN, f"{gateway.mac}-zigbee-{zb_addr}")}
            inventory = getattr(gateway, "zigbee_inventory", None)
            if inventory is not None:
                self._poll_on_add = False
            get_node_model = (
                getattr(inventory, "get_node_model", None)
                if inventory is not None
                else None
            )
            inv_model = get_node_model(zb_addr) if callable(get_node_model) else None
            if isinstance(inv_model, str) and inv_model:
                self._model = inv_model
        else:
            device_name = name
            identifiers = {(DOMAIN, f"{gateway.mac}-{self._who}-{clean_dev_id}")}

        self._device_name = device_name
        if translation_key:
            self._attr_translation_key = translation_key
        elif zb_parts is not None and not self._name_from_device_class:
            if entity_name:
                self._attr_name = entity_name
            else:
                self._attr_translation_key = "zigbee_unit"
                self._attr_translation_placeholders = {"unit": str(int(zb_parts[1]))}
        elif not self._name_from_device_class:
            # The entity is the device: light, switch, cover, climate, audio zone, alarm
            # panel. entity_name has never named these and is ignored.
            self._attr_name = None
        elif (
            zb_parts is None
            and entity_name
            and entity_name.strip().lower() == str(name).strip().lower()
        ):
            # Sensors / binary sensors with entity_name equal to the device name (the
            # old "same name twice" habit): the entity is the device.
            self._attr_name = None
        elif entity_name:
            # Sensors / binary sensors: entity_name names the entity within its device.
            self._attr_name = entity_name
        # else: Home Assistant names the entity after its device class

        self._attr_entity_registry_enabled_default = True
        self._attr_should_poll = False

        # Link to the gateway device (via_device_id; via_device is gone since core 2026.8).
        if gateway.device_registry_id:
            self._attr_device_info = DeviceInfo(
                identifiers=identifiers,
                name=device_name,
                manufacturer=self._manufacturer,
                model=self._model,
                via_device_id=gateway.device_registry_id,
            )
        else:
            self._attr_device_info = DeviceInfo(
                identifiers=identifiers,
                name=device_name,
                manufacturer=self._manufacturer,
                model=self._model,
            )

    def _resolve_device_name(self, dev_entry: Any) -> str:
        """Return the live user-facing name from ``dev_entry``, or ``_device_name``."""
        if dev_entry is not None:
            for attr in ("name_by_user", "name"):
                candidate = getattr(dev_entry, attr, None)
                if isinstance(candidate, str) and candidate:
                    return candidate
        return self._device_name

    @property
    def _live_device_name(self) -> str:
        """Return the device's current registry name, falling back to ``_device_name``."""
        return self._resolve_device_name(getattr(self, "device_entry", None))

    @property
    def _display_name(self) -> str:
        """Device name plus entity name, for log lines and error messages.

        Mirrors the friendly name Home Assistant builds across HA 2026.8 through
        2026.12+: user-assigned entity names (and HA 2026.11+ ``compat_name``)
        take precedence, followed by live device registry names
        (``name_by_user`` / ``name``), falling back to ``_device_name``. Before
        the platform's translations are loaded the entity part falls back to the
        translation key or device class it will be named after.
        """
        if (reg_entry := getattr(self, "registry_entry", None)) is not None:
            reg_name = getattr(reg_entry, "name", None)
            if isinstance(reg_name, str) and reg_name:
                return reg_name
            compat_name = getattr(reg_entry, "compat_name", None)
            if isinstance(compat_name, str) and compat_name:
                return compat_name
            if reg_name == "":
                return self._live_device_name

        device_name = self._live_device_name
        try:
            own = self.name
        except AttributeError:  # translation lookup needs a platform; not added yet
            own = UNDEFINED
        if own is UNDEFINED or (own is None and not hasattr(self, "_attr_name")):
            key = getattr(self, "_attr_translation_key", None)
            device_class = getattr(self, "device_class", None) if self._name_from_device_class else None
            raw = key or (str(device_class) if device_class else None)
            own = raw.replace("_", " ").capitalize() if raw else None
        return f"{device_name} {own}" if own else device_name

    def _publish_state(self) -> None:
        """Write the entity state once the entity is live in Home Assistant.

        Discovery seeds an entity with the frame that revealed it before the
        entity platform has added it; there is nothing to write then (the
        platform writes the initial state when it adds the entity, and current
        cores warn about writes from entities without a platform).
        """
        if self.hass is None or self.platform is None or not self.entity_id:
            return
        try:
            self.async_schedule_update_ha_state()
        except RuntimeError as err:
            # A frame can still arrive for an entity that is being removed.
            LOGGER.debug("%s: state not written (%s)", self.entity_id, err)

    def _device_config(self) -> dict[str, Any] | None:
        """Return this device's configuration mapping from the entry's runtime data.

        ``None`` when the entity is not attached to a config-entry platform (or the
        device is not known to it), which is the case for entities built directly
        in tests.
        """
        entry = getattr(getattr(self, "platform", None), "config_entry", None)
        runtime = get_runtime_data(entry) if entry is not None else None
        if runtime is None:
            return None
        device_dict = runtime.platforms.get(self._platform, {}).get(self._device_id)
        return device_dict if isinstance(device_dict, dict) else None

    def _register_entity_ref(self, key: str) -> None:
        """Expose this entity under ``key`` in the device's ``entities`` mapping."""
        device_dict = self._device_config()
        if device_dict is None:
            return
        if not isinstance(device_dict.get(CONF_ENTITIES), dict):
            device_dict[CONF_ENTITIES] = {}
        device_dict[CONF_ENTITIES][key] = self

    def _unregister_entity_ref(self, key: str) -> None:
        """Remove the ``key`` reference added by :meth:`_register_entity_ref`."""
        device_dict = self._device_config()
        if device_dict is None:
            return
        entities = device_dict.get(CONF_ENTITIES)
        if isinstance(entities, dict):
            entities.pop(key, None)

    def _device_health(self) -> DeviceHealth | None:
        """The gateway's fault tracker (``None`` for a stand-in gateway in tests)."""
        health = getattr(self._gateway_handler, "device_health", None)
        return health if isinstance(health, DeviceHealth) else None

    @property
    def _health_address(self) -> tuple[int, str] | None:
        """WHO and WHERE (with F422 interface) this device's faults are filed under."""
        try:
            return int(self._who), str(getattr(self, "_full_where", self._where))
        except (TypeError, ValueError):
            return None

    @property
    def _health_owner(self) -> Hashable:
        """What tells this entity apart from the others on its address (survives a rename)."""
        return self.unique_id or id(self)

    def _report_fault(self, kind: FaultKind, code: str = "") -> None:
        """Raise a fault only the entity can see (see ``device_health``)."""
        health, address = self._device_health(), self._health_address
        if health is not None and address is not None:
            health.report(Fault(*address, kind, code), device=self._display_name)

    def _clear_fault(self, kind: FaultKind) -> None:
        """Withdraw a fault raised by :meth:`_report_fault`."""
        health, address = self._device_health(), self._health_address
        if health is not None and address is not None:
            health.clear(*address, kind)

    @property
    def via_device_id(self) -> str:
        """Return gateway unique ID associated with this device."""
        return self._gateway_handler.unique_id

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        if not self._gateway_handler.is_who_available(self._who):
            return False
        if self._zb_addr is not None:
            inv = getattr(self._gateway_handler, "zigbee_inventory", None)
            products = getattr(inv, "products", None)
            if isinstance(products, dict) and self._zb_addr in products:
                rec = products[self._zb_addr]
                if isinstance(rec, dict) and not rec.get("reachable", True):
                    return False
        return True

    @callback
    def handle_event(self, msg: Any) -> bool | None:
        """Handle a message routed from the gateway bus."""
        raise NotImplementedError  # pragma: no cover

    @property
    def actuator_locked(self) -> bool | None:
        """Return WHO=14 / Dimension 10 actuator lock state, or ``None`` if unseen."""
        return self._actuator_locked

    @callback
    def handle_actuator_lock(self, locked: bool) -> None:
        """Apply an observed WHO=14 / Dimension 10 actuator lock state idempotently."""
        lock_state = bool(locked)
        if self._actuator_locked is lock_state:
            return
        apply_actuator_lock_state(self, lock_state)
        self._publish_state()

    @callback
    def _clear_actuator_lock(self) -> None:
        """Clear a known actuator lock after genuine physical actuation is observed."""
        if self._actuator_locked is not True:
            return
        apply_actuator_lock_state(self, False)
        mgr = actuator_locks_of(self._gateway_handler)
        if mgr is not None:
            mgr.clear_lock_from_actuation(self._where, getattr(self, "_interface", None))

    @callback
    def bind_lifecycle(self, attach: Callable[[], CALLBACK_TYPE | None]) -> None:
        """Attach a platform resource now and re-attach it if HA removes and re-adds this entity.

        Home Assistant renames an entity's ``entity_id`` by calling
        ``async_remove(force_remove=True)`` (running every ``async_on_remove``
        callback) and then re-adding the same entity instance via
        ``platform.async_add_entities([self])``. Platform-level bindings installed
        at construction time (such as ``PlatformDiscovery``'s router subscription)
        stay active immediately for the triggering discovery frame, detach cleanly
        on real removal, and re-attach when the same entity is re-added after a
        rename.
        """
        binding = _LifecycleBinding(attach=attach)
        if self._lifecycle_bindings is None:
            self._lifecycle_bindings = []
        self._lifecycle_bindings.append(binding)
        self._activate_lifecycle_binding(binding)

    @callback
    def _activate_lifecycle_binding(self, binding: _LifecycleBinding) -> None:
        """Activate a detached lifecycle binding and register its remove hook."""
        if binding.active:
            return
        binding.unsub = binding.attach()
        binding.active = True

        @callback
        def _detach() -> None:
            if not binding.active:
                return
            binding.active = False
            unsub = binding.unsub
            binding.unsub = None
            if unsub is not None:
                unsub()

        self.async_on_remove(_detach)

    @callback
    def _reattach_lifecycle_bindings(self) -> None:
        """Re-attach any platform bindings detached by a prior removal (e.g. entity_id rename)."""
        if not self._lifecycle_bindings:
            return
        for binding in self._lifecycle_bindings:
            if not binding.active:
                self._activate_lifecycle_binding(binding)

    @callback
    def _register_actuator_lock(self) -> None:
        """Register WHO=1/2 point actuator entities with the gateway lock manager."""
        if self._actuator_lock_registered:
            return
        mgr = actuator_locks_of(self._gateway_handler)
        if mgr is None or not is_lockable_entity(self):
            return
        mgr.register(self)

        @callback
        def _unsub_all() -> None:
            self._actuator_lock_registered = False
            own_mgr = getattr(self._gateway_handler, "_actuator_locks", None)
            if isinstance(own_mgr, ActuatorLockManager):
                own_mgr.unregister(self)
            cur_mgr = actuator_locks_of(self._gateway_handler)
            if cur_mgr is not None and cur_mgr is not own_mgr:
                cur_mgr.unregister(self)

        self.async_on_remove(_unsub_all)
        self._actuator_lock_registered = True

    @callback
    def _restore_actuator_lock(
        self, last_state: State, extra_record: Mapping[str, Any] | None = None
    ) -> None:
        """Soft-restore ``actuator_locked`` from ``last_state`` or ``extra_record`` when unseen live."""
        if not is_lockable_entity(self) or self._actuator_locked is not None:
            return
        restored_lock = last_state.attributes.get("actuator_locked")
        if (
            not isinstance(restored_lock, bool)
            and last_state.state == STATE_UNAVAILABLE
            and extra_record is not None
        ):
            restored_lock = extra_record.get("actuator_locked")
        if not isinstance(restored_lock, bool):
            return
        mgr = actuator_locks_of(self._gateway_handler)
        if mgr is not None:
            mgr.set_point_lock(
                self._where,
                getattr(self, "_interface", None),
                restored_lock,
                observed=False,
            )
        if self._actuator_locked is None:
            apply_actuator_lock_state(self, restored_lock)

    async def _async_restore_actuator_lock(
        self, last_state: State, extra_record: Mapping[str, Any] | None = None
    ) -> None:
        """Soft-restore ``actuator_locked``, falling back to extra restore data when ``unavailable``."""
        if not is_lockable_entity(self) or self._actuator_locked is not None:
            return
        if (
            extra_record is None
            and not isinstance(last_state.attributes.get("actuator_locked"), bool)
            and last_state.state == STATE_UNAVAILABLE
        ):
            try:
                extra = await self.async_get_last_extra_data()
                raw_dict = extra.as_dict() if extra is not None else None
                extra_record = raw_dict if isinstance(raw_dict, Mapping) else {}
            except Exception:
                extra_record = {}
        self._restore_actuator_lock(last_state, extra_record)

    @callback
    def _watch_zone_actuators(self, where: str) -> None:
        """Register a WHO=4 Dimension 20 actuator watch without re-polling on rename."""
        watch = getattr(self._gateway_handler, "watch_zone_actuators", None)
        if not callable(watch):
            return
        if self._has_been_removed:
            self.async_on_remove(watch(where, poll=False))
        else:
            self.async_on_remove(watch(where))

    @callback
    def _handle_availability_update(self) -> None:
        """Write state when the gateway availability changes."""
        self.async_write_ha_state()

    @callback
    def _register_availability_listener(self) -> None:
        """Register gateway availability, actuator lock, and platform bindings on add."""
        self._reattach_lifecycle_bindings()
        self._register_actuator_lock()
        if self._availability_listener_registered:
            return
        target_hass = self.hass or self._hass
        if target_hass is None:
            return
        # Must run after EntityPlatform._async_add_entity_impl has attached device_id
        # and set has_entity_name=True, and before add_to_platform_finish() writes the
        # initial state. Placing this here covers subclasses (media_player, advanced
        # covers, alarm, sound_source) that override async_added_to_hass() without
        # calling super().
        if (
            self._legacy_entity_name
            and not self._legacy_entity_name_applied
            and self.entity_id
        ):
            is_primary_entity = (
                getattr(self, "_attr_name", UNDEFINED) is None
                and not getattr(self, "_attr_translation_key", None)
            )
            self.registry_entry, updated_device = migrate_legacy_entity_name(
                target_hass,
                self.entity_id,
                self.registry_entry,
                self._legacy_entity_name,
                is_primary_entity=is_primary_entity,
                allow_device_rename=self._owns_legacy_device_name,
            )
            if updated_device is not None:
                self.device_entry = updated_device
            self._legacy_entity_name_applied = True
            self._cached_friendly_name = None
        unsub_avail = async_dispatcher_connect(
            target_hass,
            self._gateway_handler.availability_signal,
            self._handle_availability_update,
        )

        @callback
        def _unsub_availability() -> None:
            self._availability_listener_registered = False
            self._has_been_removed = True
            unsub_avail()

        self.async_on_remove(_unsub_availability)
        self._availability_listener_registered = True

    @callback
    def _register_device_rename_listener(self, initial_name: str) -> None:
        """Keep ``DeviceHealth`` address names synced with live device registry renames."""
        target_hass = self.hass or self._hass
        dev_entry = getattr(self, "device_entry", None)
        device_id = getattr(dev_entry, "id", None)
        bus = getattr(target_hass, "bus", None)
        async_listen = getattr(bus, "async_listen", None)
        if (
            target_hass is None
            or not isinstance(device_id, str)
            or not device_id
            or not callable(async_listen)
        ):
            return

        last_name = initial_name

        @callback
        def _handle_device_registry_updated(event: Event[Any]) -> None:
            nonlocal last_name
            data = getattr(event, "data", None)
            if not isinstance(data, Mapping):
                return
            if data.get("action") != "update" or data.get("device_id") != device_id:
                return
            try:
                dev_reg = dr.async_get(target_hass)
                updated_device = dev_reg.async_get(device_id) if dev_reg is not None else None
            except Exception:
                return
            if updated_device is None:
                return
            new_name = self._resolve_device_name(updated_device)
            if new_name == last_name:
                return
            last_name = new_name
            health, address = self._device_health(), self._health_address
            if health is not None and address is not None:
                health.name_address(*address, new_name, owner=self._health_owner)

        unsub = async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _handle_device_registry_updated)
        if callable(unsub):
            self.async_on_remove(unsub)

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self._register_availability_listener()
        health, address = self._device_health(), self._health_address
        if health is not None and address is not None:
            live_name = self._live_device_name
            health.name_address(*address, live_name, owner=self._health_owner)
            self._register_device_rename_listener(live_name)
        await super().async_added_to_hass()
        if self._has_been_removed:
            return
        try:
            last_state = await self.async_get_last_state()
        except Exception:
            last_state = None
        if last_state is not None:
            await self.async_restore_last_state(last_state)
        await self._async_poll_if_needed()

    async def _async_poll_if_needed(self) -> None:
        """Poll initial status if requested, deferring until any active discovery sweep finishes."""
        if not self._poll_on_add or self._poll_on_add_covered():
            return
        if self._poll_on_add_waits():
            target_hass = self.hass or self._hass
            if target_hass is not None:
                poll_task = target_hass.async_create_background_task(
                    self._async_poll_after_discovery(),
                    name=f"myhome_{self.entity_id}_poll_on_add",
                )
                self._poll_on_add_task = poll_task

                def _cancel_poll() -> None:
                    poll_task.cancel()

                self.async_on_remove(_cancel_poll)
                return
        await self.async_update()

    def _poll_on_add_covered(self) -> bool:
        """Whether a shared request already covers this entity's initial poll."""
        return False

    def _poll_on_add_waits(self) -> bool:
        """Whether the poll on add is left to ``_async_poll_after_discovery``; platforms extend."""
        return hasattr(self._gateway_handler, "wait_for_initial_discovery") and (
            getattr(self._gateway_handler, "sweep_active", False) is True
            or getattr(self._gateway_handler, "initial_discovery_pending", False) is True
        )

    async def _async_poll_after_discovery(self) -> None:
        """Poll device status once initial discovery has completed."""
        await self._gateway_handler.wait_for_initial_discovery()
        if self._bus_state_complete:
            LOGGER.debug("%s: state already reported on the bus, skipping post-discovery poll", self.entity_id)
            # The startup sweep already reported the full state. Querying the point again
            # makes an actuator re-announce itself, which MH200/MH200N scenarios with a
            # "light is ON" start condition take for a real switch-on (#612).
            return
        await self.async_update()

    async def async_update(self) -> None:
        """Request the device's status from the bus; platforms override."""

    async def async_restore_last_state(self, last_state: State) -> None:
        """Hook for entities to restore specific attributes and modes."""
        await self._async_restore_actuator_lock(last_state)
        if hasattr(self, "_attr_is_on") and getattr(self, "_attr_is_on") is None:
            if last_state.state == "on":
                setattr(self, "_attr_is_on", True)
            elif last_state.state == "off":
                setattr(self, "_attr_is_on", False)

    @callback
    def async_on_registry_remove(self, func: Callable[[], None]) -> None:
        """Register a callback invoked only when the entity is removed from the registry."""
        self._registry_removal_callbacks = (*self._registry_removal_callbacks, func)

    async def async_removed_from_registry(self) -> None:
        """Drop the device's fault issues and discovery locks when the owner deletes the entity.

        Home Assistant calls this only for a real registry removal, so neither a reload
        nor an entity_id rename (which removes the old entity object) reaches it. The
        tracker keeps the issues while another entity still uses the address.
        """
        await super().async_removed_from_registry()
        health, address = self._device_health(), self._health_address
        if health is not None and address is not None:
            health.forget_address(*address, owner=self._health_owner)
        for cb in self._registry_removal_callbacks:
            cb()
