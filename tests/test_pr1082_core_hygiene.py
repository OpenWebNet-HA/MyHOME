"""Regression tests for PR #1082 core hygiene batch (M2, L1, L8, L9, L11)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import yaml
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import CONF_SERIAL_PORT, DOMAIN
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.migrate import (
    _device_for_identifier,
    migrate_canonical_point_addresses,
)
from custom_components.myhome.sensor import async_setup_entry as async_setup_sensor_entry

REPO_ROOT = Path(__file__).resolve().parents[1]
MAC = "00:03:50:aa:bb:cc"


def test_m2_bug_report_template_includes_3578_and_usb_serial() -> None:
    """Bug report template offers BTicino 3578 / Legrand 088328 and USB / Serial options (M2)."""
    tpl = yaml.safe_load(
        (REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text(encoding="utf-8")
    )
    fields = {item["id"]: item["attributes"] for item in tpl["body"] if "id" in item}
    model_opts = fields["gateway_model"]["options"]
    conn_opts = fields["connection_type"]["options"]
    assert any("3578" in opt and "088328" in opt for opt in model_opts)
    assert any("USB / Serial" in opt for opt in conn_opts)


def test_l8_illuminance_request_refused_respects_who1_tx_and_zigbee(hass: HomeAssistant) -> None:
    """illuminance_request_refused checks _who1_target()'s _profile_supports_who_tx(1) and ZigBee family (L8)."""
    f460_remote_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.168.1.50", CONF_PORT: 20000, CONF_MAC: MAC, CONF_NAME: "F460"},
        unique_id=MAC,
    )
    f460_remote_entry.add_to_hass(hass)
    f460_remote = MyHOMEGatewayHandler(hass, f460_remote_entry)
    assert f460_remote.illuminance_request_refused is True

    f460_local_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "127.0.0.1", CONF_PORT: 20000, CONF_MAC: "00:03:50:aa:bb:cd", CONF_NAME: "F460"},
        unique_id="00:03:50:aa:bb:cd",
    )
    f460_local_entry.add_to_hass(hass)
    f460_local = MyHOMEGatewayHandler(hass, f460_local_entry)
    assert f460_local.illuminance_request_refused is False

    zb_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SERIAL_PORT: "/dev/ttyUSB0",
            CONF_MAC: "00:04:74:00:00:01:02:03",
            CONF_NAME: "3578",
        },
        unique_id="00:04:74:00:00:01:02:03",
    )
    zb_entry.add_to_hass(hass)
    zb_gw = MyHOMEGatewayHandler(hass, zb_entry)
    try:
        assert zb_gw.illuminance_request_refused is True
    finally:
        if zb_gw.zigbee_inventory is not None:
            zb_gw.zigbee_inventory.cancel()

    f454_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.168.1.51", CONF_PORT: 20000, CONF_MAC: "00:03:50:aa:bb:ce", CONF_NAME: "F454"},
        unique_id="00:03:50:aa:bb:ce",
    )
    f454_entry.add_to_hass(hass)
    f454 = MyHOMEGatewayHandler(hass, f454_entry)
    assert f454.illuminance_request_refused is False
    # Delegating WHO 1 to the remote F460 makes illuminance_request_refused True on F454 too.
    with patch.object(f454, "_who1_target", return_value=f460_remote):
        assert f454.illuminance_request_refused is True


