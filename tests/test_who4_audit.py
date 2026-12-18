"""Regression coverage for WHO 4 on shared, reconnecting and busy plants."""

import asyncio
import gc
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate import ClimateEntityFeature, HVACMode
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from OWNd.message import OWNHeatingEvent, OWNMessage
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import climate, gateway
from custom_components.myhome.binary_sensor import MyHOMEThermoPumpBinarySensor
from custom_components.myhome.const import (
    CONF_GENERATE_EVENTS,
    CONF_SERIAL_PORT,
    CONF_STANDALONE_ZONES,
    DOMAIN,
)
from custom_components.myhome.gateway import (
    ALL_ACTUATORS_REQUEST,
    ZoneReadGuard,
    four_zone_topology,
    who4_read_turn,
    who4_session,
    who4_stopped,
)
from custom_components.myhome.gateway_events import GatewayEventDispatcher
from custom_components.myhome.switch import MyHOMEThermoSwitch
from tests.test_climate_actuator_status import _feed, _zone
from tests.test_climate_scale70_wave2 import _ready, _wire
from tests.test_climate_scale70_wave5 import (
    DIAL,
    HEAT,
    NOMINAL,
    PLUS_TWO,
    TEMP,
    WRITE,
    _ack,
    _plant,
    _uncertain,
    _worker_plant,
    _writes,
)
from tests.test_climate_wave4 import _central, _flush, _report


@pytest.fixture(autouse=True)
def _fast(monkeypatch, fast_bus_pacing):
    monkeypatch.setattr(climate, "EMPTY_REPLY_SETTLE", 0.01)
    monkeypatch.setattr(climate, "SETPOINT_CONFIRM_TIMEOUT", 0.01)
    monkeypatch.setattr(gateway, "ZONE_REQUEST_COALESCE", 0)


@pytest.mark.parametrize("disconnect", [True, False])
async def test_echo_reader_never_waits_on_a_reply_it_must_deliver(hass, disconnect):
    handler = _ready(hass)
    dispatcher = GatewayEventDispatcher(handler)
    release = asyncio.Event()

    async def read(command):
        async with who4_read_turn(handler):
            await release.wait()

    handler.send_status_request.side_effect = read
    async with who4_read_turn(handler):
        for _ in range(2):
            await asyncio.wait_for(dispatcher.process_message(OWNMessage.parse("*#4*2*#14*0210*3##")), 1)
        assert _wire(handler) == ["*#4*2##"]
        task = dispatcher._zone_status_tasks["2"]
        if disconnect:
            handler._reset_who4_session()
    release.set()
    await asyncio.wait([task])
    assert task.cancelled() is disconnect
    assert not handler._who4_session_cleanup and not dispatcher._zone_status_tasks


@pytest.mark.parametrize("model", ["MH202", "MH201", "L4686SDK", "F461"])
@pytest.mark.parametrize("result", ["empty", "wrong_session", "report"])
async def test_only_clean_empty_ack_firmware_can_confirm_absence(hass, model, result):
    handler, zone = _plant(hass, model)
    zone._standalone_config = False
    _feed(zone, TEMP)

    def send(command):
        assert str(command) == DIAL
        written = _ack()
        written._written_under = (handler, -1) if result == "wrong_session" else who4_session(handler)
        written._empty_reply = True
        if result == "report":
            hass.loop.call_soon(_feed, zone, PLUS_TWO)
        return written

    handler.send_status_request.side_effect = send
    if result == "report":
        await zone.async_set_temperature(temperature=23)
        assert _writes(handler) == ["*#4*#2*#14*0210*3##"]
    elif result == "empty" and model != "F461":
        await zone.async_set_temperature(temperature=23)
        assert zone._offset_read.state == "confirmed_unsupported"
        assert _writes(handler) == ["*#4*#2*#14*0230*3##"]
    else:
        await _uncertain(zone)
        assert not _writes(handler)
    await zone._offset_read.task


