# privacy-check: allow-samples - redaction tests feed synthetic household PII to verify zero leakage
"""Tests for the lossless in-band OpenWebNet BusTraceRecorder (myhome_bus_trace_v1)."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.const import (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from OWNd.exceptions import OWNAuthError, OWNNackError, OWNTimeoutError
from OWNd.message import OWNCommand, OWNEvent, OWNMessage, OWNSignaling
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import async_remove_entry, async_setup_entry, async_unload_entry
from custom_components.myhome.const import (
    ATTR_GATEWAY,
    CONF_DEVICE_TYPE,
    CONF_FIRMWARE,
    CONF_MANUFACTURER,
    CONF_MANUFACTURER_URL,
    CONF_PIN_CODE,
    CONF_SSDP_LOCATION,
    CONF_SSDP_ST,
    CONF_UDN,
    DOMAIN,
    INTEGRATION_VERSION,
    SERVICE_BUS_RECORDING_STATUS,
    SERVICE_START_BUS_RECORDING,
    SERVICE_STOP_BUS_RECORDING,
)
from custom_components.myhome.diagnostics import async_get_config_entry_diagnostics
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.services import async_setup_services
from custom_components.myhome.trace_recorder import (
    TRACE_SCHEMA_VERSION,
    TRACE_SUBDIR,
    BusTraceRecorder,
    _choose_segment_path_sync,
    _extract_frame_semantics,
    _flush_batches_sync,
    _load_active_state_sync,
    _save_active_state_sync,
    async_cleanup_entry_trace_state,
    ensure_trace_recorder,
    trace_recorder_of,
)
from tests.conftest import attach_runtime
from tests.mock_gateway_harness import MockGatewayHarness


@pytest.fixture(autouse=True)
def _isolated_hass_config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    """Isolate hass.config.config_dir per test so shared testing_config stays untouched."""
    hass.config.config_dir = str(tmp_path)


def _read_gzip_jsonl(path: Path) -> list[dict]:
    """Read and parse all JSON lines from a .jsonl.gz trace segment."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _build_entry(
    hass: HomeAssistant,
    *,
    mac: str = "00:03:50:ab:cd:ef",
    host: str = "192.168.42.99",
    password: str | None = "987654",
    port: int = 20000,
    model: str = "MH200N",
    firmware: str = "2.0.1",
) -> MockConfigEntry:
    """Create and attach a MockConfigEntry with synthetic household fields."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Villa Vermeulen",
        unique_id=mac,
        data={
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_PASSWORD: password,
            CONF_PIN_CODE: "4321",
            CONF_MAC: mac,
            "id": mac,
            CONF_UDN: "uuid:secret-household-udn-9999",
            CONF_SSDP_LOCATION: f"http://{host}:49152/description.xml",
            CONF_SSDP_ST: "upnp:rootdevice",
            CONF_DEVICE_TYPE: "urn:schemas-bticino-it:device:myhome:1",
            CONF_FRIENDLY_NAME: "Vermeulen MH200N",
            CONF_MANUFACTURER: "BTicino S.p.A.",
            CONF_MANUFACTURER_URL: "https://www.bticino.com",
            CONF_NAME: model,
            CONF_FIRMWARE: firmware,
        },
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.asyncio
async def test_lossless_sub_200ms_duplicates_and_keepalives(hass: HomeAssistant) -> None:
    """Rapid <200ms duplicate frames and *#*1## keepalives are preserved before BusMonitor dedup."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = handler.trace_recorder

    await recorder.async_start(duration_hours=24.0, max_megabytes=10, redact=True)

    fake_event_session = MagicMock()
    fake_event_session.connect = AsyncMock(return_value={"Success": True})
    fake_event_session.is_connected = True
    fake_event_session.last_error = None

    burst_messages = [
        OWNEvent.parse("*1*1*12##"),
        OWNEvent.parse("*1*1*12##"),
        OWNEvent.parse("*1*1*12##"),
        OWNEvent.parse("*1*1*12#4#01##"),
        OWNSignaling("*#*1##"),
        OWNEvent.parse("*#4*1*0*0205##"),
    ]
    idx = 0

    async def _get_next():
        nonlocal idx
        if idx < len(burst_messages):
            msg = burst_messages[idx]
            idx += 1
            return msg
        handler._event_runner.close()
        return None

    fake_event_session.get_next = AsyncMock(side_effect=_get_next)
    fake_event_session.close = AsyncMock()

    with patch.object(handler, "_request_gateway_identity"), patch.object(
        handler, "_process_message", new_callable=AsyncMock
    ):
        await handler._event_runner._read_event_session(fake_event_session)

    handler._on_event_connection_state_change(False)
    status = await recorder.async_stop()
    assert status["active"] is False
    assert status["stop_reason"] == "stopped"

    # BusMonitor suppressed the two <200ms duplicates of *1*1*12## (only 4 unique frames kept)
    assert handler.bus_monitor.total_rx == 4
    # BusTraceRecorder kept all 6 frames losslessly
    assert status["event_rx_frames"] == 6
    assert status["frames_recorded"] == 6

    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    files = sorted(trace_dir.glob("myhome_trace_*.jsonl.gz"))
    assert len(files) == 1

    records = _read_gzip_jsonl(files[0])
    assert records[0]["type"] == "header"
    assert records[0]["schema"] == TRACE_SCHEMA_VERSION
    assert records[0]["gateway_model"] == "MH200N"
    assert records[0]["firmware_version"] == "2.0.1"
    assert records[0]["integration_version"] == INTEGRATION_VERSION
    assert records[0]["redacted"] is True

    seqs = [r["seq"] for r in records[1:]]
    assert seqs == list(range(1, len(seqs) + 1))

    session_events = [r["event"] for r in records if r["type"] == "session"]
    assert session_events == [
        "recording_started",
        "event_connected",
        "event_disconnected",
        "recording_stopped",
    ]

    frame_records = [r for r in records if r["type"] == "frame"]
    assert [f["raw"] for f in frame_records] == [
        "*1*1*12##",
        "*1*1*12##",
        "*1*1*12##",
        "*1*1*12#4#01##",
        "*#*1##",
        "*#4*1*0*0205##",
    ]
    assert frame_records[0]["dt_ms"] == 0.0
    assert frame_records[0]["who"] == "1"
    assert frame_records[0]["where"] == "12"
    assert frame_records[0]["what"] == "1"
    assert frame_records[0]["dimension"] is None
    assert frame_records[3]["where"] == "12#4#01"
    assert frame_records[4]["who"] is None
    assert frame_records[5]["who"] == "4"
    assert frame_records[5]["dimension"] == "0"


