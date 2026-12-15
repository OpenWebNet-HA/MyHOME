"""Test services module directly."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser

from custom_components.myhome import services
from custom_components.myhome.const import (
    ATTR_GATEWAY,
    ATTR_MESSAGE,
    DOMAIN,
)
from custom_components.myhome.services import (
    SERVICE_SEND_MESSAGE,
    SERVICE_SWEEP_BUS,
    SERVICE_SYNC_TIME,
    _get_gateway_handler,
    _handler_refuses_frame,
    _handler_supports_who,
    async_setup_services,
)


def test_handler_refuses_frame_only_on_an_explicit_true() -> None:
    """A handler without the gate, or a double returning a non-bool, never hides a request."""
    from types import SimpleNamespace

    assert _handler_refuses_frame(SimpleNamespace(), "*#4*0##") is False
    assert _handler_refuses_frame(MagicMock(), "*#4*0##") is False
    assert _handler_refuses_frame(SimpleNamespace(_refused_by_gateway=lambda frame: frame == "*#4*0##"), "*#4*0##") is True
    assert _handler_refuses_frame(SimpleNamespace(_refused_by_gateway=lambda frame: frame == "*#4*0##"), "*#1*0##") is False


async def test_services_setup_is_idempotent(hass: HomeAssistant) -> None:
    """Services are registered once in async_setup and never unregistered."""
    assert not hass.services.has_service(DOMAIN, SERVICE_SYNC_TIME)
    assert not hass.services.has_service(DOMAIN, SERVICE_SEND_MESSAGE)
    assert not hass.services.has_service(DOMAIN, SERVICE_SWEEP_BUS)

    await async_setup_services(hass)
    assert hass.services.has_service(DOMAIN, SERVICE_SYNC_TIME)
    assert hass.services.has_service(DOMAIN, SERVICE_SEND_MESSAGE)
    assert hass.services.has_service(DOMAIN, SERVICE_SWEEP_BUS)

    # Idempotent re-setup
    await async_setup_services(hass)
    assert hass.services.has_service(DOMAIN, SERVICE_SYNC_TIME)


async def test_get_gateway_handler_helper(hass: HomeAssistant, attach_gateway) -> None:
    """Test _get_gateway_handler lookup helper."""
    # No config entries at all
    assert _get_gateway_handler(hass, None) is None

    # An entry that is not set up (no runtime_data) does not count
    attach_gateway("00:03:50:00:00:01", MagicMock(), legacy_only=True)
    assert _get_gateway_handler(hass, None) is None

    # When valid gateway configured
    mock_handler = MagicMock()
    gw_mac = "00:03:50:AA:BB:CC"
    attach_gateway(gw_mac, mock_handler)

    # Default lookup (None)
    assert _get_gateway_handler(hass, None) == mock_handler

    # Specific valid lookup
    assert _get_gateway_handler(hass, gw_mac) == mock_handler

    # Invalid MAC format
    assert _get_gateway_handler(hass, "invalid_mac") is None

    # Unconfigured MAC
    assert _get_gateway_handler(hass, "00:03:50:99:99:99") is None

    # Format MAC lookup
    gw_mac_fmt = "00:03:50:11:22:33"
    attach_gateway(gw_mac_fmt, mock_handler)
    assert _get_gateway_handler(hass, "000350112233") == mock_handler

    # Case-insensitive MAC lookup
    gw_mac_case = "00:03:50:AA:BB:DD"
    attach_gateway(gw_mac_case, mock_handler)
    assert _get_gateway_handler(hass, "000350aabbdd") == mock_handler


def test_handler_supports_who_helper() -> None:
    """Test _handler_supports_who helper fallback and defensive branches."""
    # 1. Real / mock handler with profile_supports_who
    h1 = MagicMock()
    h1.profile_supports_who = lambda who: who in (1, 2)
    assert _handler_supports_who(h1, 1) is True
    assert _handler_supports_who(h1, 5) is False

    # 2. Legacy handler stub with only _profile_supports_who
    h2 = MagicMock(spec=["_profile_supports_who"])
    h2._profile_supports_who = lambda who: who == 4
    assert _handler_supports_who(h2, 4) is True
    assert _handler_supports_who(h2, 1) is False

    # 3. Handler where target raises Exception
    h3 = MagicMock()
    h3.profile_supports_who = MagicMock(side_effect=RuntimeError("bus fault"))
    assert _handler_supports_who(h3, 1) is True

    # 4. Handler with no callable profile check (both None)
    h4 = MagicMock(spec=[])
    assert _handler_supports_who(h4, 1) is True


async def test_services_edge_cases(hass: HomeAssistant, attach_gateway) -> None:
    """Test edge cases for service calls."""
    await async_setup_services(hass)

    mock_handler = MagicMock()
    gw_mac = "00:03:50:aa:bb:cc"
    entry = attach_gateway(gw_mac, mock_handler)

    # send_message with message=None is refused by the service schema (#189)
    import voluptuous as vol

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_MESSAGE,
            {ATTR_GATEWAY: gw_mac, ATTR_MESSAGE: None},
            blocking=True,
        )

    # Test sweep_bus when no gateway is set up
    entry.runtime_data = None
    await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)


async def test_sweep_bus_queries_sent(hass: HomeAssistant, attach_gateway) -> None:
    """sweep_bus sends the gateway, general and energy queries; the general ones paced (#578)."""
    from unittest.mock import AsyncMock
    await async_setup_services(hass)

    mock_handler = MagicMock()
    mock_handler._model_key = "F454"
    mock_handler.profile_supports_who = MagicMock(return_value=True)
    mock_handler.send = AsyncMock()
    mock_handler.send_status_request = AsyncMock()
    mock_handler.send_paced = AsyncMock()
    order = MagicMock()
    order.attach_mock(mock_handler.send_status_request, "send_status_request")
    order.attach_mock(mock_handler.send_paced, "send_paced")
    gw_mac = "00:03:50:aa:bb:cc"
    attach_gateway(gw_mac, mock_handler)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SWEEP_BUS,
        {ATTR_GATEWAY: gw_mac},
        blocking=True,
    )

    # General requests go through the paced sweep, in one call, as status requests (a NACK is then logged at DEBUG)
    mock_handler.send_paced.assert_awaited_once_with(
        ["*#1*0##", "*#2*0##", "*#4*0##", "*#5*0##", "*#16*0*5##"]
    )
    # ... after the gateway queries and before the energy queries
    names = [call[0] for call in order.mock_calls]
    paced_at = names.index("send_paced")
    assert names[:paced_at] == ["send_status_request"] * 6
    assert names[paced_at + 1:] == ["send_status_request"] * 45

    sent_raw = [str(call.args[0]) for call in mock_handler.send_status_request.await_args_list]
    assert sent_raw[:6] == [
        "*#13**15##", "*#13**16##", "*#13**0##", "*#13**23##", "*#13**24##", "*#1013**1##",
    ]
    assert not any(raw.startswith(("*#1*", "*#2*", "*#4*", "*#5*", "*#16*")) for raw in sent_raw)
    mock_handler.send.assert_not_called()
    # Energy Management (WHO 18) F520 discovery queries (DIM 51 total energy + DIM 113 instant power)
    assert "*#18*51*51##" in sent_raw
    assert "*#18*51*113##" in sent_raw
    assert "*#18*52*51##" in sent_raw
    assert "*#18*52*113##" in sent_raw
    assert "*#18*59*51##" in sent_raw
    assert "*#18*59*113##" in sent_raw
    assert "*#18*71#0*51##" in sent_raw
    assert "*#18*71#0*113##" in sent_raw
    assert "*#18*71#0*71##" in sent_raw
    assert "*#18*79#0*51##" in sent_raw
    assert "*#18*79#0*113##" in sent_raw
    assert "*#18*79#0*71##" in sent_raw


async def test_sweep_bus_profile_gating_and_force(hass: HomeAssistant, attach_gateway) -> None:
    """Test sweep_bus profile filtering and the force override (#681)."""
    from unittest.mock import AsyncMock
    await async_setup_services(hass)

    mock_handler = MagicMock()
    mock_handler.profile_supports_who = MagicMock(side_effect=lambda who: who not in (5, 18))
    mock_handler.send = AsyncMock()
    mock_handler.send_status_request = AsyncMock()
    mock_handler.send_paced = AsyncMock()
    gw_mac = "00:03:50:aa:bb:ee"
    attach_gateway(gw_mac, mock_handler)

    # Without force: WHO 5 omitted from general, WHO 18 omitted from point queries
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SWEEP_BUS,
        {ATTR_GATEWAY: gw_mac, "force": False},
        blocking=True,
    )
    mock_handler.send_paced.assert_awaited_once_with(
        ["*#1*0##", "*#2*0##", "*#4*0##", "*#16*0*5##"]
    )
    sent_raw = [str(call.args[0]) for call in mock_handler.send_status_request.await_args_list]
    assert not any(raw.startswith("*#18*") for raw in sent_raw)

    # With force=True: all subsystems swept regardless of profile
    mock_handler.send_paced.reset_mock()
    mock_handler.send_status_request.reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SWEEP_BUS,
        {ATTR_GATEWAY: gw_mac, "force": True},
        blocking=True,
    )
    mock_handler.send_paced.assert_awaited_once_with(
        ["*#1*0##", "*#2*0##", "*#4*0##", "*#5*0##", "*#16*0*5##"]
    )
    sent_forced = [str(call.args[0]) for call in mock_handler.send_status_request.await_args_list]
    assert "*#18*51*51##" in sent_forced



