"""Comprehensive WHO=14 actuator lock & echo-confirmed light/switch tests (#976)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_BRIGHTNESS_PCT,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ATTR_RGB_COLOR,
    ATTR_TRANSITION,
    ColorMode,
)
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from OWNd.message import OWNCommand, OWNEvent, OWNMessage
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.myhome import gateway_confirm
from custom_components.myhome import light as light_mod
from custom_components.myhome.actuator_lock import (
    ActuatorLockManager,
    apply_actuator_lock_state,
)
from custom_components.myhome.const import (
    CONF_TRANSITION_MODE,
    DOMAIN,
    TRANSITION_MODE_NATIVE,
    TRANSITION_MODE_SOFTWARE,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.expose import ExposeManager
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_confirm import LightEchoWatchdog
from custom_components.myhome.light import ATTR_COLOR_TEMP, MyHOMELight
from custom_components.myhome.switch import MyHOMESwitch

GW_MAC = "00:03:50:aa:55:01"


def _make_gateway(
    hass: HomeAssistant,
    *,
    model: str = "MH200N",
    options: dict[str, Any] | None = None,
    mac: str = GW_MAC,
) -> tuple[MockConfigEntry, MyHOMEGatewayHandler]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.55",
            CONF_PORT: 20000,
            CONF_PASSWORD: "secret",
            CONF_MAC: mac,
            CONF_NAME: model,
        },
        options=options or {},
        unique_id=mac,
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    handler.send = AsyncMock()
    handler.send_fade_step = AsyncMock()
    handler.send_status_request = AsyncMock()
    entry.runtime_data = MyHOMERuntimeData(gateway=handler)
    return entry, handler


def _attach_live_entity(hass: HomeAssistant, entity: Any, entity_id: str) -> list[Event]:
    """Attach an entity to ``hass`` so ``_publish_state`` writes real HA state machine states."""
    entity.hass = hass
    entity.entity_id = entity_id
    entity.platform = MagicMock(config_entry=entity._gateway_handler.config_entry)
    entity._register_availability_listener()

    @callback
    def _write_state() -> None:
        if entity._attr_is_on is None:
            st = "unknown"
        else:
            st = "on" if entity._attr_is_on else "off"
        attrs = dict(entity.state_attributes or {})
        attrs.update(entity.extra_state_attributes or {})
        hass.states.async_set(entity_id, st, attrs)

    entity.async_write_ha_state = _write_state
    entity.async_schedule_update_ha_state = _write_state
    events: list[Event] = []

    @callback
    def _record_event(ev: Event) -> None:
        events.append(ev)

    async_track_state_change_event(hass, [entity_id], _record_event)
    return events


async def _expire_watchdog(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# 1. Scenario S3: @wave68runner MH200N dimmer 55 + WLED 1015 ExposeManager
# ---------------------------------------------------------------------------


async def test_s3_mh200n_dimmer_55_wled_1015_zero_bounce_locked_on_off_and_cold_boot(
    hass: HomeAssistant,
) -> None:
    """Verify 0.0s state bounce and 0 WLED 1015 follower triggers across locked ON, OFF, and None."""
    entry, handler = _make_gateway(
        hass,
        model="MH200N",
        options={CONF_TRANSITION_MODE: TRANSITION_MODE_NATIVE},
    )
    dimmer_55 = MyHOMELight(
        hass=hass,
        name="Dimmer 55",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="55",
        who="1",
        where="55",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    dimmer_events = _attach_live_entity(hass, dimmer_55, "light.dimmer_55")

    # Configure WLED 1015 follower exposed onto SCS bus via ExposeManager:
    # An HA follower mirrors light.dimmer_55 -> light.wled_follower -> ExposeBinding(1015)
    hass.states.async_set("light.wled_follower", "off", {})
    wled_follower_triggers: list[str] = []

    @callback
    def _mirror_dimmer_to_wled(ev: Event) -> None:
        new_st = ev.data.get("new_state")
        old_st = ev.data.get("old_state")
        if new_st is None or (
            old_st is not None
            and old_st.state == new_st.state
            and old_st.attributes.get("brightness") == new_st.attributes.get("brightness")
        ):
            return
        wled_follower_triggers.append(f"{new_st.state}:{new_st.attributes.get('brightness')}")
        hass.states.async_set(
            "light.wled_follower",
            new_st.state,
            {"brightness": new_st.attributes.get("brightness")},
        )

    unsub_mirror = async_track_state_change_event(hass, ["light.dimmer_55"], _mirror_dimmer_to_wled)
    expose_mgr = ExposeManager(
        hass,
        entry,
        handler,
        [{"entity_id": "light.wled_follower", "who": 1, "where": "1015", "cooldown": 0.0}],
    )
    await expose_mgr.async_start()
    exposed_tx: list[str] = []
    handler.send_exposed = AsyncMock(side_effect=lambda cmd, **_kw: exposed_tx.append(str(cmd)))

    try:
        # --- Phase A: Locked while OFF (*1*0*55## then *14*0*55##) ---
        dimmer_55.handle_event(OWNEvent.parse("*1*0*55##"))
        await hass.async_block_till_done()
        assert hass.states.get("light.dimmer_55").state == "off"

        handler._actuator_locks.observe(OWNMessage.parse("*14*0*55##"))
        await hass.async_block_till_done()
        assert dimmer_55.actuator_locked is True
        assert hass.states.get("light.dimmer_55").attributes["actuator_locked"] is True

        wled_follower_triggers.clear()
        exposed_tx.clear()
        dimmer_events.clear()
        handler.send.reset_mock()
        handler.send_status_request.reset_mock()

        # User drags slider to 80% and calls timed turn-on while locked OFF
        await dimmer_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80})
        await dimmer_55.async_turn_on_timed(duration=60, brightness_pct=70)
        await hass.async_block_till_done()

        # Commands still transmit on SCS (in case actuator power-cycled offline),
        # but HA state NEVER bounces to ON and WLED 1015 NEVER triggers!
        assert [str(c.args[0]) for c in handler.send.await_args_list] == [
            "*#1*55*#1*180*0##",
            "*#1*55*#1*170*0##",
            "*1*11*55##",
        ]
        assert dimmer_55.is_on is False
        assert dimmer_55._last_brightness_pct == 100  # NOT corrupted by rejected 80%/70% writes!
        assert hass.states.get("light.dimmer_55").state == "off"
        assert dimmer_events == []
        assert wled_follower_triggers == []
        assert exposed_tx == []

        # Watchdog skips arming & polling when known locked
        handler._echo_watchdog.command_acknowledged(
            OWNCommand.parse("*#1*55*#1*180*0##"), time.monotonic()
        )
        assert handler._echo_watchdog.pending == {}
        await _expire_watchdog(hass)
        handler.send_status_request.assert_not_called()

        # --- Phase B: Unlock (*14*1*55##) skips redundant #612 poll because _bus_state_complete=True ---
        handler._actuator_locks.observe(OWNMessage.parse("*14*1*55##"))
        await hass.async_block_till_done()
        assert dimmer_55.actuator_locked is False
        assert hass.states.get("light.dimmer_55").attributes["actuator_locked"] is False
        handler.send_status_request.assert_not_called()

        # --- Phase C: Locked while ON at 20% (*#1*55*1*120*5## then *14*0*55##) ---
        dimmer_55.handle_event(OWNEvent.parse("*#1*55*1*120*5##"))
        await hass.async_block_till_done()
        assert dimmer_55.is_on is True
        assert dimmer_55._attr_brightness_pct == 20

        handler._actuator_locks.observe(OWNMessage.parse("*14*0*55##"))
        await hass.async_block_till_done()
        assert dimmer_55.actuator_locked is True

        wled_follower_triggers.clear()
        exposed_tx.clear()
        handler.send.reset_mock()

        # Slider drag 20% -> 80% + click OFF while locked ON at 20%
        await dimmer_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80})
        await dimmer_55.async_turn_off()
        await hass.async_block_till_done()

        assert [str(c.args[0]) for c in handler.send.await_args_list] == [
            "*#1*55*#1*180*0##",
            "*1*0*55##",
        ]
        assert dimmer_55.is_on is True
        assert dimmer_55._attr_brightness_pct == 20
        assert wled_follower_triggers == []
        assert exposed_tx == []

        # --- Phase D: Cold boot (actuator_locked is None) while physically locked ON at 20% ---
        handler._actuator_locks.clear()
        dimmer_55._actuator_locked = None
        dimmer_55._attr_extra_state_attributes.pop("actuator_locked", None)
        dimmer_55.async_write_ha_state()
        await hass.async_block_till_done()

        wled_follower_triggers.clear()
        exposed_tx.clear()
        handler.send_status_request.reset_mock()

        async def _mh200n_status_reply(cmd: Any) -> None:
            raw = str(cmd)
            if raw == "*#1*55##":
                dimmer_55.handle_event(OWNEvent.parse("*1*1*55##"))
            elif raw == "*#1*55*1##":
                dimmer_55.handle_event(OWNEvent.parse("*#1*55*1*120*5##"))

        handler.send_status_request.side_effect = _mh200n_status_reply

        # Drag slider 20% -> 80% when actuator_locked is None:
        # 1) Immediately: state stays 20% (0 drift, 0 follower triggers)
        # 2) At 1.5s: LightEchoWatchdog polls *#1*55## AND *#1*55*1## -> stays 20% (0 permanent drift!)
        await dimmer_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80})
        handler._echo_watchdog.command_acknowledged(
            OWNCommand.parse("*#1*55*#1*180*0##"), time.monotonic()
        )
        assert dimmer_55._attr_brightness_pct == 20
        assert wled_follower_triggers == []

        await _expire_watchdog(hass)
        assert [str(c.args[0]) for c in handler.send_status_request.await_args_list] == [
            "*#1*55##",
            "*#1*55*1##",
        ]
        assert dimmer_55.is_on is True
        assert dimmer_55._attr_brightness_pct == 20
        assert wled_follower_triggers == []
        assert exposed_tx == []
    finally:
        unsub_mirror()
        await expose_mgr.async_stop()


# ---------------------------------------------------------------------------
# 2. Dimension-Aware LightEchoWatchdog (Dim 1, Dim 12, Dim 14, #9, Lock Skip)
# ---------------------------------------------------------------------------


async def test_watchdog_dimension_aware_read_back_zigbee_guard_and_lock_skip(
    hass: HomeAssistant,
) -> None:
    """Verify Dim 1/12/14 status_seen & _confirm read-backs, #9 ZigBee guard, and lock skip."""
    locks = ActuatorLockManager(SimpleNamespace(hass=hass, config_entry=None))  # type: ignore[arg-type]
    handler = SimpleNamespace(
        hass=hass,
        log_id="[GW]",
        send_status_request=AsyncMock(),
        _actuator_locks=locks,
    )
    dog = LightEchoWatchdog(handler)  # type: ignore[arg-type]
    try:
        # 1. Dim 14 (color_temp): sentinel *#1*25*14*1## does NOT satisfy watch; valid *#1*25*14*300## DOES
        dog.command_acknowledged(OWNCommand.parse("*#1*25*#14*300##"), time.monotonic())
        assert dog.pending == {"25": "*#1*25*#14*300##"}
        dog.status_seen(OWNMessage.parse("*#1*25*14*1##"))
        assert "25" in dog.pending
        dog.status_seen(OWNMessage.parse("*#1*25*14*300##"))
        assert dog.pending == {}

        # Unanswered Dim 14 polls both status and Dim 14
        dog.command_acknowledged(OWNCommand.parse("*#1*25*#14*300##"), time.monotonic())
        await _expire_watchdog(hass)
        assert [str(c.args[0]) for c in handler.send_status_request.await_args_list] == [
            "*#1*25##",
            "*#1*25*14##",
        ]
        handler.send_status_request.reset_mock()

        # 2. Dim 12 (HSV): sentinel 511*127*255 and wrong polarity V=0 do NOT satisfy V=80 watch;
        # matching V=80 Dim 12 event DOES satisfy watch
        dog.command_acknowledged(OWNCommand.parse("*#1*26*#12*120*50*80##"), time.monotonic())
        dog.status_seen(OWNMessage.parse("*#1*26*12*511*127*255##"))
        dog.status_seen(OWNMessage.parse("*#1*26*12*120*50*0##"))
        assert "26" in dog.pending
        dog.status_seen(OWNMessage.parse("*#1*26*12*120*50*80##"))
        assert dog.pending == {}

        # Unanswered Dim 12 polls both status and Dim 12
        dog.command_acknowledged(OWNCommand.parse("*#1*26*#12*120*50*80##"), time.monotonic())
        await _expire_watchdog(hass)
        assert [str(c.args[0]) for c in handler.send_status_request.await_args_list] == [
            "*#1*26##",
            "*#1*26*12##",
        ]
        handler.send_status_request.reset_mock()

        # 3. ZigBee #9 Dim 1 write skips get_brightness (3578 NACKs Dim 1)
        dog.command_acknowledged(
            OWNCommand.parse("*#1*701234501#9*#1*150*0##"), time.monotonic()
        )
        await _expire_watchdog(hass)
        assert [str(c.args[0]) for c in handler.send_status_request.await_args_list] == [
            "*#1*701234501#9##",
        ]
        handler.send_status_request.reset_mock()

        # 4. Lock observed AFTER watch armed cancels/skips _confirm at expiry (0 polls!)
        dog.command_acknowledged(OWNCommand.parse("*1*1*55##"), time.monotonic())
        assert "55" in dog.pending
        locks.set_point_lock("55", None, True, observed=True)
        await _expire_watchdog(hass)
        handler.send_status_request.assert_not_called()

        # 5. Lock already active when new command_acknowledged replaces previous watch
        locks.set_point_lock("55", None, False, observed=True)
        dog.command_acknowledged(OWNCommand.parse("*1*1*55##"), time.monotonic())
        assert "55" in dog.pending
        locks.set_point_lock("55", None, True, observed=True)
        dog.command_acknowledged(OWNCommand.parse("*1*0*55##"), time.monotonic())
        assert dog.pending == {}

        # 6. Dim 14 sentinel write (<= 1) returns None in _commanded_on
        assert gateway_confirm._commanded_on(OWNCommand.parse("*#1*25*#14*1##")) is None
        assert (
            gateway_confirm._commanded_on(SimpleNamespace(what=None, dimension=14, dimension_value=[]))
            is None
        )
    finally:
        dog.cancel_all()


# ---------------------------------------------------------------------------
# 3. RestoreEntity, Pre-Seeded Lock, DALI Carryover & Self-Healing
# ---------------------------------------------------------------------------


