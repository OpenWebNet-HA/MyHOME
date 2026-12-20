from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import os
from typing import Any

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_MAC
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import (
    CONF_BROADCAST_RESYNC,
    CONF_ENTITIES,
    CONF_ENTITY,
    CONF_EXPOSE,
    CONF_GENERATE_EVENTS,
    CONF_PLATFORMS,
    CONF_REAPPLY_ACTUATOR_LOCKS,
    CONF_SERIAL_PORT,
    CONF_WORKER_COUNT,
    DATA_ANNOUNCE_AUDIO_VIEW,
    DATA_OWND_VERSION,
    DOMAIN,
    INTEGRATION_VERSION,
    LOGGER,
    PLATFORMS,
    get_ownd_version,
    redact_serial_port_for_log,
)
from .cover_profiles import remove_entry, unload_entry
from .data import MyHOMEConfigEntry, MyHOMERuntimeData
from .decoder_pool import decoder_pool_store
from .device_health import DeviceHealth
from .discovery import install_removed_entity_companion_pruner
from .expose import ExposeManager
from .gateway import MyHOMEGatewayHandler, command_session_limit
from .legacy_yaml import load_legacy_myhome_yaml
from .media_player_announce import (
    async_close_announce_http_session,
    async_register_announce_audio_view,
)
from .migrate import migrate_entry_and_registries, prune_stale_devices
from .motion_sensor import (
    load_motion_sensor_subentries,
    motion_sensor_subentry_addresses,
    prune_motion_sensor_subentry_entity,
)
from .panel import async_remove_panel_if_last_entry, async_setup_panel, panel_gateway_url
from .services import async_setup_services
from .thermo_switch import load_thermo_switch_subentries
from .topology import async_check_primary_links, entry_for_mac, entry_primary_mac
from .trace_recorder import async_cleanup_entry_trace_state, trace_recorder_of
from .where_grammar import parse_zigbee_where
from .zigbee_inventory import zigbee_inventory_store

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _get_card_info(
    card_path: str, base_url: str = "/myhome_static/myhome-bus-card.js"
) -> tuple[str, bool]:
    """Return ``(versioned_url, card_exists)`` off the event loop."""
    exists = False
    try:
        exists = os.path.isfile(card_path)
        if exists:
            digest = hashlib.sha256()
            card_dir = os.path.dirname(card_path)
            bundle_paths = (
                card_path,
                os.path.join(card_dir, "panel", "panel-bus-monitor-view.js"),
                os.path.join(card_dir, "panel", "panel-bus-translations.js"),
            )
            for asset_path in bundle_paths:
                if os.path.isfile(asset_path):
                    digest.update(os.path.basename(asset_path).encode())
                    with open(asset_path, "rb") as f:
                        digest.update(f.read())
            content_hash = digest.hexdigest()[:8]
            return f"{base_url}?v={content_hash}", True
    except Exception as err:
        LOGGER.debug("Could not compute card content hash: %s", err)
    return base_url, exists


def _get_card_url(card_path: str, base_url: str = "/myhome_static/myhome-bus-card.js") -> str:
    """Return versioned URL with content hash for Lovelace card cache-busting."""
    return _get_card_info(card_path, base_url)[0]


