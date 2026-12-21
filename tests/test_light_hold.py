"""Comprehensive unit, trace-replay, and integration tests for WHO=1 LightHoldTracker."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.light import LightEntity
from homeassistant.components.light.const import ColorMode
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from OWNd.message import OWNLightingCommand, OWNLightingEvent, OWNMessage
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.myhome.const import (
    CONF_BROADCAST_RESYNC,
    CONF_BUS_TOPOLOGY,
    CONF_DELEGATED_WHOS,
    CONF_FIRMWARE,
    CONF_GATEWAY_ROLE,
    CONF_PRIMARY_GATEWAY,
    CONF_SERIAL_PORT,
    DOMAIN,
    EVENT_LIGHT_HOLD,
    LIGHT_HOLD_DIRECTION_DOWN,
    LIGHT_HOLD_DIRECTION_UP,
    LIGHT_HOLD_EVENT_RELEASE,
    LIGHT_HOLD_EVENT_REPEAT,
    LIGHT_HOLD_EVENT_START,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.device_health import Fault, FaultKind
from custom_components.myhome.discovery import message_has_state
from custom_components.myhome.expose import ExposeManager
from custom_components.myhome.gateway import MyHOMEGatewayHandler, _resolve_model_key
from custom_components.myhome.light import MyHOMELight, _is_dim_step
from custom_components.myhome.light import async_setup_entry as async_setup_light
from custom_components.myhome.light_hold import (
    HOLD_INITIAL_STEP_OFFSET_S,
    HOLD_RELEASE_TIMEOUT_S,
    HOLD_RETRY_DEDUP_S,
    HOLD_TX_ECHO_GUARD_S,
    LightHoldTracker,
    _accepts_step_frame,
    _parse_gateway_firmware,
    light_hold_tracker_of,
)
from custom_components.myhome.router import FrameRouter
from scripts.update_roadmap_tables import (
    FixtureCorpusSummary,
    _parse_json_fixture,
)

TRACES_ROOT = Path(__file__).resolve().parent / "fixtures" / "traces"
ISSUE_1103_TRACE = (
    TRACES_ROOT / "issue_1103" / "myhomeserver1_f411_4_wall_hold_traces.json"
)
MH201_PR828_TRACE = (
    TRACES_ROOT / "issue_466" / "myhome_trace_MH201_all_2026-10-28T19-16-51.json"
)
MH200N_767_TRACE = (
    TRACES_ROOT / "issue_767" / "myhome_trace_MH200N_all_2026-10-21T18-12-44.json"
)
H4890_453_TRACE = (
    TRACES_ROOT / "issue_453" / "myhome_trace_H4890_all_2026-09-25T19-40-19.json"
)
F461_NOV04_TRACE = (
    TRACES_ROOT / "f461_live_2026-11-04" / "myhome_sweep_F461_all_2026-11-04T15-45-56.json"
)

MAC_PRIMARY = "00:03:50:11:03:01"
MAC_SECONDARY = "00:03:50:11:03:02"
MAC_STANDBY = "00:03:50:11:03:03"
MAC_OTHER_BUS = "00:03:50:11:03:99"


def _make_handler(
    hass: HomeAssistant,
    *,
    model: str = "MyHomeServer1",
    mac: str = MAC_PRIMARY,
    firmware: str = "2.87.13",
    entry_id: str | None = None,
    options: dict[str, Any] | None = None,
    serial_port: str | None = None,
    connected: bool = True,
) -> tuple[MockConfigEntry, MyHOMEGatewayHandler]:
    """Create a real ``MyHOMEGatewayHandler`` wired onto ``hass`` with a mock config entry."""
    data: dict[str, Any] = {
        CONF_MAC: mac,
        CONF_NAME: model,
        CONF_FIRMWARE: firmware,
    }
    if serial_port is not None:
        data[CONF_SERIAL_PORT] = serial_port
    else:
        data[CONF_HOST] = "192.0.2.10"
        data[CONF_PORT] = 20000
        data[CONF_PASSWORD] = "12345"

    entry_kwargs: dict[str, Any] = {
        "domain": DOMAIN,
        "data": data,
        "options": {CONF_BROADCAST_RESYNC: False, **(options or {})},
    }
    if entry_id is not None:
        entry_kwargs["entry_id"] = entry_id

    entry = MockConfigEntry(**entry_kwargs)
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(
        hass, entry, generate_events=False, broadcast_resync=False
    )
    handler.is_connected = connected
    handler._available = connected
    entry.runtime_data = MyHOMERuntimeData(gateway=handler, router=FrameRouter())
    return entry, handler


def _collect_hold_events(hass: HomeAssistant) -> tuple[list[dict[str, Any]], Any]:
    """Subscribe to ``EVENT_LIGHT_HOLD`` and return ``(events, unsub)``."""
    events: list[dict[str, Any]] = []

    @callback
    def _on_event(event: Event) -> None:
        events.append(dict(event.data))

    unsub = hass.bus.async_listen(EVENT_LIGHT_HOLD, _on_event)
    return events, unsub


async def _fire_release_timeout(
    hass: HomeAssistant,
    clock: list[float],
    delta_s: float = HOLD_RELEASE_TIMEOUT_S + 0.05,
) -> None:
    """Advance both the injected monotonic clock and HA's timer wheel."""
    clock[0] += delta_s
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=delta_s))
    await hass.async_block_till_done()


