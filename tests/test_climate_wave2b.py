"""Wave 2b regression tests: F-04 (turn_on), F-05/F-06 (3550 OFF & cold-start races, known #0 startup poll),
F-12 (#0 stale target_temperature + D3), and F-17(3) (live remote_control == "disabled" guard).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.components.climate.const import HVACMode
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.restore_state import RestoredExtraData
from OWNd.message import SEASON_CONDITIONING, SEASON_HEATING, OWNEvent, OWNHeatingEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import climate
from custom_components.myhome.climate import MyHOMEClimate
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.gateway import (
    ALL_ACTUATORS_REQUEST,
    CENTRAL_STATUS_REQUEST,
    STARTUP_CENTRAL_STATUS_REQUEST,
    MyHOMEGatewayHandler,
)
from tests.conftest import attach_runtime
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


def _connected_gateway(*, has_central_unit: bool = True) -> Any:
    gw = _gateway()
    gw.is_connected = True
    gw.has_central_unit = has_central_unit
    gw.central_season = None
    gw.central_season_learned_at = None
    gw.send_status_request = AsyncMock(return_value=None)
    return gw


def _make_zone(
    gw: Any,
    where: str,
    *,
    central: bool = False,
    standalone: bool | None = None,
    heating: bool = True,
    cooling: bool | None = True,
    interface: str | None = None,
) -> MyHOMEClimate:
    ent = MyHOMEClimate(
        hass=None,
        name=f"Entity {where}",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=heating,
        cooling=cooling,
        fan=False,
        standalone=standalone,
        central=central,
        manufacturer="BTicino",
        model="Central Unit (3550)" if central else "Heating Zone",
        gateway=gw,
        interface=interface,
    )
    slug = where.lstrip("#").replace("#", "_")
    ent.entity_id = f"climate.test_{slug}"
    ent.async_write_ha_state = MagicMock()
    return ent


# ───────────────────────────────────────────────────────────────────────────
# F-04: climate.turn_on (central units #0 / #0#N, 3550 zones, 4695 slaves, standalone)
# ───────────────────────────────────────────────────────────────────────────


async def test_f04_turn_on_3550_cooling_off_does_not_switch_to_heating() -> None:
    """Calling turn_on when 3550 #0 is OFF in cooling wakes COOL, never HEAT, without calling async_set_hvac_mode."""
    gw = _gateway()
    central = _make_zone(gw, "#0", central=True)
    _replay(central, ["*4*203*#0##", *FLAGS])
    central.async_set_hvac_mode = AsyncMock(side_effect=AssertionError("must not call public setter"))  # type: ignore[method-assign]

    await central.async_turn_on()
    assert _sent(gw) == [COOL, RESTORE]


async def test_f04_turn_on_3550_protection_treated_as_idle_not_active() -> None:
    """Protection (antifreeze / thermal_protection) has hvac_mode=HEAT/COOL but counts as idle for turn_on."""
    gw = _gateway()
    central = _make_zone(gw, "#0", central=True)
    _replay(central, [THERMAL_PROTECTION, *FLAGS])
    assert central.hvac_mode == HVACMode.COOL
    assert central.extra_state_attributes["central_operation"] == "thermal_protection"

    await central.async_turn_on()
    assert _sent(gw) == [COOL, RESTORE]


async def test_f04_turn_on_3550_already_active_is_noop() -> None:
    """turn_on on an already running 3550 #0 (program, manual, or AUTO) is a no-op."""
    gw = _gateway()
    central = _make_zone(gw, "#0", central=True)
    _replay(central, ["*4*110#0210*#0##", *FLAGS])
    await central.async_turn_on()
    assert _sent(gw) == []

    _replay(central, [COOLING_PROGRAM, *FLAGS])
    await central.async_turn_on()
    assert _sent(gw) == []


async def test_f04_turn_on_3550_unknown_season_queries_live_and_ignores_restored(
    monkeypatch: Any,
) -> None:
    """Unknown live season queries *#4*#0## under lock, ignoring restored heating season."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.15)
    gw = _connected_gateway()
    central = _make_zone(gw, "#0", central=True)
    await central.async_restore_last_state(State(central.entity_id, "off", {"season": "heating"}))

    async def _answer_cooling_off(cmd: Any) -> asyncio.Future[float]:
        assert str(cmd) == "*#4*#0##"
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_result(time.monotonic())
        asyncio.get_running_loop().call_soon(
            lambda: _replay(central, ["*4*203*#0##", *FLAGS])
        )
        return fut

    gw.send_status_request = AsyncMock(side_effect=_answer_cooling_off)
    await central.async_turn_on()
    gw.send_status_request.assert_awaited_once()
    assert _sent(gw) == [COOL, RESTORE]


async def test_f04_turn_on_3550_query_discovers_active_manual_skips_3100(
    monkeypatch: Any,
) -> None:
    """If the live query under lock reveals active manual mode, turn_on becomes a no-op (no *4*3100* overwrite)."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.15)
    gw = _connected_gateway()
    central = _make_zone(gw, "#0", central=True)
    await central.async_restore_last_state(State(central.entity_id, "off", {"season": "heating"}))

    async def _answer_manual(cmd: Any) -> None:
        asyncio.get_running_loop().call_soon(
            lambda: _replay(central, ["*4*110#0215*#0##", *FLAGS])
        )

    gw.send_status_request = AsyncMock(side_effect=_answer_manual)
    await central.async_turn_on()
    assert _sent(gw) == []