async def _async_register_lovelace_resource(hass: HomeAssistant, url_path: str) -> bool:
    """Auto-register resource in Lovelace dashboard resources collection."""
    try:
        lovelace = hass.data.get("lovelace")
        if not lovelace:
            return False
        resources = getattr(lovelace, "resources", None)
        if not resources:
            return False
        if hasattr(resources, "loaded") and not resources.loaded:
            await resources.async_load()
            resources.loaded = True
        if hasattr(resources, "async_create_item"):
            clean_url = url_path.split("?")[0]
            existing_match = None
            for item in (resources.async_items() or []):
                if isinstance(item, dict) and isinstance(item.get("url"), str):
                    if item["url"].split("?")[0] == clean_url:
                        existing_match = item
                        break

            if existing_match is None:
                await resources.async_create_item({
                    "res_type": "module",
                    "url": url_path,
                })
                LOGGER.info("Auto-registered Lovelace bus monitor resource: %s", url_path)
            elif existing_match.get("url") != url_path:
                if hasattr(resources, "async_update_item") and "id" in existing_match:
                    await resources.async_update_item(
                        existing_match["id"],
                        {
                            "res_type": "module",
                            "url": url_path,
                        },
                    )
                    LOGGER.info(
                        "Updated Lovelace bus monitor resource URL: %s -> %s",
                        existing_match.get("url"),
                        url_path,
                    )
                else:
                    LOGGER.debug(
                        "Lovelace bus monitor resource URL changed but update not supported: %s -> %s",
                        existing_match.get("url"),
                        url_path,
                    )
            else:
                LOGGER.debug("Lovelace bus monitor resource already present: %s", url_path)
        return True
    except Exception as e:
        LOGGER.debug("Could not auto-register Lovelace resource: %s", e)
        return False


