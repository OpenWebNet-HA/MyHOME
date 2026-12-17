"""WHO 4 startup scheduling, independent discovery barriers and scoped sweep coverage."""

import asyncio
import itertools
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from homeassistant.components.climate.const import HVACMode
from homeassistant.exceptions import HomeAssistantError
from OWNd.message import OWNHeatingEvent

from custom_components.myhome import gateway
from custom_components.myhome.gateway import (
    ALL_ACTUATORS_REQUEST as ACT,
)
from custom_components.myhome.gateway import (
    ALL_HUMIDITY_REQUEST as HUM,
)
from custom_components.myhome.gateway import (
    CENTRAL_STATUS_REQUEST as CU,
)
from custom_components.myhome.gateway import (
    MyHOMEGatewayHandler,
    four_zone_topology,
)
from tests.test_climate_actuator_status import _feed, _handler, _zone
from tests.test_climate_wave2b import _make_zone
from tests.test_thermo_discovery_at_start import _after_the_sweep, _plant, _receive


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fast_bus_pacing):
    monkeypatch.setattr(gateway, "ZONE_REQUEST_COALESCE", 0)
    monkeypatch.setattr(gateway, "PACED_WRITE_TIMEOUT", 1)


def _ready(hass, model="F461"):
    gw = _handler(hass, model)
    gw.send_status_request = AsyncMock(return_value=None)
    gw._initial_discovery_done.set()
    return gw


def _wire(gw):
    return [str(call.args[0]) for call in gw.send_status_request.await_args_list]


def test_model_groups_are_independent():
    assert gateway.STARTUP_CENTRAL_STATUS_REQUEST == {
        "3488", "F450", "F454", "F459", "F460", "F461", "L4686SDK", "MH201", "MYHOMESERVER1",
    }
    assert gateway.DEFERRED_STARTUP_CENTRAL_STATUS_REQUEST == {
        "F453", "F453AV", "F455", "H4684", "MH200", "MH200N",
    }
    assert gateway.UNANSWERED_ZONE_READ_CHEAP == {"3488", "F460", "F461", "MYHOMESERVER1"}


@pytest.mark.parametrize(("model", "firmware", "inline", "deferred"), [
    ("F454", "010034", [ACT], [CU]),
    ("F454", "2.0.0", [CU, ACT], []),
    ("F454", None, [CU, ACT], []),
    ("H4684", "5.99.99", [], [CU]),
    ("H4684", "060000", [], []),
    ("H4684", "6.0.11", [], []),
    ("MH200", "2.1.2", [], [CU]),
    ("MH202", "1.0.24", [], []),
    ("F455", "1.0.76", [ACT], [CU]),
    ("F453", "2.0.10", [], [CU, ACT]),
    ("F453AV", None, [], [CU, ACT]),
    ("MH200N", None, [], [CU, ACT]),
    ("F450", None, [CU, ACT], []),
    ("F459", None, [CU, ACT, HUM], []),
    ("F461", None, [CU, ACT, HUM], []),
    ("F460", None, [], []),
    ("3488", None, [CU, ACT, HUM], []),
    ("MyHomeServer1", None, [CU, ACT, HUM], []),
    ("MH201", None, [CU, ACT], []),
    ("L4686SDK", None, [CU, ACT], []),
])
async def test_partition_after_gating(hass, model, firmware, inline, deferred):
    gw = _ready(hass, model)
    gw.gateway.firmware = firmware
    gw.send_paced = AsyncMock(side_effect=lambda frames, **kwargs: list(frames))
    await gw.initial_discovery()
    assert gw.central_discovery_pending == (CU in deferred)
    assert gw._actuator_sweep_done.is_set() == (ACT not in deferred)
    await gw.wait_for_actuator_sweep()
    assert await gw.wait_for_central_discovery()
    first, *later = gw.send_paced.await_args_list
    assert [f for f in first.args[0] if f.startswith("*#4*")] == inline
    assert [call.args[0] for call in later] == [[frame] for frame in deferred]
    assert all(call.kwargs == {"hold_sweep": False} for call in later)
    assert gw.central_status_just_asked == (CU in inline + deferred)
    assert bool(gw._all_humidity_swept_at) == (HUM in inline)
    assert not gw.has_central_unit  # ACK is transport evidence only.


