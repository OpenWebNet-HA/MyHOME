"""Tests for cover/gateway panel configuration_url deep-links and retired calibration button pruning."""

from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from homeassistant.components import repairs as ha_repairs
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import cover as cover_platform
from custom_components.myhome.button import (
    DisableCommandButtonEntity,
    EnableCommandButtonEntity,
)
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.cover import MyHOMECover, MyHOMEImpulseCover
from custom_components.myhome.cover_profiles import bind_cover, write_profile
from custom_components.myhome.cover_scope import CoverScope, MyHOMEScopeCover
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.migrate import (
    migrate_entry_and_registries,
    prune_removed_cover_calibration_buttons,
)
from custom_components.myhome.panel import (
    panel_calibration_url,
    panel_cover_calibration_path,
    panel_cover_calibration_url,
    panel_gateway_path,
    panel_gateway_url,
)
from custom_components.myhome.repairs import (
    ISSUE_COVER_CALIBRATION_CUTOFF,
    ISSUE_COVER_LEGACY_CUTOFF,
    async_create_cover_cutoff_issue,
    async_create_fix_flow,
    async_sync_legacy_cover_cutoff_issues,
)
from custom_components.myhome.typing_compat import device_info_to_dict

MAC = "00:03:50:11:22:33"


def _make_gateway(
    entry: MockConfigEntry | None = None,
    mac: str = MAC,
    via_device_id: str | None = "gw-dev-id",
) -> MagicMock:
    gw = MagicMock()
    gw.mac = mac
    gw.host = "192.0.2.10"
    gw.model = "F454"
    gw.log_id = "[F454]"
    gw.available = True
    gw.is_who_available = lambda _w: True
    gw.availability_signal = f"myhome_avail_{mac}"
    gw.device_registry_id = via_device_id
    gw.config_entry = entry
    gw.unique_id = mac
    gw.send_status_request = AsyncMock()
    return gw


def _make_cover(
    hass: HomeAssistant | None,
    gw: MagicMock,
    *,
    device_id: str = "21",
    where: str = "21",
    interface: str | None = None,
    name: str = "Kitchen Shutter",
    advanced: bool = False,
    strategy_name: str | None = None,
) -> MyHOMECover:
    return MyHOMECover(
        hass=hass,
        name=name,
        entity_name=None,
        device_id=device_id,
        who="2",
        where=where,
        interface=interface,
        advanced=advanced,
        strategy_name=strategy_name,
        manufacturer="BTicino",
        model="F411",
        gateway=gw,
    )


def test_panel_url_builders_format_and_encode_queries() -> None:
    """Panel helper functions emit exact relative paths and homeassistant:// deep-links."""
    assert panel_gateway_path("entry-1") == "/myhome?entry_id=entry-1"
    assert panel_gateway_url("entry-1") == "homeassistant://myhome?entry_id=entry-1"
    assert (
        panel_calibration_url("entry-1")
        == "homeassistant://myhome?entry_id=entry-1&tab=calibration"
    )
    assert (
        panel_cover_calibration_path("entry-1", "cover.cucina")
        == "/myhome?entry_id=entry-1&tab=calibration&cover=cover.cucina"
    )
    assert (
        panel_cover_calibration_url("entry-1", "cover.cucina")
        == "homeassistant://myhome?entry_id=entry-1&tab=calibration&cover=cover.cucina"
    )
    assert (
        panel_cover_calibration_url("a&b", "cover.x y#1")
        == "homeassistant://myhome?entry_id=a%26b&tab=calibration&cover=cover.x+y%231"
    )


async def test_gateway_device_registers_panel_overview_configuration_url(hass: HomeAssistant) -> None:
    """Gateway DeviceInfo sets configuration_url to homeassistant://myhome?entry_id=... (not Calibration)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Main",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: MAC,
            CONF_NAME: "F454",
        },
        unique_id=MAC,
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    try:
        dev_reg = dr.async_get(hass)
        gw_dev = next(
            (
                dev
                for dev in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
                if (DOMAIN, MAC) in dev.identifiers
            ),
            None,
        )
        assert gw_dev is not None
        assert gw_dev.configuration_url == panel_gateway_url(entry.entry_id)
        assert "tab=calibration" not in (gw_dev.configuration_url or "")
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_timed_cover_configuration_url_discovery_reload_rename_and_companions(
    hass: HomeAssistant,
) -> None:
    """Timed cover sets Calibration configuration_url on discovery, reload, disabled reload, rename, and keeps it with WHO=14 companions."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    gw_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, MAC)},
        name="F454",
    )
    gw = _make_gateway(entry, via_device_id=gw_dev.id)

    # 1. Brand-new discovery (entity_id not yet in registry during __init__, synced on async_added_to_hass)
    cov_new = _make_cover(hass, gw, device_id="2-21#4#02", where="21", interface="02", name="Routed 21I02")
    assert device_info_to_dict(cov_new.device_info).get("configuration_url") is None
    cov_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-2-21#4#02")},
        name="Routed 21I02",
    )
    cov_new.hass = hass
    cov_new.entity_id = "cover.routed_21i02"
    cov_new.device_entry = cov_dev
    await cov_new.async_added_to_hass()
    expected_url = panel_cover_calibration_url(entry.entry_id, "cover.routed_21i02")
    assert dev_reg.async_get(cov_dev.id).configuration_url == expected_url
    assert device_info_to_dict(cov_new.device_info)["configuration_url"] == expected_url

    # Calling _sync_device_configuration_url again when already matching is a clean no-op
    with patch.object(dev_reg, "async_update_device", wraps=dev_reg.async_update_device) as spy_update:
        cov_new._sync_device_configuration_url()
        spy_update.assert_not_called()

    # 2. Companion WHO=14 Lock/Unlock buttons on the same device do NOT clobber configuration_url
    lock_btn = DisableCommandButtonEntity(
        hass,
        platform="button",
        name="Routed 21I02",
        device_id="21#4#02",
        who="2",
        where="21",
        interface="02",
        manufacturer="BTicino",
        model="F411",
        gateway=gw,
    )
    unlock_btn = EnableCommandButtonEntity(
        hass,
        platform="button",
        name="Routed 21I02",
        device_id="21#4#02",
        who="2",
        where="21",
        interface="02",
        manufacturer="BTicino",
        model="F411",
        gateway=gw,
    )
    lock_info = device_info_to_dict(lock_btn.device_info)
    unlock_info = device_info_to_dict(unlock_btn.device_info)
    assert "configuration_url" not in lock_info
    assert "configuration_url" not in unlock_info
    dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=lock_info["identifiers"],
        name=lock_info["name"],
    )
    assert dev_reg.async_get(cov_dev.id).configuration_url == expected_url

    # 3. User renames entity_id -> next add updates device_registry configuration_url
    cov_new.entity_id = "cover.kitchen_blind_renamed"
    cov_new._sync_device_configuration_url()
    assert dev_reg.async_get(cov_dev.id).configuration_url == panel_cover_calibration_url(
        entry.entry_id, "cover.kitchen_blind_renamed"
    )

    # 4. Reload (including disabled cover): entity_id is resolved from entity_registry inside __init__
    disabled_reg = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{MAC}-2-25",
        suggested_object_id="disabled_shutter",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    gw_no_via = _make_gateway(entry, via_device_id=None)
    cov_disabled = _make_cover(hass, gw_no_via, device_id="25", where="25", name="Disabled 25")
    disabled_info = device_info_to_dict(cov_disabled.device_info)
    assert disabled_info["configuration_url"] == panel_cover_calibration_url(
        entry.entry_id, disabled_reg.entity_id
    )
    assert "via_device_id" not in disabled_info