def test_issue_1103_trace_fixture_schema_and_roadmap_counting() -> None:
    """Verify the Issue #1103 MyHOMEServer1 + F411/4 fixture parses and counts cleanly."""
    assert ISSUE_1103_TRACE.is_file()
    payload = json.loads(ISSUE_1103_TRACE.read_text(encoding="utf-8"))
    assert payload["gateway"]["model"] == "MyHomeServer1"
    assert payload["gateway"]["firmware"] == "2.87.13"
    assert payload["capture"]["window"]["frames"] == 47
    assert len(payload["frames"]) == 47

    for item in payload["frames"]:
        assert item["direction"] == "rx"
        assert item["who"] == "1"
        parsed = OWNMessage.parse(item["raw"])
        assert isinstance(parsed, OWNLightingEvent)

    summary = FixtureCorpusSummary()
    _parse_json_fixture(
        ISSUE_1103_TRACE,
        "traces/issue_1103/myhomeserver1_f411_4_wall_hold_traces.json",
        "tests/fixtures/traces/issue_1103/",
        False,
        summary,
    )
    stats = summary.by_model["MyHomeServer1"]
    assert stats.phys_rx_frames == 47
    assert stats.phys_whos == {1}


@pytest.mark.asyncio
async def test_issue_1103_traces_exact_math_and_mid_hold_status_immunity(
    hass: HomeAssistant,
) -> None:
    """Replay all 4 @Interstellar0verdrive traces and pin exact durations and counts."""
    payload = json.loads(ISSUE_1103_TRACE.read_text(encoding="utf-8"))
    by_trace: dict[str, list[dict[str, Any]]] = {}
    for item in payload["frames"]:
        by_trace.setdefault(item["trace"], []).append(item)

    entry, handler = _make_handler(hass, entry_id="mhs1_entry")
    clock = [100.0]
    handler._light_hold_tracker = LightHoldTracker(handler, monotonic_fn=lambda: clock[0])
    events, unsub = _collect_hold_events(hass)

    async def _replay(trace_name: str, base_t: float) -> list[dict[str, Any]]:
        events.clear()
        for item in by_trace[trace_name]:
            clock[0] = base_t + float(item["rel_s"])
            msg = OWNMessage.parse(item["raw"])
            assert msg is not None
            await handler._process_message(msg)
        await hass.async_block_till_done()
        await _fire_release_timeout(hass, clock)
        return list(events)

    try:
        # Trace 1: point 13, OFF at start (~3.7 s, 7 steps, mid-hold *1*1*11/13/41## ignored)
        t1 = await _replay("trace_1_hold_off_point_13", 100.0)
        assert len(t1) == 8
        assert t1[0] == {
            "event": LIGHT_HOLD_EVENT_START,
            "where": "13",
            "what": 30,
            "direction": LIGHT_HOLD_DIRECTION_UP,
            "repeat_count": 1,
            "hold_duration": 0.5,
            "step_elapsed": 0.0,
            "gateway_mac": MAC_PRIMARY,
            "entry_id": entry.entry_id,
            "message": "*1*1000#30*13##",
        }
        assert t1[3]["event"] == LIGHT_HOLD_EVENT_REPEAT
        assert t1[3]["repeat_count"] == 4
        assert t1[3]["hold_duration"] == 2.07
        assert t1[3]["step_elapsed"] == 1.57
        # Step 5 crosses 2.5 s at 2.650 s
        assert t1[4]["repeat_count"] == 5
        assert t1[4]["hold_duration"] == 2.65
        assert t1[4]["step_elapsed"] == 2.15
        # Step 7 at 3.620 s after mid-hold room-on status frames
        assert t1[6]["repeat_count"] == 7
        assert t1[6]["hold_duration"] == 3.62
        assert t1[6]["step_elapsed"] == 3.12
        # Inferred release carries last step duration (not +1.2 s timeout)
        assert t1[7]["event"] == LIGHT_HOLD_EVENT_RELEASE
        assert t1[7]["repeat_count"] == 7
        assert t1[7]["hold_duration"] == 3.62
        assert t1[7]["step_elapsed"] == 3.12
        assert t1[7]["message"] == "*1*1000#30*13##"

        # Trace 2: point 12, OFF at start (~6.3 s, 12 steps, crosses 2.5 s and 5.0 s)
        t2 = await _replay("trace_2_hold_off_point_12", 200.0)
        assert len(t2) == 13
        assert t2[0]["hold_duration"] == 0.5
        assert t2[4]["repeat_count"] == 5
        assert t2[4]["hold_duration"] == 2.59
        assert t2[9]["repeat_count"] == 10
        assert t2[9]["hold_duration"] == 5.21
        assert t2[11]["repeat_count"] == 12
        assert t2[11]["hold_duration"] == 6.23
        assert t2[12]["event"] == LIGHT_HOLD_EVENT_RELEASE
        assert t2[12]["repeat_count"] == 12
        assert t2[12]["hold_duration"] == 6.23
        assert t2[12]["step_elapsed"] == 5.73

        # Trace 3: point 12, ON at start (short press ignored, 13x #31 down steps)
        t3 = await _replay("trace_3_hold_on_point_12", 300.0)
        assert len(t3) == 14
        assert t3[0]["event"] == LIGHT_HOLD_EVENT_START
        assert t3[0]["what"] == 31
        assert t3[0]["direction"] == LIGHT_HOLD_DIRECTION_DOWN
        assert t3[0]["hold_duration"] == 0.5
        assert t3[4]["repeat_count"] == 5
        assert t3[4]["hold_duration"] == 2.6
        assert t3[9]["repeat_count"] == 10
        assert t3[9]["hold_duration"] == 5.19
        assert t3[12]["repeat_count"] == 13
        assert t3[12]["hold_duration"] == 6.79
        assert t3[13]["event"] == LIGHT_HOLD_EVENT_RELEASE
        assert t3[13]["repeat_count"] == 13
        assert t3[13]["hold_duration"] == 6.79
        assert t3[13]["step_elapsed"] == 6.29

        # Trace 4: point 25 short press -> zero hold events
        t4 = await _replay("trace_4_short_press_point_25", 400.0)
        assert t4 == []
    finally:
        unsub()


