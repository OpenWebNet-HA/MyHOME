"""Regression and trace-replay tests for Issue #1043: timed covers on Dimension 10 actuators.

Verifies that stationary ``WHO=2`` ``Dimension 10`` stop frames (``*#2*WHERE*10*10*LEVEL*…##``)
emitted in response to a gateway's pre-move SCS ``STOP`` (``F461``, ``F454``, ``MyHomeServer1``,
``H4890``, ``MH200N``) or Home Assistant's own timed ``STOP`` pass through ``_handle_echo()``
on covers kept on a timed strategy (``not _advanced``), preserving ``_auto_stop()``, full-run
settle timers, automated calibration, guided Repairs timing, and the timed position estimate.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.cover import ATTR_POSITION, ATTR_TILT_POSITION
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from OWNd.message import OWNAutomationEvent, OWNMessage

from custom_components.myhome.cover import MyHOMECover
from custom_components.myhome.cover_scope import CoverFamily, CoverScope, MyHOMEScopeCover
from scripts.anonymize_plant_fixture import findings

FIXTURE_DIR = (
    Path(__file__).resolve().parent
    / "fixtures/traces/issue_1043_f461_timed_dim10_2026-11-29"
)
FIXTURE = FIXTURE_DIR / "F461_timed_cover_dim10_2026-11-29.log"
README = FIXTURE_DIR / "README.md"
SHA256 = "be7bf3f671536e0c3d4e805a7b68ca6e01c4e0dcd1ce6d765fc74f3f66af2359"

ANY_LINE = re.compile(
    r"^(\S+ \S+) (DEBUG|INFO|WARNING|ERROR) \(MainThread\) \[custom_components\.myhome(?:\.\w+)?\] "
    r"(?:\[([^\]]*)\] )?(.*)$"
)
RECEIVED = re.compile(r"^Message received: `([^`]+)`$")


class _Clock:
    """Deterministic monotonic clock double scoped to cover modules only."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now


class _FakeGateway:
    """Minimal gateway double returning unresolved delivery futures per sent command."""

    def __init__(self, model: str = "F461") -> None:
        self.log_id = f"[{model} gateway - 192.0.2.110]"
        self.mac = "00:03:50:00:10:43"
        self.model = model
        self.emits_cover_pre_move_stop = True
        self.config_entry = None
        self.device_registry_id: str | None = None
        self.deliveries: list[tuple[str, asyncio.Future[float]]] = []
        self.status_requests: list[str] = []

    async def send(self, command: object, **_kwargs: object) -> asyncio.Future[float]:
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        self.deliveries.append((str(command), fut))
        return fut

    async def send_status_request(self, command: object) -> asyncio.Future[float]:
        self.status_requests.append(str(command))
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        return fut


def _build_timed_cover(
    hass: HomeAssistant,
    gateway: _FakeGateway,
    *,
    where: str = "0013",
    travel_time: int = 23,
    min_motor_pulse: float = 0.4,
    calibration: dict[str, object] | None = None,
    position: int | None = 100,
    slat_tilt: bool = False,
    slat_time: float = 1.4,
    advanced: bool = False,
) -> MyHOMECover:
    cal = (
        calibration
        if calibration is not None
        else {
            "down": float(travel_time),
            "up": float(travel_time),
            "min_motor_pulse": min_motor_pulse,
            "source": "manual",
        }
    )
    with patch("custom_components.myhome.myhome_device.Entity.__init__", return_value=None):
        cover = MyHOMECover(
            hass=hass,
            name=f"Cover {where}",
            entity_name=None,  # type: ignore[arg-type]
            device_id=where,
            who="2",
            where=where,
            interface=None,  # type: ignore[arg-type]
            advanced=advanced,
            manufacturer="BTicino",
            model="Shutter / Cover",
            gateway=gateway,  # type: ignore[arg-type]
            travel_time=travel_time,
            calibration=cal if not advanced else None,
            min_motor_pulse=min_motor_pulse,
            slat_tilt=slat_tilt,
            slat_time=slat_time,
            allow_auto_advanced=False,
        )
    cover.hass = hass
    cover.entity_id = f"cover.cover_{where}"
    cover.async_write_ha_state = MagicMock()
    cover.async_schedule_update_ha_state = MagicMock()
    if position is not None:
        cover._attr_current_cover_position = position
        if not advanced:
            cover._start_position = position
        cover._attr_is_closed = position == 0
    return cover