@pytest.mark.parametrize("model", ["F455", "F461", "MH202"])
@pytest.mark.parametrize("result", ["fresh", "silent", "error", "reconnect"])
async def test_reconnect_write_reproves_temperature_without_waiting_for_pass_b(hass, model, result):
    handler, zone = _plant(hass, model)
    handler.is_connected = True
    handler.event_connections = 1
    _feed(zone, TEMP)
    handler._schedule_actuator_lock_resync = MagicMock()
    handler._on_event_inband_reconnect()
    assert not zone._temperature_reported_in_session()
    handler._silent_probes = 70
    handler._silent_probes_done.clear()

    def read(command):
        if command.dimension == 0:
            if result == "error":
                raise OSError
            if result != "silent":
                _feed(zone, TEMP)
            if result == "reconnect":
                handler.event_connections += 1
            return _ack()
        written = hass.loop.create_future()
        written._written_under = who4_session(handler)
        if model == "MH202":
            written._empty_reply = True
            written.set_result(1.0)
        else:
            written._clean_refusal = written._gateway_nack = True
            written.cancel()
        return written

    handler.send_status_request.side_effect = read
    release = handler.reserve_who4_discovery()
    try:
        async with handler._who4_startup_poll_lock, asyncio.timeout(1):
            if result == "fresh":
                await zone.async_set_temperature(temperature=23)
                assert _writes(handler) == ["*#4*2*#14*0230*3##"]
                assert zone._offset_read.state == "confirmed_unsupported"
            else:
                await _uncertain(zone)
                assert not _writes(handler)
    finally:
        release()
    assert _wire(handler).count("*#4*2*0##") == 1
    if model == "F455":
        assert _wire(handler)[0] == "*#4*2*0##"


async def test_failed_echo_status_read_retrieves_error(hass):
    handler = _ready(hass)
    dispatcher = GatewayEventDispatcher(handler)
    handler.send_status_request.side_effect = OSError("status transport failed")
    with patch.object(hass.loop, "call_exception_handler") as errors:
        dispatcher._request_zone_status("2")
        await hass.async_block_till_done()
        assert not dispatcher._zone_status_tasks and not handler._who4_session_cleanup
        gc.collect()
        errors.assert_not_called()


async def test_write_probe_timeout_after_last_waiter(hass, monkeypatch):
    handler, zone = _plant(hass, "F455")
    handler.is_connected = True
    monkeypatch.setattr(climate, "OFFSET_ADMISSION_TIMEOUT", 0.01)
    with patch.object(hass.loop, "call_exception_handler") as errors:
        async with handler._who4_paced_read_lock:
            await _uncertain(zone)
            # HA's general drain skips cancelling tasks. Wait for the inner
            # timeout and cleanup without consuming the task's exception.
            if handler._write_probes:
                await asyncio.wait(tuple(handler._write_probes.values()))
        assert not handler._write_probes and not handler._who4_session_cleanup
        gc.collect()
        errors.assert_not_called()


async def test_reset_cancels_pending_write_probe(hass):
    handler = _ready(hass)
    handler.is_connected = True
    async with handler._who4_paced_read_lock:
        waiter = asyncio.create_task(handler.probe_for_zone_write("2", timeout=1))
        await asyncio.sleep(0)
        probe, = handler._write_probes.values()
        handler._reset_who4_session()
        cancelled = probe.cancelling()
    await asyncio.gather(waiter, return_exceptions=True)
    assert cancelled and probe.cancelled()
    assert not _wire(handler) and not handler._write_probes and not handler._who4_session_cleanup


async def test_concurrent_probe_waiters_share_one_request(hass):
    handler = _ready(hass, "F455")
    handler.is_connected = True
    async with handler._who4_paced_read_lock:
        readers = [asyncio.create_task(handler.probe_for_zone_write("2", timeout=1)) for _ in range(20)]
        await asyncio.sleep(0)
        assert len(handler._write_probes) == 1
    await asyncio.gather(*readers)
    assert _wire(handler) == ["*#4*2*0##"]
    assert not handler._write_probes


async def test_delegated_evidence_and_startup_follow_both_live_gateways(hass):
    owner, zone = _plant(hass, "MH200")
    target = _ready(hass, "F454")
    owner._who4_target = lambda: target
    owner.event_connections = 3
    target.event_connections = 5
    target.gateway.firmware = "2.0.51"
    assert owner.asks_every_actuator_at_start and not owner._defer_central_status
    assert owner._heating_startup_requests() == target._heating_startup_requests()
    session = who4_session(owner)

    def read(command):
        for frame in (TEMP, PLUS_TWO):
            msg = OWNHeatingEvent(frame)
            msg._source_gateway = owner
            assert who4_session(owner, msg) == session
            zone.handle_event(msg)
        return _ack()

    owner.send_status_request.side_effect = read
    await zone.async_set_temperature(temperature=23)
    await zone._offset_read.task
    assert zone._temperature_reported_in_session() and _writes(owner) == [WRITE]
    owner.event_connections += 1
    assert who4_stopped(session) and not zone._temperature_reported_in_session()
    session = who4_session(owner)
    target.event_connections += 1
    assert who4_stopped(session)
    with patch.object(type(target), "is_secondary", True):
        target._get_primary_gateway = lambda: owner
        assert who4_session(target) == who4_session(owner)