@pytest.mark.asyncio
async def test_command_worker_tap_tx_rx_outcomes_and_zero_extra_sockets(
    hass: HomeAssistant,
) -> None:
    """CommandWorkerPool records cmd_connected, TX, RX replies, cmd_done outcomes, and idle close."""
    harness = MockGatewayHarness()

    def _custom_gw(msg: str, _writer) -> str | None:
        if msg in ("*99*0##", "*99*1##"):
            return "*#*1##"
        if msg == "*#13**15##":
            return "*#13**15*44##*#*1##"
        if msg == "*1*1*21##":
            return "*#*1##"
        if msg == "*1*99*21##":
            return "*#*0##"
        return None

    harness.set_custom_handler(_custom_gw)
    port = await harness.start()
    try:
        entry = _build_entry(hass, host="127.0.0.1", password=None, port=port)
        handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
        handler._event_session_ready.set()

        # Pre-seed BusMonitor with *#13**15*44## so BusMonitor.has_frame_since() skips it,
        # proving BusTraceRecorder still captures the cmd RX reply losslessly!
        await handler.trace_recorder.async_start(duration_hours=1.0, max_megabytes=5)
        handler.bus_monitor.record_frame(direction="rx", raw="*#13**15*44##")

        worker = asyncio.create_task(handler.sending_loop(0))
        try:
            f_status = await handler.send_status_request(OWNCommand.parse("*#13**15##"))
            await asyncio.wait_for(asyncio.shield(f_status), timeout=5)

            f_cmd = await handler.send(OWNCommand.parse("*1*1*21##"))
            await asyncio.wait_for(asyncio.shield(f_cmd), timeout=5)

            f_nack = await handler.send_status_request(OWNCommand.parse("*1*99*21##"))
            await asyncio.wait({f_nack}, timeout=5)
        finally:
            await handler.send_buffer.put(None)
            await asyncio.wait_for(worker, timeout=5)

        await handler.trace_recorder.async_stop()
    finally:
        await harness.stop()

    # Only 1 TCP connection was opened on the gateway (zero extra sockets from trace_recorder!)
    session_handshakes = [m for m in harness.received_messages if m.startswith("*99*")]
    assert session_handshakes == ["*99*0##"]

    trace_file = next(Path(hass.config.path(TRACE_SUBDIR)).glob("myhome_trace_*.jsonl.gz"))
    records = _read_gzip_jsonl(trace_file)

    cmd_frames = [r for r in records if r["type"] == "frame" and r["channel"] == "cmd"]
    assert [(f["direction"], f["raw"]) for f in cmd_frames] == [
        ("tx", "*#13**15##"),
        ("rx", "*#13**15*44##"),
        ("tx", "*1*1*21##"),
        ("tx", "*1*99*21##"),
    ]

    cmd_sessions = [r for r in records if r["type"] == "session" and r["channel"] == "cmd"]
    assert [s["event"] for s in cmd_sessions] == [
        "cmd_connected",
        "cmd_done",
        "cmd_done",
        "cmd_done",
        "cmd_disconnected",
    ]
    assert cmd_sessions[1]["tx_raw"] == "*#13**15##"
    assert cmd_sessions[1]["outcome"] == "ack"
    assert cmd_sessions[1]["rx_frames"] == ["*#13**15*44##"]
    assert isinstance(cmd_sessions[1]["latency_ms"], float) and cmd_sessions[1]["latency_ms"] >= 0.0

    assert cmd_sessions[2]["tx_raw"] == "*1*1*21##"
    assert cmd_sessions[2]["outcome"] == "ack"
    assert cmd_sessions[2]["rx_frames"] == []

    assert cmd_sessions[3]["tx_raw"] == "*1*99*21##"
    assert cmd_sessions[3]["outcome"] == "nack"
    assert cmd_sessions[3]["rx_frames"] == []


