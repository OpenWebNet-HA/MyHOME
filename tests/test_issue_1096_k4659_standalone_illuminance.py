"""Trace verification and regression tests for #1096: BTicino F461 (2.0.11) + K4659 Stand-alone illuminance.

Fixture: tests/fixtures/traces/issue_1096/f461_k4659_standalone_where41_if02.json
Contributed by @lyubomirtraykov on https://github.com/OpenWebNet-HA/MyHOME/issues/1096.

In Stand-alone daylight & presence mode (here at WHERE 41#4#02 behind F422 interface 02):
- The K4659 never pushes unsolicited WHO=1 DIMENSION 6 (illuminance) frames.
- Point-to-point queries ``*#1*41#4#02*6##`` are answered ~162-170 ms later on the event
  session with an anonymous ``*#1*00#4#02*6*253##`` frame (address byte ``0x00`` behind
  F422 interface ``02``), while the command session returns NACK (``*#*0##``) after ~2 s.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import (
    MESSAGE_TYPE_ILLUMINANCE,
    OWNCommand,
    OWNEvent,
    OWNLightingCommand,
    OWNLightingEvent,
    OWNMessage,
)

from custom_components.myhome.binary_sensor import async_setup_entry as setup_binary_sensor
from custom_components.myhome.bus_monitor import BusMonitor
from custom_components.myhome.const import CONF_PLATFORMS, DOMAIN
from custom_components.myhome.gateway import (
    ILLUMINANCE_REQUEST_REFUSED,
    MyHOMEGatewayHandler,
    _resolve_model_key,
)
from custom_components.myhome.gateway_sessions import CommandWorkerPool
from custom_components.myhome.sensor import (
    ILLUMINANCE_PUSH_FRESH,
    SCAN_INTERVAL,
    MyHOMEGatewayDiagnosticSensor,
    MyHOMEIlluminanceSensor,
)
from custom_components.myhome.sensor import (
    async_setup_entry as _raw_setup_sensor,
)
from custom_components.myhome.typing_compat import device_info_to_dict
from custom_components.myhome.validate import sensor_schema
from custom_components.myhome.where_grammar import message_is_broadcast_where
from tests.conftest import attach_runtime

TRACE_PATH = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "traces"
    / "issue_1096"
    / "f461_k4659_standalone_where41_if02.json"
)
MAC = "00:03:50:aa:10:96"


async def setup_sensor(hass, entry, add_entities):
    """Wrap sensor setup while excluding gateway-level diagnostic sensors from WHO 1 assertions."""
    return await _raw_setup_sensor(
        hass,
        entry,
        lambda ents: add_entities(
            [e for e in ents if not isinstance(e, MyHOMEGatewayDiagnosticSensor)]
        ),
    )


def _load_trace() -> dict:
    return json.loads(TRACE_PATH.read_text(encoding="utf-8"))


def _registry(*entries: tuple[str, str, str | None]) -> list[MagicMock]:
    out: list[MagicMock] = []
    for domain, unique_id, dev_class in entries:
        e = MagicMock()
        e.domain = domain
        e.unique_id = unique_id
        e.original_device_class = dev_class
        e.entity_id = f"{domain}.{unique_id.replace('-', '_').replace('#', '_').replace(':', '_')}"
        e.has_entity_name = True
        e.name = None
        e.device_id = None
        out.append(e)
    return out


def _make_pool_gateway(hass):
    gw = MagicMock()
    gw.hass = hass
    gw.mac = MAC
    gw.log_id = "[F461]"
    gw.device_registry_id = None
    gw.availability_signal = f"myhome_avail_{MAC}"
    gw.is_connected = True
    gw.event_connections = 1
    gw.sweep_active = False
    gw.initial_discovery_pending = False
    gw.bus_monitor = BusMonitor()
    gw.command_session_idle_timeout = 5.0
    gw.gateway = MagicMock()
    gw.gateway.profile.max_queue_size = 250
    gw.gateway.profile.command_queue_delay = 0
    gw.config_entry = None
    gw.illuminance_request_refused = False
    gw._who1_target = MagicMock(return_value=gw)
    event_ready = asyncio.Event()
    event_ready.set()
    pool = CommandWorkerPool(gw, event_session_ready=event_ready)
    gw._command_pool = pool
    gw.send_status_request = pool.send_status_request
    gw.claim_in_flight_dimension_where = pool.claim_in_flight_dimension_where
    return gw, pool


def test_issue_1096_trace_fixture_schema_and_timings() -> None:
    """Verify the #1096 F461 + K4659 trace parses cleanly and pins anonymous 00#4#02 timings."""
    assert TRACE_PATH.is_file()
    data = _load_trace()

    assert data["gateway"]["model"] == "F461"
    assert data["gateway"]["firmware"] == "2.0.11"
    assert data["gateway"]["command_worker_count"] == 1
    assert data["plant"]["standalone_sensor"]["model"] == "K4659"
    assert data["plant"]["standalone_sensor"]["where"] == "41#4#02"
    assert data["plant"]["standalone_sensor"]["anonymous_reply_where"] == "00#4#02"
    assert data["plant"]["standalone_sensor"]["reported_lux"] == 253

    frames = data["frames"]
    assert len(frames) == 111

    for entry in frames:
        raw = entry["raw"]
        parsed = OWNCommand.parse(raw) if entry["direction"] == "tx" else OWNMessage.parse(raw)
        assert parsed is not None, f"Failed to parse {entry['direction']} frame: {raw}"
        assert isinstance(parsed, (OWNLightingCommand, OWNLightingEvent))

    # All three manual *#1*41#4#02*6## queries are answered ~162-170 ms later with *#1*00#4#02*6*253##.
    tx_41 = [i for i, f in enumerate(frames) if f["direction"] == "tx" and f["raw"] == "*#1*41#4#02*6##"]
    rx_00 = [i for i, f in enumerate(frames) if f["direction"] == "rx" and f["raw"] == "*#1*00#4#02*6*253##"]
    assert len(tx_41) == 3
    assert len(rx_00) == 3
    for q_idx, r_idx in zip(tx_41, rx_00, strict=True):
        assert r_idx == q_idx + 1
        delta_s = frames[r_idx]["t"] - frames[q_idx]["t"]
        assert 0.15 <= delta_s <= 0.20
        ev = OWNEvent.parse(frames[r_idx]["raw"])
        assert ev.message_type == MESSAGE_TYPE_ILLUMINANCE
        assert ev.illuminance == 253
        assert ev.where == "00"
        assert getattr(ev, "interface", None) == "02"

    # Zero unsolicited DIMENSION 6 frames carry 41#4#02.
    assert not any(f["direction"] == "rx" and "41#4#02" in f["raw"] for f in frames)

    # Scenarios-mode 1001 pushes every ~311-312 s, well inside ILLUMINANCE_PUSH_FRESH (900 s).
    pushes_1001 = [f["t"] for f in frames if f["direction"] == "rx" and f["raw"].startswith("*#1*1001*6*")]
    assert len(pushes_1001) == 4
    deltas = [pushes_1001[i] - pushes_1001[i - 1] for i in range(2, len(pushes_1001))]
    assert all(300.0 <= d <= 320.0 for d in deltas)
    assert ILLUMINANCE_PUSH_FRESH > max(deltas) + SCAN_INTERVAL.total_seconds()


