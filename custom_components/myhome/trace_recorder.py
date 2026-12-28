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
import stat
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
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
from homeassistant.util import dt as dt_util
from OWNd.message import OWNMessage

from .const import (
    CONF_FILE_PATH,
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
MAX_PENDING_RAW_BYTES: int = 4 * 1024 * 1024
_HARD_PENDING_CEILING_BYTES: int = 16 * 1024 * 1024

DEFAULT_DURATION_HOURS: float = 168.0
MIN_DURATION_HOURS: float = 0.1
MAX_DURATION_HOURS: float = 720.0

DEFAULT_MAX_MEGABYTES: int = 50
MIN_MAX_MEGABYTES: int = 1
MAX_MAX_MEGABYTES: int = 500
MAX_TRACE_DIR_BYTES: int = 500 * 1024 * 1024

DEFAULT_REDACT: bool = True
_CAP_TRAILER_RESERVE_BYTES: int = 256
_fchmod: Callable[[int, int], None] | None = getattr(os, "fchmod", None)

_FRAME_TOKEN_RE = re.compile(r"\*(?:(?!##).)*?##", re.DOTALL)
_ASCII_BUS_FRAME_RE = re.compile(
    r"^\*(?:(?:(?!##)[0-9*#])+|(?:#2|8)(?:\*(?:[0-9]|#(?!#))*(?:-(?=[0-9])(?:[0-9]|#(?!#))+)?){2,})##$",
    re.ASCII,
)
_BARE_WHO_CODE_RE = re.compile(r"^(?:[0-9]{1,2}|10[0-9]{2})$", re.ASCII)
_BARE_WHO_FRAME_RE = re.compile(r"^\*#([0-9]{1,2}|10[0-9]{2})##$", re.ASCII)
_CANDIDATE_OPEN_SECRET_RE = re.compile(r"^\*#([0-9a-fA-F]+)##$", re.ASCII)
_AUTH_NEGOTIATION_FRAME_RE = re.compile(
    r"^\*0*98\*(?:(?!##|\s\*).)*##$", re.DOTALL
)
_OPEN_AUTH_FRAME_RE = re.compile(
    r"^\*#(?:(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{4,}|[0-9]{5,})##$",
    re.ASCII,
)
_HMAC_PROOF_FRAME_RE = re.compile(
    r"^\*#[0-9a-fA-F]{16,}(?:\*[0-9a-fA-F]{16,})+##$", re.ASCII
)
_WHO5_CODE_PARAM_RE = re.compile(
    r"^\*(#?0*5\*[^*#]+)#[^*#]+((?:#[^*]*)?(?:\*.*)?##)$"
)
_WHO13_NET_RE = re.compile(
    r"^\*#0*13\*([^*]*)\*(#?)0*(10|11|12|13|50|51|52)((?:\*[^*#]+)+)\**##$"
)
_WHO13_HOSTNAME_RE = re.compile(
    r"^\*#0*13\*([^*]*)\*(#?)0*27\*(?=[^*#])(?:(?!##).)+##$"
)
_WHO10XX_MAC_RE = re.compile(
    r"^\*#0*(10[0-9]{2})\*([^*]*)\*(#?)0*12((?:\*[^*#]+)+)\**##$"
)
_WHO10XX_DEVID_PARAM_RE = re.compile(
    r"^\*(#?0*10[0-9]{2}(?:\*[^*]*)?)#[0-9]{4,}((?:\*.*)?##)$"
)
_WHO10XX_DEVID_DIM_RE = re.compile(
    r"^\*#0*(10[0-9]{2})\*([^*]*)\*(#?)0*13((?:\*[^*#]+)+)\**##$"
)
_RDS_TEXT_RE = re.compile(
    r"^\*#(0*16\*[^*]*\*#?0*8|0*22\*[^*]*\*#?0*10)\*(?=[^*#])(?:(?!##).)+##$"
)
_TRUNCATED_SENSITIVE_RE = re.compile(
    r"(?:"
    r"\*0*98\*(?:(?!##|\s\*).)*"
    r"|\*#(?:(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{6,}|[0-9]{6,})(?:\*[0-9a-fA-F]*)*"
    r"|\*#?0*5\*[^*#]+#[^*#]+.*"
    r"|\*#0*(?:13|10[0-9]{2})\*[^*]*\*#?0*(?:10|11|12|13|27|50|51|52)\*.*"
    r"|\*#?0*10[0-9]{2}\*[^*#]*#[0-9]{4,}\*.*"
    r"|\*#0*(?:16\*[^*]*\*#?0*8|22\*[^*]*\*#?0*10)\*.*"
    r")",
    re.DOTALL,
)

_URL_RE = re.compile(
    r"(?:https?|socket|rfc2217|spy|hwgrep|tcp|esphome)://"
    r"(?:[^\s\"'<>\[\]]*\[[^\s\]\"'<>]+\][^\s\"'<>\]]*|[^\s\"'<>\]]+)",
    re.IGNORECASE,
)
_SERIAL_BY_ID_RE = re.compile(
    r"(?:/dev/serial/by-(?:id|path)/[^\s\"'<>\]]+|/dev/(?:cu|tty)\.[^\s\"'<>\]]+)"
)
_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\s\"'<>]+", re.IGNORECASE)
_POSIX_USER_PATH_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9_.-]+(?:/[^\s\"'<>]*)?")
_ULID_RE = re.compile(r"(?<![A-Za-z0-9])01[A-Z0-9]{24}(?![A-Za-z0-9])", re.IGNORECASE)
_IPV6_RE = re.compile(
    r"(?<![A-Za-z0-9:])"
    r"(?:"
    r"(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}"
    r"|(?:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4}){0,6})?::"
    r"(?:(?:ffff:)?(?:\d{1,3}\.){3}\d{1,3}|[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4}){0,6})?"
    r")"
    r"(?:%[A-Za-z0-9_.-]+)?"
    r"(?![A-Za-z0-9:])"
)
_IPV4_RE = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])")
_MAC_RE = re.compile(
    r"(?<![0-9a-fA-F:-])(?:(?:[0-9a-fA-F]{2}[:-]){7}|(?:[0-9a-fA-F]{2}[:-]){5})[0-9a-fA-F]{2}(?![0-9a-fA-F:-])"
)
_COMPACT_MAC12_RE = re.compile(
    r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{16}|[0-9a-fA-F]{12})(?![0-9a-fA-F])"
)
_HEX_MAC_OR_EUI64_RE = re.compile(r"^[0-9a-fA-F]{12}(?:[0-9a-fA-F]{4})?$", re.ASCII)
_SEGMENT_STEM_RE = re.compile(r"^(myhome_trace_.+_\d{8}_\d{6})(?:_\d+)?$")


def _format_mac_or_eui64(raw: str) -> str:
    """Normalize a 6-octet MAC or 8-octet IEEE EUI-64 to lowercase ``xx:xx:...``."""
    text = "".join(raw.split())
    candidate = text
    for sep in (":", "-", "."):
        if sep in candidate:
            parts = candidate.split(sep)
            if len(parts) in (6, 8) and all(1 <= len(p) <= 2 for p in parts):
                candidate = "".join(p.zfill(2) for p in parts)
            break
    stripped = re.sub(r"[.:-]", "", candidate)
    if _HEX_MAC_OR_EUI64_RE.fullmatch(stripped) is not None:
        lower = stripped.lower()
        return ":".join(lower[i : i + 2] for i in range(0, len(lower), 2))
    return dr.format_mac(text).lower()


