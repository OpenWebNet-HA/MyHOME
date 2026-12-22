"""Issue #1134. H4661M2 end-stop drift over WHO 2 Dimension 10."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoredExtraData
from OWNd.message import OWNAutomationCommand, OWNMessage
from OWNd.profiles import Legrand3578Profile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import CONF_FILE_PATH, DOMAIN
from custom_components.myhome.cover import (
    MOTOR_START_DELAY,
    MyHOMECover,
    _message_has_calibrated_dim10,
)
from custom_components.myhome.cover_motion import resolve_tilt_geometry
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_sessions import CommandWorkerPool, FrameScheduler
from custom_components.myhome.router import FrameRouter
from custom_components.myhome.where_grammar import automation_dim10_info
from tests.mock_gateway_harness import MockGatewayHarness
from tests.test_cover_auto_detect_dim10 import MAC, _get_cover_entity, _make_entry, _setup_entry
from tests.test_gateway import gateway_handler as handler_fixture
from tests.test_gateway import mock_config_entry as entry_fixture
from tests.test_issue_1017_cover import _make_scope_cover
from tests.test_issue_1043_timed_cover_dim10_echo import (
    _build_timed_cover,
    _cleanup_cover,
    _Clock,
    _FakeGateway,
    _install_controlled_sleep,
    _parse_event,
)
from tests.test_panel_cover_calibration import act, bus
from tests.test_panel_cover_calibration import calibration as calibration_fixture
from tests.test_panel_cover_calibration import plant as plant_fixture

gateway_handler = handler_fixture
mock_config_entry = entry_fixture
calibration = calibration_fixture
plant = plant_fixture


def _dim(where: str, raw: int, state: int = 10, info: int | str = 0) -> str:
    return f"*#2*{where}*10*{state}*{raw}*001*{info}##"


@pytest.mark.parametrize(("raw", "pos"), [(102, 100), (252, 0), (255, None), (150, None)])
async def test_rejected_slat_pulse(hass: HomeAssistant, raw: int, pos: int | None) -> None:
    """An INFO 14 rejection cannot confirm motion even if the reported level changed."""
    gateway = _FakeGateway("MH201")
    gateway.emits_cover_pre_move_stop = False
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True
    )
    try:
        if raw == 102:
            await cover.async_open_cover_tilt()
        else:
            await cover.async_close_cover_tilt()
        assert cover._is_tilting and not cover._move_confirmed
        cover.handle_event(_parse_event(_dim("52", raw, info=14)))
        assert not cover._is_tilting and not cover._move_confirmed
        assert not cover._ran_since_start
        assert not cover.is_opening and not cover.is_closing
        assert cover.current_cover_position == pos
        assert cover.is_closed is (None if pos is None else pos == 0)
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize(("raw", "info"), [(252, 14), (252, 12), (252, 13), (100, 0), (102, 0)])
@pytest.mark.parametrize("reconnect", [False, True])
async def test_abort_queued_direction(hass, gateway_handler, raw, info, reconnect):
    """Withdraw before dequeue or after pre_check while reconnecting."""
    handler = gateway_handler
    assert isinstance(handler._command_pool, CommandWorkerPool)
    assert isinstance(handler.send_buffer, FrameScheduler)
    handler._event_session_ready.set()
    gateway = _FakeGateway("F454")
    gateway.send = handler.send
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, position=50, slat_tilt=True)
    cover._attr_current_cover_tilt_position = 70
    await cover.async_close_cover_tilt()
    timer, written = cover._stop_task, cover._pulse_written
    assert timer is not None and not written.done()

    def abort():
        cover.handle_event(_parse_event(_dim("52", raw, info=info)))
        assert not cover._is_tilting and cover._stop_task is None
        if info:
            assert cover.current_cover_tilt_position == 70
            assert not cover._ran_since_start
            assert cover.actuator_locked is (True if info != 14 else None)

    attempts = 0

    async def connect():
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            abort()
        return {"Success": True}

    if not reconnect:
        abort()
    handler.send_buffer.put_nowait(None)
    with (
        patch("custom_components.myhome.gateway.OWNCommandSession") as factory,
        patch("custom_components.myhome.gateway._session_is_open", side_effect=lambda _: attempts >= 2),
    ):
        session = factory.return_value
        session.connect = AsyncMock(side_effect=connect)
        session.close = AsyncMock()
        session.send = AsyncMock()
        await asyncio.wait_for(handler.sending_loop(0), 2)
        session.send.assert_not_awaited()
    assert attempts == (2 if reconnect else 1)
    assert written.cancelled() and written._not_written
    await asyncio.gather(timer, return_exceptions=True)
    assert timer.done() and handler.send_buffer.empty()


@pytest.mark.parametrize("route", ["local", "delegate", "standby"])
async def test_committed_tilt_keeps_stop_on_uncorrelated_rejection(hass, gateway_handler, monkeypatch, route):
    """After the worker commits, a rejection might belong to the previous pulse."""
    clock = _patch_clock(monkeypatch)
    handler = gateway_handler
    handler._event_session_ready.set()
    gateway = _FakeGateway("F454")
    if route == "local":
        gateway.send = handler.send
    else:
        gateway.send = MyHOMEGatewayHandler.send.__get__(gateway)
        gateway._delegated_target = lambda _: handler if route == "delegate" else None
        gateway._failover_target = lambda _: handler
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, position=50, slat_tilt=True)
    await cover.async_close_cover_tilt()
    timer = cover._stop_task
    assert timer is not None
    frames = []

    async def transmit(message, **kwargs):
        frames.append(str(message))
        if len(frames) == 1:
            assert not cover._pulse_written.done()
            cover.handle_event(_parse_event(_dim("52", 252, info=14)))
            assert cover._stop_task is timer and not cover._move_confirmed
            cover.handle_event(_parse_event("*2*1000#0*52##"))
            cover.handle_event(_parse_event(_dim("52", 102)))
            assert cover._stop_task is timer and not cover._move_confirmed
            cover.handle_event(_parse_event("*2*2*52##"))
            assert cover._move_confirmed
            clock.now += cover._tilt_duration + 0.01
        else:
            handler.send_buffer.put_nowait(None)
        return []

    with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
        session = factory.return_value
        session.connect = AsyncMock(return_value={"Success": True})
        session.close = AsyncMock()
        session.send = AsyncMock(side_effect=transmit)
        await asyncio.wait_for(handler.sending_loop(0), 2)
        await timer
        await asyncio.sleep(0)
    assert frames == ["*2*2*52##", "*2*0*52##"]
    assert not cover._is_tilting


async def test_commit_timeout_still_queues_stop(hass, gateway_handler, monkeypatch):
    """An ACK delayed beyond the write timeout must not disarm the safety STOP."""
    monkeypatch.setattr("custom_components.myhome.cover.WRITE_TIMEOUT", 0.02)
    gateway_handler._event_session_ready.set()
    gateway = _FakeGateway()
    gateway.send = gateway_handler.send
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, position=50, slat_tilt=True)
    await cover.async_close_cover_tilt()
    timer = cover._stop_task
    frames = []

    async def transmit(message, **kwargs):
        frames.append(str(message))
        if len(frames) == 1:
            await timer
        else:
            gateway_handler.send_buffer.put_nowait(None)
        return []

    with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
        session = factory.return_value
        session.connect = AsyncMock(return_value={"Success": True})
        session.close = AsyncMock()
        session.send = AsyncMock(side_effect=transmit)
        await asyncio.wait_for(gateway_handler.sending_loop(0), 2)
    assert frames == ["*2*2*52##", "*2*0*52##"]
    assert not cover._is_tilting and not cover._ran_since_start


@pytest.mark.parametrize(
    ("raw", "pos", "direction"),
    [(100, 100, 2), (0, 0, 1), (99, 99, 2), (102, 100, 2), (252, 0, 1)],
)
@pytest.mark.parametrize("order", ["snapshot", "delayed", "plain_first", "moving_first"])
async def test_f454_slat_pre_move_stop(hass, monkeypatch, raw, pos, direction, order):
    """The translated preamble owns one snapshot even after the direction echo."""
    clock = _patch_clock(monkeypatch)
    waiters, sleep = _install_controlled_sleep(monkeypatch)
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, position=50, slat_tilt=True)
    try:
        if direction == 1:
            await cover.async_open_cover_tilt()
        else:
            await cover.async_close_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        clock.now += 0.4
        written_at = clock.now
        gateway.deliveries[0][1].set_result(written_at)
        await _wait_for_fallback(cover, written_at)
        assert cover._echo_until == pytest.approx(written_at + 1.5)
        clock.now += 0.08
        preamble = 10 if order == "plain_first" else 0
        cover.handle_event(_parse_event(f"*2*1000#{preamble}*52##"))
        clock.now = written_at + (1.6 if order == "delayed" else 0.2)
        moving = _dim("52", raw, 10 + direction)
        if order in ("plain_first", "moving_first"):
            started_at = clock.now
            cover.handle_event(_parse_event(f"*2*{direction}*52##" if order == "plain_first" else moving))
            clock.now += 0.04
        cover.handle_event(_parse_event(_dim("52", raw)))
        assert cover._stop_task is timer and cover._is_tilting
        assert cover.current_cover_position == pos
        if order in ("snapshot", "delayed"):
            assert cover.is_closed is (pos == 0)
            assert not cover._move_confirmed and not cover._motor_started.is_set()
            for frame in (f"*2*1000#{direction}*52##", "*2*0*52##"):
                clock.now += 0.02
                cover.handle_event(_parse_event(frame))
                assert cover._stop_task is timer and not cover._move_confirmed
            clock.now += 0.1
            started_at = clock.now
        cover.handle_event(_parse_event(moving))
        assert cover._motor_started.is_set() and cover._move_confirmed
        assert cover._tilt_start_time == started_at
        assert cover._stop_task is timer and cover.current_cover_position == pos
        async with asyncio.timeout(1):
            while not waiters:
                await sleep(0)
        assert len(waiters) == 1
        delay, wake = waiters.pop()
        assert clock.now + delay == pytest.approx(started_at + cover._tilt_duration)
        assert len(gateway.deliveries) == 1
        clock.now += delay
        wake.set()
        await asyncio.wait_for(timer, timeout=1)
        assert [frame for frame, _ in gateway.deliveries] == [f"*2*{direction}*52##", "*2*0*52##"]
        gateway.deliveries[-1][1].set_result(clock.now)
        await sleep(0)
        assert not cover._is_tilting
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize(
    ("terminal", "raw", "initial_pos"),
    [
        ("no_start", 102, 50),
        ("no_start", 252, 50),
        ("no_start", 252, None),
        ("early_reply", 102, 50),
        ("early_reply", 252, 50),
        ("second", 102, 50),
        ("confirmed_second", 102, 50),
        ("takeover", 25, 50),
        ("rejection", 102, 50),
    ],
)
async def test_f454_terminal_stop(hass, monkeypatch, terminal, raw, initial_pos):
    clock = _patch_clock(monkeypatch)
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=initial_pos, slat_tilt=True
    )
    try:
        await cover.async_close_cover_tilt()
        timer = cover._stop_task
        clock.now += 0.1
        gateway.deliveries[0][1].set_result(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.1
        if terminal == "takeover":
            cover.handle_event(_parse_event(_dim("52", raw)))
            assert cover.current_cover_position == 25
        else:
            if terminal == "rejection":
                cover.handle_event(_parse_event(_dim("52", raw, info=14)))
            else:
                cover.handle_event(_parse_event("*2*1000#0*52##"))
                poll = _parse_event(_dim("52", 25))
                poll._from_status_request = True
                cover.handle_event(poll)
                cover.handle_event(_parse_event(_dim("52", raw)))
                expected_snapshot = 0 if raw == 252 else 100
                assert cover.current_cover_position == expected_snapshot
                assert cover.is_closed is (expected_snapshot == 0)
                cover.handle_event(_parse_event("*2*0*52##"))
            assert cover._stop_task is timer
            if terminal == "confirmed_second":
                cover.handle_event(_parse_event("*2*2*52##"))
                clock.now += 0.35
            if terminal in ("second", "confirmed_second"):
                cover.handle_event(_parse_event(_dim("52", 252)))
                assert cover.current_cover_position == 0
            else:
                clock.now += 2.0
                await asyncio.wait_for(timer, 1)
                assert [frame for frame, _ in gateway.deliveries] == ["*2*2*52##", "*2*0*52##"]
                expected = 0 if raw == 252 else 100
                assert cover.current_cover_position == expected
                if terminal == "early_reply":
                    cover.handle_event(_parse_event(_dim("52", raw)))
                gateway.deliveries[-1][1].set_result(clock.now)
                await asyncio.sleep(0)
                assert cover.current_cover_position == expected
            if terminal == "confirmed_second":
                assert cover._ran_since_start
            else:
                assert not cover._ran_since_start and cover.current_cover_tilt_position is None
        assert not cover._is_tilting and cover._stop_task is None
        await asyncio.gather(timer, return_exceptions=True)
    finally:
        _cleanup_cover(cover)


PREAMBLE = "*2*1000#0*52##"
STOP = "*2*0*52##"
UP = "*2*1*52##"
DOWN = "*2*2*52##"


def _handler(hass, model, number=1):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "127.0.0.1",
            CONF_PORT: 20000,
            CONF_PASSWORD: None,
            CONF_MAC: f"00:03:50:00:01:{number:02}",
            CONF_NAME: model,
        },
    )
    handler = MyHOMEGatewayHandler(hass, entry)
    handler.is_connected = True
    handler._event_session_ready.set()
    return handler


def _receive(cover, *frames):
    for frame in frames:
        cover.handle_event(_parse_event(frame))


class _PulseClock(_Clock):
    """Deterministic clock shared across cover, cover_scope, and gateway_sessions."""

    def monotonic_ns(self) -> int:
        return int(self.now * 1_000_000_000)

    def time(self) -> float:
        return self.now


def _patch_clock(monkeypatch, start: float = 1000.0) -> _PulseClock:
    clock = _PulseClock(start=start)
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time", clock)
    monkeypatch.setattr("custom_components.myhome.gateway_sessions.time", clock)
    return clock


@pytest.fixture
def pulse_clock(monkeypatch):
    return _patch_clock(monkeypatch)


@pytest.mark.parametrize("raw", [102, 252])
@pytest.mark.parametrize("poll", [True, False], ids=["queued-behind-poll", "f454-burst"])
async def test_reversal_keeps_guard_and_final_stop(hass, pulse_clock, raw, poll):
    """Replay both F454 ACK batches and drain, or hold the worker on another point."""
    handler = _handler(hass, "F454")
    cover = _build_timed_cover(
        hass, handler, where="52", advanced=True, position=100 if raw == 102 else 0,
        slat_tilt=True, slat_time=1.2,
    )
    cover._attr_current_cover_tilt_position = 50
    first, second = (2, 1) if raw == 102 else (1, 2)
    start, reverse = (DOWN, UP) if raw == 102 else (UP, DOWN)
    snapshot = _dim("52", raw)
    first_echo, second_echo = f"*2*1000#{first}*52##", f"*2*1000#{second}*52##"
    old_moving, new_moving = _dim("52", raw, 10 + first), _dim("52", raw, 10 + second)
    frames = []

    async def retap():
        pulse_clock.now += 0.12 if poll else 0.06
        await cover.async_set_cover_tilt_position(tilt_position=100 if second == 1 else 0)

    async def transmit(message, **kwargs):
        frame = str(message)
        frames.append(frame)
        if frame == start:
            _receive(cover, PREAMBLE, snapshot)
            if poll:
                _receive(cover, first_echo, STOP)
            else:
                await retap()
        elif frame == "*#2*54*10##":
            await retap()
            _receive(cover, old_moving, start)
            pulse_clock.now += 0.8
        elif frame == reverse:
            if poll:
                _receive(cover, PREAMBLE, snapshot, second_echo, STOP, new_moving, reverse)
            else:
                # The 252 capture places the direction translation before the
                # second ACK, the 102 capture places it in the drain.
                _receive(cover, first_echo, STOP, PREAMBLE, old_moving)
                if raw == 252:
                    _receive(cover, second_echo)
                pulse_clock.now += 0.06
                if raw == 102:
                    _receive(cover, second_echo)
                _receive(cover, start, snapshot, STOP, new_moving, reverse)
            pulse_clock.now += cover._tilt_duration
        elif frame == STOP:
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await cover.async_set_cover_tilt_position(tilt_position=100 if first == 1 else 0)
            if poll:
                await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
            await asyncio.sleep(0)
        assert frames == [start, *(["*#2*54*10##"] if poll else []), reverse, STOP]
        assert not cover._is_tilting and cover._stop_task is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("reason", ["rejection", "lock", "failure", "dim11", "plain", "expired", "confirmed"])
async def test_reversal_withdrawal_or_external_takeover(hass, pulse_clock, reason):
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, slat_tilt=True)
    cover._attr_current_cover_tilt_position = 50
    try:
        await cover.async_close_cover_tilt()
        assert cover._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await cover.async_open_cover_tilt()
        guard, timer = cover._tilt_pulse, cover._stop_task
        assert guard.pre_check()
        if reason == "failure":
            gateway.deliveries[1][1].cancel()
        elif reason == "dim11":
            _receive(cover, "*#2*52*#11#001*40##")
        elif reason == "plain":
            _receive(cover, DOWN)
        elif reason in ("expired", "confirmed"):
            if reason == "expired":
                pulse_clock.now += cover._echo_window + 0.1
            else:
                assert guard()
                _receive(cover, UP)
            _receive(cover, _dim("52", 102, 12), DOWN)
        else:
            _receive(cover, _dim("52", 102, info=14 if reason == "rejection" else 12))
        await asyncio.wait_for(asyncio.gather(timer, return_exceptions=True), 1)
        await asyncio.sleep(0)
        assert not guard() and not cover._is_tilting
        expected = [DOWN, UP]
        if reason in ("failure", "lock", "rejection"):
            expected.append(STOP)
        assert [frame for frame, _ in gateway.deliveries] == expected
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("takeover", ["none", "external", "level", "close", "lock12", "lock13"])
async def test_withdrawn_reversal_stops_prior_motor_unless_taken_over(hass, pulse_clock, takeover):
    """The worker drops UP after INFO 14, but DOWN still needs its own STOP."""
    handler = _handler(hass, "F454")
    cover = _build_timed_cover(hass, handler, where="52", advanced=True, slat_tilt=True)
    cover._attr_current_cover_tilt_position = 50
    frames = []

    async def transmit(message, **kwargs):
        frames.append(str(message))
        if len(frames) == 1:
            _receive(cover, PREAMBLE, _dim("52", 102))
        elif str(message) == "*#2*54*10##":
            await cover.async_open_cover_tilt()
            info = int(takeover[-2:]) if takeover.startswith("lock") else 14
            _receive(cover, _dim("52", 102, info=info))
            await asyncio.sleep(0)
            if takeover == "external":
                _receive(cover, "*#2*52*#11#001*40##")
            else:
                if takeover == "close":
                    await cover.async_close_cover()
                elif takeover != "none":
                    if info != 14:
                        _receive(cover, _dim("52", 102, info=15))
                    await cover.async_set_cover_position(position=40)
                assert (cover._protective_tilt is not None) is (takeover == "none")
                _receive(cover, _dim("52", 102, 12), DOWN)
                assert cover.is_closing is (takeover != "none")
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await cover.async_close_cover_tilt()
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
        tail = {"external": [], "none": [STOP], "close": [DOWN]}.get(takeover, ["*#2*52*#11#001*40##"])
        assert frames == [DOWN, "*#2*54*10##", *tail]
        assert not cover._is_tilting and cover._stop_task is None
    finally:
        _cleanup_cover(cover)


async def _queued_reversal(hass, clock):
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, slat_tilt=True)
    cover._attr_current_cover_tilt_position = 50
    await cover.async_close_cover_tilt()
    assert cover._tilt_pulse()
    gateway.deliveries[0][1].set_result(clock.now)
    _receive(cover, PREAMBLE, _dim("52", 102))
    await cover.async_open_cover_tilt()
    return cover, gateway


@pytest.mark.parametrize("reason", ["no_hass", "unloading", "cancel", "exception", "sync", "unload", "generation"])
async def test_protective_stop_lifetime(hass, pulse_clock, reason):
    cover, gateway = await _queued_reversal(hass, pulse_clock)
    try:
        if reason == "no_hass":
            cover.hass = None
        elif reason == "unloading":
            cover._unloading = True
        elif reason in ("cancel", "exception", "sync"):
            error = {"cancel": asyncio.CancelledError(), "exception": OSError()}.get(reason)
            gateway.send = AsyncMock(side_effect=error, return_value=None)
        _receive(cover, _dim("52", 102, info=14))
        await asyncio.sleep(0)
        if reason in ("unload", "generation"):
            assert cover._protective_tilt is not None
            if reason == "unload":
                await cover.async_will_remove_from_hass()
            else:
                cover._run_generation += 1
                _receive(cover, _dim("52", 102, 12), DOWN)
                assert cover.is_closing
            gateway.deliveries[-1][1].set_exception(OSError("revoked"))
            await asyncio.sleep(0)
        elif reason in ("no_hass", "unloading"):
            assert [frame for frame, _ in gateway.deliveries] == [DOWN, UP]
        else:
            gateway.send.assert_awaited_once()
        assert cover._protective_tilt is None and not cover._is_tilting
    finally:
        _cleanup_cover(cover)


async def test_unload_drains_protective_send(hass, pulse_clock):
    cover, gateway = await _queued_reversal(hass, pulse_clock)
    entered = asyncio.Event()

    async def blocked_send(command):
        entered.set()
        await asyncio.Event().wait()

    gateway.send = blocked_send
    _receive(cover, _dim("52", 102, info=14))
    await asyncio.wait_for(entered.wait(), 1)
    (task,) = cover._protective_stop_tasks
    await cover.async_will_remove_from_hass()
    assert task.cancelled() and cover._protective_tilt is None


async def test_protective_stop_revoked_before_task_runs(hass, pulse_clock):
    cover, gateway = await _queued_reversal(hass, pulse_clock)
    try:
        with patch.object(hass, "async_create_task", side_effect=asyncio.create_task):
            _receive(cover, _dim("52", 102, info=14))
        await cover.async_close_cover()
        await asyncio.sleep(0)
        _receive(cover, _dim("52", 102, 12), DOWN)
        assert cover.is_closing and cover._protective_tilt is None
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, UP, DOWN]
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("withdraw", [False, True])
async def test_third_tap_failure_keeps_prior_motor_protected(hass, pulse_clock, withdraw):
    cover, gateway = await _queued_reversal(hass, pulse_clock)
    try:
        if withdraw:
            _receive(cover, _dim("52", 102, info=14))
            await asyncio.sleep(0)
        await cover.async_close_cover_tilt()
        assert cover._protective_tilt is None
        timer = cover._stop_task
        assert gateway.deliveries[-1][0] == DOWN
        gateway.deliveries[-1][1].cancel()
        await asyncio.wait_for(timer, 1)
        assert gateway.deliveries[-1][0] == STOP
        assert cover._protective_tilt.prior_direction == "close"
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert cover._protective_tilt is None and not cover._is_tilting
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("cancelled", ["reverse", "stop"])
async def test_cancelled_send_does_not_strand_pulse(hass, pulse_clock, cancelled):
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, slat_tilt=True)
    cover._attr_current_cover_tilt_position = 50
    original = gateway.send

    async def cancel_once(command):
        gateway.send = original
        raise asyncio.CancelledError

    try:
        await cover.async_close_cover_tilt()
        assert cover._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", 102))
        gateway.send = cancel_once
        with pytest.raises(asyncio.CancelledError):
            if cancelled == "reverse":
                await cover.async_open_cover_tilt()
            else:
                await cover.async_stop_cover()
        assert not cover._is_tilting and cover._stop_task is None
        assert cover._pulse_stop_inflight_gen is None and cover._unconfirmed_tilt_end is None
        if cancelled == "reverse":
            assert gateway.deliveries[-1][0] == STOP
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("model", ["MH201", "MH202"])
async def test_gateway_without_preamble_uses_real_start(hass, pulse_clock, model):
    gateway = _FakeGateway(model)
    gateway.emits_cover_pre_move_stop = False
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, slat_tilt=True, slat_time=1.6)
    cover._attr_current_cover_tilt_position = 80
    try:
        await cover.async_set_cover_tilt_position(tilt_position=50)
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(cover, pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", 102), DOWN)
        assert cover._tilt_pulse.snapshot is None and cover._motor_started.is_set()
        pulse_clock.now += 0.48
        await asyncio.wait_for(cover._stop_task, 1)
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        _receive(cover, _dim("52", 99))
        assert cover.current_cover_tilt_position == 50 and cover._unconfirmed_tilt_end is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("early", [True, False])
async def test_stop_outlives_direction_echo_window(hass, pulse_clock, early):
    cover, gateway = await _unconfirmed_pulse(hass, pulse_clock, 102)
    try:
        # The STOP is delayed in the FIFO. Its translation and plain status
        # still belong to that STOP even though the direction window ended.
        pulse_clock.now += 0.51
        assert pulse_clock.now > cover._echo_until
        if not early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        _receive(cover, PREAMBLE, _dim("52", 99), STOP)
        if early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        assert not cover._is_tilting and cover.current_cover_position == 99
        assert cover.current_cover_tilt_position == 18  # 80% minus 0.99 s of a 1.6 s rotation
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("early", [False, True])
async def test_first_stopped_level_consumes_claim_once(hass, pulse_clock, early):
    cover, gateway = await _unconfirmed_pulse(hass, pulse_clock, 102)
    try:
        if not early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        _receive(cover, _dim("52", 100), _dim("52", 99))
        if early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        assert cover.current_cover_position == 99 and cover.current_cover_tilt_position == 0
        assert not cover._is_tilting and cover._unconfirmed_tilt_end is None
    finally:
        _cleanup_cover(cover)


async def _unconfirmed_pulse(hass, clock, raw, *, timed=False, opposite=False):
    """Run to the STOP write with neither a DIM 10 nor a plain movement echo."""
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=not timed, strategy_name="timed" if timed else None,
        position=47 if timed else (0 if raw == 252 else 100), slat_tilt=True, slat_time=1.6,
    )
    opening = (raw == 252) != opposite and not timed
    cover._attr_current_cover_tilt_position = 20 if opening else 80
    if timed:
        cover._position_drift_bound = 3.5
    await cover.async_set_cover_tilt_position(tilt_position=50)
    timer = cover._stop_task
    assert cover._tilt_pulse()
    gateway.deliveries[0][1].set_result(clock.now)
    _receive(cover, PREAMBLE, _dim("52", raw), f"*2*1000#{1 if opening else 2}*52##", STOP)
    clock.now += MOTOR_START_DELAY + 0.48
    await asyncio.wait_for(timer, 1)
    assert [frame for frame, _ in gateway.deliveries] == [UP if opening else DOWN, STOP]
    return cover, gateway


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("raw", [102, 252, 65])
async def test_timed_pulse_preserves_next_direction(hass, pulse_clock, raw, early):
    cover, gateway = await _unconfirmed_pulse(hass, pulse_clock, raw, timed=True)
    try:
        assert cover.current_cover_position == 47
        if not early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        _receive(cover, PREAMBLE, _dim("52", raw), STOP)
        if early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        assert cover.current_cover_position == cover._start_position == 47
        assert cover._position_drift_bound == 3.5
        assert cover.is_closed is False and cover.current_cover_tilt_position == 80
        await cover.async_set_cover_position(position=55)
        assert gateway.deliveries[-1][0] == UP
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("model", ["F454", "F461"])
async def test_primary_reconnect_does_not_change_preamble(hass, pulse_clock, model, monkeypatch):
    primary, standby = _handler(hass, "MH201"), _handler(hass, model, 2)
    primary.is_connected = False
    primary._get_standby_gateway = lambda: standby
    primary._evaluate_failover = MagicMock()
    standby._get_primary_gateway = lambda: primary
    monkeypatch.setattr(MyHOMEGatewayHandler, "is_standby", property(lambda handler: handler is standby))
    standby_tx, primary_tx = _FakeGateway(model), _FakeGateway("MH201")
    standby._command_pool.send = standby_tx.send
    primary._command_pool.send = primary_tx.send
    cover = _build_timed_cover(hass, primary, where="52", advanced=True, position=50, slat_tilt=True)
    unsubscribe = async_dispatcher_connect(hass, "myhome_message_" + primary.mac, cover.handle_event)
    try:
        await cover.async_close_cover_tilt()
        timer = cover._stop_task
        assert standby_tx.deliveries[0][0] == DOWN and cover._tilt_pulse()
        await standby._process_message(_parse_event(PREAMBLE))
        await asyncio.sleep(0)
        assert cover._tilt_pulse.preamble
        primary._on_event_connection_state_change(True)
        assert primary.emits_cover_pre_move_stop is False
        for frame in (_dim("52", 102), "*2*1000#2*52##", STOP, _dim("52", 102, 12), DOWN):
            await primary._process_message(_parse_event(frame))
            await asyncio.sleep(0)
        assert cover._move_confirmed and cover._stop_task is timer
        standby_tx.deliveries[0][1].set_result(pulse_clock.now)
        pulse_clock.now += cover._tilt_duration
        await asyncio.wait_for(timer, 1)
        assert [frame for frame, _ in primary_tx.deliveries] == [STOP]
        primary_tx.deliveries[0][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert not cover._is_tilting and cover.current_cover_position == 100
    finally:
        unsubscribe()
        _cleanup_cover(cover)


async def _wait_for_fallback(cover, written_at):
    """Wait for the auto-stop to enter its provisional motor-start wait."""
    async with asyncio.timeout(1):
        while cover._tilt_start_time is None:
            await asyncio.sleep(0)
    assert cover._tilt_start_time == pytest.approx(written_at + MOTOR_START_DELAY)
    assert not cover._motor_started.is_set()


async def _restored_blind(hass, slat_time):
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=None, slat_tilt=True, slat_time=slat_time
    )
    cover.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData({"tilt": 50, "tilt_level": 50}))
    await cover.async_restore_last_state(State(cover.entity_id, "open", {"current_position": 50, "current_tilt_position": 50}))
    assert cover.current_cover_position is None and cover._restored_tilt_level == 50
    return cover, gateway


@pytest.mark.parametrize(
    ("raw", "target", "origin", "duration"),
    [
        (100, 0, 100, 1.2), (102, 0, 100, 1.2), (252, 100, 0, 1.2), (102, 100, 100, 0),
        (70, 80, 100, 0), (102, 80, 100, 0), (30, 20, 0, 0), (252, 20, 0, 0),
        (252, 80, 0, 1.6), (102, 20, 100, 1.6),
    ],
)
@pytest.mark.parametrize("written", [False, True])
async def test_first_native_pulse_rebases_angle_and_budget(hass, pulse_clock, raw, target, origin, duration, written):
    cover, gateway = await _restored_blind(hass, 1.2 if target in (0, 100) else 2.0)
    opening = target > 50
    try:
        await cover.async_set_cover_tilt_position(tilt_position=target)
        timer = cover._stop_task
        if written:
            gateway.deliveries[0][1].set_result(pulse_clock.now)
            await _wait_for_fallback(cover, pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", raw))
        assert cover._tilt_pulse.committed is written
        assert cover._tilt_initial_position == cover.current_cover_tilt_position == origin
        assert cover._restored_tilt_level is None and cover._ran_since_start
        assert cover._tilt_duration == pytest.approx(duration)
        assert cover._stop_task is timer
        if not written:
            gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(cover, _dim("52", raw, 11 if opening else 12), UP if opening else DOWN)
        pulse_clock.now += cover._tilt_duration
        await asyncio.wait_for(timer, 1)
        assert [frame for frame, _ in gateway.deliveries] == [UP if opening else DOWN, STOP]
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert cover.current_cover_tilt_position == (target if duration else origin)
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize(
    ("raw", "end", "angle", "opposite"),
    [
        (100, 99, 50, False), (102, 99, 50, False), (252, 1, 50, False),
        (102, 100, 80, False), (252, 0, 20, False),
        (102, 60, 0, False), (252, 40, 100, False),
        (102, 99, 0, True), (252, 1, 100, True),
    ],
)
async def test_missing_motion_stop_level_order(hass, pulse_clock, early, raw, end, angle, opposite):
    cover, gateway = await _unconfirmed_pulse(hass, pulse_clock, raw, opposite=opposite)
    try:
        if not early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        _receive(cover, PREAMBLE, _dim("52", end), STOP)
        if early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        assert cover.current_cover_position == end
        assert cover.current_cover_tilt_position == angle
        assert not cover._is_tilting and cover._ran_since_start is (end not in (0, 100))
        assert cover._unconfirmed_tilt_end is None
        _receive(cover, _dim("52", end + (1 if raw == 252 else -1)))
        assert cover.current_cover_tilt_position == (100 if raw == 252 else 0)
    finally:
        _cleanup_cover(cover)


async def test_zero_budget_wakes_real_start_wait(hass):
    """Stop immediately, even before the fallback motor-start delay elapses."""
    cover, gateway = await _restored_blind(hass, 1.2)
    try:
        await cover.async_open_cover_tilt()
        timer = cover._stop_task
        written_at = time.monotonic()
        gateway.deliveries[0][1].set_result(written_at)
        await _wait_for_fallback(cover, written_at)
        _receive(cover, PREAMBLE, _dim("52", 102))
        await asyncio.wait_for(timer, 0.4)
        assert not cover._motor_started.is_set()
        assert [frame for frame, _ in gateway.deliveries] == [UP, STOP]
        gateway.deliveries[-1][1].set_result(time.monotonic())
        await asyncio.sleep(0)
        assert not cover._is_tilting and cover.current_cover_tilt_position == 100
    finally:
        _cleanup_cover(cover)


async def test_rebased_wait_keeps_late_motor_anchor(hass, pulse_clock, monkeypatch):
    waiters, sleep = _install_controlled_sleep(monkeypatch)
    waits = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr("custom_components.myhome.cover.asyncio.wait_for", waits)
    cover, gateway = await _restored_blind(hass, 1.2)
    try:
        await cover.async_close_cover_tilt()
        timer = cover._stop_task
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(cover, pulse_clock.now)
        assert waits.await_args.args[1] == pytest.approx(MOTOR_START_DELAY + 0.6)
        _receive(cover, PREAMBLE, _dim("52", 102))
        async with asyncio.timeout(1):
            while waits.await_count < 2:
                await sleep(0)
        assert waits.await_args.args[1] == pytest.approx(MOTOR_START_DELAY + 1.2)
        pulse_clock.now += 1.6
        _receive(cover, DOWN)
        async with asyncio.timeout(1):
            while not waiters:
                await sleep(0)
        delay, wake = waiters.pop()
        assert delay == pytest.approx(1.2)
        assert cover._tilt_start_time == pulse_clock.now
        pulse_clock.now += delay
        wake.set()
        await asyncio.wait_for(timer, 1)
        assert gateway.deliveries[-1][0] == STOP
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("home", [False, True])
async def test_rebase_mid_open_geometry(hass, pulse_clock, monkeypatch, home):
    """Physical direction controls duration. Only an unknown angle needs Step 2."""
    cover, gateway = await _restored_blind(hass, 2.0)
    cover._tilt_geometry = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    cover._attr_current_cover_tilt_position = None if home else 20
    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0)
    try:
        await cover.async_open_cover_tilt()
        timer = cover._stop_task
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(cover, pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", 102), DOWN if home else UP)
        assert cover._tilt_duration == (2 if home else 0)
        pulse_clock.now += cover._tilt_duration
        await asyncio.wait_for(timer, 1)
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        if home:
            await asyncio.wait_for(cover._tilt_followup_task, 1)
            assert cover._tilt_duration == 1
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            _receive(cover, UP)
            pulse_clock.now += 1
            await asyncio.wait_for(cover._stop_task, 1)
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        assert [frame for frame, _ in gateway.deliveries] == ([DOWN, STOP] if home else []) + [UP, STOP]
        assert cover.current_cover_tilt_position == (50 if home else 100)
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize(("end", "info"), [(255, 0), (150, 0), (99, 14), (60, 14), (255, 12)])
async def test_unconfirmed_stop_without_motion_evidence(hass, pulse_clock, early, end, info):
    cover, gateway = await _unconfirmed_pulse(hass, pulse_clock, 102)
    try:
        if not early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        _receive(cover, PREAMBLE, _dim("52", end, info=info), STOP)
        if early:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        assert cover.current_cover_position == (None if end > 100 else end)
        assert cover.current_cover_tilt_position == 80
        assert not cover._is_tilting and not cover._ran_since_start
        assert cover._unconfirmed_tilt_end is None
        assert cover.actuator_locked is (info == 12)
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("failure", ["cancel", "exception"])
async def test_failed_stop_cannot_claim_one_point(hass, pulse_clock, early, failure):
    cover, gateway = await _unconfirmed_pulse(hass, pulse_clock, 102)
    try:
        if early:
            _receive(cover, _dim("52", 99))
        written = gateway.deliveries[-1][1]
        if failure == "cancel":
            written.cancel()
        else:
            written.set_exception(OSError("lost socket"))
        await asyncio.sleep(0)
        if not early:
            _receive(cover, _dim("52", 99))
        assert cover.current_cover_position == 99 and cover.current_cover_tilt_position == 0
        assert not cover._is_tilting and cover._ran_since_start
        assert cover._unconfirmed_tilt_end is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize(("end", "angle"), [(100, 80), (99, 50), (60, 0)])
async def test_native_scope_member_owns_its_snapshot(hass, pulse_clock, early, end, angle):
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.6
    )
    member._attr_current_cover_tilt_position = 80
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.6)
    try:
        await scope.async_set_cover_tilt_position(tilt_position=50)
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        for entity in (scope, member):
            _receive(entity, "*2*1000#0*5##")
        _receive(member, _dim("52", 102))
        assert member._tilt_follows is scope and member.current_cover_position == 100
        pulse_clock.now += MOTOR_START_DELAY + 0.48
        await asyncio.wait_for(scope._stop_task, 1)
        assert [frame for frame, _ in gateway.deliveries] == ["*2*2*5##", "*2*0*5##"]
        if early:
            _receive(member, _dim("52", end))
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        if not early:
            _receive(member, _dim("52", end))
        assert member._tilt_follows is None and not member._is_tilting
        assert member.current_cover_position == end
        assert member.current_cover_tilt_position == scope.current_cover_tilt_position == angle
        assert member._ran_since_start is (end != 100)
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


async def test_member_rebase_does_not_retime_scope(hass, pulse_clock):
    member, gateway = await _restored_blind(hass, 1.2)
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await scope.async_close_cover_tilt()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(scope, pulse_clock.now)
        _receive(member, "*2*1000#0*5##", _dim("52", 102))
        assert member._tilt_initial_position == 100
        assert member._tilt_follows is scope and scope._tilt_duration == pytest.approx(0.6)
        for entity in (scope, member):
            _receive(entity, "*2*2*5##")
        pulse_clock.now += 0.6
        await asyncio.wait_for(scope._stop_task, 1)
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert member.current_cover_tilt_position == 50 and member._tilt_follows is None
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


async def test_missing_target_does_not_extend_rebased_pulse(hass, pulse_clock):
    cover, gateway = await _restored_blind(hass, 1.2)
    try:
        await cover.async_close_cover_tilt()
        timer = cover._stop_task
        cover._tilt_target_position = None
        _receive(cover, PREAMBLE, _dim("52", 102))
        assert cover._tilt_duration == 0
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await asyncio.wait_for(timer, 1)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP]
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("interruption", ["lock", "rejection", "motion", "translation", "level", "jump", "expiry", "new"])
async def test_unconfirmed_end_cannot_claim_external_travel(hass, pulse_clock, interruption):
    cover, gateway = await _unconfirmed_pulse(hass, pulse_clock, 102)
    try:
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert cover._unconfirmed_tilt_end is not None
        if interruption == "new":
            await cover.async_close_cover_tilt()
        elif interruption == "expiry":
            pulse_clock.now += cover._echo_window + 0.1
            _receive(cover, _dim("52", 99))
            assert cover.current_cover_tilt_position == 0
        else:
            _receive(cover, {
                "lock": _dim("52", 100, info=12),
                "rejection": _dim("52", 100, info=14),
                "motion": DOWN,
                "translation": "*2*1000#2*52##",
                "level": "*#2*52*#11#001*40##",
                "jump": _dim("52", 60),
            }[interruption])
        assert cover._unconfirmed_tilt_end is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("explicit", [True, False])
async def test_committed_refusal_is_latest_stopped_evidence(hass, pulse_clock, explicit):
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, position=99, slat_tilt=True)
    cover._attr_current_cover_tilt_position = 80
    try:
        await cover.async_close_cover_tilt()
        assert cover._tilt_pulse()
        timer = cover._stop_task
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", 99))
        cover.platform = MagicMock()
        cover.async_schedule_update_ha_state.reset_mock()
        _receive(cover, _dim("52", 102, info=14))
        cover.async_schedule_update_ha_state.assert_called_once()
        assert cover._stop_task is timer and not cover._move_confirmed
        if explicit:
            await cover.async_stop_cover()
        else:
            pulse_clock.now += 2
            await asyncio.wait_for(timer, 1)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP]
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert cover.current_cover_position == 100 and cover.current_cover_tilt_position == 80
        assert not cover._is_tilting and cover._unconfirmed_tilt_end is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("calibration", ["guided", "automatic"], indirect=True)
@pytest.mark.parametrize("raw", [102, 252])
async def test_panel_calibration_point_and_scope(calibration, raw):
    cal = calibration
    automatic = cal.session.mode == "automatic"
    await act(cal, "run" if automatic else "open")
    assert cal.queue[-1][1]()
    bus(cal, "*2*1*11##")
    assert cal.session.phase == "opening"
    for where in ("0", "1", "#5"):
        bus(cal, _dim(where, raw))
        assert cal.session.phase == "opening" and cal.cover.is_opening
    bus(cal, _dim("11", raw))
    if automatic:
        assert cal.session.phase == "interrupted" and cal.session.reason == "unexpected_movement"
        assert cal.session.stop_requested
    else:
        assert cal.session.phase == "opening" and cal.session.started_at == 100
    assert cal.session.store.data["profiles"] == {}


async def test_scope_cannot_overwrite_tilting_point(hass):
    gateway = _FakeGateway()
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, position=47, slat_tilt=True)
    await cover.async_open_cover_tilt()
    timer = cover._stop_task
    try:
        for where in ("0", "00", "5", "100", "#5", "5#4#01", "0#4#01", "#5#4#01", "0#9", "0#01#9"):
            for raw in (102, 252, -1):
                profile = Legrand3578Profile() if where.endswith("#9") else None
                event = OWNMessage.parse(_dim(where, raw, info=12), gateway=profile)
                assert event is not None and not _message_has_calibrated_dim10(event)
                cover.handle_event(event)
                assert cover._stop_task is timer and cover._is_tilting
                assert cover.current_cover_position == 47 and cover.actuator_locked is not True
    finally:
        _cleanup_cover(cover)
        await asyncio.gather(timer, return_exceptions=True)


def test_dim10_validation():
    for who, dimension in ((1, 10), (2, 99)):
        assert not _message_has_calibrated_dim10(SimpleNamespace(who=who, dimension=dimension, current_position=0))
    assert automation_dim10_info(_parse_event(_dim("52", 102, info="9" * 5000))) is None


@pytest.mark.parametrize(
    ("start", "raw", "pos"), [(70, 102, 100), (11, 252, 0), (50, 255, None), (50, 150, None)]
)
async def test_live_position(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, start: int, raw: int, pos: int | None
) -> None:
    cover = _build_timed_cover(hass, _FakeGateway(), where="52", advanced=True, position=start)
    with caplog.at_level(logging.DEBUG, logger="custom_components.myhome"):
        cover.handle_event(_parse_event(_dim("52", raw)))
    assert cover.current_cover_position == pos
    assert cover.is_closed is (None if pos is None else pos == 0)
    if pos is not None:
        assert f"raw level {raw} clamped to {pos}%" in caplog.text
    else:
        assert "unknown position" in caplog.text


@pytest.mark.parametrize("model", ["F454", "MH201"])
@pytest.mark.parametrize(
    ("where", "raw", "pos", "direction", "end"), [("52", 102, 100, 2, 70), ("54", 252, 0, 1, 11)]
)
@pytest.mark.parametrize("set_level", [False, True])
async def test_native_commands(
    hass: HomeAssistant,
    model: str,
    where: str,
    raw: int,
    pos: int,
    direction: int,
    end: int,
    set_level: bool,
) -> None:
    """Replay the gateway sequence while delivery futures are still pending."""
    gateway = _FakeGateway(model)
    gateway.emits_cover_pre_move_stop = model == "F454"
    cover = _build_timed_cover(hass, gateway, where=where, advanced=True, position=None)
    try:
        cover.handle_event(_parse_event(_dim(where, raw)))
        assert cover.current_cover_position == pos
        if set_level:
            await cover.async_set_cover_position(position=end)
            assert gateway.deliveries[-1][0] == f"*#2*{where}*#11#001*{end}##"
        else:
            if direction == 1:
                await cover.async_open_cover()
            else:
                await cover.async_close_cover()
            assert gateway.deliveries[-1][0] == f"*2*{direction}*{where}##"

        # Unlike timed runs, native travel is driven entirely by status frames.
        assert cover._pending_cmd is None
        if model == "F454" and not set_level:
            for frame in (
                f"*2*1000#0*{where}##",
                _dim(where, raw),
                f"*2*1000#{direction}*{where}##",
                f"*2*0*{where}##",
            ):
                cover.handle_event(_parse_event(frame))
                assert cover.current_cover_position == pos
                assert not cover.is_opening and not cover.is_closing
        for frame in (_dim(where, raw, 10 + direction), f"*2*{direction}*{where}##"):
            cover.handle_event(_parse_event(frame))
            assert cover.is_opening is (direction == 1)
            assert cover.is_closing is (direction == 2)
            assert cover.current_cover_position == pos

        if not set_level:
            await cover.async_stop_cover()
            assert gateway.deliveries[-1][0] == f"*2*0*{where}##"
        cover.handle_event(_parse_event(_dim(where, end)))
        cover.handle_event(_parse_event(f"*2*0*{where}##"))
        assert not cover.is_opening and not cover.is_closing
        assert cover.current_cover_position == end
        assert cover._pending_cmd is cover._echo_stop_unsub is None
        await cover.async_stop_cover()
        cover.handle_event(_parse_event(_dim(where, raw)))
        assert cover.current_cover_position == pos
    finally:
        _cleanup_cover(cover)


# Separate addresses prevent a missing or misrouted reply passing by accident.
LEVELS = {
    "51": (101, 100),
    "52": (102, 100),
    "53": (125, 100),
    "54": (252, 0),
    "55": (231, 0),
    "56": (254, 0),
    "57": (126, None),
    "58": (150, None),
    "59": (230, None),
    "61": (255, None),
}


async def _burst(handler: MyHOMEGatewayHandler, *frames: str) -> None:
    for frame in frames:
        await handler._process_message(_parse_event(frame))
        await asyncio.sleep(0)


async def _noise(handler: MyHOMEGatewayHandler) -> None:
    await _burst(handler, *(("*1*1*81##", "*#4*1*0*0210##", "*1*0*81##", "*#4*1*0*0211##") * 32))


def _assert_levels(hass: HomeAssistant) -> None:
    for where, (_, pos) in LEVELS.items():
        state = hass.states.get(f"cover.blind_{where}")
        assert state is not None, where
        expected = "unknown" if pos is None else "closed" if pos == 0 else "open"
        assert state.state == expected, state
        assert state.attributes.get("current_position") == pos
        assert "min_position_delta" in state.attributes


async def _poll(hass: HomeAssistant, handler: MyHOMEGatewayHandler) -> None:
    """Issue a general poll and concurrent point polls, replying in reverse order."""
    covers = [_get_cover_entity(hass, f"cover.blind_{where}") for where in LEVELS]
    await _burst(handler, *(_dim(where, i) for i, where in enumerate(LEVELS, 20)))
    for i, cover in enumerate(covers, 20):
        assert cover.current_cover_position == i
    with patch.object(handler, "send_status_request", wraps=handler.send_status_request) as send:
        await asyncio.gather(
            handler.send_status_request(OWNAutomationCommand.status("0")),
            *(cover.async_update() for cover in covers),
            _noise(handler),
            _burst(handler, *(_dim(where, LEVELS[where][0]) for where in reversed(LEVELS))),
        )
        sent = Counter(str(call.args[0]) for call in send.await_args_list if call.args[0].who == 2)
        assert sent == Counter(["*#2*0##", *(f"*#2*{where}*10##" for where in LEVELS)])
    await hass.async_block_till_done()
    _assert_levels(hass)


async def _promotion(hass: HomeAssistant, handler: MyHOMEGatewayHandler) -> None:
    """Compare eligible timed entities with explicitly configured timed twins."""
    levels = (102, 252, 150, 255)
    await asyncio.gather(
        _burst(
            handler,
            *(_dim(f"{area}{i}", raw) for i, raw in enumerate(levels, 1) for area in (7, 9)),
        ),
        _noise(handler),
    )
    await hass.async_block_till_done()
    for i, raw in enumerate(levels, 1):
        detected = _get_cover_entity(hass, f"cover.blind_7{i}")
        timed = _get_cover_entity(hass, f"cover.blind_9{i}")
        assert _message_has_calibrated_dim10(_parse_event(_dim(f"7{i}", raw))) is (i <= 2)
        assert detected._advanced is (i <= 2)
        assert not timed._advanced
        if i <= 2:
            assert (
                detected.current_cover_position
                == timed.current_cover_position
                == (100 if i == 1 else 0)
            )


async def _commands(hass: HomeAssistant, handler: MyHOMEGatewayHandler) -> None:
    commands = {
        "52": "close_cover",
        "54": "open_cover",
        "58": "stop_cover",
        "61": "set_cover_position",
    }
    await _burst(handler, _dim("58", 50, 11), _dim("53", 70))
    async def lock_cycle():
        await _burst(handler, "*14*0*53##")
        assert _get_cover_entity(hass, "cover.blind_53").actuator_locked is True
        await _burst(handler, "*14*1*53##", _dim("53", 70, info=14))

    with patch.object(handler, "send", wraps=handler.send) as send:
        await asyncio.gather(
            *(
                hass.services.async_call(
                    "cover",
                    service,
                    {
                        "entity_id": f"cover.blind_{where}",
                        **({"position": 40} if where == "61" else {}),
                    },
                    blocking=True,
                )
                for where, service in commands.items()
            ),
            _noise(handler),
            lock_cycle(),
        )
        sent = Counter(str(call.args[0]) for call in send.await_args_list if call.args[0].who == 2)
        assert sent == Counter(["*2*2*52##", "*2*1*54##", "*2*0*58##", "*#2*61*#11#001*40##"])

    assert _get_cover_entity(hass, "cover.blind_53").actuator_locked is False
    await asyncio.gather(
        _burst(
            handler,
            "*2*1000#0*52##",
            _dim("52", 102),
            "*2*1000#2*52##",
            "*2*0*52##",
            _dim("52", 102, 12),
            "*2*2*52##",
        ),
        _burst(
            handler,
            "*2*1000#0*54##",
            _dim("54", 252),
            "*2*0*54##",
            "*2*1000#1*54##",
            "*2*1*54##",
            _dim("54", 252, 11),
        ),
        _burst(handler, _dim("61", 255, 12), "*2*0*58##", _dim("58", 150, info=14)),
        _noise(handler),
    )
    await hass.async_block_till_done()
    assert hass.states.get("cover.blind_52").state == "closing"
    assert hass.states.get("cover.blind_54").state == "opening"
    await _burst(handler, "*2*0*0##", _dim("61", 40), _dim("54", 11), _dim("52", 70))
    await hass.async_block_till_done()
    for where, pos in (("61", 40), ("54", 11), ("52", 70)):
        state = hass.states.get(f"cover.blind_{where}")
        assert state.state == "open" and state.attributes["current_position"] == pos


async def test_busy_bus_reload(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Exercise HA setup, command dispatch, a connection flap and a real config-entry reload."""
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_PERIOD", 0.02)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 0.05)
    yaml = tmp_path / "myhome.yaml"
    yaml.write_text(
        f'mh201:\n  mac: "{MAC}"\n  cover:\n'
        + "".join(
            f'    blind_{w}:\n      where: "{w}"\n      name: Blind {w}\n      advanced: true\n'
            for w in LEVELS
        )
        + "".join(
            f'    blind_{area}{i}:\n      where: "{area}{i}"\n      name: Blind {area}{i}\n'
            + ("      strategy: timed\n" if area == 9 else "")
            for i in range(1, 5)
            for area in (7, 9)
        ),
        encoding="utf-8",
    )
    before = asyncio.all_tasks()
    harness = MockGatewayHarness()
    entry = _make_entry(await harness.start(), options={CONF_FILE_PATH: str(yaml)})
    try:
        with (
            patch(
                "custom_components.myhome.gateway.OWNSession.test_connection",
                return_value={"Success": True, "Message": None},
            ),
            patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        ):
            handler = await _setup_entry(hass, entry)
            await handler.wait_for_initial_discovery(timeout=5.0)
            await _poll(hass, handler)
            await _promotion(hass, handler)
            await _commands(hass, handler)
            frames = [_dim(w, raw, 11 if raw > 230 else 12) for w, (raw, _) in LEVELS.items()]

            async def reconnect() -> None:
                await asyncio.sleep(0)
                handler._on_event_connection_state_change(False)
                await asyncio.sleep(0)
                handler._on_event_connection_state_change(True)

            await asyncio.gather(_burst(handler, *frames), reconnect(), _noise(handler))
            assert handler.is_connected
            for where, (raw, _) in LEVELS.items():
                assert hass.states.get(f"cover.blind_{where}").state == ("opening" if raw > 230 else "closing")
            await _poll(hass, handler)
            close = handler.close_listener

            async def close_during_burst():
                # Exercise the old handler after the platforms have unloaded.
                await _burst(handler, *frames)
                return await close()

            with patch.object(handler, "close_listener", side_effect=close_during_burst) as closing:
                assert await hass.config_entries.async_reload(entry.entry_id)
                closing.assert_awaited_once()
            fresh = entry.runtime_data.gateway
            assert fresh is not handler
            fresh._on_event_connection_state_change(True)
            await fresh.wait_for_initial_discovery(timeout=5.0)
            for where in ("71", "72"):
                assert _get_cover_entity(hass, f"cover.blind_{where}")._advanced
            await _poll(hass, fresh)
            assert not [r for r in caplog.records if r.exc_info and r.levelno >= logging.ERROR]
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        await harness.stop()
    await asyncio.sleep(0)
    assert not (asyncio.all_tasks() - before)