@pytest.mark.asyncio
async def test_restored_motion_sensor_probes_dim6_and_discovers_standalone_illuminance(hass) -> None:
    """Upgrading from 2.0.4 with a restored 41#4#02 motion sensor discovers and polls its illuminance."""
    gw, pool = _make_pool_gateway(hass)
    entries = _registry(("binary_sensor", f"{MAC}-41#4#02-motion", "motion"))
    hass.data.setdefault(DOMAIN, {})[MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"sensor": {}},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": MAC}
    config_entry.options = {}
    config_entry.entry_id = "entry_1096_restore"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    lux_replies = iter(["*#1*00#4#02*6*253##", "*#1*00#4#02*6*420##"])

    async def fake_command_send(message, is_status_request=False):
        if str(message) == "*#1*41#4#02*6##":
            reply = next(lux_replies, None)
            if reply is not None:
                await asyncio.sleep(0)
                async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(reply))
                await asyncio.sleep(0)
        # Command session NACKs after ~2 s because reply had WHERE=00#4#02.
        fake_session.last_error = MagicMock(reason="nack", responses=None)
        return None

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.send = AsyncMock(side_effect=fake_command_send)
    fake_session.last_error = None

    added_sensors: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        attach_runtime(hass, config_entry)
        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            await setup_sensor(hass, config_entry, added_sensors.extend)
            await hass.async_block_till_done()
            await pool.send_buffer.join()
            await hass.async_block_till_done()

            assert len(added_sensors) == 1
            lux = added_sensors[0]
            assert isinstance(lux, MyHOMEIlluminanceSensor)
            assert lux._where == "41#4#02"
            assert lux.unique_id == f"{MAC}-41#4#02-illuminance"
            assert lux.native_value == 253
            assert lux._poll_on_add is False
            assert lux.should_poll is True
            assert lux.extra_state_attributes == {"A": "4", "PL": "1", "Int": "02"}
            # Shares the same HA Device identifier as the motion binary_sensor at 41#4#02.
            dev_info = device_info_to_dict(lux.device_info)
            assert (DOMAIN, f"{MAC}-1-41#4#02") in dev_info["identifiers"]

            # Next periodic 5-min poll refreshes lux to 420 despite command-session NACK.
            lux.hass = hass
            lux.entity_id = "sensor.illuminance_41i02"
            lux.async_schedule_update_ha_state = MagicMock()
            await lux.async_update()
            await pool.send_buffer.join()
            await hass.async_block_till_done()
            assert lux.native_value == 420
            assert lux._fallback_read_refused is False
        finally:
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)

    assert [str(c.kwargs["message"]) for c in fake_session.send.call_args_list] == [
        "*#1*41#4#02*6##",
        "*#1*41#4#02*6##",
    ]
    assert [s._where for s in added_sensors] == ["41#4#02"]


@pytest.mark.asyncio
async def test_dynamically_discovered_motion_sensor_triggers_dim6_probe_and_discovers_illuminance(hass) -> None:
    """Live motion on 41#4#02 discovers motion sensor, probes DIM 5/7/6, and discovers illuminance."""
    gw, pool = _make_pool_gateway(hass)
    hass.data.setdefault(DOMAIN, {})[MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"binary_sensor": {}, "sensor": {}},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": MAC}
    config_entry.options = {}
    config_entry.entry_id = "entry_1096_dynamic"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    replies_for_request = {
        "*#1*41#4#02*5##": "*#1*00#4#02*5*2##",
        "*#1*41#4#02*7##": "*#1*00#4#02*7*0*10*0##",
        "*#1*41#4#02*6##": "*#1*00#4#02*6*253##",
    }

    async def fake_command_send(message, is_status_request=False):
        reply = replies_for_request.get(str(message))
        if reply is not None:
            await asyncio.sleep(0)
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(reply))
            await asyncio.sleep(0)
        return None

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.send = AsyncMock(side_effect=fake_command_send)

    added_bs: list = []
    added_sensors: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=[]),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=[]),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        attach_runtime(hass, config_entry)
        await setup_binary_sensor(hass, config_entry, added_bs.extend)
        await setup_sensor(hass, config_entry, added_sensors.extend)

        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*34*41#4#02##"))
            await hass.async_block_till_done()
            assert len(added_bs) == 1
            motion = added_bs[0]
            motion.hass = hass
            motion.async_write_ha_state = MagicMock()
            await motion.async_added_to_hass()
            await hass.async_block_till_done()
            await pool.send_buffer.join()
            await hass.async_block_till_done()
        finally:
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)

    assert motion.extra_state_attributes["Sensitivity"] == "high"
    assert motion.extra_state_attributes["Timeout"] == 603.0
    assert len(added_sensors) == 1
    lux = added_sensors[0]
    assert isinstance(lux, MyHOMEIlluminanceSensor)
    assert lux._where == "41#4#02"
    assert lux.native_value == 253
    assert device_info_to_dict(lux.device_info)["identifiers"] == device_info_to_dict(motion.device_info)["identifiers"]


