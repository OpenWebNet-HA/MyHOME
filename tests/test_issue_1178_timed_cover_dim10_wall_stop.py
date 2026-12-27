"""Regression tests for issue #1178: a Dimension 10 level must not replace a calibrated position.

A timed cover with a panel ``slat_roll`` profile follows a measured motion model, while its
actuator reports a level counted linearly from its own run time. The frames are the ones
the reporter captured on a MyHomeServer1 (fw 3.87.13), and the profile is the reporter's:
20.19 s up, 18.86 s down, 4.04 s of slats, rolls 1.755 / 2.329.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.cover import ATTR_POSITION, ATTR_TILT_POSITION
from homeassistant.const import STATE_OPEN, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.restore_state import RestoredExtraData
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.actuator_lock import ActuatorLockManager
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.cover import MyHOMECover, _motion_fingerprint, _MoveSuperseded
from custom_components.myhome.cover_calibration_geometry import GeometryCalibrationSession
from custom_components.myhome.cover_motion import (
    ECHO_WINDOW,
    END_SETTLE_MARGIN,
    CoverMotionModel,
    MotionPosition,
    resolve_tilt_geometry,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from tests.test_issue_1043_timed_cover_dim10_echo import (
    _build_timed_cover,
    _cleanup_cover,
    _Clock,
    _FakeGateway,
    _parse_event,
)

MODEL = CoverMotionModel(
    opening_time_s=20.19,
    closing_time_s=18.86,
    slat_time_s=4.04,
    opening_roll=1.755,
    closing_roll=2.329,
)
_UNKNOWN = {"source": "unknown", "recorded_at": None, "origin_unique_id": None}
PROFILE: dict[str, Any] = {
    "name": "Issue 1178",
    "opening_time": 20.19,
    "closing_time": 18.86,
    "geometry": {"slat_time_s": 4.04, "opening_roll": 1.755, "closing_roll": 2.329},
    "provenance": {"opening": _UNKNOWN, "closing": _UNKNOWN},
}

# Issue #1178, MyHOME diagnostics `bus_monitor.recent_frames`, 16:34:59.018 .. 16:35:12.111.
UP_LEVEL = "*#2*55*10*11*0*001*0##"
UP_PLAIN = "*2*1*55##"
STOP_LEVEL = "*#2*55*10*10*62*001*0##"
STOP_PLAIN = "*2*0*55##"
UP_PLAIN_AT = 0.009
STOP_LEVEL_AT = 13.080
STOP_PLAIN_AT = 13.093


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Drive the cover modules from a settable monotonic clock."""
    fake = _Clock(1000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", fake)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", fake)
    return fake


@pytest.fixture
def covers() -> Iterator[list[MyHOMECover]]:
    """Collect the covers of a test and cancel their timers afterwards."""
    built: list[MyHOMECover] = []
    yield built
    for cover in built:
        _cleanup_cover(cover)


def _calibrated(
    hass: HomeAssistant,
    covers: list[MyHOMECover],
    position: MotionPosition | None,
    *,
    slat_tilt: bool = False,
    lock_tracking: bool = False,
) -> MyHOMECover:
    """Build the reporter's cover: timed, with the panel profile, at a known model position."""
    gateway = _FakeGateway("MyHomeServer1")
    if lock_tracking:
        gateway._actuator_locks = ActuatorLockManager(gateway)  # type: ignore[attr-defined, arg-type]
    cover = _build_timed_cover(hass, gateway, where="55", position=None, slat_tilt=slat_tilt)
    covers.append(cover)
    cover.async_apply_cover_profile(PROFILE)
    assert cover._motion.model == MODEL
    _rest_at(cover, position)
    return cover


def _rest_at(cover: MyHOMECover, position: MotionPosition | None) -> None:
    """Leave the cover at rest at a model position."""
    cover._motion.position = position
    height = round(position.height * 100) if position is not None else None
    cover._attr_current_cover_position = cover._start_position = height
    cover._attr_is_closed = cover._closed_for_current_position()


def _assert_at(cover: MyHOMECover, height: int) -> None:
    """The shown position, the stored one and the model all agree, at rest."""
    assert cover.is_opening is False
    assert cover.is_closing is False
    assert cover._motion.anchor is None
    assert cover._motion.position is not None
    assert round(cover._motion.position.height * 100) == height
    assert cover.current_cover_position == height
    assert cover._attr_current_cover_position == height
    assert cover._start_position == height


def _run_up(cover: MyHOMECover, clock: _Clock) -> float:
    """Press UP on the wall button and return the motor start."""
    start = clock.now
    cover.handle_event(_parse_event(UP_LEVEL))
    clock.now = start + UP_PLAIN_AT
    cover.handle_event(_parse_event(UP_PLAIN))
    assert cover.is_opening is True
    return start


async def _position_run_seconds(cover: MyHOMECover, clock: _Clock, target: int) -> float:
    """Ask for a position and return the run time Home Assistant schedules for it."""
    waits: list[float] = []

    async def anchor(_written: object) -> float:
        cover._anchor_run(clock.now)
        return clock.now

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        cover._run_generation += 1  # the wait is all this needs: end the run here

    with (
        patch.object(cover, "_await_motion_anchor", side_effect=anchor),
        patch("custom_components.myhome.cover.asyncio.sleep", side_effect=wait),
    ):
        await cover.async_set_cover_position(**{ATTR_POSITION: target})
        assert cover._stop_task is not None
        await cover._stop_task
    return waits[0]


# ── Wall-button stops ───────────────────────────────────────────────────────


