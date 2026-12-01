"""Tests for coarse WHAT bucket brightness retention on ZigBee & legacy SCS dimmers (#233)."""
from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_BRIGHTNESS_PCT,
    ATTR_HS_COLOR,
    ATTR_TRANSITION,
    ColorMode,
)
from homeassistant.core import HomeAssistant, State
from OWNd.message import (
    OWNLightingEvent,
    OWNMessage,
    clear_coarse_dimmer_wheres,
)
from OWNd.profiles import F454Profile, Legrand3578Profile
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.myhome.const import (
    CONF_TRANSITION_MODE,
    TRANSITION_MODE_NATIVE,
    TRANSITION_MODE_SOFTWARE,
    percent_to_eight_bits,
)
from custom_components.myhome.light import MyHOMELight
from custom_components.myhome.light_group import MyHOMELightGroup

EUI64_MAC = "00:03:50:00:00:01:02:03"


def _make_zigbee_dimmer(
    hass: HomeAssistant, where: str = "700920901#9"
) -> tuple[MyHOMELight, MagicMock]:
    """Build a ZigBee dimmer entity backed by Legrand3578Profile."""
    profile = Legrand3578Profile()
    gw = MagicMock()
    gw.mac = EUI64_MAC
    gw.unique_id = EUI64_MAC
    gw.log_id = "[3578]"
    gw.profile = profile
    gw.is_zigbee_address_family = True
    gw.is_serial_transport = True
    gw.gateway = SimpleNamespace(profile=profile)
    gw.zigbee_inventory = SimpleNamespace(
        products={"7009209": {"reachable": True, "units": {}}},
        get_node_model=lambda _addr: "Dimmer Switch",
        is_dimmer_where=lambda w: w == where,
        is_non_actuator_where=lambda _w: False,
    )
    gw.device_registry_id = "gw-dev-1"
    gw.availability_signal = f"myhome_{EUI64_MAC}_availability"
    gw.available = True
    gw.is_who_available.return_value = True
    gw.send = AsyncMock(return_value=True)
    gw.send_status_request = AsyncMock(return_value=True)
    gw.sweep_active = False
    gw.initial_discovery_pending = False

    ent = MyHOMELight(
        hass=hass,
        name="ZigBee 7009209",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id=where,
        who="1",
        where=where,
        interface=None,
        dimmable=True,
        manufacturer="Legrand / BTicino",
        model="Dimmer Switch",
        gateway=gw,
    )
    ent.hass = hass
    ent.entity_id = "light.zigbee_7009209_unit_1"
    ent.async_schedule_update_ha_state = MagicMock()
    ent.async_write_ha_state = MagicMock()
    return ent, gw


def _make_scs_dimmer(
    hass: HomeAssistant,
    where: str = "61",
    *,
    transition_mode: str = TRANSITION_MODE_SOFTWARE,
) -> tuple[MyHOMELight, MagicMock]:
    """Build a wired SCS dimmer entity."""
    profile = F454Profile()
    gw = MagicMock()
    gw.mac = "00:03:50:aa:bb:cc"
    gw.unique_id = gw.mac
    gw.log_id = "[F454]"
    gw.profile = profile
    gw.is_zigbee_address_family = False
    gw.is_serial_transport = False
    gw.device_registry_id = "gw-scs-1"
    gw.availability_signal = f"myhome_{gw.mac}_availability"
    gw.available = True
    gw.is_who_available.return_value = True
    gw.send = AsyncMock(return_value=True)
    gw.send_status_request = AsyncMock(return_value=True)
    cfg = MagicMock()
    cfg.options = {CONF_TRANSITION_MODE: transition_mode}
    gw.config_entry = cfg

    ent = MyHOMELight(
        hass=hass,
        name="Living Dimmer",
        entity_name="Living Dimmer",
        icon=None,
        icon_on=None,
        device_id=where,
        who="1",
        where=where,
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F414",
        gateway=gw,
    )
    ent.hass = hass
    ent.entity_id = f"light.dimmer_{where}"
    ent.async_schedule_update_ha_state = MagicMock()
    ent.async_write_ha_state = MagicMock()
    return ent, gw


