"""#1189: preserve dial verification without waiting for unusable setpoint pairs."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate.const import HVACMode
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError

from custom_components.myhome import gateway
from custom_components.myhome.climate import MyHOMEClimate
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from tests.test_climate_actuator_status import _handler
from tests.test_climate_scale70_wave5 import DIAL, HEAT, NOMINAL, PLUS_TWO, WRITE, _worker_plant
from tests.test_climate_wave1b_dial_and_dim14 import _feed, _make_zone

pytestmark = pytest.mark.usefixtures("fast_bus_pacing")
type Plant = tuple[MyHOMEGatewayHandler, MyHOMEClimate]
type WorkerPlant = tuple[MyHOMEGatewayHandler, MyHOMEClimate, MagicMock]
worker_plant = pytest.fixture(_worker_plant)


def _zone(hass: HomeAssistant, handler: Any, where: str, *, standalone: bool | None = True) -> MyHOMEClimate:
    zone = _make_zone(hass, where=where, standalone=standalone, gateway=handler)
    zone.hass = hass
    return zone


@pytest.fixture
def plant(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Plant:
    monkeypatch.setattr(gateway, "ZONE_REQUEST_COALESCE", 0)
    handler = _handler(hass, "MH202")
    handler._initial_discovery_done.set()
    monkeypatch.setattr(handler, "send", AsyncMock(return_value=None))
    monkeypatch.setattr(handler, "send_status_request", AsyncMock(return_value=None))
    return handler, _zone(hass, handler, "2")


def _frames(sender: object) -> list[str]:
    assert isinstance(sender, AsyncMock)
    return [str(call.args[0]) for call in sender.await_args_list]


async def test_mh202_protected_zone_does_not_interrupt_preset(hass: HomeAssistant, plant: Plant) -> None:
    """#1189: the scheduler writes zone 2 between a compensated and a normal zone."""
    handler, zone = plant
    first, last = (_zone(hass, handler, where) for where in ("18", "3"))
    _feed(first, "*4*1*18##", "*#4*18*13*11##")
    _feed(zone, "*#4*2*14*0170*3##", "*#4*2*12*0070*3##", "*4*102*2##", "*#4*2*13*5##")
    _feed(last, "*4*1*3##", "*#4*3*13*00##")
    async with asyncio.timeout(1):
        await first.async_set_temperature(temperature=15)
        await zone.async_set_hvac_mode(HVACMode.HEAT)
        await zone.async_set_temperature(temperature=15)
        _feed(zone, "*#4*2*12*0070*3##", "*4*102*2##")
        await last.async_set_temperature(temperature=15)
    assert _frames(handler.send) == [
        "*#4*18*#14*0160*3##", "*#4*2*#14*0170*1##", "*#4*2*#14*0150*3##", "*#4*3*#14*0150*3##",
    ]
    assert not _frames(handler.send_status_request) and zone._offset_pair is None
    assert (zone._target_temperature, zone._local_offset, zone._knob_pos) == (17, 0, "*")
    assert zone._local_offset_reconcile_needed


@pytest.mark.parametrize(("knob", "code", "nominal"), [("*", "5", 210), ("OFF", "4", 210), ("*", "11", 220)])
async def test_restored_off_dial_verified_once_per_session(
    plant: Plant, knob: str, code: str, nominal: int
) -> None:
    handler, zone = plant
    await zone.async_restore_last_state(State(zone.entity_id, "off", {"knob_pos": knob}))
    assert zone._offset_session is None and zone._local_offset_reconcile_needed
    assert isinstance(handler.send_status_request, AsyncMock)
    handler.send_status_request.side_effect = lambda _: _feed(zone, f"*#4*2*13*{code}##")
    async with asyncio.timeout(1):
        await zone.async_set_temperature(temperature=21)
        await zone.async_set_temperature(temperature=21)
        assert _frames(handler.send_status_request) == [DIAL]
        handler.event_connections += 1
        await zone.async_set_temperature(temperature=21)
    assert _frames(handler.send_status_request) == [DIAL] * 2
    assert _frames(handler.send) == [f"*#4*2*#14*{nominal:04d}*3##"] * 3
    assert zone._local_offset_reconcile_needed == (code != "11")


@pytest.mark.parametrize(("where", "target"), [("2", "#2"), ("#2#1", "2")])
async def test_protected_zone_keeps_3550_or_4695_address(
    hass: HomeAssistant, plant: Plant, where: str, target: str
) -> None:
    handler, _ = plant
    handler.has_central_unit = True
    zone = _zone(hass, handler, where, standalone=None)
    _feed(zone, "*4*102*2##", "*#4*2*13*5##")
    async with asyncio.timeout(1):
        await zone.async_set_temperature(temperature=21)
    assert _frames(handler.send) == [f"*#4*{target}*#14*0210*3##"]
    assert not _frames(handler.send_status_request) and zone._local_offset_reconcile_needed


