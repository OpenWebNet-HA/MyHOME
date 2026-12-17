"""Test services module directly."""
import asyncio
import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import entity_registry as er
from OWNd.exceptions import OWNConnectionError, OWNError, OWNNackError, OWNTimeoutError
from OWNd.message import OWNCommand, OWNMessage
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import services
from custom_components.myhome.const import (
    ATTR_GATEWAY,
    ATTR_MESSAGE,
    DOMAIN,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.expose import ExposeManager
from custom_components.myhome.services import (
    _DEFAULT_ENERGY_SWEEP_ADDRESSES,
    SERVICE_SEND_MESSAGE,
    SERVICE_SWEEP_BUS,
    SERVICE_SYNC_TIME,
    _energy_sweep_queries,
    _get_gateway_handler,
    _handler_refuses_frame,
    _handler_supports_who,
    _is_sweep_handler_stopping,
    _known_energy_sweep_addresses,
    _known_energy_sweep_addresses_found,
    _normalize_energy_sweep_address,
    _point_query_outcome,
    _send_point_query,
    async_setup_services,
)
from tests.test_multi_gateway import _create_mock_gateway
from tests.test_who18_load_control_actuators import _dispatch_raw, _setup_entry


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
    """Test sweep_bus sends Dimension 113 and discovers active power sensors (#494)."""
    from unittest.mock import AsyncMock, patch

    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.dispatcher import async_dispatcher_send
    from OWNd.message import OWNMessage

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
            if msg.who == 18:
                # The worker is mocked out. Acknowledge the read before the event arrives.
                written = asyncio.get_running_loop().create_future()
                written._empty_reply = True
                written.set_result(asyncio.get_running_loop().time())
                return written
            return await original_status(msg)

        handler.send = capture_send
        handler.send_status_request = capture_status
        handler.sending_workers = []  # capture_status replaces the completed setup mocks.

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

        # 2. The F520 reports active power on Dimension 113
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




# ── WHO 18 sweep on an F455, which takes 10 s to give up on a read that nothing answers ──

F455_MAC = "00:03:50:aa:bb:55"
PRIMARY_MAC = "00:03:50:aa:bb:61"
ENERGY_READS = [
    f"*#18*{where}*{dimension}##"
    for where in (*(f"5{n}" for n in range(1, 10)), *(f"7{n}#0" for n in range(1, 10)))
    for dimension in (51, 113)
]
ACTUATOR_READS = [f"*#18*7{n}#0*71##" for n in range(1, 10)]
# A gateway double without delivery feedback gets the full scan after the first power probe.
UNCONFIRMED_READS = ["*#18*51*113##", "*#18*51*51##", *ENERGY_READS[2:], *ACTUATOR_READS]
SWEEP_LIMITED = "WHO 18 sweep limited"


def _recorded(gateway):
    """Record what ``gateway`` would send instead of queueing it."""
    gateway.send_status_request = AsyncMock()
    gateway.send_paced = AsyncMock()
    return gateway


async def _sweep_who18(hass: HomeAssistant, gateway, **data) -> list[str]:
    """Sweep ``gateway`` and return the WHO 18 reads it sent."""
    gateway.send_status_request.reset_mock()
    await async_setup_services(hass)
    with patch("asyncio.sleep", AsyncMock()):  # the pause between two queries is not under test
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: gateway.mac, **data}, blocking=True
        )
    sent = [str(call.args[0]) for call in gateway.send_status_request.await_args_list]
    assert sent[:2] == ["*#13**15##", "*#13**16##"]  # the rest of the sweep is not limited
    gateway.send_paced.assert_awaited()
    return [frame for frame in sent if frame.startswith("*#18*")]


def _limit_logs(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if SWEEP_LIMITED in r.getMessage()]


@pytest.mark.parametrize(
    ("raw", "address"),
    [
        # Meters 5N, N = 1..255
        ("51", "51"), ("51#0", "51"), (" 52 ", "52"), ("511", "511"), ("5255", "5255"),
        ("5", None), ("50", None), ("501", None), ("5256", None), ("51#1", None), ("51#4#01", None),
        # Actuators 7N#M, N = 1..63, M = 0..3; an entity keeps 71#0 as 71
        ("71", "71#0"), ("71#0", "71#0"), ("71#3", "71#3"), ("763", "763#0"), ("763#0", "763#0"),
        ("7", None), ("70", None), ("764#0", None), ("71#4", None), ("71#4#01", None),
        # Extended meters 91N, N = 1..256
        ("911", "911"), ("91256", "91256"), ("91", None), ("910", None), ("91257", None),
        # Stop&Go, the general address, no address, and what is no string
        ("11", None), ("0", None), ("", None), (None, None), (51, None),
    ],
)
def test_normalize_energy_sweep_address(raw: object, address: str | None) -> None:
    """Only the addresses a WHO 18 measurement read can go to are kept, in their wire form."""
    assert _normalize_energy_sweep_address(raw) == address


def test_energy_sweep_queries_of_the_default_slots() -> None:
    """All 18 slots are 36 reads, and 9 more where the gateway serves the actuator status."""
    assert _energy_sweep_queries(_DEFAULT_ENERGY_SWEEP_ADDRESSES, actuator_status=False) == ENERGY_READS
    assert (
        _energy_sweep_queries(_DEFAULT_ENERGY_SWEEP_ADDRESSES, actuator_status=True)
        == ENERGY_READS + ACTUATOR_READS
    )


async def test_sweep_bus_on_an_f455_without_known_meters_reads_the_factory_address_only(
    hass: HomeAssistant, caplog
) -> None:
    """2 reads instead of 45: 43 unanswered ones held the command queue of a live F455 for 430 s."""
    _, f455 = _create_mock_gateway(hass, F455_MAC, name="F455")
    _recorded(f455)

    with caplog.at_level("INFO", logger="custom_components.myhome"):
        assert await _sweep_who18(hass, f455) == ["*#18*51*51##", "*#18*51*113##"]
        (message,) = _limit_logs(caplog)
        assert message.startswith(f"{services.sweep_log_id(f455)} {SWEEP_LIMITED} to the known or default address(es) 51: F455")
        assert "force: true" in message
        assert F455_MAC not in message

        # force: true still scans every slot, and has no limit to report.
        caplog.clear()
        assert await _sweep_who18(hass, f455, force=True) == ENERGY_READS + ACTUATOR_READS
        assert _limit_logs(caplog) == []


async def _setup_sweep_entry(hass: HomeAssistant, *, model: str) -> MockConfigEntry:
    """Keep background startup discovery out of the service's command queue."""
    with patch.object(services.gw_module.MyHOMEGatewayHandler, "initial_discovery"):
        return await _setup_entry(hass, model=model)


async def test_sweep_bus_on_an_f455_reads_the_meters_and_actuators_it_discovered(
    hass: HomeAssistant,
) -> None:
    """Real entities, built from captured frames (#466, #453): meter 52, actuator 75, F523 actuator 72."""
    entry = await _setup_sweep_entry(hass, model="F455")
    f455 = _recorded(entry.runtime_data.gateway)
    f455.sending_workers = []  # _recorded replaces the completed setup mocks.
    assert f455.slow_energy_scan is True
    for frame in ("*#18*52*113*1##", "*#18*75#0*113*0##", "*#18*72#0*71*0*0*0*0*0*0##"):
        await _dispatch_raw(hass, frame)

    assert await _sweep_who18(hass, f455) == [
        "*#18*52*51##", "*#18*52*113##",
        "*#18*72#0*51##", "*#18*72#0*113##",
        "*#18*75#0*51##", "*#18*75#0*113##",
        "*#18*72#0*71##", "*#18*75#0*71##",
    ]