@pytest.mark.asyncio
async def test_existing_illuminance_sensor_skips_duplicate_motion_probe(hass) -> None:
    """When 41#4#02 illuminance is already in the registry, no extra motion DIM 6 probe is sent."""
    gw = MagicMock()
    gw.mac = MAC
    gw.send_status_request = AsyncMock()
    entries = _registry(
        ("binary_sensor", f"{MAC}-41#4#02-motion", "motion"),
        ("sensor", f"{MAC}-41#4#02-illuminance", "illuminance"),
    )
    hass.data.setdefault(DOMAIN, {})[MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"sensor": {}},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": MAC}
    config_entry.options = {}
    config_entry.entry_id = "entry_1096_existing"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    added: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
    ):
        attach_runtime(hass, config_entry)
        await setup_sensor(hass, config_entry, added.extend)
        await hass.async_block_till_done()

    assert len(added) == 1
    assert isinstance(added[0], MyHOMEIlluminanceSensor)
    gw.send_status_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_scenarios_mode_illuminance_suppresses_polling_while_pushes_fresh(hass) -> None:
    """Addressed pushes keep polling quiet for 15 min; anonymous replies keep 5-min polling active."""
    gw = MagicMock()
    gw.mac = MAC
    gw.log_id = "[F461]"
    gw.device_registry_id = None
    gw.is_connected = True
    gw.event_connections = 1
    gw._who1_target = MagicMock(return_value=gw)
    gw.send_status_request = AsyncMock(return_value=None)

    scenarios = MyHOMEIlluminanceSensor(
        hass=hass, name="Illuminance 1001", device_id="1001", who="1", where="1001",
        device_class=SensorDeviceClass.ILLUMINANCE, manufacturer="BTicino", model="K4659", gateway=gw,
    )
    scenarios.hass = hass
    scenarios.entity_id = "sensor.illuminance_1001"
    scenarios.async_schedule_update_ha_state = MagicMock()

    scenarios.handle_event(OWNEvent.parse("*#1*1001*6*2779##"))
    assert scenarios.native_value == 2779
    await scenarios.async_update()
    gw.send_status_request.assert_not_awaited()

    # Once silent past ILLUMINANCE_PUSH_FRESH (900 s), fallback poll fires.
    scenarios._last_push_at = time.monotonic() - ILLUMINANCE_PUSH_FRESH - 1.0
    await scenarios.async_update()
    assert [str(c.args[0]) for c in gw.send_status_request.await_args_list] == ["*#1*1001*6##"]

    # Stand-alone sensor receiving anonymous *#1*00#4#02*6*253## does NOT suppress polling.
    gw.send_status_request.reset_mock()
    standalone = MyHOMEIlluminanceSensor(
        hass=hass, name="Illuminance 41I02", device_id="41#4#02", who="1", where="41#4#02",
        device_class=SensorDeviceClass.ILLUMINANCE, manufacturer="BTicino", model="K4659", gateway=gw,
    )
    standalone.hass = hass
    standalone.entity_id = "sensor.illuminance_41i02"
    standalone.async_schedule_update_ha_state = MagicMock()

    standalone.handle_event(OWNEvent.parse("*#1*00#4#02*6*253##"))
    assert standalone.native_value == 253
    assert standalone._last_push_at is None
    await standalone.async_update()
    assert [str(c.args[0]) for c in gw.send_status_request.await_args_list] == ["*#1*41#4#02*6##"]


@pytest.mark.asyncio
async def test_illuminance_poll_refusal_latch_and_reconnect_reset(hass) -> None:
    """Silent NACK latches refusal until reconnect; NACK after an anonymous reading does not."""
    gw = MagicMock()
    gw.mac = MAC
    gw.log_id = "[F461]"
    gw.device_registry_id = None
    gw.is_connected = True
    gw.event_connections = 1
    gw._who1_target = MagicMock(return_value=gw)

    sensor = MyHOMEIlluminanceSensor(
        hass=hass, name="Illuminance 41I02", device_id="41#4#02", who="1", where="41#4#02",
        device_class=SensorDeviceClass.ILLUMINANCE, manufacturer="BTicino", model="K4659", gateway=gw,
    )
    sensor.hass = hass
    sensor.entity_id = "sensor.illuminance_41i02"
    sensor.async_schedule_update_ha_state = MagicMock()
    sensor.async_write_ha_state = MagicMock()

    # 1. NACK after a correlated event-session reading arrived -> NOT refused.
    fut_answered = hass.loop.create_future()
    gw.send_status_request = AsyncMock(return_value=fut_answered)
    await sensor.async_update()
    sensor.handle_event(OWNEvent.parse("*#1*00#4#02*6*253##"))
    setattr(fut_answered, "_gateway_nack", True)
    fut_answered.cancel()
    await asyncio.sleep(0)
    assert sensor._fallback_read_refused is False

    # 2. NACK with NO reading received -> latches refused and skips subsequent polls.
    fut_silent = hass.loop.create_future()
    gw.send_status_request = AsyncMock(return_value=fut_silent)
    await sensor.async_update()
    setattr(fut_silent, "_gateway_nack", True)
    fut_silent.cancel()
    await asyncio.sleep(0)
    assert sensor._fallback_read_refused is True

    gw.send_status_request.reset_mock()
    await sensor.async_update()
    gw.send_status_request.assert_not_awaited()

    # 3. Gateway reconnect increments event_connections -> clears latch and retries.
    gw.event_connections = 2
    sensor._handle_availability_update()
    assert sensor._fallback_read_refused is False
    await sensor.async_update()
    gw.send_status_request.assert_awaited_once()


@pytest.mark.asyncio
async def test_anonymous_dim6_interface_isolation_and_ambiguity_guards(hass) -> None:
    """Anonymous WHERE=0 / 00#4#IF replies match only their own bus interface and drop ambiguous/stray frames."""
    gw, pool = _make_pool_gateway(hass)
    hass.data.setdefault(DOMAIN, {})[MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"sensor": {}},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": MAC}
    config_entry.options = {}
    config_entry.entry_id = "entry_1096_isolation"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    added: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=[]),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=[]),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
    ):
        attach_runtime(hass, config_entry)
        await setup_sensor(hass, config_entry, added.extend)

        # 1. Stray anonymous frame with nothing in flight is dropped.
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*253##"))
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*6*253##"))
        await hass.async_block_till_done()
        assert added == []

        # 2. Cross-interface mismatch: local-bus request does not match 00#4#02 reply and stays intact.
        req_local = OWNCommand.parse("*#1*52*6##")
        pool._in_flight_messages.append(req_local)
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*253##"))
        await hass.async_block_till_done()
        assert added == []
        assert pool._in_flight_messages == [req_local]

        # 3. Concurrent requests on DIFFERENT interfaces:
        #    - Routed reply (*#1*00#4#02*6*253##) explicitly names interface 02, so it resolves
        #      unambiguously to 41#4#02 while leaving local 52 intact.
        #    - Bare *#1*0*6*...## while BOTH interfaces are in flight is ambiguous and dropped.
        req_if02 = OWNCommand.parse("*#1*41#4#02*6##")
        pool._in_flight_messages.append(req_if02)
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*6*555##"))
        await hass.async_block_till_done()
        assert added == []
        assert pool._in_flight_messages == [req_local, req_if02]

        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*253##"))
        await hass.async_block_till_done()
        assert [s._where for s in added] == ["41#4#02"]
        assert added[0].native_value == 253
        assert pool._in_flight_messages == [req_local]

        # Duplicate anonymous reply after consumption is dropped.
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*999##"))
        await hass.async_block_till_done()
        assert added[0].native_value == 253

        # Local-bus reply resolves to sole remaining in-flight 52.
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*6*120##"))
        await hass.async_block_till_done()
        assert [s._where for s in added] == ["41#4#02", "52"]
        assert added[1].native_value == 120
        assert pool._in_flight_messages == []

        # 4. Two concurrent requests on the SAME interface -> ambiguous -> dropped.
        pool._in_flight_messages.extend([
            OWNCommand.parse("*#1*41#4#02*6##"),
            OWNCommand.parse("*#1*42#4#02*6##"),
        ])
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*777##"))
        await hass.async_block_till_done()
        assert added[0].native_value == 253
        assert len(added) == 2
        pool._in_flight_messages.clear()


