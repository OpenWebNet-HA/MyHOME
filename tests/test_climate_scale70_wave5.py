"""Wave 5. Confirm effective setpoints on the serving WHO 4 session."""

import asyncio
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from OWNd.message import OWNHeatingCommand, OWNHeatingEvent

from custom_components.myhome import climate, gateway
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.topology import defined_callable
from tests.test_climate_actuator_status import _feed, _handler, _zone
from tests.test_climate_scale70_wave2 import _ready, _wire

TEMP = "*#4*2*0*0210##"
DIAL = "*#4*2*13##"
HEAT = "*4*1*2##"
NOMINAL = "*#4*2*14*0200*3##"
PLUS_TWO = "*#4*2*13*02##"
WRITE = "*#4*2*#14*0210*3##"


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fast_bus_pacing):
    monkeypatch.setattr(climate, "EMPTY_REPLY_SETTLE", 0.02)
    monkeypatch.setattr(gateway, "ZONE_REQUEST_COALESCE", 0)
    monkeypatch.setattr(gateway, "PACED_WRITE_TIMEOUT", 1)


def _plant(hass, model="F461"):
    handler = _ready(hass, model)
    handler.send = AsyncMock(return_value=None)
    return handler, _zone(hass, gateway=handler)


def _writes(handler):
    return [str(c.args[0]) for c in handler.send.await_args_list]


async def _uncertain(zone):
    with pytest.raises(HomeAssistantError) as err:
        await zone.async_set_temperature(temperature=23)
    assert err.value.translation_key == "local_offset_uncertain"


def _ack():
    written = asyncio.get_running_loop().create_future()
    written.set_result(1.0)
    return written


def test_offset_uncertainty_translations_cover_missing_reports():
    root = Path(climate.__file__).parent
    for filename, stale_reason in (
        ("strings", "non-numeric"), ("translations/en", "non-numeric"),
        ("translations/fr", "non numérique"), ("translations/it", "non numerico"),
        ("translations/nl", "niet-numerieke"),
    ):
        messages = json.loads((root / f"{filename}.json").read_text())["exceptions"]
        message = messages["local_offset_uncertain"]["message"]
        assert "{name}" in message and stale_reason not in message


async def test_spec_mock_and_legacy_sender_do_not_opt_in(hass):
    for handler in (MagicMock(spec=MyHOMEGatewayHandler), MagicMock()):
        handler.send = AsyncMock(return_value=None)
        handler.send_status_request = AsyncMock()
        handler.has_central_unit = False
        handler.model = "F455"
        assert defined_callable(handler, "async_read_zone_local_offset") is None
        zone = _zone(hass, gateway=handler)
        await zone.async_set_temperature(temperature=21)
        handler.send_status_request.assert_not_awaited()
        assert _writes(handler) == [WRITE] and zone._offset_read is None


@pytest.mark.parametrize(("model", "request_value"), [("MH200", 23), ("F461", float("nan")), ("F461", 50)])
async def test_invalid_command_never_admitted(hass, model, request_value):
    handler, zone = _plant(hass, model)
    with pytest.raises(HomeAssistantError):
        await zone.async_set_temperature(temperature=request_value)
    assert not _wire(handler) and not _writes(handler)
    assert zone._write_op_seq == 0


@pytest.mark.parametrize(("raw", "expected"), [("00", 230), ("02", 210), ("11", 240)])
@pytest.mark.parametrize("phase", ["early", "tail"])
async def test_first_write_matches_report_including_zero(hass, raw, expected, phase):
    handler, zone = _plant(hass)
    report = f"*#4*2*13*{raw}##"

    async def read(command):
        assert str(command) == DIAL
        assert zone._offset_read.state == "in_flight"
        if phase == "early":
            _feed(zone, report)
        else:
            asyncio.get_running_loop().call_later(0.01, _feed, zone, report)
        return _ack()

    handler.send_status_request.side_effect = read
    await zone.async_set_temperature(temperature=23)
    await zone._offset_read.task
    assert zone._offset_read.state == "resolved_numeric"
    assert _writes(handler) == [f"*#4*2*#14*{expected:04d}*3##"]
    assert zone._write_op_seq == 1
    await zone.async_set_temperature(temperature=23)
    assert _wire(handler) == [DIAL]
    handler.event_connections += 1
    handler.send_status_request.side_effect = None
    await _uncertain(zone)
    assert _wire(handler) == [DIAL, DIAL] and handler.send.await_count == 2