async def test_sweep_bus_follower_delegated_who1(hass: HomeAssistant, attach_gateway) -> None:
    """Test sweep_bus sends *#1*0## when a follower gateway has WHO 1 delegated."""
    from unittest.mock import AsyncMock
    await async_setup_services(hass)

    mock_handler = MagicMock()
    mock_handler._model_key = "F454"
    mock_handler.send = AsyncMock()
    mock_handler.send_status_request = AsyncMock()
    mock_handler.send_paced = AsyncMock()
    mock_handler.is_follower = True
    mock_handler.delegated_whos = {1}
    gw_mac = "00:03:50:aa:bb:dd"
    attach_gateway(gw_mac, mock_handler)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SWEEP_BUS,
        {ATTR_GATEWAY: gw_mac},
        blocking=True,
    )

    mock_handler.send_paced.assert_awaited_once_with(["*#1*0##"])
    sent_raw = [str(call.args[0]) for call in mock_handler.send_status_request.await_args_list]
    assert sent_raw == ["*#13**15##", "*#13**16##", "*#13**0##", "*#13**23##", "*#13**24##", "*#1013**1##"]
    mock_handler.send.assert_not_called()


@pytest.mark.parametrize("model_key", ("L4686SDK", "3559", "088230", ""))
@pytest.mark.parametrize("force", (False, True))
async def test_sweep_bus_omits_who13_clock_read_on_l4686sdk_and_unknown(
    hass: HomeAssistant, attach_gateway, model_key: str, force: bool
) -> None:
    """sweep_bus omits *#13**0## on L4686SDK aliases and unidentified gateways even with force=True."""
    from unittest.mock import AsyncMock

    await async_setup_services(hass)

    mock_handler = MagicMock()
    mock_handler._model_key = model_key if model_key == "L4686SDK" else ""
    mock_handler.model = model_key
    mock_handler.gateway = MagicMock(model_name=model_key, model=model_key, profile=None)
    mock_handler.config_entry = None
    mock_handler.is_follower = False
    mock_handler.delegated_away_whos = set()
    mock_handler.profile_supports_who = MagicMock(return_value=False)
    mock_handler.send = AsyncMock()
    mock_handler.send_status_request = AsyncMock()
    mock_handler.send_paced = AsyncMock()
    gw_mac = f"00:03:50:10:86:{len(model_key) + int(force):02x}"
    attach_gateway(gw_mac, mock_handler)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SWEEP_BUS,
        {ATTR_GATEWAY: gw_mac, "force": force},
        blocking=True,
    )

    sent_raw = [str(call.args[0]) for call in mock_handler.send_status_request.await_args_list]
    assert "*#13**0##" not in sent_raw
    assert sent_raw[:5] == [
        "*#13**15##",
        "*#13**16##",
        "*#13**23##",
        "*#13**24##",
        "*#1013**1##",
    ]


async def test_sweep_bus_profile_filtering(hass: HomeAssistant, attach_gateway) -> None:
    """Test sweep_bus filters queries according to gateway profile capabilities (#681)."""
    from unittest.mock import AsyncMock
    await async_setup_services(hass)

    # 1. MH200N: supports WHO 1, 2, 4, 16, but NOT WHO 5 or WHO 18
    mock_mh200n = MagicMock()
    mock_mh200n.send = AsyncMock()
    mock_mh200n.send_status_request = AsyncMock()
    mock_mh200n.send_paced = AsyncMock()
    mock_mh200n.is_follower = False
    mock_mh200n.delegated_away_whos = set()
    mock_mh200n.profile_supports_who = lambda who: who in (1, 2, 4, 16)
    mock_mh200n._profile_supports_who = mock_mh200n.profile_supports_who
    mac_mh200n = "00:03:50:aa:bb:20"
    attach_gateway(mac_mh200n, mock_mh200n)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SWEEP_BUS,
        {ATTR_GATEWAY: mac_mh200n},
        blocking=True,
    )

    # General requests must NOT include *#5*0##
    mock_mh200n.send_paced.assert_awaited_once_with(
        ["*#1*0##", "*#2*0##", "*#4*0##", "*#16*0*5##"]
    )
    sent_mh200n = [str(call.args[0]) for call in mock_mh200n.send_status_request.await_args_list]
    # Point queries must NOT include WHO 18 energy queries
    assert not any(raw.startswith("*#18*") for raw in sent_mh200n)

    # 2. F454: supports WHO 1, 2, 4, 16, 18, but NOT WHO 5
    mock_f454 = MagicMock()
    mock_f454.send = AsyncMock()
    mock_f454.send_status_request = AsyncMock()
    mock_f454.send_paced = AsyncMock()
    mock_f454.is_follower = False
    mock_f454.delegated_away_whos = set()
    mock_f454.profile_supports_who = lambda who: who in (1, 2, 4, 16, 18)
    mock_f454._profile_supports_who = mock_f454.profile_supports_who
    mac_f454 = "00:03:50:aa:bb:54"
    attach_gateway(mac_f454, mock_f454)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SWEEP_BUS,
        {ATTR_GATEWAY: mac_f454},
        blocking=True,
    )

    # General requests must NOT include *#5*0##
    mock_f454.send_paced.assert_awaited_once_with(
        ["*#1*0##", "*#2*0##", "*#4*0##", "*#16*0*5##"]
    )
    sent_f454 = [str(call.args[0]) for call in mock_f454.send_status_request.await_args_list]
    # Point queries MUST include WHO 18 energy queries
    assert "*#18*51*51##" in sent_f454

    # 3. MH202: supports WHO 1, 2, 4, 5, 16, 18
    mock_mh202 = MagicMock()
    mock_mh202.send = AsyncMock()
    mock_mh202.send_status_request = AsyncMock()
    mock_mh202.send_paced = AsyncMock()
    mock_mh202.is_follower = False
    mock_mh202.delegated_away_whos = set()
    mock_mh202.profile_supports_who = lambda who: True
    mock_mh202._profile_supports_who = mock_mh202.profile_supports_who
    mac_mh202 = "00:03:50:aa:bb:02"
    attach_gateway(mac_mh202, mock_mh202)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SWEEP_BUS,
        {ATTR_GATEWAY: mac_mh202},
        blocking=True,
    )

    # General requests MUST include *#5*0##
    mock_mh202.send_paced.assert_awaited_once_with(
        ["*#1*0##", "*#2*0##", "*#4*0##", "*#5*0##", "*#16*0*5##"]
    )
    sent_mh202 = [str(call.args[0]) for call in mock_mh202.send_status_request.await_args_list]
    assert "*#18*51*51##" in sent_mh202


async def test_sweep_bus_discovers_f520_active_power_sensor(hass: HomeAssistant, fast_bus_pacing) -> None:
    """Test sweep_bus sends Dimension 1200 query and successfully discovers active power sensors (#494)."""
    from unittest.mock import AsyncMock, patch

    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.dispatcher import async_dispatcher_send
    from OWNd.message import OWNMessage
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import CONF_ENTITY

    mac = "00:03:50:aa:bb:52"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.1.52", "mac": mac, "name": "F454"},
        unique_id=mac,
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True}),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
        patch("asyncio.sleep", AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        handler = hass.data[DOMAIN][mac][CONF_ENTITY]
        handler._on_event_connection_state_change(True)
        await hass.async_block_till_done()

        sent_frames: list[str] = []
        original_send = handler.send
        original_status = handler.send_status_request

        async def capture_send(msg):
            sent_frames.append(str(msg))
            return await original_send(msg)

        async def capture_status(msg):
            sent_frames.append(str(msg))
            return await original_status(msg)

        handler.send = capture_send
        handler.send_status_request = capture_status

        # Trigger sweep_bus for this gateway
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SWEEP_BUS,
            {ATTR_GATEWAY: mac},
            blocking=True,
        )

        # 1. Verify sweep_bus sent Dimension 113 instantaneous power query for address 52
        assert "*#18*52*113##" in sent_frames
        assert "*#18*52*51##" in sent_frames

        # 2. In response to Dimension 1200 query, F520 reports active power on Dimension 113
        # (*#18*52*113*1##: Sensor 52 reporting active power draw of 1 W)
        async_dispatcher_send(
            hass, f"myhome_message_{mac}", OWNMessage.parse("*#18*52*113*1##")
        )
        await hass.async_block_till_done()

        # 3. Verify active power sensor entity was discovered and registered
        registry = er.async_get(hass)
        power_unique_id = f"{mac}-18-52-power"
        power_entity_id = registry.async_get_entity_id("sensor", DOMAIN, power_unique_id)
        assert power_entity_id is not None

        power_state = hass.states.get(power_entity_id)
        assert power_state is not None
        assert power_state.state == "1"
        assert power_state.attributes.get("unit_of_measurement") == "W"
        assert power_state.attributes.get("device_class") == "power"

        # Also verify totalizer response on Dimension 51 discovers total energy sensor
        async_dispatcher_send(
            hass, f"myhome_message_{mac}", OWNMessage.parse("*#18*52*51*14159553##")
        )
        await hass.async_block_till_done()

        energy_unique_id = f"{mac}-18-52-total-energy"
        energy_entity_id = registry.async_get_entity_id("sensor", DOMAIN, energy_unique_id)
        assert energy_entity_id is not None
        energy_state = hass.states.get(energy_entity_id)
        assert energy_state is not None
        assert energy_state.state == "14159553"