@pytest.mark.asyncio
async def test_sensor_schema_accepts_f422_interface_and_inline_routing_for_illuminance(hass) -> None:
    """myhome.yaml sensor entries accept interface: and inline #4#IF routing for WHO=1 illuminance."""
    via_option = sensor_schema({
        "hall_lux": {
            "where": "41",
            "interface": "02",
            "name": "Hallway Sensor",
            "class": "illuminance",
        }
    })
    assert "1-41#4#02" in via_option
    assert via_option["1-41#4#02"]["where"] == "41"
    assert via_option["1-41#4#02"]["interface"] == "02"

    via_inline = sensor_schema({
        "hall_lux": {
            "where": "41#4#02",
            "name": "Hallway Sensor",
            "class": "illuminance",
        }
    })
    assert "1-41#4#02" in via_inline
    assert via_inline["1-41#4#02"]["where"] == "41"
    assert via_inline["1-41#4#02"]["interface"] == "02"

    canonical_area0 = sensor_schema({
        "area0_lux": {
            "where": "0004#4#2",
            "name": "Area 0 Sensor",
            "class": "illuminance",
        }
    })
    assert "1-04#4#02" in canonical_area0
    assert canonical_area0["1-04#4#02"]["where"] == "04"
    assert canonical_area0["1-04#4#02"]["interface"] == "02"

    with pytest.raises(vol.Invalid):
        sensor_schema({
            "bad_lux": {
                "where": "41#4#02",
                "interface": "01",
                "name": "Conflict",
                "class": "illuminance",
            }
        })

    # End-to-end YAML setup receives anonymous *#1*00#4#02*6*253##.
    gw, pool = _make_pool_gateway(hass)
    hass.data.setdefault(DOMAIN, {})[MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"sensor": via_option},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": MAC}
    config_entry.options = {}
    config_entry.entry_id = "entry_1096_yaml"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    added: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=[]),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=[]),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
    ):
        attach_runtime(hass, config_entry)
        await setup_sensor(hass, config_entry, added.extend)
        assert len(added) == 1
        lux = added[0]
        assert lux.unique_id == f"{MAC}-1-41#4#02-illuminance"
        assert lux._where == "41#4#02"
        assert lux.extra_state_attributes == {"A": "4", "PL": "1", "Int": "02"}

        pool._in_flight_messages.append(OWNCommand.parse("*#1*41#4#02*6##"))
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*253##"))
        await hass.async_block_till_done()
        assert lux.native_value == 253
        assert len(added) == 1


ORACLE_JSON_PATH = Path(__file__).resolve().parent / "golden" / "firmware_oracle.json"