async def test_zigbee_dimmer_non_optimistic_echo_and_poll_retain_exact_percent(
    hass: HomeAssistant,
) -> None:
    """Setting 32% (82/255 -> WHAT 5) stays non-optimistic until echo and retains 32% instead of 30%."""
    dim_ent, gw = _make_zigbee_dimmer(hass)

    # 1. Command 32% via ATTR_BRIGHTNESS=82 while OFF -> sends *1*5*... non-optimistically
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    assert str(gw.send.await_args_list[-1].args[0]) == "*1*5*700920901#9##"
    assert dim_ent._attr_is_on is None
    assert dim_ent._attr_brightness is None
    assert dim_ent._pending_coarse_level == (5, 32, 82)
    dim_ent.async_schedule_update_ha_state.assert_not_called()

    # 2. Supervisor echo *1*5*700920901#9## arrives ~150 ms - 2.4 s later -> applies 32% / 82
    echo_5 = OWNMessage.parse("*1*5*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_5, OWNLightingEvent)
    dim_ent.handle_event(echo_5)
    assert dim_ent.is_on is True
    assert dim_ent._attr_brightness_pct == 32
    assert dim_ent.brightness == 82
    assert dim_ent._last_brightness_pct == 32
    assert dim_ent._pending_coarse_level is None
    assert dim_ent._retained_coarse_level == (5, 32, 82)

    # 3. Subsequent *#1*700920901#9## status poll returning *1*5*... keeps 32% / 82
    poll_5 = OWNMessage.parse(
        "*1*5*700920901#9##", gateway=gw.profile, is_status_reply=True
    )
    assert isinstance(poll_5, OWNLightingEvent)
    dim_ent.handle_event(poll_5)
    assert dim_ent._attr_brightness_pct == 32
    assert dim_ent.brightness == 82

    # 4. Same-bucket slider nudge while ON (32% -> 34%, ATTR_BRIGHTNESS=87, still WHAT 5):
    # applies immediately AND still sends *1*5*... so 4.5s missing-echo watchdog stays active!
    dim_ent.async_schedule_update_ha_state.reset_mock()
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS: 87})
    assert str(gw.send.await_args_list[-1].args[0]) == "*1*5*700920901#9##"
    assert dim_ent._attr_brightness_pct == 34
    assert dim_ent.brightness == 87
    assert dim_ent._retained_coarse_level == (5, 34, 87)
    dim_ent.async_schedule_update_ha_state.assert_called_once()

    # Delayed echo *1*5*... keeps 34% / 87
    dim_ent.handle_event(echo_5)
    assert dim_ent._attr_brightness_pct == 34
    assert dim_ent.brightness == 87

    # 5. Exact uint8 fidelity: ATTR_BRIGHTNESS=81 (31.76% -> 32%, WHAT 5) keeps raw 81, not 82
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS: 81})
    assert dim_ent._attr_brightness_pct == 32
    assert dim_ent.brightness == 81
    dim_ent.handle_event(echo_5)
    assert dim_ent.brightness == 81

    # 6. Cross-bucket change while ON (32% -> 62%, ATTR_BRIGHTNESS=158 -> WHAT 8):
    # stays non-optimistically at (32%, 81) until *1*8*... echo confirms RF delivery!
    dim_ent.async_schedule_update_ha_state.reset_mock()
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS: 158})
    assert str(gw.send.await_args_list[-1].args[0]) == "*1*8*700920901#9##"
    assert dim_ent._attr_brightness_pct == 32
    assert dim_ent.brightness == 81
    dim_ent.async_schedule_update_ha_state.assert_not_called()

    echo_8 = OWNMessage.parse("*1*8*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_8, OWNLightingEvent)
    dim_ent.handle_event(echo_8)
    assert dim_ent._attr_brightness_pct == 62
    assert dim_ent.brightness == 158

    # 7. Physical wall switch override to a different step (*1*6*... -> WHAT 6) updates to 40%
    wall_6 = OWNMessage.parse("*1*6*700920901#9##", gateway=gw.profile)
    assert isinstance(wall_6, OWNLightingEvent)
    dim_ent.handle_event(wall_6)
    assert dim_ent._attr_brightness_pct == 40
    assert dim_ent.brightness == percent_to_eight_bits(40)
    assert dim_ent._retained_coarse_level == (6, 40, percent_to_eight_bits(40))

    # 8. ATTR_BRIGHTNESS_PCT=38 (same WHAT 6 bucket: 35..44% -> WHAT 6) retains 38% / 97
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 38})
    assert dim_ent._attr_brightness_pct == 38
    assert dim_ent.brightness == percent_to_eight_bits(38)
    dim_ent.handle_event(wall_6)
    assert dim_ent._attr_brightness_pct == 38


async def test_zigbee_dimmer_what1_minimum_vs_what2_and_low_u8_edges(
    hass: HomeAssistant,
    freezer,
) -> None:
    """Distinguish WHAT=1 (1% status reply) from WHAT=2 (5%) so wall steps 1% -> 5% always update."""
    dim_ent, gw = _make_zigbee_dimmer(hass)

    # 1. Command brightness=1 (1/255 clamps 0% -> 1% -> 3/255, sends *1*2*...)
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS: 1})
    assert str(gw.send.await_args_list[-1].args[0]) == "*1*2*700920901#9##"
    echo_2 = OWNMessage.parse("*1*2*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_2, OWNLightingEvent)
    dim_ent.handle_event(echo_2)
    assert dim_ent._attr_brightness_pct == 1
    assert dim_ent.brightness == percent_to_eight_bits(1)
    assert dim_ent._retained_coarse_level == (2, 1, percent_to_eight_bits(1))

    # Command brightness=2 (2/255 already rounds to 1%, keeps exact raw 2/255)
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS: 2})
    assert dim_ent.brightness == 2
    assert dim_ent._retained_coarse_level == (2, 1, 2)

    # 2. Physical wall dim to hardware minimum: tap *1*1*... -> 900ms poll -> status-reply *1*1*...
    tap_1 = OWNMessage.parse("*1*1*700920901#9##", gateway=gw.profile)
    assert isinstance(tap_1, OWNLightingEvent)
    dim_ent.handle_event(tap_1)
    freezer.tick(timedelta(milliseconds=950))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    reply_1 = OWNMessage.parse(
        "*1*1*700920901#9##", gateway=gw.profile, is_status_reply=True
    )
    assert isinstance(reply_1, OWNLightingEvent)
    dim_ent.handle_event(reply_1)
    assert dim_ent._attr_brightness_pct == 1
    assert dim_ent.brightness == percent_to_eight_bits(1)
    assert dim_ent._retained_coarse_level == (1, 1, percent_to_eight_bits(1))

    # 3. Wall step UP from WHAT=1 (1%) to WHAT=2 (*1*2*...) MUST update 1% -> 5%!
    dim_ent.handle_event(echo_2)
    assert dim_ent._attr_brightness_pct == 5
    assert dim_ent.brightness == percent_to_eight_bits(5)
    assert dim_ent._retained_coarse_level == (2, 5, percent_to_eight_bits(5))