def _parse_event(raw: str) -> OWNMessage:
    msg = OWNMessage.parse(raw)
    assert msg is not None, f"Failed to parse {raw!r}"
    return msg


def _cleanup_cover(cover: MyHOMECover) -> None:
    """Cancel any scheduled timers/tasks on a unit-tested MyHOMECover."""
    cover._run_generation += 1
    cover._cancel_echo_stop_timer()
    cover._cancel_unconfirmed_move_timer()
    cover._cancel_manual_timing_failsafe()
    cover._stop_live_refresh()
    cover._cancel_stop_task()


def test_fixture_provenance_privacy_and_ownd_parsing() -> None:
    """Archived #1043 F461 debug log matches SHA-256, passes privacy scan, and parses cleanly."""
    raw_bytes = FIXTURE.read_bytes()
    assert hashlib.sha256(raw_bytes).hexdigest() == SHA256
    text = raw_bytes.decode("utf-8")
    assert findings(text) == []

    readme_text = README.read_text(encoding="utf-8")
    assert findings(readme_text) == []
    assert SHA256 in readme_text

    lines = text.splitlines()
    assert len(lines) == 30
    received_frames: list[str] = []
    for line in lines:
        match = ANY_LINE.match(line)
        assert match is not None, f"Unexpected log line format: {line!r}"
        rx_match = RECEIVED.match(match.group(4))
        if rx_match:
            received_frames.append(rx_match.group(1))

    assert received_frames == [
        "*2*1000#0*0013##",
        "*#2*0013*10*10*100*000*0##",
        "*2*0*0013##",
        "*2*1000#2*0013##",
        "*#2*0013*10*12*100*000*0##",
        "*2*2*0013##",
        "*#2*0013*10*10*0*000*0##",
        "*2*0*0013##",
    ]
    for raw in received_frames:
        parsed = OWNMessage.parse(raw)
        assert isinstance(parsed, OWNAutomationEvent), f"{raw!r} parsed as {type(parsed)}"