@pytest.mark.asyncio
async def test_command_worker_idle_disconnect_desync_timeout_and_auth_outcomes(
    hass: HomeAssistant,
) -> None:
    """Verify cmd_done outcomes for FIFO desync, timeout, NACK partial replies, idle close, and auth refusal."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    handler._event_session_ready.set()
    await handler.trace_recorder.async_start(duration_hours=1.0, max_megabytes=5)

    mock_session = MagicMock()

    async def _connect():
        mock_session._stream_reader = object()
        mock_session._stream_writer = object()
        return {"Success": True}

    async def _close():
        mock_session._stream_reader = None
        mock_session._stream_writer = None

    mock_session.connect = AsyncMock(side_effect=_connect)
    mock_session.close = AsyncMock(side_effect=_close)
    mock_session.last_error = None

    call_idx = 0

    async def _send(message, is_status_request=False):
        nonlocal call_idx
        call_idx += 1
        raw = str(message)
        if call_idx == 1:
            mock_session.last_error = None
            return [OWNMessage.parse("*#4*2*0*0210##")]
        if call_idx == 2:
            await _close()
            mock_session.last_error = OWNTimeoutError("timeout", reason="command_timeout")
            return None
        if call_idx == 3:
            nack_err = OWNNackError(
                "nack", frame=raw, responses=[OWNMessage.parse("*#4*1*0*0205##")]
            )
            nack_err.reason = ""
            mock_session.last_error = nack_err
            return None
        if call_idx == 4:
            mock_session.last_error = RuntimeError("boom")
            return None
        mock_session.last_error = OWNAuthError("bad pw", reason="password_error")
        return None

    mock_session.send = AsyncMock(side_effect=_send)

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=mock_session),
        patch("custom_components.myhome.gateway.STATUS_TIMEOUT_BACKOFF", 0.0),
        patch.object(
            MyHOMEGatewayHandler,
            "command_session_idle_timeout",
            new_callable=lambda: property(lambda _self: 0.02),
        ),
        patch.object(entry, "async_start_reauth"),
    ):
        worker = asyncio.create_task(handler.sending_loop(0))
        await asyncio.sleep(0.05)

        for frame_s in ("*#4*1*0##", "*#1*11##", "*#4*1##"):
            fut = await handler.send_status_request(OWNCommand.parse(frame_s))
            await asyncio.wait({fut}, timeout=2)

        fut_err = await handler.send(OWNCommand.parse("*1*1*11##"))
        await asyncio.wait({fut_err}, timeout=2)

        fut_auth = await handler.send(OWNCommand.parse("*1*0*11##"))
        await asyncio.wait({fut_auth}, timeout=2)
        await asyncio.wait_for(worker, timeout=2)

    await handler.trace_recorder.async_stop()

    trace_file = next(Path(hass.config.path(TRACE_SUBDIR)).glob("myhome_trace_*.jsonl.gz"))
    records = _read_gzip_jsonl(trace_file)
    cmd_done = [r for r in records if r["type"] == "session" and r["event"] == "cmd_done"]
    assert [c["outcome"] for c in cmd_done] == [
        "fifo_desync",
        "command_timeout",
        "nack",
        "error",
        "password_error",
    ]
    assert cmd_done[2]["rx_frames"] == ["*#4*1*0*0205##"]


@pytest.mark.asyncio
async def test_redaction_zero_pii_on_disk_and_diagnostics(hass: HomeAssistant) -> None:
    """When redact=True, zero raw IP, MAC, password, PIN, UDN, ssdp_location, or OS paths hit disk."""
    mac = "00:03:50:ab:cd:ef"
    entry = _build_entry(hass, mac=mac)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    attach_runtime(hass, entry, mac, handler)

    expected_tag = hashlib.sha256(mac.encode("utf-8")).hexdigest()[:8]
    await handler.trace_recorder.async_start(duration_hours=24.0, max_megabytes=10, redact=True)
    assert handler.trace_recorder.gw_tag == expected_tag

    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#13**10*192*168*42*99##"
    )
    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#13**11*255*255*255*0##"
    )
    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#13**12*00*03*50*ab*cd*ef##"
    )
    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#13**13*192*168*42*1##"
    )
    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#13**50*192*168*42*1##"
    )
    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#13**51*192*168*42*53##"
    )
    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#13**#52*192*168*42*54##"
    )
    handler.trace_recorder.record_frame(
        channel="cmd", direction="tx", raw="*#987654##"
    )
    handler.trace_recorder.record_frame(
        channel="cmd", direction="tx", raw="*98*2##"
    )
    rb_hex = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"
    cproof_hex = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c4b5a69788796a5b4c3d2e1f0"
    handler.trace_recorder.record_frame(
        channel="cmd", direction="tx", raw=f"*#{rb_hex}*{cproof_hex}##"
    )
    handler.trace_recorder.record_frame(
        channel="event",
        direction="rx",
        raw="banner ip=192.168.42.99 mac=00:03:50:ab:cd:ef altmac=AA-BB-CC-DD-EE-FF pw=987654 pin=4321 udn=uuid:secret-household-udn-9999 url=http://192.168.42.99:49152/description.xml hosturl=https://myhome-local-box.lan:8443/api/status Villa Vermeulen",
    )
    # Valid WHO 18 power frame whose watt reading happens to match the digits of password must stay intact!
    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#18*51*113*987654##"
    )
    handler.trace_recorder.record_session(
        "cmd",
        "cmd_done",
        tx_raw="*#13**12##",
        outcome="ack",
        latency_ms=12.3456,
        rx_frames=["*#13**12*00*03*50*ab*cd*ef##"],
    )
    await handler.trace_recorder.async_flush()

    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    gz_files = list(trace_dir.glob("myhome_trace_*.jsonl.gz"))
    assert len(gz_files) == 1
    assert expected_tag in gz_files[0].name

    decompressed = gzip.decompress(gz_files[0].read_bytes()).decode("utf-8")
    state_file = trace_dir / f".active_recording_{entry.entry_id}.json"
    state_text = state_file.read_text(encoding="utf-8")
    diag = await async_get_config_entry_diagnostics(hass, entry)
    status = handler.trace_recorder.status()

    forbidden_pii = (
        "192.168.42",
        "00:03:50",
        "000350",
        "ab:cd:ef",
        "abcdef",
        "AA-BB-CC-DD-EE-FF",
        "4321",
        "uuid:secret-household-udn",
        "49152",
        "myhome-local-box.lan",
        "8443",
        rb_hex[:16],
        cproof_hex[:16],
        "*98*2##",
        "Vermeulen",
        str(hass.config.config_dir),
    )
    for corpus_name, corpus in (
        ("trace.jsonl.gz", decompressed),
        ("active_state.json", state_text),
        ("diagnostics", json.dumps(diag)),
        ("status", json.dumps(status)),
        ("filename", gz_files[0].name),
    ):
        for secret in forbidden_pii:
            assert secret.lower() not in corpus.lower(), f"{secret!r} leaked into {corpus_name}"

    records = [json.loads(line) for line in decompressed.splitlines() if line.strip()]
    frames = [r for r in records if r["type"] == "frame"]
    assert frames[0]["raw"] == "*#13**10*0*0*0*0##"
    assert frames[1]["raw"] == "*#13**11*0*0*0*0##"
    assert frames[2]["raw"] == "*#13**12*0*0*0*0*0*0##"
    assert frames[3]["raw"] == "*#13**13*0*0*0*0##"
    assert frames[4]["raw"] == "*#13**50*0*0*0*0##"
    assert frames[5]["raw"] == "*#13**51*0*0*0*0##"
    assert frames[6]["raw"] == "*#13**#52*0*0*0*0##"
    assert frames[7]["raw"] == "*#REDACTED##"
    assert frames[8]["raw"] == "*#REDACTED##"
    assert frames[9]["raw"] == "*#REDACTED##"
    assert "987654" not in frames[10]["raw"]
    assert frames[11]["raw"] == "*#18*51*113*987654##"

    cmd_done = [r for r in records if r["type"] == "session" and r["event"] == "cmd_done"][0]
    assert cmd_done["rx_frames"] == ["*#13**12*0*0*0*0*0*0##"]
    assert cmd_done["latency_ms"] == 12.346

    await handler.trace_recorder.async_stop()

    # Verify redact=False keeps raw MAC tag locally, but diagnostics STILL masks it!
    await handler.trace_recorder.async_start(duration_hours=1.0, max_megabytes=5, redact=False)
    assert handler.trace_recorder.gw_tag == "000350abcdef"
    handler.trace_recorder.record_frame(
        channel="event", direction="rx", raw="*#13**10*192*168*42*99##"
    )
    diag_unredacted = await async_get_config_entry_diagnostics(hass, entry)
    assert diag_unredacted["trace_recorder"]["gw_tag"] == expected_tag
    assert "000350abcdef" not in json.dumps(diag_unredacted["trace_recorder"])
    await handler.trace_recorder.async_stop()


@pytest.mark.asyncio
async def test_max_megabytes_hard_cap_auto_stop(hass: HomeAssistant) -> None:
    """Recording stops automatically with size_cap_reached without exceeding max_bytes on disk."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=2048)
    handler.trace_recorder = recorder

    await recorder.async_start(duration_hours=168.0, max_megabytes=1, redact=True)
    recorder._max_bytes = 4096

    for i in range(400):
        recorder.record_frame(
            channel="event",
            direction="rx",
            raw=f"*#4*{(i % 50) + 1}*0*0{200 + (i % 50)}##",
        )
        if i % 25 == 0:
            await asyncio.sleep(0)
        if not recorder.is_recording:
            break

    if recorder._flush_task is not None:
        await recorder._flush_task

    assert recorder.is_recording is False
    st = recorder.status()
    assert st["stop_reason"] == "size_cap_reached"

    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    state_file = trace_dir / f".active_recording_{entry.entry_id}.json"
    assert not state_file.exists()

    gz_file = trace_dir / st["current_file"]
    disk_size = gz_file.stat().st_size
    assert disk_size <= 4096
    assert st["bytes_written"] == disk_size

    records = _read_gzip_jsonl(gz_file)
    assert records[0]["type"] == "header"
    assert records[-1]["type"] == "session"
    assert records[-1]["event"] == "size_cap_reached"
    written_frames = [r for r in records if r["type"] == "frame"]
    assert len(written_frames) == st["frames_recorded"]


