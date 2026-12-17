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
from custom_components.myhome.cover_motion import ECHO_WINDOW, WRITE_TIMEOUT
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
    strategy_name: str | None = None,
    allow_auto_advanced: bool = False,
    stop_before_move: bool | None = None,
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
    use_cal = cal if (not advanced and strategy_name != "simple") else None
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
            calibration=use_cal,
            min_motor_pulse=min_motor_pulse,
            slat_tilt=slat_tilt,
            slat_time=slat_time,
            strategy_name=strategy_name,
            allow_auto_advanced=allow_auto_advanced,
            stop_before_move=stop_before_move,
        )
    cover.hass = hass
    cover.entity_id = f"cover.cover_{where}"
    cover.async_write_ha_state = MagicMock()
    cover.async_schedule_update_ha_state = MagicMock()
    if position is not None and not cover._strategy.assumed_state:
        cover._attr_current_cover_position = position
        if not cover._advanced:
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

        # 3. Area 00 DIM 10 cannot change a point run. A real area STOP can still end it.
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
        assert cover.is_closing and cover._stop_task is not None
        assert cover.current_cover_position == 75
        cover.handle_event(_parse_event("*2*0*00##"))
        assert not cover.is_closing and cover._stop_task is None
        clock.now += ECHO_WINDOW + 0.1
        cover.handle_event(_parse_event("*#2*0013*10*10*60*000*0##"))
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


def _install_controlled_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[float, asyncio.Event]], object]:
    """Patch cover.asyncio.sleep so delays > 0.05 s park on deterministic events."""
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
    return sleep_waiters, real_sleep


