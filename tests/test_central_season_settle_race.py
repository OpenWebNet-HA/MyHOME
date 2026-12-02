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
from OWNd.message import SEASON_CONDITIONING, SEASON_HEATING, OWNEvent

from custom_components.myhome import climate
from custom_components.myhome.gateway_events import note_central_unit_report
from tests.test_central_season_pair_delivery import _pending_sends, _until
from tests.test_crew_central_season_restore import (
    ANTIFREEZE,
    COOL,
    COOLING_PROGRAM,
    FLAGS,
    HEAT,
    HEATING_OFF,
    HEATING_PROGRAM,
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


# ── F1: post-settle re-check must not silently drop *4*3100*...## after timeout ──


async def test_f1_central_0_late_bare_echo_then_timeout_still_sends_restore(
    monkeypatch: Any,
) -> None:
    """Late bare-season echo (*4*1*#0##) + settle timeout must still send *4*3100*#0##."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.06)
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.01)

    # Late bare-season echo outside echo window flips _central_reported_season without a mode report.
    central._central_echo = None
    _replay(central, [HEAT])
    assert _sent(gw) == [HEAT]

    # Timeout must still send *4*3100*#0## (F1 path 1a).
    await asyncio.sleep(0.09)
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_f1_central_0_zone_target_season_report_then_timeout_still_sends_restore(
    monkeypatch: Any,
) -> None:
    """Zone target-season report (*4*102*#4##) + settle timeout must still send *4*3100*#0##."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.06)
    gw = _connected_gateway()
    gw.central_season = SEASON_CONDITIONING
    gw.central_season_learned_at = time.monotonic() - 10.0
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.01)

    # A zone report (*4*102*#4##) advances gateway.central_season / learned_at on non-echoing gateways.
    note_central_unit_report(gw, OWNEvent.parse("*4*102*#4##"))
    gw.central_season_learned_at = time.monotonic() + 1.0
    assert gw.central_season == SEASON_HEATING
    assert _sent(gw) == [HEAT]

    # Timeout must still send *4*3100*#0## (F1 path 1b).
    await asyncio.sleep(0.09)
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_f1_four_zone_late_bare_echo_then_timeout_still_sends_restore(
    monkeypatch: Any,
) -> None:
    """4-zone (#0#1) late bare-season echo (*4*0*#0#1##) + timeout must still send *4*3100*#0#1##."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.06)
    gw = _connected_gateway()
    central = _climate(gw, "#0#1", standalone=None, central=True)
    central.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.COOL))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.01)

    # Late bare-season echo flips _central_reported_season while _central_reported_idle stays False.
    central._central_echo = None
    central.handle_event(OWNEvent.parse("*4*0*#0#1##"))
    assert _sent(gw) == ["*4*0*#0#1##"]

    await asyncio.sleep(0.09)
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == ["*4*0*#0#1##", "*4*3100*#0#1##"]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_f1_four_zone_restored_season_and_vacation_then_timeout_still_sends_restore(
    monkeypatch: Any,
) -> None:
    """4-zone (#0#1) restored season + seasonless vacation (*4*33003*#0#1##) + timeout still sends *4*3100*#0#1##."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.06)
    gw = _connected_gateway()
    central = _climate(gw, "#0#1", standalone=None, central=True)
    # Restored season after HA restart: _season="heating", _central_reported_season=None.
    central._season = SEASON_HEATING
    assert central._central_reported_season is None
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.COOL))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.01)

    # Seasonless vacation sets _central_reported_idle=False while _central_reported_season stays None.
    central.handle_event(OWNEvent.parse("*4*33003*#0#1##"))
    assert _sent(gw) == ["*4*0*#0#1##"]

    await asyncio.sleep(0.09)
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == ["*4*0*#0#1##", "*4*3100*#0#1##"]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_f1_stale_mode_season_after_newer_zone_flip_then_timeout_still_sends_restore(
    monkeypatch: Any,
) -> None:
    """Stale _central_mode_reported_season from earlier in session + newer flip + timeout still restores."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.06)
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    # Earlier heating report sets _central_mode_reported_season="heating" and idle=False.
    _replay(central, [HEATING_PROGRAM, *FLAGS])
    # Newer bare season flip (or zone report) changes effective season to conditioning without a mode report.
    _replay(central, [COOL])
    assert central._central_mode_reported_season == SEASON_HEATING
    assert central._effective_central_reported_season() == SEASON_CONDITIONING
    futures = await _pending_sends(gw)

    # Switching back to HEAT is a cross-season change; stale _central_mode_reported_season must NOT skip 3100.
    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.01)
    assert _sent(gw) == [HEAT]

    await asyncio.sleep(0.09)
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_same_season_wake_with_wall_vacation_skips_restore() -> None:
    """Same-season #0 wake from antifreeze skips *4*3100*#0## if live wall vacation *4*33003*#0## arrives."""
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [ANTIFREEZE, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    # Wall vacation arrives while *4*1*#0## waits in the command pool.
    _replay(central, ["*4*33003*#0##"])
    futures[0].set_result(time.monotonic())
    await asyncio.wait_for(call, 0.5)
    assert _sent(gw) == [HEAT]


# ── F2: warm-standby failover & delegated WHO=4 secondary ────────────────────


async def test_f2_warm_standby_failover_waits_for_central_report() -> None:
    """Offline primary with connected WHO=4 warm standby still waits for the bridged central report."""
    gw = _gateway()
    gw.is_connected = False
    gw.is_follower = False

    class _Standby:
        is_connected = True

        def _profile_supports_who(self, who: int) -> bool:
            return who == 4

    standby = _Standby()
    gw._get_standby_gateway = lambda: standby  # type: ignore[method-assign]
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.05)
    # Standby bridges WHO=4 events to primary, so restore must wait for the central report.
    assert _sent(gw) == [HEAT]

    _replay(central, [ANTIFREEZE, *FLAGS])
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_f2_offline_primary_with_delegated_who4_secondary_no_standby_does_not_stall() -> None:
    """Offline primary with a delegated WHO=4 secondary (and no warm standby) sends restore immediately."""
    gw = _gateway()
    gw.is_connected = False
    gw.is_follower = False
    gw._get_standby_gateway = lambda: None  # type: ignore[method-assign]
    # Even if a delegated WHO=4 secondary is connected, topology.py never bridges WHO=4 from secondaries.
    secondary = _connected_gateway()
    gw._who4_target = lambda: secondary  # type: ignore[method-assign]
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 0.5)


