"""Read-only gateway fingerprinting, wire outcomes and diagnostics privacy."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from OWNd.connection import COMMAND_TIMEOUT
from OWNd.profiles import GenericGatewayProfile, get_gateway_profile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import capability_probe as probe
from custom_components.myhome.const import CONF_STANDALONE_ZONES, DOMAIN
from custom_components.myhome.diagnostics import async_get_config_entry_diagnostics
from custom_components.myhome.gateway import STATUS_TIMEOUT_BACKOFF, MyHOMEGatewayHandler
from custom_components.myhome.services import (
    SERVICE_SWEEP_BUS,
    SWEEP_BUS_SCHEMA,
    async_setup_services,
)
from tests.conftest import attach_runtime

MAC = "00:03:50:00:00:01"
IDENTITY = ["*#13**15##", "*#13**16##", "*#13**23##", "*#13**24##", "*#1013**1##"]


def _gateway(hass, model="Generic"):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: MAC,
            CONF_HOST: "192.0.2.1",
            CONF_PORT: 20000,
            CONF_NAME: model,
            CONF_PASSWORD: "4321",
            "pin": 8765,
        },
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    attach_runtime(hass, entry, MAC, handler)
    handler.send_paced = AsyncMock()
    handler.send_status_request = AsyncMock(return_value=None)
    return handler


def _written(*flags, replies=True, latency=17.3):
    written = asyncio.get_running_loop().create_future()
    written._cmd_latency_ms = latency
    written._collected_responses = replies
    if flags:
        for flag in flags:
            setattr(written, flag, True)
        written.cancel()
    else:
        written.set_result(1.0)
    return written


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
    for model in ("F454", "3578", "L4686SDK", "3559", "088230"):
        assert not probe._is_unknown_gateway_profile(
            SimpleNamespace(_model_key=model, profile=None)
        )
    assert not probe._is_unknown_gateway_profile(
        SimpleNamespace(_model_key="", profile=None, is_zigbee_address_family=True)
    )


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
    snapshot = handler.last_capability_probe
    assert list(snapshot["frames"]) == expected
    assert snapshot["sample_zone"] == "7"
    assert snapshot["inferred_hints"]["who4_central_probe_slow"] is False
    assert "empty_bus_txack" in snapshot["empty_bus_caveat"]
    assert any(
        "Download Diagnostics" in line and "192.0.2.1" not in line for line in caplog.messages
    )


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
        "who4_sub_actuator_sweep_supported": False,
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
    exported = (await async_get_config_entry_diagnostics(hass, entry))["capability_probe"]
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
    for expected in ("timeout", "cancelled", "not_sent", "not_sent"):
        reading = await probe._probe_frame(handler, "identity", IDENTITY[0], ())
        assert reading["outcome"] == expected
        assert reading["latency_ms"] >= 0
    assert hung.cancelled()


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