@pytest.mark.parametrize("result", ["bare", "wrong_zone", "stale", "exception", "other_source"])
async def test_inconclusive_results_never_fabricate_zero(hass, result):
    handler, zone = _plant(hass)

    async def read(command):
        if result == "exception":
            raise TimeoutError
        if result == "wrong_zone":
            _feed(zone, "*#4*3*13*00##")
        if result in ("stale", "other_source"):
            msg = OWNHeatingEvent(PLUS_TWO)
            if result == "stale":
                msg._status_request_session = -1
            else:
                msg._source_gateway = _ready(hass)
            zone.handle_event(msg)
        return _ack()

    handler.send_status_request.side_effect = read
    await _uncertain(zone)
    assert zone._offset_read.state == "transient_failed"
    assert not _writes(handler)
    handler.send_status_request.side_effect = lambda _: _feed(zone, PLUS_TWO)
    await zone.async_set_temperature(temperature=23)
    await zone._offset_read.task
    assert _writes(handler) == [WRITE] and _wire(handler) == [DIAL, DIAL]


@pytest.mark.parametrize("code", [4, 5, 6])
@pytest.mark.parametrize("pair", [False, True])
async def test_nonnumeric_releases_read_to_pair(hass, monkeypatch, code, pair):
    handler, zone = _plant(hass)
    _feed(zone, HEAT)
    monkeypatch.setattr(climate, "LOCAL_OFFSET_RECONCILE_TIMEOUT", 0.15)

    def send(command):
        if command.dimension == 13:
            _feed(zone, f"*#4*2*13*{code}##")
        elif pair:
            _feed(zone, NOMINAL if command.dimension == 14 else "*#4*2*12*0220*3##")
        return _ack()

    handler.send_status_request.side_effect = send
    if pair:
        await zone.async_set_temperature(temperature=23)
    else:
        await _uncertain(zone)
    await handler.wait_for_zone_requests()
    assert zone._offset_read.state == "resolved_nonnumeric"
    assert _wire(handler) == [DIAL, "*#4*2*12##", "*#4*2*14##"]
    assert _writes(handler) == ([WRITE] if pair else [])
    zone._on_zone_remove()


async def test_startup_silent_and_writer_share_one_read(hass):
    handler, zone = _plant(hass, "F459")
    _feed(zone, TEMP)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def send(command):
        if str(command) == DIAL:
            entered.set()
            await finish.wait()
            _feed(zone, PLUS_TWO)
        return _ack()

    handler.send_status_request.side_effect = send
    startup = asyncio.create_task(zone._send_zone_poll_frame(OWNHeatingCommand(DIAL)))
    await entered.wait()
    silent = asyncio.create_task(zone._poll_if_silent(0))
    write = asyncio.create_task(zone.async_set_temperature(temperature=23))
    await asyncio.sleep(0)
    assert len(zone._offset_read.waiters) == 2
    startup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await startup
    assert not zone._offset_read.task.cancelled()
    finish.set()
    await asyncio.gather(silent, write)
    assert _wire(handler).count(DIAL) == 1 and _writes(handler) == [WRITE]


async def test_last_waiter_withdraws_before_worker_dispatch(hass):
    handler = _handler(hass, "F461")
    zone = _zone(hass, gateway=handler)
    service = asyncio.create_task(zone.async_set_temperature(temperature=23))
    item = await asyncio.wait_for(handler.send_buffer.get(), 1)
    assert zone._offset_read.state == "queued" and item["guard"].pre_check()
    _feed(zone, PLUS_TWO)
    assert not zone._offset_read.reported.done()
    service.cancel()
    with pytest.raises(asyncio.CancelledError):
        await service
    await asyncio.gather(zone._offset_read.task, return_exceptions=True)
    assert item["written"].cancelled()
    assert not handler._who4_urgent and not handler._who4_paced_read_lock.locked()
    assert not zone._write_op_seq


