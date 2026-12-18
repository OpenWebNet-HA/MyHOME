"""MyHOME administration panel backed by Home Assistant's native registries.

Native names and areas use Home Assistant registry APIs. The inventory is read
only; travel profiles use their own gateway-scoped backend store and API.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode

import voluptuous as vol
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http.server import StaticPathConfig
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.decorators import (
    async_response,
    require_admin,
    websocket_command,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_RESTORED,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PORT,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey

from .const import CONF_FIRMWARE, DOMAIN, INTEGRATION_VERSION, is_apl_address
from .cover_profiles import async_has_cover_profiles, cached_has_profiles, register_api
from .data import MyHOMEConfigEntry, get_runtime_data
from .typing_compat import as_any

PANEL_URL = "myhome"
PANEL_VERSION = "0.43.0"
PANEL_STATIC_URL = "/myhome_panel"
WS_INVENTORY = "myhome/panel/inventory"
_PANEL_DATA_KEY: HassKey[dict[str, Any]] = HassKey(f"{DOMAIN}_panel")
_PANEL_REGISTERED = "_panel_registered"
_STATIC_REGISTERED = "_panel_static_registered"
_WS_REGISTERED = "_panel_ws_registered"
_LOCK = "_panel_setup_lock"
_PREFERENCES = "_panel_preferences"
PANEL_STORAGE_KEY = "myhome_panel"
CONF_SHOW_SIDEBAR = "show_sidebar"
_ZIGBEE_COMPANION_SUFFIX_RE = re.compile(
    r"-(?:calibrate|min_position_delta|invert|disable|enable|motion|illuminance)$"
)


def panel_gateway_path(entry_id: str) -> str:
    """Return the relative MyHOME panel path for a gateway overview."""
    return f"/{PANEL_URL}?{urlencode({'entry_id': entry_id})}"


def panel_gateway_url(entry_id: str) -> str:
    """Return the homeassistant:// configuration_url for a gateway overview."""
    return f"homeassistant://{PANEL_URL}?{urlencode({'entry_id': entry_id})}"


def panel_calibration_url(entry_id: str) -> str:
    """Return the homeassistant:// configuration_url for a gateway's Calibration tab."""
    query = urlencode({"entry_id": entry_id, "tab": "calibration"})
    return f"homeassistant://{PANEL_URL}?{query}"


def panel_cover_calibration_path(entry_id: str, cover_entity_id: str) -> str:
    """Return the relative MyHOME panel path for one cover's Calibration view."""
    query = urlencode({"entry_id": entry_id, "tab": "calibration", "cover": cover_entity_id})
    return f"/{PANEL_URL}?{query}"


def panel_cover_calibration_url(entry_id: str, cover_entity_id: str) -> str:
    """Return the homeassistant:// configuration_url for one cover's Calibration view."""
    query = urlencode({"entry_id": entry_id, "tab": "calibration", "cover": cover_entity_id})
    return f"homeassistant://{PANEL_URL}?{query}"


