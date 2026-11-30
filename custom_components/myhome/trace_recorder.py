"""Lossless in-band OpenWebNet bus trace recorder (myhome_bus_trace_v1).

Captures raw event-session and command-session traffic directly from the
existing gateway session runners without opening additional TCP sockets on the
gateway. Frames are tapped prior to BusMonitor's 200 ms deduplication window so
rapid scene bursts, dimmer steps, keepalives, and cross-session echoes are
preserved losslessly, buffered in memory, and flushed asynchronously in
compressed gzip members off the Home Assistant event loop.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import gzip
import hashlib
import inspect
import json
import math
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.const import (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_MAC,
    CONF_PASSWORD,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant
from homeassistant.helpers import device_registry as dr
from OWNd.message import OWNMessage

from .const import (
    CONF_PIN_CODE,
    CONF_SSDP_LOCATION,
    CONF_UDN,
    INTEGRATION_VERSION,
    LOGGER,
)
from .where_grammar import where_param

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

TRACE_SCHEMA_VERSION = "myhome_bus_trace_v1"
TRACE_SUBDIR = "myhome_traces"

FLUSH_INTERVAL_SECONDS: float = 30.0
FLUSH_BUFFER_BYTES: int = 64 * 1024

DEFAULT_DURATION_HOURS: float = 168.0
MIN_DURATION_HOURS: float = 0.1
MAX_DURATION_HOURS: float = 720.0

DEFAULT_MAX_MEGABYTES: int = 50
MIN_MAX_MEGABYTES: int = 1
MAX_MAX_MEGABYTES: int = 500

DEFAULT_REDACT: bool = True
_CAP_TRAILER_RESERVE_BYTES: int = 256

_ASCII_BUS_FRAME_RE = re.compile(r"^\*[0-9*#]+##$", re.ASCII)
_AUTH_NEGOTIATION_FRAME_RE = re.compile(r"^\*98\*[0-9*#]*##$", re.ASCII)
_OPEN_AUTH_FRAME_RE = re.compile(r"^\*#[0-9a-fA-F]+##$", re.ASCII)
_HMAC_PROOF_FRAME_RE = re.compile(
    r"^\*#[0-9a-fA-F]{16,}(?:\*[0-9a-fA-F]{16,})+##$", re.ASCII
)
_WHO13_NET4_RE = re.compile(
    r"^\*#13\*([^*]*)\*(#?)(10|11|13|50|51|52)(?:\*[^*#]+){4}##$", re.ASCII
)
_WHO13_MAC6_RE = re.compile(
    r"^\*#13\*([^*]*)\*(#?)12(?:\*[^*#]+){6}##$", re.ASCII
)
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_MAC_RE = re.compile(r"\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b")


def _extract_frame_semantics(
    raw: str, parsed: OWNMessage | None
) -> tuple[str | None, str | None, str | None, str | None]:
    """Extract (who, where, what, dimension) strings from a frame."""
    msg = parsed
    if msg is None and raw.startswith("*") and raw not in ("*#*1##", "*#*0##", "*#*1", "*#*0"):
        with contextlib.suppress(Exception):
            msg = OWNMessage.parse(raw)
    if msg is None:
        return None, None, None, None

    who_raw = getattr(msg, "who", getattr(msg, "_who", None))
    who_str = str(who_raw) if who_raw is not None else None

    where_str: str | None = None
    raw_where = getattr(msg, "where", getattr(msg, "_where", None))
    if raw_where is not None:
        params = [str(p) for p in where_param(msg)]
        where_str = f"{raw_where}#{'#'.join(params)}" if params else str(raw_where)

    what_raw = getattr(msg, "what", getattr(msg, "_what", None))
    what_str = str(what_raw) if what_raw is not None else None

    dim_raw = getattr(msg, "dimension", getattr(msg, "_dimension", None))
    dim_str = str(dim_raw) if dim_raw is not None else None

    return who_str, where_str, what_str, dim_str


def _ensure_safe_dir_sync(trace_dir: Path) -> None:
    """Ensure trace_dir exists as a real directory (not a symlink) with mode 0o700."""
    if trace_dir.is_symlink():
        raise OSError("Refusing symlinked trace directory")
    trace_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(trace_dir, 0o700)


def _reject_symlink_sync(path: Path) -> None:
    """Raise OSError if path is a symbolic link."""
    if path.is_symlink():
        raise OSError(f"Refusing symlink target: {path.name}")


def _append_gzip_bytes_sync(file_path: Path, payload: bytes) -> None:
    """Append compressed gzip bytes to file_path, refusing symlinks and setting 0o600."""
    _ensure_safe_dir_sync(file_path.parent)
    _reject_symlink_sync(file_path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | int(getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(file_path, flags, 0o600)
    with os.fdopen(fd, "ab") as fh:
        fh.write(payload)
        fh.flush()
    with contextlib.suppress(OSError):
        os.chmod(file_path, 0o600)


def _choose_segment_path_sync(trace_dir: Path, gw_tag: str, stamp: str) -> Path:
    """Create trace_dir if needed and return a non-colliding .jsonl.gz segment path."""
    _ensure_safe_dir_sync(trace_dir)
    candidate = trace_dir / f"myhome_trace_{gw_tag}_{stamp}.jsonl.gz"
    if not (candidate.exists() or candidate.is_symlink()):
        return candidate
    idx = 2
    while True:
        alt = trace_dir / f"myhome_trace_{gw_tag}_{stamp}_{idx}.jsonl.gz"
        if not (alt.exists() or alt.is_symlink()):
            return alt
        idx += 1


def _save_active_state_sync(state_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write the active recording state JSON file with mode 0o600."""
    _ensure_safe_dir_sync(state_path.parent)
    _reject_symlink_sync(state_path)
    tmp_path = state_path.with_suffix(".json.tmp")
    _reject_symlink_sync(tmp_path)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | int(getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(tmp_path, flags, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(encoded)
        fh.flush()
    with contextlib.suppress(OSError):
        os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, state_path)
    with contextlib.suppress(OSError):
        os.chmod(state_path, 0o600)


def _remove_active_state_sync(state_path: Path) -> None:
    """Remove the active recording state JSON file if present."""
    if state_path.parent.is_symlink():
        return
    with contextlib.suppress(OSError):
        state_path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        state_path.with_suffix(".json.tmp").unlink(missing_ok=True)


def _load_active_state_sync(
    state_path: Path, trace_dir: Path
) -> dict[str, Any] | None:
    """Load persisted recording state, validate scalar fields, and reconcile disk usage."""
    if trace_dir.is_symlink():
        raise OSError("Refusing symlinked trace directory")
    if state_path.is_symlink():
        _remove_active_state_sync(state_path)
        return None
    try:
        if not state_path.is_file():
            return None
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        _remove_active_state_sync(state_path)
        return None
    if not isinstance(data, dict):
        _remove_active_state_sync(state_path)
        return None

    try:
        end_epoch = float(data.get("end_epoch", 0.0) or 0.0)
        duration_hours = float(data.get("duration_hours", DEFAULT_DURATION_HOURS))
        started_raw = data.get("started_epoch")
        started_epoch = float(started_raw) if started_raw is not None else 0.0
        max_megabytes = int(data.get("max_megabytes", DEFAULT_MAX_MEGABYTES))
        saved_prior = int(data.get("bytes_used_prior", 0) or 0)
        frames_prior = int(data.get("frames_recorded_prior", 0) or 0)
        last_seq = int(data.get("last_seq", 0) or 0)
        if not (
            math.isfinite(end_epoch)
            and math.isfinite(duration_hours)
            and math.isfinite(started_epoch)
        ):
            raise ValueError("Non-finite float in recording state")
    except (ValueError, TypeError, OverflowError):
        _remove_active_state_sync(state_path)
        return None

    files = data.get("files_created")
    clean_files: list[str] = []
    disk_bytes = 0
    if isinstance(files, list):
        for name in files:
            if (
                isinstance(name, str)
                and name not in ("", ".", "..")
                and "/" not in name
                and "\\" not in name
            ):
                fpath = trace_dir / name
                with contextlib.suppress(OSError):
                    if not fpath.is_symlink():
                        clean_files.append(name)
                        if fpath.is_file():
                            disk_bytes += fpath.stat().st_size

    return {
        "started_epoch": started_epoch if started_raw is not None else None,
        "end_epoch": end_epoch,
        "duration_hours": duration_hours,
        "max_megabytes": max(MIN_MAX_MEGABYTES, min(MAX_MAX_MEGABYTES, max_megabytes)),
        "redact": bool(data.get("redact", DEFAULT_REDACT)),
        "bytes_used_prior": max(0, saved_prior, disk_bytes),
        "frames_recorded_prior": max(0, frames_prior),
        "last_seq": max(0, last_seq),
        "files_created": clean_files,
    }


def _count_frame_categories(lines: list[str]) -> tuple[int, int, int, int]:
    """Count (event_rx, cmd_tx, cmd_rx, session_events) in a list of JSONL lines."""
    ev_rx = cmd_tx = cmd_rx = sess = 0
    for line in lines:
        with contextlib.suppress(ValueError, TypeError):
            rec = json.loads(line)
            rtype = rec.get("type")
            if rtype == "frame":
                ch = rec.get("channel")
                direction = rec.get("direction")
                if ch == "event":
                    ev_rx += 1
                elif ch == "cmd" and direction == "tx":
                    cmd_tx += 1
                elif ch == "cmd" and direction == "rx":
                    cmd_rx += 1
            elif rtype == "session":
                sess += 1
    return ev_rx, cmd_tx, cmd_rx, sess


def _flush_batches_sync(
    batches: list[tuple[Path, list[str]]],
    bytes_already_used: int,
    max_bytes: int,
    cap_line_factory: Callable[[int], str],
    next_seq: int,
    state_path: Path | None,
    state_snapshot: dict[str, Any] | None,
) -> tuple[int, bool, tuple[int, int, int, int], int]:
    """Compress and append queued JSONL batches, enforcing max_bytes strictly.

    Returns (bytes_written_now, cap_reached, dropped_counts, final_seq).
    """
    bytes_written_now = 0
    running_total = bytes_already_used
    dropped_ev_rx = dropped_cmd_tx = dropped_cmd_rx = dropped_sess = 0
    final_seq = next_seq

    for idx, (file_path, lines) in enumerate(batches):
        if not lines:
            continue
        _ensure_safe_dir_sync(file_path.parent)
        _reject_symlink_sync(file_path)
        raw_payload = "".join(lines).encode("utf-8")
        compressed = gzip.compress(raw_payload, compresslevel=6)

        if running_total + len(compressed) <= max(0, max_bytes - _CAP_TRAILER_RESERVE_BYTES):
            _append_gzip_bytes_sync(file_path, compressed)
            bytes_written_now += len(compressed)
            running_total += len(compressed)
            continue

        # Size cap reached on this batch: binary-search largest prefix that fits
        # alongside the terminal size_cap_reached session line under max_bytes.
        budget = max(0, max_bytes - running_total)
        cap_seq_base = next_seq
        lo = 0
        hi = len(lines)
        best_compressed: bytes | None = None
        best_k = 0
        best_cap_seq = cap_seq_base

        # Preserve header line if this is a brand-new segment file
        header_idx = next(
            (i for i, ln in enumerate(lines) if '"type":"header"' in ln.replace(" ", "")),
            None,
        )
        min_k = (
            (header_idx + 1)
            if (header_idx is not None and not (file_path.exists() or file_path.is_symlink()))
            else 0
        )

        while lo <= hi:
            mid = (lo + hi) // 2
            kept = lines[:mid]
            seq_for_cap = cap_seq_base
            for rev_line in reversed(kept):
                with contextlib.suppress(ValueError, TypeError):
                    parsed_line = json.loads(rev_line)
                    if isinstance(parsed_line.get("seq"), int):
                        seq_for_cap = int(parsed_line["seq"]) + 1
                        break
            else:
                for fwd_line in lines[mid:]:
                    with contextlib.suppress(ValueError, TypeError):
                        parsed_line = json.loads(fwd_line)
                        if isinstance(parsed_line.get("seq"), int):
                            seq_for_cap = int(parsed_line["seq"])
                            break

            candidate_str = "".join(kept) + cap_line_factory(seq_for_cap)
            cand_gz = gzip.compress(candidate_str.encode("utf-8"), compresslevel=6)
            if len(cand_gz) <= budget:
                best_compressed = cand_gz
                best_k = mid
                best_cap_seq = seq_for_cap
                lo = mid + 1
            else:
                hi = mid - 1

        if best_compressed is None and min_k > 0:
            fallback_str = "".join(lines[:min_k]) + cap_line_factory(cap_seq_base)
            best_compressed = gzip.compress(fallback_str.encode("utf-8"), compresslevel=6)
            best_k = min_k
            best_cap_seq = cap_seq_base

        if best_compressed is not None:
            _append_gzip_bytes_sync(file_path, best_compressed)
            bytes_written_now += len(best_compressed)
            running_total += len(best_compressed)
            final_seq = best_cap_seq

        unwritten_lines = list(lines[best_k:])
        for _, later_lines in batches[idx + 1 :]:
            unwritten_lines.extend(later_lines)
        d_ev, d_ctx, d_crx, d_s = _count_frame_categories(unwritten_lines)
        dropped_ev_rx += d_ev
        dropped_cmd_tx += d_ctx
        dropped_cmd_rx += d_crx
        dropped_sess += d_s - (1 if best_compressed is not None else 0)

        if state_path is not None:
            _remove_active_state_sync(state_path)

        return (
            bytes_written_now,
            True,
            (dropped_ev_rx, dropped_cmd_tx, dropped_cmd_rx, dropped_sess),
            final_seq,
        )

    if state_path is not None and state_snapshot is not None:
        updated_state = dict(state_snapshot)
        updated_state["bytes_used_prior"] = running_total
        _save_active_state_sync(state_path, updated_state)

    return bytes_written_now, False, (0, 0, 0, 0), final_seq


class BusTraceRecorder:
    """Non-blocking, daily-rotated gzipped JSONL bus trace recorder."""

    def __init__(
        self,
        handler: MyHOMEGatewayHandler | Any,
        *,
        hass: HomeAssistant | None = None,
        flush_interval: float = FLUSH_INTERVAL_SECONDS,
        flush_buffer_bytes: int = FLUSH_BUFFER_BYTES,
    ) -> None:
        """Initialize the bus trace recorder attached to a gateway handler."""
        self.handler = handler
        self._hass_override = hass
        self._flush_interval = float(flush_interval)
        self._flush_buffer_bytes = int(flush_buffer_bytes)

        self._active: bool = False
        self._redact: bool = DEFAULT_REDACT
        self._duration_hours: float = DEFAULT_DURATION_HOURS
        self._max_megabytes: int = DEFAULT_MAX_MEGABYTES
        self._max_bytes: int = DEFAULT_MAX_MEGABYTES * 1024 * 1024

        self._started_epoch: float | None = None
        self._end_epoch: float | None = None
        self._seq: int = 0
        self._last_frame_mono_ns: int | None = None

        self._bytes_used_prior: int = 0
        self._bytes_written_session: int = 0
        self._frames_recorded_prior: int = 0
        self._event_rx_frames: int = 0
        self._cmd_tx_frames: int = 0
        self._cmd_rx_frames: int = 0
        self._session_events: int = 0
        self._stop_reason: str | None = None

        self._current_segment_day: str | None = None
        self._current_file_path: Path | None = None
        self._files_created: list[str] = []
        self._pending_batches: collections.deque[tuple[Path, list[str]]] = (
            collections.deque()
        )
        self._pending_raw_bytes: int = 0

        self._flush_lock: asyncio.Lock = asyncio.Lock()
        self._flush_handle: asyncio.TimerHandle | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._duration_handle: asyncio.TimerHandle | None = None
        self._duration_task: asyncio.Task[dict[str, Any]] | None = None
        self._stop_unsub: CALLBACK_TYPE | None = None

    @property
    def hass(self) -> HomeAssistant | Any:
        """Return the HomeAssistant instance."""
        if self._hass_override is not None:
            return self._hass_override
        return getattr(self.handler, "hass", None)

    @property
    def is_recording(self) -> bool:
        """Whether bus trace recording is currently active."""
        return self._active

    @property
    def _entry_id(self) -> str:
        """Return safe config entry identifier for state persistence."""
        cfg_entry = getattr(self.handler, "config_entry", None)
        raw_id = getattr(cfg_entry, "entry_id", None)
        if isinstance(raw_id, str) and raw_id.strip():
            return re.sub(r"[^A-Za-z0-9_.-]", "_", raw_id.strip())
        mac = self._normalized_mac()
        if mac:
            return hashlib.sha256(mac.encode("utf-8")).hexdigest()[:12]
        return "default"

    def _normalized_mac(self) -> str:
        """Return formatted lowercase MAC address if available."""
        raw_mac = getattr(self.handler, "mac", None)
        if not isinstance(raw_mac, str) or not raw_mac.strip():
            cfg_entry = getattr(self.handler, "config_entry", None)
            cfg_data = getattr(cfg_entry, "data", None)
            if isinstance(cfg_data, Mapping):
                raw_mac = cfg_data.get(CONF_MAC)
        if not isinstance(raw_mac, str) or not raw_mac.strip():
            return ""
        formatted = dr.format_mac(raw_mac.strip())
        return formatted if formatted else raw_mac.strip().lower()

    @property
    def gw_tag(self) -> str:
        """Return filename gateway tag (8-hex SHA-256 digest when redact=True)."""
        mac = self._normalized_mac()
        seed = mac or self._entry_id
        if self._redact:
            return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
        compact = re.sub(r"[^0-9a-fA-F]", "", mac).lower()
        return compact or hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]

    def _trace_dir(self) -> Path:
        """Return `<config>/myhome_traces` directory path."""
        hass = self.hass
        cfg = getattr(hass, "config", None)
        path_fn = getattr(cfg, "path", None)
        if callable(path_fn):
            resolved = path_fn(TRACE_SUBDIR)
            if isinstance(resolved, (str, os.PathLike)):
                return Path(resolved)
        cfg_dir = getattr(cfg, "config_dir", None)
        if isinstance(cfg_dir, (str, os.PathLike)):
            return Path(cfg_dir) / TRACE_SUBDIR
        return Path(TRACE_SUBDIR)

    def _state_file_path(self) -> Path:
        """Return `.active_recording_<entry_id>.json` path."""
        return self._trace_dir() / f".active_recording_{self._entry_id}.json"

    @property
    def bytes_written(self) -> int:
        """Return total compressed bytes written across prior and current segments."""
        return self._bytes_used_prior + self._bytes_written_session

    @property
    def frames_recorded(self) -> int:
        """Return total frames recorded across prior and current segments."""
        return (
            self._frames_recorded_prior
            + self._event_rx_frames
            + self._cmd_tx_frames
            + self._cmd_rx_frames
        )

    def _gateway_model(self) -> str:
        """Return safe gateway model string."""
        model = getattr(self.handler, "model", None)
        if isinstance(model, str) and model.strip():
            return model.strip()
        gw = getattr(self.handler, "gateway", None)
        gw_model = getattr(gw, "model_name", None)
        if isinstance(gw_model, str) and gw_model.strip():
            return gw_model.strip()
        return "Generic"

    def _firmware_version(self) -> str:
        """Return safe gateway firmware version string."""
        fw = getattr(self.handler, "firmware", None)
        if isinstance(fw, str):
            return fw.strip()
        gw = getattr(self.handler, "gateway", None)
        gw_fw = getattr(gw, "firmware", None)
        if isinstance(gw_fw, str):
            return gw_fw.strip()
        return ""

    def _secret_literals(self) -> tuple[str, ...]:
        """Collect household PII literals from config_entry.data for non-frame scrubbing."""
        cfg_entry = getattr(self.handler, "config_entry", None)
        cfg_data = getattr(cfg_entry, "data", None)
        candidates: set[str] = set()
        entry_title = getattr(cfg_entry, "title", None)
        if isinstance(entry_title, str) and len(entry_title.strip()) >= 4:
            candidates.add(entry_title.strip())
        if isinstance(cfg_data, Mapping):
            for key in (
                CONF_HOST,
                CONF_MAC,
                CONF_PASSWORD,
                CONF_PIN_CODE,
                CONF_UDN,
                CONF_SSDP_LOCATION,
                CONF_FRIENDLY_NAME,
                "pin",
                "id",
            ):
                val = cfg_data.get(key)
                if isinstance(val, str) and len(val.strip()) >= 4:
                    candidates.add(val.strip())
        mac = self._normalized_mac()
        if len(mac) >= 4:
            candidates.add(mac)
            candidates.add(mac.upper())
            hyphen_mac = mac.replace(":", "-")
            candidates.add(hyphen_mac)
            candidates.add(hyphen_mac.upper())
            compact = mac.replace(":", "")
            if len(compact) >= 6:
                candidates.add(compact)
                candidates.add(compact.upper())
        return tuple(sorted(candidates, key=len, reverse=True))

    def _scrub_raw(self, raw: str) -> str:
        """Scrub network/credential payloads when redact=True while preserving bus frames."""
        cleaned = str(raw).strip()
        if not self._redact:
            return cleaned

        if (
            _AUTH_NEGOTIATION_FRAME_RE.fullmatch(cleaned) is not None
            or _OPEN_AUTH_FRAME_RE.fullmatch(cleaned) is not None
            or _HMAC_PROOF_FRAME_RE.fullmatch(cleaned) is not None
        ):
            return "*#REDACTED##"

        m_net4 = _WHO13_NET4_RE.fullmatch(cleaned)
        if m_net4 is not None:
            return f"*#13*{m_net4.group(1)}*{m_net4.group(2)}{m_net4.group(3)}*0*0*0*0##"

        m_mac6 = _WHO13_MAC6_RE.fullmatch(cleaned)
        if m_mac6 is not None:
            return f"*#13*{m_mac6.group(1)}*{m_mac6.group(2)}12*0*0*0*0*0*0##"

        if _ASCII_BUS_FRAME_RE.fullmatch(cleaned) is not None:
            return cleaned

        scrubbed = cleaned
        for secret in self._secret_literals():
            if secret in scrubbed:
                scrubbed = scrubbed.replace(secret, "[REDACTED]")
        scrubbed = _URL_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _IPV4_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _MAC_RE.sub("[REDACTED]", scrubbed)
        return scrubbed

    async def _async_run_in_executor(self, func: Callable[..., Any], *args: Any) -> Any:
        """Execute blocking file/gzip operations off the event loop."""
        hass = self.hass
        add_job = getattr(hass, "async_add_executor_job", None)
        if callable(add_job):
            maybe_coro = add_job(func, *args)
            if inspect.isawaitable(maybe_coro):
                return await maybe_coro
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, func, *args)

    def _build_header_line(self, now_utc: datetime, mono_ns: int) -> str:
        """Build JSONL header line for a trace segment."""
        header = {
            "schema": TRACE_SCHEMA_VERSION,
            "type": "header",
            "started_iso": now_utc.isoformat(),
            "mono_ns": mono_ns,
            "gateway_model": self._gateway_model(),
            "firmware_version": self._firmware_version(),
            "integration_version": INTEGRATION_VERSION,
            "redacted": bool(self._redact),
        }
        return json.dumps(header, separators=(",", ":")) + "\n"

    def _build_session_line(
        self,
        *,
        seq: int,
        mono_ns: int,
        channel: str,
        event: str,
        tx_raw: str | None = None,
        outcome: str | None = None,
        latency_ms: float | None = None,
        rx_frames: list[str] | None = None,
    ) -> str:
        """Build JSONL session/outcome record line."""
        record = {
            "type": "session",
            "seq": seq,
            "mono_ns": mono_ns,
            "channel": channel,
            "event": event,
            "tx_raw": tx_raw,
            "outcome": outcome,
            "latency_ms": latency_ms,
            "rx_frames": rx_frames,
        }
        return json.dumps(record, separators=(",", ":")) + "\n"

    def _append_line(self, file_path: Path, line: str) -> None:
        """Append one JSONL line to the in-memory batch deque."""
        if self._pending_batches and self._pending_batches[-1][0] == file_path:
            self._pending_batches[-1][1].append(line)
        else:
            self._pending_batches.append((file_path, [line]))
        self._pending_raw_bytes += len(line.encode("utf-8"))

    def _subtract_unwritten_batches(
        self, batches: Iterable[tuple[Path, list[str]]]
    ) -> None:
        """Subtract frame/session category counts for unwritten batches."""
        unwritten: list[str] = []
        for _, b_lines in batches:
            unwritten.extend(b_lines)
        d_ev, d_ctx, d_crx, d_sess = _count_frame_categories(unwritten)
        self._event_rx_frames = max(0, self._event_rx_frames - d_ev)
        self._cmd_tx_frames = max(0, self._cmd_tx_frames - d_ctx)
        self._cmd_rx_frames = max(0, self._cmd_rx_frames - d_crx)
        self._session_events = max(0, self._session_events - d_sess)

    def _discard_pending_batches(self) -> None:
        """Clear pending in-memory batches and reconcile counters for dropped lines."""
        if self._pending_batches:
            self._subtract_unwritten_batches(list(self._pending_batches))
            self._pending_batches.clear()
        self._pending_raw_bytes = 0

    async def _async_disarm_on_io_error(
        self,
        err: OSError,
        context: str,
        failed_batches: list[tuple[Path, list[str]]] | None = None,
    ) -> None:
        """Isolate disk I/O errors so gateway sessions, setup, and unload never crash."""
        LOGGER.warning(
            "%s Bus trace recorder disk I/O error during %s (%s); disarming recorder.",
            getattr(self.handler, "log_id", "[MyHOME]"),
            context,
            err,
        )
        if failed_batches:
            self._subtract_unwritten_batches(failed_batches)
        self._discard_pending_batches()
        self._active = False
        self._stop_reason = "io_error"
        self._cancel_flush_timer()
        self._cancel_duration_timer()
        self._unregister_hass_stop_listener()
        with contextlib.suppress(OSError):
            await self._async_run_in_executor(
                _remove_active_state_sync, self._state_file_path()
            )

    def _rotate_segment_if_needed(self, now_utc: datetime, mono_ns: int) -> Path:
        """Ensure an active daily segment exists, rotating on UTC date change."""
        day_str = now_utc.strftime("%Y%m%d")
        if (
            self._current_file_path is not None
            and self._current_segment_day == day_str
        ):
            return self._current_file_path

        stamp = now_utc.strftime("%Y%m%d_%H%M%S")
        trace_dir = self._trace_dir()
        base_name = f"myhome_trace_{self.gw_tag}_{stamp}.jsonl.gz"
        if base_name in self._files_created:
            idx = 2
            while f"myhome_trace_{self.gw_tag}_{stamp}_{idx}.jsonl.gz" in self._files_created:
                idx += 1
            base_name = f"myhome_trace_{self.gw_tag}_{stamp}_{idx}.jsonl.gz"

        new_path = trace_dir / base_name
        self._current_segment_day = day_str
        self._current_file_path = new_path
        self._files_created.append(base_name)
        self._last_frame_mono_ns = None
        self._append_line(new_path, self._build_header_line(now_utc, mono_ns))
        return new_path

    def _state_snapshot(self) -> dict[str, Any]:
        """Build persisted active-recording metadata dictionary (zero PII)."""
        return {
            "started_epoch": self._started_epoch,
            "end_epoch": self._end_epoch,
            "duration_hours": self._duration_hours,
            "max_megabytes": self._max_megabytes,
            "redact": self._redact,
            "bytes_used_prior": self.bytes_written,
            "frames_recorded_prior": self.frames_recorded,
            "last_seq": self._seq,
            "files_created": list(self._files_created),
        }

    def _arm_flush_timer(self) -> None:
        """Arm a single-shot periodic flush timer while buffered lines exist."""
        if not self._active or self._flush_handle is not None:
            return
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            self._flush_handle = loop.call_later(
                self._flush_interval, self._on_flush_timer
            )

    def _cancel_flush_timer(self) -> None:
        """Cancel any pending periodic flush timer."""
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None

    def _on_flush_timer(self) -> None:
        """Periodic timer callback scheduling an async disk flush."""
        self._flush_handle = None
        if self._active and self._pending_batches:
            self._schedule_flush()

    def _schedule_flush(self) -> None:
        """Spawn a background flush task if none is currently running."""
        self._cancel_flush_timer()
        if self._flush_task is not None and not self._flush_task.done():
            return
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            self._flush_task = loop.create_task(self.async_flush(drain_all=False))

    def _arm_duration_timer(self, remaining_seconds: float) -> None:
        """Arm the recording duration auto-stop timer."""
        self._cancel_duration_timer()
        delay = max(0.0, float(remaining_seconds))
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            self._duration_handle = loop.call_later(delay, self._on_duration_reached)

    def _cancel_duration_timer(self) -> None:
        """Cancel the duration auto-stop timer."""
        if self._duration_handle is not None:
            self._duration_handle.cancel()
            self._duration_handle = None

    def _on_duration_reached(self) -> None:
        """Callback invoked when duration_hours elapses."""
        self._duration_handle = None
        if not self._active:
            return
        if self._duration_task is not None and not self._duration_task.done():
            return
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            self._duration_task = loop.create_task(
                self.async_stop(reason="duration_reached")
            )

    def _register_hass_stop_listener(self) -> None:
        """Subscribe once to EVENT_HOMEASSISTANT_STOP for clean shutdown flush."""
        self._unregister_hass_stop_listener()
        hass = self.hass
        bus = getattr(hass, "bus", None)
        hass_loop = getattr(hass, "loop", None)
        if bus is not None and isinstance(hass_loop, asyncio.AbstractEventLoop):
            unsub = bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_on_hass_stop
            )
            if callable(unsub):
                self._stop_unsub = unsub

    def _unregister_hass_stop_listener(self) -> None:
        """Unsubscribe from EVENT_HOMEASSISTANT_STOP if still registered."""
        if self._stop_unsub is not None:
            with contextlib.suppress(Exception):
                self._stop_unsub()
            self._stop_unsub = None

    async def _async_on_hass_stop(self, _event: Event) -> None:
        """Flush buffered trace data on Home Assistant stop without erasing resume state."""
        self._stop_unsub = None
        await self.async_suspend()

    def _current_flush_threshold(self) -> int:
        """Compute byte threshold for triggering an immediate background flush."""
        remaining_budget = max(0, self._max_bytes - self.bytes_written)
        return min(self._flush_buffer_bytes, max(2048, remaining_budget))

    def _maybe_trigger_flush(self) -> None:
        """Trigger immediate flush at >= 64 KiB or approaching max_bytes, else arm 30s timer."""
        if self._pending_raw_bytes >= self._current_flush_threshold():
            self._schedule_flush()
        else:
            self._arm_flush_timer()

    def record_frame(
        self,
        *,
        channel: str,
        direction: str,
        raw: str,
        parsed: OWNMessage | None = None,
    ) -> None:
        """Record a single bus frame into the memory buffer (O(1), non-blocking)."""
        if not self._active:
            return
        if self._end_epoch is not None and time.time() >= self._end_epoch:
            self._on_duration_reached()
            return

        now_utc = datetime.now(timezone.utc)
        mono_ns = time.monotonic_ns()
        seg_path = self._rotate_segment_if_needed(now_utc, mono_ns)

        if self._last_frame_mono_ns is None:
            dt_ms = 0.0
        else:
            dt_ms = round(max(0.0, (mono_ns - self._last_frame_mono_ns) / 1_000_000.0), 3)
        self._last_frame_mono_ns = mono_ns

        scrubbed_raw = self._scrub_raw(raw)
        parsed_for_meta = (
            None
            if (self._redact and scrubbed_raw != str(raw).strip())
            else parsed
        )
        who_s, where_s, what_s, dim_s = _extract_frame_semantics(
            scrubbed_raw, parsed_for_meta
        )

        self._seq += 1
        ch_norm = "cmd" if channel == "cmd" else "event"
        dir_norm = "tx" if direction == "tx" else "rx"
        if ch_norm == "event":
            self._event_rx_frames += 1
        elif dir_norm == "tx":
            self._cmd_tx_frames += 1
        else:
            self._cmd_rx_frames += 1

        frame_obj = {
            "type": "frame",
            "seq": self._seq,
            "mono_ns": mono_ns,
            "dt_ms": dt_ms,
            "iso": now_utc.isoformat(),
            "channel": ch_norm,
            "direction": dir_norm,
            "raw": scrubbed_raw,
            "who": who_s,
            "where": where_s,
            "what": what_s,
            "dimension": dim_s,
        }
        self._append_line(seg_path, json.dumps(frame_obj, separators=(",", ":")) + "\n")
        self._maybe_trigger_flush()

    def record_session(
        self,
        channel: str,
        event: str,
        *,
        tx_raw: str | None = None,
        outcome: str | None = None,
        latency_ms: float | None = None,
        rx_frames: list[str] | None = None,
    ) -> None:
        """Record a session lifecycle or command completion outcome line (O(1), non-blocking)."""
        if not self._active:
            return
        if (
            self._end_epoch is not None
            and event not in ("recording_stopped", "duration_reached", "size_cap_reached")
            and time.time() >= self._end_epoch
        ):
            self._on_duration_reached()
            return

        now_utc = datetime.now(timezone.utc)
        mono_ns = time.monotonic_ns()
        seg_path = self._rotate_segment_if_needed(now_utc, mono_ns)

        self._seq += 1
        self._session_events += 1

        clean_tx = self._scrub_raw(tx_raw) if tx_raw is not None else None
        clean_rx = (
            [self._scrub_raw(r) for r in rx_frames] if rx_frames is not None else None
        )
        rounded_latency = round(float(latency_ms), 3) if latency_ms is not None else None

        line = self._build_session_line(
            seq=self._seq,
            mono_ns=mono_ns,
            channel=channel,
            event=event,
            tx_raw=clean_tx,
            outcome=outcome,
            latency_ms=rounded_latency,
            rx_frames=clean_rx,
        )
        self._append_line(seg_path, line)
        self._maybe_trigger_flush()

    async def async_flush(
        self, *, persist_state: bool = True, drain_all: bool = True
    ) -> None:
        """Flush pending JSONL lines to compressed .jsonl.gz blocks via executor."""
        async with self._flush_lock:
            self._cancel_flush_timer()
            first_pass = True
            while self._pending_batches and (
                first_pass
                or drain_all
                or not persist_state
                or self._pending_raw_bytes >= self._current_flush_threshold()
            ):
                first_pass = False
                batches = list(self._pending_batches)
                self._pending_batches.clear()
                self._pending_raw_bytes = 0

                def _make_cap_line(seq_num: int) -> str:
                    return self._build_session_line(
                        seq=seq_num,
                        mono_ns=time.monotonic_ns(),
                        channel="recorder",
                        event="size_cap_reached",
                    )

                state_path = (
                    self._state_file_path() if (persist_state and self._active) else None
                )
                snapshot = self._state_snapshot() if state_path is not None else None

                try:
                    written_now, cap_hit, dropped_counts, final_seq = (
                        await self._async_run_in_executor(
                            _flush_batches_sync,
                            batches,
                            self.bytes_written,
                            self._max_bytes,
                            _make_cap_line,
                            self._seq + 1,
                            state_path,
                            snapshot,
                        )
                    )
                except OSError as err:
                    await self._async_disarm_on_io_error(err, "flush", batches)
                    return

                self._bytes_written_session += written_now

                if cap_hit:
                    d_ev, d_ctx, d_crx, d_sess = dropped_counts
                    self._event_rx_frames = max(0, self._event_rx_frames - d_ev)
                    self._cmd_tx_frames = max(0, self._cmd_tx_frames - d_ctx)
                    self._cmd_rx_frames = max(0, self._cmd_rx_frames - d_crx)
                    self._session_events = max(0, self._session_events - d_sess)
                    self._discard_pending_batches()
                    self._seq = final_seq
                    self._active = False
                    self._stop_reason = "size_cap_reached"
                    self._cancel_flush_timer()
                    self._cancel_duration_timer()
                    self._unregister_hass_stop_listener()
                    with contextlib.suppress(OSError):
                        await self._async_run_in_executor(
                            _remove_active_state_sync, self._state_file_path()
                        )
                    LOGGER.info(
                        "%s Bus trace recording stopped automatically: %d MB size cap reached (%d bytes).",
                        getattr(self.handler, "log_id", "[MyHOME]"),
                        self._max_megabytes,
                        self.bytes_written,
                    )
                    return

            if self._active and self._pending_batches:
                self._arm_flush_timer()

    async def async_start(
        self,
        *,
        duration_hours: float = DEFAULT_DURATION_HOURS,
        max_megabytes: int = DEFAULT_MAX_MEGABYTES,
        redact: bool = DEFAULT_REDACT,
    ) -> dict[str, Any]:
        """Start a new lossless bus trace recording session."""
        if self._active:
            await self.async_stop(reason="restarted")

        dur_h = max(MIN_DURATION_HOURS, min(MAX_DURATION_HOURS, float(duration_hours)))
        max_mb = max(MIN_MAX_MEGABYTES, min(MAX_MAX_MEGABYTES, int(max_megabytes)))

        now_epoch = time.time()
        now_utc = datetime.now(timezone.utc)
        mono_ns = time.monotonic_ns()

        self._redact = bool(redact)
        self._duration_hours = dur_h
        self._max_megabytes = max_mb
        self._max_bytes = max_mb * 1024 * 1024
        self._started_epoch = now_epoch
        self._end_epoch = now_epoch + (dur_h * 3600.0)
        self._seq = 0
        self._last_frame_mono_ns = None
        self._bytes_used_prior = 0
        self._bytes_written_session = 0
        self._frames_recorded_prior = 0
        self._event_rx_frames = 0
        self._cmd_tx_frames = 0
        self._cmd_rx_frames = 0
        self._session_events = 0
        self._stop_reason = None
        self._files_created = []
        self._pending_batches.clear()
        self._pending_raw_bytes = 0

        stamp = now_utc.strftime("%Y%m%d_%H%M%S")
        try:
            seg_path = await self._async_run_in_executor(
                _choose_segment_path_sync, self._trace_dir(), self.gw_tag, stamp
            )
        except OSError as err:
            await self._async_disarm_on_io_error(err, "start")
            return self.status()

        self._current_segment_day = now_utc.strftime("%Y%m%d")
        self._current_file_path = seg_path
        self._files_created.append(seg_path.name)

        self._active = True
        self._append_line(seg_path, self._build_header_line(now_utc, mono_ns))
        self.record_session("recorder", "recording_started")

        self._register_hass_stop_listener()
        self._arm_duration_timer(self._end_epoch - time.time())
        await self.async_flush(persist_state=True)
        if not self._active:
            return self.status()

        LOGGER.info(
            "%s Started lossless bus trace recording (%s, max=%d MB, duration=%.1f h, redact=%s).",
            getattr(self.handler, "log_id", "[MyHOME]"),
            seg_path.name,
            self._max_megabytes,
            self._duration_hours,
            self._redact,
        )
        return self.status()

    async def async_resume_if_needed(self) -> bool:
        """Resume an active multi-day recording across Home Assistant restarts."""
        if self._active:
            return True

        state_path = self._state_file_path()
        trace_dir = self._trace_dir()
        try:
            saved = await self._async_run_in_executor(
                _load_active_state_sync, state_path, trace_dir
            )
        except OSError as err:
            await self._async_disarm_on_io_error(err, "resume_load")
            return False
        if saved is None:
            return False

        now_epoch = time.time()
        end_epoch = float(saved["end_epoch"])
        max_mb = int(saved["max_megabytes"])
        max_bytes = max_mb * 1024 * 1024
        bytes_prior = int(saved["bytes_used_prior"])
        frames_prior = int(saved["frames_recorded_prior"])
        prior_files = list(saved["files_created"])

        if end_epoch <= now_epoch:
            self._bytes_used_prior = bytes_prior
            self._frames_recorded_prior = frames_prior
            self._files_created = prior_files
            self._stop_reason = "duration_reached"
            with contextlib.suppress(OSError):
                await self._async_run_in_executor(_remove_active_state_sync, state_path)
            return False

        if bytes_prior >= max_bytes:
            self._bytes_used_prior = bytes_prior
            self._frames_recorded_prior = frames_prior
            self._files_created = prior_files
            self._stop_reason = "size_cap_reached"
            with contextlib.suppress(OSError):
                await self._async_run_in_executor(_remove_active_state_sync, state_path)
            return False

        now_utc = datetime.now(timezone.utc)
        mono_ns = time.monotonic_ns()

        self._redact = bool(saved["redact"])
        self._duration_hours = float(saved["duration_hours"])
        self._max_megabytes = max_mb
        self._max_bytes = max_bytes
        self._started_epoch = float(saved["started_epoch"] or now_epoch)
        self._end_epoch = end_epoch
        self._seq = int(saved["last_seq"])
        self._last_frame_mono_ns = None
        self._bytes_used_prior = bytes_prior
        self._bytes_written_session = 0
        self._frames_recorded_prior = frames_prior
        self._event_rx_frames = 0
        self._cmd_tx_frames = 0
        self._cmd_rx_frames = 0
        self._session_events = 0
        self._stop_reason = None
        self._files_created = prior_files
        self._pending_batches.clear()
        self._pending_raw_bytes = 0

        stamp = now_utc.strftime("%Y%m%d_%H%M%S")
        try:
            seg_path = await self._async_run_in_executor(
                _choose_segment_path_sync, trace_dir, self.gw_tag, stamp
            )
        except OSError as err:
            await self._async_disarm_on_io_error(err, "resume_open")
            return False

        self._current_segment_day = now_utc.strftime("%Y%m%d")
        self._current_file_path = seg_path
        if seg_path.name not in self._files_created:
            self._files_created.append(seg_path.name)

        self._active = True
        self._append_line(seg_path, self._build_header_line(now_utc, mono_ns))
        self.record_session("recorder", "recording_resumed")

        self._register_hass_stop_listener()
        self._arm_duration_timer(self._end_epoch - now_epoch)
        await self.async_flush(persist_state=True)
        if not self._active:
            return False

        LOGGER.info(
            "%s Resumed bus trace recording (%s, %.1f h remaining, %d/%d bytes used).",
            getattr(self.handler, "log_id", "[MyHOME]"),
            seg_path.name,
            max(0.0, (self._end_epoch - now_epoch) / 3600.0),
            self.bytes_written,
            self._max_bytes,
        )
        return True

    async def _async_drain_tasks(self) -> None:
        """Await any in-flight background flush or duration auto-stop tasks."""
        current = asyncio.current_task()
        if (
            self._duration_task is not None
            and self._duration_task is not current
            and not self._duration_task.done()
        ):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._duration_task
        if self._duration_task is not current:
            self._duration_task = None

        if (
            self._flush_task is not None
            and self._flush_task is not current
            and not self._flush_task.done()
        ):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._flush_task
        if self._flush_task is not current:
            self._flush_task = None

    async def async_stop(self, *, reason: str = "stopped") -> dict[str, Any]:
        """Stop active recording, flush remaining data, and delete resume state."""
        self._cancel_flush_timer()
        self._cancel_duration_timer()
        self._unregister_hass_stop_listener()
        await self._async_drain_tasks()

        try:
            if self._active:
                event_name = (
                    "duration_reached"
                    if reason == "duration_reached"
                    else "size_cap_reached"
                    if reason == "size_cap_reached"
                    else "recording_stopped"
                )
                self.record_session("recorder", event_name)
                self._cancel_flush_timer()
                self._active = False
                self._stop_reason = reason
                await self.async_flush(persist_state=False)

            with contextlib.suppress(OSError):
                await self._async_run_in_executor(
                    _remove_active_state_sync, self._state_file_path()
                )
            return self.status()
        finally:
            if self._duration_task is asyncio.current_task():
                self._duration_task = None

    async def async_suspend(self) -> None:
        """Flush buffered frames on entry unload or HA stop while preserving auto-resume state."""
        self._cancel_flush_timer()
        self._cancel_duration_timer()
        self._unregister_hass_stop_listener()
        await self._async_drain_tasks()

        if not self._active:
            return

        self._active = False
        await self.async_flush(persist_state=False)
        if self._stop_reason is None:
            snapshot = self._state_snapshot()
            try:
                await self._async_run_in_executor(
                    _save_active_state_sync, self._state_file_path(), snapshot
                )
            except OSError as err:
                await self._async_disarm_on_io_error(err, "suspend")
                return
            self._stop_reason = "suspended"

    def status(self) -> dict[str, Any]:
        """Return safe, PII-free recording status summary."""
        now_epoch = time.time()
        started_iso = (
            datetime.fromtimestamp(self._started_epoch, tz=timezone.utc).isoformat()
            if self._started_epoch is not None
            else None
        )
        end_iso = (
            datetime.fromtimestamp(self._end_epoch, tz=timezone.utc).isoformat()
            if self._end_epoch is not None
            else None
        )
        remaining_s = (
            round(max(0.0, self._end_epoch - now_epoch), 1)
            if (self._active and self._end_epoch is not None)
            else 0.0
        )
        return {
            "active": self._active,
            "schema": TRACE_SCHEMA_VERSION,
            "redacted": self._redact,
            "gw_tag": self.gw_tag,
            "trace_dir": TRACE_SUBDIR,
            "current_file": self._current_file_path.name if self._current_file_path else None,
            "files": list(self._files_created),
            "started_iso": started_iso,
            "end_iso": end_iso,
            "remaining_seconds": remaining_s,
            "duration_hours": self._duration_hours,
            "max_megabytes": self._max_megabytes,
            "bytes_written": self.bytes_written,
            "buffered_bytes": self._pending_raw_bytes,
            "frames_recorded": self.frames_recorded,
            "event_rx_frames": self._event_rx_frames,
            "cmd_tx_frames": self._cmd_tx_frames,
            "cmd_rx_frames": self._cmd_rx_frames,
            "session_events": self._session_events,
            "stop_reason": self._stop_reason,
        }

    def as_diagnostics(self) -> dict[str, Any]:
        """Return redacted diagnostics payload (basenames + byte/frame counts only)."""
        info = self.status()
        if not self._redact:
            hashed_tag = hashlib.sha256(
                (self._normalized_mac() or self._entry_id).encode("utf-8")
            ).hexdigest()[:8]
            raw_tag = self.gw_tag
            info["gw_tag"] = hashed_tag
            if isinstance(info["current_file"], str):
                info["current_file"] = info["current_file"].replace(raw_tag, hashed_tag)
            info["files"] = [
                f.replace(raw_tag, hashed_tag) for f in info["files"]
            ]
        return info


def trace_recorder_of(handler: Any) -> BusTraceRecorder | None:
    """Return the BusTraceRecorder attached to handler, or None on stubs/mocks."""
    recorder = getattr(handler, "trace_recorder", None)
    return recorder if isinstance(recorder, BusTraceRecorder) else None


def ensure_trace_recorder(
    handler: Any, hass: HomeAssistant | None = None
) -> BusTraceRecorder:
    """Return handler's BusTraceRecorder, creating and attaching one if absent."""
    recorder = trace_recorder_of(handler)
    if recorder is not None:
        return recorder
    recorder = BusTraceRecorder(handler, hass=hass)
    setattr(handler, "trace_recorder", recorder)
    return recorder


async def async_cleanup_entry_trace_state(
    hass: HomeAssistant, entry_id: str
) -> None:
    """Remove any leftover .active_recording_<entry_id>.json when an entry is deleted."""
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(entry_id).strip())
    if not safe_id:
        return
    state_path = Path(hass.config.path(TRACE_SUBDIR)) / f".active_recording_{safe_id}.json"
    with contextlib.suppress(OSError):
        await hass.async_add_executor_job(_remove_active_state_sync, state_path)