async def test_stop_cover_calibration_service_forwards_gateway(hass: HomeAssistant) -> None:
    """myhome.stop_cover_calibration hands the optional gateway MAC to the cover helper."""
    from unittest.mock import AsyncMock, patch

    await async_setup_services(hass)
    with patch("custom_components.myhome.cover.async_stop_cover_calibration", AsyncMock(return_value=True)) as stop:
        await hass.services.async_call(DOMAIN, "stop_cover_calibration", {ATTR_GATEWAY: "00:03:50:aa:bb:cc"}, blocking=True)
    stop.assert_awaited_once_with(hass, gateway_mac="00:03:50:aa:bb:cc")


async def test_send_scenario_plus_command_service(hass: HomeAssistant, attach_gateway) -> None:
    """Test send_scenario_plus_command service sends expected frames for all actions."""
    from unittest.mock import AsyncMock

    await async_setup_services(hass)

    mock_handler = MagicMock()
    mock_handler.send = AsyncMock()
    gw_mac = "00:03:50:aa:bb:cc"
    attach_gateway(gw_mac, mock_handler)

    expected_frames = {
        "on": "*25*11#0*11##",
        "off": "*25*12*11##",
        "increase": "*25*13#0#5*11##",
        "decrease": "*25*14#0#5*11##",
        "stop": "*25*15*11##",
    }

    for action, expected_str in expected_frames.items():
        mock_handler.send.reset_mock()
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"gateway": gw_mac, "where": "11", "action": action},
            blocking=True,
        )
        assert mock_handler.send.call_count == 1
        sent_cmd = mock_handler.send.call_args[0][0]
        assert str(sent_cmd) == expected_str

    mock_handler.send.reset_mock()
    with pytest.raises(ServiceValidationError) as exc_fallback:
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"gateway": gw_mac, "where": "11", "action": "invalid_fallback"},
            blocking=True,
        )
    assert exc_fallback.value.translation_key == "scenario_plus_unknown_action"
    assert exc_fallback.value.translation_placeholders == {"action": "invalid_fallback"}
    mock_handler.send.assert_not_called()

    # Verify typed OWNScenarioPlusCommand branch when present in OWNd
    from unittest.mock import patch

    class MockScenarioPlusCommand:
        @classmethod
        def turn_on(cls, where: str) -> str:
            if "*" in where:
                raise ValueError("Invalid WHERE")
            return f"*25*11#0*{where}##"

        @classmethod
        def turn_off(cls, where: str) -> str:
            return f"*25*12*{where}##"

        @classmethod
        def increase(cls, where: str) -> str:
            return f"*25*13#0#5*{where}##"

        @classmethod
        def decrease(cls, where: str) -> str:
            return f"*25*14#0#5*{where}##"

        @classmethod
        def stop(cls, where: str) -> str:
            return f"*25*15*{where}##"

    with patch("OWNd.message.OWNScenarioPlusCommand", MockScenarioPlusCommand, create=True):
        for action, expected_str in expected_frames.items():
            mock_handler.send.reset_mock()
            await hass.services.async_call(
                DOMAIN,
                "send_scenario_plus_command",
                {"gateway": gw_mac, "where": "11", "action": action},
                blocking=True,
            )
            assert mock_handler.send.call_count == 1
            sent_cmd = mock_handler.send.call_args[0][0]
            assert str(sent_cmd) == expected_str

        mock_handler.send.reset_mock()
        with pytest.raises(ServiceValidationError) as exc_val_err:
            await hass.services.async_call(
                DOMAIN,
                "send_scenario_plus_command",
                {"gateway": gw_mac, "where": "11*1", "action": "on"},
                blocking=True,
            )
        assert exc_val_err.value.translation_key == "scenario_plus_command_invalid"
        assert exc_val_err.value.translation_placeholders == {"where": "11*1", "action": "on"}
        mock_handler.send.assert_not_called()

        mock_handler.send.reset_mock()
        with pytest.raises(ServiceValidationError) as exc_typed:
            await hass.services.async_call(
                DOMAIN,
                "send_scenario_plus_command",
                {"gateway": gw_mac, "where": "11", "action": "invalid"},
                blocking=True,
            )
        assert exc_typed.value.translation_key == "scenario_plus_unknown_action"
        assert exc_typed.value.translation_placeholders == {"action": "invalid"}
        mock_handler.send.assert_not_called()

    with pytest.raises(ServiceValidationError) as exc_gw:
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"gateway": "00:03:50:99:99:99", "where": "11", "action": "on"},
            blocking=True,
        )
    assert exc_gw.value.translation_key == "scenario_plus_gateway_not_found"
    assert exc_gw.value.translation_placeholders == {"gateway": "00:03:50:99:99:99"}

    with pytest.raises(ServiceValidationError) as exc_where:
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"gateway": gw_mac, "action": "on"},
            blocking=True,
        )
    assert exc_where.value.translation_key == "scenario_plus_missing_where"

    with pytest.raises(ServiceValidationError) as exc_blank:
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"gateway": gw_mac, "where": "   ", "action": "on"},
            blocking=True,
        )
    assert exc_blank.value.translation_key == "scenario_plus_missing_where"

    # Builder returns a command that fails its own validation
    with patch("OWNd.message.OWNScenarioPlusCommand.turn_on", return_value=MagicMock(is_valid=False)):
        with pytest.raises(ServiceValidationError) as exc_parse:
            await hass.services.async_call(
                DOMAIN,
                "send_scenario_plus_command",
                {"gateway": gw_mac, "where": "11", "action": "on"},
                blocking=True,
            )
        assert exc_parse.value.translation_key == "scenario_plus_command_invalid"
        assert exc_parse.value.translation_placeholders == {"where": "11", "action": "on"}

    # Wildcard where rejected by OWNScenarioPlusCommand builder with ValueError
    with pytest.raises(ServiceValidationError) as exc_wild:
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"gateway": gw_mac, "where": "11*1", "action": "on"},
            blocking=True,
        )
    assert exc_wild.value.translation_key == "scenario_plus_command_invalid"
    assert exc_wild.value.translation_placeholders == {"where": "11*1", "action": "on"}



async def test_send_scenario_plus_command_no_gateways(hass: HomeAssistant) -> None:
    """Test send_scenario_plus_command raises ServiceValidationError when no gateways are configured."""
    await async_setup_services(hass)

    with pytest.raises(ServiceValidationError) as exc_no_gw:
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"where": "11", "action": "on"},
            blocking=True,
        )
    assert exc_no_gw.value.translation_key == "scenario_plus_no_gateway"




@pytest.mark.parametrize(
    ("service", "data"),
    [
        (SERVICE_SEND_MESSAGE, {"gw_mac": "00:03:50:aa:bb:cc", ATTR_MESSAGE: "*1*1*12##"}),
        (SERVICE_SEND_MESSAGE, {ATTR_GATEWAY: "00:03:50:aa:bb:cc"}),
        (SERVICE_SYNC_TIME, {"gw_mac": "00:03:50:aa:bb:cc"}),
        ("sweep_bus", {"gw_mac": "00:03:50:aa:bb:cc"}),
        ("sweep_bus", {"force": "not_a_boolean"}),
        ("stop_cover_calibration", {"gw_mac": "00:03:50:aa:bb:cc"}),
        ("send_scenario_plus_command", {"gw_mac": "00:03:50:aa:bb:cc", "where": "11", "action": "on"}),
        ("send_scenario_plus_command", {"where": "11", "action": "on", "typo_key": True}),
    ],
)
async def test_services_reject_unknown_or_invalid_schema_keys(
    hass: HomeAssistant, attach_gateway, service, data
) -> None:
    """A misspelt key (#189: `gw_mac`) or invalid field raises at the Voluptuous layer."""
    from unittest.mock import AsyncMock

    import voluptuous as vol

    await async_setup_services(hass)
    mock_handler = MagicMock()
    mock_handler.send = AsyncMock()
    mock_handler.send_status_request = AsyncMock()
    attach_gateway("00:03:50:aa:bb:cc", mock_handler)

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, service, data, blocking=True)
    mock_handler.send.assert_not_called()
    mock_handler.send_status_request.assert_not_called()