@pytest.mark.parametrize(
    ("model", "advanced"),
    [
        ("F461", True),
        ("F459", True),
        ("MyHomeServer1", True),
        ("3488", True),
        ("F454", False),
        ("F454", True),
    ],
)
async def test_withdrawn_reversal_bare_plain_keeps_protective_stop(
    hass, pulse_clock, model, advanced
):
    """HIGH-1A: Pulse 1's bare plain moving frame must not revoke protective STOP."""
    handler = _handler(hass, model)
    cover = _build_timed_cover(
        hass, handler, where="52", advanced=advanced, slat_tilt=True
    )
    cover._attr_current_cover_tilt_position = 50
    frames: list[str] = []

    async def transmit(message, **kwargs):
        frames.append(str(message))
        if len(frames) == 1:
            _receive(cover, PREAMBLE)
        elif str(message) == "*#2*54*10##":
            await cover.async_open_cover_tilt()
            _receive(cover, _dim("52", 102, info=14))
            await asyncio.sleep(0)
            assert cover._protective_tilt is not None
            # Filtering gateways (F461/F459/MHS1/3488) drop moving DIM 10 for 101..254,
            # and timed covers never emit DIM 10: only bare plain DOWN arrives.
            _receive(cover, DOWN)
            assert cover._protective_tilt is not None
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await cover.async_close_cover_tilt()
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
        assert frames == [DOWN, "*#2*54*10##", STOP]
        assert not cover._is_tilting and cover._stop_task is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize(
    ("model", "advanced"),
    [
        ("F461", True),
        ("F459", True),
        ("MyHomeServer1", True),
        ("3488", True),
        ("F454", False),
    ],
)
async def test_active_reversal_bare_plain_keeps_auto_stop(
    hass, pulse_clock, model, advanced
):
    """HIGH-1B: Pulse 1's bare plain moving echo must not cancel Pulse 2's auto-stop."""
    gateway = _FakeGateway(model)
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=advanced, slat_tilt=True, slat_time=1.2
    )
    cover._attr_current_cover_tilt_position = 50
    try:
        await cover.async_close_cover_tilt()
        assert cover._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await cover.async_open_cover_tilt()
        timer = cover._stop_task
        assert timer is not None and cover._tilt_pulse()
        gateway.deliveries[1][1].set_result(pulse_clock.now)
        await _wait_for_fallback(cover, pulse_clock.now)
        # Pulse 1's delayed bare DOWN arrives before Pulse 2's UP echo.
        _receive(cover, DOWN)
        assert cover._is_tilting and cover._stop_task is timer
        # Pulse 2 confirms and finishes with STOP.
        _receive(cover, UP)
        assert cover._move_confirmed and cover._stop_task is timer
        pulse_clock.now += cover._tilt_duration
        await asyncio.wait_for(timer, 1)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, UP, STOP]
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert not cover._is_tilting
    finally:
        _cleanup_cover(cover)