async def test_sweep_bus_on_an_f455_reads_the_known_who_18_addresses_only(hass: HomeAssistant) -> None:
    """Registry entries and loaded entities count; other gateways, other WHOs and disabled ones do not."""
    _, f455 = _create_mock_gateway(hass, F455_MAC, name="F455")
    _recorded(f455)
    registry = er.async_get(hass)
    for domain, unique_id in (
        ("sensor", f"{F455_MAC}-18-51-power"),
        ("sensor", f"{F455_MAC}-18-51-total-energy"),
        ("sensor", f"{F455_MAC}-18-52-daily-energy"),
        ("sensor", f"{F455_MAC}-18-911-monthly-energy"),
        ("sensor", f"{F455_MAC}-18-71#0-power"),
        ("binary_sensor", f"{F455_MAC}-18-72#0-load-control"),
        ("binary_sensor", f"{F455_MAC}-18-73-load-control"),  # the id the binary sensor really has
        # Not a WHO 18 address of this gateway
        ("sensor", f"{F455_MAC}-18-53-voltage"),
        ("sensor", f"{F455_MAC}-18-0-power"),
        ("sensor", f"{F455_MAC}-1-18-illuminance"),
        ("sensor", f"{F455_MAC}-54-power"),
        ("sensor", "54-power"),
        ("sensor", f"{PRIMARY_MAC}-18-55-power"),
        ("binary_sensor", f"{F455_MAC}-25-76"),
        ("button", f"{F455_MAC}-18-77-enable"),
        ("light", f"{F455_MAC}-1-18"),
    ):
        registry.async_get_or_create(domain, DOMAIN, unique_id)
    registry.async_get_or_create("sensor", "other_domain", f"{F455_MAC}-18-56-power")
    for domain, unique_id in (
        ("sensor", f"{F455_MAC}-18-57-power"),
        ("binary_sensor", f"{F455_MAC}-18-78-load-control"),
    ):
        registry.async_get_or_create(
            domain, DOMAIN, unique_id, disabled_by=er.RegistryEntryDisabler.USER
        )

    def entity(who: str, where: object, gateway: object = f455) -> SimpleNamespace:
        return SimpleNamespace(_who=who, _where=where, _gateway_handler=gateway)

    platforms = [
        SimpleNamespace(domain=domain, entities=dict(enumerate(entities)))
        for domain, entities in (
            (
                "sensor",
                [
                    entity("18", "511"), entity("18", "52"), entity("18", "5256"), entity("18", None),
                    entity("4", "58"), entity("18", "59", SimpleNamespace(mac=PRIMARY_MAC)),
                    entity("18", "59", None), SimpleNamespace(),
                ],
            ),
            ("binary_sensor", [entity("18", "74"), entity("1", "79")]),
            ("button", [entity("18", "77")]),
        )
    ]
    with patch(
        "custom_components.myhome.services.entity_platform.async_get_platforms", return_value=platforms
    ):
        assert await _sweep_who18(hass, f455) == [
            "*#18*51*51##", "*#18*51*113##",
            "*#18*511*51##", "*#18*511*113##",
            "*#18*52*51##", "*#18*52*113##",
            "*#18*71#0*51##", "*#18*71#0*113##",
            "*#18*72#0*51##", "*#18*72#0*113##",
            "*#18*73#0*51##", "*#18*73#0*113##",
            "*#18*74#0*51##", "*#18*74#0*113##",
            "*#18*911*51##", "*#18*911*113##",
            "*#18*71#0*71##", "*#18*72#0*71##", "*#18*73#0*71##", "*#18*74#0*71##",
        ]
        # Without the actuator commands there is no actuator status to read either.
        with patch.object(type(f455), "live_supports_who18_actuator_commands", False):
            assert not any(frame.endswith("*71##") for frame in await _sweep_who18(hass, f455))


async def test_sweep_bus_on_a_delegated_f455_reads_what_its_primary_found(
    hass: HomeAssistant, caplog
) -> None:
    """WHO 18 devices found before the delegation keep the MAC of the primary."""
    _, f461 = _create_mock_gateway(hass, PRIMARY_MAC, name="F461", topology=TOPOLOGY_SHARED)
    _, f455 = _create_mock_gateway(
        hass, F455_MAC, name="F455", topology=TOPOLOGY_SHARED, role=ROLE_SECONDARY,
        primary_gateway=PRIMARY_MAC, delegated_whos=[18],
    )
    for gateway in (f461, f455):
        _recorded(gateway).is_connected = True
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", DOMAIN, f"{PRIMARY_MAC}-18-52-power")
    registry.async_get_or_create("binary_sensor", DOMAIN, f"{PRIMARY_MAC}-18-71-load-control")
    registry.async_get_or_create("sensor", DOMAIN, f"{F455_MAC}-18-53-power")
    loaded = SimpleNamespace(_who="18", _where="54", _gateway_handler=f461)

    with (
        caplog.at_level("INFO", logger="custom_components.myhome"),
        patch(
            "custom_components.myhome.services.entity_platform.async_get_platforms",
            return_value=[SimpleNamespace(domain="sensor", entities={"sensor.meter_54": loaded})],
        ),
    ):
        assert await _sweep_who18(hass, f455) == [
            "*#18*52*51##", "*#18*52*113##",
            "*#18*53*51##", "*#18*53*113##",
            "*#18*54*51##", "*#18*54*113##",
            "*#18*71#0*51##", "*#18*71#0*113##",
            "*#18*71#0*71##",
        ]
        assert len(_limit_logs(caplog)) == 1

        # The primary leaves WHO 18 to the F455: nothing to read, so no limit to report.
        caplog.clear()
        assert f461.slow_energy_scan is True
        assert await _sweep_who18(hass, f461) == []
        assert _limit_logs(caplog) == []


async def test_sweep_bus_skips_dim71_only_while_an_f453_stands_in(hass: HomeAssistant) -> None:
    _, primary = _create_mock_gateway(hass, PRIMARY_MAC, name="F461", topology=TOPOLOGY_SHARED)
    _, standby = _create_mock_gateway(
        hass, "00:03:50:aa:bb:53", name="F453", topology=TOPOLOGY_SHARED,
        role=ROLE_STANDBY, primary_gateway=PRIMARY_MAC,
    )
    _recorded(primary).is_connected = False
    standby.is_connected = True
    assert primary.supports_who18_actuator_commands is True
    assert await _sweep_who18(hass, primary) == UNCONFIRMED_READS[:-len(ACTUATOR_READS)]
    assert await _sweep_who18(hass, primary, force=True) == ENERGY_READS + ACTUATOR_READS
    primary.is_connected = True
    assert await _sweep_who18(hass, primary) == UNCONFIRMED_READS


async def test_sweep_bus_through_an_f455_standby_reads_what_the_primary_found(hass: HomeAssistant, caplog) -> None:
    """An F461 scans every slot itself, the known meter first, and only that one while an F455 stands in."""
    _, f461 = _create_mock_gateway(hass, PRIMARY_MAC, name="F461", topology=TOPOLOGY_SHARED)
    _, f455 = _create_mock_gateway(
        hass, F455_MAC, name="F455", topology=TOPOLOGY_SHARED, role=ROLE_STANDBY, primary_gateway=PRIMARY_MAC
    )
    _recorded(f461).is_connected = True
    f455.is_connected = True
    er.async_get(hass).async_get_or_create("sensor", DOMAIN, f"{PRIMARY_MAC}-18-52-power")
    known = ["*#18*52*51##", "*#18*52*113##"]
    others = [read for read in UNCONFIRMED_READS if read not in known]
    assert await _sweep_who18(hass, f461) == known + others

    f461.is_connected = False
    with caplog.at_level("INFO", logger="custom_components.myhome"):
        assert await _sweep_who18(hass, f461) == known
    (message,) = _limit_logs(caplog)
    assert "52: F455" in message

    f461.is_connected = True
    caplog.clear()
    with (
        patch("custom_components.myhome.gateway.SLOW_ENERGY_SCAN_GATEWAYS", {"F461"}),
        caplog.at_level("INFO", logger="custom_components.myhome"),
    ):
        assert await _sweep_who18(hass, f461) == known
    (message,) = _limit_logs(caplog)
    assert "52: F461" in message


async def test_known_energy_sweep_addresses_match_the_whole_mac(hass: HomeAssistant) -> None:
    """A MAC that contains ``-18-`` is not read as WHO 18, and a gateway without a MAC owns nothing."""
    registry = er.async_get(hass)
    mac = "00-03-50-aa-18-57"
    for unique_id in (f"{mac}-power", f"{mac}-1-18-power", f"{mac}-18-52-power", "None-18-53-power", "-18-54-power"):
        registry.async_get_or_create("sensor", DOMAIN, unique_id)

    def known(**handler) -> list[str]:
        return _known_energy_sweep_addresses(hass, SimpleNamespace(**handler))  # type: ignore[arg-type]

    assert known(mac=mac) == ["52"]
    assert known(mac="00-03-50-aa-18-58", primary_gateway_mac=mac) == ["52"]
    assert known(mac=None, primary_gateway_mac=None) == ["51"]
    assert known(mac="", primary_gateway_mac="") == ["51"]

    # Without the factory address, which only an F455 falls back to
    no_mac = SimpleNamespace(mac=None)
    assert _known_energy_sweep_addresses_found(hass, no_mac) == []  # type: ignore[arg-type]


# ── WHO 18 sweep through the real command worker, one read at a time ──