@pytest.mark.asyncio
async def test_duration_hours_auto_stop_timer_and_lazy_guard(hass: HomeAssistant) -> None:
    """Recording stops automatically with duration_reached on timer expiry and lazy epoch check."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = handler.trace_recorder

    await recorder.async_start(duration_hours=0.1, max_megabytes=10, redact=True)
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*11##")
    recorder._arm_duration_timer(0.01)
    await asyncio.sleep(0.05)
    if recorder._duration_task is not None:
        await recorder._duration_task

    # Calling _on_duration_reached when already inactive is a safe no-op
    recorder._on_duration_reached()

    assert recorder.is_recording is False
    st = recorder.status()
    assert st["stop_reason"] == "duration_reached"
    state_file = Path(hass.config.path(TRACE_SUBDIR)) / f".active_recording_{entry.entry_id}.json"
    assert not state_file.exists()

    gz_file = Path(hass.config.path(TRACE_SUBDIR)) / st["current_file"]
    records = _read_gzip_jsonl(gz_file)
    assert records[-1]["event"] == "duration_reached"

    # Also test lazy _end_epoch guard inside record_frame and record_session
    await recorder.async_start(duration_hours=1.0, max_megabytes=10)
    recorder._cancel_duration_timer()
    recorder._end_epoch = time.time() - 1.0
    recorder.record_frame(channel="event", direction="rx", raw="*1*0*11##")
    if recorder._duration_task is not None:
        await recorder._duration_task
    assert recorder.is_recording is False
    assert recorder.status()["stop_reason"] == "duration_reached"

    await recorder.async_start(duration_hours=1.0, max_megabytes=10)
    recorder._cancel_duration_timer()
    recorder._end_epoch = time.time() - 1.0
    recorder.record_session("event", "event_connected")
    if recorder._duration_task is not None:
        await recorder._duration_task
    assert recorder.is_recording is False


@pytest.mark.asyncio
async def test_auto_resume_across_entry_reload_and_daily_rotation(hass: HomeAssistant) -> None:
    """7-day recording persists across unload/restart (async_setup_entry) and rotates daily."""
    mac = "00:03:50:11:22:33"
    entry = _build_entry(hass, mac=mac)

    with (
        patch.object(MyHOMEGatewayHandler, "test", new_callable=AsyncMock, return_value={"Success": True}),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new_callable=AsyncMock),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new_callable=AsyncMock),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new_callable=AsyncMock),
        patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock),
        patch.object(hass.config_entries, "async_unload_platforms", new_callable=AsyncMock, return_value=True),
    ):
        assert await async_setup_entry(hass, entry) is True
        gw1 = entry.runtime_data.gateway
        assert entry.runtime_data.trace_recorder is gw1.trace_recorder

        await gw1.trace_recorder.async_start(duration_hours=168.0, max_megabytes=50, redact=True)
        gw1.trace_recorder.record_frame(channel="event", direction="rx", raw="*1*1*11##")
        gw1.trace_recorder.record_frame(channel="event", direction="rx", raw="*1*0*11##")

        # Simulate UTC midnight rollover on Day 2 before HA restart
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        with patch("custom_components.myhome.trace_recorder.datetime") as mock_dt:
            mock_dt.now.return_value = tomorrow
            mock_dt.fromtimestamp = datetime.fromtimestamp
            gw1.trace_recorder.record_frame(channel="event", direction="rx", raw="*2*1*21##")

        day1_last_seq = gw1.trace_recorder._seq

        # Unload entry (simulating HA restart on Day 3 of 7): flushes & keeps .active_recording_*.json
        assert await async_unload_entry(hass, entry) is True
        state_path = Path(hass.config.path(TRACE_SUBDIR)) / f".active_recording_{entry.entry_id}.json"
        assert state_path.is_file()

        # Re-setup entry: async_setup_entry must auto-resume recording with "recording_resumed"!
        assert await async_setup_entry(hass, entry) is True
        gw2 = entry.runtime_data.gateway
        assert gw2 is not gw1
        assert gw2.trace_recorder.is_recording is True
        assert await gw2.trace_recorder.async_resume_if_needed() is True

        gw2.trace_recorder.record_frame(channel="event", direction="rx", raw="*#4*1*0*0215##")
        final_status = await gw2.trace_recorder.async_stop()
        assert not state_path.exists()
        assert final_status["frames_recorded"] == 4
        assert len(final_status["files"]) == 3

        await async_unload_entry(hass, entry)

    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    all_segments = [_read_gzip_jsonl(trace_dir / fname) for fname in final_status["files"]]
    assert all(seg[0]["type"] == "header" for seg in all_segments)
    resumed_events = [r for r in all_segments[2] if r["type"] == "session"]
    assert resumed_events[0]["event"] == "recording_resumed"
    assert resumed_events[0]["seq"] == day1_last_seq + 1


@pytest.mark.asyncio
async def test_resume_edge_cases_hass_stop_and_entry_removal(hass: HomeAssistant) -> None:
    """Verify periodic flush timer, in-flight flush waits, EVENT_HOMEASSISTANT_STOP, and remove_entry."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(handler, hass=hass, flush_interval=0.02)
    handler.trace_recorder = recorder

    # 1. Periodic 20ms flush timer flushes buffered frame automatically
    await recorder.async_start(duration_hours=12.0, max_megabytes=10)
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*15##")
    assert recorder.status()["buffered_bytes"] > 0
    await asyncio.sleep(0.06)
    if recorder._flush_task is not None:
        await recorder._flush_task
    assert recorder.status()["buffered_bytes"] == 0

    # 2. Await in-flight _flush_task inside async_suspend and async_stop
    gate_suspend = asyncio.Event()
    recorder._flush_task = asyncio.create_task(gate_suspend.wait())
    recorder.record_frame(channel="event", direction="rx", raw="*1*0*15##")
    gate_suspend.set()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await asyncio.sleep(0.05)
    assert recorder.is_recording is False
    assert recorder.status()["stop_reason"] == "suspended"

    await recorder.async_start(duration_hours=1.0, max_megabytes=10)
    gate_stop = asyncio.Event()
    recorder._flush_task = asyncio.create_task(gate_stop.wait())
    gate_stop.set()
    await recorder.async_stop()

    state_path = Path(hass.config.path(TRACE_SUBDIR)) / f".active_recording_{entry.entry_id}.json"

    # 3. Resume when end_epoch already passed while HA was powered off
    saved = {
        "started_epoch": time.time() - 7200.0,
        "end_epoch": time.time() - 10.0,
        "duration_hours": 1.0,
        "max_megabytes": 10,
        "redact": True,
        "bytes_used_prior": 500,
        "frames_recorded_prior": 10,
        "last_seq": 12,
        "files_created": [],
    }
    state_path.write_text(json.dumps(saved), encoding="utf-8")

    rec_expired = BusTraceRecorder(handler, hass=hass)
    assert await rec_expired.async_resume_if_needed() is False
    assert rec_expired.status()["stop_reason"] == "duration_reached"
    assert not state_path.exists()

    # 4. Resume when bytes_used_prior already >= max_bytes
    saved["end_epoch"] = time.time() + 3600.0
    saved["max_megabytes"] = 1
    saved["bytes_used_prior"] = 2 * 1024 * 1024
    state_path.write_text(json.dumps(saved), encoding="utf-8")

    rec_capped = BusTraceRecorder(handler, hass=hass)
    assert await rec_capped.async_resume_if_needed() is False
    assert rec_capped.status()["stop_reason"] == "size_cap_reached"
    assert not state_path.exists()

    # 5. Corrupt JSON & non-dict state file gracefully cleaned up
    state_path.write_text("{not-valid-json", encoding="utf-8")
    assert _load_active_state_sync(state_path, state_path.parent) is None
    assert not state_path.exists()

    state_path.write_text("[1, 2, 3]", encoding="utf-8")
    assert _load_active_state_sync(state_path, state_path.parent) is None
    assert not state_path.exists()

    # 6. async_remove_entry cleans up leftover .active_recording_<entry_id>.json
    state_path.write_text(json.dumps(saved), encoding="utf-8")
    await async_cleanup_entry_trace_state(hass, "")
    assert state_path.is_file()
    await async_remove_entry(hass, entry)
    assert not state_path.exists()


