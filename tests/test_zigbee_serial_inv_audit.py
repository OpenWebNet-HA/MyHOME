"""Audit regression tests for MyHOME PR #956 Slice C (serial, inventory, sessions, config flow)."""
from __future__ import annotations

import asyncio
import errno
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from OWNd.message import (
    OWNAutomationCommand,
    OWNGatewayCommand,
    OWNGatewayEvent,
    OWNLightingCommand,
    OWNMessage,
)
from OWNd.profiles import Legrand3578Profile
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from serialx import SerialException

from custom_components.myhome.config_flow import _async_probe_zigbee_serial
from custom_components.myhome.const import (
    CONF_BAUDRATE,
    CONF_DIMMABLE,
    CONF_SERIAL_PORT,
    CONF_WHERE,
    DEFAULT_BAUDRATE,
    DOMAIN,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_serial import SharedSerialRuntime
from custom_components.myhome.gateway_sessions import (
    CommandWorkerPool,
    FrameScheduler,
    _wheres_overlap,
)
from custom_components.myhome.zigbee_inventory import (
    _SUPERVISOR_RETRY_DELAY_S,
    PRODUCT_INFO_TIMEOUT,
    SUPERVISOR_MIN_INTERVAL_S,
    ZIGBEE_ECHO_WATCHDOG_S,
    ZigbeeInventoryManager,
    _TierSendOutcome,
)

TEST_EUI64 = "00:03:50:00:01:02:03:04"
TEST_PORT = "/dev/serial/by-id/usb-BTicino_3578-if00"


class _InMemoryStore:
    """In-memory Store double for ZigbeeInventoryManager unit tests."""

    def __init__(self, initial=None) -> None:
        self.payload = initial
        self.saved: list = []

    async def async_load(self):
        return self.payload

    def async_delay_save(self, data_func, delay: float) -> None:
        self.saved.append((data_func(), delay))

    async def async_save(self, data) -> None:
        self.payload = data
        self.saved.append((data, 0.0))


class _FakeSerialTransport:
    """Controllable AsyncSerialTransport double for SharedSerialRuntime tests."""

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
        auto_restore_supervisor: bool = False,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.log_id = log_id
        self.logger = logger
        self.gateway = gateway
        self.on_state_change = on_state_change
        self.raw_frame_callback = raw_frame_callback
        self.busy_retry = busy_retry
        self._auto_restore_supervisor = auto_restore_supervisor
        self.is_connected = False
        self.last_error = None
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.connect_results: list[bool] = []
        self._reconnect_task: asyncio.Task[None] | None = None
        self._listeners: list = []

    async def connect(self) -> bool:
        self.connect_calls += 1
        ok = self.connect_results.pop(0) if self.connect_results else True
        self.is_connected = ok
        return ok

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.is_connected = False
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()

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
        del message, is_status_request, timeout, raise_on_error
        return True


def _make_handler(hass, *, is_connected: bool = True) -> SimpleNamespace:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: TEST_EUI64, CONF_SERIAL_PORT: TEST_PORT, CONF_NAME: "3578"},
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)
    return SimpleNamespace(
        hass=hass,
        mac=TEST_EUI64,
        firmware="1.2.3",
        log_id="[3578]",
        availability_signal=f"myhome_{TEST_EUI64}_availability",
        config_entry=entry,
        send_buffer=FrameScheduler(),
        profile=Legrand3578Profile("1.2.3"),
        is_connected=is_connected,
        _terminate_listener=False,
    )


