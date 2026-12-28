"""Pure slat/roll motion model for the next calibration backend increment.

Implements sections 1.2 and 1.4 of the shared calibration contract. This module
does not activate nonlinear profiles, change storage, schedule commands or infer
measurements. Times passed to ``advance`` are actual motor seconds, not queue or
browser time. See docs/cover-nonlinear-model.md for the integration boundary.
"""
from __future__ import annotations

import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any


def _number(name: str, value: float, minimum: float, maximum: float) -> None:
    """Fail instead of silently clipping invalid configuration or readings."""
    if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number in [{minimum}, {maximum}]")


@dataclass(frozen=True, slots=True)
class MotionPosition:
    """Physical fractions: bottom-edge height and fraction of separated slats.

    Height zero is ambiguous without ``slats``: the motor may still have work
    left although the curtain rests on the sill. Keep this state through Stop
    and reversal; never round it to an integer HA percentage internally.
    """

    height: float
    slats: float

    def __post_init__(self) -> None:
        _number("height", self.height, 0, 1)
        _number("slats", self.slats, 0, 1)
        if self.height > 0 and self.slats != 1:
            raise ValueError("Slats must be fully separated while the curtain is raised")

    @classmethod
    def at_height(cls, height: float) -> MotionPosition:
        """An explicit target: zero closes the slats as well as the curtain."""
        return cls(height, 0.0 if height == 0 else 1.0)