async def test_active_reversal_second_bare_plain_is_external_takeover(hass, pulse_clock):
    """HIGH-1: Only ONE bare plain prior moving echo is claimed; a second is takeover."""
    gateway = _FakeGateway("F461")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, slat_tilt=True, slat_time=1.2
    )
    cover._attr_current_cover_tilt_position = 50
    try:
        await cover.async_close_cover_tilt()
        assert cover._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await cover.async_open_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        _receive(cover, DOWN)
        assert cover._is_tilting and cover._stop_task is timer
        _receive(cover, DOWN)
        assert not cover._is_tilting and cover._stop_task is None
        await asyncio.gather(timer, return_exceptions=True)
    finally:
        _cleanup_cover(cover)


async def test_two_step_180_restored_offline_zero_budget_runs_followup(
    hass, pulse_clock, monkeypatch
):
    """HIGH-2A: Restored 180 deg blind moved offline to 252 must still run Step 2."""
    cover, gateway = await _restored_blind(hass, 2.0)
    cover._tilt_geometry = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    cover._attr_current_cover_tilt_position = None
    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0)
    try:
        await cover.async_open_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(cover, pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", 252))
        assert cover.current_cover_tilt_position == 0 and cover._tilt_duration == 0.0
        await asyncio.wait_for(timer, 1)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP]
        followup = cover._tilt_followup_task
        assert followup is not None
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.wait_for(followup, 1)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP, UP]
        assert cover._tilt_duration == pytest.approx(1.0)
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        _receive(cover, UP)
        pulse_clock.now += 1.0
        await asyncio.wait_for(cover._stop_task, 1)
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP, UP, STOP]
        assert cover.current_cover_tilt_position == 50
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("mode", ["early", "late", "sync", "rejected", "unchanged"])
async def test_two_step_180_unconfirmed_snapshot_followup(
    hass, pulse_clock, monkeypatch, mode
):
    """HIGH-2B: Live 180 deg blind with unconfirmed snapshot confirms home_end and runs Step 2."""
    gateway = _FakeGateway("F454")
    sent_sync: list[str] = []
    if mode == "sync":
        async def sync_send(command, **_kwargs):
            sent_sync.append(str(command))
            return None

        gateway.send = sync_send  # type: ignore[method-assign]
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=2.0
    )
    cover._tilt_geometry = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    cover._attr_current_cover_tilt_position = None
    settle_event = asyncio.Event()
    real_sleep = asyncio.sleep

    async def controlled_sleep(delay, *args, **kwargs):
        if mode in ("late", "sync") and delay == pytest.approx(0.3):
            await settle_event.wait()
            return None
        return await real_sleep(0)

    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0.3 if mode in ("late", "sync") else 0.0)
    if mode in ("late", "sync"):
        monkeypatch.setattr("custom_components.myhome.cover.asyncio.sleep", controlled_sleep)
    try:
        await cover.async_open_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        if mode == "sync":
            await real_sleep(0)
        else:
            assert cover._tilt_pulse()
            gateway.deliveries[0][1].set_result(pulse_clock.now)
        if mode == "rejected":
            _receive(cover, _dim("52", 50, info=14))
        else:
            _receive(cover, PREAMBLE, _dim("52", 50), "*2*1000#2*52##", STOP)
        pulse_clock.now += MOTOR_START_DELAY + 2.0
        if mode == "sync":
            cover._tilt_timing_changed.set()
        await asyncio.wait_for(timer, 1)
        followup = cover._tilt_followup_task
        if mode == "sync":
            assert sent_sync == [DOWN, STOP]
            assert followup is not None
            _receive(cover, _dim("52", 49))
            assert cover.current_cover_tilt_position == 0
            settle_event.set()
            await asyncio.wait_for(followup, 1)
            assert sent_sync == [DOWN, STOP, UP]
            _receive(cover, UP)
            pulse_clock.now += 1.0
            await asyncio.wait_for(cover._stop_task, 1)
            assert sent_sync == [DOWN, STOP, UP, STOP]
            assert cover.current_cover_tilt_position == 50
            return

        assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP]
        assert followup is not None
        if mode == "early":
            _receive(cover, _dim("52", 49))
        elif mode == "unchanged":
            _receive(cover, _dim("52", 50))
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await real_sleep(0)
        if mode == "late":
            _receive(cover, _dim("52", 49))
            assert cover.current_cover_tilt_position == 0
            settle_event.set()
        await asyncio.wait_for(followup, 1)
        if mode in ("rejected", "unchanged"):
            assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP]
            assert cover.current_cover_tilt_position is None
        else:
            assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP, UP]
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            _receive(cover, UP)
            pulse_clock.now += 1.0
            await asyncio.wait_for(cover._stop_task, 1)
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await real_sleep(0)
            assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP, UP, STOP]
            assert cover.current_cover_tilt_position == 50
    finally:
        settle_event.set()
        _cleanup_cover(cover)


