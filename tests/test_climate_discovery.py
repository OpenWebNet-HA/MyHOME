"""Unit tests for climate discovery, deferred confirmations and device removal guards."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import CONF_MAC, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import climate_discovery
from custom_components.myhome.climate_discovery import ZoneDiscovery
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.discovery import Address, DeviceContext
from tests.conftest import attach_runtime

MAC = "00:03:50:44:55:77"


def _make_zone_discovery(
    hass: HomeAssistant,
    entry: MockConfigEntry,
) -> ZoneDiscovery:
    """Build a minimal ZoneDiscovery bound to ``entry``."""
    gateway = MagicMock()
    gateway.mac = MAC
    gateway.device_registry_id = None
    runtime = attach_runtime(hass, entry, mac=MAC, gateway=gateway)
    runtime.platforms[Platform.CLIMATE] = {}
    runtime.platforms[Platform.SWITCH] = {}
    runtime.entities[Platform.SENSOR] = {}
    return ZoneDiscovery(
        hass,
        entry,
        runtime,
        build_zone=lambda _ctx, _cfg: MagicMock(),
    )


@pytest.mark.parametrize("build_master", [True, False])
async def test_deferred_confirmation_withdrawn(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, build_master: bool
) -> None:
    """Building the master cancels its timer. Pruning just the slot skips replay."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: MAC}, unique_id=MAC)
    entry.add_to_hass(hass)
    discovery = _make_zone_discovery(hass, entry)
    discovery.replay = MagicMock()
    monkeypatch.setattr(climate_discovery, "MASTER_DISCOVERY_GRACE", 0)
    pair = ("1", None)
    for raw in ("*#4*1#1*20*1##", "*#4*1*0*0200##"):
        assert not discovery.accept(DeviceContext(Address("1"), "4", message=OWNEvent.parse(raw)))
    task = discovery._deferred[pair]
    if build_master:
        discovery.build(DeviceContext(Address("#0#1"), "4"))
        assert pair not in discovery._deferred
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        discovery._drop_candidate_held(pair)
        await task
        assert list(discovery._held[pair]) == ["act:1"]
    assert pair not in discovery._deferred
    discovery.replay.assert_not_called()


def test_rehome_master_output_sensors_removes_sole_owner_device_only(
    hass: HomeAssistant,
) -> None:
    """_rehome_master_output_sensors removes empty sole-owner devices and spares foreign/composite ones."""
    myhome_entry = MockConfigEntry(
        domain=DOMAIN,
        title="MyHOME Gateway",
        data={CONF_MAC: MAC},
        unique_id=MAC,
        entry_id="myhome_climate_entry",
    )
    myhome_entry.add_to_hass(hass)
    foreign_entry = MockConfigEntry(
        domain="other_integration",
        title="Foreign Integration",
        entry_id="foreign_climate_entry",
    )
    foreign_entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    discovery = _make_zone_discovery(hass, myhome_entry)

    # 1. Sole-owner empty source device is removed cleanly after rehoming output sensor.
    own_src_dev = dev_reg.async_get_or_create(
        config_entry_id=myhome_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-1")},
        name="Zone 1",
    )
    out_sensor = ent_reg.async_get_or_create(
        Platform.SENSOR,
        DOMAIN,
        f"{MAC}-4-1#1-output-level",
        config_entry=myhome_entry,
        device_id=own_src_dev.id,
    )
    discovery._rehome_master_output_sensors(
        ent_reg, ("1", None), source_device_id=own_src_dev.id
    )
    assert dev_reg.async_get(own_src_dev.id) is None
    rehomed = ent_reg.async_get(out_sensor.entity_id)
    assert rehomed is not None
    assert rehomed.device_id != own_src_dev.id

    # 2. Foreign-owned source device is never removed even when empty.
    foreign_src_dev = dev_reg.async_get_or_create(
        config_entry_id=foreign_entry.entry_id,
        identifiers={("other_integration", "shared-zone-2")},
        name="Foreign Zone 2",
    )
    dev_reg.async_update_device(foreign_src_dev.id, name_by_user="Living Room")
    discovery._rehome_master_output_sensors(
        ent_reg,
        ("2", None),
        source_device_id=foreign_src_dev.id,
        hand_over_settings=True,
    )
    assert dev_reg.async_get(foreign_src_dev.id) is not None

    # 3. Pre-migration composite source device (is_composite_device=True) is never removed.
    composite_src = SimpleNamespace(
        id="composite-zone-3",
        is_composite_device=True,
        config_entry_id=myhome_entry.entry_id,
        name_by_user="Composite Zone 3",
        area_id=None,
    )
    real_async_get = dev_reg.async_get

    def _get_with_composite(device_id: str) -> Any:
        if device_id == composite_src.id:
            return composite_src
        return real_async_get(device_id)

    with (
        patch.object(dev_reg, "async_get", side_effect=_get_with_composite),
        patch.object(dev_reg, "async_remove_device", wraps=dev_reg.async_remove_device) as mock_rm,
    ):
        discovery._rehome_master_output_sensors(
            ent_reg,
            ("3", None),
            source_device_id=composite_src.id,
            hand_over_settings=True,
        )
    mock_rm.assert_not_called()