async def test_cancel_after_dispatch_preserves_quiet_window(hass):
    handler, zone = _plant(hass)
    sent = asyncio.Event()
    reply = hass.loop.create_future()

    async def read(command):
        sent.set()
        return reply

    handler.send_status_request.side_effect = read
    task = asyncio.create_task(zone.async_set_temperature(temperature=23))
    await sent.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert handler._who4_paced_read_lock.locked() and not reply.cancelled()
    _feed(zone, PLUS_TWO)
    reply.set_result(0)
    await zone._offset_read.task
    assert not handler._who4_paced_read_lock.locked() and not _writes(handler)


async def test_writer_promotes_parked_startup_dial_read(hass):
    handler, zone = _plant(hass)
    parked, retired = asyncio.Event(), asyncio.Event()
    wait_idle = handler.wait_for_who4_discovery_idle

    async def wait():
        parked.set()
        try:
            await wait_idle()
        finally:
            retired.set()

    handler.wait_for_who4_discovery_idle = wait
    handler.send_status_request.side_effect = lambda cmd: _feed(zone, PLUS_TWO)
    release = handler.reserve_who4_discovery()
    try:
        async with handler._who4_startup_poll_lock, asyncio.timeout(2):
            startup = asyncio.create_task(zone._send_zone_poll_frame(OWNHeatingCommand(DIAL)))
            await parked.wait()
            attempt = zone._offset_read
            assert not attempt.writers and not _wire(handler)
            await zone.async_set_temperature(temperature=23)
            await startup
            assert handler._who4_discovery_active and retired.is_set()
            assert zone._offset_read is attempt and not handler._who4_urgent
            assert _wire(handler) == [DIAL] and _writes(handler) == [WRITE]
    finally:
        release()


async def test_guarded_status_refusal_while_queue_put_is_suspended(hass):
    handler = _handler(hass, "F461")
    pool = handler._command_pool
    handler.send_buffer = asyncio.Queue(maxsize=1)
    handler.send_buffer.put_nowait(None)
    guard = gateway.ZoneReadGuard(lambda: True, MagicMock(), MagicMock())
    enqueue = asyncio.create_task(handler.send_guarded_status(OWNHeatingCommand(DIAL), guard))
    await asyncio.sleep(0)
    assert not enqueue.done()
    pool.stop_after_auth_refusal()
    written = await asyncio.wait_for(enqueue, 1)
    assert written.cancelled() and written._not_written
    assert handler.send_buffer.empty() and not guard.dispatched
    await asyncio.sleep(0)
    assert written.cancel not in handler._who4_session_cleanup


async def test_priority_and_reply_budget_begin_at_dispatch(hass, monkeypatch):
    handler, zone = _plant(hass)
    monkeypatch.setattr(climate, "OFFSET_RESPONSE_TIMEOUT", 0.01)
    async with handler._who4_paced_read_lock:
        background = asyncio.create_task(_zone(hass, "3", handler)._send_zone_poll_frame(
            OWNHeatingCommand("*#4*3*0##")
        ))
        await asyncio.sleep(0)
        service = asyncio.create_task(zone.async_set_temperature(temperature=23))
        await asyncio.wait([service], timeout=0.03)
        assert not service.done() and zone._offset_read.state == "queued"
        handler.send_status_request.side_effect = lambda cmd: _feed(zone, PLUS_TWO) if str(cmd) == DIAL else None
    await asyncio.gather(service, background)
    assert _wire(handler) == [DIAL, "*#4*3*0##"] and _writes(handler) == [WRITE]


async def test_admission_timeout_withdraws_only_unstarted_work(hass, monkeypatch):
    handler, zone = _plant(hass)
    monkeypatch.setattr(climate, "OFFSET_ADMISSION_TIMEOUT", 0)
    async with handler._who4_paced_read_lock:
        await _uncertain(zone)
    await asyncio.gather(zone._offset_read.task, return_exceptions=True)
    assert not _wire(handler) and not handler._who4_urgent and not _writes(handler)