async def test_f2_offline_follower_and_non_who4_standby_do_not_stall() -> None:
    """Disconnected follower and warm standby lacking WHO=4 support do not stall the settle wait."""
    # Case 1: disconnected follower itself.
    gw_follower = _gateway()
    gw_follower.is_connected = False
    gw_follower.is_follower = True
    c_follower = _climate(gw_follower, "#0", standalone=None, central=True)
    _replay(c_follower, [COOLING_PROGRAM, *FLAGS])
    f1 = await _pending_sends(gw_follower)
    call1 = asyncio.create_task(c_follower.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(f1) == 1)
    f1[0].set_result(time.monotonic())
    await _until(lambda: len(f1) == 2)
    assert _sent(gw_follower) == [HEAT, RESTORE]
    f1[1].set_result(time.monotonic())
    await asyncio.wait_for(call1, 0.5)

    # Case 2: connected warm standby whose profile does NOT support WHO=4.
    gw_no_who4 = _gateway()
    gw_no_who4.is_connected = False
    gw_no_who4.is_follower = False

    class _DoorOnlyStandby:
        is_connected = True

        def _profile_supports_who(self, who: int) -> bool:
            return who == 6

    gw_no_who4._get_standby_gateway = lambda: _DoorOnlyStandby()  # type: ignore[method-assign]
    c_no_who4 = _climate(gw_no_who4, "#0", standalone=None, central=True)
    _replay(c_no_who4, [COOLING_PROGRAM, *FLAGS])
    f2 = await _pending_sends(gw_no_who4)
    call2 = asyncio.create_task(c_no_who4.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(f2) == 1)
    f2[0].set_result(time.monotonic())
    await _until(lambda: len(f2) == 2)
    assert _sent(gw_no_who4) == [HEAT, RESTORE]
    f2[1].set_result(time.monotonic())
    await asyncio.wait_for(call2, 0.5)