class PanelPreferences:
    """One backend-owned presentation preference shared by every gateway."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.store = Store[dict[str, Any]](hass, 1, PANEL_STORAGE_KEY)
        self.lock = asyncio.Lock()
        self.loaded = False
        self.show_sidebar = True

    async def async_load(self) -> None:
        """Load once while holding the preferences lock."""
        if not self.loaded:
            saved = await self.store.async_load()
            if isinstance(saved, dict) and isinstance(saved.get(CONF_SHOW_SIDEBAR), bool):
                self.show_sidebar = saved[CONF_SHOW_SIDEBAR]
            self.loaded = True


def _preferences(hass: HomeAssistant) -> PanelPreferences:
    data = hass.data.setdefault(_PANEL_DATA_KEY, {})
    if _PREFERENCES not in data:
        data[_PREFERENCES] = PanelPreferences(hass)
    return cast(PanelPreferences, data[_PREFERENCES])


async def async_get_panel_sidebar(hass: HomeAssistant) -> bool:
    """Read the shared sidebar preference, including before gateway setup."""
    preferences = _preferences(hass)
    async with preferences.lock:
        await preferences.async_load()
        return preferences.show_sidebar


async def async_set_panel_sidebar(hass: HomeAssistant, visible: bool) -> None:
    """Persist the preference before updating the registered panel in place."""
    if not isinstance(visible, bool):
        raise vol.Invalid("show_sidebar must be a boolean")
    preferences = _preferences(hass)
    async with preferences.lock:
        await preferences.async_load()
        await preferences.store.async_save({CONF_SHOW_SIDEBAR: visible})
        preferences.show_sidebar = visible
        panel = hass.data.get(frontend.DATA_PANELS, {}).get(PANEL_URL)
        if panel is not None:
            frontend.async_register_built_in_panel(
                hass,
                component_name="custom",
                frontend_url_path=PANEL_URL,
                sidebar_title="MyHOME" if visible else None,
                sidebar_icon="mdi:home-automation",
                config=panel.config,
                require_admin=True,
                update=True,
            )


def _normalize_mac(value: str) -> str:
    """Normalize MAC-like identifiers by stripping separators and lowercasing."""
    return re.sub(r"[:.\-]", "", value).lower()


def _is_gateway_device(
    device: dr.DeviceEntry, mac: str | None, runtime_device_id: str | None
) -> bool:
    """Identify a gateway hub device even when its config entry is offline."""
    if runtime_device_id is not None and device.id == runtime_device_id:
        return True
    normalized_mac = _normalize_mac(str(mac)) if mac else ""
    if not normalized_mac:
        return False
    if any(
        domain == DOMAIN and _normalize_mac(str(identifier)) == normalized_mac
        for domain, identifier in device.identifiers
    ):
        return True
    return any(
        kind in {dr.CONNECTION_NETWORK_MAC, dr.CONNECTION_ZIGBEE}
        and _normalize_mac(str(value)) == normalized_mac
        for kind, value in device.connections
    )


def _mac_pattern(mac: str | None) -> tuple[str, str] | None:
    """Return normalized hex digits and exact-length octet regex for 6-octet MAC or 8-octet EUI-64."""
    if not mac:
        return None
    normalized = _normalize_mac(mac)
    if len(normalized) == 12:
        extra = 5
    elif len(normalized) == 16:
        extra = 7
    else:
        return None
    return normalized, rf"[0-9a-f]{{2}}(?:[:.\-]?[0-9a-f]{{2}}){{{extra}}}"


def _device_metadata(
    identifiers: set[tuple[str, str]], mac: str | None
) -> tuple[str | None, dict[str, str | None] | None]:
    """Read WHO/address from canonical MAC-WHO-device identifiers.

    Sensor entity unique IDs may omit WHO entirely, so their device registry
    identifier is the source for both device and entity grouping. Ambiguous or
    legacy identifiers remain unclassified rather than treating WHERE as WHO.
    """
    mac_info = _mac_pattern(mac)
    if mac_info is None:
        return None, None
    normalized_mac, mac_re = mac_info
    identities = set()
    for domain, identifier in identifiers:
        if domain != DOMAIN:
            continue
        # Consume exact MAC/EUI-64 octets before WHO; device IDs can contain hyphens.
        match = re.fullmatch(
            rf"({mac_re})-(\d+)-(.+)",
            str(identifier),
            re.IGNORECASE,
        )
        if match and _normalize_mac(match[1]) == normalized_mac:
            identities.add((str(int(match[2])), match[3]))
    whos = {who for who, _ in identities}
    if len(whos) != 1:
        return None, None
    who = next(iter(whos))
    # YAML keys can repeat WHO inside device_id (e.g. MAC-1-1-0015).
    addresses = {device_id.removeprefix(f"{who}-") for _, device_id in identities}
    address = _address_details(who, next(iter(addresses))) if len(addresses) == 1 else None
    return who, address


def _zigbee_node_address(
    identifiers: set[tuple[str, str]], mac: str | None
) -> str | None:
    """Return the numeric ZigBee node ID from ``{mac}-zigbee-{addr}`` identifiers."""
    mac_info = _mac_pattern(mac)
    if mac_info is None:
        return None
    normalized_mac, mac_re = mac_info
    addrs = set()
    for domain, identifier in identifiers:
        if domain != DOMAIN:
            continue
        match = re.fullmatch(
            rf"({mac_re})-zigbee-([0-9]+)",
            str(identifier),
            re.IGNORECASE,
        )
        if match and re.sub(r"[:.\-]", "", match[1]).lower() == normalized_mac:
            addrs.add(match[2])
    return next(iter(addrs)) if len(addrs) == 1 else None


def _zigbee_entity_metadata(
    unique_id: str | None, mac: str | None, zb_addr: str
) -> tuple[str | None, dict[str, str | None] | None]:
    """Derive per-unit WHO and ZigBee WHERE from an entity's ``unique_id``."""
    fallback = (None, _address_details(None, zb_addr, zigbee=True))
    mac_info = _mac_pattern(mac)
    if mac_info is None or not unique_id:
        return fallback
    normalized_mac, mac_re = mac_info
    uid = str(unique_id)
    match = re.fullmatch(rf"({mac_re})-(\d+)-(.+)", uid, re.IGNORECASE)
    if match and re.sub(r"[:.\-]", "", match[1]).lower() == normalized_mac:
        who = str(int(match[2]))
        raw = _ZIGBEE_COMPANION_SUFFIX_RE.sub("", match[3]).removeprefix(f"{who}-")
        return who, _address_details(who, raw, zigbee=True) or fallback[1]
    sensor_match = re.fullmatch(
        rf"({mac_re})-(\d+#9)-(?:motion|illuminance)", uid, re.IGNORECASE
    )
    if sensor_match and re.sub(r"[:.\-]", "", sensor_match[1]).lower() == normalized_mac:
        return "1", _address_details("1", sensor_match[2], zigbee=True)
    return fallback