async def test_delegated_schedule_keeps_primary_season_and_secondary_number(hass):
    entity = _central()
    primary = entity._gateway_handler
    target = _ready(hass, "F461")
    primary._who4_target = lambda: target
    target.event_connections = 9
    _report(entity, "102", source=primary)
    _report(entity, "3102", source=target, polled=True)
    assert entity._schedule_confirmation.season == "heating"
    _report(entity, "3101", source=primary)
    await _flush(entity)
    assert entity._program == 2


async def test_delegated_timed_manual_uses_one_confirmation(hass):
    entity = _central()
    primary = entity._gateway_handler
    target = _ready(hass)
    primary._who4_target = lambda: target
    target.event_connections = 9
    for receiver in (primary, target):
        _report(entity, "312#0230#03", source=receiver)
        await _flush(entity)
    assert primary.send_status_request.await_count == 1


async def test_delegated_poll_listener_recognizes_primary_event(hass):
    entity = _central()
    primary = entity._gateway_handler
    target = _ready(hass)
    primary._who4_target = lambda: target
    target.event_connections = 9
    _report(entity, "1103", source=primary)
    await _flush(entity)
    notify = four_zone_topology(target).poll_listeners["*#4*#0#1##"]()
    msg = OWNHeatingEvent("*4*1103*#0#1##")
    msg._source_gateway = target
    msg._from_status_request = msg._status_request_duplicate = True
    msg._status_request_session = target.event_connections
    msg._status_request_frame = "*#4*#0#1##"
    msg._who4_read_session = who4_session(primary)
    notify(msg)
    assert entity._program == 3


@pytest.mark.parametrize(("mode", "direct"), [
    (HVACMode.OFF, "*4*303*2##"), (HVACMode.HEAT, "*4*1*2##"), (HVACMode.COOL, "*4*0*2##"),
])
@pytest.mark.parametrize(("model", "result"), [
    *(("F461", result) for result in ("central", "direct", "silent", "nack", "weak", "superseded", "lost")),
    *((model, "direct") for model in ("F454", "MyHomeServer1", "MH202", "MH201")),
])
async def test_mode_fallback_requires_matching_zone_evidence(hass, mode, direct, model, result):
    handler, zone = _plant(hass, model)
    handler.has_central_unit = True
    zone._standalone_config = None
    _feed(zone, NOMINAL)

    def send(command):
        if str(command) != direct:
            if result == "central":
                _feed(zone, "*4*110*#2##")
            if result == "superseded":
                zone._begin_zone_intent()
        elif result == "direct":
            _feed(zone, direct)
        elif result in ("nack", "lost"):
            failed = hass.loop.create_future()
            failed._gateway_nack = result == "nack"
            failed.cancel()
            return failed
        elif result == "weak":
            return None
        return _ack()

    handler.send.side_effect = send
    if result == "nack":
        with pytest.raises(HomeAssistantError) as err:
            await zone.async_set_hvac_mode(mode)
        assert err.value.translation_key == "zone_command_refused"
    else:
        await zone.async_set_hvac_mode(mode)
    assert zone._standalone_detected is (result == "direct")
    assert len(_writes(handler)) == (1 if result in ("central", "superseded") else 2)
    if len(_writes(handler)) == 2:
        assert _writes(handler)[-1] == direct
    assert zone._mode_check is None