@dataclass(frozen=True, slots=True)
class CoverMotionModel:
    """Full motor runs, a common slat phase and one roll ratio per direction.

    Default geometry is the linear degenerate case, not measured geometry.
    Delays are carried for future command planning and are never height-scaled;
    they are deliberately excluded from motor-time position calculations.
    """

    opening_time_s: float
    closing_time_s: float
    slat_time_s: float = 0.0
    opening_roll: float = 1.0
    closing_roll: float = 1.0
    start_delay_s: float = 0.0
    stop_latency_s: float = 0.0

    def __post_init__(self) -> None:
        for name in ("opening_time_s", "closing_time_s"):
            _number(name, getattr(self, name), 1, 600)
        _number("slat_time_s", self.slat_time_s, 0, 600)
        if self.slat_time_s >= min(self.opening_time_s, self.closing_time_s):
            raise ValueError("The slat phase must be shorter than both complete runs")
        # This numerical ceiling also permits effective rolls obtained by
        # scaling a measured coefficient to a taller cover; it is not a fit bound.
        for name in ("opening_roll", "closing_roll"):
            _number(name, getattr(self, name), 1, 10000)
        for name in ("start_delay_s", "stop_latency_s"):
            _number(name, getattr(self, name), 0, 600)

    def _direction(self, opening: bool) -> tuple[float, float]:
        if type(opening) is not bool:
            raise ValueError("opening must be a boolean direction")
        return (self.opening_time_s, self.opening_roll) if opening else (self.closing_time_s, self.closing_roll)

    @staticmethod
    def _winding_fraction(height: float, roll: float) -> float:
        # Rationalized inverse of h = (2*u + (k-1)*u*u)/(k+1).
        # Unlike subtracting square roots, this is stable near k=1 and h=0.
        return height * (roll + 1) / (math.sqrt(1 + (roll * roll - 1) * height) + 1)

    def _coordinate(self, position: MotionPosition, opening: bool) -> float:
        total, roll = self._direction(opening)
        return (self.slat_time_s * position.slats
                + (total - self.slat_time_s) * self._winding_fraction(position.height, roll))

    def duration(self, start: MotionPosition, target: MotionPosition, *, opening: bool) -> float:
        """Motor seconds between two physical states, including remaining slats.

        Use the selected direction's curve at *both* ends. Multiplying the
        difference in height by the full travel time is wrong for a roll.
        """
        delta = self._coordinate(target, opening) - self._coordinate(start, opening)
        seconds = delta if opening else -delta
        if seconds < 0:
            raise ValueError("The target is opposite to the requested direction")
        return seconds

    def advance(self, start: MotionPosition, *, opening: bool, motor_seconds: float) -> MotionPosition:
        """Advance from a known state; saturate at the physical end stops.

        No clock is read here. A caller must freeze this model for a run and
        supply elapsed time from the bus write/motor anchor, also after Stop.
        """
        _number("motor_seconds", motor_seconds, 0, sys.float_info.max)
        total, roll = self._direction(opening)
        if motor_seconds == 0:
            return start
        coordinate = self._coordinate(start, opening) + (motor_seconds if opening else -motor_seconds)
        if coordinate <= 0:
            return MotionPosition(0.0, 0.0)
        if coordinate >= total:
            return MotionPosition(1.0, 1.0)
        if coordinate < self.slat_time_s:
            return MotionPosition(0.0, coordinate / self.slat_time_s)
        winding = (coordinate - self.slat_time_s) / (total - self.slat_time_s)
        height = winding * (2 + (roll - 1) * winding) / (roll + 1)
        return MotionPosition(height, 1.0)

    def scaled(
        self, *, reference_travel_cm: float | None, travel_cm: float | None,
        overrides: Mapping[str, float] | None = None,
    ) -> CoverMotionModel:
        """Resolve geometry, then apply personal values verbatim, key by key.

        Only an explicitly supplied pair of dimensions enables scaling. Both
        curtain times use the closing roll's geometric scale, while the rolls
        themselves transform independently. Overrides are applied *after* this
        calculation and the final effective model is validated as a whole.
        """
        for name, value in (("reference_travel_cm", reference_travel_cm), ("travel_cm", travel_cm)):
            if value is not None:
                _number(name, value, 0.1, 10000)
        values: dict[str, float] = {}
        if reference_travel_cm is not None and travel_cm is not None:
            ratio = travel_cm / reference_travel_cm
            for key in ("opening_roll", "closing_roll"):
                roll = getattr(self, key)
                values[key] = math.sqrt(1 + (roll * roll - 1) * ratio)
            # Equivalent to (k-1)/(k_ref-1), including exactly k_ref=1.
            curtain_scale = ratio * (self.closing_roll + 1) / (values["closing_roll"] + 1)
            values["slat_time_s"] = self.slat_time_s * ratio
            for key in ("opening_time_s", "closing_time_s"):
                values[key] = values["slat_time_s"] + (getattr(self, key) - self.slat_time_s) * curtain_scale
        if overrides is not None:
            if set(overrides) - set(self.__dataclass_fields__):
                raise ValueError("Unknown motion override")
            values.update(overrides)
        return replace(self, **values)


# Native timed-cover echo and linear interpolation helpers.
# Timed-cover echo window after socket write (empirical: 1.5 s; #302, #753, #959):
# - Issue #302 (live MyHomeServer1): gateway relays pre-move *2*0*WHERE## within
#   ~0.10 s, *2*1000#<dir>*WHERE## at ~0.15 s, and motor-start *2*<dir>*WHERE##
#   at ~0.55 s after socket write.
# - PR #753 (tests/fixtures/traces/f461_live_2026-10-18/, live F461 2.0.11 + F411/2)
#   and tests/golden/frames/who02_automation.yaml (MH200 2.1.0): gateways whose
#   coso (libplug_automation_tr.so) or bt_luci daemon injects an SCS STOP (12 0A)
#   ahead of UP/DOWN (12 08/12 09) emit *2*0*WHERE## ~0.4-0.6 s before *2*1/*2*2.
# - 1.5 s (~0.55 s motor-start lag + ~0.95 s LAN/SCS arbitration & event-session
#   scheduling margin) covers that full echo burst while bounding how long an
#   unfollowed *2*0*WHERE## (#959 terminal stop when no *2*1/*2*2 follows) waits.
ECHO_WINDOW: float = 1.5
# OpenZigBee Supervisor echoes over 19200 8N1 serial + 2.4 GHz mesh take up to
# ~2.4 s on live Legrand 3578 hardware (#233); widen the cover echo window to 4.0 s.
ZIGBEE_ECHO_WINDOW: float = 4.0