async def test_send_scenario_plus_command_integer_and_none_fields(
    hass: HomeAssistant, attach_gateway
) -> None:
    """Integer `where` works and explicit `None` fields still trigger translated ServiceValidationErrors."""
    from unittest.mock import AsyncMock

    await async_setup_services(hass)
    mock_handler = MagicMock()
    mock_handler.send = AsyncMock()
    gw_mac = "00:03:50:aa:bb:cc"
    attach_gateway(gw_mac, mock_handler)

    await hass.services.async_call(
        DOMAIN,
        "send_scenario_plus_command",
        {"gateway": None, "where": 11, "action": "on"},
        blocking=True,
    )
    mock_handler.send.assert_called_once()
    assert str(mock_handler.send.call_args[0][0]) == "*25*11#0*11##"

    with pytest.raises(ServiceValidationError) as exc_none_where:
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"gateway": gw_mac, "where": None, "action": "on"},
            blocking=True,
        )
    assert exc_none_where.value.translation_key == "scenario_plus_missing_where"

    with pytest.raises(ServiceValidationError) as exc_none_action:
        await hass.services.async_call(
            DOMAIN,
            "send_scenario_plus_command",
            {"gateway": gw_mac, "where": "11", "action": None},
            blocking=True,
        )
    assert exc_none_action.value.translation_key == "scenario_plus_unknown_action"


def test_send_message_and_sync_time_have_selectors() -> None:
    """Both services are usable in the visual editor: every field has a selector (#189)."""
    from pathlib import Path

    import yaml

    services = yaml.safe_load(
        (Path(__file__).resolve().parent.parent / "custom_components" / "myhome" / "services.yaml").read_text()
    )
    for service in (SERVICE_SEND_MESSAGE, SERVICE_SYNC_TIME):
        for name, field in services[service]["fields"].items():
            assert "selector" in field, f"{service}.{name}"
    assert services[SERVICE_SEND_MESSAGE]["fields"][ATTR_MESSAGE]["required"] is True


# ── send_message / sync_time tell the caller when nothing was sent (#805 follow-up) ──


@pytest.fixture
async def sending_gateway(hass: HomeAssistant, attach_gateway):
    """One loaded gateway whose queue methods record what the actions hand over."""
    from unittest.mock import AsyncMock

    await async_setup_services(hass)
    handler = MagicMock()
    handler.log_id = "[F461]"
    handler.send = AsyncMock()
    handler.send_status_request = AsyncMock()
    attach_gateway("00:03:50:aa:bb:cc", handler)
    return handler


def test_send_message_schema_refuses_an_empty_message() -> None:
    """An empty frame is a missing one: refused by the registration schema, like `None` (#805 review)."""
    import voluptuous as vol

    from custom_components.myhome.services import SEND_MESSAGE_SCHEMA

    with pytest.raises(vol.Invalid):
        SEND_MESSAGE_SCHEMA({ATTR_MESSAGE: ""})
    assert SEND_MESSAGE_SCHEMA({ATTR_MESSAGE: "*1*1*12##"}) == {ATTR_MESSAGE: "*1*1*12##"}


@pytest.mark.parametrize("frame", ["garbage", "*1*1*", " ", "*1*1*12#", "*##", "*1*1##"])
async def test_send_message_raises_for_a_frame_that_does_not_parse(
    hass: HomeAssistant, sending_gateway, frame: str, caplog
) -> None:
    """B7-3: `garbage` / `*1*1*` used to log an ERROR and return success (local F461 HA, 2026-11-18)."""
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: frame}, blocking=True)
    assert err.value.translation_key == "send_message_invalid_frame"
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_placeholders == {"message": frame}
    assert f"Could not parse message `{frame}`, not sending it." in caplog.text
    sending_gateway.send.assert_not_awaited()
    sending_gateway.send_status_request.assert_not_awaited()


async def test_send_message_and_sync_time_raise_for_an_unknown_gateway(hass: HomeAssistant, sending_gateway) -> None:
    """A MAC that matches no loaded gateway sends nothing: the caller gets `gateway_not_found`."""
    for service, data in (
        (SERVICE_SEND_MESSAGE, {ATTR_GATEWAY: "00:03:50:99:99:99", ATTR_MESSAGE: "*1*1*12##"}),
        (SERVICE_SYNC_TIME, {ATTR_GATEWAY: "00:03:50:99:99:99"}),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(DOMAIN, service, data, blocking=True)
        assert err.value.translation_key == "gateway_not_found"
        assert err.value.translation_placeholders == {"gateway": "00:03:50:99:99:99"}
    sending_gateway.send.assert_not_awaited()


async def test_send_message_and_sync_time_raise_when_no_gateway_is_set_up(hass: HomeAssistant) -> None:
    """With no loaded entry both actions raise `no_gateway_loaded` instead of logging and returning."""
    await async_setup_services(hass)
    for service, data in ((SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: "*1*1*12##"}), (SERVICE_SYNC_TIME, {})):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(DOMAIN, service, data, blocking=True)
        assert err.value.translation_key == "no_gateway_loaded"


async def test_valid_calls_still_queue_their_frames(hass: HomeAssistant, sending_gateway) -> None:
    """The error paths change nothing for a valid call: one command, one request, two clock frames."""
    await hass.services.async_call(DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: "*1*1*12##"}, blocking=True)
    assert [str(c.args[0]) for c in sending_gateway.send.await_args_list] == ["*1*1*12##"]
    await hass.services.async_call(DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: "*#13**15##"}, blocking=True)
    assert [str(c.args[0]) for c in sending_gateway.send_status_request.await_args_list] == ["*#13**15##"]
    sending_gateway.send.reset_mock()
    sending_gateway.is_follower = False
    await hass.services.async_call(DOMAIN, SERVICE_SYNC_TIME, {}, blocking=True)
    await hass.services.async_call(DOMAIN, SERVICE_SYNC_TIME, {ATTR_GATEWAY: "00:03:50:aa:bb:cc"}, blocking=True)
    frames = [str(c.args[0]) for c in sending_gateway.send.await_args_list]
    assert len(frames) == 4
    assert all(f.startswith(("*#13**#22*", "*#13**#0*")) for f in frames)


@pytest.mark.parametrize("model", ("MyHomeServer1", "3488", "MH201", "F455"))
async def test_sync_time_skips_dim0_write_on_dim22_only_gateways(
    hass: HomeAssistant, attach_gateway, model: str
) -> None:
    """MyHomeServer1, 3488, MH201, and F455 skip redundant empty-WHERE *#13**#0*...## in sync_time."""
    from unittest.mock import AsyncMock

    await async_setup_services(hass)
    gw = MagicMock()
    gw.is_follower = False
    gw.model = model
    gw._model_key = model.upper()
    gw.send = AsyncMock()
    gw_mac = f"00:03:50:aa:cc:{len(model):02d}"
    attach_gateway(gw_mac, gw)

    await hass.services.async_call(
        DOMAIN, SERVICE_SYNC_TIME, {ATTR_GATEWAY: gw_mac}, blocking=True
    )
    sent = [str(call.args[0]) for call in gw.send.await_args_list]
    assert len(sent) == 1
    assert sent[0].startswith("*#13**#22*")


@pytest.mark.parametrize("model", ("L4686SDK", "3559"))
async def test_sync_time_sends_dim0_and_dim1_on_l4686sdk(
    hass: HomeAssistant, attach_gateway, model: str
) -> None:
    """L4686SDK NACKs DIM #22 and ACKs empty-WHERE DIM #0 (time) + DIM #1 (date) bus writes."""
    from unittest.mock import AsyncMock

    await async_setup_services(hass)
    gw = MagicMock()
    gw.is_follower = False
    gw.model = model
    gw._model_key = "L4686SDK" if model == "L4686SDK" else ""
    gw.gateway = MagicMock(model_name=model, model=model, profile=None)
    gw.config_entry = None
    gw.send = AsyncMock()
    gw_mac = f"00:03:50:aa:dd:{len(model):02d}"
    attach_gateway(gw_mac, gw)

    await hass.services.async_call(
        DOMAIN, SERVICE_SYNC_TIME, {ATTR_GATEWAY: gw_mac}, blocking=True
    )
    sent = [str(call.args[0]) for call in gw.send.await_args_list]
    assert len(sent) == 2
    assert sent[0].startswith("*#13**#0*")
    assert sent[1].startswith("*#13**#1*")


