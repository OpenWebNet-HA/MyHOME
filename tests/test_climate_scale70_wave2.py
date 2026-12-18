"""WHO 4 startup arbitration, probe verification and automatic fan reads."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from OWNd.message import OWNHeatingEvent, OWNMessage

from custom_components.myhome import climate, gateway
from custom_components.myhome.climate_discovery import ZoneDiscovery
from custom_components.myhome.gateway import ALL_ACTUATORS_REQUEST, CENTRAL_STATUS_REQUEST
from tests.test_climate_actuator_status import _feed, _handler, _zone
from tests.test_climate_wave2b import _make_zone
from tests.test_thermo_discovery_at_start import _plant, _receive


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fast_bus_pacing):
    monkeypatch.setattr(gateway, "ZONE_REQUEST_COALESCE", 0)
    monkeypatch.setattr(gateway, "PACED_WRITE_TIMEOUT", 1)


def _ready(hass, model="F461"):
    handler = _handler(hass, model)
    handler._initial_discovery_done.set()
    handler.send_status_request = AsyncMock(return_value=None)
    return handler


def _wire(handler):
    return [str(call.args[0]) for call in handler.send_status_request.await_args_list]


async def test_all_70_zones_discovered_before_any_hydration(hass):
    """27 live thermostats, 42 valves and one more valve during the scan."""
    asked = []

    async def probe(where):
        asked.append(where)
        if len(asked) == 1:
            await _receive(hass, handler, ["*#4*70#1*20*0##"])
        await _receive(hass, handler, [f"*#4*{where}*0*0210##"])
        return True

    handler, zones = await _plant(hass, probe)
    await _receive(hass, handler, [
        *(f"*#4*{i}#1*20*0##" for i in range(1, 70)),
        *(f"*#4*{i}*0*0220##" for i in range(1, 28)),
    ])
    counts = []

    async def read(command):
        counts.append(len(zones))

    handler.send_status_request = AsyncMock(side_effect=read)
    handler.request_zone_dimension("1", 19)
    polls = [asyncio.create_task(zone._async_poll_after_discovery()) for zone in zones]
    assert handler._who4_discovery_active
    handler._initial_discovery_done.set()
    async with asyncio.timeout(5):
        await asyncio.gather(*polls)
        await handler.wait_for_zone_requests()
    assert set(asked) == {str(i) for i in range(28, 71)}
    assert len(asked) == 43
    assert {zone._where for zone in zones} == {str(i) for i in range(1, 71)}
    assert set(counts) == {70}
    assert handler._who4_discovery_idle.is_set()


def _discovery(hass, handler):
    entry = MagicMock(options={}, subentries={})
    entry.async_create_background_task.side_effect = lambda hass, run, name: asyncio.create_task(run)
    return ZoneDiscovery(hass, entry, SimpleNamespace(gateway=handler, platforms={}), MagicMock())


async def test_counted_gate_survives_cancel_before_start_and_late_callback(hass):
    handler = _ready(hass)
    tracker = _discovery(hass, handler)
    tracker._start_candidate_reads(("3", None))
    old = tracker._candidate_task
    old.cancel()
    tracker._candidate_task = None
    tracker._start_candidate_reads(("4", None))
    new = tracker._candidate_task
    assert handler._who4_discovery_active == 2
    new.cancel()
    await asyncio.gather(old, new, return_exceptions=True)
    assert tracker._candidate_task is None
    assert handler._who4_discovery_active == 0
    assert handler._who4_discovery_idle.is_set()


@pytest.mark.parametrize("lock_name", ["_who4_startup_poll_lock", "_who4_paced_read_lock"])
async def test_late_discovery_releases_both_locks_before_waiting(hass, lock_name):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    async with asyncio.timeout(2):
        async with getattr(handler, lock_name):
            poll = asyncio.create_task(zone._async_poll_after_discovery())
            for _ in range(5):
                await asyncio.sleep(0)
            release = handler.reserve_who4_discovery()
        async with handler._who4_startup_poll_lock, handler._who4_paced_read_lock:
            assert not _wire(handler)
        release()
        await poll
    assert _wire(handler) == ["*#4*2##"]


@pytest.mark.parametrize("kind", ["candidate", "actuator"])
@pytest.mark.parametrize("interrupt", ["stop", "reconnect", "disconnect"])
async def test_discovery_stops_during_read(hass, kind, interrupt):
    handler = _ready(hass)
    tracker = _discovery(hass, handler)
    asked = []

    async def read(where):
        asked.append(where)
        if interrupt == "stop":
            handler._sender_stop.set()
        elif interrupt == "disconnect":
            handler._startup_catchup_abort.set()
        else:
            handler.event_connections += 1
        return None

    handler.read_zone_temperature = read
    if kind == "candidate":
        tracker._candidates = {(str(i), None): (0.0, "frame") for i in (2, 3)}
        await tracker._confirm_candidates()
    else:
        tracker._held = {(str(i), None): {"act:1": object()} for i in (2, 3)}
        await tracker._ask_actuator_only_zones()
    assert asked == ["2"]


@pytest.mark.parametrize("kind", ["candidate", "actuator"])
async def test_session_changes_while_discovery_waits_for_startup_lock(hass, kind):
    handler = _ready(hass)
    tracker = _discovery(hass, handler)
    tracker._held[("2", None)] = {"act:1": object()}
    handler.read_zone_temperature = AsyncMock()
    async with handler._who4_startup_poll_lock:
        if kind == "candidate":
            tracker._candidates[("2", None)] = (0.0, "frame")
            task = asyncio.create_task(tracker._confirm_candidates())
        else:
            task = asyncio.create_task(tracker._ask_actuator_only_zones())
        for _ in range(5):
            await asyncio.sleep(0)
        handler.event_connections += 1
    await task
    handler.read_zone_temperature.assert_not_awaited()


async def test_shared_target_quiet_window_includes_discovery_readback_and_central(hass):
    source, target = _ready(hass), _ready(hass)
    source._who4_target = lambda: target
    zone = _zone(hass, gateway=source)
    active = []
    sent = []

    async def send(command):
        assert not active and target._who4_paced_read_lock.locked()
        active.append(str(command))
        sent.append(str(command))
        await asyncio.sleep(0)
        receipt = hass.loop.create_future()
        receipt.set_result(0.0)
        return receipt

    async def quiet(since):
        await asyncio.sleep(0)
        assert len(active) == 1 and target._who4_paced_read_lock.locked()
        active.clear()

    source.send_status_request = target.send_status_request = send
    target._wait_for_bus_quiet = quiet
    check = asyncio.Event()
    check.set()
    source.request_zone_dimension("2", 19)
    async with asyncio.timeout(2):
        await asyncio.gather(
            target.read_zone_temperature("3"),
            source._ask_central_status(),
            zone._read_back_setpoint((20, 20, check)),
            zone.async_update(),
            source.wait_for_zone_requests(),
        )
    assert set(sent) == {"*#4*2##", "*#4*3*0##", CENTRAL_STATUS_REQUEST, "*#4*2*14##", "*#4*2*19##"}
    assert not active


@pytest.mark.parametrize("immediate", [True, False])
async def test_slow_fleet_temperature_before_knobs(hass, immediate):
    handler = _ready(hass, "F453")
    zones = [_zone(hass, str(i), gateway=handler) for i in range(1, 10)]
    await asyncio.gather(*(z.async_update() if immediate else z._async_poll_after_discovery() for z in zones))
    assert _wire(handler) == [f"*#4*{i}*{dim}##" for dim in (0, 13) for i in range(1, 10)]


async def test_core_sweeps_and_reconciles_then_interleave_extras(hass):
    handler = _ready(hass)
    for i in range(1, 16):
        for dimension in (19, 20, 60):
            handler.request_zone_dimension(str(i), dimension)
    for where in ("2", "7"):
        for dim in (14, 12):
            handler.request_zone_dimension(where, dim)
    zone = _zone(hass, "16", gateway=handler)
    await zone._async_poll_after_discovery()
    assert not handler.sweep_active
    await handler.wait_for_zone_requests()
    sent = _wire(handler)
    assert sent[:2] == [ALL_ACTUATORS_REQUEST, "*#4*0*60##"]
    assert sent.index("*#4*16##") < sent.index("*#4*9*19##")
    assert [frame for frame in sent if frame.endswith(("*12##", "*14##"))] == [
        f"*#4*{where}*{dim}##" for where in ("2", "7") for dim in (12, 14)
    ]


async def test_one_zone_followup_never_waits_for_unrelated_backlog(hass):
    handler = _ready(hass)
    for i in range(1, 50):
        handler.request_zone_dimension(str(i), 19)
    await asyncio.wait_for(handler.wait_for_zone_requests(where="49"), timeout=1)
    assert "*#4*49*19##" in _wire(handler)
    assert len(_wire(handler)) < 10
    await handler.wait_for_zone_requests()


@pytest.mark.parametrize("sides", [
    {"cooling": True}, {"heating": True}, {"cooling": False}, {"heating": False},
    {"heating": True, "cooling": False}, {"heating": False, "cooling": True},
    {"heating": False, "cooling": False}, {"heating": True, "cooling": True},
])
async def test_live_side_matrix_and_reconnect(hass, sides):
    handler = _ready(hass, "F455")
    zone = _zone(hass, gateway=handler, fan=True)
    zone._fan_coil_sides = sides
    zone._season = "heating"
    zone._season_reported = True
    four_pipe = sides == {"heating": True, "cooling": True}
    assert zone._season_has_fan_coil() is four_pipe
    _feed(zone, "*#4*2*0*0210##", "*4*1*2##")
    assert zone._season_has_fan_coil() is sides.get("heating", False)
    _feed(zone, "*#4*2*7*2*1*0250##")
    assert zone._season_has_fan_coil() is sides.get("cooling", False)
    assert zone._temperature_reported_in_session()
    handler.event_connections += 1
    assert not zone._temperature_reported_in_session()
    assert zone._season_has_fan_coil() is four_pipe
    await handler.wait_for_zone_requests()
    assert _wire(handler) == []


async def test_source_and_stale_status_receipt_do_not_verify_probe_or_season(hass):
    handler, source = _ready(hass, "F455"), _ready(hass, "F455")
    zone = _zone(hass, gateway=handler, fan=True)
    zone._fan_coil_sides = {"heating": True, "cooling": False}
    for raw in ("*#4*2*0*0210##", "*4*1*2##"):
        event = OWNHeatingEvent(raw)
        event._source_gateway = source
        zone.handle_event(event)
    assert not zone._temperature_reported_in_session()
    assert not zone._season_has_fan_coil()
    handler._who4_target = lambda: source
    assert zone._temperature_reported_in_session()
    assert zone._season_has_fan_coil()
    source.event_connections += 1
    for raw in ("*#4*2*0*0210##", "*4*1*2##"):
        event = OWNHeatingEvent(raw)
        event._source_gateway = source
        event._status_request_session = 0
        zone.handle_event(event)
    assert not zone._temperature_reported_in_session()
    assert not zone._season_has_fan_coil()


@pytest.mark.parametrize("order", ["season_first", "sides_first", "four_pipe"])
async def test_one_speed_reservation_across_snapshot_and_startup(hass, order):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler, fan=True)
    zone._season = "cooling"
    season = "*4*0*2##"
    sides = "*#4*2*19*5*5##" if order == "four_pipe" else "*#4*2*19*5*0##"
    if order == "season_first":
        _feed(zone, season)
        zone._fan_coil_sides = {"heating": False, "cooling": True}
    _feed(zone, sides)
    if order == "sides_first":
        assert not handler._zone_requests
        _feed(zone, season)
    async with handler._who4_paced_read_lock:
        for _ in range(5):
            await asyncio.sleep(0)
        assert ("2", 11) in handler._zone_batch
        _feed(zone, season, sides)
        zone._ensure_fan_speed_requested()
        assert not handler._zone_requests
    await asyncio.gather(zone._async_poll_after_discovery(), handler.wait_for_zone_requests())
    assert _wire(handler).count("*#4*2*11##") == 1
    _feed(zone, "*#4*2*11*2##", "*4*1*2##", season)
    await handler.wait_for_zone_requests()
    assert _wire(handler).count("*#4*2*11##") == (1 if order == "four_pipe" else 2)


@pytest.mark.parametrize("invalidate", ["valve", "remove", "reported", "reconnect"])
async def test_worker_checks_eligibility_again_before_wire(hass, invalidate):
    handler = _handler(hass, "F461")
    handler._initial_discovery_done.set()
    zone = _zone(hass, gateway=handler)
    _feed(zone, "*4*0*2##", "*#4*2*19*5*0##")
    item = await asyncio.wait_for(handler.send_buffer.get(), 1)
    assert item["is_status_request"] and item["guard"].pre_check()
    if invalidate == "valve":
        _feed(zone, "*4*1*2##")
    elif invalidate == "remove":
        zone._on_zone_remove()
    elif invalidate == "reported":
        _feed(zone, "*#4*2*11*2##")
    else:
        handler.event_connections += 1
    assert not item["guard"]()
    item["written"].cancel()
    await handler.wait_for_zone_requests()
    assert handler.send_buffer.empty()


async def test_dispatch_not_enqueue_starts_yaml_timeout_and_reprobe(hass, monkeypatch):
    handler = _handler(hass, "F461")
    handler._initial_discovery_done.set()
    zone = _zone(hass, gateway=handler, fan=True)
    monkeypatch.setattr(climate, "FAN_COIL_SIDES_WAIT", 0)
    zone._ask_fan_coil_sides()
    item = await asyncio.wait_for(handler.send_buffer.get(), 1)
    assert item["guard"].pre_check()
    await asyncio.sleep(0)
    assert zone._fan_coil_sides_pending()
    assert zone._sides_state == "queued" and zone._fan_coil_sides_asked_at is None
    assert not zone._season_has_fan_coil()
    assert item["guard"]()
    assert zone._sides_state == "in_flight" and zone._fan_coil_sides_asked_at <= time.monotonic()
    item["written"].set_result(time.monotonic())
    handler.send_status_request = AsyncMock(return_value=None)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await handler.wait_for_zone_requests()
    assert zone._sides_state == "timed_out"
    assert _wire(handler) == ["*#4*2*11##"]
    monkeypatch.setattr(climate, "FAN_COIL_SIDES_WAIT", 30)
    zone._ask_fan_coil_sides()
    await handler.wait_for_zone_requests()
    assert _wire(handler)[-1] == "*#4*2*19##"
    _feed(zone, "*#4*2*19*0*0##")
    assert zone._sides_state == "resolved" and zone._sides_timer is None
    assert not zone._season_has_fan_coil()


@pytest.mark.parametrize("cause", ["remove", "reconnect", "unload", "refused", "capability"])
async def test_no_stale_fallback(hass, cause):
    handler = _ready(hass, "MH200" if cause == "capability" else "F461")
    zone = _zone(hass, gateway=handler, fan=True)
    if cause == "refused":
        receipt = hass.loop.create_future()
        receipt._gateway_nack = True
        receipt.cancel()
        handler.send_status_request.return_value = receipt
    zone._ask_fan_coil_sides()
    await handler.wait_for_zone_requests()
    if cause == "remove":
        zone._on_zone_remove()
    elif cause == "reconnect":
        handler._schedule_actuator_lock_resync = MagicMock()
        handler._on_event_inband_reconnect()
    elif cause == "unload":
        await handler.close_listener()
    elif cause == "refused":
        assert zone._sides_state == "refused"
    assert zone._sides_timer is None
    assert not handler._who4_session_cleanup
    assert _wire(handler) == ["*#4*2*19##"]


async def test_speed_retries_are_bounded(hass):
    handler = _ready(hass)
    lost = hass.loop.create_future()
    lost.cancel()
    handler.send_status_request.return_value = lost
    zone = _zone(hass, gateway=handler)
    _feed(zone, "*#4*2*19*5*5##")
    await handler.wait_for_zone_requests()
    _feed(zone, "*#4*2*19*5*5##")
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*11##"] * 2


async def test_f455_stages_live_silent_and_ack_only_zones(hass):
    handler = _ready(hass, "F455")
    silent = _zone(hass, "3", gateway=handler, fan=True)
    empty = _zone(hass, "4", gateway=handler)
    live = _zone(hass, "2", gateway=handler)
    _feed(empty, "*#4*4#1*20*5##")
    silent._ask_fan_coil_sides()
    assert not handler._zone_requests
    _feed(live, "*#4*2*0*0210##")

    async def answer(cmd):
        if str(cmd) == "*#4*3*0##":
            silent.handle_event(OWNMessage.parse("*#4*3*0*0220##"))
        if str(cmd) == "*#4*4*0##":
            empty.handle_event(OWNMessage.parse("*#4*5*0*0220##"))
        if str(cmd) == "*#4*3*19##":
            _feed(silent, "*#4*3*19*0*0##")
        receipt = hass.loop.create_future()
        receipt.set_result(0.0)
        return receipt

    handler.send_status_request.side_effect = answer
    await asyncio.gather(*(zone._poll_if_silent(0) for zone in (silent, empty, live)))
    await handler.wait_for_zone_requests()
    sent = _wire(handler)
    assert sent[:2] == ["*#4*3*0##", "*#4*4*0##"]
    assert all("*4*" not in frame[4:] for frame in sent[2:])
    assert sent.count("*#4*3*19##") == 1
    assert "*#4*2*13##" in sent and "*#4*2*0##" not in sent
    assert not empty._temperature_reported_in_session()


async def test_direct_actuator_update_uses_wire_mutex_without_blocking_commands(hass):
    handler = _handler(hass, "F461")
    handler.sending_workers = [asyncio.current_task()]
    status = OWNMessage.parse("*#4*2#1*20##")
    async with handler._who4_paced_read_lock:
        task = asyncio.create_task(handler.send_status_request(status))
        await asyncio.sleep(0)
        assert handler.send_buffer.empty()
        write = await handler.send(OWNMessage.parse("*4*303*2##"))
        assert handler.send_buffer.get_nowait()["written"] is write
        write.set_result(0.0)
    item = await asyncio.wait_for(handler.send_buffer.get(), 1)
    assert item["message"] is status and handler._who4_paced_read_lock.locked()
    item["written"].set_result(0.0)
    assert await task is item["written"]
    assert not handler._who4_paced_read_lock.locked()
    handler.sending_workers = []


async def test_queued_discovery_read_withdrawn_on_cancellation(hass):
    handler = _handler(hass, "F461")
    task = asyncio.create_task(handler.read_zone_temperature("2"))
    item = await asyncio.wait_for(handler.send_buffer.get(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert item["written"].cancelled()
    assert not handler._who4_paced_read_lock.locked()
    assert await handler.read_zone_temperature("3", eligible=lambda: False) is None
    assert handler.send_buffer.empty()


@pytest.mark.parametrize("kind", ["candidate", "actuator"])
async def test_epoch_changes_while_waiting_for_initial_sweep(hass, kind):
    handler = _handler(hass, "F461")
    handler.event_connections = 1
    tracker = _discovery(hass, handler)
    tracker._held[("2", None)] = {"act:1": object()}
    handler.read_zone_temperature = AsyncMock()
    if kind == "candidate":
        tracker._candidates[("2", None)] = (0.0, "frame")
        task = asyncio.create_task(tracker._confirm_candidates())
    else:
        task = asyncio.create_task(tracker._ask_actuator_only_zones())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    handler.event_connections += 1
    handler._initial_discovery_done.set()
    await task
    handler.read_zone_temperature.assert_not_awaited()


async def test_late_discovery_probe_rechecks_after_quiet(hass):
    handler = _ready(hass)
    tracker = _discovery(hass, handler)
    tracker._held[("2", None)] = {"act:1": object()}
    handler.note_event_frame()

    async def quiet(since):
        tracker._held.clear()

    handler._wait_for_bus_quiet = quiet
    await tracker._ask_actuator_only_zones()
    assert not _wire(handler)


async def test_stopped_target_skips_queued_polls(hass):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    handler._sender_stop.set()
    assert not zone._season_has_fan_coil()
    await zone.async_update()
    await zone._ask_what_is_missing((handler, handler.event_connections))
    assert _wire(handler) == []


async def test_no_speed_on_legacy_handler_without_dimension_queue(hass):
    zone = _zone(hass, fan=True)
    del zone._gateway_handler.request_zone_dimension
    _feed(zone, "*#4*2*19*5*5##")
    assert zone._fan_guard is None


async def test_central_query_releases_wire_before_waiting_for_mode(hass):
    handler = _ready(hass)
    handler.is_connected = True
    central = _make_zone(handler, "#0", central=True)
    receipt = hass.loop.create_future()
    receipt.set_result(0.0)
    handler.send_status_request.return_value = receipt

    async def mode(*args):
        assert not handler._who4_paced_read_lock.locked()

    central._await_central_season_report = AsyncMock(side_effect=mode)
    await central._query_central_live_status_under_lock()
    central._await_central_season_report.assert_awaited_once()
    assert _wire(handler) == [CENTRAL_STATUS_REQUEST]


async def test_candidate_legacy_before_send_hook_is_scoped_to_read(hass):
    handler = _ready(hass)
    tracker = _discovery(hass, handler)
    tracker._candidates[("2", None)] = (0.0, "frame")

    async def read(where, *, before_send):
        assert tracker._confirming_pair is None
        before_send()
        assert tracker._confirming_pair == (where, None)
        return True

    handler.read_zone_temperature = read
    await tracker._confirm_candidates()
    assert tracker._confirming_pair is None
    assert tracker._candidates_unanswered == {("2", None)}


async def test_yaml_probe_queued_before_first_connection_rebinds_after_startup(hass):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler, fan=True)
    zone._ask_fan_coil_sides()
    handler.event_connections += 1
    await zone._async_poll_after_discovery()
    await handler.wait_for_zone_requests()
    assert _wire(handler).count("*#4*2*19##") == 1
    assert zone._sides_session == (handler, 1)
    zone._on_zone_remove()


async def test_disconnect_withdraws_queued_guard_before_resume(hass):
    handler = _handler(hass, "F461")
    task = asyncio.create_task(handler.read_zone_temperature("3"))
    item = await asyncio.wait_for(handler.send_buffer.get(), 1)
    handler._on_event_connection_state_change(False)
    assert item["written"].cancelled()
    assert not item["guard"].pre_check()
    assert await task is None


async def test_real_four_zone_season_supplies_own_evidence(hass):
    handler = _ready(hass)
    zone = _make_zone(handler, "#2#1", standalone=None)
    _feed(zone, "*#4*2*19*5*0##", "*4*0*#2#1##")
    assert zone._own_season_session == (handler, handler.event_connections)
    assert zone._season_has_fan_coil()
    await handler.wait_for_zone_requests()
    assert "*#4*2*11##" in _wire(handler)


async def test_discovery_cannot_be_starved_by_silent_followups(hass):
    handler = _ready(hass, "F455")
    zone = _zone(hass, gateway=handler)
    _feed(zone, "*#4*2*0*0210##")
    entered = asyncio.Event()
    release = None

    async def send(command):
        nonlocal release
        if str(command) == "*#4*2*13##":
            release = handler.reserve_who4_discovery()
            zone._ask_fan_coil_sides()
            entered.set()

    handler.send_status_request.side_effect = send
    async with asyncio.timeout(2):
        task = asyncio.create_task(zone._poll_if_silent(0))
        await entered.wait()
        async with handler._who4_startup_poll_lock, handler._who4_paced_read_lock:
            assert _wire(handler) == ["*#4*2*13##"]
        release()
        await task
    assert _wire(handler)[:3] == ["*#4*2*13##", "*#4*2*19##", "*#4*2*14##"]


async def test_in_flight_reconcile_pair_is_contiguous(hass):
    handler = _ready(hass)
    started = asyncio.Event()

    async def read(command):
        if str(command) == "*#4*4*12##":
            started.set()
            await asyncio.sleep(0)

    handler.send_status_request.side_effect = read
    handler.request_zone_dimension("4", 12)
    handler.request_zone_dimension("4", 14)
    await started.wait()
    await _zone(hass, gateway=handler).async_update()
    assert _wire(handler) == ["*#4*4*12##", "*#4*4*14##", "*#4*2##"]


async def test_bootstrap_and_matching_waiters_survive_cancel_before_batch(hass):
    handler = _handler(hass, "F461")
    handler.request_zone_dimension("2", 60)
    bootstrap = asyncio.create_task(handler.wait_for_zone_bootstrap())
    matching = asyncio.create_task(handler.wait_for_zone_requests(where="2"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not bootstrap.done() and not matching.done()
    handler._zone_request_task.cancel()
    await asyncio.wait_for(asyncio.gather(bootstrap, matching), timeout=1)
    assert handler._zone_request_task.cancelled()


async def test_unload_before_first_probe_dispatch(hass):
    handler = _handler(hass, "F461")
    zone = _zone(hass, gateway=handler, fan=True)
    zone._ask_fan_coil_sides()
    assert zone._sides_state == "queued"
    await handler.close_listener()
    assert zone._sides_state == "refused" and zone._sides_timer is None
    assert not handler._zone_guards


async def test_f455_on_add_and_actuator_report_wait_for_probe(hass, monkeypatch):
    handler = _ready(hass, "F455")
    zone = _zone(hass, gateway=handler, fan=True)
    zone.async_get_last_state = AsyncMock(return_value=None)
    monkeypatch.setattr(zone, "_poll_if_silent", AsyncMock())
    await zone.async_added_to_hass()
    _feed(zone, "*#4*2#1*20*5##")
    await handler.wait_for_zone_requests()
    assert not any(frame.startswith("*#4*2*") for frame in _wire(handler))
    _feed(zone, "*#4*2*0*0220##")
    await handler.wait_for_zone_requests()
    assert _wire(handler).count("*#4*2*19##") == 1
    zone._on_zone_remove()


async def test_empty_speed_ack_retries_only_once(hass):
    handler = _ready(hass)
    zone = _zone(hass, gateway=handler)
    receipt = hass.loop.create_future()
    receipt._empty_reply = True
    receipt.set_result(0.0)
    handler.send_status_request.return_value = receipt
    _feed(zone, "*#4*2*19*5*5##")
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*11##"] * 2
