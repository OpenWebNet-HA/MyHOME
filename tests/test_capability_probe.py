"""Read-only gateway fingerprinting, wire outcomes and diagnostics privacy."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.helpers import issue_registry as ir
from OWNd.connection import COMMAND_TIMEOUT
from OWNd.message import OWNCommand
from OWNd.profiles import GenericGatewayProfile, get_gateway_profile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import capability_probe as probe
from custom_components.myhome import gateway
from custom_components.myhome.const import (
    CONF_STANDALONE_ZONES,
    DOMAIN,
    ISSUE_GATEWAY_FAILOVER,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.diagnostics import async_get_config_entry_diagnostics
from custom_components.myhome.gateway import (
    AVAILABILITY_GRACE,
    STATUS_TIMEOUT_BACKOFF,
    WHO4_RECOVERY_QUIET_WINDOWS,
    MyHOMEGatewayHandler,
)
from custom_components.myhome.gateway_sessions import FrameScheduler
from custom_components.myhome.services import (
    SERVICE_SWEEP_BUS,
    SWEEP_BUS_SCHEMA,
    async_setup_services,
)
from tests.conftest import attach_runtime
from tests.test_multi_gateway import _create_mock_gateway

MAC = "00:03:50:00:00:01"
IDENTITY = ["*#13**15##", "*#13**16##", "*#13**23##", "*#13**24##", "*#1013**1##"]
# Probes of zone 1 whose replies can go on after the command session closed the request.
MULTI_REPLY = (
    "*#4*0##",
    "*#4*#0##",
    "*#4*#0#1##",
    "*#4*0#0*20##",
    "*#4*0#1*20##",
    "*#4*0*60##",
    "*#4*1##",
    "*#4*1*20##",
    "*#1*0##",
    "*#2*0##",
    "*#5*0##",
    "*#16*0*5##",
    "*#22*5#3#0#0*12##",
)
REDACTED = "*#REDACTED##"


def _gateway(hass, model="Generic", mac=MAC):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: mac,
            CONF_HOST: "192.0.2.1",
            CONF_PORT: 20000,
            CONF_NAME: model,
            CONF_PASSWORD: "4321",
            "pin": 8765,
        },
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    attach_runtime(hass, entry, mac, handler)
    handler.send_paced = AsyncMock()
    handler.send_status_request = AsyncMock(return_value=None)
    handler._wait_for_bus_quiet = AsyncMock()  # 0.75 to 15 s on a real bus
    return handler


def _sent(handler):
    return [str(request.args[0]) for request in handler.send_status_request.await_args_list]


def _use_real_queue(handler):
    """Undo the stub of ``_gateway``: requests enter the command pool again."""
    del handler.send_status_request


@contextlib.asynccontextmanager
async def _worker(handler, answer):
    """Run the real command worker. ``answer`` stands in for the send() of OWNd's session."""
    session = MagicMock(
        connect=AsyncMock(return_value={"Success": True}), send=answer, close=AsyncMock()
    )
    handler._event_session_ready.set()
    with patch("custom_components.myhome.gateway.OWNCommandSession", return_value=session):
        worker = asyncio.create_task(handler.sending_loop(0))
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


@pytest.fixture
def no_delays():
    """Skip the 0.05 s the sweep and the probe leave between two requests."""
    with patch("custom_components.myhome.services.asyncio.sleep", new=AsyncMock()):
        yield


def _written(*flags, replies=True, latency=17.3):
    written = asyncio.get_running_loop().create_future()
    written._cmd_latency_ms = latency
    written._collected_responses = replies
    if flags:
        for flag in flags:
            setattr(written, flag, True)
        written.cancel()
    else:
        if replies is True:
            written._empty_reply = True  # command worker received an ACK without a value
        written.set_result(1.0)
    return written


def test_probe_parses_on_docs_python():
    """The documentation workflow reads the integration with Python 3.12's AST parser."""
    source = Path(probe.__file__)
    ast.parse(source.read_text(encoding="utf-8"), filename=str(source), feature_version=(3, 12))


def test_probe_defaults_and_profile_detection():
    assert SWEEP_BUS_SCHEMA({})["probe_capabilities"] is False
    with pytest.raises(vol.Invalid, match="boolean"):
        SWEEP_BUS_SCHEMA({"probe_capabilities": "sometimes"})
    # A probe can first wait out the pause after a timed-out read, then time out itself.
    assert probe._PROBE_TIMEOUT == 15.0
    assert probe._PROBE_TIMEOUT > STATUS_TIMEOUT_BACKOFF + COMMAND_TIMEOUT
    assert not probe._is_unknown_gateway_profile(MagicMock())
    assert probe._is_unknown_gateway_profile(SimpleNamespace(_model_key="", profile=None))
    for model in ("Generic", "Unknown", ""):
        assert probe._is_unknown_gateway_profile(
            SimpleNamespace(_model_key="", profile=get_gateway_profile(model))
        )
    for model in (
        "3488", "F450", "F453", "F453AV", "F454", "F455", "F459", "F460", "F461",
        "H4684", "L4686SDK", "MH200", "MH200N", "MH201", "MH202", "MYHOMESERVER1",
        "3578", "3559", "088230",
    ):
        assert not probe._is_unknown_gateway_profile(
            SimpleNamespace(_model_key=model, profile=None)
        )
    assert not probe._is_unknown_gateway_profile(
        SimpleNamespace(_model_key="", profile=None, is_zigbee_address_family=True)
    )
    for model, unknown in (("F454", False), ("F452", True), ("FutureGW999", True)):
        assert probe._is_unknown_gateway_profile(
            SimpleNamespace(profile=SimpleNamespace(model_name=model))
        ) is unknown