async def test_restore_entity_initial_poll_and_dali_self_healing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify RestoreEntity + initial poll preserves actuator_locked=True and DALI self-heals only on real diff."""
    _entry, handler = _make_gateway(hass, model="F461")

    # Pre-lock 25#4#02 in manager before entity construction / registration
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*25#4#02##"))

    # Also verify __init__ preserves _actuator_locked if already set on subclass/instance
    with patch.object(MyHOMELight, "_actuator_locked", True):
        pre_locked = MyHOMELight(
            hass=hass,
            name="Pre",
            entity_name=None,
            icon=None,
            icon_on=None,
            device_id="91",
            who="1",
            where="91",
            interface=None,
            dimmable=False,
            manufacturer="BTicino",
            model="Relay",
            gateway=handler,
        )
        assert pre_locked.extra_state_attributes["actuator_locked"] is True

    # Fresh restart simulation: manager is empty at boot, entity restores actuator_locked=True
    handler._actuator_locks.clear()
    dali = MyHOMELight(
        hass=hass,
        name="DALI 25",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="25#4#02",
        who="1",
        where="25",
        interface="02",
        dimmable=True,
        manufacturer="BTicino",
        model="F429",
        gateway=handler,
        color_temp=True,
        rgb=True,
    )
    _attach_live_entity(hass, dali, "light.dali_25")
    await dali.async_restore_last_state(
        State(
            "light.dali_25",
            "on",
            {
                "supported_color_modes": ["hs", "color_temp"],
                "actuator_locked": True,
            },
        )
    )
    assert dali.actuator_locked is True
    assert handler._actuator_locks.is_locked("25", "02") is True
    assert dali._attr_brightness_pct is None
    assert dali.color_temp is None
    assert dali.hs_color is None

    # Initial discovery polls seed None -> X WITHOUT clearing restored actuator_locked=True!
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*1*150*0##"))
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*300##"))
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*12*180*100*50##"))
    assert dali.actuator_locked is True
    assert dali._attr_brightness_pct == 50
    assert dali.color_temp == 300
    assert dali.hs_color == (180.0, 100.0)

    # Repeating unchanged status/dimension polls or sentinels keeps actuator_locked=True!
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*1*150*0##"))
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*300##"))
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*1##"))
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*12*180*100*50##"))
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*12*511*127*255##"))
    dali.handle_event(OWNEvent.parse("*1*30*25#4#02##"))
    dali.handle_event(OWNEvent.parse("*1*19*25#4#02##"))
    dali.handle_event(OWNEvent.parse("*1*99*25#4#02##"))
    # Restore ON at 50% after WHAT 19 test while re-locking
    apply_actuator_lock_state(dali, False)
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*1*150*0##"))
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*25#4#02##"))
    assert dali.actuator_locked is True

    # Interface isolation: local 25 or other interface 25#4#01 never clears lock on 25#4#02
    dali.handle_event(OWNEvent.parse("*1*0*25##"))
    dali._attr_is_on = True
    dali.handle_event(OWNEvent.parse("*1*0*25#4#01##"))
    dali._attr_is_on = True
    dali.handle_event(OWNEvent.parse("*1*0*0##"))
    dali.handle_event(OWNEvent.parse("*1*0*2##"))
    dali.handle_event(OWNEvent.parse("*1*0*#1##"))
    assert dali.actuator_locked is True

    # Locked DALI writes do not mutate state before echo, and _pending_cmd_brightness_pct expires cleanly
    clock = [1000.0]
    monkeypatch.setattr(light_mod.time, "monotonic", lambda: clock[0])
    handler.send.reset_mock()
    await dali.async_turn_on(**{ATTR_COLOR_TEMP: 250})
    await dali.async_turn_on(**{ATTR_HS_COLOR: (240.0, 80.0), ATTR_BRIGHTNESS: 204})
    assert dali.color_temp == 300
    assert dali.hs_color == (180.0, 100.0)
    assert dali._attr_brightness_pct == 50

    # Within 1.5s, RGB write uses pending 80%; after 1.5s expiry, falls back to confirmed 50%!
    await dali.async_turn_on(**{ATTR_RGB_COLOR: (255, 0, 0)})
    assert str(handler.send.await_args_list[-1].args[0]) == "*#1*25#4#02*#12*0*100*80##"
    clock[0] += 2.0
    await dali.async_turn_on(**{ATTR_RGB_COLOR: (255, 0, 0)})
    assert str(handler.send.await_args_list[-1].args[0]) == "*#1*25#4#02*#12*0*100*50##"

    # Failed async_turn_off restores _pending_cmd_brightness_pct when enqueue raises
    await dali.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 77})
    assert dali._pending_cmd_brightness_pct is not None
    handler.send = AsyncMock(side_effect=RuntimeError("send failed"))
    with pytest.raises(RuntimeError):
        await dali.async_turn_off()
    assert dali._pending_cmd_brightness_pct is not None
    handler.send = AsyncMock()

    # Genuine P2P color_temp change (300 -> 250) self-heals actuator_locked=False!
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*250##"))
    assert dali.color_temp == 250
    assert dali.actuator_locked is False
    assert handler._actuator_locks.is_locked("25", "02") is False

    # Re-lock and verify genuine P2P hs_color change ((180, 100) -> (240, 80)) self-heals!
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*25#4#02##"))
    assert dali.actuator_locked is True
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*12*240*80*50##"))
    assert dali.hs_color == (240.0, 80.0)
    assert dali.actuator_locked is False


# ---------------------------------------------------------------------------
# 4. SoftwareFadeEngine Locked Single-Frame Bypass, Mid-Fade Lock & Fine Preset Guard
# ---------------------------------------------------------------------------


async def test_software_fade_locked_bypass_mid_fade_lock_and_fine_preset_bucket(
    hass: HomeAssistant,
) -> None:
    """Verify single-frame bypass when locked, mid-fade lock cancel, unlock poll, and fine preset guard."""
    entry, handler = _make_gateway(
        hass,
        model="MH200N",
        options={CONF_TRANSITION_MODE: TRANSITION_MODE_SOFTWARE},
    )
    light = MyHOMELight(
        hass=hass,
        name="Fine Dimmer 42",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="42",
        who="1",
        where="42",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, light, "light.fine_42")

    # 1. Unlock when _bus_state_complete is False triggers async_update()
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*42##"))
    assert light.actuator_locked is True
    assert light._bus_state_complete is False
    handler.send_status_request.reset_mock()
    handler._actuator_locks.observe(OWNMessage.parse("*14*1*42##"))
    await hass.async_block_till_done()
    assert light.actuator_locked is False
    handler.send_status_request.assert_called_once()

    # Also cover handle_actuator_lock(False) when hass is None (no crash)
    detached = MyHOMELight(
        hass=None,
        name="Detached",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="43",
        who="1",
        where="43",
        interface=None,
        dimmable=False,
        manufacturer="BTicino",
        model="Relay",
        gateway=handler,
    )
    detached.handle_actuator_lock(True)
    detached.handle_actuator_lock(False)
    assert detached.actuator_locked is False

    # 2. Seed fine dimmer at exact 22% (*#1*42*1*122*5##) and lock it
    light.handle_event(OWNEvent.parse("*#1*42*1*122*5##"))
    assert light._exact_level_seen is True
    assert light._attr_brightness_pct == 22
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*42##"))
    assert light.actuator_locked is True

    # Coarse preset *1*4*42## (20% bucket, |20 - 22| <= 15) holds 22% (0 bounce!) and
    # subsequent exact *#1*42*1*122*5## reply keeps 22% and preserves actuator_locked=True!
    light.handle_event(OWNEvent.parse("*1*4*42##"))
    assert light._attr_brightness_pct == 22
    assert light.actuator_locked is True
    light.handle_event(OWNEvent.parse("*#1*42*1*122*5##"))
    assert light._attr_brightness_pct == 22
    assert light.actuator_locked is True

    # Software-stepped commands while known locked send 1 single frame (0 multi-step spam, 0 state mutation)
    handler.send.reset_mock()
    await light.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80, ATTR_TRANSITION: 3.0})
    await light.async_turn_on(**{ATTR_TRANSITION: 3.0})
    await light.async_turn_off(**{ATTR_TRANSITION: 3.0})
    assert light._fade_task is None
    assert [str(c.args[0]) for c in handler.send.await_args_list] == [
        "*#1*42*#1*180*0##",
        "*#1*42*#1*122*0##",
        "*1*0*42##",
    ]
    assert light.is_on is True
    assert light._attr_brightness_pct == 22

    # Different coarse preset bucket (*1*8*42## -> 60% != preset 4) self-heals actuator_locked=False!
    light.handle_event(OWNEvent.parse("*1*8*42##"))
    assert light.actuator_locked is False
    assert light._attr_brightness_pct == 60

    # Re-lock at 60% and verify exact Dimension 1 brightness change (60% -> 45%) also self-heals!
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*42##"))
    assert light.actuator_locked is True
    # Routed frame *#1*42#4#01*1*145*5## on local light 42 does NOT self-heal
    light.handle_event(OWNEvent.parse("*#1*42#4#01*1*145*5##"))
    light._attr_brightness_pct = 60
    assert light.actuator_locked is True
    assert light._is_own_point_event(OWNEvent.parse("*1*1*0##")) is False
    # Own P2P Dimension 1 change *#1*42*1*145*5## self-heals!
    light.handle_event(OWNEvent.parse("*#1*42*1*145*5##"))
    assert light.actuator_locked is False
    assert light._attr_brightness_pct == 45

    # 3. Mid-fade WHO=14 lock cancels active software fade immediately
    light._fade_engine.first_echo_timeout = 5.0
    await light.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 90, ATTR_TRANSITION: 2.0})
    assert light._fade_engine.is_fading is True
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*42##"))
    assert light._fade_engine.is_fading is False
    assert light.actuator_locked is True
    await hass.async_block_till_done()

    # 4. Cold-boot (actuator_locked=None) concurrent frozen Dim 1 poll during step-1 echo wait
    # cancels fade via cancel_delta without drifting!
    handler._actuator_locks.clear()
    light._actuator_locked = None
    light._attr_brightness_pct = 20
    light._attr_is_on = True
    await light.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80, ATTR_TRANSITION: 1.0})
    await asyncio.sleep(0)
    assert light._fade_engine.is_fading is True
    assert light._fade_engine.pending_first_step_pct is not None
    # Frozen dimmer still at 20% while step 1 asked for >= 30%
    light.handle_event(OWNEvent.parse("*#1*42*1*120*5##"))
    await hass.async_block_till_done()
    assert light._fade_engine.is_fading is False
    assert light._attr_brightness_pct == 20

    # 5. Native transition-only switch_on(speed) is also non-optimistic until echo
    hass.config_entries.async_update_entry(
        entry, options={CONF_TRANSITION_MODE: TRANSITION_MODE_NATIVE}
    )
    light._attr_is_on = False
    handler.send.reset_mock()
    await light.async_turn_on(**{ATTR_TRANSITION: 4.0})
    assert [str(c.args[0]) for c in handler.send.await_args_list] == ["*1*1#4*42##"]
    assert light.is_on is False
    light.handle_event(OWNEvent.parse("*1*1*42##"))
    assert light.is_on is True


# ---------------------------------------------------------------------------
# 5. MyHOMESwitch WHO=14 Lock, WHAT 30/31 Ignore, Interface Isolation & Self-Heal
# ---------------------------------------------------------------------------


async def test_who14_switch_lock_what30_ignore_and_self_healing(
    hass: HomeAssistant,
) -> None:
    """Verify MyHOMESwitch non-optimistic timed writes, WHAT 30/31 ignore, and state-diff self-heal."""
    _entry, handler = _make_gateway(hass, model="F461")

    # Pre-locked __init__ attribute preservation check on MyHOMESwitch
    with patch.object(MyHOMESwitch, "_actuator_locked", True):
        pre_sw = MyHOMESwitch(
            hass=hass,
            name="Pre Switch",
            entity_name=None,
            icon=None,
            icon_on=None,
            device_id="92",
            who="1",
            where="92",
            interface=None,
            device_class="switch",
            manufacturer="BTicino",
            model="F411/4",
            gateway=handler,
        )
        assert pre_sw.extra_state_attributes["actuator_locked"] is True

    sw = MyHOMESwitch(
        hass=hass,
        name="Relay 07",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="07",
        who="1",
        where="07",
        interface=None,
        device_class="switch",
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
    )
    sw_events = _attach_live_entity(hass, sw, "switch.relay_07")

    # WHAT 30 / 31 dim steps are ignored even when unlocked (never flip switch ON!)
    sw.handle_event(OWNEvent.parse("*1*0*07##"))
    assert sw.is_on is False
    sw.handle_event(OWNEvent.parse("*1*30*07##"))
    sw.handle_event(OWNEvent.parse("*1*31*07##"))
    assert sw.is_on is False

    # Lock switch 07 while OFF (*14*0*07##)
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*07##"))
    await hass.async_block_till_done()
    assert sw.actuator_locked is True
    assert hass.states.get("switch.relay_07").attributes["actuator_locked"] is True

    sw_events.clear()
    handler.send.reset_mock()

    # Plain & timed turn-on send bus commands without mutating state
    await sw.async_turn_on()
    await sw.async_turn_on_timed(duration=60)
    await hass.async_block_till_done()
    assert [str(c.args[0]) for c in handler.send.await_args_list] == [
        "*1*1*07##",
        "*1*11*07##",
    ]
    assert sw.is_on is False
    assert sw_events == []

    # Unchanged status poll (*1*0*07##), broadcasts, interface mismatch, translations keep lock True
    sw.handle_event(OWNEvent.parse("*1*0*07##"))
    sw.handle_event(OWNEvent.parse("*1*1000#1*07##"))
    sw.handle_event(OWNEvent.parse("*1*1*0##"))
    sw.handle_event(OWNEvent.parse("*1*1*00##"))
    sw.handle_event(OWNEvent.parse("*1*1*#1##"))
    sw.handle_event(OWNEvent.parse("*1*1*07#4#01##"))
    sw._attr_is_on = False
    assert sw.actuator_locked is True

    # Offline-unlocked physical actuation (*1*1*07##, False -> True) self-heals actuator_locked=False!
    sw.handle_event(OWNEvent.parse("*1*1*07##"))
    await hass.async_block_till_done()
    assert sw.is_on is True
    assert sw.actuator_locked is False
    assert hass.states.get("switch.relay_07").attributes["actuator_locked"] is False

    # Routed switch & light _is_own_point_event edge cases (single-digit interface, non-digit interface, empty where)
    routed_sw = MyHOMESwitch(
        hass=hass,
        name="Routed 07",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="07#4#1",
        who="1",
        where="07",
        interface="1",
        device_class="switch",
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
    )
    assert routed_sw._is_own_point_event(OWNEvent.parse("*1*1*07#4#01##")) is True
    assert routed_sw._is_own_point_event(OWNEvent.parse("*1*1*07#4#02##")) is False
    assert routed_sw._is_own_point_event(OWNEvent.parse("*1*1*07##")) is False
    assert routed_sw._is_own_point_event(OWNEvent.parse("*1*1*0##")) is False
    assert routed_sw._is_own_point_event(SimpleNamespace(who=13, where=None)) is False

    alpha_if_sw = MyHOMESwitch(
        hass=hass,
        name="Alpha Sw",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="07#4#a",
        who="1",
        where="07",
        interface="a",
        device_class="switch",
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
    )
    assert (
        alpha_if_sw._is_own_point_event(
            SimpleNamespace(who=1, where="07", where_param=["4", "a"])
        )
        is True
    )
    assert (
        alpha_if_sw._is_own_point_event(
            SimpleNamespace(who=1, where="07", where_param=["4", "b"])
        )
        is False
    )

    alpha_if_light = MyHOMELight(
        hass=hass,
        name="Alpha Light",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="07#4#a",
        who="1",
        where="07",
        interface="a",
        dimmable=False,
        manufacturer="BTicino",
        model="Relay",
        gateway=handler,
    )
    assert alpha_if_light._is_own_point_event(OWNEvent.parse("*1*1*07#4#01##")) is False
    assert (
        alpha_if_light._is_own_point_event(
            SimpleNamespace(who=1, where="07", where_param=["4", "a"])
        )
        is True
    )
    assert alpha_if_light._is_own_point_event(SimpleNamespace(who=13, where=None)) is False

    probe_light = MyHOMELight(
        hass=hass,
        name="Probe Light",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="93",
        who="1",
        where="93",
        interface=None,
        dimmable=False,
        manufacturer="BTicino",
        model="Relay",
        gateway=handler,
        probe_dimmer_on_add=True,
    )
    probe_light.hass = hass
    probe_light.entity_id = "light.probe_93"
    await probe_light.async_added_to_hass()
    for remove_cb in list(probe_light._on_remove or ()):
        remove_cb()


async def test_locked_fine_and_restored_dimmer_coarse_preset_quantization_no_bounce(
    hass: HomeAssistant,
) -> None:
    """Verify all 4 coarse-preset quantization & RestoreEntity lock-preservation cases (#976)."""
    _entry, handler = _make_gateway(hass, model="F461")

    # --- Case (a): 22% -> *1*4*42## -> *#1*42*1*122*5## (stays 22%, 0 bounce, actuator_locked=True) ---
    light_42 = MyHOMELight(
        hass=hass,
        name="Dimmer 42",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="42",
        who="1",
        where="42",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    ev_42 = _attach_live_entity(hass, light_42, "light.dimmer_42")
    light_42.handle_event(OWNEvent.parse("*#1*42*1*122*5##"))
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*42##"))
    await hass.async_block_till_done()
    assert light_42.actuator_locked is True
    assert light_42._attr_brightness_pct == 22

    ev_42.clear()
    handler.send_status_request.reset_mock()
    light_42._brightness_refresh_after = 0.0
    light_42.handle_event(OWNEvent.parse("*1*4*42##"))
    await hass.async_block_till_done()
    assert light_42._attr_brightness_pct == 22
    assert light_42.actuator_locked is True
    assert ev_42 == []
    assert [str(c.args[0]) for c in handler.send_status_request.await_args_list] == [
        "*#1*42*1##"
    ]

    light_42.handle_event(OWNEvent.parse("*#1*42*1*122*5##"))
    await hass.async_block_till_done()
    assert light_42._attr_brightness_pct == 22
    assert light_42.actuator_locked is True
    assert ev_42 == []

    # --- Case (b): 22% -> *1*4*42## -> *#1*42*1*120*5## (offline unlock to 20% self-heals!) ---
    light_42._brightness_refresh_after = 0.0
    light_42.handle_event(OWNEvent.parse("*1*4*42##"))
    assert light_42._attr_brightness_pct == 22
    assert light_42.actuator_locked is True
    light_42.handle_event(OWNEvent.parse("*#1*42*1*120*5##"))
    await hass.async_block_till_done()
    assert light_42._attr_brightness_pct == 20
    assert light_42.actuator_locked is False

    # --- Case (c): F461/F418 boundary 44% -> *1*7*44## (50% preset) -> *#1*44*1*144*5## ---
    light_44 = MyHOMELight(
        hass=hass,
        name="Dimmer 44",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="44",
        who="1",
        where="44",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    ev_44 = _attach_live_entity(hass, light_44, "light.dimmer_44")
    light_44.handle_event(OWNEvent.parse("*#1*44*1*144*5##"))
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*44##"))
    await hass.async_block_till_done()
    ev_44.clear()

    light_44._brightness_refresh_after = 0.0
    light_44.handle_event(OWNEvent.parse("*1*7*44##"))
    await hass.async_block_till_done()
    assert light_44._attr_brightness_pct == 44
    assert light_44.actuator_locked is True
    assert ev_44 == []

    light_44.handle_event(OWNEvent.parse("*#1*44*1*144*5##"))
    await hass.async_block_till_done()
    assert light_44._attr_brightness_pct == 44
    assert light_44.actuator_locked is True
    assert ev_44 == []

    # --- Case (d): RestoreEntity ("brightness": 204 = 80%, "actuator_locked": True) + startup *1*9*55## ---
    handler._actuator_locks.clear()
    restored_55 = MyHOMELight(
        hass=hass,
        name="Restored Dimmer 55",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="55",
        who="1",
        where="55",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    ev_55 = _attach_live_entity(hass, restored_55, "light.restored_55")
    await restored_55.async_restore_last_state(
        State(
            "light.restored_55",
            "on",
            {
                "supported_color_modes": ["brightness"],
                "brightness": 204,
                "actuator_locked": True,
            },
        )
    )
    restored_55.async_write_ha_state()
    await hass.async_block_till_done()
    assert restored_55.actuator_locked is True
    assert restored_55._is_on_restored is True
    assert restored_55._exact_level_seen is False
    assert restored_55._attr_brightness_pct == 80

    ev_55.clear()
    handler.send_status_request.reset_mock()
    restored_55._brightness_refresh_after = 0.0
    restored_55.handle_event(OWNEvent.parse("*1*9*55##"))
    await hass.async_block_till_done()
    assert restored_55._attr_brightness_pct == 80
    assert restored_55.actuator_locked is True
    assert ev_55 == []
    assert [str(c.args[0]) for c in handler.send_status_request.await_args_list] == [
        "*#1*55*1##"
    ]

    # Item 7: Repeated coarse preset *1*9*55## BEFORE Dim 1 answers still holds restored 80%!
    restored_55._brightness_refresh_after = 0.0
    restored_55.handle_event(OWNEvent.parse("*1*9*55##"))
    await hass.async_block_till_done()
    assert restored_55._attr_brightness_pct == 80
    assert restored_55.actuator_locked is True
    assert ev_55 == []

    restored_55.handle_event(OWNEvent.parse("*#1*55*1*180*5##"))
    await hass.async_block_till_done()
    assert restored_55._attr_brightness_pct == 80
    assert restored_55.actuator_locked is True
    assert restored_55._exact_level_seen is True
    assert restored_55._brightness_restored is False
    assert ev_55 == []


async def test_dali_dim14_turn_on_passive_poll_plain_on_lock_guard_and_step1_cold_boot(
    hass: HomeAssistant,
) -> None:
    """Audit #977 items 1, 4a, 4b, 11: DALI Dim 14 OFF->ON, passive poll, plain ON lock, fade step 1."""
    _entry, handler = _make_gateway(
        hass,
        model="F461",
        options={CONF_TRANSITION_MODE: TRANSITION_MODE_SOFTWARE},
    )
    dali = MyHOMELight(
        hass=hass,
        name="DALI DT8",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="25#4#02",
        who="1",
        where="25",
        interface="02",
        dimmable=True,
        manufacturer="BTicino",
        model="F429",
        gateway=handler,
        color_temp=True,
        rgb=True,
    )
    _attach_live_entity(hass, dali, "light.dali_dt8")

    # 1. Item 1: Passive Dim 14 status report while OFF (and while locked OFF) keeps is_on=False!
    dali.handle_event(OWNEvent.parse("*1*0*25#4#02##"))
    dali._last_brightness_pct = 65
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*25#4#02##"))
    assert dali.is_on is False
    assert dali.actuator_locked is True
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*419##"))
    assert dali.is_on is False
    assert dali.color_temp == 419
    assert dali.actuator_locked is True

    # Item 11: Plain async_turn_on() while known locked sends *1*1*W## and skips async_update()!
    handler.send.reset_mock()
    handler.send_status_request.reset_mock()
    await dali.async_turn_on()
    assert [str(c.args[0]) for c in handler.send.await_args_list] == ["*1*1*25#4#02##"]
    handler.send_status_request.assert_not_called()

    # Unlock DALI and call turn_on(color_temp=169) from OFF: issue_288_f461_dali_dt8 echoes ONLY Dim 14!
    handler._actuator_locks.observe(OWNMessage.parse("*14*1*25#4#02##"))
    dali._attr_brightness_pct = 0
    await dali.async_turn_on(**{ATTR_COLOR_TEMP: 169})
    assert dali.is_on is False  # non-optimistic before echo
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*169##"))
    assert dali.is_on is True
    assert dali.color_temp == 169
    assert dali._attr_brightness_pct == 65

    # Cold-boot unknown (is_on=None) turn_on(color_temp=220) + enqueue rollback coverage
    dali._attr_is_on = None
    handler.send = AsyncMock(side_effect=RuntimeError("tx err"))
    with pytest.raises(RuntimeError):
        await dali.async_turn_on(**{ATTR_COLOR_TEMP: 220})
    assert dali._pending_cmd_color_temp is None
    handler.send = AsyncMock()

    await dali.async_turn_on(**{ATTR_COLOR_TEMP: 220})
    assert dali._pending_cmd_color_temp is not None
    handler.send = AsyncMock(side_effect=RuntimeError("off err"))
    with pytest.raises(RuntimeError):
        await dali.async_turn_off()
    assert dali._pending_cmd_color_temp is not None
    handler.send = AsyncMock()
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*220##"))
    assert dali.is_on is True

    # 2. Item 4b: Cold-boot locked dimmer at 20% with gentle fade (step 1 = 22%, |22 - 20| <= 5):
    # unchanged *1*1*55##, same-bucket *1*4*55##, and unchanged *#1*55*1*120*5## MUST NOT confirm step 1!
    dim_55 = MyHOMELight(
        hass=hass,
        name="Dimmer 55",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="55",
        who="1",
        where="55",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim_55, "light.dim_55_step1")
    assert dim_55._fade_engine.first_echo_timeout >= 2.5  # Item 4a: > 1.5s LightEchoWatchdog!
    dim_55._fade_engine.first_echo_timeout = 0.05
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*120*5##"))
    assert dim_55.actuator_locked is None
    assert dim_55._attr_brightness_pct == 20

    handler.send_fade_step.reset_mock()
    await dim_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 24, ATTR_TRANSITION: 0.3})
    fade_task = dim_55._fade_task
    assert fade_task is not None
    await asyncio.sleep(0)
    dim_55.handle_event(OWNEvent.parse("*1*1*55##"))  # already ON -> ignored for step-1 confirm
    dim_55.handle_event(OWNEvent.parse("*1*4*55##"))  # 20% bucket -> ignored for step-1 confirm
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*120*5##"))  # unchanged 20% == fade_start -> cancels!
    await fade_task
    assert len(handler.send_fade_step.await_args_list) == 1
    assert dim_55._attr_brightness_pct == 20

    # Genuine coarse preset jump (*1*8*55## = 60%) or OFF->ON *1*1*55## DOES confirm step 1!
    dim_55._fade_engine.first_echo_timeout = 0.5
    await dim_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 60, ATTR_TRANSITION: 0.2})
    ft2 = dim_55._fade_task
    assert ft2 is not None
    await asyncio.sleep(0)
    dim_55.handle_event(OWNEvent.parse("*1*8*55##"))
    await ft2
    assert dim_55._attr_brightness_pct == 60

    dim_55.handle_event(OWNEvent.parse("*1*0*55##"))
    assert dim_55.is_on is False
    await dim_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 50, ATTR_TRANSITION: 0.2})
    ft3 = dim_55._fade_task
    assert ft3 is not None
    await asyncio.sleep(0)
    dim_55.handle_event(OWNEvent.parse("*1*1*55##"))
    await ft3
    assert dim_55.is_on is True

    # Coarse-only dimmer (_coarse_speed_seen=True): same bucket *1*4*55## (20%) is ignored,
    # while next bucket *1*5*55## (30% != 20%) confirms step 1!
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*120*240##"))
    assert dim_55._coarse_speed_seen is True
    assert dim_55._attr_brightness_pct == 20
    await dim_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 40, ATTR_TRANSITION: 0.2})
    ft4 = dim_55._fade_task
    assert ft4 is not None
    await asyncio.sleep(0)
    dim_55.handle_event(OWNEvent.parse("*1*4*55##"))  # frozen 20% bucket -> not confirmed yet
    dim_55.handle_event(OWNEvent.parse("*1*5*55##"))  # moved to 30% bucket -> confirms!
    await ft4
    assert dim_55._attr_brightness_pct == 40

    # Pre-09W29 F418 coarse ladder 24% (speed=240) cold-boot locked: backward quantized *1*4*55## (20% < 24%)
    # MUST NOT confirm an upward fade 24% -> 80%!
    dim_55._fade_engine.first_echo_timeout = 0.05
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*124*240##"))
    assert dim_55._attr_brightness_pct == 24
    await dim_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80, ATTR_TRANSITION: 0.3})
    ft5 = dim_55._fade_task
    assert ft5 is not None
    await asyncio.sleep(0)
    dim_55.handle_event(OWNEvent.parse("*1*4*55##"))  # 20% < 24% -> rejected!
    await ft5
    assert dim_55._attr_brightness_pct == 24

    # Fine dimmer at 44% fading UP 44% -> 80%: quantized *1*7*55## (50%, +6 pp <= 15) refreshes Dim 1 without confirming!
    dim_55._coarse_speed_seen = False
    dim_55._brightness_refresh_after = 0.0
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*144*5##"))
    assert dim_55._exact_level_seen is True and dim_55._attr_brightness_pct == 44
    handler.send_status_request.reset_mock()
    await dim_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80, ATTR_TRANSITION: 0.3})
    ft6 = dim_55._fade_task
    assert ft6 is not None
    await asyncio.sleep(0)
    dim_55.handle_event(OWNEvent.parse("*1*7*55##"))  # +6 pp <= 15 -> polls Dim 1, does not confirm
    await ft6
    assert dim_55._attr_brightness_pct == 44
    assert any(str(c.args[0]) == "*#1*55*1##" for c in handler.send_status_request.await_args_list)

    # Downward fade 80% -> 74% (step 1 = 79%): frozen/upward Dim 1 (80%, 82%) is rejected while downward Dim 1 (75%) confirms!
    dim_55._fade_engine.first_echo_timeout = 0.5
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*180*5##"))
    assert dim_55._attr_brightness_pct == 80
    await dim_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 74, ATTR_TRANSITION: 0.3})
    ft7 = dim_55._fade_task
    assert ft7 is not None
    await asyncio.sleep(0)
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*180*5##"))  # unchanged 80% -> ignored
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*182*5##"))  # wrong direction 82% > 80% -> ignored
    dim_55.handle_event(OWNEvent.parse("*#1*55*1*175*5##"))  # progressed down 75% < 80% -> confirms!
    await ft7
    assert dim_55._attr_brightness_pct == 74

    # DALI Dim 14 written-future anchoring: socket NACK rollback, stale callback ignore, write_ts deadline,
    # and queued Dim 14 surviving an earlier pre-write *1*0*W## echo!
    loop = asyncio.get_running_loop()
    dali.handle_event(OWNEvent.parse("*1*0*25#4#02##"))
    assert dali.is_on is False

    fut_stale: asyncio.Future[float] = loop.create_future()
    fut_nack: asyncio.Future[float] = loop.create_future()
    handler.send = AsyncMock(side_effect=[fut_stale, fut_nack])
    await dali.async_turn_on(**{ATTR_COLOR_TEMP: 240})
    await dali.async_turn_on(**{ATTR_COLOR_TEMP: 250})
    fut_stale.set_exception(RuntimeError("stale nack"))  # superseded token -> ignored
    await asyncio.sleep(0)
    assert dali._pending_cmd_color_temp is not None
    fut_nack.set_exception(RuntimeError("active nack"))  # active token -> clears _pending_cmd_color_temp!
    await asyncio.sleep(0)
    assert dali._pending_cmd_color_temp is None
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*250##"))
    assert dali.is_on is False

    fut_off: asyncio.Future[float] = loop.create_future()
    fut_ct: asyncio.Future[float] = loop.create_future()
    dali.handle_event(OWNEvent.parse("*1*1*25#4#02##"))
    assert dali.is_on is True
    handler.send = AsyncMock(side_effect=[fut_off, fut_ct])
    await dali.async_turn_off()
    await dali.async_turn_on(**{ATTR_COLOR_TEMP: 260})
    fut_off.set_result(loop.time())
    await asyncio.sleep(0)
    dali.handle_event(OWNEvent.parse("*1*0*25#4#02##"))  # pre-write *1*0* does NOT wipe queued Dim 14!
    assert dali.is_on is False and dali._pending_cmd_color_temp is not None
    fut_ct.set_result(loop.time() + 10.0)  # anchors deadline on socket write_ts
    await asyncio.sleep(0)
    assert dali._pending_cmd_color_temp[1] > loop.time() + 10.0
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*260##"))
    assert dali.is_on is True and dali.color_temp == 260
    handler.send = AsyncMock()


