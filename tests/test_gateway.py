import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from homeassistant.const import (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
)
from OWNd.message import (
    OWNAlarmEvent,
    OWNAutomationEvent,
    OWNCENEvent,
    OWNCENPlusEvent,
    OWNCommand,
    OWNEnergyEvent,
    OWNGatewayCommand,
    OWNGatewayEvent,
    OWNHeatingCommand,
    OWNLightingEvent,
    OWNMessage,
    OWNSceneEvent,
)
from OWNd.profiles import GatewayProfile

from custom_components.myhome.const import (
    CONF_DEVICE_TYPE,
    CONF_FIRMWARE,
    CONF_LONG_PRESS,
    CONF_LONG_PRESS_REPEAT,
    CONF_LONG_RELEASE,
    CONF_MANUFACTURER,
    CONF_MANUFACTURER_URL,
    CONF_ROTARY_CCW_FAST,
    CONF_ROTARY_CCW_SLOW,
    CONF_ROTARY_CW_FAST,
    CONF_ROTARY_CW_SLOW,
    CONF_SHORT_PRESS,
    CONF_SHORT_RELEASE,
    CONF_SSDP_LOCATION,
    CONF_SSDP_ST,
    CONF_UDN,
    DOMAIN,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_events import OWNScenarioPlusEvent


@pytest.fixture
def mock_config_entry():
    entry = MagicMock()
    entry.data = {
        CONF_HOST: "192.168.1.5",
        CONF_PORT: 20000,
        CONF_PASSWORD: "open",
        CONF_SSDP_LOCATION: "",
        CONF_SSDP_ST: "",
        CONF_DEVICE_TYPE: "Gateway",
        CONF_FRIENDLY_NAME: "GW",
        CONF_MANUFACTURER: "Bticino",
        CONF_MANUFACTURER_URL: "",
        CONF_NAME: "MYHOME",
        CONF_FIRMWARE: "1.0",
        CONF_MAC: "00:11:22:33:44:55",
        CONF_UDN: "1234",
    }
    return entry


@pytest.fixture
def gateway_handler(mock_config_entry):
    mock_hass = MagicMock()
    mock_hass.data = {}
    handler = MyHOMEGatewayHandler(mock_hass, mock_config_entry)
    return handler


def test_gateway_properties(gateway_handler, mock_config_entry):
    assert gateway_handler.mac == "00:11:22:33:44:55"
    assert gateway_handler.unique_id == "00:11:22:33:44:55"
    assert gateway_handler.log_id == "[MYHOME gateway - 192.168.1.5]"
    assert gateway_handler.manufacturer == "Bticino"
    assert gateway_handler.name == "MYHOME Gateway"
    assert gateway_handler.model == "MYHOME"
    assert gateway_handler.firmware == "1.0"
    assert gateway_handler.profile is not None

    # Test mac fallback when serial is empty
    mock_config_entry.data[CONF_MAC] = ""
    handler_no_mac = MyHOMEGatewayHandler(gateway_handler.hass, mock_config_entry)
    assert handler_no_mac.mac == ""

    # Test mac fallback when dr.format_mac returns None
    with patch("custom_components.myhome.gateway.dr.format_mac", return_value=None):
        assert gateway_handler.mac == "00:11:22:33:44:55"


def test_gateway_availability_requires_connection(gateway_handler):
    """Availability changes only after a real event-session transition."""
    assert gateway_handler.available is False
    assert gateway_handler.own_available is False
    assert gateway_handler.connected_since is None

    with patch("custom_components.myhome.gateway.async_dispatcher_send") as send:
        gateway_handler._on_event_connection_state_change(True)

    assert gateway_handler.available is True
    assert gateway_handler.own_available is True
    assert gateway_handler.is_connected is True
    assert gateway_handler.connected_since is not None
    assert gateway_handler.event_connections == 1
    assert send.call_args_list == [
        call(gateway_handler.hass, gateway_handler.availability_signal),
        call(gateway_handler.hass, gateway_handler.connection_state_signal),
    ]


def test_gateway_transient_disconnect_stays_available(gateway_handler):
    """A recovery inside the grace period must not flap entity availability."""
    cancel_timer = MagicMock()
    gateway_handler._on_event_connection_state_change(True)
    first_connected = gateway_handler.connected_since

    with (
        patch(
            "custom_components.myhome.gateway.async_call_later",
            return_value=cancel_timer,
        ) as call_later,
        patch("custom_components.myhome.gateway.async_dispatcher_send") as send,
    ):
        gateway_handler._on_event_connection_state_change(False)
        assert gateway_handler.available is True
        call_later.assert_called_once()

        gateway_handler._on_event_connection_state_change(True)

    cancel_timer.assert_called_once()
    assert gateway_handler.available is True
    assert gateway_handler.event_connections == 2
    assert gateway_handler.connected_since is not None
    assert first_connected is not None
    assert gateway_handler.connected_since >= first_connected
    send.assert_called_once_with(
        gateway_handler.hass,
        gateway_handler.connection_state_signal,
    )


def test_gateway_sustained_disconnect_marks_unavailable(gateway_handler):
    """A disconnect lasting beyond the grace period marks entities unavailable."""
    gateway_handler._on_event_connection_state_change(True)

    with (
        patch("custom_components.myhome.gateway.async_call_later") as call_later,
        patch("custom_components.myhome.gateway.async_dispatcher_send") as send,
    ):
        gateway_handler._on_event_connection_state_change(False)
        mark_unavailable = call_later.call_args.args[2]
        mark_unavailable(None)

    assert gateway_handler.available is False
    assert gateway_handler.own_available is False
    assert gateway_handler.is_connected is False
    assert send.call_args_list == [
        call(gateway_handler.hass, gateway_handler.connection_state_signal),
        call(gateway_handler.hass, gateway_handler.availability_signal),
    ]


def test_gateway_stale_unavailable_callback_is_ignored(gateway_handler):
    """A stale grace-period callback must not undo a successful reconnect."""
    gateway_handler._on_event_connection_state_change(True)

    with patch("custom_components.myhome.gateway.async_dispatcher_send") as send:
        gateway_handler._mark_unavailable(None)

    assert gateway_handler.available is True
    assert gateway_handler.is_connected is True
    send.assert_not_called()


@pytest.mark.asyncio
async def test_gateway_test_connection(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNSession") as mock_session_cls:
        mock_session = MagicMock()
        mock_session.test_connection = AsyncMock(return_value={"Success": True})
        mock_session_cls.return_value = mock_session

        res = await gateway_handler.test()
        assert res == {"Success": True}
        mock_session.test_connection.assert_called_once()

@pytest.mark.asyncio
async def test_gateway_test_connection_alphanumeric_password(gateway_handler):
    """Verify Issue #260: F454 gateway with alphanumeric password passes test_connection."""
    gateway_handler.gateway.password = "F454_Alphanumeric_Password"
    nonce_a = "1234567890123456789012345678901234567890"

    mock_reader = AsyncMock()
    mock_writer = MagicMock()
    mock_writer.drain = AsyncMock()
    mock_writer.close = MagicMock()
    mock_writer.wait_closed = AsyncMock()

    call_count = 0
    async def mock_readuntil(sep=b"##"):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return b"*#*1##"
        elif call_count == 2:
            return b"*98*1##"  # F454 SHA-1 challenge
        elif call_count == 3:
            return f"*#{nonce_a}##".encode()
        else:
            last_call = mock_writer.write.call_args[0][0].decode()
            parts = last_call.strip("*#").split("*")
            rb = parts[0]
            from OWNd.connection import OWNSession
            dummy = OWNSession(gateway=gateway_handler.gateway)
            server_hmac = dummy._decode_hmac_response("sha1", gateway_handler.gateway.password, nonce_a, rb)
            return f"*#{server_hmac}##".encode()

    mock_reader.readuntil = mock_readuntil

    with patch("asyncio.open_connection", new=AsyncMock(return_value=(mock_reader, mock_writer))):
        res = await gateway_handler.test()
        assert res == {"Success": True, "Message": None}


@pytest.mark.asyncio
async def test_gateway_send_and_send_status_request(gateway_handler):
    cmd = MagicMock(spec=OWNCommand)
    await gateway_handler.send(cmd)
    item = await gateway_handler.send_buffer.get()
    assert item["message"] == cmd
    assert item["is_status_request"] is False

    await gateway_handler.send_status_request(cmd)
    item_status = await gateway_handler.send_buffer.get()
    assert item_status["message"] == cmd
    assert item_status["is_status_request"] is True


@pytest.mark.asyncio
async def test_gateway_initial_discovery_queues_sweep(gateway_handler, fast_bus_pacing):
    """The startup sweep queues lighting, covers, heating, audio and energy meter status requests.

    WHO 16 goes out as dimension 5 (``*#16*0*5##``): gateways NACK the bare ``*#16*0##``.
    WHO 18 probes meter 51 for total energy and active power.
    """
    await gateway_handler.initial_discovery()
    queued = []
    while not gateway_handler.send_buffer.empty():
        item = gateway_handler.send_buffer.get_nowait()
        assert item["is_status_request"] is True
        queued.append(str(item["message"]))
    assert queued == ["*#1*0##", "*#2*0##", "*#4*0##", "*#16*0*5##", "*#18*51*51##", "*#18*51*113##"]


@pytest.mark.asyncio
async def test_gateway_initial_discovery_f454_nack_continues(gateway_handler, fast_bus_pacing, monkeypatch):
    """A NACK on the WHO 1 general request (F454) neither aborts nor stalls the sweep (#578).

    The worker runs alongside the sweep, so the NACK reaches ``initial_discovery`` as a
    cancelled write; the write timeout is long, so waiting it out would fail the test.
    """
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 5.0)
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(return_value={"Success": True})
        mock_cmd_session.close = AsyncMock()
        mock_cmd_class.return_value = mock_cmd_session
        gateway_handler._event_session_ready.set()
        gateway_handler.sending_workers = [MagicMock()]

        sent_frames = []

        async def mock_send(message, is_status_request):
            sent_frames.append(str(message))
            if str(message) == "*#18*51*113##":
                gateway_handler._terminate_sender = True
            if str(message) == "*#1*0##":
                # F454 NACK returns None/empty without raising
                return None
            return []

        mock_cmd_session.send = AsyncMock(side_effect=mock_send)

        worker = asyncio.get_running_loop().create_task(gateway_handler.sending_loop(0))
        try:
            start = time.monotonic()
            await gateway_handler.initial_discovery()
            elapsed = time.monotonic() - start
        finally:
            worker.cancel()

        assert sent_frames == ["*#1*0##", "*#2*0##", "*#4*0##", "*#16*0*5##", "*#18*51*51##", "*#18*51*113##"]
        assert elapsed < 2.0
        assert not gateway_handler.initial_discovery_pending


@pytest.mark.asyncio
async def test_gateway_initial_discovery_skips_who1_when_follower(gateway_handler, fast_bus_pacing, monkeypatch):
    """A follower gateway skips WHO 1 unless it is delegated to it (#578)."""
    monkeypatch.setattr(MyHOMEGatewayHandler, "is_follower", property(lambda self: True))
    monkeypatch.setattr(MyHOMEGatewayHandler, "delegated_whos", property(lambda self: {2}))

    await gateway_handler.initial_discovery()
    queued = []
    while not gateway_handler.send_buffer.empty():
        item = gateway_handler.send_buffer.get_nowait()
        queued.append(str(item["message"]))
    assert queued == ["*#2*0##"]


@pytest.mark.asyncio
async def test_gateway_initial_discovery_skips_who1_when_delegated_away(gateway_handler, fast_bus_pacing, monkeypatch):
    """A primary gateway skips WHO 1 when it is delegated away to a secondary (#578)."""
    monkeypatch.setattr(MyHOMEGatewayHandler, "delegated_away_whos", property(lambda self: {1}))

    await gateway_handler.initial_discovery()
    queued = []
    while not gateway_handler.send_buffer.empty():
        item = gateway_handler.send_buffer.get_nowait()
        queued.append(str(item["message"]))
    assert queued == ["*#2*0##", "*#4*0##", "*#16*0*5##", "*#18*51*51##", "*#18*51*113##"]


@pytest.mark.asyncio
async def test_gateway_initial_discovery_profile_unsupported(gateway_handler, fast_bus_pacing):
    """When gateway profile does not support WHO 1, it is skipped (#578)."""
    with patch.object(gateway_handler, "_profile_supports_who", side_effect=lambda who: who != 1):
        await gateway_handler.initial_discovery()
        queued = []
        while not gateway_handler.send_buffer.empty():
            item = gateway_handler.send_buffer.get_nowait()
            queued.append(str(item["message"]))
        assert queued == ["*#2*0##", "*#4*0##", "*#5*0##", "*#16*0*5##", "*#18*51*51##", "*#18*51*113##"]


@pytest.mark.asyncio
async def test_gateway_initial_discovery_profiles_who5_who18(mock_config_entry, fast_bus_pacing):
    """Profile-specific discovery sends WHO 5 on MH202, WHO 18 on F454 and MH200N, and omits both on MH200 (#681, OWNd 184)."""
    mock_hass = MagicMock()
    mock_hass.data = {}

    from OWNd.profiles import get_gateway_profile

    # MH202: supports WHO 1, 2, 4, 5, 16, 18
    h_mh202 = MyHOMEGatewayHandler(mock_hass, mock_config_entry)
    h_mh202.gateway.profile = get_gateway_profile("MH202")
    frames_mh202 = h_mh202._discovery_frames()
    assert "*#5*0##" in frames_mh202
    assert "*#18*51*51##" in frames_mh202
    assert "*#18*51*113##" in frames_mh202

    # F454: supports WHO 1, 2, 4, 5 (cosoai), 16, 18
    h_f454 = MyHOMEGatewayHandler(mock_hass, mock_config_entry)
    h_f454.gateway.profile = get_gateway_profile("F454")
    frames_f454 = h_f454._discovery_frames()
    assert "*#5*0##" in frames_f454
    assert "*#18*51*51##" in frames_f454
    assert "*#18*51*113##" in frames_f454

    # MH200N: supports WHO 1, 2, 4, 5 (bt_alarm), 16, 18. A physical MH200N 1.1.8 answers
    # *#18*51*51## (tests/fixtures/traces/issue_466); OWNd lists WHO 18 for it from OWNd 184 on.
    h_mh200n = MyHOMEGatewayHandler(mock_hass, mock_config_entry)
    h_mh200n.gateway.profile = get_gateway_profile("MH200N")
    frames_mh200n = h_mh200n._discovery_frames()
    assert "*#5*0##" in frames_mh200n
    assert "*#18*51*51##" in frames_mh200n
    assert "*#18*51*113##" in frames_mh200n

    # MH200 (020102): ships bt_alarm (WHO 5) and bt_energia (WHO 3 only) without bt_supervisione — omits WHO 18.
    h_mh200 = MyHOMEGatewayHandler(mock_hass, mock_config_entry)
    h_mh200.gateway.profile = get_gateway_profile("MH200")
    frames_mh200 = h_mh200._discovery_frames()
    assert "*#5*0##" in frames_mh200
    assert "*#18*51*51##" not in frames_mh200

    # F461 / MyHomeServer1 / MH201: omit WHO 5 (no alarm daemon)
    for no_alarm_model in ("F461", "MyHomeServer1", "MH201"):
        h_na = MyHOMEGatewayHandler(mock_hass, mock_config_entry)
        h_na.gateway.profile = get_gateway_profile(no_alarm_model)
        assert "*#5*0##" not in h_na._discovery_frames()
    assert "*#18*51*113##" not in frames_mh200

    # F455: supports WHO 1, 2, 4, 18, but NOT WHO 5 or WHO 16
    h_f455 = MyHOMEGatewayHandler(mock_hass, mock_config_entry)
    h_f455.gateway.profile = get_gateway_profile("F455")
    frames_f455 = h_f455._discovery_frames()
    assert "*#16*0*5##" not in frames_f455
    assert "*#5*0##" not in frames_f455
    assert "*#18*51*51##" in frames_f455
    assert "*#18*51*113##" in frames_f455

    # H4890: supports WHO 1, 2, 4, 5, 16, 18
    h_h4890 = MyHOMEGatewayHandler(mock_hass, mock_config_entry)
    h_h4890.gateway.profile = get_gateway_profile("H4890")
    frames_h4890 = h_h4890._discovery_frames()
    assert "*#5*0##" in frames_h4890
    assert "*#16*0*5##" in frames_h4890
    assert "*#18*51*51##" in frames_h4890
    assert "*#18*51*113##" in frames_h4890



@pytest.mark.asyncio
async def test_gateway_close_listener(gateway_handler):
    gateway_handler.sending_workers = [MagicMock(), MagicMock()]
    cancel_timer = MagicMock()
    gateway_handler._unavailable_timer = cancel_timer
    gateway_handler._available = True
    gateway_handler.is_connected = True
    res = await gateway_handler.close_listener()
    assert res is True
    assert gateway_handler._terminate_sender is True
    assert gateway_handler._terminate_listener is True
    assert gateway_handler.available is False
    assert gateway_handler.is_connected is False
    assert gateway_handler._unavailable_timer is None
    cancel_timer.assert_called_once()

    # Queue full handling
    with patch.object(gateway_handler.send_buffer, "put_nowait", side_effect=asyncio.QueueFull):
        res2 = await gateway_handler.close_listener()
        assert res2 is True


@pytest.mark.asyncio
async def test_listening_loop_lighting(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock()

        msg_gen = MagicMock(spec=OWNLightingEvent)
        msg_gen.is_translation = False
        msg_gen.is_general = True
        msg_gen.is_on = True
        msg_gen.human_readable_log = "L Gen"

        msg_area = MagicMock(spec=OWNLightingEvent)
        msg_area.is_translation = False
        msg_area.is_general = False
        msg_area.is_area = True
        msg_area.is_on = False
        msg_area.area = "1"
        msg_area.human_readable_log = "L Area"

        msg_group = MagicMock(spec=OWNLightingEvent)
        msg_group.is_translation = False
        msg_group.is_general = False
        msg_group.is_area = False
        msg_group.is_group = True
        msg_group.is_on = True
        msg_group.group = "5"
        msg_group.human_readable_log = "L Grp"

        mock_session.get_next.side_effect = [
            msg_gen,
            msg_area,
            msg_group,
            asyncio.CancelledError(),
        ]
        mock_session_class.return_value = mock_session

        gateway_handler.send_status_request = AsyncMock()

        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

        assert gateway_handler.hass.bus.async_fire.call_count >= 3
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_general_light_event", {"message": str(msg_gen), "event": "on"})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_area_light_event", {"message": str(msg_area), "area": "1", "event": "off"})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_group_light_event", {"message": str(msg_group), "group": "5", "event": "on"})


@pytest.mark.asyncio
async def test_listening_loop_lighting_unknown_is_on_skips_event(gateway_handler):
    """Lighting scope frames with is_on=None (unknown WHAT or motion) must not fire false off events."""
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock()

        # Unknown WHAT on area 1 (*1*19*1##): is_area=True, is_on=None
        msg_area_unknown = MagicMock(spec=OWNLightingEvent)
        msg_area_unknown.is_translation = False
        msg_area_unknown.is_general = False
        msg_area_unknown.is_area = True
        msg_area_unknown.is_on = None
        msg_area_unknown.area = "1"
        msg_area_unknown.human_readable_log = "Light 1 reports unknown lighting WHAT 19."

        # Unknown WHAT on general (*1*19*0##): is_general=True, is_on=None
        msg_gen_unknown = MagicMock(spec=OWNLightingEvent)
        msg_gen_unknown.is_translation = False
        msg_gen_unknown.is_general = True
        msg_gen_unknown.is_on = None
        msg_gen_unknown.human_readable_log = "Light 0 reports unknown lighting WHAT 19."

        # Unknown WHAT on group 5 (*1*19*#5##): is_group=True, is_on=None
        msg_group_unknown = MagicMock(spec=OWNLightingEvent)
        msg_group_unknown.is_translation = False
        msg_group_unknown.is_general = False
        msg_group_unknown.is_area = False
        msg_group_unknown.is_group = True
        msg_group_unknown.is_on = None
        msg_group_unknown.group = "5"
        msg_group_unknown.human_readable_log = "Light #5 reports unknown lighting WHAT 19."

        # Motion frame on area 2: is_area=True, is_on=None
        msg_area_motion = MagicMock(spec=OWNLightingEvent)
        msg_area_motion.is_translation = False
        msg_area_motion.is_general = False
        msg_area_motion.is_area = True
        msg_area_motion.is_on = None
        msg_area_motion.area = "2"
        msg_area_motion.human_readable_log = "Light/motion sensor 2 detected motion"

        mock_session.get_next.side_effect = [
            msg_area_unknown,
            msg_gen_unknown,
            msg_group_unknown,
            msg_area_motion,
            asyncio.CancelledError(),
        ]
        mock_session_class.return_value = mock_session

        gateway_handler.send_status_request = AsyncMock()

        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

        fired_events = [call.args[0] for call in gateway_handler.hass.bus.async_fire.call_args_list]
        assert "myhome_general_light_event" not in fired_events
        assert "myhome_area_light_event" not in fired_events
        assert "myhome_group_light_event" not in fired_events


@pytest.mark.asyncio
async def test_scope_events_fire_only_for_state_frames(gateway_handler):
    """#367: a dim step is not "on" and a WHO 2 dimension or unknown frame is not "stop".

    Real frames only: WHO 1 relative dim steps (plain, parameterised and general),
    the DIMENSION 11 level echoes an F461 / MyHomeServer1 puts on the event session
    for a scope level write (OWNd parses them as `OWNAutomationCommand`), WHO 2
    DIMENSION 10 frames on a scope address in the gateway's 3-digit priority
    format (a physical shutter reports DIMENSION 10 on its own point-to-point
    address only, so this is the defensive guard; OWNd parses them as
    `OWNAutomationEvent` with `is_opening` / `is_closing` False), one frame OWNd
    cannot parse (handed through as the raw string), one WHAT outside the WHO 2
    table (`*2*7*0##`, `is_opening` / `is_closing` None), and the advanced
    scope commands captured in `tests/fixtures/traces/issue_445/` (WHAT 10/11/12 on
    WHERE 0), and the area 10 stop `*2*0*100##` as the MyHomeServer1 028206
    firmware oracle replays it (`down *2*0*100##` -> `bus:$04B30A120A` and
    `own:*2*0*100##` on the event session; no community capture carries it).
    """
    frames = [
        OWNMessage.parse("*1*30*#5##"),  # group 5 dim up one step
        OWNMessage.parse("*1*31*3##"),  # area 3 dim down one step
        OWNMessage.parse("*1*30#2#100*#5##"),  # group 5 dim up, 2 levels at speed 100
        OWNMessage.parse("*1*30*0##"),  # general dim up
        OWNMessage.parse("*#2*#5*#11#001#1*50##"),  # DIMENSION 11 level echo, group 5 (OWNAutomationCommand)
        OWNMessage.parse("*#2*0*#11#001#1*50##"),  # DIMENSION 11 level echo, general (OWNAutomationCommand)
        OWNMessage.parse("*#2*#5*10*10*50*001*0##"),  # DIMENSION 10 on group 5: defensive guard (OWNAutomationEvent)
        OWNMessage.parse("*#2*0*10*10*50*001*0##"),  # DIMENSION 10 on general: defensive guard (OWNAutomationEvent)
        "*#2*0*10*xx*50*001*0##",  # malformed DIMENSION 10 frame: not an OWNMessage at all
        OWNMessage.parse("*2*7*0##"),  # WHAT outside the WHO 2 table: is_opening / is_closing None
        OWNMessage.parse("*2*10#001#1*0##"),  # advanced general stop (issue_445)
        OWNMessage.parse("*2*11#100#001#1*0##"),  # advanced general up (issue_445)
        OWNMessage.parse("*2*12#100#001#1*0##"),  # advanced general down (issue_445)
        OWNMessage.parse("*2*0*100##"),  # area 10 stop (MyHomeServer1 028206 oracle replay)
        OWNMessage.parse("*1*1*#6##"),  # group 6 on: a real state, still fired
        OWNMessage.parse("*1*0*#6##"),  # group 6 off
        OWNMessage.parse("*2*0*#5##"),  # group 5 stop: a real state
        OWNMessage.parse("*2*1*3##"),  # area 3 open
    ]
    assert OWNMessage.parse(frames[8]) is None
    assert [type(f).__name__ for f in frames[4:8]] == ["OWNAutomationCommand"] * 2 + ["OWNAutomationEvent"] * 2
    assert [f.dimension for f in frames[4:8]] == [11, 11, 10, 10]
    assert (frames[9].is_opening, frames[9].is_closing) == (None, None)
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock(side_effect=[*frames, asyncio.CancelledError()])
        mock_session_class.return_value = mock_session
        gateway_handler.send_status_request = AsyncMock()
        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

    fired = [
        (call.args[0], call.args[1].get("message"), call.args[1].get("event"))
        for call in gateway_handler.hass.bus.async_fire.call_args_list
        if call.args[0].endswith(("_light_event", "_automation_event"))
    ]
    assert fired == [
        ("myhome_general_automation_event", "*2*10#001#1*0##", "stop"),
        ("myhome_general_automation_event", "*2*11#100#001#1*0##", "open"),
        ("myhome_general_automation_event", "*2*12#100#001#1*0##", "close"),
        ("myhome_area_automation_event", "*2*0*100##", "stop"),
        ("myhome_group_light_event", "*1*1*#6##", "on"),
        ("myhome_group_light_event", "*1*0*#6##", "off"),
        ("myhome_group_automation_event", "*2*0*#5##", "stop"),
        ("myhome_area_automation_event", "*2*1*3##", "open"),
    ]
    # The dim steps still schedule the member re-sync of group 5 and area 3, with no
    # expected polarity: a step says nothing about where the members end up. The
    # general step sweeps the known light areas, none in this bare handler.
    assert sorted(gateway_handler._resync_timers) == ["#5", "#6", "3"]
    assert gateway_handler._resync_manager._resync_expected_on == {"#5": None, "3": None, "#6": False}


@pytest.mark.asyncio
async def test_general_dim_step_point_reports_fire_no_scope_events(gateway_handler):
    """Replay the live F461 2.0.11 capture of a general dim step (#367, 2026-10-25).

    `*1*30*0##` (general dim up; the plant has no dimmer) was acknowledged in 69 ms
    and echoed on the event session, after which every point re-reported its own
    state twice over about two seconds: `*1*0*06##`, `*1*0*07##`, `*1*0*09##` and
    `*2*0*05##`. `*1*31*#1##` (group 1 dim down) was acknowledged in 62 ms, echoed,
    and followed by `*1*0*06##` only. A dim step is not an "on" and a point report
    is a point event: none of these frames is a scope event. Both dim steps still
    reach the member re-sync: the general step sweeps the known light areas (none
    in this bare handler) and the group step finds that lights 06, 07 and 09 have
    just spoken, so no sweep is pending afterwards. Capture on file, to be ingested
    by a trace PR.
    """
    raw = [
        "*1*30*0##",  # general dim up, echoed on the event session
        "*2*0*05##",  # every point re-reports its state: cover 05 stopped
        "*1*0*06##",  # light 06 off
        "*1*0*07##",  # light 07 off
        "*1*0*09##",  # light 09 off
        "*1*0*06##",  # second round of the same reports
        "*2*0*05##",
        "*1*0*07##",
        "*1*0*09##",
        "*1*31*#1##",  # group 1 dim down, echoed on the event session
        "*1*0*06##",  # the only report that followed it
    ]
    frames = [OWNMessage.parse(f) for f in raw]
    assert all(frame is not None for frame in frames)
    gateway_handler._schedule_resync = MagicMock(wraps=gateway_handler._schedule_resync)
    with (
        patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class,
        patch("custom_components.myhome.gateway.async_dispatcher_send") as send,
    ):
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock(side_effect=[*frames, asyncio.CancelledError()])
        mock_session_class.return_value = mock_session
        gateway_handler.send_status_request = AsyncMock()
        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

    scope_events = [
        call.args[0]
        for call in gateway_handler.hass.bus.async_fire.call_args_list
        if call.args[0].endswith(("_light_event", "_automation_event"))
    ]
    assert scope_events == []
    # Every frame reached the point-to-point dispatch exactly once, in bus order.
    assert [str(call.args[2]) for call in send.call_args_list if call.args[1] == f"myhome_message_{gateway_handler.mac}"] == raw
    assert [str(call.args[0]) for call in gateway_handler._schedule_resync.call_args_list] == ["*1*30*0##", "*1*31*#1##"]
    # The point reports that preceded the group step count as its leading member
    # echoes (two are enough for a group of unknown membership), so the `#1` sweep
    # is satisfied before it is armed; the general step has no known area to sweep.
    assert gateway_handler._resync_timers == {}
    assert gateway_handler._resync_manager._resync_expected_on == {}


@pytest.mark.asyncio
async def test_listening_loop_automation(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock()

        msg_gen = MagicMock(spec=OWNAutomationEvent)
        msg_gen.is_translation = False
        msg_gen.is_general = True
        msg_gen.is_opening = True
        msg_gen.is_closing = False
        msg_gen.human_readable_log = "A Gen"

        msg_area = MagicMock(spec=OWNAutomationEvent)
        msg_area.is_translation = False
        msg_area.is_general = False
        msg_area.is_area = True
        msg_area.is_opening = False
        msg_area.is_closing = True
        msg_area.area = "2"
        msg_area.human_readable_log = "A Area"

        msg_group = MagicMock(spec=OWNAutomationEvent)
        msg_group.is_translation = False
        msg_group.is_general = False
        msg_group.is_area = False
        msg_group.is_group = True
        msg_group.is_opening = False
        msg_group.is_closing = False
        msg_group.group = "6"
        msg_group.human_readable_log = "A Grp"

        mock_session.get_next.side_effect = [
            msg_gen,
            msg_area,
            msg_group,
            asyncio.CancelledError(),
        ]
        mock_session_class.return_value = mock_session

        gateway_handler.send_status_request = AsyncMock()

        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_general_automation_event",
            {"message": str(msg_gen), "event": "open", "where": "0", "gateway_mac": gateway_handler.mac},
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_area_automation_event",
            {"message": str(msg_area), "area": "2", "event": "close", "where": "0", "gateway_mac": gateway_handler.mac},
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_group_automation_event",
            {"message": str(msg_group), "group": "6", "event": "stop", "where": "0", "gateway_mac": gateway_handler.mac},
        )


@pytest.mark.asyncio
async def test_listening_loop_automation_remaining_branches(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock()

        # General close and stop
        msg_gen_close = MagicMock(spec=OWNAutomationEvent)
        msg_gen_close.is_translation = False
        msg_gen_close.is_general = True
        msg_gen_close.is_opening = False
        msg_gen_close.is_closing = True
        msg_gen_close.human_readable_log = "A Gen Close"

        msg_gen_stop = MagicMock(spec=OWNAutomationEvent)
        msg_gen_stop.is_translation = False
        msg_gen_stop.is_general = True
        msg_gen_stop.is_opening = False
        msg_gen_stop.is_closing = False
        msg_gen_stop.human_readable_log = "A Gen Stop"

        # Area open and stop
        msg_area_open = MagicMock(spec=OWNAutomationEvent)
        msg_area_open.is_translation = False
        msg_area_open.is_general = False
        msg_area_open.is_area = True
        msg_area_open.is_opening = True
        msg_area_open.is_closing = False
        msg_area_open.area = "3"
        msg_area_open.human_readable_log = "A Area Open"

        msg_area_stop = MagicMock(spec=OWNAutomationEvent)
        msg_area_stop.is_translation = False
        msg_area_stop.is_general = False
        msg_area_stop.is_area = True
        msg_area_stop.is_opening = False
        msg_area_stop.is_closing = False
        msg_area_stop.area = "3"
        msg_area_stop.human_readable_log = "A Area Stop"

        # Group open and close
        msg_grp_open = MagicMock(spec=OWNAutomationEvent)
        msg_grp_open.is_translation = False
        msg_grp_open.is_general = False
        msg_grp_open.is_area = False
        msg_grp_open.is_group = True
        msg_grp_open.is_opening = True
        msg_grp_open.is_closing = False
        msg_grp_open.group = "7"
        msg_grp_open.human_readable_log = "A Grp Open"

        msg_grp_close = MagicMock(spec=OWNAutomationEvent)
        msg_grp_close.is_translation = False
        msg_grp_close.is_general = False
        msg_grp_close.is_area = False
        msg_grp_close.is_group = True
        msg_grp_close.is_opening = False
        msg_grp_close.is_closing = True
        msg_grp_close.group = "7"
        msg_grp_close.human_readable_log = "A Grp Close"

        mock_session.get_next.side_effect = [
            msg_gen_close,
            msg_gen_stop,
            msg_area_open,
            msg_area_stop,
            msg_grp_open,
            msg_grp_close,
            asyncio.CancelledError(),
        ]
        mock_session_class.return_value = mock_session
        gateway_handler.send_status_request = AsyncMock()

        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_general_automation_event",
            {"message": str(msg_gen_close), "event": "close", "where": "0", "gateway_mac": gateway_handler.mac},
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_general_automation_event",
            {"message": str(msg_gen_stop), "event": "stop", "where": "0", "gateway_mac": gateway_handler.mac},
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_area_automation_event",
            {"message": str(msg_area_open), "area": "3", "event": "open", "where": "0", "gateway_mac": gateway_handler.mac},
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_area_automation_event",
            {"message": str(msg_area_stop), "area": "3", "event": "stop", "where": "0", "gateway_mac": gateway_handler.mac},
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_group_automation_event",
            {"message": str(msg_grp_open), "group": "7", "event": "open", "where": "0", "gateway_mac": gateway_handler.mac},
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_group_automation_event",
            {"message": str(msg_grp_close), "group": "7", "event": "close", "where": "0", "gateway_mac": gateway_handler.mac},
        )


@pytest.mark.asyncio
async def test_listening_loop_other_events(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock()

        msg_heat = MagicMock(spec=OWNHeatingCommand)
        msg_heat.dimension = 14
        msg_heat.where = "#4"

        msg_heat2 = MagicMock(spec=OWNHeatingCommand)
        msg_heat2.dimension = 14
        msg_heat2.where = "5"

        msg_cenplus = MagicMock(spec=OWNCENPlusEvent)
        msg_cenplus.is_short_pressed = True
        msg_cenplus.is_short_pressed_and_hold = False
        msg_cenplus.is_held = False
        msg_cenplus.is_still_held = False
        msg_cenplus.is_released = False
        msg_cenplus.object = "1"
        msg_cenplus.push_button = "2"
        msg_cenplus.human_readable_log = "CP"

        msg_cen = MagicMock(spec=OWNCENEvent)
        msg_cen.is_pressed = False
        msg_cen.is_released_after_short_press = False
        msg_cen.is_held = True
        msg_cen.is_released_after_long_press = False
        msg_cen.object = "3"
        msg_cen.push_button = "4"
        msg_cen.human_readable_log = "C"

        msg_alarm = MagicMock(spec=OWNAlarmEvent)
        msg_alarm.where = "0"
        msg_alarm.state_name = "activation"
        msg_alarm.state_code = 1
        msg_alarm.is_alarm = False
        msg_alarm.human_readable_log = "Alarm Activation"

        mock_session.get_next.side_effect = [
            msg_heat,
            msg_heat2,
            msg_cenplus,
            msg_cen,
            msg_alarm,
            asyncio.CancelledError(),
        ]
        mock_session_class.return_value = mock_session

        gateway_handler.send_status_request = AsyncMock()

        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_cenplus_event",
            {
                "object": 1,
                "pushbutton": 2,
                "event": CONF_SHORT_PRESS,
                "where": "1",
                "gateway_mac": gateway_handler.mac,
            },
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_cen_event",
            {
                "object": 3,
                "pushbutton": 4,
                "event": CONF_LONG_PRESS,
                "where": "3",
                "gateway_mac": gateway_handler.mac,
            },
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_alarm_event",
            {
                "where": "0",
                "state": "activation",
                "state_code": 1,
                "is_alarm": False,
                "message": str(msg_alarm),
            },
        )
        assert gateway_handler.send_status_request.call_count >= 2



@pytest.mark.asyncio
async def test_listening_loop_cen_and_cenplus_variants(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock()

        # CENPlus: held, still_held, released, unmapped
        cp_held = MagicMock(spec=OWNCENPlusEvent, is_short_pressed=False, is_held=True, is_still_held=False, is_released=False, object="1", push_button="1", human_readable_log="cp_held")
        cp_still_held = MagicMock(spec=OWNCENPlusEvent, is_short_pressed=False, is_held=False, is_still_held=True, is_released=False, object="1", push_button="2", human_readable_log="cp_still_held")
        cp_released = MagicMock(spec=OWNCENPlusEvent, is_short_pressed=False, is_held=False, is_still_held=False, is_released=True, object="1", push_button="3", human_readable_log="cp_rel")
        cp_unmapped = MagicMock(spec=OWNCENPlusEvent, is_short_pressed=False, is_held=False, is_still_held=False, is_released=False, object="1", push_button="4", human_readable_log="cp_unm")

        # Rotary CEN+ events
        cp_cw_slow = MagicMock(spec=OWNCENPlusEvent, is_short_pressed=False, is_held=False, is_still_held=False, is_released=False, is_slowly_turned_cw=True, object="1", push_button="5", human_readable_log="cp_cw_s")
        cp_cw_fast = MagicMock(spec=OWNCENPlusEvent, is_short_pressed=False, is_held=False, is_still_held=False, is_released=False, is_quickly_turned_cw=True, object="1", push_button="6", human_readable_log="cp_cw_f")
        cp_ccw_slow = MagicMock(spec=OWNCENPlusEvent, is_short_pressed=False, is_held=False, is_still_held=False, is_released=False, is_slowly_turned_ccw=True, object="1", push_button="7", human_readable_log="cp_ccw_s")
        cp_ccw_fast = MagicMock(spec=OWNCENPlusEvent, is_short_pressed=False, is_held=False, is_still_held=False, is_released=False, is_quickly_turned_ccw=True, object="1", push_button="8", human_readable_log="cp_ccw_f")

        # CEN: pressed, released_after_short, released_after_long, unmapped
        c_pressed = MagicMock(spec=OWNCENEvent, is_pressed=True, is_released_after_short_press=False, is_held=False, is_released_after_long_press=False, object="2", push_button="1", human_readable_log="c_press")
        c_rel_short = MagicMock(spec=OWNCENEvent, is_pressed=False, is_released_after_short_press=True, is_held=False, is_released_after_long_press=False, object="2", push_button="2", human_readable_log="c_rel_short")
        c_rel_long = MagicMock(spec=OWNCENEvent, is_pressed=False, is_released_after_short_press=False, is_held=False, is_released_after_long_press=True, object="2", push_button="3", human_readable_log="c_rel_long")
        c_unmapped = MagicMock(spec=OWNCENEvent, is_pressed=False, is_released_after_short_press=False, is_held=False, is_released_after_long_press=False, object="2", push_button="4", human_readable_log="c_unm")

        mock_session.get_next.side_effect = [
            cp_held,
            cp_still_held,
            cp_released,
            cp_unmapped,
            cp_cw_slow,
            cp_cw_fast,
            cp_ccw_slow,
            cp_ccw_fast,
            c_pressed,
            c_rel_short,
            c_rel_long,
            c_unmapped,
            asyncio.CancelledError(),
        ]
        mock_session_class.return_value = mock_session
        gateway_handler.send_status_request = AsyncMock()

        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cenplus_event", {"object": 1, "pushbutton": 1, "event": CONF_LONG_PRESS, "where": "1", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cenplus_event", {"object": 1, "pushbutton": 2, "event": CONF_LONG_PRESS_REPEAT, "where": "1", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cenplus_event", {"object": 1, "pushbutton": 3, "event": CONF_LONG_RELEASE, "where": "1", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cenplus_event", {"object": 1, "pushbutton": 4, "event": None, "where": "1", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cenplus_event", {"object": 1, "pushbutton": 5, "event": CONF_ROTARY_CW_SLOW, "where": "1", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cenplus_event", {"object": 1, "pushbutton": 6, "event": CONF_ROTARY_CW_FAST, "where": "1", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cenplus_event", {"object": 1, "pushbutton": 7, "event": CONF_ROTARY_CCW_SLOW, "where": "1", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cenplus_event", {"object": 1, "pushbutton": 8, "event": CONF_ROTARY_CCW_FAST, "where": "1", "gateway_mac": gateway_handler.mac})

        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cen_event", {"object": 2, "pushbutton": 1, "event": CONF_SHORT_PRESS, "where": "2", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cen_event", {"object": 2, "pushbutton": 2, "event": CONF_SHORT_RELEASE, "where": "2", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cen_event", {"object": 2, "pushbutton": 3, "event": CONF_LONG_RELEASE, "where": "2", "gateway_mac": gateway_handler.mac})
        gateway_handler.hass.bus.async_fire.assert_any_call("myhome_cen_event", {"object": 2, "pushbutton": 4, "event": None, "where": "2", "gateway_mac": gateway_handler.mac})


@pytest.mark.asyncio
async def test_listening_loop_cenplus_hold_fires_long_press_once(gateway_handler):
    # fedem95's MH201 trace (#418): a 2.18 s hold on button 2 of CEN+ object 1.
    frames = ["*25*22#2*21##", "*25*23#2*21##", "*25*23#2*21##", "*25*23#2*21##", "*25*23#2*21##", "*25*24#2*21##"]
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock(side_effect=[OWNMessage.parse(f) for f in frames] + [asyncio.CancelledError()])
        mock_session_class.return_value = mock_session
        gateway_handler.send_status_request = AsyncMock()

        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

    payloads = [
        c.args[1]
        for c in gateway_handler.hass.bus.async_fire.call_args_list
        if c.args[0] == "myhome_cenplus_event"
    ]
    assert [p["event"] for p in payloads] == [CONF_LONG_PRESS] + [CONF_LONG_PRESS_REPEAT] * 4 + [CONF_LONG_RELEASE]
    # WHERE 21 is CEN+ object 1; the button comes from the #2 WHAT parameter.
    assert {(p["object"], p["pushbutton"], p["where"]) for p in payloads} == {(1, 2, "1")}


@pytest.mark.asyncio
async def test_listening_loop_translation_gateway_and_unsupported(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock()

        # Translation message
        msg_trans = MagicMock(spec=OWNLightingEvent)
        msg_trans.is_translation = True
        msg_trans.human_readable_log = "Trans"

        # Gateway Event
        msg_gw_evt = MagicMock(spec=OWNGatewayEvent)
        msg_gw_evt.human_readable_log = "GW Evt"

        # Gateway Command
        msg_gw_cmd = MagicMock(spec=OWNGatewayCommand)
        msg_gw_cmd.human_readable_log = "GW Cmd"

        # Energy message
        msg_energy = MagicMock(spec=OWNEnergyEvent)
        msg_energy.who = 18
        msg_energy.human_readable_log = "Energy"

        # Unsupported OWNMessage
        msg_unsupported = MagicMock(spec=OWNMessage)
        msg_unsupported.human_readable_log = "Unsupported"

        # Non-message raw data
        raw_non_msg = "RAW_BYTES_STRING"

        mock_session.get_next.side_effect = [
            msg_trans,
            msg_gw_evt,
            msg_gw_cmd,
            msg_energy,
            msg_unsupported,
            raw_non_msg,
            asyncio.CancelledError(),
        ]
        mock_session_class.return_value = mock_session
        gateway_handler.send_status_request = AsyncMock()

        try:
            await gateway_handler.listening_loop()
        except asyncio.CancelledError:
            pass

        assert len(gateway_handler.bus_monitor.get_recent_frames()) >= 4


@pytest.mark.asyncio
async def test_listening_loop_generate_events_and_clean_termination(gateway_handler):
    gateway_handler.generate_events = True
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.close = AsyncMock()
        mock_session.get_next = AsyncMock()

        msg_own = MagicMock(spec=OWNLightingEvent)
        msg_own.event_content = {"what": "1", "where": "12"}
        msg_own.is_translation = False
        msg_own.is_general = False
        msg_own.is_area = False
        msg_own.is_group = False
        msg_own.human_readable_log = "Msg"

        raw_str = "NON_OWN_MESSAGE"

        def side_effect():
            # Terminate listener after 2 messages
            yield msg_own
            yield raw_str
            gateway_handler._terminate_listener = True
            yield None

        gen = side_effect()
        mock_session.get_next.side_effect = lambda: next(gen)
        mock_session_class.return_value = mock_session
        gateway_handler.send_status_request = AsyncMock()

        await gateway_handler.listening_loop()

        # Both messages dispatched to event bus
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_message_event",
            {"gateway": "192.168.1.5", "what": "1", "where": "12"},
        )
        gateway_handler.hass.bus.async_fire.assert_any_call(
            "myhome_message_event",
            {"gateway": "192.168.1.5", "message": "NON_OWN_MESSAGE"},
        )
        mock_session.close.assert_called_once()
        assert gateway_handler.is_connected is False


@pytest.mark.asyncio
async def test_listening_loop_closes_event_session_when_cancelled(gateway_handler):
    """Unloading the entry cancels the listener mid-read: the event session must still close.

    Seen live on an MH200: after an options reload the old session's keepalive went on
    for minutes, because the close after the loop was skipped by the cancellation.
    """
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.close = AsyncMock()
        reading = asyncio.Event()

        async def block_forever():
            reading.set()
            await asyncio.Event().wait()

        mock_session.get_next = AsyncMock(side_effect=block_forever)
        mock_session_class.return_value = mock_session

        task = asyncio.create_task(gateway_handler.listening_loop())
        await reading.wait()
        task.cancel("Config entry unloading")
        with pytest.raises(asyncio.CancelledError):
            await task

        mock_session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_listening_loop_auth_failure_lockout_protection(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": False, "Message": "password_error"})
        mock_session_class.return_value = mock_session

        await gateway_handler.listening_loop()
        assert gateway_handler.is_connected is False


@pytest.mark.asyncio
async def test_sending_loop(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(return_value={"Success": True})
        mock_cmd_session.send = AsyncMock()
        mock_cmd_session.close = AsyncMock()
        mock_cmd_class.return_value = mock_cmd_session
        gateway_handler._event_session_ready.set()

        gateway_handler.sending_workers = [MagicMock()]

        mock_queue = MagicMock()
        mock_queue.get = AsyncMock(side_effect=[
            {"message": "msg1", "is_status_request": False},
            {"message": "msg2", "is_status_request": True},
        ])
        gateway_handler.send_buffer = mock_queue

        def mock_send(message, is_status_request):
            if message == "msg2":
                gateway_handler._terminate_sender = True

        mock_cmd_session.send.side_effect = mock_send

        await gateway_handler.sending_loop(0)

        assert mock_cmd_session.send.call_count == 2
        mock_cmd_session.close.assert_called_once()


@pytest.mark.asyncio
async def test_sending_loop_skips_withdrawn_frames(gateway_handler):
    """Frames withdrawn before dequeue OR while reopening _command_session.connect() are never written."""
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session._stream_reader = None
        mock_cmd_session._stream_writer = None
        mock_cmd_session.close = AsyncMock()
        mock_cmd_class.return_value = mock_cmd_session
        gateway_handler._event_session_ready.set()

        withdrawn_queued: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        withdrawn_queued.cancel()
        withdrawn_connecting: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        kept: asyncio.Future[float] = asyncio.get_running_loop().create_future()

        connect_calls = 0

        async def _connect_side_effect() -> dict[str, bool]:
            nonlocal connect_calls
            connect_calls += 1
            if connect_calls == 2:
                # Reopening after idle close: LOCK_WRITE_TIMEOUT fires during connect()
                # AFTER item 2 was already dequeued while not yet cancelled.
                withdrawn_connecting.cancel()
            mock_cmd_session._stream_reader = object()
            mock_cmd_session._stream_writer = object()
            return {"Success": True}

        mock_cmd_session.connect = AsyncMock(side_effect=_connect_side_effect)
        items = [
            {"message": "*6*10*4000##", "is_status_request": False, "written": withdrawn_queued},
            {"message": "*6*10*4001##", "is_status_request": False, "written": withdrawn_connecting},
            {"message": "*1*1*21##", "is_status_request": False, "written": kept},
        ]
        idx = 0

        async def _queue_get() -> dict[str, object]:
            nonlocal idx
            item = items[idx]
            idx += 1
            if idx == 2:
                # Session was closed on idle timeout before item 2 arrived
                mock_cmd_session._stream_reader = None
                mock_cmd_session._stream_writer = None
            return item

        mock_queue = MagicMock()
        mock_queue.get = AsyncMock(side_effect=_queue_get)
        gateway_handler.send_buffer = mock_queue

        def mock_send(message, is_status_request):
            gateway_handler._terminate_sender = True
            return True

        mock_cmd_session.send = AsyncMock(side_effect=mock_send)

        await gateway_handler.sending_loop(0)

        assert mock_cmd_session.connect.call_count == 2
        assert [c.kwargs["message"] for c in mock_cmd_session.send.call_args_list] == ["*1*1*21##"]
        assert mock_queue.task_done.call_count == 3
        assert kept.done() and not kept.cancelled()
        tx_frames = [
            f["raw"]
            for f in gateway_handler.bus_monitor.get_recent_frames()
            if f["direction"] == "tx"
        ]
        assert tx_frames == ["*1*1*21##"]


@pytest.mark.asyncio
async def test_sending_loop_auth_failure_lockout_protection(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(return_value={"Success": False, "Message": "negotiation_refused"})
        mock_cmd_class.return_value = mock_cmd_session
        gateway_handler._event_session_ready.set()

        await gateway_handler.sending_loop(0)
        mock_cmd_session.connect.assert_called_once()


@pytest.mark.asyncio
async def test_sending_loop_idle_timeout_closes_session(gateway_handler, monkeypatch):
    """Issue #378: an idle command session must be closed proactively so the
    next send() reconnects, instead of writing into a socket the gateway has
    already dropped on its own idle timeline."""
    import custom_components.myhome.gateway as gw_module

    monkeypatch.setattr(gw_module, "COMMAND_SESSION_IDLE_TIMEOUT", 0.01)

    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(return_value={"Success": True})
        mock_cmd_session.close = AsyncMock()
        mock_cmd_session._stream_reader = MagicMock()
        mock_cmd_session._stream_writer = MagicMock()
        mock_cmd_class.return_value = mock_cmd_session
        gateway_handler._event_session_ready.set()

        worker = asyncio.create_task(gateway_handler.sending_loop(0))

        # Let the queue.get() time out at least once while idle.
        await asyncio.sleep(0.05)
        mock_cmd_session.close.assert_called()

        await gateway_handler.send_buffer.put(None)
        await asyncio.wait_for(worker, timeout=1)


@pytest.mark.asyncio
async def test_issue_254_mh201_idle_disconnect_and_reconnection_e2e(gateway_handler, monkeypatch):
    """Verify Issue #254 / #378: idle disconnect releases socket and reconnects for subsequent commands."""
    from OWNd.message import OWNCommand

    import custom_components.myhome.gateway as gw_module

    monkeypatch.setattr(gw_module, "COMMAND_SESSION_IDLE_TIMEOUT", 0.02)

    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()

        async def mock_connect():
            mock_cmd_session._stream_reader = MagicMock()
            mock_cmd_session._stream_writer = MagicMock()
            return {"Success": True}

        async def mock_close():
            mock_cmd_session._stream_reader = None
            mock_cmd_session._stream_writer = None

        mock_cmd_session.connect = AsyncMock(side_effect=mock_connect)
        mock_cmd_session.close = AsyncMock(side_effect=mock_close)
        mock_cmd_session.send = AsyncMock(return_value=[])
        mock_cmd_class.return_value = mock_cmd_session

        gateway_handler._event_session_ready.set()
        worker = asyncio.create_task(gateway_handler.sending_loop(0))

        # Initial connect during sending_loop startup
        await asyncio.sleep(0.01)
        assert mock_cmd_session.connect.call_count == 1

        # 1. User sends cover command *2*1*14##
        cmd1 = OWNCommand.parse("*2*1*14##")
        await gateway_handler.send(cmd1)
        await asyncio.sleep(0.03)
        mock_cmd_session.send.assert_called_with(message=cmd1, is_status_request=False)

        # 2. Simulate idle period past timeout: socket is proactively closed
        await asyncio.sleep(0.05)
        assert mock_cmd_session.close.call_count >= 1
        assert not gw_module._session_is_open(mock_cmd_session)

        # 3. User sends another cover command after idle: worker reconnects and delivers it
        mock_cmd_session.send.reset_mock()
        cmd2 = OWNCommand.parse("*2*1*14##")
        await gateway_handler.send(cmd2)
        await asyncio.sleep(0.03)
        assert mock_cmd_session.connect.call_count >= 2
        mock_cmd_session.send.assert_called_with(message=cmd2, is_status_request=False)

        # Clean shutdown
        await gateway_handler.send_buffer.put(None)
        await asyncio.wait_for(worker, timeout=1)


def test_gateway_command_session_idle_timeout_property_and_profile_override(gateway_handler):
    """Test that command_session_idle_timeout defaults to COMMAND_SESSION_IDLE_TIMEOUT
    or adopts profile-specified value if present on the gateway profile."""
    import custom_components.myhome.gateway as gw_module

    # 1. Default without profile override returns COMMAND_SESSION_IDLE_TIMEOUT
    assert gateway_handler.command_session_idle_timeout == gw_module.COMMAND_SESSION_IDLE_TIMEOUT

    # 2. Profile with explicit command_session_idle_timeout overrides the default
    gateway_handler.gateway.profile = MagicMock()
    gateway_handler.gateway.profile.command_session_idle_timeout = 42.0
    assert gateway_handler.command_session_idle_timeout == 42.0

    # 3. Profile without attribute falls back to default
    gateway_handler.gateway.profile = MagicMock(spec=[])
    assert gateway_handler.command_session_idle_timeout == gw_module.COMMAND_SESSION_IDLE_TIMEOUT


@pytest.mark.asyncio
async def test_sending_loop_collected_responses_and_pacing(gateway_handler):
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(return_value={"Success": True})
        mock_cmd_session.close = AsyncMock()
        gateway_handler._event_session_ready.set()

        resp_msg = MagicMock(spec=OWNMessage)
        resp_raw = "*#1*0##"
        concurrent_raw = "*#1*1##"

        async def mock_send_with_concurrent_event(
            message, is_status_request
        ):
            gateway_handler.bus_monitor.record_frame(direction="rx", raw=concurrent_raw, parsed=None)
            return [resp_msg, concurrent_raw, resp_raw]

        mock_cmd_session.send = AsyncMock(side_effect=mock_send_with_concurrent_event)
        mock_cmd_class.return_value = mock_cmd_session

        # Configure gateway profile delay
        gateway_handler.gateway.profile = GatewayProfile(
            model_name=gateway_handler.gateway.profile.model_name,
            command_queue_delay=0.01,
        )

        # Queue contains 1 message, then None to terminate
        cmd = MagicMock(spec=OWNCommand)
        await gateway_handler.send_buffer.put({"message": cmd, "is_status_request": False})
        await gateway_handler.send_buffer.put(None)

        with patch("custom_components.myhome.gateway.async_dispatcher_send") as mock_dispatcher:
            await gateway_handler.sending_loop(0)

            mock_cmd_session.send.assert_called_once_with(
                message=cmd,
                is_status_request=False,
            )
            mock_dispatcher.assert_called_once_with(
                gateway_handler.hass,
                f"myhome_message_{gateway_handler.mac}",
                resp_msg,
            )
            assert len(gateway_handler.bus_monitor.get_recent_frames()) >= 2
            mock_cmd_session.close.assert_called_once()


@pytest.mark.asyncio
async def test_gateway_cen_event_and_auto_registration(gateway_handler: MyHOMEGatewayHandler):
    """Test receiving OWNCENEvent dispatches bus event and registers CEN scenario device."""
    mock_dr = MagicMock()
    mock_dr.async_get_device.return_value = None
    mock_dr.async_get_device_by_identifier.return_value = None
    gateway_handler.config_entry.entry_id = "test_entry_123"
    gateway_handler.device_registry_id = "gateway_device_123"

    cen_msg = MagicMock(spec=OWNCENEvent)
    cen_msg.object = "5"
    cen_msg.push_button = "1"
    cen_msg.is_pressed = True
    cen_msg.is_released_after_short_press = False
    cen_msg.is_held = False
    cen_msg.is_released_after_long_press = False
    cen_msg.human_readable_log = "Button 1 pressed on CEN 5"

    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock(side_effect=[cen_msg, cen_msg, asyncio.CancelledError()])
        mock_session_class.return_value = mock_session

        with patch("homeassistant.helpers.device_registry.async_get", return_value=mock_dr):
            with patch.object(gateway_handler.hass.bus, "async_fire") as mock_fire:
                try:
                    await gateway_handler.listening_loop()
                except asyncio.CancelledError:
                    pass

                # Check bus event fired with object, pushbutton, event, where, gateway_mac, entry_id
                mock_fire.assert_any_call(
                    "myhome_cen_event",
                    {
                        "object": 5,
                        "pushbutton": 1,
                        "event": CONF_SHORT_PRESS,
                        "where": "5",
                        "gateway_mac": gateway_handler.mac,
                        "entry_id": "test_entry_123",
                    },
                )

                # Check device registry auto-registration called once (deduplicated)
                mock_dr.async_get_or_create.assert_called_once()
                kwargs = mock_dr.async_get_or_create.call_args.kwargs
                # The scenario control is attached to its gateway device.
                via = {k: kwargs.pop(k) for k in ("via_device", "via_device_id") if k in kwargs}
                assert via == {"via_device_id": "gateway_device_123"}
                assert kwargs == {
                    "config_entry_id": "test_entry_123",
                    "identifiers": {(DOMAIN, f"{gateway_handler.mac}-15-5")},
                    "name": "CEN Unit 5",
                    "manufacturer": "BTicino",
                    "model": "CEN Scenario Control",
                }


@pytest.mark.asyncio
async def test_gateway_cenplus_event_and_auto_registration(gateway_handler: MyHOMEGatewayHandler):
    """Test receiving OWNCENPlusEvent dispatches bus event and registers CEN+ scenario device."""
    mock_dr = MagicMock()
    mock_dr.async_get_device.return_value = None
    mock_dr.async_get_device_by_identifier.return_value = None
    gateway_handler.config_entry.entry_id = "test_entry_456"
    gateway_handler.device_registry_id = "gateway_device_456"

    cenplus_msg = MagicMock(spec=OWNCENPlusEvent)
    cenplus_msg.object = "12"
    cenplus_msg.push_button = "3"
    cenplus_msg.is_short_pressed = False
    cenplus_msg.is_held = False
    cenplus_msg.is_still_held = False
    cenplus_msg.is_released = False
    cenplus_msg.is_slowly_turned_cw = False
    cenplus_msg.is_quickly_turned_cw = True
    cenplus_msg.is_slowly_turned_ccw = False
    cenplus_msg.is_quickly_turned_ccw = False
    cenplus_msg.human_readable_log = "Button 3 quickly rotated CW on CEN+ 12"

    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock(side_effect=[cenplus_msg, asyncio.CancelledError()])
        mock_session_class.return_value = mock_session

        with patch("homeassistant.helpers.device_registry.async_get", return_value=mock_dr):
            with patch.object(gateway_handler.hass.bus, "async_fire") as mock_fire:
                try:
                    await gateway_handler.listening_loop()
                except asyncio.CancelledError:
                    pass

                # Check bus event fired
                mock_fire.assert_called_once_with(
                    "myhome_cenplus_event",
                    {
                        "object": 12,
                        "pushbutton": 3,
                        "event": CONF_ROTARY_CW_FAST,
                        "where": "12",
                        "gateway_mac": gateway_handler.mac,
                        "entry_id": "test_entry_456",
                    },
                )

                # Check device registry auto-registration
                mock_dr.async_get_or_create.assert_called_once()
                kwargs = mock_dr.async_get_or_create.call_args.kwargs
                # The scenario control is attached to its gateway device.
                via = {k: kwargs.pop(k) for k in ("via_device", "via_device_id") if k in kwargs}
                assert via == {"via_device_id": "gateway_device_456"}
                assert kwargs == {
                    "config_entry_id": "test_entry_456",
                    "identifiers": {(DOMAIN, f"{gateway_handler.mac}-25-12")},
                    "name": "CEN+ Unit 12",
                    "manufacturer": "BTicino",
                    "model": "CEN+ Scenario Control",
                }


@pytest.mark.asyncio
async def test_gateway_scenarioplus_event_and_auto_registration(gateway_handler: MyHOMEGatewayHandler):
    """Test receiving OWNScenarioPlusEvent dispatches bus event and registers CEN+ scenario device."""
    mock_dr = MagicMock()
    mock_dr.async_get_device.return_value = None
    gateway_handler.config_entry.entry_id = "test_entry_789"
    gateway_handler.device_registry_id = "gateway_device_789"

    scenarioplus_msg = MagicMock(spec=OWNScenarioPlusEvent)
    scenarioplus_msg.object = "15"
    scenarioplus_msg.action = "on"
    scenarioplus_msg.human_readable_log = "Scenario plus 15: on."

    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock(side_effect=[scenarioplus_msg, asyncio.CancelledError()])
        mock_session_class.return_value = mock_session

        with patch("homeassistant.helpers.device_registry.async_get", return_value=mock_dr):
            with patch.object(gateway_handler.hass.bus, "async_fire") as mock_fire:
                try:
                    await gateway_handler.listening_loop()
                except asyncio.CancelledError:
                    pass

                # Check bus event fired
                mock_fire.assert_called_once_with(
                    "myhome_scenario_plus_event",
                    {
                        "object": 15,
                        "action": "on",
                        "where": "15",
                        "gateway_mac": gateway_handler.mac,
                        "entry_id": "test_entry_789",
                    },
                )

                # Check device registry auto-registration
                mock_dr.async_get_or_create.assert_called_once()
                kwargs = mock_dr.async_get_or_create.call_args.kwargs
                via = {k: kwargs.pop(k) for k in ("via_device", "via_device_id") if k in kwargs}
                assert via == {"via_device_id": "gateway_device_789"}
                assert kwargs == {
                    "config_entry_id": "test_entry_789",
                    "identifiers": {(DOMAIN, f"{gateway_handler.mac}-25-15")},
                    "name": "CEN+ Unit 15",
                    "manufacturer": "BTicino",
                    "model": "CEN+ Scenario Plus Control",
                }


@pytest.mark.asyncio
async def test_gateway_scene_event_dispatching(gateway_handler: MyHOMEGatewayHandler):
    """Test receiving OWNSceneEvent dispatches myhome_scene_event bus event."""
    gateway_handler.config_entry.entry_id = "test_entry_789"

    scene_msg = MagicMock(spec=OWNSceneEvent)
    scene_msg.scenario = "1"
    scene_msg.where = "1"
    scene_msg.state = 1
    scene_msg.is_on = True
    scene_msg.is_enabled = None
    scene_msg.human_readable_log = "Scene 1 is started."

    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_session_class:
        mock_session = MagicMock()
        mock_session.connect = AsyncMock(return_value={"Success": True})
        mock_session.get_next = AsyncMock(side_effect=[scene_msg, asyncio.CancelledError()])
        mock_session_class.return_value = mock_session

        with patch.object(gateway_handler.hass.bus, "async_fire") as mock_fire:
            try:
                await gateway_handler.listening_loop()
            except asyncio.CancelledError:
                pass

            mock_fire.assert_called_once_with(
                "myhome_scene_event",
                {
                    "scenario": 1,
                    "where": "1",
                    "state": 1,
                    "is_on": True,
                    "is_enabled": None,
                    "gateway_mac": gateway_handler.mac,
                    "entry_id": "test_entry_789",
                },
            )


@pytest.mark.asyncio
async def test_sending_loop_waits_for_event_session(gateway_handler):
    command_connect_started = asyncio.Event()

    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()

        async def connect():
            command_connect_started.set()
            return {"Success": True}

        mock_cmd_session.connect = connect
        mock_cmd_session.close = AsyncMock()
        mock_cmd_class.return_value = mock_cmd_session

        worker = asyncio.create_task(gateway_handler.sending_loop(0))
        await asyncio.sleep(0)

        assert not command_connect_started.is_set()

        gateway_handler._event_session_ready.set()
        await asyncio.wait_for(command_connect_started.wait(), timeout=1)
        await gateway_handler.send_buffer.put(None)
        await asyncio.wait_for(worker, timeout=1)

        mock_cmd_session.close.assert_called_once()


def test_event_connection_state_controls_command_readiness(gateway_handler):
    assert gateway_handler.is_connected is False
    assert gateway_handler._event_session_ready.is_set() is False

    gateway_handler._on_event_connection_state_change(True)

    assert gateway_handler.is_connected is True
    assert gateway_handler._event_session_ready.is_set() is True

    gateway_handler._on_event_connection_state_change(False)

    assert gateway_handler.is_connected is False
    assert gateway_handler._event_session_ready.is_set() is False


async def test_sending_loop_accounts_for_failed_task_and_closes_session(
    gateway_handler,
):
    """A failed send must not leak the queue item or command session."""
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(return_value={"Success": True})
        mock_cmd_session.send = AsyncMock(side_effect=RuntimeError("send failed"))
        mock_cmd_session.close = AsyncMock()
        mock_cmd_class.return_value = mock_cmd_session

        gateway_handler._event_session_ready.set()
        worker = asyncio.create_task(gateway_handler.sending_loop(0))
        await gateway_handler.send_buffer.put(
            {"message": "*1*1*1##", "is_status_request": False}
        )
        await asyncio.wait_for(gateway_handler.send_buffer.join(), timeout=1)
        await gateway_handler.send_buffer.put(None)
        await asyncio.wait_for(worker, timeout=1)

        mock_cmd_session.close.assert_called_once()


async def test_sending_loop_survives_initial_connect_error(gateway_handler):
    """A command session that fails to connect must not kill the worker."""
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(side_effect=RuntimeError("connect failed"))
        mock_cmd_session.send = AsyncMock(return_value=[])
        mock_cmd_session.close = AsyncMock()
        mock_cmd_class.return_value = mock_cmd_session

        gateway_handler._event_session_ready.set()
        worker = asyncio.create_task(gateway_handler.sending_loop(0))
        await gateway_handler.send_buffer.put(
            {"message": "*1*1*1##", "is_status_request": False}
        )
        await asyncio.wait_for(gateway_handler.send_buffer.join(), timeout=1)
        await gateway_handler.send_buffer.put(None)
        await asyncio.wait_for(worker, timeout=1)

        # The queued command is still handed over; the session reconnects on send.
        mock_cmd_session.send.assert_awaited_once()
        mock_cmd_session.close.assert_called_once()


async def test_sending_loop_propagates_cancellation_while_connecting(gateway_handler):
    """Cancelling the worker during connect is not swallowed as a connection error."""
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(side_effect=asyncio.CancelledError)
        mock_cmd_session.close = AsyncMock()
        mock_cmd_class.return_value = mock_cmd_session

        gateway_handler._event_session_ready.set()
        worker = asyncio.create_task(gateway_handler.sending_loop(0))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, timeout=1)

        mock_cmd_session.close.assert_called_once()


async def test_sending_loop_propagates_cancellation_while_sending(gateway_handler):
    """Cancelling the worker mid-send re-raises instead of logging a send failure."""
    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd_session = MagicMock()
        mock_cmd_session.connect = AsyncMock(return_value={"Success": True})
        mock_cmd_session.send = AsyncMock(side_effect=asyncio.CancelledError)
        mock_cmd_session.close = AsyncMock()
        mock_cmd_class.return_value = mock_cmd_session

        gateway_handler._event_session_ready.set()
        worker = asyncio.create_task(gateway_handler.sending_loop(0))
        await gateway_handler.send_buffer.put(
            {"message": "*1*1*1##", "is_status_request": False}
        )
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, timeout=1)

        # The interrupted item is still accounted for and the socket is released.
        assert gateway_handler.send_buffer.empty()
        mock_cmd_session.close.assert_called_once()


async def test_event_eof_is_not_a_warning_or_bus_event(gateway_handler):
    """A routine EOF is reported by reconnect handling, not as a bad frame."""
    gateway_handler.generate_events = True
    with patch("custom_components.myhome.gateway.LOGGER") as logger:
        await gateway_handler._process_message(None)

    logger.warning.assert_not_called()
    logger.debug.assert_called_once()
    gateway_handler.hass.bus.async_fire.assert_not_called()


async def test_gateway_properties_and_cen_branches(gateway_handler):
    """Test gateway manufacturer/firmware tuple/list handling and CEN device edge cases."""
    gateway_handler.gateway = MagicMock()
    # Manufacturer as tuple/list
    gateway_handler.gateway.manufacturer = ["BTicino", "Legrand"]
    assert gateway_handler.manufacturer == "BTicino"

    # Firmware as tuple/list
    gateway_handler.gateway.firmware = "1.0.5"
    assert gateway_handler.firmware == "1.0.5"

    # CEN device when config_entry has no entry_id
    gateway_handler.config_entry = MagicMock(spec=[])
    gateway_handler._cen_devices.clear()
    gateway_handler._ensure_cen_device(25, 1)
    assert (25, 1) not in gateway_handler._cen_devices

    gateway_handler.config_entry = MagicMock()
    gateway_handler.config_entry.entry_id = "valid_entry_id"

    # Registration is deferred while the gateway device does not exist yet, so
    # the scenario control is not remembered and is retried on the next frame.
    gateway_handler.device_registry_id = None
    gateway_handler._ensure_cen_device(25, 2)
    assert (25, 2) not in gateway_handler._cen_devices

    gateway_handler.device_registry_id = "gateway_device_id"

    # CEN device with invalid non-integer object_id (triggers ValueError branch)
    with patch("homeassistant.helpers.device_registry.async_get") as mock_registry:
        gateway_handler._ensure_cen_device(25, "not_an_int")
        mock_registry.return_value.async_get_or_create.assert_called_once()
    assert (25, "not_an_int") in gateway_handler._cen_devices

    # CEN device when device_registry throws exception (triggers debug log branch)
    with patch("homeassistant.helpers.device_registry.async_get", side_effect=RuntimeError("dr_error")):
        gateway_handler._ensure_cen_device(25, 99)
    assert (25, 99) not in gateway_handler._cen_devices


async def test_gateway_listening_loop_unhandled_event_status(gateway_handler):
    """Test listening_loop when event session returns an unexpected failure dict or None."""
    with patch("custom_components.myhome.gateway.OWNEventSession") as mock_event_class:
        mock_event_session = MagicMock()
        mock_event_session.connect = AsyncMock(return_value=None)
        mock_event_session.is_connected = False
        mock_event_session.get_next = AsyncMock(return_value=None)
        mock_event_session.close = AsyncMock()
        mock_event_class.return_value = mock_event_session

        async def stop_listener(*args, **kwargs):
            gateway_handler._terminate_listener = True

        mock_event_session.get_next = AsyncMock(side_effect=stop_listener)
        with patch.object(gateway_handler, "send_status_request") as mock_status:
            await gateway_handler.listening_loop()
            assert gateway_handler.is_connected is False
            # The discovery sweep is queued by async_setup_entry, not the listener.
            mock_status.assert_not_called()


async def test_gateway_sending_loop_timeout_and_terminate_branches(gateway_handler, monkeypatch):
    """Test sending_loop timeout while waiting for event session and terminate while waiting."""
    import custom_components.myhome.gateway as gw_module
    monkeypatch.setattr(gw_module, "EVENT_READY_TIMEOUT", 0.01)

    gateway_handler._event_session_ready.clear()
    gateway_handler._terminate_sender = False

    # 1. Trigger timeout in wait loop once, then set event ready
    async def wake_up_event():
        await asyncio.sleep(0.02)
        gateway_handler._event_session_ready.set()

    wake_task = asyncio.create_task(wake_up_event())

    with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_cmd_class:
        mock_cmd = MagicMock()
        mock_cmd.connect = AsyncMock(return_value={"Success": True})
        mock_cmd.close = AsyncMock()
        mock_cmd.is_connected = True
        mock_cmd_class.return_value = mock_cmd

        worker = asyncio.create_task(gateway_handler.sending_loop(0))
        await asyncio.sleep(0.05)

        # Stop worker
        await gateway_handler.send_buffer.put(None)
        await asyncio.wait_for(worker, timeout=1)
        await wake_task

    # 2. Terminate sender while event session not ready
    gateway_handler._event_session_ready.clear()

    async def terminate_during_wait():
        await asyncio.sleep(0.02)
        gateway_handler._terminate_sender = True
        gateway_handler._event_session_ready.set()

    term_task = asyncio.create_task(terminate_during_wait())
    await gateway_handler.sending_loop(1)
    await term_task


def test_handle_gateway_diagnostics_dimension_15_and_16(gateway_handler, mock_config_entry):
    """WHO=13 diagnostics: an announced model (UDN present -> SSDP) is never relabelled; firmware is tracked."""
    from OWNd.message import OWNEvent

    gateway_handler.device_registry_id = "dev_123"
    gateway_handler.config_entry.entry_id = "entry_diag"
    mock_dev_reg = MagicMock()
    registry_device = MagicMock()
    registry_device.model = gateway_handler.gateway.model_name
    mock_dev_reg.async_get.return_value = registry_device

    def _track_model(_dev_id, **kwargs):
        if "model" in kwargs:
            registry_device.model = kwargs["model"]

    mock_dev_reg.async_update_device.side_effect = _track_model

    with patch("homeassistant.helpers.device_registry.async_get", return_value=mock_dev_reg), \
         patch("custom_components.myhome.gateway.async_create_identity_issue") as create_issue, \
         patch("custom_components.myhome.gateway.async_create_identity_corrected_issue"), \
         patch("custom_components.myhome.gateway.async_delete_identity_issue"), \
         patch("custom_components.myhome.gateway.async_create_unknown_model_issue") as create_unknown, \
         patch("custom_components.myhome.gateway.async_delete_unknown_model_issue") as delete_unknown:
        # 1. Dimension 15: type 2 = MHServer (2006 table) contradicts the announced "MYHOME"
        #    model -> flagged as a conflict, model untouched, entry not rewritten.
        msg_dim15 = OWNEvent.parse("*#13**15*2##")
        gateway_handler._handle_gateway_diagnostics(msg_dim15)
        assert gateway_handler.model == "MYHOME"
        assert gateway_handler._who13["model"] == "MHServer"
        assert gateway_handler._identity_conflict is not None
        create_issue.assert_called_once()
        delete_unknown.assert_called_with(gateway_handler.hass, "entry_diag")
        gateway_handler.hass.config_entries.async_update_entry.assert_not_called()
        assert not mock_dev_reg.async_update_device.called

        # 2. Dimension 16: Firmware version 2.60.46
        msg_dim16 = OWNEvent.parse("*#13**16*2*60*46##")
        gateway_handler._handle_gateway_diagnostics(msg_dim16)
        assert gateway_handler.firmware == "2.60.46"
        assert mock_dev_reg.async_update_device.call_args[1]["sw_version"] == "2.60.46"

        # 3. Same type again: no duplicate issue
        gateway_handler._handle_gateway_diagnostics(msg_dim15)
        create_issue.assert_called_once()

        # 4. Unknown type (999): recorded, repair issue created
        mock_dev_reg.reset_mock()
        gateway_handler._handle_gateway_diagnostics(OWNEvent.parse("*#13**15*999##"))
        assert gateway_handler._who13["code"] == "999"
        assert gateway_handler.model == "MYHOME"
        create_unknown.assert_called_once_with(gateway_handler.hass, "entry_diag", "999")

        # 5. Same firmware again (no duplicate update)
        mock_dev_reg.reset_mock()
        gateway_handler._handle_gateway_diagnostics(msg_dim16)
        assert not mock_dev_reg.async_update_device.called

        # 6. Registry mislabelled by an earlier release: corrected to the configured model
        registry_device.model = "MH200N"
        gateway_handler._handle_gateway_diagnostics(msg_dim15)
        mock_dev_reg.async_update_device.assert_called_once_with("dev_123", model="MYHOME")


def test_device_type_4_is_mh200_not_mh200n(gateway_handler):
    """WHO=13 device type 4 is the original MH200 (as OWNd decodes it), not the MH200N."""
    from OWNd.message import OWNEvent

    from custom_components.myhome.const import GATEWAY_DEVICE_TYPE_MAP

    assert GATEWAY_DEVICE_TYPE_MAP["4"] == "MH200"
    # every official code agrees with OWNd's own decoder (200 is field evidence only:
    # OWNd still decodes it as F454, see WHO13_OBSERVED_DEVICE_TYPES)
    from custom_components.myhome.const import WHO13_OFFICIAL_DEVICE_TYPES

    for code, model in WHO13_OFFICIAL_DEVICE_TYPES.items():
        decoded = OWNEvent.parse(f"*#13**15*{code}##")
        ownd_name = getattr(decoded, "device_type", getattr(decoded, "_device_type", None))
        assert ownd_name == model, (code, ownd_name, model)

    gateway_handler.gateway.model_name = "MH200"
    gateway_handler.device_registry_id = "dev_1"
    mock_dev_reg = MagicMock()
    mock_dev_reg.async_get.return_value = MagicMock(model="MH200")
    with patch("homeassistant.helpers.device_registry.async_get", return_value=mock_dev_reg):
        gateway_handler._handle_gateway_diagnostics(OWNEvent.parse("*#13**15*4##"))
    assert gateway_handler.gateway.model_name == "MH200"
    assert not mock_dev_reg.async_update_device.called


def test_handle_gateway_diagnostics_dimension_0(gateway_handler, mock_config_entry):
    """Test WHO=13 dimension 0 and dimension 22 (timezone) issues."""
    from OWNd.message import OWNEvent

    gateway_handler.config_entry.entry_id = "entry_diag"

    with patch("custom_components.myhome.gateway.async_create_unconfigured_timezone_issue") as create_issue, \
         patch("custom_components.myhome.gateway.async_delete_unconfigured_timezone_issue") as delete_issue:

        # 1. Dim 0: 999 sentinel triggers issue
        msg = OWNEvent.parse("*#13**0*23*52*03*999##")
        gateway_handler._handle_gateway_diagnostics(msg)
        create_issue.assert_called_once_with(gateway_handler.hass, "entry_diag", gateway_handler.config_entry.title)
        delete_issue.assert_not_called()

        create_issue.reset_mock()

        # 2. Valid timezone (+1) resolves issue
        msg_valid = OWNEvent.parse("*#13**0*23*52*03*001##")
        gateway_handler._handle_gateway_diagnostics(msg_valid)
        create_issue.assert_not_called()
        delete_issue.assert_called_once_with(gateway_handler.hass, "entry_diag")

        delete_issue.reset_mock()

        # 3. Dim 22: 999 sentinel triggers issue
        msg_dim22_999 = OWNEvent.parse("*#13**22*23*52*03*999*4*17*09*2026##")
        gateway_handler._handle_gateway_diagnostics(msg_dim22_999)
        create_issue.assert_called_once_with(gateway_handler.hass, "entry_diag", gateway_handler.config_entry.title)
        delete_issue.assert_not_called()

        create_issue.reset_mock()

        # 4. Dim 22: Valid timezone (+1) resolves issue
        msg_dim22_valid = OWNEvent.parse("*#13**22*23*52*03*001*4*17*09*2026##")
        gateway_handler._handle_gateway_diagnostics(msg_dim22_valid)
        create_issue.assert_not_called()
        delete_issue.assert_called_once_with(gateway_handler.hass, "entry_diag")

        delete_issue.reset_mock()

        # 5. Short dimension (no timezone field) does nothing
        msg_short = OWNEvent.parse("*#13**0*23*52*03##")
        gateway_handler._handle_gateway_diagnostics(msg_short)
        create_issue.assert_not_called()
        delete_issue.assert_not_called()

        # 6. Empty timezone field does not trigger create
        msg_empty = OWNEvent.parse("*#13**0*23*52*03*##")
        gateway_handler._handle_gateway_diagnostics(msg_empty)
        create_issue.assert_not_called()
        delete_issue.assert_not_called()

        # 7. F461 model is exempted from unconfigured timezone repair (Issue #709)
        gateway_handler.gateway.model_name = "F461"
        gateway_handler._handle_gateway_diagnostics(msg)
        create_issue.assert_not_called()
        delete_issue.assert_called_once_with(gateway_handler.hass, "entry_diag")

        delete_issue.reset_mock()

        # 8. F461 dimension 22 is also exempted
        gateway_handler._handle_gateway_diagnostics(msg_dim22_999)
        create_issue.assert_not_called()
        delete_issue.assert_called_once_with(gateway_handler.hass, "entry_diag")

        delete_issue.reset_mock()

        # 9. Resolved WHO=1013 object model code 134 also exempts even if model_name was Generic
        gateway_handler.gateway.model_name = "Generic"
        gateway_handler._who1013["code"] = "134"
        gateway_handler._handle_gateway_diagnostics(msg)
        create_issue.assert_not_called()
        delete_issue.assert_called_once_with(gateway_handler.hass, "entry_diag")


def test_resolve_identity_clears_timezone_issue_for_f461(gateway_handler):
    """Verify that resolving identity to F461 clears any existing unconfigured timezone issue (Issue #709)."""
    from OWNd.message import OWNEvent

    gateway_handler.config_entry.entry_id = "entry_diag"
    gateway_handler.config_entry.data[CONF_NAME] = "Generic"
    gateway_handler.gateway.model_name = "Generic"
    with patch("custom_components.myhome.gateway.async_delete_unconfigured_timezone_issue") as delete_issue:
        msg = OWNEvent.parse("*#1013**1*134*15*5*0##")
        gateway_handler._handle_gateway_identity_diagnostics(msg)
        delete_issue.assert_called_once_with(gateway_handler.hass, "entry_diag")


def test_compat_gateway_timezone():
    """Verify native OWNd handles F454 '999' unconfigured timezone frames directly."""
    import datetime

    # 1. Unconfigured F454 timezone sentinel '999'
    cmd_999 = OWNCommand.parse("*#13**#0*23*06*59*999##")
    assert cmd_999 is not None
    assert cmd_999._timezone == ""
    assert cmd_999._time == datetime.time(23, 6, 59)
    assert "23:06:59" in cmd_999.human_readable_log

    # 2. Standard timezone offset (001 -> +01:00)
    cmd_valid = OWNCommand.parse("*#13**#0*23*06*59*001##")
    assert cmd_valid is not None
    assert cmd_valid._timezone == "+01:00"
    assert cmd_valid._time == datetime.time(
        23, 6, 59, tzinfo=datetime.timezone(datetime.timedelta(hours=1))
    )

    # 3. Short values list without timezone element
    cmd_short = OWNCommand.parse("*#13**#0*23*06*59##")
    assert cmd_short is not None
    assert cmd_short._timezone == ""
    assert cmd_short._time == datetime.time(23, 6, 59)


@pytest.mark.asyncio
async def test_initial_discovery_waits_for_bus_quiet_between_requests(gateway_handler, monkeypatch):
    """The next general request waits until the replies to the previous one stopped (#578).

    The gateway ACKs ``*#1*0##`` at once while the WHO 1 replies keep coming for seconds;
    sending ``*#2*0##`` inside that window truncates them.
    """
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_PERIOD", 0.2)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 5.0)
    sent_at: dict[str, float] = {}
    last_frame_at = 0.0

    async def worker():
        while True:
            item = await gateway_handler.send_buffer.get()
            sent_at[str(item["message"])] = time.monotonic()
            item["written"].set_result(time.monotonic())
            if str(item["message"]) == "*#1*0##":
                # Replies keep arriving for ~0.5 s after the write.
                async def replies():
                    nonlocal last_frame_at
                    for _ in range(5):
                        await asyncio.sleep(0.1)
                        last_frame_at = time.monotonic()
                        gateway_handler.note_event_frame()

                asyncio.get_running_loop().create_task(replies())

    task = asyncio.get_running_loop().create_task(worker())
    try:
        assert gateway_handler.initial_discovery_pending
        await gateway_handler.initial_discovery()
    finally:
        task.cancel()
    assert sent_at["*#2*0##"] - last_frame_at >= 0.19
    assert not gateway_handler.initial_discovery_pending


@pytest.mark.asyncio
async def test_initial_discovery_bus_quiet_is_capped(gateway_handler, monkeypatch):
    """A bus that never goes quiet cannot stall the sweep beyond the cap (#578)."""
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_PERIOD", 10.0)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 0.05)
    start = time.monotonic()
    await gateway_handler._wait_for_bus_quiet(start)
    assert time.monotonic() - start < 1.0


@pytest.mark.asyncio
async def test_wait_for_initial_discovery(gateway_handler):
    """Test wait_for_initial_discovery immediate return and timeout handling (#578)."""
    # 1. When already done: immediate return (covers line 1060)
    gateway_handler._initial_discovery_done.set()
    await gateway_handler.wait_for_initial_discovery()

    # 2. When not done and times out (covers lines 1064-1065)
    gateway_handler._initial_discovery_done.clear()
    await gateway_handler.wait_for_initial_discovery(timeout=0.01)


@pytest.mark.asyncio
async def test_wait_for_initial_discovery_default_timeout_covers_the_sweep(gateway_handler, monkeypatch):
    """The default timeout is the longest the sweep can run, not a fixed 90 s (#578)."""
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.02)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 0.03)
    start = time.monotonic()
    await gateway_handler.wait_for_initial_discovery()
    elapsed = time.monotonic() - start
    # 4 requests x (0.02 + 0.03) s
    assert 0.19 <= elapsed < 1.0


def _paced_worker(gateway_handler, behaviour):
    """A send worker that hands each frame to ``behaviour(raw, written)`` and records send times."""
    sent_at: dict[str, float] = {}

    async def worker():
        while True:
            item = await gateway_handler.send_buffer.get()
            raw = str(item["message"])
            sent_at[raw] = time.monotonic()
            await behaviour(raw, item["written"])

    return sent_at, asyncio.get_running_loop().create_task(worker())


async def _replies(gateway_handler, count: int, gap: float) -> float:
    """Feed ``count`` event-session frames ``gap`` apart; return when the last one landed."""
    last = 0.0
    for _ in range(count):
        await asyncio.sleep(gap)
        last = time.monotonic()
        gateway_handler.note_event_frame()
    return last


@pytest.mark.asyncio
async def test_send_paced_waits_for_quiet_after_a_late_write(gateway_handler, monkeypatch):
    """A write that outlasts the quiet cap still gets its quiet gap (#578).

    On a one-session gateway the worker sits in ``send()`` until OWNd returns. The old
    sweep gave up on the write after the cap and queued the next request, which then
    went out straight after the late write, inside the reply tail.
    """
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 5.0)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 0.5)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_PERIOD", 0.1)
    tail: list[asyncio.Task[float]] = []

    async def behaviour(raw, written):
        write_start = time.monotonic()
        if raw == "*#1*0##":
            # Replies run for 0.9 s; the write itself only returns after 0.7 s, past the cap.
            tail.append(asyncio.get_running_loop().create_task(_replies(gateway_handler, 18, 0.05)))
            await asyncio.sleep(0.7)
        written.set_result(write_start)

    sent_at, task = _paced_worker(gateway_handler, behaviour)
    try:
        await gateway_handler.send_paced(["*#1*0##", "*#2*0##"])
        last_frame = await tail[0]
    finally:
        task.cancel()
    assert sent_at["*#2*0##"] - last_frame >= 0.09


@pytest.mark.asyncio
async def test_send_paced_waits_for_quiet_after_a_failed_write(gateway_handler, monkeypatch):
    """A NACKed or timed-out request may still be answered; the next one waits for quiet (#578)."""
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 5.0)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 2.0)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_PERIOD", 0.1)
    tail: list[asyncio.Task[float]] = []

    async def behaviour(raw, written):
        if raw == "*#1*0##":
            tail.append(asyncio.get_running_loop().create_task(_replies(gateway_handler, 4, 0.05)))
            written.cancel()
        else:
            written.set_result(time.monotonic())

    sent_at, task = _paced_worker(gateway_handler, behaviour)
    try:
        await gateway_handler.send_paced(["*#1*0##", "*#2*0##"])
        last_frame = await tail[0]
    finally:
        task.cancel()
    assert sent_at["*#2*0##"] - last_frame >= 0.09