@pytest.mark.parametrize("reason", ["absent", "old", "other", "expired", "timeout"])
async def test_f455_never_speculates_without_current_probe(hass, monkeypatch, reason):
    handler, zone = _plant(hass, "F455")
    if reason == "old":
        _feed(zone, TEMP)
        handler.event_connections += 1
    elif reason == "other":
        msg = OWNHeatingEvent(TEMP)
        msg._source_gateway = _ready(hass)
        zone.handle_event(msg)
    elif reason == "timeout":
        handler._who4_probe = ("2", (handler, 0), asyncio.Event())
        monkeypatch.setattr(climate, "OFFSET_ADMISSION_TIMEOUT", 0)
    elif reason == "expired":
        _feed(zone, TEMP)
        async with handler._who4_paced_read_lock:
            task = asyncio.create_task(_uncertain(zone))
            await asyncio.sleep(0)
            handler.event_connections += 1
        await task
    await _uncertain(zone)
    _feed(zone, "*4*40*2##")
    await handler.wait_for_zone_requests()
    assert DIAL not in _wire(handler) and not _writes(handler)


@pytest.mark.parametrize("result", ["report", "ack", "unload"])
async def test_f455_join_the_actual_temperature_read(hass, result):
    handler, zone = _plant(hass, "F455")
    started, release = asyncio.Event(), asyncio.Event()

    async def read(command):
        if str(command) == "*#4*2*0##":
            started.set()
            await release.wait()
            if result == "report":
                _feed(zone, TEMP)
        elif str(command) == DIAL:
            _feed(zone, PLUS_TWO)
        return _ack()

    handler.send_status_request.side_effect = read
    probe = asyncio.create_task(handler.read_zone_temperature("2"))
    await started.wait()
    write = asyncio.create_task(_uncertain(zone) if result == "ack" else zone.async_set_temperature(temperature=23))
    await asyncio.sleep(0)
    assert not write.done() and _wire(handler) == ["*#4*2*0##"]
    if result == "unload":
        zone._on_zone_remove()
    release.set()
    await asyncio.gather(probe, write)
    if result == "report":
        await zone._offset_read.task
        assert _wire(handler) == ["*#4*2*0##", DIAL]
        assert _writes(handler) == [WRITE]
    else:
        assert _wire(handler) == ["*#4*2*0##"] and not _writes(handler)


def _worker_plant(hass, monkeypatch):
    handler = _handler(hass, "F461")
    handler._initial_discovery_done.set()
    handler.is_connected = True
    handler._event_session_ready.set()
    handler.send_buffer = asyncio.Queue()
    session = MagicMock(is_session_open=True, last_error=None)
    session.connect = AsyncMock(return_value={"Success": True})
    session.send = AsyncMock(return_value=True)
    session.close = AsyncMock()
    monkeypatch.setattr(gateway, "OWNCommandSession", MagicMock(return_value=session))
    return handler, _zone(hass, gateway=handler), session


def _sent(session):
    return [str(c.kwargs["message"]) for c in session.send.await_args_list]


@pytest.mark.parametrize("live_at_tx", [False, True])
async def test_worker_dispatches_shared_read_after_observer_pre_check(hass, monkeypatch, live_at_tx):
    handler, _, session = _worker_plant(hass, monkeypatch)
    eligible = MagicMock(return_value=True)
    guard = gateway.ZoneReadGuard(eligible, MagicMock(), MagicMock())
    handler.request_zone_dimension("2", 12, guard=guard)
    handler.request_zone_dimension("2", 12)
    async with asyncio.timeout(2):
        while handler.send_buffer.empty():
            await asyncio.sleep(0)
        guard.dispatch.assert_not_called()
        eligible.return_value = live_at_tx
        handler.send_buffer.put_nowait(None)
        await handler.sending_loop(0)
        await handler.wait_for_zone_requests()
    assert _sent(session) == ["*#4*2*12##"]
    assert guard.dispatch.call_count == int(live_at_tx)
    guard.finish.assert_called_once_with(live_at_tx)