async def test_scope_cover_ignores_collective_dim10(hass, pulse_clock):
    """HIGH-3: Scope covers must ignore collective DIM 10 frames (memberless and tilting)."""
    gateway = _FakeGateway("F454")
    memberless = _make_scope_cover(hass, gateway, "6", [], slat_tilt=True, slat_time=1.2)
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 0
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        for where in ("0", "6", "#1"):
            _receive(memberless, _dim(where, 50))
        assert memberless.current_cover_position is None

        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None and scope._is_tilting and member._tilt_follows is scope
        for where in ("0", "5", "#1"):
            _receive(scope, _dim(where, 50))
        assert scope._stop_task is timer and scope._is_tilting
        assert member._is_tilting and member._tilt_follows is scope
    finally:
        _cleanup_cover(memberless)
        _cleanup_cover(member)
        _cleanup_cover(scope)


async def test_scope_member_follow_pulse_commitment(hass, pulse_clock):
    """HIGH-4A & 4B: Native scope member tracks leader commitment and queued state."""
    handler = _handler(hass, "F454")
    member = _build_timed_cover(
        hass, handler, where="52", advanced=True, position=100, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, handler, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await scope.async_close_cover_tilt()
        assert member._tilt_follows is scope and member._tilt_pulse is not None
        # HIGH-4B: While scope command is still queued uncommitted, stray preamble must not arm.
        _receive(member, PREAMBLE)
        assert not member._tilt_pulse.preamble

        # Commit scope's pulse as CommandWorkerPool does right before transmit.
        assert scope._tilt_pulse is not None and scope._tilt_pulse()
        _receive(member, PREAMBLE)
        assert member._tilt_pulse.preamble

        # HIGH-4A (1): Direct reversal on member inherits prior_direction="close" and tolerates F454 echo.
        await member.async_open_cover_tilt()
        timer = member._stop_task
        assert timer is not None and member._tilt_pulse is not None
        assert member._tilt_pulse.prior_direction == "close"
        _receive(member, _dim("52", 102, 12), DOWN)
        assert member._is_tilting and member._stop_task is timer

        # HIGH-4A (2): Withdrawing the uncommitted reversal arms protective STOP for the prior close.
        _receive(member, _dim("52", 102, info=14))
        await asyncio.sleep(0)
        assert member._protective_tilt is not None
        assert member._protective_tilt.prior_direction == "close"
    finally:
        handler._command_pool.close()
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("early", [True, False])
async def test_status_poll_does_not_poison_unconfirmed_tilt_stop(hass, pulse_clock, early):
    """MEDIUM-5: A poll reply with unchanged height must not poison stop_level or wipe claim."""
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.6
    )
    cover._attr_current_cover_tilt_position = 20
    try:
        await cover.async_set_cover_tilt_position(tilt_position=50)
        timer = cover._stop_task
        assert cover._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", 50), "*2*1000#1*52##", STOP)
        pulse_clock.now += MOTOR_START_DELAY + 0.48
        await asyncio.wait_for(timer, 1)
        assert [frame for frame, _ in gateway.deliveries] == [UP, STOP]

        poll = _parse_event(_dim("52", 50))
        poll._from_status_request = True
        if early:
            cover.handle_event(poll)
            _receive(cover, _dim("52", 51))
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        else:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
            cover.handle_event(poll)
            assert cover._unconfirmed_tilt_end is not None
            _receive(cover, _dim("52", 51))
        assert cover.current_cover_position == 51
        assert cover.current_cover_tilt_position == 50
        assert not cover._is_tilting and cover._unconfirmed_tilt_end is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize(
    ("model", "info"),
    [("MH201", 12), ("MH202", 13), ("F454", 12), ("F461", 13)],
)
async def test_locked_native_scope_member_does_not_advance_tilt(
    hass, pulse_clock, model, info
):
    """MEDIUM-6: Unconfirmed locked native scope member must not advance tilt on INFO 12/13."""
    gateway = _FakeGateway(model)
    gateway.emits_cover_pre_move_stop = model in ("F454", "F461")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.6
    )
    member._attr_current_cover_tilt_position = 0
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.6)
    try:
        await scope.async_open_cover_tilt()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(scope, pulse_clock.now)
        pulse_clock.now += MOTOR_START_DELAY + 0.4
        assert not member._move_confirmed and member._tilt_follows is scope
        _receive(member, _dim("52", 50, state=10, info=info))
        assert not member._is_tilting and member.actuator_locked is True
        assert member.current_cover_tilt_position == 0
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize(("raw", "expected_pos"), [(50, 50), (100, 100), (255, None)])
@pytest.mark.parametrize("order", ["snapshot_first", "moving_first"])
async def test_confirmed_tilt_external_stationary_dim10_same_height_stops(
    hass, pulse_clock, raw, expected_pos, order
):
    """MEDIUM-7: After snapshot + _move_confirmed, same-height stationary DIM 10 ends tilt."""
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass,
        gateway,
        where="52",
        advanced=True,
        position=expected_pos,
        slat_tilt=True,
        slat_time=1.6,
    )
    cover._attr_current_cover_tilt_position = 100
    try:
        await cover.async_close_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(cover, pulse_clock.now)
        _receive(cover, PREAMBLE)
        if order == "snapshot_first":
            _receive(cover, _dim("52", raw), DOWN)
        else:
            _receive(cover, DOWN, _dim("52", raw))
        assert cover._move_confirmed and cover._tilt_pulse.snapshot is not None
        assert cover._stop_task is timer
        pulse_clock.now += 0.4
        # External stationary STOP at the exact same height (or 255 -> 255).
        _receive(cover, _dim("52", raw))
        assert not cover._is_tilting and cover._stop_task is None
        assert cover._ran_since_start
        assert cover.current_cover_position == expected_pos
        await asyncio.gather(timer, return_exceptions=True)
    finally:
        _cleanup_cover(cover)


async def test_tilt_pulse_pre_check_valid_during_async_move(hass, pulse_clock):
    """LOW-8: pre_check must be True while _async_move is awaiting send()."""
    gateway = _FakeGateway("F454")
    seen_checks: list[tuple[bool, bool]] = []
    captured_guard: list[object] = []

    async def immediate_guard_send(command, *, guard=None):
        if guard is not None:
            captured_guard.append(guard)
            seen_checks.append((guard.pre_check(), guard()))
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        gateway.deliveries.append((str(command), fut))
        return fut

    gateway.send = immediate_guard_send  # type: ignore[method-assign]
    cover = _build_timed_cover(hass, gateway, where="52", advanced=True, slat_tilt=True)
    try:
        await cover.async_close_cover_tilt()
        assert seen_checks == [(True, True)]
        guard = captured_guard[0]
        assert guard.pre_check() is True
        cover._begin_stop()
        assert guard.pre_check() is False
    finally:
        _cleanup_cover(cover)


