"""Comprehensive unit tests covering Phase 1 architecture and hardening:
- GatewayProfile classes, capability introspection, and profile resolver
- Mock gateway harness integration, NACK handling, response latency, and disconnect simulation
- Queue mechanics, max_queue_size enforcement, pacing delay, multi-worker processing, and clean shutdown
- Connection hardening, error recovery, and EOF handling
- Config flow reauth (success & failure modes), options flow validation (media_player, mass rejection, IP check)
- Entity registry migration safety, collision avoidance, and entity_id canonicalization
"""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from OWNd.connection import (
    OWNCommandSession,
    OWNEventSession,
    OWNGateway,
    OWNSession,
)
from OWNd.message import OWNCommand
from OWNd.profiles import (
    WHO_AUTOMATION,
    WHO_CEN_PLUS,
    WHO_ENERGY,
    WHO_LIGHTING,
    WHO_SOUND,
    F454Profile,
    F455Profile,
    GenericGatewayProfile,
    MH200NProfile,
    MH202Profile,
    MyHomeServer1Profile,
    get_gateway_profile,
)

try:
    from OWNd.profiles import (
        F452Profile,
        F452VProfile,
        F453AVProfile,
        F453Profile,
    )

    _OWND_HAS_DEDICATED_LEGACY_PROFILES = True
