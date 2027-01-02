"""Wave 1b tests: F-01 (4692 non-numeric Dim 13), F-02 (pre-armed #Z echo & sub-second dial), F-03 (Dim 14 / 1-frame C2)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.components.climate.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from OWNd.message import OWNHeatingEvent

from custom_components.myhome import climate as climate_module
from custom_components.myhome.climate import MyHOMEClimate
from custom_components.myhome.climate_discovery import ZoneDiscovery


def _make_gateway(*, has_central_unit: bool = True, supports_zone_status: bool = True) -> MagicMock:
    gw = MagicMock()
    gw.mac = "00:03:50:ab:cd:ef"
    gw.log_id = "[gw]"
    gw.model = "F461"
    gw.has_central_unit = has_central_unit
    gw.supports_zone_status = supports_zone_status
    gw.zone_temperature_poll_needed = False
    gw.silent_zone_poll_needed = False
    gw.initial_discovery_pending = False
    gw.humidity_request_refused = False
    gw.interface_zone_request_refused = False
    gw.central_season = None
    gw.central_season_learned_at = None
    gw.send = AsyncMock(return_value=None)
    gw.send_status_request = AsyncMock(return_value=None)
    gw.request_zone_dimension = MagicMock()
    gw.watch_zone_actuators = MagicMock(return_value=lambda: None)
    return gw


def _make_zone(
    hass: HomeAssistant,
    *,
    where: str = "1",
    standalone: bool | None = None,
    gateway: MagicMock | None = None,
    interface: str | None = None,
) -> MyHOMEClimate:
    gw = gateway or _make_gateway()
    zone = MyHOMEClimate(
        hass=hass,
        name=f"Zone {where}",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=True,
        fan=False,
        standalone=standalone,
        central=where.startswith("#0#"),
        manufacturer="BTicino",
        model="Thermostat",
        gateway=gw,
        interface=interface,
    )
    zone.entity_id = f"climate.zone_{where}"
    zone.async_write_ha_state = MagicMock()
    return zone


def _feed(entity: MyHOMEClimate, *frames: str) -> None:
    for raw in frames:
        entity.handle_event(OWNHeatingEvent(raw))


# ── F-01: 4692 non-numeric Dim 13 (4/5/6/7/8), EXTRA 2, derived 0, write guard, WHAT 40, transfer ──


@pytest.mark.parametrize(
    "sequence",
    [
        ("*#4*1*12*0220*3##", "*#4*1*14*0200*3##"),
        ("*#4*1*14*0200*3##", "*#4*1*12*0220*3##"),
    ],
    ids=["dim12-then-dim14", "dim14-then-dim12"],
)
async def test_f01_extra2_dim13_code4_reconciles_via_dim12_dim14_both_orders(
    hass: HomeAssistant, sequence: tuple[str, str]
) -> None:
    """EXTRA 2: Dim 13 code 4 while active triggers one 12+14 read (never 13) and derives +2 in either order."""
    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=False, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*4##")

    assert zone._local_offset_reported is True
    assert zone._local_offset == 0
    assert zone._local_offset_numeric_known is False
    assert zone._knob_pos == "OFF"
    # Requested 12 and 14 once, never 13.
    assert gw.request_zone_dimension.call_args_list == [
        call("1", 12, again=True),
        call("1", 14, again=True),
    ]

    # A repeat mode frame does not re-spam 12+14 while reconciliation is already in flight.
    gw.request_zone_dimension.reset_mock()
    _feed(zone, "*4*1*1##")
    gw.request_zone_dimension.assert_not_called()

    # Fresh 12+14 pair derives +2 even though _local_offset_reported is True!
    _feed(zone, *sequence)
    assert zone._local_offset == 2
    assert zone._local_offset_numeric_known is True
    assert zone._local_offset_reconcile_needed is False
    assert zone._knob_pos == "+2"
    assert zone.native_target_temperature == 22.0


async def test_f01_dim12_and_dim14_before_mode_derives_after_non_numeric_dim13(hass: HomeAssistant) -> None:
    """Dim 12 + Dim 14 arriving before mode still derive offset once mode activates after Dim 13*4."""
    gw = _make_gateway()
    zone = _make_zone(hass, where="2", standalone=False, gateway=gw)
    _feed(zone, "*#4*2*13*4##", "*#4*2*12*0220*3##", "*#4*2*14*0200*1##")
    # Mode was still None, so Dim 14 did not wipe _dim12_at/_dim14_at prematurely.
    assert zone._local_offset_numeric_known is False
    _feed(zone, "*4*1*2##")
    assert zone._local_offset == 2
    assert zone._local_offset_numeric_known is True
    assert zone._knob_pos == "+2"


async def test_f01_derived_zero_marks_numeric_known_and_unblocks_write(hass: HomeAssistant) -> None:
    """When _derive_local_offset derives 0 over existing 0, it still marks _local_offset_numeric_known=True."""
    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=True, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*4##")
    assert zone._local_offset_numeric_known is False

    _feed(zone, "*#4*1*12*0200*3##", "*#4*1*14*0200*3##")
    assert zone._local_offset == 0
    assert zone._local_offset_numeric_known is True
    assert zone._local_offset_reconcile_needed is False

    await zone.async_set_temperature(temperature=21.0)
    assert str(gw.send.await_args.args[0]) == "*#4*1*#14*0210*3##"


@pytest.mark.parametrize("code", ["6", "7", "8"])
async def test_f01_codes_6_7_8_preserve_last_offset_as_unconfirmed(
    hass: HomeAssistant, code: str
) -> None:
    """Non-numeric codes 6/7/8 keep the previous numeric offset unconfirmed without zeroing it."""
    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=False, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*02##")
    assert zone._local_offset == 2
    assert zone._local_offset_numeric_known is True

    gw.request_zone_dimension.reset_mock()
    _feed(zone, f"*#4*1*13*{code}##")
    assert zone._local_offset == 2  # not blindly zeroed
    assert zone._local_offset_reported is True
    assert zone._local_offset_numeric_known is False
    assert zone._local_offset_reconcile_needed is True
    assert gw.request_zone_dimension.call_args_list == [
        call("1", 12, again=True),
        call("1", 14, again=True),
    ]


async def test_f01_first_write_waits_for_reconcile_then_compensates(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First write while offset is uncertain waits for 12+14 reconciliation and uses the derived offset."""
    monkeypatch.setattr(climate_module, "LOCAL_OFFSET_RECONCILE_TIMEOUT", 0.5)
    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=True, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*4##")

    async def deliver_pair() -> None:
        await asyncio.sleep(0.02)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
        _feed(zone, "*#4*1*12*0220*3##", "*#4*1*14*0200*3##")

    feeder = asyncio.create_task(deliver_pair())
    await zone.async_set_temperature(temperature=23.0)
    await feeder
    # 23.0 - derived(+2) = 21.0 on the wire
    assert str(gw.send.await_args.args[0]) == "*#4*1*#14*0210*3##"


