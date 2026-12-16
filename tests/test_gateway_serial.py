"""Tests for serial OpenZigBee transport runtime and serial gateway session adapters."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.const import CONF_MAC, CONF_NAME
from OWNd.exceptions import OWNNackError
from OWNd.message import OWNGatewayEvent, OWNHeatingCommand, OWNLightingEvent, OWNMessage
from OWNd.profiles import Legrand3578Profile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import (
    CONF_BAUDRATE,
    CONF_SERIAL_PORT,
    DEFAULT_BAUDRATE,
    DOMAIN,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler, who4_session, who4_stopped
from custom_components.myhome.gateway_serial import SharedSerialRuntime
from custom_components.myhome.gateway_sessions import (
    _TIER_OTHERS,
    CommandWorkerPool,
    EventSessionRunner,
    FrameScheduler,
    _classify_tier,
    _session_is_open,
)

TEST_EUI64 = "00:03:50:00:01:02:03:04"
TEST_PORT = "/dev/serial/by-id/usb-BTicino_3578-if00"


class _FakeSerialTransport:
    """Minimal AsyncSerialTransport double for SharedSerialRuntime unit tests."""

    def __init__(
        self,
        *,
        port: str,
        baudrate: int,
        log_id: str,
        logger,
        gateway,
        on_state_change,
        raw_frame_callback,
        busy_retry: bool,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.log_id = log_id
        self.gateway = gateway
        self.on_state_change = on_state_change
        self.raw_frame_callback = raw_frame_callback
        self.busy_retry = busy_retry
        self.is_connected = False
        self.last_error = None
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.connect_results: list[bool] = []
        self.send_calls: list[tuple] = []
        self.send_result: object = True
        self._listeners: list = []

    async def connect(self) -> bool:
        self.connect_calls += 1
        ok = self.connect_results.pop(0) if self.connect_results else True
        self.is_connected = ok
        return ok

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.is_connected = False

    def register_listener(self, cb):
        self._listeners.append(cb)

        def _unsub() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _unsub

    async def send(
        self,
        message,
        *,
        is_status_request: bool = False,
        timeout: float | None = None,
        raise_on_error: bool = False,
    ):
        self.send_calls.append((message, is_status_request, timeout, raise_on_error))
        return self.send_result

    def emit_message(self, msg) -> None:
        for cb in list(self._listeners):
            cb(msg)


def _make_runtime_handler() -> SimpleNamespace:
    bus_monitor = MagicMock()
    bus_monitor.record_frame = MagicMock()
    return SimpleNamespace(
        log_id=f"[MyHOME {TEST_EUI64}]",
        profile=Legrand3578Profile(),
        bus_monitor=bus_monitor,
    )


async def test_shared_serial_runtime_preflight_handoff_and_release() -> None:
    """Preflight keeps the USB port open for SerialEventAdapter without re-probing."""
    handler = _make_runtime_handler()
    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=lambda **kw: _FakeSerialTransport(**kw),
    ):
        runtime = SharedSerialRuntime(handler, TEST_PORT, DEFAULT_BAUDRATE, MagicMock())

    transport = runtime.transport
    assert isinstance(transport, _FakeSerialTransport)
    assert transport.busy_retry is True

    # Preflight test_connection opens port once and sets _preflight_held.
    res1 = await runtime.test_connection()
    assert res1 == {"Success": True, "Message": "connected"}
    assert transport.connect_calls == 1
    assert runtime._preflight_held is True
    assert runtime._refcount == 1

    # Second preflight call while already connected does not re-connect.
    res2 = await runtime.test_connection()
    assert res2 == {"Success": True, "Message": "connected"}
    assert transport.connect_calls == 1

    # SerialEventAdapter adopts the preflight connection without dropping it.
    states: list[bool] = []
    ev_adapter = runtime.create_event_session(on_state_change=states.append)
    ev_res = await ev_adapter.connect()
    assert ev_res == {"Success": True, "Message": "connected"}
    assert transport.connect_calls == 1
    assert transport.disconnect_calls == 0
    assert runtime._preflight_held is False
    assert ev_adapter.is_connected is True
    assert ev_adapter.is_session_open is True

    # Command adapter shares the open transport and increments refcount.
    cmd_adapter = runtime.create_command_session()
    assert await cmd_adapter.connect() == {"Success": True, "Message": "connected"}
    assert runtime._refcount == 2
    assert await cmd_adapter.connect() == {"Success": True, "Message": "connected"}
    assert runtime._refcount == 2
    assert cmd_adapter.is_connected is True
    assert cmd_adapter.is_session_open is True

    # Releasing command adapter leaves transport open while event adapter remains.
    await cmd_adapter.close()
    assert runtime._refcount == 1
    assert transport.disconnect_calls == 0

    # Calling close again when not held is a no-op.
    await cmd_adapter.close()
    assert runtime._refcount == 1

    # Releasing event adapter drops refcount to 0 and disconnects.
    await ev_adapter.close()
    assert runtime._refcount == 0
    assert transport.disconnect_calls == 1
    assert ev_adapter.is_session_open is False

    # Closing again when not held leaves disconnect count unchanged.
    await ev_adapter.close()
    assert transport.disconnect_calls == 1


async def test_shared_serial_runtime_preflight_drop_and_errors() -> None:
    """Dropped preflight reconnects cleanly, and failures surface last_error.reason."""
    handler = _make_runtime_handler()
    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=lambda **kw: _FakeSerialTransport(**kw),
    ):
        runtime = SharedSerialRuntime(handler, TEST_PORT, DEFAULT_BAUDRATE, MagicMock())

    transport = runtime.transport
    transport.connect_results = [False]
    transport.last_error = SimpleNamespace(reason="port_busy")
    fail_res = await runtime.test_connection()
    assert fail_res == {"Success": False, "Message": "port_busy"}

    # Simulate preflight held, then USB disconnects before event adapter connects.
    transport.connect_results = [True, True]
    assert await runtime.test_connection() == {"Success": True, "Message": "connected"}
    transport.is_connected = False
    ev_adapter = runtime.create_event_session()
    assert await ev_adapter.connect() == {"Success": True, "Message": "connected"}
    assert transport.connect_calls == 3

    # Shutdown clears everything and disconnects.
    await runtime.shutdown()
    assert runtime._refcount == 0
    assert runtime._preflight_held is False
    assert transport.disconnect_calls == 1

    # Failed event and command connects return last_error.reason or fallback.
    transport.connect_results = [False, False]
    transport.last_error = None
    assert await ev_adapter.connect() == {"Success": False, "Message": "cannot_connect"}
    cmd_adapter = runtime.create_command_session()
    transport.last_error = SimpleNamespace(reason="device_missing")
    assert await cmd_adapter.connect() == {"Success": False, "Message": "device_missing"}
    assert cmd_adapter.last_error is transport.last_error


async def test_serial_adapters_raw_frames_queue_and_reconnect(monkeypatch) -> None:
    """Raw callback records frames once; get_next dequeues, handles disconnect & reconnect."""
    handler = _make_runtime_handler()
    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=lambda **kw: _FakeSerialTransport(**kw),
    ):
        runtime = SharedSerialRuntime(handler, TEST_PORT, DEFAULT_BAUDRATE, MagicMock())

    transport = runtime.transport
    # 1-arg raw frame callback (valid ZigBee frame) + 2-arg unparseable frame
    runtime._on_raw_frame("*1*1*700123401#9##")
    runtime._on_raw_frame("tx", "*99*invalid##")
    assert len(runtime.unparsed_raw_frames) == 1
    assert runtime.unparsed_raw_frames[0] == "*99*invalid##"
    assert handler.bus_monitor.record_frame.call_count == 2
    assert handler.bus_monitor.record_frame.call_args_list[0].kwargs["direction"] == "rx"
    assert handler.bus_monitor.record_frame.call_args_list[1].kwargs["direction"] == "tx"

    states: list[bool] = []
    ev_adapter = runtime.create_event_session(on_state_change=states.append)
    await ev_adapter.connect()

    msg = OWNMessage.parse("*1*1*700123401#9##", gateway=handler.profile)
    transport.emit_message(msg)
    assert await ev_adapter.get_next() is msg

    # Transport disconnects -> state callback pushes None sentinel.
    transport.is_connected = False
    runtime._fanout_state_change(False)
    assert states == [False]
    assert await ev_adapter.get_next() is None

    # Disconnected with empty queue triggers backoff & acquire when not held.
    monkeypatch.setattr(
        "custom_components.myhome.gateway_serial.SERIAL_RECONNECT_BACKOFF_STEPS",
        (0.0,),
    )
    ev_adapter._held = False
    assert await ev_adapter.get_next() is None
    assert states == [False, True]
    assert ev_adapter._held is True

    # Closed adapter immediately returns None from get_next.
    await ev_adapter.close()
    assert await ev_adapter.get_next() is None

    # SerialCommandAdapter delegates send arguments verbatim.
    cmd_adapter = runtime.create_command_session()
    transport.send_result = [msg]
    res = await cmd_adapter.send(
        "*#1*700123401#9##", is_status_request=True, timeout=35.0, raise_on_error=True
    )
    assert res == [msg]
    assert transport.send_calls == [("*#1*700123401#9##", True, 35.0, True)]


async def test_session_is_open_and_scheduler_helpers() -> None:
    """_session_is_open checks is_session_open and FrameScheduler detects Tier 0 work."""
    assert _session_is_open(SimpleNamespace(is_session_open=False, is_connected=True)) is False
    assert _session_is_open(SimpleNamespace(is_session_open=True, is_connected=False)) is True

    assert _classify_tier({"tier_override": _TIER_OTHERS, "is_status_request": True}) == _TIER_OTHERS
    assert _classify_tier({"tier_override": _TIER_OTHERS, "is_status_request": False}) == _TIER_OTHERS

    scheduler = FrameScheduler()
    assert scheduler.has_tier0_commands() is False

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    cmd_item = {"message": "*1*1*700123401#9##", "is_status_request": False, "written": fut}
    await scheduler.put(cmd_item)
    assert scheduler.has_tier0_commands() is True

    acquired = await scheduler.acquire_next()
    assert acquired is cmd_item
    assert scheduler.has_tier0_commands() is False
    scheduler.complete_task(acquired)

    # Status request (Tier 2) does not trigger has_tier0_commands.
    status_item = {"message": "*#1*700123401#9##", "is_status_request": True, "written": fut}
    await scheduler.put(status_item)
    assert scheduler.has_tier0_commands() is False


async def test_serial_gateway_handler_and_session_pipeline(hass) -> None:
    """Serial EventSessionRunner & CommandWorkerPool share serial runtime cleanly."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: TEST_EUI64,
            CONF_NAME: "3578",
            CONF_SERIAL_PORT: TEST_PORT,
            CONF_BAUDRATE: 19200,
        },
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)

    fake_transport_holder: list[_FakeSerialTransport] = []

    def _make_transport(**kw):
        t = _FakeSerialTransport(**kw)
        fake_transport_holder.append(t)
        return t

    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=_make_transport,
    ):
        handler = MyHOMEGatewayHandler(
            hass=hass,
            config_entry=entry,
        )

    assert handler.is_serial_transport is True
    assert handler.is_zigbee_address_family is True
    assert handler.serial_runtime is not None
    assert handler.zigbee_inventory is not None
    assert handler.command_session_idle_timeout is None
    assert isinstance(handler.gateway.profile, Legrand3578Profile)

    # Profile advertising transport_type='serial' also disables idle close; TCP None uses default.
    tcp_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: "00:11:22:33:44:55", "host": "192.168.1.99", "port": 20000},
        unique_id="00:11:22:33:44:55",
    )
    tcp_entry.add_to_hass(hass)
    tcp_handler = MyHOMEGatewayHandler(hass=hass, config_entry=tcp_entry)
    tcp_handler.gateway.profile = SimpleNamespace(transport_type="serial")
    assert tcp_handler.is_serial_transport is True
    assert tcp_handler.command_session_idle_timeout is None
    tcp_handler.gateway.profile = SimpleNamespace(transport_type="tcp", command_session_idle_timeout=None)
    assert tcp_handler.command_session_idle_timeout == 15.0

    # Mock test() goes through serial_runtime.
    assert await handler.test() == {"Success": True, "Message": "connected"}

    # _process_message marks reachable ZigBee nodes live.
    handler.zigbee_inventory._data["products"]["7001234"] = {
        "addr": "7001234",
        "index": 0,
        "reachable": False,
        "last_seen": None,
        "units": {},
    }
    zb_event = OWNMessage.parse("*1*1*700123401#9##", gateway=handler.profile)
    assert isinstance(zb_event, OWNLightingEvent)
    with patch("custom_components.myhome.gateway.async_dispatcher_send"):
        await handler._process_message(zb_event)
    assert handler.zigbee_inventory.is_reachable("7001234") is True

    # EventSessionRunner creates serial event session and skips record_frame & identity probe.
    handler._request_gateway_identity = MagicMock()
    handler._on_event_connection_state_change = MagicMock()
    handler.bus_monitor.record_frame = MagicMock()
    handler._process_message = AsyncMock()
    event_runner = EventSessionRunner(handler)
    fake_ev_session = MagicMock()
    fake_ev_session.connect = AsyncMock(return_value={"Success": True, "Message": "connected"})
    fake_ev_session.is_connected = True
    fake_ev_session.close = AsyncMock()
    calls = 0

    async def _next_msg():
        nonlocal calls
        calls += 1
        if calls == 1:
            return zb_event
        event_runner._terminate_listener = True
        return None

    fake_ev_session.get_next = AsyncMock(side_effect=_next_msg)
    handler.serial_runtime.create_event_session = MagicMock(return_value=fake_ev_session)

    await event_runner._run_event_session()
    handler._request_gateway_identity.assert_not_called()
    handler.bus_monitor.record_frame.assert_not_called()
    handler._process_message.assert_awaited_once_with(zb_event)
    await handler.close_listener()


