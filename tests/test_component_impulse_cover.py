"""Tests for MyHOME impulse cover platform (gates, garage doors, impulse relays WHO=1)."""
import asyncio
import logging
import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.cover import (
    CoverDeviceClass,
)
from homeassistant.const import (
    CONF_MAC,
    CONF_NAME,
    STATE_OFF,
    STATE_ON,
    Platform,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from OWNd.message import (
    OWNEvent,
    OWNLightingCommand,
    OWNMessage,
)
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_fire_time_changed_exact,
    async_mock_service,
)

from custom_components.myhome.access_policy import (
    AccessConfig,
    AccessDenied,
    Effect,
    Intent,
    PulseOutcome,
    RemoteClose,
)
from custom_components.myhome.const import (
    CONF_ACCESS,
    CONF_ALLOWED_USERS,
    CONF_APPROVERS,
    CONF_BUS_INTERFACE,
    CONF_DEVICE_CLASS,
    CONF_MIN_CYCLE_TIME,
    CONF_PIN_CODE,
    CONF_PLATFORMS,
    CONF_PULSE_DURATION,
    CONF_TRAVEL_TIME,
    CONF_TYPE,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    TYPE_IMPULSE_RELAY,
)
from custom_components.myhome.cover import (
    PLATFORM,
    MyHOMEImpulseCover,
    async_setup_entry,
)
from custom_components.myhome.cover import async_setup_entry as add_covers
from custom_components.myhome.light import async_setup_entry as add_lights
from tests.conftest import attach_runtime
from tests.test_access_policy import SENSOR, _approve_action, _config, _press, _user


@pytest.fixture(autouse=True)
def _no_off_retry_delay(monkeypatch):
    monkeypatch.setattr("custom_components.myhome.cover.OFF_RETRY_DELAY", 0.0)


PULSE_FRAME = "*1*18*22##" if hasattr(OWNLightingCommand, "switch_on_timed") else "*1*1*22##"


@pytest.fixture
def mock_gateway():
    gw = MagicMock()
    gw.mac = "00:03:50:00:88:88"
    gw.unique_id = "00:03:50:00:88:88"
    gw.log_id = "[Test Gateway]"
    gw.device_registry_id = "mock_gw_dev_id"
    gw.available = True
    gw.availability_signal = "myhome_gateway_availability_000350008888"
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    return gw


async def test_impulse_cover_setup_restores_and_configures(hass: HomeAssistant, mock_gateway):
    """Test setup of WHO=1 impulse covers from YAML and entity registry (rejecting removed stale registry entries per H-5)."""
    mac = mock_gateway.mac
    hass.data = {
        DOMAIN: {
            mac: {
                "entity": mock_gateway,
                CONF_PLATFORMS: {
                    PLATFORM: {
                        "1-21": {
                            CONF_WHERE: "21",
                            CONF_WHO: "1",
                            CONF_NAME: "Side Gate",
                            CONF_DEVICE_CLASS: CoverDeviceClass.GATE,
                            CONF_TYPE: TYPE_IMPULSE_RELAY,
                        },
                        "1-22": {
                            CONF_WHERE: "22",
                            CONF_WHO: "1",
                            CONF_NAME: "Entrance Gate",
                            CONF_DEVICE_CLASS: CoverDeviceClass.GATE,
                            CONF_TYPE: TYPE_IMPULSE_RELAY,
                            CONF_TRAVEL_TIME: 20,
                            CONF_PULSE_DURATION: 0.5,
                            CONF_MIN_CYCLE_TIME: 5.0,
                            CONF_PIN_CODE: "1234",
                            CONF_ACCESS: {CONF_ALLOWED_USERS: ["u1"], CONF_APPROVERS: {"u1": "notify.mobile_app_phone"}},
                        },
                    }
                },
            }
        }
    }

    config_entry = MagicMock()
    config_entry.data = {CONF_MAC: mac}
    config_entry.entry_id = "cover_test_entry"

    mock_er = MagicMock()
    reg_1 = MagicMock()
    reg_1.domain = Platform.COVER
    reg_1.unique_id = f"{mac}-1-21"
    reg_removed = MagicMock()  # removed from myhome.yaml: must not resurrect without its access policy (H-5)
    reg_removed.domain = Platform.COVER
    reg_removed.unique_id = f"{mac}-1-29"

    with (
        patch("homeassistant.helpers.entity_registry.async_get", return_value=mock_er),
        patch("homeassistant.helpers.entity_registry.async_entries_for_config_entry", return_value=[reg_1, reg_removed]),
    ):
        added_entities = []

        def fake_add_entities(entities):
            added_entities.extend(entities)

        attach_runtime(hass, config_entry)
        await async_setup_entry(hass, config_entry, fake_add_entities)

        # 1 restored (where=21) + 1 configured from YAML (where=22); removed (where=29) pruned
        impulse_entities = [e for e in added_entities if isinstance(e, MyHOMEImpulseCover)]
        assert len(impulse_entities) == 2
        assert not any(e._where == "29" for e in impulse_entities)
        mock_er.async_remove.assert_any_call(reg_removed.entity_id)
        gate = next(e for e in impulse_entities if e._where == "22")
        assert gate._device_name == "Entrance Gate"
        assert gate.device_class == CoverDeviceClass.GATE
        assert gate.extra_state_attributes["pin_protected"] is True
        assert gate.assumed_state is True


@pytest.fixture
def impulse_gate(hass: HomeAssistant, mock_gateway):
    """Create an impulse gate entity."""
    with patch("custom_components.myhome.myhome_device.Entity.__init__", return_value=None):
        cover = MyHOMEImpulseCover(
            hass=hass,
            name="Driveway Gate",
            entity_name=None,
            device_id="22",
            who="1",
            where="22",
            interface=None,
            device_class=CoverDeviceClass.GATE,
            travel_time=10.0,
            pulse_duration=0.5,
            min_cycle_time=2.0,
            pin_code="1234",
            state_sensor=None,
            manufacturer="BTicino",
            model="Impulse Cover",
            gateway=mock_gateway,
            access_config={},
        )
        cover.hass = hass
        cover.entity_id = "cover.driveway_gate"
        cover.async_write_ha_state = MagicMock()
        yield cover
        if cover._pulse_off_cancel is not None:
            cover._pulse_off_cancel()
            cover._pulse_off_cancel = None
        if cover._travel_timer_cancel is not None:
            cover._travel_timer_cancel()
            cover._travel_timer_cancel = None


async def test_impulse_cover_open_and_close_cycle(hass: HomeAssistant, impulse_gate, mock_gateway):
    """Test full open and close cycle with 500ms auto-reset pulse and travel time."""
    # 1. Pulse open
    assert await impulse_gate._async_pulse(Intent.OPEN, Effect.OPEN) is PulseOutcome.CONFIRMED

    # Hardware-timed WHAT 18 command sent immediately (actuator shuts off after 0.5s);
    # OWNd releases without the builder send a plain ON and switch it off in software.
    assert mock_gateway.send.call_count == 1
    on_cmd = mock_gateway.send.call_args[0][0]
    assert isinstance(on_cmd, OWNLightingCommand)
    assert str(on_cmd) == PULSE_FRAME
    assert impulse_gate.is_opening is True
    assert impulse_gate.is_closed is False

    # 2. Advance time to complete travel (10s)
    future = dt_util.utcnow() + timedelta(seconds=11.0)
    async_fire_time_changed(hass, future)
    await hass.async_block_till_done()

    assert impulse_gate.is_opening is False
    assert impulse_gate.is_closed is False

    # 3. Pulse close
    mock_gateway.send.reset_mock()
    impulse_gate._last_pulse_time = -9999.0
    assert await impulse_gate._async_pulse(Intent.CLOSE, Effect.MAY_CLOSE) is PulseOutcome.CONFIRMED

    assert mock_gateway.send.call_count == 1
    on_cmd = mock_gateway.send.call_args[0][0]
    assert str(on_cmd) == PULSE_FRAME
    assert impulse_gate.is_closing is True

    # Finish closing travel (10s)
    future = dt_util.utcnow() + timedelta(seconds=11.0)
    async_fire_time_changed(hass, future)
    await hass.async_block_till_done()

    assert impulse_gate.is_closing is False
    assert impulse_gate.is_closed is True


async def test_impulse_cover_access_control_flow(hass: HomeAssistant, impulse_gate):
    """Test access policy integration: human context required and cancellation."""
    # Automated calls without user context are strictly rejected
    with pytest.raises(AccessDenied, match="automations, scripts and integrations may not operate"):
        await impulse_gate.async_open_cover()

    with pytest.raises(AccessDenied, match="automations, scripts and integrations may not operate"):
        await impulse_gate.async_close_cover()

    with pytest.raises(AccessDenied, match="automations, scripts and integrations may not operate"):
        await impulse_gate.async_stop_cover()

    # With authorized user context, creates pending approval request
    user = await hass.auth.async_create_user("Alice")
    hass.states.async_set("person.alice", "home", {"user_id": user.id})
    async_mock_service(hass, "notify", "mobile_app_phone")
    impulse_gate._access.config = AccessConfig(
        allowed_users=(user.id,),
        approvers={user.id: "notify.mobile_app_phone"},
        remote_close=RemoteClose.AT_HOME,
        safety_devices_verified=dt_util.now().date(),
        pin_code="1234",
    )
    impulse_gate._context = Context(user_id=user.id)

    await impulse_gate.async_open_cover()
    assert impulse_gate.extra_state_attributes["access_phase"] == "pending_approval"

    # Cancel request via entity service method
    await impulse_gate.async_cancel_request()
    assert impulse_gate.extra_state_attributes["access_phase"] == "idle"

    # Acknowledge fault when there is no fault raises AccessDenied
    with pytest.raises(AccessDenied, match="there is no fault to acknowledge"):
        await impulse_gate.async_acknowledge_fault()

    await impulse_gate._access.async_shutdown()