async def test_non_timed_covers_clear_stale_configuration_url_and_guard_edge_cases(
    hass: HomeAssistant,
) -> None:
    """Native, explicit simple, scope, impulse, and promoted covers clear configuration_url; missing-context guards never raise."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    gw = _make_gateway(entry, via_device_id=None)

    # Pre-seed stale URLs on devices that belong to non-timed covers
    def _seed_dev(dev_id: str) -> dr.DeviceEntry:
        return dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{MAC}-2-{dev_id}")},
            name=f"Cover {dev_id}",
            configuration_url=f"homeassistant://myhome?entry_id={entry.entry_id}&tab=calibration&cover=cover.stale_{dev_id}",
        )

    dev_native = _seed_dev("31")
    cov_native = _make_cover(hass, gw, device_id="31", where="31", advanced=True)
    cov_native.entity_id = "cover.native_31"
    cov_native.device_entry = dev_native
    assert device_info_to_dict(cov_native.device_info)["configuration_url"] is None
    cov_native._sync_device_configuration_url()
    assert dev_reg.async_get(dev_native.id).configuration_url is None

    dev_simple = _seed_dev("32")
    cov_simple = _make_cover(hass, gw, device_id="32", where="32", strategy_name="simple")
    cov_simple.entity_id = "cover.simple_32"
    cov_simple.device_entry = dev_simple
    assert device_info_to_dict(cov_simple.device_info)["configuration_url"] is None
    cov_simple._sync_device_configuration_url()
    assert dev_reg.async_get(dev_simple.id).configuration_url is None

    dev_scope = _seed_dev("0")
    scope = CoverScope.of("0", None)
    assert scope is not None
    cov_scope = MyHOMEScopeCover(
        scope=scope,
        hass=hass,
        name="All Shutters",
        entity_name=None,
        device_id="0",
        who="2",
        where="0",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="F411",
        gateway=gw,
    )
    cov_scope.entity_id = "cover.all_shutters"
    cov_scope.device_entry = dev_scope
    assert device_info_to_dict(cov_scope.device_info)["configuration_url"] is None
    cov_scope._sync_device_configuration_url()
    assert dev_reg.async_get(dev_scope.id).configuration_url is None

    # WHO=1 impulse cover does not set a calibration configuration_url
    cov_impulse = MyHOMEImpulseCover(
        hass=hass,
        name="Garage Gate",
        entity_name=None,
        device_id="51",
        who="1",
        where="51",
        interface=None,
        device_class=None,
        travel_time=20.0,
        pulse_duration=0.5,
        min_cycle_time=1.0,
        pin_code=None,
        state_sensor=None,
        manufacturer="BTicino",
        model="F411",
        gateway=gw,
    )
    assert device_info_to_dict(cov_impulse.device_info).get("configuration_url") is None

    # Dynamic Dimension 10 promotion clears configuration_url via _finish_handle_event(promoted=True)
    dev_promo = _seed_dev("34")
    cov_promo = _make_cover(hass, gw, device_id="34", where="34")
    cov_promo.entity_id = "cover.promo_34"
    cov_promo.device_entry = dev_promo
    cov_promo._sync_device_configuration_url()
    assert dev_reg.async_get(dev_promo.id).configuration_url == panel_cover_calibration_url(
        entry.entry_id, "cover.promo_34"
    )
    cov_promo._advanced = True
    cov_promo._finish_handle_event(promoted=True)
    assert dev_reg.async_get(dev_promo.id).configuration_url is None
    assert device_info_to_dict(cov_promo.device_info)["configuration_url"] is None

    # Guard branches: no config_entry, unregistered device_entry id, missing device_entry, missing entity_id
    gw_no_entry = _make_gateway(entry=None)
    cov_orphan = _make_cover(hass, gw_no_entry, device_id="40", where="40")
    assert cov_orphan._panel_calibration_url() is None
    cov_orphan.device_entry = dev_promo
    cov_orphan._sync_device_configuration_url()  # timed cover with target_url=None -> clean return

    cov_ghost = _make_cover(hass, gw, device_id="41", where="41")
    cov_ghost.entity_id = "cover.ghost_41"
    cov_ghost.device_entry = SimpleNamespace(id="non-existent-device-id")
    cov_ghost._sync_device_configuration_url()  # live_dev is None -> clean return

    cov_no_dev = _make_cover(None, gw, device_id="42", where="42")
    cov_no_dev._sync_device_configuration_url()  # hass=None & device_entry=None -> clean return

    # Uninitialized hass.data without entity_registry must not crash _resolve_cover_entity_id()
    cov_no_er = _make_cover(SimpleNamespace(data={}), gw, device_id="43", where="43")
    assert cov_no_er._resolve_cover_entity_id() is None


async def test_prune_removed_cover_calibration_buttons_edges_and_idempotency(
    hass: HomeAssistant,
) -> None:
    """prune_removed_cover_calibration_buttons handles MAC formats, preserves unrelated buttons/gateway device, and is idempotent."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC.upper()}, unique_id=MAC)
    entry.add_to_hass(hass)
    other_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: "00:03:50:99:99:99"}, unique_id="00:03:50:99:99:99")
    other_entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    gw_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, MAC)},
        name="F454",
    )
    active_cover_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-2-21")},
        name="Active Cover 21",
    )
    orphan_cover_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-2-23")},
        name="Orphan Cover 23",
    )
    foreign_dev = dev_reg.async_get_or_create(
        config_entry_id=other_entry.entry_id,
        identifiers={(DOMAIN, "00:03:50:99:99:99-2-24")},
        name="Other Entry Cover 24",
    )

    # Retired calibration buttons in various historical formats (colon, hyphen, raw, uppercase, routed, 4-digit, disabled)
    raw_mac = MAC.replace(":", "")
    hyphen_mac = MAC.replace(":", "-")
    retired = [
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-calibrate-all-covers", config_entry=entry, device_id=gw_dev.id),
        ent_reg.async_get_or_create("button", DOMAIN, f"{hyphen_mac}-calibrate-all-covers", config_entry=entry, device_id=gw_dev.id),
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-21-calibrate", config_entry=entry, device_id=active_cover_dev.id),
        ent_reg.async_get_or_create("button", DOMAIN, f"{hyphen_mac}-2-26-calibrate", config_entry=entry),
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-22#4#02-calibrate", config_entry=entry),
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC.upper()}-2-0110-calibrate", config_entry=entry, disabled_by=er.RegistryEntryDisabler.USER),
        ent_reg.async_get_or_create("button", DOMAIN, f"{raw_mac}-2-23-calibrate", config_entry=entry, device_id=orphan_cover_dev.id),
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-24-calibrate", config_entry=entry, device_id=foreign_dev.id),
    ]
    # Entities that MUST survive
    preserved = [
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-21-disable", config_entry=entry, device_id=active_cover_dev.id),
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-21-enable", config_entry=entry, device_id=active_cover_dev.id),
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-18-11-enable", config_entry=entry),
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-16-1-seek-up", config_entry=entry),
        ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2--calibrate", config_entry=entry),
        ent_reg.async_get_or_create("button", DOMAIN, "-calibrate-all-covers", config_entry=entry),
        ent_reg.async_get_or_create("button", DOMAIN, "ff:ff:ff:ff:ff:ff-2-21-calibrate", config_entry=entry),
        ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC}-2-21", config_entry=entry, device_id=active_cover_dev.id),
        ent_reg.async_get_or_create("button", "other_integration", f"{MAC}-2-21-calibrate", config_entry=entry),
        ent_reg.async_get_or_create("button", DOMAIN, "00:03:50:99:99:99-calibrate-all-covers", config_entry=other_entry),
    ]

    removed = prune_removed_cover_calibration_buttons(hass, entry)
    assert removed == len(retired)
    for item in retired:
        assert ent_reg.async_get(item.entity_id) is None
    for item in preserved:
        assert ent_reg.async_get(item.entity_id) is not None
    # Gateway device, non-empty cover device, and foreign device survive; empty orphan cover shell is removed
    assert dev_reg.async_get(gw_dev.id) is not None
    assert dev_reg.async_get(active_cover_dev.id) is not None
    assert dev_reg.async_get(foreign_dev.id) is not None
    assert dev_reg.async_get(orphan_cover_dev.id) is None
    # Idempotent on repeat
    assert prune_removed_cover_calibration_buttons(hass, entry) == 0

    # Guard branches: no MAC candidates, and stub registry with entities=None
    entry_no_mac = MockConfigEntry(domain=DOMAIN, data={}, unique_id="no-mac")
    entry_no_mac.add_to_hass(hass)
    assert prune_removed_cover_calibration_buttons(hass, entry_no_mac) == 0

    with patch("custom_components.myhome.migrate.er.async_get", return_value=SimpleNamespace(entities=None)):
        assert prune_removed_cover_calibration_buttons(hass, entry) == 0

    # Invoked via migrate_entry_and_registries too (including 8-octet OpenZigBee EUI-64 hyphenated & raw formats)
    legacy_again = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-29-calibrate", config_entry=entry)
    migrate_entry_and_registries(hass, entry, {})
    assert ent_reg.async_get(legacy_again.entity_id) is None

    eui64_colon = "00:03:50:00:00:01:02:aa"
    eui64_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: eui64_colon}, unique_id=eui64_colon)
    eui64_entry.add_to_hass(hass)
    eui_hyphen = ent_reg.async_get_or_create(
        "button", DOMAIN, "00-03-50-00-00-01-02-AA-2-700090101#9-calibrate", config_entry=eui64_entry
    )
    eui_raw = ent_reg.async_get_or_create(
        "button", DOMAIN, "00035000000102aa-2-700090102#9-calibrate", config_entry=eui64_entry
    )
    eui_all = ent_reg.async_get_or_create(
        "button", DOMAIN, "00-03-50-00-00-01-02-aa-calibrate-all-covers", config_entry=eui64_entry
    )
    assert prune_removed_cover_calibration_buttons(hass, eui64_entry) == 3
    assert ent_reg.async_get(eui_hyphen.entity_id) is None
    assert ent_reg.async_get(eui_raw.entity_id) is None
    assert ent_reg.async_get(eui_all.entity_id) is None