GATEWAY_MAC = "00:03:50:aa:bb:46"
SCAN_STOPPED = "WHO 18 sweep stopped"
ACK = True
NACK = OWNNackError()
BUSY = OWNNackError(reason="busy_nack", busy=True)
TIMEOUT = OWNTimeoutError(reason="command_timeout")
NOT_WRITTEN = OWNConnectionError(reason="connection_unavailable")
CONNECTION_LOST = OWNConnectionError(reason="connection_lost")
# What a device adds to the request in its answer, by dimension
VALUES = {"51": "*1234##", "113": "*42##", "71": "*0*0*0*0*0*0##"}


def _nobody_answers(outcome: object, seconds: float, actuator_status: float | None = None) -> dict:
    """How a gateway ends the read of an empty address, by dimension."""
    return {"51": (outcome, seconds), "113": (outcome, seconds), "71": (outcome, actuator_status or seconds)}


# bt_supervisione on an F454, MH202 or F461
LINUX = _nobody_answers(ACK, 1.1, actuator_status=2.01)


def _reads(where: str, *dimensions: int) -> list[str]:
    return [f"*#18*{where}*{dimension}##" for dimension in dimensions]


# The two WHO 18 reads in the 28-frame capability fingerprint, before the energy scan.
PROBE_READS = ["*#18*51*51##", "*#18*71#0*71##"]


# The scan of 18 empty slots when the gateway waited for an answer to each read, and when it did not.
PRUNED_SCAN = [
    *(read for n in range(1, 10) for read in _reads(f"5{n}", 113)),
    *(read for n in range(1, 10) for read in _reads(f"7{n}#0", 113, 71)),
]
WHOLE_SCAN = [
    *(read for n in range(1, 10) for read in _reads(f"5{n}", 113, 51)),
    *(read for n in range(1, 10) for read in _reads(f"7{n}#0", 113, 71, 51)),
]


# Meter 52, actuator 73 that only answers its status, actuator 74 that only answers its power
THREE_DEVICES = ("*#18*52*113##", "*#18*73#0*71##", "*#18*74#0*113##")
SCAN_WITH_THREE_DEVICES = [
    *_reads("51", 113), *_reads("52", 113, 51), *(f"*#18*5{n}*113##" for n in range(3, 10)),
    *_reads("71#0", 113, 71), *_reads("72#0", 113, 71),
    *_reads("73#0", 113, 71, 51), *_reads("74#0", 113, 71, 51),
    *(read for n in range(5, 10) for read in _reads(f"7{n}#0", 113, 71)),
]


class _FarEnd:
    """The gateway as the command worker sees it: what it answers to a WHO 18 read, and after how long.

    It takes no real time: the seconds move ``monotonic``, the clock the sweep is given.
    """

    is_session_open = True

    def __init__(self, empty: dict, answered: tuple[str, ...] = (), reported: tuple[str, ...] = ()) -> None:
        self.empty = empty
        self.answered = answered  # reads that get their value back
        self.reported = reported  # reads whose value comes in on the event session only
        self.event_session = AsyncMock()
        self.on_frame = AsyncMock()
        self.sent: list[str] = []
        self.waiting: list[int] = []  # sweep reads in the send queue, each time one was added
        self.last_error: OWNError | None = None
        self.now = 1000.0

    @property
    def reads(self) -> list[str]:
        return [frame for frame in self.sent if frame.startswith("*#18*")]

    def monotonic(self) -> float:
        return self.now

    async def connect(self) -> dict:
        return {"Success": True}

    async def close(self) -> None:
        """Nothing to close."""

    async def send(self, message: object, is_status_request: bool) -> list | bool | None:
        frame = str(message)
        self.sent.append(frame)
        self.last_error = None
        await self.on_frame(frame)
        if not frame.startswith("*#18*"):
            return True
        dimension = frame[:-2].rpartition("*")[2]
        if frame in self.answered:
            self.now += 0.25
            return [OWNMessage.parse(frame[:-2] + VALUES[dimension])]
        if frame in self.reported:
            await self.event_session(OWNMessage.parse(frame[:-2] + VALUES[dimension]))
        outcome, seconds = self.empty[dimension]
        self.now += seconds
        if isinstance(outcome, OWNError):
            self.last_error = outcome
            return None
        return outcome


@contextlib.asynccontextmanager
async def _command_worker(gateway, far_end: _FarEnd):
    """Run the command worker of ``gateway`` against ``far_end``, and the sweep on its clock."""
    pool = gateway._command_pool
    queue_status_request = pool.send_status_request

    async def count_waiting(message):
        written = await queue_status_request(message)
        if str(message).startswith("*#18*"):
            far_end.waiting.append(
                sum(str(item["message"]).startswith("*#18*") for item in pool.send_buffer._queue)
            )
        return written

    far_end.event_session = gateway._process_message
    gateway._event_session_ready.set()
    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", lambda **_kwargs: far_end),
        patch("custom_components.myhome.gateway.STATUS_TIMEOUT_BACKOFF", 0.0),
        patch("custom_components.myhome.services.time", far_end),
        patch("custom_components.myhome.gateway_sessions.time", MagicMock(wraps=time, monotonic=far_end.monotonic)),
        patch.object(pool, "send_status_request", count_waiting),
        patch.object(gateway, "_wait_for_bus_quiet", AsyncMock()),
        patch("asyncio.sleep", AsyncMock()),
    ):
        worker = asyncio.create_task(gateway.sending_loop(0))
        try:
            with patch.object(pool, "sending_workers", [worker]):
                yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


async def _sweep_through_worker(hass: HomeAssistant, gateway, far_end: _FarEnd, **data) -> list[str]:
    """Sweep ``gateway`` and return the WHO 18 reads ``far_end`` got."""
    gateway.send_paced = AsyncMock()
    await async_setup_services(hass)
    async with _command_worker(gateway, far_end), asyncio.timeout(20):
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: gateway.mac, **data}, blocking=True
        )
    gateway.send_paced.assert_awaited_once()
    return far_end.reads


def _know(hass: HomeAssistant, *devices: str) -> None:
    """Register an entity for each WHO 18 address: a meter, or a load-control actuator."""
    registry = er.async_get(hass)
    for where in devices:
        if where.startswith("7"):
            registry.async_get_or_create(
                "binary_sensor", DOMAIN, f"{GATEWAY_MAC}-18-{where.removesuffix('#0')}-load-control"
            )
        else:
            registry.async_get_or_create("sensor", DOMAIN, f"{GATEWAY_MAC}-18-{where}-power")


async def _real_time(seconds: float) -> None:
    """Let the event loop run for a moment, with ``asyncio.sleep`` patched out."""
    await asyncio.wait({asyncio.get_running_loop().create_future()}, timeout=seconds)


def _stop_logs(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if SCAN_STOPPED in r.getMessage()]


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("model", ["F453AV", "F454", "F461", "MH201", "Generic", "F455"])
async def test_sweep_bus_has_one_who18_read_in_the_send_queue_at_a_time(
    hass: HomeAssistant, caplog, model: str, force: bool
) -> None:
    """All 45 at once kept the send queue of an F461 busy for 56 s, and that of an F455 for 452 s."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name=model)
    far_end = _FarEnd(LINUX)

    with caplog.at_level("INFO", logger="custom_components.myhome"):
        reads = await _sweep_through_worker(hass, gateway, far_end, force=force)

    probe = PROBE_READS if model == "Generic" else []
    if force:
        assert reads == probe + ENERGY_READS + ACTUATOR_READS
    else:
        assert reads == probe + (_reads("51", 51, 113) if model == "F455" else PRUNED_SCAN)
    assert far_end.waiting == [1] * len(reads)
    assert _stop_logs(caplog) == []  # 1.1 s and 2.01 s are no slow gateway


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("F455", _reads("52", 51, 113)),
        ("F453", [read for read in PRUNED_SCAN if read.endswith("*113##")]),
    ],
)
async def test_sweep_bus_uses_the_model_identified_during_the_sweep(
    hass: HomeAssistant, model: str, expected: list[str]
) -> None:
    """Use the identified firmware and any device discovered during the automatic probe."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="Generic")
    far_end = _FarEnd(LINUX)

    async def identify(frame: str) -> None:
        if frame == "*#13**15##":
            gateway.gateway.model_name = model
            gateway.gateway.profile = services.gw_module._profile_for_model(model)
        if model == "F455" and frame == PROBE_READS[0]:
            _know(hass, "52")

    far_end.on_frame.side_effect = identify
    assert await _sweep_through_worker(hass, gateway, far_end) == PROBE_READS + expected