async def test_full_frame_scheduler_blocks_premature_preamble(hass, pulse_clock):
    """LOW-9: Stray *2*1000#0*52## while suspended on full FrameScheduler must not arm preamble."""
    handler = _handler(hass, "F454")
    handler.send_buffer = FrameScheduler(maxsize=1)
    handler._command_pool.send_buffer = handler.send_buffer
    blocker = asyncio.get_running_loop().create_future()
    handler.send_buffer.put_nowait(
        {"message": OWNAutomationCommand.get_shutter_status("54"), "is_status_request": True, "written": blocker}
    )
    cover = _build_timed_cover(hass, handler, where="52", advanced=True, position=50, slat_tilt=True)
    tilt_task: asyncio.Task[None] | None = None
    try:
        tilt_task = asyncio.create_task(cover.async_close_cover_tilt())
        await asyncio.sleep(0)
        assert not tilt_task.done()
        assert cover._tilt_pulse is not None and cover._pulse_written is None
        _receive(cover, PREAMBLE)
        assert not cover._tilt_pulse.preamble
        # Release scheduler slot so tilt_task finishes cleanly.
        handler.send_buffer.get_nowait()
        handler.send_buffer.task_done()
        await asyncio.wait_for(tilt_task, 1)
    finally:
        if tilt_task is not None and not tilt_task.done():
            tilt_task.cancel()
            await asyncio.gather(tilt_task, return_exceptions=True)
        handler._command_pool.close()
        _cleanup_cover(cover)


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("outcome", ["delivered", "sync", "failed", "cancelled", "raises"])
async def test_scope_stop_clears_member_protective_tilt(hass, pulse_clock, advanced, outcome):
    """LOW-10 & A3: Scope STOP keeps member protective STOP armed until S5 is delivered."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=advanced, position=100, slat_tilt=True
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True)
    try:
        await member.async_close_cover_tilt()
        assert member._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await member.async_open_cover_tilt()
        _receive(member, _dim("52", 102, info=14))
        await asyncio.sleep(0)
        assert not member._is_tilting and member._active_protection() is not None
        prot = member._protective_tilt
        if outcome == "raises":
            orig_send = gateway.send
            gateway.send = AsyncMock(side_effect=HomeAssistantError("scope stop down"))  # type: ignore[method-assign]
            with pytest.raises(HomeAssistantError, match="scope stop down"):
                await scope.async_stop_cover()
            gateway.send = orig_send  # type: ignore[method-assign]
            assert member._active_protection() is prot
            return
        if outcome == "sync":
            orig_send = gateway.send
            gateway.send = AsyncMock(return_value=None)  # type: ignore[method-assign]
            await scope.async_stop_cover()
            gateway.send = orig_send  # type: ignore[method-assign]
            assert member._protective_tilt is None
            return
        await scope.async_stop_cover()
        # Before S5 delivery settles, fallback point STOP protection must remain armed.
        assert member._active_protection() is prot
        stop_fut = gateway.deliveries[-1][1]
        if outcome == "delivered":
            stop_fut.set_result(pulse_clock.now)
            await asyncio.sleep(0)
            assert member._protective_tilt is None
        elif outcome == "failed":
            stop_fut.set_exception(OSError("scope stop nack"))
            await asyncio.sleep(0)
            assert member._active_protection() is prot
        else:
            stop_fut.cancel()
            await asyncio.sleep(0)
            assert member._active_protection() is prot
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("source", ["direct", "auto_stop"])
async def test_failed_tilt_stop_send_writes_ha_state(hass, pulse_clock, source):
    """LOW-11 & B3: Failed STOP send during confirmed tilt publishes cleared state via _publish_state."""
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    cover.platform = MagicMock()
    cover._attr_current_cover_tilt_position = 100
    try:
        await cover.async_close_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(cover, DOWN)
        assert cover._move_confirmed and cover.is_closing
        cover.async_write_ha_state.reset_mock()
        cover.async_schedule_update_ha_state.reset_mock()
        gateway.send = AsyncMock(side_effect=HomeAssistantError("bus down"))  # type: ignore[method-assign]
        if source == "direct":
            with pytest.raises(HomeAssistantError, match="bus down"):
                await cover.async_stop_cover()
        else:
            pulse_clock.now += cover._tilt_duration
            await asyncio.wait_for(timer, 1)
        assert not cover._is_tilting and not cover.is_closing
        cover.async_schedule_update_ha_state.assert_called()
    finally:
        _cleanup_cover(cover)


async def test_failed_tilt_stop_without_entity_id_preserves_original_error(hass, pulse_clock):
    """B3: Without entity_id, failed manual STOP must not mask HomeAssistantError with NoEntitySpecifiedError."""
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    cover._attr_current_cover_tilt_position = 100
    try:
        await cover.async_close_cover_tilt()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(cover, DOWN)
        assert cover._move_confirmed and cover.is_closing
        cover.entity_id = None  # type: ignore[assignment]
        cover.async_write_ha_state = MyHOMECover.async_write_ha_state.__get__(cover)  # type: ignore[method-assign]
        gateway.send = AsyncMock(side_effect=HomeAssistantError("bus down"))  # type: ignore[method-assign]
        with pytest.raises(HomeAssistantError, match="bus down"):
            await cover.async_stop_cover()
        assert not cover._is_tilting and not cover.is_closing
    finally:
        _cleanup_cover(cover)


async def test_pre_commit_same_height_snapshot_ignored_before_reversal_commit(hass, pulse_clock):
    """A1: Uncommitted reversal must not consume stale same-height DIM 10 snapshot before commit."""
    handler = _handler(hass, "F454")
    cover = _build_timed_cover(
        hass, handler, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    cover._attr_current_cover_tilt_position = 50
    frames: list[str] = []

    async def transmit(message, **kwargs):
        frame = str(message)
        frames.append(frame)
        if frame == DOWN:
            _receive(cover, PREAMBLE, _dim("52", 50))
        elif frame == "*#2*54*10##":
            await cover.async_open_cover_tilt()
            assert cover._tilt_pulse is not None and not cover._tilt_pulse.committed
            # Stale P + stationary 50 arrives while U is still uncommitted in queue.
            _receive(cover, PREAMBLE, _dim("52", 50))
            assert not cover._tilt_pulse.preamble
            assert cover._tilt_pulse.snapshot is None
            _receive(cover, _dim("52", 50, 12), DOWN)
            pulse_clock.now += 0.12
        elif frame == UP:
            _receive(cover, PREAMBLE, _dim("52", 49), "*2*1000#1*52##", STOP, _dim("52", 49, 11), UP)
            pulse_clock.now += cover._tilt_duration
        elif frame == STOP:
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await cover.async_close_cover_tilt()
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
            await asyncio.sleep(0)
        assert frames == [DOWN, "*#2*54*10##", UP, STOP]
        assert not cover._is_tilting and cover._stop_task is None
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("failure", ["cancel", "exception", "send_raises"])
async def test_scope_takeover_cancelled_before_commit_protects_member_motor(
    hass, pulse_clock, advanced, failure
):
    """A2: Failed/cancelled uncommitted scope tilt must trigger protective STOP for running member."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await member.async_close_cover_tilt()
        assert member._tilt_pulse is not None and member._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(member, DOWN)
        assert member._move_confirmed and member._is_tilting

        if failure == "send_raises":
            orig_send = gateway.send

            async def fail_scope_once(command, **kwargs):
                if str(command) == "*2*1*5##":
                    raise HomeAssistantError("scope enqueue failed")
                return await orig_send(command, **kwargs)

            gateway.send = fail_scope_once  # type: ignore[method-assign]
            with pytest.raises(HomeAssistantError, match="scope enqueue failed"):
                await scope.async_open_cover_tilt()
            await asyncio.sleep(0)
            assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP]
            return

        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None and member._tilt_follows is scope
        scope_fut = gateway.deliveries[-1][1]
        if failure == "cancel":
            scope_fut.cancel()
        else:
            scope_fut.set_exception(OSError("scope send failed"))
        await asyncio.wait_for(timer, 1)
        await asyncio.sleep(0)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, "*2*1*5##", STOP]
        assert not member._is_tilting
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("target", ["point", "scope"])
@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_two_step_180_failed_stop_cancels_followup(
    hass, pulse_clock, monkeypatch, target, failure
):
    """A4 (1): Failed/cancelled STOP during 180 deg homing must not infer tilt=0 or fire Step 2."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=2.0
    )
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    member._tilt_geometry = geom
    member._attr_current_cover_tilt_position = None
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=2.0)
    scope._tilt_geometry = geom
    actor = member if target == "point" else scope
    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0)
    try:
        await actor.async_open_cover_tilt()
        timer = actor._stop_task
        assert timer is not None
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(actor, "*2*2*52##" if target == "point" else "*2*2*5##")
        if target == "scope":
            _receive(member, DOWN)
        pulse_clock.now += 2.0
        await asyncio.wait_for(timer, 1)
        followup = actor._tilt_followup_task
        stop_fut = gateway.deliveries[-1][1]
        if failure == "error":
            stop_fut.set_exception(OSError("stop lost"))
        else:
            stop_fut.cancel()
        await asyncio.sleep(0)
        if followup is not None:
            await asyncio.wait_for(asyncio.gather(followup, return_exceptions=True), 1)
        expected = [DOWN, STOP] if target == "point" else ["*2*2*5##", "*2*0*5##"]
        assert [frame for frame, _ in gateway.deliveries] == expected
        assert member.current_cover_tilt_position is None
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


async def test_two_step_180_info14_during_settle_cancels_followup(
    hass, pulse_clock, monkeypatch
):
    """A4 (2): INFO 14 arriving during post-STOP settle window must cancel Step 2."""
    cover, gateway = await _restored_blind(hass, 2.0)
    cover._tilt_geometry = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    cover._attr_current_cover_tilt_position = None
    settle_gate = asyncio.Event()
    real_sleep = asyncio.sleep

    async def hold_settle(delay, *args, **kwargs):
        if delay == pytest.approx(0.6):
            await settle_gate.wait()
            return None
        return await real_sleep(0)

    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0.6)
    monkeypatch.setattr("custom_components.myhome.cover.asyncio.sleep", hold_settle)
    try:
        await cover.async_open_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(cover, pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", 252))
        await asyncio.wait_for(timer, 1)
        followup = cover._tilt_followup_task
        assert followup is not None
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await real_sleep(0)
        # INFO 14 arrives after STOP callback during the 600ms settle interval.
        _receive(cover, _dim("52", 252, info=14))
        settle_gate.set()
        await asyncio.wait_for(asyncio.gather(followup, return_exceptions=True), 1)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP]
    finally:
        settle_gate.set()
        _cleanup_cover(cover)


@pytest.mark.parametrize("mode", ["early_49", "late_49", "early_jump_30", "late_jump_30"])
async def test_two_step_180_scope_unconfirmed_followup_symmetry(
    hass, pulse_clock, monkeypatch, mode
):
    """A5 (1 & 2): Scope 180 deg homing handles early/late 49 symmetrically and blocks 50->30 jumps."""
    gateway = _FakeGateway("F454")
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=2.0
    )
    member._tilt_geometry = geom
    member._attr_current_cover_tilt_position = None
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=2.0)
    scope._tilt_geometry = geom
    settle_gate = asyncio.Event()
    real_sleep = asyncio.sleep

    async def hold_settle(delay, *args, **kwargs):
        if mode.startswith("late") and delay == pytest.approx(0.6):
            await settle_gate.wait()
            return None
        return await real_sleep(0)

    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0.6 if mode.startswith("late") else 0.0)
    if mode.startswith("late"):
        monkeypatch.setattr("custom_components.myhome.cover.asyncio.sleep", hold_settle)
    try:
        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None and scope._tilt_pulse is not None and scope._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(member, "*2*1000#0*5##", _dim("52", 50))
        pulse_clock.now += MOTOR_START_DELAY + 2.0
        await asyncio.wait_for(timer, 1)
        followup = scope._tilt_followup_task
        assert followup is not None
        target_level = 49 if mode.endswith("49") else 30
        if mode.startswith("early"):
            _receive(member, _dim("52", target_level))
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await real_sleep(0)
        if mode.startswith("late"):
            await real_sleep(0)
            _receive(member, _dim("52", target_level))
            settle_gate.set()
        await asyncio.wait_for(asyncio.gather(followup, return_exceptions=True), 1)
        if mode.endswith("49"):
            assert [frame for frame, _ in gateway.deliveries] == ["*2*2*5##", "*2*0*5##", "*2*1*5##"]
            assert member.current_cover_tilt_position == 0
        else:
            assert [frame for frame, _ in gateway.deliveries] == ["*2*2*5##", "*2*0*5##"]
    finally:
        settle_gate.set()
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("takeover", ["dim11", "info12", "info13", "info14", "motion"])
async def test_two_step_180_scope_restored_member_takeover_during_settle(
    hass, pulse_clock, monkeypatch, takeover
):
    """A5 (3): Member external takeover during scope settle window must cancel U5."""
    member, gateway = await _restored_blind(hass, 2.0)
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    member._tilt_geometry = geom
    member._attr_current_cover_tilt_position = None
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=2.0)
    scope._tilt_geometry = geom
    settle_gate = asyncio.Event()
    real_sleep = asyncio.sleep

    async def hold_settle(delay, *args, **kwargs):
        if delay == pytest.approx(0.6):
            await settle_gate.wait()
            return None
        return await real_sleep(0)

    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0.6)
    monkeypatch.setattr("custom_components.myhome.cover.asyncio.sleep", hold_settle)
    try:
        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None and scope._tilt_pulse is not None and scope._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(member, "*2*1000#0*5##", _dim("52", 252))
        pulse_clock.now += MOTOR_START_DELAY + 2.0
        await asyncio.wait_for(timer, 1)
        followup = scope._tilt_followup_task
        assert followup is not None
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await real_sleep(0)
        frame = {
            "dim11": "*#2*52*#11#001*40##",
            "info12": _dim("52", 252, info=12),
            "info13": _dim("52", 252, info=13),
            "info14": _dim("52", 252, info=14),
            "motion": UP,
        }[takeover]
        _receive(member, frame)
        settle_gate.set()
        await asyncio.wait_for(asyncio.gather(followup, return_exceptions=True), 1)
        assert [frame for frame, _ in gateway.deliveries] == ["*2*2*5##", "*2*0*5##"]
    finally:
        settle_gate.set()
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("poll_raw", [47, 77])
async def test_timed_cover_poll_during_stop_correlation_preserves_state(
    hass, pulse_clock, early, poll_raw
):
    """A6 (1): Timed cover status poll during STOP correlation must not corrupt height/tilt/drift."""
    cover, gateway = await _unconfirmed_pulse(hass, pulse_clock, 102, timed=True)
    try:
        poll = _parse_event(_dim("52", poll_raw))
        poll._from_status_request = True
        if early:
            cover.handle_event(poll)
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
        else:
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            await asyncio.sleep(0)
            cover.handle_event(poll)
        _receive(cover, PREAMBLE, _dim("52", 102), STOP)
        assert cover.current_cover_position == cover._start_position == 47
        assert cover.current_cover_tilt_position == 80
        assert cover._position_drift_bound == 3.5
        await cover.async_set_cover_position(position=55)
        assert gateway.deliveries[-1][0] == UP
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("poll_raw", [49, 60, 255])
async def test_advanced_cover_changed_poll_after_stop_preserves_unconfirmed_claim(
    hass, pulse_clock, poll_raw
):
    """A6 (2): Tagged poll with 49/60/255 after STOP callback must not wipe _unconfirmed_tilt_end."""
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.6
    )
    cover._attr_current_cover_tilt_position = 20
    try:
        await cover.async_set_cover_tilt_position(tilt_position=50)
        timer = cover._stop_task
        assert cover._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(cover, PREAMBLE, _dim("52", 50), "*2*1000#1*52##", STOP)
        pulse_clock.now += MOTOR_START_DELAY + 0.48
        await asyncio.wait_for(timer, 1)
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        assert cover._unconfirmed_tilt_end is not None

        poll = _parse_event(_dim("52", poll_raw))
        poll._from_status_request = True
        cover.handle_event(poll)
        assert cover._unconfirmed_tilt_end is not None
        _receive(cover, _dim("52", 51))
        assert cover.current_cover_position == 51
        assert cover.current_cover_tilt_position == 50
    finally:
        _cleanup_cover(cover)


async def test_reversal_failover_f454_to_f461_bare_plain_keeps_stop(hass, pulse_clock):
    """B1 (1): Failover F454 -> F461 mid-reversal allows bare old moving echo."""
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=100, slat_tilt=True, slat_time=1.2
    )
    cover._attr_current_cover_tilt_position = 50
    try:
        await cover.async_close_cover_tilt()
        assert cover._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await cover.async_open_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        # Switch active gateway route to filtering F461 before old D arrives.
        gateway.model = "F461"
        _receive(cover, DOWN)
        assert cover._is_tilting and cover._stop_task is timer
        assert cover._tilt_pulse()
        gateway.deliveries[1][1].set_result(pulse_clock.now)
        _receive(cover, UP)
        pulse_clock.now += cover._tilt_duration
        await asyncio.wait_for(timer, 1)
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, UP, STOP]
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize(
    ("model", "raw", "withdrawn"),
    [
        ("F454", 50, False),
        ("F454", 102, False),
        ("F461", 50, False),
        ("F454", 50, True),
        ("F454", 102, True),
        ("F461", 50, True),
    ],
)
async def test_reversal_reordered_plain_before_dim10_keeps_stop(
    hass, pulse_clock, model, raw, withdrawn
):
    """B1 (2): Reordered old plain D before moving DIM 10 keeps active STOP or protective STOP."""
    if not withdrawn:
        gateway = _FakeGateway(model)
        cover = _build_timed_cover(
            hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
        )
        cover._attr_current_cover_tilt_position = 50
        try:
            await cover.async_close_cover_tilt()
            assert cover._tilt_pulse()
            gateway.deliveries[0][1].set_result(pulse_clock.now)
            await cover.async_open_cover_tilt()
            timer = cover._stop_task
            assert timer is not None and cover._tilt_pulse()
            gateway.deliveries[1][1].set_result(pulse_clock.now)
            # Old plain D arrives BEFORE moving DIM 10 (12).
            _receive(cover, DOWN, _dim("52", raw, 12))
            assert cover._is_tilting and cover._stop_task is timer
            _receive(cover, UP)
            pulse_clock.now += cover._tilt_duration
            await asyncio.wait_for(timer, 1)
            assert [frame for frame, _ in gateway.deliveries] == [DOWN, UP, STOP]
        finally:
            _cleanup_cover(cover)
        return

    handler = _handler(hass, model)
    cover = _build_timed_cover(
        hass, handler, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    cover._attr_current_cover_tilt_position = 50
    frames: list[str] = []

    async def transmit(message, **kwargs):
        frames.append(str(message))
        if len(frames) == 1:
            _receive(cover, PREAMBLE)
        elif str(message) == "*#2*54*10##":
            await cover.async_open_cover_tilt()
            _receive(cover, _dim("52", raw, info=14))
            await asyncio.sleep(0)
            assert cover._protective_tilt is not None
            # Old plain D arrives BEFORE moving DIM 10 (12) while protective STOP is queued.
            _receive(cover, DOWN, _dim("52", raw, 12))
            assert cover._protective_tilt is not None
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await cover.async_close_cover_tilt()
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
        assert frames == [DOWN, "*#2*54*10##", STOP]
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("advanced", [True, False])
async def test_pre_commit_scope_then_point_reversal_keeps_point_pulse(
    hass, pulse_clock, advanced
):
    """B2 (1): Queueing point U before scope D5 commits must survive D5's moving echo."""
    handler = _handler(hass, "F454")
    member = _build_timed_cover(
        hass, handler, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, handler, "5", [member], slat_tilt=True, slat_time=1.2)
    frames: list[str] = []

    async def transmit(message, **kwargs):
        frame = str(message)
        frames.append(frame)
        if frame == "*2*2*5##":
            if advanced:
                _receive(member, _dim("52", 50, 12), DOWN)
            else:
                _receive(member, DOWN)
            assert member._is_tilting and member._stop_task is not None
        elif frame == UP:
            _receive(member, UP)
            pulse_clock.now += member._tilt_duration
        elif frame == STOP:
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await scope.async_close_cover_tilt()
            # Directly queue point U BEFORE scope D5 commits.
            await member.async_open_cover_tilt()
            await asyncio.wait_for(handler.sending_loop(0), 2)
            await asyncio.sleep(0)
        assert UP in frames and STOP in frames
        assert not member._is_tilting
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("reversals", [1, 2])
async def test_scope_double_reversal_old_member_echo_keeps_follower(
    hass, pulse_clock, advanced, reversals
):
    """B2 (2): Old member moving echo after 1 or 2 area reversals must not detach follower."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await scope.async_close_cover_tilt()
        assert scope._tilt_pulse is not None and scope._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await scope.async_open_cover_tilt()
        if reversals == 2:
            assert scope._tilt_pulse is not None and scope._tilt_pulse()
            gateway.deliveries[1][1].set_result(pulse_clock.now)
            await scope.async_close_cover_tilt()
        old_frames = (
            (_dim("52", 50, 12 if reversals == 1 else 11), DOWN if reversals == 1 else UP)
            if advanced
            else (DOWN if reversals == 1 else UP,)
        )
        _receive(member, *old_frames)
        assert member._is_tilting and member._tilt_follows is scope
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


async def test_scope_reversal_cancelled_before_commit_protects_via_scope_stop(hass, pulse_clock):
    """A2: Cancelled scope reversal sends scope protective S5 without duplicate point STOP."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await scope.async_close_cover_tilt()
        assert scope._tilt_pulse is not None and scope._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None and member._tilt_follows is scope
        gateway.deliveries[1][1].cancel()
        await asyncio.wait_for(timer, 1)
        await asyncio.sleep(0)
        assert [frame for frame, _ in gateway.deliveries] == ["*2*2*5##", "*2*1*5##", "*2*0*5##"]
        assert not member._is_tilting and member._protective_tilt is None
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize(
    ("first_dir", "raw"),
    [("close", 102), ("close", 100), ("open", 252), ("open", 0)],
)
async def test_pre_commit_changed_snapshot_arms_protective_stop(
    hass, pulse_clock, first_dir, raw
):
    """R3-1: Changed predecessor DIM 10 before reversal commit must arm protective STOP."""
    handler = _handler(hass, "F454")
    cover = _build_timed_cover(
        hass, handler, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    cover._attr_current_cover_tilt_position = 50
    first_frame = DOWN if first_dir == "close" else UP
    first_what = 2 if first_dir == "close" else 1
    frames: list[str] = []

    async def transmit(message, **kwargs):
        frame = str(message)
        frames.append(frame)
        if frame == "*#2*54*10##":
            if first_dir == "close":
                await cover.async_open_cover_tilt()
            else:
                await cover.async_close_cover_tilt()
            assert cover._tilt_pulse is not None and not cover._tilt_pulse.committed
            # Old P + changed stationary level + direction translation + STOP + moving arrive
            # while the reversal is still uncommitted in the queue.
            _receive(
                cover,
                PREAMBLE,
                _dim("52", raw),
                f"*2*1000#{first_what}*52##",
                STOP,
                _dim("52", raw, 10 + first_what),
                first_frame,
            )
            await asyncio.sleep(0)
            assert cover._active_protection() is not None
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            if first_dir == "close":
                await cover.async_close_cover_tilt()
            else:
                await cover.async_open_cover_tilt()
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
            await asyncio.sleep(0)
        assert frames == [first_frame, "*#2*54*10##", STOP]
        assert not cover._is_tilting
    finally:
        _cleanup_cover(cover)


@pytest.mark.parametrize("advanced", [True, False])
async def test_scope_double_retap_before_commit_keeps_member_protective_stop(
    hass, pulse_clock, advanced
):
    """R3-2 (1): Committed point D -> uncommitted U5 -> retap D5 cancelled must still send S."""
    handler = _handler(hass, "F454")
    member = _build_timed_cover(
        hass, handler, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, handler, "5", [member], slat_tilt=True, slat_time=1.2)
    frames: list[str] = []

    async def transmit(message, **kwargs):
        frame = str(message)
        frames.append(frame)
        if frame == DOWN:
            _receive(member, DOWN)
        elif frame == "*#2*54*10##":
            await scope.async_open_cover_tilt()
            await scope.async_close_cover_tilt()
            assert scope._pulse_written is not None
            scope._pulse_written.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await member.async_close_cover_tilt()
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
            await asyncio.sleep(0)
        assert frames == [DOWN, "*#2*54*10##", STOP]
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("advanced", [True, False])
async def test_scope_uncommitted_then_point_replacement_both_cancelled_keeps_protective_stop(
    hass, pulse_clock, advanced
):
    """R3-2 (2): Committed D -> uncommitted U5 -> uncommitted point D (both cancelled) must send S."""
    handler = _handler(hass, "F454")
    member = _build_timed_cover(
        hass, handler, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, handler, "5", [member], slat_tilt=True, slat_time=1.2)
    frames: list[str] = []

    async def transmit(message, **kwargs):
        frame = str(message)
        frames.append(frame)
        if frame == DOWN:
            _receive(member, DOWN)
        elif frame == "*#2*54*10##":
            await scope.async_open_cover_tilt()
            u5_fut = scope._pulse_written
            await member.async_close_cover_tilt()
            d_fut = member._pulse_written
            assert u5_fut is not None and d_fut is not None
            u5_fut.cancel()
            d_fut.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await member.async_close_cover_tilt()
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
            await asyncio.sleep(0)
        assert frames == [DOWN, "*#2*54*10##", STOP]
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("failure", ["raises", "failed", "cancelled"])
async def test_scope_stop_failure_during_active_point_tilt_protects_member(
    hass, pulse_clock, advanced, failure
):
    """R3-3: Failed/cancelled/raising area S5 during active point D must queue fallback point S."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await member.async_close_cover_tilt()
        assert member._tilt_pulse is not None and member._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(member, DOWN)
        assert member._move_confirmed and member._is_tilting

        if failure == "raises":
            orig_send = gateway.send

            async def fail_scope_stop(command, **kwargs):
                if str(command) == "*2*0*5##":
                    raise HomeAssistantError("scope stop enqueue failed")
                return await orig_send(command, **kwargs)

            gateway.send = fail_scope_stop  # type: ignore[method-assign]
            with pytest.raises(HomeAssistantError, match="scope stop enqueue failed"):
                await scope.async_stop_cover()
            await asyncio.sleep(0)
            assert not member._is_tilting
            assert [frame for frame, _ in gateway.deliveries] == [DOWN, STOP]
            return

        await scope.async_stop_cover()
        s5_fut = gateway.deliveries[-1][1]
        if failure == "failed":
            s5_fut.set_exception(OSError("scope stop lost"))
        else:
            s5_fut.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not member._is_tilting
        assert [frame for frame, _ in gateway.deliveries] == [DOWN, "*2*0*5##", STOP]
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("target", ["point", "scope"])
@pytest.mark.parametrize("raw", [102, 252])
@pytest.mark.parametrize("failure", ["cancelled", "error"])
async def test_two_step_180_already_done_failed_stop_cancels_followup(
    hass, pulse_clock, monkeypatch, target, raw, failure
):
    """R3-4: Already-cancelled/failed STOP future (e.g. _auth_refused) must not fire Step 2."""
    member, gateway = await _restored_blind(hass, 2.0)
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    member._tilt_geometry = geom
    member._attr_current_cover_tilt_position = None
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=2.0)
    scope._tilt_geometry = geom
    actor = member if target == "point" else scope
    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0)
    orig_send = gateway.send

    async def send_with_done_stop_failure(command, **kwargs):
        if str(command) in (STOP, "*2*0*5##"):
            fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
            if failure == "cancelled":
                setattr(fut, "_not_written", True)
                fut.cancel()
            else:
                fut.set_exception(OSError("auth refused"))
            gateway.deliveries.append((str(command), fut))
            return fut
        return await orig_send(command, **kwargs)

    gateway.send = send_with_done_stop_failure  # type: ignore[method-assign]
    try:
        await actor.async_open_cover_tilt()
        timer = actor._stop_task
        assert timer is not None
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await _wait_for_fallback(actor, pulse_clock.now)
        if target == "point":
            _receive(member, PREAMBLE, _dim("52", raw), DOWN)
        else:
            _receive(member, "*2*1000#0*5##", _dim("52", raw), DOWN)
            _receive(scope, "*2*2*5##")
        pulse_clock.now += 2.0
        await asyncio.wait_for(timer, 1)
        await asyncio.sleep(0)
        if actor._tilt_followup_task is not None:
            await asyncio.wait_for(asyncio.gather(actor._tilt_followup_task, return_exceptions=True), 1)
        expected = [DOWN, STOP] if target == "point" else ["*2*2*5##", "*2*0*5##"]
        assert [frame for frame, _ in gateway.deliveries] == expected
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("takeover", ["dim11", "jump30"])
async def test_two_step_180_two_member_scope_running_phase_takeover_cancels_followup(
    hass, pulse_clock, monkeypatch, takeover
):
    """R3-5 (1): Member takeover during Step 1 (while scope is still tilting) must cancel U5."""
    gateway = _FakeGateway("F454")
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    m52 = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=2.0
    )
    m53 = _build_timed_cover(
        hass, gateway, where="53", advanced=True, position=50, slat_tilt=True, slat_time=2.0
    )
    m52._tilt_geometry = m53._tilt_geometry = geom
    m52._attr_current_cover_tilt_position = m53._attr_current_cover_tilt_position = None
    scope = _make_scope_cover(hass, gateway, "5", [m52, m53], slat_tilt=True, slat_time=2.0)
    scope._tilt_geometry = geom
    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0)
    try:
        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None and scope._tilt_pulse is not None and scope._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(m52, "*2*1000#0*5##", _dim("52", 50), DOWN)
        _receive(m53, "*2*1000#0*5##", _dim("53", 50))
        # Takeover on m53 happens DURING Step 1 while scope is still running!
        if takeover == "dim11":
            _receive(m53, "*#2*53*#11#001*40##")
        else:
            _receive(m53, _dim("53", 30))
        pulse_clock.now += MOTOR_START_DELAY + 2.0
        await asyncio.wait_for(timer, 1)
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await asyncio.sleep(0)
        if scope._tilt_followup_task is not None:
            await asyncio.wait_for(asyncio.gather(scope._tilt_followup_task, return_exceptions=True), 1)
        assert [frame for frame, _ in gateway.deliveries] == ["*2*2*5##", "*2*0*5##"]
    finally:
        _cleanup_cover(m52)
        _cleanup_cover(m53)
        _cleanup_cover(scope)


@pytest.mark.parametrize("timing", ["early", "late"])
@pytest.mark.parametrize("level", [50, 255, 49])
async def test_two_step_180_two_member_scope_unconfirmed_member_symmetry(
    hass, pulse_clock, monkeypatch, timing, level
):
    """R3-5 (2): Two-member scope (0, None) must treat early and late 50/255/49 symmetrically."""
    gateway = _FakeGateway("F454")
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    m52 = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=2.0
    )
    m53 = _build_timed_cover(
        hass, gateway, where="53", advanced=True, position=50, slat_tilt=True, slat_time=2.0
    )
    m52._tilt_geometry = m53._tilt_geometry = geom
    m52._attr_current_cover_tilt_position = m53._attr_current_cover_tilt_position = None
    scope = _make_scope_cover(hass, gateway, "5", [m52, m53], slat_tilt=True, slat_time=2.0)
    scope._tilt_geometry = geom
    settle_gate = asyncio.Event()
    real_sleep = asyncio.sleep

    async def hold_settle(delay, *args, **kwargs):
        if timing == "late" and delay == pytest.approx(0.6):
            await settle_gate.wait()
            return None
        return await real_sleep(0)

    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0.6 if timing == "late" else 0.0)
    if timing == "late":
        monkeypatch.setattr("custom_components.myhome.cover.asyncio.sleep", hold_settle)
    try:
        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None and scope._tilt_pulse is not None and scope._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(m52, "*2*1000#0*5##", _dim("52", 50), DOWN)
        _receive(m53, "*2*1000#0*5##", _dim("53", 50))
        pulse_clock.now += MOTOR_START_DELAY + 2.0
        await asyncio.wait_for(timer, 1)
        followup = scope._tilt_followup_task
        if timing == "early":
            _receive(m53, _dim("53", level))
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        await real_sleep(0)
        if timing == "late":
            await real_sleep(0)
            _receive(m53, _dim("53", level))
            settle_gate.set()
        if followup is not None:
            await asyncio.wait_for(asyncio.gather(followup, return_exceptions=True), 1)
        if level == 49:
            assert [frame for frame, _ in gateway.deliveries] == ["*2*2*5##", "*2*0*5##", "*2*1*5##"]
            assert m52.current_cover_tilt_position == 0 and m53.current_cover_tilt_position == 0
        else:
            assert [frame for frame, _ in gateway.deliveries] == ["*2*2*5##", "*2*0*5##"]
            assert m53.current_cover_tilt_position is None
    finally:
        settle_gate.set()
        _cleanup_cover(m52)
        _cleanup_cover(m53)
        _cleanup_cover(scope)


@pytest.mark.parametrize("when", ["before_commit", "after_commit"])
@pytest.mark.parametrize("advanced", [True, False])
async def test_scope_reversal_delayed_plain_area_moving_keeps_stop(
    hass, pulse_clock, when, advanced
):
    """R3-6: Delayed plain *2*2*5## during area reversal U5 must not cancel S5."""
    handler = _handler(hass, "F454")
    member = _build_timed_cover(
        hass, handler, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, handler, "5", [member], slat_tilt=True, slat_time=1.2)
    frames: list[str] = []

    async def transmit(message, **kwargs):
        frame = str(message)
        frames.append(frame)
        if frame == "*#2*54*10##":
            await scope.async_open_cover_tilt()
            if when == "before_commit":
                for entity in (scope, member):
                    _receive(entity, "*2*2*5##")
                assert scope._is_tilting and scope._stop_task is not None
                assert member._is_tilting and member._tilt_follows is scope
        elif frame == "*2*1*5##":
            if when == "after_commit":
                for entity in (scope, member):
                    _receive(entity, "*2*2*5##")
                assert scope._is_tilting and scope._stop_task is not None
                assert member._is_tilting and member._tilt_follows is scope
            for entity in (scope, member):
                _receive(entity, "*2*1*5##")
            pulse_clock.now += scope._tilt_duration
        elif frame == "*2*0*5##":
            handler.send_buffer.put_nowait(None)
        return []

    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            await scope.async_close_cover_tilt()
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(handler.sending_loop(0), 2)
            await asyncio.sleep(0)
        assert frames == ["*2*2*5##", "*#2*54*10##", "*2*1*5##", "*2*0*5##"]
        assert not scope._is_tilting and not member._is_tilting
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("external_frame", ["*2*2*5##", "*2*2*0##"])
async def test_scope_reversal_second_or_mismatched_scope_plain_is_takeover(
    hass, pulse_clock, external_frame
):
    """R3-6 control: A second *2*2*5## or mismatched scope *2*2*0## still triggers takeover."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await scope.async_close_cover_tilt()
        assert scope._tilt_pulse is not None and scope._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None
        if external_frame == "*2*2*5##":
            _receive(scope, "*2*2*5##")
            assert scope._is_tilting and scope._stop_task is timer
        _receive(scope, external_frame)
        assert not scope._is_tilting and scope._stop_task is None
        await asyncio.gather(timer, return_exceptions=True)
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


async def test_failed_scope_stop_ignores_stale_member_generation(hass, pulse_clock):
    """R3-3 guard: Late S5 failure must not queue fallback STOP if member moved on."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await member.async_close_cover_tilt()
        assert member._tilt_pulse is not None and member._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(member, DOWN)

        await scope.async_stop_cover()
        s5_future = gateway.deliveries[-1][1]
        # External keypad UP advances member to a newer generation before S5 resolves.
        _receive(member, UP)
        s5_future.set_exception(OSError("S5 failed late"))
        await asyncio.sleep(0)
        assert [frame for frame, _ in gateway.deliveries] == [
            "*2*2*52##",
            "*2*0*5##",
        ]
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


async def test_two_step_180_memberless_scope_followup_uses_own_state(hass, pulse_clock):
    """R3-5 guard: Memberless 180° scope cover evaluates follow-up via its own state."""
    gateway = _FakeGateway("F454")
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    scope = _make_scope_cover(hass, gateway, "5", [], slat_tilt=True, slat_time=2.0)
    scope._tilt_geometry = geom
    scope._has_explicit_tilt_geometry = True
    scope._attr_current_cover_tilt_position = None
    try:
        await scope.async_open_cover_tilt()
        timer = scope._stop_task
        assert timer is not None and scope._tilt_pulse is not None and scope._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        pulse_clock.now += MOTOR_START_DELAY + 2.0
        await asyncio.wait_for(timer, 1)
        followup = scope._tilt_followup_task
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        if followup is not None:
            await asyncio.wait_for(asyncio.gather(followup, return_exceptions=True), 1)
        assert [frame for frame, _ in gateway.deliveries] == [
            "*2*2*5##",
            "*2*0*5##",
            "*2*1*5##",
        ]
    finally:
        _cleanup_cover(scope)


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
async def test_cancelled_scope_stop_during_blocked_put_arms_fallback_stop(
    hass, pulse_clock, advanced, cancel
):
    """H1: Cancelling S5 while blocked in FrameScheduler.put() must arm fallback STOP."""
    handler = _handler(hass, "F454")
    handler.send_buffer = FrameScheduler(maxsize=1)
    member = _build_timed_cover(
        hass, handler, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, handler, "5", [member], slat_tilt=True, slat_time=1.2)
    frames: list[str] = []
    q_entered = asyncio.Event()
    q_release = asyncio.Event()

    async def transmit(message, **kwargs):
        frame = str(message)
        frames.append(frame)
        if frame == DOWN:
            _receive(member, _dim("52", 50, 12), DOWN)
        elif frame == "*#2*54*10##":
            q_entered.set()
            await q_release.wait()
        elif frame in (STOP, "*2*0*5##"):
            handler.send_buffer.put_nowait(None)
        return []

    loop_task: asyncio.Task[None] | None = None
    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            loop_task = asyncio.create_task(handler.sending_loop(0))
            await member.async_close_cover_tilt()
            while DOWN not in frames:
                await asyncio.sleep(0)
            # Occupy the worker with Q and fill the 1-slot scheduler with another Q.
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(q_entered.wait(), 1)
            await handler.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            assert handler.send_buffer.full()

            s5_task = asyncio.create_task(scope.async_stop_cover())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not s5_task.done()
            if cancel:
                s5_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await s5_task
                q_release.set()
            else:
                q_release.set()
                await asyncio.wait_for(s5_task, 1)
            await asyncio.wait_for(loop_task, 2)
            await asyncio.sleep(0)
        if cancel:
            assert frames == [DOWN, "*#2*54*10##", "*#2*54*10##", STOP]
        else:
            assert frames == [DOWN, "*#2*54*10##", "*#2*54*10##", "*2*0*5##"]
        assert not member._is_tilting
    finally:
        q_release.set()
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("multi_member", [False, True])
@pytest.mark.parametrize(
    "failure_mode",
    ["enqueue_error", "enqueue_cancel", "future_failed", "future_cancelled", "succeeds"],
)
async def test_failed_scope_stop_superseding_uncommitted_scope_tilt_protects_members(
    hass, pulse_clock, advanced, multi_member, failure_mode
):
    """H2: Explicit S5 failing after uncommitted U5 must send fallback point STOP(s)."""
    gateway = _FakeGateway("F454")
    m52 = _build_timed_cover(
        hass, gateway, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    m52._attr_current_cover_tilt_position = 50
    members = [m52]
    if multi_member:
        m53 = _build_timed_cover(
            hass, gateway, where="53", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
        )
        m53._attr_current_cover_tilt_position = 50
        members.append(m53)
    scope = _make_scope_cover(hass, gateway, "5", members, slat_tilt=True, slat_time=1.2)
    real_send = gateway.send

    async def gated_send(command, **kwargs):
        if str(command) == "*2*0*5##":
            if failure_mode == "enqueue_error":
                raise HomeAssistantError("S5 enqueue failed")
            if failure_mode == "enqueue_cancel":
                raise asyncio.CancelledError
        return await real_send(command, **kwargs)

    gateway.send = gated_send  # type: ignore[method-assign]
    try:
        for member in members:
            await member.async_close_cover_tilt()
            assert member._tilt_pulse is not None and member._tilt_pulse()
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            _receive(member, f"*2*2*{member._full_where}##")

        # Queue uncommitted U5 on scope (superseding member pulses without committing).
        await scope.async_open_cover_tilt()
        u5_pulse = scope._tilt_pulse
        assert u5_pulse is not None and not u5_pulse.is_committed

        if failure_mode == "enqueue_error":
            with pytest.raises(HomeAssistantError):
                await scope.async_stop_cover()
        elif failure_mode == "enqueue_cancel":
            with pytest.raises(asyncio.CancelledError):
                await scope.async_stop_cover()
        else:
            await scope.async_stop_cover()
            assert not u5_pulse()  # U5 guard revoked cleanly
            s5_fut = gateway.deliveries[-1][1]
            if failure_mode == "future_failed":
                s5_fut.set_exception(OSError("S5 failed"))
            elif failure_mode == "future_cancelled":
                s5_fut.cancel()
            else:
                s5_fut.set_result(pulse_clock.now)

        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sent_frames = [frame for frame, _ in gateway.deliveries]
        if failure_mode == "succeeds":
            assert "*2*0*52##" not in sent_frames
            assert "*2*0*53##" not in sent_frames
        else:
            assert "*2*0*52##" in sent_frames
            if multi_member:
                assert "*2*0*53##" in sent_frames
        for member in members:
            assert not member._is_tilting
    finally:
        for member in members:
            _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("scope_mode", ["point", "scope"])
@pytest.mark.parametrize("early_level", [49, 30])
async def test_two_step_180_early_dim10_and_auth_refusal_blocks_standby_followup(
    hass, pulse_clock, monkeypatch, scope_mode, early_level
):
    """H3 (1): Early DIM 10 + auth refusal of STOP must NOT fire Step 2 on standby F461."""
    primary = _handler(hass, "F454")
    standby = _FakeGateway("F461")
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    m52 = _build_timed_cover(
        hass, primary, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    m52._tilt_geometry = geom
    m52._attr_current_cover_tilt_position = None
    target = (
        _make_scope_cover(hass, primary, "5", [m52], slat_tilt=True, slat_time=1.2)
        if scope_mode == "scope"
        else m52
    )
    if scope_mode == "scope":
        target._tilt_geometry = geom
    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0.0)
    d_sent = asyncio.Event()
    q_entered = asyncio.Event()
    q_release = asyncio.Event()
    primary_frames: list[str] = []
    real_sleep = asyncio.sleep

    async def cover_sleep(delay, *args, **kwargs):
        if delay >= 1.0:
            await q_entered.wait()
            pulse_clock.now += delay
            return None
        return await real_sleep(0 if delay <= 0 else min(delay, 0.01))

    monkeypatch.setattr("custom_components.myhome.cover.asyncio.sleep", cover_sleep)

    async def transmit(message, **kwargs):
        frame = str(message)
        primary_frames.append(frame)
        if frame in (DOWN, "*2*2*5##"):
            _receive(m52, _dim("52", 50), DOWN)
            if scope_mode == "scope":
                _receive(target, "*2*2*5##")
            d_sent.set()
        elif frame == "*#2*54*10##":
            q_entered.set()
            await q_release.wait()
        return []

    loop_task: asyncio.Task[None] | None = None
    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            loop_task = asyncio.create_task(primary.sending_loop(0))
            await target.async_open_cover_tilt()
            timer = target._stop_task
            assert timer is not None
            await asyncio.wait_for(d_sent.wait(), 1)
            # Occupy the worker with Q so auto-STOP queues behind Q.
            await primary.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(q_entered.wait(), 1)

            await asyncio.wait_for(timer, 1)
            followup = target._tilt_followup_task
            assert followup is not None

            # Early stationary DIM 10 settles tilt BEFORE STOP is refused.
            _receive(m52, _dim("52", early_level))
            primary._command_pool.stop_after_auth_refusal()
            q_release.set()
            # Route fails over to standby F461 during settle.
            target._gateway_handler = standby
            m52._gateway_handler = standby
            await asyncio.wait_for(asyncio.gather(followup, return_exceptions=True), 1)
            await asyncio.wait_for(loop_task, 2)
        assert standby.deliveries == []
        assert UP not in primary_frames and "*2*1*5##" not in primary_frames
    finally:
        q_release.set()
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
        _cleanup_cover(m52)
        if scope_mode == "scope":
            _cleanup_cover(target)


@pytest.mark.parametrize("scope_mode", ["point", "scope"])
@pytest.mark.parametrize("stop_outcome", ["pending", "cancelled", "refused", "delivered"])
async def test_two_step_180_early_plain_stop_still_gates_followup_on_stop_delivery(
    hass, pulse_clock, monkeypatch, scope_mode, stop_outcome
):
    """H3 (2): Early plain S/S5 advancing _run_generation must still gate Step 2 on STOP delivery."""
    gateway = _FakeGateway("F454")
    geom = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
    m52 = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    m52._tilt_geometry = geom
    m52._attr_current_cover_tilt_position = None
    target = (
        _make_scope_cover(hass, gateway, "5", [m52], slat_tilt=True, slat_time=1.2)
        if scope_mode == "scope"
        else m52
    )
    if scope_mode == "scope":
        target._tilt_geometry = geom
    monkeypatch.setattr("custom_components.myhome.cover.PRE_MOVE_STOP_SETTLE_DELAY", 0.0)
    monkeypatch.setattr("custom_components.myhome.cover.WRITE_TIMEOUT", 0.05)

    real_send = gateway.send
    plain_stop = "*2*0*5##" if scope_mode == "scope" else STOP

    async def send_with_early_plain(command, **kwargs):
        fut = await real_send(command, **kwargs)
        if str(command) == plain_stop:
            # Early plain STOP arrives on the bus BEFORE send() returns (bumping _run_generation).
            _receive(target, plain_stop)
            if scope_mode == "scope":
                _receive(m52, plain_stop)
        return fut

    gateway.send = send_with_early_plain  # type: ignore[method-assign]
    try:
        await target.async_open_cover_tilt()
        timer = target._stop_task
        assert timer is not None and target._tilt_pulse is not None and target._tilt_pulse()
        gateway.deliveries[0][1].set_result(pulse_clock.now)
        _receive(m52, _dim("52", 50), DOWN)
        if scope_mode == "scope":
            _receive(target, "*2*2*5##")

        pulse_clock.now += MOTOR_START_DELAY + 1.2
        await asyncio.wait_for(timer, 1)
        followup = target._tilt_followup_task
        stop_fut = gateway.deliveries[-1][1]
        if stop_outcome == "cancelled":
            stop_fut.cancel()
        elif stop_outcome == "refused":
            stop_fut.set_exception(OSError("auth refused"))
        elif stop_outcome == "delivered":
            stop_fut.set_result(pulse_clock.now)
        if followup is not None:
            await asyncio.wait_for(asyncio.gather(followup, return_exceptions=True), 1)

        sent = [frame for frame, _ in gateway.deliveries]
        expected_step2 = "*2*1*5##" if scope_mode == "scope" else UP
        if stop_outcome == "delivered":
            assert expected_step2 in sent
        else:
            assert expected_step2 not in sent
    finally:
        _cleanup_cover(m52)
        if scope_mode == "scope":
            _cleanup_cover(target)


def test_pulse_clock_aligns_cover_scope_and_gateway_sessions(pulse_clock):
    """T1: pulse_clock must keep cover, cover_scope, and gateway_sessions on one clock."""
    import custom_components.myhome.cover as cover_mod
    import custom_components.myhome.cover_scope as scope_mod
    import custom_components.myhome.gateway_sessions as sessions_mod

    assert cover_mod.time is pulse_clock
    assert scope_mod.time is pulse_clock
    assert sessions_mod.time is pulse_clock
    assert pulse_clock.monotonic() == 1000.0
    assert pulse_clock.monotonic_ns() == 1_000_000_000_000
    assert pulse_clock.time() == 1000.0


@pytest.mark.parametrize(("advanced", "with_dim10"), [(True, False), (True, True), (False, False)])
@pytest.mark.parametrize("multi_member", [False, True])
@pytest.mark.parametrize("mirror", [False, True])
async def test_revoked_scope_reversal_external_keypad_cancels_fallback_stop(
    hass, pulse_clock, advanced, multi_member, mirror, with_dim10
):
    """H2-ext (1): Revoked unsent U5/D5 must not confirm external keypad on 52."""
    primary = _handler(hass, "F454")
    standby = _FakeGateway("F461")
    m52 = _build_timed_cover(
        hass, primary, where="52", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
    )
    m52._attr_current_cover_tilt_position = 50
    members = [m52]
    if multi_member:
        m53 = _build_timed_cover(
            hass, primary, where="53", advanced=advanced, position=50, slat_tilt=True, slat_time=1.2
        )
        m53._attr_current_cover_tilt_position = 50
        members.append(m53)
    scope = _make_scope_cover(hass, primary, "5", members, slat_tilt=True, slat_time=1.2)
    initial_what = 1 if mirror else 2
    ext_what = 2 if mirror else 1
    q_entered = asyncio.Event()
    q_release = asyncio.Event()
    sent_points: set[str] = set()
    all_points_sent = asyncio.Event()

    async def transmit(message, **kwargs):
        frame = str(message)
        if frame.startswith(f"*2*{initial_what}*5"):
            where = frame.split("*")[3].rstrip("#")
            sent_points.add(where)
            for m in members:
                if m._full_where == where:
                    _receive(m, frame)
            if len(sent_points) == len(members):
                all_points_sent.set()
        elif frame == "*#2*54*10##":
            q_entered.set()
            await q_release.wait()
        return []

    loop_task: asyncio.Task[None] | None = None
    try:
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            session = factory.return_value
            session.connect = AsyncMock(return_value={"Success": True})
            session.close = AsyncMock()
            session.send = AsyncMock(side_effect=transmit)
            loop_task = asyncio.create_task(primary.sending_loop(0))
            for member in members:
                if mirror:
                    await member.async_open_cover_tilt()
                else:
                    await member.async_close_cover_tilt()
            await asyncio.wait_for(all_points_sent.wait(), 1)
            await primary.send_status_request(OWNAutomationCommand.get_shutter_status("54"))
            await asyncio.wait_for(q_entered.wait(), 1)

            # Queue uncommitted area reversal, then explicitly stop area 5 before it commits.
            if mirror:
                await scope.async_close_cover_tilt()
            else:
                await scope.async_open_cover_tilt()
            rev_pulse = scope._tilt_pulse
            assert rev_pulse is not None and not rev_pulse.is_sent
            await scope.async_stop_cover()
            assert not rev_pulse() and not rev_pulse.is_sent

            # External keypad in the revoked reversal direction arrives on 52 at +0.24 s.
            pulse_clock.now += 0.24
            if with_dim10:
                _receive(m52, _dim("52", 50, 10 + ext_what))
            _receive(m52, f"*2*{ext_what}*52##")
            assert not m52._is_tilting
            assert (m52.is_closing if mirror else m52.is_opening) is True

            # Fail over to standby F461 and refuse pending S5 on primary F454.
            scope._gateway_handler = standby
            for member in members:
                member._gateway_handler = standby
            primary._command_pool.stop_after_auth_refusal()
            q_release.set()
            await asyncio.wait_for(loop_task, 2)
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        standby_frames = [frame for frame, _ in standby.deliveries]
        if multi_member:
            assert standby_frames == ["*2*0*53##"]
        else:
            assert standby_frames == []
    finally:
        q_release.set()
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
        for member in members:
            _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize(
    "failure_mode",
    ["enqueue_error", "already_cancelled", "after_failure_before_tx", "after_armed_before_tx"],
)
@pytest.mark.parametrize("multi_member", [False, True])
async def test_revoked_scope_reversal_external_keypad_without_failover(
    hass, pulse_clock, failure_mode, multi_member
):
    """H2-ext (2): Without failover, external keypad on 52 cancels 52 fallback STOP only."""
    gateway = _FakeGateway("F454")
    m52 = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    m52._attr_current_cover_tilt_position = 50
    members = [m52]
    if multi_member:
        m53 = _build_timed_cover(
            hass, gateway, where="53", advanced=True, position=50, slat_tilt=True, slat_time=1.2
        )
        m53._attr_current_cover_tilt_position = 50
        members.append(m53)
    scope = _make_scope_cover(hass, gateway, "5", members, slat_tilt=True, slat_time=1.2)
    real_send = gateway.send

    guards = {}

    async def scripted_send(command, *, guard=None, **kwargs):
        frame = str(command)
        guards.setdefault(frame, []).append(guard)
        if frame == "*2*0*5##":
            if failure_mode == "enqueue_error":
                _receive(m52, UP)
                raise HomeAssistantError("S5 enqueue failed")
            if failure_mode == "already_cancelled":
                _receive(m52, UP)
                fut = asyncio.get_running_loop().create_future()
                fut.cancel()
                gateway.deliveries.append((frame, fut))
                return fut
        return await real_send(command, **kwargs)

    gateway.send = scripted_send  # type: ignore[method-assign]
    try:
        for member in members:
            await member.async_close_cover_tilt()
            assert member._tilt_pulse is not None and member._tilt_pulse()
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            _receive(member, f"*2*2*{member._full_where}##")

        await scope.async_open_cover_tilt()
        assert scope._tilt_pulse is not None and not scope._tilt_pulse.is_sent
        if failure_mode == "enqueue_error":
            with pytest.raises(HomeAssistantError):
                await scope.async_stop_cover()
        elif failure_mode == "already_cancelled":
            await scope.async_stop_cover()
        elif failure_mode == "after_armed_before_tx":
            await scope.async_stop_cover()
            gateway.deliveries[-1][1].cancel()
            # Let S5's done callback arm _protective_tilt and queue guarded protective STOP.
            await asyncio.sleep(0)
            _receive(m52, UP)
        else:
            await scope.async_stop_cover()
            gateway.deliveries[-1][1].cancel()
            # External UP arrives right after S5 cancellation, before callbacks run.
            _receive(m52, UP)

        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sent_frames = [frame for frame, _ in gateway.deliveries]
        if failure_mode == "after_armed_before_tx":
            # Guarded fallback STOP for 52 must be revoked by its guard before TX.
            assert guards.get("*2*0*52##")
            assert guards["*2*0*52##"][-1] is not None
            assert guards["*2*0*52##"][-1]() is False
        else:
            assert "*2*0*52##" not in sent_frames
        if multi_member:
            assert "*2*0*53##" in sent_frames
            assert guards["*2*0*53##"][-1] is not None
            assert guards["*2*0*53##"][-1]() is True
        assert m52.is_opening is True
    finally:
        for member in members:
            _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("scenario", ["no_takeover", "dim11_takeover", "prior_echo"])
async def test_revoked_scope_reversal_controls_keep_protection_and_handover(
    hass, pulse_clock, scenario
):
    """H2-ext (3): Controls for no takeover, DIM 11 takeover, and predecessor echo handover."""
    gateway = _FakeGateway("F454")
    m52 = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    m53 = _build_timed_cover(
        hass, gateway, where="53", advanced=True, position=50, slat_tilt=True, slat_time=1.2
    )
    m52._attr_current_cover_tilt_position = m53._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [m52, m53], slat_tilt=True, slat_time=1.2)
    try:
        for member in (m52, m53):
            await member.async_close_cover_tilt()
            assert member._tilt_pulse is not None and member._tilt_pulse()
            gateway.deliveries[-1][1].set_result(pulse_clock.now)
            _receive(member, f"*2*2*{member._full_where}##")

        await scope.async_open_cover_tilt()
        await scope.async_stop_cover()
        s5_fut = gateway.deliveries[-1][1]
        if scenario == "dim11_takeover":
            _receive(m52, "*#2*52*11*40*001##")
        elif scenario == "prior_echo":
            # Single delayed moving DIM 10 + plain from committed prior DOWN is absorbed.
            _receive(m52, _dim("52", 50, 12), DOWN)
        s5_fut.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sent_frames = [frame for frame, _ in gateway.deliveries]
        if scenario == "dim11_takeover":
            assert "*2*0*52##" not in sent_frames
            assert "*2*0*53##" in sent_frames
        else:
            assert "*2*0*52##" in sent_frames
            assert "*2*0*53##" in sent_frames
    finally:
        _cleanup_cover(m52)
        _cleanup_cover(m53)
        _cleanup_cover(scope)


Q54, Q55 = "*#2*54*10##", "*#2*55*10##"


class _RevokedReversal:
    """Point pulses in area 5, a blocked Q, and an area reversal revoked by an explicit S5.

    ``tx`` is what reaches either gateway's wire. Frames come in through a FrameRouter with the
    production subscription order: the area cover first, then its members.
    """

    def __init__(
        self, hass, clock, *, advanced=(True, True), mirror=False, echo=True, models=("F454", "F461"), offline=False
    ) -> None:
        self.clock, self.echo, self.offline = clock, echo, offline
        self.prior, self.reverse = (1, 2) if mirror else (2, 1)
        self.primary, self.standby = _handler(hass, models[0]), _handler(hass, models[1], 2)
        self.members = [
            _build_timed_cover(
                hass, self.primary, where=where, advanced=native, position=50, slat_tilt=True, slat_time=1.2
            )
            for where, native in zip(("52", "53"), advanced, strict=False)
        ]
        for member in self.members:
            member._attr_current_cover_tilt_position = 50
        self.scope = _make_scope_cover(hass, self.primary, "5", self.members, slat_tilt=True, slat_time=1.2)
        self.router = FrameRouter()
        for cover in (self.scope, *self.members):
            self.router.subscribe("2", [cover._full_where], cover.handle_event)
        self.tx: list[str] = []
        self.q_release = asyncio.Event()

    @staticmethod
    def frame(what: int, where: str) -> str:
        return f"*2*{what}*{where}##"

    def receive(self, *frames: str, step: float = 0.02) -> None:
        """Publish bus frames ``step`` seconds apart; an area frame reaches its members too."""
        for raw in frames:
            self.clock.now += step
            message = _parse_event(raw)
            keys = [str(message.where)]
            if keys == ["5"]:
                keys += [member._full_where for member in self.members]
            self.router.publish("2", keys, message)

    async def _transmit(self, message, **_kwargs):
        frame = str(message)
        self.tx.append(frame)
        if frame in (Q54, Q55):
            await self.q_release.wait()
        elif self.echo and frame in [self.frame(self.prior, m._full_where) for m in self.members]:
            self.receive(frame, step=0.0)
        return []

    @staticmethod
    async def tilt(cover, what: int) -> None:
        await (cover.async_open_cover_tilt() if what == 1 else cover.async_close_cover_tilt())

    async def _hold(self, gateway, point: str) -> None:
        """Keep one worker busy with a status read of another point."""
        await gateway.send_status_request(OWNAutomationCommand.get_shutter_status(point))
        async with asyncio.timeout(1):
            while f"*#2*{point}*10##" not in self.tx[self.sent_before :]:
                await asyncio.sleep(0)

    async def block(self) -> None:
        """Hold both workers on a status read of another point."""
        self.q_release.clear()
        self.sent_before = len(self.tx)
        await self._hold(self.primary, "54")
        await self._hold(self.standby, "55")
        self.tx = [frame for frame in self.tx if frame not in (Q54, Q55)]
        self.sent_before = len(self.tx)

    async def __aenter__(self):
        self._patch = patch("custom_components.myhome.gateway.OWNCommandSession")
        session = self._patch.start().return_value
        session.connect = AsyncMock(return_value={"Success": True})
        session.close = AsyncMock()
        session.send = AsyncMock(side_effect=self._transmit)
        self.loops = [asyncio.create_task(gw.sending_loop(0)) for gw in (self.primary, self.standby)]
        self.sent_before = 0
        if self.offline:  # the standby writes the first directions; the primary is busy once it is back
            await self._hold(self.primary, "54")
            self.expose_standby()
        for member in self.members:
            await self.tilt(member, self.prior)
        if self.offline:
            await self._hold(self.standby, "55")
            self.tx = [frame for frame in self.tx if frame not in (Q54, Q55)]
            self.sent_before = len(self.tx)
        else:
            await self.block()
        assert self.tx == [self.frame(self.prior, m._full_where) for m in self.members]
        return self

    async def revoke(self) -> None:
        """Queue the area reversal behind Q, then stop the area before it is written."""
        await self.tilt(self.scope, self.reverse)
        pulse = self.scope._tilt_pulse
        await self.scope.async_stop_cover()
        assert not pulse() and not pulse.is_sent

    def expose_standby(self) -> None:
        self.primary._get_standby_gateway = lambda: self.standby
        self.primary._evaluate_failover = MagicMock()
        self.primary.is_connected = False

    async def settle(self) -> None:
        for _ in range(5):
            await asyncio.sleep(0)

    async def fail(self, mode: str) -> None:
        """End the queued S5 without delivery; the callbacks run before returning."""
        if mode == "standby":
            self.expose_standby()
            self.primary._command_pool.stop_after_auth_refusal()
        else:
            self.scope._last_stop_written.cancel()
        await self.settle()

    async def drain(self) -> list[str]:
        """Release both workers; return what they wrote after the blocking reads."""
        self.q_release.set()
        await self.settle()
        for gateway in (self.primary, self.standby):
            if not gateway._command_pool._auth_refused:
                gateway.send_buffer.put_nowait(None)
        await asyncio.wait_for(asyncio.gather(*self.loops), 2)
        return self.tx[self.sent_before :]

    async def __aexit__(self, *_exc) -> None:
        self.q_release.set()
        for task in self.loops:
            task.cancel()
        await asyncio.gather(*self.loops, return_exceptions=True)
        self._patch.stop()
        for cover in (*self.members, self.scope):
            _cleanup_cover(cover)


def _pre_move(prior: int, raw: int | None, where: str = "52") -> list[str]:
    """F454's sequence for a written direction; timed blinds relay no Dimension 10."""
    return [
        f"*2*1000#0*{where}##",
        *([_dim(where, raw)] if raw is not None else []),
        f"*2*1000#{prior}*{where}##",
        f"*2*0*{where}##",
        *([_dim(where, raw, 10 + prior)] if raw is not None else []),
        f"*2*{prior}*{where}##",
    ]


@pytest.mark.parametrize("advanced", [(True, True), (False, False), (True, False), (False, True)])
@pytest.mark.parametrize(("mirror", "failure"), [(False, "standby"), (True, "cancel")])
@pytest.mark.parametrize("order", ["takeover_first", "failure_first"])
@pytest.mark.parametrize("burst", ["plain", "f454", "stop_then_move"])
async def test_external_area_movement_revokes_every_member_fallback(
    hass, pulse_clock, advanced, mirror, failure, order, burst
):
    """R5-1: The area cover sees *2*1*5## first; no member may STOP the external run afterwards."""
    async with _RevokedReversal(hass, pulse_clock, advanced=advanced, mirror=mirror) as rig:
        await rig.revoke()
        pulse_clock.now += 0.24
        if order == "failure_first":
            await rig.fail(failure)
        move = rig.frame(rig.reverse, "5")
        rig.receive(*{
            "plain": [move],
            "f454": ["*2*1000#0*5##", f"*2*1000#{rig.reverse}*5##", "*2*0*5##", move],
            "stop_then_move": ["*2*0*5##", move],
        }[burst])
        if order == "takeover_first":
            await rig.fail(failure)
        assert await rig.drain() == []


@pytest.mark.parametrize("failure", ["raises", "already_cancelled"])
@pytest.mark.parametrize("advanced", [(True, True), (True, False), (False, True)])
async def test_external_area_movement_during_failed_area_stop_enqueue(hass, pulse_clock, failure, advanced):
    """R5-1: The takeover lands inside S5's send(), which then raises or returns a cancelled Future."""
    async with _RevokedReversal(hass, pulse_clock, advanced=advanced) as rig:
        await rig.tilt(rig.scope, rig.reverse)
        real_send = rig.primary.send

        async def send(command, **kwargs):
            if str(command) != "*2*0*5##":
                return await real_send(command, **kwargs)
            rig.receive("*2*1*5##")
            if failure == "raises":
                raise HomeAssistantError("S5 enqueue failed")
            written = asyncio.get_running_loop().create_future()
            written.cancel()
            return written

        rig.primary.send = send
        if failure == "raises":
            with pytest.raises(HomeAssistantError):
                await rig.scope.async_stop_cover()
        else:
            await rig.scope.async_stop_cover()
        assert await rig.drain() == []


@pytest.mark.parametrize("advanced", [(True, True), (True, False)])
async def test_own_area_run_revokes_every_member_fallback(hass, pulse_clock, advanced):
    """R5-1: Our own area run queued behind the failed S5 must not be stopped member by member."""
    async with _RevokedReversal(hass, pulse_clock, advanced=advanced) as rig:
        await rig.revoke()
        area_stop = rig.scope._last_stop_written
        run = asyncio.create_task(rig.scope.async_open_cover())
        await rig.settle()
        area_stop.cancel()
        await rig.settle()
        assert await rig.drain() == ["*2*1*5##"]
        await asyncio.wait_for(run, 1)


async def test_external_point_movement_keeps_sibling_fallback(hass, pulse_clock):
    """R5-1 control: a keypad on 52 alone leaves 53's obligation to stop."""
    async with _RevokedReversal(hass, pulse_clock) as rig:
        await rig.revoke()
        rig.receive(UP)
        await rig.fail("standby")
        assert await rig.drain() == ["*2*0*53##"]


@pytest.mark.parametrize(
    ("advanced", "raw", "queued", "split"),
    [
        (advanced, raw, queued, split)
        for advanced, raw in ((True, 50), (True, 102), (True, 252), (False, None))
        for queued in range(len(_pre_move(2, raw)) + 1)
        for split in range(queued, len(_pre_move(2, raw)) + 1)
    ],
)
@pytest.mark.parametrize(("mirror", "failure"), [(False, "standby"), (True, "cancel")])
async def test_delayed_predecessor_pre_move_sequence_keeps_fallback(
    hass, pulse_clock, advanced, raw, queued, split, mirror, failure
):
    """R5-2 / R5-3 / R6-1: S5 fails after ``split`` frames of the written pulse's own F454 sequence.

    The first ``queued`` of them arrive before the area reversal is even requested.
    """
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), mirror=mirror, echo=False) as rig:
        (member,) = rig.members
        frames = _pre_move(rig.prior, raw)
        rig.receive(*frames[:queued])
        await rig.revoke()
        rig.receive(*frames[queued:split])
        assert member._is_tilting
        await rig.fail(failure)
        rig.receive(*frames[split:])
        assert not member._is_tilting
        assert await rig.drain() == [STOP]
        if raw is not None:
            assert member.current_cover_position == {50: 50, 102: 100, 252: 0}[raw]