async def test_multi_unit_openzigbee_shutter_device_configuration_url(
    hass: HomeAssistant,
) -> None:
    """Multi-unit OpenZigBee shutter devices link to tab=calibration when >1 timed unit exists and preserve 1 timed unit when a sibling is non-timed."""
    eui64 = "00:03:50:00:00:01:02:bb"
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: eui64}, unique_id=eui64)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    gw = _make_gateway(entry, mac=eui64, via_device_id=None)
    gw.is_zigbee_address_family = True
    gw.address_family = "zigbee"
    gw.zigbee_inventory = None

    runtime = MyHOMERuntimeData(gateway=gw)
    entry.runtime_data = runtime

    zb_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{eui64}-zigbee-7000802")},
        name="ZigBee 7000802",
    )
    u1_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{eui64}-2-700080201#9", suggested_object_id="zb_shutter_u1", config_entry=entry, device_id=zb_dev.id
    )
    u2_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{eui64}-2-700080202#9", suggested_object_id="zb_shutter_u2", config_entry=entry, device_id=zb_dev.id
    )

    c1 = _make_cover(hass, gw, device_id="700080201#9", where="700080201#9", name="ZigBee 7000802")
    c1.hass = hass
    c1.entity_id = u1_reg.entity_id
    c1.device_entry = zb_dev
    runtime.entities["cover"] = {"700080201#9": c1}
    # Before Unit 2 loads, entity_registry already shows 2 registered non-simple/non-advanced units -> tab=calibration
    c1._sync_device_configuration_url()
    assert dev_reg.async_get(zb_dev.id).configuration_url == panel_calibration_url(entry.entry_id)

    # Both live timed units -> stays tab=calibration (never silently overwrites Unit 1 with Unit 2)
    c2 = _make_cover(hass, gw, device_id="700080202#9", where="700080202#9", name="ZigBee 7000802")
    c2.hass = hass
    c2.entity_id = u2_reg.entity_id
    c2.device_entry = zb_dev
    runtime.entities["cover"]["700080202#9"] = c2
    c2._sync_device_configuration_url()
    assert dev_reg.async_get(zb_dev.id).configuration_url == panel_calibration_url(entry.entry_id)

    # Unit 2 configured as explicit strategy: simple -> narrows to sole timed Unit 1 (never wipes to None!)
    c2_simple = _make_cover(
        hass, gw, device_id="700080202#9", where="700080202#9", name="ZigBee 7000802", strategy_name="simple"
    )
    c2_simple.hass = hass
    c2_simple.entity_id = u2_reg.entity_id
    c2_simple.device_entry = zb_dev
    runtime.entities["cover"]["700080202#9"] = c2_simple
    c2_simple._sync_device_configuration_url()
    assert dev_reg.async_get(zb_dev.id).configuration_url == panel_cover_calibration_url(
        entry.entry_id, u1_reg.entity_id
    )

    # Promoting the remaining Unit 1 to Dimension 10 -> 0 timed units left -> clears to None
    c1._advanced = True
    c1._finish_handle_event(promoted=True)
    assert dev_reg.async_get(zb_dev.id).configuration_url is None