# ── #0#1 non-idle / timeout, cancellation, and entity unload/rename lifecycle ──


async def test_four_zone_non_idle_target_report_skips_restore() -> None:
    """4-zone (#0#1) non-idle target-season report (*4*210#0220*#0#1##) skips *4*3100*#0#1##."""
    gw = _connected_gateway()
    central = _climate(gw, "#0#1", standalone=None, central=True)
    central.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.COOL))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.02)

    central.handle_event(OWNEvent.parse("*4*210#0220*#0#1##"))
    await asyncio.wait_for(call, 1.0)
    assert _sent(gw) == ["*4*0*#0#1##"]


async def test_four_zone_timeout_still_sends_restore(monkeypatch: Any) -> None:
    """4-zone (#0#1) timeout fallback still sends *4*3100*#0#1##."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.06)
    gw = _connected_gateway()
    central = _climate(gw, "#0#1", standalone=None, central=True)
    central.handle_event(OWNEvent.parse("*4*1103*#0#1##"))
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.COOL))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.09)
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == ["*4*0*#0#1##", "*4*3100*#0#1##"]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(call, 1.0)


async def test_mid_wait_cancellation_releases_lock_and_skips_restore() -> None:
    """Cancelling a service call mid-settle releases _central_command_lock without sending *4*3100*#0##."""
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.02)
    assert central._central_command_lock.locked()

    call.cancel()
    try:
        await call
    except asyncio.CancelledError:
        pass

    assert not central._central_command_lock.locked()
    assert _sent(gw) == [HEAT]

    # A subsequent command acquires the lock cleanly.
    off_call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.OFF))
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == [HEAT, "*4*303*#0##"]
    futures[1].set_result(time.monotonic())
    await asyncio.wait_for(off_call, 1.0)


async def test_mid_wait_entity_unload_aborts_immediately_and_rename_rearms(hass: Any) -> None:
    """Unloading a central entity mid-wait wakes immediately without *4*3100*#0##; rename re-arms it."""
    gw = _connected_gateway()
    gw.availability_signal = "myhome_avail_test"
    central = _climate(gw, "#0", standalone=None, central=True)
    central.hass = hass
    central._hass = hass
    central._on_remove = []
    await central.async_added_to_hass()
    _replay(central, [COOLING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    call = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.sleep(0.02)

    # Simulate HA entity removal / integration unload mid-wait.
    t0 = time.monotonic()
    for cb in list(central._on_remove):
        cb()
    central._on_remove.clear()
    await asyncio.wait_for(call, 0.5)
    assert time.monotonic() - t0 < 0.5
    assert _sent(gw) == [HEAT]

    # Simulate HA entity_id rename (#1062): re-adding the entity resets unloading state cleanly.
    await central.async_added_to_hass()
    gw.send.reset_mock()
    futures2 = await _pending_sends(gw)
    call2 = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures2) == 1)
    futures2[0].set_result(time.monotonic())
    await asyncio.sleep(0.02)
    assert _sent(gw) == [HEAT]
    _replay(central, [ANTIFREEZE, *FLAGS])
    await _until(lambda: len(futures2) == 2)
    assert _sent(gw) == [HEAT, RESTORE]
    futures2[1].set_result(time.monotonic())
    await asyncio.wait_for(call2, 1.0)
    for cb in list(central._on_remove):
        cb()
    central._on_remove.clear()