@pytest.mark.asyncio
async def test_existing_real_hardware_traces_mh201_mh200n_h4890_f461(
    hass: HomeAssistant,
) -> None:
    """Replay existing MH201, MH200N, H4890, and F461 traces through LightHoldTracker."""
    for model, trace_path, expect_starts, expect_reversals in (
        ("MH201", MH201_PR828_TRACE, True, True),
        ("MH200N", MH200N_767_TRACE, True, False),
        ("H4890", H4890_453_TRACE, True, True),
        ("F461", F461_NOV04_TRACE, False, False),
    ):
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        _, handler = _make_handler(hass, model=model, firmware="2.0.11")
        clock = [0.0]
        handler._light_hold_tracker = LightHoldTracker(
            handler, monotonic_fn=lambda c=clock: c[0]
        )
        events, unsub = _collect_hold_events(hass)
        try:
            prev_ts: float | None = None
            for item in trace["frames"]:
                if item.get("direction") != "rx":
                    continue
                ts = float(item["timestamp"])
                if prev_ts is not None and ts - prev_ts >= HOLD_RELEASE_TIMEOUT_S:
                    await _fire_release_timeout(hass, clock, ts - prev_ts)
                else:
                    clock[0] = ts
                prev_ts = ts
                msg = OWNMessage.parse(item["raw"])
                if msg is not None:
                    await handler._process_message(msg)
            await hass.async_block_till_done()
            await _fire_release_timeout(hass, clock)

            starts = [e for e in events if e["event"] == LIGHT_HOLD_EVENT_START]
            releases = [e for e in events if e["event"] == LIGHT_HOLD_EVENT_RELEASE]
            if expect_starts:
                assert len(starts) >= 2, model
                assert len(starts) == len(releases), model
            else:
                # F461 trace contains only plain *1*30/*1*31 frames -> zero holds
                assert events == [], model
            if expect_reversals:
                # At least one pair of back-to-back release + start on opposite direction
                assert any(
                    events[idx]["event"] == LIGHT_HOLD_EVENT_RELEASE
                    and events[idx + 1]["event"] == LIGHT_HOLD_EVENT_START
                    and events[idx]["where"] == events[idx + 1]["where"]
                    and events[idx]["direction"] != events[idx + 1]["direction"]
                    for idx in range(len(events) - 1)
                ), model
        finally:
            unsub()


@pytest.mark.parametrize(
    ("who13_fw", "handler_fw", "expected"),
    (
        ("2.0.54", "", (2, 0, 54)),
        ("020054", "", (2, 0, 54)),
        (None, "4.9", (4, 9, 0)),
        (None, "5.0", (5, 0, 0)),
        ("6.0.11", "2.0.54", (6, 0, 11)),
        ("", "2.0.54", (2, 0, 54)),
        ("", "", None),
        (None, "   ", None),
        (None, None, None),
        (None, "unknown", None),
        (None, "v2", None),
        (None, "4", None),
        (None, "0.0.0", None),
        (None, "0.0", None),
        (None, "000000", None),
        (None, 123, None),
        (None, True, None),
        (None, "\u0662.\u0660.\u0665\u0664", None),
    ),
)
def test_parse_gateway_firmware_fail_closed(
    who13_fw: Any,
    handler_fw: Any,
    expected: tuple[int, int, int] | None,
) -> None:
    """Verify strict fail-closed firmware parsing for the H4684 < 5.0 gate."""
    stub = SimpleNamespace(_who13={"firmware": who13_fw}, firmware=handler_fw)
    assert _parse_gateway_firmware(stub) == expected


def test_lgrmh200n_model_spelling_not_misclassified_as_mh200() -> None:
    """Ensure LGRMH200N resolves to MH200N rather than Gen A MH200."""
    assert _resolve_model_key("LGRMH200N") == "MH200N"
    assert _resolve_model_key("LGRMH200") == "MH200"


@pytest.mark.parametrize(
    ("model", "firmware", "raw_frame", "expected"),
    (
        # Standard strict gateways: 1000# accepted, plain rejected
        ("MyHomeServer1", "2.87.13", "*1*1000#30*12##", 30),
        ("MyHomeServer1", "2.87.13", "*1*1000#31#100#50*12##", 31),
        ("MyHomeServer1", "2.87.13", "*1*30*12##", None),
        ("MyHomeServer1", "2.87.13", "*1*30#10#1*12##", None),
        ("MH200N", "1.1.8", "*1*1000#30*12##", 30),
        ("MH200N", "1.1.8", "*1*30*12##", None),
        ("LGRMH200N", "1.1.8", "*1*1000#30*12##", 30),
        ("LGRMH200N", "1.1.8", "*1*30*12##", None),
        ("F455", "1.0.76", "*1*1000#30*12##", 30),
        ("F455", "1.0.76", "*1*30*12##", None),
        ("L4686SDK", "1.20.1", "*1*1000#30*12##", 30),
        ("L4686SDK", "1.20.1", "*1*1000#31*12##", 31),
        ("L4686SDK", "1.20.1", "*1*1000#30*12#4#02##", 30),
        ("L4686SDK", "1.20.1", "*1*1000#31*12#4#02##", 31),
        ("L4686SDK", "1.20.1", "*1*30*12##", None),
        ("L4686SDK", "1.20.1", "*1*31*12##", None),
        ("L4686SDK", "1.20.1", "*1*31*12#4#02##", None),
        ("L4686SDK", "1.20.1", "*1*30#10#1*12##", None),
        ("F454", "2.0.51", "*1*30*12##", None),
        ("F461", "2.0.11", "*1*30*12##", None),
        ("F452", "1.0.0", "*1*30*12##", None),
        ("Generic", "", "*1*30*12##", None),
        # Profile Fallback #1: MH200 and H4684 < 5.0
        ("MH200", "2.1.2", "*1*30*12##", 30),
        ("MH200", "2.1.2", "*1*31*12##", 31),
        ("H4684", "2.0.54", "*1*30*12##", 30),
        ("H4684", "020054", "*1*31*12##", 31),
        ("H4684", "4.9", "*1*30*12##", 30),
        ("H4684", "5.0", "*1*30*12##", None),
        ("H4684", "6.0.11", "*1*30*12##", None),
        ("H4684", "", "*1*30*12##", None),
        ("H4684", "unknown", "*1*30*12##", None),
        ("H4684", "0.0.0", "*1*30*12##", None),
        ("H4684", "6.0.11", "*1*1000#30*12##", 30),
        # Profile Fallback #2: MH202 parameterized 20D (len(what_param) >= 2)
        ("MH202", "1.0.24", "*1*1000#30*12##", 30),
        ("MH202", "1.0.24", "*1*30#10#1*12##", 30),
        ("MH202", "1.0.24", "*1*31#100#50*12##", 31),
        ("MH202", "1.0.24", "*1*30*12##", None),
        ("MH202", "1.0.24", "*1*30#10*12##", None),
        # Non-step or dimension frames always rejected
        ("MH200", "2.1.2", "*1*1*12##", None),
        ("MH200", "2.1.2", "*1*1000#1*12##", None),
        ("MH200", "2.1.2", "*#1*12*1*150*0##", None),
        ("MH200", "2.1.2", "*2*1000#1*12##", None),
    ),
)
def test_gateway_profile_step_acceptance_matrix(
    hass: HomeAssistant,
    model: str,
    firmware: str,
    raw_frame: str,
    expected: int | None,
) -> None:
    """Verify Firmware-Oracle-derived receiving-gateway acceptance rules."""
    _, handler = _make_handler(hass, model=model, firmware=firmware)
    msg = OWNMessage.parse(raw_frame)
    assert _accepts_step_frame(handler, msg) == expected