def test_record_gateway_trace_should_query_who13_time_fail_closed() -> None:
    """record_gateway_trace._should_query_who13_time fails closed on unknown/L4686SDK and honors live *15*27##."""
    from scripts.record_gateway_trace import _should_query_who13_time

    # Fail-closed when model is generic/unknown and *#13**15## returned no frames (e.g., L4686SDK ACK timeout)
    assert _should_query_who13_time("Generic", []) is False
    assert _should_query_who13_time("", []) is False
    assert _should_query_who13_time("unknown", []) is False
    assert _should_query_who13_time("Generic", ["*#13**15*27##"]) is False
    assert _should_query_who13_time("Generic", ["*#13*0*15*27##"]) is False

    # Confirmed live non-27 model code allows *#13**0## even with --model Generic
    assert _should_query_who13_time("Generic", ["*#13**15*2##"]) is True

    # Known non-L4686SDK model allows *#13**0## when empty, unless live *15*27## overrides wrong --model
    assert _should_query_who13_time("MH200N", []) is True
    assert _should_query_who13_time("F455", []) is True
    assert _should_query_who13_time("MH200N", ["*#13**15*27##"]) is False
    assert _should_query_who13_time("MH200N", ["*#13**15*2##", "*#13**15*27##"]) is False

    # Every canonical L4686SDK alias is blocked unconditionally
    for alias in (
        "L4686SDK",
        "4686SDK",
        "L4686USB",
        "L4686/USB",
        "NT4686SDK",
        "L4686-SDK",
        "BTicino L4686SDK",
        "Legrand 088230",
        "3559",
        "03559",
        "003559",
        "N4686SDK",
        "0 882 30",
        "0 035 59",
    ):
        assert _should_query_who13_time(alias, []) is False, alias
        assert _should_query_who13_time(alias, ["*#13**15*2##"]) is False, alias


async def test_newline_after_frame(hass, sending_gateway):
    # Deliberately invalid service input: published frame (test_services.py:777) plus a pasted newline.
    with pytest.raises(ServiceValidationError) as exc:
        await hass.services.async_call(
            DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: "*1*1*12##" + "\n"}, blocking=True
        )
    assert exc.value.translation_key == "send_message_invalid_frame"
    sending_gateway.send.assert_not_awaited()


async def test_non_ascii_digits_not_sent(hass, sending_gateway):
    # Localized decimal WHERE substituted into the good service example (tests/test_services.py:777).
    message = "*1*1*12##".replace("12", "\u0661\u0662")
    with pytest.raises(ServiceValidationError) as exc:
        await hass.services.async_call(
            DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: message}, blocking=True
        )
    assert exc.value.translation_key == "send_message_invalid_frame"
    sending_gateway.send.assert_not_awaited()


async def test_truncated_time_is_invalid(hass, sending_gateway):
    frame = "*#13**#0*15*00##"  # ownd/tests/test_message_protocol.py:256
    try:
        await hass.services.async_call(
            DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: frame}, blocking=True
        )
    except Exception as exc:
        assert isinstance(exc, ServiceValidationError), repr(exc)
        assert exc.translation_key == "send_message_invalid_frame"
        assert exc.translation_placeholders == {"message": frame}
    else:
        pytest.fail("accepted truncated clock")
    sending_gateway.send.assert_not_awaited()
    sending_gateway.send_status_request.assert_not_awaited()


@pytest.mark.parametrize("frame", ["*#18*51*52#2026#10##", "*22*1*1##"])
async def test_send_message_refuses_all_ownd_destructive_crash_frames(
    hass, sending_gateway, frame: str
) -> None:
    """WHO 18 dim 52 crash forms and bare WHO 22 power frames are refused before queueing."""
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: frame}, blocking=True
        )
    assert err.value.translation_key == "send_message_refused_frame"
    sending_gateway.send.assert_not_awaited()
    sending_gateway.send_status_request.assert_not_awaited()


async def test_send_message_rejects_signaling_nonce_frame(hass, sending_gateway) -> None:
    """OWNSignaling NONCE frames (*#123456789##) are rejected instead of sent as status requests."""
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: "*#123456789##"}, blocking=True
        )
    assert err.value.translation_key == "send_message_invalid_frame"
    sending_gateway.send.assert_not_awaited()
    sending_gateway.send_status_request.assert_not_awaited()


async def test_gateway_not_found_preserves_caller_input(hass, sending_gateway) -> None:
    """Unknown non-MAC gateway strings are echoed verbatim in gateway_not_found placeholders."""
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_MESSAGE,
            {ATTR_GATEWAY: "not-a-mac", ATTR_MESSAGE: "*1*1*12##"},
            blocking=True,
        )
    assert err.value.translation_key == "gateway_not_found"
    assert err.value.translation_placeholders == {"gateway": "not-a-mac"}


async def test_precautionary_refusal_is_not_a_confirmed_firmware_fault(
    hass, sending_gateway, monkeypatch
):
    # Safe split read from tests/test_dimension22_guard.py:43-48, intentionally blocked when the detector is absent.
    monkeypatch.setattr(services, "_is_dimension_22_crash_form", None)
    frame = "*#4*3#2#1*22##"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, SERVICE_SEND_MESSAGE, {ATTR_MESSAGE: frame}, blocking=True
        )
    sending_gateway.send.assert_not_awaited()
    sending_gateway.send_status_request.assert_not_awaited()
    assert "crashes the thermostat service" not in str(err.value), (
        "precautionary compatibility refusal presented as a confirmed crash"
    )


def test_destructive_frame_reason_returns_none_without_ownd_classifier(monkeypatch) -> None:
    """When running against an older OWNd without destructive_frame_reason, helper returns None."""
    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)
    assert services.destructive_frame_reason("*22*1*1##") is None


async def test_send_message_requires_admin_user(hass: HomeAssistant, sending_gateway) -> None:
    """myhome.send_message rejects non-admin and unknown users while allowing admins and system contexts."""
    # HA marks the very first created user as owner (always admin), so create
    # the owner before non-owner admin and regular users.
    owner_user = await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    admin_user = await hass.auth.async_create_user("Admin User", group_ids=[GROUP_ID_ADMIN])
    regular_user = await hass.auth.async_create_user("Regular User", group_ids=[GROUP_ID_USER])
    assert owner_user.is_owner is True
    assert admin_user.is_owner is False
    assert admin_user.is_admin is True
    assert regular_user.is_admin is False

    # Non-admin user is refused before dispatching commands or status requests
    for frame in ("*1*1*12##", "*#13**15##"):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_MESSAGE,
                {ATTR_MESSAGE: frame},
                blocking=True,
                context=Context(user_id=regular_user.id),
            )
    sending_gateway.send.assert_not_awaited()
    sending_gateway.send_status_request.assert_not_awaited()

    # Unknown user_id is also refused without sending anything
    with pytest.raises(UnknownUser):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_MESSAGE,
            {ATTR_MESSAGE: "*1*1*12##"},
            blocking=True,
            context=Context(user_id="nonexistent-user-id"),
        )
    sending_gateway.send.assert_not_awaited()

    # Admin user succeeds for both commands and status requests
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_MESSAGE,
        {ATTR_MESSAGE: "*1*1*12##"},
        blocking=True,
        context=Context(user_id=admin_user.id),
    )
    assert [str(c.args[0]) for c in sending_gateway.send.await_args_list] == ["*1*1*12##"]

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_MESSAGE,
        {ATTR_MESSAGE: "*#13**15##"},
        blocking=True,
        context=Context(user_id=admin_user.id),
    )
    assert [str(c.args[0]) for c in sending_gateway.send_status_request.await_args_list] == [
        "*#13**15##"
    ]

    # System context (no user_id, e.g., automations) continues to succeed
    sending_gateway.send.reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_MESSAGE,
        {ATTR_MESSAGE: "*1*0*12##"},
        blocking=True,
        context=Context(),
    )
    assert [str(c.args[0]) for c in sending_gateway.send.await_args_list] == ["*1*0*12##"]