# Time from the write of a direction frame to the motor start when the gateway
# never relays the direction status (measured 0.55 s on a MyHOMEServer1, #302).
MOTOR_START_DELAY: float = 0.55

# Stop status follows the stop write almost immediately on both measured
# gateway families (34-47 ms, median 42 ms on MyHOMEServer1; 64-120 ms on F461;
# #705). Unlike the direction side (~0.5 s), no fixed fallback offset is added
# to the stop write time; gateways that relay the stop status re-anchor on it.
MOTOR_STOP_DELAY: float = 0.0
STOP_LATENCY: float = MOTOR_STOP_DELAY

# Upper bound on how long we wait for the send queue to write our frame before
# falling back to "now" as the motion anchor. #302 measured the *queue*: with
# twelve covers the last frame goes out 1.5-12 s after enqueue (the ~1.6 s often
# quoted is the per-frame wait), and a reconnect after the 15 s idle close adds
# the handshake on top.
WRITE_TIMEOUT: float = 30.0

# Shortest motor run we schedule for a timed cover (#466). A tubular motor needs
# a moment after the relay closes before the curtain moves. On an F454 with
# Somfy Ilmo 50 WT motors (20.4 s travel) 1% steps ran 0.18-0.22 s between the
# start and stop status frames and the relay clicked without moving the curtain,
# while 2% steps (0.39-0.41 s) moved it (#466 comment 6038376669). So the
# threshold lies somewhere in 0.22-0.39 s for that motor; the floor is the
# shortest run known to move it. Other motors may differ.
MIN_MOTOR_PULSE: float = 0.4

# Smallest level change sent to an advanced actuator (discussion #770, #466).
# The actuator turns a Dimension 11 level write (*#2*WHERE*#11#001*LEVEL##) into
# a timed run of its own: on a 3.75 m F401 shutter behind an F454 (91.3 s up /
# 87.8 s down, #770), captured 2% level steps ran 1.67-1.75 s each — already
# past the ~1.4 s mechanical slat pivot (three H4660M2 keypad pulses at 2%) —
# so per-cover min_position_delta: 1 (~0.9 s per 1%) is used there for fine slat
# angles. On a short-travel shutter (20.4 s Somfy Ilmo 50 WT in #466, where 1%
# is ~0.2 s), a 1% move clicks the relay without moving the curtain, so the
# default stays 2% (configurable in 1..5%).
MIN_POSITION_DELTA: int = 2

# Interlocked relay & motor capacitor settle pause between a pre-move STOP socket
# write and the subsequent direction frame on gateways without SCS pre-STOP (MH201,
# MH202) (empirical: 0.6 s; #959):
# - Native MH201 firmware scenario STOP -> MOVE bus spacing: 0.587 s measured
#   between *2*0*#1## and *2*2*#1## in
#   tests/fixtures/plants/mh201_physical_plant/diagnostic_summary.json.
# - Live MH201 (fw 3.3.6) + 35x BTicino L4671/2 verification in Issue #959
#   (Encyclopedia OWN-DEV-0098/0022/0023/0153 Object 7 interlocked 230 Vac motor
#   relays): waiting 0.6 s after the STOP write made every mid-run reversal and
#   every post-arrival move inside the ~60 s relay hold succeed cleanly.
PRE_MOVE_STOP_SETTLE_DELAY: float = 0.6

