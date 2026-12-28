# privacy-check: allow-samples - redaction tests feed synthetic household PII to verify zero leakage
"""Tests for the lossless in-band OpenWebNet BusTraceRecorder (myhome_bus_trace_v1)."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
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
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from OWNd.exceptions import OWNAuthError, OWNNackError, OWNTimeoutError
from OWNd.message import OWNCommand, OWNEvent, OWNMessage, OWNSignaling
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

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
    _ASCII_BUS_FRAME_RE,
    _CAP_TRAILER_RESERVE_BYTES,
    MAX_TRACE_DIR_BYTES,
    TRACE_SCHEMA_VERSION,
    TRACE_SUBDIR,
    BusTraceRecorder,
    _choose_segment_path_sync,
    _create_new_segment_sync,
    _ensure_safe_dir_sync,
    _extract_frame_semantics,
    _flush_batches_sync,
    _load_active_state_sync,
    _save_active_state_sync,
    async_cleanup_entry_trace_state,
    ensure_trace_recorder,
    scrub_bus_frame,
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
    assert all(f["worker_id"] == 0 for f in cmd_frames)
    assert all(s["worker_id"] == 0 for s in cmd_sessions)
    assert "worker_id" not in records[0]
    assert "worker_id" not in records[1]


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
    assert re.fullmatch(
        rf"myhome_trace_{re.escape(expected_tag)}_\d{{8}}_\d{{6}}(?:_\d+)?\.jsonl\.gz",
        gz_files[0].name,
    )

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
        "uuid:secret-household-udn",
        "myhome-local-box.lan",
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
    # Strip the UTC wall-clock stamp (_YYYYMMDD_HHMMSS) before checking numeric secrets
    # so times like 11:43:21 UTC (114321) do not false-match synthetic PIN "4321".
    filename_without_timestamp = re.sub(
        r"_\d{8}_\d{6}(?:_\d+)?(?=\.jsonl\.gz$)", "", gz_files[0].name
    )
    for numeric_secret in ("987654", "4321", "49152", "8443"):
        assert numeric_secret not in frames[10]["raw"]
        assert numeric_secret not in json.dumps(diag["config_entry"])
        assert numeric_secret not in filename_without_timestamp
    assert frames[11]["raw"] == "*#18*51*113*987654##"
    assert handler.trace_recorder._scrub_raw("") == ""

    cmd_done = [r for r in records if r["type"] == "session" and r["event"] == "cmd_done"][0]
    assert cmd_done["rx_frames"] == ["*#13**12*0*0*0*0*0*0##"]
    assert cmd_done["latency_ms"] == 12.346

    await handler.trace_recorder.async_stop()

    # Verify redact=False keeps raw MAC tag locally, but diagnostics STILL masks it!
    await handler.trace_recorder.async_start(duration_hours=1.0, max_megabytes=5, redact=False)
    assert handler.trace_recorder.gw_tag == "000350abcdef"
    assert (
        handler.trace_recorder._scrub_raw("*#13**10*192*168*42*99##")
        == "*#13**10*192*168*42*99##"
    )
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
    duration_fired = asyncio.Event()
    orig_on_duration = recorder._on_duration_reached

    def _notify_duration_reached() -> None:
        orig_on_duration()
        duration_fired.set()

    recorder._on_duration_reached = _notify_duration_reached  # type: ignore[method-assign]
    recorder._arm_duration_timer(0.01)
    await asyncio.wait_for(duration_fired.wait(), timeout=2.0)
    recorder._on_duration_reached = orig_on_duration  # type: ignore[method-assign]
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
        tomorrow = datetime.now(UTC) + timedelta(days=1)
        with patch(
            "custom_components.myhome.trace_recorder.dt_util.utcnow",
            return_value=tomorrow,
        ):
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
    flush_fired = asyncio.Event()
    orig_on_flush = recorder._on_flush_timer

    def _notify_flush_timer() -> None:
        orig_on_flush()
        flush_fired.set()

    recorder._on_flush_timer = _notify_flush_timer  # type: ignore[method-assign]
    await recorder.async_start(duration_hours=12.0, max_megabytes=10)
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*15##")
    assert recorder.status()["buffered_bytes"] > 0
    await asyncio.wait_for(flush_fired.wait(), timeout=2.0)
    recorder._on_flush_timer = orig_on_flush  # type: ignore[method-assign]
    assert recorder._flush_task is not None
    await recorder._flush_task
    assert recorder.status()["buffered_bytes"] == 0

    # 2. Await in-flight _flush_task inside async_suspend and async_stop
    gate_suspend = asyncio.Event()
    recorder._flush_task = asyncio.create_task(gate_suspend.wait())
    recorder.record_frame(channel="event", direction="rx", raw="*1*0*15##")
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await asyncio.sleep(0)
    gate_suspend.set()
    await hass.async_block_till_done()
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
    assert written == 0
    assert not seg_zero.exists()
    assert not later_seg.exists()
    assert dropped == (1, 2, 1, 1)
    assert final_seq == 0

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
    fixed_dt = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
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


@pytest.mark.asyncio
async def test_offline_expiry_unredacted_diagnostics_masks_mac_and_restores_metadata(
    hass: HomeAssistant,
) -> None:
    """Offline duration & size-cap expiry with redact=False restores metadata and scrubs MACs in diagnostics."""
    mac = "00:03:50:ab:cd:ef"
    entry = _build_entry(hass, mac=mac)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    attach_runtime(hass, entry, mac, handler)
    expected_tag = hashlib.sha256(mac.encode("utf-8")).hexdigest()[:8]

    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    trace_dir.mkdir(parents=True, exist_ok=True)
    seg_migrated = trace_dir / "myhome_trace_000350fedcba_20261128_100000.jsonl.gz"
    seg_unredacted = trace_dir / "myhome_trace_000350abcdef_20261129_100000.jsonl.gz"
    seg_migrated.write_bytes(b"gz1")
    seg_unredacted.write_bytes(b"gz2")

    state_path = trace_dir / f".active_recording_{entry.entry_id}.json"
    started_ep = time.time() - 90_000.0
    end_ep = time.time() - 3600.0

    # 1. Offline duration expiry with redact=False
    saved_duration = {
        "started_epoch": started_ep,
        "end_epoch": end_ep,
        "duration_hours": 24.0,
        "max_megabytes": 25,
        "redact": False,
        "bytes_used_prior": 4096,
        "frames_recorded_prior": 6,
        "event_rx_frames_prior": 3,
        "cmd_tx_frames_prior": 2,
        "cmd_rx_frames_prior": 1,
        "session_events_prior": 4,
        "last_seq": 10,
        "files_created": [seg_migrated.name, seg_unredacted.name],
    }
    state_path.write_text(json.dumps(saved_duration), encoding="utf-8")

    rec_dur = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = rec_dur
    assert await rec_dur.async_resume_if_needed() is False
    assert not state_path.exists()

    st_dur = rec_dur.status()
    assert st_dur["stop_reason"] == "duration_reached"
    assert st_dur["redacted"] is False
    assert st_dur["gw_tag"] == "000350abcdef"
    assert st_dur["started_iso"] is not None
    assert st_dur["end_iso"] is not None
    assert st_dur["duration_hours"] == 24.0
    assert st_dur["max_megabytes"] == 25
    assert st_dur["frames_recorded"] == 6
    assert (st_dur["event_rx_frames"], st_dur["cmd_tx_frames"], st_dur["cmd_rx_frames"]) == (3, 2, 1)
    assert st_dur["session_events"] == 4

    diag_dur = (await async_get_config_entry_diagnostics(hass, entry))["trace_recorder"]
    assert diag_dur["redacted"] is False
    assert diag_dur["gw_tag"] == expected_tag
    assert diag_dur["current_file"] == f"myhome_trace_{expected_tag}_20261129_100000.jsonl.gz"
    assert diag_dur["files"] == [
        f"myhome_trace_{expected_tag}_20261128_100000.jsonl.gz",
        f"myhome_trace_{expected_tag}_20261129_100000.jsonl.gz",
    ]
    assert "000350abcdef" not in json.dumps(diag_dur)
    assert "000350fedcba" not in json.dumps(diag_dur)

    # 2. Offline size-cap expiry (< _CAP_TRAILER_RESERVE_BYTES remaining) with redact=False
    saved_cap = dict(saved_duration)
    saved_cap["end_epoch"] = time.time() + 3600.0
    saved_cap["max_megabytes"] = 1
    saved_cap["bytes_used_prior"] = (1024 * 1024) - (_CAP_TRAILER_RESERVE_BYTES - 1)
    state_path.write_text(json.dumps(saved_cap), encoding="utf-8")

    rec_cap = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = rec_cap
    assert await rec_cap.async_resume_if_needed() is False
    assert not state_path.exists()

    diag_cap = rec_cap.as_diagnostics()
    assert diag_cap["stop_reason"] == "size_cap_reached"
    assert diag_cap["redacted"] is False
    assert diag_cap["gw_tag"] == expected_tag
    assert diag_cap["started_iso"] is not None
    assert diag_cap["end_iso"] is not None
    assert diag_cap["duration_hours"] == 24.0
    assert diag_cap["max_megabytes"] == 1
    assert "000350abcdef" not in json.dumps(diag_cap)


@pytest.mark.asyncio
async def test_lifecycle_lock_concurrency_races_and_no_resurrection(
    hass: HomeAssistant,
) -> None:
    """Serialize stop/start, suspend/stop, suspend/duration_reached, and concurrent suspends."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = recorder
    state_path = Path(hass.config.path(TRACE_SUBDIR)) / f".active_recording_{entry.entry_id}.json"
    orig_exec = recorder._async_run_in_executor

    # 1. Concurrent async_stop() + async_start() preserves the newly started recording & state JSON
    await recorder.async_start(duration_hours=12.0, max_megabytes=10)
    entered_stop = asyncio.Event()
    release_stop = asyncio.Event()
    slow_first_stop = True

    async def _exec_stop_start(func, *args):
        nonlocal slow_first_stop
        if slow_first_stop and func is _flush_batches_sync:
            slow_first_stop = False
            entered_stop.set()
            await release_stop.wait()
        return await orig_exec(func, *args)

    with patch.object(recorder, "_async_run_in_executor", side_effect=_exec_stop_start):
        t_stop = asyncio.create_task(recorder.async_stop())
        await entered_stop.wait()
        t_start = asyncio.create_task(
            recorder.async_start(duration_hours=6.0, max_megabytes=15, redact=True)
        )
        await asyncio.sleep(0)
        assert not t_start.done()
        release_stop.set()
        await asyncio.gather(t_stop, t_start)

    assert recorder.is_recording is True
    assert recorder.status()["duration_hours"] == 6.0
    assert recorder.status()["max_megabytes"] == 15
    assert state_path.is_file()

    # Restarting while already active stops previous session cleanly via _async_stop_unlocked
    st_restarted = await recorder.async_start(duration_hours=8.0, max_megabytes=12, redact=True)
    assert st_restarted["active"] is True
    assert st_restarted["duration_hours"] == 8.0

    # 2. Concurrent async_suspend() + async_stop(reason="stopped") deletes state JSON (no resurrection)
    entered_save = asyncio.Event()
    release_save = asyncio.Event()
    slow_save = True

    async def _exec_susp_stop(func, *args):
        nonlocal slow_save
        if slow_save and func is _save_active_state_sync:
            slow_save = False
            entered_save.set()
            await release_save.wait()
        return await orig_exec(func, *args)

    with patch.object(recorder, "_async_run_in_executor", side_effect=_exec_susp_stop):
        t_susp = asyncio.create_task(recorder.async_suspend())
        await entered_save.wait()
        t_explicit_stop = asyncio.create_task(recorder.async_stop(reason="stopped"))
        await asyncio.sleep(0)
        assert not t_explicit_stop.done()
        release_save.set()
        await asyncio.gather(t_susp, t_explicit_stop)

    assert recorder.is_recording is False
    assert recorder.status()["stop_reason"] == "stopped"
    assert not state_path.exists()

    # 3. Concurrent async_suspend() + late async_stop(reason="duration_reached") preserves suspended state
    await recorder.async_start(duration_hours=4.0, max_megabytes=10)
    entered_save_dur = asyncio.Event()
    release_save_dur = asyncio.Event()
    slow_save_dur = True

    async def _exec_susp_dur(func, *args):
        nonlocal slow_save_dur
        if slow_save_dur and func is _save_active_state_sync:
            slow_save_dur = False
            entered_save_dur.set()
            await release_save_dur.wait()
        return await orig_exec(func, *args)

    with patch.object(recorder, "_async_run_in_executor", side_effect=_exec_susp_dur):
        t_susp_d = asyncio.create_task(recorder.async_suspend())
        await entered_save_dur.wait()
        t_late_dur = asyncio.create_task(recorder.async_stop(reason="duration_reached"))
        await asyncio.sleep(0)
        release_save_dur.set()
        st_late = (await asyncio.gather(t_susp_d, t_late_dur))[1]

    assert st_late["stop_reason"] == "suspended"
    assert state_path.is_file()
    await recorder.async_stop(reason="stopped")
    assert not state_path.exists()

    # 4. Concurrent async_suspend() x2 waits until flush + state save complete
    await recorder.async_start(duration_hours=4.0, max_megabytes=10)
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*12##")
    entered_save_2 = asyncio.Event()
    release_save_2 = asyncio.Event()
    slow_save_2 = True

    async def _exec_susp_x2(func, *args):
        nonlocal slow_save_2
        if slow_save_2 and func is _save_active_state_sync:
            slow_save_2 = False
            entered_save_2.set()
            await release_save_2.wait()
        return await orig_exec(func, *args)

    with patch.object(recorder, "_async_run_in_executor", side_effect=_exec_susp_x2):
        susp_1 = asyncio.create_task(recorder.async_suspend())
        await entered_save_2.wait()
        susp_2 = asyncio.create_task(recorder.async_suspend())
        await asyncio.sleep(0)
        assert not susp_2.done()
        release_save_2.set()
        await asyncio.gather(susp_1, susp_2)

    assert state_path.is_file()
    assert recorder.status()["stop_reason"] == "suspended"
    await recorder.async_stop(reason="stopped")

    # 5. Stale _duration_task spawned during async_start's restart drain must NOT kill new session
    await recorder.async_start(duration_hours=1.0, max_megabytes=10)
    recorder._cancel_duration_timer()
    recorder._end_epoch = time.time() - 1.0
    flush_drain_gate = asyncio.Event()
    recorder._flush_task = asyncio.create_task(flush_drain_gate.wait())

    restart_task = asyncio.create_task(
        recorder.async_start(duration_hours=24.0, max_megabytes=10, redact=True)
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # While async_start awaits _async_drain_flush_task(), an incoming frame spawns stale _duration_task
    recorder.record_frame(channel="event", direction="rx", raw="*1*1*11##")
    assert recorder._duration_task is not None
    flush_drain_gate.set()
    st_fresh = await restart_task

    assert st_fresh["active"] is True
    assert recorder.is_recording is True
    assert recorder.status()["duration_hours"] == 24.0
    assert recorder._duration_handle is not None
    assert state_path.is_file()
    await recorder.async_stop(reason="stopped")


@pytest.mark.asyncio
async def test_tight_cap_header_invariant_midnight_collision_and_reconciliation(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Verify lo=min_k header invariant, zero seq gap, reconciled files, and executor midnight collision."""
    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    trace_dir.mkdir(parents=True, exist_ok=True)

    # 1. Brand-new segment with budget fitting ONLY header + size_cap_reached (never headerless!)
    seg_hdr_only = trace_dir / "hdr_only.jsonl.gz"
    long_header = (
        '{"schema":"myhome_bus_trace_v1","type":"header","gateway_model":"MyHomeServer1",'
        '"firmware_version":"2.30.15","integration_version":"2.0.0","redacted":true}\n'
    )
    frame_1 = '{"type":"frame","seq":1,"channel":"event","direction":"rx","raw":"*1*1*11##"}\n'
    def _cap_factory(seq_num: int) -> str:
        return f'{{"type":"session","seq":{seq_num},"channel":"recorder","event":"size_cap_reached"}}\n'

    exact_hdr_cap_size = len(
        gzip.compress((long_header + _cap_factory(1)).encode("utf-8"), compresslevel=6)
    )
    written, cap_hit, dropped, final_seq = _flush_batches_sync(
        [(seg_hdr_only, [long_header, frame_1])],
        bytes_already_used=0,
        max_bytes=exact_hdr_cap_size,
        cap_line_factory=_cap_factory,
        next_seq=2,
        state_path=None,
        state_snapshot=None,
    )
    assert cap_hit is True
    assert written == exact_hdr_cap_size
    assert seg_hdr_only.stat().st_size <= exact_hdr_cap_size
    assert dropped == (1, 0, 0, -1)
    assert final_seq == 1
    hdr_records = _read_gzip_jsonl(seg_hdr_only)
    assert [r["type"] for r in hdr_records] == ["header", "session"]
    assert hdr_records[1]["event"] == "size_cap_reached"
    assert hdr_records[1]["seq"] == 1
    seg_hdr_only.unlink()

    # 2. Multi-day cap reconciliation: unwritten Day-2 tentative file never appears in status/diagnostics
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=65536)
    handler.trace_recorder = recorder
    await recorder.async_start(duration_hours=48.0, max_megabytes=1, redact=True)
    day1_name = recorder.status()["current_file"]
    assert day1_name is not None
    # Restrict max_bytes to exact bytes already written on Day 1 so Day 2 has 0 budget
    recorder._max_bytes = recorder.bytes_written

    tomorrow = datetime.now(UTC) + timedelta(days=1)
    with patch(
        "custom_components.myhome.trace_recorder.dt_util.utcnow",
        return_value=tomorrow,
    ):
        recorder.record_frame(channel="event", direction="rx", raw="*1*1*21##")

    if recorder._flush_task is not None:
        await recorder._flush_task
    else:
        await recorder.async_flush()

    assert recorder.is_recording is False
    assert recorder.status()["stop_reason"] == "size_cap_reached"
    assert recorder.status()["files"] == [day1_name]
    assert recorder.status()["current_file"] == day1_name
    assert recorder.as_diagnostics()["files"] == [day1_name]

    # 3. Midnight rotation with pre-existing segment files on disk resolves _3.jsonl.gz in executor
    #    with ZERO blocking Path.exists / Path.is_symlink calls on the event loop!
    rec_rot = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=65536)
    handler.trace_recorder = rec_rot
    await rec_rot.async_start(duration_hours=48.0, max_megabytes=10, redact=True)
    day1_rot_name = rec_rot.status()["current_file"]
    assert day1_rot_name is not None

    rot_dt = (datetime.now(UTC) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    stamp = rot_dt.strftime("%Y%m%d_%H%M%S")
    pre_1 = trace_dir / f"myhome_trace_{rec_rot.gw_tag}_{stamp}.jsonl.gz"
    pre_2 = trace_dir / f"myhome_trace_{rec_rot.gw_tag}_{stamp}_2.jsonl.gz"
    pre_1.write_bytes(b"preexisting")
    pre_2.symlink_to(tmp_path / "dangling_rot_target.jsonl.gz")

    with (
        patch(
            "custom_components.myhome.trace_recorder.dt_util.utcnow",
            return_value=rot_dt,
        ),
        patch.object(Path, "exists", side_effect=AssertionError("Blocking Path.exists on event loop")),
        patch.object(Path, "is_symlink", side_effect=AssertionError("Blocking Path.is_symlink on event loop")),
    ):
        rec_rot.record_frame(channel="event", direction="rx", raw="*1*1*31##")

    # Queue a second batch referencing the same tentative path while first flush runs in executor
    entered_rot = asyncio.Event()
    release_rot = asyncio.Event()
    orig_rot_exec = rec_rot._async_run_in_executor
    intercept_rot = True

    async def _exec_rot(func, *args):
        nonlocal intercept_rot
        if intercept_rot and func is _flush_batches_sync:
            intercept_rot = False
            entered_rot.set()
            await release_rot.wait()
        return await orig_rot_exec(func, *args)

    with patch.object(rec_rot, "_async_run_in_executor", side_effect=_exec_rot):
        flush_t = asyncio.create_task(rec_rot.async_flush(drain_all=False))
        await entered_rot.wait()
        with patch(
            "custom_components.myhome.trace_recorder.dt_util.utcnow",
            return_value=rot_dt,
        ):
            rec_rot.record_frame(channel="event", direction="rx", raw="*1*0*31##")
        release_rot.set()
        await flush_t

    await rec_rot.async_flush()
    expected_rot_name = f"myhome_trace_{rec_rot.gw_tag}_{stamp}_3.jsonl.gz"
    assert rec_rot.status()["current_file"] == expected_rot_name
    assert rec_rot.status()["files"] == [day1_rot_name, expected_rot_name]
    rot_records = _read_gzip_jsonl(trace_dir / expected_rot_name)
    assert rot_records[0]["type"] == "header"
    assert [r["raw"] for r in rot_records if r["type"] == "frame"] == ["*1*1*31##", "*1*0*31##"]
    await rec_rot.async_stop()


@pytest.mark.asyncio
async def test_per_channel_counters_persist_across_suspend_and_restart(
    hass: HomeAssistant,
) -> None:
    """Per-channel frame and session counters persist across suspend + auto-resume."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    rec1 = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = rec1

    await rec1.async_start(duration_hours=24.0, max_megabytes=10, redact=True)
    for raw in ("*1*1*11##", "*1*0*11##", "*2*1*21##"):
        rec1.record_frame(channel="event", direction="rx", raw=raw)
    for raw in ("*#1*11##", "*#4*1*0##"):
        rec1.record_frame(channel="cmd", direction="tx", raw=raw, worker_id=0)
    rec1.record_frame(channel="cmd", direction="rx", raw="*#4*1*0*0210##", worker_id=0)
    rec1.record_session(
        "cmd",
        "cmd_done",
        tx_raw="*#4*1*0##",
        outcome="ack",
        latency_ms=4.2,
        rx_frames=["*#4*1*0*0210##"],
        worker_id=0,
    )
    await rec1.async_suspend()

    rec2 = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = rec2
    assert await rec2.async_resume_if_needed() is True

    for raw in ("*1*1*12##", "*1*0*12##"):
        rec2.record_frame(channel="event", direction="rx", raw=raw)
    rec2.record_frame(channel="cmd", direction="tx", raw="*#1*12##", worker_id=1)
    for raw in ("*1*1*12##", "*1*0*12##"):
        rec2.record_frame(channel="cmd", direction="rx", raw=raw, worker_id=1)
    rec2.record_session("cmd", "cmd_done", tx_raw="*#1*12##", outcome="ack", worker_id=1)

    st = await rec2.async_stop()
    assert st["event_rx_frames"] == 5
    assert st["cmd_tx_frames"] == 3
    assert st["cmd_rx_frames"] == 3
    assert st["frames_recorded"] == 11
    assert st["event_rx_frames"] + st["cmd_tx_frames"] + st["cmd_rx_frames"] == st["frames_recorded"]
    # recording_started + cmd_done + recording_resumed + cmd_done + recording_stopped == 5
    assert st["session_events"] == 5


@pytest.mark.asyncio
async def test_bounded_pending_raw_bytes_drops_overflow_when_flush_stalled(
    hass: HomeAssistant,
) -> None:
    """Bounded _pending_raw_bytes drops non-terminal records safely when executor flush is wedged."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=256)
    handler.trace_recorder = recorder

    await recorder.async_start(duration_hours=24.0, max_megabytes=10, redact=True)

    stall_gate = asyncio.Event()
    recorder._flush_task = asyncio.create_task(stall_gate.wait())
    try:
        with (
            patch("custom_components.myhome.trace_recorder.MAX_PENDING_RAW_BYTES", 320),
            patch("custom_components.myhome.trace_recorder._HARD_PENDING_CEILING_BYTES", 320),
        ):
            # 1st frame (~180 bytes) fits under 320 bytes
            recorder.record_frame(channel="event", direction="rx", raw="*1*1*11##")
            assert recorder._event_rx_frames == 1
            seq_after_one = recorder._seq

            # 2nd frame (~180 bytes) crosses _pending_raw_bytes + added_bytes > 320 -> dropped!
            recorder.record_frame(channel="event", direction="rx", raw="*1*0*11##")
            recorder.record_session("event", "event_connected")
            assert recorder._event_rx_frames == 1
            assert recorder._seq == seq_after_one

            # Force _pending_raw_bytes >= max_pending directly to hit fast-path ceiling check
            recorder._pending_raw_bytes = 320
            recorder.record_frame(channel="event", direction="rx", raw="*1*1*12##")
            recorder.record_session("event", "event_disconnected")
            assert recorder._event_rx_frames == 1
            assert recorder._seq == seq_after_one
    finally:
        stall_gate.set()

    st = await recorder.async_stop()
    assert st["frames_recorded"] == 1
    assert st["stop_reason"] == "stopped"


@pytest.mark.asyncio
async def test_expanded_redaction_frames_secrets_ipv6_ulid_paths_and_oserror_logs(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify expanded frame-by-frame redaction, non-frame PII scrubbing, and sanitized OSError logs."""
    rb_hex = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"
    cproof_hex = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c4b5a69788796a5b4c3d2e1f0"

    assert scrub_bus_frame("   ") == ""
    assert scrub_bus_frame("*#13**10*192*168*42*99##*#*1##") == "*#13**10*0*0*0*0##*#*1##"
    assert (
        scrub_bus_frame("*#13**12*00*03*50*ab*cd*ef##*#*1##")
        == "*#13**12*0*0*0*0*0*0##*#*1##"
    )
    assert scrub_bus_frame("*#987654##*#*1##") == "*#REDACTED##*#*1##"
    assert scrub_bus_frame(f"*#{rb_hex}*{cproof_hex}##*#*1##") == "*#REDACTED##*#*1##"
    assert scrub_bus_frame(f"*#{rb_hex[:32]}*{cproof_hex[:16]}") == "*#REDACTED##"
    assert scrub_bus_frame("*#13**10*192*168*42") == "*#REDACTED##"
    assert scrub_bus_frame("*98*2 *#*1##") == "*#REDACTED## *#*1##"
    assert (
        scrub_bus_frame("*bad_prefix *98*2 *#13**10*10*0*0*1##")
        == "*bad_prefix *#REDACTED## *#13**10*0*0*0*0##"
    )
    assert scrub_bus_frame("*#13**13*9000##") == "*#13**13*0##"
    assert scrub_bus_frame("*#13**12*0*3*80*1##") == "*#13**12*0*0*0*0##"
    assert (
        scrub_bus_frame("*#13**12*00*12*4b*00*18*ed*a1*b2##")
        == "*#13**12*0*0*0*0*0*0*0*0##"
    )
    assert scrub_bus_frame("*#13**27*72#79#83#84##") == "*#13**27*0##"
    assert scrub_bus_frame("*#13**27*My Home##") == "*#13**27*0##"
    assert scrub_bus_frame("*#13**27*myhome*local##") == "*#13**27*0##"
    assert scrub_bus_frame("*#13**27##") == "*#13**27##"
    assert scrub_bus_frame("*#13**27*#*#*1##") == "*#13**27*#*#*1##"
    assert scrub_bus_frame("*#1013**12*00*03*50*ab*cd*ef##") == "*#1013**12*0*0*0*0*0*0##"
    assert scrub_bus_frame("*#1001*10*13*5234376##") == "*#1001*10*13*0##"
    assert scrub_bus_frame("*#1001*0*13##") == "*#1001*0*13##"
    assert scrub_bus_frame("*1001*11#5234376*0##") == "*1001*11#0*0##"
    assert scrub_bus_frame("*#1001*0#5234376*13*9988776##") == "*#1001*0#0*13*0##"
    assert scrub_bus_frame("*#16*1*8*82*65*68*73*79##") == "*#16*1*8*0##"
    assert scrub_bus_frame("*#16*101*8*Hits#1##") == "*#16*101*8*0##"
    assert scrub_bus_frame("*#16*1*8##") == "*#16*1*8##"
    assert scrub_bus_frame("*#22*#1*10*LocalFM##") == "*#22*#1*10*0##"
    assert scrub_bus_frame("*#22*5#2#1*10*Hits#1##") == "*#22*5#2#1*10*0##"
    assert scrub_bus_frame("*#22*#1*10##") == "*#22*#1*10##"

    # Leading-zero WHO/dimension variants, leading-punctuation hostnames, and truncated leading-zero fragments
    assert scrub_bus_frame("*098*2##") == "*#REDACTED##"
    assert scrub_bus_frame("*05*36#9876*0##") == "*05*36#0*0##"
    assert scrub_bus_frame("*#05*36#9876*0##") == "*#05*36#0*0##"
    assert scrub_bus_frame("*#013**10*192*168*1*50##") == "*#13**10*0*0*0*0##"
    assert scrub_bus_frame("*#13**010*192*168*1*50##") == "*#13**10*0*0*0*0##"
    assert scrub_bus_frame("*#013**#012*0*3*80*17*34*51##") == "*#13**#12*0*0*0*0*0*0##"
    assert scrub_bus_frame("*#013**027*-myhost##") == "*#13**27*0##"
    assert scrub_bus_frame("*#13**27*.local##") == "*#13**27*0##"
    assert scrub_bus_frame("*#01001*1*012*0*3*80*17*34*51##") == "*#1001*1*12*0*0*0*0*0*0##"
    assert scrub_bus_frame("*#01001*10*013*5234376##") == "*#1001*10*13*0##"
    assert scrub_bus_frame("*01001*11#5234376*0##") == "*01001*11#0*0##"
    assert scrub_bus_frame("*#016*1*08*LocalRadio##") == "*#016*1*08*0##"
    assert scrub_bus_frame("*#022*#1*010*LocalFM##") == "*#022*#1*010*0##"
    assert scrub_bus_frame("*#16*1*8*-FM-##") == "*#16*1*8*0##"
    assert scrub_bus_frame("*#22*#1*10*@Radio##") == "*#22*#1*10*0##"
    assert scrub_bus_frame("*#016*1*08*.Station##") == "*#016*1*08*0##"
    assert scrub_bus_frame("*#022*#1*010*!News##") == "*#022*#1*010*0##"
    assert scrub_bus_frame("*#16*1*8*#*#*1##") == "*#16*1*8*#*#*1##"
    assert scrub_bus_frame("*#22*#1*10*#*#*1##") == "*#22*#1*10*#*#*1##"
    assert scrub_bus_frame("*#013**010*192*168") == "*#REDACTED##"
    assert scrub_bus_frame("*05*36#9876") == "*#REDACTED##"
    assert scrub_bus_frame("*098*2") == "*#REDACTED##"

    # Non-frame scrubbing: integer password/PIN, bool ignored, Path file_path, case-insensitive,
    # IPv6 SLAAC EUI-64, ULID, serial_port, OS user paths, and mixed text + frame tokens
    mac = "00:03:50:ab:cd:ef"
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="01M284WWKZG4XTEG62NVW1DPVG",
        title="Villa Vermeulen",
        unique_id=mac,
        data={
            CONF_HOST: "MyHome-Box.Local",
            CONF_PORT: 20000,
            CONF_PASSWORD: 654321,
            CONF_PIN_CODE: 9876,
            "pin": True,
            CONF_MAC: mac,
            CONF_UDN: "uuid:secret-household-udn-9999",
            "file_path": Path("/opt/custom_secret_cfg/myhome.yaml"),
            "serial_port": "/dev/ttyACM9",
        },
        options={
            "file_path": Path("/opt/custom_opt_cfg/myhome.yaml"),
        },
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = handler.trace_recorder
    await recorder.async_start(duration_hours=1.0, max_megabytes=5, redact=True)

    mixed_line = (
        "hdr pw=654321 pin=9876 title=VILLA VERMEULEN host=MYHOME-BOX.LOCAL "
        "udn=UUID:SECRET-HOUSEHOLD-UDN-9999 ipv6=fe80::203:50ff:feab:cdef%eth0 "
        "ipv6full=2001:0db8:85a3:0000:0000:0203:50ff:feab "
        "ulid=01H9Z8X7W6V5U4T3S2R1Q0P9N8 "
        "byid=/dev/serial/by-id/usb-BTicino_998877-if00 ser=/dev/ttyACM9 "
        r"win=C:\Users\rossi\AppData\myhome.yaml "
        "posix=/home/rossi/.homeassistant/myhome.yaml macos=/Users/rossi/Documents/x "
        "opt=/opt/custom_opt_cfg/myhome.yaml "
        "eui64_dash=00-03-50-ff-fe-11-22-33 eui64_colon=00:03:50:ff:fe:44:55:66 "
        "*1*1*12## *nonascii_ip_192.168.42.99## *#987654##"
    )
    scrubbed = recorder._scrub_raw(mixed_line)
    assert "*1*1*12##" in scrubbed
    assert "*#REDACTED##" in scrubbed
    for secret in (
        "654321",
        "9876",
        "vermeulen",
        "myhome-box.local",
        "secret-household-udn",
        "50ff:feab",
        "01h9z8x7w6v5u4t3s2r1q0p9n8",
        "usb-bticino_998877",
        "/dev/ttyacm9",
        "rossi",
        "custom_opt_cfg",
        "192.168.42.99",
        "987654",
        "00-03-50-ff-fe-11-22-33",
        "00:03:50:ff:fe:44:55:66",
    ):
        assert secret not in scrubbed.lower(), f"{secret!r} leaked in {scrubbed!r}"
    await recorder.async_stop()

    # Sanitized OSError warning logs never expose filenames, raw MACs, or OS user paths
    caplog.clear()
    rec_io = BusTraceRecorder(handler, hass=hass)
    with patch(
        "custom_components.myhome.trace_recorder._choose_segment_path_sync",
        side_effect=OSError(
            28,
            "No space left on device",
            "/home/rossi/myhome_trace_000350abcdef_20261130_120000.jsonl.gz",
        ),
    ):
        await rec_io.async_start(duration_hours=1.0, max_megabytes=5, redact=False)
    with patch(
        "custom_components.myhome.trace_recorder._choose_segment_path_sync",
        side_effect=OSError("/home/rossi/secret_path_only"),
    ):
        await rec_io.async_start(duration_hours=1.0, max_megabytes=5, redact=False)

    assert "No space left on device" in caplog.text
    assert "OSError" in caplog.text
    assert "rossi" not in caplog.text
    assert "000350abcdef" not in caplog.text
    assert "secret_path_only" not in caplog.text


@pytest.mark.asyncio
async def test_remove_entry_purges_state_and_matching_trace_archives(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """async_remove_entry purges state JSON and both hashed & unredacted .jsonl.gz archives."""
    mac = "00:03:50:ab:cd:ef"
    entry = _build_entry(hass, mac=mac)

    # Cleanup when trace_dir does not exist yet is a safe no-op
    await async_cleanup_entry_trace_state(hass, entry.entry_id, mac=mac)

    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    trace_dir.mkdir(parents=True, exist_ok=True)
    hashed_mac_tag = hashlib.sha256(mac.encode("utf-8")).hexdigest()[:8]
    hashed_id_tag = hashlib.sha256(entry.entry_id.encode("utf-8")).hexdigest()[:8]

    state_file = trace_dir / f".active_recording_{entry.entry_id}.json"
    state_tmp = trace_dir / f".active_recording_{entry.entry_id}.json.tmp"
    seg_hashed = trace_dir / f"myhome_trace_{hashed_mac_tag}_20261130_100000.jsonl.gz"
    seg_raw_mac = trace_dir / "myhome_trace_000350abcdef_20261130_100500.jsonl.gz"
    seg_id_tag = trace_dir / f"myhome_trace_{hashed_id_tag}_20261130_101000.jsonl.gz"
    seg_other_gw = trace_dir / "myhome_trace_ffffffff_20261130_101500.jsonl.gz"

    outside_keep = tmp_path / "outside_keep.jsonl.gz"
    outside_keep.write_bytes(b"keep")
    seg_symlink = trace_dir / f"myhome_trace_{hashed_mac_tag}_20261130_102000.jsonl.gz"

    for f in (state_file, state_tmp, seg_hashed, seg_raw_mac, seg_id_tag, seg_other_gw):
        f.write_bytes(b"data")
    seg_symlink.symlink_to(outside_keep)

    await async_remove_entry(hass, entry)

    assert not state_file.exists()
    assert not state_tmp.exists()
    assert not seg_hashed.exists()
    assert not seg_raw_mac.exists()
    assert not seg_id_tag.exists()
    assert seg_other_gw.is_file()
    assert outside_keep.is_file()
    assert seg_symlink.is_symlink()


@pytest.mark.asyncio
async def test_admin_only_services_bool_rejection_io_error_and_secondary_stop(
    hass: HomeAssistant, attach_gateway
) -> None:
    """Enforce admin-only access, reject bools, raise HomeAssistantError on io_error, and return stopped secondary."""
    await async_setup_services(hass)

    non_admin = MockUser(is_owner=False)
    non_admin.add_to_hass(hass)
    assert non_admin.is_admin is False
    admin_user = MockUser(is_owner=True)
    admin_user.add_to_hass(hass)
    assert admin_user.is_admin is True

    gw_primary = MagicMock()
    gw_primary.is_primary = True
    gw_primary.model = "F454"
    gw_primary.firmware = "2.0.51"
    mac1 = "00:03:50:aa:bb:11"
    attach_gateway(mac1, gw_primary)

    gw_secondary = MagicMock()
    gw_secondary.is_primary = False
    gw_secondary.model = "MH202"
    gw_secondary.firmware = "1.0.24"
    mac2 = "00:03:50:aa:bb:22"
    attach_gateway(mac2, gw_secondary)

    # 1. Non-admin user is rejected with Unauthorized across all 3 bus recording actions
    for svc in (
        SERVICE_START_BUS_RECORDING,
        SERVICE_STOP_BUS_RECORDING,
        SERVICE_BUS_RECORDING_STATUS,
    ):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                svc,
                {},
                blocking=True,
                context=Context(user_id=non_admin.id),
                return_response=(svc == SERVICE_BUS_RECORDING_STATUS),
            )

    # 2. Boolean True/False rejected on numeric fields duration_hours & max_megabytes
    for bad_data in (
        {"duration_hours": True},
        {"duration_hours": False},
        {"max_megabytes": True},
        {"max_megabytes": False},
    ):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_START_BUS_RECORDING,
                bad_data,
                blocking=True,
                context=Context(user_id=admin_user.id),
            )

    # 3. Disk io_error on start_bus_recording raises HomeAssistantError
    with (
        patch(
            "custom_components.myhome.trace_recorder._choose_segment_path_sync",
            side_effect=OSError("EROFS"),
        ),
        pytest.raises(HomeAssistantError) as exc_io,
    ):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_START_BUS_RECORDING,
            {ATTR_GATEWAY: mac1},
            blocking=True,
            context=Context(user_id=admin_user.id),
        )
    assert exc_io.value.translation_key == "bus_recording_io_error"

    # 4. Admin user and automation Context() (user_id=None) succeed; stopping with gateway=None
    #    when primary is idle and secondary is active returns the stopped secondary gateway status!
    await hass.services.async_call(
        DOMAIN,
        SERVICE_START_BUS_RECORDING,
        {ATTR_GATEWAY: mac2, "duration_hours": 6, "max_megabytes": 10},
        blocking=True,
        context=Context(user_id=admin_user.id),
    )
    assert ensure_trace_recorder(gw_primary, hass).is_recording is False
    sec_rec = ensure_trace_recorder(gw_secondary, hass)
    assert sec_rec.is_recording is True

    st_auto = await hass.services.async_call(
        DOMAIN,
        SERVICE_BUS_RECORDING_STATUS,
        {ATTR_GATEWAY: mac2},
        blocking=True,
        context=Context(),
        return_response=True,
    )
    assert st_auto["active"] is True

    stop_sec_via_all = await hass.services.async_call(
        DOMAIN,
        SERVICE_STOP_BUS_RECORDING,
        {},
        blocking=True,
        context=Context(user_id=admin_user.id),
        return_response=True,
    )
    assert sec_rec.is_recording is False
    assert stop_sec_via_all["active"] is False
    assert stop_sec_via_all["stop_reason"] == "stopped"
    assert stop_sec_via_all["gw_tag"] == sec_rec.gw_tag
    assert len(stop_sec_via_all["files"]) == 1

    # Stopping again when neither gateway is active falls back cleanly to primary
    stop_idle = await hass.services.async_call(
        DOMAIN,
        SERVICE_STOP_BUS_RECORDING,
        {},
        blocking=True,
        context=Context(),
        return_response=True,
    )
    assert stop_idle["active"] is False
    assert stop_idle["gw_tag"] == ensure_trace_recorder(gw_primary, hass).gw_tag