async def test_sweep_bus_lets_commands_and_polls_in_between_two_who18_reads(hass: HomeAssistant) -> None:
    """What is queued during a read goes out next, not behind the rest of the sweep."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    far_end = _FarEnd(LINUX)

    async def poll_and_command(frame: str) -> None:
        if frame == "*#18*52*113##":
            await gateway.send_status_request(OWNCommand.parse("*#1*12##"))
            await gateway.send(OWNCommand.parse("*1*1*11##"))

    far_end.on_frame.side_effect = poll_and_command
    assert await _sweep_through_worker(hass, gateway, far_end) == PRUNED_SCAN

    at = far_end.sent.index("*#18*52*113##")
    assert far_end.sent[at : at + 4] == ["*#18*52*113##", "*1*1*11##", "*#1*12##", "*#18*53*113##"]


async def test_sweep_bus_reads_the_known_who18_devices_before_it_scans(hass: HomeAssistant) -> None:
    """Whatever the scan runs into, the devices Home Assistant has entities for are refreshed."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _know(hass, "53", "72#0", "511")

    assert await _sweep_through_worker(hass, gateway, _FarEnd(LINUX)) == [
        *_reads("511", 51, 113), *_reads("53", 51, 113), *_reads("72#0", 51, 113), *_reads("72#0", 71),
        *(read for read in PRUNED_SCAN if "*53*" not in read and "*72#0*" not in read),
    ]


async def test_forced_sweep_includes_known_devices_outside_the_default_slots(hass: HomeAssistant) -> None:
    """Keep the defaults in order and add known addresses once, including actuator status."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F455")
    _know(hass, "911", "52", "710#0", "72#0", "510")

    assert await _sweep_through_worker(hass, gateway, _FarEnd(LINUX), force=True) == [
        *ENERGY_READS, *_reads("510", 51, 113), *_reads("710#0", 51, 113), *_reads("911", 51, 113),
        *ACTUATOR_READS, *_reads("710#0", 71),
    ]


async def test_sweep_bus_reads_the_rest_of_an_address_that_answers(hass: HomeAssistant, caplog) -> None:
    """Whichever of its reads a device answers, the others follow."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    with caplog.at_level("INFO", logger="custom_components.myhome"):
        reads = await _sweep_through_worker(hass, gateway, _FarEnd(LINUX, answered=THREE_DEVICES))
    assert reads == SCAN_WITH_THREE_DEVICES
    assert _stop_logs(caplog) == []


async def test_sweep_bus_hears_a_device_on_the_event_session(hass: HomeAssistant) -> None:
    """Emulated F453AV firmware ended 31 of 48 reads of connected devices without the value, after up to 0.94 s."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F453AV")
    far_end = _FarEnd(_nobody_answers(ACK, 0.9), reported=THREE_DEVICES)
    assert await _sweep_through_worker(hass, gateway, far_end) == SCAN_WITH_THREE_DEVICES


async def test_sweep_bus_hears_a_device_that_does_not_answer_the_first_read(hass: HomeAssistant) -> None:
    """A spontaneous total during an unanswered power read keeps the address in the scan."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="MyHomeServer1")
    far_end = _FarEnd(LINUX)

    async def stream_and_echo(frame: str) -> None:
        if frame == "*#18*51*113##":
            await gateway._process_message(OWNMessage.parse("*#18*51*51*1234##"))
        elif frame == "*#18*52*113##":  # the echo of a request is no device
            await gateway._process_message(OWNMessage.parse(frame))

    far_end.on_frame.side_effect = stream_and_echo
    assert await _sweep_through_worker(hass, gateway, far_end) == [
        *_reads("51", 113, 51), *(read for read in PRUNED_SCAN if "*51*" not in read),
    ]


async def test_sweep_bus_discovers_power_only_meter_by_default(hass: HomeAssistant) -> None:
    """Issue #863: meter 51 reports power but ignores the total read for 1.671 seconds."""
    entry = await _setup_sweep_entry(hass, model="MyHomeServer1")
    gateway = entry.runtime_data.gateway
    far_end = _FarEnd({**LINUX, "113": (ACK, 0.75), "51": (ACK, 1.671)}, answered=("*#18*51*113##",))

    reads = await _sweep_through_worker(hass, gateway, far_end)
    await hass.async_block_till_done()

    assert reads == [*_reads("51", 113, 51), *PRUNED_SCAN[1:]]
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{gateway.mac}-18-51-power")
    assert entity_id is not None
    assert hass.states.get(entity_id).state == "42"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_energy_addresses_are_heard_while_the_sweep_runs(hass: HomeAssistant) -> None:
    """Reports in either form of an actuator address; nothing from another subsystem or after the sweep."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F453")
    with services._energy_addresses_heard(hass, gateway) as heard:
        for frame in ("*#18*52*113*1##", "*#18*73*113*5##", "*#18*74#0*71*0*0*0*0*0*0##", "*1*1*55##"):
            await gateway._process_message(OWNMessage.parse(frame))
    await gateway._process_message(OWNMessage.parse("*#18*56*113*1##"))
    assert heard == {"52", "73#0", "74#0"}


async def test_sweep_bus_continues_after_an_exposed_meter_nacks(hass: HomeAssistant, caplog) -> None:
    """The open command session resolves both reads at virtual meter 51 without reply marks."""
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    entry.runtime_data.expose_manager = ExposeManager(
        hass, entry, yaml_configs=[{"who": 18, "where": "51", "dimension": 113, "entity_id": "sensor.power"}]
    )
    far_end = _FarEnd(_nobody_answers(NACK, 0.01))
    with caplog.at_level("INFO", logger="custom_components.myhome"):
        assert await _sweep_through_worker(hass, gateway, far_end) == WHOLE_SCAN
    assert _stop_logs(caplog) == []


async def test_sweep_bus_leaves_the_actuator_status_out_where_the_gateway_refuses_it(hass: HomeAssistant) -> None:
    """An F453 has no dimension 71: the power alone tells whether an actuator address is in use."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F453")
    far_end = _FarEnd(LINUX, answered=("*#18*71#0*113##",))

    assert await _sweep_through_worker(hass, gateway, far_end) == [
        *(f"*#18*5{n}*113##" for n in range(1, 10)),
        *_reads("71#0", 113, 51), *(f"*#18*7{n}#0*113##" for n in range(2, 10)),
    ]


@pytest.mark.parametrize(
    ("outcome", "seconds"),
    [
        (ACK, 0.1),  # an MH201, for a connected meter too: the value follows on the event session
        (ACK, 0.74),  # a Linux gateway whose 1 s timer ended early
        (NACK, 0.01),  # the gateway refused the read without asking the bus
        (BUSY, 10.06),
        (NOT_WRITTEN, 13.7),  # no command session, as with the locked slot of an MH201
        (CONNECTION_LOST, 5.0),
    ],
)
async def test_sweep_bus_leaves_nothing_out_when_a_read_tells_nothing(
    hass: HomeAssistant, caplog, outcome: object, seconds: float
) -> None:
    """Only a gateway that waited for an answer in vain shows that an address is empty, or how slow it is."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="Generic")
    # Each inconclusive power read is followed by a quick ACK, as on an MH201.
    far_end = _FarEnd({**_nobody_answers(ACK, 0.1), "113": (outcome, seconds)})

    with caplog.at_level("INFO", logger="custom_components.myhome"):
        assert await _sweep_through_worker(hass, gateway, far_end) == PROBE_READS + WHOLE_SCAN
    assert far_end.waiting == [1] * len(PROBE_READS + WHOLE_SCAN)
    assert _stop_logs(caplog) == []


@pytest.mark.parametrize("reply", ["answered", "busy", "unanswered"])
async def test_sweep_bus_restarts_the_failure_count_after_a_reply(hass: HomeAssistant, caplog, reply: str) -> None:
    """Any gateway reply between two connection failures breaks the streak, even across phases."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _know(hass, "53")
    far_end = _FarEnd(
        {**LINUX, "51": (CONNECTION_LOST, 5.0), "113": (BUSY if reply == "busy" else ACK, 0.1)},
        answered=("*#18*53*113##",) if reply == "answered" else (),
    )
    with caplog.at_level("INFO", logger="custom_components.myhome"):
        reads = await _sweep_through_worker(hass, gateway, far_end)
    known = _reads("53", 51, 113)
    assert reads == known + [read for read in WHOLE_SCAN if read not in known]
    assert _stop_logs(caplog) == []


