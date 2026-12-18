"""Regression tests for confirmed in-flight cover moves stopped before ECHO_WINDOW settles.

Reproduces live F461 Cover 06 behavior (2026-12-01 00:28:12..00:28:18) and audits
all review edge cases (M1–M4, #1032 poll suppression, #1044 timed Dim 10 echoes,
scope covers, and slat-tilt lead/re-anchoring):
- Basic silent shutter actuator 06 emits only F461 translation frames
  (``*2*1000#0*06##``, ``*2*1000#1*06##``) on move start, never unsolicited ``*2*1*06##``.
- After ``ECHO_WINDOW``, ``_verify_unconfirmed_p2p_move`` queues ``*#2*06##``.
- When ``async_stop_cover()`` queues ``*2*0*06##`` right before the ``*#2*06##``
  reply ``*2*1*06##`` (or ``*2*2*06##``) arrives, the gateway has proven the motor
  actually moved. ``_handle_echo()`` must confirm and anchor the run from
  ``min(_provisional_write_ts + MOTOR_START_DELAY, now)`` while keeping the stop echo
  window open so the pending stop freezes the real elapsed travel instead of rolling back.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from OWNd.message import OWNAutomationCommand, OWNEvent

from custom_components.myhome.actuator_lock import ActuatorLockManager
from custom_components.myhome.cover import CoverScope, MyHOMECover
from custom_components.myhome.cover_motion import MOTOR_START_DELAY


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


async def _yield_loop(steps: int = 5) -> None:
    for _ in range(steps):
        await asyncio.sleep(0)


def _make_f461_gateway(
    *,
    with_lock_tracking: bool = True,
    in_flight_polls: list[Any] | None = None,
) -> MagicMock:
    gw = MagicMock()
    gw.mac = gw.unique_id = "00:03:50:9f:3f:97"
    gw.log_id = "[F461]" if with_lock_tracking else "[F454]"
    gw.model = "F461" if with_lock_tracking else "F454"
    gw.emits_cover_pre_move_stop = True
    gw.is_follower = False
    gw.sweep_active = False
    gw._command_pool = (
        SimpleNamespace(
            _in_flight_messages=list(in_flight_polls),
            _recent_who2_polls=(),
        )
        if in_flight_polls is not None
        else None
    )
    gw._actuator_locks = ActuatorLockManager(gw) if with_lock_tracking else None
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
    slat_tilt: bool = False,
    slat_time: float = 1.5,
    scope: CoverScope | None = None,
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
        slat_tilt=slat_tilt,
        slat_time=slat_time,
    )
    if scope is not None:
        cov.scope = scope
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

    gw = _make_f461_gateway()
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
async def test_command_pool_probe_during_stop_unlocked_vs_locked_1032_parity(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With populated _command_pool (*#2*06## in flight): unlocked confirms & freezes; locked stays suppressed (#1032)."""
    clock = _Clock(1500.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)
    poll_cmd = OWNAutomationCommand.status("06")

    # 1. Unlocked cover: in-flight *#2*06## probe reply confirms & freezes real travel
    gw_unlocked = _make_f461_gateway(in_flight_polls=[poll_cmd])
    cov_u = _make_cover(hass, gw_unlocked, where="06", travel_time=15.1, pos=41)
    gw_unlocked._actuator_locks.register(cov_u)
    assert cov_u._is_from_cover_poll(OWNEvent.parse("*2*1*06##")) is True

    await cov_u.async_open_cover()
    _, fut_open = gw_unlocked.sent[-1]
    clock.now = 1500.1
    fut_open.set_result(clock.now)
    await _yield_loop()

    clock.now = 1501.6
    await cov_u.async_stop_cover()
    _, fut_stop = gw_unlocked.sent[-1]
    clock.now = 1501.65
    cov_u.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov_u._move_confirmed is True
    assert cov_u._pending_cmd == "stop"
    assert cov_u._move_start_time == pytest.approx(1500.1 + MOTOR_START_DELAY)

    clock.now = 1501.75
    fut_stop.set_result(clock.now)
    await _yield_loop()
    assert cov_u.is_opening is False
    assert cov_u.current_cover_position == 48

    # 2. Locked cover (#1032): in-flight *#2*06## poll reply is suppressed -> lock preserved & 0% drift
    gw_locked = _make_f461_gateway(in_flight_polls=[poll_cmd])
    cov_l = _make_cover(hass, gw_locked, where="06", travel_time=15.1, pos=41)
    gw_locked._actuator_locks.register(cov_l)
    gw_locked._actuator_locks.set_point_lock("06", None, True, observed=True)
    assert cov_l.actuator_locked is True

    clock.now = 1600.0
    await cov_l.async_open_cover()
    _, fut_open_l = gw_locked.sent[-1]
    clock.now = 1600.1
    fut_open_l.set_result(clock.now)
    await _yield_loop()

    clock.now = 1601.6
    await cov_l.async_stop_cover()
    _, fut_stop_l = gw_locked.sent[-1]
    clock.now = 1601.65
    cov_l.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov_l.actuator_locked is True
    assert cov_l._move_confirmed is False
    assert cov_l._move_start_time is None

    clock.now = 1601.75
    fut_stop_l.set_result(clock.now)
    await _yield_loop()
    assert cov_l.actuator_locked is True
    assert cov_l.is_opening is False
    assert cov_l.current_cover_position == 41  # 0% drift preserved!