@pytest.mark.parametrize(
    "retaps", [[], [("52", 1)], [("5", 1), ("52", 1)], [("5", 1), ("5", 2)], [("5", 2)]],
    ids=["none", "U", "U5-U", "U5-D5", "D5"],
)
@pytest.mark.parametrize(
    ("advanced", "raw", "split"),
    [(advanced, raw, split) for advanced, raw in ((True, 102), (True, 252), (False, None))
     for split in range(len(_pre_move(2, raw)) + 1)],
)
async def test_replacement_chain_keeps_the_written_predecessor_stop(hass, pulse_clock, retaps, advanced, raw, split):
    """R5-2 / R5-3: DOWN is written; whatever was queued behind it, a failed S5 leaves 52 a STOP."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), echo=False) as rig:
        for where, what in retaps:
            await rig.tilt(rig.scope if where == "5" else rig.members[0], what)
        await rig.scope.async_stop_cover()
        frames = _pre_move(rig.prior, raw)
        rig.receive(*frames[:split])
        await rig.fail("cancel")
        rig.receive(*frames[split:])
        assert await rig.drain() == [STOP]


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("split", range(5))
async def test_area_command_written_under_a_point_retap_is_the_predecessor(hass, pulse_clock, advanced, split):
    """R5-2 / R5-3: D written, U5 queued, D queued; U5 is written, so its sequence is the late one."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,)) as rig:
        await rig.tilt(rig.scope, rig.reverse)
        area = rig.scope._tilt_pulse
        await rig.tilt(rig.members[0], rig.prior)
        assert area()  # the worker's last check before it writes U5
        await rig.scope.async_stop_cover()
        frames = _pre_move(rig.reverse, None, "5")
        rig.receive(*frames[:split])
        await rig.fail("cancel")
        rig.receive(*frames[split:])
        assert await rig.drain() == [STOP]


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize(("mirror", "failure"), [(False, "standby"), (True, "cancel")])
@pytest.mark.parametrize("when", ["revoked", "protected"])
@pytest.mark.parametrize(
    "external",
    ["lone_stop", "reverse_translation", "reverse_burst", "area_burst", "second_stop", "expired", "confirmed"],
)
async def test_external_frames_are_not_predecessor_pre_move(
    hass, pulse_clock, advanced, mirror, failure, when, external
):
    """R5-2 / R5-3 control: anything but the predecessor's one paired STOP is a keypad."""
    confirmed = external == "confirmed"
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), mirror=mirror, echo=confirmed) as rig:
        await rig.revoke()
        if when == "protected":
            await rig.fail(failure)
        if external == "expired":
            pulse_clock.now += rig.members[0]._echo_window
        reverse = f"*2*1000#{rig.reverse}*52##"
        rig.receive(*{
            "lone_stop": [STOP],
            "reverse_translation": [PREAMBLE, reverse],
            "reverse_burst": [PREAMBLE, reverse, STOP, rig.frame(rig.reverse, "52")],
            "area_burst": ["*2*1000#0*5##", "*2*0*5##", rig.frame(rig.reverse, "5")],
            "second_stop": [PREAMBLE, STOP, STOP],
            "expired": [PREAMBLE, STOP],
            "confirmed": [PREAMBLE, STOP],
        }[external])
        if when == "revoked":
            await rig.fail(failure)
        assert await rig.drain() == []