@pytest.mark.parametrize("phase", ["known", "force", "unconfirmed", "across"])
@pytest.mark.parametrize("failure", [NOT_WRITTEN, CONNECTION_LOST])
async def test_sweep_bus_stops_only_the_unreachable_gateway(
    hass: HomeAssistant, caplog, failure: OWNError, phase: str
) -> None:
    """Two consecutive transport failures end WHO 18 on this gateway, even across phases."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="MH201")
    _, other = _create_mock_gateway(hass, PRIMARY_MAC, name="F454")
    _recorded(other)
    gateway.send_paced = AsyncMock()
    if phase in ("known", "across"):
        _know(hass, "53")
    far_end = _FarEnd(
        _nobody_answers(failure, 13.3),
        answered=("*#18*53*51##",) if phase == "across" else (),
    )
    await async_setup_services(hass)
    with caplog.at_level("INFO", logger="custom_components.myhome"):
        async with _command_worker(gateway, far_end):
            await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {"force": phase == "force"}, blocking=True)

    expected = _reads("53" if phase in ("known", "across") else "51", 51, 113)
    if phase == "across":
        expected.append("*#18*51*113##")
    elif phase == "unconfirmed":
        expected = _reads("51", 113, 51)
    assert far_end.reads == expected
    assert _stop_logs(caplog) == [f"{services.sweep_log_id(gateway)} WHO 18 sweep stopped because the gateway could not be reached"]
    assert gateway._sweep_bus_in_flight is False
    sent = [str(call.args[0]) for call in other.send_status_request.await_args_list]
    assert [frame for frame in sent if frame.startswith("*#18*")] == (
        ENERGY_READS + ACTUATOR_READS if phase == "force" else UNCONFIRMED_READS
    )


async def test_sweep_bus_stops_after_two_waits_for_the_event_session(hass: HomeAssistant, caplog, monkeypatch) -> None:
    """A worker waiting for the event session never takes the queued requests."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="MH201")
    assert not gateway._event_session_ready.is_set()
    monkeypatch.setattr(services.gw_module, "PACED_WRITE_TIMEOUT", 0.01)
    gateway.send_paced = AsyncMock()
    await async_setup_services(hass)
    with patch("asyncio.sleep", AsyncMock()), caplog.at_level("INFO", logger="custom_components.myhome"):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    queued = [item for item in gateway.send_buffer._queue if item["message"].who == 18]
    assert [str(item["message"]) for item in queued] == _reads("51", 113, 51)
    assert all(item["written"].cancelled() for item in queued)
    assert _stop_logs(caplog) == [f"{services.sweep_log_id(gateway)} WHO 18 sweep stopped because the gateway could not be reached"]


async def test_sweep_bus_needs_each_read_of_an_address_to_show_that_it_is_empty(hass: HomeAssistant) -> None:
    """The power read of an actuator ends early here. The status read after it does not make up for that."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    far_end = _FarEnd({**LINUX, "113": (ACK, 0.1)})
    assert await _sweep_through_worker(hass, gateway, far_end) == WHOLE_SCAN


@pytest.mark.parametrize("model", ["Generic", "F461"])
@pytest.mark.parametrize(("outcome", "seconds"), [(NACK, 10.06), (TIMEOUT, 10.0), (ACK, 5.0)])
async def test_sweep_bus_stops_the_scan_of_a_gateway_as_slow_as_an_f455(
    hass: HomeAssistant, caplog, model: str, outcome: object, seconds: float
) -> None:
    """The first empty slot ends the scan; the known devices are read before it, slow or not."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name=model)
    probe = PROBE_READS if model == "Generic" else []
    _know(hass, "53", "72#0")
    far_end = _FarEnd(_nobody_answers(outcome, seconds))

    with caplog.at_level("INFO", logger="custom_components.myhome"):
        reads = await _sweep_through_worker(hass, gateway, far_end)
        assert reads == probe + [
            *_reads("53", 51, 113), *_reads("72#0", 51, 113), *_reads("72#0", 71), *_reads("51", 113),
        ]
        assert _stop_logs(caplog) == [
            f"{services.sweep_log_id(gateway)} WHO 18 sweep stopped scanning unconfirmed slots after slow unanswered read on "
            f"51 ({seconds:.1f}s); call myhome.sweep_bus with force: true to scan all 18 slots"
        ]

        # force: true scans every slot, however slow, and still one read at a time.
        caplog.clear()
        far_end.sent.clear()
        far_end.waiting.clear()
        assert await _sweep_through_worker(hass, gateway, far_end, force=True) == probe + ENERGY_READS + ACTUATOR_READS
        assert far_end.waiting == [1] * (len(probe) + 45)
        assert _stop_logs(caplog) == []


@pytest.mark.parametrize(
    ("outcome", "seconds", "reads"),
    [(ACK, 4.2, PRUNED_SCAN), (ACK, 5.0, PRUNED_SCAN[:11]), (TIMEOUT, 4.2, PRUNED_SCAN[:11])],
)
async def test_sweep_bus_stops_the_scan_at_any_slow_read(
    hass: HomeAssistant, outcome: object, seconds: float, reads: list[str]
) -> None:
    """Not only the first one: here only the actuator status, first asked of 71#0, is slow."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="Generic")
    far_end = _FarEnd({**LINUX, "71": (outcome, seconds)})
    assert await _sweep_through_worker(hass, gateway, far_end) == PROBE_READS + reads


async def test_sweep_bus_does_not_take_a_wait_in_the_send_queue_for_a_slow_gateway(hass: HomeAssistant) -> None:
    """A read queued behind 6 s of polls, those of the entities just found, still took 1.1 s."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    far_end = _FarEnd(_nobody_answers(NACK, 1.1))

    async def slow_poll(frame: str) -> None:
        if frame == "*#18*52*113##":
            await gateway.send_status_request(OWNCommand.parse("*#4*1##"))
        elif frame == "*#4*1##":
            await _real_time(0.01)  # the sweep queues its next read behind this poll
            far_end.now += 6.0
            await _real_time(0.12)

    far_end.on_frame.side_effect = slow_poll
    assert await _sweep_through_worker(hass, gateway, far_end) == PRUNED_SCAN
    assert "*#4*1##" in far_end.sent


async def test_sweep_bus_discovers_an_actuator_that_answers_one_read_only(hass: HomeAssistant) -> None:
    """Issue #466: an F523 answers its status (71). Its entities exist after the sweep, like those of a meter."""
    entry = await _setup_sweep_entry(hass, model="F461")
    gateway = entry.runtime_data.gateway
    far_end = _FarEnd(LINUX, answered=("*#18*52*51##", "*#18*52*113##", "*#18*73#0*71##", "*#18*74#0*113##"))

    reads = await _sweep_through_worker(hass, gateway, far_end)
    await hass.async_block_till_done()

    assert reads == SCAN_WITH_THREE_DEVICES
    registry = er.async_get(hass)
    for domain, unique_id in (
        ("sensor", "52-total-energy"), ("sensor", "52-power"),
        ("binary_sensor", "73-load-control"), ("sensor", "74-power"),
    ):
        assert registry.async_get_entity_id(domain, DOMAIN, f"{gateway.mac}-18-{unique_id}") is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("mark", [None, "_gateway_desync", "_not_written", "_command_timeout", "expired", "exception"])
async def test_point_query_without_collected_responses(mark: str | None) -> None:
    written = asyncio.get_running_loop().create_future()
    if mark == "exception":
        written.set_exception(ConnectionError())
    else:
        if mark is not None and mark.startswith("_"):
            setattr(written, mark, True)
        written.set_result(1.0)
    outcome = _point_query_outcome(written, expired=mark == "expired", elapsed_s=0.1)
    assert outcome.responded is False
    assert outcome.unanswered is (mark in (None, "_command_timeout"))
    assert outcome.transport_failed is (mark not in (None, "_command_timeout"))


@pytest.mark.parametrize(
    ("marks", "expired", "expected"),
    [
        ({"_collected_responses": ["*#18*52*51*1234##"]}, False, {"responded"}),
        ({"_gateway_nack": True, "_collected_responses": ["*#18*52*51*1234##"]}, False, {"responded"}),
        ({"_empty_reply": True, "_collected_responses": True}, False, {"unanswered"}),
        ({"_gateway_nack": True}, False, {"unanswered"}),
        ({"_command_timeout": True}, False, {"unanswered", "timed_out"}),
        ({"_gateway_nack": True, "_gateway_busy": True}, False, {"busy"}),
        ({"_not_written": True}, False, {"not_written"}),
        ({}, False, set()),  # the connection was lost, or a future the command worker knows nothing of
        # The sweep stopped waiting
        ({"_queued_in_pool": True}, True, {"not_written"}),
        ({"_queued_in_pool": True, "_written_under": (None, 1)}, True, {"not_written"}),
        ({"_command_timeout": True}, True, {"unanswered", "timed_out"}),
        ({}, True, {"not_written"}),
    ],
)
async def test_point_query_outcome(marks: dict, expired: bool, expected: set[str]) -> None:
    """The marks of the command worker on a delivery future, and what they say about a read."""
    written = asyncio.get_running_loop().create_future()
    for mark, value in marks.items():
        setattr(written, mark, value)
    written.cancel()
    outcome = _point_query_outcome(written, expired=expired, elapsed_s=2.5)
    assert {name for name in outcome._fields if getattr(outcome, name) is True} == expected
    assert outcome.elapsed_s == 2.5
    assert outcome.transport_failed is (not expected or "not_written" in expected)
    # A command timeout shows a slow gateway by itself, anything else by its time.
    assert outcome.gateway_is_slow is ({"unanswered", "timed_out"} <= expected)