@pytest.mark.parametrize("model", ["F461", "MH200N", "F455"])
@pytest.mark.parametrize("known", [True, False])
def test_one_schedule_honours_refusal_freshness_and_topology(hass, model, known):
    gw = _handler(hass, model)
    if known:
        gw.register_known_central_status("4-#0")
    assert gw._discovery_frames().count(CU) == 1
    for name, value in (("delegated_away_whos", {4}), ("is_follower", True)):
        with patch.object(MyHOMEGatewayHandler, name, new_callable=PropertyMock, return_value=value):
            assert not set(gw._discovery_frames()).intersection({ACT, CU, HUM})
    with patch.object(gw, "_profile_supports_who_tx", return_value=False):
        assert not set(gw._discovery_frames()).intersection({ACT, CU, HUM})
    refused = gw._refused_by_gateway
    with patch.object(gw, "_refused_by_gateway", side_effect=lambda f: f == CU or refused(f)):
        assert CU not in gw._discovery_frames()
        assert ACT in gw._discovery_frames()
    gw._central_status_swept_at = time.monotonic()
    assert CU not in gw._discovery_frames()


async def test_mh202_requires_local_knowledge_or_independent_evidence(hass):
    gw = _ready(hass, "MH202")
    for where in ("#0#1", "#0#4#01", "4-#0#3"):
        gw.register_known_central_status(where)
    assert CU not in gw._discovery_frames()
    gw.request_central_status()
    await gw._central_status_task
    assert _wire(gw) == [CU]
    gw.register_known_central_status("#0")
    assert CU not in gw._discovery_frames()
    gw._central_status_swept_at = 0
    assert gw._discovery_frames()[0] == CU


@pytest.mark.parametrize("result", ["nack", "error", "ack", "stop"])
async def test_central_drain_releases_before_pump_and_survives_failure(hass, result):
    gw = _handler(hass, "MH200N")
    gw._discovery_frames = lambda: [CU, ACT]
    central = hass.loop.create_future()
    actuator = hass.loop.create_future()
    started = asyncio.Event()
    calls = []

    async def send(cmd):
        assert gw._who4_paced_read_lock.locked() and not gw.sweep_active
        calls.append(str(cmd))
        if str(cmd) == CU:
            started.set()
            if result == "error":
                raise OSError("read failed")
            return central
        return actuator

    gw.send_status_request = send
    await gw.initial_discovery()
    assert gw.central_discovery_pending and not gw.initial_discovery_pending
    await started.wait()
    if result != "error":
        assert not await gw.wait_for_central_discovery(timeout=0)
        if result == "stop":
            gw._sender_stop.set()
        if result == "nack":
            central.cancel()
        else:
            central.set_result(0.0)
    assert await gw.wait_for_central_discovery()
    assert not gw.has_central_unit
    if result != "stop":
        assert not gw._actuator_sweep_done.is_set()
        actuator.set_result(0.0)
    await gw.wait_for_actuator_sweep()
    assert calls == ([CU] if result == "stop" else [CU, ACT])
    assert bool(gw._all_actuators_swept_at) == (result != "stop")
    assert not gw._central_status_in_flight
    if result != "stop":
        assert gw.central_status_just_asked == (result == "ack")


@pytest.mark.parametrize("model", ["F455", "MH200N"])
async def test_report_releases_routing_while_all_cu_polls_share_the_same_read(hass, model):
    gw = _handler(hass, model)
    gw._discovery_frames = lambda: [CU]
    started = asyncio.Event()
    receipt = hass.loop.create_future()

    async def send(command):
        assert gw._who4_paced_read_lock.locked()
        started.set()
        return receipt

    gw.send_status_request = AsyncMock(side_effect=send)
    await gw.initial_discovery()
    await started.wait()
    for frame in ("*#4*#0*20*1##", "*4*311*#2##", "*4*110*#3#4#01##", "*4*1103*#0#1##"):
        gw._event_dispatcher.note_central_unit(OWNHeatingEvent(frame))
    assert gw.central_discovery_pending and not gw.has_central_unit
    gw._event_dispatcher.note_central_unit(OWNHeatingEvent("*4*110*#3##"))
    assert await gw.wait_for_central_discovery(timeout=0)
    assert gw.has_central_unit and not gw.central_status_just_asked
    entity = _make_zone(gw, "#0", central=True)
    await entity._async_poll_if_needed()
    await entity.async_update()
    gw.request_central_status()
    await gw._ask_central_status()
    assert _wire(gw) == [CU]
    receipt.set_result(0.0)
    await gw._deferred_actuator_sweep_task
    assert gw.central_status_just_asked


