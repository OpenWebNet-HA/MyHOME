"""In-band OpenWebNet Bus Monitor.

Maintains a bounded circular ring buffer of recent bus transactions (RX and TX)
without opening additional gateway sockets. Provides real-time event subscription
for diagnostics and Lovelace dashboard streaming.
"""
from __future__ import annotations

import collections
import hashlib
import logging
import re
from collections.abc import Callable
from typing import Any

from homeassistant.util import dt as dt_util
from OWNd.message import OWNMessage, OWNSignaling

from .where_grammar import where_param

_LOGGER = logging.getLogger(__name__)

DEFAULT_RING_BUFFER_SIZE = 500
_WHO13_IPV4_FULL_RE = re.compile(
    r"\*#13\*(?P<where>[^*]*)\*(?P<hash>#?)(?P<dim>10|11|13|50|51|52)(?:\*\d{1,3}){4}\**##"
)
_WHO13_MAC_FULL_RE = re.compile(
    r"\*#13\*(?P<where>[^*]*)\*(?P<hash>#?)12(?P<octets>(?:\*[0-9a-fA-F]{1,3}){4,8})\**##"
)
_WHO13_HOSTNAME_FULL_RE = re.compile(
    r"\*#13\*(?P<where>[^*]*)\*(?P<hash>#?)27\*(?:(?!##|\*#).)+##",
    re.DOTALL,
)
_WHO13_SENSITIVE_TRUNC_RE = re.compile(
    r"\*#13\*(?P<where>[^*]*)\*(?P<hash>#?)(?P<dim>10|11|12|13|27|50|51|52)\*"
    r"(?!(?:0\*)*0##|REDACTED(?:##|$|\*#))"
    r"(?:(?!##|\*#).)*(?P<term>##)?",
    re.DOTALL,
)
_HEX_EUI64_RE = re.compile(
    r"(?<![0-9a-fA-F:-])(?:[0-9a-fA-F]{2}[:-]){7}[0-9a-fA-F]{2}(?![0-9a-fA-F:-])"
)


def _redact_raw_bus_frame(raw: str) -> str:
    """Redact gateway IPv4/netmask, MAC/EUI-64, hostname, and truncated/glued prefixes in BusMonitor."""
    out = raw
    if "*#13*" in out:
        out = _WHO13_IPV4_FULL_RE.sub(
            lambda m: f"*#13*{m.group('where')}*{m.group('hash')}{m.group('dim')}*0*0*0*0##",
            out,
        )
        out = _WHO13_MAC_FULL_RE.sub(
            lambda m: (
                f"*#13*{m.group('where')}*{m.group('hash')}"
                f"12{'*0' * m.group('octets').count('*')}##"
            ),
            out,
        )
        out = _WHO13_HOSTNAME_FULL_RE.sub(
            lambda m: f"*#13*{m.group('where')}*{m.group('hash')}27*0##",
            out,
        )
        out = _WHO13_SENSITIVE_TRUNC_RE.sub(
            lambda m: (
                f"*#13*{m.group('where')}*{m.group('hash')}"
                f"{m.group('dim')}*REDACTED{m.group('term') or ''}"
            ),
            out,
        )
    if ":" in out or "-" in out:
        out = _HEX_EUI64_RE.sub("**REDACTED**", out)
    return out


redact_raw_bus_frame = _redact_raw_bus_frame


class BusFrame:
    """Represents a single captured bus transaction."""

    __slots__ = (
        "timestamp",
        "iso_time",
        "direction",
        "raw",
        "who",
        "where",
        "what",
        "dimension",
        "is_ack",
        "is_nack",
        "is_duplicate",
    )

    def __init__(
        self,
        direction: str,
        raw: str,
        parsed: OWNMessage | None = None,
        timestamp: float | None = None,
    ) -> None:
        now = dt_util.utcnow()
        self.timestamp = timestamp if timestamp is not None else now.timestamp()
        self.iso_time = now.isoformat()
        self.direction = direction.lower()
        self.raw = _redact_raw_bus_frame(str(raw).strip())
        self.is_duplicate = False

        # Extract semantics if parsed message is available
        self.who = getattr(parsed, "who", getattr(parsed, "_who", None)) if parsed else None
        self.where: str | None = None
        raw_where = getattr(parsed, "where", getattr(parsed, "_where", None)) if parsed else None
        zb_where = (
            getattr(parsed, "zigbee_where", None)
            if parsed is not None and getattr(parsed, "is_zigbee", False) is True
            else None
        )
        if zb_where is not None:
            self.where = str(zb_where)
        elif raw_where is not None:
            params = [str(p) for p in where_param(parsed)]
            self.where = f"{raw_where}#{'#'.join(params)}" if params else str(raw_where)
        self.what = getattr(parsed, "what", getattr(parsed, "_what", None)) if parsed else None
        self.dimension = getattr(parsed, "dimension", getattr(parsed, "_dimension", None)) if parsed else None

        if isinstance(parsed, OWNSignaling):
            self.is_ack = parsed.is_ack()
            is_busy_nack = getattr(parsed, "is_busy_nack", None)
            self.is_nack = parsed.is_nack() or (
                callable(is_busy_nack) and is_busy_nack() is True
            )
        elif self.raw in ("*#*1##", "*#*1"):
            self.is_ack = True
            self.is_nack = False
        elif self.raw in ("*#*0##", "*#*0", "*#*6##", "*#*6"):
            self.is_ack = False
            self.is_nack = True
        else:
            self.is_ack = False
            self.is_nack = False

    def to_dict(self) -> dict[str, Any]:
        """Convert frame into a JSON-serializable dictionary."""
        return {
            "timestamp": self.timestamp,
            "iso_time": self.iso_time,
            "direction": self.direction,
            "raw": self.raw,
            "who": str(self.who) if self.who is not None else None,
            "where": str(self.where) if self.where is not None else None,
            "what": str(self.what) if self.what is not None else None,
            "dimension": str(self.dimension) if self.dimension is not None else None,
            "is_ack": self.is_ack,
            "is_nack": self.is_nack,
            "is_duplicate": self.is_duplicate,
        }


