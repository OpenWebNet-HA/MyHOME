"""ZigBee & IEEE EUI-64 calibration, echo window, zero-padding, and overview hardening tests."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from OWNd.message import OWNAutomationCommand, OWNMessage
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES, DOMAIN
from custom_components.myhome.cover import (
    CoverCalibrationHub,
    MyHOMECover,
    _canonical_from_zero_padded,
    _legacy_zero_padded_key,
    _stored_calibration,
    async_stop_cover_calibration,
    get_last_calibration_trace,
)
from custom_components.myhome.cover_calibration import (
    _normalize_mac,
    _record_calibration_frame,
    begin,
    get_calibration_hub,
)
from custom_components.myhome.cover_motion import ECHO_WINDOW, ZIGBEE_ECHO_WINDOW
from custom_components.myhome.cover_profiles import bind_cover, get_store
from custom_components.myhome.cover_settings_api import overview
from tests.test_panel_cover_calibration import act

EUI64 = "00:11:22:33:44:55:66:77"
ZB_WHERE = "32818401#9"


@pytest.fixture(autouse=True)
def _fresh_hubs():
    CoverCalibrationHub.reset_for_tests()
    yield
    CoverCalibrationHub.reset_for_tests()


@pytest.fixture
async def zigbee_plant(hass):
    """Real ZigBee cover bound to a cover profile store alongside an SCS cover."""
    registry = er.async_get(hass)

    zb_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": EUI64, "serial_port": "/dev/ttyUSB0"},
        state=ConfigEntryState.LOADED,
    )
    zb_entry.add_to_hass(hass)
    zb_gateway = SimpleNamespace(
        mac=EUI64,
        unique_id=EUI64,
        available=True,
        device_registry_id=None,
        send=AsyncMock(),
        log_id="zigbee-test",
        is_zigbee_address_family=True,
        config_entry=zb_entry,
        automation_status_listeners=set(),
    )
    zb_gateway.is_who_available = lambda who: zb_gateway.available

    zb_cover = MyHOMECover(
        hass,
        "ZigBee Shutter",
        "ZigBee Shutter",
        ZB_WHERE,
        "2",
        ZB_WHERE,
        None,
        False,
        "Legrand / BTicino",
        "ZigBee Shutter",
        zb_gateway,
        travel_time=30,
    )
    zb_record = registry.async_get_or_create(
        "cover", DOMAIN, zb_cover.unique_id, config_entry=zb_entry
    )
    zb_cover.entity_id = zb_record.entity_id
    zb_cover.hass = hass
    zb_cover.async_write_ha_state = MagicMock()
    zb_cover.async_schedule_update_ha_state = MagicMock()
    zb_cover.async_on_remove = MagicMock()
    await bind_cover(hass, zb_cover)

    scs_mac = "00:03:50:00:00:01"
    scs_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": scs_mac},
        state=ConfigEntryState.LOADED,
    )
    scs_entry.add_to_hass(hass)
    scs_gateway = SimpleNamespace(
        mac=scs_mac,
        unique_id=scs_mac,
        available=True,
        device_registry_id=None,
        send=AsyncMock(),
        log_id="scs-test",
        config_entry=scs_entry,
        automation_status_listeners=set(),
    )
    scs_gateway.is_who_available = lambda who: scs_gateway.available

    scs_cover = MyHOMECover(
        hass,
        "SCS Shutter",
        "SCS Shutter",
        "11",
        "2",
        "11",
        None,
        False,
        "BTicino",
        "Standard",
        scs_gateway,
        travel_time=30,
    )
    scs_record = registry.async_get_or_create(
        "cover", DOMAIN, scs_cover.unique_id, config_entry=scs_entry
    )
    scs_cover.entity_id = scs_record.entity_id
    scs_cover.hass = hass
    scs_cover.async_write_ha_state = MagicMock()
    scs_cover.async_schedule_update_ha_state = MagicMock()
    scs_cover.async_on_remove = MagicMock()
    await bind_cover(hass, scs_cover)

    yield SimpleNamespace(
        zb_entry=zb_entry,
        zb_gateway=zb_gateway,
        zb_cover=zb_cover,
        zb_record=zb_record,
        scs_entry=scs_entry,
        scs_gateway=scs_gateway,
        scs_cover=scs_cover,
        scs_record=scs_record,
    )
    zb_cover._cancel_stop_task()
    scs_cover._cancel_stop_task()


def _make_queue(hass, gateway):
    queue = []

    def enqueue(message, guard, lock):
        fut = hass.loop.create_future()
        queue.append((message, guard, lock, fut))
        return fut

    gateway.async_queue_calibration = enqueue
    return queue


async def test_normalize_mac_hub_trace_and_stop_support_eui64(hass):
    """8-octet IEEE EUI-64 identifiers normalize consistently across calibration hub APIs."""
    assert _normalize_mac(None) is None
    assert _normalize_mac("   ") is None
    for variant in (
        "AA:BB:CC:DD:EE:FF:00:11",
        "aa-bb-cc-dd-ee-ff-00-11",
        "AABBCCDDEEFF0011",
        "aa.bb.cc.dd.ee.ff.00.11",
    ):
        assert _normalize_mac(variant) == "aa:bb:cc:dd:ee:ff:00:11"

    gw = SimpleNamespace(mac="AA-BB-CC-DD-EE-FF-00-11")
    hub = get_calibration_hub(gw)
    assert hub.mac == "aa:bb:cc:dd:ee:ff:00:11"

    _record_calibration_frame(gw, direction="rx", raw="*2*1*32818401#9##", where=ZB_WHERE)
    trace = get_last_calibration_trace(gateway_mac="AABBCCDDEEFF0011", hass=hass)
    assert len(trace) == 1
    assert trace[0]["where"] == ZB_WHERE

    gen = hub.begin_batch()
    assert await async_stop_cover_calibration(hass=hass, gateway_mac="00:00:00:00:00:00:00:01") is False
    assert hub.is_batch_stopped(gen) is False

    stopped = await async_stop_cover_calibration(hass=hass, gateway_mac="AA:BB:CC:DD:EE:FF:00:11")
    assert stopped is True
    assert hub.is_batch_stopped(gen) is True


async def test_guided_session_uses_zigbee_echo_window_at_all_sites(hass, zigbee_plant):
    """Guided CalibrationSession honors cover._echo_window (4.0 s) on ZigBee covers."""
    queue = _make_queue(hass, zigbee_plant.zb_gateway)
    clock = [100.0]
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    req = {
        "id": 1,
        "entry_id": zigbee_plant.zb_entry.entry_id,
        "entity_id": zigbee_plant.zb_record.entity_id,
        "revision": 0,
        "mode": "guided",
        "slats": True,
        "client_id": "owner",
    }

    with patch("custom_components.myhome.cover_calibration.monotonic", side_effect=lambda: clock[0]):
        session = await begin(hass, connection, req)
        try:
            assert session.echo_window() == ZIGBEE_ECHO_WINDOW == 4.0
            cal = SimpleNamespace(session=session)

            # Site 1: premature stop inside echo window in bus_event (cover_calibration.py).
            await act(cal, "open")
            _, guard, _, fut = queue[-1]
            assert guard()
            fut.set_result(clock[0])
            clock[0] += 0.2
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*1*{ZB_WHERE}##"))
            assert session.phase == "opening"

            # Stop at 2.5 s (past SCS 1.5 s, inside ZigBee 4.0 s) must be ignored as echo.
            clock[0] += 2.5
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*0*{ZB_WHERE}##"))
            assert session.motor_stopped is False
            assert session.phase == "opening"

            # Stop at 4.2 s (past ZigBee 4.0 s) calls motor_stop() -> arrive() -> confirm_open.
            clock[0] += 1.7
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*0*{ZB_WHERE}##"))
            assert session.phase == "confirm_open"
            assert session.values["opening_time"] == pytest.approx(4.2)
            assert session.run_end is not None

            # Site 2: late opening status 2.5 s after run_end is ignored on ZigBee (inside 4.0 s).
            clock[0] += 2.5
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*1*{ZB_WHERE}##"))
            assert session.phase == "confirm_open"

            # Complete closing run to reach confirm_lift -> lifting -> lift_off_stop_written.
            await act(cal, "close")
            _, guard, _, fut = queue[-1]
            assert guard()
            fut.set_result(clock[0])
            clock[0] += 0.2
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*2*{ZB_WHERE}##"))
            clock[0] += 15.0
            await act(cal, "endpoint")
            assert session.phase == "confirm_lift"

            # Site 3: lift_off_stop_written schedules grace deadline at write + 4.0 s.
            await act(cal, "open")
            _, guard, _, fut = queue[-1]
            assert guard()
            fut.set_result(clock[0])
            clock[0] += 0.2
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*1*{ZB_WHERE}##"))
            clock[0] += 3.0

            scheduled: list[float] = []
            orig_call_later = hass.loop.call_later

            def _capture_call_later(delay, callback, *args):
                scheduled.append(delay)
                return orig_call_later(delay, callback, *args)

            await act(cal, "lift")
            _, guard, _, stop_fut = queue[-1]
            assert guard()
            with patch.object(hass.loop, "call_later", side_effect=_capture_call_later):
                stop_fut.set_result(clock[0])
                await asyncio.sleep(0)
            assert any(d == pytest.approx(ZIGBEE_ECHO_WINDOW, abs=0.05) for d in scheduled)
            session.lift_off_stopped()

            # Site 4: back_event ignores stop inside ZigBee 4.0 s echo window, accepts at >= 4.0 s.
            await act(cal, "repeat")
            _, guard, _, stop_fut = queue[-1]
            assert guard()
            stop_fut.set_result(clock[0])
            await asyncio.sleep(0)
            assert session.settle is not None
            session.settle.cancel()
            session.go_back()
            _, guard, _, back_fut = queue[-1]
            assert guard()
            back_fut.set_result(clock[0])
            clock[0] += 0.2
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*2*{ZB_WHERE}##"))
            assert session.back_stage == "running"

            # 2.5 s elapsed (>= 2.0 s ALREADY_THERE_SECONDS, >= 1.5 s SCS, < 4.0 s ZigBee): ignored.
            clock[0] += 2.5
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*0*{ZB_WHERE}##"))
            assert session.phase == "reclosing"
            assert session.back_stage == "running"

            # 4.2 s elapsed (>= 4.0 s ZigBee): ends reclosing -> confirm_lift.
            clock[0] += 1.7
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*0*{ZB_WHERE}##"))
            assert session.phase == "confirm_lift"
        finally:
            session.close()
            session.reservation.completed()


async def test_geometry_session_uses_zigbee_echo_window_at_auto_rest_and_await_stop(
    hass, zigbee_plant
):
    """GeometryCalibrationSession honors 4.0 s echo_window in _auto_rest and _await_stop_status."""
    queue = _make_queue(hass, zigbee_plant.zb_gateway)
    clock = [200.0]
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    req = {
        "id": 2,
        "entry_id": zigbee_plant.zb_entry.entry_id,
        "entity_id": zigbee_plant.zb_record.entity_id,
        "revision": 0,
        "mode": "geometry",
        "client_id": "owner",
    }

    with patch("custom_components.myhome.cover_calibration.monotonic", side_effect=lambda: clock[0]):
        session = await begin(hass, connection, req)
        try:
            cal = SimpleNamespace(session=session)
            assert session.echo_window() == ZIGBEE_ECHO_WINDOW

            # Site 6: _await_stop_status grace deadline uses 4.0 s on ZigBee.
            await act(cal, "next")
            _, guard, _, fut = queue[-1]
            assert guard()
            fut.set_result(clock[0])
            clock[0] += 0.2
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*2*{ZB_WHERE}##"))
            clock[0] += 8.0
            await act(cal, "endpoint")
            _, guard, _, stop_fut = queue[-1]
            assert guard()

            scheduled: list[float] = []
            orig_call_later = hass.loop.call_later

            def _capture_call_later(delay, callback, *args):
                scheduled.append(delay)
                return orig_call_later(delay, callback, *args)

            with patch.object(hass.loop, "call_later", side_effect=_capture_call_later):
                stop_fut.set_result(clock[0])
                await asyncio.sleep(0)
            assert any(d == pytest.approx(ZIGBEE_ECHO_WINDOW, abs=0.05) for d in scheduled)
            session._stopped()

            # Site 5: _auto_rest closing stop inside 4.0 s ignored; >= 4.0 s triggers _at_rest().
            session.auto_lift = True
            session.step = "home"
            session.after_position = "lift"
            session.phase = "closing"
            session.edge_position = None
            session.values["closing_time"] = 20.0
            session.started_at = clock[0]
            assert session._auto_rest() is True

            clock[0] += 2.5
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*0*{ZB_WHERE}##"))
            assert session.phase == "closing"

            clock[0] += 1.7
            zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*0*{ZB_WHERE}##"))
            assert session.phase == "settling"
            assert session.step == "lift"
        finally:
            session.close()
            session.reservation.completed()


async def test_status_requested_matches_zigbee_unicast_broadcast_and_group_polls(
    hass, zigbee_plant
):
    """status_requested resolves effective ZigBee WHERE and matches broadcasts per unit."""
    _make_queue(hass, zigbee_plant.zb_gateway)
    clock = [300.0]
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    req = {
        "id": 3,
        "entry_id": zigbee_plant.zb_entry.entry_id,
        "entity_id": zigbee_plant.zb_record.entity_id,
        "revision": 0,
        "mode": "guided",
    }

    with patch("custom_components.myhome.cover_calibration.monotonic", side_effect=lambda: clock[0]):
        session = await begin(hass, connection, req)
        try:
            # Own ZigBee unicast status request (raw where="32818401", where_param=["9"]).
            own_poll = OWNAutomationCommand.status(ZB_WHERE)
            assert own_poll.where == "32818401"
            session.status_requested(own_poll)
            assert len(session.status_asked) == 1

            # Different unit on the same physical node must NOT match.
            session.status_requested(OWNAutomationCommand.status("32818402#9"))
            assert len(session.status_asked) == 1

            # ZigBee all-units broadcast 0#9 and explicit 0#00#9 MUST match.
            session.status_requested(OWNAutomationCommand.status("0#9"))
            assert len(session.status_asked) == 2
            session.status_requested(OWNAutomationCommand.status("0#00#9"))
            assert len(session.status_asked) == 3

            # ZigBee unit-scoped broadcast 0#01#9 matches unit 01; 0#02#9 does NOT.
            session.status_requested(OWNAutomationCommand.status("0#01#9"))
            assert len(session.status_asked) == 4
            session.status_requested(OWNAutomationCommand.status("0#02#9"))
            assert len(session.status_asked) == 4

            # ZigBee group poll #5#9 matches.
            session.status_requested(OWNAutomationCommand.status("#5#9"))
            assert len(session.status_asked) == 5

            # Empty/missing WHERE safely ignored.
            session.status_requested(SimpleNamespace(where=None))
            assert len(session.status_asked) == 5
        finally:
            session.close()
            session.reservation.completed()


async def test_zero_padded_helpers_do_not_rewrite_zigbee_addresses(hass):
    """Zero-padding helpers must never rewrite or cross-read ``#9`` ZigBee addresses."""
    assert _canonical_from_zero_padded("0004") == "04"
    assert _canonical_from_zero_padded("0004#4#01") == "04#4#01"
    assert _canonical_from_zero_padded("0004#9") is None

    assert _legacy_zero_padded_key("04") == "0004"
    assert _legacy_zero_padded_key("04#4#01") == "0004#4#01"
    assert _legacy_zero_padded_key("04#9") is None

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": EUI64},
        options={
            CONF_COVER_TRAVEL_TIMES: {
                "0004": {"up": 20.0, "down": 19.0},
                "0004#9": {"up": 25.0, "down": 24.0},
            }
        },
    )
    entry.add_to_hass(hass)
    assert _stored_calibration(entry, "04") == {"up": 20.0, "down": 19.0}
    assert _stored_calibration(entry, "0004#9") == {"up": 25.0, "down": 24.0}
    assert _stored_calibration(entry, "04#9") is None


