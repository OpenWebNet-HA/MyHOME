"""WHO 4 scale-70 regressions for dial bursts and paced setpoint pairs."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from homeassistant.core import State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from OWNd.message import OWNCommand, OWNHeatingEvent

from custom_components.myhome import climate, gateway
from tests.test_climate_actuator_status import _feed, _handler, _zone
from tests.test_climate_scale70_wave1 import _serial_handler
from tests.test_climate_scale70_wave1 import serial_link as serial_link_fixture
from tests.test_climate_scale70_wave2 import _ready, _wire
from tests.test_climate_wave1b_dial_and_dim14 import _make_gateway, _make_zone

serial_link = serial_link_fixture

LOCAL = "*#4*2*12*0220*3##"
NOMINAL = "*#4*2*14*0200*3##"
HEAT = "*4*1*2##"
DIAL = "*#4*2*13*6##"


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fast_bus_pacing):
    monkeypatch.setattr(gateway, "ZONE_REQUEST_COALESCE", 0)
    monkeypatch.setattr(gateway, "PACED_WRITE_TIMEOUT", 2)


@pytest.fixture
def clock(monkeypatch):
    """Advance the climate evidence clock independently of the event loop."""
    now = [1000.0]
    monkeypatch.setattr(climate, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


@pytest.mark.parametrize("offset", [-2, -1, 0, 1, 2])
@pytest.mark.parametrize("order", ["12-14-13", "12-13-14", "14-12-13", "13-14-12", "12-14"])
async def test_numeric_status_burst_never_schedules_a_followup(hass, offset, order):
    """A first status burst agrees after applying the live dial, including derived zero."""
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    zone._climate_announced = True
    reports = {
        "12": f"*#4*2*12*{200 + offset * 10:04d}*3##",
        "13": f"*#4*2*13*{int(offset < 0)}{abs(offset)}##",
        "14": NOMINAL,
    }
    _feed(zone, HEAT, *(reports[dim] for dim in order.split("-")))
    assert zone._local_offset_numeric_known and zone._local_offset == offset
    assert zone.native_target_temperature == 20 + offset
    assert not zone._external_setpoint_reads and zone._external_setpoint_unsub is None
    await handler.wait_for_zone_requests()
    assert _wire(handler) == []


async def test_changed_previous_still_reads_once_at_1_5_seconds(hass, clock):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    zone._climate_announced = True
    _feed(zone, HEAT, LOCAL, NOMINAL, LOCAL)
    clock[0] += 1.5
    changed = "*#4*2*14*0210*3##"
    _feed(zone, changed, changed)
    assert zone.native_target_temperature == 22
    assert zone._external_setpoint_reads == {12}
    zone._external_setpoint_unsub()
    zone._poll_external_setpoint(None)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*12##"]
    _feed(zone, changed)
    assert not zone._external_setpoint_reads


async def test_provisional_restore_still_requires_live_evidence(hass):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    await zone.async_restore_last_state(State(zone.entity_id, "heat", {
        "temperature": 22.0, "local_offset": 2, "knob_pos": "+2", "local_offset_uncertain": True,
    }))
    _feed(zone, HEAT)
    await handler.wait_for_zone_requests()
    assert not zone._local_offset_numeric_known
    assert _wire(handler) == ["*#4*2*12##", "*#4*2*14##"]
    _feed(zone, "*#4*2*12*0210*3##", NOMINAL)
    assert zone._local_offset_numeric_known and zone._local_offset == 1


async def test_four_legitimate_dim12_reads_at_scale(hass, monkeypatch):
    """Keep Z10/Z11's non-numeric pairs and Z60/Z65's opposite-season confirmations."""
    monkeypatch.setattr(climate, "STANDALONE_SEASON_CONFIRM_DELAY", 0)
    gw = _make_gateway()
    gw.central_season = climate.SEASON_HEATING
    gw.wait_for_initial_discovery = AsyncMock()
    zones = {i: _make_zone(hass, where=str(i), gateway=gw) for i in range(1, 71)}
    for i, zone in zones.items():
        zone.hass = hass
        zone._climate_announced = True
        _feed(zone, f"*4*{int(i not in (60, 65))}*{i}##")
        if i in (10, 11):
            _feed(zone, f"*#4*{i}*13*{i - 6}##")
        else:
            _feed(zone, f"*#4*{i}*12*0220*3##", f"*#4*{i}*14*0200*3##")
        assert not zone._external_setpoint_reads
    assert gw.request_zone_dimension.call_args_list == [
        call(str(i), dim, again=True) for i in (10, 11) for dim in (12, 14)
    ]

    def answer(where, dimension):
        _feed(zones[int(where)], f"*4*0*{where}##")

    gw.request_zone_dimension.side_effect = answer
    for i in (60, 65):
        await zones[i]._confirm_season_against_central()
    assert gw.request_zone_dimension.call_args_list[4:] == [call("60", 12), call("65", 12)]


async def test_what40_and_pairs_share_the_wire_by_full_address(hass, monkeypatch):
    handler = _ready(hass)
    monkeypatch.setattr(type(handler), "interface_zone_request_refused", False)
    zone = _zone(hass, gateway=handler)
    started = asyncio.Event()

    async def send(command):
        if str(command) == "*#4*2*13##":
            _feed(zone, DIAL)
            started.set()
            await asyncio.sleep(0)

    handler.send_status_request.side_effect = send
    _feed(zone, HEAT, DIAL, "*4*40*2##")
    for where in ("2#4#1", "2#4#02", "3", "7"):
        for dim in (14, 19, 12):
            handler.request_zone_dimension(where, dim)
    assert handler._zone_requests_again == {("2", d) for d in (13, 12, 14)}
    await asyncio.wait_for(started.wait(), 2)
    await _zone(hass, "6", gateway=handler).async_update()
    await handler.wait_for_zone_requests()
    wire = _wire(handler)
    assert wire[:3] == ["*#4*2*13##", "*#4*2*12##", "*#4*2*14##"]
    assert "*#4*6##" in wire
    for where in ("2#4#01", "2#4#02", "3", "7"):
        assert wire.index(f"*#4*{where}*14##") == wire.index(f"*#4*{where}*12##") + 1
    assert not handler._zone_requests_again
    zone._on_zone_remove()


async def test_short_off_refreshes_share_one_sweep_after_dial_pairs(hass):
    handler = _ready(hass)
    # More zones than the four-read extras batch must still share a broadcast.
    for i in range(1, 7):
        zone = _zone(hass, str(i), gateway=handler)
        heat = f"*4*1*{i}##"
        _feed(zone, heat, f"*#4*{i}#1*20*1##", f"*4*303*{i}##", heat)
    assert handler._zone_requests_again == {(str(i), 20) for i in range(1, 7)}
    handler.request_zone_dimension("1", 60, again=True)
    handler.request_zone_dimension("1", 19)
    assert handler._zone_bootstrap_idle.is_set()
    for i, dial in ((16, 4), (17, 5)):
        zone = _zone(hass, str(i), gateway=handler)
        _feed(zone, f"*4*1*{i}##", f"*#4*{i}*13*{dial}##")
    await handler.wait_for_zone_requests()
    handler._reset_who4_session()
    assert _wire(handler) == [
        "*#4*16*12##", "*#4*16*14##", "*#4*17*12##", "*#4*17*14##",
        "*#4*0#0*20##", "*#4*0*60##", "*#4*1*19##",
    ]


async def test_startup_sweeps_hold_bootstrap_and_precede_dial_pair(hass):
    handler = _ready(hass)
    idle = []

    async def send(command):
        idle.append(handler._zone_bootstrap_idle.is_set())

    handler.send_status_request.side_effect = send
    zone = _zone(hass, gateway=handler)
    _feed(zone, HEAT, DIAL)
    handler.request_zone_dimension("1", 20)
    handler.request_zone_dimension("1", 60)
    assert not handler._zone_bootstrap_idle.is_set()
    await handler.wait_for_zone_requests()
    zone._on_zone_remove()
    assert _wire(handler) == ["*#4*0#0*20##", "*#4*0*60##", "*#4*2*12##", "*#4*2*14##"]
    assert idle == [False, False, True, True]


@pytest.mark.parametrize("order", [
    "dead_at_enqueue", "dies_before_tx", "unguarded_then_guarded_dies", "live_at_tx",
])
async def test_unguarded_read_survives_observer_withdrawal(hass, order):
    handler = _ready(hass)
    eligible = MagicMock(return_value=True)
    guard = gateway.ZoneReadGuard(eligible, MagicMock(), MagicMock())
    if order == "unguarded_then_guarded_dies":
        handler.request_zone_dimension("2", 14)
    handler.request_zone_dimension("2", 14, guard=guard)
    if order == "dead_at_enqueue":
        eligible.return_value = False
    if order != "unguarded_then_guarded_dies":
        handler.request_zone_dimension("2", 14)
    if order == "dead_at_enqueue":
        assert not handler._zone_guards
        guard.finish.assert_called_once_with(False)
    eligible.return_value = order == "live_at_tx"
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*14##"]
    assert guard.dispatch.call_count == int(eligible.return_value)
    guard.finish.assert_called_once_with(eligible.return_value)


async def test_read_remains_required_after_dead_observer_is_replaced(hass):
    handler = _ready(hass)
    eligible = MagicMock(return_value=True)
    old = gateway.ZoneReadGuard(eligible, MagicMock(), MagicMock())
    handler.request_zone_dimension("2", 12, guard=old)
    handler.request_zone_dimension("2", 12)
    eligible.return_value = False
    handler.request_zone_dimension("2", 12)
    old.finish.assert_called_once_with(False)
    assert not handler._zone_guards
    new = gateway.ZoneReadGuard(lambda: False, MagicMock(), MagicMock())
    handler.request_zone_dimension("2", 12, guard=new)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*12##"]
    new.finish.assert_called_once_with(False)
    # A new batch has no unconditional caller for this key.
    handler.request_zone_dimension("2", 12, guard=new)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*12##"]


@pytest.mark.parametrize("required", [False, True])
async def test_superseded_zone_guard_preserves_other_callers(hass, required):
    handler = _ready(hass)
    old = gateway.ZoneReadGuard(lambda: True, MagicMock(), MagicMock())
    new = gateway.ZoneReadGuard(lambda: False, MagicMock(), MagicMock())
    handler.request_zone_dimension("2", 12, guard=old)
    if required:
        handler.request_zone_dimension("2", 12)
    handler.request_zone_dimension("2", 12, guard=old)
    old.finish.assert_not_called()
    handler.request_zone_dimension("2", 12, guard=new)
    old.finish.assert_called_once_with(False)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == (["*#4*2*12##"] if required else [])
    old.dispatch.assert_not_called()
    new.dispatch.assert_not_called()
    new.finish.assert_called_once_with(False)


@pytest.mark.parametrize("outcome", ["sent", "cancelled", "shared"])
async def test_leading_zero_temperature_guard_uses_wire_address(hass, outcome):
    handler = _ready(hass)
    guard = gateway.ZoneReadGuard(lambda: True, MagicMock(), MagicMock())
    handler.request_zone_dimension("02", 0, guard=guard, again=True)
    assert handler._zone_guards == {"*#4*2*0##": guard}
    if outcome == "shared":
        handler.request_zone_dimension("02", 0)
        assert handler._zone_guards["*#4*2*0##"].required
    if outcome == "cancelled":
        handler._zone_request_task.cancel()
        await asyncio.gather(handler._zone_request_task, return_exceptions=True)
        guard.dispatch.assert_not_called()
        assert not _wire(handler)
    else:
        await handler.wait_for_zone_requests()
        guard.dispatch.assert_called_once_with()
        assert _wire(handler) == ["*#4*2*0##"]
    guard.finish.assert_called_once_with(outcome != "cancelled")
    assert not handler._zone_guards and not handler._batch_guards
    assert not handler._zone_requests and not handler._zone_requests_again


async def test_cancelled_batch_retires_only_the_observer_of_a_shared_read(hass):
    handler = _ready(hass)
    guard = gateway.ZoneReadGuard(lambda: True, MagicMock(), MagicMock())
    handler.request_zone_dimension("2", 12, guard=guard)
    handler.request_zone_dimension("2", 12, again=True)
    handler._zone_request_task.cancel()
    await asyncio.gather(handler._zone_request_task, return_exceptions=True)
    assert not handler._zone_guards
    guard.finish.assert_called_once_with(False)
    assert handler._zone_requests == handler._zone_requests_again == {("2", 12)}
    handler.request_zone_dimension("2", 14)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*12##", "*#4*2*14##"]


@pytest.mark.parametrize(("echo", "dimensions"), [
    ("*#4*2*#14*0210*3##", [12, 14]),
    ("*#4*2*#11*2##", [11]),
])
async def test_f455_write_echo_replaces_stale_climate_reads(hass, echo, dimensions):
    handler = _ready(hass, "F455")
    zone = _zone(hass, gateway=handler)
    _feed(zone, HEAT, DIAL if 14 in dimensions else "*#4*2*19*5*5##")
    guards = list(handler._zone_guards.values())
    assert len(guards) == len(dimensions) and all(guard.pre_check() for guard in guards)

    @callback
    def receive(command):
        # Present the same wire echo to climate as a heating event.
        zone.handle_event(OWNHeatingEvent(str(command)))

    unsubscribe = async_dispatcher_connect(hass, f"myhome_message_{handler.mac}", receive)
    try:
        await handler._event_dispatcher.process_message(OWNCommand.parse(echo))
        assert zone._offset_pair is None
        assert not any(guard.pre_check() for guard in guards)
        await handler.wait_for_zone_requests()
        assert _wire(handler) == [f"*#4*2*{dim}##" for dim in dimensions]
        assert not any(guard.dispatched for guard in guards)
    finally:
        unsubscribe()
        zone._on_zone_remove()


async def test_batch_cancelled_before_snapshot_can_be_requested_again(hass):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    _feed(zone, HEAT, DIAL)
    handler._zone_request_task.cancel()
    await asyncio.gather(handler._zone_request_task, return_exceptions=True)
    assert not zone._local_offset_reconcile_sent and not handler._zone_guards
    _feed(zone, HEAT)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*12##", "*#4*2*14##"]
    zone._on_zone_remove()


async def test_delayed_old_command_session_reply_cannot_pair(hass):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    _feed(zone, HEAT, DIAL)
    await handler.wait_for_zone_requests()
    _feed(zone, LOCAL)
    stale = OWNHeatingEvent(NOMINAL)
    stale._status_request_session = handler.event_connections - 1
    zone.handle_event(stale)
    assert not zone._local_offset_numeric_known
    _feed(zone, NOMINAL)
    assert zone._local_offset == 2


@pytest.mark.parametrize("reverse", [False, True])
async def test_slow_event_pair_survives_benign_reports(hass, clock, reverse):
    handler = _ready(hass, "F454")
    zone = _zone(hass, gateway=handler)
    _feed(zone, HEAT, DIAL)
    await handler.wait_for_zone_requests()
    pair = zone._offset_pair
    assert pair.dim12_dispatched_at == pair.dim14_dispatched_at == clock[0]
    first, second = (NOMINAL, LOCAL) if reverse else (LOCAL, NOMINAL)
    _feed(zone, first)
    clock[0] += 2.5
    _feed(zone, HEAT, DIAL, "*#4*2*0*0190##")
    assert zone._offset_pair is pair
    _feed(zone, second)
    assert pair.dim12_seen_at is not None and pair.dim14_seen_at is not None
    assert zone._local_offset_numeric_known and zone._local_offset == 2
    assert not handler._who4_session_cleanup and pair.timer.cancelled()
    assert _wire(handler) == ["*#4*2*12##", "*#4*2*14##"]
    assert climate.LOCAL_OFFSET_RECONCILE_TIMEOUT >= 4


@pytest.mark.parametrize("stale", [12, 14])
async def test_only_the_actual_dimension_dispatch_can_start_its_evidence(hass, clock, stale):
    handler = _handler(hass, "F461")
    handler._initial_discovery_done.set()
    zone = _zone(hass, gateway=handler)
    _feed(zone, HEAT, DIAL)
    pair = zone._offset_pair
    for dim in (12, 14):
        item = await asyncio.wait_for(handler.send_buffer.get(), 2)
        assert str(item["message"]) == f"*#4*2*{dim}##"
        assert item["guard"].pre_check()
        if dim == stale:
            _feed(zone, LOCAL if dim == 12 else NOMINAL)
            assert pair.dim12_seen_at is pair.dim14_seen_at is None
        clock[0] += 0.1
        assert item["guard"]()
        assert getattr(pair, f"dim{dim}_dispatched_at") == clock[0]
        item["written"].set_result(clock[0])
    await handler.wait_for_zone_requests()
    assert pair.dim14_dispatched_at > pair.dim12_dispatched_at
    clock[0] += 2.2
    _feed(zone, NOMINAL if stale == 12 else LOCAL)
    assert not zone._local_offset_numeric_known
    _feed(zone, LOCAL if stale == 12 else NOMINAL)
    assert zone._local_offset_numeric_known and zone._local_offset == 2


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("gap", [2, 2.001])
async def test_passive_window_including_pre_mode(hass, clock, reverse, gap):
    zone = _make_zone(hass, where="2")
    first, second = (NOMINAL, LOCAL) if reverse else (LOCAL, NOMINAL)
    _feed(zone, DIAL, first)
    clock[0] += gap
    _feed(zone, second, HEAT)
    assert zone._local_offset_numeric_known == (gap == 2)


@pytest.mark.parametrize("cause", ["mode", "off", "write", "dial", "code", "remove", "session", "reconnect"])
async def test_partial_pair_invalidation(hass, clock, cause):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    _feed(zone, HEAT, DIAL)
    await handler.wait_for_zone_requests()
    pair = zone._offset_pair
    _feed(zone, LOCAL)
    if cause == "write":
        zone._arm_pending_dim12_echo(21, direct=True)
    elif cause == "remove":
        zone._on_zone_remove()
    elif cause == "session":
        handler.event_connections += 1
        _feed(zone, HEAT)
    elif cause == "reconnect":
        handler._schedule_actuator_lock_resync = MagicMock()
        handler._on_event_inband_reconnect()
        assert not zone._local_offset_reconcile_sent
        _feed(zone, HEAT)
    else:
        _feed(zone, {"mode": "*4*0*2##", "off": "*4*303*2##", "dial": "*#4*2*13*01##",
                     "code": "*#4*2*13*5##"}[cause])
    await handler.wait_for_zone_requests()
    assert pair.timer.cancelled() and zone._offset_pair is not pair
    if cause in ("code", "mode", "session", "reconnect"):
        assert zone._offset_pair.attempt_id > pair.attempt_id
        assert zone._offset_pair.dim12_seen_at is None
    else:
        assert not zone._local_offset_reconcile_sent
    clock[0] += 2.3
    _feed(zone, NOMINAL)
    assert zone._local_offset_numeric_known == (cause == "dial")
    zone._on_zone_remove()


async def test_unanswered_pair_retries_once_with_fresh_dispatches(hass, monkeypatch):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    monkeypatch.setattr(climate, "_ACTIVE_OFFSET_PAIR_WINDOW", 0.05)
    _feed(zone, HEAT, DIAL)
    await handler.wait_for_zone_requests()
    _feed(zone, LOCAL)
    async with asyncio.timeout(2):
        while zone._offset_exhausted is None:
            await asyncio.sleep(0)
    assert zone._offset_exhausted.dim12_seen_at is None
    _feed(zone, HEAT, DIAL)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*12##", "*#4*2*14##"] * 2
    assert not handler._who4_session_cleanup


@pytest.mark.parametrize("outcome", ["refused", "failed", "cancelled", "stopped"])
async def test_unavailable_pair_clears_outstanding_guards(hass, outcome, monkeypatch):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    if outcome == "refused":
        monkeypatch.setattr(zone, "_request_zone_dimension", MagicMock(return_value=False))
    elif outcome == "failed":
        handler.send_status_request.side_effect = OSError("disconnected")
    elif outcome == "cancelled":
        handler.send_status_request.side_effect = asyncio.CancelledError
    else:
        handler._sender_stop.set()
    _feed(zone, HEAT, DIAL)
    await handler.wait_for_zone_requests()
    assert zone._offset_pair is None
    assert not zone._local_offset_reconcile_sent
    assert not handler._who4_session_cleanup


async def test_serial_slow_pair_preserves_request_provenance(hass, serial_link, clock):
    port, peer = serial_link
    handler = _serial_handler(hass, port)
    handler._request_gateway_identity = MagicMock()
    zone = _zone(hass, gateway=handler)
    received = asyncio.Queue()

    async def receive(message):
        zone.handle_event(message)
        received.put_nowait(message)

    unsubscribe = async_dispatcher_connect(hass, f"myhome_message_{handler.mac}", receive)
    assert (await handler.test())["Success"]
    reader, reply = await peer()
    sender = asyncio.create_task(handler.sending_loop(0))
    listener = asyncio.create_task(handler.listening_loop())
    try:
        async with asyncio.timeout(5):
            await handler._event_session_ready.wait()
            handler._initial_discovery_done.set()
            _feed(zone, HEAT, DIAL)
            for dim, frame in ((12, LOCAL), (14, NOMINAL)):
                assert await reader.readuntil(b"##") == f"*#4*2*{dim}##".encode()
                await reply((frame + "*#*1##").encode())
                message = await received.get()
                assert str(message) == frame
                assert message._source_gateway is handler and message._from_status_request
                assert message._status_request_session == handler.event_connections
                assert message._status_request_frame == f"*#4*2*{dim}##"
                assert message._status_request_at > 0
                clock[0] += 2.5
            await handler.wait_for_zone_requests()
            assert zone._local_offset_numeric_known and zone._local_offset == 2
    finally:
        unsubscribe()
        zone._on_zone_remove()
        for task in (sender, listener):
            task.cancel()
        await asyncio.gather(sender, listener, return_exceptions=True)
        await handler.close_listener()