async def test_issue_976_archived_mh200n_trace_replay_on_ownd_202(
    hass: HomeAssistant,
) -> None:
    """Replay tests/fixtures/traces/issue_976/myhome_trace_MH200N_all_2026-11-20T12-17-07.json on OWNd 2.0.2."""
    trace_path = (
        Path(__file__).parent
        / "fixtures"
        / "traces"
        / "issue_976"
        / "myhome_trace_MH200N_all_2026-11-20T12-17-07.json"
    )
    payload = json.loads(trace_path.read_text(encoding="utf-8"))
    assert len(payload["frames"]) == 49

    _entry, handler = _make_gateway(hass, model="MH200N")
    dimmer_55 = MyHOMELight(
        hass=hass,
        name="Dimmer 55",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="55",
        who="1",
        where="55",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    ev_55 = _attach_live_entity(hass, dimmer_55, "light.mh200n_dimmer_55")
    _entry.runtime_data.entities.setdefault("light", {})["55"] = dimmer_55

    locked_phase_changes = 0
    for idx, entry_frame in enumerate(payload["frames"]):
        raw = entry_frame["raw"]
        direction = entry_frame["direction"]
        if direction == "tx":
            parsed_cmd = OWNCommand.parse(raw)
            if getattr(parsed_cmd, "who", None) == 14:
                handler._actuator_locks.observe(parsed_cmd)
            elif getattr(parsed_cmd, "who", None) == 1 and getattr(parsed_cmd, "where", None) == "55":
                if 26 <= idx <= 34:
                    ev_55.clear()
                    dim_val = getattr(parsed_cmd, "brightness", None)
                    if isinstance(dim_val, int):
                        await dimmer_55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: dim_val})
                    elif getattr(parsed_cmd, "what", None) == 0:
                        await dimmer_55.async_turn_off()
                    await hass.async_block_till_done()
                    locked_phase_changes += len(ev_55)
        else:
            parsed_rx = OWNMessage.parse(raw)
            await handler._process_message(parsed_rx)
            if getattr(parsed_rx, "who", None) == 1 and getattr(parsed_rx, "where", None) == "55":
                dimmer_55.handle_event(parsed_rx)
            await hass.async_block_till_done()

    assert locked_phase_changes == 0
    assert dimmer_55.actuator_locked is False
    assert dimmer_55.is_on is False
    assert dimmer_55._attr_brightness_pct == 0


async def test_dali_combined_ct_brightness_f422_nack_poll_guard_and_coarse_quantized_fade(
    hass: HomeAssistant,
) -> None:
    """Verify combined Dim 14+Dim 1 zero spike & F422 NACK rollback, cold-boot CT poll guard, and coarse-start fade."""
    _entry, handler = _make_gateway(hass, model="F461")
    dali = MyHOMELight(
        hass=hass,
        name="DALI 25",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="25#4#02",
        who="1",
        where="25",
        interface="02",
        dimmable=True,
        manufacturer="BTicino",
        model="DALI",
        gateway=handler,
    )
    _attach_live_entity(hass, dali, "light.dali_25_boost")
    dali._promote_color_mode(ColorMode.COLOR_TEMP)
    dali._attr_is_on = False
    dali._attr_brightness_pct = 0
    dali._last_brightness_pct = 100

    # 1. Combined turn_on(color_temp_kelvin=5000, brightness_pct=30):
    #    - Pre-write *1*0*W## preserves queued Dim 14 and Dim 1 tokens
    #    - No intermediate 100% brightness spike when Dim 14 echoes ahead of Dim 1
    #    - F422 FIFO NACK on Dim 1 clears _pending_cmd_brightness_pct and restores _last_brightness_pct
    f_ct = hass.loop.create_future()
    f_br = hass.loop.create_future()
    seq = iter([f_ct, f_br])
    handler.send = AsyncMock(side_effect=lambda _cmd: next(seq))
    await dali.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 5000, ATTR_BRIGHTNESS_PCT: 30})
    dali.handle_event(OWNEvent.parse("*1*0*25#4#02##"))
    assert dali._pending_cmd_color_temp is not None
    assert dali._pending_cmd_brightness_pct is not None
    f_ct.set_result(time.monotonic())
    await asyncio.sleep(0)
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*200##"))
    assert dali.is_on is True
    assert dali._attr_brightness_pct == 0  # zero 100% spike while Dim 1 is still in flight
    f_br.cancel()
    await asyncio.sleep(0)
    assert dali._pending_cmd_brightness_pct is None
    assert dali._attr_brightness_pct == 100

    # Combined send-error rollback restores previous _pending_cmd_brightness_pct
    handler.send = AsyncMock(side_effect=RuntimeError("socket down"))
    with pytest.raises(RuntimeError):
        await dali.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 3500, ATTR_BRIGHTNESS: 128})
    assert dali._pending_cmd_color_temp is None
    assert dali._pending_cmd_brightness_pct is None

    # 2. Cold-boot locked-OFF DALI (ct=250): passive status-request Dim 14 reply does NOT flip light ON
    dali._attr_is_on = False
    dali._attr_color_temp = 250
    done_fut = hass.loop.create_future()
    done_fut.set_result(time.monotonic())
    handler.send = AsyncMock(return_value=done_fut)
    await dali.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4050})
    poll_ct = OWNEvent.parse("*#1*25#4#02*14*250##")
    setattr(poll_ct, "_from_status_request", True)
    dali.handle_event(poll_ct)
    assert dali.is_on is False

    # 3. Cold-boot coarse-quantized fine dimmer (*1*4*55## = 20%, physically locked at 23%):
    #    frozen *#1*55*1*123*5## updates start level to 23% without running optimistic fade to 80%
    _e2, gw2 = _make_gateway(hass, model="F461")

    def _fresh_step_fut(_cmd: Any = None) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = hass.loop.create_future()
        fut.set_result(time.monotonic())
        return fut

    gw2.send_fade_step = AsyncMock(side_effect=_fresh_step_fut)
    dim55 = MyHOMELight(
        hass=hass,
        name="Dim 55",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="55",
        who="1",
        where="55",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=gw2,
    )
    _attach_live_entity(hass, dim55, "light.dim_55_coarse_quant")
    dim55.handle_event(OWNEvent.parse("*1*4*55##"))
    dim55._fade_engine.first_echo_timeout = 0.05
    await dim55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80, ATTR_TRANSITION: 2.5})
    assert dim55._fade_task is not None
    await asyncio.sleep(0)
    dim55.handle_event(OWNEvent.parse("*#1*55*1*123*5##"))
    await dim55._fade_task
    assert dim55._attr_brightness_pct == 23
    assert dim55._last_brightness_pct == 23
    assert gw2.send_fade_step.await_count == 1

    # 4. Unlocked dimmer after HA restart (not was_fine) with 1 pp DALI 8-bit arc rounding
    #    (speed=0, unsolicited) confirms step 1 and completes fade instead of false abort!
    dim_round = MyHOMELight(
        hass=hass,
        name="Dim 56",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="56",
        who="1",
        where="56",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="DALI",
        gateway=gw2,
    )
    _attach_live_entity(hass, dim_round, "light.dim_56_round")
    dim_round.handle_event(OWNEvent.parse("*1*4*56##"))  # 20% coarse, was_fine is False
    dim_round._fade_engine.first_echo_timeout = 0.05
    await dim_round.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 30, ATTR_TRANSITION: 0.3})
    assert dim_round._fade_task is not None
    await asyncio.sleep(0)
    p_step = dim_round._fade_engine.pending_first_step_pct
    assert isinstance(p_step, int) and p_step > 21
    # Unsolicited speed=0 echo 1 pp off pending_step confirms step 1!
    dim_round.handle_event(OWNEvent.parse(f"*#1*56*1*{100 + p_step - 1}*0##"))
    await dim_round._fade_task
    assert dim_round._attr_brightness_pct == 30

    # Locked dimmer above 60% (*1*9*57## = 75%, true physical level 88%, delta 13 in 11..15)
    # and exact pending_step collision on non-instant speed stay guarded!
    dim_hi = MyHOMELight(
        hass=hass,
        name="Dim 57",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="57",
        who="1",
        where="57",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=gw2,
    )
    _attach_live_entity(hass, dim_hi, "light.dim_57_hi")
    dim_hi.handle_event(OWNEvent.parse("*1*9*57##"))  # 75% coarse
    dim_hi._brightness_restored = True
    dim_hi._fade_engine.first_echo_timeout = 0.05
    await dim_hi.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 95, ATTR_TRANSITION: 0.2})
    assert dim_hi._fade_task is not None
    await asyncio.sleep(0)
    dim_hi.handle_event(OWNEvent.parse("*#1*57*1*188*2##"))
    await dim_hi._fade_task
    assert dim_hi._attr_brightness_pct == 88
    assert dim_hi._brightness_restored is False
    assert dim_hi._last_brightness_pct == 88

    # 5. Cold-boot DALI (prev_color_temp is None): passive poll Dim 14 reply neither flips is_on True
    #    nor wipes a queued _pending_cmd_color_temp before the real write echo arrives!
    dali_cold = MyHOMELight(
        hass=hass,
        name="DALI Cold",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="26#4#02",
        who="1",
        where="26",
        interface="02",
        dimmable=True,
        manufacturer="BTicino",
        model="DALI",
        gateway=handler,
    )
    _attach_live_entity(hass, dali_cold, "light.dali_26_cold")
    dali_cold._promote_color_mode(ColorMode.COLOR_TEMP)
    dali_cold._attr_is_on = False
    dali_cold._attr_color_temp = None
    f_cold = hass.loop.create_future()
    handler.send = AsyncMock(return_value=f_cold)
    await dali_cold.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
    poll_cold = OWNEvent.parse("*#1*26#4#02*14*250##")
    setattr(poll_cold, "_from_status_request", True)
    dali_cold.handle_event(poll_cold)
    assert dali_cold.is_on is False
    assert dali_cold._pending_cmd_color_temp is not None
    f_cold.set_result(time.monotonic())
    await asyncio.sleep(0)
    dali_cold.handle_event(OWNEvent.parse("*#1*26#4#02*14*250##"))
    assert dali_cold.is_on is True

    # 6. Send-failure rollback on turn_on_timed, HS, combined CT + Dim 1 raise, combined CT +
    #    maybe_instant_brightness raise/cancel, and combined CT + software_stepped step-1 abort!
    dali._promote_color_mode(ColorMode.HS)
    dali._promote_color_mode(ColorMode.COLOR_TEMP)
    dali._pending_cmd_brightness_pct = None
    handler.send = AsyncMock(side_effect=RuntimeError("timed send fail"))
    with pytest.raises(RuntimeError):
        await dali.async_turn_on_timed(duration=10, brightness_pct=45)
    assert dali._pending_cmd_brightness_pct is None
    with pytest.raises(RuntimeError):
        await dali.async_turn_on(**{ATTR_HS_COLOR: (120.0, 80.0), ATTR_BRIGHTNESS_PCT: 50})
    assert dali._pending_cmd_brightness_pct is None
    # v_int == 0 HS branch
    done_hs = hass.loop.create_future()
    done_hs.set_result(time.monotonic())
    handler.send = AsyncMock(return_value=done_hs)
    await dali.async_turn_on(**{ATTR_HS_COLOR: (120.0, 80.0), ATTR_BRIGHTNESS_PCT: 0})

    # Combined CT + native Dim 1 where Dim 14 succeeds & echoes ON while Dim 1 raises synchronously
    dali._attr_is_on = False
    dali._attr_brightness_pct = 0
    dali._last_brightness_pct = 65
    ct_calls = 0

    async def _ct_ok_then_dim1_fail(cmd: Any) -> Any:
        nonlocal ct_calls
        ct_calls += 1
        if ct_calls == 1:
            fut = hass.loop.create_future()
            fut.set_result(time.monotonic())
            dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*220##"))
            return fut
        raise RuntimeError("dim1 send failed")

    handler.send = _ct_ok_then_dim1_fail  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        await dali.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4500, ATTR_BRIGHTNESS_PCT: 40})
    assert dali._pending_cmd_brightness_pct is None
    assert dali.is_on is True
    assert dali._attr_brightness_pct == 65

    # Combined CT + software_stepped maybe_instant_brightness (start=0, target=1): raise & cancel fallback
    dali._attr_is_on = False
    dali._attr_brightness_pct = 0
    dali._last_brightness_pct = 70
    ct_calls = 0
    with pytest.raises(RuntimeError):
        await dali.async_turn_on(
            **{ATTR_COLOR_TEMP_KELVIN: 4500, ATTR_BRIGHTNESS_PCT: 1, ATTR_TRANSITION: 2.0}
        )
    assert dali._pending_cmd_brightness_pct is None
    assert dali._attr_brightness_pct == 70

    dali._attr_is_on = False
    dali._attr_brightness_pct = 0
    f_ct_inst = hass.loop.create_future()
    f_ct_inst.set_result(time.monotonic())
    f_br_inst = hass.loop.create_future()
    seq_inst = iter([f_ct_inst, f_br_inst])
    handler.send = AsyncMock(side_effect=lambda _c: next(seq_inst))
    await dali.async_turn_on(
        **{ATTR_COLOR_TEMP_KELVIN: 4500, ATTR_BRIGHTNESS_PCT: 1, ATTR_TRANSITION: 2.0}
    )
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*210##"))
    assert dali._attr_brightness_pct == 0
    f_br_inst.cancel()
    await asyncio.sleep(0)
    assert dali._attr_brightness_pct == 70

    # Combined CT + software_stepped start_fade(0 -> 30) aborting at step 1 restores _last_brightness_pct
    dali._attr_is_on = False
    dali._attr_brightness_pct = 0
    dali._last_brightness_pct = 72
    dali._fade_engine.first_echo_timeout = 0.03
    f_ct_fade = hass.loop.create_future()
    f_ct_fade.set_result(time.monotonic())
    f_step_fade = hass.loop.create_future()
    f_step_fade.set_result(time.monotonic())
    handler.send = AsyncMock(return_value=f_ct_fade)
    handler.send_fade_step = AsyncMock(return_value=f_step_fade)
    await dali.async_turn_on(
        **{ATTR_COLOR_TEMP_KELVIN: 4500, ATTR_BRIGHTNESS_PCT: 30, ATTR_TRANSITION: 2.0}
    )
    assert dali._fade_task is not None
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*205##"))
    assert dali.is_on is True
    assert dali._attr_brightness_pct == 0
    await dali._fade_task
    await asyncio.sleep(0)
    assert dali._attr_brightness_pct == 72

    # 7. SoftwareFadeEngine stale fade #1 unwinding after fade #2 armed step 1 never clobbers fade #2!
    slow_cancel_gate = asyncio.Event()
    step_calls = 0

    async def _slow_step1_send(_cmd: Any) -> Any:
        nonlocal step_calls
        step_calls += 1
        fut = hass.loop.create_future()
        fut.set_result(time.monotonic())
        if step_calls == 1:
            try:
                await slow_cancel_gate.wait()
            except asyncio.CancelledError:
                await slow_cancel_gate.wait()
                raise
        return fut

    gw2.send_fade_step = _slow_step1_send  # type: ignore[assignment]
    dim55.handle_event(OWNEvent.parse("*#1*55*1*120*0##"))
    dim55._fade_engine.first_echo_timeout = 0.5
    await dim55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 60, ATTR_TRANSITION: 0.4})
    fade1_task = dim55._fade_task
    assert fade1_task is not None
    await asyncio.sleep(0)
    # Start fade #2 while fade #1 ignores cancellation past cancel_fade_robustly's 0.15s shield timeout
    await dim55.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80, ATTR_TRANSITION: 0.2})
    fade2_task = dim55._fade_task
    assert fade2_task is not None and fade2_task is not fade1_task
    await asyncio.sleep(0)
    assert dim55._fade_engine._step1_echo_event is not None
    assert dim55._fade_engine.pending_first_step_pct is not None
    # Now let fade #1 unwind its finally blocks -> fade #2's step-1 state stays intact!
    slow_cancel_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await fade1_task
    assert dim55._fade_engine._step1_echo_event is not None
    assert dim55._fade_engine.pending_first_step_pct is not None
    dim55.handle_event(OWNEvent.parse("*#1*55*1*150*0##"))
    await fade2_task
    assert dim55._attr_brightness_pct == 80

    # 8. Warm Standby Dim 14 echo runs _bridge_to_primary BEFORE echo_watchdog.status_seen
    #    so Primary's light entity flips is_on=True first and zero spurious (where, None) poll is armed!
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    from custom_components.myhome.const import (
        CONF_BUS_TOPOLOGY,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_STANDBY,
        TOPOLOGY_SHARED,
    )

    pri_mac = "00:03:50:bb:77:01"
    stb_mac = "00:03:50:bb:77:02"
    pri_e = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.0.2.71", CONF_PORT: 20000, CONF_MAC: pri_mac, CONF_NAME: "F461"},
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
        unique_id=pri_mac,
    )
    pri_e.add_to_hass(hass)
    pri_gw = MyHOMEGatewayHandler(hass, pri_e)
    pri_gw.is_connected = False
    pri_gw._available = False
    pri_e.runtime_data = MyHOMERuntimeData(gateway=pri_gw)

    stb_e = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.0.2.72", CONF_PORT: 20000, CONF_MAC: stb_mac, CONF_NAME: "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: pri_mac,
        },
        unique_id=stb_mac,
    )
    stb_e.add_to_hass(hass)
    stb_gw = MyHOMEGatewayHandler(hass, stb_e)
    stb_gw.is_connected = True
    stb_gw._available = True
    stb_gw._event_session_ready.set()
    stb_e.runtime_data = MyHOMERuntimeData(gateway=stb_gw)

    pri_dali = MyHOMELight(
        hass=hass,
        name="Primary DALI 27",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="27#4#02",
        who="1",
        where="27",
        interface="02",
        dimmable=True,
        manufacturer="BTicino",
        model="DALI",
        gateway=pri_gw,
    )
    _attach_live_entity(hass, pri_dali, "light.pri_dali_27")
    pri_dali._promote_color_mode(ColorMode.COLOR_TEMP)
    pri_dali._attr_is_on = False
    pri_e.runtime_data.entities["light"] = {"27#4#02": pri_dali}

    @callback
    def handle_primary_dali_message(msg: Any) -> None:
        # Match PlatformDiscovery.handle_message: dispatch must update the light
        # on the event loop before the standby watchdog processes the same echo.
        # An undecorated lambda runs in the executor and races that watchdog.
        assert asyncio.get_running_loop() is hass.loop
        if isinstance(msg, OWNEvent):
            pri_dali.handle_event(msg)

    unsub_pri = async_dispatcher_connect(
        hass,
        f"myhome_message_{pri_mac}",
        handle_primary_dali_message,
    )
    try:
        done_stb = hass.loop.create_future()
        w_ts = time.monotonic()
        done_stb.set_result(w_ts)
        stb_gw.send = AsyncMock(return_value=done_stb)  # type: ignore[method-assign]
        await pri_dali.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
        stb_gw._echo_watchdog.command_acknowledged(
            OWNCommand.parse("*#1*27#4#02*#14*250##"), w_ts
        )
        assert ("27#4#02", 14) in stb_gw._echo_watchdog._watches
        await stb_gw._process_message(OWNMessage.parse("*#1*27#4#02*14*250##"))
        assert pri_dali.is_on is True
        assert stb_gw._echo_watchdog._watches == {}
    finally:
        unsub_pri()
        stb_gw._echo_watchdog.cancel_all()

    # 9. Real physical F418/F418U2 dimmer after HA restart (RestoreEntity, not was_fine,
    #    was_coarse_preset is False) ALWAYS echoes stored hardware speed != 0 (e.g. *5 in
    #    issue_976 MH200N trace lines 571-607): step 1 confirms immediately (including 1 pp
    #    DALI rounding) instead of aborting unlocked fades!
    from homeassistant.core import State

    f418_restored = MyHOMELight(
        hass=hass,
        name="F418 Restored 41",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="41",
        who="1",
        where="41",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, f418_restored, "light.f418_restored_41")
    await f418_restored.async_restore_last_state(
        State(
            "light.f418_restored_41",
            "on",
            {"brightness": 102, "supported_color_modes": ["brightness"], "color_mode": "brightness"},
        )
    )
    assert f418_restored.is_on is True
    assert f418_restored._exact_level_seen is False
    assert f418_restored._brightness_from_coarse_preset is False
    f418_restored._fade_engine.first_echo_timeout = 0.05

    def _fresh_fut(_cmd: Any = None) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = hass.loop.create_future()
        fut.set_result(time.monotonic())
        return fut

    handler.send = AsyncMock(side_effect=_fresh_fut)
    handler.send_fade_step = AsyncMock(side_effect=_fresh_fut)
    await f418_restored.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80, ATTR_TRANSITION: 0.25})
    assert f418_restored._fade_task is not None
    await asyncio.sleep(0)
    step1_f418 = f418_restored._fade_engine.pending_first_step_pct
    assert isinstance(step1_f418, int) and step1_f418 > 40
    # Unsolicited F418 echo with hardware speed=5 != 0 AND 1 pp rounding confirms step 1!
    f418_restored.handle_event(OWNEvent.parse(f"*#1*41*1*{100 + step1_f418 - 1}*5##"))
    await f418_restored._fade_task
    assert f418_restored._attr_brightness_pct == 80

    # 10. Cold-boot coarse preset (*1*4*42## -> 20%) with exact pending_step == reported_lvl (23%)
    #     when *#1*42*1## poll is in-flight in _command_pool._in_flight_messages (*99*1## overtake)
    #     AND cold-boot DALI *#1*28*14## in-flight poll overtake via _is_from_poll!
    dim42 = MyHOMELight(
        hass=hass,
        name="Dim 42",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="42",
        who="1",
        where="42",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim42, "light.dim_42_poll_race")
    dim42.handle_event(OWNEvent.parse("*1*4*42##"))  # 20% coarse -> _brightness_from_coarse_preset=True
    dim42._fade_engine.first_echo_timeout = 0.05
    await dim42.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 29, ATTR_TRANSITION: 0.25})
    assert dim42._fade_task is not None
    await asyncio.sleep(0)
    exact_step = dim42._fade_engine.pending_first_step_pct
    assert isinstance(exact_step, int)
    handler._command_pool._in_flight_messages.append(OWNCommand.parse("*#1*42*1##"))
    try:
        dim42.handle_event(OWNEvent.parse(f"*#1*42*1*{100 + exact_step}*0##"))
        await dim42._fade_task
    finally:
        handler._command_pool._in_flight_messages.clear()
    assert dim42._attr_brightness_pct == exact_step
    assert dim42._brightness_from_coarse_preset is False

    dali_cold._attr_is_on = False
    dali_cold._attr_color_temp = None
    f_cold2 = hass.loop.create_future()
    handler.send = AsyncMock(return_value=f_cold2)
    await dali_cold.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
    handler._command_pool._in_flight_messages.append(
        OWNCommand.parse("*#1*26#4#02*14##")
    )
    try:
        # Unmarked *99*1## event arriving ahead of command-session *#*1## while poll is in flight
        dali_cold.handle_event(OWNEvent.parse("*#1*26#4#02*14*250##"))
    finally:
        handler._command_pool._in_flight_messages.clear()
    assert dali_cold.is_on is False
    assert dali_cold._pending_cmd_color_temp is not None
    f_cold2.cancel()
    await asyncio.sleep(0)

    # 11. Combined CT + brightness edge cases:
    #   (a) _cancel_fade_robustly raising CancelledError rolls back _pending_cmd_brightness_pct & restores _last_brightness_pct
    #   (b) handled_inst with written_inst is None (already ON at target brightness) restores prev_pending_br (no phantom token)
    #   (c) handle_actuator_lock(True) during step-1 combined CT + fade restores _last_brightness_pct synchronously
    #   (d) WHAT 19 (is_no_load) cancels an active software_stepped fade
    dali._attr_is_on = False
    dali._attr_brightness_pct = 0
    dali._last_brightness_pct = 68
    handler.send = AsyncMock(side_effect=_fresh_fut)
    with patch.object(
        dali,
        "_cancel_fade_robustly",
        AsyncMock(
            side_effect=lambda: (
                dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*222##")),
                (_ for _ in ()).throw(asyncio.CancelledError()),
            )[1]
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await dali.async_turn_on(
                **{ATTR_COLOR_TEMP_KELVIN: 4500, ATTR_BRIGHTNESS_PCT: 50, ATTR_TRANSITION: 2.0}
            )
    assert dali._pending_cmd_brightness_pct is None
    assert dali.is_on is True
    assert dali._attr_brightness_pct == 68

    # (b) Already ON at 50%: combined CT + brightness_pct=50 + transition=2.0 sends zero Dim 1 frame -> no phantom token!
    dali._apply_brightness_state(50, is_on=True)
    dali._pending_cmd_brightness_pct = None
    await dali.async_turn_on(
        **{ATTR_COLOR_TEMP_KELVIN: 3500, ATTR_BRIGHTNESS_PCT: 50, ATTR_TRANSITION: 2.0}
    )
    assert dali._pending_cmd_brightness_pct is None

    # (c) handle_actuator_lock(True) mid-step-1 combined CT + fade restores _last_brightness_pct synchronously
    dali._actuator_locked = False
    dali._attr_is_on = False
    dali._attr_brightness_pct = 0
    dali._last_brightness_pct = 74
    dali._fade_engine.first_echo_timeout = 5.0
    handler.send_fade_step = AsyncMock(side_effect=_fresh_fut)
    await dali.async_turn_on(
        **{ATTR_COLOR_TEMP_KELVIN: 4000, ATTR_BRIGHTNESS_PCT: 40, ATTR_TRANSITION: 2.0}
    )
    await asyncio.sleep(0)
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*250##"))
    assert dali.is_on is True
    assert dali._attr_brightness_pct == 0
    dali.handle_actuator_lock(True)
    assert dali._attr_brightness_pct == 74
    dali.handle_actuator_lock(False)

    # (d) WHAT 19 (is_no_load) cancels an active software_stepped fade
    dali._apply_brightness_state(30, is_on=True)
    await dali.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80, ATTR_TRANSITION: 2.0})
    assert dali._fade_engine.is_fading is True
    await asyncio.sleep(0)
    dali.handle_event(OWNEvent.parse("*1*19*25#4#02##"))
    assert dali._fade_engine.is_fading is False
    assert dali.is_on is False

    # 12. Cold-boot locked fine dimmer coarse preset -> exact Dim 1 refinement (MH200 FW 2.1.0:
    #     *1*10*43## 100% -> +150ms *#1*43*1*189*2## 89%) MUST NOT clear actuator_locked,
    #     and unlocked coarse-start fade down (75% -> 20%) is NOT cancelled by in-flight Dim 1 poll (88%)!
    dim43 = MyHOMELight(
        hass=hass,
        name="Dim 43",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="43",
        who="1",
        where="43",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim43, "light.dim_43_mh200")
    dim43.handle_actuator_lock(True)
    assert dim43.actuator_locked is True
    dim43.handle_event(OWNEvent.parse("*1*10*43##"))  # 100% coarse bucket
    assert dim43._attr_brightness_pct == 100
    assert dim43.actuator_locked is True
    dim43.handle_event(OWNEvent.parse("*#1*43*1*189*2##"))  # exact 89% (+150ms)
    assert dim43._attr_brightness_pct == 89
    assert dim43.actuator_locked is True  # still locked!
    # Real subsequent brightness change (offline unlock -> 85%) DOES self-heal actuator_locked!
    dim43.handle_event(OWNEvent.parse("*#1*43*1*185*2##"))
    assert dim43._attr_brightness_pct == 85
    assert dim43.actuator_locked is False

    dim44 = MyHOMELight(
        hass=hass,
        name="Dim 44",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="44",
        who="1",
        where="44",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim44, "light.dim_44_fade_down")
    dim44.handle_event(OWNEvent.parse("*1*9*44##"))  # 75% coarse bucket
    dim44._fade_engine.first_echo_timeout = 0.2
    await dim44.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 20, ATTR_TRANSITION: 0.25})
    assert dim44._fade_task is not None
    await asyncio.sleep(0)
    step1_44 = dim44._fade_engine.pending_first_step_pct
    assert isinstance(step1_44, int) and step1_44 < 75
    # In-flight Dim 1 poll refines 75% -> 88% (abs(88 - step1_44) >= 10) without cancelling fade!
    msg_poll_88 = OWNEvent.parse("*#1*44*1*188*2##")
    setattr(msg_poll_88, "_from_status_request", True)
    dim44.handle_event(msg_poll_88)
    assert dim44._fade_engine.is_fading is True
    assert dim44._fade_engine.fade_start_pct == 88
    # Step 1 echo arrives and completes the fade to 20%!
    dim44.handle_event(OWNEvent.parse(f"*#1*44*1*{100 + step1_44}*2##"))
    await dim44._fade_task
    assert dim44._attr_brightness_pct == 20

    # 13. _is_from_poll real secondary/standby/follower topology + plain *#1*W## vs Dim 14
    #     + confirmed_ct_step + combined CT + sub-50ms transition (0.02s)!
    dali_cold._attr_is_on = False
    dali_cold._attr_color_temp = None
    handler.send = AsyncMock(side_effect=_fresh_fut)
    await dali_cold.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
    # Plain *#1*W## (dimension=None) in _in_flight_messages does NOT block Dim 14 OFF->ON!
    handler._command_pool._in_flight_messages.append(OWNCommand.parse("*#1*26#4#02##"))
    try:
        dali_cold.handle_event(OWNEvent.parse("*#1*26#4#02*14*250##"))
    finally:
        handler._command_pool._in_flight_messages.clear()
    assert dali_cold.is_on is True

    # Delegated secondary / standby / follower sweep & in-flight poll checks + confirmed_ct_step
    fake_sec = SimpleNamespace(
        sweep_active=False,
        _command_pool=SimpleNamespace(_in_flight_messages=[OWNCommand.parse("*#1*26#4#02*14##")]),
    )
    fake_stb = SimpleNamespace(
        sweep_active=True,
        _command_pool=SimpleNamespace(_in_flight_messages=[]),
    )
    with (
        patch.object(handler, "_get_secondary_for_who", return_value=fake_sec),
        patch.object(handler, "_get_standby_gateway", return_value=fake_stb),
    ):
        assert dali_cold._is_from_poll(OWNEvent.parse("*#1*26#4#02*14*250##"), 14) is True
        fake_stb.sweep_active = False
        assert dali_cold._is_from_poll(OWNEvent.parse("*#1*26#4#02*14*250##"), 14) is True
        # Follower gateway resolves primary's secondary/standby too
        follower_gw = SimpleNamespace(
            is_follower=True,
            sweep_active=False,
            _command_pool=SimpleNamespace(_in_flight_messages=[]),
            _get_primary_gateway=lambda: handler,
        )
        orig_gw = dali_cold._gateway_handler
        dali_cold._gateway_handler = follower_gw  # type: ignore[assignment]
        try:
            assert dali_cold._is_from_poll(OWNEvent.parse("*#1*26#4#02*14*250##"), 14) is True
        finally:
            dali_cold._gateway_handler = orig_gw

        # confirmed_ct_step: when prev_color_temp (370) moves to target (250), lingering *#1*W*14## poll is overridden!
        dali_cold._attr_is_on = False
        dali_cold._attr_color_temp = 370
        await dali_cold.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
        dali_cold.handle_event(OWNEvent.parse("*#1*26#4#02*14*250##"))
        assert dali_cold.is_on is True

    # Combined CT + sub-50ms software_stepped transition (0.02s) anchors pending brightness without premature fallback!
    dali._attr_is_on = False
    dali._attr_brightness_pct = 0
    dali._last_brightness_pct = 82
    f_ct_fast = hass.loop.create_future()
    f_ct_fast.set_result(time.monotonic())
    f_br_fast = hass.loop.create_future()
    handler.send = AsyncMock(side_effect=[f_ct_fast, f_br_fast])
    await dali.async_turn_on(
        **{ATTR_COLOR_TEMP_KELVIN: 4000, ATTR_BRIGHTNESS_PCT: 45, ATTR_TRANSITION: 0.02}
    )
    await asyncio.sleep(0)
    dali.handle_event(OWNEvent.parse("*#1*25#4#02*14*250##"))
    assert dali.is_on is True
    assert dali._attr_brightness_pct == 0  # held until Dim 1 echo or NACK!
    f_br_fast.cancel()
    await asyncio.sleep(0)
    assert dali._attr_brightness_pct == 82  # falls back cleanly on Dim 1 NACK!


