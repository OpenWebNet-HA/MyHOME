"""Panel inventory and lifecycle tests using Home Assistant's real registries."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.resolver import ThreadedResolver
from homeassistant.components import frontend
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_socket import socket_enabled  # noqa: F401  (pyproject disables the socket plugin)

from custom_components.myhome import async_remove_entry
from custom_components.myhome.const import CONF_ENTITY, DOMAIN
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.panel import (
    PANEL_URL,
    PANEL_VERSION,
    WS_INVENTORY,
    async_panel_inventory,
    async_setup_panel,
    ws_panel_inventory,
)
from custom_components.myhome.websocket import _get_gateway_and_monitor


@pytest.fixture
def installation(hass):
    """Two gateways plus an unrelated integration, including a trigger-only device."""
    entries = []
    for index in range(3):
        entry = MockConfigEntry(
            domain=DOMAIN if index < 2 else "other",
            title=f"Gateway {index}",
            data={
                "mac": f"00:03:50:00:00:0{index}",
                "host": f"192.0.2.{index + 1}",
                "port": 20000,
                "name": "F454",
                "password": "do-not-expose",
            },
            options={"password": "also-secret", "unrelated_option": 42},
            state=ConfigEntryState.LOADED if index == 0 else ConfigEntryState.SETUP_RETRY,
        )
        entry.add_to_hass(hass)
        entries.append(entry)
    area = ar.async_get(hass).async_create("Living room")
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    devices = []
    entities = []
    for index, entry in enumerate(entries):
        device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(entry.domain, f"{entry.data['mac']}-1-11")},
            name=f"Light {index}",
        )
        device = device_registry.async_update_device(device.id, area_id=area.id)
        entity = entity_registry.async_get_or_create(
            "light",
            entry.domain,
            f"{entry.data['mac']}-1-11",
            config_entry=entry,
            device_id=device.id,
            original_name=f"Light {index}",
            disabled_by=er.RegistryEntryDisabler.USER if index == 1 else None,
        )
        devices.append(device)
        entities.append(entity)
    cen = device_registry.async_get_or_create(
        config_entry_id=entries[0].entry_id,
        identifiers={(DOMAIN, "00:03:50:00:00:00-25-21")},
        name="CEN entrance",
    )
    # A shared native registry can contain metadata owned by other integrations.
    # Neither their identifiers nor their entities belong in the MyHOME inventory.
    device_registry.async_update_device(
        cen.id,
        new_identifiers={
            *cen.identifiers,
            ("other", "00:03:50:00:00:00-18-52"),
        },
    )
    entity_registry.async_get_or_create(
        "sensor", "other", "foreign-sensor", config_entry=entries[0], device_id=cen.id
    )
    hass.data[DOMAIN] = {
        entries[0].data["mac"]: {
            CONF_ENTITY: SimpleNamespace(is_connected=True, device_registry_id=devices[0].id),
            "bus_monitor": object(),
        },
        # A stale handler must not make a failed setup look connected.
        entries[1].data["mac"]: {
            CONF_ENTITY: SimpleNamespace(is_connected=True),
            "bus_monitor": object(),
        },
    }
    runtime = hass.data[DOMAIN][entries[0].data["mac"]]
    runtime[CONF_ENTITY].bus_monitor = runtime["bus_monitor"]
    entries[0].runtime_data = MyHOMERuntimeData(gateway=runtime[CONF_ENTITY])
    yield SimpleNamespace(entries=entries, devices=devices, entities=entities, area=area, cen=cen)
    # These entries describe runtime states but were not actually set up. Avoid
    # invoking integration unload against the deliberately minimal handlers.
    for entry in entries:
        entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)


async def test_inventory_includes_offline_disabled_and_trigger_only_devices(hass, installation):
    payload = async_panel_inventory(hass)
    assert payload["panel_version"] == PANEL_VERSION
    assert payload["panel_version"] != payload["version"]
    assert len(payload["gateways"]) == 2
    assert payload["gateways"][0]["connected"] is True
    assert payload["gateways"][1]["connected"] is False
    assert payload["gateways"][1]["monitor_available"] is False
    assert {device["id"] for device in payload["devices"]} == {
        installation.devices[0].id,
        installation.devices[1].id,
        installation.cen.id,
    }
    assert {entity["entity_id"] for entity in payload["entities"]} == {
        installation.entities[0].entity_id,
        installation.entities[1].entity_id,
    }
    assert any(entity["disabled_by"] == "user" for entity in payload["entities"])
    assert {entity["who"] for entity in payload["entities"]} == {"1"}
    assert (
        next(device for device in payload["devices"] if device["id"] == installation.cen.id)["who"]
        == "25"
    )
    serialized = json.dumps(payload)
    for secret in ("do-not-expose", "also-secret", "password", "unrelated_option"):
        assert secret not in serialized


async def test_who_uses_device_identifiers_for_legacy_sensor_ids(hass, installation):
    """Temperature and energy sensors share an HA type but have distinct WHOs."""
    entry = installation.entries[1]  # An offline gateway must still be classified.
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    expected = {}
    for index, (who, identifier, unique_id) in enumerate(
        [
            ("4", "000350000001-4-101", "00:03:50:00:00:01-18-temperature"),
            ("18", "00-03-50-00-00-01-18-18-52", "00:03:50:00:00:01-12-power"),
            ("0", "00:03:50:00:00:01-0-1", "scenario-status"),
            (None, "00:03:50:00:00:01-11", "00:03:50:00:00:01-11-energy"),
        ]
    ):
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, identifier)},
            name=f"Meter {index}",
        )
        entity = entities.async_get_or_create(
            "sensor",
            DOMAIN,
            unique_id,
            config_entry=entry,
            device_id=device.id,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        expected[entity.entity_id] = who
    orphan = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        "00:03:50:00:00:01-18-temperature-orphan",
        config_entry=entry,
    )
    expected[orphan.entity_id] = None
    actual = {
        entity["entity_id"]: entity["who"] for entity in async_panel_inventory(hass)["entities"]
    }
    assert {entity_id: actual[entity_id] for entity_id in expected} == expected


async def test_inventory_keeps_devices_without_a_gateway_mac_unclassified(hass, installation):
    entry = installation.entries[1]
    data = dict(entry.data)
    del data["mac"]
    hass.config_entries.async_update_entry(entry, data=data)

    payload = async_panel_inventory(hass)
    gateway = next(item for item in payload["gateways"] if item["entry_id"] == entry.entry_id)
    device = next(item for item in payload["devices"] if item["id"] == installation.devices[1].id)
    entity = next(
        item for item in payload["entities"]
        if item["entity_id"] == installation.entities[1].entity_id
    )
    assert gateway["mac"] is None
    assert gateway["connected"] is False
    for item in (device, entity):
        assert item["who"] is None
        assert item["address"] is None


async def test_inventory_reflects_native_registry_changes_without_a_second_store(
    hass, installation
):
    entry = installation.entries[0]
    old_data, old_options = dict(entry.data), dict(entry.options)
    er.async_get(hass).async_update_entity(installation.entities[0].entity_id, name="Reading light")
    dr.async_get(hass).async_update_device(
        installation.devices[0].id, name_by_user="Sofa", area_id=None
    )
    payload = async_panel_inventory(hass)
    assert (
        next(
            e for e in payload["entities"] if e["entity_id"] == installation.entities[0].entity_id
        )["name"]
        == "Reading light"
    )
    device = next(d for d in payload["devices"] if d["id"] == installation.devices[0].id)
    assert device["name_by_user"] == "Sofa"
    assert device["area_id"] is None
    assert dict(entry.data) == old_data
    assert dict(entry.options) == old_options


async def test_inventory_addresses_preserve_apl_and_routes_on_offline_devices(hass, installation):
    entry = installation.entries[1]
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    expected = {}
    cases = [
        *[("1", f"0{pl}", f"0{pl}", "0", str(pl), None) for pl in range(1, 10)],
        ("2", "2-02#4#02", "02#4#02", "0", "2", "02"),
        ("14", "03", "03", "0", "3", None),
        ("15", "04#3", "04#3", "0", "4", None),
        ("1001", "05", "05", "0", "5", None),
        ("1", "15", "15", "1", "5", None),
        ("1", "0001", "0001", "00", "01", None),
        ("1", "0015", "0015", "00", "15", None),
        ("1", "1-0115#4#02", "0115#4#02", "01", "15", "02"),
        ("2", "1015#4#00", "1015#4#00", "10", "15", "00"),
        ("15", "21#3", "21#3", "2", "1", None),
        ("1", "#12#4#02", "#12#4#02", None, None, "02"),
        ("1", "0", "0", None, None, None),
        ("1", "00", "00", None, None, None),
        ("1", "#03", "#03", None, None, None),
        ("1", "100", "100", None, None, None),
        ("4", "4-101", "101", None, None, None),
        ("4", "01", "01", None, None, None),
        ("18", "18-52", "52", None, None, None),
        ("18", "02", "02", None, None, None),
        ("25", "21", "21", None, None, None),
        ("25", "03", "03", None, None, None),
        ("16", "31#16", "31", None, None, None),
        ("1", "0116", "0116", None, None, None),
        ("1", "0015#4#99", "0015#4#99", None, None, None),
        ("1", "custom-15", None, None, None, None),
    ]
    for index, (who, device_id, raw, a, pl, interface) in enumerate(cases):
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{entry.data['mac']}-{who}-{device_id}")},
        )
        address = {"raw": raw, "a": a, "pl": pl, "interface": interface} if raw else None
        expected[device.id] = address
        # Both legacy sensor IDs and auxiliary buttons inherit their device address.
        for domain, suffix in [("sensor", "illuminance"), ("button", "disable")]:
            entity = entities.async_get_or_create(
                domain,
                DOMAIN,
                f"legacy-{index}-{suffix}",
                config_entry=entry,
                device_id=device.id,
                disabled_by=er.RegistryEntryDisabler.USER,
            )
            expected[entity.entity_id] = address
    payload = async_panel_inventory(hass)
    actual = {device["id"]: device["address"] for device in payload["devices"]}
    actual.update({entity["entity_id"]: entity["address"] for entity in payload["entities"]})
    assert {key: actual[key] for key in expected} == expected


@pytest.mark.parametrize("second_who", ["1", "2"])
async def test_inventory_does_not_guess_ambiguous_or_cross_gateway_addresses(
    hass, installation, second_who
):
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    first, second = installation.entries[:2]
    identifiers = {
        (DOMAIN, f"{first.data['mac']}-1-0015"),
        (DOMAIN, f"{second.data['mac']}-{second_who}-15#4#02"),
    }
    registered = [
        devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers=identifiers)
        for entry in [first, second]
    ]
    linked = [
        entities.async_get_or_create(
            "light", DOMAIN, f"shared-{index}", config_entry=entry, device_id=device.id
        )
        for index, (entry, device) in enumerate(zip([first, second], registered, strict=True))
    ]
    ambiguous = devices.async_get_or_create(
        config_entry_id=first.entry_id,
        identifiers={(DOMAIN, f"{first.data['mac']}-1-21"), (DOMAIN, f"{first.data['mac']}-1-22")},
    )
    orphan = entities.async_get_or_create("sensor", DOMAIN, "0015-illuminance", config_entry=first)
    payload = async_panel_inventory(hass)
    whos = {entity["entity_id"]: entity["who"] for entity in payload["entities"]}
    assert whos[linked[0].entity_id] == "1"
    assert whos[linked[1].entity_id] == second_who
    addresses = {entity["entity_id"]: entity["address"] for entity in payload["entities"]}
    assert addresses[linked[0].entity_id] == {
        "raw": "0015",
        "a": "00",
        "pl": "15",
        "interface": None,
    }
    assert addresses[linked[1].entity_id] == {
        "raw": "15#4#02",
        "a": "1",
        "pl": "5",
        "interface": "02",
    }
    assert addresses[orphan.entity_id] is None
    by_id = {device["id"]: device for device in payload["devices"]}
    assert by_id[ambiguous.id]["who"] == "1"
    assert by_id[ambiguous.id]["address"] is None
    # Older HA versions share a device; newer versions scope it to a config entry.
    if registered[0].id == registered[1].id:
        assert by_id[registered[0].id]["address"] is None
        assert by_id[registered[0].id]["who"] == ("1" if second_who == "1" else None)
    else:
        for device, entity in zip(registered, linked, strict=True):
            assert by_id[device.id]["address"] == addresses[entity.entity_id]
            assert by_id[device.id]["who"] == whos[entity.entity_id]


@pytest.mark.parametrize("user", [None, SimpleNamespace(is_admin=False)])
async def test_inventory_rejects_non_admins(hass, user):
    connection = MagicMock(user=user)
    with pytest.raises(Unauthorized):
        ws_panel_inventory(hass, connection, {"id": 1, "type": WS_INVENTORY})
    connection.send_result.assert_not_called()


async def test_inventory_websocket_round_trip(hass, hass_ws_client, installation):
    await async_setup_panel(hass, "/myhome_static/myhome-bus-card.js?v=test")
    # The real HTTP/WebSocket client only connects to loopback. Avoid starting
    # pycares' persistent DNS shutdown thread, which older HA test fixtures flag
    # as a leak. Keep the normal thread/task cleanup assertions enabled.
    with patch("aiohttp.connector.DefaultResolver", ThreadedResolver):
        client = await hass_ws_client(hass)
        try:
            await client.send_json({"id": 1, "type": WS_INVENTORY})
            response = await client.receive_json()
            assert response["success"] is True
            assert len(response["result"]["gateways"]) == 2
        finally:
            await client.close()


async def test_registration_concurrent_and_repeated_setup(hass):
    hass.config.components.add("frontend")
    hass.http = SimpleNamespace(async_register_static_paths=AsyncMock())
    await asyncio.gather(*(async_setup_panel(hass, "/card.js?v=1") for _ in range(3)))
    hass.http.async_register_static_paths.assert_awaited_once()
    panel = hass.data[frontend.DATA_PANELS][PANEL_URL]
    assert panel.require_admin is True
    assert panel.config["bus_card_url"] == "/card.js?v=1"
    assert panel.config["panel_version"] == PANEL_VERSION
    url = urlsplit(panel.config["_panel_custom"]["module_url"])
    assert url.path == "/myhome_panel/myhome-panel.js"
    assert parse_qs(url.query)["v"] == [PANEL_VERSION]
    assert len(parse_qs(url.query)["build"][0]) == 12


async def test_registration_retry_does_not_register_static_path_twice(hass):
    hass.config.components.add("frontend")
    hass.http = SimpleNamespace(async_register_static_paths=AsyncMock())
    with patch(
        "custom_components.myhome.panel.panel_custom.async_register_panel",
        side_effect=RuntimeError("temporary"),
    ):
        with pytest.raises(RuntimeError, match="temporary"):
            await async_setup_panel(hass, "/card.js")
    await async_setup_panel(hass, "/card.js")
    hass.http.async_register_static_paths.assert_awaited_once()
    assert PANEL_URL in hass.data[frontend.DATA_PANELS]


async def test_legacy_http_registration(hass):
    hass.config.components.add("frontend")
    hass.http = SimpleNamespace(register_static_path=MagicMock())
    await async_setup_panel(hass, "/card.js")
    hass.http.register_static_path.assert_called_once()
    assert PANEL_URL in hass.data[frontend.DATA_PANELS]


async def test_sidebar_removed_only_when_last_gateway_is_deleted(hass, installation):
    hass.config.components.add("frontend")
    hass.http = SimpleNamespace(async_register_static_paths=AsyncMock())
    await async_setup_panel(hass, "/card.js")
    await async_remove_entry(hass, installation.entries[0])
    assert PANEL_URL in hass.data[frontend.DATA_PANELS]
    with patch.object(hass.config_entries, "async_entries", return_value=[installation.entries[1]]):
        await async_remove_entry(hass, installation.entries[1])
    assert PANEL_URL not in hass.data[frontend.DATA_PANELS]
    # Adding a gateway again reuses the registered static route.
    await async_setup_panel(hass, "/card.js")
    assert PANEL_URL in hass.data[frontend.DATA_PANELS]
    hass.http.async_register_static_paths.assert_awaited_once()


async def test_explicit_missing_gateway_never_uses_another_bus(hass, installation):
    assert _get_gateway_and_monitor(hass, "00:03:50:99:99:99") == (None, None)
    gateway, _ = _get_gateway_and_monitor(hass)
    assert gateway is hass.data[DOMAIN][installation.entries[0].data["mac"]][CONF_ENTITY]


@pytest.mark.parametrize("second_who", ["1", "2"])
async def test_legacy_shared_device_snapshot_keeps_gateway_metadata_ambiguous(hass, installation, second_who):
    """Current HA cannot create a shared device; model the older registry read contract."""
    from attr import evolve

    first, second = installation.entries[:2]
    shared = evolve(installation.devices[0], identifiers={
        (DOMAIN, f"{first.data['mac']}-1-0015"),
        (DOMAIN, f"{second.data['mac']}-{second_who}-15#4#02"),
    })
    with patch("custom_components.myhome.panel.dr.async_entries_for_config_entry", return_value=[shared]):
        payload = async_panel_inventory(hass)
    assert len(payload["devices"]) == 1
    device = payload["devices"][0]
    assert device["id"] == shared.id
    assert device["entry_ids"] == [first.entry_id, second.entry_id]
    assert device["address"] is None
    assert device["who"] == ("1" if second_who == "1" else None)


async def test_inventory_zigbee_eui64_nodes_companions_and_groups(hass):
    """8-octet EUI-64 gateways, physical ZigBee nodes, companions, and groups classify cleanly."""
    from custom_components.myhome.panel import _zigbee_entity_metadata, _zigbee_node_address

    eui64 = "00:11:22:33:44:55:66:77"
    zb_entry = MockConfigEntry(
        domain=DOMAIN,
        title="ZigBee USB",
        data={
            "mac": eui64,
            "serial_port": "/dev/ttyUSB0",
            "name": "Legrand 3578",
        },
        state=ConfigEntryState.LOADED,
    )
    zb_entry.add_to_hass(hass)

    bad_mac_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Malformed MAC",
        data={"mac": "00:11:22:33", "host": "192.0.2.99", "port": 20000},
        state=ConfigEntryState.SETUP_RETRY,
    )
    bad_mac_entry.add_to_hass(hass)

    devices = dr.async_get(hass)
    entities = er.async_get(hass)

    bad_dev = devices.async_get_or_create(
        config_entry_id=bad_mac_entry.entry_id,
        identifiers={(DOMAIN, "00:11:22:33-1-11")},
        name="Bad MAC device",
    )

    # 1) Single-unit ZigBee cover node + companions (calibrate, min_position_delta, disable, enable).
    cover_dev = devices.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, f"{eui64}-zigbee-328184"), ("other", "foreign-id")},
        name="ZigBee 328184",
    )
    cover_ent = entities.async_get_or_create(
        "cover", DOMAIN, f"{eui64}-2-32818401#9", config_entry=zb_entry, device_id=cover_dev.id
    )
    cal_btn = entities.async_get_or_create(
        "button", DOMAIN, f"{eui64}-2-32818401#9-calibrate", config_entry=zb_entry, device_id=cover_dev.id
    )
    delta_num = entities.async_get_or_create(
        "number", DOMAIN, f"{eui64}-2-32818401#9-min_position_delta", config_entry=zb_entry, device_id=cover_dev.id
    )
    dis_btn = entities.async_get_or_create(
        "button", DOMAIN, f"{eui64}-2-32818401#9-disable", config_entry=zb_entry, device_id=cover_dev.id
    )
    en_btn = entities.async_get_or_create(
        "button", DOMAIN, f"{eui64}-2-32818401#9-enable", config_entry=zb_entry, device_id=cover_dev.id
    )

    # 2) Single-unit ZigBee light node + invert + auto-discovered motion/illuminance (no WHO) + YAML motion.
    light_dev = devices.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, f"{eui64}-zigbee-328185")},
        name="ZigBee 328185",
    )
    light_ent = entities.async_get_or_create(
        "light", DOMAIN, f"{eui64}-1-32818501#9", config_entry=zb_entry, device_id=light_dev.id
    )
    invert_sw = entities.async_get_or_create(
        "switch", DOMAIN, f"{eui64}-1-32818501#9-invert", config_entry=zb_entry, device_id=light_dev.id
    )
    motion_auto = entities.async_get_or_create(
        "binary_sensor", DOMAIN, f"{eui64}-32818501#9-motion", config_entry=zb_entry, device_id=light_dev.id
    )
    lux_auto = entities.async_get_or_create(
        "sensor", DOMAIN, f"{eui64}-32818501#9-illuminance", config_entry=zb_entry, device_id=light_dev.id
    )
    motion_yaml = entities.async_get_or_create(
        "binary_sensor", DOMAIN, f"{eui64}-1-1-32818501#9-motion", config_entry=zb_entry, device_id=light_dev.id
    )

    # 3) Multi-unit same-WHO node (2-gang light on node 328186).
    multi_same_dev = devices.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, f"{eui64}-zigbee-328186")},
        name="ZigBee 328186",
    )
    gang1 = entities.async_get_or_create(
        "light", DOMAIN, f"{eui64}-1-32818601#9", config_entry=zb_entry, device_id=multi_same_dev.id
    )
    gang2 = entities.async_get_or_create(
        "light", DOMAIN, f"{eui64}-1-32818602#9", config_entry=zb_entry, device_id=multi_same_dev.id
    )

    # 4) Multi-unit mixed-WHO node with a 4-digit node ID "1001" (must NEVER split into A=10, PL=01).
    multi_mixed_dev = devices.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, "00-11-22-33-44-55-66-77-zigbee-1001")},
        name="ZigBee 1001",
    )
    mixed_light = entities.async_get_or_create(
        "light", DOMAIN, f"{eui64}-1-100101#9", config_entry=zb_entry, device_id=multi_mixed_dev.id
    )
    mixed_cover = entities.async_get_or_create(
        "cover", DOMAIN, f"{eui64}-2-100102#9", config_entry=zb_entry, device_id=multi_mixed_dev.id
    )

    # 5) ZigBee physical node with an unrecognized custom unique_id (fallback to node ID).
    fallback_dev = devices.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, f"{eui64}-zigbee-1002")},
        name="ZigBee 1002",
    )
    fallback_ent = entities.async_get_or_create(
        "sensor", DOMAIN, "custom-legacy-uid", config_entry=zb_entry, device_id=fallback_dev.id
    )

    # 6) ZigBee group and broadcast scope devices using 8-octet EUI-64 device identifiers.
    grp_dev = devices.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, f"{eui64}-1-#1#9")},
        name="ZigBee Light Group 1",
    )
    grp_ent = entities.async_get_or_create(
        "light", DOMAIN, f"{eui64}-1-#1#9", config_entry=zb_entry, device_id=grp_dev.id
    )
    bcast_dev = devices.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, "0011223344556677-2-0#9")},
        name="ZigBee All Covers",
    )
    bcast_ent = entities.async_get_or_create(
        "cover", DOMAIN, f"{eui64}-2-0#9", config_entry=zb_entry, device_id=bcast_dev.id
    )

    payload = async_panel_inventory(hass)
    gw = next(g for g in payload["gateways"] if g["entry_id"] == zb_entry.entry_id)
    assert gw["serial_port"] == "/dev/ttyUSB0"
    assert gw["mac"] == eui64

    devs = {d["id"]: d for d in payload["devices"]}
    ents = {e["entity_id"]: e for e in payload["entities"]}

    # Malformed MAC stays unclassified.
    assert devs[bad_dev.id]["who"] is None
    assert devs[bad_dev.id]["address"] is None

    # Single-unit cover + companions backfill WHO "2" and full ZigBee WHERE.
    expected_cover_addr = {"raw": "32818401#9", "a": None, "pl": None, "interface": None}
    assert devs[cover_dev.id]["who"] == "2"
    assert devs[cover_dev.id]["address"] == expected_cover_addr
    for entity_entry in (cover_ent, cal_btn, delta_num, dis_btn, en_btn):
        assert ents[entity_entry.entity_id]["who"] == "2"
        assert ents[entity_entry.entity_id]["address"] == expected_cover_addr

    # Single-unit light + companions (including WHO-less motion/illuminance).
    expected_light_addr = {"raw": "32818501#9", "a": None, "pl": None, "interface": None}
    assert devs[light_dev.id]["who"] == "1"
    assert devs[light_dev.id]["address"] == expected_light_addr
    for entity_entry in (light_ent, invert_sw, motion_auto, lux_auto, motion_yaml):
        assert ents[entity_entry.entity_id]["who"] == "1"
        assert ents[entity_entry.entity_id]["address"] == expected_light_addr

    # Multi-unit same-WHO node keeps WHO "1" and falls back device address to node ID.
    assert devs[multi_same_dev.id]["who"] == "1"
    assert devs[multi_same_dev.id]["address"] == {
        "raw": "328186",
        "a": None,
        "pl": None,
        "interface": None,
    }
    assert ents[gang1.entity_id]["address"] == {"raw": "32818601#9", "a": None, "pl": None, "interface": None}
    assert ents[gang2.entity_id]["address"] == {"raw": "32818602#9", "a": None, "pl": None, "interface": None}

    # Multi-unit mixed-WHO node with 4-digit node ID "1001" keeps who=None and raw="1001" (no A/PL split!).
    assert devs[multi_mixed_dev.id]["who"] is None
    assert devs[multi_mixed_dev.id]["address"] == {
        "raw": "1001",
        "a": None,
        "pl": None,
        "interface": None,
    }
    assert ents[mixed_light.entity_id]["who"] == "1"
    assert ents[mixed_light.entity_id]["address"] == {"raw": "100101#9", "a": None, "pl": None, "interface": None}
    assert ents[mixed_cover.entity_id]["who"] == "2"
    assert ents[mixed_cover.entity_id]["address"] == {"raw": "100102#9", "a": None, "pl": None, "interface": None}

    # Fallback entity on ZigBee node keeps who=None and bare node ID without A/PL split.
    assert devs[fallback_dev.id]["who"] is None
    assert devs[fallback_dev.id]["address"] == {"raw": "1002", "a": None, "pl": None, "interface": None}
    assert ents[fallback_ent.entity_id]["who"] is None
    assert ents[fallback_ent.entity_id]["address"] == {"raw": "1002", "a": None, "pl": None, "interface": None}

    # ZigBee group & broadcast scope devices.
    assert devs[grp_dev.id]["who"] == "1"
    assert devs[grp_dev.id]["address"] == {"raw": "#1#9", "a": None, "pl": None, "interface": None}
    assert ents[grp_ent.entity_id]["who"] == "1"
    assert ents[grp_ent.entity_id]["address"] == {"raw": "#1#9", "a": None, "pl": None, "interface": None}
    assert devs[bcast_dev.id]["who"] == "2"
    assert devs[bcast_dev.id]["address"] == {"raw": "0#9", "a": None, "pl": None, "interface": None}
    assert ents[bcast_ent.entity_id]["who"] == "2"
    assert ents[bcast_ent.entity_id]["address"] == {"raw": "0#9", "a": None, "pl": None, "interface": None}

    # Direct helper guards for missing MAC / empty unique_id.
    assert _zigbee_node_address({(DOMAIN, f"{eui64}-zigbee-1001")}, None) is None
    assert _zigbee_entity_metadata("", eui64, "1001") == (
        None,
        {"raw": "1001", "a": None, "pl": None, "interface": None},
    )

    zb_entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
    bad_mac_entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