@pytest.mark.parametrize("partial_nack", [False, True])
async def test_pic18_collected_status_keeps_sending_session_on_standby_bridge(hass, partial_nack):
    """Both ACK and partial NACK replies can outlive the requesting serial session."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: TEST_EUI64, CONF_NAME: "L4686SDK", CONF_SERIAL_PORT: TEST_PORT, CONF_BAUDRATE: 115200},
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    assert handler.is_serial_transport
    handler.event_connections = 7
    handler._event_session_ready.set()
    primary = MagicMock(mac="primary", is_connected=False)
    primary._get_standby_gateway.return_value = handler
    handler._get_primary_gateway = lambda: primary
    session = MagicMock(is_session_open=True, is_connected=True, last_error=None)
    session.connect = AsyncMock(return_value={"Success": True})
    session.close = AsyncMock()
    handler.serial_runtime.create_command_session = MagicMock(return_value=session)
    frame = "*#4*1*14##"
    reply = OWNMessage.parse("*#4*1*14*0200*3##", gateway=handler.profile)

    async def send(message, is_status_request):
        assert str(message) == frame and is_status_request
        if partial_nack:
            handler.event_connections += 1
            session.last_error = OWNNackError("nack", frame=frame, responses=[reply])
            return None
        return [reply]

    session.send = send
    pool = handler._command_pool
    # Serial entries are standalone by default. Exercise the bridge explicitly.
    with (
        patch.object(MyHOMEGatewayHandler, "is_standby", new_callable=PropertyMock, return_value=True),
        patch("custom_components.myhome.gateway.async_dispatcher_send") as dispatch,
    ):
        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            before = time.monotonic()
            written = await pool.send_status_request(OWNHeatingCommand(frame))
            await asyncio.wait_for(asyncio.wait([written]), 2)
            assert written.cancelled() == partial_nack
            assert written._collected_responses == [reply]
            dispatch.assert_any_call(hass, f"myhome_message_{handler.mac}", reply)
            dispatch.assert_any_call(hass, "myhome_message_primary", reply)
            assert reply._source_gateway is handler and reply._from_status_request is True
            assert reply._status_request_frame == frame and reply._status_request_session == 7
            assert before <= reply._status_request_at <= time.monotonic()
            source = who4_session(primary, reply)
            assert source == (handler, 7) and who4_stopped(source) == partial_nack
            handler.event_connections = 8
            assert who4_stopped(who4_session(primary, reply))
        finally:
            pool.close()
            await asyncio.wait_for(worker, 2)
    await handler.close_listener()


async def test_serial_command_worker_dispatch_and_busy_nack(hass) -> None:
    """CommandWorkerPool on serial skips BusMonitor RX/TX, passes timeout, and sets busy_nack."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: TEST_EUI64, CONF_SERIAL_PORT: TEST_PORT, CONF_BAUDRATE: 19200},
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=lambda **kw: _FakeSerialTransport(**kw),
    ):
        handler = MyHOMEGatewayHandler(
            hass=hass,
            config_entry=entry,
        )

    handler.bus_monitor.record_frame = MagicMock()
    handler._handle_gateway_diagnostics = MagicMock()
    handler._bridge_to_primary = MagicMock()
    handler.zigbee_inventory._data["products"]["7001234"] = {
        "addr": "7001234",
        "index": 0,
        "reachable": False,
        "last_seen": None,
        "units": {},
    }

    fake_cmd_session = MagicMock()
    fake_cmd_session.connect = AsyncMock(return_value={"Success": True, "Message": "connected"})
    fake_cmd_session.is_session_open = True
    fake_cmd_session.is_connected = True
    fake_cmd_session.close = AsyncMock()
    fake_cmd_session.last_error = None

    dim67 = OWNMessage.parse("*#13**67*3##", gateway=handler.profile)
    zb_light = OWNMessage.parse("*1*1*700123401#9##", gateway=handler.profile)
    assert isinstance(dim67, OWNGatewayEvent)

    send_outcomes: list[object] = [
        [dim67, zb_light, "raw-unparsed"],
        None,
    ]

    async def _fake_send(message, is_status_request=False, **kwargs):
        out = send_outcomes.pop(0)
        if out is None:
            fake_cmd_session.last_error = SimpleNamespace(reason="busy_nack", busy=True)
        return out

    fake_cmd_session.send = AsyncMock(side_effect=_fake_send)
    handler.serial_runtime.create_command_session = MagicMock(return_value=fake_cmd_session)

    ready_event = asyncio.Event()
    ready_event.set()
    pool = CommandWorkerPool(handler, event_session_ready=ready_event)
    handler._command_pool = pool
    # command_session_idle_timeout=None triggers direct send_buffer acquire without wait_for.
    assert pool.command_session_idle_timeout is None

    dispatched: list = []
    with patch(
        "custom_components.myhome.gateway.async_dispatcher_send",
        side_effect=lambda _hass, _sig, msg: dispatched.append(msg),
    ):
        worker_task = asyncio.create_task(pool.sending_loop(0))

        loop = asyncio.get_running_loop()
        fut1 = loop.create_future()
        await handler.send_buffer.put(
            {
                "message": "*#13**67##",
                "is_status_request": True,
                "tier_override": _TIER_OTHERS,
                "timeout": 35.0,
                "written": fut1,
            }
        )
        await fut1
        assert getattr(fut1, "_collected_responses", None) == [dim67, zb_light, "raw-unparsed"]
        assert fut1._cmd_latency_ms >= 0
        assert fake_cmd_session.send.call_args.kwargs["timeout"] == 35.0
        # Serial worker never double-records frames into BusMonitor.
        handler.bus_monitor.record_frame.assert_not_called()
        handler._handle_gateway_diagnostics.assert_called_once_with(dim67)
        assert handler.zigbee_inventory.is_reachable("7001234") is True
        assert dim67 in dispatched and zb_light in dispatched

        # Second command gets busy_nack -> sets _gateway_nack and _gateway_busy, cancels fut2.
        fut2 = loop.create_future()
        await handler.send_buffer.put(
            {
                "message": "*#13**66*0##",
                "is_status_request": True,
                "tier_override": _TIER_OTHERS,
                "written": fut2,
            }
        )
        with pytest.raises(asyncio.CancelledError):
            await fut2
        assert getattr(fut2, "_gateway_nack", False) is True
        assert getattr(fut2, "_gateway_busy", False) is True
        assert fut2._cmd_latency_ms >= 0
        assert "timeout" not in fake_cmd_session.send.call_args.kwargs

        # ZigBee handler bypasses TCP desync backoff and dimension-where claim.
        pool._in_flight_messages.append("*#1*700123401#9*5##")
        assert pool.claim_in_flight_dimension_where(1, 5) is None
        pool._pause_status_after_desync()
        assert pool.send_buffer._status_resume_at == 0.0

        pool.close()
        await worker_task
    await handler.close_listener()