@pytest.mark.parametrize("outcome", [
    "clean", "unverified", "busy_nack", "busy_flag", "command_timeout",
    "disconnect", "replaced", "partial", "offline",
])
async def test_worker_refusal_evidence_and_session_cache(hass, monkeypatch, outcome):
    handler, zone, session = _worker_plant(hass, monkeypatch)
    await zone.async_restore_last_state(State(zone.entity_id, "heat", {
        "temperature": 22.0, "local_offset": 2, "knob_pos": "+2",
    }))
    if outcome != "unverified":
        _feed(zone, TEMP)

    async def send(message, is_status_request):
        if not is_status_request:
            return True
        if outcome == "disconnect":
            session.is_session_open = False
        elif outcome == "offline":
            handler.is_connected = False
        elif outcome == "replaced":
            session._stream_writer = object()
        session.last_error = SimpleNamespace(
            reason=outcome if outcome in ("command_timeout", "busy_nack") else "nack",
            busy=outcome == "busy_flag",
            responses=["*#*2##"] if outcome == "partial" else [],
        )
        return None

    session.send.side_effect = send
    worker = asyncio.create_task(handler.sending_loop(0))
    handler.sending_workers.append(worker)
    try:
        if outcome == "clean":
            for _ in range(2):
                await zone.async_set_temperature(temperature=23)
                assert zone._offset_read.state == "confirmed_unsupported"
            assert _sent(session) == [DIAL, WRITE, WRITE]
            handler.event_connections += 1
            await _uncertain(zone)
            assert _sent(session) == [DIAL, WRITE, WRITE, DIAL, "*#4*2*0##"]
        else:
            await _uncertain(zone)
            assert _sent(session) == ([DIAL, "*#4*2*0##"] if outcome == "unverified" else [DIAL])
            assert not zone._write_op_seq
        assert zone._offset_read.state == "transient_failed"
    finally:
        handler.send_buffer.put_nowait(None)
        await worker


def _replacement(zone, operation):
    return {
        "temperature": lambda: zone.async_set_temperature(temperature=23),
        "mode": lambda: zone.async_set_hvac_mode(HVACMode.HEAT),
        "on": zone.async_turn_on,
        "off": zone.async_turn_off,
    }[operation]()


@pytest.mark.parametrize("when", ["queued", "reconnecting", "reconnected"])
@pytest.mark.parametrize(("operation", "expected"), [
    ("temperature", WRITE), ("mode", "*#4*2*#14*0200*1##"),
    ("on", "*#4*2*#14*0200*3##"), ("off", "*4*303*2##"),
])
async def test_worker_suppresses_stale_intent_even_after_connect(hass, monkeypatch, when, operation, expected):
    handler, zone, session = _worker_plant(hass, monkeypatch)
    _feed(zone, PLUS_TWO, NOMINAL)
    entered, release = asyncio.Event(), asyncio.Event()

    async def reconnect():
        if session.connect.await_count > 1:
            if when == "reconnected":
                session.is_session_open = True
            entered.set()
            await release.wait()
            session.is_session_open = True
        return {"Success": True}

    session.is_session_open = when == "queued"
    session.connect.side_effect = reconnect
    old = asyncio.create_task(zone.async_set_temperature(temperature=26))
    await asyncio.sleep(0)
    assert handler.send_buffer.qsize() == 1
    delivery = handler.send_buffer._queue[0]["written"]
    if when != "queued":
        worker = asyncio.create_task(handler.sending_loop(0))
        await asyncio.wait_for(entered.wait(), 1)
    assert zone._write_op_seq == 0
    assert zone._setpoint_check is zone._pending_dim12_echo is None
    replacement = asyncio.create_task(_replacement(zone, operation))
    await asyncio.sleep(0)
    assert zone._command_intent_gen == 2
    handler.send_buffer.put_nowait(None)
    if when == "queued":
        worker = asyncio.create_task(handler.sending_loop(0))
    release.set()
    await asyncio.wait_for(asyncio.gather(old, replacement, worker), 2)
    assert delivery.cancelled() and delivery._not_written
    assert _sent(session) == [expected]
    assert zone._write_op_seq == 1


@pytest.mark.parametrize("operation", ["temperature", "mode", "off", "on", "unload"])
async def test_intent_during_read(hass, operation):
    handler, zone = _plant(hass)
    _feed(zone, NOMINAL)
    sent, release = asyncio.Event(), asyncio.Event()

    async def read(command):
        sent.set()
        await release.wait()
        _feed(zone, PLUS_TWO)
        return _ack()

    handler.send_status_request.side_effect = read
    old = asyncio.create_task(zone.async_set_temperature(temperature=26))
    await sent.wait()
    if operation == "unload":
        zone._on_zone_remove()
        await old
    else:
        new = asyncio.create_task(_replacement(zone, operation))
        await asyncio.wait_for(old, 1)
    release.set()
    await zone._offset_read.task
    if operation != "unload":
        await new
    assert _wire(handler) == [DIAL]
    assert _writes(handler) == {
        "temperature": [WRITE], "mode": ["*#4*2*#14*0200*1##"],
        "on": ["*#4*2*#14*0200*3##"], "off": ["*4*303*2##"], "unload": [],
    }[operation]