async def test_premerge_audit_light_switch_fade_unavailable_and_unsent_token_guards(
    hass: HomeAssistant,
) -> None:
    """Verify established fine dimmer coarse_base, STATE_UNAVAILABLE restore, _PENDING_UNSENT, and cancel_fade_robustly."""
    from homeassistant.const import STATE_UNAVAILABLE
    from homeassistant.helpers.restore_state import RestoredExtraData

    from custom_components.myhome.light_fade import SoftwareFadeEngine

    entry, handler = _make_gateway(
        hass,
        model="MH200",
        options={CONF_TRANSITION_MODE: TRANSITION_MODE_SOFTWARE},
    )
    handler._event_session_ready.set()

    # 1. Established fine dimmer (_exact_level_seen=True / was_fine=True):
    #    - coarse WHAT 9 (*1*9*44## -> 75%) + lock (*14*0*44##) + Dim 1 refinement (*#1*44*1*188*2## -> 88%)
    #      keeps actuator_locked=True (coarse_dim1_refinement=True)!
    #    - unlocked fade 75% -> 20% survives in-flight Dim 1 poll 88% (coarse_quantized_start=True)!
    #    - cold-boot unseen lock at *1*9*44## (75%, true 88%) fading 75% -> 95% (pending_step == 88)
    #      does NOT falsely confirm step 1 when polled *#1*44*1*188*2## arrives!
    dim44 = MyHOMELight(
        hass=hass,
        name="Fine Dimmer 44",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="44",
        who="1",
        where="44",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    dim44._poll_on_add = False
    dim44._probe_dimmer_on_add = False
    _attach_live_entity(hass, dim44, "light.fine_44")

    # Establish _exact_level_seen = True first!
    dim44.handle_event(OWNEvent.parse("*#1*44*1*150*2##"))
    assert dim44._exact_level_seen is True

    dim44.handle_event(OWNEvent.parse("*1*9*44##"))  # 75%, _brightness_from_coarse_preset = True
    assert dim44._attr_brightness_pct == 75
    assert dim44._brightness_from_coarse_preset is True
    assert handler._actuator_locks.observe(OWNCommand.parse("*14*0*44##")) is True
    assert dim44.actuator_locked is True

    dim44.handle_event(OWNEvent.parse("*#1*44*1*188*2##"))  # +13 pp refinement on established fine dimmer
    assert dim44._attr_brightness_pct == 88
    assert dim44.actuator_locked is True
    # Trailing *1*9*44## inside #851/#984 refresh window holds exact 88% & keeps lock intact
    dim44.handle_event(OWNEvent.parse("*1*9*44##"))
    assert dim44._attr_brightness_pct == 88
    assert dim44.actuator_locked is True

    # Unlocked fade 75% -> 20% on established fine dimmer when Dim 1 poll refines 75% -> 88%
    assert handler._actuator_locks.observe(OWNCommand.parse("*14*1*44##")) is True
    if dim44._brightness_refresh_task is not None:
        dim44._brightness_refresh_task.cancel()
        await asyncio.gather(dim44._brightness_refresh_task, return_exceptions=True)
    dim44._reset_brightness_refresh_guard()
    dim44._brightness_refresh_after = 0.0
    dim44.handle_event(OWNEvent.parse("*1*9*44##"))
    assert dim44._brightness_from_coarse_preset is True

    def _done_write(_cmd: Any = None) -> asyncio.Future[float]:
        fut = hass.loop.create_future()
        fut.set_result(time.monotonic())
        return fut

    handler.send = AsyncMock(side_effect=_done_write)
    handler.send_fade_step = AsyncMock(side_effect=_done_write)
    dim44._fade_engine.first_echo_timeout = 0.25
    await dim44.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 20, ATTR_TRANSITION: 0.20})
    await asyncio.sleep(0)
    s1 = dim44._fade_engine.pending_first_step_pct
    assert isinstance(s1, int) and s1 < 75
    poll_88 = OWNEvent.parse("*#1*44*1*188*2##")
    setattr(poll_88, "_from_status_request", True)
    dim44.handle_event(poll_88)
    assert dim44._fade_engine.is_fading is True
    assert dim44._fade_engine.fade_start_pct == 88
    dim44.handle_event(OWNEvent.parse(f"*#1*44*1*{100 + s1}*2##"))
    assert dim44._fade_task is not None
    await dim44._fade_task
    assert dim44._attr_brightness_pct == 20

    # Cold-boot unseen lock on established fine dimmer at *1*9*44## (75%, true 88%), fade -> 95%
    handler._actuator_locks._locks.pop(("44", None), None)
    dim44._actuator_locked = None
    if dim44._brightness_refresh_task is not None:
        dim44._brightness_refresh_task.cancel()
        await asyncio.gather(dim44._brightness_refresh_task, return_exceptions=True)
    dim44._reset_brightness_refresh_guard()
    dim44._brightness_refresh_after = 0.0
    dim44.handle_event(OWNEvent.parse("*1*9*44##"))
    dim44._fade_engine.first_echo_timeout = 0.08
    await dim44.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 95, ATTR_TRANSITION: 0.12})
    await asyncio.sleep(0)
    poll_88_cold = OWNEvent.parse("*#1*44*1*188*2##")
    setattr(poll_88_cold, "_from_status_request", True)
    dim44.handle_event(poll_88_cold)
    assert dim44._fade_task is not None
    await dim44._fade_task
    assert dim44._attr_brightness_pct == 88  # aborted cleanly at real frozen level, NOT 95%!

    # 2. STATE_UNAVAILABLE persistence via MyHOMEEntity.extra_restore_state_data (light + switch + error fallback)
    assert dim44.extra_restore_state_data is None
    assert handler._actuator_locks.observe(OWNCommand.parse("*14*0*44##")) is True
    saved_light_extra = dim44.extra_restore_state_data
    assert saved_light_extra is not None
    assert saved_light_extra.as_dict() == {"actuator_locked": True}

    handler._actuator_locks.clear()
    dim44_restarted = MyHOMELight(
        hass=hass,
        name="Fine Dimmer 44",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="44",
        who="1",
        where="44",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    dim44_restarted._poll_on_add = False
    dim44_restarted._probe_dimmer_on_add = False
    dim44_restarted.entity_id = "light.fine_44"
    with (
        patch.object(
            dim44_restarted,
            "async_get_last_state",
            AsyncMock(return_value=State("light.fine_44", STATE_UNAVAILABLE, {})),
        ),
        patch.object(
            dim44_restarted,
            "async_get_last_extra_data",
            AsyncMock(return_value=RestoredExtraData(saved_light_extra.as_dict())),
        ),
    ):
        await dim44_restarted.async_added_to_hass()
    assert dim44_restarted.actuator_locked is True
    assert handler._actuator_locks.is_locked("44") is True

    sw_46 = MyHOMESwitch(
        hass=hass,
        name="Switch 46",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="46",
        who="1",
        where="46",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
    )
    sw_46._poll_on_add = False
    sw_46.entity_id = "switch.sw_46"
    with (
        patch.object(
            sw_46,
            "async_get_last_state",
            AsyncMock(return_value=State("switch.sw_46", STATE_UNAVAILABLE, {})),
        ),
        patch.object(
            sw_46,
            "async_get_last_extra_data",
            AsyncMock(return_value=RestoredExtraData({"actuator_locked": True})),
        ),
    ):
        await sw_46.async_added_to_hass()
    assert sw_46.actuator_locked is True
    sw_46._restore_actuator_lock(State("switch.sw_46", "on", {"actuator_locked": False}))
    assert sw_46.actuator_locked is True
    assert sw_46.extra_restore_state_data is not None
    assert sw_46.extra_restore_state_data.as_dict() == {"actuator_locked": True}
    assert handler._actuator_locks.is_locked("46") is True

    # Missing restore cache on STATE_UNAVAILABLE degrades gracefully without raising
    sw_47 = MyHOMESwitch(
        hass=hass,
        name="Switch 47",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="47",
        who="1",
        where="47",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
    )
    sw_47._poll_on_add = False
    sw_47.entity_id = "switch.sw_47"
    with (
        patch.object(
            sw_47,
            "async_get_last_state",
            AsyncMock(return_value=State("switch.sw_47", STATE_UNAVAILABLE, {})),
        ),
        patch.object(
            sw_47,
            "async_get_last_extra_data",
            AsyncMock(side_effect=RuntimeError("no restore cache")),
        ),
    ):
        await sw_47.async_added_to_hass()
    assert sw_47.actuator_locked is None
    assert sw_47.extra_restore_state_data is None

    # 3. _PENDING_UNSENT sentinel preserves _pending_cmd_color_temp & _pending_cmd_brightness_pct
    #    when *1*0*W## or *1*1*W## arrives DURING await _send_switch_on(...)!
    dali28 = MyHOMELight(
        hass=hass,
        name="DALI 28",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="28",
        who="1",
        where="28",
        interface="02",
        dimmable=True,
        manufacturer="BTicino",
        model="F429",
        gateway=handler,
        color_temp=True,
    )
    dali28._poll_on_add = False
    dali28._probe_dimmer_on_add = False
    _attach_live_entity(hass, dali28, "light.dali_28")
    dali28._attr_is_on = False
    dali28._last_brightness_pct = 25

    send_calls_28 = 0

    async def _send_with_mid_await_off_and_on(cmd: Any) -> asyncio.Future[float]:
        nonlocal send_calls_28
        send_calls_28 += 1
        if send_calls_28 == 1:
            # Arrives while Dim 14 token[0] is still _PENDING_UNSENT!
            dali28.handle_event(OWNEvent.parse("*1*0*28#4#02##"))
        elif send_calls_28 == 2:
            # Arrives while Dim 1 token[0] is still _PENDING_UNSENT!
            dali28.handle_event(OWNEvent.parse("*1*1*28#4#02##"))
            dali28.handle_event(OWNEvent.parse("*#1*28#4#02*14*250##"))
        fut = hass.loop.create_future()
        fut.set_result(time.monotonic())
        return fut

    handler.send = _send_with_mid_await_off_and_on  # type: ignore[assignment]
    await dali28.async_turn_on(**{ATTR_COLOR_TEMP: 250, ATTR_BRIGHTNESS_PCT: 80})
    assert dali28._pending_cmd_brightness_pct is not None
    assert dali28._attr_brightness_pct != 25  # did NOT bounce to stale _last_brightness_pct=25!
    dali28.handle_event(OWNEvent.parse("*#1*28#4#02*1*180*0##"))
    assert dali28.is_on is True
    assert dali28._attr_brightness_pct == 80
    assert dali28._pending_cmd_brightness_pct is None

    # 4. SoftwareFadeEngine.cancel_fade_robustly:
    #    (a) concurrent newer fade_task started while old fade unwinds is NOT clobbered to None!
    #    (b) cancelling the caller task itself propagates CancelledError!
    swallow_cancel = True
    unwinding_entered = asyncio.Event()

    async def _send_cb(_pct: int) -> asyncio.Future[float]:
        fut = hass.loop.create_future()
        fut.set_result(time.monotonic())
        return fut

    eng = SoftwareFadeEngine(
        where="99",
        create_task_cb=lambda coro: asyncio.create_task(coro),
        send_instant_cb=_send_cb,
        apply_state_cb=lambda _p, _o: None,
        update_ha_state_cb=lambda: None,
        get_worker_count_cb=lambda: 1,
        get_transition_mode_cb=lambda: TRANSITION_MODE_SOFTWARE,
        is_on_cb=lambda: True,
    )

    async def _sticky_fade() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            unwinding_entered.set()
            if swallow_cancel:
                await asyncio.sleep(10)
            raise

    t_old = asyncio.create_task(_sticky_fade())
    eng.fade_task = t_old
    await asyncio.sleep(0)

    cancel_coro = asyncio.create_task(eng.cancel_fade_robustly())
    await unwinding_entered.wait()
    # Concurrent Fade #2 starts while Fade #1 is still unwinding inside cancel_fade_robustly!
    t_new = eng.start_fade(20, 80, 0.30)
    await cancel_coro  # 0.15 s shield timeout finishes without wiping t_new!
    assert eng.fade_task is t_new
    assert eng.is_fading is True
    t_old.cancel()
    await asyncio.gather(t_old, return_exceptions=True)
    eng.cancel_fade_if_active()
    await asyncio.gather(t_new, return_exceptions=True)

    # Caller task itself cancelled while awaiting cancel_fade_robustly -> propagates CancelledError!
    t_caller_target = asyncio.create_task(_sticky_fade())
    eng.fade_task = t_caller_target
    await asyncio.sleep(0)
    unwinding_entered.clear()
    caller_task = asyncio.create_task(eng.cancel_fade_robustly())
    await unwinding_entered.wait()
    caller_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller_task
    assert eng.fade_task is None
    t_caller_target.cancel()
    await asyncio.gather(t_caller_target, return_exceptions=True)

    # Also cover task raising RuntimeError inside cancel_fade_robustly
    async def _boom_on_cancel() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError as err:
            raise RuntimeError("boom during unwind") from err

    t_boom = asyncio.create_task(_boom_on_cancel())
    eng.fade_task = t_boom
    await asyncio.sleep(0)
    await eng.cancel_fade_robustly()
    assert eng.fade_task is None

    # 5. LightEchoWatchdog #4#1 -> #4#01 canonicalization & ActuatorLockManager 'bus_interface' config key
    dog = LightEchoWatchdog(SimpleNamespace(hass=hass, log_id="[GW]", send_status_request=AsyncMock()))  # type: ignore[arg-type]
    try:
        dog.command_acknowledged(OWNCommand.parse("*1*1*09#4#1##"), time.monotonic())
        assert "09#4#01" in dog.pending
        dog.status_seen(OWNMessage.parse("*1*1*09#4#01##"))
        assert dog.pending == {}
    finally:
        dog.cancel_all()

    assert entry.runtime_data is not None
    entry.runtime_data.platforms["light"] = {
        "g2": {"where": "#2", "bus_interface": "1", "members": ["12"]},
    }
    assert ("12", "01") in handler._actuator_locks._resolve_group_keys("#2", "01")

    # 6. #1013 + #977: Two coarse presets (*1*7* -> 50%, *1*8* -> 60% within <=15 pp of restored 55%)
    #    arriving while _brightness_refresh_out is True on a locked restored dimmer keep lock True & 55%,
    #    chain next_preset with the locked 55% fallback, and self-heal when Dim 1 reports 62%!
    dim48 = MyHOMELight(
        hass=hass,
        name="Restored 48",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="48",
        who="1",
        where="48",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    dim48._poll_on_add = False
    dim48._probe_dimmer_on_add = False
    _attach_live_entity(hass, dim48, "light.restored_48")
    await dim48.async_restore_last_state(
        State(
            "light.restored_48",
            "on",
            {"supported_color_modes": ["brightness"], "brightness": 140, "actuator_locked": True},
        )
    )
    assert dim48.actuator_locked is True
    assert dim48._attr_brightness_pct == 55
    assert dim48._exact_level_pct is None

    dim1_gate: asyncio.Future[float] = hass.loop.create_future()
    dim1_second: asyncio.Future[float] = hass.loop.create_future()
    dim1_second.set_result(time.monotonic())
    handler.send_status_request = AsyncMock(side_effect=[dim1_gate, dim1_second])
    dim48._brightness_refresh_after = 0.0
    dim48.handle_event(OWNEvent.parse("*1*7*48##"))  # 50% -> starts refresh 1 (_brightness_refresh_out=True)
    await asyncio.sleep(0)
    assert dim48._brightness_refresh_out is True
    assert dim48._attr_brightness_pct == 55 and dim48.actuator_locked is True
    dim48.handle_event(OWNEvent.parse("*1*8*48##"))  # 60% while refresh 1 is out -> queues next_preset=8!
    assert dim48._brightness_refresh_again is True
    assert dim48._attr_brightness_pct == 55 and dim48.actuator_locked is True
    dim1_gate.set_result(time.monotonic())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert dim48._brightness_refresh_preset == 8
    assert dim48._brightness_refresh_level == 55
    dim48.handle_event(OWNEvent.parse("*#1*48*1*162*2##"))  # real level moved 55% -> 62%: self-heals!
    assert dim48._attr_brightness_pct == 62
    assert dim48.actuator_locked is False

    # 7. Concurrent turn_on(brightness_pct=80) while combined turn_on(color_temp=250, brightness_pct=30)
    #    fails in _send_switch_on preserves Call 2's (80, ...) pending brightness token!
    dali28._pending_cmd_brightness_pct = None
    entered_ct = asyncio.Event()
    fail_ct = asyncio.Event()
    ct_call_idx = 0

    async def _interleaved_ct_send(cmd: Any) -> asyncio.Future[float]:
        nonlocal ct_call_idx
        ct_call_idx += 1
        if ct_call_idx == 1:
            entered_ct.set()
            await fail_ct.wait()
            raise RuntimeError("ct send failed")
        fut = hass.loop.create_future()
        fut.set_result(time.monotonic())
        return fut

    handler.send = _interleaved_ct_send  # type: ignore[assignment]
    t_ct = asyncio.create_task(dali28.async_turn_on(**{ATTR_COLOR_TEMP: 250, ATTR_BRIGHTNESS_PCT: 30}))
    await entered_ct.wait()
    await dali28.async_turn_on(**{ATTR_BRIGHTNESS_PCT: 80})
    assert dali28._pending_cmd_brightness_pct is not None
    assert dali28._pending_cmd_brightness_pct[0] == 80
    fail_ct.set()
    with pytest.raises(RuntimeError, match="ct send failed"):
        await t_ct
    assert dali28._pending_cmd_brightness_pct is not None
    assert dali28._pending_cmd_brightness_pct[0] == 80


async def test_lock_on_relay_and_pending_dim1_and_who1_scope_polls(
    hass: HomeAssistant,
) -> None:
    """Verify locking ON relays/dimmers preserves brightness, task-safe CT fade abort, and WHO=1 scope polls."""
    entry, handler = _make_gateway(
        hass,
        model="F461",
        options={CONF_TRANSITION_MODE: TRANSITION_MODE_SOFTWARE},
    )
    handler._event_session_ready.set()

    def _done_fut(_cmd: Any = None) -> asyncio.Future[float]:
        fut = hass.loop.create_future()
        fut.set_result(time.monotonic())
        return fut

    handler.send = AsyncMock(side_effect=_done_fut)
    handler.send_fade_step = AsyncMock(side_effect=_done_fut)

    # 1a. Locking an ON ColorMode.ONOFF relay (F411) keeps brightness=None (zero 255 corruption)
    relay_05 = MyHOMELight(
        hass=hass,
        name="Relay 05",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="05",
        who="1",
        where="05",
        interface=None,
        dimmable=False,
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
    )
    relay_05._poll_on_add = False
    relay_05._probe_dimmer_on_add = False
    ev_relay = _attach_live_entity(hass, relay_05, "light.relay_05")

    relay_05.handle_event(OWNEvent.parse("*1*1*05##"))
    assert relay_05.is_on is True
    assert relay_05.brightness is None
    assert relay_05._attr_brightness_pct is None

    await hass.async_block_till_done()
    ev_relay.clear()
    assert handler._actuator_locks.observe(OWNCommand.parse("*14*0*05##")) is True
    await hass.async_block_till_done()
    assert relay_05.actuator_locked is True
    assert relay_05.brightness is None
    assert relay_05._attr_brightness_pct is None
    assert len(ev_relay) == 1
    # Direct defensive call also ignores non-dimmer color modes
    relay_05._restore_combined_ct_brightness_on_abort()
    assert relay_05.brightness is None

    # 1b. Locking an ON dimmer (F418) before initial Dim 1 arrives keeps brightness=None,
    #     and the subsequent initial Dim 1 reply (20%) does NOT clear actuator_locked!
    dim_06 = MyHOMELight(
        hass=hass,
        name="Dimmer 06",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="06",
        who="1",
        where="06",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    dim_06._poll_on_add = False
    dim_06._probe_dimmer_on_add = False
    _attach_live_entity(hass, dim_06, "light.dim_06")

    dim_06.handle_event(OWNEvent.parse("*1*1*06##"))
    assert dim_06.is_on is True
    assert dim_06.brightness is None
    assert dim_06._attr_brightness_pct is None

    assert handler._actuator_locks.observe(OWNCommand.parse("*14*0*06##")) is True
    assert dim_06.actuator_locked is True
    assert dim_06.brightness is None
    assert dim_06._attr_brightness_pct is None

    dim_06.handle_event(OWNEvent.parse("*#1*06*1*120*2##"))
    assert dim_06._attr_brightness_pct == 20
    assert dim_06.actuator_locked is True

    # 1c. Task-scoped _combined_ct_fade_task survives stale done_callback when a combined fade is re-triggered
    dali_25 = MyHOMELight(
        hass=hass,
        name="DALI 25",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="25#4#02",
        who="1",
        where="25",
        interface="02",
        dimmable=True,
        manufacturer="BTicino",
        model="F429",
        gateway=handler,
        color_temp=True,
    )
    dali_25._poll_on_add = False
    dali_25._probe_dimmer_on_add = False
    _attach_live_entity(hass, dali_25, "light.dali_25_task_guard")
    dali_25._attr_is_on = False
    dali_25._attr_brightness_pct = 0
    dali_25._last_brightness_pct = 77
    dali_25._fade_engine.first_echo_timeout = 5.0

    await dali_25.async_turn_on(
        **{ATTR_COLOR_TEMP_KELVIN: 4000, ATTR_BRIGHTNESS_PCT: 40, ATTR_TRANSITION: 2.0}
    )
    fade_1 = dali_25._combined_ct_fade_task
    assert fade_1 is not None
    # Cancel fade_1 synchronously and start fade_2 on the same tick before fade_1's done_callback runs
    dali_25._cancel_fade_if_active()
    fade_2 = dali_25._fade_engine.start_fade(0, 60, 2.0)
    dali_25._combined_ct_fade_task = fade_2
    fade_2.add_done_callback(dali_25._restore_combined_ct_brightness_on_abort)
    await asyncio.gather(fade_1, return_exceptions=True)
    await asyncio.sleep(0)
    # fade_1's stale done_callback did NOT clobber fade_2!
    assert dali_25._combined_ct_fade_task is fade_2
    dali_25.handle_event(OWNEvent.parse("*#1*25#4#02*14*250##"))
    assert dali_25.is_on is True
    assert dali_25._attr_brightness_pct == 0
    dali_25.handle_actuator_lock(True)
    assert dali_25._attr_brightness_pct == 77
    assert dali_25._combined_ct_fade_task is None
    await asyncio.gather(fade_2, return_exceptions=True)
    dali_25.handle_actuator_lock(False)

    # 2. WHO=1 scope polls in _poll_targets_self / _is_from_poll:
    #    - Unrouted General '0' (*#1*0*14##, *#1*0##) covers BOTH main-bus AND #4#02 DALI lights
    #      (per WHO_1.pdf §2.3 & F461 capture tests/fixtures/plants/issue_288_f461_dali_dt8:50-56)!
    #    - Routed General '0#4#02' covers only #4#02 (isolating main bus and #4#01).
    #    - Area ('00', '1'..'9', '100', '2#4#02') and '#G' group ('#3#4#02' & resync_manager '#4') polls match!
    lt_10 = MyHOMELight(
        hass=hass,
        name="Point 10",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="10",
        who="1",
        where="10",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    lt_1001 = MyHOMELight(
        hass=hass,
        name="Point 1001",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="1001",
        who="1",
        where="1001",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )

    assert entry.runtime_data is not None
    entry.runtime_data.platforms["light"] = {
        "grp3_dali": {"where": "#3#4#02", "members": ["25"]},
    }
    handler._resync_manager.register_group_members("#4#4#02", ["25"])
    handler._resync_manager.register_group_members("#4", ["06"])

    # Empty-WHERE diagnostic query -> False
    empty_diag = SimpleNamespace(who=1, is_dimension_request=True, dimension=14, where="")
    assert dali_25._poll_targets_self(empty_diag) is False

    # Own point -> True; unrelated point on same and different bus -> False
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*25#4#02*14##")) is True
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*99#4#02*14##")) is False
    assert dim_06._poll_targets_self(OWNCommand.parse("*#1*99##")) is False
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*99*14##")) is False

    # Unrouted system-wide General '0' covers BOTH main-bus dim_06 AND #4#02 dali_25!
    assert dim_06._poll_targets_self(OWNCommand.parse("*#1*0##")) is True
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*0*14##")) is True

    # End-to-end: in-flight *#1*0*14## on cold-boot OFF DALI 25#4#02 keeps is_on=False & preserves pending CT!
    dali_25._attr_is_on = False
    dali_25._attr_color_temp = None
    f_pending_ct = hass.loop.create_future()
    handler.send = AsyncMock(return_value=f_pending_ct)
    await dali_25.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
    handler._command_pool._in_flight_messages.append(OWNCommand.parse("*#1*0*14##"))
    try:
        dali_25.handle_event(OWNEvent.parse("*#1*25#4#02*14*250##"))
    finally:
        handler._command_pool._in_flight_messages.clear()
    assert dali_25.is_on is False
    assert dali_25._pending_cmd_color_temp is not None
    f_pending_ct.cancel()
    await asyncio.sleep(0)

    # Routed General '0#4#II' isolates local buses cleanly
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*0#4#02*14##")) is True
    assert dim_06._poll_targets_self(OWNCommand.parse("*#1*0#4#02##")) is False
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*0#4#01*14##")) is False
    assert dali_25._poll_targets_self(SimpleNamespace(who=1, is_status_request=True, where="0#4#99")) is False

    # Area polls: '00', '1'..'9', '100', and routed '2#4#02' (with PL=0 '10' vs Area 10 '100' isolation)
    assert dim_06._poll_targets_self(OWNCommand.parse("*#1*00##")) is True
    assert dim_06._poll_targets_self(OWNCommand.parse("*#1*1##")) is False
    assert lt_10._poll_targets_self(OWNCommand.parse("*#1*1##")) is True
    assert lt_10._poll_targets_self(OWNCommand.parse("*#1*100##")) is False
    assert lt_1001._poll_targets_self(OWNCommand.parse("*#1*100##")) is True
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*2*14##")) is False
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*2#4#02*14##")) is True
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*3#4#02*14##")) is False

    # #G group polls: resolved via ActuatorLockManager (#3#4#02) and resync_manager (#4#4#02, #4)
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*#3#4#02*14##")) is True
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*#4#4#02*14##")) is True
    assert dim_06._poll_targets_self(OWNCommand.parse("*#1*#4##")) is True
    assert dali_25._poll_targets_self(OWNCommand.parse("*#1*#9#4#02*14##")) is False


# ---------------------------------------------------------------------------
# Group 2a: Startup poll / stale restore must never clear actuator_locked
# ---------------------------------------------------------------------------


async def test_group2a_startup_poll_and_stale_restore_preserve_actuator_lock(
    hass: HomeAssistant,
) -> None:
    """Reconciling restored state or processing a startup poll never clears actuator_locked."""
    _, handler = _make_gateway(hass, model="F461")

    # 1a. Relay light restored ON + locked -> startup poll reports OFF -> lock stays True, then live ON self-heals
    relay = MyHOMELight(
        hass=hass,
        name="Relay 05",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="05",
        who="1",
        where="05",
        interface=None,
        dimmable=False,
        manufacturer="BTicino",
        model="F411",
        gateway=handler,
    )
    _attach_live_entity(hass, relay, "light.relay_05")
    await relay.async_restore_last_state(State("light.relay_05", "on", {"actuator_locked": True}))
    assert relay.actuator_locked is True
    sweep_epoch = handler._begin_sweep()
    ev_off = OWNEvent.parse("*1*0*05##")
    assert ev_off is not None
    ev_off._from_status_request = True
    relay.handle_event(ev_off)
    handler._end_sweep(sweep_epoch)
    assert relay.is_on is False
    assert relay.actuator_locked is True
    # Subsequent genuine live actuation (OFF -> ON) self-heals lock to False
    relay.handle_event(OWNEvent.parse("*1*1*05##"))
    assert relay.is_on is True
    assert relay.actuator_locked is False

    # 1b. Dimmer restored ON @ 55% + locked -> startup Dim 1 poll reports 60% -> lock stays True, then live 80% self-heals
    dim = MyHOMELight(
        hass=hass,
        name="Dimmer 0010",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="0010",
        who="1",
        where="0010",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim, "light.dimmer_0010")
    await dim.async_restore_last_state(
        State(
            "light.dimmer_0010",
            "on",
            {"supported_color_modes": ["brightness"], "brightness": 140, "actuator_locked": True},
        )
    )
    ev_dim = OWNEvent.parse("*#1*0010*1*160*0##")
    assert ev_dim is not None
    ev_dim._from_status_request = True
    dim.handle_event(ev_dim)
    assert dim._attr_brightness_pct == 60
    assert dim.actuator_locked is True
    # Re-confirm that a real-hardware Dim 1 refresh reply (_from_status_request=True)
    # triggered by a LIVE coarse preset (*1*8*0010## -> 60% vs confirmed 60% or *1*9*0010## -> 75%)
    # STILL self-heals when Dim 1 reports a new level (72% != 60%)!
    dim._brightness_refresh_after = 0.0
    dim.handle_event(OWNEvent.parse("*1*9*0010##"))
    await asyncio.sleep(0)
    assert dim.actuator_locked is True
    ev_dim_live_refresh = OWNEvent.parse("*#1*0010*1*172*0##")
    assert ev_dim_live_refresh is not None
    ev_dim_live_refresh._from_status_request = True
    dim.handle_event(ev_dim_live_refresh)
    assert dim._attr_brightness_pct == 72
    assert dim.actuator_locked is False

    # Re-lock and verify a direct live Dim 1 event (72% -> 80%) also self-heals
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*0010##"))
    assert dim.actuator_locked is True
    dim.handle_event(OWNEvent.parse("*#1*0010*1*180*0##"))
    assert dim._attr_brightness_pct == 80
    assert dim.actuator_locked is False

    # 1c. Live *14*0*06## received on boot before startup sweep reconciles restored ON -> OFF
    boot_lt = MyHOMELight(
        hass=hass,
        name="Boot Light 06",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="06",
        who="1",
        where="06",
        interface=None,
        dimmable=False,
        manufacturer="BTicino",
        model="F411",
        gateway=handler,
    )
    _attach_live_entity(hass, boot_lt, "light.boot_06")
    await boot_lt.async_restore_last_state(State("light.boot_06", "on", {}))
    handler._actuator_locks.observe(OWNMessage.parse("*14*0*06##"))
    assert boot_lt.actuator_locked is True
    sweep_epoch_2 = handler._begin_sweep()
    boot_lt.handle_event(OWNEvent.parse("*1*0*06##"))
    handler._end_sweep(sweep_epoch_2)
    assert boot_lt.is_on is False
    assert boot_lt.actuator_locked is True

    # 1d. Restored CT + HS color reconciled by first bus reports preserves lock, then real live change self-heals
    dali = MyHOMELight(
        hass=hass,
        name="DALI 26",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="26",
        who="1",
        where="26",
        interface=None,
        dimmable=True,
        color_temp=True,
        rgb=True,
        manufacturer="BTicino",
        model="F429",
        gateway=handler,
    )
    _attach_live_entity(hass, dali, "light.dali_26")
    await dali.async_restore_last_state(
        State(
            "light.dali_26",
            "on",
            {
                "supported_color_modes": ["hs", "color_temp"],
                "color_temp": 300,
                "hs_color": [180.0, 100.0],
                "actuator_locked": True,
            },
        )
    )
    assert dali.actuator_locked is True
    # First Dim 14 / Dim 12 reconciling restored values does NOT clear lock
    dali.handle_event(OWNEvent.parse("*#1*26*14*250##"))
    dali.handle_event(OWNEvent.parse("*#1*26*12*240*80*50##"))
    assert dali.color_temp == 250
    assert dali.hs_color == (240.0, 80.0)
    assert dali.actuator_locked is True
    # Subsequent genuine live change self-heals lock to False
    dali.handle_event(OWNEvent.parse("*#1*26*14*200##"))
    assert dali.color_temp == 200
    assert dali.actuator_locked is False

    # 1e. Switch restored ON + locked -> startup poll reports OFF -> lock stays True, then live ON self-heals
    sw = MyHOMESwitch(
        hass=hass,
        name="Switch 07",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="07",
        who="1",
        where="07",
        interface=None,
        device_class="switch",
        manufacturer="BTicino",
        model="F411",
        gateway=handler,
    )
    _attach_live_entity(hass, sw, "switch.relay_07_g2")
    await sw.async_restore_last_state(State("switch.relay_07_g2", "on", {"actuator_locked": True}))
    assert sw.actuator_locked is True
    ev_sw_off = OWNEvent.parse("*1*0*07##")
    assert ev_sw_off is not None
    ev_sw_off._from_status_request = True
    sw.handle_event(ev_sw_off)
    assert sw.is_on is False
    assert sw.actuator_locked is True
    sw.handle_event(OWNEvent.parse("*1*1*07##"))
    assert sw.is_on is True
    assert sw.actuator_locked is False


# ---------------------------------------------------------------------------
# Group 2b: Gate & prune WHO=14 Lock/Unlock buttons on F455 and F450
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["F455", "F450"])
async def test_group2b_who14_buttons_omitted_and_pruned_on_refusing_gateways(
    hass: HomeAssistant,
    model: str,
) -> None:
    """F455 and F450 refuse outbound WHO=14: omit Lock/Unlock buttons and prune stale ones."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    from custom_components.myhome import button as button_mod
    from custom_components.myhome.button import (
        CalibrateCoverButtonEntity,
        DisableCommandButtonEntity,
        EnableCommandButtonEntity,
    )
    from custom_components.myhome.gateway import WHO14_COMMANDS_REFUSED

    assert model in WHO14_COMMANDS_REFUSED
    entry, handler = _make_gateway(hass, model=model)
    mac = GW_MAC
    assert handler.supports_who14_commands is False

    # Pre-seed registry with an actuator light, a cover, stale lock/unlock buttons, and a calibration button
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("light", DOMAIN, f"{mac}-1-05", config_entry=entry)
    ent_reg.async_get_or_create("cover", DOMAIN, f"{mac}-2-06", config_entry=entry)
    stale_l_dis = ent_reg.async_get_or_create("button", DOMAIN, f"{mac}-1-05-disable", config_entry=entry)
    stale_l_en = ent_reg.async_get_or_create("button", DOMAIN, f"{mac}-1-05-enable", config_entry=entry)
    stale_c_dis = ent_reg.async_get_or_create("button", DOMAIN, f"{mac}-2-06-disable", config_entry=entry)
    stale_c_en = ent_reg.async_get_or_create("button", DOMAIN, f"{mac}-2-06-enable", config_entry=entry)
    keep_cal = ent_reg.async_get_or_create("button", DOMAIN, f"{mac}-2-06-calibrate", config_entry=entry)

    entry.runtime_data.platforms["button"] = {
        "07": {"who": "1", "where": "07", "name": "YAML Light 07"},
    }

    added: list[Any] = []
    assert await button_mod.async_setup_entry(hass, entry, added.extend) is True

    # Zero Lock/Unlock buttons created; cover calibration button still created
    assert not any(isinstance(e, (DisableCommandButtonEntity, EnableCommandButtonEntity)) for e in added)
    assert any(isinstance(e, CalibrateCoverButtonEntity) for e in added)

    # All 4 stale Lock/Unlock registry entries pruned; calibration button preserved
    for stale in (stale_l_dis, stale_l_en, stale_c_dis, stale_c_en):
        assert ent_reg.async_get(stale.entity_id) is None
    assert ent_reg.async_get(keep_cal.entity_id) is not None

    # Dynamic new-device signal on F455/F450 still creates no Lock/Unlock buttons, but creates cover calibration
    added.clear()
    async_dispatcher_send(
        hass,
        f"myhome_new_device_{dr.format_mac(mac)}",
        {"who": "1", "device_id": "08", "where": "08", "name": "Light 08"},
    )
    async_dispatcher_send(
        hass,
        f"myhome_new_device_{dr.format_mac(mac)}",
        {"who": "2", "device_id": "09", "where": "09", "name": "Cover 09"},
    )
    await hass.async_block_till_done()
    assert not any(isinstance(e, (DisableCommandButtonEntity, EnableCommandButtonEntity)) for e in added)
    assert any(isinstance(e, CalibrateCoverButtonEntity) for e in added)

    # Passive incoming *14*0*05## on F455/F450 still updates ActuatorLockManager cleanly
    assert handler._actuator_locks.observe(OWNMessage.parse("*14*0*05##")) is True
    assert handler._actuator_locks.is_locked("05") is True


async def test_group2b_who14_buttons_created_normally_on_capable_gateways(
    hass: HomeAssistant,
) -> None:
    """Capable gateways (F461, MyHomeServer1, F454, MH201) continue creating Lock/Unlock buttons."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome import button as button_mod
    from custom_components.myhome.button import (
        DisableCommandButtonEntity,
        EnableCommandButtonEntity,
    )

    entry, handler = _make_gateway(hass, model="F461")
    mac = GW_MAC
    assert handler.supports_who14_commands is True
    assert entry.runtime_data is not None
    entry.runtime_data.platforms["button"] = {}

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("light", DOMAIN, f"{mac}-1-05", config_entry=entry)

    added: list[Any] = []
    assert await button_mod.async_setup_entry(hass, entry, added.extend) is True
    assert any(isinstance(e, DisableCommandButtonEntity) for e in added)
    assert any(isinstance(e, EnableCommandButtonEntity) for e in added)


def test_group2b_who14_delegated_who1_and_2_and_f455_standby_failover(
    hass: HomeAssistant,
) -> None:
    """F455 delegating WHO 1+2 to F461 reports supports_who14_commands=True; F455 standby rejects WHO 14 failover."""
    from OWNd.message import OWNCommand

    from custom_components.myhome.const import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        ROLE_STANDBY,
        TOPOLOGY_SHARED,
    )

    mac_f455 = "00:03:50:8a:06:1d"
    mac_f461 = "00:03:50:9f:3f:97"
    _e_f455, f455 = _make_gateway(
        hass,
        model="F455",
        mac=mac_f455,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    assert f455.supports_who14_commands is False

    # Add F461 secondary delegating WHO 1 and WHO 2 from F455 -> WHO 14 routes through F461
    _e_f461, f461 = _make_gateway(
        hass,
        model="F461",
        mac=mac_f461,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_f455,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    assert f461.supports_who14_commands is True
    assert f455.supports_who14_commands is True

    # Separate bus: F461 primary disconnected with F455 warm standby must NOT fail over WHO 14 to F455
    mac_p = "00:03:50:aa:00:01"
    mac_s = "00:03:50:aa:00:02"
    _ep, primary_f461 = _make_gateway(
        hass,
        model="F461",
        mac=mac_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es, standby_f455 = _make_gateway(
        hass,
        model="F455",
        mac=mac_s,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: mac_p,
        },
    )
    primary_f461._available = False
    primary_f461.is_connected = False
    standby_f455._available = True
    standby_f455.is_connected = True
    assert primary_f461.is_who_available(14) is False
    assert primary_f461._failover_target(OWNCommand("*1*1*05##")) is standby_f455
    assert primary_f461._failover_target(OWNCommand("*14*0*05##")) is None

    # Stale WHO=14 delegation to a refusing F455 secondary must NOT disable a capable F461 primary
    # or route *14* onto the refusing F455.
    mac_d14_p = "00:03:50:bb:00:01"
    mac_d14_s = "00:03:50:bb:00:02"
    _ep2, primary_d14 = _make_gateway(
        hass,
        model="F461",
        mac=mac_d14_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es2, secondary_d14_f455 = _make_gateway(
        hass,
        model="F455",
        mac=mac_d14_s,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_d14_p,
            CONF_DELEGATED_WHOS: [14],
        },
    )
    secondary_d14_f455.is_connected = True
    assert secondary_d14_f455.supports_who14_commands is False
    assert primary_d14.supports_who14_commands is True
    assert primary_d14._delegated_target(OWNCommand("*14*0*05##")) is None


async def test_group2a_queued_live_brightness_refresh_preserves_self_heal(
    hass: HomeAssistant,
) -> None:
    """A second live coarse preset queued behind an in-flight Dim 1 refresh must still self-heal actuator_locked."""
    _entry, handler = _make_gateway(hass, model="F461")
    first_release = asyncio.Event()
    second_started = asyncio.Event()
    calls = 0

    async def _send_status(cmd: Any, **_kwargs: Any) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            await first_release.wait()
        else:
            second_started.set()
        return True

    handler.send_status_request = AsyncMock(side_effect=_send_status)
    dim = MyHOMELight(
        hass=hass,
        name="Dimmer 56",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="56",
        who="1",
        where="56",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim, "light.dim_56_queued")
    dim.handle_event(OWNEvent.parse("*#1*56*1*150*5##"))
    dim.handle_actuator_lock(True)
    assert dim.actuator_locked is True

    # Live coarse preset 1 starts Dim 1 refresh #1
    dim.handle_event(OWNEvent.parse("*1*6*56##"))
    await asyncio.sleep(0)
    assert dim._brightness_refresh_out is True

    # Live coarse preset 2 arrives while Dim 1 refresh #1 is still in flight
    dim.handle_event(OWNEvent.parse("*1*8*56##"))
    assert dim._brightness_refresh_again is True
    assert dim._brightness_refresh_again_from_live is True

    # Dim 1 reply #1 returns stale 50% (clears _brightness_refresh_from_live for #1)
    stale_reply = OWNEvent.parse("*#1*56*1*150*5##")
    stale_reply._from_status_request = True  # type: ignore[attr-defined]
    dim.handle_event(stale_reply)
    assert dim.actuator_locked is True

    # Finish refresh #1 -> queued refresh #2 starts with _brightness_refresh_from_live restored!
    first_release.set()
    await asyncio.wait_for(second_started.wait(), timeout=2.0)
    assert dim._brightness_refresh_from_live is True

    # Dim 1 reply #2 returns new 75% -> self-heals actuator_locked!
    new_reply = OWNEvent.parse("*#1*56*1*175*5##")
    new_reply._from_status_request = True  # type: ignore[attr-defined]
    dim.handle_event(new_reply)
    assert dim.actuator_locked is False
    if dim._brightness_refresh_task is not None:
        await dim._brightness_refresh_task


async def test_who14_audit_button_availability_and_multi_gw_delegation(
    hass: HomeAssistant,
) -> None:
    """WHO=14 Lock/Unlock buttons follow is_who_available(14), and _who14_secondary resolves precedence cleanly."""
    from custom_components.myhome.button import (
        DisableCommandButtonEntity,
        EnableCommandButtonEntity,
    )
    from custom_components.myhome.topology import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        ROLE_STANDBY,
        TOPOLOGY_SHARED,
    )

    # 1. Online F455 itself reports is_who_available(14) == False
    _ef455, gw_f455 = _make_gateway(hass, model="F455", mac="00:03:50:cc:00:01")
    gw_f455._available = True
    gw_f455.is_connected = True
    assert gw_f455.is_who_available(14) is False

    # 2. F461 primary offline + F455 standby online -> Lock/Unlock buttons become unavailable!
    mac_p = "00:03:50:cc:01:01"
    mac_s = "00:03:50:cc:01:02"
    _ep, pri_f461 = _make_gateway(
        hass,
        model="F461",
        mac=mac_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es, stb_f455 = _make_gateway(
        hass,
        model="F455",
        mac=mac_s,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: mac_p,
        },
    )
    pri_f461._available = True
    pri_f461.is_connected = True
    stb_f455._available = True
    stb_f455.is_connected = True
    dis_btn = DisableCommandButtonEntity(
        hass=hass,
        platform="button",
        name="Light 05",
        device_id="05",
        who="1",
        where="05",
        interface=None,
        manufacturer="BTicino",
        model="Actuator",
        gateway=pri_f461,
    )
    en_btn = EnableCommandButtonEntity(
        hass=hass,
        platform="button",
        name="Light 05",
        device_id="05",
        who="1",
        where="05",
        interface=None,
        manufacturer="BTicino",
        model="Actuator",
        gateway=pri_f461,
    )
    assert dis_btn.available is True
    assert en_btn.available is True

    pri_f461._available = False
    pri_f461.is_connected = False
    assert pri_f461.is_who_available(1) is True
    assert dis_btn.available is False
    assert en_btn.available is False

    # 3. Primary F455 + Secondary A (F455, WHO [1, 2]) + Secondary B (F461, WHO [14]):
    # explicit WHO 14 delegation takes precedence in BOTH supports_who14_commands and _delegated_target!
    mac_p3 = "00:03:50:cc:02:01"
    _ep3, pri3 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p3,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _ea, sec_a = _make_gateway(
        hass,
        model="F455",
        mac="00:03:50:cc:02:02",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p3,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    _eb, sec_b = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:cc:02:03",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p3,
            CONF_DELEGATED_WHOS: [14],
        },
    )
    pri3._available = False
    pri3.is_connected = False
    sec_a._available = True
    sec_a.is_connected = True
    sec_b._available = True
    sec_b.is_connected = True
    assert pri3.supports_who14_commands is True
    assert pri3._delegated_target(OWNCommand("*14*0*05##")) is sec_b
    assert pri3.is_who_available(14) is True

    # Offline explicit WHO 14 secondary returns None from _delegated_target and False from is_who_available(14)
    sec_b.is_connected = False
    sec_b._available = False
    assert pri3._delegated_target(OWNCommand("*14*0*05##")) is None
    pri3._available = True
    assert pri3.is_who_available(14) is False

    # 4. Split WHO 1 (F455) + WHO 2 (F461) prefers the WHO 14-capable F461 secondary
    mac_p4 = "00:03:50:cc:03:01"
    _ep4, pri4 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p4,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es4a, sec4_f455 = _make_gateway(
        hass,
        model="F455",
        mac="00:03:50:cc:03:02",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p4,
            CONF_DELEGATED_WHOS: [1],
        },
    )
    _es4b, sec4_f461 = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:cc:03:03",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p4,
            CONF_DELEGATED_WHOS: [2],
        },
    )
    sec4_f455._available = True
    sec4_f455.is_connected = True
    sec4_f461._available = True
    sec4_f461.is_connected = True
    assert pri4.supports_who14_commands is True
    assert pri4._delegated_target(OWNCommand("*14*0*05##")) is sec4_f461
    # When F461 secondary is offline, NEVER fall back to refusing F455
    sec4_f461.is_connected = False
    sec4_f461._available = False
    assert pri4._delegated_target(OWNCommand("*14*0*05##")) is None
    assert pri4.is_who_available(14) is False
    sec4_f455.is_connected = False
    assert pri4._delegated_target(OWNCommand("*14*0*05##")) is None

    # 5. Primary without native WHO 1/2 delegating only WHO 2 skips cand_who=1 and routes via WHO 2 secondary
    mac_p5 = "00:03:50:cc:04:01"
    _ep5, pri5 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p5,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es5, sec5 = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:cc:04:02",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p5,
            CONF_DELEGATED_WHOS: [2],
        },
    )
    pri5._profile_supports_who = lambda w: w == 4  # type: ignore[method-assign]
    sec5.is_connected = True
    sec5._available = True
    assert pri5._delegated_target(OWNCommand("*14*0*05##")) is sec5