@pytest.mark.parametrize(("mode", "direct"), [
    (HVACMode.OFF, "*4*303*2##"), (HVACMode.HEAT, "*4*1*2##"), (HVACMode.COOL, "*4*0*2##"),
])
@pytest.mark.parametrize("result", ["empty", "central", "standalone", "readback", "mismatch", "stale"])
async def test_f455_mode_requires_thermostat_report_after_echo(hass, mode, direct, result):
    handler, zone = _plant(hass, "F455")
    handler.has_central_unit = True
    zone._standalone_config = None
    _feed(zone, NOMINAL)

    def send(command):
        if str(command) == direct:
            _feed(zone, direct, direct)
            if result == "standalone":
                _feed(zone, "*#4*2*12*0220*3##", direct)
            if result == "central":
                hass.loop.call_soon(_feed, zone, "*4*110*#2##")
            if result == "mismatch":
                other = "*4*1*2##" if mode == HVACMode.COOL else "*4*0*2##"
                _feed(zone, "*#4*2*12*0220*3##", other, direct)
            if result == "stale":
                stale = OWNHeatingEvent("*#4*2*12*0220*3##")
                stale._who4_read_session = (handler, -1)
                zone.handle_event(stale)
                _feed(zone, direct, "*#4*2*12##", direct)
        else:
            _feed(zone, "*4*303*#2##" if mode == HVACMode.OFF else "*4*310*#2##")
            assert not zone._central_zone_seen
        return _ack()

    def read(command):
        if result == "readback" and command.dimension == 12:
            _feed(zone, "*#4*2*12*0220*3##", direct)
        return _ack()

    handler.send.side_effect = send
    handler.send_status_request.side_effect = read
    await zone.async_set_hvac_mode(mode)
    await handler.wait_for_zone_requests()
    assert _writes(handler)[-1] == direct
    assert zone._standalone_detected is (result in ("standalone", "readback"))
    if result in ("empty", "readback"):
        assert "*#4*2*12##" in _wire(handler)


@pytest.mark.parametrize("block", ["configured", "seen", "MH200", "F453"])
async def test_no_direct_mode_for_known_controlled_or_refused(hass, block):
    handler, zone = _plant(hass, block if block in ("MH200", "F453") else "F461")
    handler.has_central_unit = True
    handler.send.return_value = _ack()
    zone._standalone_config = False if block == "configured" else None
    zone._central_zone_seen = block == "seen"
    await zone.async_set_hvac_mode(HVACMode.OFF)
    assert _writes(handler) == ["*4*303*#2##"]


@pytest.mark.parametrize("sides", ["5*0", "5*5"])
async def test_central_season_flip_refreshes_fan_visit_only_once(hass, sides):
    handler, zone = _plant(hass)
    handler.has_central_unit = True
    zone._standalone_config = False
    _feed(zone, HEAT, f"*#4*2*19*{sides}##", "*#4*2*11*3##")
    await handler.wait_for_zone_requests()
    handler.send_status_request.reset_mock()
    zone._handle_central_mode_update(HVACMode.COOL)
    assert zone.supported_features & ClimateEntityFeature.FAN_MODE
    assert zone._season_side(zone._season) == "cooling"
    await handler.wait_for_zone_requests()
    _feed(zone, "*#4*2*11*2##")
    zone._handle_central_mode_update(HVACMode.COOL)
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*11##"]


@pytest.mark.parametrize("model", ["MH202", "H4684", "MH200"])
@pytest.mark.parametrize("standalone", [None, True])
async def test_passive_hydration_probes_fan_sides_without_actuator_sweep(hass, model, standalone):
    handler = _ready(hass, model)
    zone = _zone(hass, gateway=handler, fan=None)
    handler.has_central_unit = True
    zone._standalone_config = standalone
    _feed(zone, TEMP, NOMINAL, "*4*0*2##" if standalone else "*4*210*#2##", "*#4*2*13*00##")

    def read(command):
        if command.dimension == 19:
            _feed(zone, "*#4*2*19*5*0##")
        return _ack()

    handler.send_status_request.side_effect = read
    await zone._poll_if_silent(0)
    await handler.wait_for_zone_requests()
    assert _wire(handler).count("*#4*2*19##") == 1
    assert zone.supported_features & ClimateEntityFeature.FAN_MODE
    assert ("*#4*2*11##" in _wire(handler)) == (model == "MH202")


@pytest.mark.parametrize(("standalone", "fan"), [(False, None), (True, False), (None, False)])
async def test_passive_fan_probe_respects_explicit_opt_out(hass, standalone, fan):
    handler = _ready(hass, "MH202")
    zone = _zone(hass, gateway=handler, fan=fan)
    zone._standalone_config = standalone
    _feed(zone, TEMP, NOMINAL, "*4*0*2##", "*#4*2*13*00##")
    await zone._poll_if_silent(0)
    await handler.wait_for_zone_requests()
    assert "*#4*2*19##" not in _wire(handler)