async def _async_unregister_lovelace_resource(
    hass: HomeAssistant, base_url: str = "/myhome_static/myhome-bus-card.js"
) -> None:
    """Remove auto-registered Bus Monitor resource when no MyHOME gateways remain."""
    try:
        lovelace = hass.data.get("lovelace")
        if not lovelace:
            return
        resources = getattr(lovelace, "resources", None)
        if not resources or not hasattr(resources, "async_delete_item"):
            return
        if hasattr(resources, "loaded") and not resources.loaded:
            await resources.async_load()
            resources.loaded = True
        for item in list(resources.async_items() or []):
            if (
                isinstance(item, dict)
                and isinstance(item.get("url"), str)
                and item["url"].split("?")[0] == base_url
                and "id" in item
            ):
                await resources.async_delete_item(item["id"])
                LOGGER.info("Removed Lovelace bus monitor resource: %s", item["url"])
    except Exception as err:
        LOGGER.debug("Could not remove Lovelace resource: %s", err)


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """Register the Lovelace bus monitor card static resource and script."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data.pop("_lovelace_unregistered", None)

    card_path = os.path.join(os.path.dirname(__file__), "frontend", "myhome-bus-card.js")
    static_url = "/myhome_static/myhome-bus-card.js"
    versioned_url, card_exists = await hass.async_add_executor_job(
        _get_card_info, card_path, static_url
    )

    http = getattr(hass, "http", None)
    if not domain_data.get("_frontend_registered"):
        if http is not None and card_exists:
            frontend_dir = os.path.dirname(card_path)
            from homeassistant.components.http.server import StaticPathConfig

            try:
                await http.async_register_static_paths([
                    StaticPathConfig("/myhome_static", frontend_dir, False),
                    StaticPathConfig(static_url, card_path, False),
                ])
            except Exception as err:  # already registered after a reload, or http not ready
                LOGGER.debug("Static path registration for the bus-monitor card skipped: %s", err)

            if "frontend" in hass.config.components:
                try:
                    from homeassistant.components import frontend
                    frontend.add_extra_js_url(hass, versioned_url)
                except Exception as e:
                    LOGGER.debug("Could not add extra js url for Lovelace card: %s", e)

            domain_data["_frontend_registered"] = True

    # Auto-register resource in Lovelace dashboard resources collection
    if not await _async_register_lovelace_resource(hass, versioned_url):
        if not domain_data.get("_lovelace_listener_registered"):
            if getattr(hass, "is_running", False):
                async def _delayed_retry() -> None:
                    await asyncio.sleep(1)
                    domain_data.pop("_lovelace_listener_registered", None)
                    if not domain_data.get("_lovelace_unregistered"):
                        await _async_register_lovelace_resource(hass, versioned_url)

                hass.async_create_task(_delayed_retry())
            else:
                async def _on_ha_started(event: Event) -> None:
                    domain_data.pop("_lovelace_listener_registered", None)
                    if not domain_data.get("_lovelace_unregistered"):
                        await _async_register_lovelace_resource(hass, versioned_url)

                from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
                hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_ha_started)
            domain_data["_lovelace_listener_registered"] = True

    await async_setup_panel(hass, versioned_url)


async def _async_resolve_ownd_version(hass: HomeAssistant) -> str:
    """Resolve the installed OWNd version once, off the event loop, and cache it."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if DATA_OWND_VERSION not in domain_data:
        domain_data[DATA_OWND_VERSION] = await hass.async_add_executor_job(get_ownd_version)
    return str(domain_data[DATA_OWND_VERSION])


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the MyHOME component."""
    hass.data.setdefault(DOMAIN, {})

    LOGGER.info(
        "Initializing MyHOME integration v%s (OWNd v%s)",
        INTEGRATION_VERSION,
        await _async_resolve_ownd_version(hass),
    )

    from .websocket import async_setup_websocket_api
    async_setup_websocket_api(hass)
    async_register_announce_audio_view(hass)
    await _async_register_frontend(hass)
    await async_setup_services(hass)

    if DOMAIN in config:
        # config_entry_only_config_schema already raised the repair issue; returning
        # False here would keep every config entry from loading.
        LOGGER.warning("configuration.yaml is not supported for this component; the key is ignored.")

    return True


async def async_setup_entry(hass: HomeAssistant, entry: MyHOMEConfigEntry) -> bool:
    """Set up a MyHOME gateway from a config entry."""
    # Setup can span the transition from starting to running.
    setup_while_running = hass.state is CoreState.running
    # Yield once so an eager reload task spawned by ConfigSubentryFlow.async_step_user
    # (before ConfigSubentryFlowManager.async_finish_flow commits async_add_subentry)
    # observes the newly added subentry in entry.subentries.
    await asyncio.sleep(0)
    LOGGER.info(
        "Setting up MyHOME gateway '%s' (v%s, OWNd v%s)",
        entry.title,
        INTEGRATION_VERSION,
        await _async_resolve_ownd_version(hass),
    )
    if hass.data[DOMAIN].get("_lovelace_unregistered"):
        await _async_register_frontend(hass)

    # Per-platform device configurations and entity objects; myhome.yaml and bus
    # discovery fill them, the platforms read them through entry.runtime_data.
    # A mapping pre-seeded under the deprecated hass.data[DOMAIN][mac] alias (see
    # below) is reused so its containers stay the live ones; dropped in 2.1.
    _seeded = hass.data[DOMAIN].get(entry.data[CONF_MAC])
    _seeded = _seeded if isinstance(_seeded, dict) else {}
    configured_platforms: dict[str, dict[str, dict[str, Any]]] = _seeded.setdefault(CONF_PLATFORMS, {})
    configured_entities: dict[str, dict[str, Any]] = _seeded.setdefault(CONF_ENTITIES, {})
    configured_expose: list[dict[str, Any]] = list(_seeded.get(CONF_EXPOSE) or [])
    for _platform in PLATFORMS:
        configured_platforms.setdefault(_platform, {})
        configured_entities.setdefault(_platform, {})

    # Load legacy myhome.yaml if present for seamless backward-compatibility
    await load_legacy_myhome_yaml(
        hass, entry, configured_platforms, configured_expose=configured_expose
    )
    load_thermo_switch_subentries(entry, configured_platforms)
    load_motion_sensor_subentries(entry, configured_platforms)

    _generate_events = (
        entry.options.get(CONF_GENERATE_EVENTS, False)
    )
    _broadcast_resync = entry.options.get(CONF_BROADCAST_RESYNC, True)
    _reapply_actuator_locks = entry.options.get(CONF_REAPPLY_ACTUATOR_LOCKS, False)

    # Migrations for config entry, entity registry, and device registry
    migrate_entry_and_registries(hass, entry, configured_platforms)

    gateway = MyHOMEGatewayHandler(
        hass=hass,
        config_entry=entry,
        generate_events=_generate_events,
        broadcast_resync=_broadcast_resync,
        reapply_actuator_locks=_reapply_actuator_locks,
    )
    gateway._setup_while_running = setup_while_running
    # Clear any stale F460 unsupported-gateway repair before gateway.test() so
    # switching to a supported model or loopback does not leave an ERROR repair
    # stuck if the replacement unit initially fails auth or is unreachable.
    gateway.sync_remote_blocked_gateway_issue(allow_create=False)
    runtime = MyHOMERuntimeData(
        gateway=gateway,
        platforms=configured_platforms,
        entities=configured_entities,
        expose=configured_expose,
    )
    if getattr(gateway, "is_serial_transport", False) is not True:
        runtime.expose_manager = ExposeManager(hass, entry, gateway, configured_expose)

    try:
        try:
            tests_results = await gateway.test()
        except (asyncio.TimeoutError, ConnectionError, OSError) as e:
            LOGGER.warning("Gateway connection test failed: %s", e)
            tests_results = None

        raw_serial = entry.data.get(CONF_SERIAL_PORT)
        endpoint_label = (
            redact_serial_port_for_log(raw_serial)
            if isinstance(raw_serial, str) and raw_serial
            else None
        ) or entry.data.get(CONF_HOST, "unknown")
        if tests_results is None:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="gateway_unreachable",
                translation_placeholders={"endpoint": str(endpoint_label)},
            )

        if not tests_results.get("Success", False):
            reason = str(tests_results.get("Message") or "unknown")
            if reason in ("password_error", "password_required"):
                # Home Assistant starts the reauth flow and shows the entry as
                # "Reauthentication required" instead of "Failed to set up".
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key="gateway_auth_failed",
                    translation_placeholders={"reason": reason},
                )
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="gateway_connection_test_failed",
                translation_placeholders={
                    "endpoint": str(endpoint_label),
                    "reason": reason,
                },
            )

        zigbee_inv = getattr(gateway, "zigbee_inventory", None)
        if (
            getattr(gateway, "is_zigbee_address_family", False) is True
            and zigbee_inv is not None
        ):
            await zigbee_inv.async_load()
            zigbee_inv.seed_configured_platforms(configured_platforms)

        _command_worker_count = (
            int(entry.options[CONF_WORKER_COUNT])
            if CONF_WORKER_COUNT in entry.options
            else 1
        )
        _session_limit = command_session_limit(gateway.model)
        if _session_limit is not None and _command_worker_count > _session_limit:
            LOGGER.warning(
                "%s The %s accepts at most %d command session(s) but %d were configured; "
                "the option is lowered to %d",
                gateway.log_id,
                gateway.model,
                _session_limit,
                _command_worker_count,
                _session_limit,
            )
            _command_worker_count = _session_limit
            # Stored, so diagnostics show what runs and the options form does not
            # resubmit a count it would reject. The update listener is not yet
            # registered, so this does not trigger it.
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_WORKER_COUNT: _session_limit}
            )

        device_registry = dr.async_get(hass)

        _mfg = gateway.manufacturer or "BTicino"
        _fw = gateway.firmware

        conn_type = (
            dr.CONNECTION_ZIGBEE
            if getattr(gateway, "is_zigbee_address_family", False) is True
            else dr.CONNECTION_NETWORK_MAC
        )
        gateway_device_entry = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            connections={(conn_type, entry.data[CONF_MAC])},
            identifiers={(DOMAIN, gateway.unique_id)},
            manufacturer=str(_mfg),
            name=gateway.name,
            model=gateway.model,
            sw_version=_fw,
            serial_number=gateway.mac or None,
            configuration_url=panel_gateway_url(entry.entry_id),
        )

        gateway.device_registry_id = gateway_device_entry.id
        gateway.sync_remote_blocked_gateway_issue()

        # entry.runtime_data is the only source of truth for the platforms. The
        # hass.data[DOMAIN][mac] mapping is a deprecated alias sharing the same dict
        # objects, kept for one release for out-of-tree readers; removed in 2.1.
        entry.runtime_data = runtime
        hass.data[DOMAIN][entry.data[CONF_MAC]] = {
            CONF_ENTITY: gateway,
            CONF_PLATFORMS: runtime.platforms,
            CONF_ENTITIES: runtime.entities,
            "bus_monitor": runtime.bus_monitor,
        }
        async_check_primary_links(hass)
        if (recorder := trace_recorder_of(gateway)) is not None:
            await recorder.async_resume_if_needed()

        # Start consumers before the platforms enqueue their initial status
        # requests.  With a bounded command queue, forwarding a large plant before
        # a sending worker exists can otherwise block setup indefinitely.
        gateway.listening_worker = entry.async_create_background_task(
            hass, gateway.listening_loop(), name=f"myhome_{entry.entry_id}_listen"
        )
        for i in range(_command_worker_count):
            gateway.sending_workers.append(
                entry.async_create_background_task(
                    hass, gateway.sending_loop(i), name=f"myhome_{entry.entry_id}_send_{i}"
                )
            )

        if runtime.expose_manager is not None:
            await runtime.expose_manager.async_start()

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

        # Prune companions when any MyHOME entity (enabled or disabled) is manually deleted
        install_removed_entity_companion_pruner(hass, entry)

        # Reload the gateway when a subentry (expose / thermo_switch / motion_sensor) is deleted in the UI.
        # HA's config_subentry_delete dispatches SIGNAL_CONFIG_ENTRY_CHANGED without reloading,
        # while OptionsFlowWithReload forbids entry.add_update_listener() (HA 2026.12).
        known_subentry_ids: set[str] = set(getattr(entry, "subentries", None) or ())
        known_motion_subentries: dict[str, tuple[str, str | None]] = (
            motion_sensor_subentry_addresses(entry)
        )

        @callback
        def _on_config_entry_changed(
            change_type: ConfigEntryChange, changed_entry: MyHOMEConfigEntry
        ) -> None:
            if (
                change_type is not ConfigEntryChange.UPDATED
                or changed_entry.entry_id != entry.entry_id
            ):
                return
            current_ids = set(getattr(changed_entry, "subentries", None) or ())
            removed_ids = known_subentry_ids - current_ids
            known_subentry_ids.clear()
            known_subentry_ids.update(current_ids)
            for removed_id in removed_ids:
                if (old_addr := known_motion_subentries.pop(removed_id, None)) is not None:
                    prune_motion_sensor_subentry_entity(
                        hass,
                        changed_entry,
                        old_addr[0],
                        old_addr[1],
                        subentry_id=removed_id,
                    )
            known_motion_subentries.clear()
            known_motion_subentries.update(
                motion_sensor_subentry_addresses(changed_entry)
            )
            if removed_ids and changed_entry.state is ConfigEntryState.LOADED:
                hass.config_entries.async_schedule_reload(entry.entry_id)

        entry.async_on_unload(
            async_dispatcher_connect(
                hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_config_entry_changed
            )
        )

        # Every platform is now subscribed to gateway messages, so discovery replies
        # can no longer be lost.  Queued from a task because the bounded command
        # queue may still be full of the platforms' own status requests.
        entry.async_create_background_task(
            hass, gateway.initial_discovery(), name=f"myhome_{entry.entry_id}_discovery"
        )

        # Prune orphaned devices with 0 entities from the device registry
        prune_stale_devices(hass, entry, gateway_device_entry, gateway)

        # If a re-enabled/newly loaded secondary now gives a refusing primary (F455/F450)
        # outbound WHO=14 capability, reload the primary once so Lock/Unlock buttons appear.
        if gateway.is_secondary:
            pri_gw = gateway._get_primary_gateway()
            pri_entry = getattr(pri_gw, "config_entry", None) if pri_gw is not None else None
            if (
                pri_gw is not None
                and pri_entry is not None
                and getattr(pri_entry, "state", None) is ConfigEntryState.LOADED
                and getattr(pri_gw, "_who14_buttons_enabled", None) is False
                and pri_gw.supports_who14_commands
            ):
                hass.config_entries.async_schedule_reload(pri_entry.entry_id)

        return True
    except BaseException:
        await _async_cleanup_failed_setup(hass, entry, gateway, runtime)
        raise

async def _async_cleanup_failed_setup(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    gateway: MyHOMEGatewayHandler,
    runtime: MyHOMERuntimeData,
) -> None:
    """Release listeners, background tasks, and serial ports when setup aborts."""
    listener = getattr(gateway, "listening_worker", None)
    if isinstance(listener, asyncio.Task) and not listener.done():
        listener.cancel()
    for worker in list(getattr(gateway, "sending_workers", ()) or ()):
        if isinstance(worker, asyncio.Task) and not worker.done():
            worker.cancel()
    if runtime.expose_manager is not None:
        stop_fn = getattr(runtime.expose_manager, "async_stop", None)
        if callable(stop_fn):
            stop_res = stop_fn()
            if inspect.isawaitable(stop_res):
                with contextlib.suppress(BaseException):
                    await stop_res
    close_fn = getattr(gateway, "close_listener", None)
    if callable(close_fn):
        close_res = close_fn()
        if inspect.isawaitable(close_res):
            with contextlib.suppress(BaseException):
                await close_res
    setattr(entry, "runtime_data", None)
    domain_data = hass.data.get(DOMAIN)
    mac = entry.data.get(CONF_MAC)
    if isinstance(domain_data, dict) and isinstance((stale := domain_data.get(mac)), dict):
        stale.pop(CONF_ENTITY, None)
        stale.pop(CONF_PLATFORMS, None)
        stale.pop(CONF_ENTITIES, None)
        stale.pop("bus_monitor", None)
        if not stale:
            domain_data.pop(mac, None)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: MyHOMEConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Let the user delete a device that is no longer on the bus (quality-scale stale-devices).

    Devices are discovered from bus traffic, so a device that is still wired in
    simply reappears on its next status frame; removing it is safe. Only the
    gateway itself is refused: it is the config entry.
    """
    runtime = entry.runtime_data if isinstance(getattr(entry, "runtime_data", None), MyHOMERuntimeData) else None
    gateway_ids = {getattr(runtime.gateway, "unique_id", None), getattr(runtime.gateway, "id", None)} if runtime else set()
    conn_type = (
        dr.CONNECTION_ZIGBEE
        if CONF_SERIAL_PORT in entry.data
        else dr.CONNECTION_NETWORK_MAC
    )
    if any(
        ident[0] == DOMAIN and ident[1] in gateway_ids
        for ident in device_entry.identifiers
    ) or (conn_type, str(entry.data.get(CONF_MAC, "")).lower()) in {
        (kind, str(value).lower()) for kind, value in device_entry.connections
    }:
        LOGGER.debug("Refusing to remove gateway device %s", device_entry.id)
        return False
    zigbee_inv = getattr(runtime.gateway, "zigbee_inventory", None) if runtime is not None else None
    if runtime is not None and zigbee_inv is not None:
        zb_prefix = f"{runtime.gateway.mac}-zigbee-"
        for ident_domain, ident_val in device_entry.identifiers:
            if ident_domain == DOMAIN and ident_val.startswith(zb_prefix):
                zb_addr = ident_val[len(zb_prefix) :]
                removed_keys = await zigbee_inv.async_forget_product(zb_addr)
                for plat_cfg in runtime.platforms.values():
                    for key in [
                        k
                        for k in plat_cfg
                        if k in removed_keys
                        or (
                            (parsed := parse_zigbee_where(k, address_family="zigbee"))
                            is not None
                            and parsed[0] == zb_addr
                        )
                    ]:
                        plat_cfg.pop(key, None)
    return True