async def test_f04_turn_on_3550_unknown_season_fallbacks_and_errors(
    monkeypatch: Any,
) -> None:
    """When live season remains unknown: single-season uses configured side, confirmed idle sends 3100, else raises."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.04)

    # 1. Dual-season, no response, not confirmed idle -> raises HomeAssistantError
    gw = _connected_gateway()
    cu = _make_zone(gw, "#0", central=True)
    with pytest.raises(HomeAssistantError):
        await cu.async_turn_on()
    assert _sent(gw) == []

    # 2. Dual-season, confirmed live generic OFF (*4*303*#0##, season=None) -> sends *4*3100*#0##
    gw2 = _gateway()
    cu2 = _make_zone(gw2, "#0", central=True)
    _replay(cu2, ["*4*303*#0##"])
    await cu2.async_turn_on()
    assert _sent(gw2) == [RESTORE]

    # 3. Single-season heating only -> uses HEAT even with unknown season
    gw3 = _gateway()
    cu3 = _make_zone(gw3, "#0", central=True, heating=True, cooling=False)
    await cu3.async_turn_on()
    assert _sent(gw3) == [HEAT]

    # 4. Single-season cooling only -> uses COOL even with unknown season
    gw4 = _gateway()
    cu4 = _make_zone(gw4, "#0", central=True, heating=False, cooling=True)
    await cu4.async_turn_on()
    assert _sent(gw4) == [COOL]

    # 5. Single-season config conflict with live season -> ServiceValidationError
    gw5 = _gateway()
    cu5 = _make_zone(gw5, "#0", central=True, heating=True, cooling=False)
    _replay(cu5, ["*4*203*#0##"])
    with pytest.raises(ServiceValidationError):
        await cu5.async_turn_on()
    assert _sent(gw5) == []


async def test_f04_turn_on_query_edge_cases(monkeypatch: Any) -> None:
    """Exercise live query exception, NACK, timeout cancellation, zero timeout, and unload abort."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.03)
    monkeypatch.setattr(climate, "SETPOINT_DELIVERY_TIMEOUT", 0.02)

    # 1. send_status_request raises transport error
    gw = _connected_gateway()
    gw.send_status_request = AsyncMock(side_effect=RuntimeError("bus down"))
    cu = _make_zone(gw, "#0", central=True)
    with pytest.raises(HomeAssistantError):
        await cu.async_turn_on()

    # 2. send_status_request returns cancelled (NACKed) future
    gw2 = _connected_gateway()
    nacked: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    nacked.cancel()
    gw2.send_status_request = AsyncMock(return_value=nacked)
    cu2 = _make_zone(gw2, "#0", central=True)
    with pytest.raises(HomeAssistantError):
        await cu2.async_turn_on()

    # 3. send_status_request returns uncompleted future -> withdrawn on timeout
    gw3 = _connected_gateway()
    stuck: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    gw3.send_status_request = AsyncMock(return_value=stuck)
    cu3 = _make_zone(gw3, "#0", central=True)
    with pytest.raises(HomeAssistantError):
        await cu3.async_turn_on()
    assert stuck.cancelled()

    # 4. Unload mid-query aborts cleanly without raising or sending
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 1.0)
    gw4 = _connected_gateway()
    cu4 = _make_zone(gw4, "#0", central=True)

    async def _slow_query(_cmd: Any) -> None:
        asyncio.get_running_loop().call_later(0.02, cu4._on_central_remove)

    gw4.send_status_request = AsyncMock(side_effect=_slow_query)
    await cu4.async_turn_on()
    assert _sent(gw4) == []

    # 5. Zero timeout hits deadline <= 0 guard cleanly
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.0)
    gw5 = _connected_gateway()
    cu5 = _make_zone(gw5, "#0", central=True)
    with pytest.raises(HomeAssistantError):
        await cu5.async_turn_on()


async def test_f04_turn_on_4695_cooling_off_and_ignores_other_cu() -> None:
    """4695 #0#1 wakes in its own live season (never switching to HEAT), ignoring #0#21 and restored season."""
    gw = _gateway()
    gw.central_season = SEASON_HEATING  # another CU (#0) season must be ignored
    cu1 = _make_zone(gw, "#0#1", central=True)
    await cu1.async_restore_last_state(State(cu1.entity_id, "off", {"season": "heating"}))
    cu1.handle_event(OWNEvent.parse("*4*203*#0#1##"))  # live cooling OFF
    await cu1.async_turn_on()
    assert _sent(gw) == ["*4*3100*#0#1##"]

    # Protection on #0#1 counts as idle
    gw.send.reset_mock()
    cu1.handle_event(OWNEvent.parse("*4*102*#0#1##"))
    await cu1.async_turn_on()
    assert _sent(gw) == ["*4*3100*#0#1##"]

    # Single-season #0#1 with unknown live season uses configured season
    gw2 = _gateway()
    cu_single = _make_zone(gw2, "#0#1", central=True, heating=True, cooling=False)
    await cu_single.async_turn_on()
    assert _sent(gw2) == ["*4*3100*#0#1##"]


async def test_f04_turn_on_3550_zone_matrix() -> None:
    """3550-managed zone: uses confirmed central season + setpoint, else falls back to *4*311*#Z##."""
    gw = _gateway()
    gw.has_central_unit = True
    gw.central_season = SEASON_CONDITIONING

    # 1. Known central season + setpoint -> *#4*#1*#14*0210*2##
    z1 = _make_zone(gw, "1", standalone=False)
    z1.handle_event(OWNHeatingEvent("*#4*1*14*0210*3##"))
    z1.handle_event(OWNHeatingEvent("*4*203*#1##"))
    await z1.async_turn_on()
    assert _sent(gw) == ["*#4*#1*#14*0210*2##"]

    # 2. Missing setpoint -> *4*311*#2## (AUTO)
    gw.send.reset_mock()
    z2 = _make_zone(gw, "2", standalone=False)
    z2.handle_event(OWNHeatingEvent("*4*203*#2##"))
    await z2.async_turn_on()
    assert _sent(gw) == ["*4*311*#2##"]

    # 3. Unknown season (only restored) -> *4*311*#3## (AUTO)
    gw2 = _gateway()
    gw2.has_central_unit = True
    gw2.central_season = None
    z3 = _make_zone(gw2, "3", standalone=False)
    await z3.async_restore_last_state(State(z3.entity_id, "off", {"season": "heating"}))
    z3.handle_event(OWNHeatingEvent("*#4*3*14*0200*3##"))
    await z3.async_turn_on()
    assert _sent(gw2) == ["*4*311*#3##"]

    # 4. Already running -> no-op
    gw.send.reset_mock()
    z1.handle_event(OWNHeatingEvent("*4*210*#1##"))
    await z1.async_turn_on()
    assert _sent(gw) == []

    # 5. Heating=False, cooling=False -> no-op
    z_empty = _make_zone(gw, "4", standalone=False, heating=False, cooling=False)
    await z_empty.async_turn_on()
    assert _sent(gw) == []