async def test_contextless_commands_and_per_unit_watchdog_isolation(hass) -> None:
    """Critical #1 + Medium: contextless outbound WHO 1/2 commands arm per-unit watchdogs."""
    handler = _make_handler(hass)
    mgr = ZigbeeInventoryManager(
        handler,
        store=_InMemoryStore(
            {
                "eui64": TEST_EUI64,
                "firmware": "1.2.3",
                "last_scan_at": None,
                "product_count": 2,
                "products": {
                    "7003098": {
                        "addr": "7003098",
                        "index": 0,
                        "reachable": True,
                        "last_seen": None,
                        "units": {
                            "01": {
                                "unit": "01",
                                "where": "700309801#9",
                                "who": 1,
                                "dev_id": 256,
                                "model": "On/Off switch",
                            }
                        },
                    },
                    "7005596": {
                        "addr": "7005596",
                        "index": 1,
                        "reachable": True,
                        "last_seen": None,
                        "units": {
                            "01": {
                                "unit": "01",
                                "where": "700559601#9",
                                "who": 1,
                                "dev_id": 256,
                                "model": "2-unit switch",
                            },
                            "02": {
                                "unit": "02",
                                "where": "700559602#9",
                                "who": 1,
                                "dev_id": 256,
                                "model": "2-unit switch",
                            },
                        },
                    },
                },
            }
        ),
    )  # type: ignore[arg-type]
    await mgr.async_load()

    # 1. Every contextless outbound WHO 1 / WHO 2 command retains #9 and arms its unit timer.
    contextless_cmds = [
        (OWNLightingCommand.switch_on("700309801#9"), "700309801#9"),
        (OWNLightingCommand.switch_off("700309801#9"), "700309801#9"),
        (OWNLightingCommand.switch_on_timed("700309801#9", 11), "700309801#9"),
        (OWNAutomationCommand.raise_shutter("700328101#9"), "700328101#9"),
        (OWNAutomationCommand.lower_shutter("700328101#9"), "700328101#9"),
        (OWNAutomationCommand.stop_shutter("700328101#9"), "700328101#9"),
        (
            OWNAutomationCommand.set_shutter_level("700328101#9", 55, zigbee=True),
            "700328101#9",
        ),
    ]
    for cmd, expected_where in contextless_cmds:
        assert getattr(cmd, "is_zigbee", False) is False
        seq = mgr.snapshot_rx_seq(cmd)
        assert seq == 0
        mgr.note_unicast_command_sent(cmd, time.monotonic(), rx_seq_before=seq)
        assert expected_where in mgr._echo_timers
        mgr._cancel_echo_watchdog(expected_where)
        assert expected_where not in mgr._echo_timers

    # Cancelling by node address cancels all armed unit timers for that node.
    mgr.note_unicast_command_sent(
        OWNLightingCommand.switch_on("700559601#9"), time.monotonic()
    )
    mgr.note_unicast_command_sent(
        OWNLightingCommand.switch_on("700559602#9"), time.monotonic()
    )
    assert "700559601#9" in mgr._echo_timers and "700559602#9" in mgr._echo_timers
    mgr._cancel_echo_watchdog("7005596")
    assert "700559601#9" not in mgr._echo_timers and "700559602#9" not in mgr._echo_timers

    # Broadcasts and SCS frames return None from snapshot_rx_seq.
    assert mgr.snapshot_rx_seq(OWNLightingCommand.status("0#01#9")) is None
    assert mgr.snapshot_rx_seq(OWNLightingCommand.switch_on("12")) is None

    # 2. On a 2-unit switch, Unit 01's echo NEVER cancels Unit 02's watchdog or bumps Unit 02 rx_seq.
    profile = handler.profile
    cmd_u1 = OWNLightingCommand.switch_on("700559601#9")
    cmd_u2 = OWNLightingCommand.switch_on("700559602#9")
    seq_u1 = mgr.snapshot_rx_seq(cmd_u1)
    seq_u2 = mgr.snapshot_rx_seq(cmd_u2)
    t_write = time.monotonic()
    mgr.note_unicast_command_sent(cmd_u1, t_write, rx_seq_before=seq_u1)

    # Unit 01 echo arrives BEFORE note_unicast_command_sent(cmd_u2) runs -> must NOT suppress Unit 02!
    echo_u1 = OWNMessage.parse("*1*1*700559601#9##", gateway=profile)
    async_dispatcher_send(hass, f"myhome_message_{TEST_EUI64}", echo_u1)
    assert "700559601#9" not in mgr._echo_timers

    mgr.note_unicast_command_sent(cmd_u2, t_write, rx_seq_before=seq_u2)
    assert "700559602#9" in mgr._echo_timers

    # Node-level unit-00 frame (*13*32*700559600#9##) also leaves Unit 02's command watchdog armed.
    node_ind = OWNMessage.parse("*13*32*700559600#9##", gateway=profile)
    async_dispatcher_send(hass, f"myhome_message_{TEST_EUI64}", node_ind)
    assert "700559602#9" in mgr._echo_timers

    probed_frames: list[tuple[str, float]] = []

    async def _fake_probe(cmd, *, timeout=35.0):
        frame = str(cmd)
        probed_frames.append((frame, timeout))
        if frame == "*#13**66*1##":
            return _TierSendOutcome(
                True,
                False,
                False,
                False,
                [OWNMessage.parse("*#13*700559602#9*66*1*256##", gateway=profile)],
            )
        return _TierSendOutcome(True, False, False, False, [])

    with patch.object(mgr, "_send_lowest_tier", side_effect=_fake_probe):
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=ZIGBEE_ECHO_WATCHDOG_S + 0.5)
        )
        await hass.async_block_till_done()

    assert ("*#13**66*1##", PRODUCT_INFO_TIMEOUT) in probed_frames
    assert ("*#1*700559602#9##", 6.0) in probed_frames
    assert all(f != "*#1*700559601#9##" for f, _ in probed_frames)
    mgr.cancel()