@pytest.mark.asyncio
async def test_issue_1043_f461_set_cover_position_50_replays_and_sends_timed_stop(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay #1043 F461 frame sequence: set_cover_position(50) keeps _auto_stop and stops at 50%."""
    clock = _Clock(1000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)

    sleep_waiters: list[tuple[float, asyncio.Event]] = []
    real_sleep = asyncio.sleep

    async def _controlled_sleep(delay: float) -> None:
        if delay <= 0.05:
            await real_sleep(0)
            return
        wake = asyncio.Event()
        sleep_waiters.append((delay, wake))
        await wake.wait()

    fake_asyncio = SimpleNamespace(
        sleep=_controlled_sleep,
        Event=asyncio.Event,
        Future=asyncio.Future,
        Lock=asyncio.Lock,
        Task=asyncio.Task,
        CancelledError=asyncio.CancelledError,
        FIRST_COMPLETED=asyncio.FIRST_COMPLETED,
        create_task=asyncio.create_task,
        current_task=asyncio.current_task,
        gather=asyncio.gather,
        shield=asyncio.shield,
        wait=asyncio.wait,
        wait_for=asyncio.wait_for,
    )
    monkeypatch.setattr("custom_components.myhome.cover.asyncio", fake_asyncio)

    gateway = _FakeGateway("F461")
    cover = _build_timed_cover(hass, gateway, where="0013", travel_time=23, position=100)
    try:
        assert cover._advanced is False

        # 20:12:10.622 (+0.000 s): user sets cover slider from 100% -> 50%
        await cover.async_set_cover_position(**{ATTR_POSITION: 50})
        await real_sleep(0)

        assert len(gateway.deliveries) == 1
        cmd_down, down_written = gateway.deliveries[0]
        assert cmd_down == "*2*2*0013##"
        assert cover._stop_task is not None and not cover._stop_task.done()
        initial_gen = cover._run_generation

        # 20:12:10.687 (+0.065 s): F461 pre-move STOP translation (before *2*2*0013## write finishes)
        clock.now = 1000.065
        cover.handle_event(_parse_event("*2*1000#0*0013##"))
        assert cover._pending_cmd == "close"
        assert cover._stop_task is not None and not cover._stop_task.done()

        # 20:12:10.712 (+0.090 s): actuator answers pre-move STOP with Dimension 10 stopped @ 100%
        clock.now = 1000.090
        cover.handle_event(_parse_event("*#2*0013*10*10*100*000*0##"))
        assert cover.is_closing is True
        assert cover._pending_cmd == "close"
        assert cover._run_generation == initial_gen
        assert cover._stop_task is not None and not cover._stop_task.done()

        # 20:12:10.761 (+0.139 s): actuator plain *2*0*0013## stop echo
        clock.now = 1000.139
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover.is_closing is True
        assert cover._pending_cmd == "close"
        assert cover._run_generation == initial_gen

        # 20:12:10.808 (+0.186 s): F461 DOWN translation + command session completes *2*2*0013##
        clock.now = 1000.186
        cover.handle_event(_parse_event("*2*1000#2*0013##"))
        down_written.set_result(clock.now)
        await real_sleep(0)

        # 20:12:10.848 (+0.226 s): actuator starts closing (Dimension 10 STATUS=12, initial level 100)
        clock.now = 1000.226
        cover.handle_event(_parse_event("*#2*0013*10*12*100*000*0##"))
        await real_sleep(0)
        assert cover._motor_started.is_set()
        assert cover._move_start_time == pytest.approx(1000.226)
        assert cover._run_generation == initial_gen

        # 20:12:10.921 (+0.299 s): companion plain *2*2*0013## moving frame must NOT supersede _auto_stop
        clock.now = 1000.299
        cover.handle_event(_parse_event("*2*2*0013##"))
        await real_sleep(0)
        assert cover._run_generation == initial_gen
        assert cover._wall_settle_unsub is None
        assert cover._stop_task is not None and not cover._stop_task.done()
        assert len(sleep_waiters) == 1
        scheduled_delay, wake_auto_stop = sleep_waiters[0]
        assert scheduled_delay == pytest.approx(11.5, abs=0.05)

        # Advance 11.5 s from motor start (1000.226 + 11.5 = 1011.726): _auto_stop sends *2*0*0013##
        clock.now = 1011.726
        wake_auto_stop.set()
        await real_sleep(0)
        await real_sleep(0)

        assert len(gateway.deliveries) == 2
        cmd_stop, stop_written = gateway.deliveries[1]
        assert cmd_stop == "*2*0*0013##"
        assert cover._pending_cmd == "stop"

        # Command session writes *2*0*0013## (+0.020 s), then F461 + actuator answer:
        # on its uncalibrated 33.29 s internal scale, actuator reports level 65% (not 50%!).
        clock.now = 1011.746
        stop_written.set_result(clock.now)
        await real_sleep(0)

        clock.now = 1011.760
        cover.handle_event(_parse_event("*2*1000#0*0013##"))
        clock.now = 1011.786
        cover.handle_event(_parse_event("*#2*0013*10*10*65*000*0##"))
        clock.now = 1011.835
        cover.handle_event(_parse_event("*2*0*0013##"))

        # Timed 23 s model keeps 50% (re-anchored at 11.56 s / 23 s -> 50%), NOT clobbered to 65%!
        assert cover.is_closing is False
        assert cover.is_opening is False
        assert cover.is_closed is False
        assert cover.current_cover_position == 50
        assert cover._last_run["direction"] == "close"
        assert cover._last_run["seconds"] == pytest.approx(11.56, abs=0.05)
    finally:
        _cleanup_cover(cover)


@pytest.mark.asyncio
async def test_timed_cover_full_run_calibration_and_guided_timing_with_dim10_echoes(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full close/open, automated calibration, and guided manual timing survive pre-move Dim 10 stops."""
    clock = _Clock(2000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover.CALIBRATION_SETTLE", 0.0)

    gateway = _FakeGateway("F461")
    cover = _build_timed_cover(hass, gateway, where="0013", travel_time=20, position=100)
    try:
        # 1. Guided manual timing (2.0.2 repairs flow contract: begin_manual_timing + close + stop):
        owner = object()
        assert cover.begin_manual_timing(owner) is True
        expected_before = cover._run_generation
        await cover.async_close_cover()
        _, close_fut = gateway.deliveries[-1]
        run_gen = cover._run_generation
        assert run_gen > expected_before

        clock.now += 0.05
        cover.handle_event(_parse_event("*2*1000#0*0013##"))
        clock.now += 0.03
        cover.handle_event(_parse_event("*#2*0013*10*10*100*000*0##"))
        clock.now += 0.04
        cover.handle_event(_parse_event("*2*0*0013##"))
        close_fut.set_result(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.04
        t_motor = clock.now
        cover.handle_event(_parse_event("*#2*0013*10*12*100*000*0##"))
        cover.handle_event(_parse_event("*2*2*0013##"))

        # Guided Repairs continuous_motion invariants hold:
        assert cover._run_generation == run_gen
        assert cover.is_closing is True
        assert cover._manual_timing_owner is owner

        clock.now = t_motor + 14.0
        await cover.async_stop_cover()
        _, stop_fut = gateway.deliveries[-1]
        stop_fut.set_result(clock.now)
        await asyncio.sleep(0)
        clock.now = t_motor + 14.06
        cover.handle_event(_parse_event("*#2*0013*10*10*58*000*0##"))
        cover.handle_event(_parse_event("*2*0*0013##"))
        cover.end_manual_timing(owner)

        assert cover._last_run["seconds"] == pytest.approx(14.06, abs=0.02)
        assert cover._last_run["direction"] == "close"

        # 2. Automated _calibration_run("open"): pre-move *#2*0013*10*10*...## must NOT set _stopped_event early
        cover._calibrating = True
        cal_task = asyncio.create_task(cover._calibration_run("open"))
        await asyncio.sleep(0)
        _, cal_open_fut = gateway.deliveries[-1]
        clock.now += 0.05
        cover.handle_event(_parse_event("*#2*0013*10*10*30*000*0##"))
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert not cover._stopped_event.is_set()
        cal_open_fut.set_result(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.05
        t_cal_start = clock.now
        cover.handle_event(_parse_event("*#2*0013*10*11*30*000*0##"))
        cover.handle_event(_parse_event("*2*1*0013##"))
        await asyncio.sleep(0)
        assert not cal_task.done()

        # Actuator reaches top limit at +18.4 s and reports Dimension 10 stop @ 100%
        clock.now = t_cal_start + 18.4
        cover.handle_event(_parse_event("*#2*0013*10*10*100*000*0##"))
        cover.handle_event(_parse_event("*2*0*0013##"))
        measured_open = await cal_task
        cover._calibrating = False
        assert measured_open == pytest.approx(18.4, abs=0.02)
    finally:
        _cleanup_cover(cover)


@pytest.mark.asyncio
async def test_timed_cover_dim10_terminal_stop_lock_scope_un_echoed_stops_and_venetian(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify #959 terminal stop, INFO=14 refusal, scope isolation, un-echoed _last_run, and slat tilt."""
    clock = _Clock(3000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover.ECHO_WINDOW", 0.05)

    gateway = _FakeGateway("MH201")
    gateway.emits_cover_pre_move_stop = False
    cover = _build_timed_cover(hass, gateway, where="0013", travel_time=20, position=80)
    venetian = _build_timed_cover(
        hass,
        gateway,
        where="0014",
        travel_time=20,
        position=0,
        slat_tilt=True,
        slat_time=1.4,
    )
    try:
        # 1. Terminal interlock stop (#959): stationary Dim 10 stop arrives inside ECHO_WINDOW
        # and NO motor-start frame follows before ECHO_WINDOW expires -> aborts cleanly at 80%.
        await cover.async_set_cover_position(**{ATTR_POSITION: 40})
        _, move_fut = gateway.deliveries[-1]
        move_fut.set_result(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.01
        cover.handle_event(_parse_event("*#2*0013*10*10*80*000*0##"))
        assert cover._echo_stop_at == pytest.approx(clock.now)

        # Let _await_motion_anchor time out ECHO_WINDOW (0.05 s) -> _apply_echo_window_stop()
        assert cover._stop_task is not None
        await asyncio.wait_for(cover._stop_task, timeout=2.0)
        assert cover.is_closing is False
        assert cover.current_cover_position == 80
        assert len(gateway.deliveries) == 1  # no late stop sent

        # 2. Dimension 10 SHUTTER_INFO == 14 (command refused / locked) still aborts immediately before _handle_echo
        clock.now += 1.0
        await cover.async_set_cover_position(**{ATTR_POSITION: 40})
        _, move_fut2 = gateway.deliveries[-1]
        move_fut2.set_result(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.01
        cover.handle_event(_parse_event("*#2*0013*10*10*75*000*14##"))
        assert cover.is_closing is False
        assert cover.current_cover_position == 75
        assert cover._stop_task is None

        # 3. External Area 00 stationary Dim 10 frame during P2P echo window is NOT swallowed as own echo
        family = CoverFamily()
        family.add(cover)
        with patch("custom_components.myhome.myhome_device.Entity.__init__", return_value=None):
            area_00 = MyHOMEScopeCover(
                hass=hass,
                name="Area 00",
                entity_name=None,  # type: ignore[arg-type]
                device_id="00",
                who="2",
                where="00",
                interface=None,  # type: ignore[arg-type]
                advanced=False,
                manufacturer="BTicino",
                model="Shutter",
                gateway=gateway,  # type: ignore[arg-type]
                travel_time=20,
                scope=CoverScope.of("00", None),
            )
        area_00.hass = hass
        area_00.entity_id = "cover.area_00"
        area_00.async_write_ha_state = MagicMock()
        area_00.async_schedule_update_ha_state = MagicMock()
        family.add(area_00)

        clock.now += 1.0
        await cover.async_set_cover_position(**{ATTR_POSITION: 40})
        assert cover._stop_task is not None
        clock.now += 0.01
        cover.handle_event(_parse_event("*#2*00*10*10*60*000*0##"))
        assert cover.is_closing is False
        assert cover.current_cover_position == 60
        assert cover._stop_task is None

        # 4. Un-echoed wall runs ending on Dimension 10 stop record _last_run (intermediate & endpoint)
        t_wall_1 = clock.now + 1.0
        clock.now = t_wall_1
        cover.handle_event(_parse_event("*#2*0013*10*12*60*000*0##"))
        assert cover.is_closing is True
        clock.now = t_wall_1 + 4.0
        cover.handle_event(_parse_event("*#2*0013*10*10*40*000*0##"))
        assert cover.is_closing is False
        assert cover.current_cover_position == 40
        assert cover._last_run["seconds"] == pytest.approx(4.0, abs=0.01)
        assert cover._last_run["direction"] == "close"

        t_wall_2 = clock.now + 1.0
        clock.now = t_wall_2
        cover.handle_event(_parse_event("*#2*0013*10*12*40*000*0##"))
        clock.now = t_wall_2 + 8.0
        cover.handle_event(_parse_event("*#2*0013*10*10*0*000*0##"))
        assert cover.is_closing is False
        assert cover.is_closed is True
        assert cover.current_cover_position == 0
        assert cover._last_run["seconds"] == pytest.approx(8.0, abs=0.01)
        assert cover._position_drift_bound == 0.0

        # 5. Venetian slat pulse (_is_tilting = True) still routes stationary Dim 10 through _is_tilting
        # so external jump takeover (#868) is NOT swallowed by _handle_echo.
        venetian._attr_current_cover_tilt_position = 0
        await venetian.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
        _, tilt_fut = gateway.deliveries[-1]
        tilt_fut.set_result(clock.now)
        await asyncio.sleep(0)
        assert venetian._is_tilting is True
        # External Dim 10 jump 0 -> 50 during pulse echo window cancels tilt pulse via _end_pulse_for_takeover
        clock.now += 0.01
        venetian.handle_event(_parse_event("*#2*0014*10*10*50*000*0##"))
        assert venetian._is_tilting is False
        assert venetian.current_cover_position == 50
        assert dt_util.utcnow() is not None
    finally:
        _cleanup_cover(cover)
        _cleanup_cover(venetian)