async def test_writer_pair_survives_slow_quiet_gap_and_discovery(hass, monkeypatch):
    handler, zone = _plant(hass)
    now = [1000.0]
    monkeypatch.setattr(climate, "time", SimpleNamespace(monotonic=lambda: now[0]))
    release = handler.reserve_who4_discovery()
    _feed(zone, HEAT, "*#4*2*13*6##")

    async def read(command):
        if command.dimension == 12:
            _feed(zone, "*#4*2*12*0220*3##")
            now[0] += 5
            assert zone._offset_pair.timer is None
        else:
            _feed(zone, NOMINAL)
        return _ack()

    handler.send_status_request.side_effect = read
    try:
        async with asyncio.timeout(1):
            await zone.async_set_temperature(temperature=23)
    finally:
        release()
    await handler.wait_for_zone_requests()
    assert _wire(handler) == ["*#4*2*12##", "*#4*2*14##"]
    assert _writes(handler) == [WRITE]


async def test_inband_resync_and_sweep_guard_cleanup(hass):
    handler = _ready(hass)
    handler._schedule_actuator_lock_resync = MagicMock()
    sync = AsyncMock()
    handler.config_entry.runtime_data = SimpleNamespace(expose_manager=SimpleNamespace(async_sync_all=sync))
    handler.watch_zone_actuators("2", poll=False)
    handler._on_event_inband_reconnect()
    await handler.wait_for_zone_requests()
    sync.assert_awaited_once()
    assert _wire(handler) == [ALL_ACTUATORS_REQUEST]
    guards = [ZoneReadGuard(lambda: True, MagicMock(), MagicMock()) for _ in range(3)]
    handler._all_actuators_swept_at = 0
    handler.request_zone_dimension("2", 20, guard=guards[0])
    handler._note_startup_sweeps([ALL_ACTUATORS_REQUEST])
    handler._zone_guards["*#4*3*20##"] = guards[1]
    handler.request_zone_dimension("3", 20, guard=guards[2])
    await handler.wait_for_zone_requests()
    for guard in guards:
        guard.finish.assert_called_once_with(False)
    assert not handler._zone_guards


@pytest.mark.parametrize("model", ["F450", "F454", "F459", "F461"])
async def test_explicit_pump_update_and_first_off(hass, model):
    handler = _ready(hass, model)
    common = dict(
        hass=hass, name="Pump", entity_name=None, icon=None, device_id="0#1", where="0#1",
        actuator="1", interface=None, device_class=None, manufacturer="BTicino", model="Pump", gateway=handler,
    )
    pump = MyHOMEThermoPumpBinarySensor(**common)
    switch = MyHOMEThermoSwitch(**common, zone="0", icon_on=None, turn_on_command=None, turn_off_command=None)
    for entity in (pump, switch):
        entity.async_write_ha_state = MagicMock()
        _feed(entity, "*4*4001#5*0#1##")
        assert entity.extra_state_attributes["requesting_zones"] == [5]
        _feed(entity, "*#4*0#1*20*0##")
        assert not entity.extra_state_attributes["requesting_zones"]
        await entity.async_update()
    expected = "*#4*0#1*20##" if model == "F461" else ALL_ACTUATORS_REQUEST
    assert _wire(handler) == [expected] * 2


@pytest.mark.parametrize("source", ["serial", "registry"])
async def test_unloaded_zigbee_serial_has_no_thermostat_options(hass, source):
    mac = "00:12:4b:00:11:22:33:44"
    data = {CONF_NAME: "Kitchen USB", CONF_SERIAL_PORT: "/dev/test", CONF_MAC: mac}
    if source == "serial":
        data["model_source"] = source
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    if source == "registry":
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, mac)},
            connections={(dr.CONNECTION_ZIGBEE, mac)}, model="Legrand 3578",
        )
    flow = hass.config_entries.options
    menu = await flow.async_init(entry.entry_id)
    form = await flow.async_configure(menu["flow_id"], {"next_step_id": "user"})
    assert CONF_STANDALONE_ZONES not in form["data_schema"].schema


@pytest.mark.parametrize("model", ["L4686SDK", "3578"])
async def test_wired_serial_can_save_standalone_zones(hass, model):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: "000350000001", CONF_NAME: model, CONF_SERIAL_PORT: "/dev/test"})
    entry.add_to_hass(hass)
    flow = hass.config_entries.options
    menu = await flow.async_init(entry.entry_id)
    form = await flow.async_configure(menu["flow_id"], {"next_step_id": "user"})
    assert (CONF_STANDALONE_ZONES in form["data_schema"].schema) == (model == "L4686SDK")
    if model == "L4686SDK":
        with patch("custom_components.myhome.async_setup_entry", return_value=True):
            result = await flow.async_configure(form["flow_id"], {CONF_GENERATE_EVENTS: True, CONF_STANDALONE_ZONES: "2, 7"})
            await hass.async_block_till_done()
        assert result["data"][CONF_STANDALONE_ZONES] == ["2", "7"]