async def test_shared_zigbee_timed_entity_ids_filters_non_who2_and_uses_entry_mac(
    hass: HomeAssistant,
) -> None:
    """Shared ZigBee entity-registry scan ignores WHO!=2 covers and passes entry.data[CONF_MAC] to parse_unique_id."""
    entry_eui64 = "00:03:50:00:00:01:02:cc"
    gw_eui64 = "00:03:50:00:00:01:02:dd"
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: entry_eui64}, unique_id=entry_eui64)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    gw = _make_gateway(entry, mac=gw_eui64, via_device_id=None)
    gw.is_zigbee_address_family = True
    gw.address_family = "zigbee"
    gw.zigbee_inventory = None

    runtime = MyHOMERuntimeData(gateway=gw)
    entry.runtime_data = runtime

    zb_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{gw_eui64}-zigbee-7000903")},
        name="ZigBee 7000903",
    )
    u1_reg = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gw_eui64}-2-700090301#9",
        suggested_object_id="zb_timed_u1",
        config_entry=entry,
        device_id=zb_dev.id,
    )
    # Non-WHO=2 sibling (WHO=1 impulse cover on the same ZigBee device) MUST NOT be counted as a timed WHO=2 cover
    ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gw_eui64}-1-700090302#9",
        suggested_object_id="zb_impulse_u2",
        config_entry=entry,
        device_id=zb_dev.id,
    )

    c1 = _make_cover(hass, gw, device_id="700090301#9", where="700090301#9", name="ZigBee 7000903")
    c1.hass = hass
    c1.entity_id = u1_reg.entity_id
    c1.device_entry = zb_dev
    runtime.entities["cover"] = {"700090301#9": c1}

    c1._sync_device_configuration_url()
    assert dev_reg.async_get(zb_dev.id).configuration_url == panel_cover_calibration_url(
        entry.entry_id, u1_reg.entity_id
    )

    # Sibling WHO=2 cover registered under entry.data[CONF_MAC] (not gateway.mac)
    u3_reg = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{entry_eui64}-2-700090303#9",
        suggested_object_id="zb_entry_mac_u3",
        config_entry=entry,
        device_id=zb_dev.id,
    )
    # Without explicit simple config -> parsed via entry_mac as WHO=2 -> >1 timed units -> tab=calibration
    c1._sync_device_configuration_url()
    assert dev_reg.async_get(zb_dev.id).configuration_url == panel_calibration_url(entry.entry_id)

    # Configured as explicit simple under dev_key "700090303#9" -> entry_mac strips prefix so dev_key matches -> excluded!
    runtime.platforms["cover"] = {"700090303#9": {"strategy": "simple"}}
    c1._sync_device_configuration_url()
    assert dev_reg.async_get(zb_dev.id).configuration_url == panel_cover_calibration_url(
        entry.entry_id, u1_reg.entity_id
    )
    assert u3_reg.entity_id not in c1._shared_zigbee_timed_entity_ids(entry)

    # Legacy unique_id without WHO segment ({entry_eui64}-700090304#9) defaults to WHO=2 and is counted
    ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{entry_eui64}-700090304#9",
        suggested_object_id="zb_legacy_u4",
        config_entry=entry,
        device_id=zb_dev.id,
    )
    c1._sync_device_configuration_url()
    assert dev_reg.async_get(zb_dev.id).configuration_url == panel_calibration_url(entry.entry_id)


