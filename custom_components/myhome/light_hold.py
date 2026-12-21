"""WHO=1 wall-control dimmer-mode hold tracking and outbound TX echo guard."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from OWNd.message import OWNLightingEvent, OWNMessage

from .actuator_lock import who1_bus_gateways
from .const import (
    DOMAIN,
    EVENT_LIGHT_HOLD,
    LIGHT_HOLD_DIRECTION_DOWN,
    LIGHT_HOLD_DIRECTION_UP,
    LIGHT_HOLD_EVENT_RELEASE,
    LIGHT_HOLD_EVENT_REPEAT,
    LIGHT_HOLD_EVENT_START,
)
from .data import get_runtime_data
from .expose import is_exposed_on_bus
from .myhome_device import gateway_address_family
from .where_grammar import who1_point_where

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

__all__ = [
    "HOLD_INITIAL_STEP_OFFSET_S",
    "HOLD_RELEASE_TIMEOUT_S",
    "HOLD_RETRY_DEDUP_S",
    "HOLD_TX_ECHO_GUARD_S",
    "LightHoldTracker",
    "TxGuardHandle",
    "light_hold_tracker_of",
]

HOLD_INITIAL_STEP_OFFSET_S: Final = 0.5
HOLD_RETRY_DEDUP_S: Final = 0.28
HOLD_RELEASE_TIMEOUT_S: Final = 1.2
HOLD_TX_ECHO_GUARD_S: Final = 1.5

_STEP_WHATS: Final = (30, 31)
_PLAIN_STEP_MODELS: Final = frozenset({"MH200"})
_FW_SIX_DIGIT_RE: Final = re.compile(r"[0-9]{6}", re.ASCII)
_FW_THREE_PART_RE: Final = re.compile(
    r"([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})", re.ASCII
)
_FW_TWO_PART_RE: Final = re.compile(r"([0-9]{1,3})\.([0-9]{1,3})", re.ASCII)


def _default_monotonic() -> float:
    """Return current monotonic timestamp."""
    return time.monotonic()


def _entry_id_of(handler: Any) -> str | None:
    """Return non-empty ``config_entry.entry_id`` string for ``handler``, or ``None``."""
    entry = getattr(handler, "config_entry", None)
    entry_id = getattr(entry, "entry_id", None)
    return entry_id if isinstance(entry_id, str) and entry_id else None


def _parse_gateway_firmware(handler: Any) -> tuple[int, int, int] | None:
    """Parse receiving gateway firmware strictly (fail-closed, never ``(0, 0, 0)``).

    Reads ``handler._who13.get("firmware") or handler.firmware`` and accepts
    ``V.R.B``, 6-digit ``VVRRBB`` firmware image strings, or 2-part ``V.R``.
    Returns ``None`` on empty, non-string, unparseable, or ``(0, 0, 0)`` values.
    """
    who13 = getattr(handler, "_who13", None)
    raw_who13 = who13.get("firmware") if isinstance(who13, dict) else None
    raw = raw_who13 or getattr(handler, "firmware", None)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if _FW_SIX_DIGIT_RE.fullmatch(text):
        parsed = (int(text[:2]), int(text[2:4]), int(text[4:]))
    elif (match3 := _FW_THREE_PART_RE.fullmatch(text)) is not None:
        parsed = (int(match3.group(1)), int(match3.group(2)), int(match3.group(3)))
    elif (match2 := _FW_TWO_PART_RE.fullmatch(text)) is not None:
        parsed = (int(match2.group(1)), int(match2.group(2)), 0)
    else:
        return None
    return None if parsed == (0, 0, 0) else parsed


def _accepts_step_frame(receiving_handler: Any, message: Any) -> int | None:
    """Return effective step WHAT (``30`` or ``31``) if ``receiving_handler`` accepts ``message``.

    By default, gateways (including ``L4686SDK``) use the strict ``1000#`` command
    translation gate. Only ``MH200`` and ``H4684`` with confirmed firmware ``< 5.0.0``
    use the plain non-translation ``WHAT 30/31`` fallback, and ``MH202`` additionally
    accepts parameterized ``20D`` frames (``len(what_param) >= 2``).
    """
    if gateway_address_family(receiving_handler) == "zigbee":
        return None
    if not isinstance(message, OWNLightingEvent):
        return None
    if getattr(message, "dimension", None) is not None:
        return None
    eff_what = getattr(message, "effective_what", None)
    if isinstance(eff_what, bool) or eff_what not in _STEP_WHATS:
        return None
    if getattr(message, "is_translation", False) is True:
        return int(eff_what)

    model_key = getattr(receiving_handler, "_model_key", "")
    if model_key in _PLAIN_STEP_MODELS:
        return int(eff_what)
    if model_key == "H4684":
        fw = _parse_gateway_firmware(receiving_handler)
        if fw is not None and fw < (5, 0, 0):
            return int(eff_what)
        return None
    if model_key == "MH202":
        params = getattr(message, "what_param", None)
        if isinstance(params, (list, tuple)) and len(params) >= 2:
            return int(eff_what)
        return None
    return None


def _outbound_step_key(handler: Any, message: Any) -> tuple[str, int] | None:
    """Return ``(canon_where, eff_what)`` if outbound ``message`` is a wired WHO=1 dim step."""
    if gateway_address_family(handler) == "zigbee":
        return None
    parsed: Any = message
    if isinstance(message, str):
        parsed = OWNMessage.parse(message, gateway=getattr(handler, "profile", None))
    if not isinstance(parsed, OWNMessage):
        return None
    if getattr(parsed, "who", None) != 1 or getattr(parsed, "dimension", None) is not None:
        return None
    eff_what = getattr(parsed, "effective_what", None)
    if isinstance(eff_what, bool) or eff_what not in _STEP_WHATS:
        return None
    canon_where = who1_point_where(parsed)
    if canon_where is None:
        return None
    return (canon_where, int(eff_what))


@dataclass(slots=True)
class _HoldSession:
    """Active wall-control hold session for a single canonical WHO=1 point WHERE."""

    what: int
    direction: str
    first_step_at: float
    last_step_at: float
    repeat_count: int
    target_mac: str
    target_entry_id: str | None
    last_message: str
    cancel_release: CALLBACK_TYPE | None = None


@dataclass(slots=True)
class _TxGuardEntry:
    """One active outbound WHO=1 WHAT 30/31 echo guard entry."""

    expiry: float
    future: asyncio.Future[Any] | None = None
    settled: bool = False

    def is_active(self, now: float) -> bool:
        """Return True while the command is queued/in-flight or within the post-write TTL."""
        if self.future is not None:
            if not self.future.done():
                return True
            if not self.settled:
                self.settled = True
                if (
                    self.future.cancelled()
                    and getattr(self.future, "_not_written", False) is True
                ):
                    return False
                self.expiry = now + HOLD_TX_ECHO_GUARD_S
                return True
        return self.expiry > now


type TxGuardHandle = list[tuple[LightHoldTracker, tuple[str, int], _TxGuardEntry]]


def light_hold_tracker_of(handler: Any) -> LightHoldTracker | None:
    """Return the :class:`LightHoldTracker` of ``handler``, or ``None``."""
    tracker = getattr(handler, "_light_hold_tracker", None)
    return tracker if isinstance(tracker, LightHoldTracker) else None


def _bus_hold_trackers(handler: Any) -> tuple[LightHoldTracker, ...]:
    """Return every loaded ``LightHoldTracker`` sharing ``handler``'s physical bus."""
    candidates: list[Any] = list(who1_bus_gateways(handler))
    hass = getattr(handler, "hass", None)
    my_bus_group = getattr(handler, "bus_group", None)
    if (
        hass is not None
        and isinstance(my_bus_group, str)
        and my_bus_group
        and hasattr(hass, "config_entries")
    ):
        for entry in hass.config_entries.async_entries(DOMAIN):
            runtime = get_runtime_data(entry)
            gw = getattr(runtime, "gateway", None) if runtime is not None else None
            if gw is not None and getattr(gw, "bus_group", None) == my_bus_group:
                candidates.append(gw)
    seen: set[int] = set()
    trackers: list[LightHoldTracker] = []
    for cand in candidates:
        tracker = light_hold_tracker_of(cand)
        if tracker is not None and id(tracker) not in seen:
            seen.add(id(tracker))
            trackers.append(tracker)
    return tuple(trackers)


