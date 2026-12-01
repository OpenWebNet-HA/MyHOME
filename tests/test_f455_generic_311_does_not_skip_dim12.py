"""Regression tests for F455 synthetic ``*4*311*#Z##`` during silent-zone polling.

Live F455 1.0.76 plant capture (2026-12-01 21:27:01):
* Central unit #0 reported conditioning (``*4*2101*#0##``), and standalone zone 2 was in heating
  at 24.5 C (``*4*1*2##``, ``*#4*2*12*0245*3##``).
* During zone 2's silent-zone poll (``['*#4*2*13##', '*#4*2*14##', '*#4*2*12##']``):
  - ``*#4*2*13##`` answered ``*#4*2*13*00##`` (21:27:01.454),
  - 4 ms later (21:27:01.458) the F455 firmware synthesized ``*4*311*#2##``,
  - 0.5 s later (21:27:01.961), inside the 0.75 s pacing gap before ``*#4*2*14##`` was sent,
    ``_GENERIC_ZONE_FRAME_HOLD`` released ``*4*311*#2##`` and set ``hvac_mode = auto``,
  - ``*#4*2*14##`` answered ``*#4*2*14*0245*3##`` (21:27:02.322),
  - ``_silent_read_answered('*#4*2*12##')`` saw ``hvac_mode == auto`` and skipped ``*#4*2*12##``!
* Because ``*#4*2*12##`` was never sent, zone 2 never emitted ``*4*1*2##`` (or ``*4*303*2##`` /
  ``*4*102*2##`` if off/antifreeze), never ran standalone detection, and stayed stuck in ``auto``
  with ``hvac_modes=['off', 'auto', 'heat', 'cool']`` while F461 showed ``heat`` /
  ``['off', 'heat', 'cool']``.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from homeassistant.components.climate.const import HVACMode
from OWNd.message import OWNHeatingEvent

from custom_components.myhome import climate as climate_module
from custom_components.myhome.climate import MyHOMEClimate
from tests.test_f455_zone_polling import _handler, _queued, _ready

pytestmark = pytest.mark.usefixtures("fast_bus_pacing")


def _zone(hass, handler, where: str) -> MyHOMEClimate:
    zone = MyHOMEClimate(
        hass=hass,
        name=f"Climate Zone {where}",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=True,
        fan=False,
        standalone=None,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=handler,
    )
    zone.hass = hass
    zone.platform = MagicMock()
    zone.entity_id = f"climate.climate_zone_{where}"
    zone.async_write_ha_state = MagicMock()
    return zone


def _mark_central_season(handler, season: str) -> None:
    handler.has_central_unit = True
    handler.central_season = season
    handler.central_season_changed_at = 0.0


async def test_f455_synthetic_311_after_dim13_does_not_skip_dim12_standalone_heating(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live 2026-12-01 F455 bug: synthetic *4*311*#2## after *13## must not skip *12##."""
    monkeypatch.setattr(climate_module, "STANDALONE_SEASON_CONFIRM_DELAY", 0.01)
    monkeypatch.setattr(climate_module, "CENTRAL_SEASON_SETTLE", 0.0)

    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2")
    zone2.platform = MagicMock()
    zone2.entity_id = "climate.climate_zone_2"
    dim12_confirm_sent = False

    def _request_dim(where: str, dim: int, **_kwargs):
        nonlocal dim12_confirm_sent
        if dim == 12:
            dim12_confirm_sent = True
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0245*3##"))
            zone2.handle_event(OWNHeatingEvent("*4*1*2##"))
        return True

    handler.request_zone_dimension = _request_dim

    # Central unit #0 reports conditioning before zone 2's silent-zone poll runs, broadcasting
    # HVACMode.COOL to every zone (live F455 log: #0 at 22:05:29, zone 2 poll at 22:05:33).
    zone2._handle_central_mode_update(HVACMode.COOL)
    assert zone2.hvac_mode == HVACMode.COOL
    assert zone2._mode_inferred is True

    # Temperature, actuator, and fan speed already seen in sweep (as in the live F455 log).
    zone2.handle_event(OWNHeatingEvent("*#4*2#1*20*8##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*19*5*8##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*11*0##"))

    # Capture held generic-frame timer so we can fire it during the pacing gap before *14##.
    held_timers: list = []

    def _capture_timer(_hass, _delay, cb):
        held_timers.append(cb)
        return lambda: held_timers.remove(cb) if cb in held_timers else None

    monkeypatch.setattr(climate_module, "async_call_later", _capture_timer)

    async def _send(command):
        raw = str(command)
        if raw == "*#4*2*13##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*13*00##"))
            # F455 synthesizes *4*311*#2## 4 ms after *#4*2*13*00##, and the 0.5 s hold
            # expires during the 0.75 s pacing delay before *#4*2*14## leaves.
            zone2.handle_event(OWNHeatingEvent("*4*311*#2##"))
            assert len(held_timers) == 1
            held_timers.pop()(None)
            assert zone2.hvac_mode == HVACMode.AUTO
        elif raw == "*#4*2*14##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*14*0245*3##"))
        elif raw == "*#4*2*12##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0245*3##"))
            zone2.handle_event(OWNHeatingEvent("*4*1*2##"))

    _ready(handler, side_effect=_send)
    await zone2._poll_if_silent(grace=0)

    assert [f for f in _queued(handler) if not f.endswith("*11##")] == [
        "*#4*2*13##",
        "*#4*2*14##",
        "*#4*2*12##",
    ]
    # Wait for standalone season confirmation background task to finish.
    if zone2._season_check_task is not None:
        await asyncio.wait_for(zone2._season_check_task, timeout=2.0)

    assert dim12_confirm_sent is True
    assert zone2._standalone_detected is True
    assert zone2.hvac_mode == HVACMode.HEAT
    assert HVACMode.AUTO not in zone2.hvac_modes
    assert zone2.extra_state_attributes.get("zone_operation") is None