def _address_details(
    who: str | None, raw: str, *, zigbee: bool = False
) -> dict[str, str | None] | None:
    """Expose recorded addresses without confusing zones/objects with A/PL."""
    if who == "16":
        raw = raw.removesuffix("#16")  # Media player registry discriminator, not WHERE.
    if not re.fullmatch(r"#?[0-9]+(?:#[0-9]+)*", raw):
        return None
    address: dict[str, str | None] = {"raw": raw, "a": None, "pl": None, "interface": None}
    if zigbee or (raw.endswith("#9") and "#4#" not in raw):
        return address
    base = raw
    routed = re.fullmatch(r"(.+)#4#([0-9]{1,2})", raw)
    if routed and int(routed[2]) <= 15:
        base, address["interface"] = routed[1], routed[2]
    # #3 explicitly addresses the private riser. Keep it in the raw address.
    if not routed:
        base = base.removesuffix("#3")
    # The integration also accepts 01..09 as A=0, PL=1..9. Display those
    # recorded addresses without relaxing discovery/command validation.
    display_apl = is_apl_address(base) or re.fullmatch(r"0[1-9]", base) is not None
    if who in {"1", "2", "14", "15", "1001"} and display_apl:
        half = len(base) // 2
        address["a"], address["pl"] = base[:half], base[half:]
    return address


def _asset_version() -> str:
    """Hash the complete panel bundle off the event loop."""
    digest = hashlib.sha256()
    for path in sorted((Path(__file__).parent / "frontend" / "panel").iterdir()):
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