def test_accepts_step_frame_rejects_zigbee_and_bool_what(hass: HomeAssistant) -> None:
    """Reject OpenZigBee gateways, boolean effective_what, and non-event objects."""
    _, zb_handler = _make_handler(
        hass, model="Legrand 3578", firmware="", serial_port="/dev/ttyUSB0"
    )
    assert _accepts_step_frame(zb_handler, OWNMessage.parse("*1*1000#30*12##")) is None
    assert _accepts_step_frame(zb_handler, OWNMessage.parse("*1*30*12##")) is None

    _, scs_handler = _make_handler(hass)
    assert _accepts_step_frame(scs_handler, None) is None
    fake_bool = OWNMessage.parse("*1*1000#30*12##")
    assert isinstance(fake_bool, OWNLightingEvent)
    with patch.object(OWNLightingEvent, "effective_what", True):
        assert _accepts_step_frame(scs_handler, fake_bool) is None


@pytest.mark.asyncio
async def test_retry_dedup_invariants_and_release_timer(hass: HomeAssistant) -> None:
    """Dropped < 0.28 s retries must NOT advance last_step_at or reset the 1.2 s timer."""
    _, handler = _make_handler(hass)
    clock = [10.0]
    tracker = LightHoldTracker(handler, monotonic_fn=lambda: clock[0])
    events, unsub = _collect_hold_events(hass)
    try:
        step = OWNMessage.parse("*1*1000#30*13##")
        assert tracker.observe(step) is True
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0]["event"] == LIGHT_HOLD_EVENT_START

        # Retry at +0.20 s (< 0.28 s): absorbed, NO event, last_step_at stays 10.0, timer NOT reset
        clock[0] = 10.20
        assert tracker.observe(step) is True
        await hass.async_block_till_done()
        assert len(events) == 1
        assert tracker._sessions["13"].last_step_at == 10.0

        # Fast real H4890 step at +0.395 s (0.395 - 10.0 >= 0.28): MUST be accepted!
        clock[0] = 10.395
        assert tracker.observe(step) is True
        await hass.async_block_till_done()
        assert len(events) == 2
        assert events[1]["event"] == LIGHT_HOLD_EVENT_REPEAT
        assert events[1]["repeat_count"] == 2
        assert events[1]["step_elapsed"] == 0.395
        assert events[1]["hold_duration"] == 0.895

        # Exact boundary dt == 0.28 s accepted (10.5 -> 10.78 avoids binary float undershoot)
        clock[0] = 10.5
        assert tracker.observe(step) is True  # still < 0.28 after 10.395 -> dropped retry
        assert tracker._sessions["13"].last_step_at == 10.395
        clock[0] = 10.676  # >= 10.395 + 0.28
        assert tracker.observe(step) is True
        await hass.async_block_till_done()
        assert len(events) == 3
        assert events[2]["repeat_count"] == 3

        # Exact binary-safe 0.28 boundary: 10.78 - 10.5 >= 0.28
        clock[0] = 11.0
        assert tracker.observe(step) is True
        assert tracker._sessions["13"].last_step_at == 11.0
        clock[0] = 11.0 + HOLD_RETRY_DEDUP_S + 0.001
        assert tracker.observe(step) is True
        await hass.async_block_till_done()
        assert len(events) == 5
        assert events[4]["repeat_count"] == 5

        # Retry at +0.20 s after step 5 must NOT extend the 1.2 s timer!
        t_step5 = clock[0]
        clock[0] = t_step5 + 0.20
        assert tracker.observe(step) is True
        assert tracker._sessions["13"].last_step_at == t_step5

        # Advancing 1.05 s more (total 1.25 s after step 5, only 1.05 s after retry) MUST fire release!
        await _fire_release_timeout(hass, clock, 1.05)
        assert len(events) == 6
        assert events[5]["event"] == LIGHT_HOLD_EVENT_RELEASE
        assert events[5]["repeat_count"] == 5
        assert events[5]["step_elapsed"] == round(t_step5 - 10.0, 3)
        assert events[5]["hold_duration"] == round(
            HOLD_INITIAL_STEP_OFFSET_S + (t_step5 - 10.0), 3
        )
    finally:
        unsub()