async def test_who14_audit_button_boot_order_and_inband_model_guard(
    hass: HomeAssistant,
) -> None:
    """button.py skips destructive pruning when a delegated WHO=14 secondary is not yet loaded and reads supports_who14 dynamically."""
    from homeassistant.const import CONF_MAC
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.dispatcher import async_dispatcher_send
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import async_setup_entry as button_setup_entry
    from custom_components.myhome.const import DOMAIN
    from custom_components.myhome.topology import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        TOPOLOGY_SHARED,
    )

    mac_p = "00:03:50:dd:00:01"
    mac_s = "00:03:50:dd:00:02"
    entry_p, pri_f455 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    # Secondary F461 config entry exists in HA but has NOT finished loading yet (runtime_data=None)
    entry_s = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Sec",
        data={"host": "192.0.2.2", "port": 20000, "password": "12345", CONF_MAC: mac_s, "name": "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p,
            CONF_DELEGATED_WHOS: [1, 2],
        },
        unique_id=mac_s,
    )
    entry_s.add_to_hass(hass)
    entry_p.runtime_data.platforms["button"] = {}

    ent_reg = er.async_get(hass)
    btn_entry = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{mac_p}-1-05-disable", config_entry=entry_p
    )
    added: list[Any] = []
    await button_setup_entry(hass, entry_p, added.extend)
    # Existing button must NOT be wiped while the delegated F461 secondary is still booting!
    assert ent_reg.async_get(btn_entry.entity_id) is not None

    # Once a loaded F455 secondary takes WHO 1+2, _has_pending_who14_secondary is False and buttons prune
    mac_p2 = "00:03:50:dd:02:01"
    entry_p2, _pri2 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p2,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _entry_s2, _sec2 = _make_gateway(
        hass,
        model="F455",
        mac="00:03:50:dd:02:02",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p2,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    entry_p2.runtime_data.platforms["button"] = {}
    btn_entry2 = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{mac_p2}-1-05-disable", config_entry=entry_p2
    )
    await button_setup_entry(hass, entry_p2, [].extend)
    assert ent_reg.async_get(btn_entry2.entity_id) is None

    # In-band model correction: start as Generic (supports WHO 14), then correct to F455 ->
    # _async_new_device_listener evaluates supports_who14 dynamically and skips new lock buttons!
    mac_g = "00:03:50:dd:01:01"
    entry_g, gw_generic = _make_gateway(hass, model="Generic", mac=mac_g)
    entry_g.runtime_data.platforms["button"] = {}
    added_g: list[Any] = []
    await button_setup_entry(hass, entry_g, added_g.extend)
    added_g.clear()
    gw_generic.gateway.model_name = "F455"
    gw_generic.gateway.profile = None
    assert gw_generic.supports_who14_commands is False
    async_dispatcher_send(
        hass,
        f"myhome_new_device_{mac_g}",
        {"who": "1", "where": "06", "device_id": "06", "name": "Light 06"},
    )
    await hass.async_block_till_done()
    assert added_g == []


