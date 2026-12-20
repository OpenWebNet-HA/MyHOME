"""Central unit routing, poll provenance and timed manual reports (WHO 4)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNCommand, OWNEvent
from OWNd.profiles import get_gateway_profile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import climate
from custom_components.myhome.climate import MyHOMEClimate
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_events import GatewayEventDispatcher, note_central_unit_report
from custom_components.myhome.gateway_sessions import CommandWorkerPool
from tests.test_climate_actuator_status import _handler
from tests.test_climate_wave2b import _connected_gateway, _make_zone
from tests.test_crew_central_season_restore import (
    _entity_base_init as _entity_base_init,
)
from tests.test_crew_central_season_restore import _replay, _sent
from tests.test_gateway_sessions import mock_handler as mock_handler
from tests.test_issue_994_four_zone_central import _plant


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(climate, "_CENTRAL_POLL_GRACE", 0)
    monkeypatch.setattr(climate, "_CENTRAL_SEASON_REPORT_TIMEOUT", 0.01)


def _central(
    where: str = "#0#1", *, quirk: bool | None = True, interface: str | None = None
) -> MyHOMEClimate:
    gw = _connected_gateway(has_central_unit=where == "#0")
    gw.event_connections = 1
    gw.has_four_zone_c1_program_offset_quirk = quirk
    gw.interface_zone_request_refused = False
    return _make_zone(gw, where, central=True, interface=interface)


def _report(
    entity: MyHOMEClimate,
    what: str,
    *,
    polled: bool = False,
    source: Any = None,
    request: str | None = None,
    where: str | None = None,
) -> Any:
    message = OWNEvent.parse(f"*4*{what}*{where or entity._request_where}##")
    if polled:
        message._from_status_request = True
        message._status_request_frame = request or f"*#4*{entity._request_where}##"
    if source is not None:
        message._source_gateway = source
    entity.handle_event(message)
    return message


async def _flush(entity: MyHOMEClimate) -> None:
    if entity._central_poll_task is not None:
        await entity._central_poll_task


def _polls(entity: MyHOMEClimate) -> list[str]:
    return [
        str(args.args[0]) for args in entity._gateway_handler.send_status_request.await_args_list
    ]


@pytest.mark.parametrize(
    ("model", "firmware", "supported", "quirk"),
    [
        # Firmware emulated by the oracle.
        ("MH200", "2.1.2", False, False),
        ("H4684", "2.0.54", False, False),
        ("MH200N", "1.1.8", True, False),
        ("F459", "2.1.5", True, False),
        ("MH202", "1.0.24", True, True),
        ("F461", "2.0.11", True, True),
        ("3488", "3.2.5", True, True),
        ("L4686SDK", "1.20.1", True, False),
        # Firmware reported by physical gateways (tests/fixtures).
        ("MH200", "2.1.0", False, False),
        ("F453", "2.0.10", True, False),
        ("F454", "1.0.34", True, False),
        ("MH202", "1.0.21", True, True),
        ("MyHomeServer1", "3.87.13", True, True),
        ("F455", "1.0.76", True, None),
        ("MH201", "3.6.43", True, None),
        # No evidence about the central unit.
        ("H4684", "6.0.0", None, None),
        ("H4684", "6.0.11", None, None),
        ("H4890", "4.0.15", None, None),
        ("F452", None, None, None),
        ("Unknown", None, None, None),
    ],
)
def test_real_profiles_and_delegated_tx(
    model: str, firmware: str | None, supported: bool | None, quirk: bool | None
) -> None:
    """Both central flags fall back to False only on Gen A with older OWNd profiles."""
    target = object.__new__(MyHOMEGatewayHandler)
    target.gateway = SimpleNamespace(
        model_name=model, firmware=firmware, profile=get_gateway_profile(model, firmware)
    )
    primary = object.__new__(MyHOMEGatewayHandler)
    primary.gateway = SimpleNamespace(profile=get_gateway_profile("Unknown"))
    fallback = False if supported is False else None
    profile = target.profile
    with patch.object(primary, "_who4_target", return_value=target):
        assert primary.supports_central_season_commands is (
            supported if hasattr(profile, "supports_central_season_commands") else fallback
        )
        assert primary.supports_four_zone_central is (
            supported if hasattr(profile, "supports_four_zone_central") else fallback
        )
        assert primary.has_four_zone_c1_program_offset_quirk is None
        assert target.has_four_zone_c1_program_offset_quirk is (
            quirk if hasattr(profile, "has_four_zone_c1_program_offset_quirk") else None
        )


@pytest.mark.parametrize(("model", "firmware"), [("MH200", "020102"), ("H4684", "5.99.99")])
async def test_gen_a_without_central_flags_resumes_only_current_season(
    hass: HomeAssistant, model: str, firmware: str
) -> None:
    gw = _handler(hass, model)
    gw.gateway.firmware = firmware
    gw.gateway.profile = SimpleNamespace(model_name=model)
    gw.is_connected = gw.has_central_unit = True
    gw.send = AsyncMock()
    entity = _make_zone(gw, "#0", central=True)
    _report(entity, "103")
    await entity.async_turn_on()
    assert _sent(gw) == ["*4*3100*#0##"]
    with pytest.raises(ServiceValidationError) as err:
        await entity.async_set_hvac_mode(HVACMode.COOL)
    assert err.value.translation_key == "central_season_unsupported"
    assert _sent(gw) == ["*4*3100*#0##"]
    gw.profile.supports_central_season_commands = True
    assert gw.supports_central_season_commands is True


@pytest.mark.parametrize("what", ["103", "102", "203", "202", "110#0220", "2101"])
async def test_fixed_season_only_wakes_idle(what: str) -> None:
    entity = _central("#0")
    gw = entity._gateway_handler
    gw.supports_central_season_commands = False
    _report(entity, what)
    heating = what.startswith("1")
    await entity.async_set_hvac_mode(HVACMode.HEAT if heating else HVACMode.COOL)
    await entity.async_turn_on()
    assert _sent(gw) == (["*4*3100*#0##"] * 2 if what.endswith(("02", "03")) else [])
    assert not _polls(entity)
    gw.send.reset_mock()
    with pytest.raises(ServiceValidationError) as err:
        await entity.async_set_hvac_mode(HVACMode.COOL if heating else HVACMode.HEAT)
    assert err.value.translation_key == "central_season_unsupported"
    assert not _sent(gw)


@pytest.mark.parametrize("initial", [None, "1", "303"])
@pytest.mark.parametrize("reply", [None, "103", "110#0210"])
async def test_fixed_season_requires_live_confirmation(
    initial: str | None, reply: str | None
) -> None:
    entity = _central("#0")
    gw = entity._gateway_handler
    gw.supports_central_season_commands = False
    await entity.async_restore_last_state(State(entity.entity_id, "off", {"season": "heating"}))
    if initial:
        _report(entity, initial)

    async def answer(command: Any) -> None:
        assert entity._central_command_lock.locked()
        if reply:
            _report(entity, reply)

    gw.send_status_request.side_effect = answer
    if reply:
        await entity.async_set_hvac_mode(HVACMode.HEAT)
    else:
        with pytest.raises(ServiceValidationError) as err:
            await entity.async_set_hvac_mode(HVACMode.HEAT)
        assert err.value.translation_key == "central_state_unconfirmed"
    assert _polls(entity) == ["*#4*#0##"]
    assert _sent(gw) == (["*4*3100*#0##"] if reply == "103" else [])


async def test_fixed_season_abort_when_removed() -> None:
    entity = _central("#0")
    gw = entity._gateway_handler
    gw.supports_central_season_commands = False
    gw.send_status_request.side_effect = lambda _: entity._on_central_remove()
    await entity.async_turn_on()
    assert not _sent(gw)


@pytest.mark.parametrize(
    ("where", "address"), [("0", "#0"), ("4-0", "#0"), ("0#4#01", "#0#4#01")]
)
def test_direct_central_zero_address(where: str, address: str) -> None:
    """Direct construction bypasses the platform's address normalization."""
    entity = _make_zone(_connected_gateway(), where)
    assert entity._bus_where == "#0"
    assert entity._health_address == (4, address)
    assert entity._request_where == address