@pytest.mark.asyncio
async def test_worker_id_what_param_mid_send_reconnect_and_exposed_nack(
    hass: HomeAssistant,
) -> None:
    """Verify worker_id, what_param preservation, mid-send() reconnect trace, and is_exposed NACK outcome."""
    # 1. what_param preservation across parsed OWNMessage and raw-token fallback
    assert _extract_frame_semantics("*1*1000#1*12##", None) == ("1", "12", "1000#1", None)
    assert _extract_frame_semantics("*4*4001#5*0#1##", None)[2] == "4001#5"
    assert _extract_frame_semantics("*25*21#1*211##", None) == ("25", "211", "21#1", None)
    stub_msg = SimpleNamespace(who=1, where="12", what=1000, what_param=[], dimension=None)
    assert _extract_frame_semantics("*1*1000#1*12##", stub_msg)[2] == "1000#1"

    # 2. Command worker worker_id=2, mid-send() socket swap, and is_exposed wire NACK vs ACK
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    handler._event_session_ready.set()
    await handler.trace_recorder.async_start(duration_hours=1.0, max_megabytes=5)

    mock_session = MagicMock()
    writer_initial = object()
    writer_reconnected = object()

    async def _connect():
        mock_session._stream_reader = object()
        mock_session._stream_writer = writer_initial
        return {"Success": True}

    async def _close():
        mock_session._stream_reader = None
        mock_session._stream_writer = None

    mock_session.connect = AsyncMock(side_effect=_connect)
    mock_session.close = AsyncMock(side_effect=_close)
    mock_session.last_error = None

    send_idx = 0

    async def _send(message, is_status_request=False):
        nonlocal send_idx
        send_idx += 1
        if send_idx == 1:
            # Simulate transparent single-attempt mid-send() reconnect inside OWNd
            mock_session._stream_writer = writer_reconnected
            mock_session.last_error = None
            return True
        if send_idx == 2:
            # Exposed target receiving wire NACK (*#*0##) while session stays open
            mock_session.last_error = OWNNackError("nack", frame=str(message), responses=[])
            return None
        # Exposed target with no wire reply and last_error=None -> outcome="ack"
        mock_session.last_error = None
        return None

    mock_session.send = AsyncMock(side_effect=_send)

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=mock_session),
        patch.object(
            handler._command_pool,
            "_is_exposed_target",
            side_effect=[False, True, True],
        ),
    ):
        worker = asyncio.create_task(handler.sending_loop(2))
        try:
            f1 = await handler.send(OWNCommand.parse("*1*1000#1*12##"))
            await asyncio.wait_for(asyncio.shield(f1), timeout=2)

            f2 = await handler.send(OWNCommand.parse("*1*1*15##"))
            await asyncio.wait_for(asyncio.shield(f2), timeout=2)

            f3 = await handler.send(OWNCommand.parse("*1*0*15##"))
            await asyncio.wait_for(asyncio.shield(f3), timeout=2)
        finally:
            await handler.send_buffer.put(None)
            await asyncio.wait_for(worker, timeout=2)

    await handler.trace_recorder.async_stop()

    trace_file = next(Path(hass.config.path(TRACE_SUBDIR)).glob("myhome_trace_*.jsonl.gz"))
    records = _read_gzip_jsonl(trace_file)

    cmd_frames = [r for r in records if r["type"] == "frame" and r["channel"] == "cmd"]
    assert len(cmd_frames) == 3
    assert all(f["worker_id"] == 2 for f in cmd_frames)
    assert cmd_frames[0]["what"] == "1000#1"

    cmd_sessions = [r for r in records if r["type"] == "session" and r["channel"] == "cmd"]
    assert all(s["worker_id"] == 2 for s in cmd_sessions)
    assert [s["event"] for s in cmd_sessions] == [
        "cmd_connected",
        "cmd_disconnected",
        "cmd_connected",
        "cmd_done",
        "cmd_done",
        "cmd_done",
        "cmd_disconnected",
    ]
    done_outcomes = [s["outcome"] for s in cmd_sessions if s["event"] == "cmd_done"]
    assert done_outcomes == ["ack", "nack", "ack"]