async def test_arm_stop_pair_and_calibration_trace_use_zigbee_window_and_effective_where(
    hass, zigbee_plant
):
    """_arm_stop_pair uses cover._echo_window and calibration traces preserve ZigBee ``#9`` WHERE."""
    zigbee_plant.zb_cover._arm_stop_pair(10.0)
    assert zigbee_plant.zb_cover._stop_pair_until == pytest.approx(10.0 + ZIGBEE_ECHO_WINDOW)

    zigbee_plant.scs_cover._arm_stop_pair(10.0)
    assert zigbee_plant.scs_cover._stop_pair_until == pytest.approx(10.0 + ECHO_WINDOW)

    zigbee_plant.zb_cover._calibrating = True
    try:
        zigbee_plant.zb_cover.handle_event(OWNMessage.parse(f"*2*1*{ZB_WHERE}##"))
    finally:
        zigbee_plant.zb_cover._calibrating = False

    trace = get_last_calibration_trace(gateway_mac=EUI64, hass=hass)
    assert len(trace) == 1
    assert trace[0]["where"] == ZB_WHERE


async def test_overview_exposes_per_cover_echo_window(hass, zigbee_plant):
    """cover_settings_api.overview exposes 4.0 s for ZigBee covers and 1.5 s for SCS/offline covers."""
    zb_overview = await overview(hass, zigbee_plant.zb_entry.entry_id)
    assert zb_overview["covers"][0]["echo_window"] == ZIGBEE_ECHO_WINDOW

    scs_overview = await overview(hass, zigbee_plant.scs_entry.entry_id)
    assert scs_overview["covers"][0]["echo_window"] == ECHO_WINDOW

    # Offline cover (absent from store.covers) falls back to ECHO_WINDOW.
    store = get_store(hass, zigbee_plant.zb_entry.entry_id)
    store.covers.pop(zigbee_plant.zb_cover.unique_id)
    offline_overview = await overview(hass, zigbee_plant.zb_entry.entry_id)
    assert offline_overview["covers"][0]["echo_window"] == ECHO_WINDOW