@pytest.mark.asyncio
async def test_bus_recording_services_and_validation(
    hass: HomeAssistant, attach_gateway
) -> None:
    """Test start_bus_recording, stop_bus_recording, and bus_recording_status HA actions."""
    await async_setup_services(hass)

    for svc in (
        SERVICE_START_BUS_RECORDING,
        SERVICE_STOP_BUS_RECORDING,
        SERVICE_BUS_RECORDING_STATUS,
    ):
        with pytest.raises(ServiceValidationError) as exc_info:
            await hass.services.async_call(
                DOMAIN,
                svc,
                {},
                blocking=True,
                return_response=(svc == SERVICE_BUS_RECORDING_STATUS),
            )
        assert exc_info.value.translation_key == "no_gateway_loaded"

    gw_primary = MagicMock()
    gw_primary.is_primary = True
    gw_primary.model = "F454"
    gw_primary.firmware = "2.0.51"
    mac1 = "00:03:50:aa:bb:01"
    attach_gateway(mac1, gw_primary)

    gw_secondary = MagicMock()
    gw_secondary.is_primary = False
    gw_secondary.model = "MH202"
    gw_secondary.firmware = "1.0.24"
    mac2 = "00:03:50:aa:bb:02"
    attach_gateway(mac2, gw_secondary)

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_START_BUS_RECORDING,
            {"duration_hours": 0.01},
            blocking=True,
        )
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_START_BUS_RECORDING,
            {"max_megabytes": 999},
            blocking=True,
        )

    with pytest.raises(ServiceValidationError) as exc_nf:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_BUS_RECORDING_STATUS,
            {ATTR_GATEWAY: "00:03:50:ff:ff:ff"},
            blocking=True,
            return_response=True,
        )
    assert exc_nf.value.translation_key == "gateway_not_found"

    start_resp = await hass.services.async_call(
        DOMAIN,
        SERVICE_START_BUS_RECORDING,
        {"duration_hours": 24, "max_megabytes": 20, "redact": True},
        blocking=True,
        return_response=True,
    )
    assert start_resp["active"] is True
    assert start_resp["duration_hours"] == 24.0
    assert start_resp["max_megabytes"] == 20

    await hass.services.async_call(
        DOMAIN,
        SERVICE_START_BUS_RECORDING,
        {ATTR_GATEWAY: mac1, "duration_hours": 12},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN,
        SERVICE_START_BUS_RECORDING,
        {ATTR_GATEWAY: mac2, "duration_hours": 12},
        blocking=True,
    )

    status_resp = await hass.services.async_call(
        DOMAIN,
        SERVICE_BUS_RECORDING_STATUS,
        {ATTR_GATEWAY: mac1},
        blocking=True,
        return_response=True,
    )
    assert status_resp["active"] is True
    assert status_resp["duration_hours"] == 12.0

    stop_sec = await hass.services.async_call(
        DOMAIN,
        SERVICE_STOP_BUS_RECORDING,
        {ATTR_GATEWAY: mac2},
        blocking=True,
        return_response=True,
    )
    assert stop_sec["active"] is False
    assert ensure_trace_recorder(gw_primary, hass).is_recording is True

    stop_all = await hass.services.async_call(
        DOMAIN,
        SERVICE_STOP_BUS_RECORDING,
        {},
        blocking=True,
        return_response=True,
    )
    assert stop_all["active"] is False
    assert ensure_trace_recorder(gw_primary, hass).is_recording is False


@pytest.mark.asyncio
async def test_helper_and_fallback_branches(tmp_path: Path) -> None:
    """Cover standalone helper fallbacks, collision suffixes, and tight cap fallback branches."""
    trace_dir = tmp_path / TRACE_SUBDIR
    p1 = _choose_segment_path_sync(trace_dir, "abcd1234", "20261129_120000")
    p1.write_bytes(b"1")
    p2 = _choose_segment_path_sync(trace_dir, "abcd1234", "20261129_120000")
    p2.write_bytes(b"2")
    p3 = _choose_segment_path_sync(trace_dir, "abcd1234", "20261129_120000")
    assert p1.name == "myhome_trace_abcd1234_20261129_120000.jsonl.gz"
    assert p2.name == "myhome_trace_abcd1234_20261129_120000_2.jsonl.gz"
    assert p3.name == "myhome_trace_abcd1234_20261129_120000_3.jsonl.gz"

    assert _extract_frame_semantics("not_a_frame", None) == (None, None, None, None)

    # Tight budget fallback on brand-new segment where budget == 0 still preserves header + cap
    seg_zero = trace_dir / "zero_budget.jsonl.gz"
    header_line = '{"schema":"myhome_bus_trace_v1","type":"header"}\n'
    frame_ev_rx = '{"type":"frame","seq":1,"channel":"event","direction":"rx","raw":"*1*1*11##"}\n'
    frame_cmd_tx = '{"type":"frame","seq":2,"channel":"cmd","direction":"tx","raw":"*1*1*11##"}\n'
    frame_cmd_rx = '{"type":"frame","seq":3,"channel":"cmd","direction":"rx","raw":"*1*1*11##"}\n'
    sess_line = '{"type":"session","seq":4,"channel":"cmd","event":"cmd_done"}\n'
    later_seg = trace_dir / "later.jsonl.gz"
    empty_seg = trace_dir / "empty.jsonl.gz"
    written, cap_hit, dropped, final_seq = _flush_batches_sync(
        [
            (empty_seg, []),
            (seg_zero, [header_line, frame_ev_rx, frame_cmd_tx, frame_cmd_rx, sess_line]),
            (later_seg, [frame_cmd_tx]),
        ],
        bytes_already_used=5000,
        max_bytes=5000,
        cap_line_factory=lambda s: f'{{"type":"session","seq":{s},"channel":"recorder","event":"size_cap_reached"}}\n',
        next_seq=5,
        state_path=None,
        state_snapshot=None,
    )
    assert cap_hit is True
    assert written > 0
    assert dropped == (1, 2, 1, 0)
    assert final_seq == 5

    # Minimal stub handler with config_entry MAC fallback and without hass.config.path
    stub_hass = SimpleNamespace(config=SimpleNamespace(config_dir=tmp_path))
    stub_gw = SimpleNamespace(model_name="MH200", firmware="1.2")
    stub_cfg = SimpleNamespace(entry_id="", data={CONF_MAC: "00:03:50:99:88:77"})
    stub_handler = SimpleNamespace(gateway=stub_gw, hass=stub_hass, mac="", config_entry=stub_cfg)
    assert trace_recorder_of(stub_handler) is None
    rec = ensure_trace_recorder(stub_handler)
    assert ensure_trace_recorder(stub_handler) is rec
    assert len(rec._entry_id) == 12
    assert rec._gateway_model() == "MH200"
    assert rec._firmware_version() == "1.2"

    # Generic fallback when neither handler nor gateway exposes model/firmware/mac
    bare_rec = BusTraceRecorder(SimpleNamespace(hass=SimpleNamespace()))
    assert bare_rec._entry_id == "default"
    assert bare_rec._gateway_model() == "Generic"
    assert bare_rec._firmware_version() == ""
    assert bare_rec._trace_dir() == Path(TRACE_SUBDIR)

    # No-op record calls while inactive and suspend while inactive
    rec.record_frame(channel="event", direction="rx", raw="*1*1*11##")
    rec.record_session("event", "event_connected")
    await rec.async_flush()
    await rec.async_suspend()

    # Start using loop.run_in_executor fallback + same-second segment collision in _rotate_segment_if_needed
    await rec.async_start(duration_hours=1.0, max_megabytes=5, redact=False)
    fixed_dt = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    rec._files_created.append(f"myhome_trace_{rec.gw_tag}_20261129_120000.jsonl.gz")
    rec._files_created.append(f"myhome_trace_{rec.gw_tag}_20261129_120000_2.jsonl.gz")
    rec._current_segment_day = "20261128"
    rot_path = rec._rotate_segment_if_needed(fixed_dt, time.monotonic_ns())
    assert rot_path.name.endswith("_3.jsonl.gz")
    await rec.async_stop()