# Post-start hold window during which a factory M=0 timed relay actuator's coil
# may remain energized after HA settled the curtain at 0% / 100% (empirical: 65.0 s;
# #319, #565, #959, #961):
# - Encyclopedia OWN-DEV-0098 (H4671/2, L4671/2, AM5851/2), OWN-DEV-0022 (F411/2),
#   OWN-DEV-0023 (F411/4), and OWN-DEV-0153 (F411U2): factory configurator M=0
#   sets internal relay cutoff STOP_TIME = 60 s.
# - Measured M=0 hardware oscillator drift: 60.05-61.5 s on MH200N / MyHomeServer1
#   (const.CALIBRATION_CUTOFFS[0] + CALIBRATION_CUTOFF_LATE_PER_MIN = 65.0 s) and
#   61.38 s on MH201 3.3.6 + L4671/2 in mh201_l4671_reversal_2026-11-18 frame [9].
# - 65.0 s (60.0 s M=0 STOP_TIME + ~1.5 s oscillator drift + ~3.5 s bus/scheduler
#   margin) covers the full energized tail and clears early on rx *2*0*WHERE##.
M0_RELAY_HOLD_WINDOW: float = 65.0

# Slack after the stored travel time before a timed full run (0% / 100%) is
# reported as arrived. No stop frame is sent for those runs, and the actuator's
# own stop status may come a minute late or never (#466 review, MyHOMEServer1).
END_SETTLE_MARGIN: float = 2.0

# Slack before the stored travel time within which the actuator's own stop
# status (*2*0*WHERE##, no command translation) still counts as the end stop of
# a full run from a known position (discussion #770 comment 19245565: open /
# close from a known position settle at the end like a run from unknown).
# Measured on the live F461 2.0.11 / F411/2 plant (report 20, 2026-10-26):
# with the travel calibrated at 5.82 s down / 5.85 s up, a close from 100 %
# ended with the actuator's stop 5.76 s after the motor start (60 ms early,
# estimate "open 1 %") and an open with the stop at 5.74 s (80 ms early,
# "open 98 %", report 18) while the shutter sat on its limit stop; a run that
# matched the 5.82 s settled at 100 %. The relay of the stop status and the
# actuator's own limit stop account for ~0.1 s; a yaml travel_time is a whole
# second (6 for that 5.82 s shutter), so the stored time can be up to 0.5 s off
# the real travel as well. 0.5 s covers both. Only a plain *2*0*WHERE## on a
# full run to an end gets the tolerance: a stop HA sent, a stop during a
# set_cover_position run HA times itself, and a keypad stop relayed with the
# WHO 2 command translation (*2*1000#0*WHERE##, F461 / MyHomeServer1) freeze
# the timed estimate as before. Known ambiguity: on a gateway that relays no
# command translation (MH200N and the like) a wall-switch or scenario stop in
# the last 0.5 s of a full run is the same plain *2*0*WHERE## as the actuator's
# limit stop and is reported as arrived too; worst case a manual stop there
# shows 100 % / 0 % instead of 92..99 % on the shortest shutters (6 s, where
# 0.5 s is 8 % of the travel) and instead of 99 % on a 60 s one. 0.5 s stays
# inside the 1 s early window of the calibration cutoff rule (#843,
# CALIBRATION_CUTOFF_EARLY) and does not treat any configurator limit as a stop.
END_STOP_TOLERANCE: float = 0.5

# Upper-bound drift added per unconfirmed timed movement segment (#973):
# - Fixed start/stop anchor uncertainty per segment (0.5 s): covers tubular motor
#   start-up lag variance (~0.2-0.4 s, #466), stop relay release (~0.04-0.12 s,
#   #705), and unrelayed write-to-bus arbitration jitter.
# - Proportional non-linear speed / roll-diameter variance (15% of segment motor
#   time): covers roller-shutter roll radius change and slat-gathering slack
#   between endpoints (~15-22% midpoint deviation in docs/configuration/covers.md).
SEGMENT_STOP_DRIFT: float = 0.5
SEGMENT_TRAVEL_DRIFT_FACTOR: float = 0.15

# Largest change of an actuator's stopped Dimension 10 level that still is the same
# resting place (#1178): a chosen allowance for a whole-percent level, not a measured
# jitter. A larger change is a movement Home Assistant did not see.
DIM10_REST_TOLERANCE: int = 2