async def test_f01_first_write_refused_when_offset_reconcile_times_out(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If 12+14 reconciliation times out, the first write raises a translated error without sending."""
    monkeypatch.setattr(climate_module, "LOCAL_OFFSET_RECONCILE_TIMEOUT", 0.03)
    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=True, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*4##")

    with pytest.raises(HomeAssistantError) as err:
        await zone.async_set_temperature(temperature=21.0)
    assert err.value.translation_key == "local_offset_uncertain"
    gw.send.assert_not_awaited()


async def test_f01_what40_requests_13_12_and_14_when_offset_unconfirmed(hass: HomeAssistant) -> None:
    """WHAT 40 (release local offset) requests 13, 12, and 14 with again=True when offset is unconfirmed."""
    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=False, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*6##")
    gw.request_zone_dimension.reset_mock()

    _feed(zone, "*4*40*1##")
    assert gw.request_zone_dimension.call_args_list == [
        call("1", 13, again=True),
        call("1", 12, again=True),
        call("1", 14, again=True),
    ]


async def test_f01_master_transfer_carries_offset_confirmation_flags(hass: HomeAssistant) -> None:
    """ZoneDiscovery._seed_master_zone_telemetry preserves numeric-known and reconcile flags."""
    gw = _make_gateway()
    src = _make_zone(hass, where="1", standalone=False, gateway=gw)
    _feed(src, "*4*1*1##", "*#4*1*13*4##")
    dst = _make_zone(hass, where="1", standalone=False, gateway=gw)

    ZoneDiscovery._seed_master_zone_telemetry(src, dst)
    assert dst._local_offset_reported is True
    assert dst._local_offset_dim13_numeric is False
    assert dst._local_offset_numeric_known is False
    assert dst._local_offset_reconcile_needed is True
    assert dst._local_offset_reconcile_sent is True


# ── F-02: Pre-armed #Z check + Dim 12 echo slot, Dim 14 before Dim 12, sub-second dial turns ──


async def test_f02_central_write_dim14_before_dim12_with_dup_then_subsecond_dial_turn(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dim 14 closing _setpoint_check before Dim 12 still pairs Dim 12 (+ cmd/evt dup) so a 0.2s dial turn works."""
    clock = [1000.0]
    monkeypatch.setattr(climate_module.time, "monotonic", lambda: clock[0])
    gw = _make_gateway(has_central_unit=True)
    zone = _make_zone(hass, where="1", standalone=False, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*00##", "*#4*1*12*0200*3##")

    async def fake_send(cmd: object) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_result(clock[0])
        # Central Dim 14 arrives BEFORE Dim 12 and closes _setpoint_check!
        _feed(zone, "*#4*#1*14*0210*1##")
        return fut

    gw.send = AsyncMock(side_effect=fake_send)
    await zone.async_set_temperature(temperature=21.0)
    assert zone._setpoint_check is None
    assert zone._pending_dim12_echo is not None

    # Dim 12 arrives 0.1 s later on cmd and evt (duplicate): both must be paired and clear _unpaired_dim12_at.
    clock[0] += 0.1
    _feed(zone, "*#4*1*12*0210*3##", "*#4*1*12*0210*3##")
    assert zone._unpaired_dim12_at is None
    assert zone._pending_dim12_echo is None
    assert zone.native_target_temperature == 21.0

    # Physical 4692 dial turns +1 at +0.2 s: must move UI immediately to 22.0!
    clock[0] += 0.2
    _feed(zone, "*#4*1*13*01##")
    assert zone._local_offset == 1
    assert zone.native_target_temperature == 22.0


async def test_f02_early_dim12_during_send_is_caught_before_send_returns(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replies arriving during await gateway.send() are caught by pre-arming both check and echo."""
    clock = [2000.0]
    monkeypatch.setattr(climate_module.time, "monotonic", lambda: clock[0])
    gw = _make_gateway(has_central_unit=True)
    zone = _make_zone(hass, where="1", standalone=False, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*00##", "*#4*1*12*0200*3##")

    async def fast_send(cmd: object) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_result(clock[0])
        # Dim 12 arrives synchronously during send()!
        _feed(zone, "*#4*1*12*0220*3##")
        return fut

    gw.send = AsyncMock(side_effect=fast_send)
    await zone.async_set_temperature(temperature=22.0)
    assert zone._unpaired_dim12_at is None
    assert zone.native_target_temperature == 22.0

    clock[0] += 0.15
    _feed(zone, "*#4*1*13*11##")  # -1
    assert zone.native_target_temperature == 21.0


async def test_f02_mode_writes_prearm_echo_for_subsecond_dial_turn(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HEAT/COOL and standalone-AUTO mode writes pre-arm _pending_dim12_echo so sub-second turns work."""
    clock = [3000.0]
    monkeypatch.setattr(climate_module.time, "monotonic", lambda: clock[0])
    gw = _make_gateway(has_central_unit=True)
    zone = _make_zone(hass, where="1", standalone=False, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*00##", "*#4*1*14*0210*3##", "*#4*1*12*0210*3##", "*4*103*#1##")

    async def ack_send(cmd: object) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_result(clock[0])
        return fut

    gw.send = AsyncMock(side_effect=ack_send)
    await zone.async_set_hvac_mode(HVACMode.HEAT)
    assert zone._pending_dim12_echo is not None

    clock[0] += 0.1
    _feed(zone, "*4*1*1##", "*#4*1*12*0210*3##")
    assert zone._unpaired_dim12_at is None

    clock[0] += 0.2
    _feed(zone, "*#4*1*13*02##")
    assert zone.native_target_temperature == 23.0


async def test_f02_pending_echo_invalidated_on_nack_exception_expiry_and_unload(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pending echo slot is deterministically invalidated on NACK, send exception, expiry, and unload."""
    monkeypatch.setattr(climate_module, "PENDING_DIM12_ECHO_WINDOW", 0.03)
    monkeypatch.setattr(climate_module, "_PROTECTION_FRAME_WINDOW", 0.03)
    assert await async_setup_component(hass, "climate", {})
    component = hass.data[DATA_COMPONENT]

    gw = _make_gateway(has_central_unit=True)
    zone = _make_zone(hass, where="1", standalone=True, gateway=gw)
    await component.async_add_entities([zone])
    try:
        _feed(zone, "*4*1*1##", "*#4*1*13*00##", "*#4*1*12*0200*3##")

        # 1. NACK clears pending echo.
        nack: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        nack._gateway_nack = True  # type: ignore[attr-defined]
        nack.cancel()
        gw.send = AsyncMock(return_value=nack)
        with pytest.raises(HomeAssistantError):
            await zone.async_set_temperature(temperature=21.0)
        assert zone._pending_dim12_echo is None

        # 2. Send exception clears pending echo.
        gw.send = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await zone.async_set_temperature(temperature=21.0)
        assert zone._pending_dim12_echo is None

        # 3. Expiry clears pending echo without pairing stale Dim 12.
        ack: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        ack.set_result(1.0)
        gw.send = AsyncMock(return_value=ack)
        await zone.async_set_temperature(temperature=21.0)
        assert zone._pending_dim12_echo is not None
        await asyncio.sleep(0.05)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
        _feed(zone, "*#4*1*12*0210*3##")
        assert zone._pending_dim12_echo is None
        assert zone._unpaired_dim12_at is not None

        # 4. Unload clears pending echo.
        ack2: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        ack2.set_result(2.0)
        gw.send = AsyncMock(return_value=ack2)
        await zone.async_set_temperature(temperature=22.0)
        assert zone._pending_dim12_echo is not None
    finally:
        await component.async_remove_entity(zone.entity_id)
    assert zone._pending_dim12_echo is None


# ── F-03: External Dim 14 updates (+1.5 s repro), D1 Dim 12 poll, Gen A/B/C 1-frame C2 ──


@pytest.mark.parametrize("frame", ["*#4*#1*14*0220*1##", "*#4*#1#1*14*0220*1##"])
async def test_f03_central_dim14_updates_ui_within_2s_window_and_preserves_base(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, frame: str
) -> None:
    """Central #Z or #Z#C Dim 14 at +1.5 s (inside 2 s window) updates UI directly with offset applied."""
    clock = [5000.0]
    monkeypatch.setattr(climate_module.time, "monotonic", lambda: clock[0])
    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=False, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*01##", "*#4*1*12*0210*3##", "*#4*1*14*0200*3##")
    assert zone.native_target_temperature == 21.0

    # +1.5 s: central pushes new manual setpoint 22.0 (with +1 dial -> 23.0 shown).
    clock[0] += 1.5
    _feed(zone, frame)
    assert zone._target_temperature == 22.0
    assert zone.native_target_temperature == 23.0
    assert zone._local_offset == 1
    assert zone._local_target_base == 22.0

    # Foreign interface #4#01 is ignored.
    clock[0] += 0.5
    _feed(zone, "*#4*#1#4#01*14*0170*1##")
    assert zone.native_target_temperature == 23.0


async def test_f03_plain_dim14_changed_within_2s_polls_dim12_without_autopromotion(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: changed plain Dim 14 at +1.5 s schedules one Dim 12 poll and updates UI only on Dim 12 reply."""
    monkeypatch.setattr(climate_module, "EXTERNAL_SETPOINT_RECONCILE_DELAY", 0.02)
    assert await async_setup_component(hass, "climate", {})
    component = hass.data[DATA_COMPONENT]

    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=False, gateway=gw)
    await component.async_add_entities([zone])
    try:
        _feed(zone, "*4*1*1##", "*#4*1*13*00##", "*#4*1*12*0200*3##", "*#4*1*14*0200*3##")
        gw.request_zone_dimension.reset_mock()

        # Simulate +1.5 s inside _PROTECTION_FRAME_WINDOW (2.0 s) without freezing asyncio's clock.
        assert zone._dim12_at is None or zone._dim12_at > 0
        zone._dim12_at = climate_module.time.monotonic() - 1.5
        _feed(zone, "*#4*1*14*0220*3##")
        # Before Dim 12 arrives, UI must NOT auto-promote 22.0!
        assert zone.native_target_temperature == 20.0
        assert zone._target_temperature == 22.0

        await asyncio.sleep(0.05)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
        assert gw.request_zone_dimension.call_args_list == [call("1", 12, again=True)]
        # Still no auto-promotion if Dim 12 timed out!
        assert zone.native_target_temperature == 20.0

        # Repeat identical plain Dim 14 must NOT create a poll loop.
        gw.request_zone_dimension.reset_mock()
        _feed(zone, "*#4*1*14*0220*3##")
        await asyncio.sleep(0.05)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
        gw.request_zone_dimension.assert_not_called()

        # Once Dim 12 answers, UI updates cleanly to 22.0.
        _feed(zone, "*#4*1*12*0220*3##")
        assert zone.native_target_temperature == 22.0
    finally:
        await component.async_remove_entity(zone.entity_id)


@pytest.mark.parametrize("mode_frame", ["*4*110*#1##", "*4*210*#1##", "*4*310*#1##", "*4*110*#1#1##"])
async def test_f03_gen_abc_1frame_c2_polls_dim12_and_cancels_when_dim14_arrives(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, mode_frame: str
) -> None:
    """Gen A/B/C 1-frame 110/210/310 schedules Dim 12 (+ Dim 14 if base missing); 310 alone never proves 3550."""
    monkeypatch.setattr(climate_module, "EXTERNAL_SETPOINT_RECONCILE_DELAY", 0.02)
    monkeypatch.setattr(climate_module, "_GENERIC_ZONE_FRAME_HOLD", 0.02)
    assert await async_setup_component(hass, "climate", {})
    component = hass.data[DATA_COMPONENT]

    gw = _make_gateway()
    zone = _make_zone(hass, where="1", standalone=None, gateway=gw)
    await component.async_add_entities([zone])
    try:
        _feed(zone, "*4*1*1##")
        gw.request_zone_dimension.reset_mock()

        _feed(zone, mode_frame)
        if mode_frame == "*4*310*#1##":
            assert zone._central_zone_seen is False

        await asyncio.sleep(0.08)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
        assert gw.request_zone_dimension.call_args_list == [
            call("1", 12, again=True),
            call("1", 14, again=True),
        ]

        # Gen D / MH202 2-frame: trailing Dim 14 arrives immediately and cancels the timer!
        gw.request_zone_dimension.reset_mock()
        _feed(zone, "*#4*1*13*00##", "*#4*1*12*0200*3##", "*#4*1*14*0200*3##")
        _feed(zone, mode_frame)
        _feed(zone, "*#4*#1*14*0220*1##")
        await asyncio.sleep(0.08)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
        gw.request_zone_dimension.assert_not_called()
    finally:
        await component.async_remove_entity(zone.entity_id)


@pytest.mark.parametrize("knob", ["OFF", "*", "?", "+2", "UNKNOWN"])
async def test_f01_restored_knob_is_not_live_evidence(hass: HomeAssistant, knob: str) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, standalone=True, gateway=gw)
    attrs = {"temperature": 22.0, "local_offset": 2, "knob_pos": knob}
    if knob == "UNKNOWN":
        _feed(zone, "*#4*1*13*7##")
        attrs.update(zone.extra_state_attributes)
        zone = _make_zone(hass, standalone=True, gateway=gw)
    await zone.async_restore_last_state(State(zone.entity_id, "heat", attrs))
    assert not zone._local_offset_reported
    assert not zone._local_offset_dim13_numeric
    assert zone._local_offset_reconcile_needed == (knob != "+2")
    if knob != "+2":
        assert not zone._local_offset_reconcile_event.is_set()
        _feed(zone, "*#4*1*14*0200*3##", "*#4*1*12*0220*3##")
    await zone.async_set_temperature(temperature=23)
    assert str(gw.send.await_args.args[0]) == "*#4*1*#14*0210*3##"


@pytest.mark.parametrize("where", ["1", "#1", "#1#2"])
async def test_f01_duplicate_code_and_changed_nominal_keep_fresh_pair(hass: HomeAssistant, where: str) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, standalone=False, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*14*0190*3##", "*#4*1*13*4##", "*#4*1*12*0220*3##",
          "*#4*1*13*4##", "*#4*1*0*0225##", f"*#4*{where}*14*0200*1##")
    assert gw.request_zone_dimension.call_args_list == [call("1", 12, again=True), call("1", 14, again=True)]
    assert zone._local_offset_numeric_known and zone._local_offset == 2
    assert zone.native_target_temperature == 22
    _feed(zone, "*#4*1*13*01##")
    assert zone.native_target_temperature == 21


async def test_f01_stale_pre_mode_read_does_not_confirm_offset(hass: HomeAssistant) -> None:
    zone = _make_zone(hass)
    _feed(zone, "*#4*1*13*6##", "*#4*1*12*0220*3##")
    zone._dim12_at = climate_module.time.monotonic() - 3
    _feed(zone, "*#4*1*14*0200*3##", "*4*1*1##")
    assert not zone._local_offset_numeric_known
    _feed(zone, "*#4*1*12*0210*3##")
    assert zone._local_offset_numeric_known and zone._local_offset == 1


async def test_f01_reverse_pre_mode_pair_and_master_handover(hass: HomeAssistant) -> None:
    zone = _make_zone(hass)
    _feed(zone, "*#4*1*13*8##", "*#4*1*14*0200*1##", "*#4*1*12*0220*1##", "*4*1*1##")
    assert zone._local_offset_numeric_known and zone._local_offset == 2
    src = _make_zone(hass)
    _feed(src, "*4*1*1##", "*#4*1*14*0200*1##", "*#4*1*12*0210*3##")
    master = _make_zone(hass, where="#0#1")
    master.entity_id = "climate.master"
    ZoneDiscovery._seed_master_zone_telemetry(src, master)
    assert master._local_offset_numeric_known and master._local_offset == 1
    assert not master._local_offset_reported
    await master.async_restore_last_state(State(master.entity_id, "heat", {"knob_pos": "OFF"}))
    assert master._knob_pos == "+1"


async def test_f01_unload_during_first_write_aborts_send(hass: HomeAssistant) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, standalone=True, gateway=gw)
    # Only an active zone waits for the pair. OFF writes can complete inline (#1189).
    _feed(zone, "*4*1*1##", "*#4*1*13*4##")
    write = asyncio.create_task(zone.async_set_temperature(temperature=21))
    await asyncio.sleep(0)
    assert not write.done()
    zone._on_zone_remove()
    await write
    gw.send.assert_not_called()


def _delivery(*, nack: bool = False) -> asyncio.Future[float]:
    future: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    if nack:
        future._gateway_nack = True  # type: ignore[attr-defined]
        future.cancel()
    else:
        future.set_result(climate_module.time.monotonic())
    return future


@pytest.mark.parametrize("mode", [HVACMode.HEAT, HVACMode.COOL, HVACMode.AUTO])
@pytest.mark.parametrize("delivery", ["ack", "none", "nack", "error"])
async def test_f02_direct_mode_double_armed_and_cleanup(hass: HomeAssistant, mode: HVACMode, delivery: str) -> None:
    gw = _make_gateway(has_central_unit=False)
    zone = _make_zone(hass, gateway=gw, standalone=True)
    _feed(zone, "*4*1*1##", "*#4*1*13*01##", "*#4*1*14*0210*1##")

    async def send(cmd: object) -> asyncio.Future[float] | None:
        assert zone._setpoint_check is not None and zone._setpoint_check[0] == 21
        assert zone._pending_dim12_echo is not None and zone._pending_dim12_echo[0] == 21
        assert str(cmd).startswith("*#4*1*#14*0210*")
        if delivery == "error":
            raise RuntimeError("session lost")
        if delivery == "nack":
            return _delivery(nack=True)
        _feed(zone, "*#4*1*12*0220*3##")
        assert zone._setpoint_check[2].is_set()
        return _delivery() if delivery == "ack" else None

    gw.send.side_effect = send
    if delivery in ("nack", "error"):
        with pytest.raises(HomeAssistantError if delivery == "nack" else RuntimeError):
            await zone.async_set_hvac_mode(mode)
    else:
        await zone.async_set_hvac_mode(mode)
        _feed(zone, "*#4*1*12*0220*3##", "*#4*1*13*02##")
        assert zone.native_target_temperature == 23
    assert zone._setpoint_check is None
    assert zone._pending_dim12_echo is None
    assert zone._written_target_temperature is None


@pytest.mark.parametrize("mode", [False, True])
async def test_f02_refused_learned_direct_falls_back_with_new_check(hass: HomeAssistant, mode: bool) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*14*0210*1##")
    zone._mark_standalone_detected()
    ops = []

    async def send(cmd: object) -> asyncio.Future[float]:
        assert zone._setpoint_check is not None and zone._pending_dim12_echo is not None
        ops.append(zone._pending_dim12_echo[1])
        if len(ops) == 1:
            assert str(cmd).startswith("*#4*1*")
            return _delivery(nack=True)
        assert str(cmd).startswith("*#4*#1*")
        _feed(zone, "*#4*#1*14*0210*1##")
        assert zone._setpoint_check[2].is_set()
        return _delivery()

    gw.send.side_effect = send
    if mode:
        await zone.async_set_hvac_mode(HVACMode.HEAT)
    else:
        await zone.async_set_temperature(temperature=21)
    assert ops == [1, 2]
    assert zone._setpoint_check is None and zone._pending_dim12_echo[1] == 2
    _feed(zone, "*#4*1*12*0210*3##", "*#4*1*13*01##")
    assert zone.native_target_temperature == 22


@pytest.mark.parametrize("stage", ["send", "delivery", "central"])
async def test_f02_older_write_cannot_retry_or_clear_replacement(
    hass: HomeAssistant, stage: str
) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, gateway=gw)
    _feed(zone, "*4*1*1##", "*#4*1*13*00##")
    if stage != "central":
        zone._mark_standalone_detected()
    blocked = asyncio.get_running_loop().create_future()
    started = asyncio.Event()
    release = asyncio.Event()

    async def send(cmd: object) -> asyncio.Future[float]:
        if "0210" in str(cmd):
            started.set()
            if stage == "send":
                await release.wait()
            return blocked
        if stage == "central":
            _feed(zone, "*#4*#1*14*0220*1##")
        return _delivery()

    gw.send.side_effect = send
    older = asyncio.create_task(zone.async_set_temperature(temperature=21))
    await started.wait()
    await zone.async_set_temperature(temperature=22)
    newest = zone._pending_dim12_echo
    blocked._gateway_nack = True
    blocked.cancel()
    release.set()
    await older
    assert gw.send.await_count == 2 and zone._pending_dim12_echo == newest
    assert newest is not None and newest[0] == 22
    _feed(zone, "*#4*1*12*0220*3##", "*#4*1*13*11##")
    assert zone.native_target_temperature == 21


@pytest.mark.parametrize("stage", ["mode", "central", "direct", "retry"])
async def test_f02_task_cancellation_withdraws_delivery_and_both_slots(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, gateway=gw, standalone=True if stage in ("mode", "direct") else None)
    _feed(zone, "*4*1*1##", "*#4*1*14*0200*3##")
    pending = asyncio.get_running_loop().create_future()
    started = asyncio.Event()
    monkeypatch.setattr(climate_module, "SETPOINT_CONFIRM_TIMEOUT", 0)

    async def send(cmd: object) -> asyncio.Future[float]:
        if stage == "retry" and str(cmd).startswith("*#4*#1*"):
            return _delivery()
        started.set()
        return pending

    async def read(cmd: object) -> None:
        _feed(zone, "*#4*1*14*0200*3##")

    gw.send.side_effect = send
    gw.send_status_request.side_effect = read
    task = asyncio.create_task(
        zone.async_set_hvac_mode(HVACMode.HEAT) if stage == "mode" else zone.async_set_temperature(temperature=21)
    )
    await asyncio.wait_for(started.wait(), 1)
    assert zone._setpoint_check and zone._pending_dim12_echo
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pending.cancelled()
    assert zone._setpoint_check is zone._pending_dim12_echo is zone._written_target_temperature is None
    _feed(zone, "*#4*1*12*0200*3##")
    assert zone._local_offset == 0 and zone._unpaired_dim12_at is not None


async def test_f02_mode_timeout_and_replacement_by_program(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, gateway=gw, standalone=False)
    _feed(zone, "*4*1*1##", "*#4*1*14*0200*3##")
    monkeypatch.setattr(climate_module, "SETPOINT_DELIVERY_TIMEOUT", 0)
    pending = asyncio.get_running_loop().create_future()
    gw.send.side_effect = [pending, None, _delivery()]
    with pytest.raises(HomeAssistantError) as err:
        await zone.async_set_hvac_mode(HVACMode.HEAT)
    assert err.value.translation_key == "zone_delivery_timeout"
    assert pending.cancelled()
    assert zone._setpoint_check is zone._pending_dim12_echo is None
    await zone.async_set_hvac_mode(HVACMode.HEAT)
    assert zone._pending_dim12_echo is not None
    await zone.async_set_hvac_mode(HVACMode.AUTO)
    assert zone._pending_dim12_echo is None


async def test_f02_stale_poll_on_unchecked_central_write_is_unpaired(hass: HomeAssistant) -> None:
    zone = _make_zone(hass, standalone=False)
    _feed(zone, "*4*1*1##")
    await zone.async_set_temperature(temperature=21)
    _feed(zone, "*#4*1*12*0200*3##")
    assert zone._unpaired_dim12_at is not None and zone._local_offset == 0
    assert zone._pending_dim12_echo is not None
    _feed(zone, "*#4*1*12*0210*3##", "*#4*1*13*01##")
    assert zone.native_target_temperature == 22


async def test_f02_mismatched_poll_before_central_confirmation_cannot_teach_offset(hass: HomeAssistant) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, gateway=gw, standalone=False)
    _feed(zone, "*4*1*1##")

    async def send(cmd: object) -> asyncio.Future[float]:
        _feed(zone, "*#4*1*12*0200*3##", "*#4*#1*#14*0210*3##")
        assert not zone._setpoint_check[2].is_set()
        assert zone._last_dim14_temperature is None
        _feed(zone, "*#4*#1*14*0210*1##")
        return _delivery()

    gw.send.side_effect = send
    await zone.async_set_temperature(temperature=21)
    assert zone._local_offset == 0 and not zone._local_offset_numeric_known
    assert zone.native_target_temperature == 21
    _feed(zone, "*#4*1*12*0210*3##", "*#4*1*13*01##")
    assert zone.native_target_temperature == 22


@pytest.fixture
async def live_zone(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch):
    """Run the actual entity lifecycle, including held 310 and the removal callback."""
    monkeypatch.setattr(climate_module, "EXTERNAL_SETPOINT_RECONCILE_DELAY", 0.02)
    monkeypatch.setattr(climate_module, "_GENERIC_ZONE_FRAME_HOLD", 0.01)
    assert await async_setup_component(hass, "climate", {})
    component = hass.data[DATA_COMPONENT]
    zone = _make_zone(hass, standalone=False)
    await component.async_add_entities([zone])
    try:
        _feed(zone, "*4*1*1##")
        zone._gateway_handler.request_zone_dimension.reset_mock()
        yield zone
    finally:
        await component.async_remove_entity(zone.entity_id)


async def test_f03_duplicate_plain_reports_do_not_cancel_the_poll(live_zone: MyHOMEClimate) -> None:
    zone = live_zone
    _feed(zone, "*#4*1*13*00##", "*#4*1*14*0200*3##", "*#4*1*12*0200*3##",
          "*#4*1*14*0220*3##", "*#4*1*14*0220*3##")
    await asyncio.sleep(0.06)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    zone._gateway_handler.request_zone_dimension.assert_called_once_with("1", 12, again=True)
    assert zone.native_target_temperature == 20
    _feed(zone, "*#4*1*12*0220*3##", "*4*110*#1##")
    await asyncio.sleep(0.05)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    assert zone._gateway_handler.request_zone_dimension.call_count == 1
    assert zone.native_target_temperature == 22


@pytest.mark.parametrize("what", ["110", "210", "310"])
async def test_f03_only_a_subsequent_setpoint_answers_one_frame(
    live_zone: MyHOMEClimate, what: str
) -> None:
    zone = live_zone
    _feed(zone, "*#4*1*14*0200*3##", f"*4*{what}*#1##")
    await asyncio.sleep(0.07)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    zone._gateway_handler.request_zone_dimension.assert_called_once_with("1", 12, again=True)
    _feed(zone, "*#4*1*12*0220*3##")
    assert zone.native_target_temperature == 22
    assert zone._last_dim14_temperature == 20
    assert zone._local_offset == 0 and not zone._local_offset_numeric_known


@pytest.mark.parametrize("what", ["110", "310"])
@pytest.mark.parametrize("answer", ["*#4*1*12*0220*3##", "*#4*#1*14*0220*1##", "*4*111*#1##", "write", "unload"])
async def test_f03_cancel_on_newer_setpoint_mode_write_or_unload(
    live_zone: MyHOMEClimate, what: str, answer: str
) -> None:
    zone = live_zone
    _feed(zone, "*#4*1*14*0200*3##", f"*4*{what}*#1##")
    if answer == "write":
        await zone.async_set_temperature(temperature=22)
    elif answer == "unload":
        zone._on_zone_remove()
        zone._cancel_generic_zone_frame()
    else:
        _feed(zone, answer)
    await asyncio.sleep(0.07)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    zone._gateway_handler.request_zone_dimension.assert_not_called()


async def test_f03_early_dim12_leaves_only_missing_dim14_read(live_zone: MyHOMEClimate) -> None:
    _feed(live_zone, "*4*110*#1##", "*#4*1*12*0220*3##")
    await asyncio.sleep(0.05)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    live_zone._gateway_handler.request_zone_dimension.assert_called_once_with("1", 14, again=True)
    _feed(live_zone, "*#4*1*14*0200*1##")
    assert live_zone._local_offset == 2 and live_zone.native_target_temperature == 22


@pytest.mark.parametrize("what", ["107", "108", "102", "303"])
async def test_f03_plain_and_central_do_not_override_presets_or_protection(
    live_zone: MyHOMEClimate, what: str
) -> None:
    zone = live_zone
    _feed(zone, "*#4*1*14*0200*3##", f"*4*{what}*1##", "*#4*1*12*0210*3##",
          "*#4*1*14*0230*3##", "*#4*#1*14*0220*1##")
    assert zone.native_target_temperature == 21
    assert not zone._local_offset_numeric_known
    await asyncio.sleep(0.05)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    zone._gateway_handler.request_zone_dimension.assert_not_called()


async def test_f03_wrong_zone_master_and_mode_target_are_not_dim14(live_zone: MyHOMEClimate) -> None:
    zone = live_zone
    _feed(zone, "*#4*1*14*0200*3##", "*#4*1*12*0210*3##", "*#4*2*14*0220*3##",
          "*#4*#2*14*0220*1##", "*#4*#0#1*14*0230*1##", "*4*110*#0#1##",
          "*4*110*#2#1##", "*4*110*#1#4#01##")
    assert zone._last_dim14_temperature == 20 and zone.native_target_temperature == 21
    _feed(zone, "*4*110#0250*#1##")
    assert zone._last_dim14_temperature == 20
    assert zone._target_temperature == 25
    await asyncio.sleep(0.05)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    zone._gateway_handler.request_zone_dimension.assert_not_called()


async def test_f03_routed_four_zone_setpoint_stays_on_its_bus(hass: HomeAssistant) -> None:
    zone = _make_zone(hass, interface="01", standalone=False)
    _feed(zone, "*4*1*1#4#01##", "*#4*1#4#01*13*01##", "*#4*1#4#01*12*0210*3##",
          "*#4*#1#2#4#01*14*0220*1##", "*#4*#1#2#4#02*14*0260*1##")
    assert zone.native_target_temperature == 23
    assert zone._last_dim14_temperature == 22


async def test_f02_mismatched_poll_after_central_confirmation_cannot_teach_offset(hass: HomeAssistant) -> None:
    gw = _make_gateway()
    zone = _make_zone(hass, gateway=gw, standalone=False)
    _feed(zone, "*4*1*1##")

    async def send(cmd: object) -> asyncio.Future[float]:
        _feed(zone, "*#4*#1*14*0210*1##")
        return _delivery()

    gw.send.side_effect = send
    await zone.async_set_temperature(temperature=21)
    _feed(zone, "*#4*1*12*0200*3##")
    assert zone._pending_dim12_echo and zone._unpaired_dim12_at is not None
    assert zone._local_offset == 0 and not zone._local_offset_numeric_known
    _feed(zone, "*#4*1*12*0210*3##", "*#4*1*13*01##")
    assert zone.native_target_temperature == 22


async def test_f03_4695_master_ignores_plain_dim14_and_does_not_run_c2(hass: HomeAssistant) -> None:
    gw = _make_gateway()
    master = _make_zone(hass, where="#0#1", gateway=gw)
    master.entity_id = "climate.master"
    _feed(master, "*4*110#0210*#0#1##")
    gw.request_zone_dimension.reset_mock()
    _feed(master, "*#4*1*14*0190*3##", "*4*110*#1##", "*#4*#1#2*14*0240*1##", "*#4*1*13*4##")
    assert master.native_target_temperature == 21
    assert master._last_dim14_temperature is None
    assert master._external_setpoint_unsub is None
    gw.request_zone_dimension.assert_not_called()
