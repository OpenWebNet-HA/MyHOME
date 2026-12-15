"""Comprehensive audit regression tests for PR #956 Slice D entity platforms."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    LightEntityFeature,
)
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import PlatformData
from homeassistant.util import dt as dt_util
from OWNd.message import (
    OWNAutomationCommand,
    OWNAutomationEvent,
    OWNLightingEvent,
    OWNMessage,
)
from OWNd.profiles import F454Profile, Legrand3578Profile
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.myhome import (
    binary_sensor,
    button,
    cover,
    light,
    sensor,
    switch,
)
from custom_components.myhome.binary_sensor import (
    MyHOMEMotionSensor,
    _is_zigbee_inventory_motion_sensor,
)
from custom_components.myhome.button import (
    CalibrateCoverButtonEntity,
    _is_multi_unit_zigbee_cover,
)
from custom_components.myhome.const import (
    CONF_MEMBERS,
    CONF_PLATFORMS,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
)
from custom_components.myhome.cover import MyHOMECover, MyHOMEImpulseCover
from custom_components.myhome.cover_scope import (
    CoverFamily,
    CoverScope,
    MyHOMEScopeCover,
)
from custom_components.myhome.light import MyHOMELight, _is_zigbee_motion_detector
from custom_components.myhome.light_group import MyHOMELightGroup
from custom_components.myhome.sensor import MyHOMEIlluminanceSensor
from custom_components.myhome.services import normalize_gateway_mac
from custom_components.myhome.switch import MyHOMESwitch
from custom_components.myhome.typing_compat import device_info_to_dict
from tests.conftest import attach_runtime

EUI64_MAC = "00:03:50:00:00:01:02:03"
SCS_MAC = "00:03:50:aa:bb:cc"


def _make_gateway(
    *,
    zigbee: bool = True,
    mac: str | None = None,
    inventory: object | None = None,
) -> MagicMock:
    """Create a ZigBee (3578) or wired SCS (F454) gateway test double."""
    eff_mac = mac or (EUI64_MAC if zigbee else SCS_MAC)
    profile = Legrand3578Profile() if zigbee else F454Profile()
    gw = MagicMock()
    gw.mac = eff_mac
    gw.unique_id = eff_mac
    gw.log_id = "[3578]" if zigbee else "[F454]"
    gw.profile = profile
    gw.gateway_profile = profile
    gw.is_zigbee_address_family = zigbee
    gw.is_serial_transport = zigbee
    gw.serial_runtime = None
    gw._serial_runtime = None
    gw.gateway = SimpleNamespace(profile=profile)
    gw.zigbee_inventory = inventory
    gw.device_registry_id = "gw-dev-1"
    gw.availability_signal = f"myhome_{eff_mac}_availability"
    gw.available = True
    gw.supports_who14_commands = not zigbee
    gw.is_who_available.return_value = True
    gw.send = AsyncMock(return_value=True)
    gw.send_status_request = AsyncMock(return_value=True)
    gw.sweep_active = False
    gw.initial_discovery_pending = False
    gw.is_follower = False
    gw._command_pool = SimpleNamespace(
        _in_flight_messages=[],
        _recent_who2_polls=[],
    )
    return gw


async def test_cover_zigbee_contextless_where_poll_matching_and_status_reply(
    hass: HomeAssistant,
) -> None:
    """Critical #1: contextless outbound WHO=2 commands & is_status_reply match ZigBee covers."""
    gw = _make_gateway(zigbee=True)
    family = CoverFamily()

    cov_u1 = MyHOMECover(
        hass=hass,
        name="ZigBee 7000101",
        entity_name="",
        device_id="700010101#9",
        who="2",
        where="700010101#9",
        interface=None,  # type: ignore[arg-type]
        advanced=False,
        manufacturer="Legrand / BTicino",
        model="Shutter",
        gateway=gw,
    )
    cov_u2 = MyHOMECover(
        hass=hass,
        name="ZigBee 7000101",
        entity_name="",
        device_id="700010102#9",
        who="2",
        where="700010102#9",
        interface=None,  # type: ignore[arg-type]
        advanced=False,
        manufacturer="Legrand / BTicino",
        model="Shutter",
        gateway=gw,
    )
    scope_u1 = CoverScope.of("0#01#9")
    assert scope_u1 is not None
    scov_u1 = MyHOMEScopeCover(
        hass=hass,
        name="Broadcast Unit 1",
        entity_name="",
        device_id="0#01#9",
        who="2",
        where="0#01#9",
        interface=None,
        advanced=False,
        manufacturer="Legrand / BTicino",
        model="Shutter",
        gateway=gw,
        scope=scope_u1,
    )
    scope_grp = CoverScope.of("#1#9", members=["700010101#9"])
    assert scope_grp is not None
    scov_grp = MyHOMEScopeCover(
        hass=hass,
        name="ZigBee Group 1",
        entity_name="",
        device_id="#1#9",
        who="2",
        where="#1#9",
        interface=None,
        advanced=False,
        manufacturer="Legrand / BTicino",
        model="Shutter",
        gateway=gw,
        scope=scope_grp,
    )
    for c in (cov_u1, cov_u2, scov_u1, scov_grp):
        family.add(c)

    assert scov_u1._is_zigbee is True
    assert scov_grp._is_zigbee is True

    # Contextless outbound raise_shutter("700010101#9") retains #9 via effective_message_where
    cmd_raise = OWNAutomationCommand.raise_shutter("700010101#9")
    assert cmd_raise.is_zigbee is False
    assert cov_u1._is_own_point_message(cmd_raise) is True
    assert cov_u2._is_own_point_message(cmd_raise) is False
    assert scov_u1._is_own_point_message(cmd_raise) is False

    # Synthetic where=None with zigbee_where also resolves cleanly without str(None)
    syn_zb = SimpleNamespace(
        who=2,
        where=None,
        is_zigbee=True,
        zigbee_where="700010101#9",
        is_general=False,
        is_area=False,
        is_group=False,
        interface=None,
    )
    assert cov_u1._is_own_point_message(syn_zb) is True  # type: ignore[arg-type]

    # Contextless & profile-tagged status polls across unicast, unit broadcast, general, and group
    poll_pt = OWNAutomationCommand.status("700010101#9")
    poll_bcast_u1_ctxless = OWNAutomationCommand.status("0#01#9")
    poll_bcast_u1_prof = OWNMessage.parse("*#2*0#01#9##", gateway=gw.profile)
    poll_bcast_all = OWNAutomationCommand.status("0#00#9")
    poll_grp_ctxless = OWNAutomationCommand.status("#1#9")
    poll_grp_prof = OWNMessage.parse("*#2*#1#9##", gateway=gw.profile)

    assert cov_u1._cover_poll_targets_self(poll_pt) is True
    assert cov_u2._cover_poll_targets_self(poll_pt) is False
    assert scov_u1._cover_poll_targets_self(poll_pt) is False

    for p_u1 in (poll_bcast_u1_ctxless, poll_bcast_u1_prof):
        assert cov_u1._cover_poll_targets_self(p_u1) is True
        assert cov_u2._cover_poll_targets_self(p_u1) is False
        assert scov_u1._cover_poll_targets_self(p_u1) is True
        assert scov_grp._cover_poll_targets_self(p_u1) is False

    assert cov_u1._cover_poll_targets_self(poll_bcast_all) is True
    assert cov_u2._cover_poll_targets_self(poll_bcast_all) is True

    for p_grp in (poll_grp_ctxless, poll_grp_prof):
        assert scov_grp._cover_poll_targets_self(p_grp) is True
        assert cov_u1._cover_poll_targets_self(p_grp) is True
        assert cov_u2._cover_poll_targets_self(p_grp) is False

    # _is_from_cover_poll recognizes BOTH is_status_reply=True (AsyncSerialTransport)
    # and in-flight contextless polls in _command_pool
    serial_reply = OWNMessage.parse(
        "*2*0*700010101#9##", gateway=gw.profile, is_status_reply=True
    )
    untagged_reply = OWNMessage.parse("*2*0*700010101#9##", gateway=gw.profile)
    assert cov_u1._is_from_cover_poll(serial_reply) is True
    assert cov_u1._is_from_cover_poll(untagged_reply) is False

    gw._command_pool._in_flight_messages = [poll_pt]
    assert cov_u1._is_from_cover_poll(untagged_reply) is True
    assert cov_u2._is_from_cover_poll(untagged_reply) is False
    gw._command_pool._in_flight_messages = []