async def test_l9_sensor_motion_illuminance_probe_strips_mac_case_insensitively(
    hass: HomeAssistant,
) -> None:
    """Restored WHO 1 motion sensors with uppercase/legacy MAC prefixes queue DIM 6 probes; foreign/WHO 25 do not (L9)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.168.1.60", CONF_PORT: 20000, CONF_MAC: MAC, CONF_NAME: "F454"},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    # 1. Uppercase MAC prefix + WHO=1 motion
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC.upper()}-1-47-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    # 2. Legacy WHO-less uppercase MAC prefix motion
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC.upper()}-48-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    # 3. Foreign MAC prefix -> must be ignored
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        "00:03:50:ff:ff:ff-1-49-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )
    # 4. WHO=25 dry contact with motion device_class -> must be ignored
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{MAC}-25-205-motion",
        config_entry=entry,
        original_device_class=BinarySensorDeviceClass.MOTION,
    )

    sent_frames: list[str] = []

    async def _record_status(cmd: object) -> None:
        sent_frames.append(str(cmd))

    gateway = SimpleNamespace(
        mac=MAC,
        log_id=MAC,
        is_connected=True,
        available=True,
        illuminance_request_refused=False,
        is_zigbee_address_family=False,
        is_follower=False,
        delegated_whos=set(),
        delegated_away_whos=set(),
        send_status_request=AsyncMock(side_effect=_record_status),
        wait_initial_discovery=None,
    )
    entry.runtime_data = MyHOMERuntimeData(
        gateway=gateway,  # type: ignore[arg-type]
        platforms={"sensor": {}},
    )

    await async_setup_sensor_entry(hass, entry, lambda _entities: None)
    await hass.async_block_till_done()

    assert "*#1*47*6##" in sent_frames
    assert "*#1*48*6##" in sent_frames
    assert "*#1*49*6##" not in sent_frames
    assert "*#1*205*6##" not in sent_frames


def test_l11_recheck_who14_buttons_notifies_on_who18_and_primary_capabilities(
    hass: HomeAssistant,
) -> None:
    """_recheck_who14_buttons notifies availability when WHO 18 support drops on self or primary (L11)."""
    pri_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.168.1.70", CONF_PORT: 20000, CONF_MAC: MAC, CONF_NAME: "F454"},
        unique_id=MAC,
    )
    pri_entry.add_to_hass(hass)
    fol_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.168.1.71", CONF_PORT: 20000, CONF_MAC: "00:03:50:aa:bb:cf", CONF_NAME: "F454"},
        unique_id="00:03:50:aa:bb:cf",
    )
    fol_entry.add_to_hass(hass)

    primary = MyHOMEGatewayHandler(hass, pri_entry)
    follower = MyHOMEGatewayHandler(hass, fol_entry)
    primary._notify_availability = MagicMock()  # type: ignore[method-assign]
    follower._notify_availability = MagicMock()  # type: ignore[method-assign]

    with (
        patch("custom_components.myhome.button.prune_who14_lock_buttons", return_value=0),
        patch("custom_components.myhome.button.prune_who18_actuator_buttons", return_value=0),
        patch.object(type(follower), "_own_supports_who14_commands", True),
        patch.object(type(follower), "_own_supports_who18_actuator_commands", False),
        patch.object(type(follower), "is_follower", True),
        patch.object(follower, "_get_primary_gateway", return_value=primary),
        patch.object(type(primary), "supports_who14_commands", True),
        patch.object(type(primary), "supports_who18_actuator_commands", False),
    ):
        follower._recheck_who14_buttons()

    follower._notify_availability.assert_called_once()
    primary._notify_availability.assert_called_once()


def test_l11_migrate_prechecks_non_removable_collision_before_deleting_twin(
    hass: HomeAssistant,
) -> None:
    """Multi-identifier device migration skips cleanly without deleting removable twins when another target collides (L11)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.168.1.80", CONF_PORT: 20000, CONF_MAC: MAC, CONF_NAME: "F454"},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    area_reg = ar.async_get(hass)
    label_reg = lr.async_get(hass)
    kitchen = area_reg.async_create("Kitchen")
    lbl = label_reg.async_create("Important")

    # Device with 2 legacy identifiers: 1-0001 (-> 1-01) and 1-0002 (-> 1-02)
    multi = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-1-0001"), (DOMAIN, f"{MAC}-1-0002")},
        name="Legacy Multi",
    )
    # Twin 1 (removable, belongs only to entry) holds 1-01 with user customizations & entity
    twin_removable = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-1-01")},
        name="Removable Twin",
    )
    dev_reg.async_update_device(
        twin_removable.id,
        area_id=kitchen.id,
        name_by_user="Kitchen Custom",
        labels={lbl.label_id},
    )
    twin_ent = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{MAC}-1-01", config_entry=entry, device_id=twin_removable.id
    )
    # Twin 2 holds 1-02 and is a non-removable composite device on the same entry
    twin_composite = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-1-02")},
        name="Composite Twin",
    )
    composite_proxy = SimpleNamespace(
        id=twin_composite.id,
        identifiers=twin_composite.identifiers,
        is_composite_device=True,
        config_entry_id=entry.entry_id,
        area_id=None,
        name_by_user=None,
        labels=set(),
    )

    def _fake_device_for_ident(
        registry: dr.DeviceRegistry, cfg_entry: MockConfigEntry, identifier: tuple[str, str]
    ) -> object | None:
        if identifier == (DOMAIN, f"{MAC}-1-02"):
            return composite_proxy
        return _device_for_identifier(registry, cfg_entry, identifier)

    with (
        patch(
            "custom_components.myhome.migrate._device_for_identifier",
            side_effect=_fake_device_for_ident,
        ),
        patch.object(dev_reg, "async_remove_device", wraps=dev_reg.async_remove_device) as mock_rm,
        patch.object(dev_reg, "async_update_device", wraps=dev_reg.async_update_device) as mock_upd,
    ):
        migrate_canonical_point_addresses(hass, entry)

    # Pre-check aborts before deleting the removable twin or attempting any device update.
    mock_rm.assert_not_called()
    mock_upd.assert_not_called()
    surviving = dev_reg.async_get(twin_removable.id)
    assert surviving is not None
    assert surviving.id == twin_removable.id
    assert surviving.area_id == kitchen.id
    assert surviving.name_by_user == "Kitchen Custom"
    assert surviving.labels == {lbl.label_id}
    ent_after = ent_reg.async_get(twin_ent.entity_id)
    assert ent_after is not None and ent_after.device_id == twin_removable.id
    assert dev_reg.async_get(twin_composite.id) is not None
    multi_after = dev_reg.async_get(multi.id)
    assert multi_after is not None
    assert (DOMAIN, f"{MAC}-1-0001") in multi_after.identifiers
    assert (DOMAIN, f"{MAC}-1-0002") in multi_after.identifiers