@pytest.mark.asyncio
async def test_paired_stop_echo_both_orders_reversal_duration_and_single_use_guards(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 1: paired *2*0* <-> Dim 10 stop echoes in both orders, reversal timing, and guards."""
    clock = _Clock(4000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)
    sleep_waiters, real_sleep = _install_controlled_sleep(monkeypatch)
    assert callable(real_sleep)

    gateway = _FakeGateway("MH201")
    gateway.emits_cover_pre_move_stop = False
    cover = _build_timed_cover(
        hass,
        gateway,
        where="0013",
        travel_time=23,
        position=100,
        stop_before_move=True,
    )
    try:
        # 1. Move 100% -> 50% on MH201 (stop_before_move=True):
        move_50 = asyncio.create_task(cover.async_set_cover_position(**{ATTR_POSITION: 50}))
        await real_sleep(0)
        cmd_pre, pre_fut = gateway.deliveries[-1]
        assert cmd_pre == "*2*0*0013##"
        pre_fut.set_result(clock.now)
        await real_sleep(0)
        await real_sleep(0)
        clock.now += 0.03
        cover.handle_event(_parse_event("*2*0*0013##"))
        clock.now += 0.08
        cover.handle_event(_parse_event("*#2*0013*10*10*100*000*0##"))
        assert len(sleep_waiters) == 1
        pre_delay, wake_pre = sleep_waiters.pop(0)
        assert pre_delay == pytest.approx(0.6, abs=0.02)
        clock.now += 0.6
        wake_pre.set()
        await move_50

        cmd_down, down_fut = gateway.deliveries[-1]
        assert cmd_down == "*2*2*0013##"
        down_fut.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.04
        t_start = clock.now
        cover.handle_event(_parse_event("*#2*0013*10*12*100*000*0##"))
        cover.handle_event(_parse_event("*2*2*0013##"))
        await real_sleep(0)
        assert len(sleep_waiters) == 1
        delay_50, wake_50 = sleep_waiters.pop(0)
        assert delay_50 == pytest.approx(11.5, abs=0.05)

        # Auto-stop fires at +11.5 s (50%), and *2*0*0013## arrives BEFORE *#2*0013*10*10*65*000*0## (+80 ms)
        clock.now = t_start + 11.5
        wake_50.set()
        await real_sleep(0)
        await real_sleep(0)
        cmd_stop, stop_fut = gateway.deliveries[-1]
        assert cmd_stop == "*2*0*0013##"
        clock.now = t_start + 11.52
        stop_fut.set_result(clock.now)
        await real_sleep(0)
        gen_stop_1 = cover._run_generation

        clock.now = t_start + 11.55
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover._stop_pair_until is not None
        assert cover._stop_pair_seen == {"plain"}

        clock.now = t_start + 11.63  # +80 ms later: companion Dim 10 @ 65%
        cover.handle_event(_parse_event("*#2*0013*10*10*65*000*0##"))
        assert cover.current_cover_position == 50
        assert cover._start_position == 50
        assert cover._run_generation == gen_stop_1
        assert cover._stop_pair_until is None

        # 2. Subsequent stop_before_move reversal 50% -> 80% on 23 s cover runs full 6.90 s (30% * 23 s), NOT 3.45 s!
        rev_80 = asyncio.create_task(cover.async_set_cover_position(**{ATTR_POSITION: 80}))
        await real_sleep(0)
        cmd_rev_pre, rev_pre_fut = gateway.deliveries[-1]
        assert cmd_rev_pre == "*2*0*0013##"
        rev_pre_fut.set_result(clock.now)
        await real_sleep(0)
        await real_sleep(0)
        # Pre-move stop on MH201 also elicits *2*0* -> Dim 10 @ 65% (+80 ms) during the 0.6 s settle delay:
        clock.now += 0.03
        cover.handle_event(_parse_event("*2*0*0013##"))
        clock.now += 0.08
        cover.handle_event(_parse_event("*#2*0013*10*10*65*000*0##"))
        assert cover.current_cover_position == 50
        assert len(sleep_waiters) == 1
        rev_pre_delay, wake_rev_pre = sleep_waiters.pop(0)
        assert rev_pre_delay == pytest.approx(0.6, abs=0.02)
        clock.now += 0.6
        wake_rev_pre.set()
        await rev_80

        cmd_up, up_fut = gateway.deliveries[-1]
        assert cmd_up == "*2*1*0013##"
        assert cover._expected_run_duration == pytest.approx(6.90, abs=0.05)
        up_fut.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.04
        t_rev_start = clock.now
        cover.handle_event(_parse_event("*#2*0013*10*11*65*000*0##"))
        cover.handle_event(_parse_event("*2*1*0013##"))
        await real_sleep(0)
        assert len(sleep_waiters) == 1
        delay_80, wake_80 = sleep_waiters.pop(0)
        assert delay_80 == pytest.approx(6.90, abs=0.05)

        # 3. Dim 10 -> *2*0* order (+49 ms) consumes companion *2*0* without bumping _run_generation:
        clock.now = t_rev_start + 6.90
        wake_80.set()
        await real_sleep(0)
        await real_sleep(0)
        _, stop_fut_2 = gateway.deliveries[-1]
        clock.now = t_rev_start + 6.92
        stop_fut_2.set_result(clock.now)
        await real_sleep(0)
        gen_stop_2 = cover._run_generation

        clock.now = t_rev_start + 6.95
        cover.handle_event(_parse_event("*#2*0013*10*10*72*000*0##"))
        assert cover._stop_pair_until is not None
        assert cover._stop_pair_seen == {"dim10"}
        clock.now += 0.049
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover.current_cover_position == 80
        assert cover._run_generation == gen_stop_2
        assert cover._stop_pair_until is None

        # 4a. Second same-kind stop frame is NOT swallowed by companion guard:
        clock.now += 2.0
        await cover.async_stop_cover()
        _, s_fut = gateway.deliveries[-1]
        s_fut.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.02
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover._stop_pair_until is not None
        gen_before_dup = cover._run_generation
        clock.now += 0.03
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover._stop_pair_until is None
        assert cover._run_generation == gen_before_dup + 1
        clock.now += 0.02
        cover.handle_event(_parse_event("*#2*0013*10*10*65*000*0##"))
        assert cover.current_cover_position == 65

        # 4b. Stop arriving AFTER ECHO_WINDOW expiry is NOT swallowed:
        cover._attr_current_cover_position = 50
        cover._start_position = 50
        clock.now += 2.0
        await cover.async_stop_cover()
        _, s_fut2 = gateway.deliveries[-1]
        s_fut2.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.02
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover._stop_pair_until is not None
        clock.now += ECHO_WINDOW + 0.05
        cover.handle_event(_parse_event("*#2*0013*10*10*62*000*0##"))
        assert cover._stop_pair_until is None
        assert cover.current_cover_position == 62

        # 4c. Moving frame, translation frame, and new _begin_command clear _stop_pair_until:
        clock.now += 2.0
        await cover.async_stop_cover()
        gateway.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.02
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover._stop_pair_until is not None
        clock.now += 0.02
        cover.handle_event(_parse_event("*2*1*0013##"))  # moving frame clears pair
        assert cover._stop_pair_until is None
        clock.now += 1.0
        cover.handle_event(_parse_event("*#2*0013*10*10*70*000*0##"))
        assert cover.current_cover_position == 70

        clock.now += 2.0
        await cover.async_stop_cover()
        gateway.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.02
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover._stop_pair_until is not None
        clock.now += 0.02
        cover.handle_event(_parse_event("*2*1000#1*0013##"))  # translation frame clears pair
        assert cover._stop_pair_until is None

        clock.now += 2.0
        await cover.async_stop_cover()
        gateway.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.02
        cover.handle_event(_parse_event("*2*0*0013##"))
        assert cover._stop_pair_until is not None
        await cover.async_stop_cover()  # _begin_command clears pair
        assert cover._stop_pair_until is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.asyncio
async def test_dim10_stop_run_generation_in_flight_repairs_idle_poll_promotion_and_scope_pre_move(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 2: _run_generation incremented on active/in-flight Dim 10 stops; idle & promotion preserved."""
    clock = _Clock(5000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)
    sleep_waiters, real_sleep = _install_controlled_sleep(monkeypatch)
    assert callable(real_sleep)

    gateway = _FakeGateway("MH201")
    gateway.emits_cover_pre_move_stop = False
    cover = _build_timed_cover(hass, gateway, where="0013", travel_time=20, position=80)
    promo_cover = _build_timed_cover(
        hass,
        gateway,
        where="0017",
        travel_time=20,
        position=80,
        allow_auto_advanced=True,
    )
    pre_cover = _build_timed_cover(
        hass,
        gateway,
        where="0012",
        travel_time=20,
        position=80,
        stop_before_move=True,
    )
    family = CoverFamily()
    family.add(cover)
    family.add(pre_cover)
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

    try:
        # Scope cover receiving its own *2*0*00## stop echo does NOT arm _stop_pair_until:
        await area_00.async_stop_cover()
        gateway.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.01
        area_00.handle_event(_parse_event("*2*0*00##"))
        assert area_00._stop_pair_until is None

        # 1a. Area DIM 10 is ignored while _async_move() is pending. A real area STOP takes over.
        orig_send = gateway.send
        captured_gens: list[int] = []

        async def _send_with_area_stop(command: object, **kw: object) -> asyncio.Future[float]:
            fut = await orig_send(command, **kw)
            if str(command) == "*2*2*0013##":
                captured_gens.append(cover._run_generation)
                clock.now += 0.01
                cover.handle_event(_parse_event("*#2*00*10*10*60*000*0##"))
                assert cover._run_generation == captured_gens[-1]
                assert cover.current_cover_position == 80
                cover.handle_event(_parse_event("*2*0*00##"))
            return fut

        gateway.send = _send_with_area_stop  # type: ignore[method-assign]
        await cover.async_set_cover_position(**{ATTR_POSITION: 40})
        gateway.send = orig_send  # type: ignore[method-assign]

        assert len(captured_gens) == 1
        assert cover._run_generation == captured_gens[0] + 1
        assert cover._stop_task is None
        assert cover.is_closing is False
        assert cover.current_cover_position == 80
        assert cover._echo_until is None
        # Resolving fut afterwards in _on_written must NOT re-open _echo_until:
        clock.now += 0.02
        gateway.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        assert cover._echo_until is None

        # 1b. P2P stationary Dim 10 stop arriving while await _async_move() is pending after echo expiry:
        captured_gens.clear()

        async def _send_with_expired_p2p_stop(command: object, **kw: object) -> asyncio.Future[float]:
            fut = await orig_send(command, **kw)
            if str(command) == "*2*2*0013##":
                captured_gens.append(cover._run_generation)
                clock.now += WRITE_TIMEOUT + ECHO_WINDOW + 0.1
                cover.handle_event(_parse_event("*#2*0013*10*10*55*000*0##"))
            return fut

        gateway.send = _send_with_expired_p2p_stop  # type: ignore[method-assign]
        await cover.async_set_cover_position(**{ATTR_POSITION: 40})
        gateway.send = orig_send  # type: ignore[method-assign]

        assert len(captured_gens) == 1
        assert cover._run_generation == captured_gens[0] + 1
        assert cover._stop_task is None
        assert cover.current_cover_position == 55
        clock.now += 0.02
        gateway.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        assert cover._echo_until is None

        # 1c. Only an actual area STOP supersedes the pending point STOP.
        captured_gens.clear()

        async def _send_stop_with_area_dim10(command: object, **kw: object) -> asyncio.Future[float]:
            fut = await orig_send(command, **kw)
            if str(command) == "*2*0*0013##":
                captured_gens.append(cover._run_generation)
                clock.now += 0.01
                cover.handle_event(_parse_event("*#2*00*10*10*45*000*0##"))
                assert cover._run_generation == captured_gens[-1]
                assert cover.current_cover_position == 55
                cover.handle_event(_parse_event("*2*0*00##"))
            return fut

        gateway.send = _send_stop_with_area_dim10  # type: ignore[method-assign]
        await cover.async_stop_cover()
        gateway.send = orig_send  # type: ignore[method-assign]
        assert len(captured_gens) == 1
        assert cover._run_generation == captured_gens[0] + 1
        assert cover.current_cover_position == 55
        clock.now += 0.02
        gateway.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        assert cover._echo_until is None

        # 2. Guided Repairs manual timing interrupted by external stationary Dim 10 stop outside echo window:
        owner = object()
        assert cover.begin_manual_timing(owner) is True
        await cover.async_close_cover()
        _, close_fut = gateway.deliveries[-1]
        close_fut.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.04
        cover.handle_event(_parse_event("*#2*0013*10*12*55*000*0##"))
        cover.handle_event(_parse_event("*2*2*0013##"))
        expected_gen = cover._run_generation
        clock.now += ECHO_WINDOW + 2.0
        cover.handle_event(_parse_event("*#2*0013*10*10*30*000*0##"))
        assert cover.is_closing is False
        assert cover._run_generation != expected_gen
        cover.end_manual_timing(owner)

        # 3. Completely idle stationary Dim 10 status poll does NOT increment _run_generation (repairs.py:1132):
        clock.now += 2.0
        assert cover.is_opening is False and cover.is_closing is False and cover._pending_cmd is None
        open_stopped_gen = cover._run_generation
        cover.handle_event(_parse_event("*#2*0013*10*10*50*000*0##"))
        assert cover.current_cover_position == 50
        assert cover._run_generation == open_stopped_gen

        # Mid-move auto-promotion (allow_auto_advanced=True, promoted=True) preserves hand_off_gen
        # so _handoff_timed_target() sends native Dimension 11 target (not invalidated by a second bump):
        await promo_cover.async_set_cover_position(**{ATTR_POSITION: 40})
        gateway.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        clock.now += ECHO_WINDOW + 0.2
        gen_before_promo = promo_cover._run_generation
        promo_cover.handle_event(_parse_event("*#2*0017*10*10*65*000*0##"))
        assert promo_cover._advanced is True
        assert promo_cover.current_cover_position == 65
        assert promo_cover._run_generation == gen_before_promo + 1  # only _promote_to_native_strategy's bump!
        await real_sleep(0)
        await real_sleep(0)
        assert gateway.deliveries[-1][0] == "*#2*17*#11#001*40##"

        # 4. An area STOP supersedes _async_stop_before_move, a scope DIM 10 does not.
        sleep_waiters.clear()
        pre_move_task = asyncio.create_task(
            pre_cover.async_set_cover_position(**{ATTR_POSITION: 40})
        )
        await real_sleep(0)
        cmd_pre_stop, pre_stop_fut = gateway.deliveries[-1]
        assert cmd_pre_stop == "*2*0*0012##"
        pre_stop_fut.set_result(clock.now)
        await real_sleep(0)
        await real_sleep(0)
        assert pre_cover._pre_move_stop_gen == pre_cover._run_generation
        pre_gen = pre_cover._run_generation
        deliveries_before = len(gateway.deliveries)

        # Own P2P stop echo pair during pre-move settle does NOT supersede _async_stop_before_move:
        clock.now += 0.02
        pre_cover.handle_event(_parse_event("*2*0*0012##"))
        clock.now += 0.03
        pre_cover.handle_event(_parse_event("*#2*0012*10*10*80*000*0##"))
        assert pre_cover._run_generation == pre_gen

        # Keep the pre-move generation until the real area command arrives.
        clock.now += 0.05
        pre_cover.handle_event(_parse_event("*#2*00*10*10*60*000*0##"))
        assert pre_cover._run_generation == pre_gen
        assert pre_cover.current_cover_position == 80
        pre_cover.handle_event(_parse_event("*2*0*00##"))
        assert pre_cover._run_generation == pre_gen + 1

        assert len(sleep_waiters) == 1
        _, wake_pre_settle = sleep_waiters.pop(0)
        wake_pre_settle.set()
        await pre_move_task
        assert len(gateway.deliveries) == deliveries_before  # no *2*2*0012## sent!
        assert pre_cover._stop_task is None
    finally:
        _cleanup_cover(cover)
        _cleanup_cover(promo_cover)
        _cleanup_cover(pre_cover)
        _cleanup_cover(area_00)


@pytest.mark.asyncio
async def test_timed_venetian_blind_f461_pre_move_and_pulse_stop_vs_mh201_takeover(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 3: timed Venetian blind on F461 ignores pre-move & paired pulse-stop Dim 10; MH201 keeps #868."""
    clock = _Clock(6000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)
    sleep_waiters, real_sleep = _install_controlled_sleep(monkeypatch)
    assert callable(real_sleep)

    f461 = _FakeGateway("F461")
    f461.emits_cover_pre_move_stop = True
    venetian = _build_timed_cover(
        hass,
        f461,
        where="0014",
        travel_time=23,
        position=50,
        slat_tilt=True,
        slat_time=1.4,
    )

    mh201 = _FakeGateway("MH201")
    mh201.emits_cover_pre_move_stop = False
    mh_venetian = _build_timed_cover(
        hass,
        mh201,
        where="0014",
        travel_time=23,
        position=0,
        slat_tilt=True,
        slat_time=1.4,
    )
    try:
        # 1a. F461 timed Venetian: pre-move Dim 10 + *2*0* ignored, then stop_in_flight (Dim 10 before stop_written):
        venetian._attr_current_cover_tilt_position = 0
        await venetian.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
        await real_sleep(0)
        cmd_up, up_written = f461.deliveries[-1]
        assert cmd_up == "*2*1*0014##"
        assert venetian._is_tilting is True
        assert venetian._stop_task is not None and not venetian._stop_task.done()

        # Pre-move STOP translation + uncalibrated Dim 10 @ 65% + plain *2*0*:
        clock.now += 0.04
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        clock.now += 0.03
        venetian.handle_event(_parse_event("*#2*0014*10*10*65*000*0##"))
        assert venetian._move_confirmed is False
        assert venetian._is_tilting is True
        assert venetian._stop_task is not None and not venetian._stop_task.done()
        assert venetian.current_cover_position == 50
        clock.now += 0.04
        venetian.handle_event(_parse_event("*2*0*0014##"))
        assert venetian._is_tilting is True
        assert venetian.current_cover_position == 50

        # UP translation + write completion + motor-start Dim 10 STATUS=11 @ 65% + companion *2*1*:
        clock.now += 0.04
        venetian.handle_event(_parse_event("*2*1000#1*0014##"))
        up_written.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.03
        t_pulse_a = clock.now
        venetian.handle_event(_parse_event("*#2*0014*10*11*65*000*0##"))
        assert venetian._move_confirmed is True
        assert venetian._tilt_start_time == pytest.approx(t_pulse_a)
        assert venetian.current_cover_position == 50
        clock.now += 0.04
        venetian.handle_event(_parse_event("*2*1*0014##"))
        await real_sleep(0)
        assert venetian.current_cover_position == 50
        assert len(sleep_waiters) == 1
        pulse_delay_a, wake_pulse_a = sleep_waiters.pop(0)
        assert pulse_delay_a == pytest.approx(0.66, abs=0.06)

        # Wake pulse auto-stop at +0.70 s -> queues *2*0*0014## (stop_written unresolved -> stop_in_flight):
        clock.now = t_pulse_a + 0.70
        wake_pulse_a.set()
        await real_sleep(0)
        await real_sleep(0)
        cmd_stop_a, stop_written_a = f461.deliveries[-1]
        assert cmd_stop_a == "*2*0*0014##"
        assert not stop_written_a.done()

        # Dim 10 arrives BEFORE stop_written_a resolves, followed by companion *2*0*:
        clock.now = t_pulse_a + 0.72
        venetian.handle_event(_parse_event("*#2*0014*10*10*65*000*0##"))
        assert venetian._is_tilting is False
        assert venetian.current_cover_position == 50
        assert venetian.current_cover_tilt_position == pytest.approx(51, abs=2)
        gen_after_in_flight = venetian._run_generation
        clock.now = t_pulse_a + 0.76
        venetian.handle_event(_parse_event("*2*0*0014##"))
        assert venetian.current_cover_position == 50
        assert venetian._run_generation == gen_after_in_flight
        assert venetian._stop_pair_until is None
        stop_written_a.set_result(t_pulse_a + 0.73)
        await real_sleep(0)
        assert venetian.current_cover_position == 50

        # 1a-ii. stop_in_flight with *2*0* arriving BEFORE stop_written resolves, followed by Dim 10:
        clock.now += 2.0
        venetian._attr_current_cover_tilt_position = 0
        await venetian.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
        await real_sleep(0)
        _, up_written_a2 = f461.deliveries[-1]
        up_written_a2.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.03
        t_pulse_a2 = clock.now
        venetian.handle_event(_parse_event("*#2*0014*10*11*65*000*0##"))
        venetian.handle_event(_parse_event("*2*1*0014##"))
        await real_sleep(0)
        _, wake_pulse_a2 = sleep_waiters.pop(0)
        clock.now = t_pulse_a2 + 0.70
        wake_pulse_a2.set()
        await real_sleep(0)
        await real_sleep(0)
        _, stop_written_a2 = f461.deliveries[-1]
        assert not stop_written_a2.done()

        clock.now = t_pulse_a2 + 0.72
        venetian.handle_event(_parse_event("*2*0*0014##"))
        assert venetian._is_tilting is False
        assert venetian._stop_pair_seen == {"plain"}
        gen_after_plain_a2 = venetian._run_generation
        clock.now = t_pulse_a2 + 0.80
        venetian.handle_event(_parse_event("*#2*0014*10*10*65*000*0##"))
        assert venetian._stop_pair_until is None
        assert venetian.current_cover_position == 50
        assert venetian._run_generation == gen_after_plain_a2
        stop_written_a2.set_result(t_pulse_a2 + 0.75)
        await real_sleep(0)

        # 1b-i. Post-write pulse stop (stop_written resolves FIRST), then Dim 10 -> *2*0*:
        clock.now += 2.0
        venetian._attr_current_cover_tilt_position = 0
        await venetian.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
        await real_sleep(0)
        _, up_written_b1 = f461.deliveries[-1]
        clock.now += 0.03
        venetian.handle_event(_parse_event("*#2*0014*10*10*65*000*0##"))
        venetian.handle_event(_parse_event("*2*0*0014##"))
        up_written_b1.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.03
        t_pulse_b1 = clock.now
        venetian.handle_event(_parse_event("*#2*0014*10*11*65*000*0##"))
        venetian.handle_event(_parse_event("*2*1*0014##"))
        await real_sleep(0)
        _, wake_pulse_b1 = sleep_waiters.pop(0)
        clock.now = t_pulse_b1 + 0.70
        wake_pulse_b1.set()
        await real_sleep(0)
        await real_sleep(0)
        _, stop_written_b1 = f461.deliveries[-1]
        stop_written_b1.set_result(clock.now)
        await real_sleep(0)
        assert venetian._is_tilting is False
        assert venetian.current_cover_tilt_position == 50
        assert venetian._stop_pair_until is not None
        gen_b1 = venetian._run_generation

        clock.now += 0.001
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        assert venetian._stop_pair_until is not None
        assert venetian._stop_pair_translation_seen is True
        assert venetian._run_generation == gen_b1
        assert venetian.current_cover_position == 50
        assert venetian.current_cover_tilt_position == 50

        clock.now += 0.03
        venetian.handle_event(_parse_event("*#2*0014*10*10*32*001*15##"))
        assert venetian._stop_pair_until is not None  # waiting for companion *2*0*
        assert venetian.current_cover_position == 50
        assert venetian.current_cover_tilt_position == 50
        clock.now += 0.045
        venetian.handle_event(_parse_event("*2*0*0014##"))
        assert venetian._stop_pair_until is None
        assert venetian.current_cover_position == 50
        assert venetian.current_cover_tilt_position == 50
        assert venetian._run_generation == gen_b1

        # 1b-ii. Post-write pulse stop (stop_written resolves FIRST), then *2*1000#0* -> *2*0* -> Dim 10:
        clock.now += 2.0
        venetian._attr_current_cover_tilt_position = 0
        await venetian.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
        await real_sleep(0)
        _, up_written_b2 = f461.deliveries[-1]
        up_written_b2.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.03
        t_pulse_b2 = clock.now
        venetian.handle_event(_parse_event("*#2*0014*10*11*65*000*0##"))
        venetian.handle_event(_parse_event("*2*1*0014##"))
        await real_sleep(0)
        _, wake_pulse_b2 = sleep_waiters.pop(0)
        clock.now = t_pulse_b2 + 0.70
        wake_pulse_b2.set()
        await real_sleep(0)
        await real_sleep(0)
        _, stop_written_b2 = f461.deliveries[-1]
        stop_written_b2.set_result(clock.now)
        await real_sleep(0)
        gen_b2 = venetian._run_generation

        clock.now += 0.001
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        assert venetian._stop_pair_until is not None
        assert venetian._stop_pair_translation_seen is True
        assert venetian._run_generation == gen_b2
        assert venetian.current_cover_position == 50
        assert venetian.current_cover_tilt_position == 50

        clock.now += 0.03
        venetian.handle_event(_parse_event("*2*0*0014##"))
        assert venetian._stop_pair_until is not None  # waiting for companion Dim 10
        clock.now += 0.08
        venetian.handle_event(_parse_event("*#2*0014*10*10*32*001*15##"))
        assert venetian._stop_pair_until is None
        assert venetian.current_cover_position == 50
        assert venetian.current_cover_tilt_position == 50
        assert venetian._run_generation == gen_b2

        # 2. MH201 (emits_cover_pre_move_stop = False): external stationary Dim 10 jump 0 -> 50
        # during pulse echo window STILL cancels tilt pulse via _end_pulse_for_takeover() (#868):
        mh_venetian._attr_current_cover_tilt_position = 0
        await mh_venetian.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
        await real_sleep(0)
        mh201.deliveries[-1][1].set_result(clock.now)
        await real_sleep(0)
        assert mh_venetian._is_tilting is True
        clock.now += 0.01
        mh_venetian.handle_event(_parse_event("*#2*0014*10*10*50*000*0##"))
        assert mh_venetian._is_tilting is False
        assert mh_venetian.current_cover_position == 50
    finally:
        _cleanup_cover(venetian)
        _cleanup_cover(mh_venetian)


@pytest.mark.asyncio
async def test_simple_strategy_assumed_state_invariance_on_stationary_dim10_frames(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 4: SimpleUpDownStopStrategy keeps position/start/drift None across all Dim 10 stop branches."""
    clock = _Clock(7000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)

    gateway = _FakeGateway("MH201")
    gateway.emits_cover_pre_move_stop = False
    simple = _build_timed_cover(
        hass,
        gateway,
        where="0015",
        position=None,
        strategy_name="simple",
    )
    adv_venetian = _build_timed_cover(
        hass,
        gateway,
        where="0016",
        position=50,
        slat_tilt=True,
        advanced=True,
    )
    cal_venetian = _build_timed_cover(
        hass,
        gateway,
        where="0019",
        position=50,
        slat_tilt=True,
    )
    try:
        assert simple._strategy.assumed_state is True
        assert simple.assumed_state is True
        assert simple._attr_current_cover_position is None

        # (a) dim10_info == 14 refusal while moving unconfirmed (75 -> open, 0 -> closed):
        await simple.async_close_cover()
        clock.now += 0.01
        simple.handle_event(_parse_event("*#2*0015*10*10*75*000*14##"))
        assert simple.is_closing is False
        assert simple._attr_current_cover_position is None
        assert simple._start_position is None
        assert simple._position_drift_bound is None
        assert simple.is_closed is False

        clock.now += 1.0
        await simple.async_close_cover()
        clock.now += 0.01
        simple.handle_event(_parse_event("*#2*0015*10*10*0*000*14##"))
        assert simple._attr_current_cover_position is None
        assert simple._start_position is None
        assert simple._position_drift_bound is None
        assert simple.is_closed is True

        # Also verify dim10_info == 14 on tilting, advanced=True, and _calibrating=True covers:
        cal_venetian._is_tilting = True
        cal_venetian._move_confirmed = False
        cal_venetian.handle_event(_parse_event("*#2*0019*10*10*50*000*14##"))
        assert cal_venetian._is_tilting is False

        adv_venetian._attr_is_closing = True
        adv_venetian._move_confirmed = False
        adv_venetian.handle_event(_parse_event("*#2*0016*10*10*75*000*14##"))
        assert adv_venetian.current_cover_position == 75

        cal_venetian._calibrating = True
        cal_venetian._attr_is_closing = True
        cal_venetian._move_confirmed = False
        cal_venetian._position_drift_bound = 1.5
        cal_venetian.handle_event(_parse_event("*#2*0019*10*10*75*000*14##"))
        assert cal_venetian.current_cover_position == 75
        assert cal_venetian._position_drift_bound == 1.5
        cal_venetian._calibrating = False

        # (b) _is_tilting else-branch on assumed_state=True (and advanced/calibrating/timed unchanged poll):
        simple._is_tilting = True
        simple._tilt_direction = "open"
        simple.handle_event(_parse_event("*#2*0015*10*10*75*000*0##"))
        assert simple._attr_current_cover_position is None
        assert simple._start_position is None
        assert simple._position_drift_bound is None
        assert simple.is_closed is False

        # Message without explicit is_closed falls back to position == 0 while keeping position None:
        raw_no_is_closed = SimpleNamespace(
            where="0015",
            current_position=0,
            dimension=10,
            _what=10,
            is_opening=False,
            is_closing=False,
            is_closed=None,
        )
        simple.handle_event(raw_no_is_closed)  # type: ignore[arg-type]
        assert simple._attr_current_cover_position is None
        assert simple.is_closed is True
        simple._is_tilting = False

        adv_venetian._attr_current_cover_position = 50
        adv_venetian._is_tilting = True
        adv_venetian._tilt_direction = "open"
        adv_venetian.handle_event(_parse_event("*#2*0016*10*10*50*000*0##"))
        assert adv_venetian.current_cover_position == 50
        adv_venetian.handle_event(_parse_event("*2*0*0016##"))
        assert adv_venetian._is_tilting is False
        assert adv_venetian._stop_pair_until is None

        cal_venetian._attr_current_cover_position = 50
        cal_venetian._calibrating = True
        cal_venetian._is_tilting = True
        cal_venetian._tilt_direction = "open"
        cal_venetian._position_drift_bound = 1.5
        cal_venetian.handle_event(_parse_event("*#2*0019*10*10*50*000*0##"))
        assert cal_venetian._position_drift_bound == 1.5
        cal_venetian._calibrating = False
        cal_venetian.handle_event(_parse_event("*#2*0019*10*10*50*000*0##"))
        assert cal_venetian._position_drift_bound == 0.0
        cal_venetian._is_tilting = False

        # (c) Main stationary `if position is not None:` branch (idle 75 & 0, no-is_closed fallback, moving run):
        clock.now += 2.0
        simple.handle_event(_parse_event("*#2*0015*10*10*75*000*0##"))
        assert simple._attr_current_cover_position is None
        assert simple._start_position is None
        assert simple._position_drift_bound is None
        assert simple.is_closed is False

        simple.handle_event(raw_no_is_closed)  # type: ignore[arg-type]
        assert simple._attr_current_cover_position is None
        assert simple.is_closed is True

        clock.now += 1.0
        simple.handle_event(_parse_event("*#2*0015*10*10*0*000*0##"))
        assert simple._attr_current_cover_position is None
        assert simple._start_position is None
        assert simple._position_drift_bound is None
        assert simple.is_closed is True

        t_move = clock.now + 1.0
        clock.now = t_move
        simple.handle_event(_parse_event("*#2*0015*10*12*75*000*0##"))
        assert simple.is_closing is True
        clock.now = t_move + 5.0
        simple.handle_event(_parse_event("*#2*0015*10*10*0*000*0##"))
        assert simple.is_closing is False
        assert simple._last_run["seconds"] == pytest.approx(5.0, abs=0.01)
        assert simple._attr_current_cover_position is None
        assert simple._start_position is None
        assert simple._position_drift_bound is None
        assert simple.is_closed is True
    finally:
        _cleanup_cover(simple)
        _cleanup_cover(adv_venetian)
        _cleanup_cover(cal_venetian)


@pytest.mark.asyncio
async def test_unknown_timed_cover_at_physical_limit_learns_endpoint_without_false_stop_before_move(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 5: unknown timed cover at 100%/0% learns endpoint from Dim 10 stop without learning stop_before_move."""
    clock = _Clock(8000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover.ECHO_WINDOW", 0.05)

    unprofiled = _FakeGateway("UnprofiledGW")
    unprofiled.emits_cover_pre_move_stop = None  # type: ignore[assignment]

    cov_open = _build_timed_cover(hass, unprofiled, where="0013", travel_time=20, position=None)
    cov_close = _build_timed_cover(hass, unprofiled, where="0014", travel_time=20, position=None)
    cov_mid = _build_timed_cover(hass, unprofiled, where="0015", travel_time=20, position=None)
    try:
        # 1. async_open_cover() when already physically at 100%:
        assert cov_open.current_cover_position is None
        assert cov_open.is_closed is None
        await cov_open.async_open_cover()
        unprofiled.deliveries[-1][1].set_result(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.01
        cov_open.handle_event(_parse_event("*#2*0013*10*10*100*000*0##"))
        clock.now += 0.01
        cov_open.handle_event(_parse_event("*2*0*0013##"))
        assert cov_open._stop_task is not None
        await asyncio.wait_for(cov_open._stop_task, timeout=2.0)

        assert cov_open.is_opening is False
        assert cov_open.current_cover_position == 100
        assert cov_open._start_position == 100
        assert cov_open.is_closed is False
        assert cov_open._position_drift_bound == 0.0
        assert cov_open._learned_stop_before_move is False

        # 2. async_close_cover() when already physically at 0%:
        clock.now += 1.0
        await cov_close.async_close_cover()
        unprofiled.deliveries[-1][1].set_result(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.01
        cov_close.handle_event(_parse_event("*#2*0014*10*10*0*000*0##"))
        clock.now += 0.01
        cov_close.handle_event(_parse_event("*2*0*0014##"))
        assert cov_close._stop_task is not None
        await asyncio.wait_for(cov_close._stop_task, timeout=2.0)

        assert cov_close.is_closing is False
        assert cov_close.current_cover_position == 0
        assert cov_close._start_position == 0
        assert cov_close.is_closed is True
        assert cov_close._position_drift_bound == 0.0
        assert cov_close._learned_stop_before_move is False

        # 3. Contrast: unfollowed mid-travel stop (stop_pos = 50 on open) DOES learn _learned_stop_before_move:
        clock.now += 1.0
        await cov_mid.async_open_cover()
        unprofiled.deliveries[-1][1].set_result(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.01
        cov_mid.handle_event(_parse_event("*#2*0015*10*10*50*000*0##"))
        clock.now += 0.01
        cov_mid.handle_event(_parse_event("*2*0*0015##"))
        assert cov_mid._stop_task is not None
        await asyncio.wait_for(cov_mid._stop_task, timeout=2.0)

        assert cov_mid.is_opening is False
        assert cov_mid.current_cover_position == 50
        assert cov_mid._start_position == 50
        assert cov_mid.is_closed is False
        assert cov_mid._position_drift_bound == 0.0
        assert cov_mid._learned_stop_before_move is True
    finally:
        _cleanup_cover(cov_open)
        _cleanup_cover(cov_close)
        _cleanup_cover(cov_mid)


@pytest.mark.asyncio
async def test_timed_venetian_post_write_stop_translation_guards_and_scope_follower(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #1044 audit: single-use *2*1000#0* guard & scope-follower timed Venetian pulse stop."""
    clock = _Clock(8000.0)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)
    sleep_waiters, real_sleep = _install_controlled_sleep(monkeypatch)

    f461 = _FakeGateway("F461")
    f461.emits_cover_pre_move_stop = True

    venetian = _build_timed_cover(
        hass,
        f461,
        where="0014",
        travel_time=23,
        position=50,
        slat_tilt=True,
        slat_time=1.4,
    )
    member = _build_timed_cover(
        hass,
        f461,
        where="0015",
        travel_time=23,
        position=50,
        slat_tilt=True,
        slat_time=1.4,
    )
    family = CoverFamily()
    family.add(member)
    with patch("custom_components.myhome.myhome_device.Entity.__init__", return_value=None):
        area_00 = MyHOMEScopeCover(
            hass=hass,
            name="Area 00 Venetian",
            entity_name=None,  # type: ignore[arg-type]
            device_id="00",
            who="2",
            where="00",
            interface=None,  # type: ignore[arg-type]
            advanced=False,
            manufacturer="BTicino",
            model="Venetian",
            gateway=f461,  # type: ignore[arg-type]
            travel_time=23,
            slat_tilt=True,
            slat_time=1.4,
            scope=CoverScope.of("00", None),
        )
    area_00.hass = hass
    area_00.entity_id = "cover.area_00_venetian"
    area_00.async_write_ha_state = MagicMock()
    area_00.async_schedule_update_ha_state = MagicMock()
    family.add(area_00)

    async def _run_point_pulse(target_tilt: int) -> tuple[float, asyncio.Future[float]]:
        await venetian.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: target_tilt})
        await real_sleep(0)
        _, dir_written = f461.deliveries[-1]
        dir_written.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.03
        t_start = clock.now
        venetian.handle_event(_parse_event("*#2*0014*10*11*65*000*0##"))
        venetian.handle_event(_parse_event("*2*1*0014##"))
        await real_sleep(0)
        _, wake = sleep_waiters.pop(0)
        clock.now = t_start + 0.70
        wake.set()
        await real_sleep(0)
        await real_sleep(0)
        _, stop_fut = f461.deliveries[-1]
        return t_start, stop_fut

    try:
        # 1a. Second *2*1000#0* clears _stop_pair_until and bumps _run_generation:
        venetian._attr_current_cover_tilt_position = 0
        _, stop_fut_1 = await _run_point_pulse(50)
        stop_fut_1.set_result(clock.now)
        await real_sleep(0)
        gen_1 = venetian._run_generation
        clock.now += 0.001
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        assert venetian._stop_pair_until is not None
        assert venetian._stop_pair_translation_seen is True
        assert venetian._run_generation == gen_1
        clock.now += 0.005
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        assert venetian._stop_pair_until is None
        assert venetian._stop_pair_translation_seen is False
        assert venetian._run_generation == gen_1 + 1

        # 1b. *2*1000#0* arriving AFTER a status frame (_stop_pair_seen non-empty) clears _stop_pair_until:
        clock.now += 2.0
        venetian._attr_current_cover_tilt_position = 0
        _, stop_fut_2 = await _run_point_pulse(50)
        stop_fut_2.set_result(clock.now)
        await real_sleep(0)
        gen_2 = venetian._run_generation
        clock.now += 0.02
        venetian.handle_event(_parse_event("*#2*0014*10*10*32*001*15##"))
        assert venetian._stop_pair_until is not None
        assert venetian._stop_pair_seen == {"dim10"}
        clock.now += 0.01
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        assert venetian._stop_pair_until is None
        assert venetian._run_generation == gen_2 + 1

        # 1c. Direction translation (*2*1000#1*) clears _stop_pair_until immediately:
        clock.now += 2.0
        venetian._attr_current_cover_tilt_position = 0
        _, stop_fut_3 = await _run_point_pulse(50)
        stop_fut_3.set_result(clock.now)
        await real_sleep(0)
        assert venetian._stop_pair_until is not None
        clock.now += 0.01
        venetian.handle_event(_parse_event("*2*1000#1*0014##"))
        assert venetian._stop_pair_until is None

        # 1d. In-flight *2*1000#0* arriving while _is_tilting is True (before stop_written resolves)
        # arms _stop_pair_until with _stop_pair_translation_seen=True, consumes paired Dim 10 + *2*0*,
        # and does not swallow a second *2*1000#0*:
        clock.now += 2.0
        venetian._attr_current_cover_tilt_position = 0
        _, stop_fut_4 = await _run_point_pulse(50)
        assert not stop_fut_4.done()
        assert venetian._is_tilting is True
        clock.now += 0.005
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        assert venetian._is_tilting is False
        assert venetian._stop_pair_until is not None
        assert venetian._stop_pair_translation_seen is True
        gen_4 = venetian._run_generation
        # A second *2*1000#0* would clear _stop_pair_until; verify first that Dim 10 + *2*0* are consumed:
        clock.now += 0.03
        venetian.handle_event(_parse_event("*#2*0014*10*10*32*001*15##"))
        assert venetian._stop_pair_until is not None
        clock.now += 0.045
        venetian.handle_event(_parse_event("*2*0*0014##"))
        assert venetian._stop_pair_until is None
        assert venetian.current_cover_position == 50
        assert venetian.current_cover_tilt_position == 50
        assert venetian._run_generation == gen_4
        stop_fut_4.set_result(clock.now)
        await real_sleep(0)

        # Verify second *2*1000#0* after in-flight *2*1000#0* is NOT swallowed:
        clock.now += 2.0
        venetian._attr_current_cover_tilt_position = 0
        _, stop_fut_5 = await _run_point_pulse(50)
        clock.now += 0.005
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        assert venetian._stop_pair_translation_seen is True
        gen_5 = venetian._run_generation
        clock.now += 0.005
        venetian.handle_event(_parse_event("*2*1000#0*0014##"))
        assert venetian._stop_pair_until is None
        assert venetian._run_generation == gen_5 + 1
        stop_fut_5.set_result(clock.now)
        await real_sleep(0)

        # 2. Scope-follower timed Venetian pulse stop (Audit item #2):
        clock.now += 2.0
        member._attr_current_cover_tilt_position = 0
        await area_00.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
        await real_sleep(0)
        assert member._tilt_follows is area_00
        assert member._is_tilting is True
        cmd_scope_up, scope_up_written = f461.deliveries[-1]
        assert cmd_scope_up == "*2*1*00##"

        # Pre-move STOP translation + member Dim 10 + *2*0* before motor start:
        clock.now += 0.03
        area_00.handle_event(_parse_event("*2*1000#0*00##"))
        member.handle_event(_parse_event("*2*1000#0*00##"))
        clock.now += 0.02
        member.handle_event(_parse_event("*#2*0015*10*10*32*000*0##"))
        member.handle_event(_parse_event("*2*0*0015##"))
        assert member._is_tilting is True
        assert member.current_cover_position == 50

        # Motor start frames:
        scope_up_written.set_result(clock.now)
        await real_sleep(0)
        clock.now += 0.03
        t_scope_pulse = clock.now
        area_00.handle_event(_parse_event("*2*1*00##"))
        member.handle_event(_parse_event("*#2*0015*10*11*32*000*0##"))
        member.handle_event(_parse_event("*2*1*00##"))
        await real_sleep(0)
        _, wake_scope_pulse = sleep_waiters.pop(0)

        # Wake auto-stop at +0.70 s and resolve stop_written FIRST (post-write stop):
        clock.now = t_scope_pulse + 0.70
        wake_scope_pulse.set()
        await real_sleep(0)
        await real_sleep(0)
        cmd_scope_stop, scope_stop_written = f461.deliveries[-1]
        assert cmd_scope_stop == "*2*0*00##"
        scope_stop_written.set_result(clock.now)
        await real_sleep(0)

        assert member._is_tilting is False
        assert member._tilt_follows is None
        assert member._stop_pair_until is not None
        assert member.current_cover_position == 50
        assert member.current_cover_tilt_position == 50
        member_gen = member._run_generation

        # +1 ms: relayed scope stop translation *2*1000#0*00## arrives at both area_00 & member:
        clock.now += 0.001
        area_00.handle_event(_parse_event("*2*1000#0*00##"))
        member.handle_event(_parse_event("*2*1000#0*00##"))
        assert member._stop_pair_until is not None
        assert member._stop_pair_translation_seen is True
        assert member._run_generation == member_gen

        # +30 ms & +45 ms: member actuator Dim 10 + *2*0* pair arrives:
        clock.now += 0.03
        member.handle_event(_parse_event("*#2*0015*10*10*32*001*15##"))
        assert member._stop_pair_until is not None
        assert member.current_cover_position == 50
        assert member.current_cover_tilt_position == 50
        clock.now += 0.015
        member.handle_event(_parse_event("*2*0*0015##"))
        assert member._stop_pair_until is None
        assert member.current_cover_position == 50
        assert member.current_cover_tilt_position == 50
        assert member._run_generation == member_gen
    finally:
        _cleanup_cover(venetian)
        _cleanup_cover(member)
        _cleanup_cover(area_00)