def quantize_position_delta(
    curr_pos: int | None,
    target_pos: int,
    min_delta: int = MIN_POSITION_DELTA,
) -> int:
    """Widen a level change smaller than ``min_delta`` to ``min_delta``.

    If 0 < |target_pos - curr_pos| < min_delta the target moves to min_delta
    from curr_pos in the commanded direction, clamped to [0, 100]. The result
    can be 0 or 100: callers route those to a full run.
    """
    if curr_pos is None:
        return max(0, min(100, target_pos))
    diff = target_pos - curr_pos
    if diff == 0:
        return curr_pos
    if 0 < abs(diff) < min_delta:
        step = min_delta if diff > 0 else -min_delta
        return max(0, min(100, curr_pos + step))
    return max(0, min(100, target_pos))


def compute_run_duration(
    diff: int,
    travel_time: float,
    min_pulse: float = MIN_MOTOR_PULSE,
) -> float:
    """Return the run time for a position change, at least ``min_pulse`` seconds.

    A run shorter than the motor's start-up time clicks the relay without
    moving the curtain while the estimate still advances (see MIN_MOTOR_PULSE).
    """
    if diff == 0 or travel_time <= 0:
        return 0.0
    travel_fraction = abs(diff) / 100.0
    nominal_duration = travel_fraction * travel_time
    return max(nominal_duration, min_pulse)


def travel_for(travel_time_up: float, travel_time_down: float, opening: bool) -> float:
    """Return full-travel seconds for the given direction (motors are often slower going up)."""
    return travel_time_up if opening else travel_time_down


def is_in_echo_window(echo_until: float | None, now: float) -> bool:
    """Return whether timestamp `now` is within the active echo window."""
    return echo_until is not None and now < echo_until


def compute_interpolated_position(
    current_position: int | None,
    start_position: int,
    move_start_time: float | None,
    now: float,
    travel_time: float,
    is_opening: bool,
    is_closing: bool,
) -> int | None:
    """Calculate current cover position interpolated from elapsed motion time."""
    if move_start_time is not None and travel_time > 0 and (is_opening or is_closing):
        elapsed = max(0.0, now - move_start_time)
        delta = (elapsed / travel_time) * 100.0
        if is_opening:
            return min(100, int(round(start_position + delta)))
        if is_closing:
            return max(0, int(round(start_position - delta)))
    return current_position


def compute_freeze_position(
    start_position: int,
    move_start_time: float | None,
    at: float,
    travel_time: float,
    is_opening: bool,
    is_closing: bool,
    current_position: int | None = None,
) -> int:
    """Calculate the final position when motion freezes as of timestamp `at`.

    When stationary (move_start_time is None or neither opening nor closing),
    correctly preserves current_position or start_position.
    """
    pos = compute_interpolated_position(
        current_position=current_position,
        start_position=start_position,
        move_start_time=move_start_time,
        now=at,
        travel_time=travel_time,
        is_opening=is_opening,
        is_closing=is_closing,
    )
    if pos is not None:
        return pos
    return current_position if current_position is not None else start_position


def accumulate_drift_bound(
    current_drift: float | None,
    segment_seconds: float,
    max_travel: float,
    *,
    stop_drift: float = SEGMENT_STOP_DRIFT,
    travel_factor: float = SEGMENT_TRAVEL_DRIFT_FACTOR,
) -> float | None:
    """Accumulate position-drift upper bound (seconds) after an unconfirmed segment.

    Returns ``None`` (unbounded: full ``travel_time + END_SETTLE_MARGIN`` required)
    when ``current_drift`` is already ``None``, ``max_travel <= 0``, or the updated
    bound reaches ``max_travel``.
    """
    if current_drift is None or max_travel <= 0:
        return None
    if segment_seconds <= 0:
        return current_drift if current_drift < max_travel else None
    updated = current_drift + max(0.0, stop_drift) + max(0.0, travel_factor) * segment_seconds
    if updated >= max_travel:
        return None
    return updated