@pytest.mark.parametrize("model", ["F452", "F452V", "F458", "H4890", "067292"])
async def test_unemulated_gateway_probes_on_first_sweep(hass, no_delays, model):
    """Even a named OWNd profile can lack firmware-oracle results."""
    await async_setup_services(hass)
    handler = _gateway(hass, model)
    assert probe._is_unknown_gateway_profile(handler)
    await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    assert "*#13**0##" not in _sent(handler)
    assert len(handler.last_capability_probe["frames"]) == 28


@pytest.mark.parametrize("data", [{}, {"force": True}, {"probe_capabilities": True}])
async def test_named_unprofiled_gateway_probes_without_reading_clock(hass, data):
    """An unrecognized model keeps its configured name on the Generic OWNd profile."""
    await async_setup_services(hass)
    handler = _gateway(hass, "FutureGW999")
    assert isinstance(handler.profile, GenericGatewayProfile)
    assert handler._model_key == "FUTUREGW999"
    assert probe._is_unknown_gateway_profile(handler)

    with patch("custom_components.myhome.services.asyncio.sleep", new=AsyncMock()):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, data, blocking=True)

    sent = [str(call.args[0]) for call in handler.send_status_request.await_args_list]
    assert sent[:5] == IDENTITY
    assert "*#13**0##" not in sent
    assert len(handler.last_capability_probe["frames"]) == 28


@pytest.mark.parametrize(
    ("model", "data"),
    [
        ("Generic", {}),
        ("Unknown", {"force": True}),
        ("L4686SDK", {"force": True, "probe_capabilities": True}),
        ("F454", {"probe_capabilities": True}),
        ("F455", {"force": True, "probe_capabilities": True}),
    ],
)
async def test_sweep_matrix_before_energy_queries(hass, model, data, monkeypatch, caplog):
    """Use real gateway profiles and OWNd parsing. Lock down the complete read allowlist."""
    await async_setup_services(hass)
    handler = _gateway(hass, model)
    assert handler.last_capability_probe is None
    profile = handler.profile
    handler.config_entry.runtime_data.platforms["climate"] = {
        "#0": {"central": True},
        "001": {},
        "2#4#01": {},
        "1#1": {},
        "3*#22": {},
        "0": {},
        "102": {},
        "first": {"zone": "07"},
        "second": {"where": "9"},
    }
    handler.send_status_request.side_effect = lambda msg: _written()
    order = MagicMock()
    order.attach_mock(handler.send_status_request, "send_status_request")
    order.attach_mock(handler.send_paced, "send_paced")
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    with (
        patch("custom_components.myhome.services.asyncio.sleep", new=AsyncMock()),
        caplog.at_level(logging.INFO),
    ):
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, data, blocking=True)
    sent = [str(call.args[0]) for call in handler.send_status_request.await_args_list]
    expected = [
        *IDENTITY,
        "*#4*0##",
        "*#4*#0##",
        "*#4*#0#1##",
        "*#4*0#0*20##",
        "*#4*0#1*20##",
        "*#4*0*60##",
        "*#4*7##",
        "*#4*7*0##",
        "*#4*7*11##",
        "*#4*7*12##",
        "*#4*7*13##",
        "*#4*7*14##",
        "*#4*7*19##",
        "*#4*7*20##",
        "*#4*7#1*20##",
        "*#4*7*60##",
        "*#1*0##",
        "*#2*0##",
        "*#5*0##",
        "*#16*0*5##",
        "*#18*51*51##",
        "*#18*71#0*71##",
        "*#22*5#3#0#0*12##",
    ]
    # Right after the paced general sweep, ahead of every energy query: those are only queued,
    # and on an F455 each one nothing answers would hold the checks back for 10 s.
    paced_at = [call[0] for call in order.mock_calls].index("send_paced")
    energy_at = paced_at + len(expected)
    assert sent[paced_at:energy_at] == expected
    assert len(sent) == energy_at + 45
    assert all(query.startswith("*#18*") for query in sent[energy_at:])
    if model in ("F454", "F455"):
        assert sent[2] == "*#13**0##"
    else:
        assert sent[:5] == IDENTITY
        assert "*#13**0##" not in sent
    handler.send_paced.assert_awaited_once()
    assert handler.profile is profile
    assert not handler.config_entry._on_unload  # No callback remains after the probe.
    snapshot = handler.last_capability_probe
    assert list(snapshot["frames"]) == expected
    assert snapshot["sample_zone"] == "7"
    assert snapshot["inferred_hints"]["who4_central_probe_slow"] is False
    for term in ("empty_bus_txack", "bt_termo", "F455", "1.3 to 9 s", "15 ms", "latency_ms"):
        assert term in snapshot["empty_bus_caveat"]
    assert any(
        "Download Diagnostics" in line and "192.0.2.1" not in line for line in caplog.messages
    )


@pytest.mark.parametrize(("latency", "slow"), [(2999.9, False), (3000.0, True), (10000.0, True)])
async def test_central_timeout_still_measures_latency(hass, monkeypatch, latency, slow):
    handler = _gateway(hass)
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    central = _written("_command_timeout", latency=latency)
    handler.send_status_request.side_effect = lambda msg: central if str(msg) == "*#4*#0##" else None
    await probe.async_probe_capabilities(handler)
    assert handler.last_capability_probe["inferred_hints"]["who4_central_probe_slow"] is slow