@pytest.mark.parametrize(
    ("zone_reply", "expected_mode", "expected_op"),
    [
        ("*4*303*2##", HVACMode.OFF, None),
        ("*4*102*2##", HVACMode.OFF, "antifreeze"),
    ],
)
async def test_f455_synthetic_311_does_not_mask_standalone_off_or_antifreeze(
    hass,
    monkeypatch: pytest.MonkeyPatch,
    zone_reply: str,
    expected_mode: HVACMode,
    expected_op: str | None,
) -> None:
    """When standalone zone 2 is OFF or in antifreeze, synthetic *4*311*#2## must not skip *12##."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2")
    zone2.platform = MagicMock()
    zone2.entity_id = "climate.climate_zone_2"
    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*19*5*0##"))

    held_timers: list = []
    monkeypatch.setattr(
        climate_module,
        "async_call_later",
        lambda _h, _d, cb: (
            held_timers.append(cb),
            lambda: held_timers.remove(cb) if cb in held_timers else None,
        )[1],
    )

    async def _send(command):
        raw = str(command)
        if raw == "*#4*2*13##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*13*00##"))
            zone2.handle_event(OWNHeatingEvent("*4*311*#2##"))
            held_timers.pop()(None)
        elif raw == "*#4*2*14##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*14*0245*3##"))
        elif raw == "*#4*2*12##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0070*3##"))
            zone2.handle_event(OWNHeatingEvent(zone_reply))

    _ready(handler, side_effect=_send)
    await zone2._poll_if_silent(grace=0)

    assert "*#4*2*12##" in _queued(handler)
    assert zone2.hvac_mode == expected_mode
    assert zone2.extra_state_attributes.get("zone_operation") == expected_op


async def test_subordinate_zone_with_real_seasonal_status_still_skips_dim12(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When *4*311*#4## is replaced by *4*211*#4## (real central status), *12## is still skipped."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone4 = _zone(hass, handler, "4")
    zone4.platform = MagicMock()
    zone4.entity_id = "climate.climate_zone_4"
    zone4.handle_event(OWNHeatingEvent("*#4*4*0*0242##"))
    zone4.handle_event(OWNHeatingEvent("*#4*4*19*5*0##"))
    zone4.handle_event(OWNHeatingEvent("*#4*4*11*0##"))

    held_timers: list = []
    monkeypatch.setattr(
        climate_module,
        "async_call_later",
        lambda _h, _d, cb: (
            held_timers.append(cb),
            lambda: held_timers.remove(cb) if cb in held_timers else None,
        )[1],
    )

    async def _send(command):
        raw = str(command)
        if raw == "*#4*4*13##":
            zone4.handle_event(OWNHeatingEvent("*#4*4*13*00##"))
            zone4.handle_event(OWNHeatingEvent("*4*311*#4##"))
            # Real central-unit seasonal status replaces *4*311*#4## before the 0.5 s timer fires.
            zone4.handle_event(OWNHeatingEvent("*4*211*#4##"))
        elif raw == "*#4*4*14##":
            zone4.handle_event(OWNHeatingEvent("*#4*4*14*0250*3##"))

    _ready(handler, side_effect=_send)
    await zone4._poll_if_silent(grace=0)

    assert held_timers == []
    assert [f for f in _queued(handler) if not f.endswith("*11##")] == ["*#4*4*13##", "*#4*4*14##"]
    assert zone4.hvac_mode == HVACMode.COOL


async def test_central_zone_with_only_generic_311_keeps_auto_after_dim12_season(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine central-managed zone whose central only sent *4*311*#1## stays AUTO after *4*1*1##."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "heating")
    zone1 = _zone(hass, handler, "1")
    zone1.platform = MagicMock()
    zone1.entity_id = "climate.climate_zone_1"
    zone1.handle_event(OWNHeatingEvent("*#4*1*0*0210##"))
    zone1.handle_event(OWNHeatingEvent("*#4*1*19*0*0##"))

    held_timers: list = []
    monkeypatch.setattr(
        climate_module,
        "async_call_later",
        lambda _h, _d, cb: (
            held_timers.append(cb),
            lambda: held_timers.remove(cb) if cb in held_timers else None,
        )[1],
    )

    async def _send(command):
        raw = str(command)
        if raw == "*#4*1*13##":
            zone1.handle_event(OWNHeatingEvent("*#4*1*13*00##"))
            zone1.handle_event(OWNHeatingEvent("*4*311*#1##"))
            held_timers.pop()(None)
        elif raw == "*#4*1*14##":
            zone1.handle_event(OWNHeatingEvent("*#4*1*14*0215*3##"))
        elif raw == "*#4*1*12##":
            zone1.handle_event(OWNHeatingEvent("*#4*1*12*0215*3##"))
            # Same season as central unit (#0 is heating): zone stays AUTO, flag clears.
            zone1.handle_event(OWNHeatingEvent("*4*1*1##"))

    _ready(handler, side_effect=_send)
    await zone1._poll_if_silent(grace=0)

    assert _queued(handler) == ["*#4*1*13##", "*#4*1*14##", "*#4*1*12##"]
    assert zone1.hvac_mode == HVACMode.AUTO
    assert zone1._mode_inferred is False
    assert zone1._silent_zone_reads() == []


async def test_central_mode_broadcast_alone_does_not_skip_dim12_for_silent_zone(hass) -> None:
    """Even without *4*311*#2##, #0's season broadcast alone must not suppress *#4*2*12##."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2")
    zone2._handle_central_mode_update(HVACMode.COOL)
    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*19*0*0##"))

    async def _send(command):
        raw = str(command)
        if raw == "*#4*2*13##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*13*00##"))
        elif raw == "*#4*2*14##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*14*0245*3##"))
        elif raw == "*#4*2*12##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0245*3##"))
            zone2.handle_event(OWNHeatingEvent("*4*1*2##"))

    _ready(handler, side_effect=_send)
    await zone2._poll_if_silent(grace=0)

    assert _queued(handler) == ["*#4*2*13##", "*#4*2*14##", "*#4*2*12##"]
    assert zone2._mode_inferred is False
    assert zone2._own_season == "heating"