@pytest.mark.asyncio
async def test_disk_oserror_and_corrupt_state_fault_isolation(
    hass: HomeAssistant,
) -> None:
    """Disk OSError and corrupt state scalars never crash setup, unload, or sessions."""
    entry = _build_entry(hass)
    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    trace_dir.mkdir(parents=True, exist_ok=True)
    state_path = trace_dir / f".active_recording_{entry.entry_id}.json"

    # 1. Corrupt scalar fields & NaN inside valid JSON dict are purged cleanly
    for bad_payload in (
        '{"end_epoch": "bad", "max_megabytes": "x"}',
        '{"end_epoch": NaN, "duration_hours": 1.0}',
    ):
        state_path.write_text(bad_payload, encoding="utf-8")
        assert _load_active_state_sync(state_path, trace_dir) is None
        assert not state_path.exists()

    # PermissionError inside state_path.is_file() returns None cleanly
    with patch.object(Path, "is_file", side_effect=PermissionError("denied")):
        assert _load_active_state_sync(state_path, trace_dir) is None

    # 2. Disk OSError during async_start disarms with stop_reason="io_error" without raising
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    with patch(
        "custom_components.myhome.trace_recorder._choose_segment_path_sync",
        side_effect=OSError("EROFS"),
    ):
        st_start = await handler.trace_recorder.async_start()
    assert st_start["active"] is False
    assert st_start["stop_reason"] == "io_error"

    # 3. Disk OSError during threshold background flush disarms cleanly & adjusts counters
    recorder = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=512)
    handler.trace_recorder = recorder
    await recorder.async_start(duration_hours=24.0, max_megabytes=10)
    with patch(
        "custom_components.myhome.trace_recorder._flush_batches_sync",
        side_effect=OSError("ENOSPC"),
    ):
        for i in range(20):
            recorder.record_frame(channel="event", direction="rx", raw=f"*1*1*{i}##")
        if recorder._flush_task is not None:
            await recorder._flush_task
    assert recorder.is_recording is False
    assert recorder.status()["stop_reason"] == "io_error"
    assert recorder.status()["frames_recorded"] == 0

    # 4. Disk OSError during async_setup_entry auto-resume (load, choose_segment, and flush)
    #    and during async_unload_entry (suspend save) NEVER crashes setup or unload!
    valid_state = {
        "started_epoch": time.time() - 60.0,
        "end_epoch": time.time() + 3600.0,
        "duration_hours": 1.0,
        "max_megabytes": 10,
        "redact": True,
        "bytes_used_prior": 100,
        "frames_recorded_prior": 2,
        "last_seq": 3,
        "files_created": [],
    }
    with (
        patch.object(MyHOMEGatewayHandler, "test", new_callable=AsyncMock, return_value={"Success": True}),
        patch.object(MyHOMEGatewayHandler, "listening_loop", new_callable=AsyncMock),
        patch.object(MyHOMEGatewayHandler, "sending_loop", new_callable=AsyncMock),
        patch.object(MyHOMEGatewayHandler, "initial_discovery", new_callable=AsyncMock),
        patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock),
        patch.object(hass.config_entries, "async_unload_platforms", new_callable=AsyncMock, return_value=True),
    ):
        # 4a. _load_active_state_sync raises OSError during setup
        with patch(
            "custom_components.myhome.trace_recorder._load_active_state_sync",
            side_effect=OSError("EIO"),
        ):
            assert await async_setup_entry(hass, entry) is True
            assert entry.runtime_data.trace_recorder.is_recording is False
            assert entry.runtime_data.trace_recorder.status()["stop_reason"] == "io_error"
            assert await async_unload_entry(hass, entry) is True

        # 4b. _choose_segment_path_sync raises OSError during resume
        state_path.write_text(json.dumps(valid_state), encoding="utf-8")
        with patch(
            "custom_components.myhome.trace_recorder._choose_segment_path_sync",
            side_effect=OSError("ENOSPC"),
        ):
            assert await async_setup_entry(hass, entry) is True
            assert entry.runtime_data.trace_recorder.is_recording is False
            assert entry.runtime_data.trace_recorder.status()["stop_reason"] == "io_error"
            assert await async_unload_entry(hass, entry) is True

        # 4c. _flush_batches_sync raises OSError during resume initial flush
        state_path.write_text(json.dumps(valid_state), encoding="utf-8")
        with patch(
            "custom_components.myhome.trace_recorder._flush_batches_sync",
            side_effect=OSError("ENOSPC"),
        ):
            assert await async_setup_entry(hass, entry) is True
            assert entry.runtime_data.trace_recorder.is_recording is False
            assert entry.runtime_data.trace_recorder.status()["stop_reason"] == "io_error"

        # 4d. Start normally, then _save_active_state_sync raises OSError on async_unload_entry
        await entry.runtime_data.trace_recorder.async_start(duration_hours=1.0, max_megabytes=5)
        with patch(
            "custom_components.myhome.trace_recorder._save_active_state_sync",
            side_effect=OSError("EROFS"),
        ):
            assert await async_unload_entry(hass, entry) is True

    # 4e. Also exercise async_start initial flush OSError branch directly
    rec_flush_err = BusTraceRecorder(handler, hass=hass)
    with patch(
        "custom_components.myhome.trace_recorder._flush_batches_sync",
        side_effect=OSError("ENOSPC"),
    ):
        st_fe = await rec_flush_err.async_start(duration_hours=1.0, max_megabytes=5)
    assert st_fe["active"] is False
    assert st_fe["stop_reason"] == "io_error"