async def test_impulse_cover_deadband_lockout(hass: HomeAssistant, impulse_gate, mock_gateway):
    """Test that commands sent within min_cycle_time are dropped."""
    # First pulse succeeds
    assert await impulse_gate._async_pulse(Intent.OPEN, Effect.OPEN) is PulseOutcome.CONFIRMED
    assert mock_gateway.send.call_count == 1

    # Second pulse 0.5s later (within 2.0s deadband) is dropped
    assert await impulse_gate._async_pulse(Intent.OPEN, Effect.OPEN) is PulseOutcome.NOT_SENT
    assert mock_gateway.send.call_count == 1


async def test_impulse_cover_stop(hass: HomeAssistant, impulse_gate, mock_gateway):
    """Test stop command cancels transit timer."""
    await impulse_gate._async_pulse(Intent.OPEN, Effect.OPEN)
    assert impulse_gate.is_opening is True

    # Advance time to auto-reset relay pulse
    future = dt_util.utcnow() + timedelta(seconds=0.6)
    async_fire_time_changed(hass, future)
    await hass.async_block_till_done()

    # Reset last pulse time so stop is not blocked by deadband lockout
    impulse_gate._last_pulse_time = -9999.0
    await impulse_gate._async_pulse(Intent.STOP, Effect.MAY_CLOSE)
    assert impulse_gate.is_opening is False
    assert impulse_gate.is_closing is False


async def test_impulse_cover_state_sensor_binding(hass: HomeAssistant, mock_gateway):
    """Test binding to a physical contact sensor (e.g. Risco door contact)."""
    with patch("custom_components.myhome.myhome_device.Entity.__init__", return_value=None):
        cover = MyHOMEImpulseCover(
            hass=hass,
            name="Garage Door",
            entity_name=None,
            device_id="21",
            who="1",
            where="21",
            interface=None,
            device_class=CoverDeviceClass.GARAGE,
            travel_time=15.0,
            pulse_duration=0.5,
            min_cycle_time=1.0,
            pin_code=None,
            state_sensor="binary_sensor.garage_door_contact",
            manufacturer="BTicino",
            model="Impulse Cover",
            gateway=mock_gateway,
        )
        cover.hass = hass
        cover.entity_id = "cover.garage_door"
        cover.async_write_ha_state = MagicMock()

        try:
            # Set initial sensor state: off (closed)
            hass.states.async_set("binary_sensor.garage_door_contact", STATE_OFF)
            await cover.async_added_to_hass()

            assert cover.assumed_state is False
            assert cover.is_closed is True

            # Pulsing open
            assert await cover._async_pulse(Intent.OPEN, Effect.OPEN) is PulseOutcome.CONFIRMED
            assert mock_gateway.send.call_count == 1
            assert cover.is_opening is True
            assert cover.is_closed is False

            # Reset mock for sensor updates
            mock_gateway.send.reset_mock()

            # Sensor state updates to on (not closed): cover stays opening until travel completes
            hass.states.async_set("binary_sensor.garage_door_contact", STATE_ON)
            await hass.async_block_till_done()
            assert cover.is_closed is False
            assert cover.is_opening is True

            # Sensor state updates to off (closed)
            hass.states.async_set("binary_sensor.garage_door_contact", STATE_OFF)
            await hass.async_block_till_done()
            assert cover.is_closed is True
            assert cover.is_opening is False
        finally:
            await cover.async_will_remove_from_hass()


def test_impulse_cover_bus_event_handling(hass: HomeAssistant, impulse_gate):
    """Test handling bus frames from physical wall button presses."""
    # Frame with what=0 (e.g. 5-minute delayed timer expiring) must be ignored
    off_event = OWNEvent.parse("*1*0*22##")
    impulse_gate.handle_event(off_event)
    assert impulse_gate.is_opening is False
    assert impulse_gate.is_closing is False

    # Translation frames are ignored
    translation_event = MagicMock()
    translation_event.is_translation = True
    impulse_gate.handle_event(translation_event)
    assert impulse_gate.is_opening is False

    # External wall press frame *1*1*22## triggers opening when closed
    impulse_gate._attr_is_closed = True
    on_event = OWNEvent.parse("*1*1*22##")
    impulse_gate.handle_event(on_event)
    assert impulse_gate.is_opening is True
    assert impulse_gate.is_closed is False

    # Complete opening travel time
    future = dt_util.utcnow() + timedelta(seconds=11.0)
    async_fire_time_changed(hass, future)
    assert impulse_gate.is_opening is False
    assert impulse_gate.is_closed is False

    # Echo window ignores frames within 1.0s of sending pulse
    impulse_gate._last_pulse_time = 999999999.0
    impulse_gate.handle_event(on_event)
    assert impulse_gate.is_closing is False

    # Reset last pulse time: next press starts closing
    impulse_gate._last_pulse_time = -9999.0
    impulse_gate.handle_event(on_event)
    assert impulse_gate.is_closing is True

    # Complete closing travel time
    future = dt_util.utcnow() + timedelta(seconds=11.0)
    async_fire_time_changed(hass, future)
    assert impulse_gate.is_closing is False
    assert impulse_gate.is_closed is True


async def test_impulse_cover_deadband_rejections_and_cleanup(hass: HomeAssistant, impulse_gate, mock_gateway):
    """Test the deadband drop of a close, and cleanup on removal (a stop is not refused: tests/test_pr_986_impulse_review.py)."""
    # Custom duration (1.0s) uses software off timer and removal fail-safe
    impulse_gate._pulse_duration = 1.0

    # Send open pulse
    assert await impulse_gate._async_pulse(Intent.OPEN, Effect.OPEN) is PulseOutcome.CONFIRMED
    assert impulse_gate.is_opening is True

    # Closing immediately rejected by deadband
    assert await impulse_gate._async_pulse(Intent.CLOSE, Effect.MAY_CLOSE) is PulseOutcome.NOT_SENT
    assert impulse_gate.is_opening is True

    # Call async_will_remove_from_hass with pending timers
    assert impulse_gate._pulse_off_cancel is not None
    assert impulse_gate._travel_timer_cancel is not None
    mock_gateway.send.reset_mock()
    await impulse_gate.async_will_remove_from_hass()
    assert impulse_gate._pulse_off_cancel is None
    assert impulse_gate._travel_timer_cancel is None
    # Removal while software pulse is active sends OFF to avoid stuck relay
    assert mock_gateway.send.call_count == 1
    assert str(mock_gateway.send.call_args[0][0]) == "*1*0*22##"


async def test_impulse_cover_additional_branches(hass: HomeAssistant, mock_gateway, impulse_gate):
    """Cover interface attribute, unknown contact state, duplicate pulse-off, and external bus stop."""
    # 1. Interface attribute on cover with interface (cover.py:1349)
    cover_with_iface = MyHOMEImpulseCover(
        hass=hass,
        name="Side Gate",
        entity_name="Side Gate",
        device_id="1-22-01",
        who="1",
        where="22",
        interface="01",
        device_class=CoverDeviceClass.GATE,
        travel_time=10.0,
        pulse_duration=0.5,
        min_cycle_time=2.0,
        pin_code=None,
        state_sensor=None,
        manufacturer="BTicino",
        model="Gate",
        gateway=mock_gateway,
    )
    assert cover_with_iface.extra_state_attributes.get("interface") == "01"

    # 2. Unknown contact sensor state -> None (cover.py:1391)
    impulse_gate._handle_sensor_update("unknown")
    assert impulse_gate.is_closed is None

    # 3. Duplicate impulse cancels pending pulse-off timer (cover.py:1417-1418)
    impulse_gate._pulse_duration = 1.0
    impulse_gate._min_cycle_time = 0.0
    await impulse_gate._async_send_impulse(Intent.OPEN)
    assert impulse_gate._pulse_off_cancel is not None
    await impulse_gate._async_send_impulse(Intent.OPEN)
    assert impulse_gate._pulse_off_cancel is not None

    # 4. Bus event outside echo window while access has pending request cancels access (cover.py:1501)
    user = await hass.auth.async_create_user("Bob")
    hass.states.async_set("person.bob", "home", {"user_id": user.id})
    async_mock_service(hass, "notify", "mobile_app_phone")
    impulse_gate._access.config = AccessConfig(
        allowed_users=(user.id,),
        approvers={user.id: "notify.mobile_app_phone"},
        remote_close=RemoteClose.AT_HOME,
        safety_devices_verified=dt_util.now().date(),
        pin_code="1234",
    )
    impulse_gate._context = Context(user_id=user.id)
    await impulse_gate.async_open_cover()
    assert impulse_gate.extra_state_attributes["access_phase"] == "pending_approval"

    # Advance time beyond echo window
    impulse_gate._last_pulse_time = time.monotonic() - 5.0
    msg = OWNEvent.parse("*1*1*22##")
    impulse_gate.handle_event(msg)
    assert impulse_gate.extra_state_attributes["access_phase"] == "idle"

    # 5. External pulse while opening stops travel timer on cover without sensor (cover.py:1520-1521)
    blind_cover = MyHOMEImpulseCover(
        hass=hass,
        name="Sensorless Gate",
        entity_name="Sensorless Gate",
        device_id="1-23",
        who="1",
        where="23",
        interface=None,
        device_class=CoverDeviceClass.GATE,
        travel_time=10.0,
        pulse_duration=0.5,
        min_cycle_time=0.0,
        pin_code=None,
        state_sensor=None,
        manufacturer="BTicino",
        model="Gate",
        gateway=mock_gateway,
    )
    blind_cover._attr_is_closed = True
    blind_cover._last_pulse_time = time.monotonic() - 5.0
    msg = OWNEvent.parse("*1*1*23##")
    blind_cover.handle_event(msg)
    assert blind_cover.is_opening is True

    # Second external pulse while opening stops it
    blind_cover._last_pulse_time = time.monotonic() - 5.0
    blind_cover.handle_event(msg)
    assert blind_cover.is_opening is False
    assert blind_cover._travel_timer_cancel is None