def _scrub_single_bus_frame(
    token: str, secret_set: frozenset[str] = frozenset()
) -> str:
    """Scrub a single `*...##` OpenWebNet frame token."""
    if (
        _AUTH_NEGOTIATION_FRAME_RE.fullmatch(token) is not None
        or _OPEN_AUTH_FRAME_RE.fullmatch(token) is not None
        or _HMAC_PROOF_FRAME_RE.fullmatch(token) is not None
    ):
        return "*#REDACTED##"

    if secret_set and (m_cand := _CANDIDATE_OPEN_SECRET_RE.fullmatch(token)) is not None:
        cand_inner = m_cand.group(1)
        if (
            _BARE_WHO_CODE_RE.fullmatch(cand_inner) is None
            and cand_inner.lower() in secret_set
        ):
            return "*#REDACTED##"

    m_who5 = _WHO5_CODE_PARAM_RE.fullmatch(token)
    if m_who5 is not None:
        return f"*{m_who5.group(1)}#0{m_who5.group(2)}"

    m_net = _WHO13_NET_RE.fullmatch(token)
    if m_net is not None:
        arity = m_net.group(4).count("*")
        return f"*#13*{m_net.group(1)}*{m_net.group(2)}{m_net.group(3)}{'*0' * arity}##"

    m_host = _WHO13_HOSTNAME_RE.fullmatch(token)
    if m_host is not None:
        return f"*#13*{m_host.group(1)}*{m_host.group(2)}27*0##"

    m_diag_mac = _WHO10XX_MAC_RE.fullmatch(token)
    if m_diag_mac is not None:
        arity = m_diag_mac.group(4).count("*")
        return (
            f"*#{m_diag_mac.group(1)}*{m_diag_mac.group(2)}"
            f"*{m_diag_mac.group(3)}12{'*0' * arity}##"
        )

    cur = token
    while (m_dev_param := _WHO10XX_DEVID_PARAM_RE.fullmatch(cur)) is not None:
        cur = f"*{m_dev_param.group(1)}#0{m_dev_param.group(2)}"

    m_dev_dim = _WHO10XX_DEVID_DIM_RE.fullmatch(cur)
    if m_dev_dim is not None:
        arity = m_dev_dim.group(4).count("*")
        return (
            f"*#{m_dev_dim.group(1)}*{m_dev_dim.group(2)}"
            f"*{m_dev_dim.group(3)}13{'*0' * arity}##"
        )

    if cur != token:
        return cur

    m_rds = _RDS_TEXT_RE.fullmatch(token)
    if m_rds is not None:
        return f"*#{m_rds.group(1)}*0##"

    if _ASCII_BUS_FRAME_RE.fullmatch(token) is None and (
        m_inner := re.search(r"\s+(\*.+##)$", token, re.DOTALL)
    ) is not None:
        prefix_part = token[: m_inner.start(0)]
        sep_part = token[m_inner.start(0) : m_inner.start(1)]
        return (
            _TRUNCATED_SENSITIVE_RE.sub("*#REDACTED##", prefix_part)
            + sep_part
            + scrub_bus_frame(m_inner.group(1), secrets=secret_set)
        )

    return token


def scrub_bus_frame(raw: str, *, secrets: Iterable[str] = ()) -> str:
    """Statelessly scrub sensitive OpenWebNet credentials, network, and identity frames.

    Splits concatenated `*...##*...##` streams and trailing truncated fragments
    so every frame and partial prefix is scrubbed independently.
    """
    cleaned = str(raw).strip()
    if not cleaned:
        return ""

    secret_set = frozenset(
        s.strip().lower() for s in secrets if isinstance(s, str) and s.strip()
    )

    parts: list[str] = []
    pos = 0
    for match in _FRAME_TOKEN_RE.finditer(cleaned):
        if match.start() > pos:
            gap = cleaned[pos : match.start()]
            parts.append(_TRUNCATED_SENSITIVE_RE.sub("*#REDACTED##", gap))
        parts.append(_scrub_single_bus_frame(match.group(0), secret_set))
        pos = match.end()

    if pos < len(cleaned):
        tail = cleaned[pos:]
        parts.append(_TRUNCATED_SENSITIVE_RE.sub("*#REDACTED##", tail))

    return "".join(parts)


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
    if who_str is None and (m_bare_who := _BARE_WHO_FRAME_RE.fullmatch(raw)) is not None:
        who_str = m_bare_who.group(1)

    where_str: str | None = None
    raw_where = getattr(msg, "where", getattr(msg, "_where", None))
    if raw_where is not None:
        params = [str(p) for p in where_param(msg)]
        where_str = f"{raw_where}#{'#'.join(params)}" if params else str(raw_where)

    what_str: str | None = None
    what_raw = getattr(msg, "what", getattr(msg, "_what", None))
    if what_raw is not None:
        raw_wparams = (
            getattr(msg, "what_param", None)
            or getattr(msg, "_what_param", None)
            or []
        )
        wparams = (
            [str(p) for p in raw_wparams]
            if isinstance(raw_wparams, (list, tuple))
            else []
        )
        if not wparams and raw.startswith("*") and not raw.startswith("*#"):
            fields = raw.removesuffix("##").split("*")
            if len(fields) >= 3 and "#" in fields[2]:
                wparams = [p for p in fields[2].split("#")[1:] if p != ""]
        what_str = f"{what_raw}#{'#'.join(wparams)}" if wparams else str(what_raw)

    dim_raw = getattr(msg, "dimension", getattr(msg, "_dimension", None))
    dim_str = str(dim_raw) if dim_raw is not None else None

    return who_str, where_str, what_str, dim_str


def _is_header_line(line: str) -> bool:
    """Return True if JSONL line represents a segment header record."""
    parsed: Any = None
    with contextlib.suppress(ValueError, TypeError):
        parsed = json.loads(line)
    return isinstance(parsed, dict) and parsed.get("type") == "header"


class _PartialFlushError(OSError):
    """OSError wrapper carrying partial flush progress before failure."""

    def __init__(
        self,
        cause: OSError,
        *,
        bytes_written_now: int,
        written_basenames: list[str],
        remapped_paths: dict[Path, Path],
        unwritten_batches: list[tuple[Path, list[str]]],
    ) -> None:
        super().__init__(*cause.args)
        self.cause = cause
        self.bytes_written_now = bytes_written_now
        self.written_basenames = written_basenames
        self.remapped_paths = remapped_paths
        self.unwritten_batches = unwritten_batches


def _is_terminal_stop_line(line: str) -> bool:
    """Return True if JSONL line is a recorder terminal stop session record."""
    parsed: Any = None
    with contextlib.suppress(ValueError, TypeError):
        parsed = json.loads(line)
    return (
        isinstance(parsed, dict)
        and parsed.get("type") == "session"
        and parsed.get("channel") == "recorder"
        and parsed.get("event")
        in ("recording_stopped", "duration_reached", "size_cap_reached")
    )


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
        raise OSError("Refusing symlink target")