@pytest.mark.asyncio
async def test_inflight_executor_flush_concurrency_and_cap_counter_accuracy(
    hass: HomeAssistant,
) -> None:
    """Frames arriving while _flush_batches_sync is in flight are never stranded or miscounted."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(
        handler, hass=hass, flush_interval=30.0, flush_buffer_bytes=2048
    )
    handler.trace_recorder = recorder
    await recorder.async_start(duration_hours=24.0, max_megabytes=10, redact=True)

    # Case A: >= threshold arrives while first background flush is suspended in executor.
    # First <threshold frame arms _flush_handle, then >=threshold frames call _schedule_flush()
    # while _flush_task is still running; async_flush(drain_all=False) must loop and drain all!
    entered_exec = asyncio.Event()
    release_exec = asyncio.Event()
    orig_exec = recorder._async_run_in_executor
    intercept_first = True

    async def _controlled_exec(func, *args):
        nonlocal intercept_first
        if intercept_first and func is _flush_batches_sync:
            intercept_first = False
            entered_exec.set()
            await release_exec.wait()
        return await orig_exec(func, *args)

    with patch.object(recorder, "_async_run_in_executor", side_effect=_controlled_exec):
        # Trigger background _flush_task
        while recorder._flush_task is None:
            recorder.record_frame(channel="event", direction="rx", raw="*1*1*11##")
        await entered_exec.wait()

        # Append 1 small frame (<threshold -> arms _flush_handle), then >=2048 bytes while in flight
        recorder.record_frame(channel="event", direction="rx", raw="*1*0*11##")
        assert recorder._flush_handle is not None
        for i in range(30):
            recorder.record_frame(channel="event", direction="rx", raw=f"*#4*{i + 1}*0*0210##")
        assert recorder._pending_raw_bytes >= 2048

        release_exec.set()
        await recorder._flush_task

    assert recorder.status()["buffered_bytes"] == 0

    # Case B: < threshold arrives while background flush is in flight -> _flush_handle is re-armed!
    entered_b = asyncio.Event()
    release_b = asyncio.Event()
    intercept_b = True

    async def _controlled_exec_b(func, *args):
        nonlocal intercept_b
        if intercept_b and func is _flush_batches_sync:
            intercept_b = False
            entered_b.set()
            await release_b.wait()
        return await orig_exec(func, *args)

    with patch.object(recorder, "_async_run_in_executor", side_effect=_controlled_exec_b):
        while recorder._flush_task is None or recorder._flush_task.done():
            recorder.record_frame(channel="event", direction="rx", raw="*1*1*12##")
        await entered_b.wait()

        recorder.record_frame(channel="event", direction="rx", raw="*1*0*12##")
        recorder._cancel_flush_timer()  # ensure async_flush exit itself re-arms the timer
        release_b.set()
        await recorder._flush_task

    assert recorder.status()["buffered_bytes"] > 0
    assert recorder._flush_handle is not None
    await recorder.async_stop()

    # Case C: Frames appended to _pending_batches while cap-hitting flush is in flight
    # must have their counts subtracted when cap_hit clears _pending_batches!
    rec_cap = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=2048)
    await rec_cap.async_start(duration_hours=24.0, max_megabytes=1, redact=True)
    rec_cap._max_bytes = 600

    entered_c = asyncio.Event()
    release_c = asyncio.Event()
    intercept_c = True
    orig_exec_c = rec_cap._async_run_in_executor

    async def _controlled_exec_c(func, *args):
        nonlocal intercept_c
        if intercept_c and func is _flush_batches_sync:
            intercept_c = False
            entered_c.set()
            await release_c.wait()
        return await orig_exec_c(func, *args)

    with patch.object(rec_cap, "_async_run_in_executor", side_effect=_controlled_exec_c):
        for i in range(60):
            rec_cap.record_frame(
                channel="event", direction="rx", raw=f"*#4*{(i % 40) + 1}*0*0{200 + (i % 40)}##"
            )
            if rec_cap._flush_task is not None and not rec_cap._flush_task.done():
                break
        await entered_c.wait()
        # Append extra frames into _pending_batches while cap-hitting flush is in flight
        rec_cap.record_frame(channel="event", direction="rx", raw="*1*1*99##")
        rec_cap.record_frame(channel="cmd", direction="tx", raw="*1*0*99##")
        release_c.set()
        if rec_cap._flush_task is not None:
            await rec_cap._flush_task

    assert rec_cap.is_recording is False
    st_cap = rec_cap.status()
    assert st_cap["stop_reason"] == "size_cap_reached"
    gz_cap = Path(hass.config.path(TRACE_SUBDIR)) / st_cap["current_file"]
    written_cap_frames = [r for r in _read_gzip_jsonl(gz_cap) if r["type"] == "frame"]
    assert st_cap["frames_recorded"] == len(written_cap_frames)


@pytest.mark.asyncio
async def test_duration_burst_guard_and_stop_suspend_races(
    hass: HomeAssistant,
) -> None:
    """Verify duplicate _on_duration_reached burst guard, task draining, and sync _active flip."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = recorder

    # 1. Rapid frame burst after _end_epoch spawns only ONE _duration_task, and
    #    calling async_stop() directly drains & clears that pending _duration_task.
    await recorder.async_start(duration_hours=1.0, max_megabytes=10)
    recorder._cancel_duration_timer()
    recorder._end_epoch = time.time() - 1.0

    created_tasks: list[asyncio.Task] = []
    loop = asyncio.get_running_loop()
    orig_create_task = loop.create_task

    def _spy_create_task(coro, *args, **kwargs):
        task = orig_create_task(coro, *args, **kwargs)
        created_tasks.append(task)
        return task

    with patch.object(loop, "create_task", side_effect=_spy_create_task):
        for i in range(6):
            recorder.record_frame(channel="event", direction="rx", raw=f"*1*1*{i + 11}##")
        recorder.record_session("event", "event_connected")

    assert len(created_tasks) == 1
    assert recorder._duration_task is created_tasks[0]
    await recorder.async_stop()
    assert recorder._duration_task is None
    assert created_tasks[0].done()
    assert recorder.is_recording is False
    assert recorder.status()["stop_reason"] == "duration_reached"

    # 2. Pending _duration_task is also drained & cleared by async_suspend() (zero task leak)
    await recorder.async_start(duration_hours=1.0, max_megabytes=10)
    recorder._cancel_duration_timer()
    recorder._end_epoch = time.time() - 1.0
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*11##")
    assert recorder._duration_task is not None
    await recorder.async_suspend()
    assert recorder._duration_task is None
    assert recorder.is_recording is False
    assert recorder.status()["stop_reason"] == "duration_reached"

    # 3. Frames arriving while async_stop or async_suspend awaits executor I/O are
    #    rejected synchronously because self._active is flipped to False first.
    await recorder.async_start(duration_hours=24.0, max_megabytes=10)
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*21##")

    entered_stop_flush = asyncio.Event()
    release_stop_flush = asyncio.Event()
    orig_exec = recorder._async_run_in_executor
    intercept_stop = True

    async def _slow_stop_exec(func, *args):
        nonlocal intercept_stop
        if intercept_stop and func is _flush_batches_sync:
            intercept_stop = False
            entered_stop_flush.set()
            await release_stop_flush.wait()
        return await orig_exec(func, *args)

    with patch.object(recorder, "_async_run_in_executor", side_effect=_slow_stop_exec):
        stop_task = asyncio.create_task(recorder.async_stop())
        await entered_stop_flush.wait()
        assert recorder.is_recording is False
        recorder.record_frame(channel="event", direction="rx", raw="*1*0*21##")
        release_stop_flush.set()
        st_stopped = await stop_task

    assert st_stopped["frames_recorded"] == 1
    assert st_stopped["buffered_bytes"] == 0
    gz_stop = Path(hass.config.path(TRACE_SUBDIR)) / st_stopped["current_file"]
    stop_records = _read_gzip_jsonl(gz_stop)
    assert stop_records[-1]["event"] == "recording_stopped"

    await recorder.async_start(duration_hours=24.0, max_megabytes=10)
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*22##")
    entered_save = asyncio.Event()
    release_save = asyncio.Event()
    intercept_save = True

    async def _slow_save_exec(func, *args):
        nonlocal intercept_save
        if intercept_save and func is _save_active_state_sync:
            intercept_save = False
            entered_save.set()
            await release_save.wait()
        return await orig_exec(func, *args)

    with patch.object(recorder, "_async_run_in_executor", side_effect=_slow_save_exec):
        susp_task = asyncio.create_task(recorder.async_suspend())
        await entered_save.wait()
        assert recorder.is_recording is False
        recorder.record_frame(channel="event", direction="rx", raw="*1*0*22##")
        release_save.set()
        await susp_task

    assert recorder.status()["frames_recorded"] == 1
    assert recorder.status()["buffered_bytes"] == 0
    assert recorder.status()["stop_reason"] == "suspended"
    await recorder.async_stop()