async def test_f04_turn_on_4695_slave_matrix(hass: HomeAssistant) -> None:
    """4695 slave zone: uses its own #0#N live season (never AUTO, never another CU or restored)."""
    mac = "00:03:50:aa:bb:cc"
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": mac}, unique_id=mac)
    entry.add_to_hass(hass)
    gw = _gateway()
    gw.mac = mac
    gw.config_entry = entry
    gw.has_central_unit = False
    gw.central_season = SEASON_HEATING  # unrelated
    runtime = attach_runtime(hass, entry, mac, gw)

    cu1 = _make_zone(gw, "#0#1", central=True)
    cu21 = _make_zone(gw, "#0#21", central=True)
    cu1.handle_event(OWNEvent.parse("*4*1101*#0#1##"))  # Heating live
    cu21.handle_event(OWNEvent.parse("*4*2101*#0#21##"))  # Cooling live
    runtime.entities["climate"] = {"#0#1": cu1, "#0#21": cu21}

    # Slave 3 of #0#1 (Heating) -> direct *#4*3*#14*0210*1##
    s3 = _make_zone(gw, "#3#1", standalone=None)
    s3.handle_event(OWNHeatingEvent("*#4*3*14*0210*3##"))
    s3.handle_event(OWNHeatingEvent("*4*103*3##"))
    await s3.async_turn_on()
    assert _sent(gw) == ["*#4*3*#14*0210*1##"]

    # Slave 22 of #0#21 (Cooling, autodiscovered cooling=None) -> direct *#4*22*#14*0240*2##
    gw.send.reset_mock()
    s22 = _make_zone(gw, "#22#21", standalone=None, cooling=None)
    s22.handle_event(OWNHeatingEvent("*#4*22*14*0240*3##"))
    s22.handle_event(OWNHeatingEvent("*4*203*22##"))
    await s22.async_turn_on()
    assert _sent(gw) == ["*#4*22*#14*0240*2##"]

    # Slave with no setpoint -> ServiceValidationError
    s_no_sp = _make_zone(gw, "#4#1", standalone=None)
    with pytest.raises(ServiceValidationError):
        await s_no_sp.async_turn_on()

    # Slave whose #0#1 only has restored season (no live report) -> ServiceValidationError
    cu_cold = _make_zone(gw, "#0#5", central=True)
    await cu_cold.async_restore_last_state(State(cu_cold.entity_id, "off", {"season": "heating"}))
    runtime.entities["climate"]["#0#5"] = cu_cold
    s6 = _make_zone(gw, "#6#5", standalone=None)
    s6.handle_event(OWNHeatingEvent("*#4*6*14*0200*3##"))
    with pytest.raises(ServiceValidationError):
        await s6.async_turn_on()

    # Slave with explicit single-season conflict (cooling=False while #0#21 is cooling)
    s23 = _make_zone(gw, "#23#21", standalone=None, heating=True, cooling=False)
    s23.handle_event(OWNHeatingEvent("*#4*23*14*0230*3##"))
    with pytest.raises(ServiceValidationError):
        await s23.async_turn_on()

    # The slave's own season cannot substitute for an absent controller.
    gw_iso = _gateway()
    gw_iso.has_central_unit = False
    s_iso = _make_zone(gw_iso, "#3#1", standalone=None)
    s_iso.handle_event(OWNHeatingEvent("*#4*3*14*0215*3##"))
    s_iso.handle_event(OWNHeatingEvent("*4*103*3##"))
    with pytest.raises(ServiceValidationError, match="active season is unknown"):
        await s_iso.async_turn_on()
    assert _sent(gw_iso) == []


async def test_f04_turn_on_standalone_beside_3550_and_master_blocked() -> None:
    """Standalone beside 3550 uses own season or generic mode 3 (never forbidden AUTO); master write blocked."""
    gw = _gateway()
    gw.has_central_unit = True
    gw.central_season = SEASON_HEATING  # must NOT dictate standalone zone's season

    # 1. Standalone with unknown own season (only restored) + setpoint -> generic *#4*5*#14*0205*3##
    z5 = _make_zone(gw, "5", standalone=True)
    await z5.async_restore_last_state(State(z5.entity_id, "off", {"season": "heating"}))
    z5.handle_event(OWNHeatingEvent("*#4*5*14*0205*3##"))
    await z5.async_turn_on()
    assert _sent(gw) == ["*#4*5*#14*0205*3##"]

    # 2. Standalone with live own cooling season -> *#4*5*#14*0205*2##
    gw.send.reset_mock()
    z5.handle_event(OWNHeatingEvent("*4*203*5##"))
    await z5.async_turn_on()
    assert _sent(gw) == ["*#4*5*#14*0205*2##"]

    # 3. Standalone missing setpoint -> ServiceValidationError
    z6 = _make_zone(gw, "6", standalone=True)
    with pytest.raises(ServiceValidationError):
        await z6.async_turn_on()

    # 4. Standalone single-season conflict -> ServiceValidationError
    z7 = _make_zone(gw, "7", standalone=True, heating=True, cooling=False)
    z7.handle_event(OWNHeatingEvent("*#4*7*14*0210*3##"))
    z7.handle_event(OWNHeatingEvent("*4*203*7##"))
    with pytest.raises(ServiceValidationError):
        await z7.async_turn_on()

    # 5. Separate master zone beside #0#1 -> blocked by _validate_zone_write
    _make_zone(gw, "#0#1", central=True)
    z1_master = _make_zone(gw, "1", standalone=None)
    with pytest.raises(ServiceValidationError):
        await z1_master.async_turn_on()

    # 6. Interface write refused -> no-op
    z_iface = _make_zone(gw, "8", standalone=True, interface="01")
    z_iface._refuse_interface_write = MagicMock(return_value=True)  # type: ignore[method-assign]
    gw.send.reset_mock()
    await z_iface.async_turn_on()
    assert _sent(gw) == []


# ───────────────────────────────────────────────────────────────────────────
# F-05 & F-06: Non-blocking OFF, fast OFF -> HEAT/COOL race, cold start, known #0 startup poll
# ───────────────────────────────────────────────────────────────────────────