class BusMonitor:
    """Non-blocking circular buffer tap for OpenWebNet traffic."""

    def __init__(self, maxlen: int = DEFAULT_RING_BUFFER_SIZE, dedup_window: float = 0.2) -> None:
        self._maxlen = maxlen
        self._dedup_window = dedup_window
        self._frames: collections.deque[BusFrame] = collections.deque(maxlen=maxlen)
        self._recent_signatures: collections.deque[tuple[float, str, bytes]] = collections.deque(maxlen=maxlen)
        self._subscribers: set[Callable[[BusFrame], Any]] = set()
        self._total_rx = 0
        self._total_tx = 0

    @property
    def maxlen(self) -> int:
        return self._maxlen

    @property
    def total_rx(self) -> int:
        return self._total_rx

    @property
    def total_tx(self) -> int:
        return self._total_tx

    def has_frame_since(self, since: float, direction: str, raw: str) -> bool:
        """Check if an identical frame was already recorded since a given timestamp."""
        dir_lower = direction.lower()
        raw_str = _redact_raw_bus_frame(str(raw).strip())
        for frame in reversed(self._frames):
            if frame.timestamp < since - 0.1:
                break
            if frame.direction == dir_lower and frame.raw == raw_str:
                return True
        return False

    def record_frame(
        self,
        direction: str,
        raw: str,
        parsed: OWNMessage | None = None,
    ) -> BusFrame:
        """Record a frame into the circular buffer and notify subscribers."""
        raw_sig = hashlib.blake2s(
            str(raw).strip().encode("utf-8", errors="replace"), digest_size=8
        ).digest()
        frame = BusFrame(direction=direction, raw=raw, parsed=parsed)

        # Sliding-window duplicate suppression (e.g. concurrent command & event session echo)
        if self._dedup_window > 0:
            for prev_ts, prev_dir, prev_sig in reversed(self._recent_signatures):
                if (frame.timestamp - prev_ts) > self._dedup_window:
                    break
                if prev_dir == frame.direction and prev_sig == raw_sig:
                    frame.is_duplicate = True
                    return frame

        self._recent_signatures.append((frame.timestamp, frame.direction, raw_sig))
        self._frames.append(frame)

        if frame.direction == "rx":
            self._total_rx += 1
        else:
            self._total_tx += 1

        for subscriber in list(self._subscribers):
            try:
                subscriber(frame)
            except Exception as ex:  # pylint: disable=broad-except
                _LOGGER.warning("Error notifying bus monitor subscriber: %s", ex)

        return frame

    def subscribe(self, callback: Callable[[BusFrame], Any]) -> Callable[[], None]:
        """Subscribe a listener to live frames. Returns an unsubscribe callable."""
        self._subscribers.add(callback)

        def unsubscribe() -> None:
            self._subscribers.discard(callback)

        return unsubscribe

    def get_recent_frames(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return the most recent frames up to limit as dictionaries."""
        limit = min(limit, len(self._frames))
        recent = list(self._frames)[-limit:]
        return [f.to_dict() for f in recent]

    def clear(self) -> None:
        """Clear all captured frames."""
        self._frames.clear()
        self._recent_signatures.clear()
        self._total_rx = 0
        self._total_tx = 0

    def get_stats(self) -> dict[str, Any]:
        """Return buffer runtime statistics."""
        return {
            "capacity": self._maxlen,
            "captured": len(self._frames),
            "total_rx": self._total_rx,
            "total_tx": self._total_tx,
            "subscribers": len(self._subscribers),
        }