async def test_serial_command_worker_nack_responses_and_unicast_watchdog_hook(
    hass,
) -> None:
    """CommandWorkerPool copies NACK responses onto written future and arms ZigBee unicast watchdog."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: TEST_EUI64, CONF_SERIAL_PORT: TEST_PORT, CONF_BAUDRATE: 19200},
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=lambda **kw: _FakeSerialTransport(**kw),
    ):
        handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)

    assert handler.zigbee_inventory is not None
    offline_ev = OWNMessage.parse("*#13*700123400#9*66*2##", gateway=handler.profile)
    tx_cmd = OWNMessage.parse("*1*0*700123401#9##", gateway=handler.profile)

    fake_cmd_session = MagicMock()
    fake_cmd_session.is_session_open = True
    fake_cmd_session.close = AsyncMock()
    call_idx = 0

    async def _send_side_effect(message, *, is_status_request=False, timeout=None):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            fake_cmd_session.last_error = SimpleNamespace(
                reason="nack", busy=False, responses=[offline_ev]
            )
            return None
        fake_cmd_session.last_error = None
        return True

    fake_cmd_session.connect = AsyncMock(
        return_value={"Success": True, "Message": "connected"}
    )
    fake_cmd_session.is_connected = True
    fake_cmd_session.send = AsyncMock(side_effect=_send_side_effect)
    assert handler.serial_runtime is not None
    handler.serial_runtime.create_command_session = MagicMock(
        return_value=fake_cmd_session
    )
    pool = handler._command_pool
    pool._event_session_ready.set()

    with patch.object(
        handler.zigbee_inventory, "note_unicast_command_sent"
    ) as spy_note:
        worker = asyncio.create_task(pool.sending_loop(0))
        loop = asyncio.get_running_loop()

        fut_nack = loop.create_future()
        await handler.send_buffer.put(
            {
                "message": "*#13**66*2##",
                "is_status_request": True,
                "tier_override": _TIER_OTHERS,
                "written": fut_nack,
            }
        )
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(fut_nack, timeout=2.0)
        assert getattr(fut_nack, "_gateway_nack", False) is True
        assert getattr(fut_nack, "_collected_responses", None) == [offline_ev]

        fut_tx = loop.create_future()
        await handler.send_buffer.put(
            {
                "message": tx_cmd,
                "is_status_request": False,
                "written": fut_tx,
            }
        )
        await asyncio.wait_for(fut_tx, timeout=2.0)
        spy_note.assert_called_once()
        assert spy_note.call_args.args[0] is tx_cmd

        pool.close()
        await asyncio.wait_for(worker, timeout=2.0)
    await handler.close_listener()

    # Real AsyncSerialTransport constructor receives auto_restore_supervisor=False and reconnect=False
    real_rt = SharedSerialRuntime(handler, TEST_PORT, DEFAULT_BAUDRATE, MagicMock())
    assert real_rt.transport._auto_restore_supervisor is False
    assert real_rt.transport._reconnect is False


async def test_serial_reconnect_refcount_integrity_and_backoff(
    monkeypatch,
) -> None:
    """Serial adapters preserve refcounts, apply bounded backoff, and recover cleanly."""
    sleep_delays: list[float] = []

    async def _fake_backoff(_self, delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(
        "custom_components.myhome.gateway_serial.SerialEventAdapter._wait_reconnect_backoff",
        _fake_backoff,
    )
    handler = _make_runtime_handler()
    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=lambda **kw: _FakeSerialTransport(**kw),
    ):
        runtime = SharedSerialRuntime(handler, TEST_PORT, DEFAULT_BAUDRATE, MagicMock())

    transport = runtime.transport
    assert isinstance(transport, _FakeSerialTransport)

    # Preflight succeeds, then drops, then second test_connection() fails -> clears _preflight_held & refcount.
    assert await runtime.test_connection() == {"Success": True, "Message": "connected"}
    assert runtime._preflight_held is True and runtime._refcount == 1
    transport.is_connected = False
    transport.connect_results = [False]
    assert await runtime.test_connection() == {"Success": False, "Message": "cannot_connect"}
    assert runtime._preflight_held is False and runtime._refcount == 0

    # Connect event adapter WITHOUT on_state_change callback -> still registers _handle_state for None sentinel!
    ev_no_cb = runtime.create_event_session(on_state_change=None)
    assert await ev_no_cb.connect() == {"Success": True, "Message": "connected"}
    transport.is_connected = False
    runtime._fanout_state_change(False)
    assert await ev_no_cb.get_next() is None
    await ev_no_cb.close()
    assert runtime._refcount == 0

    # Connect both ev_adapter and cmd_adapter (_refcount == 2).
    states: list[bool] = []
    ev_adapter = runtime.create_event_session(on_state_change=states.append)
    cmd_adapter = runtime.create_command_session()
    assert await ev_adapter.connect() == {"Success": True, "Message": "connected"}
    assert await cmd_adapter.connect() == {"Success": True, "Message": "connected"}
    assert runtime._refcount == 2
    # Re-calling ev_adapter.connect() while already held keeps _refcount == 2.
    assert await ev_adapter.connect() == {"Success": True, "Message": "connected"}
    assert runtime._refcount == 2

    # Simulate USB unplug: single-attempt backoff in SerialEventAdapter.get_next()
    transport.is_connected = False
    runtime._fanout_state_change(False)
    assert await ev_adapter.get_next() is None
    assert states == [False]

    transport.last_error = SimpleNamespace(reason="connection_lost")
    transport.connect_results = [False, False, False, False]

    # Failed cmd_adapter.connect() preserves refcount; unheld cmd_adapter does not leak refcount.
    assert await cmd_adapter.connect() == {"Success": False, "Message": "connection_lost"}
    unheld_cmd = runtime.create_command_session()
    assert await unheld_cmd.connect() == {"Success": False, "Message": "connection_lost"}
    assert cmd_adapter._held is True
    assert unheld_cmd._held is False
    assert runtime._refcount == 2

    # Two failed reconnect cycles in get_next() step through 1.0s -> 2.0s backoff.
    assert await ev_adapter.get_next() is None
    assert await ev_adapter.get_next() is None
    assert sleep_delays == [1.0, 2.0]
    assert runtime._refcount == 2

    # Next get_next() sleeps 4.0s, reconnects cleanly, resets backoff, and fires True ONCE!
    orig_connect = transport.connect

    async def _connect_with_fanout() -> bool:
        ok = await orig_connect()
        if ok:
            runtime._fanout_state_change(True)
        return ok

    transport.connect = _connect_with_fanout  # type: ignore[method-assign]
    assert await ev_adapter.get_next() is None
    assert sleep_delays == [1.0, 2.0, 4.0]
    assert transport.is_connected is True
    assert states == [False, True]  # fired ONCE, never duplicated!
    assert runtime._refcount == 2
    assert await cmd_adapter.connect() == {"Success": True, "Message": "connected"}
    assert runtime._refcount == 2

    await cmd_adapter.close()
    assert runtime._refcount == 1
    await ev_adapter.close()
    assert runtime._refcount == 0


async def test_serial_firmware_sync_identity_protection_setup_cleanup_and_events(
    hass,
) -> None:
    """P0-4, P1-3 & lifecycle: firmware sync, addressed DIM 16 / DIM 15 protection, setup cleanup, and events."""
    from homeassistant.exceptions import ConfigEntryNotReady
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import issue_registry as ir

    from custom_components.myhome.config_flow import MyhomeFlowHandler
    from custom_components.myhome.const import CONF_FIRMWARE, IDENTIFICATION_SERIAL

    # 1. Setup failure on test() returning None /port_busy / mid-setup error cleans up zigbee_inventory & port
    fail_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: TEST_EUI64,
            CONF_NAME: "Legrand 3578",
            CONF_SERIAL_PORT: "/dev/serial/by-id/usb-BTicino_3578_SECRET-if00",
            CONF_BAUDRATE: DEFAULT_BAUDRATE,
            CONF_FIRMWARE: "1.2.0",
            "model_source": IDENTIFICATION_SERIAL,
        },
        unique_id=TEST_EUI64,
    )
    fail_entry.add_to_hass(hass)

    created_transports: list[_FakeSerialTransport] = []

    def _build_fail_transport(**kw):
        t = _FakeSerialTransport(**kw)
        t.connect_results = [False]
        t.last_error = SimpleNamespace(reason="port_busy")
        created_transports.append(t)
        return t

    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=_build_fail_transport,
    ):
        assert await hass.config_entries.async_setup(fail_entry.entry_id) is False
        await hass.async_block_till_done()

    # No zombie dispatcher listener left on hass after ConfigEntryNotReady!
    assert not hass.data.get("dispatcher", {}).get(f"myhome_message_{TEST_EUI64}")
    await hass.config_entries.async_unload(fail_entry.entry_id)

    # Mid-setup exception AFTER test() succeeded releases exclusive serial port & cancels workers.
    mid_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: "00:03:50:00:01:02:03:99",
            CONF_NAME: "Legrand 3578",
            CONF_SERIAL_PORT: "/dev/serial/by-id/usb-BTicino_3578_SECRET-if00",
            CONF_BAUDRATE: DEFAULT_BAUDRATE,
            CONF_FIRMWARE: "1.2.0",
            "model_source": IDENTIFICATION_SERIAL,
        },
        unique_id="00:03:50:00:01:02:03:99",
    )
    mid_entry.add_to_hass(hass)
    mid_transports: list[_FakeSerialTransport] = []

    def _build_ok_transport(**kw):
        t = _FakeSerialTransport(**kw)
        t.firmware_version = "1.2.4"  # type: ignore[attr-defined]
        mid_transports.append(t)
        return t

    hold_workers = asyncio.Event()

    async def _park_worker(*_args) -> None:
        await hold_workers.wait()

    with (
        patch(
            "custom_components.myhome.gateway_serial.AsyncSerialTransport",
            side_effect=_build_ok_transport,
        ),
        patch.object(MyHOMEGatewayHandler, "listening_loop", side_effect=_park_worker),
        patch.object(MyHOMEGatewayHandler, "sending_loop", side_effect=_park_worker),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=ConfigEntryNotReady("boom"),
        ),
    ):
        assert await hass.config_entries.async_setup(mid_entry.entry_id) is False
        await hass.async_block_till_done()

    assert mid_transports[0].disconnect_calls >= 1
    assert mid_entry.data[CONF_FIRMWARE] == "1.2.4"
    assert not hass.data.get("dispatcher", {}).get("myhome_message_00:03:50:00:01:02:03:99")
    await hass.config_entries.async_unload(mid_entry.entry_id)

    # Also verify _async_cleanup_failed_setup expose_manager stop + conftest._ha_constraint_args
    from custom_components.myhome import _async_cleanup_failed_setup
    from tests.conftest import _ha_constraint_args

    stop_mock = AsyncMock()
    await _async_cleanup_failed_setup(
        hass,
        mid_entry,  # type: ignore[arg-type]
        SimpleNamespace(
            listening_worker=None,
            sending_workers=[],
            close_listener=AsyncMock(),
        ),  # type: ignore[arg-type]
        SimpleNamespace(expose_manager=SimpleNamespace(async_stop=stop_mock)),  # type: ignore[arg-type]
    )
    stop_mock.assert_awaited_once()
    with patch("os.path.isfile", return_value=True):
        assert _ha_constraint_args()[0] == "-c"
    with patch("os.path.isfile", return_value=False):
        assert _ha_constraint_args() == []

    # 2. P0-4 & P1-3 on live handler: firmware sync, addressed DIM 16 ignore, DIM 15 ignore, reconnect refresh
    handler = MyHOMEGatewayHandler(
        hass=hass,
        config_entry=fail_entry,
        generate_events=True,
    )
    dev_reg = dr.async_get(hass)
    gw_dev = dev_reg.async_get_or_create(
        config_entry_id=fail_entry.entry_id,
        connections={(dr.CONNECTION_ZIGBEE, TEST_EUI64)},
        identifiers={(DOMAIN, TEST_EUI64)},
        name="3578",
        sw_version="1.2.0",
    )
    handler.device_registry_id = gw_dev.id

    assert handler.identification_source == IDENTIFICATION_SERIAL
    assert handler._identity_evidence().technical_source == IDENTIFICATION_SERIAL

    # Fallback identification_source when model_source key is absent on serial entry
    no_src_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: TEST_EUI64, CONF_SERIAL_PORT: TEST_PORT},
        unique_id="other",
    )
    handler_nosrc = MyHOMEGatewayHandler(hass=hass, config_entry=no_src_entry)
    assert handler_nosrc.identification_source == IDENTIFICATION_SERIAL
    await handler_nosrc.close_listener()

    # Sync firmware from transport on connect + reconnect triggers schedule_background_refresh
    assert handler.serial_runtime is not None
    handler.serial_runtime.transport._firmware_version = "1.2.5"
    handler._initial_discovery_done.set()
    with patch.object(
        handler.zigbee_inventory, "schedule_background_refresh"
    ) as spy_refresh:
        handler._on_event_connection_state_change(True)
    spy_refresh.assert_called_once()
    assert handler.gateway.firmware == "1.2.5"
    assert fail_entry.data[CONF_FIRMWARE] == "1.2.5"
    updated_gw_dev = dev_reg.async_get(gw_dev.id)
    assert updated_gw_dev is not None and updated_gw_dev.sw_version == "1.2.5"

    # Addressed product WHO 13 DIM 16 (*#13*700559600#9*16*9*9*9##) MUST NOT overwrite coordinator fw!
    prod_fw = OWNMessage.parse("*#13*700559600#9*16*9*9*9##", gateway=handler.profile)
    handler._handle_gateway_diagnostics(prod_fw)
    assert handler.gateway.firmware == "1.2.5"

    # Coordinator WHO 13 DIM 15 (*#13**15*61##) records code without raising unknown_model issue
    dim15 = OWNMessage.parse("*#13**15*61##", gateway=handler.profile)
    handler._handle_gateway_diagnostics(dim15)
    assert handler._who13["code"] == "61"
    assert not ir.async_get(hass).issues

    # _apply_model on serial gateway preserves redacted serial log_id
    handler._apply_model("BTicino 3578")
    assert "SECRET" not in handler.log_id
    assert "**REDACTED**" in handler.log_id

    # 3. Serial events (myhome_message_event & myhome_group_automation_event & ZigBee unit-broadcast resync)
    bus_events: list = []
    auto_events: list = []
    unsub_msg = hass.bus.async_listen("myhome_message_event", lambda e: bus_events.append(e.data))
    unsub_auto = hass.bus.async_listen("myhome_group_automation_event", lambda e: auto_events.append(e.data))
    try:
        shutter_ev = OWNMessage.parse("*2*1*#5#9##", gateway=handler.profile)
        await handler._process_message(shutter_ev)
        await handler._event_dispatcher.process_message("raw_non_own")
        await hass.async_block_till_done()
    finally:
        unsub_msg()
        unsub_auto()

    assert len(bus_events) == 2
    assert bus_events[0]["gateway"] != "None" and "SECRET" not in bus_events[0]["gateway"]
    assert bus_events[1]["gateway"] != "None"
    assert len(auto_events) == 1
    assert auto_events[0]["where"] == "#5#9"

    # ZigBee unit-broadcast *1*1*0#01#9## schedules resync ONLY for unit-01 lights (not unit-02)
    assert handler.zigbee_inventory is not None
    handler.zigbee_inventory._data["products"]["7001111"] = {
        "addr": "7001111",
        "index": 0,
        "reachable": True,
        "last_seen": None,
        "units": {
            "01": {"unit": "01", "where": "700111101#9", "who": 1, "dev_id": 256, "model": "Sw"},
            "02": {"unit": "02", "where": "700111102#9", "who": 1, "dev_id": 256, "model": "Sw"},
        },
    }
    bcast_u01 = OWNMessage.parse("*1*1*0#01#9##", gateway=handler.profile)
    await handler._process_message(bcast_u01)
    assert "700111101#9" in handler._resync_timers
    assert "700111102#9" not in handler._resync_timers
    assert "0#01#9" not in [w for _, w, _ in handler._recent_ptp]

    # 4. Reauth step cancels throwaway handler's zigbee_inventory subscription
    flow = MyhomeFlowHandler()
    flow.hass = hass
    flow.context = {"entry_id": fail_entry.entry_id}
    await handler.close_listener()
    reauth_res = await flow.async_step_reauth(dict(fail_entry.data))
    assert reauth_res["step_id"] == "password"
    assert not hass.data.get("dispatcher", {}).get(f"myhome_message_{TEST_EUI64}")


