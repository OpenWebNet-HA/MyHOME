"""Tests for DEBUG logging of WHO=4 OWNHeatingCommand frames on the event session.

Gen D gateways (F461, F460, MyHomeServer1, 3488) echo bus-side WHO=4 dimension
writes onto the monitor stream alongside or ahead of status replies:
- Actuator ``#20`` writes (SCS ``96`` command, e.g. ``*#4*3#2*#20*1##``)
- Schedule ``#7`` and local-control ``#5`` writes (MyHomeServer1)
- Holiday / timed-manual ``#30``–``#32`` writes
- Standby ``#11`` / ``#14`` writes and echoed status / dimension requests

These are valid ``OWNHeatingCommand`` frames already dispatched via
``myhome_message_<mac>`` (consumed by thermo switch and pump binary_sensor
entities for ``#20``), so ``GatewayEventDispatcher.process_message`` must log
them cleanly at DEBUG instead of falling through to ``Unsupported message type``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from OWNd.message import OWNHeatingCommand, OWNMessage

from custom_components.myhome.gateway_events import GatewayEventDispatcher

RESTORE_TRACE = (
    Path(__file__).parent
    / "fixtures"
    / "traces"
    / "central_restore_3100_live_2026-11-12"
    / "myhome_trace_F461_central_restore_2026-11-12.json"
)


def _make_dispatcher(
    hass: HomeAssistant,
    *,
    active_who4: bool = True,
    supports_zone_status: bool = True,
    interface_zone_request_refused: bool = True,
    with_request_zone_dimension: bool = True,
) -> tuple[GatewayEventDispatcher, MagicMock]:
    handler = MagicMock()
    handler.hass = hass
    handler.mac = "00:03:50:9f:3f:97"
    handler.log_id = "[F461 gateway - 192.0.2.92]"
    handler.generate_events = False
    handler.supports_zone_status = supports_zone_status
    handler.interface_zone_request_refused = interface_zone_request_refused
    handler.send_status_request = AsyncMock()
    handler.request_zone_dimension = MagicMock() if with_request_zone_dimension else None
    dispatcher = GatewayEventDispatcher(handler)
    dispatcher._is_active_for_who = lambda who: active_who4 if who == 4 else True  # type: ignore[method-assign]
    return dispatcher, handler


@pytest.mark.parametrize(
    "frame",
    [
        "*#4*3#2*#20*1##",
        "*#4*4#1*#20*5##",
        "*#4*1#3*#20*100##",
    ],
)
async def test_who4_dim20_write_dispatches_and_logs_without_unsupported(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    frame: str,
) -> None:
    """WHO=4 ``#20`` writes are dispatched to entities and logged cleanly at DEBUG."""
    dispatcher, handler = _make_dispatcher(hass)
    dispatched: list[Any] = []
    unsub = async_dispatcher_connect(
        hass,
        f"myhome_message_{handler.mac}",
        callback(lambda msg: dispatched.append(msg)),
    )
    try:
        parsed = OWNMessage.parse(frame)
        assert isinstance(parsed, OWNHeatingCommand)
        assert parsed.dimension == 20
        assert parsed.is_dimension_writing

        caplog.set_level(logging.DEBUG)
        await dispatcher.process_message(parsed)

        assert dispatched == [parsed]
        handler.send_status_request.assert_not_awaited()
        handler.request_zone_dimension.assert_not_called()
        assert not any("Unsupported message type" in r.message for r in caplog.records)
        assert any(f"Heating dimension write: `{frame}`" in r.message for r in caplog.records)
    finally:
        unsub()


@pytest.mark.parametrize(
    ("frame", "expected_snippet"),
    [
        ("*#4*70*#7*1*1*0230##", "Setting zone 70 to heating setpoint at 23.0°C."),
        ("*#4*70*#5*0##", "Setting zone 70's local control (dimension 5) to 0."),
        ("*#4*1*#30*25*12*2026##", "Setting zone 1's holiday end date to 25/12/2026."),
        ("*#4*1*#31*14*30##", "Setting zone 1's holiday end time to 14:30."),
        ("*#4*1*#32*02*00##", "Setting zone 1's timed manual duration to 02h 00m."),
    ],
)
async def test_who4_described_dimension_writes_use_ownd_human_readable_log(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    frame: str,
    expected_snippet: str,
) -> None:
    """WHO=4 writes with OWNd descriptions log that description instead of unsupported."""
    dispatcher, handler = _make_dispatcher(hass)
    parsed = OWNMessage.parse(frame)
    assert isinstance(parsed, OWNHeatingCommand)
    assert parsed.is_dimension_writing

    caplog.set_level(logging.DEBUG)
    await dispatcher.process_message(parsed)

    handler.send_status_request.assert_not_awaited()
    handler.request_zone_dimension.assert_not_called()
    assert not any("Unsupported message type" in r.message for r in caplog.records)
    assert any(expected_snippet in r.message for r in caplog.records)


@pytest.mark.parametrize("frame", ["*#4*2*14##", "*#4*2*11##", "*#4*0#0*20##", "*#4*2##"])
async def test_who4_requests_echoed_on_event_session_log_as_heating_command(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    frame: str,
) -> None:
    """Echoed WHO=4 status/dimension requests start no poll and log cleanly."""
    dispatcher, handler = _make_dispatcher(hass)
    parsed = OWNMessage.parse(frame)
    assert isinstance(parsed, OWNHeatingCommand)
    assert not parsed.is_dimension_writing

    caplog.set_level(logging.DEBUG)
    await dispatcher.process_message(parsed)

    handler.send_status_request.assert_not_awaited()
    handler.request_zone_dimension.assert_not_called()
    assert not any("Unsupported message type" in r.message for r in caplog.records)
    assert any(f"Heating command: `{frame}`" in r.message for r in caplog.records)