async def test_f05_off_is_non_blocking_and_fast_heat_waits_for_c0() -> None:
    """OFF returns immediately on ACK; immediate HEAT waits for C0 (*4*103*#0##) then sends *4*1*#0## + *4*3100*#0##."""
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [HEATING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    # 1. OFF returns as soon as ACK arrives, releasing _central_command_lock without bus wait.
    off_task = asyncio.create_task(central.async_set_hvac_mode(HVACMode.OFF))
    await _until(lambda: len(futures) == 1)
    assert _sent(gw) == ["*4*303*#0##"]
    futures[0].set_result(time.monotonic())
    await asyncio.wait_for(off_task, 0.5)
    assert not central._central_command_lock.locked()
    assert central._pending_central_off is not None

    # 2. Fast HEAT starts before *4*103*#0## arrives -> waits boundedly for C0, does NOT send *4*1*#0## early.
    heat_task = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await asyncio.sleep(0.03)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    assert _sent(gw) == ["*4*303*#0##"]

    # 3. C0 (*4*103*#0##) arrives -> HEAT sends *4*1*#0## and *4*3100*#0##!
    _replay(central, [HEATING_OFF, *FLAGS])
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == ["*4*303*#0##", HEAT]
    futures[1].set_result(time.monotonic())
    await _until(lambda: len(futures) == 3)
    assert _sent(gw) == ["*4*303*#0##", HEAT, RESTORE]
    futures[2].set_result(time.monotonic())
    await asyncio.wait_for(heat_task, 1.0)


async def test_f05_c0_arriving_before_off_ack_and_failed_off_clears_pending() -> None:
    """C0 arriving before OFF ACK clears pending immediately; NACKed/failed OFF also clears pending."""
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [HEATING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    off_task = asyncio.create_task(central.async_set_hvac_mode(HVACMode.OFF))
    await _until(lambda: len(futures) == 1)
    # C0 arrives BEFORE the gateway ACKs *4*303*#0##
    _replay(central, [HEATING_OFF, *FLAGS])
    futures[0].set_result(time.monotonic())
    await asyncio.wait_for(off_task, 0.5)
    assert central._pending_central_off is None
    assert central._central_reported_idle is True

    # Failed OFF (NACK) clears pending_central_off
    _replay(central, [HEATING_PROGRAM, *FLAGS])
    off_fail = asyncio.create_task(central.async_set_hvac_mode(HVACMode.OFF))
    await _until(lambda: len(futures) == 2)
    setattr(futures[1], "_gateway_nack", True)
    futures[1].cancel()
    with pytest.raises(HomeAssistantError):
        await off_fail
    assert central._pending_central_off is None


async def test_f05_unresolved_off_timeout_still_restores_when_late_c0_follows_heat(
    monkeypatch: Any,
) -> None:
    """When pending OFF times out while old state still says running, HEAT awaits C0 after ACK and recomputes leaves_idle."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.06)
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [HEATING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    off_task = asyncio.create_task(central.async_set_hvac_mode(HVACMode.OFF))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.wait_for(off_task, 0.5)

    # HEAT starts; pending OFF times out (unresolved_off=True), HEAT sends *4*1*#0##
    heat_task = asyncio.create_task(central.async_set_hvac_mode(HVACMode.HEAT))
    await asyncio.sleep(0.09)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    await _until(lambda: len(futures) == 2)
    assert _sent(gw) == ["*4*303*#0##", HEAT]
    futures[1].set_result(time.monotonic())
    await asyncio.sleep(0.01)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window

    # Late C0 (*4*103*#0##) arrives in reply to *4*1*#0## -> leaves_idle recomputed True -> sends *4*3100*#0##!
    _replay(central, [HEATING_OFF, *FLAGS])
    await _until(lambda: len(futures) == 3)
    assert _sent(gw) == ["*4*303*#0##", HEAT, RESTORE]
    futures[2].set_result(time.monotonic())
    await asyncio.wait_for(heat_task, 1.0)


async def test_f05_pending_off_unload_and_setpoint_and_expired_timestamp(
    monkeypatch: Any,
) -> None:
    """Unload aborts pending OFF wait; setpoint awaits pending OFF; already-expired OFF returns unresolved immediately."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.5)
    gw = _connected_gateway()
    central = _climate(gw, "#0", standalone=None, central=True)
    _replay(central, [HEATING_PROGRAM, *FLAGS])
    futures = await _pending_sends(gw)

    # Unload during pending OFF wait aborts AUTO cleanly
    off_task = asyncio.create_task(central.async_set_hvac_mode(HVACMode.OFF))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.wait_for(off_task, 0.5)

    auto_task = asyncio.create_task(central.async_set_hvac_mode(HVACMode.AUTO))
    await asyncio.sleep(0.02)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    central._on_central_remove()
    await asyncio.wait_for(auto_task, 0.5)
    assert _sent(gw) == ["*4*303*#0##"]

    # Re-arm, test setpoint waiting for OFF then unloading
    central._central_unloading = False
    central._pending_central_off = (99, time.monotonic())
    sp_task = asyncio.create_task(central.async_set_temperature(temperature=21.0))
    await asyncio.sleep(0.02)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    central._on_central_remove()
    await asyncio.wait_for(sp_task, 0.5)
    assert _sent(gw) == ["*4*303*#0##"]

    # Already-expired pending OFF hits remaining <= 0 immediately without sleeping
    central._central_unloading = False
    central._pending_central_off = (100, time.monotonic() - 10.0)
    assert await central._await_pending_central_off() is True
    assert central._pending_central_off is None

    # Unload during turn_on pending OFF wait aborts cleanly
    central._pending_central_off = (102, time.monotonic())
    turn_task = asyncio.create_task(central.async_turn_on())
    await asyncio.sleep(0.02)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    central._on_central_remove()
    await asyncio.wait_for(turn_task, 0.5)


async def test_f06_cold_start_off_to_heat_and_heat_to_cool_restore_on_c0() -> None:
    """Cold restart without prior #0 report: OFF->HEAT (*4*103*#0##) and HEAT->COOL (*4*202*#0##) both send *4*3100*#0##."""
    # Case C3a-1: Restored OFF -> HEAT -> 3550 answers *4*103*#0## -> HA sends *4*3100*#0##
    gw1 = _connected_gateway()
    cu1 = _climate(gw1, "#0", standalone=None, central=True)
    await cu1.async_restore_last_state(State(cu1.entity_id, "off", {"season": "heating"}))
    f1 = await _pending_sends(gw1)

    t1 = asyncio.create_task(cu1.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(f1) == 1)
    assert _sent(gw1) == [HEAT]
    f1[0].set_result(time.monotonic())
    await asyncio.sleep(0.02)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    _replay(cu1, [HEATING_OFF, *FLAGS])
    await _until(lambda: len(f1) == 2)
    assert _sent(gw1) == [HEAT, RESTORE]
    f1[1].set_result(time.monotonic())
    await asyncio.wait_for(t1, 1.0)

    # Case C3a-2: Restored HEAT -> COOL -> 3550 answers *4*202*#0## (Thermal Protection!) -> HA sends *4*3100*#0##
    gw2 = _connected_gateway()
    cu2 = _climate(gw2, "#0", standalone=None, central=True)
    await cu2.async_restore_last_state(State(cu2.entity_id, "heat", {"season": "heating"}))
    f2 = await _pending_sends(gw2)

    t2 = asyncio.create_task(cu2.async_set_hvac_mode(HVACMode.COOL))
    await _until(lambda: len(f2) == 1)
    assert _sent(gw2) == [COOL]
    f2[0].set_result(time.monotonic())
    await asyncio.sleep(0.02)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    _replay(cu2, [THERMAL_PROTECTION, *FLAGS])
    assert cu2.hvac_mode == HVACMode.COOL
    assert cu2.extra_state_attributes["central_operation"] == "thermal_protection"
    await _until(lambda: len(f2) == 2)
    assert _sent(gw2) == [COOL, RESTORE]
    f2[1].set_result(time.monotonic())
    await asyncio.wait_for(t2, 1.0)

    # Case 3: Cold start generic protection *4*302*#0## (no season) also unlocks *4*3100*#0##
    gw3 = _connected_gateway()
    cu3 = _climate(gw3, "#0", standalone=None, central=True)
    f3 = await _pending_sends(gw3)
    t3 = asyncio.create_task(cu3.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(f3) == 1)
    f3[0].set_result(time.monotonic())
    await asyncio.sleep(0.02)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    _replay(cu3, ["*4*302*#0##"])
    await _until(lambda: len(f3) == 2)
    assert _sent(gw3) == [HEAT, RESTORE]
    f3[1].set_result(time.monotonic())
    await asyncio.wait_for(t3, 1.0)


async def test_f06_cold_start_silence_does_not_overwrite_running_manual(
    monkeypatch: Any,
) -> None:
    """Cold HEAT when 3550 is already running manual and stays silent does NOT send *4*3100*#0##."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.05)
    gw = _connected_gateway()
    cu = _climate(gw, "#0", standalone=None, central=True)
    await cu.async_restore_last_state(State(cu.entity_id, "heat", {"season": "heating"}))
    futures = await _pending_sends(gw)

    call = asyncio.create_task(cu.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await asyncio.wait_for(call, 0.5)
    assert _sent(gw) == [HEAT]


async def test_f06_known_central_status_inserted_once_ahead_of_sweep(hass: HomeAssistant) -> None:
    """A known local #0 leads the inline or deferred WHO 4 requests, once per sweep."""
    assert "F459" in STARTUP_CENTRAL_STATUS_REQUEST
    assert "MH200N" not in STARTUP_CENTRAL_STATUS_REQUEST

    def _make_handler(model: str) -> MyHOMEGatewayHandler:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                "mac": f"00:03:50:11:22:{len(model):02x}",
                "address": "192.0.2.185",
                "port": 20000,
                "password": "x",
                "name": model,
                "firmware": "2.0.11",
            },
            unique_id=f"00:03:50:11:22:{len(model):02x}",
        )
        entry.add_to_hass(hass)
        gw = MyHOMEGatewayHandler(hass, entry)
        gw.send_paced = AsyncMock(side_effect=lambda frames, *, hold_sweep=True: list(frames))  # type: ignore[method-assign]
        return gw

    # 1. F459 without known #0 also sends *#4*#0##
    gw_blank = _make_handler("F459")
    await gw_blank.initial_discovery()
    sent_blank = gw_blank.send_paced.await_args.args[0]
    assert sent_blank.count(CENTRAL_STATUS_REQUEST) == 1

    # 2. YAML #0 is known before HA starts async_added_to_hass.
    gw_known = _make_handler("F459")
    entry = gw_known.config_entry
    runtime = attach_runtime(hass, entry, gw_known.mac, gw_known)
    runtime.platforms["climate"] = {"central_unit": {"zone": "#0", "central": True}}
    entities: list[MyHOMEClimate] = []
    await climate.async_setup_entry(hass, entry, entities.extend)  # frenck-ignore: FRENCK-TST-01 - isolated platform unit test
    (cu,) = entities
    gw_known.send_status_request = AsyncMock()  # type: ignore[method-assign]
    await gw_known.initial_discovery()
    sent_known = gw_known.send_paced.await_args.args[0]
    assert sent_known[0] == CENTRAL_STATUS_REQUEST
    assert sent_known.count(CENTRAL_STATUS_REQUEST) == 1
    assert gw_known.central_status_just_asked is True
    cu.entity_id = "climate.known"
    cu.async_write_ha_state = MagicMock()
    await cu.async_added_to_hass()
    gw_known.send_status_request.assert_not_awaited()
    assert CENTRAL_STATUS_REQUEST not in gw_known._discovery_frames()

    # A registry-only entry is registered at the same point in setup.
    gw_saved = _make_handler("MH200N")
    entry = gw_saved.config_entry
    runtime = attach_runtime(hass, entry, gw_saved.mac, gw_saved)
    runtime.platforms["climate"] = {}
    er.async_get(hass).async_get_or_create(
        domain="climate", platform=DOMAIN, unique_id=f"{gw_saved.mac}-4-#0", config_entry=entry
    )
    await climate.async_setup_entry(hass, entry, entities.extend)  # frenck-ignore: FRENCK-TST-01 - isolated platform unit test
    await gw_saved.initial_discovery()
    await gw_saved.wait_for_actuator_sweep()
    critical, central, deferred = gw_saved.send_paced.await_args_list
    assert CENTRAL_STATUS_REQUEST not in critical.args[0]
    assert central.args == ([CENTRAL_STATUS_REQUEST],)
    assert central.kwargs == {"hold_sweep": False}
    assert ALL_ACTUATORS_REQUEST not in critical.args[0]
    assert deferred.args == ([ALL_ACTUATORS_REQUEST],)
    assert deferred.kwargs == {"hold_sweep": False}

    # 3. F461 (already in STARTUP_CENTRAL_STATUS_REQUEST) deduplicates *#4*#0## at position 0
    gw_f461 = _make_handler("F461")
    gw_f461.register_known_central_status("0")
    gw_f461.register_known_central_status("#0")
    await gw_f461.initial_discovery()
    sent_f461 = gw_f461.send_paced.await_args.args[0]
    assert sent_f461[0] == CENTRAL_STATUS_REQUEST
    assert sent_f461.count(CENTRAL_STATUS_REQUEST) == 1

    # 4. Respects follower, delegated_away_whos, profile TX gate, and gateway refusal
    g_fol = _make_handler("F459")
    g_fol.register_known_central_status("#0")
    with patch.object(MyHOMEGatewayHandler, "is_follower", new_callable=PropertyMock, return_value=True):
        assert CENTRAL_STATUS_REQUEST not in g_fol._discovery_frames()

    g_del = _make_handler("F459")
    g_del.register_known_central_status("#0")
    with patch.object(MyHOMEGatewayHandler, "delegated_away_whos", new_callable=PropertyMock, return_value={4}):
        assert CENTRAL_STATUS_REQUEST not in g_del._discovery_frames()

    g_prof = _make_handler("F459")
    g_prof.register_known_central_status("#0")
    g_prof._profile_supports_who_tx = lambda _who: False  # type: ignore[method-assign]
    assert CENTRAL_STATUS_REQUEST not in g_prof._discovery_frames()

    g_ref = _make_handler("F459")
    g_ref.register_known_central_status("#0")
    g_ref._refused_by_gateway = lambda frame: frame == CENTRAL_STATUS_REQUEST  # type: ignore[method-assign]
    assert CENTRAL_STATUS_REQUEST not in g_ref._discovery_frames()

    # 5. Interface-routed #0#4#01 does NOT register local #0
    gw_iface = _make_handler("MH202")
    cu_iface = _make_zone(gw_iface, "#0", central=True, interface="01")
    cu_iface.hass = hass
    cu_iface._hass = hass
    cu_iface._poll_on_add = False
    await cu_iface.async_added_to_hass()
    gw_iface.register_known_central_status(cu_iface._request_where)
    gw_iface.register_known_central_status("#0#1")
    assert CENTRAL_STATUS_REQUEST not in gw_iface._discovery_frames()