@pytest.mark.asyncio
async def test_bare_who_queries_who5_pin_and_trailing_star_redaction(
    hass: HomeAssistant,
) -> None:
    """Verify [H3] bare WHO queries stay intact and [M1] WHO 5 PINs & trailing-* frames are scrubbed."""
    # [H3] Bare standard & diagnostic WHO status queries are NEVER redacted
    for bare_who, expected_who in (
        ("*#1##", "1"),
        ("*#4##", "4"),
        ("*#5##", "5"),
        ("*#13##", "13"),
        ("*#18##", "18"),
        ("*#1001##", "1001"),
        ("*#1013##", "1013"),
    ):
        assert scrub_bus_frame(bare_who) == bare_who
        assert scrub_bus_frame(bare_who, secrets=("1013", "4321")) == bare_who
        assert _extract_frame_semantics(bare_who, None) == (
            expected_who,
            None,
            None,
            None,
        )

    # Truncated diagnostic prefixes (*#1001, *#1013) are preserved, whereas >=6-char auth prefixes redact
    assert scrub_bus_frame("*#1001") == "*#1001"
    assert scrub_bus_frame("*#1013") == "*#1013"
    assert scrub_bus_frame("*#987654") == "*#REDACTED##"
    assert scrub_bus_frame("*#a1b2c3") == "*#REDACTED##"
    assert scrub_bus_frame("*#dead##") == "*#REDACTED##"

    # [M1] WHO 5 password/PIN #<code> parameters & trailing-* WHO 13 / WHO 10xx frames
    assert scrub_bus_frame("*5*36#123456*0##") == "*5*36#0*0##"
    assert scrub_bus_frame("*5*50#123456*0##") == "*5*50#0*0##"
    assert scrub_bus_frame("*5*50#123456#11100000*0##") == "*5*50#0#11100000*0##"
    assert scrub_bus_frame("*#5*36#123456*0##") == "*#5*36#0*0##"
    assert scrub_bus_frame("*5*36#123456") == "*#REDACTED##"
    # Normal WHO 5 frames without #<code> on WHAT stay intact
    assert scrub_bus_frame("*5*8*0##") == "*5*8*0##"
    assert scrub_bus_frame("*5*11*#1##") == "*5*11*#1##"
    assert scrub_bus_frame("*#5*#1##") == "*#5*#1##"

    assert scrub_bus_frame("*#13**10*192*168*1*10*##") == "*#13**10*0*0*0*0##"
    assert scrub_bus_frame("*#13**12*00*03*50*AA*BB*CC*##") == "*#13**12*0*0*0*0*0*0##"
    assert scrub_bus_frame("*#13**50*192*168*1*1*##") == "*#13**50*0*0*0*0##"
    assert scrub_bus_frame("*#1013**12*00*03*50*AA*BB*CC*##") == "*#1013**12*0*0*0*0*0*0##"
    assert scrub_bus_frame("*#1001*10*13*5234376*##") == "*#1001*10*13*0##"

    # Recorder-level check: configured 4-digit PIN (*#4321##) redacts while *#5## & *#1013## stay intact
    entry = _build_entry(hass, password="4321")
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    rec = handler.trace_recorder
    await rec.async_start(duration_hours=1.0, max_megabytes=5, redact=True)
    rec.record_frame(channel="cmd", direction="tx", raw="*#5##")
    rec.record_frame(channel="cmd", direction="tx", raw="*#1013##")
    rec.record_frame(channel="cmd", direction="tx", raw="*#4321##")
    rec.record_frame(channel="cmd", direction="tx", raw="*#7777##")
    rec.record_frame(channel="cmd", direction="tx", raw="*5*36#123456*0##")
    st = await rec.async_stop()

    gz_file = Path(hass.config.path(TRACE_SUBDIR)) / st["current_file"]
    frames = [r for r in _read_gzip_jsonl(gz_file) if r["type"] == "frame"]
    assert [(f["raw"], f["who"], f["what"]) for f in frames] == [
        ("*#5##", "5", None),
        ("*#1013##", "1013", None),
        ("*#REDACTED##", None, None),
        ("*#7777##", None, None),
        ("*5*36#0*0##", "5", "36#0"),
    ]