def test_correct_saved_central_address_removes_sole_owner_device_only(
    hass: HomeAssistant,
) -> None:
    """correct_saved_central_address removes empty sole-owner #0#0 devices and spares foreign/composite ones."""
    myhome_entry = MockConfigEntry(
        domain=DOMAIN,
        title="MyHOME Gateway",
        data={CONF_MAC: MAC},
        unique_id=MAC,
        entry_id="myhome_central_entry",
    )
    myhome_entry.add_to_hass(hass)
    foreign_entry = MockConfigEntry(
        domain="other_integration",
        title="Foreign Integration",
        entry_id="foreign_central_entry",
    )
    foreign_entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    discovery = _make_zone_discovery(hass, myhome_entry)

    # 1. Sole-owner duplicate #0#0 device is removed cleanly when #0 already exists.
    kept_dev = dev_reg.async_get_or_create(
        config_entry_id=myhome_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0")},
        name="Central Unit",
    )
    dup_own_dev = dev_reg.async_get_or_create(
        config_entry_id=myhome_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0#0")},
        name="Old Central Unit",
    )
    ent_reg.async_get_or_create(
        Platform.CLIMATE,
        DOMAIN,
        f"{MAC}-4-#0",
        config_entry=myhome_entry,
        device_id=kept_dev.id,
    )
    dup_ent = ent_reg.async_get_or_create(
        Platform.CLIMATE,
        DOMAIN,
        f"{MAC}-4-#0#0",
        config_entry=myhome_entry,
        device_id=dup_own_dev.id,
    )

    discovery.correct_saved_central_address()

    assert ent_reg.async_get(dup_ent.entity_id) is None
    assert dev_reg.async_get(dup_own_dev.id) is None
    assert dev_reg.async_get(kept_dev.id) is not None

    # 2. Foreign-owned duplicate device (on interface #4#01) is never removed.
    kept_iface_dev = dev_reg.async_get_or_create(
        config_entry_id=myhome_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0#4#01")},
        name="Central Unit I01",
    )
    foreign_dup_dev = dev_reg.async_get_or_create(
        config_entry_id=foreign_entry.entry_id,
        identifiers={("other_integration", "shared-central-01")},
        name="Foreign Central Device",
    )
    ent_reg.async_get_or_create(
        Platform.CLIMATE,
        DOMAIN,
        f"{MAC}-4-#0#4#01",
        config_entry=myhome_entry,
        device_id=kept_iface_dev.id,
    )
    ent_reg.async_get_or_create(
        Platform.CLIMATE,
        DOMAIN,
        f"{MAC}-4-#0#0#4#01",
        config_entry=myhome_entry,
        device_id=foreign_dup_dev.id,
    )

    discovery.correct_saved_central_address()

    assert dev_reg.async_get(foreign_dup_dev.id) is not None

    # 3. Composite duplicate device (on interface #4#02) is never removed.
    kept_iface2_dev = dev_reg.async_get_or_create(
        config_entry_id=myhome_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0#4#02")},
        name="Central Unit I02",
    )
    dup_own_dev2 = dev_reg.async_get_or_create(
        config_entry_id=myhome_entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-4-#0#0#4#02")},
        name="Composite Central Device",
    )
    ent_reg.async_get_or_create(
        Platform.CLIMATE,
        DOMAIN,
        f"{MAC}-4-#0#4#02",
        config_entry=myhome_entry,
        device_id=kept_iface2_dev.id,
    )
    ent_reg.async_get_or_create(
        Platform.CLIMATE,
        DOMAIN,
        f"{MAC}-4-#0#0#4#02",
        config_entry=myhome_entry,
        device_id=dup_own_dev2.id,
    )
    composite_proxy = SimpleNamespace(
        id=dup_own_dev2.id,
        is_composite_device=True,
        config_entry_id=myhome_entry.entry_id,
        name_by_user=None,
        area_id=None,
    )
    real_get = dev_reg.async_get

    def _get_composite(device_id: str) -> Any:
        if device_id == dup_own_dev2.id:
            return composite_proxy
        return real_get(device_id)

    with (
        patch.object(dev_reg, "async_get", side_effect=_get_composite),
        patch.object(dev_reg, "async_remove_device", wraps=dev_reg.async_remove_device) as mock_rm,
    ):
        discovery.correct_saved_central_address()

    mock_rm.assert_not_called()
    assert dev_reg.async_get(dup_own_dev2.id) is not None