@pytest.mark.parametrize(
    ("marks", "expected"),
    [
        ({"_queued_in_pool": True}, {"not_written"}),
        ({"_queued_in_pool": True, "_written_under": (None, 1)}, {"not_written"}),
        ({}, {"not_written"}),
    ],
)
async def test_send_point_query_withdraws_a_read_that_does_not_end(
    monkeypatch, marks: dict, expected: set[str]
) -> None:
    """The send queue stands still, or the command worker hangs: the sweep goes on without the read."""
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.01)
    monkeypatch.setattr(services, "_WHO18_QUERY_WAIT_TIMEOUT", 0.01)
    written = asyncio.get_running_loop().create_future()
    for mark, value in marks.items():
        setattr(written, mark, value)

    handler = SimpleNamespace(send_status_request=AsyncMock(return_value=written))
    with patch("asyncio.sleep", AsyncMock()) as pause:
        outcome = await _send_point_query(handler, "*#18*52*51##")  # type: ignore[arg-type]

    pause.assert_awaited_once_with(0.05)
    assert outcome is not None
    assert {name for name in outcome._fields if getattr(outcome, name) is True} == expected
    assert written.cancelled()


async def test_sweep_bus_counts_expired_worker_waits_as_transport_failures(hass: HomeAssistant, monkeypatch) -> None:
    """A hung reconnect after the worker takes the request counts even in a forced scan."""
    assert services._WHO18_QUERY_WAIT_TIMEOUT == 25.0
    monkeypatch.setattr(services, "_WHO18_QUERY_WAIT_TIMEOUT", 0.0)
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")

    async def hang(message):
        if message.who != 18:
            return None
        written = asyncio.get_running_loop().create_future()
        written._written_under = (gateway, 1)
        return written

    _recorded(gateway).send_status_request.side_effect = hang
    assert await _sweep_who18(hass, gateway, force=True) == _reads("51", 51, 113)


@pytest.mark.parametrize(
    ("timestamp", "elapsed"),
    [(0.75, 4.75), (1, 4.5), (True, 5.25), (0.0, 5.25), (None, 5.25), (RuntimeError(), 5.25)],
)
async def test_point_query_uses_the_worker_send_time(timestamp: object, elapsed: float) -> None:
    """Only a valid send timestamp removes time spent waiting for the worker."""
    written = asyncio.get_running_loop().create_future()
    if isinstance(timestamp, Exception):
        written.set_exception(timestamp)
    else:
        written.set_result(timestamp)
    handler = MagicMock(send_status_request=AsyncMock(return_value=written))
    with patch.object(services, "time") as clock, patch("asyncio.sleep", AsyncMock()):
        clock.monotonic.side_effect = [0.25, 5.5]
        outcome = await _send_point_query(handler, "*#18*51*113##")
    assert outcome is not None
    assert outcome.elapsed_s == elapsed


async def test_send_point_query_gives_a_read_its_time_from_when_it_is_written(monkeypatch) -> None:
    """The time it may wait in the send queue is not taken off the time the gateway may need."""
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.3)
    loop = asyncio.get_running_loop()
    written = loop.create_future()
    written._queued_in_pool = True

    def answer() -> None:
        written._empty_reply = True
        written.set_result(0.0)

    async def queue(_message: object) -> asyncio.Future:
        loop.call_soon(setattr, written, "_written_under", (None, 1))
        loop.call_later(0.45, answer)
        return written

    outcome = await _send_point_query(SimpleNamespace(send_status_request=queue), "*#18*52*51##")  # type: ignore[arg-type]
    assert outcome is not None
    assert (outcome.unanswered, outcome.timed_out) == (True, False)


@contextlib.asynccontextmanager
async def _held_sweep(hass: HomeAssistant, gateway, hold_at: str, data: dict | None = None):
    """A running sweep whose gateway does not answer ``hold_at`` until ``release`` is set."""
    far_end = _FarEnd(LINUX)
    reached, release = asyncio.Event(), asyncio.Event()

    async def hold(frame: str) -> None:
        if frame == hold_at:
            reached.set()
            await release.wait()

    far_end.on_frame.side_effect = hold
    gateway.send_paced = AsyncMock()
    await async_setup_services(hass)
    async with _command_worker(gateway, far_end):
        sweep = asyncio.create_task(
            hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, data or {}, blocking=True)
        )
        await reached.wait()
        yield far_end, sweep, release
        release.set()
        await asyncio.gather(sweep, return_exceptions=True)


async def test_sweep_bus_does_not_start_twice_on_a_gateway(hass: HomeAssistant, caplog) -> None:
    """A second call leaves out the gateway that is being swept, and sweeps the others."""
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _, other = _create_mock_gateway(hass, PRIMARY_MAC, name="F454")
    _recorded(other)
    assert gateway._sweep_bus_in_flight is False

    only_this_one = {ATTR_GATEWAY: GATEWAY_MAC}
    async with _held_sweep(hass, gateway, "*#18*51*113##", only_this_one) as (far_end, sweep, release):
        assert gateway._sweep_bus_in_flight is True
        with caplog.at_level("INFO", logger="custom_components.myhome"):
            async with asyncio.timeout(20):
                await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
        assert [r.getMessage() for r in caplog.records if "already running" in r.getMessage()] == [
            f"{services.sweep_log_id(gateway)} Bus sweep already running on this gateway; not starting a second one"
        ]
        assert far_end.reads == ["*#18*51*113##"]
        gateway.send_paced.assert_awaited_once()
        assert other.send_status_request.await_count == 6 + 45

        release.set()
        await sweep
        assert far_end.reads == PRUNED_SCAN

    assert gateway._sweep_bus_in_flight is False
    assert entry._on_unload == []
    assert await _sweep_through_worker(hass, gateway, _FarEnd(LINUX)) == PRUNED_SCAN


@pytest.mark.parametrize("stop_at", ["*#13**16##", "*#1*0##", "*#18*51*113##"])
async def test_sweep_bus_stops_when_the_send_queue_shuts_down(hass: HomeAssistant, stop_at: str) -> None:
    """The queue can close before the entry runs its unload callbacks, in any sweep phase."""
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    send = gateway.send_status_request
    sent = []

    async def unload(message):
        sent.append(str(message))
        if str(message) == stop_at:
            gateway.send_buffer.shutdown(immediate=True)
            await send(message)

    gateway.send_status_request = unload
    gateway._wait_for_bus_quiet = AsyncMock()
    await async_setup_services(hass)
    with patch("asyncio.sleep", AsyncMock()):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    assert sent[-1] == stop_at
    assert gateway._sweep_bus_in_flight is False
    assert entry._on_unload == []


async def test_a_sweep_that_fails_lets_the_next_one_start(hass: HomeAssistant) -> None:
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _recorded(gateway).send_paced.side_effect = RuntimeError("bus fault")
    await async_setup_services(hass)

    with patch("asyncio.sleep", AsyncMock()), pytest.raises(RuntimeError, match="bus fault"):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    assert gateway._sweep_bus_in_flight is False
    assert entry._on_unload == []


async def test_sweep_waits_for_other_gateways_before_raising_a_bus_error(hass: HomeAssistant) -> None:
    _, faulty = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _, other = _create_mock_gateway(hass, PRIMARY_MAC, name="F454")
    _recorded(faulty).send_paced.side_effect = RuntimeError("bus fault")

    async def reply(message):
        if message.who != 18:
            return None
        loop = asyncio.get_running_loop()
        written = loop.create_future()
        written._empty_reply = True
        loop.call_soon(written.set_result, time.monotonic())
        return written

    _recorded(other).send_status_request.side_effect = reply
    await async_setup_services(hass)
    with patch("asyncio.sleep", AsyncMock()), pytest.raises(RuntimeError, match="bus fault"):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    assert other.send_status_request.await_count == 6 + 45
    assert other._sweep_bus_in_flight is False