async def test_sync_time_and_sweep_bus_require_admin_user(
    hass: HomeAssistant, sending_gateway
) -> None:
    """myhome.sync_time and myhome.sweep_bus reject non-admin/unknown users and allow admins/system."""
    from custom_components.myhome.services import SERVICE_SWEEP_BUS, SERVICE_SYNC_TIME

    sending_gateway.is_follower = False
    sending_gateway.send_paced = AsyncMock()
    owner_user = await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    admin_user = await hass.auth.async_create_user("Admin User", group_ids=[GROUP_ID_ADMIN])
    regular_user = await hass.auth.async_create_user("Regular User", group_ids=[GROUP_ID_USER])
    assert owner_user.is_owner is True
    assert admin_user.is_admin is True
    assert regular_user.is_admin is False

    for svc in (SERVICE_SYNC_TIME, SERVICE_SWEEP_BUS):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                svc,
                {},
                blocking=True,
                context=Context(user_id=regular_user.id),
            )
        with pytest.raises(UnknownUser):
            await hass.services.async_call(
                DOMAIN,
                svc,
                {},
                blocking=True,
                context=Context(user_id="nonexistent-user-id"),
            )
    sending_gateway.send.assert_not_awaited()
    sending_gateway.send_status_request.assert_not_awaited()
    sending_gateway.send_paced.assert_not_awaited()

    # Admin user succeeds for both services
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SYNC_TIME,
        {},
        blocking=True,
        context=Context(user_id=admin_user.id),
    )
    assert sending_gateway.send.await_count >= 1

    with patch("custom_components.myhome.services.asyncio.sleep", AsyncMock()):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SWEEP_BUS,
            {},
            blocking=True,
            context=Context(user_id=admin_user.id),
        )
    sending_gateway.send_paced.assert_awaited_once()

    # System context (e.g. automations) also succeeds
    sending_gateway.send.reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SYNC_TIME,
        {},
        blocking=True,
        context=Context(),
    )
    assert sending_gateway.send.await_count >= 1


async def test_stop_cover_calibration_does_not_lazy_import_cover(hass: HomeAssistant) -> None:
    """stop_cover_calibration delegates directly to cover_calibration without importing cover.py."""
    import sys

    await async_setup_services(hass)
    saved_cover = sys.modules.pop("custom_components.myhome.cover", None)
    try:
        with patch(
            "custom_components.myhome.services.async_stop_cover_calibration",
            AsyncMock(return_value=True),
        ) as stop:
            await hass.services.async_call(
                DOMAIN,
                "stop_cover_calibration",
                {ATTR_GATEWAY: "00:03:50:aa:bb:cc"},
                blocking=True,
            )
        assert "custom_components.myhome.cover" not in sys.modules
        stop.assert_awaited_once_with(hass, gateway_mac="00:03:50:aa:bb:cc")
    finally:
        if saved_cover is not None:
            sys.modules["custom_components.myhome.cover"] = saved_cover


async def test_sync_time_passes_tzinfo_without_zoneinfo_io(
    hass: HomeAssistant, sending_gateway
) -> None:
    """myhome.sync_time passes cached tzinfo (no ZoneInfo I/O) and keeps str placeholder on error."""
    import datetime as dt
    from zoneinfo import ZoneInfo

    from homeassistant.util import dt as dt_util

    sending_gateway.is_follower = False
    await hass.config.async_update(time_zone="Europe/Brussels")
    brussels_tz = dt_util.get_default_time_zone()
    fixed_summer = dt.datetime(2026, 7, 15, 16, 30, 45, tzinfo=brussels_tz)

    with (
        patch(
            "OWNd.message.gateway.ZoneInfo",
            side_effect=AssertionError("ZoneInfo must not be called on the event loop"),
        ),
        patch("custom_components.myhome.services.dt_util.now", return_value=fixed_summer),
    ):
        await hass.services.async_call(DOMAIN, SERVICE_SYNC_TIME, {}, blocking=True)
        await hass.services.async_call(
            DOMAIN, SERVICE_SYNC_TIME, {ATTR_GATEWAY: "00:03:50:aa:bb:cc"}, blocking=True
        )
    assert [str(c.args[0]) for c in sending_gateway.send.await_args_list] == [
        "*#13**#22*16*30*45*002*03*15*07*2026##",
        "*#13**#0*16*30*45*002##",
        "*#13**#22*16*30*45*002*03*15*07*2026##",
        "*#13**#0*16*30*45*002##",
    ]
    sending_gateway.send.reset_mock()

    # Non-whole-hour zone raises ServiceValidationError with a plain str placeholder and zero ZoneInfo I/O
    await hass.config.async_update(time_zone="Asia/Kolkata")
    with patch(
        "OWNd.message.gateway.ZoneInfo",
        side_effect=AssertionError("ZoneInfo must not be called on the event loop"),
    ):
        with pytest.raises(ServiceValidationError) as exc_info:
            await hass.services.async_call(DOMAIN, SERVICE_SYNC_TIME, {}, blocking=True)
        assert exc_info.value.translation_key == "sync_time_unsupported_offset"
        assert exc_info.value.translation_placeholders is not None
        assert type(exc_info.value.translation_placeholders["timezone"]) is str
        assert exc_info.value.translation_placeholders["timezone"] == "Asia/Kolkata"

        # Direct helper fallback label paths when tz_name is omitted (ZoneInfo.key & fixed-offset tzinfo)
        kolkata_tz = dt_util.get_default_time_zone()
        assert isinstance(kolkata_tz, ZoneInfo)
        with pytest.raises(ServiceValidationError) as exc_key:
            services._build_time_sync_commands(kolkata_tz)
        assert exc_key.value.translation_placeholders == {
            "timezone": "Asia/Kolkata",
            "error": "UTC offset +05:30 is not a whole number of hours",
        }

        fixed_half = dt.timezone(dt.timedelta(hours=5, minutes=30))
        with pytest.raises(ServiceValidationError) as exc_fixed:
            services._build_time_sync_commands(fixed_half)
        assert exc_fixed.value.translation_placeholders == {
            "timezone": "UTC+05:30",
            "error": "UTC offset +05:30 is not a whole number of hours",
        }
    sending_gateway.send.assert_not_awaited()


async def test_send_scenario_plus_command_requires_admin_user(
    hass: HomeAssistant, sending_gateway
) -> None:
    """myhome.send_scenario_plus_command rejects non-admin/unknown users and allows admins/system."""
    from custom_components.myhome.const import SERVICE_SEND_SCENARIO_PLUS_COMMAND

    owner_user = await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    admin_user = await hass.auth.async_create_user("Admin User", group_ids=[GROUP_ID_ADMIN])
    regular_user = await hass.auth.async_create_user("Regular User", group_ids=[GROUP_ID_USER])
    assert owner_user.is_owner is True
    assert admin_user.is_admin is True
    assert regular_user.is_admin is False

    payload = {"where": "11", "action": "on"}
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_SCENARIO_PLUS_COMMAND,
            payload,
            blocking=True,
            context=Context(user_id=regular_user.id),
        )
    with pytest.raises(UnknownUser):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_SCENARIO_PLUS_COMMAND,
            payload,
            blocking=True,
            context=Context(user_id="nonexistent-user-id"),
        )
    sending_gateway.send.assert_not_awaited()

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_SCENARIO_PLUS_COMMAND,
        payload,
        blocking=True,
        context=Context(user_id=admin_user.id),
    )
    assert [str(c.args[0]) for c in sending_gateway.send.await_args_list] == ["*25*11#0*11##"]

    sending_gateway.send.reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_SCENARIO_PLUS_COMMAND,
        {"where": "11", "action": "off"},
        blocking=True,
        context=Context(),
    )
    assert [str(c.args[0]) for c in sending_gateway.send.await_args_list] == ["*25*12*11##"]