async def test_impulse_cover_build_invalid_device_class(hass: HomeAssistant, mock_gateway):
    """Cover fallback to CoverDeviceClass.GATE when invalid device_class provided (cover.py:187-188)."""
    from custom_components.myhome.cover import async_setup_entry
    from tests.conftest import attach_runtime

    mac = mock_gateway.mac
    hass.data.setdefault(DOMAIN, {})[mac] = {
        "entity": mock_gateway,
        CONF_PLATFORMS: {
            "cover": {
                "24": {
                    "who": "1",
                    "where": "24",
                    "device_class": "completely_invalid_class",
                    "name": "Invalid Class Gate",
                }
            }
        },
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": mac}
    config_entry.entry_id = "test_entry_invalid_class"
    added = []

    attach_runtime(hass, config_entry)
    await async_setup_entry(hass, config_entry, added.extend)
    assert len(added) == 1
    assert added[0].device_class == CoverDeviceClass.GATE


async def test_impulse_cover_gateway_write_failure(hass: HomeAssistant, impulse_gate, mock_gateway):
    """Test that a gateway write failure returns False and does not crash or claim executed."""
    mock_gateway.send.side_effect = RuntimeError("Socket disconnected")
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.NOT_SENT


async def test_impulse_cover_custom_pulse_duration_cycle(hass: HomeAssistant, impulse_gate, mock_gateway):
    """Test custom pulse duration (e.g. 1.5s) uses confirmed ON write and timed OFF."""
    impulse_gate._pulse_duration = 1.5
    mock_gateway.send.reset_mock()

    assert await impulse_gate._async_pulse(Intent.OPEN, Effect.OPEN) is PulseOutcome.CONFIRMED
    assert mock_gateway.send.call_count == 1
    assert str(mock_gateway.send.call_args[0][0]) == "*1*1*22##"

    # Before 1.5s, no OFF sent yet
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=0.8))
    await hass.async_block_till_done()
    assert mock_gateway.send.call_count == 1

    # After 1.5s, OFF sent
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=1.6))
    await hass.async_block_till_done()
    assert mock_gateway.send.call_count == 2
    assert str(mock_gateway.send.call_args[0][0]) == "*1*0*22##"


async def test_impulse_cover_confirmed_write_future_and_off_failure(hass: HomeAssistant, impulse_gate, mock_gateway):
    """Test write_fut await paths and exception handling in timed OFF and removal."""
    # 1. WHAT 18 with awaitable write_fut

    fut = asyncio.Future()
    fut.set_result(0.05)
    mock_gateway.send.return_value = fut
    impulse_gate._pulse_duration = 0.5
    impulse_gate._last_pulse_time = 0.0
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.CONFIRMED
    assert fut.done()

    # 2. Custom duration with awaitable write_fut and OFF failure handling
    fut_on = asyncio.Future()
    fut_on.set_result(0.05)
    mock_gateway.send.side_effect = None
    mock_gateway.send.return_value = fut_on
    impulse_gate._pulse_duration = 1.0
    impulse_gate._last_pulse_time = 0.0
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.CONFIRMED

    # When OFF is scheduled, test success with awaitable future
    fut_off_timed = asyncio.Future()
    fut_off_timed.set_result(0.05)
    mock_gateway.send.return_value = fut_off_timed
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=1.2))
    await hass.async_block_till_done()
    assert fut_off_timed.done()
    assert impulse_gate._pulse_off_cancel is None

    # Test error handling in _send_off
    impulse_gate._last_pulse_time = 0.0
    mock_gateway.send.return_value = fut_on
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.CONFIRMED
    mock_gateway.send.side_effect = RuntimeError("OFF send error")
    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=1.2))
    await hass.async_block_till_done()
    assert impulse_gate._pulse_off_cancel is None


    # 3. Removal fail-safe with awaitable write_fut and exception handling
    fut_off = asyncio.Future()
    fut_off.set_result(0.05)
    mock_gateway.send.side_effect = None
    mock_gateway.send.return_value = fut_off
    impulse_gate._pulse_off_cancel = MagicMock()
    await impulse_gate.async_will_remove_from_hass()
    assert fut_off.done()

    mock_gateway.send.side_effect = RuntimeError("Removal send error")
    impulse_gate._pulse_off_cancel = MagicMock()
    await impulse_gate.async_will_remove_from_hass()






async def test_impulse_cover_pulse_falls_back_without_timed_on(hass: HomeAssistant, impulse_gate, mock_gateway, monkeypatch):
    """Released OWNd 2.0.0b10 has no OWNLightingCommand.switch_on_timed: ON, then OFF after the pulse."""
    monkeypatch.delattr(OWNLightingCommand, "switch_on_timed", raising=False)

    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.CONFIRMED
    assert [str(call.args[0]) for call in mock_gateway.send.call_args_list] == ["*1*1*22##"]

    async_fire_time_changed_exact(hass, dt_util.utcnow() + timedelta(seconds=0.6))
    await hass.async_block_till_done()
    assert [str(call.args[0]) for call in mock_gateway.send.call_args_list] == ["*1*1*22##", "*1*0*22##"]


async def test_impulse_cover_failed_send_does_not_start_deadband(hass: HomeAssistant, impulse_gate, mock_gateway):
    """A pulse that never reached the bus must not lock the user out for min_cycle_time."""
    mock_gateway.send.side_effect = RuntimeError("Socket disconnected")
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.NOT_SENT
    assert impulse_gate._last_pulse_time == -1e9

    mock_gateway.send.side_effect = None
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.CONFIRMED
    assert impulse_gate._last_pulse_time > 0

    # The confirmed pulse does start it
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.NOT_SENT


async def test_impulse_cover_failed_awaited_write_does_not_start_deadband(hass: HomeAssistant, impulse_gate, mock_gateway):
    """The write future failing (timeout) counts as a failed send, too."""
    fut = asyncio.get_running_loop().create_future()
    fut.set_exception(TimeoutError("no ACK"))
    mock_gateway.send.return_value = fut
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.UNCONFIRMED
    assert impulse_gate._last_pulse_time == -1e9


async def test_impulse_cover_in_flight_pulse_blocks_second_request_and_echo(hass: HomeAssistant, impulse_gate, mock_gateway):
    """While the write is pending a second request is dropped and the echo is not a wall button."""
    release = asyncio.Event()

    async def slow_send(cmd, *args, **kwargs):
        await release.wait()

    mock_gateway.send.side_effect = slow_send
    first = asyncio.create_task(impulse_gate._async_send_impulse(Intent.OPEN))
    await asyncio.sleep(0)
    assert impulse_gate._pulse_in_flight is True

    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.NOT_SENT

    impulse_gate._attr_is_closed = True
    impulse_gate.handle_event(OWNEvent.parse("*1*1*22##"))
    assert impulse_gate.is_opening is False

    release.set()
    assert await first is PulseOutcome.CONFIRMED
    assert impulse_gate._pulse_in_flight is False


def test_impulse_cover_wall_button_log_says_the_gate_already_moved(impulse_gate, caplog):
    """A wall button press starts the gate; only Home Assistant's own request is dropped."""
    impulse_gate._access.cancel = MagicMock(return_value=True)
    with caplog.at_level("INFO"):
        impulse_gate.handle_event(OWNEvent.parse("*1*1*22##"))
    impulse_gate._access.cancel.assert_called_once()
    assert "already been actuated" in caplog.text


def _pulses(gateway) -> int:
    """Frames that start a pulse; the OFF that ends a software pulse on older OWNd is not one."""
    return sum(1 for c in gateway.send.call_args_list if not str(c[0][0]).startswith("*1*0*"))