class LightHoldTracker:
    """Tracks WHO=1 point-to-point wall-control hold sessions and outbound TX echo guards."""

    def __init__(
        self,
        handler: MyHOMEGatewayHandler,
        *,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        """Initialize the hold tracker for ``handler``."""
        self._handler = handler
        self._monotonic: Callable[[], float] = (
            monotonic_fn if monotonic_fn is not None else _default_monotonic
        )
        self._sessions: dict[str, _HoldSession] = {}
        self._tx_guards: dict[tuple[str, int], list[_TxGuardEntry]] = {}

    @property
    def _hass(self) -> HomeAssistant | None:
        """Return the gateway handler's Home Assistant instance, if available."""
        hass: HomeAssistant | None = getattr(self._handler, "hass", None)
        return hass

    def _resolve_target(
        self,
        hass: HomeAssistant,
        canon_where: str,
        receiving_handler: Any,
    ) -> tuple[str, str | None]:
        """Snapshot ``(target_mac, target_entry_id)`` for a new hold session."""
        owner: Any = self._handler
        if getattr(receiving_handler, "is_standby", False) is True:
            if owner is receiving_handler:
                pri_fn = getattr(receiving_handler, "_get_primary_gateway", None)
                primary_gw = pri_fn() if callable(pri_fn) else None
                if primary_gw is not None:
                    owner = primary_gw
            else:
                primary_gw = owner

            if primary_gw is not None:
                delegated = getattr(primary_gw, "delegated_away_whos", None)
                if isinstance(delegated, (set, frozenset)) and 1 in delegated:
                    sec_fn = getattr(primary_gw, "_get_secondary_for_who", None)
                    sec = sec_fn(1) if callable(sec_fn) else None
                    if sec is not None:
                        dev_reg = dr.async_get(hass)
                        sec_devs = dev_reg.async_get_devices(
                            identifiers={(DOMAIN, f"{sec.mac}-1-{canon_where}")}
                        )
                        pri_devs = dev_reg.async_get_devices(
                            identifiers={(DOMAIN, f"{primary_gw.mac}-1-{canon_where}")}
                        )
                        if sec_devs and not pri_devs:
                            return (str(sec.mac), _entry_id_of(sec))
        return (str(owner.mac), _entry_id_of(owner))

    def _add_tx_guard(self, key: tuple[str, int]) -> _TxGuardEntry:
        """Append a newly armed TX echo guard entry for ``key``, pruning expired entries."""
        now = self._monotonic()
        entry = _TxGuardEntry(expiry=now + HOLD_TX_ECHO_GUARD_S)
        existing = self._tx_guards.get(key)
        active = [item for item in existing if item.is_active(now)] if existing else []
        active.append(entry)
        self._tx_guards[key] = active
        return entry

    def _remove_tx_guard(self, key: tuple[str, int], entry: _TxGuardEntry) -> None:
        """Remove a specific ``_TxGuardEntry`` by identity without disturbing siblings."""
        existing = self._tx_guards.get(key)
        if not existing:
            return
        remaining = [item for item in existing if item is not entry]
        if remaining:
            self._tx_guards[key] = remaining
        else:
            self._tx_guards.pop(key, None)

    def _is_tx_echo_guarded(self, canon_where: str, eff_what: int, now: float) -> bool:
        """Return True if an active outbound TX echo guard covers ``(canon_where, eff_what)``."""
        key = (canon_where, eff_what)
        entries = self._tx_guards.get(key)
        if not entries:
            return False
        active = [entry for entry in entries if entry.is_active(now)]
        if active:
            self._tx_guards[key] = active
            return True
        self._tx_guards.pop(key, None)
        return False

    def arm_outbound_command(self, message: Any) -> TxGuardHandle:
        """Arm bus-wide TX echo guards before queuing an outbound WHO=1 WHAT 30/31 command."""
        key = _outbound_step_key(self._handler, message)
        if key is None:
            return []
        handles: TxGuardHandle = []
        for tracker in _bus_hold_trackers(self._handler):
            entry = tracker._add_tx_guard(key)
            handles.append((tracker, key, entry))
        return handles

    def disarm_outbound_guard(self, handles: TxGuardHandle) -> None:
        """Remove previously armed TX echo guard entries."""
        for tracker, key, entry in handles:
            tracker._remove_tx_guard(key, entry)

    def attach_outbound_future(
        self,
        handles: TxGuardHandle,
        written: Any,
    ) -> None:
        """Bind a send-queue ``written`` future to armed TX echo guard entries.

        Removes entries only when ``written.cancelled()`` and ``written._not_written``
        is ``True`` (zero bytes written to the wire). On resolved writes, NACK-but-OUT
        cancellations, timeouts, or post-write errors, arms the 1.5 s post-write TTL
        without calling ``written.result()``.
        """
        if not handles:
            return
        if not isinstance(written, asyncio.Future):
            for tracker, _key, entry in handles:
                entry.expiry = tracker._monotonic() + HOLD_TX_ECHO_GUARD_S
            return
        for _tracker, _key, entry in handles:
            entry.future = written

        def _on_written_done(done_fut: asyncio.Future[Any]) -> None:
            if done_fut.cancelled() and getattr(done_fut, "_not_written", False) is True:
                for _tracker, _key, entry in handles:
                    entry.settled = True
                self.disarm_outbound_guard(handles)
                return
            for tracker, _key, entry in handles:
                if not entry.settled:
                    entry.expiry = tracker._monotonic() + HOLD_TX_ECHO_GUARD_S
                    entry.settled = True

        if written.done():
            _on_written_done(written)
        else:
            written.add_done_callback(_on_written_done)

    def _fire_session_event(
        self,
        hass: HomeAssistant,
        event_kind: str,
        canon_where: str,
        session: _HoldSession,
        *,
        step_elapsed: float,
        hold_duration: float,
    ) -> None:
        """Fire ``myhome_light_hold_event`` on the Home Assistant event bus."""
        payload: dict[str, Any] = {
            "event": event_kind,
            "where": canon_where,
            "what": session.what,
            "direction": session.direction,
            "repeat_count": session.repeat_count,
            "hold_duration": hold_duration,
            "step_elapsed": step_elapsed,
            "gateway_mac": session.target_mac,
            "message": session.last_message,
        }
        if session.target_entry_id is not None:
            payload["entry_id"] = session.target_entry_id
        hass.bus.async_fire(EVENT_LIGHT_HOLD, payload)

    def _arm_release_timer(
        self,
        hass: HomeAssistant,
        canon_where: str,
        session: _HoldSession,
    ) -> None:
        """Cancel any prior release timer on ``session`` and arm a fresh 1.2 s timer."""
        if session.cancel_release is not None:
            session.cancel_release()
            session.cancel_release = None

        @callback
        def _on_release_timeout(_now: Any) -> None:
            self._handle_release_timeout(hass, canon_where, session)

        session.cancel_release = async_call_later(
            hass,
            HOLD_RELEASE_TIMEOUT_S,
            _on_release_timeout,
        )

    @callback
    def _handle_release_timeout(
        self,
        hass: HomeAssistant,
        canon_where: str,
        session: _HoldSession,
    ) -> None:
        """Emit ``hold_release`` if ``session`` is still the active session for ``canon_where``."""
        if self._sessions.get(canon_where) is not session:
            return
        self._sessions.pop(canon_where, None)
        session.cancel_release = None
        raw_elapsed = session.last_step_at - session.first_step_at
        self._fire_session_event(
            hass,
            LIGHT_HOLD_EVENT_RELEASE,
            canon_where,
            session,
            step_elapsed=round(raw_elapsed, 3),
            hold_duration=round(HOLD_INITIAL_STEP_OFFSET_S + raw_elapsed, 3),
        )

    @callback
    def observe(
        self,
        message: Any,
        *,
        receiving_handler: MyHOMEGatewayHandler | None = None,
    ) -> bool:
        """Observe an incoming WHO=1 event and emit ``myhome_light_hold_event`` updates.

        Returns ``True`` when ``message`` was a recognized hold step (emitted,
        deduplicated as an SCS retry, or absorbed by an active outbound TX echo
        guard), and ``False`` otherwise.
        """
        rx: Any = receiving_handler if receiving_handler is not None else self._handler
        eff_what = _accepts_step_frame(rx, message)
        if eff_what is None:
            return False

        canon_where = who1_point_where(message)
        if canon_where is None:
            return False

        hass = self._hass
        if hass is None:
            return False

        if is_exposed_on_bus(
            hass,
            getattr(self._handler, "config_entry", None),
            1,
            canon_where,
        ):
            return False

        now = self._monotonic()
        if self._is_tx_echo_guarded(canon_where, eff_what, now):
            return True

        raw_msg = str(message)
        direction = (
            LIGHT_HOLD_DIRECTION_UP if eff_what == 30 else LIGHT_HOLD_DIRECTION_DOWN
        )
        session = self._sessions.get(canon_where)

        if session is not None and session.what == eff_what:
            if now - session.last_step_at < HOLD_RETRY_DEDUP_S:
                # Drop SCS link-layer retry without mutating last_step_at or timer.
                return True
            session.last_step_at = now
            session.repeat_count += 1
            session.last_message = raw_msg
            self._arm_release_timer(hass, canon_where, session)
            raw_elapsed = now - session.first_step_at
            self._fire_session_event(
                hass,
                LIGHT_HOLD_EVENT_REPEAT,
                canon_where,
                session,
                step_elapsed=round(raw_elapsed, 3),
                hold_duration=round(HOLD_INITIAL_STEP_OFFSET_S + raw_elapsed, 3),
            )
            return True

        old_session: _HoldSession | None = None
        if session is not None:
            old_session = self._sessions.pop(canon_where)
            if old_session.cancel_release is not None:
                old_session.cancel_release()
                old_session.cancel_release = None

        target_mac, target_entry_id = self._resolve_target(hass, canon_where, rx)
        new_session = _HoldSession(
            what=eff_what,
            direction=direction,
            first_step_at=now,
            last_step_at=now,
            repeat_count=1,
            target_mac=target_mac,
            target_entry_id=target_entry_id,
            last_message=raw_msg,
        )
        self._sessions[canon_where] = new_session
        self._arm_release_timer(hass, canon_where, new_session)

        if old_session is not None:
            old_elapsed = old_session.last_step_at - old_session.first_step_at
            self._fire_session_event(
                hass,
                LIGHT_HOLD_EVENT_RELEASE,
                canon_where,
                old_session,
                step_elapsed=round(old_elapsed, 3),
                hold_duration=round(HOLD_INITIAL_STEP_OFFSET_S + old_elapsed, 3),
            )
            if self._sessions.get(canon_where) is not new_session:
                return True

        self._fire_session_event(
            hass,
            LIGHT_HOLD_EVENT_START,
            canon_where,
            new_session,
            step_elapsed=0.0,
            hold_duration=HOLD_INITIAL_STEP_OFFSET_S,
        )
        return True

    def cancel_all(self) -> None:
        """Cancel all pending release timers and clear state silently."""
        for session in self._sessions.values():
            if session.cancel_release is not None:
                session.cancel_release()
                session.cancel_release = None
        self._sessions.clear()
        self._tx_guards.clear()