async def test_probe_wire_outcomes_and_diagnostics(hass, monkeypatch):
    handler = _gateway(hass)
    entry = handler.config_entry
    assert "capability_probe" not in await async_get_config_entry_diagnostics(hass, entry)
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    responses = {
        "*#13**23##": _written("_gateway_nack"),
        "*#13**24##": _written("_gateway_nack"),
        "*#4*0##": _written("_gateway_nack", "_gateway_busy"),
        "*#4*#0##": _written("_gateway_nack", latency=3000.0),
        "*#4*0*60##": _written("_gateway_nack"),
        "*#4*1*60##": _written("_command_timeout"),
        "*#4*1*20##": _written("_gateway_desync"),
        "*#4*0#0*20##": _written("_not_written"),
        "*#4*0#1*20##": _written("_gateway_nack", replies=["*#4*1*20*1##"]),
        "*#4*1*11##": _written(replies=["*#4*1*11*2##", "*#4321##", "*#8765##", "fourth"]),
        "*#18*51*51##": _written("_gateway_nack"),
        "*#18*71#0*71##": None,
        "*#16*0*5##": object(),
        "*#22*5#3#0#0*12##": _written(),
    }
    handler.send_status_request.side_effect = lambda msg: responses.get(str(msg))
    await probe.async_probe_capabilities(handler)
    result = handler.last_capability_probe
    assert result["sample_zone"] == "1"
    assert result["inferred_hints"] == {
        "linux_gateway": False,
        "who4_general_status_accepted": None,
        "who4_humidity_supported": None,
        "who4_zone_dim20_supported": None,
        "who4_actuator_sweep_supported": None,
        "who4_pump_actuator_read_supported": False,
        "who4_fan_read_supported": True,
        "who4_central_probe_slow": True,
        "who18_energy_supported": False,
        "who18_actuator_supported": None,
        "who16_sound_supported": None,
        "who22_sound_supported": True,
    }
    frames = result["frames"]
    assert frames["*#4*0##"]["outcome"] == "busy_nack"
    assert frames["*#4*1*60##"]["outcome"] == "timeout"
    assert frames["*#4*1*20##"]["outcome"] == "desync"
    assert frames["*#4*0#0*20##"]["outcome"] == "not_sent"
    assert frames["*#4*0#1*20##"]["sample_replies"] == ["*#4*1*20*1##"]
    assert frames["*#16*0*5##"]["outcome"] == "not_sent"
    assert frames["*#22*5#3#0#0*12##"]["outcome"] == "ack_empty"
    assert frames["*#4*1*11##"] == {
        "group": "who4_zone",
        "outcome": "ack_replies",
        "latency_ms": 17.3,
        "reply_count": 4,
        "sample_replies": ["*#4*1*11*2##", "*#REDACTED##", "*#REDACTED##"],
    }
    # Recheck credentials at download time without mutating the in-memory snapshot.
    unsafe = ["*#4321##", "*#8765##", "*#13**15*0011223344556677##"]
    frames["*#13**15##"]["sample_replies"] = unsafe
    # An energy total that happens to equal the PIN is no credential.
    frames["*#18*51*51##"]["sample_replies"] = ["*#18*51*51*8765##"]
    exported = (await async_get_config_entry_diagnostics(hass, entry))["capability_probe"]
    assert exported["frames"]["*#18*51*51##"]["sample_replies"] == ["*#18*51*51*8765##"]
    assert exported["inferred_hints"] == result["inferred_hints"]
    assert exported["frames"]["*#13**15##"]["sample_replies"] == ["*#REDACTED##"] * 3
    assert all(value not in json.dumps(exported) for value in unsafe)
    assert frames["*#13**15##"]["sample_replies"] == unsafe


async def test_probe_skips_other_gateways_and_zigbee(hass, monkeypatch):
    handler = _gateway(hass)
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    handler._peek_delegated_target = lambda msg: SimpleNamespace() if msg.who == 4 else None
    handler.send_status_request.side_effect = lambda msg: _written()
    await probe.async_probe_capabilities(handler)
    snapshot = handler.last_capability_probe
    assert snapshot["frames"]["*#4*#0##"]["outcome"] == "not_sent"
    assert snapshot["inferred_hints"]["who4_central_probe_slow"] is None
    assert not any(
        str(call.args[0]).startswith("*#4*") for call in handler.send_status_request.await_args_list
    )
    for zigbee in (MagicMock(_model_key="3578"), MagicMock(is_zigbee_address_family=True)):
        await probe.async_probe_capabilities(zigbee)
        zigbee.send_status_request.assert_not_called()


async def test_probe_timeout_and_failed_futures(hass, monkeypatch):
    handler = _gateway(hass)
    monkeypatch.setattr(probe, "_PROBE_TIMEOUT", 0.01)
    loop = asyncio.get_running_loop()
    hung = loop.create_future()
    cancelled = loop.create_future()
    cancelled.cancel()
    failed = loop.create_future()
    failed.set_exception(OSError())
    handler.send_status_request.side_effect = [hung, cancelled, failed, OSError()]
    for expected, future in (
        ("timeout", hung),
        ("cancelled", cancelled),
        ("not_sent", failed),
        ("not_sent", None),
    ):
        reading, written = await probe._probe_frame(handler, "identity", IDENTITY[0], ())
        assert reading["outcome"] == expected
        assert reading["latency_ms"] >= 0
        assert written is future
    assert hung.cancelled()


@pytest.mark.parametrize(
    ("marks", "outcome"),
    [
        ({"_queued_in_pool": True}, "not_sent"),
        ({"_queued_in_pool": True, "_written_under": None}, "not_sent"),
        ({"_queued_in_pool": True, "_written_under": object()}, "timeout"),
        ({}, "timeout"),
    ],
)
async def test_only_a_written_request_times_out(hass, monkeypatch, marks, outcome):
    """A request withdrawn from the send queue says nothing about the gateway."""
    handler = _gateway(hass)
    monkeypatch.setattr(probe, "_PROBE_TIMEOUT", 0.01)
    hung = asyncio.get_running_loop().create_future()
    for mark, value in marks.items():
        setattr(hung, mark, value)
    handler.send_status_request.return_value = hung
    reading, _ = await probe._probe_frame(handler, "identity", IDENTITY[0], ())
    assert reading["outcome"] == outcome
    assert hung.cancelled()
    assert getattr(hung, "_command_timeout", False) is (outcome == "timeout")