@pytest.mark.asyncio
async def test_direction_reversal_reentrancy_and_stale_timeout(
    hass: HomeAssistant,
) -> None:
    """Opposite-direction step flushes old release safely even under re-entrant listeners."""
    _, handler = _make_handler(hass)
    clock = [50.0]
    tracker = LightHoldTracker(handler, monotonic_fn=lambda: clock[0])
    events, unsub = _collect_hold_events(hass)
    try:
        up = OWNMessage.parse("*1*1000#30*12##")
        down = OWNMessage.parse("*1*1000#31*12##")

        assert tracker.observe(up) is True
        clock[0] = 50.52
        assert tracker.observe(up) is True
        old_session = tracker._sessions["12"]

        # Reversal at +0.94 s (< 1.2 s) flushes hold_release(up) then hold_start(down)
        clock[0] = 51.46
        assert tracker.observe(down) is True
        await hass.async_block_till_done()
        assert [e["event"] for e in events] == [
            LIGHT_HOLD_EVENT_START,
            LIGHT_HOLD_EVENT_REPEAT,
            LIGHT_HOLD_EVENT_RELEASE,
            LIGHT_HOLD_EVENT_START,
        ]
        assert events[2]["direction"] == LIGHT_HOLD_DIRECTION_UP
        assert events[2]["repeat_count"] == 2
        assert events[2]["hold_duration"] == 1.02
        assert events[3]["direction"] == LIGHT_HOLD_DIRECTION_DOWN
        assert events[3]["repeat_count"] == 1
        assert events[3]["hold_duration"] == 0.5

        # Calling stale timeout handler for replaced session is a safe no-op
        tracker._handle_release_timeout(hass, "12", old_session)
        await hass.async_block_till_done()
        assert len(events) == 4
        assert "12" in tracker._sessions

        # Re-entrant mutation during hold_release: listener cancels tracker before hold_start
        @callback
        def _reentrant_cancel(event: Event) -> None:
            if (
                event.data.get("event") == LIGHT_HOLD_EVENT_RELEASE
                and event.data.get("direction") == LIGHT_HOLD_DIRECTION_DOWN
            ):
                tracker.cancel_all()

        unsub_re = hass.bus.async_listen(EVENT_LIGHT_HOLD, _reentrant_cancel)
        try:
            clock[0] = 52.0
            assert tracker.observe(up) is True
            await hass.async_block_till_done()
            # hold_release fired, reentrant cancel cleared session -> stale hold_start skipped
            assert events[-1]["event"] == LIGHT_HOLD_EVENT_RELEASE
            assert events[-1]["direction"] == LIGHT_HOLD_DIRECTION_DOWN
            assert tracker._sessions == {}
        finally:
            unsub_re()
    finally:
        unsub()


@pytest.mark.asyncio
async def test_f422_routing_expose_exclusion_and_who14_lock_passthrough(
    hass: HomeAssistant,
) -> None:
    """Verify F422 #4#01 normalization, Expose #4#1 exclusion, and WHO=14 lock pass-through."""
    entry, handler = _make_handler(hass)
    clock = [100.0]
    handler._light_hold_tracker = LightHoldTracker(handler, monotonic_fn=lambda: clock[0])
    events, unsub = _collect_hold_events(hass)
    try:
        # 1. F422 local bus frame emits canonical #4#01
        await handler._process_message(OWNMessage.parse("*1*1000#30*12#4#01##"))
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0]["where"] == "12#4#01"
        await _fire_release_timeout(hass, clock)
        events.clear()

        # 2. Expose binding configured with unpadded "12#4#1" excludes "12#4#01"
        expose_mgr = ExposeManager(
            hass,
            entry,
            gateway=handler,
            yaml_configs=[
                {"who": 1, "where": "12#4#1", "entity_id": "light.virtual_bus1"}
            ],
        )
        entry.runtime_data.expose_manager = expose_mgr
        assert (
            handler._light_hold_tracker.observe(
                OWNMessage.parse("*1*1000#30*12#4#01##")
            )
            is False
        )
        await hass.async_block_till_done()
        assert events == []

        # 3. WHO=14 actuator lock on point 13 does NOT suppress wall-control hold triggers
        await handler._process_message(OWNMessage.parse("*14*0*13##"))
        assert handler._actuator_locks.is_locked("13") is True
        await handler._process_message(OWNMessage.parse("*1*1000#30*13##"))
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0]["where"] == "13"
        assert events[0]["event"] == LIGHT_HOLD_EVENT_START
    finally:
        unsub()