def compute_bounded_settle_travel(
    start_position: int | None,
    opening: bool,
    full_travel: float,
    nominal_remaining: float,
    drift_bound: float | None,
) -> float:
    """Return full-run settle duration (before ``END_SETTLE_MARGIN``) for #973.

    Falls back to full ``full_travel`` when ``start_position`` or ``drift_bound`` is
    ``None`` (unknown start, restored state, reconnect, edited travel time, or
    saturated drift) or on endpoint re-homes (opening from ``>= 100`` or closing
    from ``<= 0``).
    """
    if full_travel <= 0:
        return 0.0
    if start_position is None or drift_bound is None:
        return full_travel
    if (opening and start_position >= 100) or (not opening and start_position <= 0):
        return full_travel
    bounded = max(0.0, nominal_remaining) + max(0.0, drift_bound)
    return min(full_travel, bounded)


@dataclass(frozen=True)
class TiltGeometry:
    """Resolved HA 2026.12 slat tilt geometry, valid by construction."""

    open_position: int
    closed_positions: tuple[int, ...]
    start_angle: int | None = None
    end_angle: int | None = None
    raw_open_position: int | None = None
    raw_closed_positions: tuple[int, ...] | None = None


DEFAULT_TILT_GEOMETRY = TiltGeometry(open_position=100, closed_positions=(0,))


def resolve_tilt_geometry(
    *,
    open_tilt_position: Any = None,
    closed_tilt_positions: Any = None,
    tilt_start_angle: Any = None,
    tilt_end_angle: Any = None,
) -> TiltGeometry:
    """Validate and resolve HA 2026.12 slat tilt geometry."""
    if (tilt_start_angle is None) != (tilt_end_angle is None):
        raise ValueError(
            "tilt_start_angle and tilt_end_angle must both be set or both be omitted"
        )
    start_angle: int | None = None
    end_angle: int | None = None
    if tilt_start_angle is not None and tilt_end_angle is not None:
        if type(tilt_start_angle) is not int or type(tilt_end_angle) is not int:
            raise ValueError("tilt_start_angle and tilt_end_angle must be integers")
        if not (-90 <= tilt_start_angle <= 90) or not (-90 <= tilt_end_angle <= 90):
            raise ValueError("tilt_start_angle and tilt_end_angle must be between -90 and 90")
        if tilt_start_angle == tilt_end_angle:
            raise ValueError("tilt_start_angle and tilt_end_angle must be different")
        start_angle = tilt_start_angle
        end_angle = tilt_end_angle

    raw_open: int | None = None
    if open_tilt_position is not None:
        if type(open_tilt_position) is not int or not (0 <= open_tilt_position <= 100):
            raise ValueError("open_tilt_position must be an integer between 0 and 100")
        raw_open = open_tilt_position
        resolved_open = open_tilt_position
    elif start_angle is not None and end_angle is not None:
        resolved_open = min(
            max(round(-start_angle * 100 / (end_angle - start_angle)), 0),
            100,
        )
    else:
        resolved_open = 100

    raw_closed: tuple[int, ...] | None = None
    if closed_tilt_positions is not None:
        if isinstance(closed_tilt_positions, (str, bytes)) or not isinstance(
            closed_tilt_positions, Sequence
        ):
            raise ValueError(
                "closed_tilt_positions must be a sequence containing 0, 100, or both"
            )
        raw_list = list(closed_tilt_positions)
        if not all(type(pos) is int for pos in raw_list) or raw_list not in (
            [0],
            [100],
            [0, 100],
            [100, 0],
        ):
            raise ValueError("closed_tilt_positions must be [0], [100], or [0, 100]")
        raw_closed = tuple(sorted(raw_list))
        resolved_closed = raw_closed
    elif start_angle is not None and end_angle is not None:
        flattest = max(abs(start_angle), abs(end_angle))
        resolved_closed = tuple(
            pos
            for pos, angle in ((0, start_angle), (100, end_angle))
            if abs(angle) == flattest
        )
    else:
        resolved_closed = (100,) if resolved_open == 0 else (0,)

    if resolved_open in resolved_closed:
        raise ValueError(
            f"open_tilt_position ({resolved_open}) cannot be in "
            f"closed_tilt_positions ({list(resolved_closed)})"
        )

    return TiltGeometry(
        open_position=resolved_open,
        closed_positions=resolved_closed,
        start_angle=start_angle,
        end_angle=end_angle,
        raw_open_position=raw_open,
        raw_closed_positions=raw_closed,
    )