def test_missing_ack_keeps_detected_standalone_zone() -> None:
    entity = _make_zone(_connected_gateway(), "3")
    entity._standalone_detected = True
    written = SimpleNamespace(_gateway_nack=False)
    assert entity._drop_refused_standalone_finding(written, "*4*303*3##") is False
    assert entity._standalone_detected is True


async def test_collapsed_addresses_blocked_on_tx_and_rx(hass: HomeAssistant) -> None:
    gw, entities = await _plant(hass, {"plant": {"zone": "#0#1", "central": True}})
    gw.supports_four_zone_central = False
    gw.profile.supports_four_zone_central = False
    source = _connected_gateway()
    source.profile.supports_four_zone_central = False
    message = OWNEvent.parse("*4*1103*#0##")
    message._source_gateway = source
    assert note_central_unit_report(gw, message) == (False, False)
    async_dispatcher_send(hass, f"myhome_message_{gw.mac}", message)
    await hass.async_block_till_done()
    assert gw.has_central_unit is False
    ambiguous = _make_zone(gw, "#0", central=True)
    ambiguous.handle_event(message)
    assert ambiguous._central_report_count == 0
    for entity in (entities["#0#1"], ambiguous):
        for command in (
            entity.async_turn_on,
            lambda: entity.async_set_hvac_mode(HVACMode.OFF),
            lambda: entity.async_set_temperature(temperature=22.0),
        ):
            with pytest.raises(ServiceValidationError) as err:
                await command()
            assert err.value.translation_key == "central_address_collapsed"
        await entity.async_update()
        await entity._async_dispatch_zone_polls()
        await entity._query_central_live_status_under_lock()
    assert not _sent(gw)
    gw.send_status_request.assert_not_awaited()
    source.profile.supports_four_zone_central = True
    ambiguous.handle_event(message)
    assert ambiguous._central_report_count == 1