async def test_forget_product_cancels_queued_written_and_blocks_inflight_resurrection(
    hass,
) -> None:
    """High #4: cancelling _send_lowest_tier withdraws written, and in-flight serial DIM 66 never resurrects."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: TEST_EUI64,
            CONF_SERIAL_PORT: TEST_PORT,
            CONF_BAUDRATE: 19200,
            CONF_NAME: "3578",
        },
        unique_id=TEST_EUI64,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=lambda **kw: _FakeSerialTransport(**kw),
    ):
        handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    handler.is_connected = True
    inv = handler.zigbee_inventory
    assert inv is not None
    profile = handler.profile

    # 1. Cancelling _send_lowest_tier while queued cancels `written` so worker drops it.
    tier0_fut = asyncio.get_running_loop().create_future()
    await handler.send_buffer.put(
        {
            "message": OWNLightingCommand.switch_on("700111101#9"),
            "is_status_request": False,
            "written": tier0_fut,
        }
    )
    # Pop Tier-0 so has_tier0_commands() is False, then let _send_lowest_tier enqueue DIM 66
    popped_t0 = await handler.send_buffer.acquire_next()
    handler.send_buffer.complete_task(popped_t0)

    send_task = asyncio.create_task(
        inv._send_lowest_tier(OWNGatewayCommand.get_product_info(0), timeout=5.0)
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    send_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await send_task
    # Withdrawn item is skipped/drained cleanly without transmitting
    assert handler.send_buffer.acquire_next is not None
    while not handler.send_buffer.empty():
        item = handler.send_buffer.get_nowait()
        assert item["written"].cancelled() is True
        handler.send_buffer.task_done()

    # 2. End-to-end serial CommandWorkerPool: already in-flight DIM 66 completing AFTER
    #    async_forget_product (both online ACK and offline NACK) MUST NOT resurrect 7005596!
    in_send_gate = asyncio.Event()
    finish_send_gate = asyncio.Event()
    wire_tx: list[str] = []
    send_idx = 0

    fake_cmd_session = MagicMock()
    fake_cmd_session.connect = AsyncMock(
        return_value={"Success": True, "Message": "connected"}
    )
    fake_cmd_session.is_session_open = True
    fake_cmd_session.is_connected = True
    fake_cmd_session.close = AsyncMock()
    fake_cmd_session.last_error = None

    async def _serial_send(message, *, is_status_request=False, timeout=None):
        del is_status_request, timeout
        nonlocal send_idx
        send_idx += 1
        frame = str(message)
        wire_tx.append(frame)
        if send_idx == 1:
            in_send_gate.set()
            await finish_send_gate.wait()
            fake_cmd_session.last_error = None
            return [OWNMessage.parse("*#13*700559601#9*66*0*256##", gateway=profile)]
        if send_idx == 2:
            # Second test: NACKed offline DIM 66 for forgotten 7005596
            fake_cmd_session.last_error = SimpleNamespace(
                reason="nack",
                busy=False,
                responses=[OWNMessage.parse("*#13*700559600#9*66*0##", gateway=profile)],
            )
            return None
        fake_cmd_session.last_error = None
        if frame == str(OWNGatewayCommand.scan_network()):
            async_dispatcher_send(
                hass,
                f"myhome_message_{TEST_EUI64}",
                OWNMessage.parse("*#13**67*1##", gateway=profile),
            )
            return True
        if frame == str(OWNGatewayCommand.get_product_info(0)):
            return [OWNMessage.parse("*#13*700559601#9*66*0*256##", gateway=profile)]
        return True

    fake_cmd_session.send = AsyncMock(side_effect=_serial_send)
    assert handler.serial_runtime is not None
    handler.serial_runtime.create_command_session = MagicMock(
        return_value=fake_cmd_session
    )
    pool: CommandWorkerPool = handler._command_pool
    pool._event_session_ready.set()

    with patch(
        "custom_components.myhome.zigbee_inventory.asyncio.sleep", new=AsyncMock()
    ):
        worker = asyncio.create_task(pool.sending_loop(0))

        # Trigger passive enrich on cold 7005596 outside a scan (_active_scan_epoch is None)
        inv._data["products"]["7005596"] = {
            "addr": "7005596",
            "index": 0,
            "reachable": True,
            "last_seen": None,
            "units": {},
        }
        inv._schedule_passive_enrich("7005596", 0)
        await asyncio.wait_for(in_send_gate.wait(), timeout=2.0)

        # User deletes 7005596 while *#13**66*0## is already in flight on the serial wire!
        await inv.async_forget_product("7005596")
        finish_send_gate.set()
        await hass.async_block_till_done()

        assert "7005596" not in inv.products
        assert "7005596" in inv._forgotten_at_epoch

        # Also test stale offline NACK response for forgotten 7005596
        stale_ep = 0
        await inv._async_passive_enrich("7005596", 0, op_epoch=stale_ep)
        await hass.async_block_till_done()
        assert "7005596" not in inv.products

        # 3. Queued scan waiting behind a boot scan captures post-delete _op_epoch inside _scan_lock
        #    and ingests DIM 66 exactly ONCE (zero double-ingestion)!
        ingest_spy_calls = 0
        orig_ingest = inv._ingest_dim66_event

        def _counting_ingest(ev, **kwargs):
            nonlocal ingest_spy_calls
            ingest_spy_calls += 1
            return orig_ingest(ev, **kwargs)

        boot_hold = asyncio.Event()
        boot_entered = asyncio.Event()

        async def _hold_boot_lock() -> None:
            async with inv._scan_lock:
                boot_entered.set()
                await boot_hold.wait()

        holder = asyncio.create_task(_hold_boot_lock())
        await boot_entered.wait()
        # Queue sweep scan BEFORE another forget bumps _op_epoch!
        queued_scan = asyncio.create_task(inv.async_run_scan())
        await asyncio.sleep(0)
        await inv.async_forget_product("7005596")
        with patch.object(inv, "_ingest_dim66_event", side_effect=_counting_ingest):
            boot_hold.set()
            await holder
            await queued_scan
            await hass.async_block_till_done()

        assert "7005596" in inv.products
        assert "7005596" not in inv._forgotten_at_epoch
        assert ingest_spy_calls == 1  # ingested ONCE, not twice!

        pool.close()
        await asyncio.wait_for(worker, timeout=2.0)
    await handler.close_listener()


async def test_serial_runtime_reconnect_handoff_unconditional_release_and_raw_redaction(
    hass,
) -> None:
    """High #5 + High #11 + Medium: preflight drop handoff, unconditional disconnect, and raw redaction."""
    bus_monitor = MagicMock()
    zb_inv_spy = SimpleNamespace(note_rf_broadcast_sent=MagicMock())
    handler = SimpleNamespace(
        log_id="[3578]",
        profile=Legrand3578Profile("1.2.3"),
        bus_monitor=bus_monitor,
        zigbee_inventory=zb_inv_spy,
    )
    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        side_effect=lambda **kw: _FakeSerialTransport(**kw),
    ):
        runtime = SharedSerialRuntime(handler, TEST_PORT, DEFAULT_BAUDRATE, MagicMock())  # type: ignore[arg-type]

    transport = runtime.transport
    assert isinstance(transport, _FakeSerialTransport)

    # 0. Preflight succeeds, drops WITHOUT _reconnect_task, and adopt_preflight reconnect fails -> refcount 0
    assert await runtime.test_connection() == {"Success": True, "Message": "connected"}
    transport.is_connected = False
    transport.connect_results = [False]
    ev_fail_preflight = runtime.create_event_session()
    assert await ev_fail_preflight.connect() == {
        "Success": False,
        "Message": "cannot_connect",
    }
    assert ev_fail_preflight._held is False
    assert runtime._refcount == 0

    # 1. Preflight succeeds, then serial drops with _reconnect_task active BEFORE ev_adapter.connect()
    assert await runtime.test_connection() == {"Success": True, "Message": "connected"}
    assert runtime._preflight_held is True and runtime._refcount == 1

    transport.is_connected = False
    transport.last_error = SimpleNamespace(reason="connection_lost")
    reconnect_gate = asyncio.Event()
    reconnect_task = asyncio.create_task(reconnect_gate.wait())
    transport._reconnect_task = reconnect_task

    states: list[bool] = []
    ev_adapter = runtime.create_event_session(on_state_change=states.append)
    res = await ev_adapter.connect()
    assert res == {"Success": False, "Message": "connection_lost"}
    # Event adapter adopted preflight reference and stays _held == True!
    assert ev_adapter._held is True
    assert runtime._preflight_held is False
    assert runtime._refcount == 1

    # Background _reconnect_task succeeds -> _handle_state(True) fires with _held == True & _refcount == 1
    transport.is_connected = True
    reconnect_gate.set()
    await reconnect_task
    runtime._fanout_state_change(True)
    assert states == [True]
    assert ev_adapter.is_session_open is True

    # Command adapter connects (_refcount == 2) and closes (_refcount == 1) without disconnecting transport!
    cmd_adapter = runtime.create_command_session()
    assert await cmd_adapter.connect() == {"Success": True, "Message": "connected"}
    assert runtime._refcount == 2
    await cmd_adapter.close()
    assert runtime._refcount == 1
    assert transport.disconnect_calls == 0
    assert ev_adapter.is_session_open is True

    # 2. Serial drops again with a new _reconnect_task; closing last adapter while disconnected
    #    MUST still call transport.disconnect() and cancel _reconnect_task!
    transport.is_connected = False
    runtime._fanout_state_change(False)
    orphan_gate = asyncio.Event()
    orphan_reconnect = asyncio.create_task(orphan_gate.wait())
    transport._reconnect_task = orphan_reconnect

    # Also verify a second non-preflight ev_adapter connecting during active _reconnect_task balances refcount
    ev_second = runtime.create_event_session()
    assert await ev_second.connect() == {"Success": False, "Message": "connection_lost"}
    assert ev_second._held is True
    assert runtime._refcount == 2
    await ev_second.close()
    assert runtime._refcount == 1
    assert not orphan_reconnect.cancelled()

    await ev_adapter.close()
    with pytest.raises(asyncio.CancelledError):
        await orphan_reconnect
    assert runtime._refcount == 0
    assert transport.disconnect_calls == 1
    assert orphan_reconnect.cancelled() is True
    transport._reconnect_task = None

    # Also exercise get_next() when disconnected
    ev_third = runtime.create_event_session()
    transport.connect_results = [False]
    assert await ev_third.connect() == {"Success": False, "Message": "connection_lost"}
    assert ev_third._held is False
    # Spurious state True while unheld is ignored
    ev_third._handle_state(True)
    assert ev_third._notified_connected is False
    transport.connect_results = [True]
    with patch("custom_components.myhome.gateway_serial.asyncio.sleep", new=AsyncMock()):
        assert await ev_third.get_next() is None
    assert ev_third._held is True
    await ev_third.close()

    # Direct runtime.acquire(adopt_preflight=False) returns bool
    transport.connect_results = [True]
    assert await runtime.acquire() is True
    assert await runtime.acquire(already_held=True) is True
    await runtime.release()

    # 3. _on_raw_frame catches ValueError/IndexError/TypeError, scrubs PII, and notes TX broadcasts
    runtime._on_raw_frame("tx", "*13*66*##")
    zb_inv_spy.note_rf_broadcast_sent.assert_called_once()

    # Malformed gateway time raises ValueError inside OWNGatewayEvent.__init__
    runtime._on_raw_frame("*#13**0*aa*00*00##")
    # Sensitive truncated/corrupted MAC & hostname & EUI-64 frames are scrubbed in unparsed_raw_frames
    runtime._on_raw_frame("garbage*#13**12*0*18*75*0*1*2*3*4")
    runtime._on_raw_frame("*#13**27*SecretHost")
    runtime._on_raw_frame("noise 00:03:50:00:01:02:03:04")

    with patch.object(OWNMessage, "parse", side_effect=TypeError("bad type")):
        runtime._on_raw_frame("*1*1*12##")

    recorded_unparsed = list(runtime.unparsed_raw_frames)
    assert "*#13**0*aa*00*00##" in recorded_unparsed
    assert any("REDACTED" in item and "18*75" not in item for item in recorded_unparsed)
    assert any("SecretHost" not in item and "REDACTED" in item for item in recorded_unparsed)
    assert all("00:03:50:00:01:02:03:04" not in item for item in recorded_unparsed)
    assert bus_monitor.record_frame.call_count == 6