@pytest.fixture
def direct_gate(hass: HomeAssistant, mock_gateway):
    """An impulse gate without an `access:` block: a plain hardware interface."""
    built = []

    def build(state_sensor=None):
        with patch("custom_components.myhome.myhome_device.Entity.__init__", return_value=None):
            cover = MyHOMEImpulseCover(
                hass=hass,
                name="Garage",
                entity_name=None,
                device_id="24",
                who="1",
                where="24",
                interface=None,
                device_class=CoverDeviceClass.GARAGE,
                travel_time=10.0,
                pulse_duration=0.5,
                min_cycle_time=1.0,  # the smallest value `validate.cover_schema` accepts
                pin_code=None,
                state_sensor=state_sensor,
                manufacturer="BTicino",
                model="Impulse Cover",
                gateway=mock_gateway,
            )
        cover.hass = hass
        cover.entity_id = "cover.garage"
        cover.async_write_ha_state = MagicMock()
        built.append(cover)
        return cover

    yield build
    for cover in built:
        cover._cancel_travel_timer()
        if cover._pulse_off_cancel is not None:
            cover._pulse_off_cancel()


async def test_direct_cover_needs_no_approval_and_no_user(hass: HomeAssistant, direct_gate, mock_gateway):
    """Without `access:` a dashboard, button or automation pulses the relay at once."""
    cover = direct_gate()
    assert cover._access is None
    assert "access_phase" not in cover.extra_state_attributes

    await cover.async_open_cover()
    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list][-1] == PULSE_FRAME.replace("22", "24")
    assert cover.is_opening is True

    await cover.async_stop_cover()
    assert _pulses(mock_gateway) == 2
    assert cover.is_opening is False

    cover._last_pulse_time -= 2.0  # past the deadband
    await cover.async_close_cover()
    assert _pulses(mock_gateway) == 3
    assert cover.is_closing is True


async def test_direct_cover_with_sensor_skips_a_pulse_that_would_undo_the_request(
    hass: HomeAssistant, direct_gate, mock_gateway
):
    """Open on an open door and close on a closed door send nothing; STOP of a door that may move is sent."""
    cover = direct_gate(state_sensor="binary_sensor.garage_contact")
    cover._handle_sensor_update(STATE_OFF)  # closed
    await cover.async_close_cover()
    assert _pulses(mock_gateway) == 0

    await cover.async_open_cover()
    assert _pulses(mock_gateway) == 1

    cover._handle_sensor_update(STATE_ON)  # open
    await cover.async_open_cover()
    assert _pulses(mock_gateway) == 1
    await cover.async_stop_cover()
    assert _pulses(mock_gateway) == 2
    cover._last_pulse_time -= 2.0  # past the deadband
    await cover.async_close_cover()
    assert _pulses(mock_gateway) == 3


async def test_direct_cover_reports_a_dropped_pulse(hass: HomeAssistant, direct_gate, mock_gateway):
    """A pulse inside the deadband or a failed write is an error, not a silent no-op."""
    cover = direct_gate()
    cover._min_cycle_time = 5.0
    await cover.async_open_cover()
    with pytest.raises(HomeAssistantError, match="pulse was not sent"):
        await cover.async_open_cover()


async def test_direct_cover_has_no_policy_services(hass: HomeAssistant, direct_gate):
    """Cancelling a request or acknowledging a fault only makes sense with `access:`."""
    cover = direct_gate()
    with pytest.raises(HomeAssistantError, match="no `access:` policy") as cancel_err:
        await cover.async_cancel_request()
    assert cancel_err.value.translation_domain == DOMAIN
    assert cancel_err.value.translation_key == "impulse_no_access_policy_cancel"
    assert cancel_err.value.translation_placeholders == {"name": cover._display_name}
    with pytest.raises(HomeAssistantError, match="no `access:` policy") as fault_err:
        await cover.async_acknowledge_fault()
    assert fault_err.value.translation_domain == DOMAIN
    assert fault_err.value.translation_key == "impulse_no_access_policy_fault"
    assert fault_err.value.translation_placeholders == {"name": cover._display_name}
    cover.handle_event(OWNEvent.parse("*1*1*24##"))  # a wall button works without a policy
    await cover.async_will_remove_from_hass()


async def test_stop_of_a_supervised_gate_is_immediate_while_it_moves(hass: HomeAssistant, impulse_gate, mock_gateway):
    """With `access:`, STOP of a moving gate does not wait for a phone."""
    from custom_components.myhome.access_policy import Phase

    impulse_gate._access.phase = Phase.MONITORING
    await impulse_gate.async_stop_cover()
    assert mock_gateway.send.call_count == 1
    assert impulse_gate.extra_state_attributes["access_phase"] == "idle"


async def test_latched_fault_is_restored_after_a_restart(hass: HomeAssistant, impulse_gate, caplog):
    """The fault attribute of the last state (or extra_restore_state_data when saved unavailable) re-latches the fault."""
    from homeassistant.core import State
    from homeassistant.helpers.restore_state import RestoredExtraData

    assert impulse_gate.extra_restore_state_data is None
    last = MagicMock()
    last.state = "closed"
    last.attributes = {"fault_reason": "did not close: possible obstacle or reversal"}
    with (
        patch.object(MyHOMEImpulseCover, "async_get_last_state", AsyncMock(return_value=last)),
        patch("custom_components.myhome.cover.MyHOMEEntity.async_added_to_hass", AsyncMock()),
    ):
        await impulse_gate.async_added_to_hass()
    assert impulse_gate.extra_state_attributes["access_phase"] == "fault"
    assert impulse_gate.extra_state_attributes["fault_reason"] == "did not close: possible obstacle or reversal"
    stored_extra = impulse_gate.extra_restore_state_data
    assert stored_extra is not None
    assert stored_extra.as_dict() == {"fault_reason": "did not close: possible obstacle or reversal"}

    # Saved while the gateway was unreachable (attributes stripped by HA): extra_restore_state_data preserves the fault.
    impulse_gate._access.fault_reason = None
    with (
        patch.object(
            MyHOMEImpulseCover,
            "async_get_last_state",
            AsyncMock(return_value=State("cover.main_gate", "unavailable", {})),
        ),
        patch.object(
            MyHOMEImpulseCover,
            "async_get_last_extra_data",
            AsyncMock(return_value=RestoredExtraData(stored_extra.as_dict())),
        ),
        patch("custom_components.myhome.cover.MyHOMEEntity.async_added_to_hass", AsyncMock()),
    ):
        await impulse_gate.async_added_to_hass()
    assert impulse_gate.extra_state_attributes["access_phase"] == "fault"
    assert impulse_gate.extra_state_attributes["fault_reason"] == "did not close: possible obstacle or reversal"

    # Acknowledged fault saved while reachable (fault_reason=None) is never re-latched from stale extra data,
    # and a missing restore cache on async_get_last_extra_data does not raise.
    impulse_gate._access.fault_reason = None
    with (
        patch.object(
            MyHOMEImpulseCover,
            "async_get_last_state",
            AsyncMock(return_value=State("cover.main_gate", "closed", {"fault_reason": None})),
        ),
        patch.object(
            MyHOMEImpulseCover,
            "async_get_last_extra_data",
            AsyncMock(return_value=RestoredExtraData(stored_extra.as_dict())),
        ),
        patch("custom_components.myhome.cover.MyHOMEEntity.async_added_to_hass", AsyncMock()),
    ):
        await impulse_gate.async_added_to_hass()
    assert impulse_gate.extra_state_attributes["fault_reason"] is None

    caplog.clear()
    with (
        caplog.at_level(logging.WARNING),
        patch.object(
            MyHOMEImpulseCover,
            "async_get_last_state",
            AsyncMock(return_value=State("cover.main_gate", "unavailable", {})),
        ),
        patch.object(
            MyHOMEImpulseCover,
            "async_get_last_extra_data",
            AsyncMock(side_effect=RuntimeError("no restore cache")),
        ),
        patch("custom_components.myhome.cover.MyHOMEEntity.async_added_to_hass", AsyncMock()),
    ):
        await impulse_gate.async_added_to_hass()
    assert impulse_gate.extra_state_attributes["fault_reason"] is None
    assert "extra restore data" in caplog.text
    assert "no restore cache" in caplog.text

    # Corrupt extra_data.as_dict() logs a warning without preventing _state_sensor listener registration.
    caplog.clear()
    corrupt_extra = MagicMock()
    corrupt_extra.as_dict.side_effect = ValueError("corrupt cache")
    hass.states.async_set("binary_sensor.gate_contact", STATE_OFF)
    impulse_gate._state_sensor = "binary_sensor.gate_contact"
    impulse_gate.async_on_remove = MagicMock()
    try:
        with (
            caplog.at_level(logging.WARNING),
            patch.object(
                MyHOMEImpulseCover,
                "async_get_last_state",
                AsyncMock(return_value=State("cover.main_gate", "unavailable", {})),
            ),
            patch.object(
                MyHOMEImpulseCover,
                "async_get_last_extra_data",
                AsyncMock(return_value=corrupt_extra),
            ),
            patch("custom_components.myhome.cover.MyHOMEEntity.async_added_to_hass", AsyncMock()),
        ):
            await impulse_gate.async_added_to_hass()
        assert impulse_gate.extra_state_attributes["fault_reason"] is None
        assert "corrupt cache" in caplog.text
        assert impulse_gate.async_on_remove.called
        assert impulse_gate.is_closed is True
    finally:
        impulse_gate._state_sensor = None

    with (
        patch.object(MyHOMEImpulseCover, "async_get_last_state", AsyncMock(return_value=None)),
        patch("custom_components.myhome.cover.MyHOMEEntity.async_added_to_hass", AsyncMock()),
    ):
        impulse_gate._access.fault_reason = None
        await impulse_gate.async_added_to_hass()
    assert impulse_gate.extra_state_attributes["fault_reason"] is None


