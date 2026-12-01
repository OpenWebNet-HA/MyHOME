"""Regression tests for PR #956 Slice A discovery, WHERE grammar, gateway, and topology audit fixes."""
# privacy-check: allow-samples - verifies exact ZigBee WHERE table from PR #956 audit
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from OWNd.message import (
    OWNAutomationCommand,
    OWNGatewayCommand,
    OWNLightingCommand,
    OWNLightingEvent,
    OWNMessage,
)
from OWNd.profiles import F454Profile, Legrand3578Profile
from pytest_homeassistant_custom_component.common import MockConfigEntry
from voluptuous import Invalid

from custom_components.myhome.actuator_lock import who1_poll_targets_entity
from custom_components.myhome.const import (
    CONF_BAUDRATE,
    CONF_BUS_TOPOLOGY,
    CONF_DELEGATED_WHOS,
    CONF_GATEWAY_ROLE,
    CONF_IGNORED_ADDRESSES,
    CONF_PRIMARY_GATEWAY,
    CONF_SERIAL_PORT,
    DOMAIN,
    ROLE_SECONDARY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.device_health import DeviceHealth
from custom_components.myhome.discovery import DeviceContext, PlatformDiscovery
from custom_components.myhome.gateway import KNOWN_GATEWAY_MODELS, MyHOMEGatewayHandler
from custom_components.myhome.gateway_resync import LightingResyncManager
from custom_components.myhome.light_group import MyHOMELightGroup
from custom_components.myhome.myhome_device import MyHOMEEntity
from custom_components.myhome.topology import (
    gateway_delegatable_whos,
    peer_handles_who,
    peer_handles_who_tx,
)
from custom_components.myhome.typing_compat import device_info_to_dict
from custom_components.myhome.validate import General, Group, cover_schema, light_schema
from custom_components.myhome.where_grammar import effective_message_where
from tests.conftest import attach_runtime

TEST_EUI64 = "00:03:50:00:00:aa:bb:cc"
TEST_SCS_MAC = "00:03:50:00:aa:bb"


def _make_zb_gateway(mac: str = TEST_EUI64) -> MagicMock:
    profile = Legrand3578Profile("1.2.3")
    gw = MagicMock()
    gw.mac = mac
    gw.unique_id = mac
    gw.log_id = "[3578]"
    gw.profile = profile
    gw.is_zigbee_address_family = True
    gw.is_serial_transport = True
    gw.gateway = SimpleNamespace(profile=profile)
    gw.zigbee_inventory = None
    gw.device_registry_id = "gw-dev-1"
    gw.availability_signal = f"myhome_{mac}_availability"
    gw.available = True
    gw.send = AsyncMock(return_value=True)
    gw.send_status_request = AsyncMock(return_value=True)
    gw.sweep_active = False
    gw.initial_discovery_pending = False
    return gw


def test_critical_1_effective_message_where_contextless_zigbee_commands() -> None:
    """Verify all 6 outbound contextless commands in Critical #1 plus WHO 13 and SCS guards."""
    cases = [
        (OWNLightingCommand.switch_on("789309801#9"), "789309801#9", "789309801"),
        (OWNLightingCommand.switch_off("789309801#9"), "789309801#9", "789309801"),
        (OWNLightingCommand.status("0#01#9"), "0#01#9", "0"),
        (OWNLightingCommand.status("#1#9"), "#1#9", "#1"),
        (OWNAutomationCommand.raise_shutter("32818401#9"), "32818401#9", "32818401"),
        (OWNAutomationCommand.status("32818401#9"), "32818401#9", "32818401"),
        (OWNGatewayCommand.parse("*#13*789309800#9*66##"), "789309800#9", "789309800"),
    ]
    for cmd, expected_zb, expected_scs in cases:
        assert getattr(cmd, "is_zigbee", False) is False
        assert effective_message_where(cmd, address_family="zigbee") == expected_zb
        assert effective_message_where(cmd) == expected_scs
        assert effective_message_where(cmd, address_family="scs") == expected_scs

    # Pre-joined where string without where_param also resolves cleanly under zigbee
    stub_prejoined = SimpleNamespace(who=1, where="789309801#9", where_param=[])
    assert effective_message_where(stub_prejoined, address_family="zigbee") == "789309801#9"

    # Wired SCS #9 and F422 11#4#09 stay "#9" and "11" even under address_family="zigbee"
    scs_grp9 = OWNLightingCommand.switch_on("#9")
    scs_routed = OWNMessage.parse("*1*1*11#4#09##")
    who4_act = OWNMessage.parse("*4*1*012#9##")
    assert effective_message_where(scs_grp9, address_family="zigbee") == "#9"
    assert effective_message_where(scs_routed, address_family="zigbee") == "11"
    assert effective_message_where(who4_act, address_family="zigbee") == "012"


def test_critical_1_who1_poll_targets_entity_contextless_zigbee(hass: HomeAssistant) -> None:
    """who1_poll_targets_entity matches outbound contextless ZigBee broadcasts, groups, and unicast."""
    gw = _make_zb_gateway()
    gw._resync_manager = SimpleNamespace(group_members={"#1#9": {"789309801#9"}})

    unit1 = SimpleNamespace(
        _is_zigbee=True,
        _where="789309801#9",
        _zb_parts=("7893098", "01"),
        _interface=None,
        _gateway_handler=gw,
    )
    unit2_no_parts = SimpleNamespace(
        _is_zigbee=False,
        _where="789309802#9",
        _zb_parts=None,
        _interface=None,
        _gateway_handler=gw,
    )
    other_node = SimpleNamespace(
        _is_zigbee=True,
        _where="32818401#9",
        _zb_parts=("328184", "01"),
        _interface=None,
        _gateway_handler=gw,
    )
    zb_grp = MyHOMELightGroup(
        hass=hass,
        name="ZigBee Group 1",
        device_id="#1#9",
        group=1,
        gateway=gw,
        members=["789309801#9"],
        dimmable=False,
        color_temp=False,
        rgb=False,
        hs=False,
        raw_where="#1#9",
    )

    # 1. General ZigBee broadcasts (0#00#9 and 0#9) match all ZigBee units & groups
    for bcast_w in ("0#00#9", "0#9"):
        poll = OWNLightingCommand.status(bcast_w)
        assert who1_poll_targets_entity(unit1, poll) is True
        assert who1_poll_targets_entity(unit2_no_parts, poll) is True
        assert who1_poll_targets_entity(zb_grp, poll) is True

    # 2. Unit-scoped broadcast 0#01#9 matches ONLY unit 01, NOT unit 02 or group #1#9
    poll_u1 = OWNLightingCommand.status("0#01#9")
    assert who1_poll_targets_entity(unit1, poll_u1) is True
    assert who1_poll_targets_entity(unit2_no_parts, poll_u1) is False
    assert who1_poll_targets_entity(other_node, poll_u1) is True
    assert who1_poll_targets_entity(zb_grp, poll_u1) is False

    # 3. ZigBee group #1#9 matches group #1#9 itself and member unit1, NOT unit2
    poll_grp = OWNLightingCommand.status("#1#9")
    assert who1_poll_targets_entity(zb_grp, poll_grp) is True
    assert who1_poll_targets_entity(unit1, poll_grp) is True
    assert who1_poll_targets_entity(unit2_no_parts, poll_grp) is False

    # 4. Unicast <ADDR><UNIT>#9 and product-wide <ADDR>00#9
    poll_ptp_u1 = OWNLightingCommand.status("789309801#9")
    poll_ptp_all = OWNLightingCommand.status("789309800#9")
    assert who1_poll_targets_entity(unit1, poll_ptp_u1) is True
    assert who1_poll_targets_entity(unit2_no_parts, poll_ptp_u1) is False
    assert who1_poll_targets_entity(zb_grp, poll_ptp_u1) is False
    assert who1_poll_targets_entity(unit1, poll_ptp_all) is True
    assert who1_poll_targets_entity(unit2_no_parts, poll_ptp_all) is True
    assert who1_poll_targets_entity(other_node, poll_ptp_all) is False

    # 5. Non-matching SCS / routed frames return False cleanly on ZigBee entities
    assert who1_poll_targets_entity(unit1, OWNLightingCommand.status("#9")) is False
    assert who1_poll_targets_entity(unit1, OWNLightingCommand.status("11#4#09")) is False


async def test_high_3_discovery_pending_entity_not_evicted_by_concurrent_remove(
    hass: HomeAssistant,
) -> None:
    """In-flight newly created entities stay in self.known across unrelated/concurrent removals."""
    gw = _make_zb_gateway()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: TEST_EUI64}, unique_id=TEST_EUI64)
    entry.add_to_hass(hass)
    runtime = attach_runtime(hass, entry, TEST_EUI64, gw)
    ent_reg = er.async_get(hass)

    # Pre-register an unrelated ghost entity and a genuine pre-existing entity
    ghost_reg = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{TEST_EUI64}-1-900000101#9", config_entry=entry
    )
    other_sensor = ent_reg.async_get_or_create(
        "sensor", "other_domain", "unrelated-uid"
    )

    pending_batches: list[list[MyHOMEEntity]] = []

    def _deferred_add(entities: list[MyHOMEEntity]) -> None:
        pending_batches.append(list(entities))

    def _build(ctx: DeviceContext) -> MyHOMEEntity:
        return MyHOMEEntity(
            hass=hass,
            name=f"Light {ctx.suffix}",
            platform="light",
            device_id=ctx.key,
            who="1",
            where=ctx.address.where,
            manufacturer="Legrand / BTicino",
            model="ON/OFF Switch",
            gateway=gw,
        )

    runtime.platforms["light"] = {}
    disc = PlatformDiscovery(
        hass,
        entry,
        _deferred_add,
        platform="light",
        who="1",
        event_type=OWNLightingEvent,
        build=_build,
    )
    restored = disc.start()
    assert len(restored) == 1
    assert "900000101#9" in disc.known
    assert runtime.router.subscribers("1", "900000101#9") == 1

    # Unit 1 arrives and is created synchronously, while async_add_entities is still in-flight!
    runtime.platforms["light"]["700559601#9"] = {"where": "700559601#9"}
    disc._on_reconfigure("light")
    assert len(pending_batches) == 2
    assert [e.unique_id for e in pending_batches[-1]] == [f"{TEST_EUI64}-1-700559601#9"]
    assert "700559601#9" in disc.known
    assert runtime.router.subscribers("1", "700559601#9") == 1

    # Before Unit 1 reaches EntityRegistry, remove BOTH an unrelated domain entity AND
    # the restored ghost light entity on this platform!
    ent_reg.async_remove(other_sensor.entity_id)
    ent_reg.async_remove(ghost_reg.entity_id)
    await hass.async_block_till_done()

    # Ghost entity WAS in EntityRegistry -> evicted cleanly along with its router subscription!
    assert "900000101#9" not in disc.known
    assert runtime.router.subscribers("1", "900000101#9") == 0

    # In-flight Unit 1 was NOT in EntityRegistry yet -> MUST stay in known with 1 subscription!
    assert "700559601#9" in disc.known
    assert runtime.router.subscribers("1", "700559601#9") == 1

    # 32.5 ms later, Unit 2 arrives: _on_reconfigure MUST build ONLY Unit 2 (never duplicate Unit 1)!
    runtime.platforms["light"]["700559602#9"] = {"where": "700559602#9"}
    disc._on_reconfigure("light")
    assert [e.unique_id for e in pending_batches[-1]] == [f"{TEST_EUI64}-1-700559602#9"]
    assert runtime.router.subscribers("1", "700559601#9") == 1
    assert runtime.router.subscribers("1", "700559602#9") == 1

    # Non-dict event payload guard on _on_registry_updated
    disc._on_registry_updated(SimpleNamespace(data=None))

    # Once Unit 1 is registered in EntityRegistry (create event) and later deleted, it purges cleanly!
    u1_reg = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{TEST_EUI64}-1-700559601#9", config_entry=entry
    )
    await hass.async_block_till_done()
    assert f"{TEST_EUI64}-1-700559601#9" in disc._registered_unique_ids

    ent_reg.async_remove(u1_reg.entity_id)
    await hass.async_block_till_done()
    assert "700559601#9" not in disc.known
    assert runtime.router.subscribers("1", "700559601#9") == 0
    assert "700559602#9" in disc.known

    # Explicit removed_unique_id via async_on_registry_remove also purges an unregistered entity
    u2_entity = pending_batches[-1][0]
    await u2_entity.async_removed_from_registry()
    assert "700559602#9" not in disc.known
    assert runtime.router.subscribers("1", "700559602#9") == 0


