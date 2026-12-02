"""Cross-season central unit settle tests (#0 3550 and #0#N 4695).

Live F455 1.0.76 + BTicino 3550 capture (2026-12-02) showed F455 ACKs *4*0*#0## /
*4*1*#0## in ~4 ms while the 3550 needs ~240-610 ms (up to ~1.8 s after a busy
burst) to finish flipping season and emit *4*202*#0## / *4*102*#0##. Sending
*4*3100*#0## ~57 ms after the season frame raced with the 3550 and left the plant
stuck in thermal protection / antifreeze.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from homeassistant.components.climate.const import HVACMode
from OWNd.message import OWNEvent

from custom_components.myhome import climate
from tests.test_central_season_pair_delivery import _pending_sends, _until
from tests.test_crew_central_season_restore import (
    ANTIFREEZE,
    COOL,
    COOLING_PROGRAM,
    FLAGS,
    HEAT,
    HEATING_OFF,
    RESTORE,
    THERMAL_PROTECTION,
    _climate,
    _gateway,
    _replay,
    _sent,
)
from tests.test_crew_central_season_restore import (
    _entity_base_init as _entity_base_init,
)


def _connected_gateway() -> Any:
    gw = _gateway()
    gw.is_connected = True
    return gw


async def test_cross_season_waits_for_central_protection_report_before_restore() -> None:
    """On a live connected gateway, *4*3100*#0## waits until *4*102*#0## arrives."""
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    assert _sent(gw) == [HEAT]

    # Fast bare-metal F455 ACK resolves immediately (~4 ms); restore must NOT go out yet.
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.05)
    assert _sent(gw) == [HEAT]

    # A stray old-season report from a prior command must NOT release *4*3100*#0## early.
    _replay(central, [COOLING_PROGRAM])
    await asyncio.sleep(0.05)
    assert _sent(gw) == [HEAT]

    # A bare season selector (e.g. late command echo or another client's *4*1*#0##) must NOT
    # release *4*3100*#0## either — only a real operating-mode report from the central unit does.
    central._central_echo = None  # simulate echo window already expired
    _replay(central, [HEAT])
    await asyncio.sleep(0.05)
    assert _sent(gw) == [HEAT]

    # Once the 3550 emits *4*102*#0## (antifreeze in heating), *4*3100*#0## goes out immediately.
    _replay(central, [ANTIFREEZE, *FLAGS])
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_cross_season_off_to_cool_waits_for_thermal_protection_report() -> None:
    """Switching OFF (heating *4*103*#0##) -> COOL waits for *4*202*#0## before *4*3100*#0##."""
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [HEATING_OFF, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.COOL))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.05)
    assert _sent(gw) == [COOL]

    _replay(central, [THERMAL_PROTECTION, *FLAGS])
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [COOL, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_cross_season_non_idle_target_report_skips_restore() -> None:
    """If the central unit answers in the target season with a running mode, skip *4*3100*#0##."""
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.02)

    # Central unit reports manual heating setpoint in target season (not idle).
    _replay(central, ["*4*110#0210*#0##"])
    await asyncio.wait_for(call, 1.0)
    assert _sent(gw) == [HEAT]


async def test_cross_season_timeout_still_sends_restore(monkeypatch: Any) -> None:
    """If the central unit never answers, *4*3100*#0## still goes out after the bounded timeout."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.08)
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.12)
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_cross_season_zero_timeout_returns_via_deadline_guard(monkeypatch: Any) -> None:
    """Zero settle timeout exercises the deadline guard without blocking."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.0)
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_same_season_wake_does_not_wait_for_central_report() -> None:
    """Same-season wake (antifreeze -> heat) sends *4*3100*#0## immediately without waiting."""
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [ANTIFREEZE, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 0.5)


async def test_four_zone_central_cross_season_waits_for_protection_report() -> None:
    """4-zone central unit (#0#1, 4695) waits for *4*202*#0#1## before sending *4*3100*#0#1##."""
    gw = _connected_gateway()
    central = _climate(gw, "#0#1", standalone=None, central=True)
    central.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.COOL))
    await _until(lambda: len(futures) == 1)
    assert _sent(gw) == ["*4*0*#0#1##"]
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.05)
    assert _sent(gw) == ["*4*0*#0#1##"]

    # 4695 emits thermal protection report in conditioning (plant-cu4695.tsv:31).
    central.handle_event(OWNEvent.parse("*4*202*#0#1##"))
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == ["*4*0*#0#1##", "*4*3100*#0#1##"]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)