# Complete 16-gateway empirical matrix from own-firmware-oracle
# (suites: who1-motion-detector + who1-standalone-illuminance, own-firmware-oracle#118):
# (model, cmd_reply, verdict, f422_anonymous_own, local_anonymous_own)
ALL_16_ORACLE_GATEWAYS: tuple[tuple[str, str, str, str | None, str | None], ...] = (
    ("3488", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*0*6*{lux}##"),
    ("F450", "nack", "silent", None, None),
    ("F453", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*00*6*{lux}##"),
    ("F453AV", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*00*6*{lux}##"),
    ("F454", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*00*6*{lux}##"),
    ("F455", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*00*6*{lux}##"),
    ("F459", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*0*6*{lux}##"),
    ("F460", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*0*6*{lux}##"),
    ("F461", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*0*6*{lux}##"),
    ("H4684", "nack", "silent", None, None),
    ("L4686SDK", "ack", "out", "*#1*00#4#02*6*{lux}##", "*#1*00*6*{lux}##"),
    ("MH200", "nack", "silent", None, None),
    ("MH200N", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*00*6*{lux}##"),
    ("MH201", "ack", "out", "*#1*00#4#02*6*{lux}##", "*#1*00*6*{lux}##"),
    # MH202 010024 strips #4#02 when source address byte is 0x00, emitting bare *#1*0*6*<LUX>##!
    ("MH202", "ack", "out", "*#1*0*6*{lux}##", "*#1*0*6*{lux}##"),
    ("MyHomeServer1", "nack", "out", "*#1*00#4#02*6*{lux}##", "*#1*0*6*{lux}##"),
)


def _gateway_refusal_for_model(model: str) -> bool:
    stub = MagicMock()
    stub._model_key = _resolve_model_key(model)
    stub._who1_target.return_value = stub
    return bool(MyHOMEGatewayHandler.illuminance_request_refused.fget(stub))  # type: ignore[misc]


def test_illuminance_request_refused_matches_firmware_oracle_across_all_gateways() -> None:
    """Every gateway in firmware_oracle.json and all 16 emulated targets match ILLUMINANCE_REQUEST_REFUSED."""
    oracle = json.loads(ORACLE_JSON_PATH.read_text(encoding="utf-8"))
    verdicts = oracle["verdicts"]
    assert "*#1*52*6##" in verdicts

    by_product = {entry["product"]: entry for entry in verdicts["*#1*52*6##"]}
    assert len(by_product) >= 13

    for product, entry in sorted(by_product.items()):
        expected_refused = entry["verdict"] == "silent"
        assert _gateway_refusal_for_model(product) is expected_refused, (
            f"{product}: illuminance_request_refused disagrees with oracle verdict={entry['verdict']}"
        )

    for model, cmd_reply, verdict, _f422, _local in ALL_16_ORACLE_GATEWAYS:
        expected_refused = verdict == "silent"
        assert _gateway_refusal_for_model(model) is expected_refused, model
        if product_entry := by_product.get(model):
            assert product_entry["verdict"] == verdict, model
            assert product_entry["reply"] == cmd_reply, model

    # H4890 / Legrand 067292 has no oracle firmware image and defaults to allowed (not refused).
    assert _gateway_refusal_for_model("H4890") is False
    assert _gateway_refusal_for_model("067292") is False
    assert {"F450", "H4684", "MH200"} == set(ILLUMINANCE_REQUEST_REFUSED)

    # Shared-bus WHO 1 delegation / failover uses _who1_target()'s model key.
    delegated_primary = MagicMock()
    delegated_primary._model_key = "F450"
    delegated_secondary = MagicMock()
    delegated_secondary._model_key = "F461"
    delegated_primary._who1_target.return_value = delegated_secondary
    assert bool(MyHOMEGatewayHandler.illuminance_request_refused.fget(delegated_primary)) is False  # type: ignore[misc]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "cmd_reply", "verdict", "f422_anon_tpl", "local_anon_tpl"),
    ALL_16_ORACLE_GATEWAYS,
    ids=[row[0] for row in ALL_16_ORACLE_GATEWAYS],
)
async def test_standalone_illuminance_discovery_and_polling_parity_across_all_16_oracle_gateways(
    hass,
    model: str,
    cmd_reply: str,
    verdict: str,
    f422_anon_tpl: str | None,
    local_anon_tpl: str | None,
) -> None:
    """Test standalone WHO=1 DIMENSION 6 discovery and polling equally across all 16 oracle gateways."""
    gw, pool = _make_pool_gateway(hass)
    gw.log_id = f"[{model}]"
    gw.illuminance_request_refused = _gateway_refusal_for_model(model)
    assert gw.illuminance_request_refused is (verdict == "silent")

    entries = _registry(
        ("binary_sensor", f"{MAC}-41#4#02-motion", "motion"),
        ("binary_sensor", f"{MAC}-52-motion", "motion"),
    )
    yaml_sensors = (
        sensor_schema({
            "manual_lux": {
                "where": "41",
                "interface": "02",
                "name": "Manual Lux",
                "class": "illuminance",
            }
        })
        if verdict == "silent"
        else {}
    )
    hass.data.setdefault(DOMAIN, {})[MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"sensor": yaml_sensors},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": MAC}
    config_entry.options = {}
    config_entry.entry_id = f"entry_1096_{model}"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    f422_values = iter([253, 420])
    local_values = iter([180])
    pending_event_tasks: list[asyncio.Task[None]] = []

    async def _deliver_after_ack(raw_reply: str) -> None:
        # Simulate the real ~140-170 ms SCS sub-bus turnaround arriving AFTER immediate *#*1## ACK.
        await asyncio.sleep(0)
        assert pool._recent_acked_dimension_requests
        assert pool.send_buffer.status_paused is True
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(raw_reply))

    async def fake_command_send(message, is_status_request=False):
        raw_msg = str(message)
        reply_frame: str | None = None
        if raw_msg == "*#1*41#4#02*6##" and f422_anon_tpl is not None:
            val = next(f422_values, None)
            if val is not None:
                reply_frame = f422_anon_tpl.format(lux=val)
        elif raw_msg == "*#1*52*6##" and local_anon_tpl is not None:
            val = next(local_values, None)
            if val is not None:
                reply_frame = local_anon_tpl.format(lux=val)

        if cmd_reply == "ack":
            # MH202, MH201, L4686SDK: command session ACKs (*#*1##) BEFORE event-session reply arrives!
            if reply_frame is not None:
                pending_event_tasks.append(asyncio.create_task(_deliver_after_ack(reply_frame)))
            fake_session.last_error = None
            return True

        # Delayed-NACK gateways (3488, F453, F453AV, F454, F455, F459, F460, F461, MH200N, MyHomeServer1)
        # and silent gateways (F450, H4684, MH200): event-session reply arrives before ~2 s NACK.
        if reply_frame is not None:
            await asyncio.sleep(0)
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(reply_frame))
            await asyncio.sleep(0)
        fake_session.last_error = MagicMock(reason="nack", responses=None)
        return None

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.send = AsyncMock(side_effect=fake_command_send)
    fake_session.last_error = None

    added_sensors: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        attach_runtime(hass, config_entry)
        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            await setup_sensor(hass, config_entry, added_sensors.extend)
            await hass.async_block_till_done(wait_background_tasks=True)
            await pool.send_buffer.join()
            if pending_event_tasks:
                await asyncio.gather(*pending_event_tasks)
                pending_event_tasks.clear()
            await hass.async_block_till_done()

            if verdict == "silent":
                # F450, H4684, MH200: zero fruitless *#1*<WHERE>*6## probes or polls sent.
                assert fake_session.send.call_count == 0
                assert len(added_sensors) == 1
                manual = added_sensors[0]
                manual.hass = hass
                manual.entity_id = "sensor.manual_lux"
                await manual.async_added_to_hass()
                assert manual._poll_on_add is False
                await manual.async_update()
                assert fake_session.send.call_count == 0
                return

            by_where = {s._where: s for s in added_sensors}
            assert set(by_where) == {"41#4#02", "52"}, f"{model} failed to discover both sensors"
            lux_f422 = by_where["41#4#02"]
            lux_local = by_where["52"]
            assert lux_f422.native_value == 253
            assert lux_local.native_value == 180

            # Follow-up 5-min periodic poll refreshes F422 sensor to 420 lx on every forwarding gateway.
            lux_f422.hass = hass
            lux_f422.entity_id = "sensor.illuminance_41i02"
            lux_f422.async_schedule_update_ha_state = MagicMock()
            await lux_f422.async_update()
            await pool.send_buffer.join()
            if pending_event_tasks:
                await asyncio.gather(*pending_event_tasks)
                pending_event_tasks.clear()
            await hass.async_block_till_done()
            assert lux_f422.native_value == 420
            assert lux_f422._fallback_read_refused is False
        finally:
            for t in config_entry.async_on_unload.call_args_list:
                cb = t.args[0]
                if callable(cb):
                    cb()
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)


@pytest.mark.asyncio
async def test_multi_sensor_immediate_ack_pacing_prevents_window_collision_on_mh202(hass) -> None:
    """On MH202 (immediate ACK + bare *#1*0*6*253##), an unanswered motion sensor before a K4659 does not collide."""
    gw, pool = _make_pool_gateway(hass)
    gw.log_id = "[MH202]"
    entries = _registry(
        ("binary_sensor", f"{MAC}-41#4#02-motion", "motion"),  # Motion-only detector (no lux reply)
        ("binary_sensor", f"{MAC}-42#4#02-motion", "motion"),  # Stand-alone K4659 (replies *#1*0*6*253##)
    )
    hass.data.setdefault(DOMAIN, {})[MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"sensor": {}},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": MAC}
    config_entry.options = {}
    config_entry.entry_id = "entry_1096_mh202_pacing"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    from types import SimpleNamespace

    pending_event_tasks: list[asyncio.Task[None]] = []
    first_sent = asyncio.Event()

    async def _deliver_bare_after_ack() -> None:
        await asyncio.sleep(0)
        assert pool._recent_acked_dimension_requests
        assert pool.send_buffer.status_paused is True
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*6*253##"))

    async def fake_command_send(message, is_status_request=False):
        if str(message) == "*#1*41#4#02*6##":
            first_sent.set()
        elif str(message) == "*#1*42#4#02*6##":
            pending_event_tasks.append(asyncio.create_task(_deliver_bare_after_ack()))
        # MH202 returns immediate *#*1## ACK even when 41#4#02 has no lux sensor!
        return True

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.send = AsyncMock(side_effect=fake_command_send)
    fake_session.last_error = None

    clock = [1000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=time.time,
    )

    added_sensors: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
        patch("custom_components.myhome.gateway_sessions.time", fake_time),
        patch("custom_components.myhome.gateway_sessions.RECENT_ACKED_DIMENSION_WINDOW_S", 0.08),
        patch("custom_components.myhome.sensor.RECENT_ACKED_DIMENSION_WINDOW_S", 0.08),
    ):
        attach_runtime(hass, config_entry)
        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            await setup_sensor(hass, config_entry, added_sensors.extend)
            await hass.async_block_till_done(wait_background_tasks=True)
            await asyncio.wait_for(first_sent.wait(), timeout=1.0)
            await asyncio.sleep(0)
            # 42#4#02 must remain held back until the unanswered 41#4#02 post-ACK window clears.
            assert fake_session.send.call_count == 1
            assert pool.send_buffer.status_paused is True
            resume_handle = pool.send_buffer._status_resume_handle
            assert resume_handle is not None
            clock[0] += 0.11
            resume_handle.cancel()
            pool.send_buffer._on_status_resume()
            await pool.send_buffer.join()
            if pending_event_tasks:
                await asyncio.gather(*pending_event_tasks)
            await hass.async_block_till_done()
        finally:
            for t in config_entry.async_on_unload.call_args_list:
                cb = t.args[0]
                if callable(cb):
                    cb()
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)

    assert [str(c.kwargs["message"]) for c in fake_session.send.call_args_list] == [
        "*#1*41#4#02*6##",
        "*#1*42#4#02*6##",
    ]
    assert [s._where for s in added_sensors] == ["42#4#02"]
    assert added_sensors[0].native_value == 253


@pytest.mark.asyncio
async def test_simultaneous_periodic_polls_and_motion_probes_on_mh202_do_not_collide(hass) -> None:
    """Simultaneous 5-min illuminance polls and multi-sensor DIM 5/7 probes on MH202 are spaced by CommandWorkerPool."""
    gw, pool = _make_pool_gateway(hass)
    gw.log_id = "[MH202]"
    hass.data.setdefault(DOMAIN, {})[MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"binary_sensor": {}, "sensor": {}},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": MAC}
    config_entry.options = {}
    config_entry.entry_id = "entry_1096_mh202_periodic"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    replies_for_request = {
        "*#1*41#4#02*6##": "*#1*0*6*310##",
        "*#1*42#4#02*6##": "*#1*0*6*520##",
        "*#1*41#4#02*5##": "*#1*0*5*1##",
        "*#1*41#4#02*7##": "*#1*0*7*0*1*0##",
        "*#1*42#4#02*5##": "*#1*0*5*3##",
        "*#1*42#4#02*7##": "*#1*0*7*0*5*0##",
    }
    pending_event_tasks: list[asyncio.Task[None]] = []

    async def _deliver_after_ack(raw_reply: str) -> None:
        await asyncio.sleep(0)
        assert pool._recent_acked_dimension_requests
        assert pool.send_buffer.status_paused is True
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse(raw_reply))

    async def fake_command_send(message, is_status_request=False):
        raw = str(message)
        if raw in replies_for_request:
            pending_event_tasks.append(asyncio.create_task(_deliver_after_ack(replies_for_request[raw])))
        return True

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.send = AsyncMock(side_effect=fake_command_send)
    fake_session.last_error = None

    entries = _registry(
        ("sensor", f"{MAC}-41#4#02-illuminance", "illuminance"),
        ("sensor", f"{MAC}-42#4#02-illuminance", "illuminance"),
    )
    added_bs: list = []
    added_sensors: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
        patch("custom_components.myhome.gateway_sessions.RECENT_ACKED_DIMENSION_WINDOW_S", 0.25),
    ):
        attach_runtime(hass, config_entry)
        await setup_binary_sensor(hass, config_entry, added_bs.extend)
        await setup_sensor(hass, config_entry, added_sensors.extend)
        assert len(added_sensors) == 2
        by_where = {s._where: s for s in added_sensors}
        lux_41 = by_where["41#4#02"]
        lux_42 = by_where["42#4#02"]
        for ent, eid in ((lux_41, "sensor.lux_41"), (lux_42, "sensor.lux_42")):
            ent.hass = hass
            ent.entity_id = eid
            ent.async_schedule_update_ha_state = MagicMock()

        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            # 1. Both illuminance sensors poll simultaneously on the same 5-min tick,
            #    while a user light command (*1*1*21##) is sent right behind them.
            await asyncio.gather(lux_41.async_update(), lux_42.async_update())
            cmd_fut = await pool.send(OWNCommand.parse("*1*1*21##"))
            await asyncio.wait_for(cmd_fut, timeout=1.0)
            await pool.send_buffer.join()
            if pending_event_tasks:
                await asyncio.gather(*pending_event_tasks)
                pending_event_tasks.clear()
            await hass.async_block_till_done()

            assert lux_41.native_value == 310
            assert lux_42.native_value == 520

            # 2. Two motion sensors added concurrently on MH202 also correlate DIM 5 & DIM 7 without collision.
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*34*41#4#02##"))
            async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*1*34*42#4#02##"))
            await hass.async_block_till_done()
            assert len(added_bs) == 2
            for m in added_bs:
                m.hass = hass
                m.async_write_ha_state = MagicMock()
            await asyncio.gather(*(m.async_added_to_hass() for m in added_bs))
            await pool.send_buffer.join()
            if pending_event_tasks:
                await asyncio.gather(*pending_event_tasks)
                pending_event_tasks.clear()
            await hass.async_block_till_done()

            m_by_where = {m._where: m for m in added_bs}
            assert m_by_where["41#4#02"].extra_state_attributes["Sensitivity"] == "medium"
            assert m_by_where["41#4#02"].extra_state_attributes["Timeout"] == 63.0
            assert m_by_where["42#4#02"].extra_state_attributes["Sensitivity"] == "very high"
            assert m_by_where["42#4#02"].extra_state_attributes["Timeout"] == 303.0
        finally:
            for t in config_entry.async_on_unload.call_args_list:
                cb = t.args[0]
                if callable(cb):
                    cb()
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)