@pytest.mark.asyncio
async def test_send_paced_gives_up_on_a_write_that_never_happens(gateway_handler, monkeypatch, caplog):
    """No worker drains the queue: the sweep moves on after the write timeout (#578)."""
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.05)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 0.05)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_PERIOD", 0.01)

    await gateway_handler.send_paced(["*#1*0##", "*#2*0##"], status_request=False)

    queued = []
    while not gateway_handler.send_buffer.empty():
        item = gateway_handler.send_buffer.get_nowait()
        assert item["is_status_request"] is False
        queued.append(str(item["message"]))
    assert queued == ["*#1*0##", "*#2*0##"]
    assert "`*#1*0##` not written after" in caplog.text


@pytest.mark.asyncio
async def test_send_paced_skips_a_frame_that_does_not_parse(gateway_handler, monkeypatch):
    """A frame OWNd cannot parse is dropped; the rest of the sweep still goes out (#578)."""
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.05)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 0.05)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_PERIOD", 0.01)

    await gateway_handler.send_paced(["not a frame", "*#2*0##"])

    queued = [str(gateway_handler.send_buffer.get_nowait()["message"]) for _ in range(gateway_handler.send_buffer.qsize())]
    assert queued == ["*#2*0##"]


def test_gateway_ignored_addresses(mock_config_entry):
    """Test handler.ignored_addresses property instantiates IgnoredAddresses."""
    from custom_components.myhome.const import CONF_IGNORED_ADDRESSES

    mock_config_entry.options = {CONF_IGNORED_ADDRESSES: ["1/74"]}
    handler = MyHOMEGatewayHandler(MagicMock(), mock_config_entry)
    ignored = handler.ignored_addresses
    assert (1, "74") in ignored
    assert (1, "75") not in ignored