async def test_70_first_writes_measured_separately(hass):
    """Count correct completion, explicit no-dial fallback, deferral and wrong nominals separately."""
    handler = _ready(hass)
    zones = {n: _zone(hass, str(n), handler) for n in range(1, 71)}
    outcomes = Counter()
    changes = {}

    def send(command):
        changes[int(str(command).split("*")[2])] = int(str(command).split("*")[4])

    def read(command):
        n = int(str(command).split("*")[2])
        if n <= 60:
            _feed(zones[n], f"*#4*{n}*13*{n % 4:02d}##")
            return _ack()
        if n <= 65:
            refused = hass.loop.create_future()
            refused._clean_refusal = refused._gateway_nack = True
            refused._written_under = (handler, handler.event_connections)
            refused.cancel()
            return refused
        return _ack()

    handler.send = AsyncMock(side_effect=send)
    handler.send_status_request.side_effect = read

    async def exercise(n, zone):
        _feed(zone, f"*#4*{n}*0*0210##")
        try:
            await zone.async_set_temperature(temperature=23)
        except HomeAssistantError as err:
            assert err.translation_key == "local_offset_uncertain"
            outcomes["deferred_or_retryable"] += 1
        else:
            if n not in changes:
                outcomes["failed"] += 1
            elif n > 65 or changes[n] != 230 - (n % 4 * 10 if n <= 60 else 0):
                outcomes["wrong_nominal_written"] += 1
            else:
                outcomes["completed_correctly" if n <= 60 else "confirmed_unsupported_fallback"] += 1

    await asyncio.gather(*(exercise(n, zone) for n, zone in zones.items()))
    assert outcomes == Counter(
        completed_correctly=60, confirmed_unsupported_fallback=5, deferred_or_retryable=5,
        failed=0, wrong_nominal_written=0,
    )
    assert len(changes) == 65 and len(_wire(handler)) == 70


@pytest.mark.parametrize("operation", ["temperature", "mode", "on"])
async def test_superseded_during_topology_never_reads_or_writes(hass, operation):
    handler, zone = _plant(hass)
    entered, release = asyncio.Event(), asyncio.Event()

    async def topology():
        if not entered.is_set():
            entered.set()
            await release.wait()

    zone._wait_for_zone_topology = topology
    first = asyncio.create_task(_replacement(zone, operation))
    await entered.wait()
    await zone.async_turn_off()
    release.set()
    await first
    assert _writes(handler) == ["*4*303*2##"] and not _wire(handler)


@pytest.mark.parametrize("phase", ["pre_retry", "send", "delivery"])
async def test_guard_direct_retry_through_delivery(hass, phase):
    handler, zone = _plant(hass)
    handler.has_central_unit = True
    zone._standalone_config = None
    _feed(zone, PLUS_TWO)
    zone._wait_for_setpoint = AsyncMock(return_value=False)

    async def readback(check):
        if phase == "pre_retry":
            _feed(zone, "*#4*2*13*01##")
        return 17.0

    async def send(command):
        if str(command) == WRITE:
            if phase == "send":
                await zone.async_turn_off()
            else:
                hass.loop.call_soon(zone._on_zone_remove)
        return _ack()

    zone._read_back_setpoint = readback
    handler.send.side_effect = send
    await zone.async_set_temperature(temperature=23)
    assert _writes(handler) == {
        "pre_retry": ["*#4*#2*#14*0210*3##"],
        "send": ["*#4*#2*#14*0210*3##", WRITE, "*4*303*#2##", "*4*303*2##"],
        "delivery": ["*#4*#2*#14*0210*3##", WRITE],
    }[phase]
    assert not zone._standalone_detected