@pytest.mark.parametrize("reason", ["restart", "disconnect", "inband", "auth", "unload", "before_start"])
async def test_deferred_cu_withdrawal_and_generation_identity(hass, reason):
    gw = _handler(hass, "F453")
    gw._discovery_frames = lambda: [CU, ACT]
    gw._wait_for_bus_quiet = AsyncMock()
    gw._on_event_connection_state_change(True)
    await gw.initial_discovery()
    old = gw._deferred_actuator_sweep_task
    if reason != "before_start":
        item = await asyncio.wait_for(gw.send_buffer.get(), 1)
        assert str(item["message"]) == CU
    if reason == "restart":
        await gw.initial_discovery()
        new = await asyncio.wait_for(gw.send_buffer.get(), 1)
        assert str(new["message"]) == CU
        assert gw.central_discovery_pending and not gw._actuator_sweep_done.is_set()
        gw._on_event_connection_state_change(False)
    elif reason == "auth":
        gw._on_auth_refused("password_error", "command")
    elif reason == "inband":
        gw._on_event_inband_reconnect()
    elif reason == "unload":
        await gw.close_listener()
    else:
        gw._on_event_connection_state_change(False)
    await gw.wait_for_actuator_sweep()
    assert await gw.wait_for_central_discovery()
    assert old.cancelled()
    while not gw.send_buffer.empty():
        assert gw.send_buffer.get_nowait() is None  # Shutdown sentinel.
    if reason != "before_start":
        assert item["written"].cancelled()
    if reason == "restart":
        assert new["written"].cancelled()
    assert not gw._central_status_swept_at and not gw._all_actuators_swept_at
    if reason != "unload":
        await gw.close_listener()


@pytest.mark.parametrize("operation", ["auto", "on", "off", "temperature"])
async def test_implicit_write_rechecks_serving_gateway_after_evidence(hass, operation):
    gw, target = _ready(hass), _ready(hass, "F455")
    gw._who4_target = lambda: target
    gw.send = AsyncMock(return_value=None)
    zone = _make_zone(gw, "2")
    target._central_discovery_done.clear()
    task = asyncio.create_task({
        "auto": lambda: zone.async_set_hvac_mode(HVACMode.AUTO),
        "on": zone.async_turn_on,
        "off": lambda: zone.async_set_hvac_mode(HVACMode.OFF),
        "temperature": lambda: zone.async_set_temperature(temperature=21),
    }[operation]())
    await asyncio.sleep(0)
    assert not task.done()
    gw.send.assert_not_awaited()
    target._event_dispatcher.note_central_unit(OWNHeatingEvent("*4*102*#0##"))
    await task
    assert "*#2" in str(gw.send.await_args.args[0])


async def test_implicit_timeout_and_explicit_or_slave_bypass(hass):
    gw = _ready(hass)
    gw._central_discovery_done.clear()
    gw.send = AsyncMock(return_value=None)
    gw.wait_for_central_discovery = AsyncMock(return_value=False)
    implicit = _make_zone(gw, "2")
    with pytest.raises(HomeAssistantError) as err:
        await implicit.async_set_temperature(temperature=21)
    assert err.value.translation_key == "central_discovery_pending"
    gw.send.assert_not_awaited()
    for explicit in (True, False):
        await _make_zone(gw, "2", standalone=explicit).async_set_temperature(temperature=21)
    four_zone_topology(gw).confirm(None, "2", "1")
    await implicit.async_set_temperature(temperature=21)
    assert [str(call.args[0]) for call in gw.send.await_args_list] == [
        "*#4*2*#14*0210*3##", "*#4*#2*#14*0210*3##", "*#4*2*#14*0210*3##",
    ]
    gw.wait_for_central_discovery.assert_awaited_once()