def _create_new_segment_sync(candidate: Path, payload: bytes) -> Path:
    """Atomically create a brand-new 0o600 segment file via O_CREAT | O_EXCL."""
    _ensure_safe_dir_sync(candidate.parent)
    stem = candidate.name.removesuffix(".jsonl.gz")
    m_stem = _SEGMENT_STEM_RE.match(stem)
    base_stem = m_stem.group(1) if m_stem is not None else stem
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | int(getattr(os, "O_NOFOLLOW", 0))
    )
    cur = candidate
    idx = 2
    while True:
        try:
            fd = os.open(cur, flags, 0o600)
            break
        except FileExistsError:
            cur = candidate.parent / f"{base_stem}_{idx}.jsonl.gz"
            idx += 1
    try:
        with os.fdopen(fd, "wb") as fh:
            if callable(_fchmod):
                with contextlib.suppress(OSError):
                    _fchmod(fh.fileno(), 0o600)
            fh.write(payload)
            fh.flush()
    except BaseException:
        with contextlib.suppress(OSError):
            cur.unlink(missing_ok=True)
        raise
    return cur


def _append_existing_segment_sync(file_path: Path, payload: bytes) -> None:
    """Append compressed gzip bytes to an existing regular 0o600 segment file."""
    _ensure_safe_dir_sync(file_path.parent)
    _reject_symlink_sync(file_path)
    flags = os.O_WRONLY | os.O_APPEND | int(getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(file_path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Refusing non-regular trace segment")
        if callable(_fchmod):
            with contextlib.suppress(OSError):
                _fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "ab") as fh:
        fh.write(payload)
        fh.flush()


def _write_segment_payload_sync(
    orig_path: Path,
    file_path: Path,
    payload: bytes,
    *,
    is_new_segment: bool,
    path_remaps: dict[Path, Path],
) -> Path:
    """Create a new segment atomically or append to an existing regular segment."""
    if is_new_segment:
        actual = _create_new_segment_sync(file_path, payload)
        if actual != orig_path:
            path_remaps[orig_path] = actual
        return actual
    _append_existing_segment_sync(file_path, payload)
    return file_path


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


def _enforce_trace_dir_quota_sync(
    trace_dir: Path,
    reserve_bytes: int,
    max_dir_bytes: int,
    exclude_state_name: str = "",
) -> None:
    """Prune oldest completed non-symlink trace segments until reserve fits in max_dir_bytes."""
    if trace_dir.is_symlink():
        raise OSError("Refusing symlinked trace directory")
    if not trace_dir.is_dir():
        return

    protected_names: set[str] = set()
    existing_bytes = 0
    candidates: list[tuple[int, str, int, Path]] = []

    for child in trace_dir.iterdir():
        name = child.name
        if child.is_symlink():
            continue
        if (
            name.startswith(".active_recording_")
            and name.endswith(".json")
            and name != exclude_state_name
        ):
            with contextlib.suppress(OSError, ValueError, TypeError):
                data = json.loads(child.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("files_created"), list):
                    for item in data["files_created"]:
                        if isinstance(item, str) and item:
                            protected_names.add(item)
        elif name.startswith("myhome_trace_") and name.endswith(".jsonl.gz"):
            with contextlib.suppress(OSError):
                st = child.lstat()
                if stat.S_ISREG(st.st_mode):
                    existing_bytes += st.st_size
                    candidates.append((st.st_mtime_ns, name, st.st_size, child))

    prunable = [c for c in candidates if c[1] not in protected_names]
    prunable.sort(key=lambda item: (item[0], item[1]))

    for _, _, fsize, fpath in prunable:
        if existing_bytes + reserve_bytes <= max_dir_bytes:
            break
        with contextlib.suppress(OSError):
            fpath.unlink()
            existing_bytes = max(0, existing_bytes - fsize)


def _existing_segment_names_sync(
    trace_dir: Path, candidate_names: Iterable[str]
) -> list[str]:
    """Filter candidate segment basenames to regular non-symlink files on disk."""
    if trace_dir.is_symlink():
        return []
    existing: list[str] = []
    for name in dict.fromkeys(candidate_names):
        fpath = trace_dir / name
        with contextlib.suppress(OSError):
            if not fpath.is_symlink() and fpath.is_file():
                existing.append(name)
    return existing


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


def _cleanup_entry_trace_sync(
    trace_dir: Path, safe_id: str, tags: frozenset[str]
) -> None:
    """Remove persisted recording state and matching non-symlink `.jsonl.gz` archives."""
    _remove_active_state_sync(trace_dir / f".active_recording_{safe_id}.json")
    if trace_dir.is_symlink() or not trace_dir.is_dir():
        return
    prefixes = tuple(f"myhome_trace_{tag}_" for tag in sorted(tags) if tag)
    with contextlib.suppress(OSError):
        for child in trace_dir.iterdir():
            name = child.name
            if (
                name.startswith(prefixes)
                and name.endswith(".jsonl.gz")
                and not child.is_symlink()
                and child.is_file()
            ):
                with contextlib.suppress(OSError):
                    child.unlink(missing_ok=True)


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
        event_rx_prior = int(data.get("event_rx_frames_prior", 0) or 0)
        cmd_tx_prior = int(data.get("cmd_tx_frames_prior", 0) or 0)
        cmd_rx_prior = int(data.get("cmd_rx_frames_prior", 0) or 0)
        session_prior = int(data.get("session_events_prior", 0) or 0)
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
                    if not fpath.is_symlink() and fpath.is_file():
                        clean_files.append(name)
                        disk_bytes += fpath.stat().st_size

    return {
        "started_epoch": started_epoch if started_raw is not None else None,
        "end_epoch": end_epoch,
        "duration_hours": duration_hours,
        "max_megabytes": max(MIN_MAX_MEGABYTES, min(MAX_MAX_MEGABYTES, max_megabytes)),
        "redact": bool(data.get("redact", DEFAULT_REDACT)),
        "bytes_used_prior": max(0, saved_prior, disk_bytes),
        "frames_recorded_prior": max(0, frames_prior),
        "event_rx_frames_prior": max(0, event_rx_prior),
        "cmd_tx_frames_prior": max(0, cmd_tx_prior),
        "cmd_rx_frames_prior": max(0, cmd_rx_prior),
        "session_events_prior": max(0, session_prior),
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
    session_written_files: Iterable[str] = (),
    written_basenames_out: list[str] | None = None,
    remapped_paths_out: dict[Path, Path] | None = None,
    is_stopping: bool = False,
) -> tuple[int, bool, tuple[int, int, int, int], int]:
    """Compress and append queued JSONL batches, enforcing max_bytes strictly.

    Creates brand-new header segments atomically with `O_CREAT | O_EXCL` inside
    the executor and populates `written_basenames_out` / `remapped_paths_out`
    so the caller can reconcile `files_created` without event-loop I/O.

    Returns `(bytes_written_now, cap_reached, dropped_counts, final_seq)`.
    """
    bytes_written_now = 0
    running_total = bytes_already_used
    dropped_ev_rx = dropped_cmd_tx = dropped_cmd_rx = dropped_sess = 0
    final_seq = max(0, next_seq - 1)
    known_written: set[str] = set(session_written_files)
    path_remaps: dict[Path, Path] = {}
    written_this_call: list[str] = []
    effective_limit = max(
        0, max_bytes if is_stopping else (max_bytes - _CAP_TRAILER_RESERVE_BYTES)
    )

    for idx, (orig_path, lines) in enumerate(batches):
        if not lines:
            continue
        file_path = path_remaps.get(orig_path, orig_path)
        is_new_segment = _is_header_line(lines[0]) and file_path.name not in known_written

        raw_payload = "".join(lines).encode("utf-8")
        compressed = gzip.compress(raw_payload, compresslevel=6)

        if running_total + len(compressed) <= effective_limit:
            try:
                file_path = _write_segment_payload_sync(
                    orig_path,
                    file_path,
                    compressed,
                    is_new_segment=is_new_segment,
                    path_remaps=path_remaps,
                )
            except OSError as err:
                raise _PartialFlushError(
                    err,
                    bytes_written_now=bytes_written_now,
                    written_basenames=list(written_this_call),
                    remapped_paths=dict(path_remaps),
                    unwritten_batches=list(batches[idx:]),
                ) from err
            known_written.add(file_path.name)
            if file_path.name not in written_this_call:
                written_this_call.append(file_path.name)
            bytes_written_now += len(compressed)
            running_total += len(compressed)
            continue

        # Size cap reached on this batch: binary-search largest prefix that fits
        # alongside the terminal session trailer line under max_bytes.
        budget = max(0, max_bytes - running_total)
        cap_seq_base = next_seq

        search_lines = (
            lines[:-1]
            if (is_stopping and idx == len(batches) - 1 and _is_terminal_stop_line(lines[-1]))
            else lines
        )
        header_idx = next(
            (i for i, ln in enumerate(search_lines) if _is_header_line(ln)),
            None,
        )
        min_k = (header_idx + 1) if (header_idx is not None and is_new_segment) else 0

        lo = min_k
        hi = len(search_lines)
        best_compressed: bytes | None = None
        best_k = 0
        best_cap_seq = cap_seq_base

        while lo <= hi:
            mid = (lo + hi) // 2
            kept = search_lines[:mid]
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

        unwritten_lines = list(lines[best_k:])
        for _, later_lines in batches[idx + 1 :]:
            unwritten_lines.extend(later_lines)

        if best_compressed is not None:
            try:
                file_path = _write_segment_payload_sync(
                    orig_path,
                    file_path,
                    best_compressed,
                    is_new_segment=is_new_segment,
                    path_remaps=path_remaps,
                )
            except OSError as err:
                raise _PartialFlushError(
                    err,
                    bytes_written_now=bytes_written_now,
                    written_basenames=list(written_this_call),
                    remapped_paths=dict(path_remaps),
                    unwritten_batches=list(batches[idx:]),
                ) from err
            known_written.add(file_path.name)
            if file_path.name not in written_this_call:
                written_this_call.append(file_path.name)
            bytes_written_now += len(best_compressed)
            running_total += len(best_compressed)
            final_seq = best_cap_seq
        else:
            first_dropped_seq: int | None = None
            for dropped_ln in unwritten_lines:
                with contextlib.suppress(ValueError, TypeError):
                    parsed_dropped = json.loads(dropped_ln)
                    if isinstance(parsed_dropped.get("seq"), int):
                        first_dropped_seq = int(parsed_dropped["seq"])
                        break
            final_seq = (
                max(0, first_dropped_seq - 1)
                if first_dropped_seq is not None
                else max(0, next_seq - 1)
            )

        d_ev, d_ctx, d_crx, d_s = _count_frame_categories(unwritten_lines)
        dropped_ev_rx += d_ev
        dropped_cmd_tx += d_ctx
        dropped_cmd_rx += d_crx
        dropped_sess += d_s - (1 if best_compressed is not None else 0)

        if remapped_paths_out is not None:
            remapped_paths_out.update(path_remaps)
        if written_basenames_out is not None:
            written_basenames_out.extend(written_this_call)

        if state_path is not None:
            _remove_active_state_sync(state_path)

        return (
            bytes_written_now,
            True,
            (dropped_ev_rx, dropped_cmd_tx, dropped_cmd_rx, dropped_sess),
            final_seq,
        )

    if remapped_paths_out is not None:
        remapped_paths_out.update(path_remaps)
    if written_basenames_out is not None:
        written_basenames_out.extend(written_this_call)

    if state_path is not None and state_snapshot is not None:
        try:
            updated_state = dict(state_snapshot)
            updated_state["bytes_used_prior"] = running_total
            raw_files = updated_state.get("files_created")
            if isinstance(raw_files, list):
                remap_by_name = {src.name: dst.name for src, dst in path_remaps.items()}
                mapped_names = [remap_by_name.get(str(n), str(n)) for n in raw_files]
                updated_state["files_created"] = _existing_segment_names_sync(
                    state_path.parent, mapped_names
                )
            _save_active_state_sync(state_path, updated_state)
        except OSError as err:
            raise _PartialFlushError(
                err,
                bytes_written_now=bytes_written_now,
                written_basenames=list(written_this_call),
                remapped_paths=dict(path_remaps),
                unwritten_batches=[],
            ) from err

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
        self._max_dir_bytes: int = MAX_TRACE_DIR_BYTES

        self._started_epoch: float | None = None
        self._end_epoch: float | None = None
        self._seq: int = 0
        self._last_frame_mono_ns: int | None = None

        self._bytes_used_prior: int = 0
        self._bytes_written_session: int = 0
        self._frames_recorded_prior: int = 0
        self._event_rx_frames_prior: int = 0
        self._cmd_tx_frames_prior: int = 0
        self._cmd_rx_frames_prior: int = 0
        self._session_events_prior: int = 0
        self._event_rx_frames: int = 0
        self._cmd_tx_frames: int = 0
        self._cmd_rx_frames: int = 0
        self._session_events: int = 0
        self._stop_reason: str | None = None

        self._current_segment_day: str | None = None
        self._current_file_path: Path | None = None
        self._files_created: list[str] = []
        self._written_in_session: set[str] = set()
        self._confirmed_files: list[str] = []
        self._pending_batches: collections.deque[tuple[Path, list[str]]] = (
            collections.deque()
        )
        self._pending_raw_bytes: int = 0

        self._lifecycle_lock: asyncio.Lock = asyncio.Lock()
        self._session_gen: int = 0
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
        return _format_mac_or_eui64(raw_mac.strip())

    def _hashed_gw_tag(self) -> str:
        """Return 8-hex SHA-256 gateway tag (never exposes raw MAC)."""
        seed = self._normalized_mac() or self._entry_id
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]

    @property
    def gw_tag(self) -> str:
        """Return filename gateway tag (8-hex SHA-256 digest when redact=True)."""
        if self._redact:
            return self._hashed_gw_tag()
        compact = re.sub(r"[^0-9a-fA-F]", "", self._normalized_mac()).lower()
        return compact or self._hashed_gw_tag()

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

    def _max_pending_raw_bytes(self) -> int:
        """Return upper bound on buffered uncompressed JSONL bytes in RAM."""
        return max(
            MAX_PENDING_RAW_BYTES,
            min(self._max_bytes * 2, _HARD_PENDING_CEILING_BYTES),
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
        """Collect household PII literals from config_entry, gateway, and hass config."""
        cfg_entry = getattr(self.handler, "config_entry", None)
        cfg_data = getattr(cfg_entry, "data", None)
        cfg_options = getattr(cfg_entry, "options", None)
        gw = getattr(self.handler, "gateway", None)
        candidates: dict[str, str] = {}

        def _add(val: Any, *, allow_int: bool = False) -> None:
            if isinstance(val, bool):
                return
            if allow_int and isinstance(val, int):
                text = str(val).strip()
            elif isinstance(val, os.PathLike):
                text = str(os.fspath(val)).strip()
            elif isinstance(val, str):
                text = val.strip()
            else:
                return
            if len(text) >= 4 and text.lower() != "redacted":
                candidates.setdefault(text.lower(), text)

        _add(getattr(cfg_entry, "title", None))
        _add(getattr(cfg_entry, "entry_id", None))

        if isinstance(cfg_data, Mapping):
            for int_key in (CONF_PASSWORD, CONF_PIN_CODE, "pin"):
                _add(cfg_data.get(int_key), allow_int=True)
            for str_key in (
                CONF_HOST,
                CONF_MAC,
                CONF_UDN,
                CONF_SSDP_LOCATION,
                CONF_FRIENDLY_NAME,
                "id",
                "file_path",
                CONF_FILE_PATH,
                "serial_port",
            ):
                _add(cfg_data.get(str_key))

        if isinstance(cfg_options, Mapping):
            for opt_key in ("file_path", CONF_FILE_PATH, "serial_port"):
                _add(cfg_options.get(opt_key))

        _add(getattr(gw, "serial_port", None))
        _add(getattr(self.handler, "serial_port", None))

        cfg = getattr(self.hass, "config", None)
        cfg_dir = getattr(cfg, "config_dir", None)
        _add(cfg_dir)
        if isinstance(cfg_dir, (str, os.PathLike)):
            posix_dir = str(os.fspath(cfg_dir)).strip().replace("\\", "/")
            _add(posix_dir)

        mac = self._normalized_mac()
        if len(mac) >= 4:
            _add(mac)
            _add(mac.replace(":", "-"))
            compact = mac.replace(":", "")
            if len(compact) >= 6:
                _add(compact)

        return tuple(sorted(candidates.values(), key=len, reverse=True))

    def _scrub_non_frame_text(self, text: str) -> str:
        """Scrub non-frame text for household secrets, paths, IPs, MACs, and ULIDs."""
        scrubbed = _URL_RE.sub("[REDACTED]", text)
        secrets = self._secret_literals()
        if secrets:
            secret_re = re.compile(
                "|".join(re.escape(s) for s in secrets), re.IGNORECASE
            )
            scrubbed = secret_re.sub("[REDACTED]", scrubbed)
        scrubbed = _SERIAL_BY_ID_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _WIN_USER_PATH_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _POSIX_USER_PATH_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _ULID_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _IPV6_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _IPV4_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _MAC_RE.sub("[REDACTED]", scrubbed)
        return scrubbed

    def _auth_secret_tokens(self) -> tuple[str, ...]:
        """Collect configured password and PIN values for frame-level OPEN auth redaction."""
        cfg_entry = getattr(self.handler, "config_entry", None)
        cfg_data = getattr(cfg_entry, "data", None)
        gw = getattr(self.handler, "gateway", None)
        tokens: list[str] = []
        raw_vals: list[Any] = [getattr(gw, "password", None)]
        if isinstance(cfg_data, Mapping):
            for key in (CONF_PASSWORD, CONF_PIN_CODE, "pin"):
                raw_vals.append(cfg_data.get(key))
        for val in raw_vals:
            if isinstance(val, bool) or val is None:
                continue
            if isinstance(val, (int, str)):
                text = str(val).strip()
                if text and text.lower() != "redacted":
                    tokens.append(text)
        return tuple(dict.fromkeys(tokens))

    def _scrub_raw(self, raw: str) -> str:
        """Scrub network/credential payloads when redact=True while preserving bus frames."""
        cleaned = str(raw).strip()
        if not self._redact or not cleaned:
            return cleaned

        frame_scrubbed = scrub_bus_frame(
            cleaned, secrets=self._auth_secret_tokens()
        )
        if frame_scrubbed == "*#REDACTED##" or (
            _ASCII_BUS_FRAME_RE.fullmatch(frame_scrubbed) is not None
            and _MAC_RE.search(frame_scrubbed) is None
        ):
            return frame_scrubbed

        parts: list[str] = []
        pos = 0
        for match in _FRAME_TOKEN_RE.finditer(frame_scrubbed):
            if match.start() > pos:
                parts.append(self._scrub_non_frame_text(frame_scrubbed[pos : match.start()]))
            tok = match.group(0)
            if tok == "*#REDACTED##" or (
                _ASCII_BUS_FRAME_RE.fullmatch(tok) is not None
                and _MAC_RE.search(tok) is None
            ):
                parts.append(tok)
            else:
                parts.append(self._scrub_non_frame_text(tok))
            pos = match.end()

        if pos < len(frame_scrubbed):
            parts.append(self._scrub_non_frame_text(frame_scrubbed[pos:]))

        return "".join(parts)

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
        worker_id: int | None = None,
    ) -> str:
        """Build JSONL session/outcome record line."""
        record: dict[str, Any] = {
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
        if worker_id is not None:
            record["worker_id"] = int(worker_id)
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

    def _apply_reconciled_files(self, confirmed_names: list[str]) -> None:
        """Reconcile `_files_created` and `_current_file_path` to confirmed on-disk segments."""
        self._confirmed_files = list(confirmed_names)
        self._files_created = list(confirmed_names)
        if confirmed_names:
            self._current_file_path = self._trace_dir() / confirmed_names[-1]
        else:
            self._current_file_path = None
            self._current_segment_day = None

    async def _async_disarm_on_io_error(
        self,
        err: OSError,
        context: str,
        failed_batches: list[tuple[Path, list[str]]] | None = None,
    ) -> None:
        """Isolate disk I/O errors so gateway sessions, setup, and unload never crash."""
        raw_err = err.cause if isinstance(err, _PartialFlushError) else err
        err_desc = raw_err.strerror or type(raw_err).__name__
        LOGGER.warning(
            "%s Bus trace recorder disk I/O error during %s (%s); disarming recorder.",
            getattr(self.handler, "log_id", "[MyHOME]"),
            context,
            err_desc,
        )
        if failed_batches:
            self._subtract_unwritten_batches(failed_batches)
            for _, b_lines in failed_batches:
                first_unwritten_seq: int | None = None
                for ln in b_lines:
                    with contextlib.suppress(ValueError, TypeError):
                        parsed_ln = json.loads(ln)
                        if isinstance(parsed_ln.get("seq"), int):
                            first_unwritten_seq = int(parsed_ln["seq"])
                            break
                if first_unwritten_seq is not None:
                    self._seq = max(0, first_unwritten_seq - 1)
                    break
        self._discard_pending_batches()
        self._active = False
        self._stop_reason = "io_error"
        self._cancel_flush_timer()
        self._cancel_duration_timer()
        self._unregister_hass_stop_listener()
        trace_dir = self._trace_dir()
        reconciled = list(self._confirmed_files)
        with contextlib.suppress(OSError):
            reconciled = await self._async_run_in_executor(
                _existing_segment_names_sync, trace_dir, list(self._confirmed_files)
            )
        self._apply_reconciled_files(reconciled)
        with contextlib.suppress(OSError):
            await self._async_run_in_executor(
                _remove_active_state_sync, self._state_file_path()
            )

    def _next_segment_candidate(self, now_utc: datetime) -> tuple[str, Path]:
        """Compute non-colliding in-memory segment candidate without event-loop disk I/O."""
        day_str = now_utc.strftime("%Y%m%d")
        stamp = now_utc.strftime("%Y%m%d_%H%M%S")
        trace_dir = self._trace_dir()
        base_name = f"myhome_trace_{self.gw_tag}_{stamp}.jsonl.gz"
        if base_name in self._files_created:
            idx = 2
            while f"myhome_trace_{self.gw_tag}_{stamp}_{idx}.jsonl.gz" in self._files_created:
                idx += 1
            base_name = f"myhome_trace_{self.gw_tag}_{stamp}_{idx}.jsonl.gz"
        return day_str, trace_dir / base_name

    def _rotate_segment_if_needed(self, now_utc: datetime, mono_ns: int) -> Path:
        """Ensure an active daily segment exists, rotating on UTC date change."""
        day_str = now_utc.strftime("%Y%m%d")
        if (
            self._current_file_path is not None
            and self._current_segment_day == day_str
        ):
            return self._current_file_path

        day_str, new_path = self._next_segment_candidate(now_utc)
        self._current_segment_day = day_str
        self._current_file_path = new_path
        self._files_created.append(new_path.name)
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
            "event_rx_frames_prior": self._event_rx_frames_prior + self._event_rx_frames,
            "cmd_tx_frames_prior": self._cmd_tx_frames_prior + self._cmd_tx_frames,
            "cmd_rx_frames_prior": self._cmd_rx_frames_prior + self._cmd_rx_frames,
            "session_events_prior": self._session_events_prior + self._session_events,
            "last_seq": self._seq,
            "files_created": list(self._files_created),
        }

    def _restore_saved_metadata(
        self,
        saved: dict[str, Any],
        trace_dir: Path,
        *,
        fallback_started_epoch: float | None = None,
    ) -> None:
        """Populate recorder metadata from persisted state JSON."""
        max_mb = int(saved["max_megabytes"])
        prior_files = list(saved["files_created"])
        started_saved = saved.get("started_epoch")
        self._redact = bool(saved["redact"])
        self._duration_hours = float(saved["duration_hours"])
        self._max_megabytes = max_mb
        self._max_bytes = max_mb * 1024 * 1024
        self._started_epoch = (
            float(started_saved)
            if started_saved is not None
            else fallback_started_epoch
        )
        self._end_epoch = float(saved["end_epoch"])
        self._seq = int(saved["last_seq"])
        self._last_frame_mono_ns = None
        self._bytes_used_prior = int(saved["bytes_used_prior"])
        self._bytes_written_session = 0
        self._frames_recorded_prior = int(saved["frames_recorded_prior"])
        self._event_rx_frames_prior = int(saved.get("event_rx_frames_prior", 0))
        self._cmd_tx_frames_prior = int(saved.get("cmd_tx_frames_prior", 0))
        self._cmd_rx_frames_prior = int(saved.get("cmd_rx_frames_prior", 0))
        self._session_events_prior = int(saved.get("session_events_prior", 0))
        self._event_rx_frames = 0
        self._cmd_tx_frames = 0
        self._cmd_rx_frames = 0
        self._session_events = 0
        self._written_in_session.clear()
        self._confirmed_files = list(prior_files)
        self._files_created = list(prior_files)
        self._current_file_path = (
            (trace_dir / prior_files[-1]) if prior_files else None
        )
        self._current_segment_day = None
        self._pending_batches.clear()
        self._pending_raw_bytes = 0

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
        expected_gen = self._session_gen
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            self._duration_task = loop.create_task(
                self.async_stop(reason="duration_reached", _expected_gen=expected_gen)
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
        worker_id: int | None = None,
    ) -> None:
        """Record a single bus frame into the memory buffer (O(1), non-blocking)."""
        if not self._active:
            return
        if self._end_epoch is not None and time.time() >= self._end_epoch:
            self._on_duration_reached()
            return

        max_pending = self._max_pending_raw_bytes()
        if self._pending_raw_bytes >= max_pending:
            self._schedule_flush()
            return

        now_utc = dt_util.utcnow()
        mono_ns = time.monotonic_ns()
        day_str = now_utc.strftime("%Y%m%d")
        need_rotate = (
            self._current_file_path is None or self._current_segment_day != day_str
        )

        if need_rotate or self._last_frame_mono_ns is None:
            dt_ms = 0.0
        else:
            dt_ms = round(
                max(0.0, (mono_ns - self._last_frame_mono_ns) / 1_000_000.0), 3
            )

        scrubbed_raw = self._scrub_raw(raw)
        parsed_for_meta = (
            None
            if (self._redact and scrubbed_raw != str(raw).strip())
            else parsed
        )
        who_s, where_s, what_s, dim_s = _extract_frame_semantics(
            scrubbed_raw, parsed_for_meta
        )

        next_seq = self._seq + 1
        ch_norm = "cmd" if channel == "cmd" else "event"
        dir_norm = "tx" if direction == "tx" else "rx"

        frame_obj: dict[str, Any] = {
            "type": "frame",
            "seq": next_seq,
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
        if worker_id is not None:
            frame_obj["worker_id"] = int(worker_id)
        line = json.dumps(frame_obj, separators=(",", ":")) + "\n"

        header_line = self._build_header_line(now_utc, mono_ns) if need_rotate else ""
        added_bytes = len(header_line.encode("utf-8")) + len(line.encode("utf-8"))
        if self._pending_raw_bytes > 0 and self._pending_raw_bytes + added_bytes > max_pending:
            self._schedule_flush()
            return

        seg_path = self._rotate_segment_if_needed(now_utc, mono_ns)
        self._last_frame_mono_ns = mono_ns
        self._seq = next_seq
        if ch_norm == "event":
            self._event_rx_frames += 1
        elif dir_norm == "tx":
            self._cmd_tx_frames += 1
        else:
            self._cmd_rx_frames += 1

        self._append_line(seg_path, line)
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
        worker_id: int | None = None,
    ) -> None:
        """Record a session lifecycle or command completion outcome line (O(1), non-blocking)."""
        if not self._active:
            return
        is_terminal_event = event in (
            "recording_stopped",
            "duration_reached",
            "size_cap_reached",
        )
        if (
            self._end_epoch is not None
            and not is_terminal_event
            and time.time() >= self._end_epoch
        ):
            self._on_duration_reached()
            return

        max_pending = self._max_pending_raw_bytes()
        if not is_terminal_event and self._pending_raw_bytes >= max_pending:
            self._schedule_flush()
            return

        now_utc = dt_util.utcnow()
        mono_ns = time.monotonic_ns()
        day_str = now_utc.strftime("%Y%m%d")
        need_rotate = (
            self._current_file_path is None or self._current_segment_day != day_str
        )

        clean_tx = self._scrub_raw(tx_raw) if tx_raw is not None else None
        clean_rx = (
            [self._scrub_raw(r) for r in rx_frames] if rx_frames is not None else None
        )
        rounded_latency = round(float(latency_ms), 3) if latency_ms is not None else None

        next_seq = self._seq + 1
        line = self._build_session_line(
            seq=next_seq,
            mono_ns=mono_ns,
            channel=channel,
            event=event,
            tx_raw=clean_tx,
            outcome=outcome,
            latency_ms=rounded_latency,
            rx_frames=clean_rx,
            worker_id=worker_id,
        )

        header_line = self._build_header_line(now_utc, mono_ns) if need_rotate else ""
        added_bytes = len(header_line.encode("utf-8")) + len(line.encode("utf-8"))
        if (
            not is_terminal_event
            and self._pending_raw_bytes > 0
            and self._pending_raw_bytes + added_bytes > max_pending
        ):
            self._schedule_flush()
            return

        seg_path = self._rotate_segment_if_needed(now_utc, mono_ns)
        self._seq = next_seq
        self._session_events += 1
        self._append_line(seg_path, line)
        self._maybe_trigger_flush()

    def _reconcile_after_executor_write(
        self,
        written_basenames: list[str],
        remapped_paths: dict[Path, Path],
        *,
        drop_unwritten_tentative: bool,
    ) -> None:
        """Apply collision remaps and reconcile `_files_created` / `_current_file_path`."""
        if remapped_paths:
            if self._current_file_path is not None:
                self._current_file_path = remapped_paths.get(
                    self._current_file_path, self._current_file_path
                )
            self._pending_batches = collections.deque(
                (remapped_paths.get(p, p), b_lines)
                for p, b_lines in self._pending_batches
            )
            remap_names = {src.name: dst.name for src, dst in remapped_paths.items()}
            self._files_created = [
                remap_names.get(n, n) for n in self._files_created
            ]

        self._written_in_session.update(written_basenames)
        self._confirmed_files = list(
            dict.fromkeys([*self._confirmed_files, *written_basenames])
        )
        self._files_created = list(
            dict.fromkeys([*self._files_created, *written_basenames])
        )

        if drop_unwritten_tentative:
            self._apply_reconciled_files(list(self._confirmed_files))

    async def async_flush(
        self,
        *,
        persist_state: bool = True,
        drain_all: bool = True,
        is_stopping: bool = False,
    ) -> None:
        """Flush pending JSONL lines to compressed .jsonl.gz blocks via executor."""
        async with self._flush_lock:
            self._cancel_flush_timer()
            stopping_flush = is_stopping or (
                not self._active and self._stop_reason is not None
            )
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

                trailer_event = (
                    "duration_reached"
                    if (stopping_flush and self._stop_reason == "duration_reached")
                    else "recording_stopped"
                    if (stopping_flush and self._stop_reason != "size_cap_reached")
                    else "size_cap_reached"
                )

                def _make_cap_line(seq_num: int) -> str:
                    return self._build_session_line(
                        seq=seq_num,
                        mono_ns=time.monotonic_ns(),
                        channel="recorder",
                        event=trailer_event,
                    )

                state_path = (
                    self._state_file_path() if (persist_state and self._active) else None
                )
                snapshot = self._state_snapshot() if state_path is not None else None
                written_basenames: list[str] = []
                remapped_paths: dict[Path, Path] = {}
                known_session_files = tuple(self._written_in_session)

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
                            known_session_files,
                            written_basenames,
                            remapped_paths,
                            stopping_flush,
                        )
                    )
                except OSError as err:
                    if isinstance(err, _PartialFlushError):
                        self._bytes_written_session += err.bytes_written_now
                        self._reconcile_after_executor_write(
                            err.written_basenames,
                            err.remapped_paths,
                            drop_unwritten_tentative=True,
                        )
                        unwritten_for_disarm = err.unwritten_batches
                    else:
                        unwritten_for_disarm = batches
                    await self._async_disarm_on_io_error(
                        err, "flush", unwritten_for_disarm
                    )
                    return

                self._bytes_written_session += written_now
                self._reconcile_after_executor_write(
                    written_basenames,
                    remapped_paths,
                    drop_unwritten_tentative=cap_hit,
                )

                if cap_hit:
                    d_ev, d_ctx, d_crx, d_sess = dropped_counts
                    self._event_rx_frames = max(0, self._event_rx_frames - d_ev)
                    self._cmd_tx_frames = max(0, self._cmd_tx_frames - d_ctx)
                    self._cmd_rx_frames = max(0, self._cmd_rx_frames - d_crx)
                    self._session_events = max(0, self._session_events - d_sess)
                    self._discard_pending_batches()
                    self._seq = final_seq
                    self._active = False
                    if not stopping_flush:
                        self._stop_reason = "size_cap_reached"
                    self._cancel_flush_timer()
                    self._cancel_duration_timer()
                    self._unregister_hass_stop_listener()
                    with contextlib.suppress(OSError):
                        await self._async_run_in_executor(
                            _remove_active_state_sync, self._state_file_path()
                        )
                    if not stopping_flush:
                        LOGGER.info(
                            "%s Bus trace recording stopped automatically: %d MB size cap reached (%d bytes).",
                            getattr(self.handler, "log_id", "[MyHOME]"),
                            self._max_megabytes,
                            self.bytes_written,
                        )
                    return

            if self._active and self._pending_batches:
                self._arm_flush_timer()

    async def _async_drain_flush_task(self) -> None:
        """Await any in-flight background flush task (safe inside `_lifecycle_lock`)."""
        current = asyncio.current_task()
        if (
            self._flush_task is not None
            and self._flush_task is not current
            and not self._flush_task.done()
        ):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._flush_task
        if self._flush_task is not current:
            self._flush_task = None

    async def _async_drain_duration_task_outside_lock(self) -> None:
        """Await any pending `_duration_task` strictly outside `_lifecycle_lock`."""
        current = asyncio.current_task()
        dur_task = self._duration_task
        if dur_task is not None and dur_task is not current:
            if not dur_task.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await dur_task
            self._duration_task = None

    async def _async_stop_unlocked(
        self,
        *,
        reason: str = "stopped",
        _expected_gen: int | None = None,
    ) -> dict[str, Any]:
        """Stop recording while caller already holds `self._lifecycle_lock`."""
        if _expected_gen is not None and _expected_gen != self._session_gen:
            return self.status()

        self._cancel_flush_timer()
        self._cancel_duration_timer()
        self._unregister_hass_stop_listener()
        await self._async_drain_flush_task()

        if not self._active and self._stop_reason == "suspended" and reason != "stopped":
            return self.status()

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
            await self.async_flush(persist_state=False, is_stopping=True)
        elif reason == "stopped" and self._stop_reason == "suspended":
            self._stop_reason = "stopped"

        with contextlib.suppress(OSError):
            await self._async_run_in_executor(
                _remove_active_state_sync, self._state_file_path()
            )
        return self.status()

    async def async_start(
        self,
        *,
        duration_hours: float = DEFAULT_DURATION_HOURS,
        max_megabytes: int = DEFAULT_MAX_MEGABYTES,
        redact: bool = DEFAULT_REDACT,
    ) -> dict[str, Any]:
        """Start a new lossless bus trace recording session."""
        await self._async_drain_duration_task_outside_lock()
        try:
            async with self._lifecycle_lock:
                if self._active:
                    await self._async_stop_unlocked(reason="restarted")
                self._session_gen += 1

                dur_h = max(
                    MIN_DURATION_HOURS, min(MAX_DURATION_HOURS, float(duration_hours))
                )
                max_mb = max(
                    MIN_MAX_MEGABYTES, min(MAX_MAX_MEGABYTES, int(max_megabytes))
                )

                now_epoch = time.time()
                now_utc = dt_util.utcnow()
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
                self._event_rx_frames_prior = 0
                self._cmd_tx_frames_prior = 0
                self._cmd_rx_frames_prior = 0
                self._session_events_prior = 0
                self._event_rx_frames = 0
                self._cmd_tx_frames = 0
                self._cmd_rx_frames = 0
                self._session_events = 0
                self._stop_reason = None
                self._files_created = []
                self._written_in_session.clear()
                self._confirmed_files = []
                self._pending_batches.clear()
                self._pending_raw_bytes = 0

                stamp = now_utc.strftime("%Y%m%d_%H%M%S")
                trace_dir = self._trace_dir()
                try:
                    await self._async_run_in_executor(
                        _enforce_trace_dir_quota_sync,
                        trace_dir,
                        self._max_bytes,
                        self._max_dir_bytes,
                        self._state_file_path().name,
                    )
                    seg_path = await self._async_run_in_executor(
                        _choose_segment_path_sync, trace_dir, self.gw_tag, stamp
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
                    self._current_file_path.name if self._current_file_path else seg_path.name,
                    self._max_megabytes,
                    self._duration_hours,
                    self._redact,
                )
                return self.status()
        finally:
            await self._async_drain_duration_task_outside_lock()

    async def async_resume_if_needed(self) -> bool:
        """Resume an active multi-day recording across Home Assistant restarts."""
        await self._async_drain_duration_task_outside_lock()
        try:
            async with self._lifecycle_lock:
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

                if end_epoch <= now_epoch:
                    self._restore_saved_metadata(saved, trace_dir)
                    self._stop_reason = "duration_reached"
                    with contextlib.suppress(OSError):
                        await self._async_run_in_executor(
                            _remove_active_state_sync, state_path
                        )
                    return False

                if (
                    bytes_prior >= max_bytes
                    or (max_bytes - bytes_prior) < _CAP_TRAILER_RESERVE_BYTES
                ):
                    self._restore_saved_metadata(saved, trace_dir)
                    self._stop_reason = "size_cap_reached"
                    with contextlib.suppress(OSError):
                        await self._async_run_in_executor(
                            _remove_active_state_sync, state_path
                        )
                    return False

                now_utc = dt_util.utcnow()
                mono_ns = time.monotonic_ns()

                self._restore_saved_metadata(
                    saved, trace_dir, fallback_started_epoch=now_epoch
                )
                self._session_gen += 1
                self._stop_reason = None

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
                assert self._end_epoch is not None
                self._arm_duration_timer(self._end_epoch - now_epoch)
                await self.async_flush(persist_state=True)
                if not self._active:
                    return False

                LOGGER.info(
                    "%s Resumed bus trace recording (%s, %.1f h remaining, %d/%d bytes used).",
                    getattr(self.handler, "log_id", "[MyHOME]"),
                    self._current_file_path.name if self._current_file_path else seg_path.name,
                    max(0.0, (self._end_epoch - now_epoch) / 3600.0),
                    self.bytes_written,
                    self._max_bytes,
                )
                return True
        finally:
            await self._async_drain_duration_task_outside_lock()

    async def async_stop(
        self,
        *,
        reason: str = "stopped",
        _expected_gen: int | None = None,
    ) -> dict[str, Any]:
        """Stop active recording, flush remaining data, and delete resume state."""
        await self._async_drain_duration_task_outside_lock()
        try:
            async with self._lifecycle_lock:
                return await self._async_stop_unlocked(
                    reason=reason, _expected_gen=_expected_gen
                )
        finally:
            if self._duration_task is asyncio.current_task():
                self._duration_task = None
            else:
                await self._async_drain_duration_task_outside_lock()

    async def async_suspend(self) -> None:
        """Flush buffered frames on entry unload or HA stop while preserving auto-resume state."""
        await self._async_drain_duration_task_outside_lock()
        try:
            async with self._lifecycle_lock:
                self._cancel_flush_timer()
                self._cancel_duration_timer()
                self._unregister_hass_stop_listener()
                await self._async_drain_flush_task()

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
        finally:
            await self._async_drain_duration_task_outside_lock()

    def status(self) -> dict[str, Any]:
        """Return safe, PII-free recording status summary."""
        now_epoch = time.time()
        started_iso = (
            datetime.fromtimestamp(self._started_epoch, tz=UTC).isoformat()
            if self._started_epoch is not None
            else None
        )
        end_iso = (
            datetime.fromtimestamp(self._end_epoch, tz=UTC).isoformat()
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
            "event_rx_frames": self._event_rx_frames_prior + self._event_rx_frames,
            "cmd_tx_frames": self._cmd_tx_frames_prior + self._cmd_tx_frames,
            "cmd_rx_frames": self._cmd_rx_frames_prior + self._cmd_rx_frames,
            "session_events": self._session_events_prior + self._session_events,
            "stop_reason": self._stop_reason,
        }

    def as_diagnostics(self) -> dict[str, Any]:
        """Return redacted diagnostics payload (basenames + byte/frame counts only)."""
        info = self.status()
        hashed_tag = self._hashed_gw_tag()
        raw_tag = self.gw_tag
        compact_mac = re.sub(r"[^0-9a-fA-F]", "", self._normalized_mac()).lower()

        def _mask_name(val: str) -> str:
            out = val
            if raw_tag and raw_tag != hashed_tag:
                out = out.replace(raw_tag, hashed_tag)
            if compact_mac:
                out = re.sub(re.escape(compact_mac), hashed_tag, out, flags=re.IGNORECASE)
            return _COMPACT_MAC12_RE.sub(hashed_tag, out)

        info["gw_tag"] = hashed_tag
        if isinstance(info["current_file"], str):
            info["current_file"] = _mask_name(info["current_file"])
        info["files"] = [_mask_name(f) for f in info["files"]]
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
    hass: HomeAssistant, entry_id: str, mac: str | None = None
) -> None:
    """Remove persisted recording state and household trace archives when an entry is deleted."""
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(entry_id).strip())
    if not safe_id:
        return
    tags: set[str] = {hashlib.sha256(safe_id.encode("utf-8")).hexdigest()[:8]}
    if isinstance(mac, str) and mac.strip():
        norm_mac = _format_mac_or_eui64(mac.strip())
        tags.add(hashlib.sha256(norm_mac.encode("utf-8")).hexdigest()[:8])
        compact_mac = re.sub(r"[^0-9a-fA-F]", "", norm_mac).lower()
        if compact_mac:
            tags.add(compact_mac)
    trace_dir = Path(hass.config.path(TRACE_SUBDIR))
    with contextlib.suppress(OSError):
        await hass.async_add_executor_job(
            _cleanup_entry_trace_sync, trace_dir, safe_id, frozenset(tags)
        )