async def test_zigbee_dimmer_off_plain_on_timed_no_load_and_restore(
    hass: HomeAssistant,
) -> None:
    """Keep retained bucket across OFF -> plain turn_on, timed turn_on, and HA state restoration."""
    dim_ent, gw = _make_zigbee_dimmer(hass)

    # 1. Set 32% (82) and confirm echo
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    echo_5 = OWNMessage.parse("*1*5*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_5, OWNLightingEvent)
    dim_ent.handle_event(echo_5)
    assert dim_ent.brightness == 82

    # 2. Turn OFF (also test brightness=0 routing to async_turn_off)
    await dim_ent.async_turn_on(**{ATTR_BRIGHTNESS: 0})
    assert str(gw.send.await_args_list[-1].args[0]) == "*1*0*700920901#9##"
    off_ev = OWNMessage.parse("*1*0*700920901#9##", gateway=gw.profile)
    assert isinstance(off_ev, OWNLightingEvent)
    dim_ent.handle_event(off_ev)
    assert dim_ent.is_on is False
    assert dim_ent._retained_coarse_level == (5, 32, 82)

    # 3. Plain turn_on() -> *1*1*... -> echoed *1*5*... restores 32% / 82!
    await dim_ent.async_turn_on()
    assert str(gw.send.await_args_list[-1].args[0]) == "*1*1*700920901#9##"
    dim_ent.handle_event(echo_5)
    assert dim_ent.is_on is True
    assert dim_ent._attr_brightness_pct == 32
    assert dim_ent.brightness == 82

    # 4. Turn OFF -> plain turn_on() -> echoed *1*7*... (different bucket) updates to 50%!
    dim_ent.handle_event(off_ev)
    await dim_ent.async_turn_on()
    echo_7 = OWNMessage.parse("*1*7*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_7, OWNLightingEvent)
    dim_ent.handle_event(echo_7)
    assert dim_ent._attr_brightness_pct == 50
    assert dim_ent.brightness == percent_to_eight_bits(50)

    # 5. async_turn_on_timed with brightness=82 stays non-optimistic, then retains 82 on echo
    dim_ent.handle_event(off_ev)
    await dim_ent.async_turn_on_timed(seconds=30, brightness=82)
    assert dim_ent.is_on is False
    assert dim_ent._pending_coarse_level == (5, 32, 82)
    dim_ent.handle_event(echo_5)
    assert dim_ent.is_on is True
    assert dim_ent._attr_brightness_pct == 32
    assert dim_ent.brightness == 82

    # 6. Pending command cleared on WHAT 19 (no_load) and _set_brightness_instant(0)
    await dim_ent._set_brightness_instant(28)
    assert dim_ent._pending_coarse_level == (5, 28, percent_to_eight_bits(28))
    no_load = OWNMessage.parse("*1*19*700920901#9##", gateway=gw.profile)
    assert isinstance(no_load, OWNLightingEvent)
    dim_ent.handle_event(no_load)
    assert dim_ent._pending_coarse_level is None
    await dim_ent._set_brightness_instant(0)
    assert dim_ent._pending_coarse_level is None

    # 7. State restoration: 32% (82), 1/255 (1% -> what=1), and 0/255
    restored_32, _ = _make_zigbee_dimmer(hass)
    await restored_32.async_restore_last_state(
        State(
            "light.zigbee_7009209_unit_1",
            "on",
            {"supported_color_modes": [ColorMode.BRIGHTNESS], ATTR_BRIGHTNESS: 82},
        )
    )
    assert restored_32._retained_coarse_level == (5, 32, 82)
    restored_32.handle_event(
        OWNMessage.parse(
            "*1*5*700920901#9##", gateway=gw.profile, is_status_reply=True
        )
    )
    assert restored_32._attr_brightness_pct == 32
    assert restored_32.brightness == 82

    # Restored at 1/255 (eight_bits_to_percent(1)==0 -> clamped_pct=1, what=1)
    restored_min, _ = _make_zigbee_dimmer(hass)
    await restored_min.async_restore_last_state(
        State(
            "light.zigbee_7009209_unit_1",
            "on",
            {"supported_color_modes": [ColorMode.BRIGHTNESS], ATTR_BRIGHTNESS: 1},
        )
    )
    assert restored_min._retained_coarse_level == (1, 1, 1)
    restored_min.handle_event(
        OWNMessage.parse(
            "*1*1*700920901#9##", gateway=gw.profile, is_status_reply=True
        )
    )
    assert restored_min._attr_brightness_pct == 1
    assert restored_min.brightness == 1
    # Startup scan returning *1*2*... updates 1% -> 5%
    restored_min.handle_event(
        OWNMessage.parse(
            "*1*2*700920901#9##", gateway=gw.profile, is_status_reply=True
        )
    )
    assert restored_min._attr_brightness_pct == 5

    # Restored at 0 clears _retained_coarse_level
    await restored_min.async_restore_last_state(
        State(
            "light.zigbee_7009209_unit_1",
            "off",
            {"supported_color_modes": [ColorMode.BRIGHTNESS], ATTR_BRIGHTNESS: 0},
        )
    )
    assert restored_min._retained_coarse_level is None


async def test_scs_coarse_vs_fine_dimmers_and_software_fade_edges(
    hass: HomeAssistant,
) -> None:
    """Support coarse-only SCS dimmers (SPEED=240) without altering fine Dimension 1 dimmers (#851)."""
    clear_coarse_dimmer_wheres()
    try:
        # A. Legacy coarse-only SCS dimmer (SPEED=240) in native / transition=0 mode
        coarse_scs, gw_coarse = _make_scs_dimmer(
            hass, where="61", transition_mode=TRANSITION_MODE_SOFTWARE
        )
        coarse_scs.handle_event(OWNMessage.parse("*#1*61*1*130*240##"))
        assert coarse_scs._coarse_speed_seen is True

        # Non-faded transition=0 command at 32% (82) -> sends *1*5*61## and retains 82 on echo!
        await coarse_scs.async_turn_on(**{ATTR_BRIGHTNESS: 82})
        assert str(gw_coarse.send.await_args_list[-1].args[0]) == "*1*5*61##"
        assert coarse_scs.brightness == 82
        coarse_scs.handle_event(OWNMessage.parse("*1*5*61##"))
        assert coarse_scs._attr_brightness_pct == 32
        assert coarse_scs.brightness == 82

        # Software-stepped delta <= 1% shortcut (32% -> 33%, ATTR_BRIGHTNESS=84, transition=1.0)
        await coarse_scs.async_turn_on(**{ATTR_BRIGHTNESS: 84, ATTR_TRANSITION: 1.0})
        assert coarse_scs._attr_brightness_pct == 33
        assert coarse_scs.brightness == 84
        coarse_scs.handle_event(OWNMessage.parse("*1*5*61##"))
        assert coarse_scs._attr_brightness_pct == 33
        assert coarse_scs.brightness == 84

        # Timed turn-on on coarse SCS dimmer retains 32% / 82 across *1*5*61## echo
        await coarse_scs.async_turn_on_timed(seconds=30, brightness=82)
        assert coarse_scs.brightness == 82
        coarse_scs.handle_event(OWNMessage.parse("*1*5*61##"))
        assert coarse_scs.brightness == 82

        # State restore on wired SCS coarse dimmer across startup poll (_from_status_request)
        restored_scs, _ = _make_scs_dimmer(hass, where="61")
        await restored_scs.async_restore_last_state(
            State("light.dimmer_61", "on", {ATTR_BRIGHTNESS: 82})
        )
        assert restored_scs._retained_coarse_level == (5, 32, 82)
        poll_scs = OWNMessage.parse("*1*5*61##")
        setattr(poll_scs, "_from_status_request", True)
        restored_scs.handle_event(poll_scs)
        assert restored_scs.brightness == 82

        # Same-percent u8 nudge with software transition=1.0 (delta=0 no-op send) preserves retention
        await coarse_scs.async_turn_on(**{ATTR_BRIGHTNESS: 81, ATTR_TRANSITION: 1.0})
        assert coarse_scs.brightness == 81
        assert coarse_scs._retained_coarse_level == (5, 32, 81)

        # B. Fine Dimension 1 SCS dimmer (#851): NEVER suppresses Dimension 1 refresh!
        fine_scs, gw_fine = _make_scs_dimmer(
            hass, where="0010", transition_mode=TRANSITION_MODE_NATIVE
        )
        fine_scs.handle_event(OWNMessage.parse("*#1*0010*1*153*4##"))
        assert fine_scs._exact_level_seen is True

        # Native command on fine SCS dimmer leaves _retained_coarse_level None
        await fine_scs.async_turn_on(**{ATTR_BRIGHTNESS: 82})
        assert str(gw_fine.send.await_args_list[-1].args[0]) == "*#1*0010*#1*132*0##"
        assert fine_scs._retained_coarse_level is None

        await fine_scs.async_turn_on_timed(seconds=30, brightness_pct=32)
        assert fine_scs._retained_coarse_level is None

        # Software-stepped delta <= 1% on fine SCS dimmer also keeps _retained_coarse_level None
        fine_soft, gw_fine_soft = _make_scs_dimmer(
            hass, where="0011", transition_mode=TRANSITION_MODE_SOFTWARE
        )
        fine_soft.handle_event(OWNMessage.parse("*#1*0011*1*132*4##"))
        await fine_soft.async_turn_on(**{ATTR_BRIGHTNESS: 84, ATTR_TRANSITION: 1.0})
        assert fine_soft._retained_coarse_level is None

        # Preset echo *1*5*0010## on fine dimmer shows mapped 30% provisionally and polls Dim 1
        gw_fine.send_status_request.reset_mock()
        fine_scs.handle_event(OWNMessage.parse("*1*5*0010##"))
        await hass.async_block_till_done()
        assert fine_scs._attr_brightness_pct == 30
        gw_fine.send_status_request.assert_awaited_once()
        assert str(gw_fine.send_status_request.await_args.args[0]) == "*#1*0010*1##"
    finally:
        clear_coarse_dimmer_wheres()


async def test_zigbee_assumed_state_light_group_retains_commanded_brightness(
    hass: HomeAssistant,
) -> None:
    """Assumed-state ZigBee groups (#25#9, members=[]) retain exact brightness on same-bucket echo."""
    _, gw = _make_zigbee_dimmer(hass)
    grp = MyHOMELightGroup(
        hass=hass,
        name="ZigBee Dimmer Group",
        device_id="#25#9",
        group=25,
        gateway=gw,
        members=[],
        dimmable=True,
        color_temp=False,
        rgb=False,
        hs=False,
        raw_where="#25#9",
    )
    grp.hass = hass
    grp.entity_id = "light.zigbee_dimmer_group"
    grp.async_write_ha_state = MagicMock()

    # 1. Set 32% (ATTR_BRIGHTNESS=82) -> sends *1*5*#25#9## and retains 82 across *1*5*#25#9## echo
    await grp.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    assert str(gw.send.await_args_list[-1].args[0]) == "*1*5*#25#9##"
    assert grp.brightness == 82
    assert grp._last_brightness_pct == 32

    grp.handle_event(OWNMessage.parse("*1*5*#25#9##", gateway=gw.profile))
    assert grp.brightness == 82
    assert grp._last_brightness_pct == 32

    # 2. Turn group OFF and plain ON -> echoed *1*5*#25#9## restores 82 / 32%
    await grp.async_turn_off()
    grp.handle_event(OWNMessage.parse("*1*0*#25#9##", gateway=gw.profile))
    assert grp.is_on is False
    await grp.async_turn_on()
    grp.handle_event(OWNMessage.parse("*1*5*#25#9##", gateway=gw.profile))
    assert grp.is_on is True
    assert grp.brightness == 82
    assert grp._last_brightness_pct == 32

    # 3. Different bucket (*1*8*#25#9## -> 60%) updates group brightness to 60% / 153
    grp.handle_event(OWNMessage.parse("*1*8*#25#9##", gateway=gw.profile))
    assert grp.brightness == percent_to_eight_bits(60)
    assert grp._last_brightness_pct == 60


async def test_zigbee_dimmer_echo_ttl_nack_stale_poll_and_multi_unit(
    hass: HomeAssistant,
    freezer,
) -> None:
    """Verify TTL window, NACK cleanup, stale poll preservation, and multi-unit isolation."""
    unit1, gw = _make_zigbee_dimmer(hass, where="700920901#9")
    unit2, _ = _make_zigbee_dimmer(hass, where="700920902#9")
    unit2._gateway_handler = gw
    unit2.entity_id = "light.zigbee_7009209_unit_2"

    # 1. Echo within 2.4s keeps 32% / 82; after 8s TTL, status poll keeps 32%, unsolicited flips to 30%
    await unit1.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    freezer.tick(timedelta(seconds=2.4))
    echo_5 = OWNMessage.parse("*1*5*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_5, OWNLightingEvent)
    unit1.handle_event(echo_5)
    assert unit1._attr_brightness_pct == 32
    assert unit1.brightness == 82

    freezer.tick(timedelta(seconds=10))
    poll_5 = OWNMessage.parse(
        "*1*5*700920901#9##", gateway=gw.profile, is_status_reply=True
    )
    assert isinstance(poll_5, OWNLightingEvent)
    unit1.handle_event(poll_5)
    assert unit1._attr_brightness_pct == 32
    assert unit1.brightness == 82

    # Unsolicited external *1*5*... long after HA's command updates to mapped 30%
    unit1.handle_event(echo_5)
    assert unit1._attr_brightness_pct == 30
    assert unit1.brightness == percent_to_eight_bits(30)

    # 2. Multi-unit isolation: unit2 retains 62% (WHAT 8) independently of unit1
    await unit2.async_turn_on(**{ATTR_BRIGHTNESS: 158})
    echo_u2_8 = OWNMessage.parse("*1*8*700920902#9##", gateway=gw.profile)
    assert isinstance(echo_u2_8, OWNLightingEvent)
    unit2.handle_event(echo_u2_8)
    assert unit2._attr_brightness_pct == 62
    assert unit2.brightness == 158
    assert unit1._attr_brightness_pct == 30

    # 3. Stale poll of old bucket (WHAT 5) while new cross-bucket command (WHAT 8 -> 62%) is pending
    await unit1.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    unit1.handle_event(echo_5)
    assert unit1._attr_brightness_pct == 32
    await unit1.async_turn_on(**{ATTR_BRIGHTNESS: 158})  # pending WHAT 8 (62%)
    unit1.handle_event(poll_5)  # stale poll for WHAT 5 arrives first
    assert unit1._attr_brightness_pct == 32
    assert unit1._pending_coarse_level == (8, 62, 158)
    echo_8 = OWNMessage.parse("*1*8*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_8, OWNLightingEvent)
    unit1.handle_event(echo_8)
    assert unit1._attr_brightness_pct == 62
    assert unit1.brightness == 158

    # 4. Dropped pending command expires after TTL so later external *1*5*... applies 30%
    unit1.handle_event(OWNMessage.parse("*1*0*700920901#9##", gateway=gw.profile))
    await unit1.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    assert unit1._pending_coarse_level == (5, 32, 82)
    freezer.tick(timedelta(seconds=10))
    unit1.handle_event(echo_5)
    assert unit1._attr_brightness_pct == 30
    assert unit1._pending_coarse_level is None

    # 5. Async Future NACK clears pending immediately; delayed write_ts anchors TTL
    unit1.handle_event(OWNMessage.parse("*1*0*700920901#9##", gateway=gw.profile))
    loop = asyncio.get_running_loop()
    nack_fut: asyncio.Future[float] = loop.create_future()
    gw.send.return_value = nack_fut
    await unit1.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    assert unit1._pending_coarse_level == (5, 32, 82)
    nack_fut.set_exception(RuntimeError("NACK"))
    await asyncio.sleep(0)
    assert unit1._pending_coarse_level is None

    queued_fut: asyncio.Future[float] = loop.create_future()
    gw.send.return_value = queued_fut
    await unit1.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    assert unit1._pending_coarse_level == (5, 32, 82)
    freezer.tick(timedelta(seconds=3))
    queued_fut.set_result(time.monotonic())
    await asyncio.sleep(0)
    freezer.tick(timedelta(seconds=6))  # 6s after write_ts (< 8s TTL)
    unit1.handle_event(echo_5)
    assert unit1._attr_brightness_pct == 32
    gw.send.return_value = True


async def test_zigbee_light_group_echo_ttl_poll_and_clear_edges(
    hass: HomeAssistant,
    freezer,
) -> None:
    """Assumed-state ZigBee group enforces echo TTL, poll retention, 1/255 floor, and NACK cleanup."""
    _, gw = _make_zigbee_dimmer(hass)
    grp = MyHOMELightGroup(
        hass=hass,
        name="ZigBee Dimmer Group",
        device_id="#25#9",
        group=25,
        gateway=gw,
        members=[],
        dimmable=True,
        color_temp=False,
        rgb=True,
        hs=True,
        raw_where="#25#9",
    )
    grp.hass = hass
    grp.entity_id = "light.zigbee_dimmer_group"
    grp.async_write_ha_state = MagicMock()

    # 1/255 clamps level to 1% (WHAT 2) while preserving exact raw brightness 1
    await grp.async_turn_on(**{ATTR_BRIGHTNESS: 1})
    assert grp.brightness == 1
    assert grp._retained_coarse_level == (2, 1, 1)

    # Set 32% (82) -> after TTL, status poll keeps 82 while unsolicited event updates to 30%
    await grp.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    freezer.tick(timedelta(seconds=10))
    poll_5 = OWNMessage.parse("*1*5*#25#9##", gateway=gw.profile, is_status_reply=True)
    grp.handle_event(poll_5)
    assert grp.brightness == 82
    assert grp._last_brightness_pct == 32

    grp.handle_event(OWNMessage.parse("*1*5*#25#9##", gateway=gw.profile))
    assert grp.brightness == percent_to_eight_bits(30)
    assert grp._last_brightness_pct == 30

    # NACK clears echo window immediately; HS command clears _retained_coarse_level
    loop = asyncio.get_running_loop()
    nack_fut: asyncio.Future[float] = loop.create_future()
    gw.send.return_value = nack_fut
    await grp.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    nack_fut.set_exception(RuntimeError("NACK"))
    await asyncio.sleep(0)
    assert grp._coarse_echo_until == 0.0
    grp.handle_event(OWNMessage.parse("*1*5*#25#9##", gateway=gw.profile))
    assert grp.brightness == percent_to_eight_bits(30)
    gw.send.return_value = True

    await grp.async_turn_on(**{ATTR_HS_COLOR: (120.0, 50.0), ATTR_BRIGHTNESS: 82})
    assert grp._retained_coarse_level is None


async def test_zigbee_dimmer_same_bucket_nack_rollback_and_timed_turn_on(
    hass: HomeAssistant,
    freezer,
) -> None:
    """Same-bucket NACK rolls back optimistic level/state; plain timed turn_on anchors echo window."""
    ent, gw = _make_zigbee_dimmer(hass)
    echo_5 = OWNMessage.parse("*1*5*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_5, OWNLightingEvent)

    # Establish ON at 32% (82) in WHAT=5
    await ent.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    ent.handle_event(echo_5)
    assert ent._retained_coarse_level == (5, 32, 82)
    assert ent.brightness == 82

    # Plain timed turn_on without brightness anchors coarse echo window (light.py:1550)
    ent._clear_coarse_echo_window()
    assert ent._coarse_echo_until == 0.0
    await ent.async_turn_on_timed(seconds=30)
    assert ent._coarse_echo_until > 0.0
    ent.handle_event(echo_5)
    assert ent.brightness == 82

    # Same-bucket nudge 32% -> 34% (87) whose write Future fails with NACK rolls back to 32% / 82
    loop = asyncio.get_running_loop()
    nack_fut: asyncio.Future[float] = loop.create_future()
    gw.send.return_value = nack_fut
    await ent.async_turn_on(**{ATTR_BRIGHTNESS: 87})
    assert ent.brightness == 87
    assert ent._retained_coarse_level == (5, 34, 87)
    nack_fut.set_exception(RuntimeError("NACK"))
    await asyncio.sleep(0)
    assert ent._retained_coarse_level == (5, 32, 82)
    assert ent._attr_brightness_pct == 32
    assert ent.brightness == 82

    # Detached entity (hass=None) rollback branch also works without scheduling error
    ent.hass = None
    nack_fut2: asyncio.Future[float] = loop.create_future()
    gw.send.return_value = nack_fut2
    await ent.async_turn_on(**{ATTR_BRIGHTNESS: 87})
    nack_fut2.cancel()
    await asyncio.sleep(0)
    assert ent._retained_coarse_level == (5, 32, 82)
    assert ent.brightness == 82
    ent.hass = hass
    gw.send.return_value = True

    # SCS coarse dimmer NACK rollback across native, _set_brightness_instant, and software instant
    scs_nat, scs_gw = _make_scs_dimmer(hass, transition_mode=TRANSITION_MODE_NATIVE)
    scs_nat._coarse_speed_seen = True
    await scs_nat.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    assert scs_nat._retained_coarse_level == (5, 32, 82)

    scs_nack: asyncio.Future[float] = loop.create_future()
    scs_gw.send.return_value = scs_nack
    await scs_nat.async_turn_on(**{ATTR_BRIGHTNESS: 87})
    scs_nack.set_exception(RuntimeError("NACK"))
    await asyncio.sleep(0)
    assert scs_nat._retained_coarse_level == (5, 32, 82)
    assert scs_nat.brightness == 82

    scs_inst_nack: asyncio.Future[float] = loop.create_future()
    scs_gw.send.return_value = scs_inst_nack
    await scs_nat._set_brightness_instant(45)
    assert scs_nat._retained_coarse_level == (6, 45, percent_to_eight_bits(45))
    scs_inst_nack.set_exception(RuntimeError("NACK"))
    await asyncio.sleep(0)
    assert scs_nat._retained_coarse_level == (5, 32, 82)
    scs_gw.send.return_value = True

    scs_sw, sw_gw = _make_scs_dimmer(hass, transition_mode=TRANSITION_MODE_SOFTWARE)
    scs_sw._coarse_speed_seen = True
    await scs_sw.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    assert scs_sw._retained_coarse_level == (5, 32, 82)
    sw_nack: asyncio.Future[float] = loop.create_future()
    sw_gw.send.return_value = sw_nack
    await scs_sw.async_turn_on(**{ATTR_BRIGHTNESS: 84, ATTR_TRANSITION: 1.0})
    sw_nack.set_exception(RuntimeError("NACK"))
    await asyncio.sleep(0)
    assert scs_sw._retained_coarse_level == (5, 32, 82)
    assert scs_sw.brightness == 82
    clear_coarse_dimmer_wheres()


async def test_zigbee_what1_stale_poll_broadcast_poll_scope_and_dimmer_promotion(
    hass: HomeAssistant,
    freezer,
) -> None:
    """Stale WHAT=1 poll preserves pending cross-bucket cmd; _poll_targets_self & promotion edge cases."""
    ent, gw = _make_zigbee_dimmer(hass, where="700920901#9")
    unit2, _ = _make_zigbee_dimmer(hass, where="700920902#9")
    unit2._gateway_handler = gw

    # 1. Stale *1*1*... status reply while cross-bucket 62% (WHAT=8) is pending keeps pending intact
    await ent.async_turn_on(**{ATTR_BRIGHTNESS: 158})
    assert ent._pending_coarse_level == (8, 62, 158)
    stale_what1 = OWNMessage.parse(
        "*1*1*700920901#9##", gateway=gw.profile, is_status_reply=True
    )
    assert isinstance(stale_what1, OWNLightingEvent)
    ent.handle_event(stale_what1)
    assert ent._attr_brightness_pct == 1
    assert ent._pending_coarse_level == (8, 62, 158)
    assert ent._coarse_echo_until > 0.0

    # Genuine echo *1*8*... arrives right after -> promotes 62% / 158 instead of snapping to 60%!
    echo_8 = OWNMessage.parse("*1*8*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_8, OWNLightingEvent)
    ent.handle_event(echo_8)
    assert ent._attr_brightness_pct == 62
    assert ent.brightness == 158

    # Expired pending command IS cleared when a later *1*1*... status reply arrives
    ent._pending_coarse_level = (5, 32, 82)
    ent._pending_coarse_level_until = time.monotonic() - 1.0
    ent.handle_event(stale_what1)
    assert ent._pending_coarse_level is None
    assert ent._coarse_echo_until == 0.0
    assert ent._attr_brightness_pct == 1

    # 2. _poll_targets_self matches ZigBee broadcast 0#9, unit-scoped 0#01#9, and group #25#9
    gw._resync_manager = SimpleNamespace(
        group_members={"#25#9": {"700920901#9"}}
    )
    gw._command_pool = SimpleNamespace(_in_flight_messages=[])
    await ent.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    echo_5 = OWNMessage.parse("*1*5*700920901#9##", gateway=gw.profile)
    assert isinstance(echo_5, OWNLightingEvent)
    ent.handle_event(echo_5)
    freezer.tick(timedelta(seconds=10))

    for poll_frame, matches_u1, matches_u2 in (
        ("*#1*0#9##", True, True),
        ("*#1*0#00#9##", True, True),
        ("*#1*0#01#9##", True, False),
        ("*#1*#25#9##", True, False),
        ("*#1*1##", False, False),
    ):
        parsed_poll = OWNMessage.parse(poll_frame, gateway=gw.profile)
        assert ent._poll_targets_self(parsed_poll) is matches_u1
        assert unit2._poll_targets_self(parsed_poll) is matches_u2

    # In-flight broadcast *#1*0#9## keeps 32% / 82 across untagged unicast *1*5*700920901#9## reply!
    gw._command_pool._in_flight_messages.append(
        OWNMessage.parse("*#1*0#9##", gateway=gw.profile)
    )
    ent.handle_event(echo_5)
    assert ent.brightness == 82
    gw._command_pool._in_flight_messages.clear()

    # 3. _maybe_promote_zigbee_dimmer guards COLOR_TEMP and resets _bus_state_complete when ON without brightness
    ct_light = MyHOMELight(
        hass=hass,
        name="CT ZigBee",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="700920901#9",
        who="1",
        where="700920901#9",
        interface=None,
        dimmable=True,
        color_temp=True,
        manufacturer="Legrand / BTicino",
        model="Dimmer",
        gateway=gw,
    )
    assert ct_light._maybe_promote_zigbee_dimmer() is False
    assert ct_light.supported_color_modes == {ColorMode.COLOR_TEMP}

    onoff_light = MyHOMELight(
        hass=hass,
        name="Cold Power-On",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="700920901#9",
        who="1",
        where="700920901#9",
        interface=None,
        dimmable=False,
        manufacturer="Legrand / BTicino",
        model="Switch",
        gateway=gw,
    )
    onoff_light._attr_is_on = True
    onoff_light._attr_brightness = None
    onoff_light._bus_state_complete = True
    assert onoff_light._maybe_promote_zigbee_dimmer() is True
    assert onoff_light.supported_color_modes == {ColorMode.BRIGHTNESS}
    assert onoff_light._bus_state_complete is False


async def test_zigbee_light_group_nack_rollback_superseded_token_and_poll_scoping(
    hass: HomeAssistant,
    freezer,
) -> None:
    """Cover superseded _on_written token, NACK state rollback, and _is_from_poll / _poll_targets_group."""
    _, gw = _make_zigbee_dimmer(hass)
    gw._command_pool = SimpleNamespace(_in_flight_messages=[])
    grp = MyHOMELightGroup(
        hass=hass,
        name="ZigBee Group 25",
        device_id="#25#9",
        group=25,
        gateway=gw,
        members=[],
        dimmable=True,
        color_temp=False,
        rgb=False,
        hs=False,
        raw_where="#25#9",
    )
    grp.hass = hass
    grp.entity_id = "light.zigbee_group_25"
    grp.async_write_ha_state = MagicMock()
    grp.async_schedule_update_ha_state = MagicMock()

    # 1. Superseded Future token returns early without mutating newer command's window (light_group.py:160)
    loop = asyncio.get_running_loop()
    fut1: asyncio.Future[float] = loop.create_future()
    fut2: asyncio.Future[float] = loop.create_future()
    gw.send.return_value = fut1
    await grp.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    gw.send.return_value = fut2
    await grp.async_turn_on(**{ATTR_BRIGHTNESS: 158})
    fut1.set_exception(RuntimeError("superseded NACK"))
    await asyncio.sleep(0)
    assert grp._retained_coarse_level == (8, 62, 158)
    fut2.set_result(time.monotonic())
    await asyncio.sleep(0)
    assert grp._coarse_echo_until > 0.0

    # 2. Failed write rolls back _retained_coarse_level, _attr_is_on, _attr_brightness, and _last_brightness_pct
    fut3: asyncio.Future[float] = loop.create_future()
    gw.send.return_value = fut3
    await grp.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    assert grp._retained_coarse_level == (5, 32, 82)
    fut3.set_exception(RuntimeError("NACK"))
    await asyncio.sleep(0)
    assert grp._retained_coarse_level == (8, 62, 158)
    assert grp.brightness == 158
    assert grp._last_brightness_pct == 62
    grp.async_schedule_update_ha_state.assert_called()

    # Detached group (hass=None) rollback branch
    grp.hass = None
    fut4: asyncio.Future[float] = loop.create_future()
    gw.send.return_value = fut4
    await grp.async_turn_on(**{ATTR_BRIGHTNESS: 82})
    fut4.cancel()
    await asyncio.sleep(0)
    assert grp._retained_coarse_level == (8, 62, 158)
    grp.hass = hass
    gw.send.return_value = True

    # 3. _is_from_poll branches: _from_status_request, sweep_active, and scoped _in_flight_messages
    untagged = OWNMessage.parse("*1*8*#25#9##", gateway=gw.profile)
    tagged_internal = SimpleNamespace(_from_status_request=True)
    assert grp._is_from_poll(tagged_internal) is True

    gw.sweep_active = True
    assert grp._is_from_poll(untagged) is True
    gw.sweep_active = False

    for frame_str, expected in (
        ("*#1*0##", True),
        ("*#1*#25#9##", True),
        ("*#1*0#9##", True),
        ("*#1*0#00#9##", True),
        ("*#1*0#01#9##", False),
        ("*#1*700053501#9##", False),
    ):
        gw._command_pool._in_flight_messages = [
            OWNMessage.parse(frame_str, gateway=gw.profile)
        ]
        assert grp._is_from_poll(untagged) is expected

    # Empty/None WHERE in in-flight message returns False
    gw._command_pool._in_flight_messages = [
        SimpleNamespace(who=1, is_status_request=True, where=None)
    ]
    assert grp._is_from_poll(untagged) is False

    # Routed SCS group (#5#4#02) matches 0#4#02 and rejects 0#4#03
    _, scs_gw = _make_scs_dimmer(hass)
    scs_gw.sweep_active = False
    scs_grp = MyHOMELightGroup(
        hass=hass,
        name="Routed Group 5",
        device_id="#5#4#02",
        group=5,
        gateway=scs_gw,
        members=[],
        dimmable=True,
        color_temp=False,
        rgb=False,
        hs=False,
        raw_where="#5",
    )
    scs_gw._command_pool = SimpleNamespace(
        _in_flight_messages=[OWNMessage.parse("*#1*0#4#02##", gateway=scs_gw.profile)]
    )
    assert scs_grp._is_from_poll(OWNMessage.parse("*1*5*#5#4#02##")) is True
    scs_gw._command_pool._in_flight_messages = [
        OWNMessage.parse("*#1*0#4#03##", gateway=scs_gw.profile)
    ]
    assert scs_grp._is_from_poll(OWNMessage.parse("*1*5*#5#4#02##")) is False