@pytest.mark.parametrize("reconnect", ["disconnect", "inband", "cancel_only"])
@pytest.mark.parametrize("background", [True, False])
async def test_replacement_poll_owns_deferred_central_barrier(hass, reconnect, background):
    gw = _ready(hass, "F455")
    gw._discovery_frames = lambda: [CU]
    gw._on_event_connection_state_change(True)
    central = _make_zone(gw, "#0", central=True)
    started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    replacement, finish = asyncio.Event(), asyncio.Event()

    async def send(frames, **kwargs):
        if not frames:
            return []
        assert frames == [CU]
        if not started.is_set():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                draining.set()
                await release.wait()
        replacement.set()
        await finish.wait()
        return frames

    gw.send_paced = AsyncMock(side_effect=send)
    await gw.initial_discovery()
    old = gw._deferred_actuator_sweep_task
    try:
        async with asyncio.timeout(2):
            await started.wait()
            assert gw._central_status_in_flight_session == (gw, gw.event_connections)
            assert central._poll_on_add_covered()
            if reconnect == "disconnect":
                gw._on_event_connection_state_change(False)
                assert gw.central_discovery_pending
                gw._on_event_connection_state_change(True)
            elif reconnect == "inband":
                gw._on_event_inband_reconnect()
            else:
                gw._cancel_deferred_actuator_sweep()
            assert old.cancelling() and not old.done()
            assert gw.central_discovery_pending and not gw._has_live_central_status_in_flight()
            assert not central._poll_on_add_covered()
            if background:
                gw.request_central_status()
                new = gw._central_status_task
            else:
                new = asyncio.create_task(gw.poll_central_status())
            await draining.wait()
            await replacement.wait()
            assert not old.done() and gw._central_status_in_flight is new
            assert gw._central_status_in_flight_session == (gw, gw.event_connections)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await old
            assert gw.central_discovery_pending and central._poll_on_add_covered()
            finish.set()
            await new
            assert not gw.central_discovery_pending and gw.central_status_just_asked
    finally:
        release.set()
        finish.set()
        await gw.close_listener()


async def test_expired_central_waiter_cannot_suppress_or_release_new_discovery(hass):
    gw = _ready(hass)
    release = asyncio.Event()

    async def sweep(frames):
        await release.wait()
        return frames

    gw.send_paced = AsyncMock(side_effect=sweep)
    async with gw._who4_startup_poll_lock:
        old = asyncio.create_task(gw.poll_central_status())
        await asyncio.sleep(0)
        assert CU not in gw._discovery_frames()
        gw.event_connections += 1
        assert CU in gw._discovery_frames()
        discovery = asyncio.create_task(gw.initial_discovery())
        await asyncio.sleep(0)
    await old
    assert gw._central_status_in_flight is discovery
    assert gw.central_discovery_pending and CU not in gw._discovery_frames()
    release.set()
    await discovery
    assert gw._central_status_in_flight is None and not gw.central_discovery_pending
    assert gw.send_paced.await_count == 1 and CU in gw.send_paced.await_args.args[0]


async def test_central_request_replaces_expired_background_waiter(hass):
    gw = _ready(hass)
    central = _make_zone(gw, "#0", central=True)
    async with gw._who4_startup_poll_lock:
        gw.request_central_status()
        await asyncio.sleep(0)
        old = gw._central_status_task
        assert central._poll_on_add_covered()
        gw.event_connections += 1
        assert not central._poll_on_add_covered()
        gw.request_central_status()
        await asyncio.sleep(0)
        new = gw._central_status_task
        assert new is not old and gw._central_status_in_flight is new
        assert gw._central_status_in_flight_session == (gw, gw.event_connections)
    await asyncio.gather(old, new)
    assert _wire(gw) == [CU]
    assert gw._central_status_in_flight is gw._central_status_in_flight_session is None


async def test_close_releases_pending_central_poll_before_cancellation_runs(hass):
    gw = _ready(hass)
    async with gw._who4_startup_poll_lock:
        gw.request_central_status()
        await asyncio.sleep(0)
        poll = gw._central_status_task
        assert poll is not None and gw._central_status_in_flight is poll
        await gw.close_listener()
        assert gw._central_status_in_flight is gw._central_status_in_flight_session is None
    await asyncio.gather(poll, return_exceptions=True)
    assert poll.cancelled() and not _wire(gw)


async def test_entity_starts_shared_poll_and_stopped_session_never_sends(hass):
    owner, target = _ready(hass), _ready(hass)
    owner._who4_target = lambda: target
    entity = _make_zone(owner, "#0", central=True)
    async with target._who4_startup_poll_lock:
        poll = asyncio.create_task(entity.async_update())
        await asyncio.sleep(0)
        assert target._central_status_in_flight is poll
        await target._ask_central_status()
        await entity._async_poll_if_needed()
        target.event_connections += 1
    await poll
    owner.send_status_request.assert_not_awaited()
    assert not target._central_status_in_flight
    await entity.async_update()
    assert _wire(owner) == [CU]
    assert target.central_status_just_asked
    await owner._ask_central_status()
    assert _wire(owner) == [CU]