@pytest.mark.parametrize("frame", ["*#4*2*#14*0200*2##", "*#4*2*#11*1##"])
async def test_standby_who4_dim11_dim14_writes_skip_poll_and_avoid_unsupported_log(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    frame: str,
) -> None:
    """On a gateway inactive for WHO=4, #11/#14 writes skip polls and log cleanly."""
    dispatcher, handler = _make_dispatcher(hass, active_who4=False)
    parsed = OWNMessage.parse(frame)
    assert isinstance(parsed, OWNHeatingCommand)
    assert parsed.is_dimension_writing

    caplog.set_level(logging.DEBUG)
    await dispatcher.process_message(parsed)

    handler.send_status_request.assert_not_awaited()
    handler.request_zone_dimension.assert_not_called()
    assert not any("Unsupported message type" in r.message for r in caplog.records)
    assert any(f"Heating dimension write: `{frame}`" in r.message for r in caplog.records)


async def test_active_who4_dim11_and_dim14_writes_keep_existing_reread_behavior(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Active WHO=4 #14 and #11 writes still trigger zone status / dim 11 reads."""
    dispatcher, handler = _make_dispatcher(hass, active_who4=True)
    caplog.set_level(logging.DEBUG)

    msg14 = OWNMessage.parse("*#4*2*#14*0200*2##")
    msg11 = OWNMessage.parse("*#4*2*#11*1##")
    assert isinstance(msg14, OWNHeatingCommand)
    assert isinstance(msg11, OWNHeatingCommand)

    await dispatcher.process_message(msg14)
    await dispatcher.process_message(msg11)

    handler.send_status_request.assert_awaited_once()
    assert str(handler.send_status_request.await_args.args[0]) == "*#4*2##"
    handler.request_zone_dimension.assert_called_once_with("2", 11)
    assert not any("Unsupported message type" in r.message for r in caplog.records)


async def test_f461_central_restore_trace_emits_zero_unsupported_for_heating_commands(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Replaying real F461 event frames emits 0 `Unsupported message type` for WHO=4 commands."""
    frames = [
        frame["raw"]
        for frame in json.loads(RESTORE_TRACE.read_text(encoding="utf-8"))["frames"]
        if frame["direction"] == "rx" and frame.get("session") == "evt"
    ]
    dispatcher, _ = _make_dispatcher(hass)
    caplog.set_level(logging.DEBUG)

    heating_cmds = 0
    for raw in frames:
        parsed = OWNMessage.parse(raw)
        if isinstance(parsed, OWNHeatingCommand):
            heating_cmds += 1
            await dispatcher.process_message(parsed)

    assert heating_cmds > 0
    assert not any("Unsupported message type" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    ("frame", "interface_refused"),
    [
        ("*#4*#0*#14*0210*1##", True),
        ("*#4*#0#1*#14*0170*3##", True),
        ("*#4*3#1*#14*0175*3##", True),
        ("*#4*2#4#01*#14*0200*2##", True),
        ("*#4*2#4#99*#14*0200*2##", False),
    ],
)
async def test_active_non_polled_dim11_dim14_writes_log_consistently_with_standby(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    frame: str,
    interface_refused: bool,
) -> None:
    """Non-zone or interface-skipped #14 writes on an active gateway still emit DEBUG logs."""
    dispatcher, handler = _make_dispatcher(
        hass,
        active_who4=True,
        interface_zone_request_refused=interface_refused,
    )
    parsed = OWNMessage.parse(frame)
    assert isinstance(parsed, OWNHeatingCommand)
    assert parsed.is_dimension_writing

    caplog.set_level(logging.DEBUG)
    await dispatcher.process_message(parsed)

    handler.send_status_request.assert_not_awaited()
    handler.request_zone_dimension.assert_not_called()
    assert not any("Unsupported message type" in r.message for r in caplog.records)
    assert any(f"Heating dimension write: `{frame}`" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    ("frame", "supports_zone_status"),
    [
        ("*#4*2*#14*0200*2##", False),
        ("*#4*2*#11*1##", True),
    ],
)
async def test_active_dim11_dim14_writes_without_dimension_requester_log_cleanly(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    frame: str,
    supports_zone_status: bool,
) -> None:
    """Active #11/#14 writes emit DEBUG logs when request_zone_dimension is unavailable."""
    dispatcher, handler = _make_dispatcher(
        hass,
        active_who4=True,
        supports_zone_status=supports_zone_status,
        with_request_zone_dimension=False,
    )
    parsed = OWNMessage.parse(frame)
    assert isinstance(parsed, OWNHeatingCommand)
    assert parsed.is_dimension_writing

    caplog.set_level(logging.DEBUG)
    await dispatcher.process_message(parsed)

    handler.send_status_request.assert_not_awaited()
    assert not any("Unsupported message type" in r.message for r in caplog.records)
    assert any(f"Heating dimension write: `{frame}`" in r.message for r in caplog.records)


async def test_unknown_non_who4_message_still_logs_unsupported(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Non-WHO=4 unknown messages still reach the fallback `Unsupported message type` log."""
    dispatcher, _ = _make_dispatcher(hass)
    unknown = OWNMessage.parse("*#1004*3*11*111111111111110111110111##")
    assert unknown is not None

    caplog.set_level(logging.DEBUG)
    await dispatcher.process_message(unknown)

    assert any(
        "Unsupported message type: `*#1004*3*11*111111111111110111110111##`" in r.message
        for r in caplog.records
    )