@pytest.mark.parametrize("prefix", ["11", "21", "31", "12", "22", "32"])
@pytest.mark.parametrize("number", [1, 3])
async def test_c0_confirmation_survives_shifted_and_exact_duplicates(
    prefix: str, number: int
) -> None:
    entity = _central()
    _report(entity, "1" if prefix[0] != "2" else "0")
    exact = f"{prefix}{number:02d}"
    shifted = f"{prefix}{number - 1:02d}"
    _report(entity, exact, polled=True)
    _replay(entity, ["*#4*1*12*0180*3##"])
    assert entity.target_temperature == 18.0
    attr = "program" if prefix[1] == "1" else "scenario"
    for what in (exact, "21", shifted, shifted, "20", "21", shifted):
        _report(entity, what)
        assert entity.extra_state_attributes[attr] == number
        assert entity.target_temperature == 18.0
    await _flush(entity)
    assert not _polls(entity)


async def test_cold_schedule_wall_change_and_inconclusive_poll() -> None:
    entity = _central()
    for what in ("21", "1102", "1102", "21", "20"):
        _report(entity, what)
    assert entity._program is None
    assert entity._has_central_schedule
    await _flush(entity)
    _report(entity, "1102")
    await _flush(entity)
    assert _polls(entity) == ["*#4*#0#1##"]
    _report(entity, "1103", polled=True)
    assert entity._program == 3
    _report(entity, "1101")
    assert entity._program is None
    await _flush(entity)
    assert len(_polls(entity)) == 2
    _report(entity, "1102", polled=True)
    assert entity._program == 2
    _report(entity, "1201")
    assert entity._scenario is None
    await _flush(entity)
    _report(entity, "1200", polled=True)
    _report(entity, "1200")
    await _flush(entity)
    assert entity._scenario is None
    assert len(_polls(entity)) == 3