async def test_who14_audit_plain_inflight_poll_switch_peer_sweep_and_impulse_cover(
    hass: HomeAssistant,
) -> None:
    """Event-session replies to plain *#1*W## polls, peer sweeps on switch, impulse cover sweeps, and late Dim 1 reply #1 preserve actuator_locked."""
    from types import SimpleNamespace

    from custom_components.myhome.actuator_lock import who1_bus_gateways
    from custom_components.myhome.cover import MyHOMEImpulseCover

    assert who1_bus_gateways(None) == ()

    _entry, handler = _make_gateway(hass, model="F461", mac="00:03:50:ee:00:01")
    pool = SimpleNamespace(_in_flight_messages=[])
    handler._command_pool = pool

    # 1. Plain WHO=1 light: in-flight *#1*05## whose *1*0*05## reply arrives on event session
    light = MyHOMELight(
        hass=hass,
        name="Light 05",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="05",
        who="1",
        where="05",
        interface=None,
        dimmable=False,
        manufacturer="BTicino",
        model="Relay",
        gateway=handler,
    )
    _attach_live_entity(hass, light, "light.plain_05_poll")
    light.handle_event(OWNEvent.parse("*1*1*05##"))
    light.handle_actuator_lock(True)
    pool._in_flight_messages = [OWNCommand.parse("*#1*05##")]
    light.handle_event(OWNEvent.parse("*1*0*05##"))
    assert light.actuator_locked is True

    # 2. Fine dimmer: in-flight *#1*10## whose coarse preset *1*9*10## arrives on event session
    dim = MyHOMELight(
        hass=hass,
        name="Dimmer 10",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="10",
        who="1",
        where="10",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim, "light.dim_10_poll")
    dim.handle_event(OWNEvent.parse("*#1*10*1*150*5##"))
    dim.handle_actuator_lock(True)
    pool._in_flight_messages = [OWNCommand.parse("*#1*10##")]
    dim.handle_event(OWNEvent.parse("*1*9*10##"))
    assert dim._brightness_refresh_from_live is False
    assert dim.actuator_locked is True
    pool._in_flight_messages = []

    # 3. Late event-session stale Dim 1 reply #1 must NOT clear _brightness_refresh_from_live for queued Refresh #2
    first_release = asyncio.Event()
    second_started = asyncio.Event()
    calls = 0

    async def _send_status(cmd: Any, **_kwargs: Any) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            await first_release.wait()
        else:
            second_started.set()
            await asyncio.sleep(0.05)
        return True

    handler.send_status_request = AsyncMock(side_effect=_send_status)
    dim2 = MyHOMELight(
        hass=hass,
        name="Dimmer 57",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="57",
        who="1",
        where="57",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim2, "light.dim_57_late_stale")
    dim2.handle_event(OWNEvent.parse("*#1*57*1*150*5##"))
    dim2.handle_actuator_lock(True)
    dim2.handle_event(OWNEvent.parse("*1*6*57##"))
    await asyncio.sleep(0)
    dim2.handle_event(OWNEvent.parse("*1*8*57##"))
    first_release.set()
    await asyncio.wait_for(second_started.wait(), timeout=2.0)
    assert dim2._brightness_refresh_out is True
    assert dim2._brightness_refresh_from_live is True
    # Late stale event-session reply #1 (same 50%, _from_status_request=False) arrives while Refresh #2 is out
    dim2.handle_event(OWNEvent.parse("*#1*57*1*150*5##"))
    assert dim2._brightness_refresh_from_live is True
    assert dim2.actuator_locked is True
    # Refresh #2 real reply (75%, _from_status_request=True) self-heals actuator_locked
    real_reply = OWNEvent.parse("*#1*57*1*175*5##")
    real_reply._from_status_request = True  # type: ignore[attr-defined]
    dim2.handle_event(real_reply)
    assert dim2.actuator_locked is False
    if dim2._brightness_refresh_task is not None:
        await dim2._brightness_refresh_task

    # 4. MyHOMESwitch preserves actuator_locked on shared-bus peer sweep AND in-flight *#1*W##
    peer = SimpleNamespace(sweep_active=True, _command_pool=None)
    handler._get_standby_gateway = lambda: peer  # type: ignore[method-assign]
    sw = MyHOMESwitch(
        hass=hass,
        name="Switch 08",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="08",
        who="1",
        where="08",
        interface=None,
        device_class="switch",
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
    )
    _attach_live_entity(hass, sw, "switch.sw_08_peer")
    sw.handle_event(OWNEvent.parse("*1*0*08##"))
    sw.handle_actuator_lock(True)
    sw.handle_event(OWNEvent.parse("*1*1*08##"))
    assert sw.actuator_locked is True
    peer.sweep_active = False
    pool._in_flight_messages = [OWNCommand.parse("*#1*08##")]
    sw.handle_event(OWNEvent.parse("*1*0*08##"))
    assert sw.actuator_locked is True
    pool._in_flight_messages = []

    # 5. MyHOMEImpulseCover preserves actuator_locked on startup sweep / status poll
    imp = MyHOMEImpulseCover(
        hass=hass,
        name="Gate 09",
        entity_name=None,
        device_id="09",
        who="1",
        where="09",
        interface=None,
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
        travel_time=15.0,
        pulse_duration=1.0,
        min_cycle_time=1.0,
        pin_code=None,
        state_sensor=None,
        device_class="gate",
    )
    imp.entity_id = "cover.gate_09_poll"
    imp.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    imp.handle_actuator_lock(True)
    sweep_msg = OWNEvent.parse("*1*1*09##")
    sweep_msg._from_status_request = True  # type: ignore[attr-defined]
    imp.handle_event(sweep_msg)
    assert imp.actuator_locked is True
    # Live non-poll impulse event DOES self-heal lock
    imp.handle_event(OWNEvent.parse("*1*1*09##"))
    assert imp.actuator_locked is False