except ImportError:
    F452Profile = None
    F452VProfile = None
    F453AVProfile = None
    F453Profile = None
    _OWND_HAS_DEDICATED_LEGACY_PROFILES = False
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.config_flow import MyhomeFlowHandler, MyhomeOptionsFlowHandler
from custom_components.myhome.const import (
    CONF_ADDRESS,
    CONF_DECODER_ENTITY,
    CONF_DECODER_PRE_GAIN,
    CONF_DECODER_SOURCE,
    CONF_DEVICE_TYPE,
    CONF_ENTITY,
    CONF_FILE_PATH,
    CONF_FIRMWARE,
    CONF_GENERATE_EVENTS,
    CONF_MANUFACTURER,
    CONF_MANUFACTURER_URL,
    CONF_OWN_PASSWORD,
    CONF_SSDP_LOCATION,
    CONF_SSDP_ST,
    CONF_TRANSITION_MODE,
    CONF_UDN,
    CONF_WORKER_COUNT,
    DOMAIN,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from tests.mock_gateway_harness import MockGatewayHarness

# OWNd releases up to and including 2.0.0b8 alias "MH200" to the MH200N profile,
# which advertises no WHO 16, so startup discovery never asks an MH200 for its
# amplifiers although a live MH200 answers *#16*0*5## with every one of them.
# OWNd#53 gives the MH200 its own profile.  The suite stays green against released
# OWNd and against the OWNd#53 checkout, and strict=True retires the marker once a
# release ships the fix.
_OWND_MH200_IS_MH200N = isinstance(get_gateway_profile("MH200"), MH200NProfile)
_OWND_MH200N_HAS_SOUND = MH200NProfile().supports_who(WHO_SOUND)
# OWNd releases up to and including 2.0.0b8 gave F455 audio support by default;
# OWNd#74 aligns F455 with single-bus hardware constraints (MyHOME#466).
_OWND_F455_HAS_SOUND = F455Profile().supports_who(WHO_SOUND)

# ── 1. GatewayProfile Tests ──────────────────────────────────────────────────

class TestGatewayProfiles:
    """Test GatewayProfile classes, capability introspection, and resolution logic."""

    def test_f454_profile(self):
        profile = F454Profile()
        assert profile.model_name == "F454"
        assert profile.max_workers == 4
        assert profile.max_command_workers == 4
        assert profile.default_workers == 1
        assert profile.supports_hmac is True
        assert profile.supports_native_transitions is True
        assert profile.supports_extended_frames is True
        assert profile.command_queue_delay == 0.05
        assert profile.max_queue_size == 250
        assert profile.display_name == "F454 Gateway"
        assert profile.supports_who(WHO_LIGHTING) is True
        assert profile.supports_who(WHO_SOUND) is True
        assert profile.supports_who(999) is False
        assert profile.can_support_workers(1) is True
        assert profile.can_support_workers(4) is True
        assert profile.can_support_workers(5) is False
        assert profile.can_support_workers(0) is False

    def test_f455_profile(self):
        profile = F455Profile()
        assert profile.model_name == "F455"
        assert profile.max_workers == 4
        assert profile.max_command_workers == 4
        assert profile.supports_audio is _OWND_F455_HAS_SOUND
        assert profile.supports_extended_frames is True
        assert profile.command_queue_delay == 0.05
        assert profile.supports_who(WHO_SOUND) is _OWND_F455_HAS_SOUND

    def test_mh200n_profile(self):
        profile = MH200NProfile()
        assert profile.model_name == "MH200N"
        assert profile.max_workers == 1
        assert profile.max_command_workers == 1
        assert profile.supports_hmac is False
        assert profile.supports_native_transitions is False
        assert profile.supports_extended_frames is False
        assert profile.max_queue_size == 100
        assert profile.command_queue_delay == 0.15
        assert profile.supports_audio is _OWND_MH200N_HAS_SOUND
        # OWNd 184: the MH200N carries WHO 18 and reports instant power (issue_466 captures)
        assert profile.supports_energy_instant_power is True
        # OWNd releases up to 2.0.0b8 omit WHO 16 from MH200N; OWNd#63 enables it
        assert profile.supports_who(WHO_LIGHTING) is True
        assert profile.supports_who(WHO_AUTOMATION) is True
        assert profile.supports_who(WHO_SOUND) is _OWND_MH200N_HAS_SOUND
        assert profile.supports_who(WHO_ENERGY) is True
        assert profile.can_support_workers(1) is True
        assert profile.can_support_workers(2) is False

        # Catalogue aliases 003565 / 03565 resolve to MH200NProfile with WHO 18 + instant power;
        # MH200 (020102, bt_energia WHO 3 only) keeps WHO 18 and instant power disabled (OWNd#184).
        for alias in ("003565", "03565"):
            aliased = get_gateway_profile(alias)
            assert isinstance(aliased, MH200NProfile)
            assert aliased.supports_who(WHO_ENERGY) is True
            assert aliased.supports_energy_instant_power is True

        mh200 = get_gateway_profile("MH200")
        assert mh200.supports_who(WHO_ENERGY) is False
        assert mh200.supports_energy_instant_power is False

    def test_mh202_profile(self):
        profile = MH202Profile()
        assert profile.model_name == "MH202"
        assert profile.max_workers == 2
        assert profile.max_command_workers == 2
        assert profile.supports_hmac is True
        assert profile.supports_extended_frames is True
        assert profile.command_queue_delay == 0.10
        assert profile.can_support_workers(2) is True
        assert profile.can_support_workers(3) is False

    def test_myhomeserver1_profile(self):
        profile = MyHomeServer1Profile()
        assert profile.model_name == "MyHomeServer1"
        assert profile.max_workers == 4
        assert profile.max_command_workers == 4
        assert profile.default_workers == 2
        assert profile.supports_native_transitions is True
        assert profile.supports_extended_frames is True
        assert profile.max_queue_size == 300
        assert profile.command_queue_delay == 0.02
        assert profile.can_support_workers(4) is True
        assert profile.can_support_workers(5) is False

    def test_generic_profile(self):
        profile = GenericGatewayProfile("CustomBox")
        assert profile.model_name == "CustomBox"
        assert profile.max_workers == 1
        assert profile.max_command_workers == 1
        assert profile.command_queue_delay == 0.05
        assert profile.supports_extended_frames is False
        assert profile.display_name == "CustomBox Gateway"
        assert profile.can_support_workers(1) is True
        assert profile.can_support_workers(2) is False

    @pytest.mark.parametrize(
        "name,expected_cls",
        [
            ("F454", F454Profile),
            ("f454", F454Profile),
            ("F 454", F454Profile),
            ("F-454", F454Profile),
            ("F455", F455Profile),
            ("MH200N", MH200NProfile),
            ("MH-200-N", MH200NProfile),
            ("MH202", MH202Profile),
            ("MyHomeServer1", MyHomeServer1Profile),
            ("mhs1", MyHomeServer1Profile),
            ("Unknown_Model", GenericGatewayProfile),
            ("", GenericGatewayProfile),
            (None, GenericGatewayProfile),
        ],
    )
    def test_get_gateway_profile_resolution(self, name, expected_cls):
        profile = get_gateway_profile(name)
        assert isinstance(profile, expected_cls)

    @pytest.mark.skipif(
        not _OWND_HAS_DEDICATED_LEGACY_PROFILES,
        reason="installed OWNd does not have dedicated legacy profiles yet (OWNd#80)",
    )
    @pytest.mark.parametrize(
        "name,expected_cls",
        [
            ("F452", F452Profile),
            ("F452V", F452VProfile),
            ("F453", F453Profile),
            ("F453AV", F453AVProfile),
        ],
    )
    def test_get_gateway_profile_resolution_legacy(self, name, expected_cls):
        profile = get_gateway_profile(name)
        assert isinstance(profile, expected_cls)

    @pytest.mark.skipif(
        not _OWND_HAS_DEDICATED_LEGACY_PROFILES,
        reason="installed OWNd does not have dedicated F453AV firmware discrimination yet (OWNd#80)",
    )
    def test_f453av_profile_firmware_discrimination(self):
        """F453AV profile gates WHO 25 (CEN+) on firmware >= 2.1.7."""
        # Unstated firmware: conservative profile (no WHO 25)
        prof_default = get_gateway_profile("F453AV")
        assert prof_default.supports_who(WHO_CEN_PLUS) is False

        # Older firmware: no WHO 25
        prof_old = get_gateway_profile("F453AV", "1.0.19")
        assert prof_old.supports_who(WHO_CEN_PLUS) is False

        # Newer firmware >= 2.1.7: supports WHO 25
        prof_new = get_gateway_profile("F453AV", "2.1.7")
        assert prof_new.supports_who(WHO_CEN_PLUS) is True

    @pytest.mark.xfail(
        _OWND_MH200_IS_MH200N,
        reason="installed OWNd aliases MH200 to the MH200N profile (OWNd#53)",
        strict=True,
    )
    @pytest.mark.parametrize("name", ["MH200", "mh200", "MH-200"])
    def test_mh200_profile_advertises_sound(self, name):
        profile = get_gateway_profile(name)
        assert profile.model_name == "MH200"
        assert profile.supports_who(WHO_SOUND) is True

    def test_owngateway_profile_integration(self):
        gw = OWNGateway({
            "address": "192.168.1.100",
            "modelName": "F454",
            "serialNumber": "00:11:22:33:44:55",
        })
        assert isinstance(gw.profile, F454Profile)
        assert gw.model == "F454"
        assert gw.profile.max_command_workers == 4

    def test_owngateway_profile_fallback_when_model_missing(self):
        gw = OWNGateway({
            "address": "192.168.1.101",
            "serialNumber": "00:11:22:33:44:66",
        })
        assert isinstance(gw.profile, GenericGatewayProfile)
        assert gw.profile.model_name == "Unknown model"


# ── 2. Mock Gateway Harness Tests ────────────────────────────────────────────

class TestMockGatewayHarness:
    """Test MockGatewayHarness server and protocol interaction."""

    @pytest.mark.asyncio
    async def test_harness_lifecycle_and_command_session(self):
        harness = MockGatewayHarness()
        port = await harness.start()
        assert port > 0

        gw = OWNGateway({
            "address": "127.0.0.1",
            "port": port,
            "password": None,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })

        session = OWNCommandSession(gateway=gw, logger=MagicMock())
        connected = await session.connect()
        assert connected["Success"] is True

        # Send command through harness
        cmd = OWNCommand.parse("*1*1*21##")
        await session.send(cmd)
        assert "*1*1*21##" in harness.received_messages

        await session.close()
        await harness.stop()

    @pytest.mark.asyncio
    async def test_harness_event_broadcast_multiple_clients(self):
        harness = MockGatewayHarness()
        port = await harness.start()

        gw = OWNGateway({
            "address": "127.0.0.1",
            "port": port,
            "password": None,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })

        session1 = OWNEventSession(gateway=gw, logger=MagicMock())
        session2 = OWNEventSession(gateway=gw, logger=MagicMock())
        assert (await session1.connect())["Success"] is True
        assert (await session2.connect())["Success"] is True

        await harness.broadcast_event("*1*1*22##")
        msg1 = await asyncio.wait_for(session1.get_next(), timeout=2.0)
        msg2 = await asyncio.wait_for(session2.get_next(), timeout=2.0)
        assert str(msg1) == "*1*1*22##"
        assert str(msg2) == "*1*1*22##"

        await session1.close()
        await session2.close()
        await harness.stop()

    @pytest.mark.asyncio
    async def test_harness_disconnect_on_connect(self):
        harness = MockGatewayHarness()
        harness.set_disconnect_on_connect(True)
        port = await harness.start()

        gw = OWNGateway({
            "address": "127.0.0.1",
            "port": port,
            "password": None,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })

        session = OWNSession(gateway=gw, logger=MagicMock())
        res = await session.test_connection()
        assert res["Success"] is False

        await harness.stop()

    @pytest.mark.asyncio
    async def test_harness_nack_simulation(self):
        harness = MockGatewayHarness()
        harness.set_nack_commands(True)
        port = await harness.start()

        gw = OWNGateway({
            "address": "127.0.0.1",
            "port": port,
            "password": None,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })

        mock_logger = MagicMock()
        session = OWNCommandSession(gateway=gw, logger=mock_logger)
        assert (await session.connect())["Success"] is True

        try:
            # An explicit NACK retries once, then reports rejection accurately.
            cmd = OWNCommand.parse("*1*1*21##")
            assert await session.send(cmd) is None
            assert harness.received_messages.count("*1*1*21##") == 2
            mock_logger.error.assert_called_with(
                "%s Could not send message `%s`. No more retries.",
                gw.log_id, cmd,
            )

            # An explicit NACK for a status request does not warn (logged at DEBUG).
            # OWNd <= 2.0.0b8 sends it twice; later OWNd once (OpenWebNet-HA/OWNd#57).
            status_cmd = OWNCommand.parse("*#16*0*5##")
            assert await session.send(status_cmd, is_status_request=True) is None
            assert harness.received_messages.count("*#16*0*5##") in (1, 2)
            mock_logger.debug.assert_any_call(
                "%s Gateway rejected status request %s (NACK, %s response(s)). Subsystem or device may not be present.",
                gw.log_id, status_cmd, 0,
            )
            status_warnings = [
                call for call in mock_logger.warning.call_args_list
                if str(status_cmd) in str(call)
            ]
            assert len(status_warnings) == 0

            # OWNd >= 2.0.0b9 logs status request NACK retries at DEBUG;
            # on OWNd <= 2.0.0b8 from PyPI, the retry was logged at ERROR before
            # being downgraded by MyHOME's _StatusRequestLogFilter in gateway.py.
            import OWNd
            from packaging.version import Version
            if Version(getattr(OWNd, "__version__", "0.0.0")) >= Version("2.0.0b9"):
                status_errors = [
                    call for call in mock_logger.error.call_args_list
                    if str(status_cmd) in str(call)
                ]
                assert len(status_errors) == 0
        finally:
            await session.close()
            await harness.stop()

    @pytest.mark.asyncio
    async def test_harness_disconnect_simulation(self):
        harness = MockGatewayHarness()
        port = await harness.start()

        gw = OWNGateway({
            "address": "127.0.0.1",
            "port": port,
            "password": None,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })

        session = OWNCommandSession(gateway=gw, logger=MagicMock())
        assert (await session.connect())["Success"] is True
        assert len(harness.connected_clients) == 1

        cmd1 = OWNCommand.parse("*1*1*21##")
        await session.send(cmd1)

        # Server severs connected clients
        await harness.disconnect_all_clients()
        assert len(harness.connected_clients) == 0

        await session.close()
        await harness.stop()

    @pytest.mark.asyncio
    async def test_harness_reset(self):
        harness = MockGatewayHarness()
        harness.set_disconnect_on_connect(True)
        harness.set_nack_commands(True)
        harness.received_messages.append("dummy")
        harness.reset()

        assert harness._disconnect_on_connect is False
        assert harness._nack_commands is False
        assert len(harness.received_messages) == 0


# ── 3. Queue Mechanics & Multi-Worker Processing ─────────────────────────────

class TestQueueMechanics:
    """Test command queueing, max_queue_size enforcement, pacing delay, and clean shutdown."""

    def test_queue_max_size_from_profile(self):
        # F454 profile -> 250
        entry_f454 = MagicMock()
        entry_f454.data = {
            CONF_HOST: "192.168.1.5",
            CONF_PORT: 20000,
            CONF_PASSWORD: "pass",
            CONF_SSDP_LOCATION: "",
            CONF_SSDP_ST: "",
            CONF_DEVICE_TYPE: "",
            CONF_FRIENDLY_NAME: "",
            CONF_MANUFACTURER: "",
            CONF_MANUFACTURER_URL: "",
            CONF_NAME: "F454",
            CONF_FIRMWARE: "1.0",
            CONF_MAC: "00:11:22:33:44:55",
            CONF_UDN: "123",
        }
        h_f454 = MyHOMEGatewayHandler(MagicMock(), entry_f454)
        assert h_f454.send_buffer.maxsize == 250

        # MH200N profile -> 100
        entry_mh200n = MagicMock()
        entry_mh200n.data = dict(entry_f454.data)
        entry_mh200n.data[CONF_NAME] = "MH200N"
        h_mh200n = MyHOMEGatewayHandler(MagicMock(), entry_mh200n)
        assert h_mh200n.send_buffer.maxsize == 100

        # MyHomeServer1 profile -> 300
        entry_mhs1 = MagicMock()
        entry_mhs1.data = dict(entry_f454.data)
        entry_mhs1.data[CONF_NAME] = "MyHomeServer1"
        h_mhs1 = MyHOMEGatewayHandler(MagicMock(), entry_mhs1)
        assert h_mhs1.send_buffer.maxsize == 300

    @pytest.mark.asyncio
    async def test_send_and_send_status_request_queueing(self):
        mock_entry = MagicMock()
        mock_entry.data = {
            CONF_HOST: "192.168.1.5",
            CONF_PORT: 20000,
            CONF_PASSWORD: "pass",
            CONF_SSDP_LOCATION: "",
            CONF_SSDP_ST: "",
            CONF_DEVICE_TYPE: "",
            CONF_FRIENDLY_NAME: "",
            CONF_MANUFACTURER: "",
            CONF_MANUFACTURER_URL: "",
            CONF_NAME: "F454",
            CONF_FIRMWARE: "1.0",
            CONF_MAC: "00:11:22:33:44:55",
            CONF_UDN: "123",
        }
        mock_hass = MagicMock()
        handler = MyHOMEGatewayHandler(mock_hass, mock_entry)

        cmd1 = OWNCommand.parse("*1*1*11##")
        cmd2 = OWNCommand.parse("*#1*11##")

        await handler.send(cmd1)
        assert handler.send_buffer.qsize() == 1
        item1 = await handler.send_buffer.get()
        assert item1["message"] == cmd1
        assert item1["is_status_request"] is False

        await handler.send_status_request(cmd2)
        assert handler.send_buffer.qsize() == 1
        item2 = await handler.send_buffer.get()
        assert item2["message"] == cmd2
        assert item2["is_status_request"] is True

    @pytest.mark.asyncio
    async def test_sending_loop_worker_execution_with_pacing(self):
        mock_entry = MagicMock()
        mock_entry.data = {
            CONF_HOST: "192.168.1.5",
            CONF_PORT: 20000,
            CONF_PASSWORD: "pass",
            CONF_SSDP_LOCATION: "",
            CONF_SSDP_ST: "",
            CONF_DEVICE_TYPE: "",
            CONF_FRIENDLY_NAME: "",
            CONF_MANUFACTURER: "",
            CONF_MANUFACTURER_URL: "",
            CONF_NAME: "F454",
            CONF_FIRMWARE: "1.0",
            CONF_MAC: "00:11:22:33:44:55",
            CONF_UDN: "123",
        }
        mock_hass = MagicMock()
        handler = MyHOMEGatewayHandler(mock_hass, mock_entry)

        mock_task = MagicMock()
        mock_task.cancel = MagicMock()
        mock_task.done = MagicMock(return_value=False)
        handler.sending_workers = [mock_task]

        with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_session_cls:
            mock_session = MagicMock()
            mock_session.connect = AsyncMock(return_value=True)
            mock_session.send = AsyncMock(return_value=True)
            mock_session.close = AsyncMock()
            mock_session_cls.return_value = mock_session

            # Queue two commands
            cmd1 = OWNCommand.parse("*1*1*21##")
            cmd2 = OWNCommand.parse("*1*0*21##")
            await handler.send(cmd1)
            await handler.send(cmd2)
            handler._event_session_ready.set()

            worker_task = asyncio.create_task(handler.sending_loop(0))
            # Wait for the queue itself, not for a wall-clock guess: a loaded
            # runner under coverage takes longer than any fixed sleep.
            await asyncio.wait_for(handler.send_buffer.join(), timeout=2.0)

            # Signal shutdown via sentinel None
            await handler.close_listener()
            await asyncio.wait_for(worker_task, timeout=1.0)

            assert mock_session.send.call_count >= 2
            mock_session.close.assert_called_once()
            assert worker_task.done() is True

    @pytest.mark.asyncio
    async def test_multi_worker_concurrent_queue_dispatch(self):
        mock_entry = MagicMock()
        mock_entry.data = {
            CONF_HOST: "192.168.1.5",
            CONF_PORT: 20000,
            CONF_PASSWORD: "pass",
            CONF_SSDP_LOCATION: "",
            CONF_SSDP_ST: "",
            CONF_DEVICE_TYPE: "",
            CONF_FRIENDLY_NAME: "",
            CONF_MANUFACTURER: "",
            CONF_MANUFACTURER_URL: "",
            CONF_NAME: "F454",
            CONF_FIRMWARE: "1.0",
            CONF_MAC: "00:11:22:33:44:55",
            CONF_UDN: "123",
        }
        mock_hass = MagicMock()
        handler = MyHOMEGatewayHandler(mock_hass, mock_entry)

        sent_messages = []
        with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_session_cls:
            def create_mock_session(*args, **kwargs):
                s = MagicMock()
                s.connect = AsyncMock(return_value=True)
                async def mock_send(message, is_status_request=False):
                    sent_messages.append(str(message))
                    await asyncio.sleep(0.01)
                    return True
                s.send = mock_send
                s.close = AsyncMock()
                return s

            mock_session_cls.side_effect = create_mock_session

            # Queue 6 commands
            for i in range(6):
                await handler.send(OWNCommand.parse(f"*1*1*{10 + i}##"))
            handler._event_session_ready.set()

            # Spin up 3 workers
            t0 = asyncio.create_task(handler.sending_loop(0))
            t1 = asyncio.create_task(handler.sending_loop(1))
            t2 = asyncio.create_task(handler.sending_loop(2))
            handler.sending_workers = [t0, t1, t2]

            # Wait until the queue drains (every item task_done), not for a
            # wall-clock guess that a loaded runner under coverage can miss
            await asyncio.wait_for(handler.send_buffer.join(), timeout=2.0)
            assert handler.send_buffer.qsize() == 0
            assert len(sent_messages) == 6

            # Terminate workers gracefully
            await handler.close_listener()
            await asyncio.gather(t0, t1, t2)

    @pytest.mark.asyncio
    async def test_close_listener_unblocks_idle_workers(self):
        mock_entry = MagicMock()
        mock_entry.data = {
            CONF_HOST: "192.168.1.5",
            CONF_PORT: 20000,
            CONF_PASSWORD: "pass",
            CONF_SSDP_LOCATION: "",
            CONF_SSDP_ST: "",
            CONF_DEVICE_TYPE: "",
            CONF_FRIENDLY_NAME: "",
            CONF_MANUFACTURER: "",
            CONF_MANUFACTURER_URL: "",
            CONF_NAME: "F454",
            CONF_FIRMWARE: "1.0",
            CONF_MAC: "00:11:22:33:44:55",
            CONF_UDN: "123",
        }
        handler = MyHOMEGatewayHandler(MagicMock(), mock_entry)

        with patch("custom_components.myhome.gateway.OWNCommandSession") as mock_session_cls:
            mock_session = MagicMock()
            mock_session.connect = AsyncMock(return_value=True)
            mock_session.close = AsyncMock()
            mock_session_cls.return_value = mock_session
            handler._event_session_ready.set()

            worker = asyncio.create_task(handler.sending_loop(0))
            handler.sending_workers = [worker]
            await asyncio.sleep(0.02)

            # Queue is empty, worker is blocked waiting for an item
            assert not worker.done()

            # close_listener unblocks it via None sentinel
            await handler.close_listener()
            await asyncio.wait_for(worker, timeout=1.0)
            assert worker.done()


# ── 4. Connection Hardening Tests ────────────────────────────────────────────

class TestConnectionHardening:
    """Test connection error handling, timeouts, EOF, and teardown safety."""

    @pytest.mark.asyncio
    async def test_connect_timeout_handling(self):
        gw = OWNGateway({
            "address": "192.0.2.1",
            "port": 20000,
            "password": None,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })

        session = OWNSession(gateway=gw, logger=MagicMock())
        with patch("asyncio.open_connection", side_effect=asyncio.TimeoutError()), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            result = await session.test_connection()
        assert result == {"Success": False, "Message": "connection_error"}

    @pytest.mark.asyncio
    async def test_connect_connection_refused(self):
        gw = OWNGateway({
            "address": "127.0.0.1",
            "port": 20000,
            "password": None,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })

        session = OWNSession(gateway=gw, logger=MagicMock())
        with patch("asyncio.open_connection", side_effect=ConnectionRefusedError("Connection refused")), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            res = await session.test_connection()
            assert res == {"Success": False, "Message": "connection_error"}

    @pytest.mark.asyncio
    async def test_own_command_session_send_when_disconnected(self):
        gw = OWNGateway({
            "address": "127.0.0.1",
            "port": 20000,
            "password": None,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })
        session = OWNCommandSession(gateway=gw, logger=MagicMock())
        # An unavailable gateway must not attempt a write on a missing stream.
        with patch.object(session, "connect", return_value={"Success": False}):
            res = await session.send(OWNCommand.parse("*1*1*21##"))
        assert res is None

    @pytest.mark.asyncio
    async def test_session_close_safe_when_unconnected(self):
        gw = OWNGateway({
            "address": "127.0.0.1",
            "port": 20000,
            "modelName": "F454",
            "serialNumber": "00:03:50:00:12:34",
        })
        session = OWNSession(gateway=gw, logger=MagicMock())
        assert session._stream_writer is None
        # Must not raise AttributeError
        await session.close()


# ── 5. Config Flow Reauth & Options Flow Tests ───────────────────────────────

class TestConfigFlowHardening:
    """Test config flow reauth preserving metadata and options flow options handling."""

    @pytest.mark.asyncio
    async def test_async_step_reauth_preserves_discovery_data(self, hass: HomeAssistant):
        mac = "00:03:50:00:12:99"
        old_data = {
            CONF_HOST: "192.0.2.1",
            CONF_PORT: 20000,
            CONF_PASSWORD: "old_password",
            CONF_MAC: mac,
            CONF_SSDP_LOCATION: "http://192.0.2.1:49153/description.xml",
            CONF_SSDP_ST: "urn:schemas-upnp-org:device:Basic:1",
            CONF_DEVICE_TYPE: "urn:schemas-upnp-org:device:Basic:1",
            CONF_FRIENDLY_NAME: "My Gateway",
            CONF_MANUFACTURER: "BTicino S.p.A.",
            CONF_MANUFACTURER_URL: "http://www.bticino.com",
            CONF_NAME: "F454",
            CONF_FIRMWARE: "2.0.0",
            CONF_UDN: "uuid:1234",
        }
        entry = MockConfigEntry(domain=DOMAIN, data=old_data, unique_id=mac)
        entry.add_to_hass(hass)

        flow = MyhomeFlowHandler()
        flow.hass = hass
        flow.context = {"source": "reauth", "entry_id": entry.entry_id}

        # Trigger reauth
        res = await flow.async_step_reauth(config=old_data)
        assert res["type"] == "form"
        assert res["step_id"] == "password"
        assert flow._existing_entry == entry

        # Submit new password with successful connection
        with patch(
            "custom_components.myhome.config_flow.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ), patch("custom_components.myhome.config_flow.OWNGateway.find_from_address") as mock_find, \
           patch.object(hass.config_entries, "async_reload", return_value=True) as mock_reload:
            mock_gw = MagicMock()
            mock_gw.password = "new_password"
            mock_gw.address = "192.0.2.1"
            mock_gw.serial = mac
            mock_gw.model_name = "F454"
            mock_gw.port = 20000
            mock_gw.udn = "uuid:1234"
            mock_find.return_value = mock_gw

            res2 = await flow.async_step_password(user_input={CONF_PASSWORD: "new_password"})
            await hass.async_block_till_done()
            assert res2["type"] == "abort"
            assert res2["reason"] == "reauth_successful"
            assert mock_reload.called

            # Verify entry has updated password while retaining existing metadata
            updated = hass.config_entries.async_get_entry(entry.entry_id)
            assert updated.data[CONF_PASSWORD] == "new_password"
            assert updated.data[CONF_HOST] == "192.0.2.1"
            assert updated.data[CONF_SSDP_LOCATION] == "http://192.0.2.1:49153/description.xml"

    @pytest.mark.asyncio
    async def test_async_step_reauth_wrong_password_shows_error(self, hass: HomeAssistant):
        mac = "00:03:50:00:12:98"
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: mac, CONF_HOST: "192.0.2.1", CONF_PASSWORD: "p"}, unique_id=mac)
        entry.add_to_hass(hass)

        flow = MyhomeFlowHandler()
        flow.hass = hass
        flow.context = {"source": "reauth", "entry_id": entry.entry_id}

        await flow.async_step_reauth(config=entry.data)

        with patch(
            "custom_components.myhome.config_flow.OWNSession.test_connection",
            return_value={"Success": False, "Message": "password_error"},
        ):
            res = await flow.async_step_password(user_input={CONF_PASSWORD: "bad_password"})
            assert res["type"] == "form"
            assert res["errors"]["password"] == "password_error"

    @pytest.mark.asyncio
    async def test_options_flow_transition_mode_and_decoders(self, hass: HomeAssistant):
        mac = "00:03:50:00:12:88"
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_MAC: mac, CONF_HOST: "192.0.2.1", CONF_PORT: 20000, CONF_PASSWORD: "p"},
            options={CONF_WORKER_COUNT: 1, CONF_GENERATE_EVENTS: False},
            unique_id=mac,
        )
        entry.add_to_hass(hass)

        options_flow = MyhomeOptionsFlowHandler(entry)
        options_flow.hass = hass

        menu = await options_flow.async_step_init()
        assert menu["type"] == "menu"
        init_res = await options_flow.async_step_user()
        assert init_res["type"] == "form"
        assert init_res["step_id"] == "user"

        user_input = {
            CONF_ADDRESS: "192.0.2.1",
            CONF_OWN_PASSWORD: "p",
            CONF_WORKER_COUNT: 3,
            CONF_GENERATE_EVENTS: True,
            CONF_TRANSITION_MODE: "software_stepped",
            CONF_DECODER_ENTITY.format(1): "media_player.living_room_decoder",
            CONF_DECODER_SOURCE.format(1): 1,
            CONF_DECODER_PRE_GAIN.format(1): 0,
            CONF_DECODER_ENTITY.format(2): "",
            CONF_DECODER_SOURCE.format(2): 2,
            CONF_DECODER_PRE_GAIN.format(2): 0,
            CONF_DECODER_ENTITY.format(3): "",
            CONF_DECODER_SOURCE.format(3): 3,
            CONF_DECODER_PRE_GAIN.format(3): 0,
            CONF_DECODER_ENTITY.format(4): "",
            CONF_DECODER_SOURCE.format(4): 4,
            CONF_DECODER_PRE_GAIN.format(4): 0,
        }

        with patch.object(hass.config_entries, "async_reload", return_value=True):
            save_res = await options_flow.async_step_user(user_input=user_input)
        assert save_res["type"] == "create_entry"
        assert save_res["data"][CONF_WORKER_COUNT] == 3
        assert save_res["data"][CONF_GENERATE_EVENTS] is True
        assert save_res["data"][CONF_TRANSITION_MODE] == "software_stepped"
        assert save_res["data"][CONF_DECODER_ENTITY.format(1)] == "media_player.living_room_decoder"

    @pytest.mark.asyncio
    async def test_options_flow_rejects_invalid_decoder_and_mass(self, hass: HomeAssistant):
        mac = "00:03:50:00:12:87"
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: mac, CONF_HOST: "192.0.2.1"}, options={}, unique_id=mac)
        entry.add_to_hass(hass)

        entity_registry = er.async_get(hass)
        entity_registry.async_get_or_create("media_player", "mass", "player_123", suggested_object_id="mass_speaker")

        options_flow = MyhomeOptionsFlowHandler(entry)
        options_flow.hass = hass

        # 1. Non-media_player entity rejection
        bad_input = {
            CONF_ADDRESS: "192.0.2.1",
            CONF_OWN_PASSWORD: "p",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_DECODER_ENTITY.format(1): "light.keuken",
        }
        res = await options_flow.async_step_user(user_input=bad_input)
        assert res["type"] == "form"
        assert res["errors"][CONF_DECODER_ENTITY.format(1)] == "not_a_media_player"

        # 2. Music Assistant entity rejection
        mass_input = {
            CONF_ADDRESS: "192.0.2.1",
            CONF_OWN_PASSWORD: "p",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_DECODER_ENTITY.format(1): "media_player.mass_speaker",
        }
        res2 = await options_flow.async_step_user(user_input=mass_input)
        assert res2["type"] == "form"
        assert res2["errors"][CONF_DECODER_ENTITY.format(1)] == "mass_entity_not_allowed"

    @pytest.mark.asyncio
    async def test_options_flow_rejects_invalid_ip(self, hass: HomeAssistant):
        mac = "00:03:50:00:12:86"
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: mac, CONF_HOST: "192.0.2.1"}, options={}, unique_id=mac)
        entry.add_to_hass(hass)

        options_flow = MyhomeOptionsFlowHandler(entry)
        options_flow.hass = hass

        bad_ip_input = {
            CONF_ADDRESS: "not_an_ip",
            CONF_OWN_PASSWORD: "p",
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
        }
        res = await options_flow.async_step_user(user_input=bad_ip_input)
        assert res["type"] == "form"
        assert res["errors"]["address"] == "invalid_ip"

    def test_options_flow_config_entry_property_fallback(self, hass: HomeAssistant):
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: "00:11:22:33:44:55"}, options={})
        entry.add_to_hass(hass)

        flow = MyhomeOptionsFlowHandler()
        flow.hass = hass
        flow.handler = entry.entry_id
        assert flow.config_entry == entry