@pytest.mark.asyncio
async def test_manual_stop_within_trailer_reserve_preserves_stop_reason(
    hass: HomeAssistant,
) -> None:
    """Verify [M2]: manual/stopped/duration async_stop() within 256 B reserve never sets size_cap_reached."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)

    # 1. Verbatim repro (+100 B < gzip trailer size): preserves stop_reason="manual" & disk <= _max_bytes
    rec = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = rec
    await rec.async_start(duration_hours=24.0, max_megabytes=5, redact=True)
    rec.record_frame(channel="event", direction="rx", raw="*1*1*11##")
    await rec.async_flush()
    rec._max_bytes = rec.bytes_written + 100
    st = await rec.async_stop(reason="manual")
    assert st["active"] is False
    assert st["stop_reason"] == "manual"
    seg1 = Path(hass.config.path(TRACE_SUBDIR)) / st["current_file"]
    assert seg1.stat().st_size <= rec._max_bytes
    assert st["bytes_written"] == seg1.stat().st_size
    assert all(r.get("event") != "size_cap_reached" for r in _read_gzip_jsonl(seg1))

    # 2. Within 256 B reserve (+200 B, fits recording_stopped): writes recording_stopped cleanly
    rec2 = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = rec2
    await rec2.async_start(duration_hours=24.0, max_megabytes=5, redact=True)
    await rec2.async_flush()
    rec2._max_bytes = rec2.bytes_written + 200
    st2 = await rec2.async_stop(reason="stopped")
    assert st2["stop_reason"] == "stopped"
    seg2 = Path(hass.config.path(TRACE_SUBDIR)) / st2["current_file"]
    assert seg2.stat().st_size <= rec2._max_bytes
    recs2 = _read_gzip_jsonl(seg2)
    assert recs2[-1]["event"] == "recording_stopped"

    # 3. Buffered frames + duration_reached stop exceeding max_bytes keeps prefix + duration_reached
    rec3 = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=65536)
    handler.trace_recorder = rec3
    await rec3.async_start(duration_hours=24.0, max_megabytes=5, redact=True)
    await rec3.async_flush()
    for i in range(15):
        rec3.record_frame(channel="event", direction="rx", raw=f"*#4*{i + 1}*0*0210##")
    rec3._max_bytes = rec3.bytes_written + 220
    st3 = await rec3.async_stop(reason="duration_reached")
    assert st3["stop_reason"] == "duration_reached"
    seg3 = Path(hass.config.path(TRACE_SUBDIR)) / st3["current_file"]
    assert seg3.stat().st_size <= rec3._max_bytes
    recs3 = _read_gzip_jsonl(seg3)
    assert recs3[-1]["event"] == "duration_reached"


@pytest.mark.asyncio
async def test_atomic_segment_creation_fifo_refusal_and_partial_flush_oserror(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Verify [H2] O_CREAT|O_EXCL atomic creation, FIFO refusal, and [M6] partial mid-flush OSError."""
    # 1. Symlinked trace_dir rejected directly by _ensure_safe_dir_sync
    real_d = tmp_path / "real_d"
    real_d.mkdir()
    sym_d = tmp_path / "sym_d"
    sym_d.symlink_to(real_d, target_is_directory=True)
    with pytest.raises(OSError, match="symlink"):
        _ensure_safe_dir_sync(sym_d)

    # 2. [H2] _create_new_segment_sync retries atomically on FileExistsError and cleans up on write failure
    seg_dir = tmp_path / "atomic_segs"
    cand = seg_dir / "myhome_trace_abcd1234_20261130_120000.jsonl.gz"
    seg_dir.mkdir()
    cand.write_bytes(b"existing1")
    created = _create_new_segment_sync(cand, b"payload2")
    assert created.name == "myhome_trace_abcd1234_20261130_120000_2.jsonl.gz"
    assert created.read_bytes() == b"payload2"

    fail_cand = seg_dir / "myhome_trace_abcd1234_20261130_120500.jsonl.gz"

    class _FailingWriter:
        def __init__(self, real_fh):
            self._fh = real_fh

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._fh.close()

        def fileno(self):
            return self._fh.fileno()

        def write(self, _data):
            raise OSError("ENOSPC mid-create")

        def flush(self):
            pass

    real_fdopen = os.fdopen
    with (
        patch("os.fdopen", side_effect=lambda fd, mode: _FailingWriter(real_fdopen(fd, mode))),
        pytest.raises(OSError, match="ENOSPC mid-create"),
    ):
        _create_new_segment_sync(fail_cand, b"payload")
    assert not fail_cand.exists()

    # 3. [H2] Appending to a non-regular file (FIFO) refuses via stat.S_ISREG and disarms cleanly
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    if hasattr(os, "mkfifo"):
        rec_fifo = BusTraceRecorder(handler, hass=hass)
        await rec_fifo.async_start(duration_hours=1.0, max_megabytes=5)
        fifo_seg = Path(hass.config.path(TRACE_SUBDIR)) / rec_fifo.status()["current_file"]
        fifo_seg.unlink()
        os.mkfifo(fifo_seg)
        # Open a non-blocking read end so os.open(O_WRONLY) on Linux succeeds and hits fstat S_ISREG!
        r_fd = os.open(fifo_seg, os.O_RDONLY | os.O_NONBLOCK)
        try:
            rec_fifo.record_frame(channel="event", direction="rx", raw="*1*1*11##")
            await rec_fifo.async_flush()
        finally:
            os.close(r_fd)
            fifo_seg.unlink(missing_ok=True)
        assert rec_fifo.is_recording is False
        assert rec_fifo.status()["stop_reason"] == "io_error"

    # 4. [M6] Partial mid-flush OSError: Batch 0 (Day 1) succeeds, Batch 1 (Day 2) raises OSError
    rec_partial = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=65536)
    handler.trace_recorder = rec_partial
    await rec_partial.async_start(duration_hours=48.0, max_megabytes=5, redact=True)
    day1_file = rec_partial.status()["current_file"]
    assert day1_file is not None
    bytes_after_start = rec_partial.bytes_written

    # Queue Day 1 frames (Batch 0) + Day 2 header & frame (Batch 1)
    rec_partial.record_frame(channel="event", direction="rx", raw="*1*1*11##")
    rec_partial.record_frame(channel="cmd", direction="tx", raw="*1*0*11##", worker_id=0)
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    with patch(
        "custom_components.myhome.trace_recorder.dt_util.utcnow",
        return_value=tomorrow,
    ):
        rec_partial.record_frame(channel="event", direction="rx", raw="*2*1*21##")

    assert len(rec_partial._pending_batches) == 2

    orig_create = _create_new_segment_sync
    with patch(
        "custom_components.myhome.trace_recorder._create_new_segment_sync",
        side_effect=OSError(28, "No space left on device"),
    ):
        await rec_partial.async_flush()

    st_p = rec_partial.status()
    assert st_p["active"] is False
    assert st_p["stop_reason"] == "io_error"
    day1_disk_size = (Path(hass.config.path(TRACE_SUBDIR)) / day1_file).stat().st_size
    assert day1_disk_size > bytes_after_start
    assert st_p["bytes_written"] == day1_disk_size
    assert st_p["files"] == [day1_file]
    assert st_p["current_file"] == day1_file
    # Batch 0's 2 frames (1 event_rx + 1 cmd_tx) WERE written; only Batch 1's 1 event_rx was subtracted!
    assert st_p["event_rx_frames"] == 1
    assert st_p["cmd_tx_frames"] == 1
    assert st_p["frames_recorded"] == 2

    # 5. [M6] OSError on cap-hitting write AND OSError on post-write _save_active_state_sync
    rec_cap_io = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=65536)
    await rec_cap_io.async_start(duration_hours=48.0, max_megabytes=5, redact=True)
    rec_cap_io._max_bytes = rec_cap_io.bytes_written + 220
    for i in range(10):
        rec_cap_io.record_frame(channel="event", direction="rx", raw=f"*1*1*{i + 10}##")
    with patch(
        "custom_components.myhome.trace_recorder._append_existing_segment_sync",
        side_effect=OSError("EIO on cap write"),
    ):
        await rec_cap_io.async_flush()
    assert rec_cap_io.status()["stop_reason"] == "io_error"
    assert rec_cap_io.status()["frames_recorded"] == 0

    rec_state_io = BusTraceRecorder(handler, hass=hass, flush_buffer_bytes=65536)
    await rec_state_io.async_start(duration_hours=24.0, max_megabytes=5, redact=True)
    rec_state_io.record_frame(channel="event", direction="rx", raw="*1*1*44##")
    with patch(
        "custom_components.myhome.trace_recorder._save_active_state_sync",
        side_effect=OSError("ENOSPC on state save"),
    ):
        await rec_state_io.async_flush(persist_state=True)
    st_sio = rec_state_io.status()
    assert st_sio["stop_reason"] == "io_error"
    # The frame batch WAS written before state save failed, so frames_recorded == 1!
    assert st_sio["frames_recorded"] == 1
    assert _create_new_segment_sync is orig_create