async def test_zigbee_review_followups_repairs_node_poll_panel_button_and_who18(
    hass, zigbee_plant
):
    """Cover PR #956 Dec 14 review follow-ups across repairs, calibration, panel, button, and WHO 18."""
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    from custom_components.myhome import binary_sensor
    from custom_components.myhome.const import CONF_BROADCAST_RESYNC, CONF_SERIAL_PORT
    from custom_components.myhome.data import MyHOMERuntimeData
    from custom_components.myhome.gateway import MyHOMEGatewayHandler
    from custom_components.myhome.migrate import prune_removed_cover_calibration_buttons
    from custom_components.myhome.panel import _zigbee_entity_metadata, panel_cover_calibration_url
    from custom_components.myhome.repairs import (
        _canonical_cover_device_id,
        _legacy_zero_padded_alias,
    )
    from custom_components.myhome.typing_compat import device_info_to_dict

    zb_addr = "328184"

    # 1. repairs.py preserves ZigBee #9 keys without SCS 000X rewriting
    assert _legacy_zero_padded_alias("01#9") is None
    assert _legacy_zero_padded_alias("32818401#9") is None
    assert _legacy_zero_padded_alias("01") == "0001"
    assert _canonical_cover_device_id("2-000101#9") == "000101#9"
    assert _canonical_cover_device_id(f"2-{ZB_WHERE}") == ZB_WHERE

    # 2. cover_calibration.status_requested matches ZigBee unicast all-units node poll (<ADDR>00#9)
    _make_queue(hass, zigbee_plant.zb_gateway)
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    req = {
        "id": 99,
        "entry_id": zigbee_plant.zb_entry.entry_id,
        "entity_id": zigbee_plant.zb_record.entity_id,
        "revision": 0,
        "mode": "guided",
        "slats": False,
        "client_id": "owner",
    }
    session = await begin(hass, connection, req)
    try:
        before = len(session.status_asked)
        session.status_requested(OWNMessage.parse("*#2*99999900#9##"))
        assert len(session.status_asked) == before
        session.status_requested(OWNMessage.parse(f"*#2*{zb_addr}00#9##"))
        assert len(session.status_asked) == before + 1
    finally:
        session.close()

    # 3. panel._zigbee_entity_metadata falls back to node address for symbolic YAML device_ids
    who, addr = _zigbee_entity_metadata(f"{EUI64}-1-living_lamp", EUI64, zb_addr)
    assert who == "1"
    assert addr == {"raw": zb_addr, "a": None, "pl": None, "interface": None}

    # 4. Retired ZigBee calibration button (even disabled) is pruned; ZigBee cover preserves unified device id and links to Calibration
    reg = er.async_get(hass)
    reg_entry = reg.async_get_or_create(
        "button",
        DOMAIN,
        f"{EUI64}-2-{ZB_WHERE}-calibrate",
        config_entry=zigbee_plant.zb_entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    assert prune_removed_cover_calibration_buttons(hass, zigbee_plant.zb_entry) == 1
    assert reg.async_get(reg_entry.entity_id) is None
    zigbee_plant.zb_cover._refresh_device_info()
    zb_info = device_info_to_dict(zigbee_plant.zb_cover.device_info)
    assert zb_info["identifiers"] == {(DOMAIN, f"{EUI64}-zigbee-{zb_addr}")}
    assert zb_info["configuration_url"] == panel_cover_calibration_url(
        zigbee_plant.zb_entry.entry_id, zigbee_plant.zb_record.entity_id
    )

    # 5. ZigBee gateway rejects WHO=18 load-control commands & binary sensor discovery
    zb_entry_lc = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": EUI64, CONF_SERIAL_PORT: "/dev/ttyUSB0", "name": "Legrand 3578"},
        options={CONF_BROADCAST_RESYNC: False},
    )
    zb_entry_lc.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, zb_entry_lc, generate_events=False, broadcast_resync=False)
    assert handler.supports_who18_actuator_commands is False
    zb_entry_lc.runtime_data = MyHOMERuntimeData(
        gateway=handler,
        platforms={"binary_sensor": {"18-71#0": {"who": "18", "where": "71#0", "name": "Ignored LC"}}},
    )
    added_bs: list[object] = []
    await binary_sensor.async_setup_entry(hass, zb_entry_lc, added_bs.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities
    assert not any(
        isinstance(e, binary_sensor.MyHOMELoadControlBinarySensor) for e in added_bs
    )
    lc_frame = OWNMessage.parse("*#18*71#0*71*1*0*0*0*0*0##")
    assert lc_frame is not None
    async_dispatcher_send(hass, f"myhome_message_{EUI64}", lc_frame)
    await hass.async_block_till_done()
    assert not any(
        isinstance(e, binary_sensor.MyHOMELoadControlBinarySensor) for e in added_bs
    )