@pytest.mark.asyncio
async def test_immediate_ack_unanswered_poll_latches_refusal_failover_and_edge_branches(hass) -> None:
    """Empty-ACK silence on MH202 latches refusal; reconnect, standby failover, and stale callbacks behave cleanly."""
    gw = MagicMock()
    gw.mac = MAC
    gw.log_id = "[MH202]"
    gw.device_registry_id = None
    gw.is_connected = True
    gw.event_connections = 1
    gw.illuminance_request_refused = False
    gw._who1_target = MagicMock(return_value=gw)

    sensor = MyHOMEIlluminanceSensor(
        hass=hass, name="Illuminance 41I02", device_id="41#4#02", who="1", where="41#4#02",
        device_class=SensorDeviceClass.ILLUMINANCE, manufacturer="BTicino", model="K4659", gateway=gw,
    )
    sensor.hass = hass
    sensor.entity_id = "sensor.illuminance_41i02"
    sensor.async_schedule_update_ha_state = MagicMock()
    sensor.async_write_ha_state = MagicMock()

    captured_timers: list[tuple[float, object, asyncio.TimerHandle]] = []
    real_call_later = hass.loop.call_later

    def _capture_call_later(delay, callback, *args, **kwargs):
        handle = real_call_later(delay, callback, *args, **kwargs)
        captured_timers.append((delay, callback, handle))
        return handle

    with (
        patch("custom_components.myhome.sensor.RECENT_ACKED_DIMENSION_WINDOW_S", 0.03),
        patch.object(hass.loop, "call_later", side_effect=_capture_call_later),
    ):
        # 1. Empty ACK with NO event-session reading latches refusal once window expires.
        fut_empty = hass.loop.create_future()
        setattr(fut_empty, "_empty_reply", True)
        fut_empty.set_result(time.monotonic())
        gw.send_status_request = AsyncMock(return_value=fut_empty)
        await sensor.async_update()
        await asyncio.sleep(0)
        assert sensor._fallback_read_refused is False
        assert len(sensor._empty_ack_refusal_handles) == 1
        delay, on_timeout, timer_handle = next(
            (d, cb, h) for d, cb, h in captured_timers if h is sensor._empty_ack_refusal_handles[0]
        )
        assert delay == pytest.approx(0.08)
        timer_handle.cancel()
        assert callable(on_timeout)
        on_timeout()
        assert sensor._fallback_read_refused is True
        assert sensor._empty_ack_refusal_handles == []

        # Disconnected target keeps _fallback_refusal_stands() == True.
        gw.is_connected = False
        assert sensor._fallback_refusal_stands() is True
        await sensor.async_update()
        assert gw.send_status_request.await_count == 1
        gw.is_connected = True

        # Warm standby failover (_who1_target() != _fallback_refused_by) clears refusal in async_update()!
        standby = MagicMock()
        standby.is_connected = True
        standby.event_connections = 1
        gw._who1_target.return_value = standby
        fut_ok = hass.loop.create_future()
        fut_ok.set_result(time.monotonic())
        gw.send_status_request = AsyncMock(return_value=fut_ok)
        await sensor.async_update()
        assert sensor._fallback_read_refused is False
        assert gw.send_status_request.await_count == 1
        gw._who1_target.return_value = gw

        # 2. Cancelled future WITHOUT _gateway_nack / _command_timeout (e.g. socket drop) does NOT latch.
        fut_drop = hass.loop.create_future()
        gw.send_status_request = AsyncMock(return_value=fut_drop)
        await sensor.async_update()
        fut_drop.cancel()
        await asyncio.sleep(0)
        assert sensor._fallback_read_refused is False

        # 3. Gateway disconnected when NACK lands -> does NOT latch.
        fut_disc = hass.loop.create_future()
        gw.send_status_request = AsyncMock(return_value=fut_disc)
        await sensor.async_update()
        gw.is_connected = False
        setattr(fut_disc, "_gateway_nack", True)
        fut_disc.cancel()
        await asyncio.sleep(0)
        assert sensor._fallback_read_refused is False
        gw.is_connected = True

        # 4. event_connections changed since _written_under -> does NOT latch.
        fut_reconn = hass.loop.create_future()
        setattr(fut_reconn, "_written_under", (gw, 1))
        gw.send_status_request = AsyncMock(return_value=fut_reconn)
        await sensor.async_update()
        gw.event_connections = 2
        setattr(fut_reconn, "_gateway_nack", True)
        fut_reconn.cancel()
        await asyncio.sleep(0)
        assert sensor._fallback_read_refused is False

        # 5. Serving gateway switched while NACK was in flight -> does NOT latch.
        fut_failover = hass.loop.create_future()
        gw.send_status_request = AsyncMock(return_value=fut_failover)
        await sensor.async_update()
        gw._who1_target.return_value = standby
        setattr(fut_failover, "_gateway_nack", True)
        fut_failover.cancel()
        await asyncio.sleep(0)
        assert sensor._fallback_read_refused is False
        gw._who1_target.return_value = gw

        # 6. Pending empty-ACK refusal timer (and late done_callback after removal) is cancelled cleanly.
        fut_remove = hass.loop.create_future()
        gw.send_status_request = AsyncMock(return_value=fut_remove)
        await sensor.async_update()
        setattr(fut_remove, "_empty_reply", True)
        fut_remove.set_result(time.monotonic())
        await asyncio.sleep(0)
        assert len(sensor._empty_ack_refusal_handles) == 1
        remove_handle = sensor._empty_ack_refusal_handles[0]
        fut_after_remove = hass.loop.create_future()
        gw.send_status_request = AsyncMock(return_value=fut_after_remove)
        await sensor.async_update()
        await sensor.async_will_remove_from_hass()
        assert remove_handle.cancelled() is True
        assert sensor._empty_ack_refusal_handles == []
        timers_before = len(captured_timers)
        setattr(fut_after_remove, "_empty_reply", True)
        fut_after_remove.set_result(time.monotonic())
        await asyncio.sleep(0)
        assert len(captured_timers) == timers_before
        assert sensor._empty_ack_refusal_handles == []
        assert sensor._fallback_read_refused is False