@pytest.mark.parametrize("season", [HEAT, "*4*0*2##"])
@pytest.mark.parametrize("code", [4, 5, 6, 7, 8, 9])
async def test_leaving_protection_writers_share_active_pair(plant: Plant, season: str, code: int) -> None:
    handler, zone = plant
    _feed(zone, "*4*102*2##", f"*#4*2*13*{code}##")
    async with asyncio.timeout(1):
        await zone.async_set_temperature(temperature=21)
        _feed(zone, season)
        await handler.wait_for_zone_requests()
        assert _frames(handler.send_status_request) == ["*#4*2*12##", "*#4*2*14##"]
        first = asyncio.create_task(zone.async_set_temperature(temperature=22))
        latest = asyncio.create_task(zone.async_set_temperature(temperature=23))
        await asyncio.sleep(0)
        assert not first.done() and not latest.done() and _frames(handler.send) == [WRITE]
        _feed(zone, "*#4*2*12*0220*3##", NOMINAL)
        await asyncio.gather(first, latest)
    assert _frames(handler.send_status_request) == ["*#4*2*12##", "*#4*2*14##"]
    assert _frames(handler.send) == [WRITE, WRITE] and not zone._local_offset_reconcile_needed


async def test_active_writer_waits_for_replacement_pair(plant: Plant) -> None:
    handler, zone = plant
    _feed(zone, HEAT, "*#4*2*13*5##")
    async with asyncio.timeout(1):
        await handler.wait_for_zone_requests()
        writer = asyncio.create_task(zone.async_set_temperature(temperature=23))
        await asyncio.sleep(0)
        _feed(zone, "*#4*2*13*6##")
        await handler.wait_for_zone_requests()
        assert not writer.done() and not _frames(handler.send)
        _feed(zone, "*#4*2*12*0220*3##", NOMINAL)
        await writer
    assert _frames(handler.send_status_request) == ["*#4*2*12##", "*#4*2*14##"] * 2
    assert _frames(handler.send) == [WRITE]


@pytest.mark.parametrize("cause", ["unpollable", "withdrawn", "protection"])
async def test_active_writer_never_waits_for_an_absent_pair(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    handler, zone = plant
    if cause == "unpollable":
        monkeypatch.setattr(zone, "_request_zone_dimension", MagicMock(return_value=False))
    _feed(zone, HEAT, "*#4*2*13*5##")
    async with asyncio.timeout(1):
        await handler.wait_for_zone_requests()
        if cause == "protection":
            asyncio.get_running_loop().call_soon(_feed, zone, "*4*102*2##")
            await zone.async_set_temperature(temperature=21)
            assert _frames(handler.send) == [WRITE]
        else:
            if cause == "withdrawn":
                asyncio.get_running_loop().call_soon(zone._cancel_offset_pair)
            with pytest.raises(HomeAssistantError) as err:
                await zone.async_set_temperature(temperature=21)
            assert err.value.translation_key == "local_offset_uncertain"
            assert not _frames(handler.send)
    assert zone._offset_pair is None and zone._local_offset_reconcile_needed


@pytest.mark.parametrize(("what", "code"), [
    (303, 4), (102, 5), (202, 5), (302, 5), (303, 6), (107, 6), (108, 6),
    (None, 7), (303, 8), (303, 9), pytest.param(1, 6, id="central-antifreeze"),
])
async def test_worker_writes_without_unconfirmed_dial_when_pair_cannot_help(
    worker_plant: WorkerPlant, what: int | None, code: int
) -> None:
    handler, zone, session = worker_plant
    if what is not None:
        _feed(zone, f"*4*{what}*2##")
    if what == 1:
        zone._central_operation = "antifreeze"
    _feed(zone, PLUS_TWO, f"*#4*2*13*{code}##")
    assert zone._local_offset == (0 if code in (4, 5) else 2)
    async with asyncio.timeout(1):
        writer = asyncio.create_task(zone.async_set_temperature(temperature=21))
        await asyncio.sleep(0)
        handler.send_buffer.put_nowait(None)
        await handler.sending_loop(0)
        await writer
    assert [str(c.kwargs["message"]) for c in session.send.await_args_list] == [WRITE]
    assert zone._offset_pair is None and zone._local_offset_reconcile_needed


@pytest.mark.parametrize("change", ["*#4*2*13*11##", HEAT, "unload"])
async def test_worker_rechecks_protected_write_before_transmit(
    worker_plant: WorkerPlant, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    handler, zone, session = worker_plant
    monkeypatch.setattr(handler, "request_zone_dimension", MagicMock())
    _feed(zone, "*4*102*2##", "*#4*2*13*5##")
    async with asyncio.timeout(1):
        writer = asyncio.create_task(zone.async_set_temperature(temperature=21))
        await asyncio.sleep(0)
        queued = handler.send_buffer.qsize()
        if change == "unload":
            zone._on_zone_remove()
        else:
            _feed(zone, change)
        handler.send_buffer.put_nowait(None)
        await handler.sending_loop(0)
        if change == "unload":
            await writer
        else:
            with pytest.raises(HomeAssistantError) as err:
                await writer
            assert err.value.translation_key == "local_offset_uncertain"
    assert queued == 1 and not session.send.await_count and not zone._write_op_seq


@pytest.mark.parametrize(("mode", "wire_mode"), [(HVACMode.HEAT, 1), (HVACMode.COOL, 2), (HVACMode.AUTO, 3)])
async def test_mode_using_only_dim12_during_comfort(plant: Plant, mode: HVACMode, wire_mode: int) -> None:
    handler, zone = plant
    _feed(zone, HEAT, "*#4*2*12*0230*3##", "*4*108*2##", "*#4*2*13*6##")
    assert zone._nominal_from_dim12 and zone._zone_operation == "comfort"
    async with asyncio.timeout(1):
        await zone.async_set_hvac_mode(mode)
    assert _frames(handler.send) == [f"*#4*2*#14*0230*{wire_mode}##"]
    assert not _frames(handler.send_status_request) and zone._local_offset_reconcile_needed