async def test_reported_wall_button_trace_keeps_calibrated_height(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The reported four frames end at 49 %, in one stop, and the next move is timed from there."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0))
    start = _run_up(cover, clock)
    generation = cover._run_generation

    clock.now = start + STOP_LEVEL_AT
    assert cover.current_cover_position == 49
    cover.handle_event(_parse_event(STOP_LEVEL))
    _assert_at(cover, 49)
    assert cover.is_closed is False
    assert cover._wall_settle_unsub is None
    assert cover._relay_hold_until is None
    assert cover._last_run["seconds"] == pytest.approx(13.08, abs=0.01)
    assert cover._last_run["direction"] == "open"
    assert cover._run_generation == generation + 1

    clock.now = start + STOP_PLAIN_AT
    cover.handle_event(_parse_event(STOP_PLAIN))
    _assert_at(cover, 49)
    assert cover._run_generation == generation + 1  # one stop, not two

    stopped = cover._motion.position
    assert stopped is not None
    target = MotionPosition.at_height(0.25)
    clock.now += 30.0
    seconds = await _position_run_seconds(cover, clock, 25)
    assert seconds == pytest.approx(MODEL.duration(stopped, target, opening=False))
    from_level = MODEL.duration(MotionPosition.at_height(0.62), target, opening=False)
    assert seconds != pytest.approx(from_level, abs=0.5)


async def test_reverse_order_wall_button_stop_keeps_calibrated_height(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The plain status freezes the run; the level after it changes nothing."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0))
    start = _run_up(cover, clock)
    clock.now = start + STOP_LEVEL_AT
    cover.handle_event(_parse_event(STOP_PLAIN))
    _assert_at(cover, 49)
    generation, frozen = cover._run_generation, cover._motion.position

    clock.now += 0.013
    cover.handle_event(_parse_event(STOP_LEVEL))
    _assert_at(cover, 49)
    assert cover._motion.position == frozen
    assert cover._run_generation == generation


@pytest.mark.parametrize("scope_stop", ["*2*0*5##", "*2*0*0##", "*2*0*#3##"])
async def test_scope_stop_followed_by_point_level_keeps_calibrated_height(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], scope_stop: str
) -> None:
    """An area, general or group stop freezes the run; the member's own level comes after."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0))
    start = _run_up(cover, clock)
    clock.now = start + STOP_LEVEL_AT
    cover.handle_event(_parse_event(scope_stop))
    _assert_at(cover, 49)
    generation = cover._run_generation

    clock.now += 0.05
    cover.handle_event(_parse_event(STOP_LEVEL))
    _assert_at(cover, 49)
    assert cover._run_generation == generation


async def test_level_reply_that_proves_a_command_never_moved_keeps_calibrated_height(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """With lock tracking, a stopped level after the echo window undoes the unconfirmed open."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), lock_tracking=True)
    await cover.async_open_cover()
    cover._gateway_handler.deliveries[-1][1].set_result(clock.now)  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    assert cover.is_opening is True

    clock.now += ECHO_WINDOW + 0.1
    cover.handle_event(_parse_event(STOP_LEVEL))
    _assert_at(cover, 49)
    assert cover._actuation_unconfirmed is True


# ── Stops sent by Home Assistant ────────────────────────────────────────────


@pytest.mark.parametrize(("target", "level"), [(75, 87), (50, 72), (25, 54)])
@pytest.mark.parametrize("order", ["level_first", "plain_first", "level_late"])
async def test_home_assistant_stop_keeps_target(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    target: int,
    level: int,
    order: str,
) -> None:
    """The reporter's 75 / 50 / 25 % survive the actuator's 87 / 72 / 54, also a late one."""
    cover = _calibrated(hass, covers, MotionPosition(1.0, 1.0))
    cover.handle_event(_parse_event("*2*2*55##"))
    clock.now += MODEL.duration(
        MotionPosition(1.0, 1.0), MotionPosition.at_height(target / 100), opening=False
    )
    await cover.async_stop_cover()
    cover._gateway_handler.deliveries[-1][1].set_result(clock.now)  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    _assert_at(cover, target)

    reported = _parse_event(f"*#2*55*10*10*{level}*001*0##")
    plain = _parse_event(STOP_PLAIN)
    if order == "level_late":
        clock.now += 0.01
        cover.handle_event(plain)
        clock.now += 1.6
        assert not cover._in_echo_window(clock.now)
        generation = cover._run_generation
        cover.handle_event(reported)
        assert cover._run_generation == generation
    else:
        for frame in (reported, plain) if order == "level_first" else (plain, reported):
            clock.now += 0.01
            cover.handle_event(frame)
    _assert_at(cover, target)


# ── Idle polls and restarts ─────────────────────────────────────────────────


async def test_idle_poll_keeps_calibrated_height(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """update_entity and the general sweep both make the actuator repeat its own level."""
    resting = MotionPosition.at_height(0.49)
    cover = _calibrated(hass, covers, resting)
    generation = cover._run_generation
    await cover.async_update()
    assert cover._gateway_handler.status_requests == ["*#2*55##"]  # type: ignore[attr-defined]
    cover.handle_event(_parse_event("*#2*0##"))
    for _ in range(2):
        clock.now += 5.0
        cover.handle_event(_parse_event(STOP_LEVEL))
        _assert_at(cover, 49)
    assert cover._motion.position == resting
    assert cover._run_generation == generation


async def test_idle_level_still_ends_the_relay_hold(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The actuator's own late cutoff proves the relay open, whatever level it counts."""
    cover = _calibrated(hass, covers, MotionPosition(1.0, 1.0))
    cover._arm_relay_hold(clock.now, opening=True)
    clock.now += 40.0
    cover.handle_event(_parse_event("*#2*55*10*10*97*001*0##"))
    _assert_at(cover, 100)
    assert cover._relay_hold_until is None


@pytest.mark.parametrize("sweep_first", [False, True])
async def test_restart_keeps_restored_height_around_the_startup_sweep(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], sweep_first: bool
) -> None:
    """The restored calibrated height wins over the sweep's level in either order."""
    cover = _calibrated(hass, covers, None)
    record = {"motion": {"height": 0.49, "slats": 1.0, "model": _motion_fingerprint(MODEL)}}
    cover.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData(record)
    )
    last_state = SimpleNamespace(state=STATE_OPEN, attributes={ATTR_POSITION: 49})
    if sweep_first:
        cover.handle_event(_parse_event(STOP_LEVEL))
        assert cover.current_cover_position == 62
    await cover.async_restore_last_state(last_state)
    if not sweep_first:
        cover.handle_event(_parse_event(STOP_LEVEL))
    _assert_at(cover, 49)


# ── Physical ends ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("moving", [False, True])
@pytest.mark.parametrize(("level", "height"), [(100, 100), (102, 100), (0, 0), (252, 0)])
async def test_end_levels_anchor_the_model(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    level: int,
    height: int,
    moving: bool,
) -> None:
    """0 and 100 (also the drifted 102 and 252 of #1134) are ends the actuator really reached."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49))
    cover._position_drift_bound = 3.0
    if moving:
        cover.handle_event(_parse_event(UP_PLAIN if height else "*2*2*55##"))
        clock.now += 6.0
    generation = cover._run_generation
    cover.handle_event(_parse_event(f"*#2*55*10*10*{level}*001*0##"))
    _assert_at(cover, height)
    assert cover._motion.position == MotionPosition.at_height(height / 100)
    assert cover.is_closed is (height == 0)
    assert cover._position_drift_bound == 0.0
    assert cover._run_generation == generation + moving

    clock.now += 0.013
    cover.handle_event(_parse_event(STOP_PLAIN))
    _assert_at(cover, height)
    if moving:
        assert cover._run_generation == generation + 1  # one stop, not two


# ── Open slats on the sill ──────────────────────────────────────────────────


@pytest.mark.parametrize("level", [0, 9])
async def test_wall_stop_inside_the_slat_phase_keeps_open_slats(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], level: int
) -> None:
    """2 s of the 4.04 s slat phase leave the curtain on the sill with open slats."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0))
    start = _run_up(cover, clock)
    generation = cover._run_generation
    clock.now = start + 2.0
    cover.handle_event(_parse_event(f"*#2*55*10*10*{level}*001*0##"))
    clock.now += 0.013
    cover.handle_event(_parse_event(STOP_PLAIN))
    _assert_at(cover, 0)
    assert cover._motion.position is not None
    assert cover._motion.position.slats == pytest.approx(2.0 / 4.04)
    assert cover.is_closed is False
    assert cover._attr_is_closed is False
    assert cover._run_generation == generation + 1


async def test_idle_zero_level_keeps_open_slats_on_the_sill(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A poll cannot close slats that were left open on the sill."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.5))
    cover.handle_event(_parse_event("*#2*55*10*10*0*001*0##"))
    _assert_at(cover, 0)
    assert cover._motion.position == MotionPosition(0.0, 0.5)
    assert cover.is_closed is False


async def test_closing_onto_the_sill_confirms_closed_slats(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A closing run that ends on level 0 closed the slats too, even if the model is behind."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.5))
    cover.handle_event(_parse_event("*2*2*55##"))
    clock.now += 0.5
    sample = cover._motion.sample(clock.now)
    assert sample is not None and sample.slats > 0
    cover.handle_event(_parse_event("*#2*55*10*10*0*001*0##"))
    _assert_at(cover, 0)
    assert cover._motion.position == MotionPosition(0.0, 0.0)
    assert cover.is_closed is True


# ── Unknown position ────────────────────────────────────────────────────────


async def test_unknown_cover_learns_an_intermediate_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Without any position the actuator's level is the best there is, but not an end stop."""
    cover = _calibrated(hass, covers, None)
    assert cover._position_drift_bound is None
    cover.handle_event(_parse_event(STOP_LEVEL))
    _assert_at(cover, 62)
    assert cover._position_drift_bound is None
    clock.now += 30.0
    assert await _position_run_seconds(cover, clock, 25) == pytest.approx(
        MODEL.duration(MotionPosition.at_height(0.62), MotionPosition.at_height(0.25), opening=False)
    )


async def test_unknown_cover_keeps_unknown_on_level_255(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """255 is "unknown": it teaches nothing, and takes no known height away."""
    cover = _calibrated(hass, covers, None)
    cover.handle_event(_parse_event("*#2*55*10*10*255*001*0##"))
    assert cover.current_cover_position is None
    _rest_at(cover, MotionPosition.at_height(0.49))
    cover.handle_event(_parse_event("*#2*55*10*10*255*001*0##"))
    _assert_at(cover, 49)


@pytest.mark.parametrize(
    ("known", "stored", "level", "expected"),
    [(None, None, 100, 100), (None, None, 62, 62), (0.49, 49, 100, 49), (0.49, None, 100, 49)],
)
async def test_echo_window_stop_teaches_the_model_an_unknown_position(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    known: float | None,
    stored: int | None,
    level: int,
    expected: int,
) -> None:
    """An open that never starts (#959) leaves the reported level in the model as well."""
    cover = _calibrated(
        hass,
        covers,
        None if known is None else MotionPosition.at_height(known),
        lock_tracking=True,
    )
    await cover.async_open_cover()
    cover._gateway_handler.deliveries[-1][1].set_result(clock.now)  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    clock.now += 0.1
    cover.handle_event(_parse_event(f"*#2*55*10*10*{level}*001*0##"))
    clock.now += ECHO_WINDOW
    cover._attr_current_cover_position = stored
    cover._apply_echo_window_stop()
    assert cover.current_cover_position == expected
    assert cover.is_opening is False
    if known is None:
        _assert_at(cover, expected)
        assert cover._position_drift_bound == (0.0 if level == 100 else None)


# ── SHUTTER_INFO: locked and refused ────────────────────────────────────────


@pytest.mark.parametrize(("info", "locked"), [(12, True), (13, True), (0, False), (15, False)])
async def test_lock_state_follows_a_wall_stop_without_moving_the_height(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], info: int, locked: bool
) -> None:
    """The level is ignored, its SHUTTER_INFO is not."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0), lock_tracking=True)
    cover._gateway_handler._actuator_locks.register(cover)
    start = _run_up(cover, clock)
    clock.now = start + STOP_LEVEL_AT
    cover.handle_event(_parse_event(f"*#2*55*10*10*62*001*{info}##"))
    _assert_at(cover, 49)
    assert (cover.actuator_locked is True) is locked


@pytest.mark.parametrize(
    ("position", "level", "expected", "closed"),
    [
        (MotionPosition(0.49, 1.0), 62, MotionPosition(0.49, 1.0), False),
        (MotionPosition(0.49, 1.0), 100, MotionPosition(1.0, 1.0), False),
        (MotionPosition(0.49, 1.0), 0, MotionPosition(0.0, 0.0), True),
        (MotionPosition(0.0, 0.5), 0, MotionPosition(0.0, 0.5), False),
        (None, 62, MotionPosition(0.62, 1.0), False),
    ],
)
async def test_refused_command_keeps_shown_height_and_model_together(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    position: MotionPosition | None,
    level: int,
    expected: MotionPosition,
    closed: bool,
) -> None:
    """INFO 14 on an unconfirmed move used to write 62 % beside a model at 49 %."""
    cover = _calibrated(hass, covers, position, lock_tracking=True)
    await cover.async_open_cover()
    assert cover.is_opening is True
    clock.now += 0.1
    cover.handle_event(_parse_event(f"*#2*55*10*10*{level}*001*14##"))
    _assert_at(cover, round(expected.height * 100))
    assert cover._motion.position == expected
    assert cover.is_closed is closed
    assert cover._attr_is_closed is closed
    if position is None:
        assert cover._position_drift_bound is None


async def test_refused_reversal_settles_the_run_it_was_to_replace(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The gateway stops the motor before the refused close: the opening run is over too."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0), lock_tracking=True)
    start = _run_up(cover, clock)
    clock.now = start + STOP_LEVEL_AT
    await cover.async_close_cover()
    # Still opening: the start level of the running motor is no new height.
    cover.handle_event(_parse_event("*#2*55*10*11*0*001*14##"))
    assert cover.is_opening is True
    assert cover.current_cover_position == 49

    await cover.async_close_cover()
    cover.handle_event(_parse_event("*#2*55*10*10*62*001*14##"))
    _assert_at(cover, 49)


# ── Reversals that never start ──────────────────────────────────────────────


async def _reverse_unconfirmed(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> MyHOMECover:
    """Run up from the wall for 13.08 s, then have a written close that no motor start follows."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0), lock_tracking=True)
    cover._gateway_handler._actuator_locks.register(cover)
    start = _run_up(cover, clock)
    clock.now = start + STOP_LEVEL_AT
    await cover.async_close_cover()
    cover._gateway_handler.deliveries[-1][1].set_result(clock.now)  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    assert cover.is_closing is True
    assert cover._move_confirmed is False
    assert cover._motion.anchor is not None  # the opening run, until the close starts
    return cover


def _assert_stays_stopped(cover: MyHOMECover, clock: _Clock, height: int) -> None:
    """Neither time nor any later stopped frame brings the dead run back."""
    _assert_at(cover, height)
    for frame in (STOP_LEVEL, STOP_PLAIN, STOP_LEVEL):
        clock.now += 5.0
        cover.handle_event(_parse_event(frame))
        _assert_at(cover, height)


async def test_stopped_level_ends_an_unconfirmed_reversal(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The probe's stopped level and its companion are one stop, of both runs."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    clock.now += ECHO_WINDOW + 0.1
    height = cover.current_cover_position
    assert height is not None
    generation = cover._run_generation
    cover.handle_event(_parse_event(STOP_LEVEL))
    _assert_at(cover, height)
    assert cover._run_generation == generation + 1
    clock.now += 0.013
    cover.handle_event(_parse_event(STOP_PLAIN))
    assert cover._run_generation == generation + 1
    _assert_stays_stopped(cover, clock, height)


async def test_plain_stop_ends_an_unconfirmed_reversal(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The plain status alone ends both runs as well."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    clock.now += ECHO_WINDOW + 0.1
    height = cover.current_cover_position
    assert height is not None
    cover.handle_event(_parse_event(STOP_PLAIN))
    _assert_stays_stopped(cover, clock, height)


@pytest.mark.parametrize("delay", [0.1, ECHO_WINDOW + 0.1])
async def test_locked_level_ends_an_unconfirmed_reversal(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], delay: float
) -> None:
    """INFO 13 inside or after the echo window leaves the cover stopped and locked."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    clock.now += delay
    height = cover.current_cover_position
    assert height is not None
    cover.handle_event(_parse_event("*#2*55*10*10*62*001*13##"))
    assert cover.actuator_locked is True
    _assert_at(cover, height)
    clock.now += 30.0
    cover.handle_event(_parse_event("*#2*55*10*10*62*001*13##"))
    _assert_at(cover, height)
    assert cover.actuator_locked is True


async def test_actuator_lock_ends_an_unconfirmed_reversal(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A WHO 14 lock halts the earlier run too, not only the queued close."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    cover.handle_actuator_lock(True)
    assert cover.actuator_locked is True
    _assert_at(cover, 49)
    clock.now += 30.0
    _assert_at(cover, 49)


@pytest.mark.parametrize("echo", [STOP_LEVEL, STOP_PLAIN])
async def test_echo_window_stop_ends_an_unconfirmed_reversal(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], echo: str
) -> None:
    """The pre-move STOP ended the opening run when it arrived, not when the window closed."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    clock.now += 0.1
    height = cover.current_cover_position
    assert height is not None
    cover.handle_event(_parse_event(echo))
    clock.now += ECHO_WINDOW
    assert cover.current_cover_position == height
    cover._apply_echo_window_stop()
    _assert_stays_stopped(cover, clock, height)


async def test_home_assistant_stop_ends_an_unconfirmed_reversal(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A written stop ends the opening run too, even if the gateway relays no stop status."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    clock.now += 0.2
    height = cover.current_cover_position
    assert height is not None
    await cover.async_stop_cover()
    cover._gateway_handler.deliveries[-1][1].set_result(clock.now)  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    clock.now += 5.0
    _assert_stays_stopped(cover, clock, height)


async def test_echo_window_stop_returns_an_unstarted_run_to_its_start(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Without lock tracking the clock runs from the write (#959): that run never happened."""
    resting = MotionPosition.at_height(0.49)
    cover = _calibrated(hass, covers, resting)
    await cover.async_open_cover()
    cover._gateway_handler.deliveries[-1][1].set_result(clock.now)  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    assert cover._motion.anchor is not None
    clock.now += 0.4
    cover.handle_event(_parse_event(STOP_PLAIN))
    clock.now += ECHO_WINDOW
    cover._apply_echo_window_stop()
    _assert_at(cover, 49)
    assert cover._motion.position == resting


async def test_failed_reversal_keeps_the_live_run_until_it_stops(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A close that never reached the bus stops nothing: the opening run goes on, confirmed."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0), lock_tracking=True)
    start = _run_up(cover, clock)
    clock.now = start + 5.0
    await cover.async_close_cover()
    failed = cover._gateway_handler.deliveries[-1][1]  # type: ignore[attr-defined]
    failed.set_exception(OSError("not delivered"))
    await asyncio.sleep(0)
    assert cover.is_opening is True
    assert cover.is_closing is False
    assert cover._move_confirmed is True

    clock.now = start + STOP_LEVEL_AT
    assert cover.current_cover_position == 49
    cover.handle_event(_parse_event(STOP_LEVEL))
    clock.now += 0.013
    cover.handle_event(_parse_event(STOP_PLAIN))
    assert cover.is_opening is False
    assert cover._motion.anchor is None
    assert cover.current_cover_position == cover._attr_current_cover_position == 49
    assert cover._actuation_unconfirmed is False


def _level(level: int, *, status: int = 10, info: int = 0) -> Any:
    return _parse_event(f"*#2*55*10*{status}*{level}*001*{info}##")


async def _write(cover: MyHOMECover, clock: _Clock, error: Exception | None = None) -> None:
    """Deliver the last queued frame, or fail it."""
    future = cover._gateway_handler.deliveries[-1][1]  # type: ignore[attr-defined]
    if error is None:
        future.set_result(clock.now)
    else:
        future.set_exception(error)
    await asyncio.sleep(0)


# ── A close that never ran proves nothing about the slats ───────────────────


@pytest.mark.parametrize("opening_run", [False, True])
async def test_unconfirmed_close_keeps_open_slats_on_the_sill(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], opening_run: bool
) -> None:
    """Level 0 after a close the motor never ran leaves the slats as open as they were."""
    cover = _calibrated(
        hass, covers, MotionPosition(0.0, 0.0 if opening_run else 0.5), lock_tracking=True
    )
    if opening_run:
        _run_up(cover, clock)
        clock.now += 1.0
    await cover.async_close_cover()
    await _write(cover, clock)
    clock.now += ECHO_WINDOW + 0.1
    before = cover._motion.sample(clock.now)
    assert before is not None and before.height == 0 and before.slats > 0
    cover.handle_event(_level(0))
    _assert_at(cover, 0)
    assert cover._motion.position == before
    assert cover.is_closed is False
    assert cover._actuation_unconfirmed is True


async def test_confirmed_close_still_closes_the_slats(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """With lock tracking too, a close the actuator confirmed ends closed on level 0."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.5), lock_tracking=True)
    await cover.async_close_cover()
    await _write(cover, clock)
    clock.now += 0.5
    cover.handle_event(_parse_event("*2*2*55##"))
    clock.now += ECHO_WINDOW + 0.1
    cover.handle_event(_level(0))
    assert cover._motion.position == MotionPosition(0.0, 0.0)
    assert cover.is_closed is True


async def test_reversed_stop_pair_on_the_sill_closes_the_slats(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """*2*0*55## then level 0 ends a closing run like level 0 then *2*0*55##."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.5))
    cover.handle_event(_parse_event("*2*2*55##"))
    clock.now += 0.5
    cover.handle_event(_parse_event(STOP_PLAIN))
    assert cover.is_closed is False
    clock.now += 0.013
    cover.handle_event(_level(0))
    _assert_at(cover, 0)
    assert cover._motion.position == MotionPosition(0.0, 0.0)
    assert cover.is_closed is True


@pytest.mark.parametrize("case", ["late", "opening", "new_run"])
async def test_only_the_closing_stops_own_level_closes_the_slats(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], case: str
) -> None:
    """A later poll, an opening run's stop, or a run in between leave the slats open."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.5))
    cover.handle_event(_parse_event(UP_PLAIN if case == "opening" else "*2*2*55##"))
    clock.now += 0.5
    cover.handle_event(_parse_event(STOP_PLAIN))
    if case == "new_run":
        clock.now += 0.1
        cover.handle_event(_parse_event(UP_PLAIN))
        clock.now += 0.5
        cover.handle_event(_parse_event(STOP_PLAIN))
    clock.now += ECHO_WINDOW + 0.1 if case == "late" else 0.013
    cover.handle_event(_level(0))
    _assert_at(cover, 0)
    assert cover._motion.position is not None and cover._motion.position.slats > 0
    assert cover.is_closed is False


# ── Movements nobody saw ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("position", "first", "level", "target", "frame"),
    [
        (MotionPosition(0.0, 0.0), 0, 50, 60, "*2*1*55##"),
        (MotionPosition(1.0, 1.0), 100, 30, 40, "*2*1*55##"),
        (MotionPosition(0.49, 1.0), 62, 30, 20, "*2*2*55##"),
    ],
)
async def test_changed_level_at_rest_proves_a_missed_movement(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    position: MotionPosition,
    first: int,
    level: int,
    target: int,
    frame: str,
) -> None:
    """A level that changed without any run is the only trace of one: adopt it, move from it."""
    cover = _calibrated(hass, covers, position)
    cover.handle_event(_level(first))
    _assert_at(cover, round(position.height * 100))
    clock.now += 600.0
    with patch.object(cover, "_publish_state") as publish:
        cover.handle_event(_level(level))
    publish.assert_called()
    _assert_at(cover, level)
    assert cover._position_drift_bound is None
    clock.now += 5.0
    cover.handle_event(_level(level))
    _assert_at(cover, level)
    await cover.async_set_cover_position(**{ATTR_POSITION: target})
    assert cover._gateway_handler.deliveries[-1][0] == frame  # type: ignore[attr-defined]


async def test_level_jitter_at_rest_does_not_creep(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Up to 2 % is the same resting spot, always measured from the first level."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49))
    for level in (62, 63, 64, 61, 60):
        cover.handle_event(_level(level))
        _assert_at(cover, 49)
    assert cover._last_dim10_level == 62
    cover.handle_event(_level(65))
    _assert_at(cover, 65)


async def test_missed_closing_closes_slats_left_open_on_the_sill(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Down from 9 to 0 is a movement too, onto the sill: those slats are closed now."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.5))
    cover.handle_event(_level(9))
    assert cover.is_closed is False
    cover.handle_event(_level(0))
    assert cover._motion.position == MotionPosition(0.0, 0.0)
    assert cover.is_closed is True


@pytest.mark.parametrize("stop", ["wall_level", "wall_plain", "scope", "ha_echo", "ha_late"])
async def test_stopped_level_becomes_the_reference_of_later_polls(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], stop: str
) -> None:
    """Each way a run can end teaches the level, so the same level later is no movement."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0))
    cover.handle_event(_level(0))
    start = _run_up(cover, clock)
    assert cover._last_dim10_level is None
    clock.now = start + STOP_LEVEL_AT
    if stop == "wall_level":
        frames = [STOP_LEVEL, STOP_PLAIN]
    elif stop == "wall_plain":
        frames = [STOP_PLAIN, STOP_LEVEL]
    elif stop == "scope":
        frames = ["*2*0*5##", STOP_LEVEL]
    else:
        await cover.async_stop_cover()
        await _write(cover, clock)
        frames = [STOP_LEVEL, STOP_PLAIN] if stop == "ha_echo" else [STOP_PLAIN, STOP_LEVEL]
    for frame in frames:
        clock.now += 1.65 if stop == "ha_late" and frame == STOP_LEVEL else 0.013
        cover.handle_event(_parse_event(frame))
        _assert_at(cover, 49)
    assert cover._last_dim10_level == 62
    clock.now += 300.0
    cover.handle_event(_parse_event(STOP_LEVEL))
    _assert_at(cover, 49)
    cover.handle_event(_level(30))
    _assert_at(cover, 30)


@pytest.mark.parametrize("end", ["failed_write", "echo_stop", "unconfirmed", "refused"])
async def test_command_that_never_moved_keeps_the_reference_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], end: str
) -> None:
    """A movement missed before the command is found as soon as a level proves it came to nothing."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), lock_tracking=True)
    cover.handle_event(_parse_event(STOP_LEVEL))
    await cover.async_open_cover()
    assert cover._last_dim10_level is None
    if end == "failed_write":
        await _write(cover, clock, OSError("not delivered"))
        _assert_at(cover, 49)  # nothing was reported yet
        assert cover._last_dim10_level == 62
        clock.now += 5.0
        cover.handle_event(_level(30))
    else:
        await _write(cover, clock)
        clock.now += ECHO_WINDOW + 0.1 if end == "unconfirmed" else 0.1
        cover.handle_event(_level(30, info=14 if end == "refused" else 0))
        if end == "echo_stop":
            clock.now += ECHO_WINDOW
            cover._apply_echo_window_stop()
    _assert_at(cover, 30)
    assert cover._last_dim10_level == 30


async def test_unconfirmed_home_assistant_stop_keeps_the_reference_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """An open stopped before it started leaves the reference level too."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), lock_tracking=True)
    cover.handle_event(_parse_event(STOP_LEVEL))
    await cover.async_open_cover()
    await cover.async_stop_cover()
    await _write(cover, clock)
    _assert_at(cover, 49)
    assert cover._last_dim10_level == 62


@pytest.mark.parametrize("how", ["wall_timer", "scope"])
@pytest.mark.parametrize(("opening", "missed"), [(False, 50), (True, 30)])
@pytest.mark.parametrize("late", [None, "end", "near_end"])
async def test_full_run_settled_without_a_level_still_finds_a_later_movement(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    how: str,
    opening: bool,
    missed: int,
    late: str | None,
) -> None:
    """The model settles before the actuator's own clock ends: the end is its level until then."""
    end = 100 if opening else 0
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.0 if opening else 1.0))
    if how == "wall_timer":
        cover.handle_event(_parse_event(UP_PLAIN if opening else "*2*2*55##"))
        clock.now += 22.2
        cover._finish_end_of_run_settle(opening)
        assert cover._relay_hold_until is not None
    else:
        clock.now += 22.2
        cover._reconcile_position_from_scope_end_stop(clock.now, clock.now - 22.2, opening)
        cover._arm_relay_hold(clock.now, opening=opening)
    assert cover._last_dim10_level == end
    _assert_at(cover, end)
    if late is not None:
        clock.now += 0.5
        cover.handle_event(_level(end if late == "end" else (99 if opening else 1)))
        _assert_at(cover, end)
        assert cover._motion.position == MotionPosition.at_height(end / 100)
        assert cover._relay_hold_until is None
        assert cover._last_dim10_level == end
    clock.now += 30.0
    cover.handle_event(_level(missed))
    _assert_at(cover, missed)
    assert cover.is_closed is False


async def test_unconfirmed_stop_from_rest_leaves_no_pending_direction(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The next run must not take over the direction of an open that never started."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), lock_tracking=True)
    await cover.async_open_cover()
    assert cover._motion.pending is True
    cover._settle_unconfirmed_stop(clock.now)
    assert cover._motion.pending is None
    assert cover._motion.anchor is None
    _assert_at(cover, 49)


def _record(position: MotionPosition, /, **extra: Any) -> RestoredExtraData:
    return RestoredExtraData(
        {
            "motion": {
                "height": position.height,
                "slats": position.slats,
                "model": _motion_fingerprint(MODEL),
            },
            **extra,
        }
    )


@pytest.mark.parametrize("sweep_first", [False, True])
@pytest.mark.parametrize(
    ("position", "extra", "level", "expected"),
    [
        (MotionPosition(0.49, 1.0), {"last_dim10_level": 62}, 62, 49),
        (MotionPosition(0.49, 1.0), {"last_dim10_level": 62}, 63, 49),
        (MotionPosition(0.49, 1.0), {"last_dim10_level": 62}, 30, 30),
        (MotionPosition(0.49, 1.0), {"last_dim10_level": 62}, 100, 100),
        # Saved by v2.1.1, or damaged: only an end says what the actuator must have reported.
        (MotionPosition(0.49, 1.0), {}, 62, 49),
        (MotionPosition(0.49, 1.0), {"last_dim10_level": "62"}, 30, 49),
        (MotionPosition(0.49, 1.0), {"last_dim10_level": True}, 30, 49),
        (MotionPosition(0.49, 1.0), {"last_dim10_level": 255}, 30, 49),
        (MotionPosition(0.0, 0.0), {}, 50, 50),
        (MotionPosition(1.0, 1.0), {}, 30, 30),
        (MotionPosition(1.0, 1.0), {}, 98, 100),
        (MotionPosition(0.0, 0.5), {}, 0, 0),
    ],
)
async def test_restart_finds_a_movement_made_while_home_assistant_was_down(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    position: MotionPosition,
    extra: dict[str, Any],
    level: int,
    expected: int,
    sweep_first: bool,
) -> None:
    """The startup sweep is compared with the saved level, whichever of the two comes first."""
    cover = _calibrated(hass, covers, None)
    cover.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=_record(position, **extra)
    )
    if sweep_first:
        cover.handle_event(_level(level))
    await cover.async_restore_last_state(SimpleNamespace(state=STATE_OPEN, attributes={}))
    if not sweep_first:
        _assert_at(cover, round(position.height * 100))
        cover.handle_event(_level(level))
    _assert_at(cover, expected)
    if expected == round(position.height * 100) and level != 100:
        assert cover._motion.position == position


async def test_restore_without_a_position_keeps_the_swept_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Nothing saved is no reason to forget what the actuator just said."""
    cover = _calibrated(hass, covers, None)
    cover.async_get_last_extra_data = AsyncMock(return_value=None)  # type: ignore[method-assign]
    cover.handle_event(_parse_event(STOP_LEVEL))
    await cover.async_restore_last_state(SimpleNamespace(state=STATE_OPEN, attributes={}))
    _assert_at(cover, 62)


async def test_reference_level_survives_a_restart_but_is_no_state_attribute(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The level is stored next to the model position, and only while it describes it."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49))
    saved = cover.extra_restore_state_data
    assert saved is not None and "last_dim10_level" not in saved.as_dict()
    cover.handle_event(_parse_event(STOP_LEVEL))
    saved = cover.extra_restore_state_data
    assert saved is not None
    assert saved.as_dict()["last_dim10_level"] == 62
    assert not any("dim10" in key for key in cover.extra_state_attributes)

    restored = _calibrated(hass, covers, None)
    restored.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=saved
    )
    await restored.async_restore_last_state(SimpleNamespace(state=STATE_OPEN, attributes={}))
    _assert_at(restored, 49)
    assert restored._last_dim10_level == 62


# ── Refusals (SHUTTER_INFO 14) ──────────────────────────────────────────────


@pytest.mark.parametrize("level", [62, 255])
async def test_stopped_refusal_never_shows_the_dead_run_again(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], level: int
) -> None:
    """Also with an unknown level, and without one published state that says "opening"."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    published: list[tuple[bool | None, bool | None]] = []
    clock.now += 0.1
    height = cover.current_cover_position
    assert height is not None
    with patch.object(
        cover,
        "_publish_state",
        side_effect=lambda: published.append((cover.is_opening, cover.is_closing)),
    ):
        cover.handle_event(_level(level, info=14))
    _assert_at(cover, height)
    assert published
    assert set(published) == {(False, False)}


async def test_stopped_refusal_drops_the_clock_of_an_unstarted_command(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Without lock tracking the refused open had a clock since its write: it never ran."""
    resting = MotionPosition.at_height(0.49)
    cover = _calibrated(hass, covers, resting)
    await cover.async_open_cover()
    await _write(cover, clock)
    clock.now += 1.0
    cover.handle_event(_level(62, info=14))
    _assert_at(cover, 49)
    assert cover._motion.position == resting


async def test_refused_open_settles_a_closing_run_on_the_sill(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The run the refused open was to replace was closing: its level 0 closes the slats."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.5), lock_tracking=True)
    cover.handle_event(_parse_event("*2*2*55##"))
    clock.now += 0.5
    await cover.async_open_cover()
    cover.handle_event(_level(0, info=14))
    assert cover._motion.position == MotionPosition(0.0, 0.0)
    assert cover.is_closed is True


# ── The earlier run goes on ─────────────────────────────────────────────────


@pytest.mark.parametrize("failure", ["write", "scope", "refused_moving"])
async def test_continuing_run_gets_its_timers_back(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], failure: str
) -> None:
    """The opening run that a failed close did not stop still ends by itself, on time."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0), lock_tracking=True)
    start = _run_up(cover, clock)
    clock.now = start + 5.0
    if failure == "scope":
        cover._begin_run("close")
        cover._abort_motion()
    else:
        await cover.async_close_cover()
        if failure == "write":
            await _write(cover, clock, OSError("not delivered"))
        else:
            cover.handle_event(_level(0, status=11, info=14))
    assert cover._stop_task is None or cover._stop_task.done() or failure == "write"
    await asyncio.sleep(0)
    assert cover.is_opening is True
    assert cover.is_closing is False
    assert cover._move_confirmed is True
    assert cover._attr_is_closed is False
    assert cover._motion.anchor == cover._run_started_at == cover._move_start_time == start
    assert cover._wall_settle_unsub is not None
    assert cover._live_refresh_unsub is not None

    with patch("custom_components.myhome.cover.async_call_later") as later:
        cover._arm_wall_settle(True)
    delay, job = later.call_args.args[1:]
    assert delay == pytest.approx(20.19 + END_SETTLE_MARGIN - 5.0)
    clock.now += delay
    job.target(None)
    _assert_at(cover, 100)


async def test_run_from_an_unknown_height_goes_on_after_a_failed_reversal(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Its height stays unknown, its end does not."""
    cover = _calibrated(hass, covers, None, lock_tracking=True)
    _run_up(cover, clock)
    clock.now += 5.0
    await cover.async_close_cover()
    await _write(cover, clock, OSError("not delivered"))
    await asyncio.sleep(0)
    assert cover.is_opening is True
    assert cover.current_cover_position is None
    assert cover._wall_settle_unsub is not None


async def test_probe_on_a_locked_actuator_stops_the_earlier_run(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A lock found by the probe halts the motor like one that arrives by itself."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    cover._actuator_locked = True
    clock.now += 0.1
    height = cover.current_cover_position
    assert height is not None
    with pytest.raises(_MoveSuperseded):
        await cover._verify_unconfirmed_p2p_move(
            cover._run_generation, cover._motor_started, clock.now
        )
    _assert_at(cover, height)


async def test_empty_probe_ends_the_run_a_reversal_was_to_replace(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """An unanswered probe leaves nothing running: neither the close nor the opening run."""
    cover = await _reverse_unconfirmed(hass, clock, covers)
    clock.now += ECHO_WINDOW + 0.1
    height = cover.current_cover_position
    assert height is not None
    reply: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    reply.set_result(clock.now)
    cover._gateway_handler.send_status_request = AsyncMock(  # type: ignore[method-assign]
        return_value=reply
    )
    with pytest.raises(_MoveSuperseded):
        await cover._verify_unconfirmed_p2p_move(
            cover._run_generation, cover._motor_started, clock.now
        )
    _assert_at(cover, height)
    assert cover._move_confirmed is False
    assert cover._actuation_unconfirmed is True
    assert cover._relay_hold_until is None
    assert cover._wall_settle_unsub is None
    clock.now += 30.0
    _assert_at(cover, height)


async def test_empty_probe_drops_the_clock_of_an_unstarted_command(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Without lock tracking an unanswered probe leaves the cover where it was."""
    resting = MotionPosition.at_height(0.49)
    cover = _calibrated(hass, covers, resting)
    await cover.async_open_cover()
    await _write(cover, clock)
    assert cover._motion.anchor is not None
    clock.now += ECHO_WINDOW + 0.1
    reply: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    reply.set_result(clock.now)
    cover._gateway_handler.send_status_request = AsyncMock(  # type: ignore[method-assign]
        return_value=reply
    )
    with pytest.raises(_MoveSuperseded):
        await cover._verify_unconfirmed_p2p_move(
            cover._run_generation, cover._motor_started, clock.now
        )
    _assert_at(cover, 49)
    assert cover._motion.position == resting


# ── A profile assigned to a cover with a linear estimate ────────────────────


def _reassigned(
    hass: HomeAssistant, covers: list[MyHOMECover], *, slat_tilt: bool = False
) -> MyHOMECover:
    gateway = _FakeGateway("MyHomeServer1")
    cover = _build_timed_cover(hass, gateway, where="55", position=49, slat_tilt=slat_tilt)
    covers.append(cover)
    cover.async_apply_cover_profile(PROFILE)
    return cover


async def test_profile_assignment_drops_the_linear_height(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """49 % of a linear estimate is no height of the new model, and must not hide a real one."""
    cover = _reassigned(hass, covers)
    assert cover.current_cover_position is None
    assert cover._attr_current_cover_position is None
    assert cover._start_position is None
    await cover.async_open_cover()
    await _write(cover, clock)
    clock.now += 0.1
    cover.handle_event(_level(100))
    clock.now += ECHO_WINDOW
    cover._apply_echo_window_stop()
    _assert_at(cover, 100)


async def test_slat_pulse_after_profile_assignment_survives_the_first_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The first level of an unknown height is no external move, even beside a stale one."""
    cover = _reassigned(hass, covers, slat_tilt=True)
    cover._attr_current_cover_position = 49
    cover._is_tilting = True
    cover._tilt_direction = "open"
    cover.handle_event(_parse_event(STOP_LEVEL))
    assert cover._is_tilting is True
    assert cover._motion.position == MotionPosition.at_height(0.62)
    assert cover.current_cover_position == cover._attr_current_cover_position == 62


@pytest.mark.parametrize(
    ("position", "reference", "level", "saved_tilt", "tilt"),
    [
        (MotionPosition(0.49, 1.0), 62, 55, 100, 0),  # down, although above 49 %
        (MotionPosition(0.49, 1.0), 62, 49, 100, 0),  # down, although equal to 49 %
        (MotionPosition(0.49, 1.0), 30, 49, 0, 100),  # up
        (MotionPosition(0.0, 0.5), 9, 0, 100, 0),  # down onto the sill
        # Within the tolerance nothing moved, also where an end is confirmed.
        (MotionPosition(1.0, 1.0), 99, 100, 40, 40),
        (MotionPosition(0.0, 0.0), 1, 0, 40, 40),
        (MotionPosition(0.49, 1.0), 62, 63, 40, 40),
    ],
)
async def test_missed_movement_turns_the_slats_the_way_the_level_went(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    position: MotionPosition,
    reference: int,
    level: int,
    saved_tilt: int,
    tilt: int,
) -> None:
    """A level is compared with a level, never with the model's height."""
    cover = _calibrated(hass, covers, position, slat_tilt=True)
    cover._attr_current_cover_tilt_position = saved_tilt
    cover._last_dim10_level = reference
    cover.handle_event(_level(level))
    assert cover.current_cover_tilt_position == tilt


@pytest.mark.parametrize("state", [STATE_OPEN, STATE_UNAVAILABLE])
@pytest.mark.parametrize("sweep_first", [False, True])
@pytest.mark.parametrize(
    ("extra", "level", "saved_tilt", "height", "tilt"),
    [
        ({"last_dim10_level": 62}, 55, 100, 55, 0),
        ({"last_dim10_level": 62}, 55, 0, 55, 0),
        ({"last_dim10_level": 62}, 49, 100, 49, 0),
        ({"last_dim10_level": 30}, 49, 0, 49, 100),
        ({"last_dim10_level": 62}, 62, 40, 49, 40),
        ({"last_dim10_level": 62}, 63, 40, 49, 40),
        ({"last_dim10_level": 99}, 100, 40, 100, 40),
        ({}, 62, 40, 49, 40),
        ({}, 100, 40, 100, 100),  # no level saved: an end tells the way from the height
    ],
)
async def test_restart_turns_the_slats_only_for_a_missed_movement(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    extra: dict[str, Any],
    level: int,
    saved_tilt: int,
    height: int,
    tilt: int,
    sweep_first: bool,
    state: str,
) -> None:
    """The saved tilt survives a sweep that repeats the saved level, before or after it."""
    cover = _calibrated(hass, covers, None, slat_tilt=True)
    record = _record(MotionPosition(0.49, 1.0), position=49, tilt=saved_tilt, **extra)
    cover.async_get_last_extra_data = AsyncMock(return_value=record)  # type: ignore[method-assign]
    attributes = (
        {"current_position": 49, "current_tilt_position": saved_tilt} if state == STATE_OPEN else {}
    )
    if sweep_first:
        cover.handle_event(_level(level))
    await cover.async_restore_last_state(SimpleNamespace(state=state, attributes=attributes))
    if not sweep_first:
        assert cover.current_cover_tilt_position == saved_tilt
        cover.handle_event(_level(level))
    _assert_at(cover, height)
    assert cover.current_cover_tilt_position == tilt


async def test_linear_blind_ignores_the_level_of_a_removed_profile(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Without the profile the slats follow the shown height again (#868)."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), slat_tilt=True)
    cover.handle_event(_parse_event(STOP_LEVEL))
    cover.async_apply_cover_profile(None)
    assert cover._motion.model is None
    cover._attr_current_cover_position = cover._start_position = 49
    cover._attr_current_cover_tilt_position = 0
    cover.handle_event(_level(55))
    assert cover.current_cover_position == 55
    assert cover.current_cover_tilt_position == 100


# ── Venetian blinds with a panel profile ────────────────────────────────────


async def test_slat_pulse_is_not_taken_over_by_the_actuators_own_scale(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """During a slat pulse at 49 % the repeated 62 is no external move; a real end still is."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), slat_tilt=True)
    cover._attr_current_cover_tilt_position = 0
    await cover.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
    cover._gateway_handler.deliveries[-1][1].set_result(clock.now)  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    clock.now += 0.1
    cover.handle_event(_parse_event(UP_PLAIN))
    assert cover._is_tilting is True

    clock.now += 0.05
    cover.handle_event(_parse_event(STOP_LEVEL))
    assert cover._is_tilting is True
    assert cover.current_cover_position == 49
    assert cover._attr_current_cover_position == 49

    clock.now += 0.05
    cover.handle_event(_parse_event("*#2*55*10*10*0*001*0##"))
    assert cover._is_tilting is False
    _assert_at(cover, 0)


async def test_slat_pulse_teaches_an_unknown_height_to_the_model(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A level during a slat pulse reaches the model too when there is no height yet."""
    cover = _calibrated(hass, covers, None, slat_tilt=True)
    cover._is_tilting = True
    cover._tilt_direction = "open"
    cover.handle_event(_parse_event(STOP_LEVEL))
    assert cover._is_tilting is True
    assert cover._motion.position == MotionPosition.at_height(0.62)
    assert cover.current_cover_position == cover._attr_current_cover_position == 62
    assert cover._position_drift_bound is None


# ── Movements during, before and after a slat pulse ─────────────────────────

_GATEWAYS = ["MH201", "MH202", "MyHomeServer1"]


def _blind(
    hass: HomeAssistant,
    covers: list[MyHOMECover],
    gateway: str,
    *,
    tilt: int | None,
    reference: int | None = 62,
) -> MyHOMECover:
    """A Venetian blind at 49 %, 2 s of slats, whose actuator reported ``reference`` there."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), slat_tilt=True)
    cover._gateway_handler.model = gateway
    # MH201 and MH202 write the direction only; the others stop the actuator first.
    cover._gateway_handler.emits_cover_pre_move_stop = gateway == "MyHomeServer1"  # type: ignore[misc]
    cover._slat_time = 2.0
    if reference is not None:
        cover.handle_event(_level(reference))
    cover._attr_current_cover_tilt_position = tilt
    return cover


async def _turn_slats(
    cover: MyHOMECover,
    clock: _Clock,
    target: int | None,
    *,
    wait: float = 5.0,
    pre_move: int = 62,
    start: bool = True,
) -> None:
    """Start a slat pulse and relay what the gateway relays up to the motor start."""
    clock.now += wait
    if target is None:
        await cover.async_open_cover_tilt()
    else:
        await cover.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: target})
    opening = cover._tilt_direction == "open"
    await _write(cover, clock)
    if cover._gateway_emits_pre_move_stop():
        cover.handle_event(_parse_event("*2*1000#0*55##"))
        cover.handle_event(_level(pre_move))
        cover.handle_event(_parse_event(STOP_PLAIN))
        cover.handle_event(_parse_event(f"*2*1000#{1 if opening else 2}*55##"))
    if start:
        cover.handle_event(_parse_event(f"*2*{1 if opening else 2}*55##"))
        assert cover._move_confirmed is True
    assert cover._is_tilting is True


async def _stop_slats(cover: MyHOMECover, clock: _Clock, how: str, level: int) -> None:
    """End the pulse and report ``level`` before, with, just after or long after the stop."""
    if how == "in_flight":
        await cover.async_stop_cover()
        clock.now += 0.02
    elif how in ("companion", "late"):
        await cover.async_stop_cover()
        await _write(cover, clock)
        clock.now += 0.05
        if how == "late":
            cover.handle_event(_parse_event(STOP_PLAIN))
            clock.now += 1.75
    cover.handle_event(_level(level))
    if how != "late":
        clock.now += 0.013
        cover.handle_event(_parse_event(STOP_PLAIN))


@pytest.mark.parametrize("gateway", _GATEWAYS)
@pytest.mark.parametrize("level", [20, 55])
async def test_level_jump_during_a_slat_pulse_is_another_movement(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], gateway: str, level: int
) -> None:
    """#868: 62 -> 55 under an opening pulse went down, although 55 is above the shown 49 %."""
    cover = _blind(hass, covers, gateway, tilt=0)
    await _turn_slats(cover, clock, 50)
    clock.now += 0.5
    with patch.object(cover, "_publish_state") as publish:
        cover.handle_event(_level(level))
    publish.assert_called()
    assert cover._is_tilting is False
    assert cover._stop_task is None
    _assert_at(cover, level)
    assert cover.current_cover_tilt_position == 0
    clock.now += 0.013
    cover.handle_event(_parse_event(STOP_PLAIN))
    clock.now += 30.0
    cover.handle_event(_level(level))
    _assert_at(cover, level)
    assert cover.current_cover_tilt_position == 0


@pytest.mark.parametrize(
    ("tilt", "reference", "level", "expected"),
    [
        (0, 62, 0, 0),
        (100, 62, 100, 100),
        (0, 96, 100, 25),
        (100, 4, 0, 75),
        (0, 1, 0, 25),
        (100, 99, 100, 75),
    ],
)
async def test_pre_move_pulse_claims_only_its_own_end_level(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    tilt: int,
    reference: int,
    level: int,
    expected: int,
) -> None:
    """A second stopped level ends the pulse. Only an unexplained jump turns the slats."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=tilt, reference=reference)
    await _turn_slats(cover, clock, 50, pre_move=reference)
    clock.now += 0.5
    seq = cover._tilt_request_seq
    cover.handle_event(_level(level))
    _assert_at(cover, level)
    assert cover.current_cover_tilt_position == expected
    assert cover._last_dim10_level == level
    assert cover._pulse_levels is None and cover._pulse_ended_at is None
    assert (cover._tilt_request_seq != seq) is (expected == level)
    assert cover._stop_pair_seen == {"dim10"}
    clock.now += 0.013
    cover.handle_event(_parse_event(STOP_PLAIN))
    assert cover._stop_pair_until is None
    clock.now += 0.1
    cover.handle_event(_level(20 if level == 0 else 80))
    assert cover.current_cover_tilt_position == 100 - level


@pytest.mark.parametrize(
    ("height", "tilt", "level", "expected"),
    [(0.49, 0, 0, 0), (0.49, 100, 100, 100), (0.0, 0, 0, 25)],
)
async def test_pulse_with_unknown_pre_move_level_uses_height_only_at_an_end(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    height: float,
    tilt: int,
    level: int,
    expected: int,
) -> None:
    """Without a reference, a distant end proves travel but the end we started at does not."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=tilt, reference=None)
    _rest_at(cover, MotionPosition.at_height(height))
    await _turn_slats(cover, clock, 50, pre_move=255)
    clock.now += 0.5
    seq = cover._tilt_request_seq
    assert cover._pre_run_dim10_level is None
    cover.handle_event(_level(level))
    _assert_at(cover, level)
    assert cover.current_cover_tilt_position == expected
    assert cover._last_dim10_level == level
    assert cover._pulse_ended_at is None
    assert (cover._tilt_request_seq != seq) is (height != 0)


@pytest.mark.parametrize(("tilt", "level"), [(0, 100), (100, 0)])
async def test_unconfirmed_pulse_yields_to_an_end_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], tilt: int, level: int
) -> None:
    """A distinct end after the pre-move level can interrupt a pulse before its start echo."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=tilt)
    await _turn_slats(cover, clock, 50, start=False)
    clock.now += 0.5
    cover.handle_event(_level(level))
    _assert_at(cover, level)
    assert cover.current_cover_tilt_position == level
    assert cover._last_dim10_level == level
    assert cover._pulse_ended_at is None and cover._stop_task is None


async def test_unfinished_homing_pulse_at_its_own_end_keeps_unknown_tilt(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The actuator can count down to 0 before the slats finish homing."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=None, reference=4)
    _rest_at(cover, MotionPosition.at_height(0.05))
    cover._tilt_geometry = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    await _turn_slats(cover, clock, None, pre_move=4)
    assert cover._tilt_direction == "close" and cover._tilt_target_position == 0
    clock.now += 0.8
    seq = cover._tilt_request_seq
    cover.handle_event(_level(0))
    _assert_at(cover, 0)
    assert cover.current_cover_tilt_position is None
    assert cover._tilt_request_seq == seq
    assert cover._pulse_ended_at is None


async def test_pulse_at_unknown_height_adopts_its_level_without_turning_slats(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The pre-move level is enough to recognize the pulse even without a modeled height."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=0, reference=None)
    _rest_at(cover, None)
    await _turn_slats(cover, clock, 50, pre_move=62)
    clock.now += 0.8
    seq = cover._tilt_request_seq
    cover.handle_event(_level(66))
    _assert_at(cover, 66)
    assert cover.current_cover_tilt_position == 40
    assert cover._tilt_request_seq == seq
    assert cover._pulse_ended_at is None


@pytest.mark.parametrize("gateway", _GATEWAYS)
@pytest.mark.parametrize("how", ["in_flight", "companion", "late"])
@pytest.mark.parametrize(("level", "tilt"), [(20, 0), (55, 0), (90, 100)])
async def test_level_jump_after_the_pulses_own_stop_is_another_movement(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    gateway: str,
    how: str,
    level: int,
    tilt: int,
) -> None:
    """The first level after a pulse is not its own when it cannot have gone that far."""
    cover = _blind(hass, covers, gateway, tilt=0)
    await _turn_slats(cover, clock, 50)
    clock.now += 1.0
    shown: list[int | None] = []
    with patch.object(
        cover, "_publish_state", side_effect=lambda: shown.append(cover.current_cover_position)
    ):
        await _stop_slats(cover, clock, how, level)
    assert level in shown  # published with that level, not by a later frame
    _assert_at(cover, level)
    assert cover.current_cover_tilt_position == tilt
    assert cover._last_dim10_level == level
    assert cover._stop_pair_until is None


@pytest.mark.parametrize("reference", [62, None])
@pytest.mark.parametrize("start", [False, True])
async def test_level_jump_after_the_pre_move_level_is_another_movement(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], reference: int | None, start: bool
) -> None:
    """The level of the pre-move stop is a reference too, when there is no other."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=0, reference=reference)
    await _turn_slats(cover, clock, 50, start=start)
    clock.now += 0.3
    cover.handle_event(_level(20))
    assert cover._is_tilting is False
    _assert_at(cover, 20)
    assert cover._last_dim10_level == 20


@pytest.mark.parametrize("gateway", _GATEWAYS)
@pytest.mark.parametrize("how", ["wall", "in_flight", "companion", "late"])
@pytest.mark.parametrize(
    ("tilt", "target", "seconds", "level"),
    [(0, 50, 1.0, 67), (0, 100, 2.0, 71), (100, 0, 2.0, 53), (0, 20, 0.4, 62)],
)
async def test_slat_pulses_own_travel_keeps_the_calibrated_height(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    gateway: str,
    how: str,
    tilt: int,
    target: int,
    seconds: float,
    level: int,
) -> None:
    """The actuator counts the pulse as travel: 1 s of 21.2 s is 5 %, whoever stops it."""
    cover = _blind(hass, covers, gateway, tilt=tilt)
    await _turn_slats(cover, clock, target)
    clock.now += seconds
    await _stop_slats(cover, clock, how, level)
    assert cover._is_tilting is False
    _assert_at(cover, 49)
    assert cover.current_cover_tilt_position == pytest.approx(target, abs=2)
    clock.now += 30.0
    for repeated in (level, level + 1):
        cover.handle_event(_level(repeated))
        _assert_at(cover, 49)
    assert cover.current_cover_tilt_position == pytest.approx(target, abs=2)


@pytest.mark.parametrize("gateway", _GATEWAYS)
@pytest.mark.parametrize(
    ("tilt", "first", "second", "between", "after"),
    [(0, 100, 0, 68, 63), (100, 0, 100, 56, 61)],
    ids=["open_then_close", "close_then_open"],
)
async def test_reversed_slat_pulse_starts_from_the_level_of_the_first(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    gateway: str,
    tilt: int,
    first: int,
    second: int,
    between: int,
    after: int,
) -> None:
    """The first pulse's level comes under the second: no movement, and its new reference."""
    cover = _blind(hass, covers, gateway, tilt=tilt)
    await _turn_slats(cover, clock, first)
    await _turn_slats(cover, clock, second, wait=1.2, pre_move=between)
    if gateway != "MyHomeServer1":
        cover.handle_event(_level(between))
    assert cover._is_tilting is True
    assert cover._stop_task is not None
    assert cover.current_cover_position == 49
    clock.now += 1.0
    await _stop_slats(cover, clock, "companion", after)
    _assert_at(cover, 49)
    clock.now += 30.0
    cover.handle_event(_level(after))
    _assert_at(cover, 49)


async def test_jump_under_a_reversed_slat_pulse_is_not_the_first_pulses_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Once the first, closing pulse has reported its level, a drop is another movement."""
    cover = _blind(hass, covers, "MH201", tilt=100)
    await _turn_slats(cover, clock, 0)
    await _turn_slats(cover, clock, 100, wait=1.2)
    cover.handle_event(_level(56))
    clock.now += 0.2
    cover.handle_event(_level(20))
    assert cover._is_tilting is False
    _assert_at(cover, 20)
    assert cover.current_cover_tilt_position == 0


@pytest.mark.parametrize(("level", "tilt"), [(30, 0), (90, 100)])
async def test_movement_found_before_the_motor_starts_keeps_the_pulses_stop(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], level: int, tilt: int
) -> None:
    """A pre-move level of a gateway not known to send one: the motor still needs its STOP."""
    cover = _blind(hass, covers, "MH201", tilt=50)
    await _turn_slats(cover, clock, 100, start=False)
    cover.handle_event(_level(level))
    assert cover._is_tilting is True
    assert cover._stop_task is not None
    assert cover.current_cover_position == cover._start_position == level
    assert cover.current_cover_tilt_position == tilt
    cover.handle_event(_parse_event(UP_PLAIN))
    clock.now += 0.5
    await _stop_slats(cover, clock, "companion", level + 2)
    assert cover.current_cover_position == level
    assert cover.current_cover_tilt_position == pytest.approx(min(tilt + 25, 100), abs=2)


async def test_movement_missed_before_a_slat_pulse_is_found_at_its_end(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The pre-move stop reports 30 instead of 62; the pulse keeps its STOP and ends at 35."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=0)
    await _turn_slats(cover, clock, 50, pre_move=30)
    assert cover._stop_task is not None
    clock.now += 1.0
    await _stop_slats(cover, clock, "companion", 35)
    _assert_at(cover, 35)


@pytest.mark.parametrize("how", ["wall", "in_flight", "companion", "late"])
async def test_slat_pulse_without_a_motor_start_keeps_the_calibrated_height(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], how: str
) -> None:
    """Only its pre-move stop was relayed: the motor may have run, no further than its time."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=0)
    await _turn_slats(cover, clock, 50, start=False)
    clock.now += 1.0
    await _stop_slats(cover, clock, how, 67)
    _assert_at(cover, 49)
    clock.now += 30.0
    cover.handle_event(_level(67))
    _assert_at(cover, 49)
    cover.handle_event(_level(20))
    _assert_at(cover, 20)


async def test_poll_reply_never_ends_a_slat_pulse(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """It may be older than the pulse; the level is judged again at the end."""
    cover = _blind(hass, covers, "MH201", tilt=0)
    await _turn_slats(cover, clock, 50)
    clock.now += 0.2
    with patch.object(cover, "_is_from_cover_poll", return_value=True):
        cover.handle_event(_level(20))
    assert cover._is_tilting is True
    assert cover._stop_task is not None
    assert cover.current_cover_position == 49
    clock.now += 0.8
    await _stop_slats(cover, clock, "companion", 22)
    _assert_at(cover, 22)


@pytest.mark.parametrize("profile", [True, False], ids=["slat_roll", "linear"])
@pytest.mark.parametrize("level", [100, 20, 0])
async def test_level_that_ends_a_slat_pulse_closes_its_stop_pair(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], profile: bool, level: int
) -> None:
    """After level and *2*0*55## the pair is complete: the next level is a new one."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=0)
    if not profile:
        cover.async_apply_cover_profile(None)
        cover._attr_current_cover_position = cover._start_position = 62
    await _turn_slats(cover, clock, 50)
    clock.now += 0.3
    cover.handle_event(_parse_event(STOP_LEVEL))
    assert cover._is_tilting is False
    assert cover._stop_pair_seen == {"dim10"}
    clock.now += 0.013
    cover.handle_event(_parse_event(STOP_PLAIN))
    assert cover._stop_pair_until is None
    clock.now += 0.2
    cover.handle_event(_level(level))
    assert cover.current_cover_position == cover._attr_current_cover_position == level


async def test_level_that_ends_an_advanced_blinds_pulse_arms_no_stop_pair(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A native cover follows every level: it has no pair to complete."""
    cover = _build_timed_cover(
        hass, _FakeGateway("MyHomeServer1"), where="55", position=62, advanced=True, slat_tilt=True
    )
    covers.append(cover)
    cover._attr_current_cover_tilt_position = 0
    await _turn_slats(cover, clock, 100)
    clock.now += 0.3
    cover.handle_event(_level(62))
    assert cover._is_tilting is False
    assert cover._stop_pair_until is None
    clock.now += 0.2
    cover.handle_event(_level(20))
    assert cover.current_cover_position == 20


# ── A command that came to nothing after a movement nobody saw ──────────────


async def _open_unexecuted(cover: MyHOMECover, clock: _Clock, path: str, level: int) -> None:
    """Ask for a run the motor never makes and report ``level`` on one of the three paths."""
    if path == "probe":

        async def reply(_command: object) -> asyncio.Future[float]:
            cover.handle_event(_level(level))
            done: asyncio.Future[float] = asyncio.get_running_loop().create_future()
            done.set_result(clock.now)
            return done

        cover._gateway_handler.send_status_request = reply  # type: ignore[method-assign, assignment]
    await cover.async_open_cover()
    await _write(cover, clock)
    if path == "refused":
        clock.now += 0.1
        cover.handle_event(_level(level, info=14))
    elif path == "echo_stop":
        clock.now += 0.1
        cover.handle_event(_level(level))
        clock.now += ECHO_WINDOW
        cover._apply_echo_window_stop()
    else:
        clock.now += ECHO_WINDOW + 0.1
        with pytest.raises(_MoveSuperseded):
            await cover._verify_unconfirmed_p2p_move(
                cover._run_generation, cover._motor_started, clock.now
            )


@pytest.mark.parametrize("path", ["refused", "probe", "echo_stop"])
@pytest.mark.parametrize(("level", "tilt"), [(30, 0), (90, 100), (62, 40), (64, 40)])
async def test_unexecuted_open_finds_an_earlier_movement_at_once(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], path: str, level: int, tilt: int
) -> None:
    """Nothing asks again. The slats turned with that movement, never with the open itself."""
    cover = _calibrated(
        hass, covers, MotionPosition.at_height(0.49), slat_tilt=True, lock_tracking=True
    )
    cover.handle_event(_parse_event(STOP_LEVEL))
    cover._attr_current_cover_tilt_position = 40
    shown: list[int | None] = []
    with patch.object(
        cover, "_publish_state", side_effect=lambda: shown.append(cover.current_cover_position)
    ):
        await _open_unexecuted(cover, clock, path, level)
    height = 49 if abs(level - 62) <= 2 else level
    assert shown[-1] == height
    _assert_at(cover, height)
    assert cover.current_cover_tilt_position == tilt
    assert cover._last_dim10_level == (62 if height == 49 else level)
    assert cover._position_drift_bound is None
    assert cover._ran_since_start is False
    assert cover._last_run == {}
    assert cover._actuation_unconfirmed is (path == "probe")


@pytest.mark.parametrize("path", ["refused", "unconfirmed", "echo_stop"])
@pytest.mark.parametrize(
    ("reference", "level", "slats"), [(9, 0, 0.0), (9, 9, 0.5), (0, 0, 0.5), (None, 0, 0.5)]
)
async def test_unexecuted_close_closes_slats_on_the_sill_only_for_a_changed_level(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    path: str,
    reference: int | None,
    level: int,
    slats: float,
) -> None:
    """9 -> 0 is the way down onto the sill; an unchanged 0 says nothing of the slats."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.5), lock_tracking=True)
    cover._last_dim10_level = reference
    await cover.async_close_cover()
    await _write(cover, clock)
    clock.now += ECHO_WINDOW + 0.1 if path == "unconfirmed" else 0.1
    cover.handle_event(_level(level, info=14 if path == "refused" else 0))
    if path == "echo_stop":
        clock.now += ECHO_WINDOW
        cover._apply_echo_window_stop()
    assert cover._motion.position == MotionPosition(0.0, slats)
    assert cover.is_closed is (slats == 0)
    assert cover._actuation_unconfirmed is (path == "unconfirmed")


async def test_echo_window_stop_of_a_linear_cover_ignores_a_removed_profiles_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """#1043: without the profile a stop echo never moves a known position."""
    cover = _calibrated(
        hass, covers, MotionPosition.at_height(0.49), slat_tilt=True, lock_tracking=True
    )
    cover.handle_event(_parse_event(STOP_LEVEL))
    cover.async_apply_cover_profile(None)
    cover._attr_current_cover_position = cover._start_position = 49
    cover._attr_current_cover_tilt_position = 40
    await _open_unexecuted(cover, clock, "echo_stop", 30)
    assert cover.current_cover_position == cover._start_position == 49
    assert cover.current_cover_tilt_position == 40


async def test_position_forgotten_by_a_calibration_leaves_no_level_behind(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """No height, no level that goes with it: the next one is only learned."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), slat_tilt=True)
    cover.handle_event(_parse_event(STOP_LEVEL))
    cover._attr_current_cover_tilt_position = 100
    cover._pre_run_dim10_level = 62
    cover._pulse_levels = (62, 60.0, 64.0)
    GeometryCalibrationSession._forget_position(SimpleNamespace(cover=cover))  # type: ignore[arg-type]
    assert cover.current_cover_position is None
    assert cover._attr_current_cover_position is None
    assert cover._start_position is None
    assert cover._last_dim10_level is None
    assert cover._pre_run_dim10_level is None
    assert cover._pulse_levels is None
    cover.handle_event(_level(30))
    _assert_at(cover, 30)
    assert cover.current_cover_tilt_position == 100


@pytest.mark.parametrize("how", ["dim10_first", "plain_first", "late"])
async def test_level_jump_right_after_the_pulses_own_level_turns_the_slats(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], how: str
) -> None:
    """A pulse claims one level: the next one is another movement, also within the echo window."""
    cover = _blind(hass, covers, "MyHomeServer1", tilt=100)
    await _turn_slats(cover, clock, 50)
    clock.now += 1.0
    await cover.async_stop_cover()
    await _write(cover, clock)
    if how == "late":
        cover._clear_stop_pair()
    frames = [_level(57), _parse_event(STOP_PLAIN)]
    for frame in reversed(frames) if how == "plain_first" else frames:
        clock.now += 0.02
        cover.handle_event(frame)
    _assert_at(cover, 49)
    assert cover.current_cover_tilt_position == 50
    assert cover._last_dim10_level == 57
    assert cover._pulse_ended_at is None

    clock.now += 0.5
    cover.handle_event(_level(20))
    _assert_at(cover, 20)
    assert cover.current_cover_tilt_position == 0


async def test_quick_taps_at_an_end_keep_the_last_pulses_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The level 0 of the first pulse comes under the next one, and is only where that starts."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0), slat_tilt=True)
    cover._gateway_handler.model = "MH202"
    cover._gateway_handler.emits_cover_pre_move_stop = False  # type: ignore[misc]
    cover._slat_time = 1.4
    cover._attr_current_cover_tilt_position = 0
    cover.handle_event(_level(0))
    await cover.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 100})
    await _write(cover, clock)
    clock.now += 0.18
    cover.handle_event(_parse_event(UP_PLAIN))
    clock.now += 0.02
    await cover.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 14})  # already there: a stop
    await _write(cover, clock)
    await cover.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 80})
    cover.handle_event(_level(0))
    await _write(cover, clock)
    clock.now += 0.18
    cover.handle_event(_parse_event(UP_PLAIN))
    assert cover._is_tilting is True
    clock.now += 1.1
    await cover.async_stop_cover()
    await _write(cover, clock)
    for frame in (_level(6), _parse_event(STOP_PLAIN)):
        clock.now += 0.02
        cover.handle_event(frame)
    tilt = cover.current_cover_tilt_position
    assert tilt is not None and 0 < tilt < 100
    assert cover._last_dim10_level == 6

    clock.now += 30.0
    cover.handle_event(_level(6))
    _assert_at(cover, 0)
    assert cover.is_closed is True
    assert cover.current_cover_tilt_position == tilt


# ── Plain stops during the restore ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("position", "extra", "level", "expected", "tilt"),
    [
        (MotionPosition(0.49, 1.0), {"last_dim10_level": 62}, 62, MotionPosition(0.49, 1.0), 40),
        (MotionPosition(0.0, 0.5), {"last_dim10_level": 9}, 9, MotionPosition(0.0, 0.5), 40),
        (MotionPosition(0.62, 1.0), {"last_dim10_level": 62}, 55, MotionPosition(0.55, 1.0), 0),
        # A gateway without Dimension 10 (F455) relays the plain status alone.
        (MotionPosition(0.49, 1.0), {}, None, MotionPosition(0.49, 1.0), 40),
    ],
)
async def test_plain_status_during_the_restore_does_not_abort_it(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    position: MotionPosition,
    extra: dict[str, Any],
    level: int | None,
    expected: MotionPosition,
    tilt: int,
) -> None:
    """The sweep's *2*0*55## for a cover at rest is no run that ended while the record was read."""
    cover = _calibrated(hass, covers, None, slat_tilt=True)
    record = _record(position, tilt=40, **extra)

    async def read() -> RestoredExtraData:
        if level is not None:
            cover.handle_event(_level(level))
        cover.handle_event(_parse_event(STOP_PLAIN))
        return record

    cover.async_get_last_extra_data = read  # type: ignore[method-assign]
    await cover.async_restore_last_state(
        SimpleNamespace(state=STATE_OPEN, attributes={"current_tilt_position": 40})
    )
    assert cover._motion.position == expected
    _assert_at(cover, round(expected.height * 100))
    assert cover.current_cover_tilt_position == tilt
    assert cover._last_dim10_level == level


async def test_real_stop_during_the_restore_still_wins(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A run that starts and ends while the record is read is newer than the record."""
    cover = _calibrated(hass, covers, None)

    async def read() -> RestoredExtraData:
        cover.handle_event(_parse_event("*2*2*55##"))
        clock.now += 20.0
        cover.handle_event(_parse_event(STOP_PLAIN))
        return _record(MotionPosition(0.49, 1.0))

    cover.async_get_last_extra_data = read  # type: ignore[method-assign]
    await cover.async_restore_last_state(SimpleNamespace(state=STATE_OPEN, attributes={}))
    _assert_at(cover, 0)


# ── The actuator's own limit stop ───────────────────────────────────────────


async def _full_run(cover: MyHOMECover, clock: _Clock, opening: bool, how: str) -> float:
    """Start a full run and return the motor seconds the model needs to its end."""
    position = cover._motion.position
    if how == "ha":
        await (cover.async_open_cover() if opening else cover.async_close_cover())
        await _write(cover, clock)
    cover.handle_event(_parse_event(UP_PLAIN if opening else "*2*2*55##"))
    assert position is not None
    return MODEL.duration(position, MotionPosition.at_height(1 if opening else 0), opening=opening)


@pytest.mark.parametrize("how", ["ha", "wall"])
@pytest.mark.parametrize(
    ("start", "opening"), [(1.0, False), (0.15, False), (0.0, True), (0.8, True)]
)
@pytest.mark.parametrize("early", [0.45, 0.023, -0.3])
async def test_plain_limit_stop_ends_a_full_run_at_its_end(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    how: str,
    start: float,
    opening: bool,
    early: float,
) -> None:
    """MyHomeServer1 and F461 drop the drifted 102 / 252: the plain stop has to be enough."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(start))
    cover._position_drift_bound = 3.0
    clock.now += await _full_run(cover, clock, opening, how) - early
    cover.handle_event(_parse_event(STOP_PLAIN))
    end = 100 if opening else 0
    _assert_at(cover, end)
    assert cover._motion.position == MotionPosition.at_height(end / 100)
    assert cover.is_closed is not opening
    assert cover._last_dim10_level == end
    assert cover._position_drift_bound == 0.0


@pytest.mark.parametrize("stop", ["early", "scope", "translation", "level", "partial", "home_assistant"])
async def test_commanded_stop_near_the_end_is_no_limit_stop(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], stop: str
) -> None:
    """Only a full run's own plain stop within the tolerance closes the slats."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.15))
    if stop == "partial":
        await cover.async_set_cover_position(**{ATTR_POSITION: 1})
        await _write(cover, clock)
        cover.handle_event(_parse_event("*2*2*55##"))
        clock.now += MODEL.duration(
            MotionPosition.at_height(0.15), MotionPosition(0.0, 0.05), opening=False
        )
    else:
        clock.now += await _full_run(cover, clock, False, "wall") - (0.6 if stop == "early" else 0.2)
    if stop == "home_assistant":
        await cover.async_stop_cover()
        await _write(cover, clock)
    frame = {"scope": "*2*0*0##", "translation": "*2*1000#0*55##", "level": "*#2*55*10*10*9*001*0##"}
    cover.handle_event(_parse_event(frame.get(stop, STOP_PLAIN)))
    _assert_at(cover, 0)
    assert cover._motion.position is not None and cover._motion.position.slats > 0
    assert cover.is_closed is False
    assert cover._last_dim10_level == (9 if stop == "level" else None)


@pytest.mark.parametrize("frame", [STOP_PLAIN, "*#2*55*10*10*99*001*0##"])
async def test_short_wall_run_that_starts_near_the_end_is_not_snapped_to_it(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], frame: str
) -> None:
    """0.3 s of the 0.7 s left at 96 %: the tolerance must not be most of the run."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.96))
    await _full_run(cover, clock, True, "wall")
    clock.now += 0.3
    expected = cover._motion.sample(clock.now)
    cover.handle_event(_parse_event(frame))
    assert cover._motion.position == expected != MotionPosition(1.0, 1.0)


@pytest.mark.parametrize("order", ["level_first", "plain_first"])
@pytest.mark.parametrize(
    ("opening", "level", "limit"),
    [(False, 11, False), (True, 96, False), (False, 1, True), (True, 99, True)],
)
async def test_level_of_a_stop_near_the_end_tells_whether_it_was_the_limit_stop(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    opening: bool,
    level: int,
    limit: bool,
    order: str,
) -> None:
    """In either order: a level away from the end was a keypad stop just before it."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.0 if opening else 1.0))
    clock.now += await _full_run(cover, clock, opening, "wall") - 0.4
    sampled = cover._motion.sample(clock.now)
    frames = [_level(level), _parse_event(STOP_PLAIN)]
    for frame in frames if order == "level_first" else reversed(frames):
        cover.handle_event(frame)
    end = MotionPosition.at_height(1 if opening else 0)
    assert sampled != end
    for _ in range(2):
        assert cover._motion.position == (end if limit else sampled)
        assert cover._last_dim10_level == level
        clock.now += 30.0
        cover.handle_event(_level(level))  # a poll changes neither
    cover.handle_event(_level(50))  # a later movement is still found
    _assert_at(cover, 50)


async def test_poll_reply_after_a_plain_limit_stop_is_not_its_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """The reply is compared with the end like any later one."""
    cover = _calibrated(hass, covers, MotionPosition(1.0, 1.0))
    clock.now += await _full_run(cover, clock, False, "wall") - 0.1
    cover.handle_event(_parse_event(STOP_PLAIN))
    with patch.object(cover, "_is_from_cover_poll", return_value=True):
        cover.handle_event(_level(40))
    _assert_at(cover, 40)


# ── A closed cover whose profile comes and goes ─────────────────────────────


async def test_profile_assigned_and_removed_at_rest_leaves_no_closed_state(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """An unknown position is not closed either; the first level tells again."""
    cover = _build_timed_cover(hass, _FakeGateway("MyHomeServer1"), where="55", position=0)
    covers.append(cover)
    assert cover.is_closed is True
    cover.async_apply_cover_profile(PROFILE)
    assert cover.current_cover_position is None
    assert cover.is_closed is None
    cover.async_apply_cover_profile(None)
    assert cover.current_cover_position is None
    assert cover.is_closed is None
    cover.handle_event(_level(0))
    assert cover.current_cover_position == 0
    assert cover.is_closed is True


# ── Runs whose stop nobody relayed ──────────────────────────────────────────


@pytest.fixture
def gateway(hass: HomeAssistant) -> MyHOMEGatewayHandler:
    """A real gateway handler with its event session up; only the writes are captured."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "192.0.2.110",
            "port": 20000,
            "password": None,
            "mac": "00:03:50:00:11:78",
            "name": "MyHomeServer1",
            "deviceType": "urn:schemas-bticino-it:device:Basic:1",
            "friendly_name": "MyHomeServer1",
            "manufacturer": "BTicino S.p.A.",
            "firmware": "3.87.13",
        },
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    fake = _FakeGateway("MyHomeServer1")
    handler.send = fake.send  # type: ignore[assignment, method-assign]
    handler.send_status_request = fake.send_status_request  # type: ignore[method-assign, assignment]
    handler.deliveries = fake.deliveries  # type: ignore[attr-defined]
    handler._on_event_connection_state_change(True)
    assert handler.event_connections == 1
    return handler


async def _run_to_75(cover: MyHOMECover, clock: _Clock) -> float:
    """Start set_cover_position(75) from closed and return when its stop is due."""
    await cover.async_set_cover_position(**{ATTR_POSITION: 75})
    await _write(cover, clock)
    cover.handle_event(_parse_event("*#2*55*10*11*0*001*0##"))
    cover.handle_event(_parse_event(UP_PLAIN))
    assert cover._move_confirmed is True
    return clock.now + MODEL.duration(
        MotionPosition(0.0, 0.0), MotionPosition.at_height(0.75), opening=True
    )


@pytest.mark.parametrize("gap", ["reconnect", "inband", "open_at_the_stop", "none"])
async def test_stop_missed_in_an_event_session_gap_is_adopted(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    gateway: MyHOMEGatewayHandler,
    gap: str,
) -> None:
    """The wall stopped the shutter at level 28 while no event session listened."""
    cover = _build_timed_cover(hass, gateway, where="55", position=None)  # type: ignore[arg-type]
    covers.append(cover)
    cover.async_apply_cover_profile(PROFILE)
    _rest_at(cover, MotionPosition(0.0, 0.0))
    due = await _run_to_75(cover, clock)

    clock.now += 5.0
    if gap in ("reconnect", "open_at_the_stop"):
        gateway._on_event_connection_state_change(False)
    if gap == "reconnect":
        gateway._on_event_connection_state_change(True)
    elif gap == "inband":
        gateway._on_event_inband_reconnect()
    assert gateway.event_connections == (2 if gap in ("reconnect", "inband") else 1)

    clock.now = due
    await cover.async_stop_cover()
    await _write(cover, clock)
    assert cover.current_cover_position == 75
    if gap == "open_at_the_stop":
        clock.now += 5.0
        gateway._on_event_connection_state_change(True)
    height = 75 if gap == "none" else 28
    for _ in range(3):  # Home Assistant's stop reply, then two polls
        clock.now += 0.05
        cover.handle_event(_level(28))
        cover.handle_event(_parse_event(STOP_PLAIN))
        _assert_at(cover, height)
        clock.now += 30.0
    assert cover._last_dim10_level == 28


async def test_gap_after_the_stop_was_seen_keeps_the_calibrated_height(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    gateway: MyHOMEGatewayHandler,
) -> None:
    """The plain stop answered the question: only the level is still missing."""
    cover = _build_timed_cover(hass, gateway, where="55", position=None)  # type: ignore[arg-type]
    covers.append(cover)
    cover.async_apply_cover_profile(PROFILE)
    _rest_at(cover, MotionPosition(0.0, 0.0))
    clock.now = await _run_to_75(cover, clock)
    await cover.async_stop_cover()
    await _write(cover, clock)
    cover.handle_event(_parse_event(STOP_PLAIN))
    gateway._on_event_connection_state_change(False)
    gateway._on_event_connection_state_change(True)
    clock.now += 30.0
    cover.handle_event(_level(83))
    _assert_at(cover, 75)
    assert cover._last_dim10_level == 83


async def test_full_run_settled_after_a_gap_still_finds_the_missed_stop(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    gateway: MyHOMEGatewayHandler,
) -> None:
    """The timer settles at the end, whose level the next report contradicts."""
    cover = _build_timed_cover(hass, gateway, where="55", position=None)  # type: ignore[arg-type]
    covers.append(cover)
    cover.async_apply_cover_profile(PROFILE)
    _rest_at(cover, MotionPosition(0.0, 0.0))
    _run_up(cover, clock)
    clock.now += 5.0
    gateway._on_event_inband_reconnect()
    clock.now += 20.0
    cover._finish_end_of_run_settle(True)
    _assert_at(cover, 100)
    assert cover._run_session is None
    cover.handle_event(_level(28))
    _assert_at(cover, 28)


# ── Stops seen while a command is still queued ──────────────────────────────


@pytest.mark.parametrize("order", ["level_first", "plain_first", "plain_only"])
@pytest.mark.parametrize("fails", [False, True])
async def test_wall_stop_while_a_command_is_queued_ends_the_earlier_run(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], fails: bool, order: str
) -> None:
    """Wall UP, set_cover_position behind other traffic, wall STOP: the shutter waits there."""
    cover = _calibrated(hass, covers, MotionPosition(0.0, 0.0), lock_tracking=True)
    start = _run_up(cover, clock)
    clock.now = start + 5.0
    await cover.async_set_cover_position(**{ATTR_POSITION: 45})
    clock.now = start + 5.4
    height = cover.current_cover_position
    assert height == 6
    frames = [_level(26), _parse_event(STOP_PLAIN)]
    if order == "plain_first":
        frames.reverse()
    for frame in frames[1:] if order == "plain_only" else frames:
        cover.handle_event(frame)
        clock.now += 0.013
    stopped = cover._motion.position
    assert stopped is not None and cover._motion.anchor is None

    clock.now = start + 12.3
    assert cover.current_cover_position == height
    if fails:
        await _write(cover, clock, OSError("connection lost"))
        await asyncio.sleep(0)
        assert cover.is_opening is False
        _assert_at(cover, height)
        clock.now += 60.0
        cover.handle_event(_level(26))
        _assert_at(cover, height)
        return
    await _write(cover, clock)
    cover.handle_event(_level(26))
    cover.handle_event(_parse_event(STOP_PLAIN))
    cover.handle_event(_parse_event(UP_PLAIN))
    assert cover._motion.position == stopped
    clock.now += MODEL.duration(stopped, MotionPosition.at_height(0.45), opening=True)
    await cover.async_stop_cover()
    await _write(cover, clock)
    _assert_at(cover, 45)


@pytest.mark.parametrize("failure", ["write", "lock", "probe", "expiry"])
@pytest.mark.parametrize("plain_first", [False, True])
async def test_queued_command_abort_keeps_the_wall_stops_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover], failure: str, plain_first: bool
) -> None:
    """An offline movement can precede the very first poll after the replacement failed."""
    cover = _calibrated(hass, covers, MotionPosition(0, 0), lock_tracking=True)
    start = _run_up(cover, clock)
    clock.now = start + 5.0
    await cover.async_set_cover_position(**{ATTR_POSITION: 45})
    clock.now = start + 5.4
    frames = [_level(26), _parse_event(STOP_PLAIN)]
    for frame in reversed(frames) if plain_first else frames:
        cover.handle_event(frame)
        clock.now += 0.013
    if failure == "write":
        await _write(cover, clock, OSError("connection lost"))
        await asyncio.sleep(0)
    elif failure == "lock":
        cover.handle_actuator_lock(True)
    else:
        # A second target opens a fresh window without the STOP. Only that one probes.
        if failure == "probe":
            await cover.async_set_cover_position(**{ATTR_POSITION: 55})
        reply: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        reply.set_result(clock.now)
        probe = AsyncMock(return_value=reply)
        cover._gateway_handler.send_status_request = probe  # type: ignore[method-assign]
        stop = cover._stop_task
        assert stop is not None
        cover._gateway_handler.deliveries[-1][1].set_result(clock.now)  # type: ignore[attr-defined]
        clock.now += ECHO_WINDOW + 0.1
        await asyncio.wait_for(stop, timeout=3.0)
        assert probe.await_count == int(failure == "probe")
    _assert_at(cover, 6)
    assert cover._last_dim10_level == 26
    clock.now += 60.0
    cover.handle_event(_level(80))
    _assert_at(cover, 80)


@pytest.mark.parametrize(
    ("run", "level", "expected"),
    [("idle", 26, 49), ("gap", 26, 26), ("wall", 102, 100), ("wall", 252, 0)],
)
async def test_queued_command_does_not_seed_an_unreliable_level(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    run: str,
    level: int,
    expected: int,
) -> None:
    """Neither an idle echo, a session gap nor a physical end supplies an intermediate reference."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.49), lock_tracking=True)
    if run != "idle":
        _rest_at(cover, MotionPosition(0, 0))
        clock.now = _run_up(cover, clock) + 5.0
        if run == "gap":
            cover._gateway_handler.event_connections = 2  # type: ignore[attr-defined]
    await cover.async_open_cover()
    clock.now += 0.4
    cover.handle_event(_level(level))
    await _write(cover, clock, OSError("connection lost"))
    await asyncio.sleep(0)
    assert cover._last_dim10_level is None
    clock.now += 60.0
    cover.handle_event(_level(level))
    _assert_at(cover, expected)


# ── An actuator clock that ends before the shutter does ─────────────────────


@pytest.mark.parametrize(
    ("height", "reference", "level", "expected"),
    [
        (0.90, 100, 100, 90),
        (0.90, 99, 100, 100),
        (0.90, None, 100, 100),
        (0.05, 0, 0, 5),
        (0.05, 1, 0, 0),
    ],
)
async def test_unchanged_end_level_at_rest_keeps_the_calibrated_height(
    hass: HomeAssistant,
    clock: _Clock,
    covers: list[MyHOMECover],
    height: float,
    reference: int | None,
    level: int,
    expected: int,
) -> None:
    """100 -> 25 -> 90 %: the actuator counted to 100 about 1.5 s before the shutter would."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(height))
    cover._last_dim10_level = reference
    for _ in range(2):
        cover.handle_event(_level(level))
        clock.now += 0.013
        cover.handle_event(_parse_event(STOP_PLAIN))
        clock.now += 30.0
        _assert_at(cover, expected)


async def test_wall_stop_on_an_end_level_still_anchors_the_model(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """A run has no earlier level of its own to compare with: 100 confirms the open end."""
    cover = _calibrated(hass, covers, MotionPosition.at_height(0.8))
    cover._last_dim10_level = 100
    _run_up(cover, clock)
    clock.now += 1.0
    cover.handle_event(_level(100))
    _assert_at(cover, 100)


# ── Covers this must not change ─────────────────────────────────────────────


async def test_linear_timed_cover_still_follows_the_level(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """#1044: without a slat/roll geometry a level outside the echo windows is adopted."""
    neutral = {"slat_time_s": 0.0, "opening_roll": 1.0, "closing_roll": 1.0}
    for profile in (None, {**PROFILE, "geometry": neutral}):
        cover = _build_timed_cover(hass, _FakeGateway("MyHomeServer1"), where="55", position=0)
        covers.append(cover)
        cover.async_apply_cover_profile(profile)
        assert cover._motion.model is None
        cover._attr_current_cover_position = cover._start_position = 0
        start = _run_up(cover, clock)
        clock.now = start + STOP_LEVEL_AT
        cover.handle_event(_parse_event(STOP_LEVEL))
        assert cover.is_opening is False
        assert cover.current_cover_position == cover._start_position == 62
        assert cover._position_drift_bound == 0.0
        assert cover._stop_pair_until is None


async def test_advanced_blind_still_turns_its_slats_for_offline_travel(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """Its first level is compared with the level saved before the restart, as before."""
    cover = _build_timed_cover(
        hass, _FakeGateway("MyHomeServer1"), where="55", position=None, advanced=True, slat_tilt=True
    )
    covers.append(cover)
    cover._restored_tilt_level = 80
    cover._attr_current_cover_tilt_position = 100
    cover.handle_event(_level(30))
    assert cover.current_cover_position == 30
    assert cover.current_cover_tilt_position == 0


async def test_auto_promotion_advanced_and_simple_covers_are_unchanged(
    hass: HomeAssistant, clock: _Clock, covers: list[MyHOMECover]
) -> None:
    """#927 promotion, advanced: true and strategy: simple keep reading Dimension 10 as before."""
    gateway = _FakeGateway("MyHomeServer1")
    plain = _build_timed_cover(
        hass, gateway, where="55", position=None, calibration={}, allow_auto_advanced=True
    )
    advanced = _build_timed_cover(hass, gateway, where="55", position=49, advanced=True)
    simple = _build_timed_cover(hass, gateway, where="55", position=None, strategy_name="simple")
    covers.extend((plain, advanced, simple))
    for cover in covers:
        cover.handle_event(_parse_event(STOP_LEVEL))
    assert plain._advanced is True
    assert plain.current_cover_position == 62
    assert advanced.current_cover_position == 62
    assert simple.assumed_state is True
    assert simple.current_cover_position is None
    assert simple.is_closed is False