async def test_supports_who14_commands_with_pending_secondary_precedence(
    hass: HomeAssistant,
) -> None:
    """``supports_who14_commands`` honours pending (unloaded) secondaries with the same precedence as ``_who14_secondary``."""
    from custom_components.myhome.topology import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        TOPOLOGY_SHARED,
    )

    def _add_pending_secondary(
        *,
        model: str,
        mac: str,
        primary_mac: str,
        delegated: list[int],
    ) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "192.0.2.99",
                CONF_PORT: 20000,
                CONF_PASSWORD: "secret",
                CONF_MAC: mac,
                CONF_NAME: model,
            },
            options={
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: primary_mac,
                CONF_DELEGATED_WHOS: delegated,
            },
            unique_id=mac,
        )
        entry.add_to_hass(hass)
        return entry

    # 1. F455 primary + pending F461 secondary delegating [1, 2] -> True before secondary loads
    mac_p1 = "00:03:50:dd:01:01"
    _ep1, pri1 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p1,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _add_pending_secondary(model="F461", mac="00:03:50:dd:01:02", primary_mac=mac_p1, delegated=[1, 2])
    assert pri1.supports_who14_commands is True

    # 2. F455 primary + pending F455 secondary delegating [1, 2] -> False
    mac_p2 = "00:03:50:dd:02:01"
    _ep2, pri2 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p2,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _add_pending_secondary(model="F455", mac="00:03:50:dd:02:02", primary_mac=mac_p2, delegated=[1, 2])
    assert pri2.supports_who14_commands is False

    # 3. Stale pending [14] on refusing F455 must NOT shadow loaded capable [1, 2] F461 -> True
    mac_p3 = "00:03:50:dd:03:01"
    _ep3, pri3 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p3,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:dd:03:02",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p3,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    _add_pending_secondary(model="F455", mac="00:03:50:dd:03:03", primary_mac=mac_p3, delegated=[14])
    assert pri3.supports_who14_commands is True

    # 4. Explicit WHO=14 pending F461 beats loaded [1, 2] F455 -> True
    mac_p4 = "00:03:50:dd:04:01"
    _ep4, pri4 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p4,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _make_gateway(
        hass,
        model="F455",
        mac="00:03:50:dd:04:02",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p4,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    _add_pending_secondary(model="F461", mac="00:03:50:dd:04:03", primary_mac=mac_p4, delegated=[14])
    assert pri4.supports_who14_commands is True

    # 5. Split [1] loaded F455 + [2] pending F461 -> True (matches loaded preference for WHO 14-capable peer)
    mac_p5 = "00:03:50:dd:05:01"
    _ep5, pri5 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p5,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _make_gateway(
        hass,
        model="F455",
        mac="00:03:50:dd:05:02",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p5,
            CONF_DELEGATED_WHOS: [1],
        },
    )
    _add_pending_secondary(model="F461", mac="00:03:50:dd:05:03", primary_mac=mac_p5, delegated=[2])
    assert pri5.supports_who14_commands is True

    # 6. Refusing F455 primary + pending F461 secondary delegating [1] only or [22] -> True
    mac_p6 = "00:03:50:dd:06:01"
    _ep6, pri6 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p6,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _add_pending_secondary(model="F461", mac="00:03:50:dd:06:02", primary_mac=mac_p6, delegated=[1])
    assert pri6.supports_who14_commands is True

    mac_p7 = "00:03:50:dd:07:01"
    _ep7, pri7 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p7,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _add_pending_secondary(model="F461", mac="00:03:50:dd:07:02", primary_mac=mac_p7, delegated=[22])
    assert pri7.supports_who14_commands is True

    # 7. Refusing F455 primary + pending F450 secondary [22] -> False (F450 refuses WHO 14)
    mac_p8 = "00:03:50:dd:08:01"
    _ep8, pri8 = _make_gateway(
        hass,
        model="F455",
        mac=mac_p8,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _add_pending_secondary(model="F450", mac="00:03:50:dd:08:02", primary_mac=mac_p8, delegated=[22])
    assert pri8.supports_who14_commands is False


async def test_pr1032_review_fixes_impulse_cover_dim4_and_non_who1_secondary_sweep(
    hass: HomeAssistant,
) -> None:
    """Verify P1 #1 (impulse cover poll return) and P1 #2 (F418 Dim 4 poll reply + non-WHO=1 secondary sweep)."""
    from types import SimpleNamespace

    from custom_components.myhome.actuator_lock import who1_bus_gateways
    from custom_components.myhome.cover import MyHOMEImpulseCover
    from custom_components.myhome.topology import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        TOPOLOGY_SHARED,
    )

    mac_p = "00:03:50:f1:00:01"
    mac_s = "00:03:50:f1:00:02"
    _ep, handler = _make_gateway(
        hass,
        model="F461",
        mac=mac_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es, sec_who4 = _make_gateway(
        hass,
        model="F454",
        mac=mac_s,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p,
            CONF_DELEGATED_WHOS: [4],
        },
    )
    pool = SimpleNamespace(_in_flight_messages=[])
    handler._command_pool = pool

    # P1 #1: Impulse cover must return early on from_status_poll — no fake travel, no _relay_seen_at, no _access cancel
    imp = MyHOMEImpulseCover(
        hass=hass,
        name="Gate 22",
        entity_name=None,
        device_id="22",
        who="1",
        where="22",
        interface=None,
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
        travel_time=15.0,
        pulse_duration=1.0,
        min_cycle_time=1.0,
        pin_code=None,
        state_sensor=None,
        device_class="gate",
    )
    imp.entity_id = "cover.gate_22_poll_return"
    imp.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    imp._attr_is_closed = True
    imp._attr_is_opening = False
    imp._attr_is_closing = False
    access_mock = MagicMock()
    access_mock.cancel.return_value = True
    imp._access = access_mock
    imp.handle_actuator_lock(True)
    initial_relay_seen_at = imp._relay_seen_at

    poll_on = OWNEvent.parse("*1*1*22##")
    poll_on._from_status_request = True  # type: ignore[attr-defined]
    imp.handle_event(poll_on)
    assert imp.actuator_locked is True
    assert imp._relay_seen_at == initial_relay_seen_at
    assert imp._attr_is_opening is False
    assert imp._attr_is_closing is False
    assert imp._attr_is_closed is True
    access_mock.cancel.assert_not_called()
    access_mock.on_external_impulse.assert_not_called()

    # P1 #2a: OFF F418 Dimension 4 reply (*#1*56*4*100*2##) on *99*1## while *#1*56*1## or *#1*56## is in flight
    dim = MyHOMELight(
        hass=hass,
        name="Dimmer 56",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="56",
        who="1",
        where="56",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=handler,
    )
    _attach_live_entity(hass, dim, "light.dim_56_dim4")
    dim.handle_event(OWNEvent.parse("*#1*56*1*150*5##"))
    dim.handle_actuator_lock(True)
    for poll_frame in ("*#1*56*1##", "*#1*56##"):
        pool._in_flight_messages = [OWNCommand.parse(poll_frame)]
        dim.handle_event(OWNEvent.parse("*#1*56*4*100*2##"))
        assert dim.actuator_locked is True
    pool._in_flight_messages = []

    # P1 #2b: who1_bus_gateways includes non-WHO=1 shared-bus secondaries running sweep_bus
    assert sec_who4 in who1_bus_gateways(handler)
    sec_who4._active_sweeps = 1
    sw = MyHOMESwitch(
        hass=hass,
        name="Switch 25",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="25",
        who="1",
        where="25",
        interface=None,
        device_class="switch",
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
    )
    _attach_live_entity(hass, sw, "switch.sw_25_sec4_sweep")
    sw.handle_event(OWNEvent.parse("*1*0*25##"))
    sw.handle_actuator_lock(True)
    sw.handle_event(OWNEvent.parse("*1*1*25##"))
    assert sw.actuator_locked is True
    sec_who4._active_sweeps = 0

    # Live-hardware catch: locked WHO=2 MyHOMECover receiving *2*2*06## from *#1*0## / *#2*0## / *#2*06##
    # poll or sweep preserves actuator_locked=True and stays open (even inside echo window),
    # while a live non-poll *2*2*06## still self-heals actuator_locked=False.
    from custom_components.myhome.cover import MyHOMECover

    cov = MyHOMECover(
        hass=hass,
        name="Cover 06",
        entity_name=None,
        device_id="06",
        who="2",
        where="06",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="F411/2",
        gateway=handler,
        travel_time=15.0,
    )
    cov.entity_id = "cover.cover_06_poll_lock"
    cov.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    cov._attr_current_cover_position = 100
    cov._attr_is_closed = False
    cov.handle_actuator_lock(True)

    # 1. Reply during in-flight *#1*0## general sweep (SCS B1 00 13 00 elicits WHO=2 replies too!)
    pool._in_flight_messages = [OWNCommand.parse("*#1*0##")]
    cov._pending_cmd = "close"
    cov._echo_until = 1e12
    assert cov._handle_echo(OWNEvent.parse("*2*2*06##"), 0.0) is False
    cov.handle_event(OWNEvent.parse("*2*2*06##"))
    assert cov.actuator_locked is True
    assert cov.is_closing is False
    assert cov._attr_current_cover_position == 100
    cov._pending_cmd = None
    cov._echo_until = None
    pool._in_flight_messages = []

    # 2. Reply during non-WHO=2 secondary sweep_active=True
    sec_who4._active_sweeps = 1
    cov.handle_event(OWNEvent.parse("*2*2*06##"))
    assert cov.actuator_locked is True
    assert cov.is_closing is False
    sec_who4._active_sweeps = 0

    # 3. Live non-poll *2*2*06## still self-heals actuator_locked=False and starts closing
    cov.handle_event(OWNEvent.parse("*2*2*06##"))
    assert cov.actuator_locked is False
    assert cov.is_closing is True


async def test_pr1032_review_fixes_who14_topology_validation_and_delegation(
    hass: HomeAssistant,
) -> None:
    """Verify P1 #3: capable primary with refusing [1,2] secondary, partial/[22] secondary on F455 primary, and [14] validation."""
    from custom_components.myhome.topology import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        DELEGATABLE_WHOS,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        TOPOLOGY_SHARED,
        gateway_delegatable_whos,
        gateway_supported_whos,
        peer_handles_who,
        recommend_follower,
        validate_shared_bus_topology,
    )

    assert 14 in DELEGATABLE_WHOS
    assert 14 in gateway_delegatable_whos("F461")
    assert 14 in gateway_delegatable_whos("Generic")
    assert 14 not in gateway_delegatable_whos("F455")
    assert 14 not in gateway_delegatable_whos("F450")
    assert 14 not in gateway_supported_whos("F461")

    # Capable F461 primary delegating [1, 2] to refusing F455 secondary keeps WHO 14 locally!
    mac_a = "00:03:50:f2:00:01"
    mac_b = "00:03:50:f2:00:02"
    ep_a, pri_f461 = _make_gateway(
        hass,
        model="F461",
        mac=mac_a,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    es_b, sec_f455 = _make_gateway(
        hass,
        model="F455",
        mac=mac_b,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_a,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    pri_f461._available = True
    pri_f461.is_connected = True
    sec_f455._available = True
    sec_f455.is_connected = True
    assert peer_handles_who(sec_f455, 14) is False
    assert peer_handles_who(pri_f461, 14) is True
    assert peer_handles_who(object(), 14) is True
    assert pri_f461.supports_who14_commands is True
    assert pri_f461.is_who_available(14) is True
    assert pri_f461._delegated_target(OWNCommand("*14*0*05##")) is None

    # validate_shared_bus_topology rejects [14] on F455/F450 and accepts [14] on F461
    err_f455 = validate_shared_bus_topology(
        hass,
        es_b,
        {
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_a,
            CONF_DELEGATED_WHOS: [14],
        },
    )
    assert err_f455 == {CONF_DELEGATED_WHOS: "who_not_supported_by_gateway"}

    # Refusing F455 primary + capable F461 secondary with recommend_follower ({22}) or [1] only delegates WHO 14!
    mac_c = "00:03:50:f2:01:01"
    mac_d = "00:03:50:f2:01:02"
    ep_c, pri_f455 = _make_gateway(
        hass,
        model="F455",
        mac=mac_c,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    role_rec, whos_rec = recommend_follower(
        ep_c,
        MockConfigEntry(
            domain=DOMAIN,
            data={CONF_MAC: mac_d, CONF_NAME: "F461"},
            unique_id=mac_d,
        ),
    )
    assert role_rec == ROLE_SECONDARY and 22 in whos_rec and 14 not in whos_rec
    es_d, sec_f461 = _make_gateway(
        hass,
        model="F461",
        mac=mac_d,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_c,
            CONF_DELEGATED_WHOS: sorted(whos_rec),
        },
    )
    pri_f455._available = True
    pri_f455.is_connected = True
    sec_f461._available = True
    sec_f461.is_connected = True
    assert pri_f455.supports_who14_commands is True
    assert pri_f455.is_who_available(14) is True
    assert pri_f455._delegated_target(OWNCommand("*14*0*05##")) is sec_f461
    # Explicit [14] is accepted by validate_shared_bus_topology on F461
    err_f461 = validate_shared_bus_topology(
        hass,
        es_d,
        {
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_c,
            CONF_DELEGATED_WHOS: [14],
        },
    )
    assert err_f461 == {}

    # Refusing F455 primary + F461 secondary delegating [1] only
    mac_e = "00:03:50:f2:02:01"
    mac_f = "00:03:50:f2:02:02"
    _ep_e, pri_f455_p1 = _make_gateway(
        hass,
        model="F455",
        mac=mac_e,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es_f, sec_f461_p1 = _make_gateway(
        hass,
        model="F461",
        mac=mac_f,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_e,
            CONF_DELEGATED_WHOS: [1],
        },
    )
    sec_f461_p1.is_connected = True
    sec_f461_p1._available = True
    assert pri_f455_p1.supports_who14_commands is True
    assert pri_f455_p1._delegated_target(OWNCommand("*14*0*05##")) is sec_f461_p1


    # Refusing F455 primary + F461 warm standby (pending & loaded): standby does NOT serve WHO=14 while primary is up
    from custom_components.myhome.const import ROLE_STANDBY

    mac_g = "00:03:50:f2:03:01"
    mac_h = "00:03:50:f2:03:02"
    _ep_g, pri_f455_stb = _make_gateway(
        hass,
        model="F455",
        mac=mac_g,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    entry_stb_pending = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.0.2.50", CONF_PORT: 20000, CONF_PASSWORD: "x", CONF_MAC: mac_h, CONF_NAME: "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: mac_g,
        },
        unique_id=mac_h,
    )
    entry_stb_pending.add_to_hass(hass)
    assert pri_f455_stb.supports_who14_commands is False
    # Also verify loaded standby is skipped by _who14_secondary, and pending secondary lacking WHO 1/2 is skipped
    _es_h, stb_loaded = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:f2:03:03",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: mac_g,
        },
    )
    stb_loaded.is_connected = True
    assert pri_f455_stb._who14_secondary() is None
    mac_i = "00:03:50:f2:04:01"
    _ep_i, pri_f455_no12 = _make_gateway(
        hass,
        model="F455",
        mac=mac_i,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    entry_sec_no12 = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.0.2.51", CONF_PORT: 20000, CONF_PASSWORD: "x", CONF_MAC: "00:03:50:f2:04:02", CONF_NAME: "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_i,
            CONF_DELEGATED_WHOS: [4],
        },
        unique_id="00:03:50:f2:04:02",
    )
    entry_sec_no12.add_to_hass(hass)
    fake_profile = MagicMock()
    fake_profile.supports_who.return_value = False
    with patch("custom_components.myhome.topology._profile_and_model", return_value=(fake_profile, "F461")):
        assert pri_f455_no12.supports_who14_commands is False


async def test_pr1032_review_fixes_inband_model_prune_case_mac_options_reload_and_light_abort(
    hass: HomeAssistant,
) -> None:
    """Verify P2 #1 (in-band Generic->F455 prune), P2 #2 (options reload of LOADED primary), P3 #1 (light abort/remove), P3 #2 (case-insensitive MAC prune)."""
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome.button import async_setup_entry as button_setup_entry
    from custom_components.myhome.topology import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        TOPOLOGY_SHARED,
    )

    ent_reg = er.async_get(hass)

    # P3 #2: Case-insensitive MAC prefix pruning removes legacy uppercase-MAC Lock/Unlock buttons on F455
    mac_upper = "00:03:50:F3:00:01"
    entry_f455, _gw_f455 = _make_gateway(hass, model="F455", mac=mac_upper.lower())
    entry_f455.runtime_data.platforms["button"] = {}
    upper_dis = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{mac_upper}-1-05-disable", config_entry=entry_f455
    )
    upper_en = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{mac_upper}-1-05-enable", config_entry=entry_f455
    )
    await button_setup_entry(hass, entry_f455, [].extend)
    assert ent_reg.async_get(upper_dis.entity_id) is None
    assert ent_reg.async_get(upper_en.entity_id) is None

    # P2 #1: In-band Generic -> F455 via _apply_model prunes already-created Lock/Unlock buttons & refreshes availability
    mac_gen = "00:03:50:f3:01:01"
    entry_gen, gw_gen = _make_gateway(hass, model="Generic", mac=mac_gen)
    dis_gen = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{mac_gen.upper()}-1-07-disable", config_entry=entry_gen
    )
    en_gen = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{mac_gen}-2-06-enable", config_entry=entry_gen
    )
    gw_gen._notify_availability = MagicMock()  # type: ignore[method-assign]
    gw_gen._apply_model("F455")
    assert ent_reg.async_get(dis_gen.entity_id) is None
    assert ent_reg.async_get(en_gen.entity_id) is None
    gw_gen._notify_availability.assert_called()
    # Defensive no-op when config_entry is unset
    saved_entry = gw_gen.config_entry
    gw_gen.config_entry = None  # type: ignore[assignment]
    gw_gen._recheck_who14_buttons()
    gw_gen.config_entry = saved_entry

    # P2 #1b: In-band Generic secondary -> F455 under F455 primary prunes primary's stale buttons & refreshes primary availability
    mac_pri = "00:03:50:f3:02:01"
    mac_sec = "00:03:50:f3:02:02"
    entry_pri, gw_pri = _make_gateway(
        hass,
        model="F455",
        mac=mac_pri,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _entry_sec, gw_sec = _make_gateway(
        hass,
        model="Generic",
        mac=mac_sec,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_pri,
            CONF_DELEGATED_WHOS: [1, 2],
        },
    )
    pri_btn = ent_reg.async_get_or_create(
        "button", DOMAIN, f"{mac_pri}-1-05-disable", config_entry=entry_pri
    )
    gw_pri._notify_availability = MagicMock()  # type: ignore[method-assign]
    gw_sec._apply_model("F455")
    assert ent_reg.async_get(pri_btn.entity_id) is None
    gw_pri._notify_availability.assert_called()

    # P2 #2: Options Flow secondary edit schedules reload of LOADED primary when delegated_whos changes
    mac_opt_p = "00:03:50:f3:03:01"
    mac_opt_s = "00:03:50:f3:03:02"
    entry_opt_p = MockConfigEntry(
        domain=DOMAIN,
        title="F455 Primary",
        data={
            CONF_HOST: "192.0.2.11",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: mac_opt_p,
            CONF_NAME: "F455",
        },
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
        unique_id=mac_opt_p,
    )
    entry_opt_p.add_to_hass(hass)
    entry_opt_p.mock_state(hass, ConfigEntryState.LOADED)
    entry_opt_s = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Secondary",
        data={
            CONF_HOST: "192.0.2.12",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: mac_opt_s,
            CONF_NAME: "F461",
        },
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_opt_p,
            CONF_DELEGATED_WHOS: [22],
        },
        unique_id=mac_opt_s,
    )
    entry_opt_s.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_schedule_reload") as mock_reload:
        menu = await hass.config_entries.options.async_init(entry_opt_s.entry_id)
        result = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "user"})
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "address": "192.0.2.12",
                "name": "F461",
                "command_worker_count": 1,
                "generate_events": False,
                "transition_mode": "software_stepped",
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: mac_opt_p,
                CONF_DELEGATED_WHOS: ["14", "22"],
            },
        )
        assert result["type"] == "create_entry"
        assert entry_opt_p.entry_id in [c.args[0] for c in mock_reload.call_args_list]

    # P2 #2b: Onboarding a new secondary onto an already-LOADED primary schedules reload of primary
    from custom_components.myhome.config_flow import MyhomeFlowHandler

    flow = MyhomeFlowHandler()
    flow.hass = hass
    flow._pending_entry = (
        "F461 Joined",
        {
            CONF_HOST: "192.0.2.13",
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_MAC: "00:03:50:f3:03:03",
            CONF_NAME: "F461",
        },
        {},
    )
    with patch.object(hass.config_entries, "async_schedule_reload") as mock_onboard_reload:
        onboard_res = await flow.async_step_bus_topology(
            user_input={
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: mac_opt_p,
                CONF_DELEGATED_WHOS: ["18"],
            }
        )
        assert onboard_res["type"] == "create_entry"
        assert entry_opt_p.entry_id in [c.args[0] for c in mock_onboard_reload.call_args_list]

    # P3 #1: Aborting _async_brightness_refresh & async_will_remove_from_hass both clear _brightness_refresh_from_live
    _el, gw_l = _make_gateway(hass, model="F461", mac="00:03:50:f3:04:01")
    gw_l.send_status_request = AsyncMock(side_effect=RuntimeError("bus down"))
    dim_abort = MyHOMELight(
        hass=hass,
        name="Dimmer Abort",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="58",
        who="1",
        where="58",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=gw_l,
    )
    _attach_live_entity(hass, dim_abort, "light.dim_58_abort")
    dim_abort._brightness_refresh_from_live = True
    dim_abort._brightness_refresh_again_from_live = True
    ok = await dim_abort._async_brightness_refresh()
    assert ok is False
    assert dim_abort._brightness_refresh_from_live is False
    assert dim_abort._brightness_refresh_again_from_live is False

    dim_abort._brightness_refresh_from_live = True
    dim_abort._brightness_refresh_again = True
    await dim_abort.async_will_remove_from_hass()
    assert dim_abort._brightness_refresh_from_live is False
    assert dim_abort._brightness_refresh_again is False