@pytest.mark.parametrize("model", ["F450", "F454", "F459", "F455", "F461", "MH201", "L4686SDK"])
@pytest.mark.parametrize("delegated", [False, True])
async def test_startup_covers_pending_and_late_local_zones_before_pump_fallback(hass, model, delegated):
    target = _handler(hass, model)
    owner = _handler(hass, "F461") if delegated else target
    owner._who4_target = lambda: target
    target.send_paced = AsyncMock(side_effect=lambda frames, **kwargs: list(frames))
    owner.send_status_request = AsyncMock(return_value=None)
    for i in range(1, 71):
        owner.watch_zone_actuators(str(i))
    owner.request_zone_dimension("3#1", 20)
    owner.request_zone_dimension("0#1", 20)
    await target.initial_discovery()
    await target.wait_for_central_discovery()
    if delegated:
        owner._initial_discovery_done.set()
    await owner.wait_for_zone_requests()
    expected = ["*#4*3#1*20##"]
    if not target.pump_actuator_request_refused:
        expected.insert(0, "*#4*0#1*20##")
    batches = [call.args[0] for call in target.send_paced.await_args_list]
    assert sum(batch.count(ACT) for batch in batches) == 1
    if delegated:
        assert _wire(owner) == expected
    else:
        assert batches[-1] == expected
    owner.watch_zone_actuators("71")
    assert not owner._zone_requests
    assert not owner.startup_sweep_covers("71#4#01", 20)
    assert not owner.startup_sweep_covers("71#2", 20)


@pytest.mark.parametrize("force", [20, 60, 12])
@pytest.mark.parametrize("source", ["owner", "target"])
async def test_force_is_scoped_to_address_and_dimension_at_enqueue_and_snapshot(hass, force, source):
    owner, target = _handler(hass, "F461"), _handler(hass, "F459")
    owner._who4_target = lambda: target
    owner.send_status_request = AsyncMock(return_value=None)
    for where in ("2", "3"):
        for dim in (20, 60):
            owner.request_zone_dimension(where, dim)
    owner.request_zone_dimension("2", force, again=True)
    assert owner._zone_requests_again == {("2", force)}
    swept = owner if source == "owner" else target
    swept._note_startup_sweeps([HUM, ACT])
    owner._initial_discovery_done.set()
    await owner.wait_for_zone_requests()
    assert _wire(owner) == [HUM if force == 60 else f"*#4*2*{force}##"]
    assert not owner._zone_requests_again
    for dim in (20, 60):
        owner.request_zone_dimension("4", dim)
    assert not owner._zone_requests


async def test_routing_and_generation_specific_pump_fallback(hass):
    gw = _ready(hass, "F459")
    gw.gateway.profile = SimpleNamespace(model_name="F459", supports_interface_zone_requests=True)
    gw.request_zone_dimension("0#1", 20)
    await gw.wait_for_zone_requests()
    gw.request_zone_dimension("0#2", 20)
    gw.request_zone_dimension("1", 20)
    await gw.wait_for_zone_requests()
    assert _wire(gw) == [ACT, "*#4*1*20##"]
    gw._note_startup_sweeps([ACT, HUM])
    for dim in (20, 60):
        gw.request_zone_dimension("3#4#01", dim)
    await gw.wait_for_zone_requests()
    assert _wire(gw)[-2:] == ["*#4*3#4#01*20##", "*#4*3#4#01*60##"]
    gen_b = _ready(hass, "MH200N")
    gen_b._note_startup_sweeps([ACT])
    assert not gen_b.startup_sweep_covers("1", 20)
    gen_b.request_zone_dimension("1", 20)  # Refused zone form.
    gen_b.request_zone_dimension("1#2", 20)
    await gen_b.wait_for_zone_requests()
    assert _wire(gen_b) == ["*#4*1#2*20##"]


async def test_sweep_refusal_nack_and_new_session(hass):
    gw = _handler(hass, "F459")
    with patch.object(MyHOMEGatewayHandler, "humidity_request_refused", new_callable=PropertyMock, return_value=True):
        assert HUM not in gw._discovery_frames()
    gw.send_paced = AsyncMock(return_value=[])
    gw.request_zone_dimension("3", 60)
    gw.request_zone_dimension("3", 20)
    await gw.initial_discovery()
    await gw.wait_for_zone_requests()
    assert [call.args[0] for call in gw.send_paced.await_args_list[1:]] == [[HUM], ["*#4*3*20##"]]
    assert not gw._all_humidity_swept_at and not gw._all_actuators_swept_at
    gw._note_startup_sweeps([ACT, HUM])
    await gw.initial_discovery()
    assert not gw._all_humidity_swept_at and not gw._all_actuators_swept_at
    gw._note_startup_sweeps([ACT, HUM])
    gw._on_event_inband_reconnect()
    assert not gw._all_humidity_swept_at and not gw._all_actuators_swept_at


