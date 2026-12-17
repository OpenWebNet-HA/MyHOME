"""Issue #1134. H4661M2 end-stop drift over WHO 2 Dimension 10."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from OWNd.message import OWNAutomationCommand, OWNMessage
from OWNd.profiles import Legrand3578Profile

from custom_components.myhome.const import CONF_FILE_PATH
from custom_components.myhome.cover import _message_has_calibrated_dim10
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_sessions import CommandWorkerPool, FrameScheduler
from custom_components.myhome.where_grammar import automation_dim10_info
from tests.mock_gateway_harness import MockGatewayHarness
from tests.test_cover_auto_detect_dim10 import MAC, _get_cover_entity, _make_entry, _setup_entry
from tests.test_gateway import gateway_handler as handler_fixture
from tests.test_gateway import mock_config_entry as entry_fixture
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
    clock = _Clock()
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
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
    clock = _Clock()
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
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
        await sleep(0)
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
    clock = _Clock()
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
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