async def test_lost_off_is_retried_and_blocks_the_next_pulse(hass: HomeAssistant, impulse_gate, mock_gateway, monkeypatch):
    """A software OFF that never reaches the bus is retried, and the relay is released before the next pulse."""
    monkeypatch.delattr(OWNLightingCommand, "switch_on_timed", raising=False)
    impulse_gate._min_cycle_time = 0.0
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.CONFIRMED
    assert impulse_gate._off_pending is True

    mock_gateway.send.reset_mock()
    mock_gateway.send.side_effect = RuntimeError("bus down")
    assert await impulse_gate._async_send_off() is False
    assert mock_gateway.send.call_count == 3  # OFF_ATTEMPTS
    assert impulse_gate._off_pending is True

    # The next command first tries to release the relay and does not stack another ON on it.
    mock_gateway.send.reset_mock()
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.NOT_SENT
    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == ["*1*0*22##"] * 3

    # Once the bus is back the OFF goes out first, then the new pulse.
    mock_gateway.send.reset_mock()
    mock_gateway.send.side_effect = None
    assert await impulse_gate._async_send_impulse(Intent.OPEN) is PulseOutcome.CONFIRMED
    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == ["*1*0*22##", "*1*1*22##"]
    impulse_gate._pulse_off_cancel()

    # A removal with the OFF still owed delivers it.
    mock_gateway.send.reset_mock()
    impulse_gate._pulse_off_cancel = None
    await impulse_gate.async_will_remove_from_hass()
    assert str(mock_gateway.send.call_args[0][0]) == "*1*0*22##"
    assert impulse_gate._off_pending is False


async def test_cross_class_cover_service_guards(hass: HomeAssistant, impulse_gate, mock_gateway):
    """Impulse covers reject shutter calibration services and shutters reject impulse access services (C-2)."""
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.myhome.cover import MyHOMECover

    with pytest.raises(ServiceValidationError, match="only supported on WHO=2 covers") as err:
        await impulse_gate.async_calibrate()
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "impulse_calibration_unsupported"
    assert err.value.translation_placeholders == {"name": impulse_gate._display_name}
    with pytest.raises(ServiceValidationError, match="only supported on WHO=2 covers") as err:
        await impulse_gate.async_stop_calibration()
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "impulse_calibration_unsupported"
    assert err.value.translation_placeholders == {"name": impulse_gate._display_name}
    with pytest.raises(ServiceValidationError, match="only supported on WHO=2 covers") as err:
        await impulse_gate.async_set_travel_time(travel_time=20.0)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "impulse_set_travel_time_unsupported"
    assert err.value.translation_placeholders == {"name": impulse_gate._display_name}
    with pytest.raises(ServiceValidationError, match="only supported on WHO=2 covers") as err:
        await impulse_gate.async_reset_travel_time()
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "impulse_reset_travel_time_unsupported"
    assert err.value.translation_placeholders == {"name": impulse_gate._display_name}

    with patch("custom_components.myhome.myhome_device.Entity.__init__", return_value=None):
        shutter = MyHOMECover(
            hass=hass,
            name="Shutter",
            entity_name=None,
            device_id="12",
            who="2",
            where="12",
            interface=None,
            advanced=False,
            manufacturer="BTicino",
            model="Shutter",
            gateway=mock_gateway,
        )
    shutter.entity_id = "cover.shutter_12"
    with pytest.raises(ServiceValidationError, match="only supported on impulse covers") as err:
        await shutter.async_cancel_request()
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "cover_cancel_request_impulse_only"
    assert err.value.translation_placeholders == {"name": shutter._display_name}
    with pytest.raises(ServiceValidationError, match="only supported on impulse covers") as err:
        await shutter.async_acknowledge_fault()
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "cover_acknowledge_fault_impulse_only"
    assert err.value.translation_placeholders == {"name": shutter._display_name}


async def test_direct_cover_opposite_direction_stops_and_wall_button_stops_closing(
    hass: HomeAssistant, direct_gate, impulse_gate, mock_gateway, caplog
):
    """Calling close while opening (or open while closing) on a direct cover stops it (H-6)."""
    from custom_components.myhome.access_policy import Phase

    cover = direct_gate(state_sensor="binary_sensor.garage_contact")
    cover._handle_sensor_update(STATE_OFF)

    await cover.async_open_cover()
    assert cover.is_opening is True
    cover._handle_sensor_update(STATE_ON)
    assert cover.is_opening is True  # C-3: stays opening when contact lifts

    # Opposite command while opening converts to STOP
    await cover.async_close_cover()
    assert cover.is_opening is False
    assert cover.is_closing is False

    # Now start closing, then call open_cover while closing -> converts to STOP
    cover._last_pulse_time -= 2.0  # past the deadband
    await cover.async_close_cover()
    assert cover.is_closing is True
    await cover.async_open_cover()
    assert cover.is_closing is False
    assert cover.is_opening is False

    # Wall button press while closing on a sensorless cover stops closing
    sensorless = direct_gate()
    sensorless._attr_is_closed = False
    sensorless._attr_is_closing = True
    sensorless.handle_event(OWNEvent.parse("*1*1*24##"))
    assert sensorless.is_closing is False
    assert sensorless.is_opening is False

    # Wall button press during supervised Phase.MONITORING ends supervision (H-4)
    impulse_gate._access.phase = Phase.MONITORING
    with caplog.at_level("INFO"):
        impulse_gate.handle_event(OWNEvent.parse("*1*1*22##"))
    assert impulse_gate._access.phase is Phase.IDLE
    assert "supervision ended" in caplog.text


async def test_f422_sub_bus_impulse_cover_does_not_swallow_local_light_or_cover(hass: HomeAssistant, mock_gateway):
    """An impulse cover at 71#4#01 does not suppress a local light at 71 or cross-route bus frames (H-2)."""
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    from custom_components.myhome.light import async_setup_entry as async_setup_light_entry
    from tests.conftest import attach_runtime

    mac = mock_gateway.mac
    hass.data.setdefault("myhome", {})[mac] = {
        "entity": mock_gateway,
        "platforms": {
            "cover": {
                "1-71#4#01": {
                    "who": "1",
                    "where": "71",
                    "interface": "01",
                    "name": "Sub-bus Gate",
                    "manufacturer": None,
                    "model": None,
                },
                "2-80": {
                    "who": "2",
                    "where": "80",
                    "name": "Shutter 80",
                    "manufacturer": None,
                    "model": None,
                },
            },
            "light": {
                "1-71": {"who": "1", "where": "71", "name": "Local Light 71"},
            },
        },
    }
    entry = MagicMock()
    entry.data = {"mac": mac}
    entry.entry_id = "sub_bus_cover_entry"
    attach_runtime(hass, entry)

    covers = []
    lights = []
    cov_reg = MagicMock(domain="cover", unique_id=f"{mac}-1-71#4#01", has_entity_name=True, name=None)
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=[cov_reg]),
        patch("custom_components.myhome.discovery.er.async_get"),
    ):
        await async_setup_light_entry(hass, entry, lights.extend)
        await async_setup_entry(hass, entry, covers.extend)

    assert len(lights) == 1
    assert lights[0]._where == "71"
    sub_gate = next(c for c in covers if isinstance(c, MyHOMEImpulseCover))
    shutter = next(c for c in covers if not isinstance(c, MyHOMEImpulseCover))
    assert sub_gate._manufacturer == "BTicino"
    assert sub_gate._model == "Impulse Cover"
    assert shutter._manufacturer == "BTicino"
    assert shutter._model == "Shutter / Cover"

    for ent in (*lights, *covers):
        ent.hass = hass
        ent.async_write_ha_state = MagicMock()
        ent.async_schedule_update_ha_state = MagicMock()

    # Local light frame *1*1*71## turns on the local light and does NOT actuate sub_gate
    sub_gate._attr_is_closed = True
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*1*1*71##"))
    assert lights[0].is_on is True
    assert sub_gate.is_opening is False

    # Sub-bus frame *1*1*71#4#01## routes to sub_gate via light.route_foreign
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNEvent.parse("*1*1*71#4#01##"))
    assert sub_gate.is_opening is True

    sub_gate._cancel_travel_timer()
    await sub_gate.async_will_remove_from_hass()


