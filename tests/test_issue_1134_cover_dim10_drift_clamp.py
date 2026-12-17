"""Issue #1134. H4661M2 end-stop drift over WHO 2 Dimension 10."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from OWNd.message import OWNAutomationCommand

from custom_components.myhome.const import CONF_FILE_PATH
from custom_components.myhome.cover import _message_has_calibrated_dim10
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from tests.mock_gateway_harness import MockGatewayHarness
from tests.test_cover_auto_detect_dim10 import MAC, _get_cover_entity, _make_entry, _setup_entry
from tests.test_issue_1043_timed_cover_dim10_echo import (
    _build_timed_cover,
    _cleanup_cover,
    _Clock,
    _FakeGateway,
    _parse_event,
)


def _dim(where: str, raw: int, state: int = 10, info: int = 0) -> str:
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


@pytest.mark.parametrize(("raw", "pos", "direction"), [(102, 100, 2), (252, 0, 1)])
@pytest.mark.parametrize("stale", [False, True])
async def test_f454_slat_pre_move_stop(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    raw: int,
    pos: int,
    direction: int,
    stale: bool,
) -> None:
    """The pre-move snapshot cannot end a pulse, even after a missed level update."""
    clock = _Clock()
    monkeypatch.setattr("custom_components.myhome.cover.time", clock)
    gateway = _FakeGateway("F454")
    cover = _build_timed_cover(
        hass, gateway, where="52", advanced=True, position=50 if stale else pos, slat_tilt=True
    )
    try:
        if direction == 1:
            await cover.async_open_cover_tilt()
        else:
            await cover.async_close_cover_tilt()
        timer = cover._stop_task
        assert timer is not None
        gateway.deliveries[0][1].set_result(clock.now)
        for frame in ("*2*1000#0*52##", _dim("52", raw), f"*2*1000#{direction}*52##", "*2*0*52##"):
            cover.handle_event(_parse_event(frame))
            assert cover._is_tilting and cover._stop_task is timer
            assert not cover._motor_started.is_set() and not cover._move_confirmed
        cover.handle_event(_parse_event(_dim("52", raw, 10 + direction)))
        assert cover._motor_started.is_set() and cover._move_confirmed
        assert cover._stop_task is timer
        assert cover.current_cover_position == pos
        clock.now += cover._tilt_duration + 0.01
        await asyncio.wait_for(timer, timeout=1)
        assert [frame for frame, _ in gateway.deliveries] == [f"*2*{direction}*52##", "*2*0*52##"]
        gateway.deliveries[-1][1].set_result(clock.now)
        await asyncio.sleep(0)
        assert not cover._is_tilting
    finally:
        _cleanup_cover(cover)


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
        if model == "F454":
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
    with patch.object(handler, "send_status_request", wraps=handler.send_status_request) as send:
        await asyncio.gather(
            handler.send_status_request(OWNAutomationCommand.status("0")),
            *(cover.async_update() for cover in covers),
            _noise(handler),
            _burst(handler, *(_dim(where, LEVELS[where][0]) for where in reversed(LEVELS))),
        )
        sent = {str(call.args[0]) for call in send.await_args_list}
        assert "*#2*0##" in sent
        assert {f"*#2*{where}*10##" for where in LEVELS} <= sent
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
            _burst(handler, "*14*0*53##", "*14*1*53##", _dim("53", 70, info=14)),
        )
        sent = {str(call.args[0]) for call in send.await_args_list}
        assert {"*2*2*52##", "*2*1*54##", "*2*0*58##", "*#2*61*#11#001*40##"} <= sent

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
            await _poll(hass, handler)
            _, reloaded = await asyncio.gather(
                _burst(handler, *(frames * 5)), hass.config_entries.async_reload(entry.entry_id)
            )
            assert reloaded
            fresh = entry.runtime_data.gateway
            assert fresh is not handler
            fresh._on_event_connection_state_change(True)
            await fresh.wait_for_initial_discovery(timeout=5.0)
            await _poll(hass, fresh)
            assert not [r for r in caplog.records if r.exc_info and r.levelno >= logging.ERROR]
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        await harness.stop()
