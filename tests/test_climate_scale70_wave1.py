"""WHO 4 gateway capabilities, serial sweeps and direct thermostat writes."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate.const import HVACMode
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from OWNd.message import OWNCommand, OWNEvent
from OWNd.transport import serial
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import gateway
from custom_components.myhome.const import CONF_BAUDRATE, CONF_SERIAL_PORT, DOMAIN
from custom_components.myhome.gateway import (
    ALL_ACTUATORS_REQUEST,
    CENTRAL_STATUS_REQUEST,
    MyHOMEGatewayHandler,
    four_zone_topology,
)
from custom_components.myhome.gateway_events import ambiguous_central_report
from tests.test_climate_wave2b import _make_zone
from tests.test_crew_central_season_restore import _entity_base_init as _entity_base_init
from tests.test_startup_requests_per_firmware import MAC, _handler, _zone


@pytest.mark.parametrize(
    ("model", "firmware", "fan_refused", "direct_refused", "four_zone"),
    [
        ("H4684", None, True, True, False),
        ("H4684", "invalid", True, True, False),
        ("H/L4684", "020054", True, True, False),
        ("H4684", "5.99.99", True, True, False),
        ("H4684", "060000", False, None, None),
        ("H4684", "6.0.11", False, None, None),
        ("F454", None, False, None, None),
        ("F454", "1.0", False, None, None),
        ("F454", "1.0.34", False, True, None),
        ("F454", "2.0.0", False, False, None),
        ("F454", "020051", False, False, None),
        ("MH200", None, True, True, False),
        ("Generic", "2.0.1", None, None, None),
        ("F460", None, None, None, None),
        *[(m, None, False, True, None) for m in ("F453", "F453AV", "MH200N", "L4686SDK")],
        *[(m, None, False, False, None) for m in (
            "3488", "F450", "F455", "F459", "F461", "MH201", "MH202", "MyHomeServer1"
        )],
    ],
)
def test_local_capabilities(hass, model, firmware, fan_refused, direct_refused, four_zone):
    """Use a profile without flags to exercise the local matrix on both OWNd versions."""
    handler = _handler(hass, model)
    handler.gateway.firmware = firmware
    handler.gateway.profile = SimpleNamespace(model_name=model)
    assert handler.fan_speed_request_refused is fan_refused
    assert handler.fan_speed_write_refused is fan_refused
    assert handler.direct_zone_write_refused is direct_refused
    assert handler.supports_four_zone_central is four_zone


async def test_receiving_source_and_serving_target_are_independent(hass):
    primary = _handler(hass, "F461")
    legacy = _handler(hass, "H4684")
    legacy.gateway.profile = SimpleNamespace(model_name="H4684", supports_four_zone_central=None)
    primary.send = AsyncMock()
    primary.send_status_request = AsyncMock()
    four_zone_topology(primary).masters.add((None, "1"))
    report = OWNEvent.parse("*4*1103*#0##")
    report._source_gateway = legacy
    with patch.object(legacy, "_who4_target", return_value=primary):
        assert ambiguous_central_report(primary, report)
        assert not legacy.fan_speed_request_refused
    report._source_gateway = primary
    with patch.object(primary, "_who4_target", return_value=legacy):
        assert not ambiguous_central_report(primary, report)
        assert primary.unanswered_zone_read_is_cheap is False
        assert primary.fan_speed_request_refused is True
        assert primary.direct_zone_write_refused is True
        for address in ("#0", "#0#1"):
            entity = _make_zone(primary, address, central=True)
            await entity._async_dispatch_zone_polls()
            with pytest.raises(ServiceValidationError) as err:
                await entity.async_set_hvac_mode(HVACMode.OFF)
            assert err.value.translation_key == "central_address_collapsed"
        primary.send.assert_not_awaited()
        primary.send_status_request.assert_not_awaited()
        legacy.profile.supports_four_zone_central = True
        assert primary.supports_four_zone_central is True
        report._source_gateway = legacy
        assert not ambiguous_central_report(primary, report)


async def test_pic18_local_pump_fan_and_actuator_forms(hass, fast_bus_pacing, monkeypatch):
    handler = _handler(hass, "L4686SDK")
    primary = _handler(hass, "F461")
    with patch.object(primary, "_who4_target", return_value=handler):
        assert not primary.unanswered_zone_read_is_cheap
        assert not primary.supports_zone_status
    assert not handler.supports_zone_status
    assert handler.zone_actuator_request_refused
    assert not handler.actuator_form_request_refused
    assert not handler.pump_actuator_request_refused
    assert handler.interface_zone_request_refused
    handler.send_status_request = AsyncMock()
    handler.send = AsyncMock()
    handler._initial_discovery_done.set()
    monkeypatch.setattr(gateway, "ZONE_REQUEST_COALESCE", 0)
    for where in ("3", "3#1", "0#1", "3#1#4#01"):
        handler.request_zone_dimension(where, 20)
    handler.request_zone_dimension("3", 11)
    await handler.wait_for_zone_requests()
    assert [str(call.args[0]) for call in handler.send_status_request.await_args_list] == [
        ALL_ACTUATORS_REQUEST, "*#4*3*11##", "*#4*0#1*20##", "*#4*3#1*20##"
    ]
    await _zone(hass, handler, fan=True).async_set_fan_mode("high")
    assert str(handler.send.await_args.args[0]) == "*#4*3*#11*3##"
    handler.gateway.profile = SimpleNamespace(model_name="L4686SDK", supports_heating_zone_status=True)
    assert handler.supports_zone_status
    handler.profile.supports_heating_zone_status = 1
    assert not handler.supports_zone_status


async def test_fan_read_and_write_profile_flags_are_independent(hass, fast_bus_pacing):
    handler = _handler(hass, "MH200")
    handler.gateway.profile = SimpleNamespace(
        model_name="MH200", fan_speed_read_refused=False, fan_speed_write_refused=None,
        direct_zone_write_refused=False,
    )
    handler.send = AsyncMock()
    handler.send_status_request = AsyncMock()
    zone = _zone(hass, handler, fan=True)
    zone._fan_coil_sides = {"heating": True, "cooling": True}
    handler._initial_discovery_done.set()
    await zone._async_send_zone_polls()
    await handler.wait_for_zone_requests()
    assert "*#4*3*11##" in [str(c.args[0]) for c in handler.send_status_request.await_args_list]
    assert handler.direct_zone_write_refused is False
    zone.handle_event(OWNEvent.parse("*#4*3*11*2##"))
    assert zone.fan_mode == "medium"
    with pytest.raises(ServiceValidationError) as err:
        await zone.async_set_fan_mode("high")
    assert err.value.translation_key == "gateway_fan_speed_write_unsupported"
    assert zone.fan_mode == "medium"
    zone._season = "heating"
    zone._fan_coil_sides["heating"] = False
    with pytest.raises(ServiceValidationError) as err:
        await zone.async_set_fan_mode("high")
    assert err.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    await zone.async_set_fan_mode("invalid")
    handler.send.assert_not_awaited()
    handler.profile.fan_speed_read_refused = 0
    handler.profile.fan_speed_write_refused = False
    assert handler.fan_speed_request_refused is True
    zone._fan_coil_sides["heating"] = True
    await zone.async_set_fan_mode("high")
    assert zone.fan_mode == "high"


async def test_late_firmware_skips_polled_and_queued_fan_reads(hass, fast_bus_pacing, monkeypatch):
    handler = _handler(hass, "H4684")
    handler.gateway.firmware = "6.0.11"
    zone = _zone(hass, handler, fan=True)
    zone._fan_coil_sides = {"heating": True, "cooling": True}
    assert zone._can_request_fan_speed()

    async def resolve(command):
        handler.gateway.firmware = "020054"

    handler.send_status_request = AsyncMock(side_effect=resolve)
    await zone._async_send_zone_polls()
    assert not zone._can_request_fan_speed()
    assert "*#4*3*11##" not in [str(c.args[0]) for c in handler.send_status_request.await_args_list]
    handler._initial_discovery_done.set()
    monkeypatch.setattr(gateway, "ZONE_REQUEST_COALESCE", 0)
    handler.send_status_request.reset_mock()
    handler.request_zone_dimension("3", 11)
    await handler.wait_for_zone_requests()
    handler.send_status_request.assert_not_awaited()
    handler.gateway.firmware = "6.0.11"
    assert zone._can_request_fan_speed()
    assert await handler.send_paced(["*#4*3*0##", "*#4*3*11##"]) == ["*#4*3*0##"]
    handler.request_zone_dimension = MagicMock()
    zone._season = "heating"
    zone._follow_season_change("cooling")
    zone._fan_coil_sides.clear()
    zone.handle_event(OWNEvent.parse("*#4*3*19*5*5##"))
    zone.handle_event(OWNEvent.parse("*#4*3*0*0220##"))
    assert not any(c.args[1] == 11 for c in handler.request_zone_dimension.call_args_list)
    zone._refresh_bus_state_complete()
    assert zone._bus_state_complete


@pytest.mark.parametrize("mode", [None, HVACMode.HEAT, HVACMode.COOL, HVACMode.AUTO, HVACMode.OFF])
async def test_direct_service_refusal_precedes_echo_and_send(hass, mode):
    handler = _handler(hass, "L4686SDK")
    handler.send = AsyncMock()
    entity = _make_zone(handler, "3", standalone=True)
    entity._effective_nominal_temperature = MagicMock(return_value=20.0)
    before = entity._write_op_seq
    with pytest.raises(HomeAssistantError) as err:
        if mode is None:
            await entity.async_set_temperature(temperature=21.5)
        else:
            await entity.async_set_hvac_mode(mode)
    assert err.value.translation_key == "gateway_direct_zone_write_unsupported"
    handler.send.assert_not_awaited()
    assert entity._write_op_seq == before
    assert entity._pending_dim12_echo is entity._setpoint_check is None


@pytest.mark.parametrize("where", ["3", "#3#1"])
async def test_explicit_and_slave_never_reroute_to_3550(hass, where):
    handler = _handler(hass, "F453AV")
    handler.has_central_unit = True
    handler.send = AsyncMock()
    zone = _make_zone(handler, where, standalone=True if where == "3" else None)
    if where != "3":
        assert zone._slave_controller == "1"
    for what in (0, 1, 102, 202, 302, 303):
        command = OWNCommand.parse(f"*4*{what}*3##")
        with pytest.raises(HomeAssistantError) as err:
            await zone._send_in_zone_form(lambda direct: command)
        assert err.value.translation_key == "gateway_direct_zone_write_unsupported"
    handler.send.assert_not_awaited()
    for frame in ("*#4*3*#11*2##", "*4*1*#0##", "*4*303*#0#1##", "*4*311*#3##"):
        await zone._send_in_zone_form(lambda direct: OWNCommand.parse(frame))
        assert str(handler.send.await_args.args[0]) == frame


async def test_learned_standalone_can_fall_back_without_sending_or_faking_nack(hass):
    handler = _handler(hass, "MH200N")
    handler.has_central_unit = True
    handler.send = AsyncMock()
    zone = _make_zone(handler, "3")
    zone._set_standalone_detected(True)
    with patch.object(zone, "_drop_refused_standalone_finding") as nack:
        await zone.async_set_temperature(temperature=21)
        nack.assert_not_called()
    assert not zone._standalone_detected
    assert [str(call.args[0]) for call in handler.send.await_args_list] == ["*#4*#3*#14*0210*3##"]


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("mismatch", "gateway_direct_zone_write_unsupported"),
        ("configured", "setpoint_not_taken_via_central"),
        ("central", "setpoint_not_taken_via_central"),
        ("asleep", None),
        ("silent", None),
        ("superseded", None),
    ],
)
async def test_readback_rechecks_transmitter_before_direct_retry(hass, scenario, error):
    primary = _handler(hass, "F461")
    primary.has_central_unit = True
    legacy = _handler(hass, "F454")
    legacy.gateway.firmware = "1.0.34"
    zone = _make_zone(primary, "3", standalone=False if scenario == "configured" else None)
    written = asyncio.get_running_loop().create_future()
    written.set_result(asyncio.get_running_loop().time())
    primary.send = AsyncMock(return_value=written)
    zone._wait_for_setpoint = AsyncMock(return_value=False)

    async def readback(check):
        primary._who4_target = MagicMock(return_value=legacy)
        if scenario == "silent":
            return None
        if scenario == "asleep":
            zone._own_off = True
            return 21.0
        if scenario == "central":
            zone._setpoint_check_by_central = True
        if scenario == "superseded":
            zone._clear_pending_dim12_echo(zone._write_op_seq)
            zone._begin_setpoint_check(23)
            zone._arm_pending_dim12_echo(23, direct=False)
        return 20.0

    zone._read_back_setpoint = readback
    if error:
        with pytest.raises(HomeAssistantError) as err:
            await zone.async_set_temperature(temperature=21)
        assert err.value.translation_key == error
    else:
        await zone.async_set_temperature(temperature=21)
    assert [str(c.args[0]) for c in primary.send.await_args_list] == ["*#4*#3*#14*0210*3##"]
    assert not zone._standalone_detected
    if scenario == "superseded":
        assert zone._setpoint_check[0] == zone._pending_dim12_echo[0] == 23
    else:
        assert zone._setpoint_check is zone._pending_dim12_echo is None


@pytest.fixture(params=["pty", "socket"])
async def serial_link(request):
    """Provide the device side of a real UART or a loopback ser2net connection."""
    if request.param == "pty":
        master, slave = os.openpty()
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        loop.add_reader(master, lambda: reader.feed_data(os.read(master, 4096)))

        async def reply(data):
            # A full 99-zone burst exceeds the Darwin PTY buffer. Let serialx
            # drain the slave while the peer writes the remainder.
            while data:
                count = await asyncio.to_thread(os.write, master, data)
                data = data[count:]

        async def uart():
            return reader, reply

        try:
            yield os.ttyname(slave), uart
        finally:
            loop.remove_reader(master)
            os.close(master)
            os.close(slave)
    else:
        peers = asyncio.Queue()
        writers = []

        def accept(reader, writer):
            writers.append(writer)

            async def reply(data):
                writer.write(data)
                await writer.drain()

            peers.put_nowait((reader, reply))

        async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            try:
                yield f"socket://127.0.0.1:{port}", peers.get
            finally:
                for writer in writers:
                    writer.close()
                    await writer.wait_closed()


def _serial_handler(hass, port):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: MAC, CONF_NAME: "L4686SDK", CONF_SERIAL_PORT: port, CONF_BAUDRATE: 115200},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    return MyHOMEGatewayHandler(hass, entry)


async def test_serial_startup_listener_precedes_sweep(hass, serial_link, monkeypatch):
    """Queue discovery before the listener starts. No pre-ACK report may be lost."""
    port, peer = serial_link
    handler = _serial_handler(hass, port)
    monkeypatch.setattr(serial, "BUSY_RETRY_DELAY", 0.01)
    monkeypatch.setattr(gateway, "BUS_QUIET_PERIOD", 0.01)
    handler._request_gateway_identity = MagicMock()
    received = asyncio.Queue()

    async def record(message):
        received.put_nowait(str(message))

    handler._process_message = record
    central = "*4*1103*#0##"
    actuators = [f"*#4*{zone}#1*20*1##" for zone in range(1, 100)]
    frames = handler._discovery_frames()
    assert [f for f in frames if f.startswith("*#4*")] == [CENTRAL_STATUS_REQUEST, ALL_ACTUATORS_REQUEST]
    # The event adapter adopts the connection left open by the preflight.
    assert (await handler.test())["Success"]
    reader, reply = await peer()
    sender = asyncio.create_task(handler.sending_loop(0))
    sweep = asyncio.create_task(handler.initial_discovery())
    await asyncio.sleep(0)
    assert not handler._event_session_ready.is_set()
    listener = asyncio.create_task(handler.listening_loop())
    try:
        async with asyncio.timeout(10):
            for frame in frames:
                assert await reader.readuntil(b"##") == frame.encode()
                assert handler._event_session_ready.is_set()
                if frame == CENTRAL_STATUS_REQUEST:
                    await reply(b"*#*6##*#*0##")
                    assert await reader.readuntil(b"##") == frame.encode()
                    await reply((central + "*#*1##" + central).encode())
                elif frame == ALL_ACTUATORS_REQUEST:
                    await reply("".join([*actuators[:49], "*#*1##", *actuators[49:], actuators[-1]]).encode())
                else:
                    await reply(b"*#*1##")
            await sweep
            assert handler.central_status_just_asked
            assert handler._all_actuators_swept_at > 0
            expected = [central, central, *actuators, actuators[-1]]
            assert [await received.get() for _ in expected] == expected
            assert received.empty()
    finally:
        for task in (sweep, sender, listener):
            task.cancel()
        await asyncio.gather(sweep, sender, listener, return_exceptions=True)
        await handler.close_listener()


async def test_serial_cancel_then_reconnect(hass, serial_link):
    """An interrupted transaction leaves the shared listener usable after a new connection."""
    port, peer = serial_link
    handler = _serial_handler(hass, port)
    runtime = handler.serial_runtime
    events = runtime.create_event_session()
    commands = runtime.create_command_session()
    try:
        async with asyncio.timeout(10):
            assert (await events.connect())["Success"]
            assert (await commands.connect())["Success"]
            reader, reply = await peer()
            pending = asyncio.create_task(commands.send(ALL_ACTUATORS_REQUEST, is_status_request=True))
            assert await reader.readuntil(b"##") == ALL_ACTUATORS_REQUEST.encode()
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            await reply(b"*#*1##*#4*99#1*20*1##")
            assert str(await events.get_next()) == "*#4*99#1*20*1##"
            await runtime.transport.disconnect()
            assert await events.get_next() is None
            assert (await events.connect())["Success"]
            assert (await commands.connect())["Success"]
            reader, reply = await peer()
            retry = asyncio.create_task(commands.send(CENTRAL_STATUS_REQUEST, is_status_request=True))
            assert await reader.readuntil(b"##") == CENTRAL_STATUS_REQUEST.encode()
            await reply(b"*#*1##*4*1103*#0##*#4*1#1*20*0##")
            assert await retry is True
            assert str(await events.get_next()) == "*4*1103*#0##"
            assert str(await events.get_next()) == "*#4*1#1*20*0##"
    finally:
        await commands.close()
        await events.close()
        await handler.close_listener()