@pytest.mark.asyncio
async def test_m1_fast_motor_start_echo_clamped_to_now_not_future(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1: confirmation arriving in < MOTOR_START_DELAY clamps anchor to now (never future)."""
    clock = _Clock(1800.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway()
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=50)

    # 1. Inside pending stop: echo arrives at +0.20 s (< 0.55 s), stop writes at +0.40 s
    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(1800.0)
    await _yield_loop()

    clock.now = 1800.15
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]

    clock.now = 1800.20
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov._move_confirmed is True
    assert cov._move_start_time == pytest.approx(1800.20)  # clamped to now, NOT 1800.55!
    assert cov._pending_stop_context is not None
    assert cov._pending_stop_context["run_started_at"] == pytest.approx(1800.20)

    clock.now = 1800.40
    fut_stop.set_result(clock.now)
    await _yield_loop()
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov.is_opening is False
    assert cov.extra_state_attributes["last_run_seconds"] == pytest.approx(0.20, abs=0.02)
    assert cov.current_cover_position == 52  # +2% for 0.20 s on 10 s cover (not 0%!)

    # 2. Outside echo window (open & close): < MOTOR_START_DELAY also clamps to now
    clock.now = 1810.0
    await cov.async_open_cover()
    _, fut_open2 = gw.sent[-1]
    fut_open2.set_result(1810.0)
    await _yield_loop()
    cov._end_echo_window()
    clock.now = 1810.20
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov._move_start_time == pytest.approx(1810.20)
    clock.now = 1810.50
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov.current_cover_position == 55

    clock.now = 1820.0
    await cov.async_close_cover()
    _, fut_close = gw.sent[-1]
    fut_close.set_result(1820.0)
    await _yield_loop()
    cov._end_echo_window()
    clock.now = 1820.20
    cov.handle_event(OWNEvent.parse("*2*2*06##"))
    assert cov._move_start_time == pytest.approx(1820.20)
    clock.now = 1820.50
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov.current_cover_position == 52


@pytest.mark.asyncio
async def test_m2_duplicate_same_direction_frames_and_scope_during_pending_stop(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2: second same-direction moving frame (plain + timed Dim 10, already-confirmed, or scope) keeps stop window alive."""
    clock = _Clock(1900.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway()
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=40)

    # 2a. Plain *2*1*06## followed by timed Dim 10 moving frame before *2*0*06## writes (#1044 interaction)
    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(1900.0)
    await _yield_loop()

    clock.now = 1901.5
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]

    clock.now = 1901.55
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov._move_confirmed is True
    assert cov._pending_cmd == "stop"
    first_anchor = cov._move_start_time
    assert first_anchor == pytest.approx(1900.0 + MOTOR_START_DELAY)

    # Second same-direction moving frame (timed Dim 10 moving UP) arrives before *2*0*06## writes!
    clock.now = 1901.58
    cov.handle_event(OWNEvent.parse("*#2*06*10*11*40*000*0##"))
    assert cov._pending_cmd == "stop"  # NOT wiped!
    assert cov._move_start_time == pytest.approx(first_anchor)  # NOT overwritten!

    clock.now = 1901.65
    fut_stop.set_result(clock.now)
    await _yield_loop()
    assert cov.is_opening is False
    assert cov.current_cover_position == 51  # 40% + round((1.65 + MOTOR_STOP_DELAY - 0.55) / 10.0 * 100)

    # 2b. Already-confirmed run receiving a same-direction moving frame while Stop is queued
    clock.now = 1910.0
    await cov.async_open_cover()
    _, fut_open2 = gw.sent[-1]
    fut_open2.set_result(1910.0)
    await _yield_loop()
    clock.now = 1910.40
    cov.handle_event(OWNEvent.parse("*2*1*06##"))  # normal motor-start echo
    assert cov._move_confirmed is True
    assert cov._move_start_time == pytest.approx(1910.40)

    clock.now = 1911.40
    await cov.async_stop_cover()
    _, fut_stop2 = gw.sent[-1]
    clock.now = 1911.45
    cov.handle_event(OWNEvent.parse("*2*1*06##"))  # duplicate moving frame while Stop is queued
    assert cov._pending_cmd == "stop"
    assert cov._move_start_time == pytest.approx(1910.40)  # original anchor preserved

    clock.now = 1911.50
    fut_stop2.set_result(clock.now)
    await _yield_loop()
    assert cov.is_opening is False
    assert cov.current_cover_position == 62  # 51% + round((1.10 + MOTOR_STOP_DELAY) / 10.0 * 100)

    # 2c. After *2*0*06## HAS written (_motor_started set), a new same-direction frame starts a genuine external move
    clock.now = 1911.70
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov.is_opening is True
    assert cov._pending_cmd is None
    clock.now = 1912.0
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov.is_opening is False

    # 2d. Scope cover (Area 2) mirror: duplicate same-direction *2*1*2## while *2*0*2## is queued
    scope_cov = _make_cover(
        hass,
        gw,
        where="2",
        travel_time=10.0,
        pos=30,
        scope=CoverScope(kind="area", where="2", interface=None, members=("21",)),
    )
    clock.now = 1920.0
    await scope_cov.async_open_cover()
    _, fut_s_open = gw.sent[-1]
    fut_s_open.set_result(1920.0)
    await _yield_loop()

    clock.now = 1921.0
    await scope_cov.async_stop_cover()
    _, fut_s_stop = gw.sent[-1]
    clock.now = 1921.05
    scope_cov.handle_event(OWNEvent.parse("*2*1*2##"))
    assert scope_cov._pending_cmd == "stop"

    clock.now = 1921.10
    fut_s_stop.set_result(clock.now)
    await _yield_loop()
    assert scope_cov.is_opening is False