@pytest.mark.parametrize("late", [False, True])
async def test_yaml_humidity_recovery_only_for_unanswered_probe(hass, late):
    owner, target = _ready(hass), _ready(hass)
    owner._who4_target = lambda: target
    answered = _zone(hass, "2", gateway=owner, humidity=True)
    silent = _zone(hass, "3", gateway=owner, humidity=True)
    release = target.reserve_who4_discovery()
    if late:
        calls = [asyncio.create_task(zone.async_update()) for zone in (answered, silent)]
    else:
        calls = [asyncio.create_task(zone._async_poll_after_discovery()) for zone in (answered, silent)]
    await asyncio.sleep(0)
    _feed(answered, "*#4*2*60*48##")
    target._note_startup_sweeps([HUM])
    release()
    await asyncio.gather(*calls)
    assert [f for f in _wire(owner) if f.endswith("*60##")] == ["*#4*3*60##"]
    assert answered.current_humidity == 48
    assert not silent._humidity_reported


@pytest.mark.parametrize("frames", list(itertools.permutations((
    "*#4*3#1*20*0##", "*#4*3*60*48##", "*#4*3*0*0215##",
))))
async def test_valve_humidity_and_temperature_permutations(hass, frames):
    gw, zones = await _plant(hass, AsyncMock(return_value=False))
    await _receive(hass, gw, list(frames))
    await _after_the_sweep(hass, gw)
    (zone,) = zones
    assert zone.current_humidity == 48 and zone.current_temperature == 21.5
    assert zone.extra_state_attributes["actuators"] == {"1": "off"}


@pytest.mark.parametrize("humidity_first", [False, True])
async def test_valve_and_dim60_confirm_each_other_once(hass, humidity_first):
    read = AsyncMock(return_value=False)
    gw, zones = await _plant(hass, read)
    frames = ["*#4*3#1*20*0##", "*#4*3*60*48##"]
    if humidity_first:
        frames.reverse()
    await _receive(hass, gw, frames[:1])
    assert not zones
    await _receive(hass, gw, frames[1:])
    await _after_the_sweep(hass, gw)
    (zone,) = zones
    assert zone.current_humidity == 48
    assert zone.extra_state_attributes["actuators"] == {"1": "off"}
    read.assert_not_awaited()


async def test_yaml_probe_needs_current_session_evidence_after_reconnect(hass):
    gw = _ready(hass)
    zone = _zone(hass, "2", gateway=gw, humidity=True)
    _feed(zone, "*#4*2*60*48##")
    gw._on_event_inband_reconnect()
    gw._note_startup_sweeps([HUM])
    await zone.async_update()
    assert "*#4*2*60##" in _wire(gw)


async def test_deferred_task_creation_error_releases_reservations(hass):
    gw = _handler(hass, "F455")
    gw.send_paced = AsyncMock(return_value=[])
    with patch.object(type(hass), "async_create_background_task", side_effect=RuntimeError("shutdown")):
        with pytest.raises(RuntimeError, match="shutdown"):
            await gw.initial_discovery()
    assert not gw._who4_discovery_active and not gw.central_discovery_pending
    assert gw._actuator_sweep_done.is_set() and not gw.initial_discovery_pending


async def test_central_nack_does_not_certify_future_polls(hass):
    gw = _ready(hass)
    gw.send_paced = AsyncMock(side_effect=[[], [CU]])
    entity = _make_zone(gw, "#0", central=True)
    await entity.async_update()
    assert not gw.central_status_just_asked
    await gw._ask_central_status()
    assert gw.central_status_just_asked
    await entity.async_update()
    assert gw.send_paced.await_count == 2


async def test_previous_sweep_cannot_hide_a_silent_probe(hass):
    gw = _ready(hass)
    zone = _zone(hass, "2", gateway=gw, humidity=True)
    _feed(zone, "*#4*2*60*48##")
    await gw.initial_discovery()
    await zone._async_poll_after_discovery()
    assert _wire(gw).count(HUM) == 1
    assert _wire(gw).count("*#4*2*60##") == 1