# ── 6. Entity Registry Migration Safety Tests ────────────────────────────────

class TestEntityRegistryMigrationSafety:
    """Test safety, collision handling, and ID alignment during async_setup_entry migration."""

    @pytest.mark.asyncio
    async def test_migration_old_unique_id_mac_where_to_mac_who_where(self, hass: HomeAssistant):
        mac = "00:03:50:00:12:34"
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "192.168.0.35",
                CONF_PORT: 20000,
                CONF_PASSWORD: "pass",
                CONF_MAC: mac,
                CONF_SSDP_LOCATION: "http://192.168.0.35:49153/description.xml",
                CONF_SSDP_ST: "urn:schemas-upnp-org:device:Basic:1",
                CONF_DEVICE_TYPE: "urn:schemas-upnp-org:device:Basic:1",
                CONF_FRIENDLY_NAME: "MyHOME Gateway",
                CONF_MANUFACTURER: "BTicino",
                CONF_MANUFACTURER_URL: "http://www.bticino.com",
                CONF_NAME: "F454",
                CONF_FIRMWARE: "2.0.0",
                CONF_UDN: "uuid:12345678",
            },
            unique_id=mac,
        )
        entry.add_to_hass(hass)

        entity_registry = er.async_get(hass)
        # Pre-populate old format unique_id: MAC-WHERE for light, cover, switch, media_player with custom entity_ids and names
        entity_registry.async_get_or_create("light", DOMAIN, f"{mac}-21", config_entry=entry, suggested_object_id="keuken_lamp")
        entity_registry.async_update_entity("light.keuken_lamp", name="Keuken Plafond")
        # Pre-populate an entity with custom entity_id but WITHOUT a custom friendly name (name=None)
        entity_registry.async_get_or_create("light", DOMAIN, f"{mac}-22", config_entry=entry, suggested_object_id="gang_lamp")
        entity_registry.async_get_or_create("cover", DOMAIN, f"{mac}-31", config_entry=entry, suggested_object_id="rolluik_salon")
        entity_registry.async_update_entity("cover.rolluik_salon", name="Zijraam Rolluik")
        entity_registry.async_get_or_create("switch", DOMAIN, f"{mac}-41", config_entry=entry, suggested_object_id="socket_tuin")
        entity_registry.async_update_entity("switch.socket_tuin", name="Tuin Stopcontact")
        entity_registry.async_get_or_create("media_player", DOMAIN, f"{mac}-1", config_entry=entry, suggested_object_id="zone_living")
        entity_registry.async_update_entity("media_player.zone_living", name="Woonkamer Audio")

        with patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        # Check migrated unique IDs: MAC-WHO-WHERE, verifying custom entity IDs and names
        # migrated cleanly to device.name_by_user via public registry APIs
        dev_reg = dr.async_get(hass)
        migrated_light = entity_registry.async_get("light.keuken_lamp")
        assert migrated_light is not None
        assert migrated_light.unique_id == f"{mac}-1-21"
        assert migrated_light.entity_id == "light.keuken_lamp"
        assert migrated_light.name is None
        assert migrated_light.device_id is not None
        assert dev_reg.async_get(migrated_light.device_id).name_by_user == "Keuken Plafond"
        assert er.async_get_full_entity_name(hass, migrated_light) == "Keuken Plafond"
        assert entity_registry.async_get("light.light_21") is None

        migrated_light_no_name = entity_registry.async_get("light.gang_lamp")
        assert migrated_light_no_name is not None
        assert migrated_light_no_name.unique_id == f"{mac}-1-22"
        assert migrated_light_no_name.entity_id == "light.gang_lamp"
        assert migrated_light_no_name.name is None
        assert entity_registry.async_get("light.light_22") is None

        migrated_cover = entity_registry.async_get("cover.rolluik_salon")
        assert migrated_cover is not None
        assert migrated_cover.unique_id == f"{mac}-2-31"
        assert migrated_cover.entity_id == "cover.rolluik_salon"
        assert migrated_cover.name is None
        assert migrated_cover.device_id is not None
        assert dev_reg.async_get(migrated_cover.device_id).name_by_user == "Zijraam Rolluik"
        assert er.async_get_full_entity_name(hass, migrated_cover) == "Zijraam Rolluik"
        assert entity_registry.async_get("cover.cover_31") is None

        migrated_switch = entity_registry.async_get("switch.socket_tuin")
        assert migrated_switch is not None
        assert migrated_switch.unique_id == f"{mac}-1-41"
        assert migrated_switch.entity_id == "switch.socket_tuin"
        assert migrated_switch.name is None
        assert migrated_switch.device_id is not None
        assert dev_reg.async_get(migrated_switch.device_id).name_by_user == "Tuin Stopcontact"
        assert er.async_get_full_entity_name(hass, migrated_switch) == "Tuin Stopcontact"
        assert entity_registry.async_get("switch.switch_41") is None

        migrated_audio = entity_registry.async_get("media_player.zone_living")
        assert migrated_audio is not None
        assert migrated_audio.unique_id == f"{mac}-16-1"
        assert migrated_audio.entity_id == "media_player.zone_living"
        assert migrated_audio.name is None
        assert migrated_audio.device_id is not None
        assert dev_reg.async_get(migrated_audio.device_id).name_by_user == "Woonkamer Audio"
        assert er.async_get_full_entity_name(hass, migrated_audio) == "Woonkamer Audio"
        assert entity_registry.async_get("media_player.media_player_1") is None

        # Verify active runtime state machine retains custom entity IDs and names
        state_light = hass.states.get("light.keuken_lamp")
        assert state_light is not None
        assert state_light.attributes["friendly_name"] == "Keuken Plafond"
        assert hass.states.get("light.light_21") is None

        state_light_no_name = hass.states.get("light.gang_lamp")
        assert state_light_no_name is not None
        assert hass.states.get("light.light_22") is None

        state_cover = hass.states.get("cover.rolluik_salon")
        assert state_cover is not None
        assert state_cover.attributes["friendly_name"] == "Zijraam Rolluik"
        assert hass.states.get("cover.cover_31") is None

        state_audio = hass.states.get("media_player.zone_living")
        assert state_audio is not None
        assert state_audio.attributes["friendly_name"] == "Woonkamer Audio"
        assert hass.states.get("media_player.media_player_1") is None

        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.asyncio
    async def test_migration_collision_skips_safely(self, hass: HomeAssistant):
        mac = "00:03:50:00:12:34"
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "192.168.0.35",
                CONF_PORT: 20000,
                CONF_PASSWORD: "pass",
                CONF_MAC: mac,
                CONF_SSDP_LOCATION: "http://192.168.0.35:49153/description.xml",
                CONF_SSDP_ST: "urn:schemas-upnp-org:device:Basic:1",
                CONF_DEVICE_TYPE: "urn:schemas-upnp-org:device:Basic:1",
                CONF_FRIENDLY_NAME: "MyHOME Gateway",
                CONF_MANUFACTURER: "BTicino",
                CONF_MANUFACTURER_URL: "http://www.bticino.com",
                CONF_NAME: "F454",
                CONF_FIRMWARE: "2.0.0",
                CONF_UDN: "uuid:12345678",
            },
            unique_id=mac,
        )
        entry.add_to_hass(hass)

        entity_registry = er.async_get(hass)
        # Target unique_id already exists
        target_entity = entity_registry.async_get_or_create(
            "light", DOMAIN, f"{mac}-1-25", config_entry=entry, suggested_object_id="light_25"
        )
        # Orphan entity with old unique_id targeting the same
        orphan_entity = entity_registry.async_get_or_create(
            "light", DOMAIN, f"{mac}-25", config_entry=entry, suggested_object_id="keuken"
        )

        with patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        # Target entity remains untouched
        assert entity_registry.async_get(target_entity.entity_id).unique_id == f"{mac}-1-25"
        # Orphan entity is safely skipped without crash
        assert entity_registry.async_get(orphan_entity.entity_id) is not None

        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.asyncio
    async def test_migration_where_with_bus_interface_preserves_custom_id(self, hass: HomeAssistant):
        mac = "00:03:50:00:12:34"
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "192.168.0.35",
                CONF_PORT: 20000,
                CONF_PASSWORD: "pass",
                CONF_MAC: mac,
                CONF_SSDP_LOCATION: "http://192.168.0.35:49153/description.xml",
                CONF_SSDP_ST: "urn:schemas-upnp-org:device:Basic:1",
                CONF_DEVICE_TYPE: "urn:schemas-upnp-org:device:Basic:1",
                CONF_FRIENDLY_NAME: "MyHOME Gateway",
                CONF_MANUFACTURER: "BTicino",
                CONF_MANUFACTURER_URL: "http://www.bticino.com",
                CONF_NAME: "F454",
                CONF_FIRMWARE: "2.0.0",
                CONF_UDN: "uuid:12345678",
            },
            unique_id=mac,
        )
        entry.add_to_hass(hass)

        entity_registry = er.async_get(hass)
        # Entity with where including interface #4#s and custom entity_id
        routed_light = entity_registry.async_get_or_create(
            "light", DOMAIN, f"{mac}-45#4#s", config_entry=entry, suggested_object_id="custom_light_spot"
        )
        entity_registry.async_update_entity(routed_light.entity_id, name="Custom Spot")

        with patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        # Custom entity_id and friendly name are preserved via public device/entity APIs
        migrated = entity_registry.async_get("light.custom_light_spot")
        assert migrated is not None
        assert migrated.unique_id == f"{mac}-1-45#4#s"
        assert migrated.name is None
        assert migrated.device_id is not None
        migrated_device = dr.async_get(hass).async_get(migrated.device_id)
        assert migrated_device is not None
        assert migrated_device.name_by_user == "Custom Spot"
        assert er.async_get_full_entity_name(hass, migrated) == "Custom Spot"
        # Confirm it was NOT forcibly renamed to default light.light_45
        assert entity_registry.async_get("light.light_45") is None

        # Verify runtime state
        state_routed = hass.states.get("light.custom_light_spot")
        assert state_routed is not None
        assert state_routed.attributes["friendly_name"] == "Custom Spot"
        assert hass.states.get("light.light_45") is None

        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.asyncio
    async def test_migration_entry_mac_format(self, hass: HomeAssistant):
        raw_mac = "000350001234"
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "192.168.0.35",
                CONF_PORT: 20000,
                CONF_PASSWORD: "pass",
                CONF_MAC: raw_mac,
                CONF_SSDP_LOCATION: "",
                CONF_SSDP_ST: "",
                CONF_DEVICE_TYPE: "",
                CONF_FRIENDLY_NAME: "Gateway",
                CONF_MANUFACTURER: "BTicino",
                CONF_MANUFACTURER_URL: "",
                CONF_NAME: "F454",
                CONF_FIRMWARE: "2.0",
                CONF_UDN: "1",
            },
            unique_id=raw_mac,
        )
        entry.add_to_hass(hass)

        entity_registry = er.async_get(hass)
        # Pre-populate entity with raw_mac in old unique_id format
        entity_registry.async_get_or_create("light", DOMAIN, f"{raw_mac}-21", config_entry=entry, suggested_object_id="eetkamer_lamp")
        entity_registry.async_update_entity("light.eetkamer_lamp", name="Eetkamer Lamp")

        with patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        # Config entry unique_id formatted with colons
        assert entry.unique_id == "00:03:50:00:12:34"

        # Entity migrated to standard colon-formatted MAC unique_id and preserved custom name/id
        migrated = entity_registry.async_get("light.eetkamer_lamp")
        assert migrated is not None
        assert migrated.unique_id == "00:03:50:00:12:34-1-21"
        assert migrated.entity_id == "light.eetkamer_lamp"
        assert migrated.name is None
        assert migrated.device_id is not None
        migrated_device = dr.async_get(hass).async_get(migrated.device_id)
        assert migrated_device is not None
        assert migrated_device.name_by_user == "Eetkamer Lamp"
        assert er.async_get_full_entity_name(hass, migrated) == "Eetkamer Lamp"
        assert entity_registry.async_get("light.light_21") is None

        state_eetkamer = hass.states.get("light.eetkamer_lamp")
        assert state_eetkamer is not None
        assert state_eetkamer.attributes["friendly_name"] == "Eetkamer Lamp"

        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.asyncio
    async def test_migrate_legacy_entity_name_uses_public_apis(self, hass: HomeAssistant):
        """Verify legacy pre-v2 entity names migrate via public device/entity registry APIs."""
        from types import SimpleNamespace

        from custom_components.myhome.media_player import MyHOMEMediaPlayer
        from custom_components.myhome.migrate import (
            _strip_name_prefix,
            _strip_name_suffix,
            migrate_legacy_entity_name,
        )

        # No production file may call private EntityRegistry._async_update_entity
        comp_dir = Path("custom_components/myhome")
        for py_file in comp_dir.rglob("*.py"):
            assert "_async_update_entity" not in py_file.read_text(encoding="utf-8"), py_file

        # Prefix / suffix helper boundary checks
        assert _strip_name_prefix("Eetkamer Lamp", "") is None
        assert _strip_name_prefix("Eet", "Eetkamer") is None
        assert _strip_name_prefix("Keuken Lamp", "Eetkamer") is None
        assert _strip_name_prefix("Eetkamerlamp", "Eetkamer") is None
        assert _strip_name_prefix("eetkamer", "Eetkamer") == ""
        assert _strip_name_prefix("Eetkamer - Lamp", "Eetkamer") == "Lamp"
        assert _strip_name_suffix("Temperature", "") is None
        assert _strip_name_suffix("Temperature", "Temperature") is None
        assert _strip_name_suffix("Salotto Humidity", "Temperature") is None
        assert _strip_name_suffix("SalottoTemperature", "Temperature") is None
        assert _strip_name_suffix(" - Temperature", "Temperature") is None
        assert _strip_name_suffix("Salotto Temperature", "Temperature") == "Salotto"

        entry = MockConfigEntry(domain=DOMAIN, unique_id="00:03:50:00:12:34")
        entry.add_to_hass(hass)
        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)
        area_reg = ar.async_get(hass)
        kitchen = area_reg.async_create("Kitchen")
        hall = area_reg.async_create("Hall")

        # Guard no-ops: None entry, None legacy_name, no device_id, mismatched name, missing device
        no_dev_ent = ent_reg.async_get_or_create(
            "light", DOMAIN, "00:03:50:00:12:34-1-90", config_entry=entry
        )
        assert migrate_legacy_entity_name(hass, no_dev_ent.entity_id, None, "X") == (None, None)
        assert migrate_legacy_entity_name(hass, no_dev_ent.entity_id, no_dev_ent, None) == (
            no_dev_ent,
            None,
        )
        assert migrate_legacy_entity_name(hass, no_dev_ent.entity_id, no_dev_ent, "X") == (
            no_dev_ent,
            None,
        )

        # 1. Primary entity with own area and unrenamed device -> moves name & area to device
        dev_primary = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-1-11")},
            name="Light 11",
        )
        ent_primary = ent_reg.async_get_or_create(
            "light",
            DOMAIN,
            "00:03:50:00:12:34-1-11",
            config_entry=entry,
            device_id=dev_primary.id,
            has_entity_name=True,
            original_name=None,
        )
        ent_primary = ent_reg.async_update_entity(
            ent_primary.entity_id, name="Keuken Plafond", area_id=kitchen.id
        )
        assert migrate_legacy_entity_name(
            hass, ent_primary.entity_id, ent_primary, "Different Name"
        ) == (ent_primary, None)
        missing_dev_proxy = SimpleNamespace(
            entity_id=ent_primary.entity_id,
            device_id="missing-device-id",
            name="Keuken Plafond",
        )
        assert migrate_legacy_entity_name(
            hass, ent_primary.entity_id, missing_dev_proxy, "Keuken Plafond"  # type: ignore[arg-type]
        ) == (missing_dev_proxy, None)

        updated_ent, updated_dev = migrate_legacy_entity_name(
            hass, ent_primary.entity_id, ent_primary, "Keuken Plafond"
        )
        assert updated_ent is not None and updated_ent.name is None and updated_ent.area_id is None
        assert updated_dev is not None
        assert updated_dev.name_by_user == "Keuken Plafond"
        assert updated_dev.area_id == kitchen.id
        assert er.async_get_full_entity_name(hass, updated_ent) == "Keuken Plafond"

        # 2. Primary entity with conflicting area_id vs device.area_id -> safely left untouched
        dev_conflict = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-1-12")},
            name="Light 12",
        )
        dev_reg.async_update_device(dev_conflict.id, area_id=hall.id)
        ent_conflict = ent_reg.async_get_or_create(
            "light",
            DOMAIN,
            "00:03:50:00:12:34-1-12",
            config_entry=entry,
            device_id=dev_conflict.id,
            has_entity_name=True,
            original_name=None,
        )
        ent_conflict = ent_reg.async_update_entity(
            ent_conflict.entity_id, name="Keuken Spot", area_id=kitchen.id
        )
        res_ent, res_dev = migrate_legacy_entity_name(
            hass, ent_conflict.entity_id, ent_conflict, "Keuken Spot"
        )
        assert res_ent == ent_conflict and res_dev is None
        assert ent_reg.async_get(ent_conflict.entity_id).name == "Keuken Spot"

        # 3. Primary entity with matching area_id == device.area_id -> clears redundant entity area
        ent_same_area = ent_reg.async_update_entity(
            ent_conflict.entity_id, name="Hal Spot", area_id=hall.id
        )
        res_ent, res_dev = migrate_legacy_entity_name(
            hass, ent_same_area.entity_id, ent_same_area, "Hal Spot"
        )
        assert res_ent is not None and res_ent.name is None and res_ent.area_id is None
        assert res_dev is not None and res_dev.name_by_user == "Hal Spot" and res_dev.area_id == hall.id

        # 4. Standalone sole sensor ending with original_name -> device gets base, entity cleared to None
        dev_temp_suffix = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-4-01")},
            name="Probe 01",
        )
        ent_temp_suffix = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "00:03:50:00:12:34-4-01-temperature",
            config_entry=entry,
            device_id=dev_temp_suffix.id,
            has_entity_name=True,
            original_name="Temperature",
        )
        ent_temp_suffix = ent_reg.async_update_entity(
            ent_temp_suffix.entity_id, name="Salotto Temperature"
        )
        res_ent, res_dev = migrate_legacy_entity_name(
            hass, ent_temp_suffix.entity_id, ent_temp_suffix, "Salotto Temperature"
        )
        assert res_ent is not None and res_ent.name is None
        assert res_dev is not None and res_dev.name_by_user == "Salotto"
        assert er.async_get_full_entity_name(hass, res_ent) == "Salotto Temperature"

        # 5. Standalone sole sensor without original_name suffix -> device gets legacy_name, entity set to ""
        dev_temp_custom = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-4-02")},
            name="YAML Salotto",
        )
        ent_temp_custom = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "00:03:50:00:12:34-4-02-temperature",
            config_entry=entry,
            device_id=dev_temp_custom.id,
            has_entity_name=True,
            original_name="Temperature",
        )
        ent_temp_custom = ent_reg.async_update_entity(
            ent_temp_custom.entity_id, name="Salotto Storico"
        )
        res_ent, res_dev = migrate_legacy_entity_name(
            hass, ent_temp_custom.entity_id, ent_temp_custom, "Salotto Storico"
        )
        assert res_ent is not None and res_ent.name == ""
        assert res_dev is not None and res_dev.name_by_user == "Salotto Storico"
        assert er.async_get_full_entity_name(hass, res_ent) == "Salotto Storico"
        assert er.async_get_legacy_friendly_name(hass, res_ent, original_name="Temperature") == "Salotto Storico"

        # 6. Pre-existing device.name_by_user: exact match moves area on sole entity & clears name
        dev_named = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-1-13")},
            name="Light 13",
        )
        dev_reg.async_update_device(dev_named.id, name_by_user="Eetkamer")
        ent_named = ent_reg.async_get_or_create(
            "light",
            DOMAIN,
            "00:03:50:00:12:34-1-13",
            config_entry=entry,
            device_id=dev_named.id,
            has_entity_name=True,
            original_name=None,
        )
        ent_named = ent_reg.async_update_entity(
            ent_named.entity_id, name="Eetkamer", area_id=kitchen.id
        )
        res_ent, res_dev = migrate_legacy_entity_name(
            hass, ent_named.entity_id, ent_named, "Eetkamer"
        )
        assert res_ent is not None and res_ent.name is None and res_ent.area_id is None
        assert res_dev is not None and res_dev.area_id == kitchen.id

        # 7. Shared device companion sensor:
        #    - device with empty name -> no-op
        entry_nameless = MockConfigEntry(domain=DOMAIN, unique_id="00:03:50:00:12:35", title="")
        entry_nameless.add_to_hass(hass)
        dev_nameless = dev_reg.async_get_or_create(
            config_entry_id=entry_nameless.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:35-4-99")},
            name=None,
        )
        assert not dev_nameless.name
        ent_nameless = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "00:03:50:00:12:35-4-99-temperature",
            config_entry=entry_nameless,
            device_id=dev_nameless.id,
            has_entity_name=True,
            original_name="Temperature",
        )
        ent_nameless = ent_reg.async_update_entity(ent_nameless.entity_id, name="Probe 99")
        assert migrate_legacy_entity_name(
            hass,
            ent_nameless.entity_id,
            ent_nameless,
            "Probe 99",
            allow_device_rename=False,
        ) == (ent_nameless, None)

        #    - device with another non-config entity (even with allow_device_rename=True) -> shared
        dev_multi = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-4-11")},
            name="Zone 11",
        )
        ent_reg.async_get_or_create(
            "climate",
            DOMAIN,
            "00:03:50:00:12:34-4-11",
            config_entry=entry,
            device_id=dev_multi.id,
            has_entity_name=True,
            original_name=None,
        )
        ent_multi_sensor = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "00:03:50:00:12:34-4-11-temperature",
            config_entry=entry,
            device_id=dev_multi.id,
            has_entity_name=True,
            original_name="Temperature",
        )
        ent_multi_sensor = ent_reg.async_update_entity(
            ent_multi_sensor.entity_id, name="Camera 11"
        )
        assert migrate_legacy_entity_name(
            hass, ent_multi_sensor.entity_id, ent_multi_sensor, "Camera 11"
        ) == (ent_multi_sensor, None)
        assert dev_reg.async_get(dev_multi.id).name_by_user is None

        #    - device-class companion sensor whose original_name is still None before
        #      translations resolve (allow_device_rename=False, is_primary_entity=False)
        #      must NEVER rename or move area onto the shared device
        dev_untranslated = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-4-12")},
            name="Old zone",
        )
        ent_untranslated = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "00:03:50:00:12:34-4-12-temperature",
            config_entry=entry,
            device_id=dev_untranslated.id,
            has_entity_name=True,
            original_name=None,
        )
        ent_untranslated = ent_reg.async_update_entity(
            ent_untranslated.entity_id, name="Office probe", area_id=kitchen.id
        )
        assert migrate_legacy_entity_name(
            hass,
            ent_untranslated.entity_id,
            ent_untranslated,
            "Office probe",
            is_primary_entity=False,
            allow_device_rename=False,
        ) == (ent_untranslated, None)
        assert dev_reg.async_get(dev_untranslated.id).name_by_user is None
        assert dev_reg.async_get(dev_untranslated.id).area_id is None

        #    - unrelated name on shared device -> does not rename device
        dev_shared = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-4-10")},
            name="Zone 10",
        )
        ent_shared = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            "00:03:50:00:12:34-4-10-temperature",
            config_entry=entry,
            device_id=dev_shared.id,
            has_entity_name=True,
            original_name="Temperature",
        )
        ent_shared = ent_reg.async_update_entity(ent_shared.entity_id, name="Camera Storica")
        assert migrate_legacy_entity_name(
            hass,
            ent_shared.entity_id,
            ent_shared,
            "Camera Storica",
            allow_device_rename=False,
        ) == (ent_shared, None)
        assert dev_reg.async_get(dev_shared.id).name_by_user is None

        #    - exact device-name match on shared device without area -> sets name="" without moving area
        ent_shared_exact = ent_reg.async_update_entity(ent_shared.entity_id, name="Zone 10")
        res_ent, res_dev = migrate_legacy_entity_name(
            hass,
            ent_shared_exact.entity_id,
            ent_shared_exact,
            "Zone 10",
            allow_device_rename=False,
        )
        assert res_ent is not None and res_ent.name == "" and res_dev is None

        #    - prefix match on HA 2026.8-2026.10 (no compat_name) or when entity has own area_id
        #      stays verbatim; on HA 2026.11+ without own area_id strips prefix via public API
        ent_shared_pref = ent_reg.async_update_entity(ent_shared.entity_id, name="Zone 10 Temp")
        ha2611_proxy_with_area = SimpleNamespace(
            entity_id=ent_shared_pref.entity_id,
            device_id=dev_shared.id,
            name="Zone 10 Temp",
            original_name="Temperature",
            area_id=kitchen.id,
            compat_name=None,
        )
        assert migrate_legacy_entity_name(
            hass,
            ent_shared_pref.entity_id,
            ha2611_proxy_with_area,  # type: ignore[arg-type]
            "Zone 10 Temp",
            allow_device_rename=False,
        ) == (ha2611_proxy_with_area, None)
        ha2611_proxy = SimpleNamespace(
            entity_id=ent_shared_pref.entity_id,
            device_id=dev_shared.id,
            name="Zone 10 Temp",
            original_name="Temperature",
            area_id=None,
            compat_name=None,
        )
        res_ent, res_dev = migrate_legacy_entity_name(
            hass,
            ent_shared_pref.entity_id,
            ha2611_proxy,  # type: ignore[arg-type]
            "Zone 10 Temp",
            allow_device_rename=False,
        )
        assert res_ent is not None and res_ent.name == "Temp" and res_dev is None

        # 8. Subclasses overriding async_added_to_hass() without super() (MyHOMEMediaPlayer)
        #    still migrate _legacy_entity_name via _register_availability_listener()
        dev_mp = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "00:03:50:00:12:34-16-1")},
            name="Audio Zone 1",
        )
        ent_mp = ent_reg.async_get_or_create(
            "media_player",
            DOMAIN,
            "00:03:50:00:12:34-16-1",
            config_entry=entry,
            device_id=dev_mp.id,
            has_entity_name=True,
            original_name=None,
        )
        ent_mp = ent_reg.async_update_entity(ent_mp.entity_id, name="Woonkamer Audio")

        fake_gw = SimpleNamespace(
            mac="00:03:50:00:12:34",
            device_registry_id=None,
            availability_signal="myhome_avail_test",
            profile_supports_who=lambda _who: True,
        )
        mp = MyHOMEMediaPlayer(
            hass=hass,
            name="Audio Zone 1",
            entity_name=None,
            device_id="1#16",
            who="16",
            where="1",
            manufacturer="BTicino",
            model="Audio System",
            gateway=fake_gw,
        )
        mp.hass = hass
        mp.entity_id = ent_mp.entity_id
        mp.registry_entry = ent_mp
        mp.device_entry = dev_mp
        mp._legacy_entity_name = "Woonkamer Audio"
        await mp.async_added_to_hass()
        assert mp.registry_entry is not None and mp.registry_entry.name is None
        assert mp.device_entry is not None and mp.device_entry.name_by_user == "Woonkamer Audio"
        assert er.async_get_full_entity_name(hass, mp.registry_entry) == "Woonkamer Audio"