async def test_outer_timeout_after_write_waits_for_who4_recovery(hass, monkeypatch):
    """A written request may still have replies on the bus when the probe gives up."""
    handler = _gateway(hass)
    handler._last_event_frame_at = time.monotonic() + 3600
    pending = asyncio.get_running_loop().create_future()
    pending._queued_in_pool = True
    pending._written_under = object()
    handler.send_status_request.return_value = pending
    monkeypatch.setattr(probe, "_PROBE_TIMEOUT", 0)

    reading, written = await probe._probe_frame(handler, "who4_zone", "*#4*1*0##", ())
    assert reading["outcome"] == "timeout"
    assert written is pending and pending._command_timeout is True
    await probe._let_bus_settle(handler, reading, written, multi_reply=False)
    assert handler._wait_for_bus_quiet.await_count == WHO4_RECOVERY_QUIET_WINDOWS


async def test_real_worker_tells_a_starved_request_from_an_unanswered_one(hass, monkeypatch):
    """The command pool itself sets the marks the outcome is read from."""
    handler = _gateway(hass)
    _use_real_queue(handler)
    monkeypatch.setattr(probe, "_PROBE_TIMEOUT", 0.05)
    received = []

    async def answer(*, message, is_status_request):
        received.append(str(message))
        await asyncio.Event().wait()

    async with _worker(handler, answer):
        reading, _ = await probe._probe_frame(handler, "identity", IDENTITY[0], ())
        assert reading["outcome"] == "timeout"
        # The worker still holds that request, so the next one never leaves the queue.
        reading, _ = await probe._probe_frame(handler, "identity", IDENTITY[1], ())
        assert reading["outcome"] == "not_sent"
        assert received == [IDENTITY[0]]

    # Nor does one that the full queue never lets in.
    handler.send_buffer = FrameScheduler(maxsize=1)
    await handler.send_status_request(OWNCommand.parse("*#1*11##"))
    reading, written = await probe._probe_frame(handler, "identity", IDENTITY[1], ())
    assert (reading["outcome"], written) == ("not_sent", None)


async def test_probe_guard_and_external_cancellation(hass):
    handler = _gateway(hass)
    handler.last_capability_probe = previous = {"completed_at": "previous"}
    written = asyncio.get_running_loop().create_future()
    handler.send_status_request.return_value = written
    task = asyncio.create_task(probe.async_probe_capabilities(handler))
    await asyncio.sleep(0)
    assert handler._capability_probe_in_flight
    await probe.async_probe_capabilities(handler)
    handler.send_status_request.assert_awaited_once()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert written.cancelled()
    assert handler.last_capability_probe is previous
    assert not handler._capability_probe_in_flight


def test_zone_source_priority(hass):
    handler = _gateway(hass)
    entry = handler.config_entry
    hass.config_entries.async_update_entry(entry, options={CONF_STANDALONE_ZONES: ["09"]})
    assert probe._sample_zone(handler) == "9"
    entry.runtime_data.platforms["sensor"] = {
        "1": {"who": "1"},
        "4-99": {"who": "4"},
    }
    assert probe._sample_zone(handler) == "99"


@pytest.mark.parametrize(
    ("general", "queued", "stopping", "waits"),
    [
        (False, True, False, True),
        (True, True, False, False),  # send_paced() has waited for the requests behind them
        (False, False, False, False),  # a double without delivery information
        (False, True, True, False),  # no worker is left to wait for
    ],
)
async def test_probe_follows_the_queued_gateway_queries(
    hass, no_delays, general, queued, stopping, waits
):
    """The sweep waits for the last gateway query when no general request does."""
    await async_setup_services(hass)
    handler = _gateway(hass, "FutureGW999")
    # Stop while pacing. A gateway already stopping at entry skips the entire sweep.
    def finish_general(_frames):
        handler._terminate_listener = stopping

    handler.send_paced.side_effect = finish_general
    last = asyncio.get_running_loop().create_future() if queued else None
    handler.send_status_request.side_effect = lambda msg: _written() if msg.who == 18 else last
    handler._wait_for_write = AsyncMock()
    services = "custom_components.myhome.services"
    with (
        patch(f"{services}._handler_supports_who", return_value=general),
        patch(f"{services}.async_probe_capabilities", new=AsyncMock()) as run,
    ):
        steps = MagicMock()
        steps.attach_mock(handler._wait_for_write, "wait")
        steps.attach_mock(run, "probe")
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    assert bool(handler.send_paced.await_args.args[0]) is general
    assert steps.mock_calls == [call.wait(last, ANY)] * waits + [call.probe(handler)]
    if waits:
        assert str(handler._wait_for_write.await_args.args[1]) == IDENTITY[-1]
    assert len(_sent(handler)) == len(IDENTITY) + (45 if general else 0)


async def test_probe_finds_the_real_queue_empty(hass, no_delays):
    """Every gateway query is answered before the first probe is queued."""
    await async_setup_services(hass)
    handler = _gateway(hass, "FutureGW999")
    _use_real_queue(handler)
    answered = []

    async def answer(*, message, is_status_request):
        turn = asyncio.Event()
        asyncio.get_running_loop().call_soon(turn.set)
        await turn.wait()
        answered.append(str(message))
        return True

    async def probe_capabilities(_handler):
        answered.append("probe")

    services = "custom_components.myhome.services"
    with (
        patch(f"{services}._handler_supports_who", return_value=False),
        patch(f"{services}.async_probe_capabilities", new=probe_capabilities),
    ):
        async with _worker(handler, answer):
            await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    assert answered == [*IDENTITY, "probe"]