@pytest.mark.parametrize("interrupted", [False, True])
async def test_worker_empty_dial_ack_requires_same_open_stream(hass, monkeypatch, interrupted):
    handler, zone, session = _worker_plant(hass, monkeypatch)
    handler.gateway.model_name = "MH202"
    handler.gateway.profile = gateway.get_gateway_profile("MH202")
    _feed(zone, TEMP)

    async def send(message, is_status_request):
        if interrupted:
            session._stream_writer = object()
        return True

    session.send.side_effect = send
    worker = asyncio.create_task(handler.sending_loop(0))
    handler.sending_workers.append(worker)
    try:
        if interrupted:
            await _uncertain(zone)
        else:
            await zone.async_set_temperature(temperature=23)
            assert zone._offset_read.state == "confirmed_unsupported"
    finally:
        handler.send_buffer.put_nowait(None)
        await worker


async def test_ninety_simultaneous_writers_with_nonnumeric_dials(hass):
    handler, _ = _plant(hass)
    zones = {n: _zone(hass, str(n), gateway=handler) for n in range(1, 91)}
    for n, zone in zones.items():
        _feed(zone, f"*4*1*{n}##", f"*#4*{n}*0*0210##")

    def read(command):
        number = int(str(command).split("*")[2])
        values = {13: "6" if number % 3 == 0 else "02", 12: "0220*3", 14: "0200*3"}
        _feed(zones[number], f"*#4*{number}*{command.dimension}*{values[command.dimension]}##")
        return _ack()

    handler.send_status_request.side_effect = read
    release = handler.reserve_who4_discovery()
    try:
        async with asyncio.timeout(10):
            await asyncio.gather(*(zone.async_set_temperature(temperature=23) for zone in zones.values()))
    finally:
        release()
    await handler.wait_for_zone_requests()
    assert set(_writes(handler)) == {f"*#4*{n}*#14*0210*3##" for n in zones}
    assert len(_wire(handler)) == 150
    assert not handler._who4_urgent and not handler._zone_guards


async def test_queued_writer_pair_releases_observers_on_interrupted_send(hass):
    handler, zone = _plant(hass)
    _feed(zone, HEAT, "*#4*2*13*6##")
    handler.send_paced = AsyncMock(side_effect=OSError("interrupted"))
    with pytest.raises(OSError, match="interrupted"):
        await handler.promote_offset_pair("2")
    await handler.wait_for_zone_requests()
    assert zone._offset_pair is None
    await handler.promote_offset_pair("2")
    handler.send_paced.assert_awaited_once()


async def test_withdrawn_writer_during_temperature_probe(hass):
    handler, zone = _plant(hass, "F461")
    handler.is_connected = True

    def send(command):
        if command.dimension == 0:
            zone._on_zone_remove()
            return _ack()
        failed = hass.loop.create_future()
        failed._clean_refusal = True
        failed._written_under = who4_session(handler)
        failed.cancel()
        return failed

    handler.send_status_request.side_effect = send
    await zone.async_set_temperature(temperature=23)
    assert not _writes(handler)


def test_refused_zone_read_uses_only_a_local_supported_broadcast(hass):
    handler = _ready(hass, "F455")
    assert gateway.actuator_status_frame(handler, "2") == ALL_ACTUATORS_REQUEST
    assert gateway.actuator_status_frame(handler, "2#4#01") is None


async def test_send_status_request_from_sending_worker_does_not_inline_pace_self(hass):
    """A WHO=4 status request queued from inside a sending worker must not deadlock waiting on itself."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: "00:03:50:aa:99:01", CONF_NAME: "F461"})
    entry.add_to_hass(hass)
    handler = gateway.MyHOMEGatewayHandler(hass, entry)
    current = asyncio.current_task()
    assert current is not None
    handler.sending_workers = [current]
    handler._send_status_request = AsyncMock(return_value=_ack())
    handler.pace_startup_status_write = AsyncMock()
    written = await handler.send_status_request(OWNMessage.parse("*#4*1##"))
    assert written.done()
    handler._send_status_request.assert_awaited_once()
    handler.pace_startup_status_write.assert_not_awaited()