def test_high_9_validate_rejects_zigbee_broadcasts_on_light_keeps_groups_and_cover() -> None:
    """light_schema rejects ZigBee broadcasts while Group() and cover_schema keep ZigBee scopes."""
    gen_strict = General(allow_zigbee=False)
    assert gen_strict("0") == "0"
    for zb_bcast in ("0#00#9", "0#01#9", "0#9"):
        with pytest.raises(Invalid):
            gen_strict(zb_bcast)
        with pytest.raises(Invalid):
            light_schema({"bad": {"where": zb_bcast, "name": "Broadcast Light"}})
        assert (
            cover_schema({"ok": {"where": zb_bcast, "name": "Broadcast Cover"}})[
                f"2-{zb_bcast}"
            ]["where"]
            == zb_bcast
        )

    assert Group()("#1#9") == "#1#9"
    assert light_schema({"g": {"where": "#1#9", "name": "ZB Group"}})["1-#1#9"]["where"] == "#1#9"


def test_medium_myhome_device_preserves_yaml_name_and_entity_name_on_zigbee(
    hass: HomeAssistant,
) -> None:
    """Explicit YAML name and entity_name are honored on ZigBee actuators and sensors."""
    gw = _make_zb_gateway()

    # 1. Explicit YAML name + entity_name on ZigBee actuator
    named_light = MyHOMEEntity(
        hass=hass,
        name="Living Room Dimmer",
        platform="light",
        device_id="32818401#9",
        who="1",
        where="32818401#9",
        manufacturer="Legrand / BTicino",
        model="Dimmer",
        gateway=gw,
        entity_name="Left Gang",
    )
    assert named_light.device_info is not None
    assert device_info_to_dict(named_light.device_info)["name"] == "Living Room Dimmer"
    assert named_light._attr_name == "Left Gang"
    assert getattr(named_light, "_attr_translation_key", None) is None

    # 2. Explicit YAML name without entity_name keeps "Unit N" translation_key
    yaml_no_ent_name = MyHOMEEntity(
        hass=hass,
        name="Living Room Dimmer",
        platform="light",
        device_id="32818402#9",
        who="1",
        where="32818402#9",
        manufacturer="Legrand / BTicino",
        model="Dimmer",
        gateway=gw,
    )
    assert yaml_no_ent_name.device_info is not None
    assert device_info_to_dict(yaml_no_ent_name.device_info)["name"] == "Living Room Dimmer"
    assert yaml_no_ent_name.translation_key == "zigbee_unit"
    assert yaml_no_ent_name._attr_translation_placeholders == {"unit": "2"}

    # 3. Default auto-generated name ("Light 32818401#9" or "") still uses "ZigBee <addr>"
    auto_light = MyHOMEEntity(
        hass=hass,
        name="",
        platform="light",
        device_id="32818401#9",
        who="1",
        where="32818401#9",
        manufacturer="Legrand / BTicino",
        model="Dimmer",
        gateway=gw,
    )
    assert auto_light.device_info is not None
    assert device_info_to_dict(auto_light.device_info)["name"] == "ZigBee 328184"

    # 4. ZigBee sensor (_name_from_device_class=True) honors explicit entity_name & default None
    class _ZbSensor(MyHOMEEntity):
        _name_from_device_class = True

    zb_sensor_named = _ZbSensor(
        hass=hass,
        name="Hallway PIR",
        platform="binary_sensor",
        device_id="32818401#9",
        who="1",
        where="32818401#9",
        manufacturer="Legrand / BTicino",
        model="Motion Sensor",
        gateway=gw,
        entity_name="Hallway PIR",
    )
    assert zb_sensor_named._attr_name == "Hallway PIR"

    zb_sensor_default = _ZbSensor(
        hass=hass,
        name="Motion Sensor 32818401#9",
        platform="binary_sensor",
        device_id="32818401#9",
        who="1",
        where="32818401#9",
        manufacturer="Legrand / BTicino",
        model="Motion Sensor",
        gateway=gw,
    )
    assert device_info_to_dict(zb_sensor_default.device_info)["name"] == "ZigBee 328184"
    assert getattr(zb_sensor_default, "_attr_translation_key", None) is None