@pytest.mark.parametrize("simulate_ha_2026_8", [False, True])
async def test_cover_admin_entity_services_enforce_admin_on_current_and_2026_8_ha(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    simulate_ha_2026_8: bool,
) -> None:
    """calibrate_cover, set_cover_travel_time, and reset_cover_travel_time require admin on HA >= 2026.9 and HA 2026.8."""
    import voluptuous as vol
    from homeassistant.helpers import config_validation as cv
    from homeassistant.helpers import entity_platform
    from homeassistant.helpers.entity import Entity
    from homeassistant.helpers.entity_platform import DATA_DOMAIN_PLATFORM_ENTITIES

    from custom_components.myhome import cover as cover_mod
    from custom_components.myhome.const import (
        SERVICE_CALIBRATE_COVER,
        SERVICE_RESET_COVER_TRAVEL_TIME,
        SERVICE_SET_COVER_TRAVEL_TIME,
    )
    from custom_components.myhome.typing_compat import as_any

    class _DummyCover(Entity):
        entity_id = "cover.test_shutter"

        def __init__(self) -> None:
            self.hass = hass
            self.async_calibrate = AsyncMock()
            self.async_set_travel_time = AsyncMock()
            self.async_reset_travel_time = AsyncMock()

    dummy_cover = _DummyCover()
    platform_entities = hass.data.setdefault(DATA_DOMAIN_PLATFORM_ENTITIES, {}).setdefault(
        ("cover", DOMAIN), {}
    )
    platform_entities[dummy_cover.entity_id] = dummy_cover

    fake_platform = MagicMock(spec=entity_platform.EntityPlatform)
    fake_platform.domain_platform_entities = platform_entities

    if simulate_ha_2026_8:
        def _legacy_register(
            hass_arg,
            service_domain,
            service_name,
            *,
            entity_domain,
            func,
            schema,
        ) -> None:  # pragma: no cover - never invoked once signature lacks admin_only
            raise AssertionError("Legacy signature without admin_only must use fallback")

        monkeypatch.setattr(
            cover_mod.service_helper,
            "async_register_platform_entity_service",
            _legacy_register,
        )

    registrar = cover_mod._AdminPlatformEntityServiceRegistrar(fake_platform)
    set_schema = {
        vol.Optional("travel_time"): vol.Coerce(float),
        vol.Optional("copied_from"): cv.string,
    }
    for svc_name, schema, func_name in (
        (SERVICE_CALIBRATE_COVER, as_any({}), "async_calibrate"),
        (SERVICE_SET_COVER_TRAVEL_TIME, as_any(set_schema), "async_set_travel_time"),
        (SERVICE_RESET_COVER_TRAVEL_TIME, as_any({}), "async_reset_travel_time"),
    ):
        registrar.async_register_platform_entity_service(
            hass,
            DOMAIN,
            svc_name,
            entity_domain="cover",
            schema=schema,
            func=func_name,
        )
        # Re-registering an already registered service is a safe no-op
        registrar.async_register_platform_entity_service(
            hass,
            DOMAIN,
            svc_name,
            entity_domain="cover",
            schema=schema,
            func=func_name,
        )

    owner_user = await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    admin_user = await hass.auth.async_create_user("Admin User", group_ids=[GROUP_ID_ADMIN])
    regular_user = await hass.auth.async_create_user("Regular User", group_ids=[GROUP_ID_USER])
    assert owner_user.is_owner is True
    assert admin_user.is_admin is True
    assert regular_user.is_admin is False

    service_cases = (
        (SERVICE_CALIBRATE_COVER, {"entity_id": dummy_cover.entity_id}, dummy_cover.async_calibrate),
        (
            SERVICE_SET_COVER_TRAVEL_TIME,
            {"entity_id": dummy_cover.entity_id, "travel_time": 24.5},
            dummy_cover.async_set_travel_time,
        ),
        (
            SERVICE_RESET_COVER_TRAVEL_TIME,
            {"entity_id": dummy_cover.entity_id},
            dummy_cover.async_reset_travel_time,
        ),
    )

    for svc_name, data, mock_method in service_cases:
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                svc_name,
                data,
                blocking=True,
                context=Context(user_id=regular_user.id),
            )
        with pytest.raises(UnknownUser):
            await hass.services.async_call(
                DOMAIN,
                svc_name,
                data,
                blocking=True,
                context=Context(user_id="nonexistent-user-id"),
            )
        mock_method.assert_not_awaited()

        await hass.services.async_call(
            DOMAIN,
            svc_name,
            data,
            blocking=True,
            context=Context(user_id=admin_user.id),
        )
        assert mock_method.await_count == 1

        await hass.services.async_call(
            DOMAIN,
            svc_name,
            data,
            blocking=True,
            context=Context(),
        )
        assert mock_method.await_count == 2

    dummy_cover.async_set_travel_time.assert_awaited_with(travel_time=24.5)