async def test_multi_unit_openzigbee_disabled_unit_preserves_enabled_configuration_url(
    hass: HomeAssistant,
) -> None:
    """Real HA EntityPlatform.async_add_entities must not let a disabled ZigBee sibling overwrite or wipe configuration_url."""
    eui64 = "00:03:50:00:00:01:02:ee"
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: eui64}, unique_id=eui64)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    gw_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, eui64)},
        name="Legrand 3578",
    )
    gw = _make_gateway(entry, mac=eui64, via_device_id=gw_dev.id)
    gw.is_zigbee_address_family = True
    gw.address_family = "zigbee"
    gw.zigbee_inventory = None

    runtime = MyHOMERuntimeData(gateway=gw)
    entry.runtime_data = runtime

    zb_dev = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{eui64}-zigbee-7000802")},
        name="ZigBee 7000802",
        configuration_url=panel_calibration_url(entry.entry_id),
    )
    u1_reg = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{eui64}-2-700080201#9",
        suggested_object_id="zb_u1",
        config_entry=entry,
        device_id=zb_dev.id,
    )
    u2_reg = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{eui64}-2-700080202#9",
        suggested_object_id="zb_u2",
        config_entry=entry,
        device_id=zb_dev.id,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    expected_u1_url = panel_cover_calibration_url(entry.entry_id, u1_reg.entity_id)

    def _new_platform() -> EntityPlatform:
        plat = EntityPlatform(
            hass=hass,
            logger=logging.getLogger(__name__),
            domain="cover",
            platform_name=DOMAIN,
            platform=cover_platform,
            scan_interval=timedelta(seconds=30),
            entity_namespace=None,
        )
        plat.config_entry = entry
        return plat

    # 1. Unit 1 enabled timed + Unit 2 disabled timed -> [c1, c2] narrows from tab=calibration to cover.zb_u1 (never cover.zb_u2)
    c1 = _make_cover(hass, gw, device_id="700080201#9", where="700080201#9", name="ZigBee 7000802")
    c2 = _make_cover(hass, gw, device_id="700080202#9", where="700080202#9", name="ZigBee 7000802")
    assert "configuration_url" not in device_info_to_dict(c2.device_info)
    assert device_info_to_dict(c2.device_info)["via_device_id"] == gw_dev.id
    assert c2._panel_calibration_url() == expected_u1_url
    plat1 = _new_platform()
    await plat1.async_add_entities([c1, c2])
    await hass.async_block_till_done()
    assert dev_reg.async_get(zb_dev.id).configuration_url == expected_u1_url
    assert c2.hass is None  # disabled entity aborted before async_added_to_hass
    await plat1.async_reset()
    runtime.entities["cover"].clear()

    # 2. Reverse order [c2, c1] and without via_device_id -> still resolves to cover.zb_u1
    gw_no_via = _make_gateway(entry, mac=eui64, via_device_id=None)
    gw_no_via.is_zigbee_address_family = True
    gw_no_via.address_family = "zigbee"
    gw_no_via.zigbee_inventory = None
    c1_rev = _make_cover(hass, gw_no_via, device_id="700080201#9", where="700080201#9", name="ZigBee 7000802")
    c2_rev = _make_cover(hass, gw_no_via, device_id="700080202#9", where="700080202#9", name="ZigBee 7000802")
    c2_rev_info = device_info_to_dict(c2_rev.device_info)
    assert "configuration_url" not in c2_rev_info
    assert "via_device_id" not in c2_rev_info
    # Direct registry_entry check branch on _is_registry_disabled
    c2_rev.registry_entry = u2_reg
    assert c2_rev._is_registry_disabled() is True
    c2_rev.registry_entry = None
    plat2 = _new_platform()
    await plat2.async_add_entities([c2_rev, c1_rev])
    await hass.async_block_till_done()
    assert dev_reg.async_get(zb_dev.id).configuration_url == expected_u1_url
    await plat2.async_reset()
    runtime.entities["cover"].clear()

    # 3. Unit 1 enabled timed + Unit 2 disabled strategy="simple" -> never wipes zb_dev.configuration_url to None
    c1_s = _make_cover(hass, gw, device_id="700080201#9", where="700080201#9", name="ZigBee 7000802")
    c2_s = _make_cover(
        hass, gw, device_id="700080202#9", where="700080202#9", name="ZigBee 7000802", strategy_name="simple"
    )
    assert "configuration_url" not in device_info_to_dict(c2_s.device_info)
    plat3 = _new_platform()
    await plat3.async_add_entities([c1_s, c2_s])
    await hass.async_block_till_done()
    assert dev_reg.async_get(zb_dev.id).configuration_url == expected_u1_url
    await plat3.async_reset()
    runtime.entities["cover"].clear()

    # 4. Unit 1 enabled timed + Unit 2 disabled advanced=True -> never wipes zb_dev.configuration_url to None
    c1_a = _make_cover(hass, gw, device_id="700080201#9", where="700080201#9", name="ZigBee 7000802")
    c2_a = _make_cover(
        hass, gw, device_id="700080202#9", where="700080202#9", name="ZigBee 7000802", advanced=True
    )
    assert "configuration_url" not in device_info_to_dict(c2_a.device_info)
    plat4 = _new_platform()
    await plat4.async_add_entities([c1_a, c2_a])
    await hass.async_block_till_done()
    assert dev_reg.async_get(zb_dev.id).configuration_url == expected_u1_url
    await plat4.async_reset()
    runtime.entities["cover"].clear()

    # 5. Re-enable Unit 2 as strategy="simple": even during __init__ (device_entry=None, runtime.entities empty),
    # dr.async_get(hass) lookup finds zb_dev and preserves Unit 1's URL without transiently writing None
    ent_reg.async_update_entity(u2_reg.entity_id, disabled_by=None)
    runtime.platforms["cover"] = {"700080202#9": {"strategy": "simple"}}
    c2_enabled_simple = _make_cover(
        hass, gw, device_id="700080202#9", where="700080202#9", name="ZigBee 7000802", strategy_name="simple"
    )
    assert device_info_to_dict(c2_enabled_simple.device_info)["configuration_url"] == expected_u1_url

    # 6. Brand-new unregistered ZigBee cover is not considered disabled and omits configuration_url until registered
    c_new_zb = _make_cover(hass, gw, device_id="700089901#9", where="700089901#9", name="ZigBee 7000899")
    assert c_new_zb._is_registry_disabled() is False
    assert "configuration_url" not in device_info_to_dict(c_new_zb.device_info)


async def test_repairs_cutoff_flows_deep_link_to_cover_and_fallback_when_entity_id_missing(
    hass: HomeAssistant,
) -> None:
    """Cutoff repair flows link directly to that cover's Calibration view, or gateway overview when entity_id is absent."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    gw_dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, MAC)},
        name="F454",
    )
    gw = _make_gateway(entry, via_device_id=gw_dev.id)
    cover = _make_cover(hass, gw, device_id="21", where="21", name="Living Shutter")
    runtime = MyHOMERuntimeData(gateway=gw)
    runtime.entities["cover"] = {"21": cover}
    entry.runtime_data = runtime

    ent_reg = er.async_get(hass)
    cov_reg = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{MAC}-2-21", suggested_object_id="living_shutter", config_entry=entry
    )
    cover.entity_id = cov_reg.entity_id

    # 1. Runtime cutoff repair with registered entity_id -> cover deep-link
    flow_runtime = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21",
        {"entry_id": entry.entry_id, "device_id": "21", "entity_id": cov_reg.entity_id, "name": "Living Shutter", "limit": 60, "seconds": 61.0},
    )
    flow_runtime.hass = hass
    res_runtime = await flow_runtime.async_step_init()
    assert res_runtime["description_placeholders"]["panel_url"] == panel_cover_calibration_path(
        entry.entry_id, cov_reg.entity_id
    )

    # 2. Legacy cutoff repair with registered entity_id -> cover deep-link
    flow_legacy = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_21",
        {"entry_id": entry.entry_id, "device_id": "21", "entity_id": cov_reg.entity_id, "name": "Living Shutter", "down": 61.0, "up": 61.0},
    )
    flow_legacy.hass = hass
    res_legacy = await flow_legacy.async_step_init()
    assert res_legacy["description_placeholders"]["panel_url"] == panel_cover_calibration_path(
        entry.entry_id, cov_reg.entity_id
    )

    # 3. Runtime cover without entity_id (not in registry) -> falls back to gateway panel path
    cover.entity_id = None
    ent_reg.async_remove(cov_reg.entity_id)
    flow_fallback = await async_create_fix_flow(
        hass,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21",
        {"entry_id": entry.entry_id, "device_id": "21", "name": "Living Shutter", "limit": 60, "seconds": 61.0},
    )
    flow_fallback.hass = hass
    res_fallback = await flow_fallback.async_step_init()
    assert res_fallback["description_placeholders"]["panel_url"] == panel_gateway_path(entry.entry_id)


def _repairs_flow_manager(hass: HomeAssistant) -> Any:
    """Return HA's RepairsFlowManager across HA <=2026.10 (dict) and >=2026.12 (RepairsData / helper)."""
    helper = getattr(ha_repairs, "repairs_flow_manager", None)
    if callable(helper):
        return helper(hass)
    repairs_data = hass.data["repairs"]
    if isinstance(repairs_data, dict):
        return repairs_data["flow_manager"]
    return repairs_data.flow_manager