async def test_pr1032_audit_post_ack_poll_windows_cover_impulse_and_tx_invalidation(
    hass: HomeAssistant,
) -> None:
    """Post-ACK *99*1## replies for list-collected WHO=2/WHO=1 polls and *#1*0## / *#1*0#4#II## preserve lock, while non-status TX clears stale poll windows."""
    from custom_components.myhome.cover import MyHOMECover, MyHOMEImpulseCover

    _ep, gw = _make_gateway(hass, model="F455", mac="00:03:50:f4:01:01")
    cov = MyHOMECover(
        hass=hass,
        name="Cover 06",
        entity_name=None,
        device_id="06",
        who="2",
        where="06",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="F411/2",
        gateway=gw,
        travel_time=15.0,
    )
    cov.entity_id = "cover.cover_06_post_ack"
    cov.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    cov._attr_current_cover_position = 100
    cov._attr_is_closed = False
    cov.handle_actuator_lock(True)

    cov_local = MyHOMECover(
        hass=hass,
        name="Cover 06 I01",
        entity_name=None,
        device_id="06#4#01",
        who="2",
        where="06",
        interface="01",
        advanced=False,
        manufacturer="BTicino",
        model="F411/2",
        gateway=gw,
        travel_time=15.0,
    )
    cov_local.entity_id = "cover.cover_06_i01_post_ack"
    cov_local.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    assert cov_local._cover_poll_targets_self(OWNCommand.parse("*#1*0#4#01##")) is True
    assert cov_local._cover_poll_targets_self(OWNCommand.parse("*#1*0#4#02##")) is False
    assert cov_local._cover_poll_targets_self(OWNCommand.parse("*1*1*0##")) is False
    assert cov_local._cover_poll_targets_self(OWNCommand.parse("*#1*06##")) is False
    assert cov_local._cover_poll_targets_self(OWNCommand.parse("*2*1*06##")) is False

    imp = MyHOMEImpulseCover(
        hass=hass,
        name="Gate 22",
        entity_name=None,
        device_id="22",
        who="1",
        where="22",
        interface=None,
        manufacturer="BTicino",
        model="F411/4",
        gateway=gw,
        travel_time=15.0,
        pulse_duration=1.0,
        min_cycle_time=1.0,
        pin_code=None,
        state_sensor=None,
        device_class="gate",
    )
    imp.entity_id = "cover.gate_22_post_ack"
    imp.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    imp._attr_is_closed = True
    imp._attr_is_opening = False
    imp._attr_is_closing = False
    imp.handle_actuator_lock(True)

    responses: list[Any] = [
        [OWNEvent.parse("*2*2*06##")],
        True,
        True,
        True,
        [OWNEvent.parse("*1*1*22##")],
        True,
    ]
    fake_session = MagicMock()
    fake_session.send = AsyncMock(side_effect=responses)
    fake_session.connect = AsyncMock(return_value=True)
    fake_session.close = AsyncMock()
    fake_session.last_error = None
    fake_session.is_connected = True
    gw._command_pool._event_session_ready.set()
    gw._command_pool._dispatch_command_responses = MagicMock()  # type: ignore[method-assign]

    with patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session):
        worker = asyncio.create_task(gw.sending_loop(0))
        try:
            # 1. *#2*06## returning a list still populates _recent_who2_polls
            fut = await gw._command_pool.send_status_request(OWNCommand.parse("*#2*06##"))
            await asyncio.wait_for(fut, timeout=2.0)
            await asyncio.sleep(0.01)
            cov.handle_event(OWNEvent.parse("*2*2*06##"))
            assert cov.actuator_locked is True and cov.is_closing is False

            # 2. Non-status WHO=2 command clears _recent_who2_polls so real actuation self-heals
            fut = await gw._command_pool.send(OWNCommand.parse("*2*2*06##"))
            await asyncio.wait_for(fut, timeout=2.0)
            await asyncio.sleep(0.01)
            assert not gw._command_pool._recent_who2_polls
            cov.handle_event(OWNEvent.parse("*2*2*06##"))
            assert cov.actuator_locked is False and cov.is_closing is True

            # 3. General *#1*0## and local-bus *#1*0#4#01## populate _recent_who2_polls too
            cov.handle_actuator_lock(True)
            cov._attr_is_closing = False
            fut = await gw._command_pool.send_status_request(OWNCommand.parse("*#1*0##"))
            await asyncio.wait_for(fut, timeout=2.0)
            await asyncio.sleep(0.01)
            cov.handle_event(OWNEvent.parse("*2*2*06##"))
            assert cov.actuator_locked is True and cov.is_closing is False

            fut = await gw._command_pool.send_status_request(OWNCommand.parse("*#1*0#4#01##"))
            await asyncio.wait_for(fut, timeout=2.0)
            await asyncio.sleep(0.01)
            assert any(
                str(sent) == "*#1*0#4#01##" for _ts, sent in gw._command_pool._recent_who2_polls
            )

            # 4. *#1*22## returning a list populates _recent_who1_polls so impulse cover ignores event copy
            fut = await gw._command_pool.send_status_request(OWNCommand.parse("*#1*22##"))
            await asyncio.wait_for(fut, timeout=2.0)
            await asyncio.sleep(0.01)
            imp.handle_event(OWNEvent.parse("*1*1*22##"))
            assert imp.actuator_locked is True and imp._attr_is_opening is False

            # 5. Non-status WHO=1 command clears _recent_who1_polls so real actuation self-heals
            fut = await gw._command_pool.send(OWNCommand.parse("*1*1*22##"))
            await asyncio.wait_for(fut, timeout=2.0)
            await asyncio.sleep(0.01)
            assert not gw._command_pool._recent_who1_polls
            imp.handle_event(OWNEvent.parse("*1*1*22##"))
            assert imp.actuator_locked is False
        finally:
            gw._command_pool.close()
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass


async def test_pr1032_audit_inbound_who14_secondary_and_tier3_routing_availability(
    hass: HomeAssistant,
) -> None:
    """Verify inbound WHO=14 on [14]/Tier-3 secondaries, multi-secondary availability parity, grace routing, and Tier-3 close_listener."""
    from custom_components.myhome.const import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        ROLE_STANDBY,
        TOPOLOGY_SHARED,
    )

    # 1. Inbound *14*0*05## on explicit [14] and Tier-3 [22] F461 secondaries reaches F450 primary's lock manager
    for delegated in ([14], [22]):
        mac_p = f"00:03:50:f5:{delegated[0]:02d}:01"
        mac_s = f"00:03:50:f5:{delegated[0]:02d}:02"
        _ep, pri_gw = _make_gateway(
            hass,
            model="F450",
            mac=mac_p,
            options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
        )
        _es, sec_gw = _make_gateway(
            hass,
            model="F461",
            mac=mac_s,
            options={
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: mac_p,
                CONF_DELEGATED_WHOS: delegated,
            },
        )
        sec_gw.is_connected = True
        sec_gw._available = True
        light = MyHOMELight(
            hass=hass,
            name="Light 05",
            entity_name=None,
            icon=None,
            icon_on=None,
            device_id="05",
            who="1",
            where="05",
            interface=None,
            dimmable=False,
            manufacturer="BTicino",
            model="F411",
            gateway=pri_gw,
        )
        light._publish_state = MagicMock()  # type: ignore[method-assign]
        pri_gw._actuator_locks.register(light)
        await sec_gw._process_message(OWNEvent.parse("*14*0*05##"))
        assert light.actuator_locked is True

    # Standby while primary is online stays inactive for inbound WHO=14
    mac_sb_p = "00:03:50:f5:30:01"
    mac_sb_s = "00:03:50:f5:30:02"
    _ep_sb, pri_sb = _make_gateway(
        hass,
        model="F461",
        mac=mac_sb_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es_sb, stb_gw = _make_gateway(
        hass,
        model="F461",
        mac=mac_sb_s,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: mac_sb_p,
        },
    )
    pri_sb.is_connected = True
    pri_sb._available = True
    stb_gw.is_connected = True
    stb_gw._available = True
    assert stb_gw._event_dispatcher._is_active_for_who14() is False

    # 2. Multi-secondary availability parity: offline F461 [1] + online MH202 [22] under F455 primary
    mac_m_p = "00:03:50:f5:40:01"
    _ep_m, pri_m = _make_gateway(
        hass,
        model="F455",
        mac=mac_m_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es_m1, sec_m1 = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:f5:40:02",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_m_p,
            CONF_DELEGATED_WHOS: [1],
        },
    )
    _es_m2, sec_m2 = _make_gateway(
        hass,
        model="MH202",
        mac="00:03:50:f5:40:03",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_m_p,
            CONF_DELEGATED_WHOS: [22],
        },
    )
    pri_m.is_connected = True
    pri_m._available = True
    sec_m1.is_connected = False
    sec_m1._available = False
    sec_m2.is_connected = True
    sec_m2._available = True
    assert pri_m._delegated_target(OWNCommand("*14*0*05##")) is sec_m2
    assert pri_m.is_who_available(14) is True

    # 3. Reconnect grace on secondary: refusing F455 primary queues WHO=14 on reconnecting F461 instead of sending to itself
    sec_m2.is_connected = False
    sec_m2._available = True
    assert pri_m.is_who_available(14) is True
    assert pri_m._delegated_target(OWNCommand("*14*0*05##")) is sec_m2

    # 4. close_listener() on Tier-3 secondary with delegated_whos=[] notifies primary.availability_signal
    mac_c_p = "00:03:50:f5:50:01"
    mac_c_s = "00:03:50:f5:50:02"
    _ep_c, pri_c = _make_gateway(
        hass,
        model="F455",
        mac=mac_c_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    _es_c, sec_c = _make_gateway(
        hass,
        model="F461",
        mac=mac_c_s,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_c_p,
            CONF_DELEGATED_WHOS: [],
        },
    )
    pri_c.is_connected = True
    pri_c._available = True
    sec_c.is_connected = True
    sec_c._available = True
    dispatched: list[str] = []
    with patch(
        "custom_components.myhome.gateway.async_dispatcher_send",
        side_effect=lambda _h, sig, *a: dispatched.append(sig),
    ):
        await sec_c.close_listener()
    assert pri_c.availability_signal in dispatched


async def test_pr1032_audit_light_brightness_refresh_from_live_poll_and_timeout(
    hass: HomeAssistant,
) -> None:
    """Poll-queued Read 2 must clear _brightness_refresh_from_live, and TimeoutError must disarm it."""
    _ep, gw = _make_gateway(hass, model="F461", mac="00:03:50:f6:01:01")
    dim = MyHOMELight(
        hass=hass,
        name="Dimmer 55",
        entity_name=None,
        icon=None,
        icon_on=None,
        device_id="55",
        who="1",
        where="55",
        interface=None,
        dimmable=True,
        manufacturer="BTicino",
        model="F418",
        gateway=gw,
    )
    _attach_live_entity(hass, dim, "light.dim_55_live_poll_leak")
    dim.handle_event(OWNEvent.parse("*#1*55*1*150*5##"))
    dim.handle_actuator_lock(True)

    read1_gate = asyncio.Event()
    calls = 0

    async def _status_req(_msg: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await read1_gate.wait()

    gw.send_status_request = AsyncMock(side_effect=_status_req)

    # Read 1 from live preset (*1*7*55##), Read 2 queued by poll (*1*8*55##)
    dim.handle_event(OWNEvent.parse("*1*7*55##"))
    assert dim._brightness_refresh_from_live is True
    poll_preset = OWNEvent.parse("*1*8*55##")
    poll_preset._from_status_request = True  # type: ignore[attr-defined]
    dim.handle_event(poll_preset)
    assert dim._brightness_refresh_again is True
    assert dim._brightness_refresh_again_from_live is False

    read1_gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert dim._brightness_refresh_from_live is False

    poll_dim1 = OWNEvent.parse("*#1*55*1*160*5##")
    poll_dim1._from_status_request = True  # type: ignore[attr-defined]
    dim.handle_event(poll_dim1)
    assert dim.actuator_locked is True

    # TimeoutError on a live refresh must clear _brightness_refresh_from_live
    gw.send_status_request = AsyncMock(side_effect=TimeoutError())
    dim._brightness_refresh_from_live = True
    dim._brightness_refresh_out = True
    await dim._async_brightness_refresh()
    assert dim._brightness_refresh_from_live is False
    poll_dim1_after = OWNEvent.parse("*#1*55*1*170*5##")
    poll_dim1_after._from_status_request = True  # type: ignore[attr-defined]
    dim.handle_event(poll_dim1_after)
    assert dim.actuator_locked is True


async def test_pr1032_audit_real_ha_secondary_lifecycle_model_change_disable_reenable_remove(
    hass: HomeAssistant,
) -> None:
    """Real HA lifecycle tests (no mocked reload): disabled/error pending skip, slow-unload model change, disable/re-enable, and remove."""
    from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome import async_unload_entry as myhome_unload_entry
    from custom_components.myhome.const import (
        CONF_BUS_TOPOLOGY,
        CONF_DELEGATED_WHOS,
        CONF_GATEWAY_ROLE,
        CONF_PRIMARY_GATEWAY,
        ROLE_PRIMARY,
        ROLE_SECONDARY,
        TOPOLOGY_SHARED,
    )

    # 1. Disabled and SETUP_ERROR secondaries are skipped by _has_pending_who14_secondary()
    mac_dis_p = "00:03:50:f7:00:01"
    _ep_d, pri_d = _make_gateway(
        hass,
        model="F455",
        mac=mac_dis_p,
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
    )
    sec_disabled = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Disabled",
        data={CONF_HOST: "192.0.2.2", CONF_PORT: 20000, CONF_PASSWORD: "12345", CONF_MAC: "00:03:50:f7:00:02", CONF_NAME: "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_dis_p,
            CONF_DELEGATED_WHOS: [22],
        },
        unique_id="00:03:50:f7:00:02",
        disabled_by=ConfigEntryDisabler.USER,
    )
    sec_disabled.add_to_hass(hass)
    sec_err = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Error",
        data={CONF_HOST: "192.0.2.3", CONF_PORT: 20000, CONF_PASSWORD: "12345", CONF_MAC: "00:03:50:f7:00:03", CONF_NAME: "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_dis_p,
            CONF_DELEGATED_WHOS: [18],
        },
        unique_id="00:03:50:f7:00:03",
    )
    sec_err.add_to_hass(hass)
    sec_err.mock_state(hass, ConfigEntryState.SETUP_ERROR)
    assert pri_d.supports_who14_commands is False

    # 2. Real HA lifecycle: F455 primary + F461 secondary with real setup/reload/disable/re-enable/remove
    mac_p = "00:03:50:f7:01:01"
    mac_s = "00:03:50:f7:01:02"
    pri = MockConfigEntry(
        domain=DOMAIN,
        title="F455 Gateway",
        data={CONF_HOST: "192.0.2.11", CONF_PORT: 20000, CONF_PASSWORD: "12345", CONF_MAC: mac_p, CONF_NAME: "F455"},
        options={CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED, CONF_GATEWAY_ROLE: ROLE_PRIMARY},
        unique_id=mac_p,
    )
    sec = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Gateway",
        data={CONF_HOST: "192.0.2.12", CONF_PORT: 20000, CONF_PASSWORD: "12345", CONF_MAC: mac_s, CONF_NAME: "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p,
            CONF_DELEGATED_WHOS: [22],
        },
        unique_id=mac_s,
    )
    pri.add_to_hass(hass)
    sec.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("cover", DOMAIN, f"{mac_p}-2-06", config_entry=pri)

    with patch.multiple(
        MyHOMEGatewayHandler,
        test=AsyncMock(return_value={"Success": True, "Message": "ok"}),
        listening_loop=AsyncMock(return_value=None),
        sending_loop=AsyncMock(return_value=None),
        initial_discovery=AsyncMock(return_value=None),
    ):
        await hass.config_entries.async_setup(pri.entry_id)
        await hass.async_block_till_done()
        if sec.state is ConfigEntryState.NOT_LOADED:
            await hass.config_entries.async_setup(sec.entry_id)
            await hass.async_block_till_done()
        assert ent_reg.async_get_entity_id("button", DOMAIN, f"{mac_p}-2-06-disable") is not None

        # 2a. Slow secondary unload (50 ms) during F461 -> F455 model change still prunes primary's stale buttons
        orig_stop = sec.runtime_data.expose_manager.async_stop

        async def _slow_stop() -> None:
            await asyncio.sleep(0.05)
            await orig_stop()

        sec.runtime_data.expose_manager.async_stop = _slow_stop  # type: ignore[method-assign]
        menu = await hass.config_entries.options.async_init(sec.entry_id)
        res = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "user"})
        res = await hass.config_entries.options.async_configure(
            res["flow_id"],
            user_input={
                "address": "192.0.2.12",
                "name": "F455",
                "command_worker_count": 1,
                "generate_events": False,
                "transition_mode": "software_stepped",
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: mac_p,
                CONF_DELEGATED_WHOS: ["1"],
            },
        )
        assert res["type"] == "create_entry"
        await hass.async_block_till_done()
        assert ent_reg.async_get_entity_id("button", DOMAIN, f"{mac_p}-2-06-disable") is None

        # 2b. Switch back to F461 -> primary reloads after sec unloads and recreates Lock/Unlock buttons
        menu = await hass.config_entries.options.async_init(sec.entry_id)
        res = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "user"})
        res = await hass.config_entries.options.async_configure(
            res["flow_id"],
            user_input={
                "address": "192.0.2.12",
                "name": "F461",
                "command_worker_count": 1,
                "generate_events": False,
                "transition_mode": "software_stepped",
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: mac_p,
                CONF_DELEGATED_WHOS: ["22"],
            },
        )
        assert res["type"] == "create_entry"
        await hass.async_block_till_done()
        assert ent_reg.async_get_entity_id("button", DOMAIN, f"{mac_p}-2-06-disable") is not None

        # 2c. Disabling secondary reloads primary and prunes buttons; re-enabling recreates them
        await hass.config_entries.async_set_disabled_by(sec.entry_id, ConfigEntryDisabler.USER)
        await hass.async_block_till_done()
        assert ent_reg.async_get_entity_id("button", DOMAIN, f"{mac_p}-2-06-disable") is None

        await hass.config_entries.async_set_disabled_by(sec.entry_id, None)
        await hass.async_block_till_done()
        assert ent_reg.async_get_entity_id("button", DOMAIN, f"{mac_p}-2-06-disable") is not None

        # 2d. Removing secondary reloads primary and prunes buttons
        await hass.config_entries.async_remove(sec.entry_id)
        await hass.async_block_till_done()
        assert ent_reg.async_get_entity_id("button", DOMAIN, f"{mac_p}-2-06-disable") is None

    # 3. Unloading a disabled secondary with missing runtime_data still triggers affected primary reload
    sec_no_rt = MockConfigEntry(
        domain=DOMAIN,
        title="F461 NoRT",
        data={CONF_HOST: "192.0.2.19", CONF_PORT: 20000, CONF_PASSWORD: "12345", CONF_MAC: "00:03:50:f7:01:09", CONF_NAME: "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: mac_p,
            CONF_DELEGATED_WHOS: [14],
        },
        unique_id="00:03:50:f7:01:09",
        disabled_by=ConfigEntryDisabler.USER,
    )
    sec_no_rt.add_to_hass(hass)
    sec_no_rt.runtime_data = None  # type: ignore[assignment]
    with (
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)),
        patch.object(hass.config_entries, "async_schedule_reload") as mock_sched,
    ):
        assert await myhome_unload_entry(hass, sec_no_rt) is True
        mock_sched.assert_called_once_with(pri.entry_id)


def test_prune_who14_lock_buttons_handles_uninitialized_entity_registry_and_remote_blocked_who14() -> None:
    """Cross-PR regressions (#1032 + #1039): uninitialized EntityRegistry & remote_blocked_who on WHO 14."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome.button import prune_who14_lock_buttons
    from custom_components.myhome.topology import peer_handles_who

    # 1. prune_who14_lock_buttons must return 0 cleanly when er.async_get(hass) lacks .entities
    #    (reproduced when WHO=1013 identifies F450 on a partial hass before entity_registry loads).
    entry = SimpleNamespace(entry_id="entry-f450", data={CONF_MAC: "00:03:50:f8:00:01"})
    gw_f450 = SimpleNamespace(mac="00:03:50:f8:00:01", supports_who14_commands=False)
    for bad_registry in (SimpleNamespace(), SimpleNamespace(entities=None)):
        with patch.object(er, "async_get", return_value=bad_registry):
            assert prune_who14_lock_buttons(MagicMock(), entry, gw_f450) == 0

    # 2. peer_handles_who(peer, 14) enforces remote_blocked_who (e.g. F460 over LAN in #1039)
    #    without mutating MagicMock peers, while allowing loopback / non-blocked peers.
    f460_like_profile = SimpleNamespace(remote_blocked_who=(0, 1, 2, 4, 9, 14, 15, 18, 22, 29))
    peer_lan_effective = SimpleNamespace(
        _effective_profile=lambda: f460_like_profile,
        _profile_supports_who=lambda w: False,
        _own_supports_who14_commands=True,
    )
    assert peer_handles_who(peer_lan_effective, 14) is False

    peer_lan_direct = SimpleNamespace(
        gateway=SimpleNamespace(profile=f460_like_profile),
        _profile_supports_who=None,
        profile_supports_who=lambda w: False,
        _own_supports_who14_commands=True,
    )
    assert peer_handles_who(peer_lan_direct, 14) is False

    peer_loopback = SimpleNamespace(
        _effective_profile=lambda: f460_like_profile,
        _profile_supports_who=lambda w: True,
        _own_supports_who14_commands=True,
    )
    assert peer_handles_who(peer_loopback, 14) is True

    # MagicMock peer without _effective_profile / gateway must not synthesize those attributes
    mock_peer = MagicMock()
    mock_peer._own_supports_who14_commands = False
    assert peer_handles_who(mock_peer, 14) is False
    assert "_effective_profile" not in mock_peer.__dict__
    assert "gateway" not in mock_peer.__dict__


def test_recheck_who14_buttons_clears_flag_and_failover_respects_peer_handles_who14(
    hass: HomeAssistant,
) -> None:
    """PR #1032 regressions: in-band prune clears _who14_buttons_enabled and _failover_target uses peer_handles_who."""
    from custom_components.myhome.identity import GatewayIdentityMixin
    from custom_components.myhome.topology import GatewayTopologyMixin

    pri_entry = SimpleNamespace(entry_id="pri-e", data={CONF_MAC: "00:03:50:aa:00:01"})
    sec_entry = SimpleNamespace(entry_id="sec-e", data={CONF_MAC: "00:03:50:aa:00:02"})
    pri_gw = SimpleNamespace(
        hass=hass,
        config_entry=pri_entry,
        mac="00:03:50:aa:00:01",
        supports_who14_commands=False,
        _who14_buttons_enabled=True,
        _notify_availability=MagicMock(),
    )
    sec_gw = SimpleNamespace(
        hass=hass,
        config_entry=sec_entry,
        mac="00:03:50:aa:00:02",
        supports_who14_commands=False,
        _own_supports_who14_commands=False,
        _who14_buttons_enabled=True,
        is_follower=True,
        _get_primary_gateway=lambda: pri_gw,
        _notify_availability=MagicMock(),
    )
    with patch("custom_components.myhome.button.prune_who14_lock_buttons", return_value=2):
        GatewayIdentityMixin._recheck_who14_buttons(sec_gw)
    assert sec_gw._who14_buttons_enabled is False
    assert pri_gw._who14_buttons_enabled is False

    # _failover_target must reject a standby blocked on WHO=14 via peer_handles_who
    blocked_standby = SimpleNamespace(
        is_connected=True,
        log_id="[f460-lan]",
        supports_who14_commands=True,
        _own_supports_who14_commands=True,
        _effective_profile=lambda: SimpleNamespace(remote_blocked_who=(14,)),
        _profile_supports_who=lambda w: w in (1, 2),
    )
    primary = SimpleNamespace(
        is_connected=False,
        log_id="[pri]",
        _get_standby_gateway=lambda: blocked_standby,
        _evaluate_failover=MagicMock(),
    )
    assert GatewayTopologyMixin._failover_target(primary, SimpleNamespace(who=14)) is None