@pytest.mark.parametrize("failure", ["standby", "cancel"])
@pytest.mark.parametrize("unclaimed", ["lone_level", "second_level", "poll"])
async def test_other_stopped_levels_still_stop_the_predecessor_once(hass, pulse_clock, failure, unclaimed):
    """R5-2 control: a poll, a lone level or a second one is no pre-move STOP; 52 is stopped once."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(True,), echo=False) as rig:
        (member,) = rig.members
        await rig.revoke()
        rig.receive(*{"lone_level": [], "second_level": [PREAMBLE, _dim("52", 102)], "poll": [PREAMBLE]}[unclaimed])
        assert member._is_tilting
        if unclaimed == "poll":
            await rig.fail(failure)
        level = _parse_event(_dim("52", 70))
        level._from_status_request = unclaimed == "poll"
        member.handle_event(level)
        assert member.current_cover_position == 70
        if unclaimed != "poll":
            await rig.fail(failure)
        assert await rig.drain() == [STOP]


async def test_area_takeover_leaves_a_members_own_pulse_running(hass, pulse_clock):
    """R5-1 control: the area cover gives way, but a member no longer following it keeps its STOP."""
    gateway = _FakeGateway("F454")
    member = _build_timed_cover(hass, gateway, where="52", advanced=True, position=50, slat_tilt=True, slat_time=1.2)
    member._attr_current_cover_tilt_position = 50
    scope = _make_scope_cover(hass, gateway, "5", [member], slat_tilt=True, slat_time=1.2)
    try:
        await scope.async_open_cover_tilt()
        await member.async_close_cover_tilt()
        assert scope._is_tilting and member._tilt_follows is None and member._tilt_pulse()
        gateway.deliveries[-1][1].set_result(pulse_clock.now)
        _receive(member, DOWN)
        timer, generation = member._stop_task, member._run_generation
        _receive(scope, "*2*2*5##")
        assert not scope._is_tilting
        assert member._is_tilting and member._run_generation == generation
        pulse_clock.now += member._tilt_duration
        await asyncio.wait_for(timer, 1)
        assert gateway.deliveries[-1][0] == STOP
    finally:
        _cleanup_cover(member)
        _cleanup_cover(scope)


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("failure", ["standby", "cancel"])
@pytest.mark.parametrize("split", range(5))
async def test_delayed_area_predecessor_pre_move_keeps_fallback(hass, pulse_clock, advanced, failure, split):
    """R5-2 / R5-3: The written predecessor can be the area's own pulse, relayed on WHERE 5."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), echo=False) as rig:
        # Replace the point pulse with a written area pulse in the same direction.
        rig.q_release.set()
        await rig.members[0].async_stop_cover()
        await rig.tilt(rig.scope, rig.prior)
        await rig.block()
        assert rig.tx[-1] == "*2*2*5##"
        await rig.revoke()
        frames = _pre_move(rig.prior, None, "5")
        rig.receive(*frames[:split])
        await rig.fail(failure)
        rig.receive(*frames[split:])
        assert await rig.drain() == [STOP]