def test_medium_gateway_3578_known_model_and_no_who14(hass: HomeAssistant) -> None:
    """3578 is in KNOWN_GATEWAY_MODELS and reports WHO 14 unsupported across gateway & topology."""
    assert "3578" in KNOWN_GATEWAY_MODELS
    assert 14 not in gateway_delegatable_whos("3578")
    assert 14 not in gateway_delegatable_whos("Legrand 3578")

    zb_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SERIAL_PORT: "/dev/ttyUSB0",
            CONF_BAUDRATE: 19200,
            CONF_MAC: TEST_EUI64,
            CONF_NAME: "3578",
            "firmware": "1.2.3",
        },
        unique_id=TEST_EUI64,
    )
    zb_entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, zb_entry)
    handler._available = True
    assert handler._model_key == "3578"
    assert handler.is_zigbee_address_family is True
    assert handler._own_supports_who14_commands is False
    assert handler.supports_who14_commands is False
    assert handler.is_who_available(14) is False
    assert peer_handles_who(handler, 14) is False
    assert peer_handles_who_tx(handler, 14) is False

    # Bare profile/flag peers also report False in peer_handles_who(peer, 14)
    assert peer_handles_who(SimpleNamespace(is_zigbee_address_family=True), 14) is False
    assert peer_handles_who(SimpleNamespace(profile=Legrand3578Profile()), 14) is False
    assert (
        peer_handles_who(SimpleNamespace(gateway=SimpleNamespace(profile=Legrand3578Profile())), 14)
        is False
    )
    assert peer_handles_who(SimpleNamespace(profile=F454Profile()), 14) is True

    # Unloaded 3578 secondary entry never counts as a pending WHO 14 secondary
    pri_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.10", "port": 20000, CONF_MAC: TEST_SCS_MAC, CONF_NAME: "F455"},
        unique_id=TEST_SCS_MAC,
    )
    pri_entry.add_to_hass(hass)
    sec_3578 = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: TEST_EUI64, CONF_NAME: "3578"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: TEST_SCS_MAC,
            CONF_DELEGATED_WHOS: [1],
        },
        unique_id="00:03:50:00:00:aa:bb:dd",
    )
    sec_3578.add_to_hass(hass)
    assert sec_3578.state is ConfigEntryState.NOT_LOADED
    pri_handler = MyHOMEGatewayHandler(hass, pri_entry)
    assert pri_handler._has_pending_who14_secondary() is False