# Tolerance for IEEE-754 binary64 rounding in slat pulse-budget comparisons: e.g.
# (40 / 100.0) * 0.7 == 0.27999999999999997 vs min_motor_pulse == 0.28. Well above
# float64 ULP (~1e-15) and far below any configurable duration step (0.01 s).
PULSE_EPSILON: float = 1e-9

# Tolerance for IEEE-754 binary64 underflow in elapsed-time comparisons at realistic
# host uptimes: e.g. at time.monotonic() = 500_000 s (~5.8 days),
# (500_000.0 + 1.6) - 500_000.0 == 1.599999999976717 < 1.6. 1 us exceeds float64
# ULP past 100 years of uptime while remaining negligible versus motor travel times.
TILT_ELAPSED_EPSILON: float = 1e-6


def pulse_below_minimum(duration: float, minimum: float) -> bool:
    """Return True when ``duration`` falls strictly below ``minimum`` beyond float rounding."""
    return duration + PULSE_EPSILON < minimum


def slat_min_step_pulse(
    slat_time: float,
    geometry: TiltGeometry = DEFAULT_TILT_GEOMETRY,
) -> tuple[int, float]:
    """Return ``(min_span_pct, step_pulse_seconds)`` for the shortest open/close tilt move."""
    min_span = min(abs(geometry.open_position - c) for c in geometry.closed_positions)
    return min_span, (min_span / 100.0) * slat_time


def validate_slat_pulse_budget(
    slat_time: float,
    min_motor_pulse: float,
    geometry: TiltGeometry = DEFAULT_TILT_GEOMETRY,
) -> None:
    """Validate that the shortest open/close tilt step meets ``min_motor_pulse``.

    Mirrors ``BaseCoverStrategy.tilt_pulse_duration_for`` so neither
    ``open_cover_tilt`` nor ``close_cover_tilt`` from any closed end is a
    guaranteed sub-threshold no-op.
    """
    min_span, step_pulse = slat_min_step_pulse(slat_time, geometry)
    if pulse_below_minimum(step_pulse, min_motor_pulse):
        raise ValueError(
            f"slat_time ({slat_time:.2f} s) over the smallest open/close tilt span "
            f"({min_span}%) yields a {step_pulse:.2f} s pulse, below min_motor_pulse "
            f"({min_motor_pulse:.2f} s)"
        )


def tilt_semantic_opening(
    start_tilt: int | None,
    target_tilt: int,
    geometry: TiltGeometry,
) -> bool:
    """Return True when moving slats from ``start_tilt`` to ``target_tilt`` semantically opens them."""
    if target_tilt == geometry.open_position:
        return True
    if target_tilt in geometry.closed_positions:
        return False
    effective_start = start_tilt if start_tilt is not None else (100 - target_tilt)
    return abs(target_tilt - geometry.open_position) < abs(
        effective_start - geometry.open_position
    )


def close_tilt_target(
    current_tilt: int | None,
    geometry: TiltGeometry,
) -> int:
    """Return the target tilt position for ``close_cover_tilt``."""
    if len(geometry.closed_positions) == 1:
        return geometry.closed_positions[0]
    if current_tilt is not None and current_tilt > geometry.open_position:
        return 100
    return 0