# ───────────────────────────────────────────────────────────────────────────
# F-12 & D3: #0 stale target_temperature clearing, verified manual on OFF, restore rules
# ───────────────────────────────────────────────────────────────────────────


async def test_f12_3550_clears_target_on_schedule_protection_season_and_keeps_verified_manual_on_off() -> None:
    """3550 #0 clears target_temperature on program/AUTO/scenario/holiday/protection/season, keeps verified manual on OFF (D3)."""
    gw = _gateway()
    cu = _make_zone(gw, "#0", central=True)

    # 1. Verified manual -> same-season OFF preserves 22.0 (D3)
    _replay(cu, ["*4*110#0220*#0##"])
    assert cu.target_temperature == 22.0
    _replay(cu, ["*4*103*#0##"])
    assert cu.hvac_mode == HVACMode.OFF
    assert cu.target_temperature == 22.0

    # 2. Switch to Weekly Program (*4*1101*#0##) -> clears 22.0, leaves _central_schedule_what None (4695-only)
    _replay(cu, [HEATING_PROGRAM])
    assert cu.hvac_mode == HVACMode.HEAT
    assert cu.target_temperature is None
    assert cu._central_schedule_what is None

    # 3. Manual -> unnumbered schedule (*4*3100*#0## / *4*1100*#0##), AUTO (*4*311*#0##), scenario, vacation -> all clear
    for frame in ("*4*3100*#0##", "*4*1100*#0##", "*4*311*#0##", "*4*1201*#0##", "*4*33003*#0##"):
        _replay(cu, ["*4*110#0220*#0##"])
        assert cu.target_temperature == 22.0
        _replay(cu, [frame])
        assert cu.target_temperature is None, f"stale target after {frame}"
        assert cu._central_schedule_what is None

    # 4. Manual -> Protection (*4*102*#0##) clears 22.0 (D3 separates protection from OFF) and leaving protection does not reshow
    _replay(cu, ["*4*110#0220*#0##"])
    _replay(cu, [ANTIFREEZE])
    assert cu.target_temperature is None
    _replay(cu, [HEATING_OFF])
    assert cu.target_temperature is None
    _replay(cu, [HEAT])
    assert cu.target_temperature is None

    # 5. Manual -> season change (*4*0*#0## or *4*203*#0##) clears 22.0
    _replay(cu, ["*4*110#0220*#0##"])
    _replay(cu, [COOL])
    assert cu.target_temperature is None

    _replay(cu, ["*4*110#0220*#0##"])
    _replay(cu, ["*4*203*#0##"])
    assert cu.target_temperature is None

    # 6. Optimistic AUTO clears manual & holiday; optimistic OFF keeps verified manual, clears protection/unverified
    _replay(cu, ["*4*110#0225*#0##"])
    await cu.async_set_hvac_mode(HVACMode.OFF)
    assert cu.hvac_mode == HVACMode.OFF
    assert cu.target_temperature == 22.5  # verified manual kept across same-season OFF

    await cu.async_set_hvac_mode(HVACMode.AUTO)
    assert cu.hvac_mode == HVACMode.AUTO
    assert cu.target_temperature is None

    # Optimistic OFF without verified manual clears any stale setpoint
    cu._target_temperature = 19.0
    cu._local_target_temperature = 19.0
    cu._central_manual_verified = False
    await cu.async_set_hvac_mode(HVACMode.OFF)
    assert cu.target_temperature is None