@callback
def async_panel_inventory(
    hass: HomeAssistant,
    *,
    cover_profile_flags: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Return an allowlisted inventory, including offline and disabled entries."""
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    gateways = []
    device_payloads: dict[str, Any] = {}
    entity_payloads = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = get_runtime_data(entry)
        gateway = runtime.gateway if runtime else None
        loaded = entry.state is ConfigEntryState.LOADED and entry.disabled_by is None
        mac = entry.data.get(CONF_MAC)
        gateway_mac = mac or entry.unique_id
        runtime_device_id: str | None = (
            getattr(gateway, "device_registry_id", None) if loaded else None
        )
        matched_gateway_device_id: str | None = None
        entry_device_metadata: dict[
            str, tuple[str | None, dict[str, str | None] | None, bool]
        ] = {}
        entry_zigbee_nodes: dict[str, str] = {}
        zigbee_entity_whos: dict[str, set[str]] = {}
        zigbee_entity_addrs: dict[str, dict[str, dict[str, str | None]]] = {}
        for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
            who, address = _device_metadata(device.identifiers, mac)
            zb_addr = _zigbee_node_address(device.identifiers, mac) if who is None else None
            if zb_addr is not None:
                entry_zigbee_nodes[device.id] = zb_addr
                zigbee_entity_whos[device.id] = set()
                zigbee_entity_addrs[device.id] = {}
                address = _address_details(None, zb_addr, zigbee=True)
            is_gateway = (
                who is None
                and zb_addr is None
                and _is_gateway_device(device, gateway_mac, runtime_device_id)
            )
            if is_gateway and matched_gateway_device_id is None:
                matched_gateway_device_id = device.id
            entry_device_metadata[device.id] = (who, address, is_gateway)
            if device.id in device_payloads:
                device_payloads[device.id]["entry_ids"].append(entry.entry_id)
                if device_payloads[device.id]["who"] != who:
                    device_payloads[device.id]["who"] = None
                if device_payloads[device.id]["address"] != address:
                    device_payloads[device.id]["address"] = None
                if (
                    is_gateway
                    and entry.entry_id not in device_payloads[device.id]["gateway_entry_ids"]
                ):
                    device_payloads[device.id]["gateway_entry_ids"].append(entry.entry_id)
                device_payloads[device.id]["is_gateway"] = bool(
                    device_payloads[device.id]["gateway_entry_ids"]
                )
                continue
            device_payloads[device.id] = {
                "id": device.id,
                "entry_ids": [entry.entry_id],
                "name": device.name,
                "name_by_user": device.name_by_user,
                "area_id": device.area_id,
                "manufacturer": device.manufacturer,
                "model": device.model,
                "disabled_by": device.disabled_by,
                "who": who,
                "address": address,
                "is_gateway": is_gateway,
                "gateway_entry_ids": [entry.entry_id] if is_gateway else [],
                "identifiers": sorted(
                    str(identifier) for domain, identifier in device.identifiers if domain == DOMAIN
                ),
            }
        has_cover_profiles = (
            cover_profile_flags[entry.entry_id]
            if cover_profile_flags is not None and entry.entry_id in cover_profile_flags
            else bool(cached_has_profiles(hass, entry.entry_id))
        )
        # Never serialize ConfigEntry.data/options or runtime objects wholesale:
        # they contain gateway credentials and configuration unrelated to the UI.
        gateways.append(
            {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "mac": mac,
                "host": entry.data.get(CONF_HOST),
                "port": entry.data.get(CONF_PORT),
                "serial_port": entry.data.get("serial_port"),
                "model": entry.data.get(CONF_NAME),
                "firmware": entry.data.get(CONF_FIRMWARE),
                "state": entry.state.value,
                "disabled_by": entry.disabled_by,
                "connected": loaded and bool(getattr(gateway, "is_connected", False)),
                "monitor_available": loaded and runtime is not None and runtime.bus_monitor is not None,
                "device_id": runtime_device_id or matched_gateway_device_id,
                "has_cover_profiles": has_cover_profiles,
            }
        )
        for entity in er.async_entries_for_config_entry(entities, entry.entry_id):
            if entity.platform != DOMAIN:
                continue
            device_id = entity.device_id or ""
            zb_addr = entry_zigbee_nodes.get(device_id)
            if zb_addr is not None:
                who, address = _zigbee_entity_metadata(entity.unique_id, mac, zb_addr)
                is_gateway = False
                if who is not None:
                    zigbee_entity_whos[device_id].add(who)
                if address is not None and address["raw"] is not None:
                    zigbee_entity_addrs[device_id][address["raw"]] = address
            else:
                who, address, is_gateway = entry_device_metadata.get(
                    device_id, (None, None, False)
                )
            state = hass.states.get(entity.entity_id)
            restored = (
                entity.disabled_by is None
                and state is not None
                and bool(state.attributes.get(ATTR_RESTORED))
            )
            available = (
                entity.disabled_by is None
                and state is not None
                and state.state != STATE_UNAVAILABLE
                and not restored
            )
            entity_payloads[entity.entity_id] = {
                "entity_id": entity.entity_id,
                "entry_id": entry.entry_id,
                "device_id": entity.device_id,
                "domain": entity.domain,
                "name": entity.name,
                "original_name": entity.original_name,
                "area_id": entity.area_id,
                "disabled_by": entity.disabled_by,
                "hidden_by": entity.hidden_by,
                "entity_category": entity.entity_category,
                "unique_id": entity.unique_id,
                "who": who,
                "address": address,
                "is_gateway": is_gateway,
                "restored": restored,
                "available": available,
            }
        for device_id, zb_addr in entry_zigbee_nodes.items():
            whos = zigbee_entity_whos[device_id]
            addrs = zigbee_entity_addrs[device_id]
            device_payloads[device_id]["who"] = next(iter(whos)) if len(whos) == 1 else None
            device_payloads[device_id]["address"] = (
                next(iter(addrs.values()))
                if len(addrs) == 1
                else _address_details(None, zb_addr, zigbee=True)
            )
    return {
        "version": INTEGRATION_VERSION,
        "panel_version": PANEL_VERSION,
        "gateways": gateways,
        "devices": list(device_payloads.values()),
        "entities": list(entity_payloads.values()),
        "areas": [
            {"id": area.id, "name": area.name} for area in ar.async_get(hass).async_list_areas()
        ],
    }


@websocket_command(as_any({vol.Required("type"): WS_INVENTORY}))
@require_admin
@async_response
async def ws_panel_inventory(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Read the native configuration without requiring a connected gateway."""
    cover_profile_flags = {
        entry.entry_id: await async_has_cover_profiles(hass, entry.entry_id)
        for entry in hass.config_entries.async_entries(DOMAIN)
    }
    connection.send_result(
        msg["id"],
        async_panel_inventory(hass, cover_profile_flags=cover_profile_flags),
    )


async def async_setup_panel(hass: HomeAssistant, bus_card_url: str) -> None:
    """Register once across multiple gateways, setup retries and reloads."""
    data = hass.data.setdefault(_PANEL_DATA_KEY, {})
    if not data.get(_WS_REGISTERED):
        websocket_api.async_register_command(hass, ws_panel_inventory)
        register_api(hass)
        data[_WS_REGISTERED] = True
    if "frontend" not in hass.config.components or not getattr(hass, "http", None):
        return
    async with data.setdefault(_LOCK, asyncio.Lock()):
        if data.get(_PANEL_REGISTERED):
            return
        build = await hass.async_add_executor_job(_asset_version)
        if not data.get(_STATIC_REGISTERED):
            path = str(Path(__file__).parent / "frontend" / "panel")
            if hasattr(hass.http, "async_register_static_paths"):
                await hass.http.async_register_static_paths(
                    [
                        StaticPathConfig(PANEL_STATIC_URL, path, cache_headers=False),
                    ]
                )
            else:  # Home Assistant 2024.4–2024.6
                getattr(hass.http, "register_static_path")(PANEL_STATIC_URL, path, cache_headers=False)
            data[_STATIC_REGISTERED] = True
        preferences = _preferences(hass)
        async with preferences.lock:
            await preferences.async_load()
            await panel_custom.async_register_panel(
                hass,
                frontend_url_path=PANEL_URL,
                webcomponent_name="myhome-panel",
                sidebar_title="MyHOME" if preferences.show_sidebar else None,
                sidebar_icon="mdi:home-automation",
                module_url=f"{PANEL_STATIC_URL}/myhome-panel.js?v={PANEL_VERSION}&build={build}",
                require_admin=True,
                config={"bus_card_url": bus_card_url, "panel_version": PANEL_VERSION},
            )
        data[_PANEL_REGISTERED] = True


@callback
def async_remove_panel_if_last_entry(hass: HomeAssistant, entry: MyHOMEConfigEntry) -> None:
    """Remove the sidebar only on deletion of the last gateway, not on unload."""
    if any(other.entry_id != entry.entry_id for other in hass.config_entries.async_entries(DOMAIN)):
        return
    data = hass.data.get(_PANEL_DATA_KEY, {})
    if data.pop(_PANEL_REGISTERED, False):
        frontend.async_remove_panel(hass, PANEL_URL)