@pytest.mark.parametrize("light_first", [True, False])
async def test_stale_impulse_cover_registry_entry_is_pruned_and_does_not_block_yaml_light(
    hass: HomeAssistant, mock_gateway, light_first: bool
):
    """Removing a WHO=1 impulse cover from myhome.yaml prunes its registry row and lets light reuse the address."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.light import async_setup_entry as add_lights

    mac = mock_gateway.mac
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: mac},
        options={"ignored_addresses": ["1/32"]},
        unique_id=mac,
    )
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    dev_05 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-05")},
        name="Test Impulse 05",
    )
    reg = er.async_get(hass)
    stale_cov = reg.async_get_or_create(
        domain="cover",
        platform=DOMAIN,
        unique_id=f"{mac}-1-05",
        config_entry=entry,
        device_id=dev_05.id,
    )
    btn_dis = reg.async_get_or_create(
        domain="button",
        platform=DOMAIN,
        unique_id=f"{mac}-1-05-disable",
        config_entry=entry,
        device_id=dev_05.id,
    )
    btn_ena = reg.async_get_or_create(
        domain="button",
        platform=DOMAIN,
        unique_id=f"{mac}-1-05-enable",
        config_entry=entry,
        device_id=dev_05.id,
    )

    hass.data[DOMAIN] = {
        mac: {
            "entity": mock_gateway,
            CONF_PLATFORMS: {
                "light": {
                    "light_simple": {CONF_WHERE: "05", CONF_NAME: "Light Simple", CONF_WHO: "1"},
                },
                "cover": {},
            },
        }
    }
    attach_runtime(hass, entry)

    lights: list = []
    covers: list = []
    if light_first:
        await add_lights(hass, entry, lights.extend)
        await async_setup_entry(hass, entry, covers.extend)
    else:
        await async_setup_entry(hass, entry, covers.extend)
        await add_lights(hass, entry, lights.extend)

    assert [e._where for e in lights] == ["05"]
    assert covers == []
    assert reg.async_get(stale_cov.entity_id) is None
    # Replacement YAML light at 05 keeps the WHO=1 companion buttons and device intact
    assert reg.async_get(btn_dis.entity_id) is not None
    assert reg.async_get(btn_ena.entity_id) is not None
    assert dev_reg.async_get(dev_05.id) is not None


@pytest.mark.parametrize("button_first", [True, False])
async def test_unreplaced_stale_impulse_cover_prunes_companion_buttons_and_empty_device(
    hass: HomeAssistant, mock_gateway, button_first: bool
):
    """Removing a WHO=1 impulse cover with no replacement WHO=1 actuator prunes its companion buttons and empty device."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import async_setup_entry as add_buttons

    mac = mock_gateway.mac
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: mac},
        options={"ignored_addresses": ["1/32"]},
        unique_id=mac,
    )
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    reg = er.async_get(hass)

    # 1. WHERE=29: completely removed WHO=1 impulse cover -> cover, buttons, and empty device pruned
    dev_29 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-29")},
        name="Test Gate 29",
    )
    cov_29 = reg.async_get_or_create(
        domain="cover", platform=DOMAIN, unique_id=f"{mac}-1-29", config_entry=entry, device_id=dev_29.id
    )
    btn_29_dis = reg.async_get_or_create(
        domain="button", platform=DOMAIN, unique_id=f"{mac}-1-29-disable", config_entry=entry, device_id=dev_29.id
    )
    btn_29_ena = reg.async_get_or_create(
        domain="button", platform=DOMAIN, unique_id=f"{mac}-1-29-enable", config_entry=entry, device_id=dev_29.id
    )

    # 2. WHERE=30: removed WHO=1 impulse cover sharing its device with a WHO=1 motion binary_sensor ->
    # cover and lock/unlock buttons pruned, motion sensor and shared device kept
    dev_30 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-30")},
        name="Driveway 30",
    )
    cov_30 = reg.async_get_or_create(
        domain="cover", platform=DOMAIN, unique_id=f"{mac}-1-30", config_entry=entry, device_id=dev_30.id
    )
    btn_30_dis = reg.async_get_or_create(
        domain="button", platform=DOMAIN, unique_id=f"{mac}-1-30-disable", config_entry=entry, device_id=dev_30.id
    )
    motion_30 = reg.async_get_or_create(
        domain="binary_sensor",
        platform=DOMAIN,
        unique_id=f"{mac}-1-30-motion",
        config_entry=entry,
        device_id=dev_30.id,
    )

    # 3. WHERE=31: removed WHO=1 impulse cover where a discovered light is already registered ->
    # cover pruned, companion buttons and device kept
    dev_31 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-31")},
        name="Porch 31",
    )
    cov_31 = reg.async_get_or_create(
        domain="cover", platform=DOMAIN, unique_id=f"{mac}-1-31", config_entry=entry, device_id=dev_31.id
    )
    light_31 = reg.async_get_or_create(
        domain="light", platform=DOMAIN, unique_id=f"{mac}-1-31", config_entry=entry, device_id=dev_31.id
    )
    btn_31_dis = reg.async_get_or_create(
        domain="button", platform=DOMAIN, unique_id=f"{mac}-1-31-disable", config_entry=entry, device_id=dev_31.id
    )

    # 4. WHERE=32: ignored WHO=1 address -> even if YAML still lists light 32, ignored cover & button are pruned
    dev_32 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-32")},
        name="Ignored 32",
    )
    cov_32 = reg.async_get_or_create(
        domain="cover", platform=DOMAIN, unique_id=f"{mac}-1-32", config_entry=entry, device_id=dev_32.id
    )
    btn_32_dis = reg.async_get_or_create(
        domain="button", platform=DOMAIN, unique_id=f"{mac}-1-32-disable", config_entry=entry, device_id=dev_32.id
    )

    hass.data[DOMAIN] = {
        mac: {
            "entity": mock_gateway,
            CONF_PLATFORMS: {
                "light": {
                    "hall": {CONF_WHERE: "11", CONF_NAME: "Hall Light", CONF_WHO: "1"},
                    "grp_1": {CONF_WHERE: "#1", CONF_NAME: "Group 1", CONF_WHO: "1"},
                    "ignored_32": {CONF_WHERE: "32", CONF_NAME: "Ignored Light 32", CONF_WHO: "1"},
                },
                "switch": {
                    "4-2#1": {CONF_WHERE: "2#1", CONF_NAME: "Towel Rail", CONF_WHO: "4"},
                },
                "cover": {},
                "button": {
                    "1-11": {CONF_WHERE: "11", CONF_NAME: "Hall Light", CONF_WHO: "1"},
                },
            },
        }
    }
    attach_runtime(hass, entry)

    buttons: list = []
    covers: list = []
    if button_first:
        await add_buttons(hass, entry, buttons.extend)
        await async_setup_entry(hass, entry, covers.extend)
    else:
        await async_setup_entry(hass, entry, covers.extend)
        await add_buttons(hass, entry, buttons.extend)

    assert covers == []
    # WHERE=29 completely cleaned up
    assert reg.async_get(cov_29.entity_id) is None
    assert reg.async_get(btn_29_dis.entity_id) is None
    assert reg.async_get(btn_29_ena.entity_id) is None
    assert dev_reg.async_get(dev_29.id) is None
    # WHERE=30 cover & button pruned, motion sensor & shared device preserved
    assert reg.async_get(cov_30.entity_id) is None
    assert reg.async_get(btn_30_dis.entity_id) is None
    assert reg.async_get(motion_30.entity_id) is not None
    assert dev_reg.async_get(dev_30.id) is not None
    # WHERE=31 cover pruned, registered light & companion button preserved
    assert reg.async_get(cov_31.entity_id) is None
    assert reg.async_get(light_31.entity_id) is not None
    assert reg.async_get(btn_31_dis.entity_id) is not None
    assert dev_reg.async_get(dev_31.id) is not None
    # WHERE=32 ignored address prunes cover, companion button, and empty device despite YAML light
    assert reg.async_get(cov_32.entity_id) is None
    assert reg.async_get(btn_32_dis.entity_id) is None
    assert dev_reg.async_get(dev_32.id) is None