async def test_f12_3550_restore_rules_and_legacy_off_exception() -> None:
    """Restore skips stale target on schedule/protection/late-restore/season-mismatch, keeps legacy OFF exception."""
    gw = _gateway()

    # 1. Saved AUTO / program / protection / holiday -> target NOT restored
    for state_val, attrs in (
        ("auto", {"temperature": 22.0}),
        ("heat", {"temperature": 22.0, "program": 1}),
        ("heat", {"temperature": 22.0, "scenario": 2}),
        ("heat", {"temperature": 22.0, "holiday_days": 3}),
        ("heat", {"temperature": 22.0, "daily_holiday": True}),
        ("heat", {"temperature": 22.0, "central_operation": "antifreeze"}),
    ):
        cu = _make_zone(gw, "#0", central=True)
        await cu.async_restore_last_state(State(cu.entity_id, state_val, attrs))
        assert cu.target_temperature is None, f"restored stale target for {state_val} {attrs}"

    # 2. Late restore after live program report -> target NOT restored
    cu_late = _make_zone(gw, "#0", central=True)
    _replay(cu_late, [HEATING_PROGRAM])
    await cu_late.async_restore_last_state(
        State(cu_late.entity_id, "heat", {"temperature": 22.0, "season": "heating"})
    )
    assert cu_late.target_temperature is None

    # 3. Season mismatch on restore -> target NOT restored
    cu_sea = _make_zone(gw, "#0", central=True)
    _replay(cu_sea, ["*4*203*#0##"])
    await cu_sea.async_restore_last_state(
        State(cu_sea.entity_id, "off", {"temperature": 22.0, "season": "heating"})
    )
    assert cu_sea.target_temperature is None

    # 4. Legacy OFF restore exception (test_climate_setpoint_in_force.py:398) kept until live non-manual OFF
    cu_off = _make_zone(gw, "#0", central=True)
    await cu_off.async_restore_last_state(State(cu_off.entity_id, "off", {"temperature": 21.5}))
    assert cu_off.target_temperature == 21.5
    assert cu_off._central_manual_verified is False
    # Live OFF without verified manual clears the unverified restored value
    _replay(cu_off, [HEATING_OFF])
    assert cu_off.target_temperature is None


# ───────────────────────────────────────────────────────────────────────────
# F-17(3): Live remote_control == "disabled" guard on 3550 #0
# ───────────────────────────────────────────────────────────────────────────


async def test_f17_3_3550_live_remote_control_disabled_blocks_writes_restored_does_not() -> None:
    """Live *4*20*#0## blocks mode/turn_on/setpoint under lock; *4*21*#0## re-enables; restored value does not block."""
    gw = _gateway()
    cu = _make_zone(gw, "#0", central=True)

    # 1. Restored remote_control="disabled" (not live) must NOT block writes (may have been re-enabled while HA was down)
    await cu.async_restore_last_state(
        State(cu.entity_id, "heat", {"remote_control": "disabled", "season": "heating"})
    )
    assert cu.extra_state_attributes["remote_control"] == "disabled"
    assert cu._remote_control_live is False
    await cu.async_set_temperature(temperature=21.0)
    assert _sent(gw) == ["*#4*#0*#14*0210*3##"]

    # 2. Live *4*20*#0## blocks mode, turn_on, and setpoint writes without touching the bus
    gw.send.reset_mock()
    _replay(cu, [HEATING_OFF, "*4*20*#0##"])
    assert cu._remote_control_live is True
    for coro in (
        cu.async_set_hvac_mode(HVACMode.HEAT),
        cu.async_set_hvac_mode(HVACMode.OFF),
        cu.async_set_hvac_mode(HVACMode.AUTO),
        cu.async_turn_on(),
        cu.async_set_temperature(temperature=20.0),
    ):
        with pytest.raises(ServiceValidationError) as exc_info:
            await coro
        assert exc_info.value.translation_key == "central_remote_control_disabled"
    assert _sent(gw) == []

    # 3. Live *4*21*#0## re-enables commands immediately
    _replay(cu, ["*4*21*#0##"])
    await cu.async_set_temperature(temperature=20.0)
    assert _sent(gw) == ["*#4*#0*#14*0200*3##"]


