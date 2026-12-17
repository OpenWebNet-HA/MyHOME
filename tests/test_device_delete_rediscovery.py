"""Regression tests for device/entity deletion, runtime Bus Sweep re-discovery, and ZigBee storage purge."""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNGatewayCommand, OWNLightingCommand, OWNMessage
from OWNd.profiles import Legrand3578Profile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import async_remove_config_entry_device
from custom_components.myhome.const import (
    CONF_BAUDRATE,
    CONF_SERIAL_PORT,
    CONF_WHERE,
    DOMAIN,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.zigbee_inventory import (
    _TierSendOutcome,
    zigbee_inventory_store,
)

TEST_EUI64 = "00:03:50:00:01:02:03:04"
TEST_SERIAL_PORT = "/dev/serial/by-id/usb-BTicino_3578-if00"
TEST_SCS_MAC = "00:03:50:00:12:34"


def _make_fake_serial_transport() -> MagicMock:
    transport = MagicMock()
    transport.connect = AsyncMock(return_value=True)
    transport.disconnect = AsyncMock()
    transport.is_connected = True
    transport.last_error = None
    transport.register_listener = MagicMock(return_value=lambda: None)
    return transport


def _find_entry_device(
    dev_reg: dr.DeviceRegistry, entry_id: str, identifier: tuple[str, str]
) -> dr.DeviceEntry | None:
    return next(
        (
            d
            for d in dr.async_entries_for_config_entry(dev_reg, entry_id)
            if identifier in d.identifiers
        ),
        None,
    )


async def test_zigbee_2unit_switch_delete_and_sweep_bus_rediscovery(
    hass: HomeAssistant,
) -> None:
    """Deleting a 2-unit ZigBee switch and running sweep_bus recreates both units without reload."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SERIAL_PORT: TEST_SERIAL_PORT,
            CONF_BAUDRATE: 19200,
            CONF_MAC: TEST_EUI64,
            CONF_NAME: "3578",
            "firmware": "1.2.3",
        },
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)

    store = zigbee_inventory_store(hass, TEST_EUI64)
    await store.async_save(
        {
            "eui64": TEST_EUI64,
            "firmware": "1.2.3",
            "last_scan_at": "2026-01-01T00:00:00+00:00",
            "product_count": 1,
            "products": {
                "7005596": {
                    "addr": "7005596",
                    "index": 0,
                    "reachable": True,
                    "last_seen": "2026-01-01T00:00:00+00:00",
                    "units": {
                        "01": {
                            "unit": "01",
                            "where": "700559601#9",
                            "who": 1,
                            "dev_id": 256,
                            "model": "ON/OFF Switch",
                        },
                        "02": {
                            "unit": "02",
                            "where": "700559602#9",
                            "who": 1,
                            "dev_id": 256,
                            "model": "ON/OFF Switch",
                        },
                    },
                }
            },
        }
    )

    fake_transport = _make_fake_serial_transport()
    with (
        patch(
            "custom_components.myhome.gateway_serial.AsyncSerialTransport",
            return_value=fake_transport,
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    gw = entry.runtime_data.gateway
    gw._available = True
    gw._initial_discovery_done.set()

    uid_u1 = f"{gw.mac}-1-700559601#9"
    uid_u2 = f"{gw.mac}-1-700559602#9"
    eid_u1 = ent_reg.async_get_entity_id("light", DOMAIN, uid_u1)
    eid_u2 = ent_reg.async_get_entity_id("light", DOMAIN, uid_u2)
    assert eid_u1 is not None
    assert eid_u2 is not None

    zb_dev = _find_entry_device(
        dev_reg, entry.entry_id, (DOMAIN, f"{gw.mac}-zigbee-7005596")
    )
    assert zb_dev is not None

    # User clicks "Delete device" in HA Device Registry UI
    assert await async_remove_config_entry_device(hass, entry, zb_dev) is True
    dev_reg.async_remove_device(zb_dev.id)
    await hass.async_block_till_done()

    assert (
        _find_entry_device(
            dev_reg, entry.entry_id, (DOMAIN, f"{gw.mac}-zigbee-7005596")
        )
        is None
    )
    assert ent_reg.async_get_entity_id("light", DOMAIN, uid_u1) is None
    assert ent_reg.async_get_entity_id("light", DOMAIN, uid_u2) is None
    assert hass.states.get(eid_u1) is None
    assert hass.states.get(eid_u2) is None
    assert "7005596" not in gw.zigbee_inventory.products
    assert "700559601#9" not in entry.runtime_data.platforms["light"]
    assert "700559602#9" not in entry.runtime_data.platforms["light"]

    stored_after_delete = await store.async_load()
    assert stored_after_delete is not None
    assert "7005596" not in stored_after_delete["products"]

    # User runs "Sweep Bus" from Bus Monitor without reloading the integration
    profile = Legrand3578Profile("1.2.3")
    ev_dim66_u1 = OWNMessage.parse("*#13*700559601#9*66*0*256##", gateway=profile)
    ev_dim66_u2 = OWNMessage.parse("*#13*700559602#9*66*0*256##", gateway=profile)

    async def _fake_scan_send(cmd: object, *, timeout: float = 35.0) -> _TierSendOutcome:
        del timeout
        frame = str(cmd)
        if frame == str(OWNGatewayCommand.scan_network()):
            async_dispatcher_send(
                hass,
                f"myhome_message_{gw.mac}",
                OWNMessage.parse("*#13**67*1##", gateway=profile),
            )
            return _TierSendOutcome(True, False, False, False, [])
        if frame == str(OWNGatewayCommand.get_product_info(0)):
            return _TierSendOutcome(
                True, False, False, False, [ev_dim66_u1, ev_dim66_u2]
            )
        if frame == str(OWNLightingCommand.status("700559601#9")):
            async_dispatcher_send(
                hass,
                f"myhome_message_{gw.mac}",
                OWNMessage.parse("*1*1*700559601#9##", gateway=profile),
            )
            return _TierSendOutcome(True, False, False, False, [])
        if frame == str(OWNLightingCommand.status("700559602#9")):
            async_dispatcher_send(
                hass,
                f"myhome_message_{gw.mac}",
                OWNMessage.parse("*1*0*700559602#9##", gateway=profile),
            )
            return _TierSendOutcome(True, False, False, False, [])
        return _TierSendOutcome(True, False, False, False, [])

    with (
        patch.object(gw._command_pool, "sending_workers", []),
        patch.object(gw.zigbee_inventory, "_send_lowest_tier", side_effect=_fake_scan_send),
    ):
        await hass.services.async_call(DOMAIN, "sweep_bus", {}, blocking=True)
        await hass.async_block_till_done()

    new_eid_u1 = ent_reg.async_get_entity_id("light", DOMAIN, uid_u1)
    new_eid_u2 = ent_reg.async_get_entity_id("light", DOMAIN, uid_u2)
    assert new_eid_u1 is not None
    assert new_eid_u2 is not None
    state_u1 = hass.states.get(new_eid_u1)
    state_u2 = hass.states.get(new_eid_u2)
    assert state_u1 is not None and state_u1.state == "on"
    assert state_u2 is not None and state_u2.state == "off"

    recreated_dev = _find_entry_device(
        dev_reg, entry.entry_id, (DOMAIN, f"{gw.mac}-zigbee-7005596")
    )
    assert recreated_dev is not None
    assert recreated_dev.manufacturer == "Legrand / BTicino"
    assert recreated_dev.model == getattr(ev_dim66_u1, "zigbee_device_type", None)

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()


async def test_deleted_unplugged_zigbee_device_stays_gone_across_reload(
    hass: HomeAssistant,
) -> None:
    """Deleting an unplugged ZigBee device purges .storage so reload does not resurrect it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SERIAL_PORT: TEST_SERIAL_PORT,
            CONF_BAUDRATE: 19200,
            CONF_MAC: TEST_EUI64,
            CONF_NAME: "3578",
            "firmware": "1.2.3",
        },
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)

    store = zigbee_inventory_store(hass, TEST_EUI64)
    await store.async_save(
        {
            "eui64": TEST_EUI64,
            "firmware": "1.2.3",
            "last_scan_at": "2026-01-01T00:00:00+00:00",
            "product_count": 2,
            "products": {
                "7005596": {
                    "addr": "7005596",
                    "index": 0,
                    "reachable": True,
                    "last_seen": "2026-01-01T00:00:00+00:00",
                    "units": {
                        "01": {
                            "unit": "01",
                            "where": "700559601#9",
                            "who": 1,
                            "dev_id": 256,
                            "model": "ON/OFF Switch",
                        },
                        "02": {
                            "unit": "02",
                            "where": "700559602#9",
                            "who": 1,
                            "dev_id": 256,
                            "model": "ON/OFF Switch",
                        },
                    },
                },
                "7007777": {
                    "addr": "7007777",
                    "index": 1,
                    "reachable": True,
                    "last_seen": "2026-01-01T00:00:00+00:00",
                    "units": {
                        "01": {
                            "unit": "01",
                            "where": "700777701#9",
                            "who": 1,
                            "dev_id": 258,
                            "model": "Dimmer Switch",
                        }
                    },
                },
            },
        }
    )

    fake_transport = _make_fake_serial_transport()
    with (
        patch(
            "custom_components.myhome.gateway_serial.AsyncSerialTransport",
            return_value=fake_transport,
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

        ent_reg = er.async_get(hass)
        dev_reg = dr.async_get(hass)
        gw = entry.runtime_data.gateway
        inv = gw.zigbee_inventory
        assert inv is not None

        # Arm echo watchdog + pending polls + stray platform entry before deletion
        profile = Legrand3578Profile("1.2.3")
        inv.note_unicast_command_sent(
            OWNMessage.parse("*1*1*700559601#9##", gateway=profile),
            time.monotonic() + 10.0,
        )
        inv._enriching_addrs.add("7005596")
        inv._pending_join_addrs.extend(["7005596", "7007777"])
        inv._pending_enrich_addrs["7005596"] = 0
        inv._pending_enrich_addrs["7007777"] = 1
        inv._pending_unit_polls = [
            (1, "700559601#9"),
            (1, "700559603#9"),
            (1, "700777701#9"),
        ]
        entry.runtime_data.platforms["light"]["700559603#9"] = {
            CONF_WHERE: "700559603#9"
        }

        zb_dev = _find_entry_device(
            dev_reg, entry.entry_id, (DOMAIN, f"{gw.mac}-zigbee-7005596")
        )
        assert zb_dev is not None
        assert await async_remove_config_entry_device(hass, entry, zb_dev) is True
        dev_reg.async_remove_device(zb_dev.id)
        await hass.async_block_till_done()

        assert "7005596" not in inv._echo_timers
        assert "7005596" not in inv._enriching_addrs
        assert inv._pending_join_addrs == ["7007777"]
        assert inv._pending_enrich_addrs == {"7007777": 1}
        assert inv._pending_unit_polls == [(1, "700777701#9")]
        assert "700559603#9" not in entry.runtime_data.platforms["light"]

        # Uncached ZigBee product removal is also a safe empty-set no-op
        assert await inv.async_forget_product("9999999") == set()

        # Reload config entry while 7005596 remains physically unplugged (no RF traffic)
        assert await hass.config_entries.async_reload(entry.entry_id) is True
        await hass.async_block_till_done()

    assert (
        _find_entry_device(
            dev_reg, entry.entry_id, (DOMAIN, f"{TEST_EUI64}-zigbee-7005596")
        )
        is None
    )
    assert ent_reg.async_get_entity_id("light", DOMAIN, f"{TEST_EUI64}-1-700559601#9") is None
    assert ent_reg.async_get_entity_id("light", DOMAIN, f"{TEST_EUI64}-1-700559602#9") is None
    # Sibling node 7007777 remains intact across reload
    assert (
        ent_reg.async_get_entity_id("light", DOMAIN, f"{TEST_EUI64}-1-700777701#9")
        is not None
    )

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()


async def test_wired_scs_light_cover_and_companion_buttons_delete_and_rediscover(
    hass: HomeAssistant, fast_bus_pacing: None
) -> None:
    """Deleting wired SCS actuators and companion buttons allows live re-discovery without reload."""
    del fast_bus_pacing
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "192.168.0.35",
            "port": 20000,
            "password": "pass",
            CONF_MAC: TEST_SCS_MAC,
            CONF_NAME: "F454",
            "firmware": "2.0.0",
        },
        unique_id=TEST_SCS_MAC,
    )
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    gw = entry.runtime_data.gateway
    gw._available = True
    gw._initial_discovery_done.set()

    # Discover wired light 12 and wired timed cover 21 from bus frames
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*12##")
    )
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*2*0*21##")
    )
    await hass.async_block_till_done()

    assert ent_reg.async_get_entity_id("light", DOMAIN, f"{gw.mac}-1-12") is not None
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-1-12-disable")
        is not None
    )
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-1-12-enable")
        is not None
    )
    assert ent_reg.async_get_entity_id("cover", DOMAIN, f"{gw.mac}-2-21") is not None
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-2-21-disable")
        is not None
    )
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-2-21-enable")
        is not None
    )
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-2-21-calibrate")
        is None
    )

    light_dev = _find_entry_device(
        dev_reg, entry.entry_id, (DOMAIN, f"{gw.mac}-1-12")
    )
    cover_dev = _find_entry_device(
        dev_reg, entry.entry_id, (DOMAIN, f"{gw.mac}-2-21")
    )
    assert light_dev is not None
    assert cover_dev is not None
    assert cover_dev.configuration_url == (
        f"homeassistant://myhome?entry_id={entry.entry_id}&tab=calibration&cover=cover.cover_21"
    )

    # Delete both wired devices in HA UI
    assert await async_remove_config_entry_device(hass, entry, light_dev) is True
    dev_reg.async_remove_device(light_dev.id)
    assert await async_remove_config_entry_device(hass, entry, cover_dev) is True
    dev_reg.async_remove_device(cover_dev.id)
    await hass.async_block_till_done()

    assert ent_reg.async_get_entity_id("light", DOMAIN, f"{gw.mac}-1-12") is None
    assert ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-1-12-disable") is None
    assert ent_reg.async_get_entity_id("cover", DOMAIN, f"{gw.mac}-2-21") is None
    assert ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-2-21-disable") is None

    # Subsequent bus frames / Sweep Bus replies immediately re-discover actuators + buttons
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*0*12##")
    )
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*2*0*21##")
    )
    await hass.async_block_till_done()

    re_light = ent_reg.async_get_entity_id("light", DOMAIN, f"{gw.mac}-1-12")
    assert re_light is not None
    state_light = hass.states.get(re_light)
    assert state_light is not None and state_light.state == "off"
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-1-12-disable")
        is not None
    )
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-1-12-enable")
        is not None
    )
    re_cover = ent_reg.async_get_entity_id("cover", DOMAIN, f"{gw.mac}-2-21")
    assert re_cover is not None
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-2-21-disable")
        is not None
    )
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-2-21-enable")
        is not None
    )
    assert (
        ent_reg.async_get_entity_id("button", DOMAIN, f"{gw.mac}-2-21-calibrate")
        is None
    )
    re_cover_dev = _find_entry_device(
        dev_reg, entry.entry_id, (DOMAIN, f"{gw.mac}-2-21")
    )
    assert re_cover_dev is not None
    assert re_cover_dev.configuration_url == (
        f"homeassistant://myhome?entry_id={entry.entry_id}&tab=calibration&cover={re_cover}"
    )

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()