@pytest.mark.asyncio
async def test_anonymous_reply_guards_ignored_addresses_and_where_grammar_coverage(hass) -> None:
    """Cover defensive anonymous-reply guards, ignored discovery, migrated MACs, and where_grammar branches."""
    from types import SimpleNamespace

    from custom_components.myhome.const import CONF_IGNORED_ADDRESSES, SIGNAL_NEW_MOTION_SENSOR
    from custom_components.myhome.sensor import _has_illuminance_reading

    # 1. message_is_broadcast_where & _has_illuminance_reading edge branches
    assert message_is_broadcast_where(SimpleNamespace(where=None, is_general=True)) is True
    assert message_is_broadcast_where(SimpleNamespace(where="", is_general=False)) is False
    assert message_is_broadcast_where(SimpleNamespace(where="#1", is_general=False)) is False
    assert _has_illuminance_reading(SimpleNamespace(is_dimension_writing=False, dimension=5, illuminance=100)) is False

    # 2. validate.sensor_schema malformed inline #4# shapes
    for bad_where in ("#4#02", "41#4#02#1"):
        with pytest.raises(vol.Invalid):
            sensor_schema({"bad": {"where": bad_where, "name": "Bad", "class": "illuminance"}})

    # 3. CommandWorkerPool._pause_status_for_anonymous_reply guards (terminated & longer existing pause)
    gw_pool, pool = _make_pool_gateway(hass)
    pool.send_buffer.pause_status(5.0)
    pool._pause_status_for_anonymous_reply()
    assert pool._anon_reply_pause_until == 0.0
    pool._terminate_sender = True
    pool._pause_status_for_anonymous_reply()
    pool.close()

    # 4. Ignored address in discover_and_route + legacy 2-arg claim() + non-callable claim + invalid #4#99
    ALT_MAC = "00:03:50:bb:10:96"
    gw = MagicMock()
    gw.hass = hass
    gw.mac = MAC
    gw.log_id = "[F461]"
    gw.sweep_active = True
    gw.initial_discovery_pending = False
    gw.wait_for_initial_discovery = AsyncMock()
    gw.send_status_request = AsyncMock()
    gw.illuminance_request_refused = False
    gw._who1_target = MagicMock(return_value=gw)
    gw.claim_in_flight_dimension_where = None

    entries = _registry(
        ("binary_sensor", f"{ALT_MAC}-52-motion", "motion"),
        ("binary_sensor", f"{MAC}-4-1-motion", "motion"),
        ("binary_sensor", f"{MAC}-21-opening", "opening"),
        ("light", f"{MAC}-31", None),
    )
    hass.data.setdefault(DOMAIN, {})[ALT_MAC] = {
        "entity": gw,
        CONF_PLATFORMS: {"binary_sensor": {}, "sensor": {}},
    }
    config_entry = MagicMock()
    config_entry.data = {"mac": ALT_MAC}
    config_entry.options = {CONF_IGNORED_ADDRESSES: ["1:41#4#02"]}
    config_entry.entry_id = "entry_1096_guards"
    config_entry.async_on_unload = MagicMock()
    mock_er = MagicMock()

    added_bs: list = []
    added_sensors: list = []
    with (
        patch("custom_components.myhome.discovery.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.discovery.er.async_get", return_value=mock_er),
        patch("custom_components.myhome.sensor.er.async_entries_for_config_entry", return_value=entries),
        patch("custom_components.myhome.sensor.er.async_get", return_value=mock_er),
    ):
        attach_runtime(hass, config_entry)
        await setup_binary_sensor(hass, config_entry, added_bs.extend)
        await setup_sensor(hass, config_entry, added_sensors.extend)
        await hass.async_block_till_done(wait_background_tasks=True)

        # ALT_MAC registry entry was normalized and probed after awaiting wait_for_initial_discovery().
        gw.wait_for_initial_discovery.assert_awaited()
        assert [str(c.args[0]) for c in gw.send_status_request.await_args_list] == ["*#1*52*6##"]

        # Duplicate ("52") and empty / broadcast / group SIGNAL_NEW_MOTION_SENSOR payloads are ignored.
        gw.send_status_request.reset_mock()
        for invalid_where in ("52", "", "   ", "0", "#1", "41#4#02"):
            async_dispatcher_send(hass, SIGNAL_NEW_MOTION_SENSOR.format(MAC), invalid_where)
        await hass.async_block_till_done()
        gw.send_status_request.assert_not_awaited()

        # When WHO 1 discovery is delegated away, _maybe_probe_motion_illuminance returns immediately.
        with patch("custom_components.myhome.discovery.PlatformDiscovery._discovers", return_value=False):
            async_dispatcher_send(hass, SIGNAL_NEW_MOTION_SENSOR.format(MAC), "63")
            await hass.async_block_till_done()
        gw.send_status_request.assert_not_awaited()

        # Invalid #4#99 interface on anonymous DIM 5/6 replies hits valid_iface == False in both platforms.
        bad_iface_lux = MagicMock(
            spec=OWNLightingEvent,
            who=1,
            where="00",
            where_param=["4", "99"],
            is_general=False,
            is_translation=False,
            is_dimension_writing=False,
            dimension=6,
            illuminance=253,
            message_type=MESSAGE_TYPE_ILLUMINANCE,
        )
        bad_iface_pir = MagicMock(
            spec=OWNLightingEvent,
            who=1,
            where="00",
            where_param=["4", "99"],
            is_general=False,
            is_translation=False,
            is_dimension_writing=False,
            dimension=5,
        )
        async_dispatcher_send(hass, f"myhome_message_{MAC}", bad_iface_lux)
        async_dispatcher_send(hass, f"myhome_message_{ALT_MAC}", bad_iface_pir)

        # claim_in_flight_dimension_where is None -> non-callable guard in both platforms.
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*253##"))
        async_dispatcher_send(hass, f"myhome_message_{ALT_MAC}", OWNEvent.parse("*#1*0*5*2##"))

        # Legacy 2-arg claim(who, dim) raising TypeError on interface=...:
        # 1) Mismatched target ("52" for 00#4#02) hits target.interface != reply_iface guard in both platforms.
        gw.claim_in_flight_dimension_where = lambda who, dim: "52"
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*253##"))
        async_dispatcher_send(hass, f"myhome_message_{ALT_MAC}", OWNEvent.parse("*#1*00#4#02*5*2##"))
        assert added_sensors == []

        # 2) Non-string / empty claim return in binary_sensor + matching ignored target ("41#4#02") in sensor!
        gw.claim_in_flight_dimension_where = lambda who, dim: None
        async_dispatcher_send(hass, f"myhome_message_{ALT_MAC}", OWNEvent.parse("*#1*00#4#02*5*2##"))
        gw.claim_in_flight_dimension_where = lambda who, dim: "41#4#02"
        async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*00#4#02*6*253##"))
        assert added_sensors == []

        # 3) Active motion_probe_task is cancelled cleanly on config_entry unload while suspended.
        async_dispatcher_send(hass, SIGNAL_NEW_MOTION_SENSOR.format(MAC), "73")
        for call in config_entry.async_on_unload.call_args_list:
            cb = call.args[0]
            if callable(cb):
                cb()
        await hass.async_block_till_done()

    # 5. MyHOMEGatewayHandler._who1_target and claim_in_flight_dimension_where(interface=...) forwarding
    handler_stub = MagicMock()
    handler_stub._delegated_target.return_value = None
    handler_stub._failover_target.return_value = None
    assert MyHOMEGatewayHandler._who1_target(handler_stub) is handler_stub
    handler_stub.delegated_away_whos = set()
    handler_stub.is_connected = True
    handler_stub._command_pool.claim_in_flight_dimension_where.return_value = "41#4#02"
    assert (
        MyHOMEGatewayHandler.claim_in_flight_dimension_where(handler_stub, 1, 6, interface="02")
        == "41#4#02"
    )