async def test_cancelling_the_action_withdraws_the_read_in_the_send_queue(hass: HomeAssistant) -> None:
    """A stopped script cancels the action it waits for: what is still queued is not sent."""
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    # The worker is still busy with the first request when the sweep gets to its first WHO 18 read.
    async with _held_sweep(hass, gateway, "*#13**15##") as (far_end, sweep, release):
        while not far_end.waiting:
            await _real_time(0.01)
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep
        assert gateway._sweep_bus_in_flight is False
        assert entry._on_unload == []

        release.set()
        while gateway.send_buffer.qsize():
            await _real_time(0.01)
        assert "*#13**24##" in far_end.sent
        assert far_end.reads == []


@pytest.mark.parametrize("stop_at", ["*#18*53*51##", "*#18*51*113##"])
@pytest.mark.parametrize("flag", ["_terminate_listener", "_auth_refused", "_terminate_sender"])
async def test_sweep_bus_ends_with_the_gateway(hass: HomeAssistant, flag: str, stop_at: str) -> None:
    """No more reads after an unload or a refused password, among the known devices as in the scan."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _know(hass, "53")
    far_end = _FarEnd(LINUX)

    async def stop(frame: str) -> None:
        if frame == stop_at:
            setattr(gateway, flag, True)

    far_end.on_frame.side_effect = stop
    reads = await _sweep_through_worker(hass, gateway, far_end)
    assert reads == (["*#18*53*51##"] if "53" in stop_at else [*_reads("53", 51, 113), "*#18*51*113##"])
    assert gateway._sweep_bus_in_flight is False


async def test_sweep_bus_ends_with_a_gateway_double_too(hass: HomeAssistant) -> None:
    """The same for a gateway that returns no delivery future, whose scan goes on in one go."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")

    def stop(message: object) -> None:
        gateway._terminate_listener = str(message) == "*#18*52*51##"

    _recorded(gateway).send_status_request.side_effect = stop
    await async_setup_services(hass)
    with patch("asyncio.sleep", AsyncMock()):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    sent = [str(call.args[0]) for call in gateway.send_status_request.await_args_list]
    assert sent[-3:] == ["*#18*51*113##", "*#18*51*51##", "*#18*52*51##"]


async def test_sweep_bus_sends_nothing_to_a_gateway_that_is_stopping(hass: HomeAssistant, caplog) -> None:
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _recorded(gateway)._terminate_listener = True
    await async_setup_services(hass)

    with caplog.at_level("DEBUG", logger="custom_components.myhome"):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    gateway.send_status_request.assert_not_awaited()
    gateway.send_paced.assert_not_awaited()
    assert f"{services.sweep_log_id(gateway)} No bus sweep: the gateway is unloading or has no active sender" in caplog.messages


def test_is_sweep_handler_stopping_ignores_what_is_no_flag() -> None:
    assert _is_sweep_handler_stopping(SimpleNamespace()) is False  # type: ignore[arg-type]
    assert _is_sweep_handler_stopping(MagicMock()) is False


async def test_sweep_bus_skips_an_open_queue_after_all_workers_exit(hass: HomeAssistant) -> None:
    """A connection refusal can leave the queue open with no worker to resolve writes."""
    _, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    gateway.sending_workers = [asyncio.create_task(asyncio.sleep(0)) for _ in range(2)]
    await asyncio.gather(*gateway.sending_workers)
    _recorded(gateway)
    await async_setup_services(hass)
    with patch("asyncio.sleep", AsyncMock()):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    gateway.send_status_request.assert_not_awaited()
    gateway.send_paced.assert_not_awaited()

    _, standby = _create_mock_gateway(hass, PRIMARY_MAC, name="F454")
    standby.is_connected = True
    with patch.object(gateway, "_get_standby_gateway", return_value=standby):
        assert not _is_sweep_handler_stopping(gateway)
        gateway.is_connected = True
        assert _is_sweep_handler_stopping(gateway)
        gateway.is_connected = False
        standby.sending_workers = gateway.sending_workers
        assert _is_sweep_handler_stopping(gateway)


async def _standby_for_stopped_primary(hass: HomeAssistant, model: str, replacement: str):
    """Leave the disconnected primary's queue open after its last worker exits."""
    _, primary = _create_mock_gateway(hass, PRIMARY_MAC, name=model, topology=TOPOLOGY_SHARED)
    _, standby = _create_mock_gateway(
        hass, GATEWAY_MAC, name=replacement, topology=TOPOLOGY_SHARED,
        role=ROLE_STANDBY, primary_gateway=PRIMARY_MAC,
    )
    primary.sending_workers = [asyncio.create_task(asyncio.sleep(0))]
    await asyncio.gather(*primary.sending_workers)
    standby.is_connected = True
    standby.send_status_request = AsyncMock()
    primary._wait_for_bus_quiet = AsyncMock()
    await async_setup_services(hass)
    return primary, standby


async def _sweep_primary(hass: HomeAssistant, **data) -> None:
    with patch("asyncio.sleep", AsyncMock()), patch.object(services.gw_module, "PACED_WRITE_TIMEOUT", 0.02):
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: PRIMARY_MAC, **data}, blocking=True
        )


async def test_probe_skips_the_last_local_write_but_sweeps_the_standby(hass: HomeAssistant) -> None:
    """The last worker exits after the WHO 1013 read is queued. Only the bus reads fail over."""
    primary, standby = await _standby_for_stopped_primary(hass, "F454", "F454")
    workers = primary.sending_workers
    primary.sending_workers = []

    def stop_after_identity(frames):
        assert not frames
        primary.sending_workers = workers

    primary.send_paced = AsyncMock(side_effect=stop_after_identity)
    primary._wait_for_write = AsyncMock(wraps=primary._wait_for_write)
    with patch.object(primary, "_refused_by_gateway", return_value=True):
        await _sweep_primary(hass, probe_capabilities=True)
    assert str(primary.send_buffer._queue[-1]["message"]) == "*#1013**1##"
    primary._wait_for_write.assert_not_awaited()
    assert primary.last_capability_probe is None
    assert [str(call.args[0]) for call in standby.send_status_request.await_args_list] == UNCONFIRMED_READS


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("auth_refused", [False, True])
async def test_sweep_only_queues_reads_the_standby_can_send(
    hass: HomeAssistant, force: bool, auth_refused: bool,
) -> None:
    """An F450 can stand in for WHO 4 only, even when the F454 supports WHO 18."""
    primary, standby = await _standby_for_stopped_primary(hass, "F454", "F450")
    if auth_refused:
        with patch.object(type(primary.config_entry), "async_start_reauth"):
            primary._on_auth_refused("password_error", "command")
    pool = primary._command_pool
    with patch.object(pool, "send_status_request", wraps=pool.send_status_request) as local:
        await _sweep_primary(hass, force=force)
    local.assert_not_awaited()
    sent = [str(call.args[0]) for call in standby.send_status_request.await_args_list]
    assert sent == (["*#4*0##"] if force else [])


async def test_standby_lighting_delivery_runs_areas_between_probe_and_energy(hass: HomeAssistant) -> None:
    """The lazy standby query filter still yields a delivery list, even without point replies."""
    primary, standby = await _standby_for_stopped_primary(hass, "F454", "F454")
    send_paced = primary.send_paced
    phases = []

    async def pace(frames):
        assert not isinstance(frames, list)
        delivered = await send_paced(frames)
        assert isinstance(delivered, list) and "*#1*0##" in delivered
        phases.append("general")
        return delivered

    async def areas(*, observed_scopes, force):
        assert not observed_scopes and not force
        assert primary._sweep_bus_in_flight
        assert not any(call.args[0].who == 18 for call in standby.send_status_request.await_args_list)
        phases.append("areas")

    with (
        patch.object(primary, "send_paced", side_effect=pace),
        patch.object(services, "async_probe_capabilities", side_effect=lambda _: phases.append("probe")),
        patch.object(primary, "async_sweep_who1_areas", side_effect=areas),
    ):
        await _sweep_primary(hass, probe_capabilities=True)

    assert phases == ["general", "probe", "areas"]
    sent = [str(call.args[0]) for call in standby.send_status_request.await_args_list]
    assert sent[0] == "*#1*0##"
    assert [frame for frame in sent if frame.startswith("*#18*")] == UNCONFIRMED_READS
    assert primary.send_buffer.empty()
    assert not primary.config_entry._on_unload and not standby.config_entry._on_unload


async def test_sweep_uses_the_standby_who18_profile(hass: HomeAssistant) -> None:
    primary, standby = await _standby_for_stopped_primary(hass, "F450", "F454")
    await _sweep_primary(hass)
    sent = [str(call.args[0]) for call in standby.send_status_request.await_args_list]
    assert [frame for frame in sent if frame.startswith("*#18*")] == UNCONFIRMED_READS
    assert primary.send_buffer.empty()