@pytest.mark.parametrize(
    "exit_what", ["110#0210", "112#0210#2", "103", "102", "115#1102", "0", "reconnect"]
)
async def test_schedule_evidence_expires(exit_what: str) -> None:
    entity = _central()
    _report(entity, "1103", polled=True)
    if exit_what == "reconnect":
        entity._gateway_handler.event_connections += 1
        assert "program" not in entity.extra_state_attributes
    else:
        _report(entity, exit_what)
    _report(entity, "1102")
    await _flush(entity)
    assert entity._program is None
    assert _polls(entity) == ["*#4*#0#1##"]


@pytest.mark.parametrize("quirk", [False, None])
async def test_normal_schedule_no_confirmation_read(quirk: bool | None) -> None:
    for entity in (_central(quirk=quirk), _central("#0")):
        _report(entity, "1102")
        assert entity._program == 2
        _report(entity, "1202")
        assert entity._scenario == 2
        assert not _polls(entity)


async def test_source_cu_and_interface_isolation() -> None:
    entity = _central(interface="01", quirk=False)
    standby = _connected_gateway()
    standby.event_connections = 3
    standby.has_four_zone_c1_program_offset_quirk = True
    _report(entity, "1103", polled=True, where="#0#2#4#01", source=standby)
    _report(entity, "1103", polled=True, where="#0#1#4#02", source=standby)
    assert entity._program is None
    _report(entity, "1102", source=standby, polled=True, request="*#4*#0#1##")
    assert entity._program is None
    await _flush(entity)
    assert _polls(entity) == ["*#4*#0#1#4#01##"]
    _report(entity, "1103", polled=True, source=standby)
    _report(entity, "1102", source=standby)
    assert entity._program == 3
    _report(entity, "1102")
    assert entity._program == 2


@pytest.mark.parametrize("event_first", [False, True])
async def test_real_command_worker_preserves_poll_across_dedup(
    mock_handler: MagicMock, event_first: bool
) -> None:
    """Standby and primary have different profiles. Only the standby sees both sessions."""
    source = mock_handler
    source.event_connections = 7
    source.has_four_zone_c1_program_offset_quirk = True
    source.generate_events = False
    source._event_dispatcher = dispatcher = GatewayEventDispatcher(source)
    entity = _central(quirk=False)
    source._bridge_to_primary.side_effect = entity.handle_event
    raw = "*4*1103*#0#1##"
    event = OWNEvent.parse(raw)
    reply = OWNEvent.parse(raw)
    ready = asyncio.Event()
    ready.set()
    pool = CommandWorkerPool(source, event_session_ready=ready)
    session = MagicMock()
    session.is_connected = True
    session._stream_reader = object()
    session._stream_writer = object()
    session.connect = AsyncMock(return_value={"Success": True})
    session.close = AsyncMock()

    async def send(message: Any, is_status_request: bool) -> list[Any]:
        if event_first:
            source.bus_monitor.record_frame(direction="rx", raw=raw, parsed=event)
            await dispatcher.process_message(event)
            assert entity._program is None
        return [reply]

    session.send = AsyncMock(side_effect=send)
    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=session),
        patch("custom_components.myhome.gateway.async_dispatcher_send"),
    ):
        await pool.send_status_request(OWNCommand.parse("*#4*#0#1##"))
        await pool.send_buffer.put(None)
        await pool.sending_loop(0)
        if not event_first:
            await dispatcher.process_message(event)
        assert event._source_gateway is reply._source_gateway is source
        assert reply._from_status_request is True
        assert reply._status_request_frame == "*#4*#0#1##"
        assert reply._status_request_session == 7
        assert reply._status_request_at > 0
        assert getattr(reply, "_status_request_duplicate", False) is event_first
        assert entity._program == 3
        _report(entity, "1102", source=source)
        assert entity._program == 3
        await _flush(entity)
        assert not _polls(entity)
        _report(entity, "103", source=source)
        reply._status_request_duplicate = True
        entity.handle_event(reply)
        assert entity._program is None
        source.event_connections += 1
        entity.handle_event(reply)
        assert entity._program is None
        event._source_gateway = entity._gateway_handler
        await dispatcher.process_message(event)
        assert event._source_gateway is entity._gateway_handler