@pytest.mark.parametrize("change", ["offset", "session", "stopped"])
async def test_worker_checks_dial_evidence_at_transmit(hass, monkeypatch, change):
    handler, zone, session = _worker_plant(hass, monkeypatch)
    _feed(zone, PLUS_TWO)
    if change == "stopped":
        handler._startup_catchup_abort.set()
        await _uncertain(zone)
    else:
        task = asyncio.create_task(_uncertain(zone))
        await asyncio.sleep(0)
        if change == "offset":
            _feed(zone, "*#4*2*13*00##")
        else:
            handler.event_connections += 1
        handler.send_buffer.put_nowait(None)
        await handler.sending_loop(0)
        await task
    assert not _sent(session) and not zone._write_op_seq


@pytest.mark.parametrize("supersede", [True, False])
async def test_mode_using_only_dim12_resolves_nominal(hass, supersede):
    handler, zone = _plant(hass)
    _feed(zone, HEAT, "*#4*2*12*0230*3##")
    assert zone._nominal_from_dim12

    async def dial(command):
        if supersede:
            await zone.async_turn_off()
        _feed(zone, PLUS_TWO)
        return _ack()

    handler.send_status_request.side_effect = dial
    await zone.async_set_hvac_mode(HVACMode.HEAT)
    await zone._offset_read.task
    assert _wire(handler) == [DIAL]
    assert _writes(handler) == (["*4*303*2##"] if supersede else ["*#4*2*#14*0210*1##"])


async def test_f455_release_rechecks_temperature_at_snapshot(hass):
    handler, zone = _plant(hass, "F455")
    _feed(zone, TEMP, "*4*40*2##")
    handler.event_connections += 1
    await handler.wait_for_zone_requests()
    assert DIAL not in _wire(handler)


async def test_silent_transport_exception_before_offset(hass):
    handler, zone = _plant(hass)
    handler.send_status_request.side_effect = OSError
    await zone._poll_if_silent(0)
    assert _wire(handler) == ["*#4*2*0##"]


async def test_delegated_owners_join_one_probe_and_only_survivor_writes(hass, monkeypatch):
    target, zone, session = _worker_plant(hass, monkeypatch)
    owner = _handler(hass, "F459")
    owner._who4_target = lambda: target
    other = _zone(hass, gateway=owner)
    async with target._who4_paced_read_lock:
        first = asyncio.create_task(zone.async_set_temperature(temperature=26))
        second = asyncio.create_task(other.async_set_temperature(temperature=23))
        await asyncio.sleep(0)
        assert zone._offset_read is other._offset_read
        zone._on_zone_remove()
        await first
        assert len(other._offset_read.waiters) == 1

    async def send(message, is_status_request):
        if is_status_request:
            _feed(other, PLUS_TWO)
        else:
            assert message._myhome_handed_to is target
        return True

    session.send.side_effect = send
    worker = asyncio.create_task(target.sending_loop(0))
    target.sending_workers.append(worker)
    try:
        await asyncio.wait_for(second, 2)
        await other._offset_read.task
    finally:
        target.send_buffer.put_nowait(None)
        await worker
    assert _sent(session) == [DIAL, WRITE]
    assert not other._offset_read.waiters


async def test_silent_read_rechecks_session_after_draining_zone_queue(hass):
    handler, zone = _plant(hass, "F455")
    _feed(zone, TEMP)

    async def reconnect(*, where):
        assert where == "2"
        handler.event_connections += 1

    handler.wait_for_zone_requests = reconnect
    await zone._ask_what_is_missing((handler, handler.event_connections))
    assert zone._offset_read is None and not _wire(handler)


async def test_disconnect_before_mode_allows_reconciliation_only_after_reconnect(hass):
    handler, zone = _plant(hass)
    _feed(zone, "*#4*2*13*6##")
    assert zone._local_offset_reconcile_needed
    handler._sender_stop.set()
    _feed(zone, HEAT)
    assert zone._offset_pair is None and not _wire(handler)
    handler._sender_stop.clear()
    handler.event_connections += 1
    _feed(zone, HEAT)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*12##", "*#4*2*14##"]
    zone._on_zone_remove()


async def test_f455_unsolicited_dial_does_not_prove_a_live_probe(hass):
    handler, zone = _plant(hass, "F455")
    _feed(zone, PLUS_TWO)
    await _uncertain(zone)
    assert not _wire(handler) and not _writes(handler)
    _feed(zone, TEMP)
    await zone.async_set_temperature(temperature=23)
    assert _writes(handler) == [WRITE] and not _wire(handler)