@pytest.mark.parametrize("where", ["#0", "#0#1"])
@pytest.mark.parametrize("leading", ["1", "21"])
@pytest.mark.parametrize("operating_mode", ["110#0210", "1101", "203"])
async def test_turn_on_waits_for_status_mode_after_leading_frame(
    where: str, leading: str, operating_mode: str
) -> None:
    """A status burst can report flags or a selector before the actual mode."""
    gateway = _connected_gateway()
    cu = _make_zone(gateway, where, central=True)
    _replay(cu, [f"*4*303*{where}##"])
    task = asyncio.create_task(cu.async_turn_on())
    await _until(lambda: gateway.send_status_request.await_count == 1)
    assert str(gateway.send_status_request.await_args.args[0]) == f"*#4*{where}##"
    assert cu._central_command_lock.locked()
    _replay(cu, [f"*4*{leading}*{where}##"])
    await asyncio.sleep(0.01)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    assert not task.done()
    assert _sent(gateway) == []
    _replay(cu, [f"*4*{operating_mode}*{where}##"])
    await asyncio.wait_for(task, 0.5)
    expected = [COOL, RESTORE] if where == "#0" else ["*4*3100*#0#1##"]
    assert _sent(gateway) == (expected if operating_mode == "203" else [])


async def test_turn_on_does_not_restore_opposite_4695_season() -> None:
    """A cold heating-only 4695 must not switch seasons based on saved cooling."""
    gateway = _gateway()
    cu = _make_zone(gateway, "#0#1", central=True, cooling=False)
    await cu.async_restore_last_state(State(cu.entity_id, "off", {"season": "conditioning"}))
    _replay(cu, ["*4*203*#0##", "*4*203*#0#21##"])
    await cu.async_turn_on()
    assert _sent(gateway) == ["*4*3100*#0#1##"]


@pytest.mark.parametrize("where", ["#4#1", "4-#4#1", "#4#1#4#01", "4-#4#1#4#01"])
async def test_compound_zone_four_preserves_interface_boundary(hass: HomeAssistant, where: str) -> None:
    """Only a nonempty address before #4# names an interface."""
    gateway = _gateway()
    gateway.interface_zone_request_refused = True
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac)
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    runtime = attach_runtime(hass, entry, gateway.mac, gateway)
    cu = _make_zone(gateway, "#0#1", central=True)
    _replay(cu, ["*4*203*#0#1##"])
    runtime.entities["climate"] = {"#0#1": cu}
    zone = _make_zone(gateway, where)
    zone._target_temperature = 22.0
    routed = where.endswith("#4#01")
    assert zone._interface_poll_refused is routed
    assert zone._request_where == ("4#4#01" if routed else "4")
    await zone.async_turn_on()
    assert _sent(gateway) == ([] if routed else ["*#4*4*#14*0220*2##"])


async def test_managed_zone_does_not_substitute_its_own_season() -> None:
    """A local probe can report the previous season while the 3550 switches."""
    gateway = _gateway()
    gateway.central_season = None
    zone = _make_zone(gateway, "2", standalone=False)
    _replay(zone, ["*#4*2*14*0210*3##", "*4*103*2##"])
    await zone.async_turn_on()
    assert _sent(gateway) == ["*4*311*#2##"]


@pytest.mark.parametrize(
    ("target", "old_mode", "new_mode", "restore"),
    [
        (HVACMode.COOL, HEATING_OFF, THERMAL_PROTECTION, True),
        (HVACMode.HEAT, "*4*203*#0##", ANTIFREEZE, True),
        (HVACMode.COOL, HEATING_PROGRAM, "*4*302*#0##", True),
        (HVACMode.COOL, HEATING_OFF, "*4*210#0210*#0##", False),
        (HVACMode.HEAT, COOLING_PROGRAM, HEATING_PROGRAM, False),
    ],
)
async def test_cold_settle_ignores_old_season_until_fresh_mode(
    target: HVACMode, old_mode: str, new_mode: str, restore: bool
) -> None:
    """The first C0 can belong to a previous command, even when it reports idle."""
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    task = asyncio.create_task(cu.async_set_hvac_mode(target))
    await _until(lambda: gateway.send.await_count == 1)
    _replay(cu, [old_mode])
    await asyncio.sleep(0.01)  # frenck-ignore: FRENCK-TST-04 - exercises real timer/grace window
    assert not task.done()
    assert len(_sent(gateway)) == 1
    _replay(cu, [new_mode])
    await asyncio.wait_for(task, 0.5)
    assert _sent(gateway) == [HEAT if target == HVACMode.HEAT else COOL] + ([RESTORE] if restore else [])