async def test_verify_missing_echo_disconnect_abort_shifted_slot_and_35s_timeout(
    hass,
) -> None:
    """High #6: _verify_missing_echo never marks unreachable on disconnect and verifies reply <ADDR>."""
    handler = _make_handler(hass, is_connected=False)
    mgr = ZigbeeInventoryManager(
        handler,
        store=_InMemoryStore(
            {
                "eui64": TEST_EUI64,
                "firmware": "1.2.3",
                "last_scan_at": None,
                "product_count": 2,
                "products": {
                    "7003098": {
                        "addr": "7003098",
                        "index": 0,
                        "reachable": True,
                        "last_seen": None,
                        "units": {
                            "01": {
                                "unit": "01",
                                "where": "700309801#9",
                                "who": 1,
                                "dev_id": 256,
                                "model": "Switch",
                            }
                        },
                    }
                },
            }
        ),
    )  # type: ignore[arg-type]
    await mgr.async_load()
    profile = handler.profile

    # 1. Already disconnected before _verify_missing_echo starts -> immediate no-op
    with patch.object(mgr, "_send_lowest_tier", new=AsyncMock()) as spy_send:
        await mgr._verify_missing_echo("7003098", 1, "700309801#9")
    spy_send.assert_not_awaited()
    assert mgr.is_reachable("7003098") is True

    # 2. Disconnects mid-probe (indexed DIM 66, direct DIM 66, and unit status poll) -> never marks unreachable!
    for drop_stage in ("indexed_dim66", "direct_dim66", "before_poll", "during_poll"):
        handler.is_connected = True
        mgr.products["7003098"]["reachable"] = True
        mgr.products["7003098"]["index"] = (
            None if drop_stage == "direct_dim66" else 0
        )

        async def _drop_send(cmd, *, timeout=35.0, stage=drop_stage):
            assert timeout >= 30.0 or str(cmd).startswith("*#1*")
            frame = str(cmd)
            if stage == "indexed_dim66" and frame == "*#13**66*0##":
                handler.is_connected = False
                return _TierSendOutcome(False, True, False, False, [])
            if stage == "direct_dim66" and frame == "*#13*700309800#9*66##":
                handler.is_connected = False
                return _TierSendOutcome(False, True, False, False, [])
            if stage == "before_poll" and frame == "*#13**66*0##":
                return _TierSendOutcome(
                    True,
                    False,
                    False,
                    False,
                    [OWNMessage.parse("*#13*700309801#9*66*0*256##", gateway=profile)],
                )
            if frame == "*#1*700309801#9##":
                handler.is_connected = False
                return _TierSendOutcome(False, True, False, False, [])
            return _TierSendOutcome(True, False, False, False, [])

        orig_status = OWNLightingCommand.status

        def _maybe_drop_before_poll(where: str):
            if drop_stage == "before_poll":
                handler.is_connected = False
            return orig_status(where)

        with (
            patch.object(mgr, "_send_lowest_tier", side_effect=_drop_send),
            patch.object(OWNLightingCommand, "status", side_effect=_maybe_drop_before_poll),
        ):
            await mgr._verify_missing_echo("7003098", 1, "700309801#9")
        assert mgr.is_reachable("7003098") is True

    # 3. Shifted slot: *#13**66*0## replies with DIFFERENT node 7009999 (offline!), so 7003098
    #    clears its stale index=None, queries *#13*700309800#9*66## with >=30s timeout, and stays
    #    reachable when 7003098 answers live (or marks unreachable when direct query fails/mismatches)!
    handler.is_connected = True
    mgr.products["7003098"]["index"] = 0
    seen_calls: list[tuple[str, float]] = []
    direct_mode = "live"

    async def _shifted_slot_send(cmd, *, timeout=35.0):
        frame = str(cmd)
        seen_calls.append((frame, timeout))
        if frame == "*#13**66*0##":
            return _TierSendOutcome(
                False,
                False,
                True,
                False,
                [OWNMessage.parse("*#13*700999900#9*66*0##", gateway=profile)],
            )
        if frame == "*#13*700309800#9*66##":
            if direct_mode == "busy":
                return _TierSendOutcome(True, False, True, True, [])
            if direct_mode == "live":
                return _TierSendOutcome(
                    True,
                    False,
                    False,
                    False,
                    [OWNMessage.parse("*#13*700309801#9*66*256##", gateway=profile)],
                )
            return _TierSendOutcome(
                True,
                False,
                False,
                False,
                [OWNMessage.parse("*#13*700999901#9*66*256##", gateway=profile)],
            )
        return _TierSendOutcome(True, False, False, False, [])

    with patch.object(mgr, "_send_lowest_tier", side_effect=_shifted_slot_send):
        direct_mode = "busy"
        await mgr._verify_missing_echo("7003098", 1, "700309801#9")
        assert mgr.products["7003098"]["index"] is None
        assert mgr.is_reachable("7003098") is True

        direct_mode = "live"
        await mgr._verify_missing_echo("7003098", 1, "700309801#9")
        assert mgr.products["7003098"]["index"] is None
        assert mgr.is_reachable("7003098") is True
        assert ("*#13*700309800#9*66##", PRODUCT_INFO_TIMEOUT) in seen_calls
        assert ("*#1*700309801#9##", 6.0) in seen_calls

        direct_mode = "mismatch"
        await mgr._verify_missing_echo("7003098", 1, "700309801#9")
        assert mgr.is_reachable("7003098") is False

    mgr.cancel()