@pytest.mark.asyncio
async def test_replay_f461_who14_live_2026_10_18_gateway_identity(gateway_handler):
    """Replay live F461 WHO=13 Dims 15/16/23/24 from f461_who14_live_2026-10-18 and WHO=1013 Dim 1 (#732, #744)."""
    import json
    from pathlib import Path

    trace_path = (
        Path(__file__).parent
        / "fixtures"
        / "traces"
        / "f461_who14_live_2026-10-18"
        / "myhome_trace_F461_who14_live_2026-10-18.json"
    )
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    who13_frames = [
        f["raw"]
        for f in trace["frames"]
        if f.get("run") == "run1_gateway_and_sweeps" and f["raw"].startswith("*#13**")
    ]
    assert who13_frames == [
        "*#13**15*200##",
        "*#13**16*2*0*11##",
        "*#13**23*5*10*35##",
        "*#13**24*2*26*4##",
    ]

    gateway_handler.config_entry.data[CONF_NAME] = "Generic"
    gateway_handler.config_entry.data[CONF_UDN] = ""
    gateway_handler.gateway.model_name = "Generic"
    for raw in [*who13_frames, "*#1013**1*134*15*5*0##"]:
        msg = OWNMessage.parse(raw)
        assert msg is not None
        await gateway_handler._process_message(msg)

    ident = gateway_handler.identification()
    assert ident["model"] == "F461"
    assert ident["who13_code"] == "200"
    assert ident["who13_firmware"] == "2.0.11"
    assert ident["who13_kernel"] == "5.10.35"
    assert ident["who13_distribution"] == "2.26.4"
    assert ident["who1013_code"] == "134"
    assert ident["who1013_model"] == "F461"