@pytest.mark.asyncio
async def test_symlink_refusal_and_file_permissions(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Refuse symlinks across trace_dir, segments, and state files and enforce 0o700/0o600 modes."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = recorder

    # 1. Normal recording sets 0o700 on trace_dir and 0o600 on .jsonl.gz and state JSON
    await recorder.async_start(duration_hours=24.0, max_megabytes=10, redact=True)
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*11##")
    await recorder.async_flush()
    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    state_path = trace_dir / f".active_recording_{entry.entry_id}.json"
    seg_name = recorder.status()["current_file"]
    assert seg_name is not None
    seg_path = trace_dir / seg_name
    if os.name == "posix":
        assert (trace_dir.stat().st_mode & 0o777) == 0o700
        assert (seg_path.stat().st_mode & 0o777) == 0o600
        assert (state_path.stat().st_mode & 0o777) == 0o600
    await recorder.async_stop()

    # 2. Dangling symlinks in _choose_segment_path_sync are skipped without colliding
    dangling_target = tmp_path / "nonexistent_target.jsonl.gz"
    (trace_dir / "myhome_trace_deadbeef_20261130_010000.jsonl.gz").symlink_to(dangling_target)
    (trace_dir / "myhome_trace_deadbeef_20261130_010000_2.jsonl.gz").symlink_to(dangling_target)
    chosen = _choose_segment_path_sync(trace_dir, "deadbeef", "20261130_010000")
    assert chosen.name == "myhome_trace_deadbeef_20261130_010000_3.jsonl.gz"

    # 3. Symlinked state_path is rejected & unlinked without deleting target file;
    #    "." / ".." / symlinked segments in files_created are excluded from clean_files
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "keep_me.json"
    outside_secret.write_text('{"end_epoch": 9999999999, "duration_hours": 1.0}', encoding="utf-8")
    state_path.symlink_to(outside_secret)
    assert _load_active_state_sync(state_path, trace_dir) is None
    assert not state_path.is_symlink()
    assert outside_secret.is_file()

    real_seg = trace_dir / "real_seg.jsonl.gz"
    real_seg.write_bytes(b"1234567")
    evil_seg = trace_dir / "evil_seg.jsonl.gz"
    evil_seg.symlink_to(outside_secret)
    state_payload = {
        "started_epoch": time.time() - 10.0,
        "end_epoch": time.time() + 3600.0,
        "duration_hours": 1.0,
        "max_megabytes": 10,
        "redact": True,
        "bytes_used_prior": 0,
        "frames_recorded_prior": 1,
        "last_seq": 1,
        "files_created": ["", ".", "..", "evil_seg.jsonl.gz", "real_seg.jsonl.gz"],
    }
    _save_active_state_sync(state_path, state_payload)
    loaded = _load_active_state_sync(state_path, trace_dir)
    assert loaded is not None
    assert loaded["files_created"] == ["real_seg.jsonl.gz"]
    assert loaded["bytes_used_prior"] == 7
    state_path.unlink()

    # 4. _save_active_state_sync refuses symlinked state_path or .json.tmp
    state_path.symlink_to(outside_secret)
    with pytest.raises(OSError, match="symlink"):
        _save_active_state_sync(state_path, state_payload)
    state_path.unlink()

    # 5. Replacing active segment with a symlink before flush triggers clean io_error disarm
    await recorder.async_start(duration_hours=1.0, max_megabytes=10)
    active_seg = trace_dir / recorder.status()["current_file"]
    active_seg.unlink()
    active_seg.symlink_to(outside_secret)
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*11##")
    await recorder.async_flush()
    assert recorder.is_recording is False
    assert recorder.status()["stop_reason"] == "io_error"
    assert outside_secret.read_text(encoding="utf-8").startswith('{"end_epoch"')

    # 6. Symlinked trace_dir itself disarms cleanly on both async_start and async_resume_if_needed
    #    and _remove_active_state_sync refuses to unlink files through a symlinked parent!
    outside_state = outside_dir / f".active_recording_{entry.entry_id}.json"
    outside_state.write_text(json.dumps(state_payload), encoding="utf-8")
    for child in trace_dir.iterdir():
        child.unlink()
    trace_dir.rmdir()
    trace_dir.symlink_to(outside_dir, target_is_directory=True)

    rec_sym_start = BusTraceRecorder(handler, hass=hass)
    st_sym = await rec_sym_start.async_start(duration_hours=1.0, max_megabytes=5)
    assert st_sym["active"] is False
    assert st_sym["stop_reason"] == "io_error"
    assert outside_state.is_file()

    rec_sym_resume = BusTraceRecorder(handler, hass=hass)
    assert await rec_sym_resume.async_resume_if_needed() is False
    assert rec_sym_resume.status()["stop_reason"] == "io_error"
    assert outside_state.is_file()