@pytest.mark.parametrize("where", ["#0", "#0#1"])
@pytest.mark.parametrize(
    ("code", "initial", "expected"),
    [
        ("112", "102", HVACMode.HEAT),
        ("212", "202", HVACMode.COOL),
        ("312", "103", HVACMode.HEAT),
        ("312", "203", HVACMode.COOL),
    ],
)
async def test_timed_manual_with_and_without_hours(
    where: str, code: str, initial: str, expected: HVACMode
) -> None:
    entity = _central(where)
    _report(entity, initial)
    assert entity._central_reported_idle is True
    for suffix in ("#02", "#2", ""):
        _report(entity, f"{code}#0220{suffix}", polled=not suffix)
        assert entity.hvac_mode == expected
        assert entity._central_reported_idle is False
        assert entity._central_operation is None
        assert entity.target_temperature == 22.0
        assert entity.extra_state_attributes["timed_manual"] is True
        assert entity.extra_state_attributes["timed_manual_hours"] == 2
        assert not entity._has_central_schedule
    _report(entity, f"{code}#0230")
    assert entity.target_temperature == 23.0
    assert "timed_manual_hours" not in entity.extra_state_attributes
    assert not _polls(entity)


@pytest.mark.parametrize(
    "exit_what", ["103", "102", "1101", "1201", "3100", "115#1102", "110#0210", "0"]
)
async def test_timed_manual_exit(exit_what: str) -> None:
    entity = _central()
    _report(entity, "1103", polled=True)
    _report(entity, "312#0230#03")
    assert entity.extra_state_attributes["timed_manual_hours"] == 3
    assert not entity._has_central_schedule
    _report(entity, exit_what, polled=True)
    assert "timed_manual" not in entity.extra_state_attributes
    assert entity._timed_manual_hours is None


async def test_timed_manual_restore_and_optimistic_exit() -> None:
    entity = _central()
    await entity.async_restore_last_state(
        State(
            entity.entity_id,
            "heat",
            {"season": "heating", "timed_manual": True, "timed_manual_hours": 3},
        )
    )
    assert entity.extra_state_attributes["timed_manual_hours"] == 3
    assert entity._own_live_central_season() is None
    _report(entity, "112#0230#03")
    await entity.async_set_hvac_mode(HVACMode.HEAT)
    assert not entity._central_timed_manual
    _report(entity, "112#0230#03")
    await entity.async_set_hvac_mode(HVACMode.OFF)
    assert entity._timed_manual_hours is None
    assert not entity._central_timed_manual


@pytest.mark.parametrize("where", ["#0", "#0#1"])
async def test_generic_timed_manual_waits_for_live_season(where: str) -> None:
    entity = _central(where)
    _report(entity, "3100", polled=True)
    _report(entity, "312#0230#3")
    _report(entity, "312#0230#03")
    await _flush(entity)
    assert _polls(entity) == [f"*#4*{where}##"]
    assert entity.hvac_mode is None
    assert entity._central_reported_idle is False
    _report(entity, "312#0230", polled=True)
    assert entity.hvac_mode is None
    _report(entity, "0")
    assert entity.hvac_mode == HVACMode.COOL
    assert entity.target_temperature == 23.0
    assert entity.extra_state_attributes["timed_manual_hours"] == 3
    await _flush(entity)
    assert len(_polls(entity)) == 1


async def test_config_entry_unload_cancels_confirmation_before_add(hass: HomeAssistant) -> None:
    entity = _central()
    entity._hass = hass
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    entity._gateway_handler.config_entry = entry
    _report(entity, "1102")
    task = entity._central_poll_task
    assert isinstance(task, asyncio.Task)
    assert task.get_name() == "myhome_central_poll_#0#1"
    await entry._async_process_on_unload(hass)
    assert task.cancelled()
    assert not _polls(entity)