async def test_announce_service_schema_and_validation(
    hass: HomeAssistant, attach_gateway
) -> None:
    """myhome.announce enforces closed schema, bool rejection, bounds, XOR, tuner filtering, and multi-gateway fan-out."""
    import voluptuous as vol

    from custom_components.myhome.const import SERVICE_ANNOUNCE
    from custom_components.myhome.decoder_pool import DecoderPool
    from custom_components.myhome.media_player_announce import AnnouncementRequest

    await async_setup_services(hass)
    assert hass.services.has_service(DOMAIN, SERVICE_ANNOUNCE)

    # 1. Closed schema rejects unknown keys; bools, non-tts tts_entity, and out-of-range numerics rejected
    for bad_data in (
        {"entity_id": "media_player.z1", "message": "Hi", "unknown_field": 1},
        {"entity_id": "media_player.z1", "message": "Hi", "tts_entity": "light.not_tts"},
        {"entity_id": "media_player.z1", "message": "Hi", "volume": True},
        {"entity_id": "media_player.z1", "message": "Hi", "volume": 1.5},
        {"entity_id": "media_player.z1", "message": "Hi", "lead_in_ms": False},
        {"entity_id": "media_player.z1", "message": "Hi", "lead_in_ms": 2500},
        {"entity_id": "media_player.z1", "message": "Hi", "timeout": True},
        {"entity_id": "media_player.z1", "message": "Hi", "timeout": 2.0},
    ):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(DOMAIN, SERVICE_ANNOUNCE, bad_data, blocking=True)

    # 2. XOR validation: neither, blank, or both message & media_content_id -> announce_invalid_source
    for xor_bad in (
        {"entity_id": "media_player.z1"},
        {"entity_id": "media_player.z1", "message": "   "},
        {"entity_id": "media_player.z1", "message": "Hi", "media_content_id": "http://a/b.mp3"},
    ):
        with pytest.raises(ServiceValidationError) as exc_xor:
            await hass.services.async_call(DOMAIN, SERVICE_ANNOUNCE, xor_bad, blocking=True)
        assert exc_xor.value.translation_key == "announce_invalid_source"

    def _mock_zone(entity_id: str, *, available: bool = True) -> MagicMock:
        z = MagicMock()
        z.entity_id = entity_id
        z.available = available
        return z

    # 3. Entry without runtime_data / non-LOADED / stopped coordinator are skipped;
    #    non-zone/tuner/unavailable entities yield announce_no_target_zones
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.exceptions import HomeAssistantError

    entry_legacy = attach_gateway("00:03:50:11:11:01", MagicMock(), legacy_only=True)
    entry_legacy.mock_state(hass, ConfigEntryState.LOADED)
    entry_unloaded = attach_gateway("00:03:50:11:11:09", MagicMock())
    entry_unloaded.mock_state(hass, ConfigEntryState.FAILED_UNLOAD)
    entry_unloaded.runtime_data.media_players["media_player.z_failed"] = _mock_zone(
        "media_player.z_failed"
    )
    entry_stopping = attach_gateway("00:03:50:11:11:08", MagicMock())
    entry_stopping.mock_state(hass, ConfigEntryState.LOADED)
    stopped_coord = MagicMock()
    stopped_coord._is_stopped.return_value = True
    stopped_coord.async_stop = AsyncMock()
    entry_stopping.runtime_data.announcement_coordinator = stopped_coord
    entry_stopping.runtime_data.media_players["media_player.z_stopping"] = _mock_zone(
        "media_player.z_stopping"
    )

    gw1_mock = MagicMock()
    gw1_mock.close_listener = AsyncMock(return_value=True)
    entry_gw1 = attach_gateway("00:03:50:11:11:02", gw1_mock)
    entry_gw1.mock_state(hass, ConfigEntryState.LOADED)
    entry_gw1.runtime_data.media_players["media_player.z1"] = _mock_zone("media_player.z1")
    entry_gw1.runtime_data.media_players["media_player.z1_b"] = _mock_zone("media_player.z1_b")
    entry_gw1.runtime_data.media_players["media_player.z_unavail"] = _mock_zone(
        "media_player.z_unavail", available=False
    )
    for ignored_target in (
        ["media_player.radio_tuner", "media_player.z_unavail"],
        "media_player.z_failed",
        "media_player.z_stopping",
    ):
        with pytest.raises(ServiceValidationError) as exc_no_zones:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_ANNOUNCE,
                {"entity_id": ignored_target, "message": "Hello"},
                blocking=True,
            )
        assert exc_no_zones.value.translation_key == "announce_no_target_zones"

    # 4. Matched gateway with no configured decoder pool -> announce_no_decoders (explicit & wildcard)
    for uncfg_target in ("media_player.z1", "all"):
        with pytest.raises(ServiceValidationError) as exc_no_dec:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_ANNOUNCE,
                {"entity_id": uncfg_target, "message": "Hello"},
                blocking=True,
            )
        assert exc_no_dec.value.translation_key == "announce_no_decoders"

    # 5. Multi-gateway fan-out with tuner filtering, explicit caller order, and full parameter forwarding
    coord1 = MagicMock()
    coord1._is_stopped.return_value = False
    coord1.async_announce = AsyncMock()
    coord1.async_stop = AsyncMock()
    entry_gw1.runtime_data.decoder_pool = DecoderPool(hass, {"media_player.dec1": 1})
    entry_gw1.runtime_data.announcement_coordinator = coord1

    gw2_mock = MagicMock()
    gw2_mock.close_listener = AsyncMock(return_value=True)
    entry_gw2 = attach_gateway("00:03:50:11:11:03", gw2_mock)
    entry_gw2.mock_state(hass, ConfigEntryState.LOADED)
    entry_gw2.runtime_data.media_players["media_player.z2"] = _mock_zone("media_player.z2")
    coord2 = MagicMock()
    coord2._is_stopped.return_value = False
    coord2.async_announce = AsyncMock()
    coord2.async_stop = AsyncMock()
    entry_gw2.runtime_data.decoder_pool = DecoderPool(hass, {"media_player.dec2": 1})
    entry_gw2.runtime_data.announcement_coordinator = coord2

    # Unconfigured third gateway & incompatible-only fourth gateway do NOT poison
    # entity_id: "all" / area_id, while explicit targeting still raises
    gw3_mock = MagicMock()
    gw3_mock.close_listener = AsyncMock(return_value=True)
    entry_gw3 = attach_gateway("00:03:50:11:11:04", gw3_mock)
    entry_gw3.mock_state(hass, ConfigEntryState.LOADED)
    entry_gw3.runtime_data.media_players["media_player.z3_nodec"] = _mock_zone(
        "media_player.z3_nodec"
    )

    gw4_mock = MagicMock()
    gw4_mock.close_listener = AsyncMock(return_value=True)
    entry_gw4 = attach_gateway("00:03:50:11:11:05", gw4_mock)
    entry_gw4.mock_state(hass, ConfigEntryState.LOADED)
    z4_incompat = _mock_zone("media_player.z4_incompat")
    z4_incompat._has_announce_compatible_decoder = MagicMock(return_value=False)
    entry_gw4.runtime_data.media_players["media_player.z4_incompat"] = z4_incompat
    coord4 = MagicMock()
    coord4._is_stopped.return_value = False
    coord4.async_announce = AsyncMock()
    coord4.async_stop = AsyncMock()
    entry_gw4.runtime_data.decoder_pool = DecoderPool(hass, {"media_player.dec4": 1})
    entry_gw4.runtime_data.announcement_coordinator = coord4

    await hass.services.async_call(
        DOMAIN,
        SERVICE_ANNOUNCE,
        {
            "entity_id": ["media_player.z1_b", "media_player.radio_tuner", "media_player.z1", "media_player.z2"],
            "message": "  Doorbell  ",
            "tts_entity": "tts.piper",
            "language": "nl",
            "tts_options": {"voice": "mls"},
            "pre_announce_url": "  /local/chime.mp3  ",
            "volume": 0.5,
            "restore": False,
            "lead_in_ms": 600,
            "timeout": 45.0,
        },
        blocking=True,
    )

    # Explicit entity_id order preserved: z1_b precedes z1 deterministically
    coord1.async_announce.assert_awaited_once_with(
        AnnouncementRequest(
            target_zones=("media_player.z1_b", "media_player.z1"),
            message="Doorbell",
            tts_entity="tts.piper",
            language="nl",
            tts_options={"voice": "mls"},
            media_content_id=None,
            media_content_type="music",
            pre_announce_url="/local/chime.mp3",
            volume=0.5,
            restore=False,
            lead_in_ms=600,
            timeout=45.0,
        )
    )
    coord2.async_announce.assert_awaited_once_with(
        AnnouncementRequest(
            target_zones=("media_player.z2",),
            message="Doorbell",
            tts_entity="tts.piper",
            language="nl",
            tts_options={"voice": "mls"},
            media_content_id=None,
            media_content_type="music",
            pre_announce_url="/local/chime.mp3",
            volume=0.5,
            restore=False,
            lead_in_ms=600,
            timeout=45.0,
        )
    )

    # 6. F-2 / Audit #6: entity_id: all expands to configured gateways and skips unconfigured GW3
    coord1.async_announce.reset_mock()
    coord2.async_announce.reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_ANNOUNCE,
        {
            "entity_id": "all",
            "message": "Whole house",
            "language": "   ",
            "media_content_type": "   ",
        },
        blocking=True,
    )
    assert coord1.async_announce.await_args.args[0].target_zones == (
        "media_player.z1",
        "media_player.z1_b",
    )
    assert coord1.async_announce.await_args.args[0].language is None
    assert coord1.async_announce.await_args.args[0].media_content_type == "music"
    assert coord2.async_announce.await_args.args[0].target_zones == ("media_player.z2",)

    # Single-gateway direct execution path + explicit unconfigured gateway still raises announce_no_decoders
    coord1.async_announce.reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_ANNOUNCE,
        {"entity_id": "media_player.z1", "media_content_id": "  /local/chime.mp3  "},
        blocking=True,
    )
    coord1.async_announce.assert_awaited_once()
    assert coord1.async_announce.await_args.args[0].media_content_id == "/local/chime.mp3"

    with pytest.raises(ServiceValidationError) as exc_explicit_gw3:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_ANNOUNCE,
            {"entity_id": ["media_player.z1", "media_player.z3_nodec"], "message": "Hi"},
            blocking=True,
        )
    assert exc_explicit_gw3.value.translation_key == "announce_no_decoders"

    with pytest.raises(ServiceValidationError) as exc_explicit_gw4:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_ANNOUNCE,
            {"entity_id": ["media_player.z1", "media_player.z4_incompat"], "message": "Hi"},
            blocking=True,
        )
    assert exc_explicit_gw4.value.translation_key == "announce_no_compatible_decoders"
    coord4.async_announce.assert_not_awaited()

    # 7. Audit #6: partial multi-gateway failure awaits sibling task cleanly before re-raising
    gw2_finished = False

    async def _gw1_fail(_req: AnnouncementRequest) -> None:
        raise HomeAssistantError("gw1 queue full")

    async def _gw2_slow(_req: AnnouncementRequest) -> None:
        nonlocal gw2_finished
        await asyncio.sleep(0)
        gw2_finished = True

    coord1.async_announce = AsyncMock(side_effect=_gw1_fail)
    coord2.async_announce = AsyncMock(side_effect=_gw2_slow)
    with pytest.raises(HomeAssistantError, match="gw1 queue full"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_ANNOUNCE,
            {"entity_id": ["media_player.z1", "media_player.z2"], "message": "Partial fail"},
            blocking=True,
        )
    assert gw2_finished is True

    # 8. Audit #6: external cancellation of multi-gateway announce cancels & awaits all sibling tasks
    gw_started = asyncio.Event()
    gw_cancelled = 0

    async def _gw_hang(_req: AnnouncementRequest) -> None:
        nonlocal gw_cancelled
        gw_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            gw_cancelled += 1
            raise

    coord1.async_announce = AsyncMock(side_effect=_gw_hang)
    coord2.async_announce = AsyncMock(side_effect=_gw_hang)
    call_task = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            SERVICE_ANNOUNCE,
            {"entity_id": ["media_player.z1", "media_player.z2"], "message": "Cancel me"},
            blocking=True,
        )
    )
    await gw_started.wait()
    await asyncio.sleep(0)
    call_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call_task
    assert gw_cancelled == 2

    # 9. area_id target spanning configured GW1 + unconfigured GW3 + incompatible GW4 succeeds on GW1
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import entity_registry as er

    area_reg = ar.async_get(hass)
    ent_reg = er.async_get(hass)
    living = area_reg.async_get_or_create("Living")
    incompat_only_area = area_reg.async_get_or_create("IncompatOnly")
    e_z1 = ent_reg.async_get_or_create("media_player", DOMAIN, "uid_z1", suggested_object_id="z1")
    e_z3 = ent_reg.async_get_or_create(
        "media_player", DOMAIN, "uid_z3_nodec", suggested_object_id="z3_nodec"
    )
    e_z4 = ent_reg.async_get_or_create(
        "media_player", DOMAIN, "uid_z4_incompat", suggested_object_id="z4_incompat"
    )
    ent_reg.async_update_entity(e_z1.entity_id, area_id=living.id)
    ent_reg.async_update_entity(e_z3.entity_id, area_id=living.id)
    ent_reg.async_update_entity(e_z4.entity_id, area_id=incompat_only_area.id)
    coord1.async_announce = AsyncMock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_ANNOUNCE,
        {"area_id": living.id, "message": "Area broadcast"},
        blocking=True,
    )
    coord1.async_announce.assert_awaited_once()
    assert coord1.async_announce.await_args.args[0].target_zones == ("media_player.z1",)

    with pytest.raises(ServiceValidationError) as exc_incompat_area:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_ANNOUNCE,
            {"area_id": incompat_only_area.id, "message": "Only incompatible"},
            blocking=True,
        )
    assert exc_incompat_area.value.translation_key == "announce_no_compatible_decoders"
    for e in (entry_legacy, entry_stopping, entry_gw1, entry_gw2, entry_gw3, entry_gw4):
        e.mock_state(hass, ConfigEntryState.NOT_LOADED)