@pytest.mark.parametrize("raw", [102, 252])
@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("route", ["failover", "swapped"])
async def test_queued_point_and_area_stops_move_to_the_standby(hass, pulse_clock, raw, mirror, route):
    """R5-4 (1): The primary refuses [S52, S5]; the standby still stops 52, once."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(True,), mirror=mirror, echo=False) as rig:
        (member,) = rig.members
        await rig.tilt(rig.scope, rig.reverse)
        rig.receive(PREAMBLE, _dim("52", raw))
        await rig.settle()
        # A level against the written direction withdraws the queued reversal and arms S52 at once;
        # one along it is that pulse's own, and S52 is owed only when S5 fails.
        assert (member._active_protection() is not None) is ((raw == 102) is not mirror)
        await rig.scope.async_stop_cover()
        if route == "swapped":
            rig.scope._gateway_handler = member._gateway_handler = rig.standby
            rig.primary._command_pool.stop_after_auth_refusal()
        else:
            await rig.fail("standby")
        assert await rig.drain() == [STOP]
        assert member._protective_tilt is None


async def _refuse_point_reversal(rig):
    """The running pulse is confirmed; INFO 14 withdraws its queued reversal and arms S52."""
    await rig.tilt(rig.members[0], rig.reverse)
    rig.receive(_dim("52", 50, info=14))
    await rig.settle()
    assert rig.members[0]._active_protection() is not None


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("area_stop", [True, False])
@pytest.mark.parametrize("takeover", [False, True])
async def test_protective_stop_is_requeued_on_the_standby(hass, pulse_clock, advanced, mirror, area_stop, takeover):
    """R5-4 (2): INFO 14 arms S52; the primary refuses it, alone or with S5 queued behind."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), mirror=mirror) as rig:
        await _refuse_point_reversal(rig)
        if area_stop:
            await rig.scope.async_stop_cover()
        rig.expose_standby()
        rig.primary._command_pool.stop_after_auth_refusal()
        if takeover:
            rig.receive(rig.frame(rig.reverse, "52"))
        assert await rig.drain() == ([] if takeover else [STOP])
        assert rig.members[0]._protective_tilt is None


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("event", ["none", "movement", "stop", "asked_later", "delivered", "raises"])
async def test_area_stop_failure_rearms_an_undelivered_protective_stop(hass, pulse_clock, advanced, event):
    """R5-4 (3): S52 died before any route was usable; S5 then fails with the standby up."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,)) as rig:
        (member,) = rig.members
        sent: dict[str, asyncio.Future[float]] = {}
        real_send = rig.primary.send

        async def hold(command, **_kwargs):
            sent[str(command)] = asyncio.get_running_loop().create_future()
            return sent[str(command)]

        rig.primary.send = hold
        await _refuse_point_reversal(rig)
        if event not in ("asked_later", "raises"):
            await rig.scope.async_stop_cover()
        if event == "delivered":
            sent[STOP].set_result(pulse_clock.now)
        else:
            sent[STOP].cancel()
        await rig.settle()
        assert member._protective_tilt is None
        if event == "movement":
            rig.receive(rig.frame(rig.reverse, "52"))
        elif event == "stop":
            rig.receive(STOP)
        elif event == "asked_later":
            await rig.scope.async_stop_cover()  # S5 is asked for only after S52 was lost
        rig.primary.send = real_send
        rig.expose_standby()
        if event == "raises":
            put = rig.standby.send_buffer.put
            rig.standby.send_buffer.put = AsyncMock(side_effect=[OSError("S5 enqueue failed"), DEFAULT], wraps=put)
            with pytest.raises(OSError, match="S5 enqueue failed"):
                await rig.scope.async_stop_cover()
        else:
            sent["*2*0*5##"].cancel()
        await rig.settle()
        assert await rig.drain() == ([STOP] if event in ("none", "asked_later", "raises") else [])


@pytest.mark.parametrize("end", ["fails_twice", "unload", "send_raises", "standby_refused"])
async def test_protective_stop_retries_only_once(hass, pulse_clock, end):
    """R5-4 (4): One retry on another healthy route; a second failure or an unload ends it."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(True,)) as rig:
        (member,) = rig.members
        attempts: list[tuple[str, asyncio.Future[float]]] = []

        async def send(command, **_kwargs):
            target = rig.primary._peek_failover_target(command) or rig.primary
            attempts.append((target.name, asyncio.get_running_loop().create_future()))
            if end == "send_raises" and target is rig.primary:
                rig.expose_standby()
                raise OSError("enqueue failed")
            return attempts[-1][1]

        await rig.tilt(member, rig.reverse)
        rig.primary.send = send
        rig.receive(_dim("52", 50, info=14))
        await rig.settle()
        if end != "send_raises":
            rig.expose_standby()
            member._unloading = end == "unload"
            rig.standby._command_pool._auth_refused = end == "standby_refused"
            attempts[0][1].cancel()
            await rig.settle()
        if end in ("unload", "standby_refused"):
            assert [name for name, _ in attempts] == ["F454 Gateway"]
        else:
            assert [name for name, _ in attempts] == ["F454 Gateway", "F461 Gateway"]
            assert member._active_protection() is not None
            rig.primary.is_connected = True  # the first route is back when the retry fails
            attempts[1][1].cancel()
            await rig.settle()
            assert len(attempts) == 2
        assert member._protective_tilt is None


@pytest.mark.parametrize(("advanced", "raw"), [(True, 50), (True, 102), (True, 252)])
@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("queued", [5, 6])
@pytest.mark.parametrize("extra", ["duplicate", "opposite"])
@pytest.mark.parametrize("order", ["before", "after"])
async def test_split_moving_pair_is_claimed_once(hass, pulse_clock, advanced, raw, mirror, queued, extra, order):
    """R6-1: The pair seen across the handover is the pulse's own once; a further frame is a keypad."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), mirror=mirror, echo=False) as rig:
        frames = _pre_move(rig.prior, raw)
        rig.receive(*frames[:queued])
        await rig.revoke()
        rig.receive(*frames[queued:])
        if order == "after":
            await rig.fail("standby")
        rig.receive(rig.frame(rig.prior if extra == "duplicate" else rig.reverse, "52"))
        if order == "before":
            await rig.fail("standby")
        assert await rig.drain() == []


@pytest.mark.parametrize(("raw", "mirror"), [(50, False), (102, False), (102, True), (252, True)])
@pytest.mark.parametrize("retaps", [["5"], ["52", "5"], ["5", "52"]], ids="-".join)
@pytest.mark.parametrize("same", [False, True])
@pytest.mark.parametrize(
    ("queued", "revoked", "duplicate"),
    [(0, 6, False), (1, 2, False), (4, 5, False), (5, 6, False), (5, 6, True)],
)
async def test_split_moving_pair_survives_queued_retaps(
    hass, pulse_clock, raw, mirror, retaps, same, queued, revoked, duplicate
):
    """R6-1: Frames relayed while a retap is only queued confirm the written pulse, never the retap."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(True,), mirror=mirror, echo=False) as rig:
        frames = _pre_move(rig.prior, raw)
        rig.receive(*frames[:queued])
        for where in retaps:
            cover = rig.scope if where == "5" else rig.members[0]
            await rig.tilt(cover, rig.prior if same and where == "5" else rig.reverse)
        rig.receive(*frames[queued:revoked])
        await rig.scope.async_stop_cover()
        rig.receive(*frames[revoked:])
        if duplicate:
            rig.receive(frames[-1])
        await rig.fail("cancel")
        assert await rig.drain() == ([] if duplicate else [STOP])


@pytest.mark.parametrize("advanced", [(True, True), (False, False), (True, False)])
@pytest.mark.parametrize(
    ("points", "queued"),
    [
        *(("none", queued) for queued in range(5)),
        *(("after", queued) for queued in (1, 2, 4, 5, 6)),
        *(("before", queued) for queued in (2, 3, 4, 5)),
        *(("only", queued) for queued in range(4)),
    ],
)
@pytest.mark.parametrize(("takeover", "mirror"), [("none", False), ("area", False), ("point", True)])
async def test_split_area_pulse_sequence_keeps_every_member_fallback(
    hass, pulse_clock, advanced, mirror, points, queued, takeover
):
    """R6-1 / R6-3: An area pulse is relayed on WHERE 5 and by each actuator, in any order and split."""
    async with _RevokedReversal(hass, pulse_clock, advanced=advanced, mirror=mirror, echo=False) as rig:
        await rig.tilt(rig.scope, rig.prior)
        rig.q_release.set()
        await rig.settle()
        await rig.block()
        assert rig.tx[-1] == rig.frame(rig.prior, "5")
        *area, area_plain = _pre_move(rig.prior, None, "5")
        members = [
            raw
            for where, native in zip(("52", "53"), advanced, strict=True)
            for raw in (*([_dim(where, 50, 10 + rig.prior)] if native else []), rig.frame(rig.prior, where))
        ]
        frames = {
            "none": [*area, area_plain],
            "after": [*area, area_plain, *members],
            "before": [*area, *members, area_plain],
            "only": members,
        }[points]
        rig.receive(*frames[:queued])
        await rig.revoke()
        rig.receive(*frames[queued : queued + 1])
        await rig.fail("cancel")
        rig.receive(*frames[queued + 1 :])
        if takeover != "none":
            rig.receive(f"*2*1000#{rig.reverse}*{'5' if takeover == 'area' else '52'}##")
        assert await rig.drain() == {"none": [STOP, "*2*0*53##"], "area": [], "point": ["*2*0*53##"]}[takeover]


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("failure", ["standby", "cancel"])
async def test_external_area_run_is_not_the_echo_of_a_point_pulse(hass, pulse_clock, advanced, failure):
    """R6-1: 52's own command relays no area status, so an area run in its direction is a keypad's."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), echo=False) as rig:
        await rig.revoke()
        rig.receive(rig.frame(rig.prior, "5"))
        await rig.fail(failure)
        assert await rig.drain() == []


@pytest.mark.parametrize("primary", ["MH201", "MH202", "F454", "F461"])
@pytest.mark.parametrize(("advanced", "raw"), [(True, 50), (True, None), (False, None)])
@pytest.mark.parametrize(("mirror", "failure"), [(False, "cancel"), (True, "refused")])
@pytest.mark.parametrize("queued", [0, 1, 3, 5])
async def test_predecessor_pre_move_follows_the_gateway_that_wrote_it(
    hass, pulse_clock, primary, advanced, raw, mirror, failure, queued
):
    """R6-2: F454 (standby) wrote D52; the primary is back, whatever its model, before S52 is armed."""
    async with _RevokedReversal(
        hass, pulse_clock, advanced=(advanced,), mirror=mirror, echo=False, models=(primary, "F454"), offline=True
    ) as rig:
        (member,) = rig.members
        frames = _pre_move(rig.prior, raw)
        rig.receive(*frames[:queued])
        await rig.revoke()
        rig.primary.is_connected = True
        if failure == "cancel":
            await rig.fail("cancel")
        else:
            rig.standby._command_pool.stop_after_auth_refusal()
            await rig.settle()
        assert member._active_protection() is not None
        rig.receive(*frames[queued:])
        assert await rig.drain() == [STOP]


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("seen", ["none", "plain", "sequence"])
@pytest.mark.parametrize("burst", ["preamble", "bare", "complete", "area"])
@pytest.mark.parametrize("order", ["takeover_first", "failure_first"])
@pytest.mark.parametrize(("mirror", "failure"), [(False, "cancel"), (True, "standby")])
async def test_reverse_translation_revokes_a_confirmed_predecessor(
    hass, pulse_clock, advanced, mirror, seen, burst, order, failure
):
    """R6-3: A translation of the other direction is a keypad, whatever the pulse already relayed."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), mirror=mirror, echo=False) as rig:
        if seen != "none":
            frames = _pre_move(rig.prior, 50 if advanced else None)
            rig.receive(*(frames if seen == "sequence" else frames[-1:]))
        await rig.revoke()
        if order == "failure_first":
            await rig.fail(failure)
        where = "5" if burst == "area" else "52"
        translation = f"*2*1000#{rig.reverse}*{where}##"
        rig.receive(*{
            "bare": [translation],
            "complete": _pre_move(rig.reverse, None),
        }.get(burst, [f"*2*1000#0*{where}##", translation]))
        if order == "takeover_first":
            await rig.fail(failure)
        assert await rig.drain() == []


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("mirror", [False, True])
async def test_reverse_translation_does_not_withdraw_an_armed_reversal(hass, pulse_clock, advanced, mirror):
    """R6-3 control: a keypad turning the slats the way the queued reversal does leaves it queued."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), mirror=mirror, echo=False) as rig:
        await rig.tilt(rig.members[0], rig.reverse)
        rig.receive(*_pre_move(rig.reverse, None)[:2])
        assert rig.members[0]._is_tilting
        assert await rig.drain() == [rig.frame(rig.reverse, "52")]


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize(("mirror", "failure"), [(False, "cancel"), (True, "standby")])
@pytest.mark.parametrize("expires", ["before_revoke", "before_failure", "after_failure"])
@pytest.mark.parametrize("burst", ["complete", "stop"])
async def test_failed_area_stop_does_not_reopen_the_predecessor_window(
    hass, pulse_clock, advanced, mirror, failure, expires, burst
):
    """R6-4: The written pulse's frames are its own for one echo window, counted from its write."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,), mirror=mirror, echo=False) as rig:
        for step in ("before_revoke", "before_failure", "after_failure"):
            if step == "before_failure":
                await rig.revoke()
            elif step == "after_failure":
                await rig.fail(failure)
            pulse_clock.now += 1.6 if step == expires else 0.0
        frames = _pre_move(rig.prior, None)
        rig.receive(*(frames if burst == "complete" else [frames[0], frames[2]]))
        assert await rig.drain() == []


@pytest.mark.parametrize("late", [False, True])
async def test_predecessor_window_is_not_extended_by_retaps(hass, pulse_clock, late):
    """R6-4: Two replacements and the fallback all keep the deadline of the pulse that was written."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(True,), echo=False) as rig:
        (member,) = rig.members
        for cover, what in ((member, rig.reverse), (rig.scope, rig.reverse)):
            await rig.tilt(cover, what)
            pulse_clock.now += 0.6
        await rig.scope.async_stop_cover()
        await rig.fail("standby")
        pulse_clock.now += 0.4 if late else 0.1
        rig.receive(*_pre_move(rig.prior, 50))
        assert await rig.drain() == ([] if late else [STOP])


@pytest.mark.parametrize("advanced", [True, False])
@pytest.mark.parametrize("first_loss", ["with_route", "without_route"])
async def test_area_stop_failure_shares_the_single_retry(hass, pulse_clock, advanced, first_loss):
    """R6-5: Direct failover and the re-arm after a failed S5 spend the same single retry."""
    async with _RevokedReversal(hass, pulse_clock, advanced=(advanced,)) as rig:
        (member,) = rig.members
        attempts: list[tuple[str, asyncio.Future[float]]] = []
        area_stops: list[asyncio.Future[float]] = []

        async def send(command, **_kwargs):
            written = asyncio.get_running_loop().create_future()
            if str(command) == "*2*0*5##":
                area_stops.append(written)
            else:
                attempts.append(((rig.primary._peek_failover_target(command) or rig.primary).name, written))
            return written

        rig.primary.send = send
        await rig.tilt(member, rig.reverse)
        attempts.clear()
        rig.receive(_dim("52", 50, info=14))
        await rig.settle()
        await rig.scope.async_stop_cover()
        if first_loss == "with_route":
            rig.expose_standby()
        attempts[0][1].cancel()
        await rig.settle()
        if first_loss == "with_route":
            attempts[1][1].cancel()
            await rig.settle()
            area_stops[0].cancel()
        else:
            assert len(attempts) == 1  # nothing else could write it
            rig.expose_standby()
            area_stops[0].cancel()
            await rig.settle()
            rig.primary.is_connected = True  # another route is back when the retry fails
            attempts[1][1].cancel()
        await rig.settle()
        assert [name for name, _ in attempts] == ["F454 Gateway", "F461 Gateway"]
        await rig.scope.async_stop_cover()  # a second S5 fails too
        area_stops[1].cancel()
        await rig.settle()
        assert len(attempts) == 2 and member._protective_tilt is None