async def test_cold_old_season_off_then_selector_still_restores(monkeypatch: Any) -> None:
    """A selector does not cancel evidence of an old-season OFF during cold settle."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.03)
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    task = asyncio.create_task(cu.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: gateway.send.await_count == 1)
    cu._central_echo = None
    _replay(cu, ["*4*203*#0##", HEAT])
    await task
    assert _sent(gateway) == [HEAT, RESTORE]


@pytest.mark.parametrize("before_restore", [True, False])
async def test_off_restart_keeps_only_verified_manual(before_restore: bool) -> None:
    """A native snapshot verifies a same-season manual regardless of startup ordering."""
    gateway = _gateway()
    cu = _make_zone(gateway, "#0", central=True)
    _replay(cu, ["*4*110#0220*#0##", HEATING_OFF])
    snapshot = RestoredExtraData(cu.extra_restore_state_data.as_dict())
    assert "nominal_temperature" not in cu.extra_state_attributes
    restored = _make_zone(gateway, "#0", central=True)
    restored.async_get_last_extra_data = AsyncMock(return_value=snapshot)
    if before_restore:
        _replay(restored, [HEATING_OFF])
    await restored.async_restore_last_state(State(cu.entity_id, "off", cu.extra_state_attributes))
    _replay(restored, [HEATING_OFF, HEAT])
    assert restored.hvac_mode == HVACMode.OFF
    assert restored.target_temperature == 22.0
    assert restored._central_manual_verified
    _replay(restored, [ANTIFREEZE, HEAT])
    assert restored.extra_state_attributes["central_operation"] == "antifreeze"
    assert restored.target_temperature is None
    assert restored.extra_restore_state_data.nominal_temperature is None


@pytest.mark.parametrize("what", ["1100", "1200", "111", "115", "1101#10", "302", "102#0070", "103#0190"])
async def test_3550_nonmanual_parameters_do_not_restore_targets(what: str) -> None:
    """Schedules, protection and OFF parameters do not supply a manual target."""
    gateway = _gateway()
    cu = _make_zone(gateway, "#0", central=True)
    _replay(cu, [f"*4*{what}*#0##"])
    await cu.async_restore_last_state(State(cu.entity_id, "off", {"temperature": 22.0, "season": "heating"}))
    assert cu._target_temperature is None
    assert cu._local_target_temperature is None
    assert cu._restored_nominal is None
    assert cu._target_temperature_restored is False
    assert cu._central_schedule_what is None


async def test_remote_disabled_before_restore_expires_on_reconnect() -> None:
    """Live telemetry wins over storage and loses authority on event-session replacement."""
    gateway = _connected_gateway()
    gateway.event_connections = 1
    cu = _make_zone(gateway, "#0", central=True)
    _replay(cu, ["*4*20*#0##"])
    await cu.async_restore_last_state(State(cu.entity_id, "off", {"remote_control": "enabled"}))
    with pytest.raises(ServiceValidationError):
        await cu.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gateway) == []
    gateway.event_connections += 1
    await cu.async_set_hvac_mode(HVACMode.AUTO)
    assert _sent(gateway) == [RESTORE]
    assert cu.hvac_mode == HVACMode.AUTO
    _replay(cu, ["*4*20*#0##"])
    with pytest.raises(ServiceValidationError):
        await cu.async_set_temperature(temperature=22.0)
    other = _make_zone(gateway, "#0#1", central=True)
    _replay(other, ["*4*20*#0#1##"])
    await other.async_set_temperature(temperature=22.0)
    assert _sent(gateway)[-1] == "*#4*#0#1*#14*0220*3##"


@pytest.mark.parametrize("command", ["setpoint", "auto", "turn_on", "restore", "query"])
async def test_remote_disabled_during_wait_blocks_next_write(command: str) -> None:
    """Disable can arrive after taking the command lock but before the next write."""
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    if command == "restore":
        _replay(cu, [ANTIFREEZE])
        futures = await _pending_sends(gateway)
        task = asyncio.create_task(cu.async_set_hvac_mode(HVACMode.HEAT))
        await _until(lambda: len(futures) == 1)
        futures[0].set_result(time.monotonic())
    elif command == "query":
        task = asyncio.create_task(cu.async_turn_on())
        await _until(lambda: gateway.send_status_request.await_count == 1)
    else:
        _replay(cu, [HEATING_PROGRAM])
        await cu.async_set_hvac_mode(HVACMode.OFF)
        if command == "setpoint":
            task = asyncio.create_task(cu.async_set_temperature(temperature=22.0))
        elif command == "auto":
            task = asyncio.create_task(cu.async_set_hvac_mode(HVACMode.AUTO))
        else:
            task = asyncio.create_task(cu.async_turn_on())
        await _until(cu._central_command_lock.locked)
    _replay(cu, ["*4*20*#0##"])
    with pytest.raises(ServiceValidationError):
        await asyncio.wait_for(task, 0.5)
    assert _sent(gateway) == ([] if command == "query" else [HEAT if command == "restore" else "*4*303*#0##"])


async def test_old_running_report_does_not_confirm_pending_off() -> None:
    """An earlier poll can still report running while OFF is in flight."""
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    _replay(cu, [HEATING_PROGRAM])
    futures = await _pending_sends(gateway)
    off = asyncio.create_task(cu.async_set_hvac_mode(HVACMode.OFF))
    await _until(lambda: len(futures) == 1)
    _replay(cu, [HEATING_PROGRAM])
    futures[0].set_result(time.monotonic())
    await off
    heat = asyncio.create_task(cu.async_set_hvac_mode(HVACMode.HEAT))
    await _until(cu._central_command_lock.locked)
    assert len(futures) == 1
    _replay(cu, [HEATING_OFF])
    await _until(lambda: len(futures) == 2)
    futures[1].set_result(time.monotonic())
    await _until(lambda: len(futures) == 3)
    futures[2].set_result(time.monotonic())
    await heat
    assert _sent(gateway) == ["*4*303*#0##", HEAT, RESTORE]


@pytest.mark.parametrize("confirm_manual", [False, True])
async def test_only_central_mode_can_resolve_cold_wake(
    monkeypatch: Any, confirm_manual: bool
) -> None:
    """A lagging zone does not prove a cold 3550 needs a program, even after manual."""
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.03)
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    task = asyncio.create_task(cu.async_set_hvac_mode(HVACMode.HEAT))
    await _until(lambda: gateway.send.await_count == 1)
    if confirm_manual:
        _replay(cu, ["*4*110#0220*#0##"])
    gateway.central_season = SEASON_CONDITIONING
    gateway.central_season_learned_at = time.monotonic()
    await task
    assert _sent(gateway) == [HEAT]


@pytest.mark.parametrize("new_manual", [False, True])
async def test_acknowledged_program_wake_retires_off_manual(new_manual: bool) -> None:
    """A confirmed 3100 resume invalidates the old OFF target unless superseded."""
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    _replay(cu, ["*4*110#0220*#0##", HEATING_OFF])
    futures = await _pending_sends(gateway)
    task = asyncio.create_task(cu.async_turn_on())
    await _until(lambda: len(futures) == 1)
    futures[0].set_result(time.monotonic())
    await _until(lambda: len(futures) == 2)
    if new_manual:
        _replay(cu, ["*4*110#0200*#0##"])
    futures[1].set_result(time.monotonic())
    await task
    assert _sent(gateway) == [HEAT, RESTORE]
    assert cu.target_temperature == (20.0 if new_manual else None)


async def test_query_unload_cancels_pending_delivery() -> None:
    """Unload should not wait for a queued status request to time out."""
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    receipt: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    gateway.send_status_request.return_value = receipt
    task = asyncio.create_task(cu.async_turn_on())
    await _until(lambda: gateway.send_status_request.await_count == 1)
    cu._on_central_remove()
    await asyncio.wait_for(task, 0.5)
    assert receipt.cancelled()
    assert _sent(gateway) == []


async def test_selector_without_mode_supplies_season_but_does_not_prove_running(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.02)
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    gateway.send_status_request.side_effect = lambda _: _replay(cu, [COOL])
    await cu.async_turn_on()
    assert _sent(gateway) == [COOL]


async def test_commands_queued_behind_central_lock_abort_on_unload() -> None:
    gateway = _connected_gateway()
    cu = _make_zone(gateway, "#0", central=True)
    async with cu._central_command_lock:
        tasks = [
            asyncio.create_task(cu.async_turn_on()),
            asyncio.create_task(cu.async_set_temperature(temperature=20.0)),
            asyncio.create_task(cu.async_set_hvac_mode(HVACMode.OFF)),
        ]
        await asyncio.sleep(0)
        cu._on_central_remove()
    await asyncio.gather(*tasks)
    gateway.send_status_request.assert_not_awaited()
    assert _sent(gateway) == []
