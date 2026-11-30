"""Regression tests for confirmed in-flight cover moves stopped before ECHO_WINDOW settles.

Reproduces live F461 Cover 06 behavior (2026-12-01 00:28:12..00:28:18):
- Basic silent shutter actuator 06 emits only F461 translation frames
  (``*2*1000#0*06##``, ``*2*1000#1*06##``) on move start, never unsolicited ``*2*1*06##``.
- After ``ECHO_WINDOW``, ``_verify_unconfirmed_p2p_move`` queues ``*#2*06##``.
- When ``async_stop_cover()`` queues ``*2*0*06##`` right before the ``*#2*06##``
  reply ``*2*1*06##`` (or ``*2*2*06##``) arrives, the gateway has proven the motor
  actually moved. ``_consume_echo()`` must confirm and anchor the run from
  ``_provisional_write_ts + MOTOR_START_DELAY`` while keeping the stop echo window
  open so the pending stop freezes the real elapsed travel instead of rolling back.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from OWNd.message import OWNEvent

from custom_components.myhome.actuator_lock import ActuatorLockManager
from custom_components.myhome.cover import MyHOMECover
from custom_components.myhome.cover_motion import MOTOR_START_DELAY


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


async def _yield_loop(steps: int = 5) -> None:
    for _ in range(steps):
        await asyncio.sleep(0)


def _make_f461_gateway(clock: _Clock) -> MagicMock:
    gw = MagicMock()
    gw.mac = gw.unique_id = "00:03:50:9f:3f:97"
    gw.log_id = "[F461]"
    gw.model = "F461"
    gw.emits_cover_pre_move_stop = True
    gw.is_follower = False
    gw.sweep_active = False
    gw._command_pool = None
    gw._actuator_locks = ActuatorLockManager(gw)
    gw.actuator_lock_owner = None
    gw.sent: list[tuple[str, asyncio.Future[float]]] = []

    async def _send(cmd: object, **kwargs: Any) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        gw.sent.append((str(cmd), fut))
        return fut

    gw.send = AsyncMock(side_effect=_send)
    gw.send_status_request = AsyncMock(return_value=None)
    return gw


def _make_cover(
    hass: HomeAssistant,
    gw: MagicMock,
    *,
    where: str = "06",
    travel_time: float = 15.1,
    pos: int = 41,
) -> MyHOMECover:
    cov = MyHOMECover(
        hass=hass,
        name=f"Cover {where}",
        entity_name=None,
        device_id=f"2-{where}",
        who="2",
        where=where,
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter / Cover",
        gateway=gw,
        travel_time=int(round(travel_time)),
    )
    cov._travel_time_up = travel_time
    cov._travel_time_down = travel_time
    cov.entity_id = f"cover.cover_{where}"
    cov.async_write_ha_state = MagicMock()
    cov.async_schedule_update_ha_state = MagicMock()
    cov._attr_current_cover_position = pos
    cov._start_position = pos
    cov._attr_is_closed = pos == 0
    return cov


@pytest.mark.asyncio
async def test_confirmed_probe_reply_during_pending_stop_freezes_real_travel_open_and_close(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F461 Cover 06 race: *2*1*06## / *2*2*06## arriving during pending stop freezes real travel."""
    clock = _Clock(1000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway(clock)
    cov = _make_cover(hass, gw, where="06", travel_time=15.1, pos=41)
    assert cov._has_lock_tracking() is True

    # ── 1. OPEN -> F461 translations -> stop queued -> *2*1*06## arrives -> *2*0*06## writes ──
    await cov.async_open_cover()
    raw_open, fut_open = gw.sent[-1]
    assert raw_open == "*2*1*06##"

    clock.now = 1000.146
    fut_open.set_result(clock.now)
    await _yield_loop()
    assert cov._provisional_write_ts == pytest.approx(1000.146)
    assert cov._move_confirmed is False
    assert cov._move_start_time is None

    # F461 emits translation frames only
    cov.handle_event(OWNEvent.parse("*2*1000#0*06##"))
    cov.handle_event(OWNEvent.parse("*2*1000#1*06##"))
    assert cov._move_confirmed is False

    # User clicks Stop at +1.436 s while *#2*06## is in flight ahead of *2*0*06##
    clock.now = 1001.582
    await cov.async_stop_cover()
    raw_stop, fut_stop = gw.sent[-1]
    assert raw_stop == "*2*0*06##"
    assert cov._pending_cmd == "stop"
    assert cov._move_confirmed is False
    assert cov._motor_started.is_set() is False

    # 29 ms later: *#2*06## reply *2*1*06## proves actuator 06 IS opening!
    clock.now = 1001.611
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov._move_confirmed is True
    assert cov._pending_cmd == "stop"  # stop echo window stayed open!
    assert cov._motor_started.is_set() is False  # stop has not written yet!
    assert cov._move_start_time == pytest.approx(1000.146 + MOTOR_START_DELAY)
    assert cov._pending_stop_context is not None
    assert cov._pending_stop_context["run_started_at"] == pytest.approx(1000.146 + MOTOR_START_DELAY)

    # 102 ms later: *2*0*06## finishes writing and F461 emits *2*1000#0*06##
    clock.now = 1001.713
    fut_stop.set_result(clock.now)
    await _yield_loop()
    cov.handle_event(OWNEvent.parse("*2*1000#0*06##"))

    assert cov.is_opening is False
    assert cov.current_cover_position == 48  # 41% + round((1.567 + MOTOR_STOP_DELAY - MOTOR_START_DELAY) / 15.1 * 100)
    assert cov.extra_state_attributes["last_run_seconds"] == pytest.approx(1.0, abs=0.2)
    assert cov.extra_state_attributes["last_run_ended_at"] is not None

    # ── 2. CLOSE -> F461 translations -> stop queued -> *2*2*06## arrives -> *2*0*06## writes ──
    clock.now = 1003.0
    await cov.async_close_cover()
    raw_close, fut_close = gw.sent[-1]
    assert raw_close == "*2*2*06##"
    clock.now = 1003.102
    fut_close.set_result(clock.now)
    await _yield_loop()
    cov.handle_event(OWNEvent.parse("*2*1000#0*06##"))
    cov.handle_event(OWNEvent.parse("*2*1000#2*06##"))

    clock.now = 1004.557
    await cov.async_stop_cover()
    raw_stop2, fut_stop2 = gw.sent[-1]
    assert raw_stop2 == "*2*0*06##"

    # *#2*06## reply *2*2*06## confirms closing while stop is queued
    clock.now = 1004.584
    cov.handle_event(OWNEvent.parse("*2*2*06##"))
    assert cov._move_confirmed is True
    assert cov._pending_cmd == "stop"

    # *2*0*06## writes + real non-translation *2*0*06## stop echo re-anchors cleanly
    clock.now = 1004.678
    fut_stop2.set_result(clock.now)
    await _yield_loop()
    cov.handle_event(OWNEvent.parse("*2*0*06##"))

    assert cov.is_closing is False
    assert cov.current_cover_position == 41  # exact round-trip back from 48% to 41%


@pytest.mark.asyncio
async def test_confirmed_move_during_pending_stop_clears_stale_lock_and_handles_missing_provisional_ts(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale WHO=14 lock is cleared and missing _provisional_write_ts falls back to now."""
    clock = _Clock(2000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway(clock)
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=50)
    gw._actuator_locks.register(cov)

    # Simulate an unconfirmed opening run whose stale lock was recorded and stop is queued
    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(2000.0)
    await _yield_loop()
    gw._actuator_locks._locks[("06", None)] = True
    cov._actuator_locked = True
    cov._provisional_write_ts = None

    clock.now = 2001.0
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]

    # Bus proves cover IS opening despite stale lock
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov.actuator_locked is False
    assert cov._move_confirmed is True
    assert cov._move_start_time == pytest.approx(2001.0)
    assert cov._pending_cmd == "stop"

    clock.now = 2002.0
    fut_stop.set_result(clock.now)
    await _yield_loop()
    assert cov.is_opening is False
    assert cov.current_cover_position == 60  # (1.0 + MOTOR_STOP_DELAY) on 10s cover -> +10%


@pytest.mark.asyncio
async def test_inflight_open_and_close_confirmations_outside_echo_window_anchor_run(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Late *2*1*06## / *2*2*06## arriving after echo window expires still anchors _move_start_time."""
    clock = _Clock(3000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway(clock)
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=50)

    # 1. Open confirmation outside echo window with _provisional_write_ts present
    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(3000.0)
    await _yield_loop()
    cov._end_echo_window()
    assert cov._move_confirmed is False
    assert cov._move_start_time is None

    clock.now = 3001.6
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov._move_confirmed is True
    assert cov._move_start_time == pytest.approx(3000.0 + MOTOR_START_DELAY)

    # Stop at 3002.0 -> (2.0 - MOTOR_START_DELAY) / 10.0 = +14% -> 64%
    clock.now = 3002.0
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov.is_opening is False
    assert cov.current_cover_position == 64

    # 2. Close confirmation outside echo window with _provisional_write_ts=None fallback
    clock.now = 3010.0
    await cov.async_close_cover()
    _, fut_close = gw.sent[-1]
    fut_close.set_result(3010.0)
    await _yield_loop()
    cov._end_echo_window()
    cov._provisional_write_ts = None

    clock.now = 3011.0
    cov.handle_event(OWNEvent.parse("*2*2*06##"))
    assert cov._move_confirmed is True
    assert cov._move_start_time == pytest.approx(3011.0)

    clock.now = 3012.0
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov.is_closing is False
    assert cov.current_cover_position == 54


@pytest.mark.asyncio
async def test_unconfirmed_stop_without_bus_confirmation_still_has_zero_drift(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Safety guard preserved: stopping an unconfirmed locked cover with NO *2*1/2*W## keeps 0% drift."""
    clock = _Clock(4000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway(clock)
    cov = _make_cover(hass, gw, where="06", travel_time=15.1, pos=41)

    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(4000.1)
    await _yield_loop()
    cov.handle_event(OWNEvent.parse("*2*1000#0*06##"))
    cov.handle_event(OWNEvent.parse("*2*1000#1*06##"))

    clock.now = 4001.2
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]
    clock.now = 4001.3
    fut_stop.set_result(clock.now)
    await _yield_loop()
    cov.handle_event(OWNEvent.parse("*2*1000#0*06##"))

    assert cov.is_opening is False
    assert cov.current_cover_position == 41  # still 0% drift when never confirmed!
    assert cov.extra_state_attributes["last_run_seconds"] is None