def test_medium_gateway_resync_skips_ignored_and_disabled_zigbee_lights(
    hass: HomeAssistant,
) -> None:
    """_known_area_map excludes ignored and disabled ZigBee lights even when reachable in inventory."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: TEST_EUI64},
        options={CONF_IGNORED_ADDRESSES: ["1/700111101#9", "1/700444401#9"]},
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)
    gw = _make_zb_gateway()
    gw.hass = hass
    gw.config_entry = entry
    gw.is_follower = False
    gw.is_standby = False
    gw.zigbee_inventory = SimpleNamespace(
        products={
            "7001111": {"reachable": True},
            "7002222": {"reachable": True},
            "7003333": {"reachable": True},
        },
        is_reachable=lambda addr: True,
        reachable_light_wheres=lambda: [
            "700111101#9",  # ignored
            "700222201#9",  # disabled in EntityRegistry
            "700333301#9",  # enabled & active
        ],
    )

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "light",
        DOMAIN,
        f"{TEST_EUI64}-1-700222201#9",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    ent_reg.async_get_or_create(
        "light",
        DOMAIN,
        f"{TEST_EUI64}-1-700333301#9",
        config_entry=entry,
    )
    ent_reg.async_get_or_create(
        "light",
        DOMAIN,
        f"{TEST_EUI64}-1-700444401#9",
        config_entry=entry,
    )
    # Disabled light + enabled switch on same ZigBee unit stays eligible via enabled switch
    ent_reg.async_get_or_create(
        "light",
        DOMAIN,
        f"{TEST_EUI64}-1-700555501#9",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    ent_reg.async_get_or_create(
        "switch",
        DOMAIN,
        f"{TEST_EUI64}-1-700555501#9",
        config_entry=entry,
    )

    resync = LightingResyncManager(gw)
    area_map = resync._known_area_map()
    assert set(area_map.keys()) == {"700333301#9", "700555501#9"}


def test_low_device_health_ignores_zigbee_unit_and_general_broadcasts(
    hass: HomeAssistant,
) -> None:
    """_observe_lighting treats 0#01#9, 0#00#9, and 0#9 under ZigBee context as broadcasts."""
    zb = Legrand3578Profile()
    handler = SimpleNamespace(
        hass=hass,
        config_entry=SimpleNamespace(entry_id="zb_health_entry", options={}, data={}),
        name="Legrand 3578",
        log_id="[3578]",
        is_zigbee_address_family=True,
    )
    health = DeviceHealth(handler)

    for raw_frame in ("*1*99*0#01#9##", "*1*99*0#00#9##", "*1*99*0#9##"):
        msg = OWNMessage.parse(raw_frame, gateway=zb)
        health.observe(msg)
    # Also test stub message with handler.is_zigbee_address_family=True
    health.observe(SimpleNamespace(who=1, is_zigbee=False, where="0#02#9", unknown_state=99))
    assert health.faults == []

    # Unicast ZigBee fault still raises normally
    health.observe(OWNMessage.parse("*1*99*32818401#9##", gateway=zb))
    assert len(health.faults) == 1
    assert health.faults[0]["where"] == "32818401#9"

    # Cover remaining helper edge branches in touched modules (cover members, non-auto cover
    # state check, _MODEL_SPELLINGS profile lookup, and active sending_workers status consumer)
    from homeassistant.components.cover import CoverEntity

    from custom_components.myhome.discovery import message_has_state
    from custom_components.myhome.gateway import _profile_for_model

    with pytest.raises(Invalid):
        cover_schema({"bad_cov": {"where": "21", "name": "C", "members": ["22"]}})
    fixed_cov = MagicMock(spec=CoverEntity)
    fixed_cov._advanced = False
    fixed_cov._allow_auto_advanced = False
    assert message_has_state(fixed_cov, SimpleNamespace(is_opening=True)) is True
    from OWNd.profiles import GenericGatewayProfile, H4890Profile

    assert (
        _profile_for_model(
            "HW4890",
            lookup=lambda m, **kw: H4890Profile() if m == "H4890" else GenericGatewayProfile(),
        ).model_name
        == "H4890"
    )
    gw_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: TEST_SCS_MAC}, unique_id="scs-cons")
    gw_entry.add_to_hass(hass)
    cons_gw = MyHOMEGatewayHandler(hass, gw_entry)
    cons_gw.sending_workers = [MagicMock()]  # type: ignore[list-item]
    assert cons_gw._has_status_consumer(OWNLightingCommand.status("11")) is True