class TestPhase1GoldenPlantSampleIssue247:
    """End-to-end golden plant conformance tests using real production data from Issue #247.

    Verifies that the issue #247 plant's full 70+ device configuration
    (lights, switches, covers, climate, dry contact sensors, radar sensors, energy meters)
    loads cleanly, eliminates ghost devices, normalizes 4-digit zero-padded WHEREs,
    and updates entity states upon receiving authentic on-wire OpenWebNet bus frames.
    """

    @pytest.mark.asyncio
    async def test_golden_plant_yaml_import_and_device_cleanliness(self, hass: HomeAssistant):
        """Verify the issue #247 plant (70+ devices) initializes with zero orphaned ghost devices."""
        from homeassistant.helpers import device_registry as dr
        mac = "00:03:50:00:02:47"
        plant_yaml_path = Path(__file__).resolve().parent / "fixtures" / "plants" / "issue_247_myhomeserver1" / "myhome.yaml"
        assert plant_yaml_path.is_file(), f"Fixture plant YAML not found at {plant_yaml_path}"

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "192.0.2.1",
                CONF_PORT: 20000,
                CONF_PASSWORD: "pass",
                CONF_MAC: mac,
                CONF_SSDP_LOCATION: "http://192.0.2.1:49153/description.xml",
                CONF_SSDP_ST: "urn:schemas-upnp-org:device:Basic:1",
                CONF_DEVICE_TYPE: "urn:schemas-upnp-org:device:Basic:1",
                CONF_FRIENDLY_NAME: "MyHomeServer1",
                CONF_MANUFACTURER: "BTicino",
                CONF_MANUFACTURER_URL: "http://www.bticino.com",
                CONF_NAME: "MyHomeServer1",
                CONF_FIRMWARE: "2.0.0",
                CONF_UDN: "uuid:mhs1-issue247",
            },
            options={
                CONF_FILE_PATH: str(plant_yaml_path),
            },
            unique_id=mac,
        )
        entry.add_to_hass(hass)

        with patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        # 1. Device Registry Verification: Absolutely NO orphaned empty ghost devices
        device_registry = dr.async_get(hass)
        entity_registry = er.async_get(hass)
        entry_devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
        assert len(entry_devices) > 0, "Expected devices to be registered for the plant"

        for dev in entry_devices:
            # Skip the gateway hub device itself
            if (DOMAIN, mac) in dev.identifiers:
                continue
            # Each device must have at least one entity associated with it (no empty ghost devices)
            dev_entities = er.async_entries_for_device(entity_registry, dev.id)
            assert len(dev_entities) >= 1, (
                f"Ghost device detected with 0 entities: name={dev.name}, identifiers={dev.identifiers}"
            )
            # Verify no device identifier contains double WHO prefixes (e.g. mac-25-25-31)
            for domain_name, ident in dev.identifiers:
                assert "-25-25-" not in ident, f"Double WHO-25 prefix found in identifier: {ident}"
                # Verify no device identifier contains class suffix leaks (e.g. -moving)
                assert not ident.endswith("-moving"), f"Device class suffix leaked into identifier: {ident}"

        # 2. Entity Registry Verification: Platform entity population
        # 4-digit lighting and switches
        ent_vialetto = entity_registry.async_get("light.light_1000")
        assert ent_vialetto is not None
        assert ent_vialetto.unique_id == f"{mac}-1-1000"

        ent_presa = entity_registry.async_get("switch.switch_0910")
        assert ent_presa is not None
        assert ent_presa.unique_id in (f"{mac}-1-0910", f"{mac}-1-910")

        # Dimmable light with model F418
        ent_dimmable = entity_registry.async_get("light.light_70")
        assert ent_dimmable is not None

        # Covers with advanced model LN4661M2
        ent_cover = entity_registry.async_get("cover.cover_73")
        assert ent_cover is not None
        assert ent_cover.unique_id == f"{mac}-2-73"

        # Climate central unit 3550 and zone thermostats
        ent_cu = entity_registry.async_get("climate.climate_zone_0")
        assert ent_cu is not None

        # Dry contact binary sensors (WHO=25)
        ent_cancello = entity_registry.async_get("binary_sensor.binary_sensor_31_opening")
        assert ent_cancello is not None
        assert ent_cancello.unique_id == f"{mac}-25-31-opening"

        ent_moving = entity_registry.async_get("binary_sensor.binary_sensor_331_moving")
        assert ent_moving is not None
        assert ent_moving.unique_id == f"{mac}-25-331-moving"

        # WHO=18 energy power sensors
        ent_power = entity_registry.async_get("sensor.sensor_51_power")
        assert ent_power is not None
        assert ent_power.unique_id.startswith(f"{mac}-18-51")

        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.asyncio
    async def test_golden_plant_live_bus_event_dispatching(self, hass: HomeAssistant):
        """Verify authentic on-wire frames from Nicola's bus monitor update HA entity states."""
        from homeassistant.helpers.dispatcher import async_dispatcher_send
        from OWNd.message import OWNMessage
        mac = "00:03:50:00:02:47"
        plant_yaml_path = Path(__file__).resolve().parent / "fixtures" / "plants" / "issue_247_myhomeserver1" / "myhome.yaml"

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "192.0.2.1",
                CONF_PORT: 20000,
                CONF_PASSWORD: "pass",
                CONF_MAC: mac,
                CONF_SSDP_LOCATION: "",
                CONF_SSDP_ST: "",
                CONF_DEVICE_TYPE: "",
                CONF_FRIENDLY_NAME: "MyHomeServer1",
                CONF_MANUFACTURER: "BTicino",
                CONF_MANUFACTURER_URL: "",
                CONF_NAME: "MyHomeServer1",
                CONF_FIRMWARE: "2.0.0",
                CONF_UDN: "uuid:mhs1-issue247",
            },
            options={
                CONF_FILE_PATH: str(plant_yaml_path),
            },
            unique_id=mac,
        )
        entry.add_to_hass(hass)

        with patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"), \
             patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        handler = hass.data[DOMAIN][mac][CONF_ENTITY]
        handler._on_event_connection_state_change(True)

        # 1. 4-digit lighting frame: *1*0*1002## (Luci vialetto lontano OFF)
        msg_light_off = OWNMessage.parse("*1*0*1002##")
        async_dispatcher_send(hass, f"myhome_message_{mac}", msg_light_off)
        await hass.async_block_till_done()
        state_light = hass.states.get("light.light_1002")
        assert state_light is not None
        assert state_light.state == "off"


        # 2. 4-digit switch frame: *1*1*0910## (Prese esterne ON)
        msg_switch_on = OWNMessage.parse("*1*1*0910##")
        async_dispatcher_send(hass, f"myhome_message_{mac}", msg_switch_on)
        await hass.async_block_till_done()
        state_switch = hass.states.get("switch.switch_0910")
        assert state_switch is not None
        assert state_switch.state == "on"

        # 3. Dry contact frame: *25*31#1*31## (Cancello CLOSED / ON)
        msg_dry_closed = OWNMessage.parse("*25*31#1*31##")
        async_dispatcher_send(hass, f"myhome_message_{mac}", msg_dry_closed)
        await hass.async_block_till_done()
        state_dry = hass.states.get("binary_sensor.binary_sensor_31_opening")
        assert state_dry is not None
        assert state_dry.state == "on"

        # 4. Energy meter frame: *#18*51*113*602## (602 W active power)
        msg_energy = OWNMessage.parse("*#18*51*113*602##")
        async_dispatcher_send(hass, f"myhome_message_{mac}", msg_energy)
        await hass.async_block_till_done()
        state_energy = hass.states.get("sensor.sensor_51_power")
        assert state_energy is not None
        assert state_energy.state == "602"

        await hass.config_entries.async_unload(entry.entry_id)