async def _sweep_until_probing(hass, handler):
    """Call sweep_bus and return once the first probe of ``handler`` waits for its answer."""
    probing = asyncio.Event()
    unanswered = asyncio.get_running_loop().create_future()

    def answer(_msg):
        if not handler._capability_probe_in_flight:
            return None
        probing.set()
        return unanswered

    handler.send_status_request.side_effect = answer
    sweep = asyncio.create_task(
        hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    )
    await probing.wait()
    assert handler.sweep_active
    assert len(handler.config_entry._on_unload) == 1
    return sweep, unanswered


async def test_unload_stops_the_probe_and_not_the_service_call(hass, no_delays, caplog):
    """The caller gets its answer, and the sweep goes on with the next gateway."""
    await async_setup_services(hass)
    leaving = _gateway(hass, "FutureGW999")
    staying = _gateway(hass, "F454", mac="00:03:50:00:00:02")
    leaving.last_capability_probe = previous = {"completed_at": "previous"}
    entry = leaving.config_entry
    entry.mock_state(hass, ConfigEntryState.LOADED)
    with (
        patch.object(hass.config_entries, "async_unload_platforms", return_value=True),
        caplog.at_level(logging.INFO),
    ):
        sweep, unanswered = await _sweep_until_probing(hass, leaving)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await sweep
    assert unanswered.cancelled()
    assert _sent(leaving) == [*IDENTITY, IDENTITY[0]]  # no further probe, no energy query
    assert leaving.last_capability_probe is previous
    assert not leaving._capability_probe_in_flight
    assert not leaving.sweep_active
    assert entry._on_unload == []
    assert any("sweep stopped" in line and "192.0.2.1" not in line for line in caplog.messages)
    staying.send_paced.assert_awaited_once()


async def test_full_queue_shutdown_stops_only_one_gateway(hass, no_delays):
    """Shutdown wakes a blocked put before the entry's unload callbacks run."""
    await async_setup_services(hass)
    leaving = _gateway(hass)
    staying = _gateway(hass, "F454", mac="00:03:50:00:00:02")
    leaving.last_capability_probe = previous = {"completed_at": "previous"}
    queue = leaving.send_buffer = FrameScheduler(maxsize=1)
    queue.put_nowait(None)

    async def send(msg):
        if not leaving._capability_probe_in_flight:
            return None
        asyncio.get_running_loop().call_soon(queue.shutdown, True)
        return await leaving._send_status_request(msg)

    leaving.send_status_request.side_effect = send
    with patch.object(probe, "_let_bus_settle", wraps=probe._let_bus_settle) as settle:
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    settle.assert_awaited_once()
    _, reading, written = settle.await_args.args
    assert (reading["outcome"], written) == ("not_sent", None)
    assert probe._is_handler_stopping(leaving)
    assert _sent(leaving) == [*IDENTITY, IDENTITY[0]]
    assert leaving.last_capability_probe is previous
    staying.send_paced.assert_awaited_once()


async def test_already_finished_probe_skips_unload_registration(hass, no_delays):
    """An eager probe returns immediately without adding a second unload callback."""
    await async_setup_services(hass)
    handler = _gateway(hass)
    handler._capability_probe_in_flight = True
    with patch.object(
        MockConfigEntry, "async_on_unload", wraps=handler.config_entry.async_on_unload
    ) as register:
        await hass.services.async_call(DOMAIN, SERVICE_SWEEP_BUS, {}, blocking=True)
    # Only the unified _sweep_in_flight unload callback was registered, and cleaned up.
    assert register.call_count == 1
    assert handler.config_entry._on_unload == []
    assert _sent(handler)[:5] == IDENTITY


async def test_cancelled_service_call_stops_the_probe(hass, no_delays):
    """A script that is stopped still takes the probe with it."""
    await async_setup_services(hass)
    handler = _gateway(hass, "FutureGW999")
    sweep, unanswered = await _sweep_until_probing(hass, handler)
    sweep.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sweep
    assert unanswered.cancelled()
    assert _sent(handler) == [*IDENTITY, IDENTITY[0]]
    assert handler.last_capability_probe is None
    assert not handler._capability_probe_in_flight
    assert not handler.sweep_active
    assert handler.config_entry._on_unload == []