async def test_spec_timing_unindexed_dim66_shrinking_count_empty_who13_and_corrupt_load(
    hass,
) -> None:
    """Medium + Low: timing constants/pacing, index=None preservation, shrinking count, WHO 13 reset/join, corrupt storage, YAML prune, diagnostics."""
    assert _SUPERVISOR_RETRY_DELAY_S == 0.5
    assert SUPERVISOR_MIN_INTERVAL_S == 1.0

    # 1. Corrupted .storage values load safely without ValueError/TypeError
    corrupt_payload = {
        "eui64": TEST_EUI64,
        "firmware": "1.2.3",
        "last_scan_at": "2026-12-01T00:00:00+00:00",
        "product_count": "not-an-int",
        "products": {
            "7001111": {
                "addr": "7001111",
                "index": "corrupt-idx",
                "reachable": True,
                "last_seen": "2026-12-01T00:00:00+00:00",
                "units": {
                    "01": {
                        "unit": "01",
                        "where": "700111101#9",
                        "who": "bad-who",
                        "dev_id": "not-an-int",
                        "model": "Switch",
                    }
                },
            },
            "7002222": {
                "addr": "7002222",
                "index": -5,
                "reachable": True,
                "last_seen": None,
                "units": {
                    "01": {
                        "unit": "01",
                        "where": "700222201#9",
                        "who": True,
                        "dev_id": -3,
                        "model": "Control",
                    }
                },
            },
            "7003333": {
                "addr": "7003333",
                "index": True,
                "reachable": True,
                "last_seen": None,
                "units": {
                    "01": {
                        "unit": "01",
                        "where": "700333301#9",
                        "who": None,
                        "dev_id": None,
                        "model": "",
                    }
                },
            },
        },
    }
    handler = _make_handler(hass)
    mgr = ZigbeeInventoryManager(handler, store=_InMemoryStore(corrupt_payload))  # type: ignore[arg-type]
    loaded = await mgr.async_load()
    assert loaded["product_count"] == 0
    assert loaded["products"]["7001111"]["index"] is None
    assert loaded["products"]["7001111"]["units"]["01"]["dev_id"] == 0
    assert loaded["products"]["7001111"]["units"]["01"]["who"] is None
    assert loaded["products"]["7002222"]["index"] is None
    assert loaded["products"]["7003333"]["index"] is None

    # 2. Unindexed online DIM 66 preserves existing index (5 -> 5) and leaves new product index=None (never 0 or DEV_ID!)
    profile = handler.profile
    mgr.products["7005596"] = {
        "addr": "7005596",
        "index": 5,
        "reachable": True,
        "last_seen": None,
        "units": {},
    }
    unindexed_u1 = OWNMessage.parse("*#13*700559601#9*66*256##", gateway=profile)
    unindexed_u00 = OWNMessage.parse("*#13*700102900#9*66*1029##", gateway=profile)
    assert mgr._ingest_dim66_event(unindexed_u1) is True  # type: ignore[arg-type]
    assert mgr._ingest_dim66_event(unindexed_u00) is True  # type: ignore[arg-type]
    assert mgr.products["7005596"]["index"] == 5
    assert mgr.products["7001029"]["index"] is None
    assert mgr.products["7001029"]["units"]["00"]["dev_id"] == 1029

    # Already-ingested scan tag backfills fallback_index when product["index"] was None
    mgr._active_scan_id = 99
    setattr(unindexed_u00, "_zigbee_ingested_scan", (99, True))
    assert mgr._ingest_dim66_event(unindexed_u00, fallback_index=4) is True  # type: ignore[arg-type]
    assert mgr.products["7001029"]["index"] == 4
    mgr._active_scan_id = None

    # 3. as_diagnostics() and get_summary() match and include redacted eui64, index, and last_seen
    diag = mgr.as_diagnostics()
    assert diag == mgr.get_summary()
    assert diag["eui64"] == "**REDACTED**"
    assert diag["products"]["7005596"]["index"] == 5
    assert diag["products"]["7005596"]["last_seen"] is not None
    assert diag["products"]["7001111"]["index"] is None

    # 4. _prune_non_actuator_entities and seed_configured_platforms respect "{who}-{where}" YAML keys
    ent_reg = er.async_get(hass)
    yaml_light = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{TEST_EUI64}-1-700888901#9", config_entry=handler.config_entry
    )
    yaml_cover = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{TEST_EUI64}-2-700888901#9", config_entry=handler.config_entry
    )
    platforms = {
        "light": {
            "1-700888901#9": {CONF_WHERE: "700888901#9"},
            "1-700559601#9": {CONF_WHERE: "700559601#9"},
        },
        "cover": {"2-700888901#9": {CONF_WHERE: "700888901#9"}},
    }
    handler.config_entry.runtime_data = SimpleNamespace(platforms=platforms)
    mgr.products["7005596"]["units"]["01"]["dev_id"] = 258
    mgr.seed_configured_platforms(platforms)
    assert "700559601#9" not in platforms["light"]  # enriched in-place under 1-700559601#9!
    assert platforms["light"]["1-700559601#9"][CONF_DIMMABLE] is True

    mgr._prune_non_actuator_entities("700888901#9")
    assert ent_reg.async_get(yaml_light.entity_id) is not None
    assert ent_reg.async_get(yaml_cover.entity_id) is not None

    # 5. Empty-WHERE WHO 13 *13*22*##, *13*33*##, *13*34*## (both OWNGatewayEvent and OWNGatewayCommand)
    for raw_ind in ("*13*22*##", "*13*33*##"):
        parsed_ev = OWNMessage.parse(raw_ind, gateway=profile)
        assert isinstance(parsed_ev, OWNGatewayEvent)
        async_dispatcher_send(hass, f"myhome_message_{TEST_EUI64}", parsed_ev)
        assert mgr._supervisor_timer is not None
        mgr._supervisor_timer()
        mgr._supervisor_timer = None

        cmd_ind = OWNGatewayCommand(raw_ind)
        async_dispatcher_send(hass, f"myhome_message_{TEST_EUI64}", cmd_ind)
        assert mgr._supervisor_timer is not None
        mgr._supervisor_timer()
        mgr._supervisor_timer = None

    # Empty-WHERE *13*34*## and addressed OWNGatewayCommand("*13*34*700559600#9##")
    async_dispatcher_send(
        hass, f"myhome_message_{TEST_EUI64}", OWNMessage.parse("*13*34*##", gateway=profile)
    )
    assert mgr.is_reachable("7005596") is True
    async_dispatcher_send(
        hass, f"myhome_message_{TEST_EUI64}", OWNGatewayCommand("*13*34*700559600#9##")
    )
    assert mgr.is_reachable("7005596") is False

    # 6. Shrinking product_count marks cached index >= product_count unreachable,
    #    RF broadcast pacing sleeps >= 1.0s after handshake/restore,
    #    _restore_supervisor retries wait >= 1.0s, and CancelledError skips finally _restore_supervisor!
    sleep_delays: list[float] = []

    async def _record_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    mgr.products["7005596"]["reachable"] = True  # index 5 >= product_count 1 -> must become False!
    await mgr.async_forget_product("7009998")  # forgotten addr absent from scan gets pruned after scan!
    stale_tagged_ev = OWNMessage.parse("*#13*700999801#9*66*0*256##", gateway=profile)
    setattr(stale_tagged_ev, "_op_epoch", 0)
    assert mgr._ingest_dim66_event(stale_tagged_ev) is False  # type: ignore[arg-type]
    mgr.note_rf_broadcast_sent(time.monotonic() - 0.2)  # simulate handshake *13*66*## 200 ms ago

    sup_calls = 0

    async def _scan_send(cmd, *, timeout=35.0):
        del timeout
        nonlocal sup_calls
        frame = str(cmd)
        if frame == str(OWNGatewayCommand.scan_network()):
            async_dispatcher_send(
                hass,
                f"myhome_message_{TEST_EUI64}",
                OWNMessage.parse("*#13**67*1##", gateway=profile),
            )
            return _TierSendOutcome(True, False, False, False, [])
        if frame == str(OWNGatewayCommand.enable_supervisor()):
            sup_calls += 1
            if sup_calls == 1:
                # Fast NACK on attempt 1 -> retry must wait >= 1.0s!
                return _TierSendOutcome(False, False, True, False, [])
            return _TierSendOutcome(True, False, False, False, [])
        if frame == str(OWNGatewayCommand.get_product_info(0)):
            return _TierSendOutcome(
                True,
                False,
                False,
                False,
                [OWNMessage.parse("*#13*700309801#9*66*0*256##", gateway=profile)],
            )
        return _TierSendOutcome(True, False, False, False, [])

    with (
        patch("custom_components.myhome.zigbee_inventory.asyncio.sleep", side_effect=_record_sleep),
        patch.object(mgr, "_send_lowest_tier", side_effect=_scan_send),
    ):
        await mgr.async_run_scan()
        # Unknown brand-new node emitting a live WHO=1 frame triggers passive discovery
        async_dispatcher_send(
            hass,
            f"myhome_message_{TEST_EUI64}",
            OWNMessage.parse("*1*1*700987601#9##", gateway=profile),
        )
        await hass.async_block_till_done()

    assert "7009998" not in mgr._forgotten_at_epoch

    assert mgr.is_reachable("7005596") is False  # index 5 >= product_count 1 marked unreachable!
    assert any(0.5 < d <= 1.0 for d in sleep_delays)  # *13*65*## paced against handshake *13*66*##!
    assert any(d >= 1.0 for d in sleep_delays)  # *13*66*## retry paced >= 1.0 s!

    # Disconnect mid-_restore_supervisor after _pace_rf_broadcast exits cleanly
    async def _disconnect_in_sleep(_delay: float) -> None:
        handler.is_connected = False

    mgr.note_rf_broadcast_sent(time.monotonic())
    with patch(
        "custom_components.myhome.zigbee_inventory.asyncio.sleep",
        side_effect=_disconnect_in_sleep,
    ):
        await mgr._restore_supervisor()
    handler.is_connected = True

    # CancelledError inside async_run_scan MUST NOT call _restore_supervisor in finally:
    sup_on_cancel = 0

    async def _cancel_on_scan(cmd, *, timeout=35.0):
        del timeout
        nonlocal sup_on_cancel
        if str(cmd) == str(OWNGatewayCommand.scan_network()):
            raise asyncio.CancelledError
        if str(cmd) == str(OWNGatewayCommand.enable_supervisor()):
            sup_on_cancel += 1
        return _TierSendOutcome(True, False, False, False, [])

    with (
        patch("custom_components.myhome.zigbee_inventory.asyncio.sleep", new=AsyncMock()),
        patch.object(mgr, "_send_lowest_tier", side_effect=_cancel_on_scan),
        pytest.raises(asyncio.CancelledError),
    ):
        await mgr.async_run_scan()
    assert sup_on_cancel == 0

    # _drain_pending_unit_polls yields cleanly when _scan_lock is locked
    mgr._pending_unit_polls = [(1, "700309801#9")]
    async with mgr._scan_lock:
        await mgr._drain_pending_unit_polls()
    assert mgr._pending_unit_polls == [(1, "700309801#9")]
    mgr._pending_unit_polls.clear()
    mgr.cancel()