async def test_repairs_flow_manager_cutoff_and_legacy_deep_links_end_to_end(
    hass: HomeAssistant,
) -> None:
    """Real HA RepairsFlowManager serves Markdown-safe /myhome?... cutoff deep-links across all locales and clears on panel save."""
    hass.config.components.add(DOMAIN)
    assert await async_setup_component(hass, "repairs", {})
    flow_mgr = _repairs_flow_manager(hass)
    issue_reg = ir.async_get(hass)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: MAC},
        unique_id=MAC,
        state=ConfigEntryState.LOADED,
    )
    entry.add_to_hass(hass)
    eui64 = "00:03:50:00:00:01:02:bb"
    entry_zb = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: eui64},
        unique_id=eui64,
        state=ConfigEntryState.LOADED,
    )
    entry_zb.add_to_hass(hass)
    try:
        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)
        gw_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, MAC)},
            name="F454",
        )
        gw = _make_gateway(entry, via_device_id=gw_dev.id)

        gw_zb = _make_gateway(entry_zb, mac=eui64, via_device_id=None)
        gw_zb.is_zigbee_address_family = True
        gw_zb.address_family = "zigbee"
        gw_zb.zigbee_inventory = None

        # Standard SCS cover (runtime cutoff), routed SCS cover (legacy cutoff), and multi-unit OpenZigBee shutter
        cover_scs = _make_cover(hass, gw, device_id="21", where="21", name="Living Shutter")
        cover_routed = _make_cover(
            hass, gw, device_id="22#4#02", where="22", interface="02", name="Kitchen Shutter"
        )
        cover_zb_u1 = _make_cover(
            hass, gw_zb, device_id="700080201#9", where="700080201#9", name="ZigBee Unit 1"
        )
        cover_zb_u2 = _make_cover(
            hass, gw_zb, device_id="700080202#9", where="700080202#9", name="ZigBee Unit 2"
        )
        runtime = MyHOMERuntimeData(gateway=gw)
        runtime.entities["cover"] = {
            "21": cover_scs,
            "22#4#02": cover_routed,
        }
        entry.runtime_data = runtime
        runtime_zb = MyHOMERuntimeData(gateway=gw_zb)
        runtime_zb.entities["cover"] = {
            "700080201#9": cover_zb_u1,
            "700080202#9": cover_zb_u2,
        }
        entry_zb.runtime_data = runtime_zb

        reg_scs = ent_reg.async_get_or_create(
            "cover", DOMAIN, f"{MAC}-2-21", suggested_object_id="living_shutter", config_entry=entry
        )
        reg_routed = ent_reg.async_get_or_create(
            "cover", DOMAIN, f"{MAC}-2-22#4#02", suggested_object_id="kitchen_shutter", config_entry=entry
        )
        zb_dev = dev_reg.async_get_or_create(
            config_entry_id=entry_zb.entry_id,
            identifiers={(DOMAIN, f"{eui64}-zigbee-7000802")},
            name="ZigBee Shutter",
        )
        reg_zb_u1 = ent_reg.async_get_or_create(
            "cover",
            DOMAIN,
            f"{eui64}-2-700080201#9",
            suggested_object_id="zigbee_unit_1",
            config_entry=entry_zb,
            device_id=zb_dev.id,
        )
        reg_zb_u2 = ent_reg.async_get_or_create(
            "cover",
            DOMAIN,
            f"{eui64}-2-700080202#9",
            suggested_object_id="zigbee_unit_2",
            config_entry=entry_zb,
            device_id=zb_dev.id,
        )
        cover_scs.entity_id = reg_scs.entity_id
        cover_routed.entity_id = reg_routed.entity_id
        cover_zb_u1.entity_id = reg_zb_u1.entity_id
        cover_zb_u1.device_entry = zb_dev
        cover_zb_u2.entity_id = reg_zb_u2.entity_id
        cover_zb_u2.device_entry = zb_dev
        cover_zb_u1._sync_device_configuration_url()
        # Multi-unit ZigBee device Visit links to Calibration list, whereas per-unit Repair deep-links directly to that unit
        assert dev_reg.async_get(zb_dev.id).configuration_url == panel_calibration_url(
            entry_zb.entry_id
        )

        async_create_cover_cutoff_issue(
            hass, entry.entry_id, "21", reg_scs.entity_id, "Living Shutter", 60.0, 60.9
        )
        async_sync_legacy_cover_cutoff_issues(
            hass,
            entry.entry_id,
            [
                {
                    "device_id": "22#4#02",
                    "entity_id": reg_routed.entity_id,
                    "name": "Kitchen Shutter",
                    "down": 60.9,
                    "up": 61.0,
                },
            ],
        )
        async_sync_legacy_cover_cutoff_issues(
            hass,
            entry_zb.entry_id,
            [
                {
                    "device_id": "700080201#9",
                    "entity_id": reg_zb_u1.entity_id,
                    "name": "ZigBee Unit 1",
                    "down": 60.8,
                    "up": 61.1,
                },
            ],
        )

        comp_root = Path(__file__).resolve().parent.parent / "custom_components" / "myhome"
        locale_files = [
            comp_root / "strings.json",
            comp_root / "translations" / "en.json",
            comp_root / "translations" / "fr.json",
            comp_root / "translations" / "it.json",
            comp_root / "translations" / "nl.json",
        ]
        locale_data = {p.name: json.loads(p.read_text(encoding="utf-8")) for p in locale_files}

        cases = [
            (
                entry.entry_id,
                f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21",
                ISSUE_COVER_CALIBRATION_CUTOFF,
                reg_scs.entity_id,
                cover_scs,
                0,
            ),
            (
                entry.entry_id,
                f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_22_4_02",
                ISSUE_COVER_LEGACY_CUTOFF,
                reg_routed.entity_id,
                cover_routed,
                1,
            ),
            (
                entry_zb.entry_id,
                f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry_zb.entry_id}_700080201_9",
                ISSUE_COVER_LEGACY_CUTOFF,
                reg_zb_u1.entity_id,
                cover_zb_u1,
                0,
            ),
        ]

        for target_entry_id, issue_id, translation_key, expected_entity_id, cover, _rev in cases:
            issue = issue_reg.async_get_issue(DOMAIN, issue_id)
            assert issue is not None and issue.is_fixable

            # Run through the real HA RepairsFlowManager (injects {"issue_id": issue_id} into async_step_init)
            step = await flow_mgr.async_init(DOMAIN, context={"issue_id": issue_id})
            assert step["type"] == FlowResultType.MENU
            assert step["step_id"] == "init"
            flow_id = step["flow_id"]
            assert isinstance(flow_id, str) and flow_id

            panel_url = step["description_placeholders"]["panel_url"]
            assert panel_url == panel_cover_calibration_path(target_entry_id, expected_entity_id)
            # Must be root-relative /myhome?... (HA ha-markdown filterXSS strips homeassistant:// schemes)
            assert panel_url.startswith("/myhome?")
            assert not panel_url.startswith("homeassistant://")

            parsed = urlsplit(panel_url)
            assert parsed.path == "/myhome"
            assert parse_qs(parsed.query) == {
                "entry_id": [target_entry_id],
                "tab": ["calibration"],
                "cover": [expected_entity_id],
            }

            # Verify real HA frontend mergePlaceholders(issue, step) interpolation across strings.json + all translations
            merged = {
                **(issue.translation_placeholders or {}),
                **(step["description_placeholders"] or {}),
            }
            for locale_name, payload in locale_data.items():
                template = payload["issues"][translation_key]["fix_flow"]["step"]["init"]["description"]
                rendered = template.format(**merged)
                assert not re.search(r"\{[a-z_]+\}", rendered), f"Unresolved placeholder in {locale_name}: {rendered}"
                links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", rendered)
                assert links == [panel_url], f"Unexpected Markdown link in {locale_name}: {links}"

            # Simulate HA dialog-data-entry-flow._dialogClosed() DELETE /api/repairs/issues/fix/{flow_id} on link click
            flow_mgr.async_abort(flow_id)
            assert not any(p["flow_id"] == flow_id for p in flow_mgr.async_progress())
            assert getattr(cover, "_manual_timing_owner", None) is None
            # Clicking away to the panel leaves the issue active until calibration is saved
            assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None

        # Completing calibration via the MyHOME panel backend auto-clears both runtime and legacy cutoff issues
        for cover in (cover_scs, cover_routed, cover_zb_u1):
            cover.async_write_ha_state = MagicMock()
            await bind_cover(hass, cover)

        for idx, (target_entry_id, issue_id, _tkey, entity_id, _cover, rev) in enumerate(cases):
            await write_profile(
                hass,
                {
                    "entry_id": target_entry_id,
                    "entity_id": entity_id,
                    "revision": rev,
                    "action": "save",
                    "profile": {
                        "name": f"Calibrated {idx}",
                        "opening_time": 24.0,
                        "closing_time": 22.0,
                    },
                },
            )
            assert issue_reg.async_get_issue(DOMAIN, issue_id) is None
    finally:
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        entry_zb.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_repairs_cutoff_deep_link_tracks_renamed_cover_entity_id(
    hass: HomeAssistant,
) -> None:
    """Renaming a cover entity after cutoff issue creation updates the Repairs panel_url to the live entity_id."""
    hass.config.components.add(DOMAIN)
    assert await async_setup_component(hass, "repairs", {})
    flow_mgr = _repairs_flow_manager(hass)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: MAC},
        unique_id=MAC,
        state=ConfigEntryState.LOADED,
    )
    entry.add_to_hass(hass)
    try:
        gw_dev = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, MAC)},
            name="F454",
        )
        gw = _make_gateway(entry, via_device_id=gw_dev.id)
        cover = _make_cover(hass, gw, device_id="21", where="21", name="Old Shutter")
        runtime = MyHOMERuntimeData(gateway=gw)
        runtime.entities["cover"] = {"21": cover}
        entry.runtime_data = runtime

        ent_reg = er.async_get(hass)
        cov_reg = ent_reg.async_get_or_create(
            "cover", DOMAIN, f"{MAC}-2-21", suggested_object_id="old_shutter", config_entry=entry
        )
        cover.entity_id = cov_reg.entity_id

        # Cutoff issue records the original entity_id at creation time
        async_create_cover_cutoff_issue(
            hass, entry.entry_id, "21", cov_reg.entity_id, "Old Shutter", 60.0, 60.8
        )
        issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21"

        # User renames the cover entity in Home Assistant before opening the Repair dialog
        renamed = ent_reg.async_update_entity(cov_reg.entity_id, new_entity_id="cover.renamed_shutter")
        cover.entity_id = renamed.entity_id

        step = await flow_mgr.async_init(DOMAIN, context={"issue_id": issue_id})
        try:
            assert step["type"] == FlowResultType.MENU
            assert step["description_placeholders"]["panel_url"] == panel_cover_calibration_path(
                entry.entry_id, "cover.renamed_shutter"
            )
        finally:
            flow_mgr.async_abort(step["flow_id"])
    finally:
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_repairs_cutoff_deep_link_edge_cases_and_panel_clear_paths(
    hass: HomeAssistant,
) -> None:
    """Verify zero-padded legacy cutoff resolution, unavailable cover init menu link, and overrides/assign clear paths."""
    hass.config.components.add(DOMAIN)
    assert await async_setup_component(hass, "repairs", {})
    flow_mgr = _repairs_flow_manager(hass)
    issue_reg = ir.async_get(hass)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: MAC},
        unique_id=MAC,
        state=ConfigEntryState.LOADED,
    )
    entry.add_to_hass(hass)
    try:
        gw_dev = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, MAC)},
            name="F454",
        )
        gw = _make_gateway(entry, via_device_id=gw_dev.id)
        cover_padded = _make_cover(hass, gw, device_id="05", where="05", name="Padded Shutter")
        cover_offline = _make_cover(hass, gw, device_id="23", where="23", name="Offline Shutter")
        cover_follower = _make_cover(hass, gw, device_id="24", where="24", name="Follower Shutter")

        runtime = MyHOMERuntimeData(gateway=gw)
        runtime.entities["cover"] = {
            "05": cover_padded,
            "23": cover_offline,
            "24": cover_follower,
        }
        entry.runtime_data = runtime

        ent_reg = er.async_get(hass)
        reg_padded = ent_reg.async_get_or_create(
            "cover", DOMAIN, f"{MAC}-2-05", suggested_object_id="padded_shutter", config_entry=entry
        )
        reg_offline = ent_reg.async_get_or_create(
            "cover", DOMAIN, f"{MAC}-2-23", suggested_object_id="offline_shutter", config_entry=entry
        )
        reg_follower = ent_reg.async_get_or_create(
            "cover", DOMAIN, f"{MAC}-2-24", suggested_object_id="follower_shutter", config_entry=entry
        )
        cover_padded.entity_id = reg_padded.entity_id
        cover_offline.entity_id = reg_offline.entity_id
        cover_follower.entity_id = reg_follower.entity_id

        # 1. Zero-padded legacy cutoff ("0005") resolves live canonical cover ("05")
        async_sync_legacy_cover_cutoff_issues(
            hass,
            entry.entry_id,
            [
                {
                    "device_id": "0005",
                    "entity_id": None,
                    "name": "Padded Shutter",
                    "down": 60.9,
                    "up": 61.0,
                }
            ],
        )
        padded_issue_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_0005"
        assert issue_reg.async_get_issue(DOMAIN, padded_issue_id) is not None

        step_padded = await flow_mgr.async_init(DOMAIN, context={"issue_id": padded_issue_id})
        try:
            assert step_padded["type"] == FlowResultType.MENU
            assert step_padded["description_placeholders"]["panel_url"] == panel_cover_calibration_path(
                entry.entry_id, reg_padded.entity_id
            )
        finally:
            flow_mgr.async_abort(step_padded["flow_id"])

        # 2. Temporarily unavailable cover still exposes the init menu panel_url; only live motion aborts
        gw.is_who_available = MagicMock(return_value=False)
        assert cover_offline.available is False
        async_create_cover_cutoff_issue(
            hass, entry.entry_id, "23", reg_offline.entity_id, "Offline Shutter", 60.0, 60.9
        )
        offline_issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_23"
        step_offline = await flow_mgr.async_init(DOMAIN, context={"issue_id": offline_issue_id})
        try:
            assert step_offline["type"] == FlowResultType.MENU
            assert step_offline["description_placeholders"]["panel_url"] == panel_cover_calibration_path(
                entry.entry_id, reg_offline.entity_id
            )
            ready = await flow_mgr.async_configure(
                step_offline["flow_id"], {"next_step_id": "timed_close_ready"}
            )
            assert ready["type"] == FlowResultType.FORM
            aborted = await flow_mgr.async_configure(step_offline["flow_id"], {})
            assert aborted["type"] == FlowResultType.ABORT
            assert aborted["reason"] == "cover_unavailable"
            assert issue_reg.async_get_issue(DOMAIN, offline_issue_id) is not None
        finally:
            gw.is_who_available = MagicMock(return_value=True)
            if any(p["flow_id"] == step_offline["flow_id"] for p in flow_mgr.async_progress()):
                flow_mgr.async_abort(step_offline["flow_id"])

        # 3. Bind covers and verify partial override keeps cutoff issue open, complete overrides clear it,
        #    and assigning an existing shared profile clears a second cutoff-flagged cover
        async_create_cover_cutoff_issue(
            hass, entry.entry_id, "24", reg_follower.entity_id, "Follower Shutter", 60.0, 60.8
        )
        follower_issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_24"
        for cover in (cover_padded, cover_offline, cover_follower):
            cover.async_write_ha_state = MagicMock()
            await bind_cover(hass, cover)

        # Partial single-direction override must NOT clear the cutoff issue
        snap1 = await write_profile(
            hass,
            {
                "entry_id": entry.entry_id,
                "entity_id": reg_offline.entity_id,
                "revision": 0,
                "action": "overrides",
                "overrides": {"opening": 24.0},
            },
        )
        assert issue_reg.async_get_issue(DOMAIN, offline_issue_id) is not None

        # Completing the opposite directional override auto-clears the cutoff issue
        snap2 = await write_profile(
            hass,
            {
                "entry_id": entry.entry_id,
                "entity_id": reg_offline.entity_id,
                "revision": snap1["revision"],
                "action": "overrides",
                "overrides": {"closing": 22.0},
            },
        )
        assert issue_reg.async_get_issue(DOMAIN, offline_issue_id) is None

        # Saving a profile on the zero-padded cover auto-clears the legacy 0005 cutoff issue
        snap3 = await write_profile(
            hass,
            {
                "entry_id": entry.entry_id,
                "entity_id": reg_padded.entity_id,
                "revision": snap2["revision"],
                "action": "save",
                "profile": {
                    "name": "Shared Standard",
                    "opening_time": 25.0,
                    "closing_time": 23.0,
                },
            },
        )
        assert issue_reg.async_get_issue(DOMAIN, padded_issue_id) is None
        shared_profile_id = snap3["profiles"][0]["id"]

        # Assigning the existing shared profile to cover_follower auto-clears its cutoff issue
        await write_profile(
            hass,
            {
                "entry_id": entry.entry_id,
                "entity_id": reg_follower.entity_id,
                "revision": snap3["revision"],
                "action": "assign",
                "profile_id": shared_profile_id,
            },
        )
        assert issue_reg.async_get_issue(DOMAIN, follower_issue_id) is None
    finally:
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_config_entry_setup_prunes_legacy_buttons_and_creates_only_who14(
    hass: HomeAssistant,
) -> None:
    """End-to-end config entry setup for button platform prunes retired buttons and creates only WHO=14 buttons."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Main",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: MAC,
            CONF_NAME: "F454",
        },
        unique_id=MAC,
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("cover", DOMAIN, f"{MAC}-2-21", suggested_object_id="shutter_21", config_entry=entry)
    old_cov_btn = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-2-21-calibrate", config_entry=entry)
    old_all_btn = ent_reg.async_get_or_create("button", DOMAIN, f"{MAC}-calibrate-all-covers", config_entry=entry)

    with (
        patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.PLATFORMS", [Platform.BUTTON]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    try:
        assert ent_reg.async_get(old_cov_btn.entity_id) is None
        assert ent_reg.async_get(old_all_btn.entity_id) is None
        remaining = [
            e.unique_id
            for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
            if e.domain == "button"
        ]
        assert sorted(remaining) == [f"{MAC}-2-21-disable", f"{MAC}-2-21-enable"]
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