async def test_confirmation_uses_hass_without_entry_task_factory(hass: HomeAssistant) -> None:
    entity = _central()
    entity.hass = hass
    entity._gateway_handler.config_entry = SimpleNamespace()
    with patch.object(
        HomeAssistant, "async_create_background_task", wraps=hass.async_create_background_task
    ) as create_task:
        _report(entity, "1102")
        create_task.assert_called_once()
    task = entity._central_poll_task
    assert isinstance(task, asyncio.Task)
    assert task.get_name() == "myhome_central_poll_#0#1"
    await task
    assert _polls(entity) == ["*#4*#0#1##"]


async def test_confirmation_suppressed_on_exit_or_refusal_and_no_retry_on_failure() -> None:
    entity = _central()
    entity._gateway_handler.is_connected = False
    _report(entity, "1102")
    assert entity._central_poll_task is None
    entity._gateway_handler.is_connected = True
    _report(entity, "1102")
    _report(entity, "1103", polled=True)
    await _flush(entity)
    assert not _polls(entity)
    entity._gateway_handler.supports_four_zone_central = False
    _report(entity, "1101")
    await _flush(entity)
    assert not _polls(entity)
    entity._gateway_handler.supports_four_zone_central = True
    entity._gateway_handler.send_status_request.side_effect = OSError
    _report(entity, "1100")
    await _flush(entity)
    _report(entity, "1100")
    await _flush(entity)
    assert len(_polls(entity)) == 1
    _report(entity, "1102")
    entity._on_central_remove()
    with pytest.raises(asyncio.CancelledError):
        await _flush(entity)


@pytest.mark.parametrize("support", [True, None, False])
async def test_3550_resume_clears_previous_verified_manual(support: bool | None) -> None:
    entity = _central("#0")
    gw = entity._gateway_handler
    gw.supports_central_season_commands = support
    _report(entity, "110#0220")
    _report(entity, "103")
    assert entity.target_temperature == 22.0
    await entity.async_set_hvac_mode(HVACMode.HEAT)
    assert entity.target_temperature is None
    assert _sent(gw) == (["*4*3100*#0##"] if support is False else ["*4*1*#0##", "*4*3100*#0##"])


@pytest.mark.parametrize("param", ["1100", "1355", "11255", "4101", "11101"])
async def test_holiday_deactivation_does_not_invent_a_program_or_target(param: str) -> None:
    entity = _central()
    message = _report(entity, "3000#" + param)
    if hasattr(get_gateway_profile("F461"), "supports_four_zone_central"):
        assert message.program is None
    assert entity._program is None
    assert entity._central_schedule_what == "3000"
    assert entity.target_temperature is None
    assert entity._has_central_schedule
    _replay(entity, ["*#4*1*12*0190*3##"])
    _report(entity, "3000#" + param)
    assert entity.target_temperature == 19.0


def test_legacy_holiday_program_suffix_is_not_a_valid_return_program() -> None:
    """Reproduce the 2.1.0b3 decoder even when newer OWNd rejects 4101 itself."""
    entity = _central()
    message = OWNEvent.parse("*4*3000#4101*#0#1##")
    message._program = 1  # The legacy decoder keeps only the last two digits.
    entity.handle_event(message)
    assert entity._program is None
    assert entity._central_schedule_what == "3000"


@pytest.mark.parametrize("where", ["#0", "#0#1"])
@pytest.mark.parametrize(
    ("what", "expected"),
    [
        ("115#1100", None),
        ("115#4101", None),
        ("215#4101", None),
        ("315#11101", None),
        ("13001#1355", None),
        ("13001#4101", None),
        ("23255#4101", None),
        ("33001#4101", None),
        ("3000#1101", 1),
        ("115#2116", 16),
        ("13005#3103", 3),
    ],
)
async def test_holiday_return_program(where: str, what: str, expected: int | None) -> None:
    entity = _central(where)
    _report(entity, what)
    assert entity._program == expected
    assert entity.extra_state_attributes.get("program") == expected
    assert entity._has_central_schedule
    assert entity.target_temperature is None