@pytest.mark.parametrize("light_first", [True, False])
async def test_f422_routed_stale_impulse_cover_pruned_with_bus_isolation(
    hass: HomeAssistant, mock_gateway, light_first: bool
):
    """F422 #4#II stale impulse covers preserve bus isolation (#408) when pruning companions and unblocking lights."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.light import async_setup_entry as add_lights

    mac = mock_gateway.mac
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: mac},
        options={"ignored_addresses": ["1/32"]},
        unique_id=mac,
    )
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    reg = er.async_get(hass)

    # Routed 05#4#01 replaced by routed light 05#4#01 -> cover pruned, buttons & device kept
    dev_05_i01 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-05#4#01")},
        name="Sub Gate 05",
    )
    cov_05_i01 = reg.async_get_or_create(
        domain="cover", platform=DOMAIN, unique_id=f"{mac}-1-05#4#01", config_entry=entry, device_id=dev_05_i01.id
    )
    btn_05_i01 = reg.async_get_or_create(
        domain="button",
        platform=DOMAIN,
        unique_id=f"{mac}-1-05#4#01-disable",
        config_entry=entry,
        device_id=dev_05_i01.id,
    )

    # Routed 08#4#02 NOT replaced on interface 02 (only a local light at 08 exists) ->
    # 08#4#02 cover, button, and device are all pruned, and local light 08 is created
    dev_08_i02 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{mac}-1-08#4#02")},
        name="Sub Gate 08",
    )
    cov_08_i02 = reg.async_get_or_create(
        domain="cover", platform=DOMAIN, unique_id=f"{mac}-1-08#4#02", config_entry=entry, device_id=dev_08_i02.id
    )
    btn_08_i02 = reg.async_get_or_create(
        domain="button",
        platform=DOMAIN,
        unique_id=f"{mac}-1-08#4#02-disable",
        config_entry=entry,
        device_id=dev_08_i02.id,
    )

    hass.data[DOMAIN] = {
        mac: {
            "entity": mock_gateway,
            CONF_PLATFORMS: {
                "light": {
                    "1-05#4#01": {
                        CONF_WHERE: "05",
                        CONF_BUS_INTERFACE: "01",
                        CONF_NAME: "Routed Light 05",
                        CONF_WHO: "1",
                    },
                    "1-08": {
                        CONF_WHERE: "08",
                        CONF_NAME: "Local Light 08",
                        CONF_WHO: "1",
                    },
                },
                "cover": {},
            },
        }
    }
    attach_runtime(hass, entry)

    lights: list = []
    covers: list = []
    if light_first:
        await add_lights(hass, entry, lights.extend)
        await async_setup_entry(hass, entry, covers.extend)
    else:
        await async_setup_entry(hass, entry, covers.extend)
        await add_lights(hass, entry, lights.extend)

    assert sorted(e._full_where for e in lights) == ["05#4#01", "08"]
    assert covers == []
    assert reg.async_get(cov_05_i01.entity_id) is None
    assert reg.async_get(btn_05_i01.entity_id) is not None
    assert dev_reg.async_get(dev_05_i01.id) is not None
    assert reg.async_get(cov_08_i02.entity_id) is None
    assert reg.async_get(btn_08_i02.entity_id) is None
    assert dev_reg.async_get(dev_08_i02.id) is None


async def test_configured_impulse_cover_still_blocks_light_at_same_address(
    hass: HomeAssistant, mock_gateway
):
    """An actively configured YAML WHO=1 impulse cover continues to exclude light at that address."""
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.light import async_setup_entry as add_lights

    mac = mock_gateway.mac
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: mac},
        options={"ignored_addresses": ["1/32"]},
        unique_id=mac,
    )
    entry.add_to_hass(hass)

    reg = er.async_get(hass)
    active_cov = reg.async_get_or_create(
        domain="cover",
        platform=DOMAIN,
        unique_id=f"{mac}-1-05",
        config_entry=entry,
    )
    reg.async_get_or_create(
        domain="lock",
        platform=DOMAIN,
        unique_id=f"{mac}-1-07",
        config_entry=entry,
    )

    hass.data[DOMAIN] = {
        mac: {
            "entity": mock_gateway,
            CONF_PLATFORMS: {
                "light": {
                    "light_simple": {CONF_WHERE: "05", CONF_NAME: "Light Simple", CONF_WHO: "1"},
                    "light_lock": {CONF_WHERE: "07", CONF_NAME: "Light Lock", CONF_WHO: "1"},
                },
                "cover": {
                    "1-05": {CONF_WHERE: "05", CONF_WHO: "1", CONF_NAME: "Relay Gate"},
                },
            },
        }
    }
    attach_runtime(hass, entry)

    lights: list = []
    covers: list = []
    await add_lights(hass, entry, lights.extend)
    await async_setup_entry(hass, entry, covers.extend)

    assert lights == []
    assert len(covers) == 1 and isinstance(covers[0], MyHOMEImpulseCover)
    assert reg.async_get(active_cov.entity_id) is not None


# ── A write the gateway does not confirm (the worker cancels the delivery future) ──


def _rejected(hass: HomeAssistant) -> asyncio.Future:
    """A delivery future the command worker cancels: NACK, lost ACK or no command session.

    `gateway_sessions._cancel_written` is all the entity sees of the `*#*0##` the F461 returns
    2.065 s after `*1*18*71##` to an address without an actuator
    (tests/fixtures/traces/issue_667/myhome_trace_F461_impulse_intercom_2026-10-19.json).
    """
    fut: asyncio.Future = hass.loop.create_future()
    hass.loop.call_soon(fut.cancel)
    return fut


async def test_rejected_pulse_is_a_reported_failure_not_a_cancellation(hass: HomeAssistant, direct_gate, mock_gateway):
    """A NACKed WHAT 18 pulse raises the documented error and starts no deadband or motion."""
    cover = direct_gate()
    cover._min_cycle_time = 5.0
    mock_gateway.send.return_value = _rejected(hass)

    with pytest.raises(HomeAssistantError, match="pulse was not confirmed"):
        await cover.async_open_cover()

    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == ["*1*18*24##"]
    assert cover._pulse_in_flight is False
    assert cover._last_pulse_time == -1e9  # nothing confirmed: no lockout (PR 667 audit 2.6)
    assert cover.is_opening is False
    assert cover._off_pending is False  # WHAT 18 releases the relay in hardware

    mock_gateway.send.return_value = None
    await cover.async_open_cover()  # the retry is not locked out
    assert cover.is_opening is True


async def test_unconfirmed_software_on_still_owes_the_off(hass: HomeAssistant, direct_gate, mock_gateway):
    """An ON whose confirmation is lost may have closed the relay: the OFF goes out all the same."""
    cover = direct_gate()
    cover._pulse_duration = 1.0
    mock_gateway.send.return_value = _rejected(hass)

    with pytest.raises(HomeAssistantError, match="pulse was not confirmed"):
        await cover.async_open_cover()
    # The ON may be on the bus since the wait began: the OFF goes out at once, not a
    # `pulse_duration` later (this first attempt is rejected like the ON).
    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == ["*1*1*24##", "*1*0*24##"]
    assert cover._off_pending is True
    assert cover._last_pulse_time == -1e9

    mock_gateway.send.return_value = None
    await hass.async_block_till_done()
    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == ["*1*1*24##", "*1*0*24##", "*1*0*24##"]
    assert cover._off_pending is False


async def test_rejected_off_is_retried_and_stays_owed(hass: HomeAssistant, direct_gate, mock_gateway):
    """Every OFF attempt the gateway rejects counts as failed: three attempts, relay still owed."""
    cover = direct_gate()
    cover._off_pending = True
    mock_gateway.send.side_effect = lambda *a, **k: _rejected(hass)

    assert await cover._async_send_off() is False
    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == ["*1*0*24##"] * 3
    assert cover._off_pending is True

    # The next pulse releases the relay first and is refused while that fails.
    mock_gateway.send.reset_mock()
    with pytest.raises(HomeAssistantError, match="relay of the previous pulse could not be released"):
        await cover.async_open_cover()
    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == ["*1*0*24##"] * 3


async def test_unconfirmed_pulse_is_withdrawn_after_the_timeout(hass: HomeAssistant, direct_gate, mock_gateway, monkeypatch):
    """A pulse still unconfirmed after IMPULSE_WRITE_TIMEOUT is withdrawn; an OFF never is."""
    monkeypatch.setattr("custom_components.myhome.cover.IMPULSE_WRITE_TIMEOUT", 0.01)
    cover = direct_gate()
    stuck: asyncio.Future = hass.loop.create_future()  # the worker never gets to it
    mock_gateway.send.return_value = stuck

    with pytest.raises(HomeAssistantError, match="pulse was not confirmed"):
        await cover.async_open_cover()
    assert stuck.cancelled()  # the worker skips a withdrawn frame (gateway_sessions sending_loop)
    assert cover._pulse_in_flight is False

    cover._off_pending = True
    offs: list[asyncio.Future] = []

    def _stuck_off(*args, **kwargs):
        offs.append(hass.loop.create_future())
        return offs[-1]

    mock_gateway.send.side_effect = _stuck_off
    assert await cover._async_send_off() is False
    assert len(offs) == 3
    assert not any(f.cancelled() for f in offs)  # written late, an OFF still releases the relay
    for fut in offs:
        fut.cancel()


async def test_cancelled_request_withdraws_the_pulse_and_keeps_the_off(hass: HomeAssistant, direct_gate, mock_gateway):
    """A service call cancelled while its pulse waits withdraws the frame; a software ON still owes its OFF."""
    cover = direct_gate()
    queued: asyncio.Future = hass.loop.create_future()
    mock_gateway.send.return_value = queued
    task = asyncio.create_task(cover.async_open_cover())
    await asyncio.sleep(0.01)
    assert cover._pulse_in_flight is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert queued.cancelled()
    assert cover._pulse_in_flight is False
    assert cover._off_pending is False

    cover._pulse_duration = 1.0
    queued_on: asyncio.Future = hass.loop.create_future()
    mock_gateway.send.return_value = queued_on
    task = asyncio.create_task(cover.async_open_cover())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert queued_on.cancelled()
    assert cover._off_pending is True
    # The withdrawn ON may already have been written: its OFF is sent at once.
    mock_gateway.send.return_value = None
    await hass.async_block_till_done()
    assert str(mock_gateway.send.call_args_list[-1][0][0]) == "*1*0*24##"
    assert cover._off_pending is False


async def test_delivery_awaitable_that_is_not_a_future(hass: HomeAssistant, direct_gate, mock_gateway):
    """A gateway stub handing back a plain awaitable is awaited (bounded) like a future."""
    cover = direct_gate()

    async def _written() -> float:
        return 0.05

    mock_gateway.send.side_effect = lambda *a, **k: _written()
    await cover.async_open_cover()
    assert cover.is_opening is True


async def test_rejected_pulse_after_approval_does_not_wedge_the_access_policy(hass: HomeAssistant, impulse_gate, mock_gateway):
    """With `access:`, an approved pulse the gateway rejects ends in `idle`, not in a stuck `pending_approval`."""
    user = await hass.auth.async_create_user("Alice")
    hass.states.async_set("person.alice", "home", {"user_id": user.id})
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    impulse_gate._access.config = AccessConfig(
        allowed_users=(user.id,),
        approvers={user.id: "notify.mobile_app_phone"},
        remote_close=RemoteClose.AT_HOME,
        safety_devices_verified=dt_util.now().date(),
        prewarn_seconds=0.01,
    )
    impulse_gate._context = Context(user_id=user.id)
    mock_gateway.send.return_value = _rejected(hass)

    await impulse_gate.async_open_cover()
    approve = calls[-1].data["data"]["actions"][0]["action"]
    hass.bus.async_fire("mobile_app_notification_action", {"action": approve}, context=Context(user_id=user.id))
    await hass.async_block_till_done()

    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == [PULSE_FRAME]
    assert impulse_gate.extra_state_attributes["access_phase"] == "idle"
    assert any("did not confirm" in str(c.data.get("message", "")) for c in calls)
    assert not any("Not executed" in str(c.data.get("message", "")) for c in calls)

    # The next request is taken, and STOP still drops it.
    await impulse_gate.async_open_cover()
    assert impulse_gate.extra_state_attributes["access_phase"] == "pending_approval"
    await impulse_gate.async_stop_cover()
    assert impulse_gate.extra_state_attributes["access_phase"] == "idle"
    await impulse_gate._access.async_shutdown()


# ── stop_cover on a door at rest ─────────────────────────────────────────


async def test_stop_of_a_door_the_sensor_reports_closed_sends_nothing(hass: HomeAssistant, direct_gate, mock_gateway):
    """A stop pulse on a closed, resting door would open it (PR 667 state diagram: Closed -> Opening on a pulse)."""
    cover = direct_gate(state_sensor="binary_sensor.garage_contact")
    cover._handle_sensor_update(STATE_OFF)  # closed, and Home Assistant started nothing

    await cover.async_stop_cover()
    assert _pulses(mock_gateway) == 0
    assert mock_gateway.send.call_args_list == []
    assert cover.is_closed is True
    assert cover.is_opening is False

    # Home Assistant just started it: the contact has not lifted yet, STOP goes out.
    await cover.async_open_cover()
    assert cover.is_opening is True
    await cover.async_stop_cover()
    assert _pulses(mock_gateway) == 2
    assert cover.is_opening is False


@pytest.mark.parametrize("sensor_state", [STATE_ON, "unavailable", None])
async def test_stop_is_sent_whenever_the_door_may_be_moving(hass: HomeAssistant, direct_gate, mock_gateway, sensor_state):
    """Not closed, sensor not reporting, or no sensor at all: the door may move unseen, STOP is never withheld."""
    if sensor_state is None:
        cover = direct_gate()
    else:
        cover = direct_gate(state_sensor="binary_sensor.garage_contact")
        cover._handle_sensor_update(sensor_state)

    await cover.async_stop_cover()
    assert [str(c[0][0]) for c in mock_gateway.send.call_args_list] == [PULSE_FRAME.replace("22", "24")]


async def test_open_on_a_door_stopped_part_way_sends_nothing_but_close_does(hass: HomeAssistant, direct_gate, mock_gateway):
    """A closed-contact sensor cannot tell part-way from open: no pulse for open (it could close), a pulse for close."""
    cover = direct_gate(state_sensor="binary_sensor.garage_contact")
    cover._handle_sensor_update(STATE_OFF)
    await cover.async_open_cover()
    cover._handle_sensor_update(STATE_ON)
    await cover.async_stop_cover()  # stopped part-way by Home Assistant
    assert _pulses(mock_gateway) == 2
    assert cover.is_opening is False and cover.is_closed is False

    await cover.async_open_cover()
    assert _pulses(mock_gateway) == 2
    cover._last_pulse_time -= 2.0  # past the deadband
    await cover.async_close_cover()
    assert _pulses(mock_gateway) == 3


async def test_direct_stop_in_write(hass, direct_gate, mock_gateway):
    gate = direct_gate("binary_sensor.garage_contact")
    gate._handle_sensor_update("off")
    ack = hass.loop.create_future()
    mock_gateway.send.return_value = ack
    opening = asyncio.create_task(gate.async_open_cover())
    await asyncio.sleep(0)
    assert (
        str(mock_gateway.send.call_args.args[0]) == "*1*18*24##"
    )
    stop = asyncio.create_task(gate.async_stop_cover())
    await asyncio.sleep(0)
    ack.set_result(0.0)
    _, stopped = await asyncio.gather(opening, stop, return_exceptions=True)
    assert stopped is None, "the stop waits for the open write, then goes out"
    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == ["*1*18*24##"] * 2
    assert not gate.is_opening


async def test_stop_after_external_start_before_contact_lifts(direct_gate, mock_gateway):
    cover = direct_gate(state_sensor="binary_sensor.garage_contact")
    cover._handle_sensor_update("off")
    # External switch, not an echo: HA has never sent a pulse; the front contact has not lifted yet.
    cover.handle_event(OWNEvent.parse("*1*1*24##"))
    await cover.async_stop_cover()
    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == ["*1*18*24##"]


async def test_recent_wall_button_means_closed_contact_is_not_at_rest(hass, mock_gateway):
    mac = mock_gateway.mac
    sensor = "binary_sensor.garage_contact"
    hass.data.setdefault("myhome", {})[mac] = {
        "entity": mock_gateway,
        "platforms": {
            "cover": {"1-71": {"who": "1", "where": "71", "name": "Garage", "state_sensor": sensor}}
        },
    }
    entry = MagicMock()
    entry.data = {"mac": mac}
    entry.entry_id = "garage"
    attach_runtime(hass, entry)
    covers = []
    with (
        patch(
            "custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=[]
        ),
        patch("custom_components.myhome.discovery.er.async_get"),
    ):
        await add_lights(hass, entry, lambda entities: None)
        await add_covers(hass, entry, covers.extend)
    (gate,) = covers
    gate.hass = hass
    gate.entity_id = "cover.garage"
    gate.async_write_ha_state = MagicMock()
    gate.async_schedule_update_ha_state = MagicMock()
    hass.states.async_set(sensor, "off")
    with patch("custom_components.myhome.cover.MyHOMEEntity.async_added_to_hass", AsyncMock()):
        await gate.async_added_to_hass()
    assert gate.is_closed
    # Wall switch acting independently (tests/fixtures/traces/issue_667/myhome_trace_MH200_intercom_bell_gate_2026-10-09.json:47).
    async_dispatcher_send(hass, f"myhome_message_{mac}", OWNMessage.parse("*1*1*71##"))
    await hass.async_block_till_done()
    await gate.async_stop_cover()
    # Timed command spelling: tests/test_issue_667_intercom_trace.py:707.
    assert [str(c.args[0]) for c in mock_gateway.send.await_args_list] == ["*1*18*71##"]


async def test_attribute_only_contact_update_does_not_suppress_stop(
    hass, direct_gate, mock_gateway
):
    sensor = "binary_sensor.garage_contact"
    gate = direct_gate(state_sensor=sensor)
    gate._min_cycle_time = 1.0
    hass.states.async_set(sensor, "off", {"battery_level": 100})
    await gate.async_added_to_hass()
    try:
        await gate.async_open_cover()
        assert gate.is_opening
        # Still within the travel interval but past the one-second deadband.
        gate._last_pulse_time -= 1.2
        hass.states.async_set(sensor, "off", {"battery_level": 99})
        await hass.async_block_till_done()
        await gate.async_stop_cover()
        assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == ["*1*18*24##"] * 2
    finally:
        await gate.async_will_remove_from_hass()


async def test_stop_joining_confirmed_stop_does_not_request_another_pulse(
    hass, impulse_gate, mock_gateway
):
    gate = impulse_gate
    user = await _user(hass, "Parent")
    gate._context = Context(user_id=user.id)
    gate._access.config = _config(user.id)
    gate._state_sensor = gate._access._state_sensor = SENSOR
    hass.states.async_set(SENSOR, "on")
    calls = async_mock_service(hass, "notify", "mobile_app_parent")
    writing = asyncio.Event()
    delivered = hass.loop.create_future()

    def send(cmd):
        writing.set()
        return delivered

    mock_gateway.send.side_effect = send
    try:
        await gate.async_stop_cover()
        await _press(hass, _approve_action(calls)["action"], user.id, wait=False)
        await asyncio.wait_for(writing.wait(), 1)
        waiting = asyncio.create_task(gate.async_stop_cover())
        await asyncio.sleep(0)
        delivered.set_result(0.0)
        await waiting
        await hass.async_block_till_done()
        assert [str(call.args[0]) for call in mock_gateway.send.await_args_list] == [PULSE_FRAME]
        assert gate.extra_state_attributes["access_phase"] == "idle", (
            "the requested STOP just went out; do not ask the phone to approve another pulse"
        )
    finally:
        await gate._access.async_shutdown()


async def test_unconfirmed_direct_error(hass, direct_gate, mock_gateway):
    gate = direct_gate("binary_sensor.garage_contact")
    gate._handle_sensor_update("off")
    ack = hass.loop.create_future()
    mock_gateway.send.return_value = ack
    service = asyncio.create_task(gate.async_open_cover())
    await asyncio.sleep(0)
    assert (
        str(mock_gateway.send.call_args.args[0]) == "*1*18*24##"
    )
    gate._handle_sensor_update("on")
    ack.cancel()  # unmarked: socket loss after handoff is indistinguishable from an unsent frame
    (error,) = await asyncio.gather(service, return_exceptions=True)
    assert isinstance(error, HomeAssistantError)
    assert "pulse was not sent" not in str(error).lower(), str(error)