@pytest.mark.asyncio
async def test_m3_preexisting_stale_lock_and_actuation_unconfirmed_before_move(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M3: stale lock or _actuation_unconfirmed set BEFORE async_open/close restores direction & stop context."""
    clock = _Clock(2000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    # 3a. Pre-existing stale WHO=14 lock BEFORE async_open_cover() on slat-tilt cover + missing _provisional_write_ts
    gw = _make_f461_gateway()
    cov = _make_cover(
        hass,
        gw,
        where="06",
        travel_time=10.0,
        pos=50,
        slat_tilt=True,
        slat_time=1.0,
    )
    gw._actuator_locks.register(cov)
    gw._actuator_locks.set_point_lock("06", None, True, observed=True)
    assert cov.actuator_locked is True

    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    assert cov.is_opening is False  # suppressed because _is_scope_excluded() was True!
    assert cov._probing_p2p_direction == "open"
    fut_open.set_result(2000.0)
    await _yield_loop()
    cov._provisional_write_ts = None  # also cover missing provisional_ts fallback

    clock.now = 2001.0
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]
    assert cov._pending_stop_context is not None
    assert cov._pending_stop_context["probing_direction"] == "open"
    assert cov._pending_stop_context["is_opening"] is False

    # Unsolicited (non-poll) *2*1*06## self-heals stale lock & restores direction + slat tilt context
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov.actuator_locked is False
    assert cov._move_confirmed is True
    assert cov.is_opening is True
    assert cov._move_start_time == pytest.approx(2001.0)
    assert cov._pending_cmd == "stop"
    assert cov._pending_stop_context["is_opening"] is True
    assert cov._pending_stop_context["is_closing"] is False
    assert cov._pending_stop_context["run_started_at"] == pytest.approx(2001.0)
    assert cov._pending_stop_context["lead"] == pytest.approx(cov._run_lead)
    assert cov._pending_stop_context["run_start_tilt"] == 0

    clock.now = 2003.0
    fut_stop.set_result(clock.now)
    await _yield_loop()
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov.is_opening is False
    assert cov.current_cover_position is not None and cov.current_cover_position > 50

    # 3b. Pre-existing _actuation_unconfirmed = True BEFORE async_close_cover() with in-flight *#2*06## poll
    poll_cmd = OWNAutomationCommand.status("06")
    gw2 = _make_f461_gateway(in_flight_polls=[poll_cmd])
    cov2 = _make_cover(hass, gw2, where="06", travel_time=10.0, pos=60)
    cov2._actuation_unconfirmed = True

    clock.now = 2100.0
    await cov2.async_close_cover()
    _, fut_close = gw2.sent[-1]
    assert cov2.is_closing is False
    assert cov2._probing_p2p_direction == "close"
    fut_close.set_result(2100.0)
    await _yield_loop()

    clock.now = 2101.5
    await cov2.async_stop_cover()
    _, fut_stop2 = gw2.sent[-1]
    assert cov2._pending_stop_context is not None
    assert cov2._pending_stop_context["probing_direction"] == "close"

    # *#2*06## probe reply *2*2*06## arrives during pending stop -> clears _actuation_unconfirmed & confirms close
    clock.now = 2101.55
    cov2.handle_event(OWNEvent.parse("*2*2*06##"))
    assert cov2._actuation_unconfirmed is False
    assert cov2._move_confirmed is True
    assert cov2.is_closing is True
    assert cov2._pending_cmd == "stop"
    assert cov2._move_start_time == pytest.approx(2100.0 + MOTOR_START_DELAY)
    assert cov2._pending_stop_context["is_closing"] is True
    assert cov2._pending_stop_context["run_started_at"] == pytest.approx(2100.0 + MOTOR_START_DELAY)

    # *2*0*06## writes & stop echo re-anchors cleanly
    clock.now = 2101.65
    fut_stop2.set_result(clock.now)
    await _yield_loop()
    cov2.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov2.is_closing is False
    assert cov2.current_cover_position == 49  # 60% - round((1.65 - 0.55) / 10.0 * 100) = 49%


@pytest.mark.asyncio
async def test_m4_non_lock_tracking_gateway_reanchors_provisional_write_ts_during_stop(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M4: non-lock-tracking gateway re-anchors _move_start_time & ctx['run_started_at'] off provisional write_ts."""
    clock = _Clock(2500.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway(with_lock_tracking=False)
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=50)
    assert cov._has_lock_tracking() is False

    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(2500.0)
    await _yield_loop()
    # _track_write provisionally anchored at write_ts=2500.0 with _move_confirmed=False
    assert cov._provisional_write_ts == pytest.approx(2500.0)
    assert cov._move_start_time == pytest.approx(2500.0)
    assert cov._move_confirmed is False

    # Stop queued at +0.50 s before motor-start echo arrives
    clock.now = 2500.50
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]
    assert cov._pending_stop_context is not None
    assert cov._pending_stop_context["run_started_at"] == pytest.approx(2500.0)

    # Delayed motor-start echo arrives at +0.55 s -> MUST re-anchor from 2500.0 to 2500.55!
    clock.now = 2500.55
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    assert cov._move_confirmed is True
    assert cov._move_start_time == pytest.approx(2500.55)
    assert cov._pending_stop_context["run_started_at"] == pytest.approx(2500.55)

    # Stop completes & echoes at +0.60 s -> real elapsed is 0.05 s (~0-1%), NOT 0.60 s (+6%)!
    clock.now = 2500.60
    fut_stop.set_result(clock.now)
    await _yield_loop()
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    assert cov.is_opening is False
    assert cov.extra_state_attributes["last_run_seconds"] == pytest.approx(0.05, abs=0.01)
    assert cov.current_cover_position in (50, 51)