@pytest.mark.parametrize(
    ("saved", "expected"), [(0, None), (55, None), (True, None), (1.5, None), ("16", 16)]
)
async def test_restored_program_range(saved: object, expected: int | None) -> None:
    entity = _central()
    await entity.async_restore_last_state(State(entity.entity_id, "heat", {"program": saved}))
    assert entity._program == expected
    assert entity._has_central_schedule is (expected is not None)


async def test_fixed_season_reconnect_rechecks_idle() -> None:
    entity = _central("#0")
    gw = entity._gateway_handler
    gw.supports_central_season_commands = False
    _report(entity, "103")
    gw.event_connections += 1
    gw.central_season = None
    with pytest.raises(ServiceValidationError):
        await entity.async_set_hvac_mode(HVACMode.HEAT)
    assert _polls(entity) == ["*#4*#0##"]
    assert not _sent(gw)


async def test_first_live_season_resolves_timer_despite_opposite_restore() -> None:
    entity = _central()
    await entity.async_restore_last_state(State(entity.entity_id, "auto", {"season": "heating"}))
    _report(entity, "312#0230#03")
    _report(entity, "0")
    await _flush(entity)
    assert entity.hvac_mode == HVACMode.COOL
    assert entity.target_temperature == 23
    assert entity.extra_state_attributes["timed_manual_hours"] == 3
    assert not _polls(entity)


async def test_master_setpoint_between_event_and_poll_is_retained() -> None:
    entity = _central()
    _report(entity, "1102")
    _replay(entity, ["*#4*1*12*0180*3##"])
    _report(entity, "1103", polled=True)
    await _flush(entity)
    assert entity._program == 3
    assert entity.target_temperature == 18.0
    assert not _polls(entity)


@pytest.mark.parametrize("quirk", [False, True, None], ids=["gen-b-c", "gen-d", "unknown"])
async def test_parameterized_four_zone_modes(quirk: bool | None) -> None:
    entity = _central(quirk=quirk)
    with patch.object(
        entity, "_apply_four_zone_schedule_setpoint", wraps=entity._apply_four_zone_schedule_setpoint
    ) as apply_schedule:
        _report(entity, "1101#10")
        apply_schedule.assert_called_once()
        assert entity.hvac_mode == HVACMode.HEAT
        assert entity._has_central_schedule
        assert entity._program == (None if quirk else 1)
        assert entity.target_temperature is None
        await _flush(entity)
        assert _polls(entity) == (["*#4*#0#1##"] if quirk else [])

        _report(entity, "102#10")
        assert entity._central_operation == "antifreeze"
        assert entity.hvac_mode == HVACMode.HEAT
        assert entity._central_reported_idle is True
        assert not entity._has_central_schedule
        assert entity.target_temperature is None

        _report(entity, "103#10")
        assert entity.hvac_mode == HVACMode.OFF
        assert entity._central_operation is None
        assert entity._central_reported_idle is True
        assert entity.target_temperature is None

        for what, timed in (("110#0200", False), ("112#0200#02", True)):
            _report(entity, what)
            assert entity.hvac_mode == HVACMode.HEAT
            assert entity._central_reported_idle is False
            assert entity.target_temperature == 20.0
            assert entity._central_timed_manual is timed
            assert entity._timed_manual_hours == (2 if timed else None)
        apply_schedule.assert_called_once()


async def test_parameterized_schedule_requires_poll_evidence() -> None:
    entity = _central()
    _report(entity, "1102#10")
    assert entity._program is None
    _report(entity, "1103#10", polled=True)
    await _flush(entity)
    assert entity._program == 3
    assert entity.target_temperature is None
    assert not _polls(entity)


@pytest.mark.parametrize("where", ["#0", "#0#1"])
async def test_inconclusive_timed_manual_poll_does_not_repeat(where: str) -> None:
    entity = _central(where)
    _report(entity, "312#0230")
    _report(entity, "312#0230", polled=True)
    await _flush(entity)
    assert entity._central_timed_manual
    assert entity.hvac_mode is None
    assert not _polls(entity)