@pytest.mark.asyncio
async def test_single_owner_warm_standby_failover_failback_and_delegated_secondary(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify single-owner failover/failback, delegated WHO=1 double-failover, and debug log."""
    pri_entry, pri_gw = _make_handler(
        hass,
        model="MyHomeServer1",
        mac=MAC_PRIMARY,
        firmware="2.87.13",
        entry_id="pri_entry",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
        },
        connected=True,
    )
    stb_entry, stb_gw = _make_handler(
        hass,
        model="MH200",
        mac=MAC_STANDBY,
        firmware="2.1.2",
        entry_id="stb_entry",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
        },
        connected=True,
    )
    clock = [200.0]
    pri_gw._light_hold_tracker = LightHoldTracker(pri_gw, monotonic_fn=lambda: clock[0])
    stb_gw._light_hold_tracker = LightHoldTracker(stb_gw, monotonic_fn=lambda: clock[0])
    events, unsub = _collect_hold_events(hass)
    try:
        # Step 1 on Primary (MyHomeServer1 -> 1000#30)
        with caplog.at_level(logging.DEBUG):
            await pri_gw._process_message(OWNMessage.parse("*1*1000#30*13##"))
        await hass.async_block_till_done()
        assert "Handled WHO=1 wall-control hold step translation" in caplog.text
        assert "Ignoring translation message `*1*1000#30*13##`" not in caplog.text
        assert len(events) == 1
        assert events[0]["repeat_count"] == 1
        assert events[0]["gateway_mac"] == MAC_PRIMARY
        assert events[0]["entry_id"] == pri_entry.entry_id

        # Primary drops -> Standby (MH200) takes over mid-hold with plain *1*30*13##
        pri_gw.is_connected = False
        clock[0] = 200.52
        await stb_gw._process_message(OWNMessage.parse("*1*30*13##"))
        await hass.async_block_till_done()
        assert len(events) == 2
        assert events[1]["event"] == LIGHT_HOLD_EVENT_REPEAT
        assert events[1]["repeat_count"] == 2
        assert events[1]["gateway_mac"] == MAC_PRIMARY
        assert events[1]["entry_id"] == pri_entry.entry_id
        assert stb_gw._light_hold_tracker._sessions == {}

        # Primary reconnects mid-hold -> continues the SAME session seamlessly
        pri_gw.is_connected = True
        clock[0] = 201.04
        await pri_gw._process_message(OWNMessage.parse("*1*1000#30*13##"))
        await hass.async_block_till_done()
        assert len(events) == 3
        assert events[2]["event"] == LIGHT_HOLD_EVENT_REPEAT
        assert events[2]["repeat_count"] == 3

        await _fire_release_timeout(hass, clock)
        assert len(events) == 4
        assert events[3]["event"] == LIGHT_HOLD_EVENT_RELEASE
        assert events[3]["repeat_count"] == 3
        assert events[3]["gateway_mac"] == MAC_PRIMARY

        # Delegated WHO=1 Secondary double-failover (Primary & Secondary both offline)
        events.clear()
        sec_entry, sec_gw = _make_handler(
            hass,
            model="F454",
            mac=MAC_SECONDARY,
            firmware="2.0.51",
            entry_id="sec_entry",
            options={
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
                CONF_DELEGATED_WHOS: [1],
            },
            connected=False,
        )
        pri_gw.is_connected = False
        dev_reg = dr.async_get(hass)
        dev_reg.async_get_or_create(
            config_entry_id=sec_entry.entry_id,
            identifiers={(DOMAIN, f"{MAC_SECONDARY}-1-21")},
            name="Delegated Light 21",
        )
        # Point 21 exists ONLY on Secondary -> attributed to Secondary
        clock[0] = 210.0
        await stb_gw._process_message(OWNMessage.parse("*1*30*21##"))
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0]["gateway_mac"] == MAC_SECONDARY
        assert events[0]["entry_id"] == sec_entry.entry_id

        # Point 22 exists on BOTH Secondary and Primary -> attributed to Primary
        dev_reg.async_get_or_create(
            config_entry_id=sec_entry.entry_id,
            identifiers={(DOMAIN, f"{MAC_SECONDARY}-1-22")},
            name="Sec Light 22",
        )
        dev_reg.async_get_or_create(
            config_entry_id=pri_entry.entry_id,
            identifiers={(DOMAIN, f"{MAC_PRIMARY}-1-22")},
            name="Pri Light 22",
        )
        clock[0] = 210.1
        await stb_gw._process_message(OWNMessage.parse("*1*30*22##"))
        await hass.async_block_till_done()
        assert events[-1]["gateway_mac"] == MAC_PRIMARY
        assert events[-1]["entry_id"] == pri_entry.entry_id

        # Standby calling its own tracker directly resolves primary_gw (when loaded) or self (when unloaded)
        events.clear()
        clock[0] = 220.0
        assert stb_gw._light_hold_tracker.observe(OWNMessage.parse("*1*30*21##")) is True
        await hass.async_block_till_done()
        assert events[-1]["gateway_mac"] == MAC_SECONDARY
        stb_gw._light_hold_tracker.cancel_all()

        # When primary is unloaded/missing, standby tracker falls back to standby MAC
        pri_entry.runtime_data = None
        events.clear()
        clock[0] = 230.0
        assert stb_gw._light_hold_tracker.observe(OWNMessage.parse("*1*30*33##")) is True
        await hass.async_block_till_done()
        assert events[-1]["gateway_mac"] == MAC_STANDBY
        assert events[-1]["entry_id"] == stb_entry.entry_id
        assert sec_gw is not None
    finally:
        unsub()


@pytest.mark.asyncio
async def test_tx_echo_guard_nack_but_out_overlapping_raw_str_and_bus_fanout(
    hass: HomeAssistant,
) -> None:
    """Verify NACK-but-OUT, pre-wire cancel, overlapping sends, raw str, and bus-wide fan-out."""
    loop = asyncio.get_running_loop()
    pri_entry, handler = _make_handler(hass, model="MH202", firmware="1.0.24")
    clock = [500.0]
    tracker = LightHoldTracker(handler, monotonic_fn=lambda: clock[0])
    handler._light_hold_tracker = tracker
    events, unsub = _collect_hold_events(hass)
    try:
        # 1. Queued command (future pending): absorbs echo even past 1.5 s while still queued
        pending_fut: asyncio.Future[float] = loop.create_future()
        handler._command_pool.send = AsyncMock(return_value=pending_fut)
        written = await handler.send(OWNLightingCommand.parse("*1*30*12##"))
        assert written is pending_fut
        clock[0] = 505.0  # 5 s in queue -> still active because future not done
        assert tracker.observe(OWNMessage.parse("*1*1000#30*12##")) is True
        await hass.async_block_till_done()
        assert events == []

        # Future resolves -> 1.5 s post-write TTL starts from resolution time (505.0)
        pending_fut.set_result(505.0)
        await asyncio.sleep(0)  # let done callback run
        clock[0] = 506.4
        assert tracker.observe(OWNMessage.parse("*1*1000#30*12##")) is True
        clock[0] = 506.6  # expired (> 1.5 s after 505.0) -> real hold now passes!
        assert tracker.observe(OWNMessage.parse("*1*1000#30*12##")) is True
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0]["event"] == LIGHT_HOLD_EVENT_START
        tracker.cancel_all()
        events.clear()

        # 2. NACK-but-OUT: cancelled future WITHOUT _not_written=True MUST keep 1.5 s guard
        #    even if the bus echo arrives before loop.call_soon runs the done callback!
        nack_fut: asyncio.Future[float] = loop.create_future()
        handler._command_pool.send = AsyncMock(return_value=nack_fut)
        await handler.send(OWNLightingCommand.parse("*1*30*13##"), is_cancel=True)
        clock[0] = 510.0
        nack_fut.cancel()  # simulates _cancel_written(task, not_written=False)
        clock[0] = 511.0
        assert tracker.observe(OWNMessage.parse("*1*1000#30*13##")) is True
        await hass.async_block_till_done()
        assert events == []

        # 2b. Pre-wire cancel (_not_written=True) checked BEFORE call_soon runs done callback
        #     must also immediately allow a real hold through without false absorption!
        pre_async: asyncio.Future[float] = loop.create_future()
        handler._command_pool.send = AsyncMock(return_value=pre_async)
        clock[0] = 515.0
        await handler.send(OWNLightingCommand.parse("*1*31*19##"))
        setattr(pre_async, "_not_written", True)
        pre_async.cancel()
        assert tracker.observe(OWNMessage.parse("*1*1000#31*19##")) is True
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0]["where"] == "19"
        tracker.cancel_all()
        events.clear()

        # 3. Pre-wire cancel (_not_written=True, already done synchronously): disarms IMMEDIATELY
        pre_cancelled: asyncio.Future[float] = loop.create_future()
        setattr(pre_cancelled, "_not_written", True)
        pre_cancelled.cancel()
        handler._command_pool.send = AsyncMock(return_value=pre_cancelled)
        clock[0] = 520.0
        await handler.send(OWNLightingCommand.parse("*1*31*14##"))
        assert tracker.observe(OWNMessage.parse("*1*1000#31*14##")) is True
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0]["where"] == "14"
        tracker.cancel_all()
        events.clear()

        # 4. Overlapping sends: cancelling send #2 (_not_written=True) must NOT wipe send #1
        clock[0] = 530.0
        fut1: asyncio.Future[float] = loop.create_future()
        fut1.set_result(530.0)
        fut2: asyncio.Future[float] = loop.create_future()
        setattr(fut2, "_not_written", True)
        fut2.cancel()
        h1 = tracker.arm_outbound_command("*1*30*15##")
        tracker.attach_outbound_future(h1, fut1)
        h2 = tracker.arm_outbound_command("*1*30#10#1*15##")
        tracker.attach_outbound_future(h2, fut2)
        clock[0] = 530.5
        assert tracker.observe(OWNMessage.parse("*1*1000#30*15##")) is True
        await hass.async_block_till_done()
        assert events == []
        # Adding another guard after expiry prunes stale entries; removing missing key is safe
        clock[0] = 535.0
        h3 = tracker.arm_outbound_command("*1*30*15##")
        assert len(tracker._tx_guards[("15", 30)]) == 1
        tracker.disarm_outbound_guard(h3)
        tracker._remove_tx_guard(("15", 30), h3[0][2])

        # 5. Pre-queue exception in _command_pool.send disarms guard via finally
        handler._command_pool.send = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await handler.send(OWNLightingCommand.parse("*1*30*16##"))
        assert ("16", 30) not in tracker._tx_guards

        # 6. Non-Future return from send() arms finite 1.5 s expiry safely; empty handles no-op
        handler._command_pool.send = AsyncMock(return_value=None)
        clock[0] = 540.0
        await handler.send(OWNLightingCommand.parse("*1*30*17##"))
        assert tracker._is_tx_echo_guarded("17", 30, 541.0) is True
        assert tracker._is_tx_echo_guarded("17", 30, 541.0 + HOLD_TX_ECHO_GUARD_S) is False
        tracker.attach_outbound_future([], fut1)

        # 7. Non-step / invalid / ZigBee / broadcast outbound frames arm nothing
        assert tracker.arm_outbound_command("garbage") == []
        assert tracker.arm_outbound_command(OWNLightingCommand.parse("*1*1*12##")) == []
        assert tracker.arm_outbound_command(OWNLightingCommand.parse("*#1*12*1##")) == []
        assert tracker.arm_outbound_command(OWNLightingCommand.parse("*1*30*0##")) == []
        _, zb_gw = _make_handler(
            hass, model="Legrand 3578", mac="00:03:50:11:03:88", serial_port="/dev/ttyUSB1"
        )
        assert zb_gw._light_hold_tracker.arm_outbound_command("*1*30*12##") == []

        # 8. Bus-wide fan-out when Primary is UNLOADED: Secondary + Standby share bus_group
        pri_entry.runtime_data = None
        _, sec_gw = _make_handler(
            hass,
            model="F454",
            mac=MAC_SECONDARY,
            options={
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
                CONF_DELEGATED_WHOS: [1],
            },
        )
        _, stb_gw = _make_handler(
            hass,
            model="MH200",
            mac=MAC_STANDBY,
            options={
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_STANDBY,
                CONF_PRIMARY_GATEWAY: MAC_PRIMARY,
            },
        )
        _, other_gw = _make_handler(hass, model="MH200", mac=MAC_OTHER_BUS)
        sec_gw._light_hold_tracker = LightHoldTracker(sec_gw, monotonic_fn=lambda: clock[0])
        stb_gw._light_hold_tracker = LightHoldTracker(stb_gw, monotonic_fn=lambda: clock[0])
        other_gw._light_hold_tracker = LightHoldTracker(
            other_gw, monotonic_fn=lambda: clock[0]
        )
        clock[0] = 600.0
        bus_handles = sec_gw._light_hold_tracker.arm_outbound_command("*1*30*18##")
        assert len(bus_handles) == 2
        assert stb_gw._light_hold_tracker.observe(OWNMessage.parse("*1*30*18##")) is True
        await hass.async_block_till_done()
        assert events == []
        # Unrelated bus is NOT guarded
        assert other_gw._light_hold_tracker.observe(OWNMessage.parse("*1*30*18##")) is True
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0]["gateway_mac"] == MAC_OTHER_BUS
    finally:
        unsub()


@pytest.mark.asyncio
async def test_edge_guards_teardown_and_missing_attributes(
    hass: HomeAssistant,
) -> None:
    """Verify close_listener silent cancel, optional entry_id, missing hass, and accessor safety."""
    assert light_hold_tracker_of(None) is None
    assert light_hold_tracker_of(SimpleNamespace()) is None
    assert light_hold_tracker_of(MagicMock()) is None

    _, handler = _make_handler(hass)
    # Default monotonic clock runs cleanly
    events, unsub = _collect_hold_events(hass)
    try:
        assert handler._light_hold_tracker.observe(OWNMessage.parse("*1*1000#30*0##")) is False
        assert handler._light_hold_tracker.observe(OWNMessage.parse("*1*1000#30*4##")) is False
        assert handler._light_hold_tracker.observe(OWNMessage.parse("*1*1000#30*#1##")) is False
        assert handler._light_hold_tracker.observe(OWNMessage.parse("*1*1000#30*13##")) is True
        await hass.async_block_till_done()
        assert len(events) == 1

        # close_listener cancels pending timers silently (NO hold_release fired)
        await handler.close_listener()
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=HOLD_RELEASE_TIMEOUT_S + 1.0)
        )
        await hass.async_block_till_done()
        assert len(events) == 1

        # Handler without entry_id omits entry_id from event payload
        no_entry_stub = SimpleNamespace(
            hass=hass,
            mac=MAC_PRIMARY,
            config_entry=None,
            _model_key="MYHOMESERVER1",
            is_standby=False,
        )
        t_no_entry = LightHoldTracker(no_entry_stub)  # type: ignore[arg-type]
        assert t_no_entry.observe(OWNMessage.parse("*1*1000#30*14##")) is True
        await hass.async_block_till_done()
        assert "entry_id" not in events[-1]
        t_no_entry.cancel_all()

        # Handler without hass returns False cleanly
        no_hass_stub = SimpleNamespace(
            hass=None,
            mac=MAC_PRIMARY,
            config_entry=None,
            _model_key="MYHOMESERVER1",
        )
        t_no_hass = LightHoldTracker(no_hass_stub)  # type: ignore[arg-type]
        assert t_no_hass.observe(OWNMessage.parse("*1*1000#30*14##")) is False
    finally:
        unsub()


@pytest.mark.asyncio
async def test_plain_what_30_31_guards_in_light_discovery_and_device_health(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Plain WHAT 30/31 (is_on=True) must not phantom-discover, flag state, or clear faults."""
    # 1. light._is_dim_step + route_foreign prevents phantom discovery and sensor hints
    step_up = OWNMessage.parse("*1*30*77##")
    step_down = OWNMessage.parse("*1*31*77##")
    step_20d = OWNMessage.parse("*1*30#10#1*77##")
    status_on = OWNMessage.parse("*1*1*77##")
    dim1 = OWNMessage.parse("*#1*77*1*150*0##")
    assert _is_dim_step(step_up) is True
    assert _is_dim_step(step_down) is True
    assert _is_dim_step(step_20d) is True
    assert _is_dim_step(SimpleNamespace(what="30", dimension=None)) is True
    assert _is_dim_step(status_on) is False
    assert _is_dim_step(dim1) is False

    entry, handler = _make_handler(hass, model="MH200", firmware="2.1.2")
    added: list[MyHOMELight] = []
    await async_setup_light(
        hass, entry, lambda ents, update=False: added.extend(ents)
    )
    # Mark address 78 as a motion sensor first, then send plain *1*30*78##
    with caplog.at_level(logging.INFO):
        await handler._process_message(OWNMessage.parse("*1*34*78##"))
        await handler._process_message(step_up)
        await handler._process_message(step_down)
        await handler._process_message(step_20d)
        await handler._process_message(OWNMessage.parse("*1*30*78##"))
        await hass.async_block_till_done()
    assert added == []
    assert "reports motion or illuminance" not in caplog.text

    # 2. discovery.message_has_state rejects plain WHAT 30/31 for Light, Switch, and generic
    class _DummyLight(LightEntity):
        _attr_supported_color_modes = {ColorMode.ONOFF}

    class _DummySwitch(SwitchEntity):
        pass

    light_ent = _DummyLight()
    switch_ent = _DummySwitch()
    assert message_has_state(light_ent, step_up) is False  # type: ignore[arg-type]
    assert message_has_state(light_ent, step_down) is False  # type: ignore[arg-type]
    assert message_has_state(switch_ent, step_up) is False  # type: ignore[arg-type]
    assert message_has_state(switch_ent, step_20d) is False  # type: ignore[arg-type]
    assert (
        message_has_state(
            switch_ent, SimpleNamespace(who=1, what="31", dimension=None, is_on=True)
        )  # type: ignore[arg-type]
        is False
    )
    assert message_has_state(light_ent, status_on) is True  # type: ignore[arg-type]
    assert message_has_state(switch_ent, status_on) is True  # type: ignore[arg-type]

    # 3. device_health._observe_lighting must NOT clear UNMAPPED_STATUS on plain WHAT 30/31
    health = handler.device_health
    health.report(Fault(1, "77", FaultKind.UNMAPPED_STATUS, "99"))
    assert (1, "77", FaultKind.UNMAPPED_STATUS) in health._active
    health._observe_lighting(step_up)
    health._observe_lighting(step_down)
    health._observe_lighting(step_20d)
    assert (1, "77", FaultKind.UNMAPPED_STATUS) in health._active
    # Genuine actuator ON status DOES clear UNMAPPED_STATUS
    health._observe_lighting(status_on)
    assert (1, "77", FaultKind.UNMAPPED_STATUS) not in health._active