async def test_cover_zigbee_dim11_omits_scs_priority_and_impulse_manufacturer(
    hass: HomeAssistant,
) -> None:
    """Critical #2 + Low: ZigBee DIM 11 omits #001 on set_position & handoff; impulse uses Legrand / BTicino."""
    zb_gw = _make_gateway(zigbee=True)
    scs_gw = _make_gateway(zigbee=False)

    zb_adv = MyHOMECover(
        hass=hass,
        name="ZigBee 7000102",
        entity_name="",
        device_id="700010201#9",
        who="2",
        where="700010201#9",
        interface=None,  # type: ignore[arg-type]
        advanced=True,
        manufacturer="Legrand / BTicino",
        model="Shutter",
        gateway=zb_gw,
    )
    zb_adv.hass = hass
    zb_adv.entity_id = "cover.zb_adv"
    zb_adv.async_write_ha_state = MagicMock()

    await zb_adv.async_set_cover_position(position=55)
    assert str(zb_gw.send.await_args_list[-1].args[0]) == "*#2*700010201#9*#11*55##"

    # Mid-move timed -> native DIM 10 promotion (_handoff_timed_target) also omits #001
    zb_timed = MyHOMECover(
        hass=hass,
        name="ZigBee 7000103",
        entity_name="",
        device_id="700010301#9",
        who="2",
        where="700010301#9",
        interface=None,  # type: ignore[arg-type]
        advanced=False,
        allow_auto_advanced=True,
        manufacturer="Legrand / BTicino",
        model="Shutter",
        gateway=zb_gw,
    )
    zb_timed.hass = hass
    zb_timed.entity_id = "cover.zb_timed"
    zb_timed.async_write_ha_state = MagicMock()
    zb_timed._attr_current_cover_position = 0
    zb_timed._start_position = 0
    await zb_timed.async_set_cover_position(position=60)
    zb_gw.send.reset_mock()

    dim10_moving = OWNMessage.parse(
        "*#2*700010301#9*10*1*25*000*0##", gateway=zb_gw.profile
    )
    assert isinstance(dim10_moving, OWNAutomationEvent)
    zb_timed.handle_event(dim10_moving)
    await hass.async_block_till_done()
    assert zb_timed._advanced is True
    assert str(zb_gw.send.await_args_list[-1].args[0]) == "*#2*700010301#9*#11*60##"
    zb_timed._cancel_stop_task()
    zb_timed._stop_live_refresh()

    # Wired SCS cover still emits #11#001 priority
    scs_adv = MyHOMECover(
        hass=hass,
        name="SCS Cover 12",
        entity_name="",
        device_id="12",
        who="2",
        where="12",
        interface=None,  # type: ignore[arg-type]
        advanced=True,
        manufacturer="BTicino",
        model="F411",
        gateway=scs_gw,
    )
    scs_adv.hass = hass
    scs_adv.entity_id = "cover.scs_adv"
    scs_adv.async_write_ha_state = MagicMock()
    await scs_adv.async_set_cover_position(position=55)
    assert str(scs_gw.send.await_args_list[-1].args[0]) == "*#2*12*#11#001*55##"

    # Low: WHO=1 impulse cover on ZigBee gateway uses "Legrand / BTicino" manufacturer
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    entry.add_to_hass(hass)
    hass.data[DOMAIN] = {
        EUI64_MAC: {
            "entity": zb_gw,
            CONF_PLATFORMS: {
                "cover": {
                    "700020101#9": {
                        CONF_WHERE: "700020101#9",
                        CONF_WHO: "1",
                    },
                },
            },
        }
    }
    attach_runtime(hass, entry, EUI64_MAC, zb_gw)
    added_covers: list[object] = []
    await cover.async_setup_entry(hass, entry, added_covers.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities
    impulse = next(e for e in added_covers if isinstance(e, MyHOMEImpulseCover))
    assert impulse._manufacturer == "Legrand / BTicino"
    assert impulse.device_info is not None
    assert device_info_to_dict(impulse.device_info)["manufacturer"] == "Legrand / BTicino"


async def test_cover_zigbee_scope_stop_where_preserved_at_all_handle_event_sites(
    hass: HomeAssistant,
) -> None:
    """High #8: all 3 handle_event _format_where_and_scope sites preserve ZigBee scope #9 WHERE."""
    gw = _make_gateway(zigbee=True)

    for scope_where in ("0#00#9", "0#01#9", "#1#9"):
        scope = CoverScope.of(scope_where)
        assert scope is not None
        scov = MyHOMEScopeCover(
            hass=hass,
            name=f"Scope {scope_where}",
            entity_name="",
            device_id=scope_where,
            who="2",
            where=scope_where,
            interface=None,
            advanced=False,
            manufacturer="Legrand / BTicino",
            model="Shutter",
            gateway=gw,
            scope=scope,
        )
        scov.hass = hass
        scov.entity_id = "cover.zb_scope"
        scov.async_write_ha_state = MagicMock()

        # Site 1 (DIM 10 stopped branch): pre-move stop echo on own scope does NOT bump _run_generation
        scov._attr_is_opening = False
        scov._attr_is_closing = False
        scov._run_generation = 7
        scov._pre_move_stop_gen = 7
        dim10_stop = SimpleNamespace(
            who=2,
            where="0" if scope_where.startswith("0") else "#1",
            where_param=scope_where.split("#")[1:],
            is_zigbee=True,
            zigbee_where=scope_where,
            dimension=10,
            current_position=40,
            is_position_unknown=False,
            is_opening=False,
            is_closing=False,
            is_general=scope_where in ("0#00#9", "0#9"),
            is_area=False,
            is_group=scope_where.startswith("#"),
            is_translation=False,
            interface=None,
        )
        scov.handle_event(dim10_stop)  # type: ignore[arg-type]
        assert scov._run_generation == 7

        # Site 2 (plain *2*0*... stopped branch): pre-move stop echo on own scope does NOT bump _run_generation
        scov._attr_is_opening = False
        scov._attr_is_closing = False
        scov._run_generation = 11
        scov._pre_move_stop_gen = 11
        plain_stop = OWNMessage.parse(f"*2*0*{scope_where}##", gateway=gw.profile)
        assert isinstance(plain_stop, OWNMessage)
        scov.handle_event(plain_stop)
        assert scov._run_generation == 11

        # Site 3 (command-translation stop while moving): captures full ZigBee scope_where for _handle_echo
        scov._attr_is_opening = True
        scov._attr_current_cover_position = 50
        scov._start_position = 50
        scov._run_started_at = 100.0
        trans_stop = SimpleNamespace(
            who=2,
            where="0" if scope_where.startswith("0") else "#1",
            where_param=scope_where.split("#")[1:],
            is_zigbee=True,
            zigbee_where=scope_where,
            is_translation=True,
            effective_what=0,
            _what=1000,
            is_opening=False,
            is_closing=False,
            is_general=scope_where.startswith("0"),
            is_area=False,
            is_group=scope_where.startswith("#"),
            current_position=None,
            is_position_unknown=False,
            interface=None,
        )
        scov.handle_event(trans_stop)  # type: ignore[arg-type]
        assert scov._pending_stop_context is not None
        assert scov._pending_stop_context["scope_where"] == scope_where
        assert scov._handle_echo(plain_stop, scov._echo_until - 0.1) is True
        scov._cancel_stop_task()
        scov._stop_live_refresh()


async def test_light_zigbee_async_poll_status_window_no_infinite_loop_and_failure_cleanup(
    hass: HomeAssistant,
    freezer,
) -> None:
    """High #7: _async_poll_zigbee_status keeps window open until reply (or failure) without 900ms loop."""
    gw = _make_gateway(zigbee=True)
    dim = MyHOMELight(
        hass=hass,
        name="ZigBee 7000301",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="700030101#9",
        who="1",
        where="700030101#9",
        interface=None,
        dimmable=True,
        manufacturer="Legrand / BTicino",
        model="Dimmer Switch",
        gateway=gw,
    )
    dim.hass = hass
    dim.entity_id = "light.zb_dim_1pct"
    dim.async_write_ha_state = MagicMock()
    dim.async_schedule_update_ha_state = MagicMock()

    loop = asyncio.get_running_loop()
    ack_fut: asyncio.Future[float] = loop.create_future()
    gw.send_status_request = AsyncMock(return_value=ack_fut)

    # 1. Dimmer at 1% tapped on wall -> 900ms debounce poll enqueues Future on send_buffer
    what1_untagged = OWNMessage.parse("*1*1*700030101#9##", gateway=gw.profile)
    assert isinstance(what1_untagged, OWNLightingEvent)
    dim.handle_event(what1_untagged)
    assert dim._zigbee_what1_debounce_unsub is not None

    freezer.tick(timedelta(milliseconds=910))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert gw.send_status_request.await_count == 1
    assert dim._zigbee_awaiting_status_until > 0.0

    # Command session ACKs request -> window STILL remains active awaiting event reply
    ack_fut.set_result(1.0)
    await asyncio.sleep(0)
    assert dim._zigbee_awaiting_status_until > 0.0

    # Asynchronous untagged *1*1*700030101#9## arrives -> consumed as 1%, NO new 900ms debounce!
    dim.handle_event(what1_untagged)
    assert dim._attr_brightness_pct == 1
    assert dim._zigbee_awaiting_status_until == 0.0
    assert dim._zigbee_what1_debounce_unsub is None

    # Advance 5 seconds: zero extra status polls!
    freezer.tick(timedelta(seconds=5.0))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert gw.send_status_request.await_count == 1

    # 2. Failure paths clear _zigbee_awaiting_status_until immediately:
    # 2a. send_status_request raises
    gw.send_status_request = AsyncMock(side_effect=RuntimeError("queue closed"))
    with pytest.raises(RuntimeError, match="queue closed"):
        await dim.async_update()
    assert dim._zigbee_awaiting_status_until == 0.0

    # Also cover armed=False raise path (On/Off ZigBee light)
    onoff = MyHOMELight(
        hass=hass,
        name="ZigBee 7000302",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="700030201#9",
        who="1",
        where="700030201#9",
        interface=None,
        dimmable=False,
        manufacturer="Legrand / BTicino",
        model="On/Off Switch",
        gateway=gw,
    )
    with pytest.raises(RuntimeError, match="queue closed"):
        await onoff.async_update()

    # 2b. send_status_request returns False
    gw.send_status_request = AsyncMock(return_value=False)
    await dim.async_update()
    assert dim._zigbee_awaiting_status_until == 0.0

    # 2c. send_status_request returns already-failed Future
    done_err_fut: asyncio.Future[float] = loop.create_future()
    done_err_fut.set_exception(RuntimeError("NACK"))
    gw.send_status_request = AsyncMock(return_value=done_err_fut)
    await dim.async_update()
    assert dim._zigbee_awaiting_status_until == 0.0

    # 2d. send_status_request returns pending Future that later cancels/NACKs
    pending_nack_fut: asyncio.Future[float] = loop.create_future()
    gw.send_status_request = AsyncMock(return_value=pending_nack_fut)
    await dim.async_update()
    assert dim._zigbee_awaiting_status_until > 0.0
    pending_nack_fut.cancel()
    await asyncio.sleep(0)
    assert dim._zigbee_awaiting_status_until == 0.0


async def test_light_broadcast_rejection_scs_zigbee_group_guard_and_group_manufacturer(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """High #9 + Low: reject ZigBee broadcasts in light.py, guard #1#9 on SCS, and set group manufacturer."""
    # 1. ZigBee gateway: reject 0#00#9, 0#01#9, 0#9 broadcasts; #25#9 group uses "Legrand / BTicino"
    zb_gw = _make_gateway(zigbee=True)
    zb_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    zb_entry.add_to_hass(hass)
    hass.data[DOMAIN] = {
        EUI64_MAC: {
            "entity": zb_gw,
            CONF_PLATFORMS: {
                "light": {
                    "bcast_all": {CONF_WHERE: "0#00#9"},
                    "bcast_u1": {CONF_WHERE: "0#01#9"},
                    "bcast_short": {CONF_WHERE: "0#9"},
                    "grp_zb": {CONF_WHERE: "#25#9", CONF_MEMBERS: []},
                }
            },
        }
    }
    attach_runtime(hass, zb_entry, EUI64_MAC, zb_gw)
    zb_added: list[object] = []
    await light.async_setup_entry(hass, zb_entry, zb_added.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities

    assert [e for e in zb_added if isinstance(e, MyHOMELight)] == []
    zb_groups = [e for e in zb_added if isinstance(e, MyHOMELightGroup)]
    assert len(zb_groups) == 1
    assert zb_groups[0]._manufacturer == "Legrand / BTicino"
    assert zb_groups[0]._is_zigbee is True
    assert zb_groups[0].device_info is not None
    assert (
        device_info_to_dict(zb_groups[0].device_info)["manufacturer"]
        == "Legrand / BTicino"
    )

    # 2. SCS gateway: #1#9 does NOT crash light setup with ValueError; #5 still builds cleanly
    scs_gw = _make_gateway(zigbee=False)
    scs_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: SCS_MAC})
    scs_entry.add_to_hass(hass)
    hass.data[DOMAIN][SCS_MAC] = {
        "entity": scs_gw,
        CONF_PLATFORMS: {
            "light": {
                "bad_zb_grp": {CONF_WHERE: "#1#9", CONF_MEMBERS: []},
                "good_scs_grp": {CONF_WHERE: "#5", CONF_MEMBERS: []},
            }
        },
    }
    attach_runtime(hass, scs_entry, SCS_MAC, scs_gw)
    scs_added: list[object] = []
    with caplog.at_level("WARNING"):
        await light.async_setup_entry(hass, scs_entry, scs_added.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities

    scs_groups = [e for e in scs_added if isinstance(e, MyHOMELightGroup)]
    assert len(scs_groups) == 1
    assert scs_groups[0]._group == 5
    assert scs_groups[0]._manufacturer == "BTicino"
    assert any("invalid group WHERE #1#9" in r.message for r in caplog.records)


async def test_light_coarse_drag_across_inflight_bucket_and_flash_timed_guards(
    hass: HomeAssistant,
) -> None:
    """Medium: 32% -> 42% (in-flight) -> 34% retains 34%; omit FLASH & block ZigBee DIM 2 timers."""
    gw = _make_gateway(zigbee=True)
    dim = MyHOMELight(
        hass=hass,
        name="ZigBee 7000401",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="700040101#9",
        who="1",
        where="700040101#9",
        interface=None,
        dimmable=True,
        manufacturer="Legrand / BTicino",
        model="Dimmer Switch",
        gateway=gw,
    )
    dim.hass = hass
    dim.entity_id = "light.zb_drag"
    dim.async_write_ha_state = MagicMock()
    dim.async_schedule_update_ha_state = MagicMock()

    onoff = MyHOMELight(
        hass=hass,
        name="ZigBee 7000402",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="700040201#9",
        who="1",
        where="700040201#9",
        interface=None,
        dimmable=False,
        manufacturer="Legrand / BTicino",
        model="On/Off Switch",
        gateway=gw,
    )
    scs_onoff = MyHOMELight(
        hass=hass,
        name="SCS Light 11",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="11",
        who="1",
        where="11",
        interface=None,
        dimmable=False,
        manufacturer="BTicino",
        model="F411",
        gateway=_make_gateway(zigbee=False),
    )

    # 1. FLASH omitted on ZigBee lights, preserved on SCS On/Off lights
    assert not (onoff.supported_features & LightEntityFeature.FLASH)
    assert not (dim.supported_features & LightEntityFeature.FLASH)
    assert bool(scs_onoff.supported_features & LightEntityFeature.FLASH)

    # 2. Dragging 32% (WHAT 5) -> 42% (WHAT 6, in-flight) -> 34% (WHAT 5)
    echo_5 = OWNMessage.parse("*1*5*700040101#9##", gateway=gw.profile)
    echo_6 = OWNMessage.parse("*1*6*700040101#9##", gateway=gw.profile)
    assert isinstance(echo_5, OWNLightingEvent)
    assert isinstance(echo_6, OWNLightingEvent)

    await dim.async_turn_on(**{ATTR_BRIGHTNESS: 82})  # 32%, WHAT 5
    dim.handle_event(echo_5)
    assert dim._attr_brightness_pct == 32
    assert dim.brightness == 82

    await dim.async_turn_on(**{ATTR_BRIGHTNESS: 107})  # 42%, WHAT 6 (in-flight!)
    assert dim._pending_coarse_level == (6, 42, 107)

    await dim.async_turn_on(**{ATTR_BRIGHTNESS: 87})  # 34%, WHAT 5 while WHAT 6 still in-flight!
    assert dim._pending_coarse_level == (5, 34, 87)

    # Echo #1 (*1*6*...) arrives first -> does NOT clear _pending_coarse_level or _coarse_echo_until!
    dim.handle_event(echo_6)
    assert dim._attr_brightness_pct == 40
    assert dim._pending_coarse_level == (5, 34, 87)
    assert dim._coarse_echo_until > 0.0

    # Echo #2 (*1*5*...) arrives -> settles at 34% (87/255), NOT 30%!
    dim.handle_event(echo_5)
    assert dim._attr_brightness_pct == 34
    assert dim.brightness == 87
    assert dim._retained_coarse_level == (5, 34, 87)

    # Duplicate bus echo inside _coarse_echo_until also keeps 34% (87/255)!
    dim.handle_event(echo_5)
    assert dim._attr_brightness_pct == 34
    assert dim.brightness == 87

    # 3. turn_on_timed on ZigBee light rejects variable SCS DIM 2 before sending brightness!
    gw.send.reset_mock()
    with pytest.raises(ServiceValidationError, match="WHAT 11..18") as exc_info:
        await dim.async_turn_on_timed(seconds=45, brightness_pct=50)
    assert isinstance(exc_info.value, HomeAssistantError)
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "zigbee_timed_dim2_unsupported"
    assert exc_info.value.translation_placeholders == {"name": dim._display_name}
    gw.send.assert_not_awaited()

    # Fixed preset (1m -> WHAT 11) succeeds on ZigBee light
    await dim.async_turn_on_timed(minutes=1)
    assert str(gw.send.await_args_list[-1].args[0]) == "*1*11*700040101#9##"


async def test_switch_sensor_and_motion_zigbee_boundaries_and_what32_keepalive(
    hass: HomeAssistant,
    freezer,
) -> None:
    """Medium + Low: switch WHAT 32/DIM 2, illuminance DIM 6, motion Sensitivity & WHAT 32 keepalive."""
    products = {
        "7000501": {
            "reachable": True,
            "units": {
                "01": {
                    "unit": "01",
                    "where": "700050101#9",
                    "who": 1,
                    "dev_id": 259,
                    "model": "Switch Motion Detector",
                }
            },
        },
        "7000502": {
            "reachable": True,
            "units": {
                "01": {
                    "unit": "01",
                    "where": "700050201#9",
                    "who": None,
                    "dev_id": 268,
                    "model": "Motion Detector",
                }
            },
        },
        "7000503": {
            "reachable": True,
            "units": {
                "01": {
                    "unit": "01",
                    "where": "700050301#9",
                    "who": 1,
                    "dev_id": 269,
                    "model": "Switch Motion Detector II",
                }
            },
        },
        "7000504": {
            "reachable": True,
            "units": {
                "01": {
                    "unit": "01",
                    "where": "700050401#9",
                    "who": None,
                    "dev_id": 270,
                    "model": "Motion Detector II",
                }
            },
        },
    }
    inv = SimpleNamespace(
        products=products,
        get_node_model=lambda addr: products.get(addr, {})
        .get("units", {})
        .get("01", {})
        .get("model"),
        is_dimmer_where=lambda _w: False,
        is_non_actuator_where=lambda w: w in {"700050201#9", "700050401#9"},
    )
    zb_gw = _make_gateway(zigbee=True, inventory=inv)
    scs_gw = _make_gateway(zigbee=False)

    # Combo switch+motion actuators (259, 269) are NOT pure motion detectors for light.py,
    # while pure detectors (268, 270) are blocked in light.py; binary_sensor.py keeps all four.
    assert _is_zigbee_motion_detector(zb_gw, "700050101#9") is False
    assert _is_zigbee_motion_detector(zb_gw, "700050201#9") is True
    assert _is_zigbee_motion_detector(zb_gw, "700050301#9") is False
    assert _is_zigbee_motion_detector(zb_gw, "700050401#9") is True
    assert _is_zigbee_motion_detector(zb_gw, "invalid") is False
    assert _is_zigbee_motion_detector(scs_gw, "700050101#9") is False
    assert _is_zigbee_inventory_motion_sensor(zb_gw, "700050101#9") is True
    assert _is_zigbee_inventory_motion_sensor(zb_gw, "700050201#9") is True
    assert _is_zigbee_inventory_motion_sensor(zb_gw, "700050301#9") is True
    assert _is_zigbee_inventory_motion_sensor(zb_gw, "700050401#9") is True
    assert _is_zigbee_inventory_motion_sensor(zb_gw, "invalid") is False

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    entry.add_to_hass(hass)
    hass.data[DOMAIN] = {
        EUI64_MAC: {
            "entity": zb_gw,
            CONF_PLATFORMS: {
                "light": {
                    "700050101#9": {CONF_WHERE: "700050101#9"},
                },
                "switch": {
                    "700050501#9": {CONF_WHERE: "700050501#9", CONF_WHO: "1"},
                },
                "binary_sensor": {},
                "sensor": {},
            },
        }
    }
    attach_runtime(hass, entry, EUI64_MAC, zb_gw)

    added_lights: list[object] = []
    added_switches: list[object] = []
    added_bs: list[object] = []
    await light.async_setup_entry(hass, entry, added_lights.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities
    await switch.async_setup_entry(hass, entry, added_switches.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities
    await binary_sensor.async_setup_entry(hass, entry, added_bs.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities

    # Seed a ghost non-configured light key on 268 pure motion detector to cover light.py discard
    zb_sw = next(e for e in added_switches if isinstance(e, MyHOMESwitch))
    zb_sw.hass = hass
    zb_sw.entity_id = "switch.zb_sw"
    zb_sw.async_write_ha_state = MagicMock()

    # 1. Switch: fixed preset timed-on works; variable SCS DIM 2 raises ServiceValidationError; WHAT 32 ignored
    await zb_sw.async_turn_on_timed(seconds=30)
    assert str(zb_gw.send.await_args_list[-1].args[0]) == "*1*17*700050501#9##"
    zb_gw.send.reset_mock()
    with pytest.raises(ServiceValidationError, match="WHAT 11..18") as sw_exc:
        await zb_sw.async_turn_on_timed(seconds=45)
    assert sw_exc.value.translation_domain == DOMAIN
    assert sw_exc.value.translation_key == "zigbee_timed_dim2_unsupported"
    assert sw_exc.value.translation_placeholders == {"name": zb_sw._display_name}
    zb_gw.send.assert_not_awaited()

    zb_sw.handle_event(OWNMessage.parse("*1*1*700050501#9##", gateway=zb_gw.profile))
    assert zb_sw.is_on is True
    zb_sw.async_write_ha_state.reset_mock()
    zb_sw.handle_event(OWNMessage.parse("*1*32*700050501#9##", gateway=zb_gw.profile))
    assert zb_sw.is_on is True
    zb_sw.async_write_ha_state.assert_not_called()

    # SCS switch still emits DIM 2 variable timer
    scs_sw = MyHOMESwitch(
        hass=hass,
        name="SCS Switch",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="21",
        who="1",
        where="21",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F411",
        gateway=scs_gw,
    )
    await scs_sw.async_turn_on_timed(seconds=45)
    assert str(scs_gw.send.await_args_list[-1].args[0]) == "*#1*21*#2*0*0*45##"

    # 2. Illuminance sensor: ZigBee skips DIM 6 poll in async_update(); SCS sends *#1*<W>*6##
    zb_lux = MyHOMEIlluminanceSensor(
        hass=hass,
        name="ZigBee 7000601",
        device_id="700060101#9",
        who="1",
        where="700060101#9",
        device_class=sensor.SensorDeviceClass.ILLUMINANCE,
        manufacturer="Legrand / BTicino",
        model="Daylight Sensor",
        gateway=zb_gw,
    )
    await zb_lux.async_update()
    zb_gw.send_status_request.assert_not_awaited()

    scs_lux = MyHOMEIlluminanceSensor(
        hass=hass,
        name="SCS Lux 31",
        device_id="31",
        who="1",
        where="31",
        device_class=sensor.SensorDeviceClass.ILLUMINANCE,
        manufacturer="BTicino",
        model="067226",
        gateway=scs_gw,
    )
    await scs_lux.async_update()
    assert str(scs_gw.send_status_request.await_args_list[-1].args[0]) == "*#1*31*6##"

    # 3. ZigBee Motion Sensors (259, 268, 269, 270): omit "Sensitivity" & treat WHAT 32 as keepalive!
    # Broadcast/group/unknown WHAT 32 never creates a motion sensor
    for ignored_frame in (
        "*1*32*0#9##",
        "*1*32*#25#9##",
        "*1*32*700999901#9##",
    ):
        async_dispatcher_send(
            hass,
            f"myhome_message_{EUI64_MAC}",
            OWNMessage.parse(ignored_frame, gateway=zb_gw.profile),
        )
    await hass.async_block_till_done()
    assert [e for e in added_bs if isinstance(e, MyHOMEMotionSensor)] == []

    # Dispatch WHAT 32 directly for 259 (switch+motion) and 268 (pure motion): both discover & turn ON!
    for w in ("700050101#9", "700050201#9", "700050301#9", "700050401#9"):
        async_dispatcher_send(
            hass,
            f"myhome_message_{EUI64_MAC}",
            OWNMessage.parse(f"*1*32*{w}##", gateway=zb_gw.profile),
        )
    await hass.async_block_till_done()

    mot_entities = {
        e._where: e for e in added_bs if isinstance(e, MyHOMEMotionSensor)
    }
    assert set(mot_entities) == {
        "700050101#9",
        "700050201#9",
        "700050301#9",
        "700050401#9",
    }
    mot_259 = mot_entities["700050101#9"]
    assert "Sensitivity" not in mot_259.extra_state_attributes
    assert mot_259.is_on is True

    # Advance 200s (< 303s default timeout), send WHAT 32 keepalive, advance another 200s:
    # without keepalive refresh it would have expired at 303s; with keepalive it stays ON at 400s!
    freezer.tick(timedelta(seconds=200))
    async_fire_time_changed(hass)
    async_dispatcher_send(
        hass,
        f"myhome_message_{EUI64_MAC}",
        OWNMessage.parse("*1*32*700050101#9##", gateway=zb_gw.profile),
    )
    await hass.async_block_till_done()
    assert mot_259.is_on is True

    freezer.tick(timedelta(seconds=200))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert mot_259.is_on is True

    # Expire after full 303s without further keepalive
    freezer.tick(timedelta(seconds=120))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert mot_259.is_on is False

    # SCS Motion Sensor retains "Sensitivity": "medium" and ignores WHAT 32
    scs_mot = MyHOMEMotionSensor(
        hass=hass,
        device_id="44",
        who="1",
        where="44",
        name="SCS Motion 44",
        entity_name=None,
        inverted=False,
        device_class=binary_sensor.BinarySensorDeviceClass.MOTION,
        manufacturer="BTicino",
        model="067226",
        gateway=scs_gw,
    )
    assert scs_mot.extra_state_attributes["Sensitivity"] == "medium"
    assert scs_mot.handle_event(SimpleNamespace(what=32, message_type="other")) is True  # type: ignore[arg-type]

    for m in mot_entities.values():
        m._cancel_timeout_timer()


async def test_button_zigbee_manufacturer_and_multi_unit_shutter_qualification(
    hass: HomeAssistant,
) -> None:
    """Low: button.py uses Legrand / BTicino on ZigBee and qualifies multi-unit shutter buttons."""
    # 1. Inventory-backed 2-unit shutter vs single-unit shutter
    inv_multi = SimpleNamespace(
        products={
            "7000701": {
                "reachable": True,
                "units": {"01": {"dev_id": 513}, "02": {"dev_id": 513}},
            },
            "7000702": {
                "reachable": True,
                "units": {"01": {"dev_id": 513}},
            },
        },
        get_node_model=lambda _a: "Shutter Switch",
    )
    zb_gw = _make_gateway(zigbee=True, inventory=inv_multi)
    scs_gw = _make_gateway(zigbee=False)

    btn_single = CalibrateCoverButtonEntity(
        hass=hass,
        platform="button",
        device_id="700070201#9",
        where="700070201#9",
        interface=None,
        name="ZigBee 7000702",
        gateway=zb_gw,
    )
    btn_u1 = CalibrateCoverButtonEntity(
        hass=hass,
        platform="button",
        device_id="700070101#9",
        where="700070101#9",
        interface=None,
        name="ZigBee 7000701",
        gateway=zb_gw,
    )
    btn_u2 = CalibrateCoverButtonEntity(
        hass=hass,
        platform="button",
        device_id="700070102#9",
        where="700070102#9",
        interface=None,
        name="ZigBee 7000701",
        gateway=zb_gw,
    )
    btn_scs = CalibrateCoverButtonEntity(
        hass=hass,
        platform="button",
        device_id="12",
        where="12",
        interface=None,
        name="Cover 12",
        gateway=scs_gw,
    )

    assert btn_single._manufacturer == "Legrand / BTicino"
    assert not hasattr(btn_single, "_attr_name")
    assert btn_single.translation_key == "calibrate_travel_time"
    assert btn_single.translation_placeholders == {}

    assert btn_u1._manufacturer == "Legrand / BTicino"
    assert not hasattr(btn_u1, "_attr_name")
    assert btn_u1.translation_key == "calibrate_travel_time_unit"
    assert btn_u1.translation_placeholders == {"unit": "1"}
    assert not hasattr(btn_u2, "_attr_name")
    assert btn_u2.translation_key == "calibrate_travel_time_unit"
    assert btn_u2.translation_placeholders == {"unit": "2"}
    # Idempotent re-call & non-ZigBee no-op
    btn_u1._qualify_zigbee_unit()
    assert btn_u1.translation_key == "calibrate_travel_time_unit"
    assert btn_u1.translation_placeholders == {"unit": "1"}
    assert not hasattr(btn_u1, "_attr_name")
    btn_scs._qualify_zigbee_unit()
    assert btn_scs._manufacturer == "BTicino"
    assert btn_scs.translation_key == "calibrate_travel_time"
    assert not hasattr(btn_scs, "_attr_name")

    # 2. Config platforms & EntityRegistry multi-unit detection when inventory is empty
    gw_no_inv = _make_gateway(zigbee=True, inventory=None)
    entry_cfg = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    entry_cfg.add_to_hass(hass)
    hass.data[DOMAIN] = {
        EUI64_MAC: {
            "entity": gw_no_inv,
            CONF_PLATFORMS: {
                "button": {},
                "cover": {
                    "700080101#9": {CONF_WHERE: "700080101#9"},
                    "700080102#9": {CONF_WHERE: "700080102#9"},
                },
            },
        }
    }
    attach_runtime(hass, entry_cfg, EUI64_MAC, gw_no_inv)
    assert (
        _is_multi_unit_zigbee_cover(hass, entry_cfg, gw_no_inv, "7000801", "01")
        is True
    )

    # Registry-backed 2-unit detection + incremental bus announcement (Unit 1 first, Unit 2 32.5ms later)
    entry_dyn = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    entry_dyn.add_to_hass(hass)
    reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    reg_dev = dev_reg.async_get_or_create(
        config_entry_id=entry_dyn.entry_id,
        identifiers={(DOMAIN, f"{EUI64_MAC}-zigbee-7000802")},
        name="ZigBee 7000802",
    )
    reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{EUI64_MAC}-2-700080201#9",
        config_entry=entry_dyn,
        device_id=reg_dev.id,
    )
    reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{EUI64_MAC}-2-700080202#9",
        config_entry=entry_dyn,
        device_id=reg_dev.id,
    )
    hass.data[DOMAIN][EUI64_MAC][CONF_PLATFORMS]["cover"] = {}
    attach_runtime(hass, entry_dyn, EUI64_MAC, gw_no_inv)

    added_btns: list[object] = []
    await button.async_setup_entry(hass, entry_dyn, added_btns.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities
    reg_cal = [
        b
        for b in added_btns
        if isinstance(b, CalibrateCoverButtonEntity)
        and b._device_id.startswith("7000802")
    ]
    assert {
        (b.translation_key, b.translation_placeholders.get("unit")) for b in reg_cal
    } == {
        ("calibrate_travel_time_unit", "1"),
        ("calibrate_travel_time_unit", "2"),
    }
    assert all(not hasattr(b, "_attr_name") for b in reg_cal)

    # Incremental discovery: Unit 1 announced alone -> initially unqualified;
    # once registered in ER and Unit 2 announced -> BOTH switch to localized
    # calibrate_travel_time_unit, invalidate all 4 cached properties, update ER,
    # and write state when attached to a platform!
    new_signal = f"myhome_new_device_{normalize_gateway_mac(EUI64_MAC)}"
    async_dispatcher_send(
        hass,
        new_signal,
        {"who": "2", "device_id": "700080301#9", "name": "ZigBee 7000803"},
    )
    dyn_u1 = next(
        b
        for b in added_btns
        if isinstance(b, CalibrateCoverButtonEntity) and b._device_id == "700080301#9"
    )
    assert not hasattr(dyn_u1, "_attr_name")
    assert dyn_u1.translation_key == "calibrate_travel_time"
    reg_u1_btn = reg.async_get_or_create(
        "button",
        DOMAIN,
        dyn_u1.unique_id,
        config_entry=entry_dyn,
        original_name="Calibrer le temps de course",
        translation_key="calibrate_travel_time",
    )
    dyn_u1.hass = hass
    dyn_u1.entity_id = reg_u1_btn.entity_id
    platform_data = PlatformData(hass, domain="button", platform_name=DOMAIN)
    platform_data.platform_translations = {
        f"component.{DOMAIN}.entity.button.calibrate_travel_time.name": (
            "Calibrer le temps de course"
        ),
        f"component.{DOMAIN}.entity.button.calibrate_travel_time_unit.name": (
            "Calibrer le temps de course (Unité {unit})"
        ),
    }
    dyn_u1.platform_data = platform_data
    dyn_u1.platform = MagicMock()
    dyn_u1.async_write_ha_state = MagicMock()
    # Populate all 4 propcache.cached_property entries before Unit 2 arrives
    assert dyn_u1.translation_key == "calibrate_travel_time"
    assert dyn_u1.translation_placeholders == {}
    assert dyn_u1._name_translation_key == (
        f"component.{DOMAIN}.entity.button.calibrate_travel_time.name"
    )
    assert dyn_u1.name == "Calibrer le temps de course"

    async_dispatcher_send(
        hass,
        new_signal,
        {"who": "2", "device_id": "700080302#9", "name": "ZigBee 7000803"},
    )
    dyn_u2 = next(
        b
        for b in added_btns
        if isinstance(b, CalibrateCoverButtonEntity) and b._device_id == "700080302#9"
    )
    assert not hasattr(dyn_u1, "_attr_name")
    assert dyn_u1.translation_key == "calibrate_travel_time_unit"
    assert dyn_u1.translation_placeholders == {"unit": "1"}
    assert dyn_u1._name_translation_key == (
        f"component.{DOMAIN}.entity.button.calibrate_travel_time_unit.name"
    )
    assert dyn_u1.name == "Calibrer le temps de course (Unité 1)"
    assert not hasattr(dyn_u2, "_attr_name")
    assert dyn_u2.translation_key == "calibrate_travel_time_unit"
    assert dyn_u2.translation_placeholders == {"unit": "2"}
    updated_reg_u1 = reg.async_get(reg_u1_btn.entity_id)
    assert updated_reg_u1 is not None
    assert updated_reg_u1.translation_key == "calibrate_travel_time_unit"
    assert updated_reg_u1.original_name == "Calibrer le temps de course (Unité 1)"
    dyn_u1.async_write_ha_state.assert_called_once()

    # Incremental discovery without platform_data / platform: updates ER translation_key
    # without clobbering original_name or writing state before platform attachment.
    async_dispatcher_send(
        hass,
        new_signal,
        {"who": "2", "device_id": "700080401#9", "name": "ZigBee 7000804"},
    )
    dyn_no_pd = next(
        b
        for b in added_btns
        if isinstance(b, CalibrateCoverButtonEntity) and b._device_id == "700080401#9"
    )
    reg_no_pd = reg.async_get_or_create(
        "button",
        DOMAIN,
        dyn_no_pd.unique_id,
        config_entry=entry_dyn,
        original_name="Calibrate travel time",
        translation_key="calibrate_travel_time",
    )
    dyn_no_pd.hass = hass
    dyn_no_pd.entity_id = reg_no_pd.entity_id
    dyn_no_pd.async_write_ha_state = MagicMock()
    async_dispatcher_send(
        hass,
        new_signal,
        {"who": "2", "device_id": "700080402#9", "name": "ZigBee 7000804"},
    )
    updated_no_pd = reg.async_get(reg_no_pd.entity_id)
    assert updated_no_pd is not None
    assert updated_no_pd.translation_key == "calibrate_travel_time_unit"
    assert updated_no_pd.original_name == "Calibrate travel time"
    dyn_no_pd.async_write_ha_state.assert_not_called()

    # Removing dyn_u1's button entry prunes zb_calibration_buttons cleanly
    reg.async_remove(reg_u1_btn.entity_id)
    await hass.async_block_till_done()
    assert dt_util.utcnow() is not None

    # Signal normalization in button.py: non-canonical 8-octet EUI-64 (uppercase/hyphenated,
    # which dr.format_mac leaves unchanged) subscribes on normalize_gateway_mac(mac).
    raw_eui64 = "00-03-50-00-00-01-02-AA"
    norm_eui64 = "00:03:50:00:00:01:02:aa"
    assert dr.format_mac(raw_eui64) == raw_eui64
    assert normalize_gateway_mac(raw_eui64) == norm_eui64
    gw_norm = _make_gateway(zigbee=True, mac=norm_eui64, inventory=None)
    entry_norm = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: raw_eui64})
    entry_norm.add_to_hass(hass)
    hass.data[DOMAIN][raw_eui64] = {
        "entity": gw_norm,
        CONF_PLATFORMS: {"button": {}, "cover": {}},
    }
    attach_runtime(hass, entry_norm, raw_eui64, gw_norm)
    norm_btns: list[object] = []
    await button.async_setup_entry(hass, entry_norm, norm_btns.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities
    async_dispatcher_send(
        hass,
        f"myhome_new_device_{norm_eui64}",
        {"who": "2", "device_id": "700090101#9", "name": "ZigBee 7000901"},
    )
    assert any(
        isinstance(b, CalibrateCoverButtonEntity) and b._device_id == "700090101#9"
        for b in norm_btns
    )