async def test_disabled_entity_not_rediscovered_and_shared_meter_key_guarded(
    hass: HomeAssistant,
) -> None:
    """Disabling an entity never triggers re-discovery; shared WHO=18 keys stay until all entities are deleted."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "192.168.0.35",
            "port": 20000,
            "password": "pass",
            CONF_MAC: TEST_SCS_MAC,
            CONF_NAME: "MH202",
            "firmware": "2.8.23",
        },
        unique_id=TEST_SCS_MAC,
    )
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    gw = entry.runtime_data.gateway
    gw._available = True
    gw._initial_discovery_done.set()

    # 1. Discover light 15, then disable it in Entity Registry
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*15##")
    )
    await hass.async_block_till_done()

    light_eid = ent_reg.async_get_entity_id("light", DOMAIN, f"{gw.mac}-1-15")
    assert light_eid is not None
    assert hass.states.get(light_eid) is not None

    ent_reg.async_update_entity(
        light_eid, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert hass.states.get(light_eid) is None

    # Bus frames for disabled light 15 must NOT re-add or enable it
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*15##")
    )
    await hass.async_block_till_done()
    assert hass.states.get(light_eid) is None
    reg_item = ent_reg.async_get(light_eid)
    assert reg_item is not None and reg_item.disabled is True

    # Deleting that disabled entity from Entity Registry frees its key in PlatformDiscovery
    # so the next frame re-registers it (HA's deleted_entities preserves disabled_by=USER)
    ent_reg.async_remove(light_eid)
    await hass.async_block_till_done()
    assert ent_reg.async_get(light_eid) is None
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*1*1*15##")
    )
    await hass.async_block_till_done()
    re_eid = ent_reg.async_get_entity_id("light", DOMAIN, f"{gw.mac}-1-15")
    assert re_eid is not None
    re_entry = ent_reg.async_get(re_eid)
    assert re_entry is not None and re_entry.disabled_by is er.RegistryEntryDisabler.USER

    # 2. Multi-entity shared address: WHO=18 energy meter 51 creates power + energy sensors
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*#18*51*113*250##")
    )
    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*#18*51*51*1200##")
    )
    await hass.async_block_till_done()

    meter_entries = [
        e
        for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        if e.domain == "sensor" and "51" in (e.unique_id or "")
    ]
    assert len(meter_entries) >= 2

    # Delete ONLY the first sensor on meter 51: sibling still owns meter 51's keys
    first_sensor = meter_entries[0]
    ent_reg.async_remove(first_sensor.entity_id)
    await hass.async_block_till_done()
    assert ent_reg.async_get(first_sensor.entity_id) is None

    # Delete remaining sensor(s) on meter 51: now meter 51 can be re-discovered live
    for remaining in meter_entries[1:]:
        ent_reg.async_remove(remaining.entity_id)
    await hass.async_block_till_done()

    async_dispatcher_send(
        hass, f"myhome_message_{gw.mac}", OWNMessage.parse("*#18*51*113*300##")
    )
    await hass.async_block_till_done()
    re_meter_entries = [
        e
        for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        if e.domain == "sensor" and "51" in (e.unique_id or "")
    ]
    assert len(re_meter_entries) >= 1

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()


async def test_gateway_device_delete_rejected_for_serial_and_tcp(
    hass: HomeAssistant,
) -> None:
    """Gateway DeviceEntry removal is always rejected (False) for both USB/serial and TCP gateways."""
    dev_reg = dr.async_get(hass)

    # 1. USB/serial ZigBee gateway
    zb_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SERIAL_PORT: TEST_SERIAL_PORT,
            CONF_BAUDRATE: 19200,
            CONF_MAC: TEST_EUI64,
            CONF_NAME: "3578",
            "firmware": "1.2.3",
        },
        unique_id=TEST_EUI64,
    )
    zb_entry.add_to_hass(hass)
    zb_gw_by_conn = dev_reg.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        connections={(dr.CONNECTION_ZIGBEE, TEST_EUI64)},
        name="BTicino 3578",
    )
    assert await async_remove_config_entry_device(hass, zb_entry, zb_gw_by_conn) is False

    # Non-matching ZigBee identifier when runtime is loaded does not touch inventory
    fake_transport = _make_fake_serial_transport()
    with (
        patch(
            "custom_components.myhome.gateway_serial.AsyncSerialTransport",
            return_value=fake_transport,
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(zb_entry.entry_id) is True
        await hass.async_block_till_done()

    zb_gw_dev = dev_reg.async_get(zb_entry.runtime_data.gateway.device_registry_id)
    assert zb_gw_dev is not None
    assert await async_remove_config_entry_device(hass, zb_entry, zb_gw_dev) is False

    other_ident_dev = dev_reg.async_get_or_create(
        config_entry_id=zb_entry.entry_id,
        identifiers={(DOMAIN, f"{TEST_EUI64}-1-#1#9")},
        name="Lighting Group 1",
    )
    assert await async_remove_config_entry_device(hass, zb_entry, other_ident_dev) is True

    assert await hass.config_entries.async_unload(zb_entry.entry_id) is True
    await hass.async_block_till_done()

    # 2. TCP SCS gateway
    tcp_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.0.35", "port": 20000, CONF_MAC: TEST_SCS_MAC},
        unique_id=TEST_SCS_MAC,
    )
    tcp_entry.add_to_hass(hass)
    tcp_entry.runtime_data = SimpleNamespace()  # non-MyHOMERuntimeData guard
    tcp_gw_dev = dev_reg.async_get_or_create(
        config_entry_id=tcp_entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, TEST_SCS_MAC)},
        name="F454",
    )
    assert await async_remove_config_entry_device(hass, tcp_entry, tcp_gw_dev) is False


async def test_deleted_2unit_zigbee_switch_cold_poweron_frame_rediscovers_both_units(
    hass: HomeAssistant,
) -> None:
    """Cold power-on *1*1*<ADDR>01#9## on a deleted/unknown 2-unit switch passively discovers both units."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SERIAL_PORT: TEST_SERIAL_PORT,
            CONF_BAUDRATE: 19200,
            CONF_MAC: TEST_EUI64,
            CONF_NAME: "3578",
            "firmware": "1.2.3",
        },
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)

    fake_transport = _make_fake_serial_transport()
    with (
        patch(
            "custom_components.myhome.gateway_serial.AsyncSerialTransport",
            return_value=fake_transport,
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new=AsyncMock()),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    gw = entry.runtime_data.gateway
    gw.is_connected = True
    gw._available = True
    gw._initial_discovery_done.set()
    inv = gw.zigbee_inventory
    assert inv is not None

    profile = Legrand3578Profile("1.2.3")
    ev_dim66_u1 = OWNMessage.parse("*#13*700559601#9*66*0*256##", gateway=profile)
    ev_dim66_u2 = OWNMessage.parse("*#13*700559602#9*66*0*256##", gateway=profile)

    async def _fake_cold_enrich_send(
        cmd: object, *, timeout: float = 35.0
    ) -> _TierSendOutcome:
        del timeout
        frame = str(cmd)
        if frame == str(OWNGatewayCommand.request_product_count()):
            return _TierSendOutcome(
                True,
                False,
                False,
                False,
                [OWNMessage.parse("*#13**67*1##", gateway=profile)],
            )
        if frame == str(OWNGatewayCommand.get_product_info(0)):
            return _TierSendOutcome(
                True, False, False, False, [ev_dim66_u1, ev_dim66_u2]
            )
        if frame == str(OWNLightingCommand.status("700559602#9")):
            async_dispatcher_send(
                hass,
                f"myhome_message_{gw.mac}",
                OWNMessage.parse("*1*0*700559602#9##", gateway=profile),
            )
            return _TierSendOutcome(True, False, False, False, [])
        return _TierSendOutcome(True, False, False, False, [])

    with patch.object(inv, "_send_lowest_tier", side_effect=_fake_cold_enrich_send):
        # Device is initially forgotten/absent in HA; cold power-on emits ONLY Unit 01 (*1*1*700559601#9##)
        await inv.async_forget_product("7005596")
        async_dispatcher_send(
            hass,
            f"myhome_message_{gw.mac}",
            OWNMessage.parse("*1*1*700559601#9##", gateway=profile),
        )
        await hass.async_block_till_done()

    uid_u1 = f"{gw.mac}-1-700559601#9"
    uid_u2 = f"{gw.mac}-1-700559602#9"
    assert ent_reg.async_get_entity_id("light", DOMAIN, uid_u1) is not None
    assert ent_reg.async_get_entity_id("light", DOMAIN, uid_u2) is not None
    assert set(inv.products["7005596"]["units"].keys()) == {"01", "02"}
    zb_dev = _find_entry_device(
        dev_reg, entry.entry_id, (DOMAIN, f"{gw.mac}-zigbee-7005596")
    )
    assert zb_dev is not None
    assert zb_dev.model == getattr(ev_dim66_u1, "zigbee_device_type", None)

    # R1-A: Delete the 2-unit switch in HA Device Registry, then run Sweep Bus where
    # unit 01's status poll times out (post-scan RF congestion) and unit 02 NACKs with no
    # OWNLightingEvent status reply. PlatformDiscovery._on_reconfigure MUST still recreate
    # BOTH MyHOMELight entities immediately from DIM 66 without needing a reload!
    assert await async_remove_config_entry_device(hass, entry, zb_dev) is True
    dev_reg.async_remove_device(zb_dev.id)
    await hass.async_block_till_done()
    assert ent_reg.async_get_entity_id("light", DOMAIN, uid_u1) is None
    assert ent_reg.async_get_entity_id("light", DOMAIN, uid_u2) is None

    async def _congested_sweep_send(
        cmd: object, *, timeout: float = 35.0
    ) -> _TierSendOutcome:
        del timeout
        frame = str(cmd)
        if frame == str(OWNGatewayCommand.scan_network()):
            async_dispatcher_send(
                hass,
                f"myhome_message_{gw.mac}",
                OWNMessage.parse("*#13**67*1##", gateway=profile),
            )
            return _TierSendOutcome(True, False, False, False, [])
        if frame == str(OWNGatewayCommand.get_product_info(0)):
            return _TierSendOutcome(
                True, False, False, False, [ev_dim66_u1, ev_dim66_u2]
            )
        if frame == str(OWNLightingCommand.status("700559601#9")):
            return _TierSendOutcome(False, True, False, False, [])
        if frame == str(OWNLightingCommand.status("700559602#9")):
            return _TierSendOutcome(True, False, True, False, [])
        return _TierSendOutcome(True, False, False, False, [])

    with patch.object(inv, "_send_lowest_tier", side_effect=_congested_sweep_send):
        await inv.async_run_scan()
        await hass.async_block_till_done()

    assert ent_reg.async_get_entity_id("light", DOMAIN, uid_u1) is not None
    assert ent_reg.async_get_entity_id("light", DOMAIN, uid_u2) is not None
    assert inv.is_reachable("7005596") is True

    assert await hass.config_entries.async_unload(entry.entry_id) is True
    await hass.async_block_till_done()