async def test_sweep_stops_when_the_standby_disconnects_between_general_reads(hass: HomeAssistant) -> None:
    primary, standby = await _standby_for_stopped_primary(hass, "F454", "F454")

    def disconnect(message):
        assert message.who == 1
        standby.is_connected = False

    standby.send_status_request.side_effect = disconnect
    await _sweep_primary(hass)
    standby.send_status_request.assert_awaited_once()
    assert primary.send_buffer.empty()


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("change", ["disconnect", "unload", "profile"])
async def test_sweep_rechecks_the_standby_between_energy_reads(
    hass: HomeAssistant, force: bool, change: str,
) -> None:
    """Lose the WHO 18 route during either the unconfirmed scan or the forced point reads."""
    primary, standby = await _standby_for_stopped_primary(hass, "F454", "F454")
    primary.send_paced = AsyncMock()

    def lose_route(message):
        assert message.who == 18
        if change == "disconnect":
            standby.is_connected = False
        elif change == "unload":
            standby.config_entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
        else:
            standby.gateway.profile = services.gw_module._profile_for_model("F450")
        written = asyncio.get_running_loop().create_future()
        written.set_result(0.0)
        return written

    standby.send_status_request.side_effect = lose_route
    await _sweep_primary(hass, force=force)
    standby.send_status_request.assert_awaited_once()
    assert primary.send_buffer.empty()


@pytest.mark.parametrize("probe", [False, True])
@pytest.mark.parametrize("past_grace", [False, True])
async def test_sweep_bus_goes_through_the_warm_standby_of_a_gateway_that_refused_the_password(
    hass: HomeAssistant, past_grace: bool, probe: bool,
) -> None:
    """The sessions of the primary are closed for good, yet its traffic is written: by the standby."""
    entry, primary = _create_mock_gateway(hass, PRIMARY_MAC, name="F461", topology=TOPOLOGY_SHARED)
    _, standby = _create_mock_gateway(
        hass, GATEWAY_MAC, name="F454", topology=TOPOLOGY_SHARED, role=ROLE_STANDBY, primary_gateway=PRIMARY_MAC
    )
    standby.is_connected = standby._available = primary._available = True
    if past_grace:
        primary._setup_at -= services.gw_module.AVAILABILITY_GRACE
    with patch.object(type(entry), "async_start_reauth"):
        primary._on_auth_refused("password_error", "command")
    assert (primary._auth_refused, primary.failover_active) == (True, past_grace)

    standby.send_status_request = AsyncMock()
    primary.send_paced = AsyncMock()
    await async_setup_services(hass)
    with patch("asyncio.sleep", AsyncMock()):
        await hass.services.async_call(
            DOMAIN, SERVICE_SWEEP_BUS, {ATTR_GATEWAY: PRIMARY_MAC, "probe_capabilities": probe}, blocking=True
        )
    sent = [str(call.args[0]) for call in standby.send_status_request.await_args_list]
    assert sent == UNCONFIRMED_READS
    standby.is_connected = False
    assert _is_sweep_handler_stopping(primary) is True


@pytest.mark.parametrize("state", [ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.NOT_LOADED])
def test_auth_refused_primary_stops_on_unload_even_with_standby(hass: HomeAssistant, state: ConfigEntryState) -> None:
    entry, primary = _create_mock_gateway(hass, PRIMARY_MAC, name="F461")
    primary._auth_refused = True
    with patch.object(primary, "_get_standby_gateway", return_value=SimpleNamespace(is_connected=True)):
        assert not _is_sweep_handler_stopping(primary)
        entry.mock_state(hass, state)
        if state is ConfigEntryState.NOT_LOADED:
            del entry.runtime_data
        assert _is_sweep_handler_stopping(primary)


def test_auth_refused_primary_requires_a_running_standby(hass: HomeAssistant) -> None:
    _, primary = _create_mock_gateway(hass, PRIMARY_MAC, name="F461")
    _, standby = _create_mock_gateway(hass, GATEWAY_MAC, name="F454")
    primary._auth_refused = True
    primary.is_connected = standby.is_connected = True
    with patch.object(primary, "_get_standby_gateway", return_value=standby) as get_standby:
        assert not _is_sweep_handler_stopping(primary)
        standby._terminate_listener = True
        assert _is_sweep_handler_stopping(primary)
        get_standby.return_value = primary
        assert _is_sweep_handler_stopping(primary)


async def test_unloading_a_gateway_ends_its_sweep_and_not_the_action(hass: HomeAssistant) -> None:
    """Both gateways start independently. Unloading the first leaves the second running."""
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _, other = _create_mock_gateway(hass, PRIMARY_MAC, name="F454")
    started, finish = asyncio.Event(), asyncio.Event()

    async def hold_other(_frames: list[str]) -> None:
        started.set()
        await finish.wait()

    _recorded(other).send_paced.side_effect = hold_other
    async with (
        asyncio.timeout(10),
        _held_sweep(hass, gateway, "*#18*51*113##") as (far_end, sweep, _release),
    ):
        await started.wait()
        assert gateway._sweep_bus_in_flight and other._sweep_bus_in_flight
        await entry._async_process_on_unload(hass)
        finish.set()
        assert await sweep is None
        assert far_end.reads == ["*#18*51*113##"]

    assert gateway._sweep_bus_in_flight is False
    assert entry._on_unload == []
    assert other.send_status_request.await_count == 6 + 45


async def test_sweep_removes_unload_cancellation_when_cleanup_raises(hass: HomeAssistant) -> None:
    """A cleanup error replaces CancelledError but cannot leave its cancellation count behind."""
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    task = asyncio.current_task()
    assert task is not None
    before = task.cancelling()
    with pytest.raises(RuntimeError, match="cleanup failed"), services._sweep_in_flight(gateway):
        unload, = entry._on_unload
        unload()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError as err:
            raise RuntimeError("cleanup failed") from err
    assert task.cancelling() == before
    assert gateway._sweep_bus_in_flight is False
    assert entry._on_unload == []


async def test_unloading_a_gateway_ends_the_general_requests_of_its_sweep(hass: HomeAssistant) -> None:
    """There is no command worker left to take them, and each would be waited for a minute."""
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    _recorded(gateway)
    waiting = asyncio.Event()

    async def wait_for_the_bus(_frames: list[str]) -> None:
        waiting.set()
        await asyncio.Event().wait()

    gateway.send_paced.side_effect = wait_for_the_bus
    await async_setup_services(hass)
    with patch("asyncio.sleep", AsyncMock()):
        sweep = asyncio.create_task(hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True))
        await waiting.wait()
        await entry._async_process_on_unload(hass)
        assert await sweep is None
    assert not any("*#18*" in str(call) for call in gateway.send_status_request.await_args_list)


async def test_unloading_the_config_entry_of_a_gateway_ends_its_sweep(hass: HomeAssistant) -> None:
    """The same, with everything Home Assistant and the integration do on an unload."""
    entry = await _setup_sweep_entry(hass, model="F461")
    gateway = entry.runtime_data.gateway

    async with _held_sweep(hass, gateway, "*#18*51*113##") as (far_end, sweep, _release):
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await sweep is None
        assert far_end.reads == ["*#18*51*113##"]
    assert gateway._sweep_bus_in_flight is False


async def test_a_cancelled_action_stays_cancelled_when_its_gateway_is_unloaded(hass: HomeAssistant) -> None:
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")
    async with _held_sweep(hass, gateway, "*#18*51*113##") as (_far_end, sweep, _release):
        unload, = entry._on_unload
        sweep.cancel()
        unload()
        with pytest.raises(asyncio.CancelledError):
            await sweep
    assert gateway._sweep_bus_in_flight is False


async def test_duplicate_unload_cancels_the_sweep_only_once(hass: HomeAssistant) -> None:
    entry, gateway = _create_mock_gateway(hass, GATEWAY_MAC, name="F461")

    async def sweep() -> None:
        with services._sweep_in_flight(gateway):
            unload, = entry._on_unload
            unload()
            unload()
            assert task.cancelling() == 1
            await asyncio.sleep(0)

    task = asyncio.create_task(sweep())
    await task
    assert task.cancelling() == 0
    assert gateway._sweep_bus_in_flight is False
    assert entry._on_unload == []


async def test_the_unload_callback_of_a_finished_sweep_cancels_nothing() -> None:
    """An entry without a list to take it off again may still call it, while the next gateway is swept."""
    callbacks: list = []
    handler = SimpleNamespace(config_entry=SimpleNamespace(async_on_unload=callbacks.append))
    with services._sweep_in_flight(handler):  # type: ignore[arg-type]
        assert handler._sweep_bus_in_flight is True
    assert handler._sweep_bus_in_flight is False

    callbacks[0]()
    await asyncio.sleep(0)  # where a cancellation would arrive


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