async def test_who4_turn_excludes_lock_and_pacing_from_probe_timeout(hass, monkeypatch):
    """Simulate a gateway that paces direct WHO 4 calls inline unless the caller owns the wire."""
    handler = _gateway(hass)
    handler.sending_workers = [asyncio.current_task()]
    handler._who4_wire_owner = None
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    monkeypatch.setattr(probe, "_PROBE_TIMEOUT", 0.05)
    ack = _written(replies=["*#4*1*0*0210##"], latency=None)
    timeout = _written("_command_timeout", latency=10000.0)
    responses = {"*#4*#0##": ack, "*#4*1*0##": timeout}
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(probe, "time", SimpleNamespace(monotonic=lambda: clock.now))
    turns = []

    @contextlib.asynccontextmanager
    async def read_turn(target):
        assert target is handler and target._who4_wire_owner is None
        clock.now += 16  # Time spent waiting for a previous reader.
        target._who4_wire_owner = asyncio.current_task()
        try:
            yield target
        finally:
            target._who4_wire_owner = None

    async def slow_pacing(_written, _msg):
        await asyncio.Event().wait()  # The probe deadline would expire before pacing finishes.

    async def send(msg):
        if msg.who != 4:
            assert handler._who4_wire_owner is None
            return None
        turns.append(str(msg))
        clock.now += 0.25
        written = responses.get(str(msg))
        if handler._who4_wire_owner is not asyncio.current_task() and handler.sending_workers:
            async with read_turn(handler):
                await handler.pace_startup_status_write(written, msg)
        return written

    def quiet(_since):
        assert handler._who4_wire_owner is asyncio.current_task()
        clock.now += 16

    def recover(_written):
        assert handler._who4_wire_owner is asyncio.current_task()

    monkeypatch.setattr(gateway, "who4_read_turn", read_turn, raising=False)
    handler.pace_startup_status_write = AsyncMock(side_effect=slow_pacing)
    handler.send_status_request.side_effect = send
    handler._wait_for_bus_quiet.side_effect = quiet
    handler._wait_for_who4_recovery = AsyncMock(side_effect=recover)
    await probe.async_probe_capabilities(handler)
    frames = handler.last_capability_probe["frames"]
    assert frames["*#4*#0##"]["outcome"] == "ack_replies"
    assert frames["*#4*#0##"]["reply_count"] == 1
    assert frames["*#4*#0##"]["latency_ms"] == 250.0
    assert frames["*#4*1*0##"]["outcome"] == "timeout"
    assert turns == [frame for frame in frames if frame.startswith("*#4*")]
    handler.pace_startup_status_write.assert_not_awaited()
    handler._wait_for_bus_quiet.assert_awaited_once()
    assert handler._wait_for_who4_recovery.await_args_list == [call(ack), call(timeout)]
    assert handler._who4_wire_owner is None


@pytest.mark.parametrize("mode", ["delegated", "failover"])
async def test_who4_turn_skips_delegated_and_failover_without_side_effects(
    hass, monkeypatch, caplog, mode
):
    """Delegated and warm-standby WHO 4 probes never enter who4_read_turn or trigger failover."""
    pri_mac = "00:03:50:aa:bb:01"
    peer_mac = "00:03:50:aa:bb:02"
    _, primary = _create_mock_gateway(
        hass, pri_mac, topology=TOPOLOGY_SHARED, role=ROLE_PRIMARY
    )
    if mode == "delegated":
        _, peer = _create_mock_gateway(
            hass,
            peer_mac,
            topology=TOPOLOGY_SHARED,
            role=ROLE_SECONDARY,
            primary_gateway=pri_mac,
            delegated_whos=[4],
        )
        primary.is_connected = True
    else:
        _, peer = _create_mock_gateway(
            hass,
            peer_mac,
            topology=TOPOLOGY_SHARED,
            role=ROLE_STANDBY,
            primary_gateway=pri_mac,
        )
        primary.is_connected = False
        primary._setup_at -= 2 * AVAILABILITY_GRACE
    peer.is_connected = peer._available = True
    primary.send_status_request = AsyncMock(side_effect=lambda _msg: _written())
    primary._wait_for_bus_quiet = AsyncMock()
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)

    turn_calls: list[MyHOMEGatewayHandler] = []
    probe_cmd = OWNCommand.parse("*#4*0#0*20##")

    @contextlib.asynccontextmanager
    async def read_turn(target):
        turn_calls.append(target)
        # Mirror #1125's who4_read_turn -> who4_session -> _who4_target side effects.
        _ = target._delegated_target(probe_cmd) or target._failover_target(probe_cmd) or target
        yield target

    monkeypatch.setattr(gateway, "who4_read_turn", read_turn, raising=False)
    with (
        patch.object(primary, "_evaluate_failover", wraps=primary._evaluate_failover) as evaluate,
        caplog.at_level(logging.DEBUG),
    ):
        await probe.async_probe_capabilities(primary)

    assert turn_calls == []
    evaluate.assert_not_called()
    failover_issue = f"{ISSUE_GATEWAY_FAILOVER}_{pri_mac.replace(':', '')}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, failover_issue) is None
    assert not any(
        "sending `" in rec.message and "gateway" in rec.message for rec in caplog.records
    )
    frames = primary.last_capability_probe["frames"]
    who4_frames = [f for f in frames if f.startswith("*#4*")]
    assert len(who4_frames) == 16
    assert all(frames[f]["outcome"] == "not_sent" for f in who4_frames)
    assert not any(frame.startswith("*#4*") for frame in _sent(primary))


async def test_who4_turn_handles_topology_change_and_stop_during_wait(hass, monkeypatch):
    """Re-check target and stopping state after awaiting who4_read_turn."""
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)

    # 1. Topology delegates WHO 4 while waiting for the turn: inner guard skips send.
    handler = _gateway(hass)
    handler.send_status_request.side_effect = lambda _msg: _written()
    delegated = False

    @contextlib.asynccontextmanager
    async def delegate_during_wait(target):
        nonlocal delegated
        delegated = True
        target._peek_delegated_target = lambda msg: SimpleNamespace() if msg.who == 4 else None
        yield target

    monkeypatch.setattr(gateway, "who4_read_turn", delegate_during_wait, raising=False)
    await probe.async_probe_capabilities(handler)
    assert delegated is True
    assert not any(frame.startswith("*#4*") for frame in _sent(handler))
    assert handler.last_capability_probe["frames"]["*#4*0##"]["outcome"] == "not_sent"

    # 2. Handler stops while waiting for the turn: abort before probing the frame.
    stopping_handler = _gateway(hass, mac="00:03:50:00:00:09")
    stopping_handler.send_status_request.side_effect = lambda _msg: _written()

    @contextlib.asynccontextmanager
    async def stop_during_wait(target):
        target._terminate_listener = True
        yield target

    monkeypatch.setattr(gateway, "who4_read_turn", stop_during_wait, raising=False)
    await probe.async_probe_capabilities(stopping_handler)
    assert _sent(stopping_handler) == IDENTITY
    assert stopping_handler.last_capability_probe is None