async def test_calibration_jobs_recheck_guard_after_worker_lock(gateway_handler):
    """A cancelled queued movement never reaches the wire, even after a lock wait."""
    gateway_handler._event_session_ready.set()
    command_lock = asyncio.Lock()
    await command_lock.acquire()
    allowed = [True]
    movement = MagicMock(spec=OWNCommand)
    stop = MagicMock(spec=OWNCommand)
    movement_written = gateway_handler.async_queue_calibration(movement, lambda: allowed[0], command_lock)
    stop_written = gateway_handler.async_queue_calibration(stop, lambda: True, command_lock)
    gateway_handler.send_buffer.put_nowait(None)
    with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
        session = factory.return_value
        session.connect = AsyncMock(return_value={"Success": True})
        session.close = AsyncMock()
        session.send = AsyncMock(return_value=[])
        worker = asyncio.create_task(gateway_handler.sending_loop(0))
        await asyncio.sleep(0)
        allowed[0] = False
        command_lock.release()
        await worker
    assert movement_written.cancelled()
    assert isinstance(stop_written.result(), float)
    session.send.assert_awaited_once_with(message=stop, is_status_request=False)
    assert gateway_handler.send_buffer.empty()


async def test_panel_job_cancelled_during_reconnect_never_reaches_bus(gateway_handler):
    """A lease can expire while the updated v2 worker awaits a new socket."""
    gateway_handler._event_session_ready.set()
    allowed = [True]
    gateway_handler.async_queue_calibration(MagicMock(spec=OWNCommand), lambda: allowed[0], asyncio.Lock())
    gateway_handler.send_buffer.put_nowait(None)
    attempts = []

    async def connect():
        attempts.append(True)
        if len(attempts) == 2:
            allowed[0] = False
        return {"Success": True}

    with patch("custom_components.myhome.gateway.OWNCommandSession") as factory, \
         patch("custom_components.myhome.gateway._session_is_open", side_effect=lambda _: len(attempts) >= 2):
        session = factory.return_value
        session.connect = AsyncMock(side_effect=connect)
        session.close = AsyncMock()
        session.send = AsyncMock()
        await gateway_handler.sending_loop(0)
        session.send.assert_not_awaited()
    assert len(attempts) == 2
    assert gateway_handler.send_buffer.empty()


async def test_delivery_cancelled_while_waiting_for_panel_command_lock(gateway_handler):
    """A withdrawn frame must not be sent after a calibration lock is released."""
    gateway_handler._event_session_ready.set()
    entered, release = asyncio.Event(), asyncio.Event()

    class HeldLock:
        async def __aenter__(self):
            entered.set()
            await release.wait()

        async def __aexit__(self, *exc):
            pass

    written = gateway_handler.async_queue_calibration(
        MagicMock(spec=OWNCommand), lambda: True, HeldLock())
    gateway_handler.send_buffer.put_nowait(None)
    with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
        session = factory.return_value
        session.connect = AsyncMock(return_value={"Success": True})
        session.close = AsyncMock()
        session.send = AsyncMock()
        worker = asyncio.create_task(gateway_handler.sending_loop(0))
        await asyncio.wait_for(entered.wait(), 2)
        written.cancel()
        release.set()
        await asyncio.wait_for(worker, 2)
    session.send.assert_not_awaited()
    assert written.cancelled()
    assert gateway_handler.send_buffer.empty()