def _schedule_affected_primary_reloads(
    hass: HomeAssistant,
    entry: MyHOMEConfigEntry,
    *,
    include_current_primary: bool = False,
) -> None:
    """Reload loaded shared-bus primary entries affected by a follower's reload/disable/removal."""
    domain_data = hass.data.get(DOMAIN)
    pending_map = (
        domain_data.get("_pending_primary_reloads")
        if isinstance(domain_data, dict)
        else None
    )
    target_ids: list[str] = list(
        pending_map.pop(entry.entry_id, ()) if isinstance(pending_map, dict) else ()
    )
    if include_current_primary:
        pri_mac = entry_primary_mac(entry)
        if pri_mac:
            pri_entry = entry_for_mac(hass, pri_mac)
            if pri_entry is not None and pri_entry.entry_id != entry.entry_id:
                target_ids.append(pri_entry.entry_id)
    for pri_id in dict.fromkeys(target_ids):
        pri_entry = hass.config_entries.async_get_entry(pri_id)
        if pri_entry is not None and pri_entry.state is ConfigEntryState.LOADED:
            hass.config_entries.async_schedule_reload(pri_id)


async def async_remove_entry(hass: HomeAssistant, entry: MyHOMEConfigEntry) -> None:
    """Drop what a removed gateway leaves behind: its store, its repair issues, and
    flag the secondary/standby gateways it was the primary of (#453)."""
    await decoder_pool_store(hass, entry.entry_id).async_remove()
    raw_mac = entry.data.get(CONF_MAC)
    await async_cleanup_entry_trace_state(
        hass, entry.entry_id, mac=raw_mac if isinstance(raw_mac, str) else None
    )
    if CONF_SERIAL_PORT in entry.data and entry.data.get(CONF_MAC):
        await zigbee_inventory_store(hass, str(entry.data[CONF_MAC])).async_remove()
    issue_registry = ir.async_get(hass)
    for domain, issue_id in list(issue_registry.issues):
        if domain == DOMAIN and (issue_id.endswith(f"_{entry.entry_id}") or f"_{entry.entry_id}_" in issue_id):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    async_check_primary_links(hass, removed=entry.entry_id)
    _schedule_affected_primary_reloads(hass, entry, include_current_primary=True)
    if not [e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id]:
        domain_data = hass.data.setdefault(DOMAIN, {})
        domain_data["_lovelace_unregistered"] = True
        domain_data.pop("_lovelace_listener_registered", None)
        await _async_unregister_lovelace_resource(hass)

    async_remove_panel_if_last_entry(hass, entry)
    await remove_entry(hass, entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: MyHOMEConfigEntry) -> bool:
    """Unload a config entry."""
    LOGGER.info("Unloading MyHome entry.")

    runtime = getattr(entry, "runtime_data", None)
    if isinstance(runtime, MyHOMERuntimeData):
        if runtime.announcement_coordinator is not None:
            await runtime.announcement_coordinator.async_stop()
        if runtime.expose_manager is not None:
            await runtime.expose_manager.async_stop()
        if runtime.decoder_pool:
            # A reload leaves the amplifiers playing: keep the groups for the next setup.
            await runtime.decoder_pool.async_save()

    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    await unload_entry(hass, entry.entry_id)

    domain_data = hass.data.get(DOMAIN, {})
    domain_data.pop(entry.data.get(CONF_MAC), None)
    setattr(entry, "runtime_data", None)
    if not any(
        e.entry_id != entry.entry_id and e.state is ConfigEntryState.LOADED
        for e in hass.config_entries.async_entries(DOMAIN)
    ):
        view = hass.data.get(DATA_ANNOUNCE_AUDIO_VIEW)
        if view is not None:
            view.clear()
        await async_close_announce_http_session(hass)

    include_primary = getattr(entry, "disabled_by", None) is not None
    if not isinstance(runtime, MyHOMERuntimeData):
        _schedule_affected_primary_reloads(
            hass, entry, include_current_primary=include_primary
        )
        return True

    gateway_handler = runtime.gateway
    # Device faults are re-raised by the next setup if still there (device_health.py). An
    # issue the owner ignored stays, so that a reload does not bring it back as a new one.
    health = getattr(gateway_handler, "device_health", None)
    if isinstance(health, DeviceHealth):
        health.clear_all(keep_ignored=True)

    closed = await gateway_handler.close_listener()
    _schedule_affected_primary_reloads(
        hass, entry, include_current_primary=include_primary
    )
    return closed