@pytest.mark.asyncio
async def test_routine_event_reconnects_and_cmd_send_exception_outcomes(
    hass: HomeAssistant,
) -> None:
    """Verify [M9]: routine EventSessionRunner reconnects and cmd_done on send() error/CancelledError."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = handler.trace_recorder
    await recorder.async_start(duration_hours=1.0, max_megabytes=5, redact=True)

    # 1. EventSessionRunner: initial connect -> frame -> fast in-band reconnect (get_next -> None, still open)
    #    -> drop (get_next -> None, closed) -> reconnect (get_next -> None, open) -> frame -> close
    fake_ev = MagicMock()
    fake_ev._stream_reader = object()
    fake_ev._stream_writer = object()
    fake_ev.connect = AsyncMock(return_value={"Success": True})
    fake_ev.is_connected = True
    fake_ev.last_error = None

    step = 0

    async def _ev_get_next():
        nonlocal step
        step += 1
        if step == 1:
            return OWNEvent.parse("*1*1*11##")
        if step == 2:
            # Routine fast reconnect inside OWNd get_next() (socket recycled without on_state_change(False))
            fake_ev._stream_reader = object()
            fake_ev._stream_writer = object()
            return None
        if step == 3:
            # Unreachable drop
            fake_ev._stream_reader = None
            fake_ev._stream_writer = None
            return None
        if step == 4:
            # Subsequent reconnect recovery
            fake_ev._stream_reader = object()
            fake_ev._stream_writer = object()
            return None
        if step == 5:
            return OWNEvent.parse("*1*0*11##")
        handler._event_runner.close()
        return None

    fake_ev.get_next = AsyncMock(side_effect=_ev_get_next)
    fake_ev.close = AsyncMock()

    with patch.object(handler, "_request_gateway_identity"), patch.object(
        handler, "_process_message", new_callable=AsyncMock
    ):
        await handler._event_runner._read_event_session(fake_ev)
    handler._on_event_connection_state_change(False)

    # 2. CommandWorkerPool: send() raising RuntimeError ("error") and CancelledError ("cancelled")
    handler._event_session_ready.set()
    mock_cmd = MagicMock()
    cancel_entered = asyncio.Event()

    async def _cmd_connect():
        mock_cmd._stream_reader = object()
        mock_cmd._stream_writer = object()
        return {"Success": True}

    async def _cmd_close():
        mock_cmd._stream_reader = None
        mock_cmd._stream_writer = None

    cmd_step = 0

    async def _cmd_send(message, is_status_request=False):
        nonlocal cmd_step
        cmd_step += 1
        if cmd_step == 1:
            await _cmd_close()
            raise RuntimeError("unexpected socket crash")
        cancel_entered.set()
        await asyncio.Future()

    mock_cmd.connect = AsyncMock(side_effect=_cmd_connect)
    mock_cmd.close = AsyncMock(side_effect=_cmd_close)
    mock_cmd.send = AsyncMock(side_effect=_cmd_send)
    mock_cmd.last_error = None

    with patch("custom_components.myhome.gateway.OWNCommandSession", return_value=mock_cmd):
        worker = asyncio.create_task(handler.sending_loop(1))
        f_boom = await handler.send(OWNCommand.parse("*1*1*21##"))
        await asyncio.wait({f_boom}, timeout=2)
        assert f_boom.cancelled()

        f_cancel = await handler.send(OWNCommand.parse("*1*0*21##"))
        await cancel_entered.wait()
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert f_cancel.cancelled()

    st = await recorder.async_stop()
    gz = Path(hass.config.path(TRACE_SUBDIR)) / st["current_file"]
    records = _read_gzip_jsonl(gz)

    ev_sessions = [r["event"] for r in records if r["type"] == "session" and r["channel"] == "event"]
    assert ev_sessions == [
        "event_connected",
        "event_disconnected",
        "event_connected",
        "event_disconnected",
        "event_connected",
        "event_disconnected",
    ]

    cmd_done = [
        r for r in records if r["type"] == "session" and r["channel"] == "cmd" and r["event"] == "cmd_done"
    ]
    assert [(c["tx_raw"], c["outcome"], c["worker_id"]) for c in cmd_done] == [
        ("*1*1*21##", "error", 1),
        ("*1*0*21##", "cancelled", 1),
    ]
    assert all(isinstance(c["latency_ms"], float) and c["latency_ms"] >= 0.0 for c in cmd_done)


@pytest.mark.asyncio
async def test_cross_session_trace_directory_quota_prunes_oldest_completed(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Verify [M4]: async_start prunes oldest completed segments while protecting active & symlink files."""
    entry = _build_entry(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    recorder = BusTraceRecorder(handler, hass=hass)
    handler.trace_recorder = recorder
    assert recorder._max_dir_bytes == MAX_TRACE_DIR_BYTES

    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    trace_dir.mkdir(parents=True, exist_ok=True)

    payload_half_mb = b"x" * (600 * 1024)
    old_1 = trace_dir / "myhome_trace_aaaa1111_20261120_100000.jsonl.gz"
    old_2 = trace_dir / "myhome_trace_aaaa1111_20261121_100000.jsonl.gz"
    keep_3 = trace_dir / "myhome_trace_aaaa1111_20261122_100000.jsonl.gz"
    other_active = trace_dir / "myhome_trace_bbbb2222_20261119_100000.jsonl.gz"

    for idx, p in enumerate((other_active, old_1, old_2, keep_3)):
        p.write_bytes(payload_half_mb)
        mtime = 1_700_000_000 + idx * 100
        os.utime(p, (mtime, mtime))

    # Protect other_active via another gateway's .active_recording_*.json (even though it's oldest!)
    other_state = trace_dir / ".active_recording_other_gateway.json"
    other_state.write_text(
        json.dumps({"files_created": [other_active.name]}), encoding="utf-8"
    )

    # Also place a symlink matching myhome_trace_*.jsonl.gz — must never be followed or unlinked
    outside_target = tmp_path / "outside_archive.jsonl.gz"
    outside_target.write_bytes(b"keep_outside")
    sym_seg = trace_dir / "myhome_trace_aaaa1111_20261118_100000.jsonl.gz"
    sym_seg.symlink_to(outside_target)

    # Existing = 4 * 600 KiB = 2400 KiB; new session reserve = 1 MiB (1024 KiB).
    # Set _max_dir_bytes = 2300 KiB so 2 completed files (old_1, old_2 = 1200 KiB) must be pruned,
    # leaving other_active (600 KiB) + keep_3 (600 KiB) = 1200 KiB (+ 1024 KiB <= 2300 KiB)!
    recorder._max_dir_bytes = 2300 * 1024
    st = await recorder.async_start(duration_hours=1.0, max_megabytes=1, redact=True)
    assert st["active"] is True

    assert not old_1.exists()
    assert not old_2.exists()
    assert keep_3.is_file()
    assert other_active.is_file()
    assert sym_seg.is_symlink()
    assert outside_target.is_file()

    await recorder.async_stop()


@pytest.mark.asyncio
async def test_signed_receive_only_frames_preserved_while_dashed_mac_redacted(
    hass: HomeAssistant,
) -> None:
    """Signed receive-only frames (WHO 8 PE-underflow & WHO 2 DIM 10) survive redaction even when digits match PINs."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="01TESTSIGNED00000000000001",
        title="MH200 Plant",
        unique_id="00:03:50:11:22:33",
        data={
            CONF_HOST: "192.0.2.10",
            CONF_PORT: 20000,
            CONF_PASSWORD: "4000",
            CONF_PIN_CODE: "4096",
            CONF_MAC: "00:03:50:11:22:33",
        },
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass=hass, config_entry=entry)
    rec = handler.trace_recorder
    await rec.async_start(duration_hours=1.0, max_megabytes=5, redact=True)

    signed_frames = (
        ("*8*9#1#2*2-4000##", "8", "2-4000", "9#1#2", None),
        ("*8*9#1#2*2-4000#2##", "8", "2-4000#2", "9#1#2", None),
        ("*8*9#1#2*2-4096##", "8", "2-4096", "9#1#2", None),
        ("*8*1#1#2#2-4000*10##", "8", "10", "1#1#2#2-4000", None),
        ("*8*1#1#2#2-4000*14000##", "8", "14000", "1#1#2#2-4000", None),
        ("*#2*12*10*10*-4000*001*0##", "2", "12", None, "10"),
    )
    for raw, *_ in signed_frames:
        assert rec._scrub_raw(raw) == raw
        rec.record_frame(channel="event", direction="rx", raw=raw)

    # Dashed all-digit MACs remain redacted even if wrapped inside *...## or mixed with signed frames
    assert "[REDACTED]" in rec._scrub_raw("*00-03-50-11-22-33##")
    assert "00-03-50-11-22-33" not in rec._scrub_raw("*00-03-50-11-22-33##")
    assert "00-03-50-11-22-33" not in rec._scrub_raw("*1*00-03-50-11-22-33*11##")
    assert "00-03-50-11-22-33" not in rec._scrub_raw("*8*00-03-50-11-22-33*11##")
    mixed = rec._scrub_raw("pw=4000 *8*9#1#2*2-4000## *00-03-50-11-22-33##")
    assert "pw=[REDACTED]" in mixed
    assert "*8*9#1#2*2-4000##" in mixed
    assert "00-03-50-11-22-33" not in mixed

    # Single-field and unrelated-WHO dashed secrets remain redacted (signed branch is scoped to *#2* and *8*)
    entry_dashed_pw = MockConfigEntry(
        domain=DOMAIN,
        entry_id="01TESTSIGNED00000000000002",
        title="MH200 Dashed Secret",
        unique_id="00:03:50:11:22:34",
        data={
            CONF_HOST: "192.0.2.11",
            CONF_PORT: 20000,
            CONF_PASSWORD: "1234-5678",
            CONF_PIN_CODE: "4000",
            CONF_MAC: "00:03:50:11:22:34",
        },
    )
    entry_dashed_pw.add_to_hass(hass)
    rec_dashed = MyHOMEGatewayHandler(hass=hass, config_entry=entry_dashed_pw).trace_recorder
    rec_dashed._redact = True
    assert "1234-5678" not in rec_dashed._scrub_raw("*#1234-5678##")
    assert "1234-5678" not in rec_dashed._scrub_raw("*1234-5678##")
    assert "1234-5678" not in rec_dashed._scrub_raw("*1*1234-5678*0##")
    assert "1234-5678" not in rec_dashed._scrub_raw("*2*1234-5678*0##")
    assert rec_dashed._scrub_raw("*98*1234-5678*0##") == "*#REDACTED##"
    assert rec_dashed._scrub_raw("*098*1234-5678*0##") == "*#REDACTED##"
    assert rec_dashed._scrub_raw("*8*9#1#2*2-4000##") == "*8*9#1#2*2-4000##"

    st = await rec.async_stop()
    gz_file = Path(hass.config.path(TRACE_SUBDIR)) / st["current_file"]
    recorded = [r for r in _read_gzip_jsonl(gz_file) if r["type"] == "frame"]
    assert [
        (f["raw"], f["who"], f["where"], f["what"], f["dimension"]) for f in recorded
    ] == list(signed_frames)


def test_signed_frame_regex_redos_guard_and_dashed_who98_redaction(
    hass: HomeAssistant,
) -> None:
    """Malformed repeated signed-field frames stay linear-time and dashed WHO=98 frames redact."""
    entry = _build_entry(hass, password="1234-5678")
    rec = MyHOMEGatewayHandler(hass=hass, config_entry=entry).trace_recorder
    rec._redact = True

    # Dashed and multiline WHO=98 auth frames redact while preserving whitespace-separated follow-up frames
    assert scrub_bus_frame("*98*1234-5678*0##") == "*#REDACTED##"
    assert scrub_bus_frame("*098*1234-5678*0##") == "*#REDACTED##"
    assert scrub_bus_frame("*98*1234-5678\n5678##") == "*#REDACTED##"
    assert scrub_bus_frame("*98*1234-5678") == "*#REDACTED##"
    assert (
        scrub_bus_frame("*98*1234-5678 *8*9#1#2*2-4000##")
        == "*#REDACTED## *8*9#1#2*2-4000##"
    )
    assert (
        scrub_bus_frame("*98*foo bar *8*9#1#2*2-4000##")
        == "*#REDACTED## *8*9#1#2*2-4000##"
    )
    assert rec._scrub_raw("*98*1234-5678*0##") == "*#REDACTED##"
    assert rec._scrub_raw("*098*1234-5678*0##") == "*#REDACTED##"

    # ReDoS timing guard on malformed repeated signed-field and whitespace inputs
    # (CPU process_time + confirm-on-breach to avoid flakes under pytest -n auto)
    adversarial_inputs = (
        "*1" + "*-1111111111" * 12 + "x##",
        "*2" + "*-1111111111" * 12 + "x##",
        "*8" + "*-1111111111" * 12 + "x##",
        "*#2" + "*-1111111111" * 12 + "x##",
        "*8" + "*1#1#1-1#1#1#1" * 25 + "x##",
        "*#2" + "*1#1#1-1#1#1#1" * 25 + "x##",
        "*98*" + " " * 2000 + "x##",
    )

    def _run_batch() -> float:
        started = time.process_time()
        for payload in adversarial_inputs:
            assert _ASCII_BUS_FRAME_RE.fullmatch(payload) is None
            scrub_bus_frame(payload)
            rec._scrub_raw(payload)
        return time.process_time() - started

    elapsed = _run_batch()
    if elapsed >= 0.1:
        elapsed = min(elapsed, _run_batch(), _run_batch())
    assert elapsed < 0.1, f"Regex scrubbing took {elapsed:.3f}s CPU on adversarial inputs"