async def test_probe_is_paced_like_a_sweep(hass, monkeypatch):
    """One sweep around it all, and a quiet bus after every request with several replies."""
    handler = _gateway(hass)
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    steps, expected, futures = [], [], {}

    def record(step):
        assert handler.sweep_active
        steps.append(step)

    def answer(msg):
        record(str(msg))
        futures[str(msg)] = _written()
        return futures[str(msg)]

    handler.send_status_request.side_effect = answer
    handler._wait_for_bus_quiet.side_effect = lambda since: record("quiet")
    handler._wait_for_who4_recovery = AsyncMock(side_effect=record)
    handler._end_sweep = MagicMock(wraps=handler._end_sweep)
    handler._sweep_epoch = 7
    await probe.async_probe_capabilities(handler)
    for frame in handler.last_capability_probe["frames"]:
        expected += [frame, *["quiet"] * (frame in MULTI_REPLY)]
        if frame.startswith("*#4*"):
            expected.append(futures[frame])
    assert steps == expected
    assert steps.count("quiet") == len(MULTI_REPLY)
    handler._end_sweep.assert_called_once_with(7)
    assert not handler.sweep_active


@pytest.mark.parametrize("latency", [None, True, False])
async def test_pacing_stays_out_of_the_latency(hass, monkeypatch, latency):
    """The quiet wait comes after the reading, also where the worker measured no latency."""
    handler = _gateway(hass)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    monkeypatch.setattr(probe, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def answer(_msg):
        clock.now += 0.25
        return _written(latency=latency)

    def quiet(since):
        assert since == clock.now
        clock.now += 15

    handler.send_status_request.side_effect = answer
    handler._wait_for_bus_quiet.side_effect = quiet
    await probe.async_probe_capabilities(handler)
    readings = handler.last_capability_probe["frames"].values()
    assert {reading["latency_ms"] for reading in readings} == {250.0}
    assert handler._wait_for_bus_quiet.await_count == len(MULTI_REPLY)


@pytest.mark.parametrize(
    ("group", "flags", "multi_reply", "waits"),
    [
        # A zone read that got no answer lets the sweep on the bus finish (#886).
        ("who4_zone", ("_command_timeout",), False, WHO4_RECOVERY_QUIET_WINDOWS),
        ("who4_central", ("_gateway_desync",), True, 1 + WHO4_RECOVERY_QUIET_WINDOWS),
        ("who4_zone", ("_gateway_nack",), False, 0),
        ("who4_zone", (), False, 0),
        ("subsystems", ("_command_timeout",), False, 0),
        ("subsystems", ("_gateway_nack",), True, 1),
        # Not written, or lost with its session: no reply is on its way.
        ("who4_central", ("_not_written",), True, 0),
        ("who4_central", ("_session_lost",), True, 0),
    ],
)
async def test_what_the_next_probe_waits_for(hass, group, flags, multi_reply, waits):
    """The waits by outcome, while event frames arrive all the time."""
    handler = _gateway(hass)
    handler._last_event_frame_at = time.monotonic() + 3600
    handler.send_status_request.return_value = _written(*flags)
    reading, written = await probe._probe_frame(handler, group, "*#4*1*0##", ())
    await probe._let_bus_settle(handler, reading, written, multi_reply=multi_reply)
    assert handler._wait_for_bus_quiet.await_count == waits


async def test_probe_on_a_handler_without_sweep_support():
    """A double without the sweep and pacing helpers is still probed."""
    handler = SimpleNamespace(
        _model_key="F454", send_status_request=AsyncMock(side_effect=lambda msg: _written())
    )
    with patch.object(probe, "_PROBE_DELAY", 0):
        await probe.async_probe_capabilities(handler)
    assert len(handler.last_capability_probe["frames"]) == 28
    assert handler._capability_probe_in_flight is False


def _stop(handler, flag):
    target = handler._command_pool if flag == "_terminate_sender" else handler
    setattr(target, flag, True)


@pytest.mark.parametrize("flag", ["_terminate_listener", "_auth_refused", "_terminate_sender"])
@pytest.mark.parametrize("requests", [0, 1, 6, 28])
async def test_probe_ends_with_the_gateway_handler(hass, monkeypatch, flag, requests):
    """Wherever it stops, it queues nothing more and keeps the previous snapshot."""
    handler = _gateway(hass)
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    handler.last_capability_probe = previous = {"completed_at": "previous"}

    def answer(_msg):
        if handler.send_status_request.await_count == requests:
            _stop(handler, flag)
        return _written()

    handler.send_status_request.side_effect = answer
    if not requests:
        _stop(handler, flag)
    await probe.async_probe_capabilities(handler)
    sent = _sent(handler)
    assert len(sent) == requests
    # The 6th and the 28th request have several replies, but nobody is left to wait for them.
    quiet_waits = sum(frame in MULTI_REPLY for frame in sent[:-1])
    assert handler._wait_for_bus_quiet.await_count == quiet_waits
    assert handler.last_capability_probe is previous
    assert not handler._capability_probe_in_flight
    assert not handler.sweep_active


async def test_probe_ends_after_a_quiet_wait_the_handler_did_not_survive(hass, monkeypatch):
    """The check comes after the wait, which can take 15 s."""
    handler = _gateway(hass)
    monkeypatch.setattr(probe, "_PROBE_DELAY", 0)
    handler.send_status_request.side_effect = lambda msg: _written()
    handler._wait_for_bus_quiet.side_effect = lambda since: _stop(handler, "_terminate_listener")
    await probe.async_probe_capabilities(handler)
    assert _sent(handler) == [*IDENTITY, "*#4*0##"]
    assert handler.last_capability_probe is None


@pytest.mark.parametrize("reason", ["connection_refused", "negotiation_refused"])
async def test_probe_skips_gateway_after_all_workers_exit(hass, reason):
    """A refused connection leaves an open queue that nobody will drain."""
    handler = _gateway(hass)
    handler.last_capability_probe = previous = {"completed_at": "previous"}
    handler._event_session_ready.set()
    session = MagicMock(
        connect=AsyncMock(return_value={"Success": False, "Message": reason}), close=AsyncMock()
    )
    with patch("custom_components.myhome.gateway.OWNCommandSession", return_value=session):
        handler.sending_workers = [asyncio.create_task(handler.sending_loop(i)) for i in range(2)]
        await asyncio.gather(*handler.sending_workers)

    assert probe._is_handler_stopping(handler)
    async with asyncio.timeout(0):
        await probe.async_probe_capabilities(handler)
    handler.send_status_request.assert_not_awaited()
    assert handler.last_capability_probe is previous
    for other in (asyncio.current_task(), MagicMock()):
        assert not probe._is_handler_stopping(
            SimpleNamespace(sending_workers=[*handler.sending_workers, other])
        )


@pytest.mark.parametrize("refused", [False, True])
async def test_closed_queue_gets_no_more_probes(hass, refused):
    """Unload and a refused password both drop the queued probe and end every worker."""
    handler = _gateway(hass)
    _use_real_queue(handler)
    handler.last_capability_probe = previous = {"completed_at": "previous"}
    running = asyncio.create_task(probe.async_probe_capabilities(handler))
    await asyncio.sleep(0)
    assert handler.send_buffer.qsize() == 1
    if refused:
        with patch.object(MockConfigEntry, "async_start_reauth") as reauth:
            handler._on_auth_refused("password_error", "command")
        reauth.assert_called_once()
    else:
        await handler.close_listener()
    # Each request still queued now would wait _PROBE_TIMEOUT for a worker.
    await asyncio.wait_for(running, timeout=1)
    assert [item for item in handler.send_buffer._queue if item is not None] == []
    assert handler.last_capability_probe is previous
    assert not handler._capability_probe_in_flight
    assert not handler.sweep_active


@pytest.mark.parametrize(
    ("reply", "secret", "expected"),
    [
        # Digits that happen to match a credential are telemetry.
        ("*#1013**1*0*0*0*0##", "1013", None),
        ("*#4*1*14*0200*3##", "0200", None),
        ("*#4*1*0*0210##", "0210", None),
        ("*#13**15*2##", "15", None),
        # Signed receive-only frames (WHO 8 PE-underflow & WHO 2 DIM 10) stay intact even when digits match a PIN.
        ("*8*9#1#2*2-4000##", "4000", None),
        ("*8*9#1#2*2-4000#2##", "4000", None),
        ("*8*1#1#2#2-4000*10##", "4000", None),
        ("*#2*12*10*10*-4000*001*0##", "4000", None),
        # Single-field, unrelated-WHO, and WHO 98 dashed secrets and 6-octet MACs must still be redacted.
        ("*#1234-5678##", "1234-5678", REDACTED),
        ("*1234-5678##", "1234-5678", REDACTED),
        ("*1*1234-5678*0##", "1234-5678", REDACTED),
        ("*2*1234-5678*0##", "1234-5678", REDACTED),
        ("*98*1234-5678*0##", "1234-5678", REDACTED),
        ("*98*1234-5678*0##", "", REDACTED),
        ("*098*1234-5678*0##", "", REDACTED),
        ("*00-03-50-11-22-33##", "", REDACTED),
        ("*00-03-50-11-22-33##", "00-03-50-11-22-33", REDACTED),
        ("*1*00-03-50-11-22-33*11##", "4000", REDACTED),
        ("*8*00-03-50-11-22-33*11##", "4000", REDACTED),
        ("00:03:50:11:22:33", "", REDACTED),
        # Where a credential can stand, scrub_bus_frame removes it.
        ("*#4321##", "4321", REDACTED),
        ("*#DEADBEEF##", "deadbeef", REDACTED),
        ("*5*9#1013*0##", "1013", "*5*9#0*0##"),
        # Any other text is searched for it, unless it is too short to tell.
        ("refused DEADBEEF", "deadbeef", REDACTED),
        ("refused deadbeef", "DEADBEEF", REDACTED),
        ("pin=1013", "1013", REDACTED),
        ("15 replies", "15", None),
        ("abc replies", "ABC", None),
        # A ZigBee address identifies the plant, in a frame and out of it.
        ("*#13**15*0011223344556677##", "", REDACTED),
        ("00:12:4B:00:01:02:03:04", "", REDACTED),
    ],
)
def test_scrub_keeps_telemetry_and_drops_credentials(reply, secret, expected):
    """The trace recorder's contract: trust the frame grammar, search everything else."""
    secrets = (secret,) if secret else ()
    assert probe.scrub_probe_reply(reply, secrets) == (reply if expected is None else expected)


def test_scrub_probe_reply_redos_guard():
    """Malformed repeated signed-field replies stay linear-time and still redact embedded secrets."""
    adversarial = (
        "*1" + "*-1111111111" * 12 + "x##",
        "*8" + "*-1111111111" * 12 + "x##",
        "*#2" + "*-1111111111" * 12 + "x##",
    )

    def _run_batch() -> float:
        started = time.process_time()
        for payload in adversarial:
            assert probe.scrub_probe_reply(payload, ("1111111111",)) == REDACTED
        return time.process_time() - started

    elapsed = _run_batch()
    if elapsed >= 0.1:
        elapsed = min(elapsed, _run_batch(), _run_batch())
    assert elapsed < 0.1, f"scrub_probe_reply took {elapsed:.3f}s CPU on adversarial inputs"