async def test_wheres_overlap_zigbee_unit00_and_config_flow_flock_contention(
    hass,
) -> None:
    """Low + Medium: _wheres_overlap handles <ADDR>00#9 and config_flow maps flock contention to port_busy."""
    # 1. _wheres_overlap for <ADDR>00#9 (product all-units)
    assert _wheres_overlap("700559600#9", "700559601#9") is True
    assert _wheres_overlap("700559602#9", "700559600#9") is True
    assert _wheres_overlap("700559600#9", "0#01#9") is True
    assert _wheres_overlap("0#02#9", "700559600#9") is True
    assert _wheres_overlap("700559600#9", "0#00#9") is True
    assert _wheres_overlap("700559600#9", "0#9") is True
    assert _wheres_overlap("700559600#9", "#5#9") is True
    assert _wheres_overlap("700559600#9", "700999901#9") is False
    assert _wheres_overlap("700559601#9", "700559602#9") is False
    assert _wheres_overlap("0#01#9", "700559602#9") is False

    # 2. config_flow._async_probe_zigbee_serial POSIX flock contention mapping
    chained_serial_exc = SerialException("could not exclusively lock port")
    chained_serial_exc.__cause__ = BlockingIOError(errno.EAGAIN, "flock busy")

    errno_serial_exc = SerialException("ebusy on serial")
    errno_serial_exc.errno = errno.EWOULDBLOCK

    cases: list[tuple[BaseException, str]] = [
        (BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"), "port_busy"),
        (OSError(errno.EAGAIN, "again"), "port_busy"),
        (OSError(errno.EWOULDBLOCK, "would block"), "port_busy"),
        (OSError(errno.EBUSY, "busy"), "port_busy"),
        (chained_serial_exc, "port_busy"),
        (errno_serial_exc, "port_busy"),
        (SerialException("generic failure"), "cannot_connect"),
        (OSError(errno.ENOENT, "missing"), "cannot_connect"),
        (TimeoutError("handshake timed out"), "cannot_connect"),
    ]
    for exc, expected_err in cases:
        fake_probe = SimpleNamespace(
            connect=AsyncMock(side_effect=exc),
            disconnect=AsyncMock(),
            ieee_address=None,
            firmware_version=None,
            last_error=None,
        )
        with patch(
            "custom_components.myhome.config_flow.AsyncSerialTransport",
            return_value=fake_probe,
        ):
            eui, fw, err_key = await _async_probe_zigbee_serial(
                hass, TEST_PORT, DEFAULT_BAUDRATE
            )
        assert (eui, fw, err_key) == (None, None, expected_err)
        fake_probe.disconnect.assert_awaited_once()