@pytest.mark.asyncio
async def test_inflight_open_and_close_confirmations_outside_echo_window_anchor_run(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Late *2*1*06## / *2*2*06## arriving after echo window expires still anchors _move_start_time."""
    clock = _Clock(3000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway()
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

    gw = _make_f461_gateway()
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


@pytest.mark.asyncio
async def test_failed_stop_write_rearms_wall_settle(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled/failed stop write re-arms wall settle so a timed cover never sticks moving."""
    clock = _Clock(5000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway(with_lock_tracking=False)
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=0)
    cov.hass = hass

    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(5000.1)
    await _yield_loop()
    assert cov.is_opening is True
    assert cov._stop_task is not None and not cov._stop_task.done()

    clock.now = 5002.0
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]
    assert cov._stop_task is None
    assert cov._wall_settle_unsub is None

    fut_stop.cancel()
    await _yield_loop()

    assert cov.is_opening is True
    assert cov._pending_cmd is None
    assert cov._wall_settle_unsub is not None
    assert cov._full_run_to_end is True
    await cov.async_will_remove_from_hass()
    assert cov._wall_settle_unsub is None


@pytest.mark.asyncio
async def test_failed_stop_write_after_probe_confirm_rearms_wall_settle(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed stop write after probe-confirmed motion during stop window re-arms wall settle."""
    clock = _Clock(5100.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    gw = _make_f461_gateway(with_lock_tracking=True)
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=0)
    cov.hass = hass

    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(5100.0)
    await _yield_loop()

    clock.now = 5101.6
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]

    # Probe reply arrives confirming the move while stop is still queued, then stop fails to write.
    clock.now = 5101.7
    cov.handle_event(OWNEvent.parse("*2*1*06##"))
    fut_stop.set_exception(RuntimeError("stop NACKed"))
    await _yield_loop()

    assert cov.is_opening is True
    assert cov._pending_cmd is None
    assert cov._wall_settle_unsub is not None
    assert cov._full_run_to_end is True
    await cov.async_will_remove_from_hass()
    assert cov._wall_settle_unsub is None


@pytest.mark.asyncio
async def test_failed_stop_write_during_unconfirmed_move_rearms_probe_not_wall_settle(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed/cancelled stop write before move confirmation on a lock-tracked cover re-arms the probe, never wall settle."""
    clock = _Clock(5100.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    probe_futs: list[asyncio.Future[float]] = []

    async def _send_status_req(_cmd: object) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        probe_futs.append(fut)
        return fut

    scheduled_timers: list[tuple[float, Any]] = []

    def _capture_call_later(_hass: Any, delay: float, action: Any) -> Any:
        cancelled = False

        def _cancel() -> None:
            nonlocal cancelled
            cancelled = True

        scheduled_timers.append((delay, action))
        return _cancel

    monkeypatch.setattr("custom_components.myhome.cover.async_call_later", _capture_call_later)

    gw = _make_f461_gateway(with_lock_tracking=True)
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    gw.config_entry = MockConfigEntry(domain="myhome", data={})
    gw.config_entry.add_to_hass(hass)
    gw.send_status_request = AsyncMock(side_effect=_send_status_req)
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=0)
    cov.hass = hass

    await cov.async_open_cover()
    _, fut_open = gw.sent[-1]
    fut_open.set_result(5100.0)
    await _yield_loop()
    assert cov._move_confirmed is False

    # Stop before ECHO_WINDOW expires (move still unconfirmed), then STOP write fails.
    clock.now = 5100.5
    await cov.async_stop_cover()
    _, fut_stop = gw.sent[-1]
    fut_stop.set_exception(RuntimeError("stop NACKed"))
    await _yield_loop()

    assert cov.is_opening is True
    assert cov._move_confirmed is False
    assert cov._wall_settle_unsub is None
    assert cov._unconfirmed_move_unsub is not None
    assert len(scheduled_timers) == 1

    # Calling async_set_travel_time() while still unconfirmed must NOT arm wall settle either.
    await cov.async_set_travel_time(travel_time=12.0)
    assert cov._wall_settle_unsub is None

    # ECHO_WINDOW expires: fires *#2*06## probe; locked actuator replies *2*0*06## -> aborts without fabricating 100%.
    clock.now = 5102.0
    _delay, job = scheduled_timers.pop()
    job.target(None)
    await _yield_loop()

    assert gw.send_status_request.await_count == 1
    assert len(probe_futs) == 1
    cov.handle_event(OWNEvent.parse("*2*0*06##"))
    probe_futs[-1].set_result(5102.1)
    await _yield_loop()

    assert cov.is_opening is False
    assert cov.current_cover_position == 0
    assert cov.is_closed is True
    assert cov._ran_since_start is False
    assert cov._wall_settle_unsub is None
    assert cov._actuation_unconfirmed is True
    await cov.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_failed_stop_write_during_unconfirmed_move_confirms_via_probe_and_arms_wall_settle(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the re-armed probe confirms motion (open or close, Future or non-Future), wall settle arms cleanly."""
    clock = _Clock(5200.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    scheduled_timers: list[tuple[float, Any]] = []

    def _capture_call_later(_hass: Any, delay: float, action: Any) -> Any:
        scheduled_timers.append((delay, action))
        return lambda: None

    monkeypatch.setattr("custom_components.myhome.cover.async_call_later", _capture_call_later)

    for direction, start_pos, confirm_frame in (
        ("open", 0, "*2*1*06##"),
        ("close", 100, "*2*2*06##"),
    ):
        probe_futs: list[asyncio.Future[float]] = []

        async def _send_status_req(_cmd: object) -> asyncio.Future[float]:
            fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
            probe_futs.append(fut)
            return fut

        scheduled_timers.clear()
        gw = _make_f461_gateway(with_lock_tracking=True)
        gw.send_status_request = AsyncMock(side_effect=_send_status_req)
        cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=start_pos)
        cov.hass = hass

        if direction == "open":
            await cov.async_open_cover()
        else:
            await cov.async_close_cover()
        _, fut_move = gw.sent[-1]
        fut_move.set_result(clock.now)
        await _yield_loop()

        clock.now += 0.5
        await cov.async_stop_cover()
        _, fut_stop = gw.sent[-1]
        fut_stop.cancel()
        await _yield_loop()

        assert cov._move_confirmed is False
        assert cov._pending_cmd is None
        assert cov._wall_settle_unsub is None
        assert cov._unconfirmed_move_unsub is not None

        # Probe fires: derives _probing_p2p_direction from _attr_is_opening/_attr_is_closing and confirms motion.
        clock.now += 1.5
        _delay, job = scheduled_timers.pop()
        job.target(None)
        await _yield_loop()

        assert cov._probing_p2p_direction == direction
        cov.handle_event(OWNEvent.parse(confirm_frame))
        probe_futs[-1].set_result(clock.now)
        await _yield_loop()

        assert cov._move_confirmed is True
        assert cov._wall_settle_unsub is not None
        assert cov._full_run_to_end is True
        assert cov._probing_p2p_direction is None
        await cov.async_will_remove_from_hass()

    # Non-Future send_status_request probe also arms wall settle in _probe_unconfirmed's else branch.
    scheduled_timers.clear()
    gw_sync = _make_f461_gateway(with_lock_tracking=True)
    gw_sync.send_status_request = AsyncMock(return_value=None)
    cov_sync = _make_cover(hass, gw_sync, where="06", travel_time=10.0, pos=0)
    cov_sync.hass = hass

    await cov_sync.async_open_cover()
    _, fut_open = gw_sync.sent[-1]
    fut_open.set_result(clock.now)
    await _yield_loop()

    clock.now += 0.5
    await cov_sync.async_stop_cover()
    _, fut_stop = gw_sync.sent[-1]
    fut_stop.set_exception(RuntimeError("stop NACKed"))
    await _yield_loop()
    assert cov_sync._wall_settle_unsub is None

    clock.now += 1.5
    _delay, job = scheduled_timers.pop()
    job.target(None)
    await _yield_loop()

    assert cov_sync._move_confirmed is True
    assert cov_sync._wall_settle_unsub is not None
    assert cov_sync._full_run_to_end is True
    await cov_sync.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_unsolicited_move_frame_after_failed_stop_write_cancels_probe_and_arms_wall_settle(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsolicited *2*1/*2*2 arriving before the re-armed probe fires cancels the probe and arms wall settle."""
    clock = _Clock(5300.0)
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", clock)

    for direction, start_pos, move_frame in (
        ("open", 0, "*2*1*06##"),
        ("close", 100, "*2*2*06##"),
    ):
        gw = _make_f461_gateway(with_lock_tracking=True)
        cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=start_pos)
        cov.hass = hass

        if direction == "open":
            await cov.async_open_cover()
        else:
            await cov.async_close_cover()
        _, fut_move = gw.sent[-1]
        fut_move.set_result(clock.now)
        await _yield_loop()

        clock.now += 0.5
        await cov.async_stop_cover()
        _, fut_stop = gw.sent[-1]
        fut_stop.set_exception(RuntimeError("stop NACKed"))
        await _yield_loop()

        assert cov._move_confirmed is False
        assert cov._unconfirmed_move_unsub is not None
        assert cov._wall_settle_unsub is None

        # Unsolicited move status arrives before ECHO_WINDOW probe expires.
        clock.now += 0.2
        cov.handle_event(OWNEvent.parse(move_frame))
        await _yield_loop()

        assert cov._move_confirmed is True
        assert cov._unconfirmed_move_unsub is None
        assert cov._wall_settle_unsub is not None
        assert cov._full_run_to_end is True
        assert gw.send_status_request.await_count == 0
        await cov.async_will_remove_from_hass()


@pytest.mark.asyncio
async def test_restore_non_advanced_cover_handles_infinite_position(
    hass: HomeAssistant,
) -> None:
    """Restoring a corrupt float('inf') position catches OverflowError cleanly."""
    from homeassistant.core import State

    gw = _make_f461_gateway(with_lock_tracking=False)
    cov = _make_cover(hass, gw, where="06", travel_time=10.0, pos=None)
    cov._attr_current_cover_position = None
    cov._start_position = None
    cov._attr_is_closed = None

    await cov.async_restore_last_state(
        State("cover.cover_06", "open", {"current_position": float("inf")})
    )

    assert cov.current_cover_position is None
    assert cov.is_closed is False


@pytest.mark.asyncio
async def test_cover_setup_does_not_register_shadowed_stop_calibration_entity_service(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cover.async_setup_entry must not register the shadowed stop_cover_calibration entity service."""
    from homeassistant.helpers import entity_platform
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome import cover as cover_mod
    from custom_components.myhome.const import (
        DOMAIN,
        SERVICE_ACKNOWLEDGE_COVER_FAULT,
        SERVICE_CALIBRATE_COVER,
        SERVICE_CANCEL_COVER_REQUEST,
        SERVICE_RESET_COVER_TRAVEL_TIME,
        SERVICE_SET_COVER_TRAVEL_TIME,
        SERVICE_STOP_COVER_CALIBRATION,
    )
    from tests.conftest import attach_runtime

    gw = _make_f461_gateway(with_lock_tracking=False)
    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gw.mac})
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[gw.mac] = {
        "entity": gw,
        "platforms": {"cover": {}},
    }
    attach_runtime(hass, entry)

    fake_platform = MagicMock()
    token = entity_platform.current_platform.set(fake_platform)
    try:
        await cover_mod.async_setup_entry(hass, entry, lambda _ents: None)
        # Second setup stays idempotent for the admin platform entity services
        await cover_mod.async_setup_entry(hass, entry, lambda _ents: None)
    finally:
        entity_platform.current_platform.reset(token)

    registered = [call.args[0] for call in fake_platform.async_register_entity_service.call_args_list]
    assert SERVICE_STOP_COVER_CALIBRATION not in registered
    assert not hass.services.has_service(DOMAIN, SERVICE_STOP_COVER_CALIBRATION)
    assert set(registered) == {
        SERVICE_CANCEL_COVER_REQUEST,
        SERVICE_ACKNOWLEDGE_COVER_FAULT,
    }
    for admin_svc in (
        SERVICE_CALIBRATE_COVER,
        SERVICE_SET_COVER_TRAVEL_TIME,
        SERVICE_RESET_COVER_TRAVEL_TIME,
    ):
        assert admin_svc not in registered
        assert hass.services.has_service(DOMAIN, admin_svc)
