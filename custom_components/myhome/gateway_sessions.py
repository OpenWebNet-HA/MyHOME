"""Gateway session runners and command worker pool for MyHOME.

Manages the persistent event session background loop (watchdog heartbeat,
stall detection, exponential reconnect backoff) and the command session
worker pool (command pacing, send queue, idle disconnect, delivery futures).
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import itertools
import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, Any, cast

import OWNd.connection.command_session as _ownd_command_session
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.connection import OWNCommandSession, OWNEventSession, OWNGateway
from OWNd.exceptions import OWNAuthError, OWNProtocolError
from OWNd.message import OWNCommand, OWNGatewayEvent, OWNMessage, OWNSignaling

from .actuator_lock import actuator_locks_of
from .const import LOGGER, area_of_where, is_apl_address
from .expose import is_exposed_on_bus
from .frame_safety import evaluate_frame_safety
from .gateway_confirm import echo_watchdog_of
from .gateway_events import GatewayEventDispatcher
from .trace_recorder import trace_recorder_of
from .where_grammar import (
    ZIGBEE_BROADCAST_WHERE_RE,
    bus_interface_from_message,
    canonical_point_spelling,
    expose_message_where,
    is_zigbee_where,
    message_is_broadcast_where,
    normalize_where,
    parse_zigbee_where,
    where_param,
)
from .zigbee_inventory import zigbee_frame_proves_reachability

if TYPE_CHECKING:
    from .bus_monitor import BusMonitor
    from .gateway import MyHOMEGatewayHandler

EVENT_READY_TIMEOUT: float = 120.0
COMMAND_SESSION_IDLE_TIMEOUT: float = 15.0
EVENT_STALL_TIMEOUT: float = 600.0
_UNSET_INTERFACE: object = object()
# Window during which an immediately ACKed empty dimension request (``*#*1##`` with zero
# command-session frames, as emitted by MH202 010024, MH201 030644, and L4686SDK 012001 on
# WHO 1 DIMENSION 5/6/7) or a fast NACK (< 0.75 s with no command-session reply) remains
# eligible to claim the detector's ~140-170 ms anonymous ``WHERE=0 / 00 / 00#4#IF``
# event-session reply (#777, #1096, #1158).
RECENT_ACKED_DIMENSION_WINDOW_S: float = 0.75
# Brief status-tier hold + one-shot echo suppression window after a WHO 1 DIM 5/6/7
# query completes with a synchronous command-session ``WHERE=0 / 00 / 00#4#IF`` reply
# before the gateway's simultaneous event-session echo has arrived (#1158).
COMMAND_ANONYMOUS_ECHO_GUARD_S: float = 0.10
_ANONYMOUS_REPLY_WHO1_DIMS: frozenset[int] = frozenset({5, 6, 7})
EVENT_RESTART_BACKOFF_MIN: float = 5.0
EVENT_RESTART_BACKOFF_MAX: float = 60.0
# Cool-down applied exclusively to _TIER_STATUS after a gateway command_timeout or
# cross-session WHO 4 reply bleed (#886), letting the gateway's internal 9600-baud
# bus-request FIFO drain onto the event session while keeping _TIER_COMMANDS immediate.
STATUS_TIMEOUT_BACKOFF: float = 2.0
# OWNd's default EVENT_INACTIVITY_TIMEOUT (3900s) proactively recycles quiet event
# sessions. On installations with only lights and shutters, no bus traffic occurs
# overnight, causing cyclic reconnect warning bursts on gateways like MH201.
# None relies on OS TCP keepalive (TCP_KEEPIDLE=30) and the runner watchdog while
# leaving sessions open indefinitely. Installations desiring a generous hard ceiling
# for "TCP up, bus dead" conditions can override this constant (e.g. 43200.0 / 12h).
EVENT_INACTIVITY_TIMEOUT: float | None = None
# connect() results that mean the gateway refused the stored password (OWNd
# `_AUTH_NEGOTIATION_ERRORS`). Presenting it again cannot succeed, and an HMAC
# gateway disables its authentication service after repeated failures
# (OpenWebNet Encyclopedia `protocol/authentication.md`, HMAC Simple
# Authentication Mode), so both sessions stop and Home Assistant asks for the
# password again (reauth).
AUTH_REFUSALS: frozenset[str] = frozenset({"password_error", "password_required"})

# OWNd ``last_error.reason`` values guaranteed to occur before any byte of the
# command frame is written to the socket (verified against OWNd session.py and
# command_session.py). Post-write outcomes (nack, unexpected_response,
# command_timeout, connection_lost, session_crash) are deliberately excluded.
_PRE_WIRE_SEND_REASONS: frozenset[str] = frozenset(
    {
        "connection_unavailable",
        "connection_error",
        "connect_timeout",
        "connection_refused",
        "connection_closed",
        "connection_reset",
        "network_error",
        "password_error",
        "password_required",
        "password_retry",
        "auth_cooldown",
        "negotiation_error",
        "negotiation_timeout",
        "negotiation_refused",
        "negotiation_failed",
        "destructive_frame",
        "invalid_frame",
    }
)
_ownd_destructive_frame_reason = getattr(
    _ownd_command_session, "destructive_frame_reason", None
)

_POOL_TERMINATED = "pool_terminated"
# Pool-level cooldown after a fatal ``negotiation_error`` (matching OWNd's
# RECONNECT_PAUSE_FATAL / SEND_AUTH_COOLDOWN = 60 s): prevents every queued
# command in sending_loop() from opening a fresh TCP + password handshake while
# avoiding a false HA reauth or permanently killing the command worker.
NEGOTIATION_ERROR_COOLDOWN: float = 60.0


class _PoolTerminated(Exception):
    """Internal signal that ``CommandWorkerPool`` shut down while waiting to negotiate."""


class _CommandSessionLogger:
    """Proxy for ``LOGGER`` that clarifies expected NACKs after an anonymous event reply (#1158)."""

    def __init__(self, logger: Any, pool: CommandWorkerPool) -> None:
        self._logger = logger
        self._pool = pool
        self.active_message: Any = None

    def debug(self, msg: object, *args: object, **kwargs: Any) -> None:
        active = self.active_message
        if (
            active is not None
            and isinstance(msg, str)
            and "Gateway rejected status request" in msg
            and len(args) >= 3
        ):
            attributed_where = self._pool._claimed_in_flight_wheres.get(id(active))
            if attributed_where is not None:
                if args[2] == 0:
                    self._logger.debug(
                        "%s Status request %s ended with expected command-session NACK after "
                        "anonymous event-session reply was attributed to %s.",
                        args[0],
                        args[1],
                        attributed_where,
                        **kwargs,
                    )
                else:
                    self._logger.debug(
                        "%s Status request %s ended with expected command-session NACK "
                        "(%s response(s)) after anonymous event-session reply was attributed to %s.",
                        args[0],
                        args[1],
                        args[2],
                        attributed_where,
                        **kwargs,
                    )
                return
        self._logger.debug(msg, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._logger, name)


class _PooledCommandSession(OWNCommandSession):
    """``OWNCommandSession`` whose handshake serializes across a ``CommandWorkerPool``."""

    def __init__(self, pool: CommandWorkerPool, **kwargs: Any) -> None:
        """Bind this command session's handshake lock to ``pool``."""
        super().__init__(**kwargs)
        self._pool = pool

    async def connect(self, *, raise_on_error: bool = False) -> dict[str, Any] | None:
        """Skip opening a TCP socket once the pool is shutting down, auth-refused, or cooling down."""
        if self._pool._terminate_sender:
            return {"Success": False, "Message": _POOL_TERMINATED}
        if self._pool._auth_refused:
            reason = self._pool._auth_refused_reason or "password_error"
            err = OWNAuthError(f"Gateway authentication failed ({reason})", reason=reason)
            self._last_error = err
            if raise_on_error:
                raise err
            return {"Success": False, "Message": reason}
        if self._pool._negotiation_error_until > time.monotonic():
            if self._pool._negotiation_error_target == self._login_target():
                proto_err = OWNProtocolError(
                    "OpenWebNet negotiation protocol error (negotiation_error)",
                    reason="negotiation_error",
                )
                self._last_error = proto_err
                if raise_on_error:
                    raise proto_err
                return {"Success": False, "Message": "negotiation_error"}
            self._pool._negotiation_error_until = 0.0
            self._pool._negotiation_error_target = None

        connect_task: asyncio.Task[dict[str, Any] | None] = asyncio.create_task(
            super().connect(raise_on_error=raise_on_error)
        )
        stop_task: asyncio.Task[bool] = asyncio.create_task(
            self._pool._sender_stop.wait()
        )
        try:
            wait_tasks: set[asyncio.Task[Any]] = {connect_task, stop_task}
            done, _ = await asyncio.wait(
                wait_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if connect_task in done and not self._pool._terminated_meanwhile():
                return connect_task.result()
            if connect_task in done:
                with contextlib.suppress(Exception):
                    connect_task.result()
            return {"Success": False, "Message": _POOL_TERMINATED}
        finally:
            if not stop_task.done():
                stop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stop_task
            if not connect_task.done():
                connect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await connect_task
                with contextlib.suppress(Exception):
                    await self._close_streams()
            elif self._pool._terminated_meanwhile():
                with contextlib.suppress(Exception):
                    await self._close_streams()

    async def _negotiate(self) -> dict[str, Any]:
        """Serialize session negotiation across the pool and abort once auth is refused."""
        async with self._pool._connect_lock:
            if self._pool._terminate_sender:
                raise _PoolTerminated
            if self._pool._auth_refused:
                reason = self._pool._auth_refused_reason or "password_error"
                return {"Success": False, "Message": reason}
            target = self._login_target()
            if (
                self._pool._negotiation_error_until > time.monotonic()
                and self._pool._negotiation_error_target == target
            ):
                return {"Success": False, "Message": "negotiation_error"}
            result: dict[str, Any] = await super()._negotiate()
            msg = result.get("Message")
            if result.get("Success"):
                self._pool._negotiation_error_until = 0.0
                self._pool._negotiation_error_target = None
            elif isinstance(msg, str) and msg in AUTH_REFUSALS:
                self._pool._auth_refused_reason = msg
                self._pool.handler._on_auth_refused(msg, "command")
            elif msg == "negotiation_error":
                self._pool._negotiation_error_until = (
                    time.monotonic() + NEGOTIATION_ERROR_COOLDOWN
                )
                self._pool._negotiation_error_target = target
            return result


def _all_sending_workers_done(handler: MyHOMEGatewayHandler) -> bool:
    """A connection or negotiation refusal can end every worker with the queue still open."""
    workers = getattr(handler, "sending_workers", None)
    return (
        isinstance(workers, list)
        and bool(workers)
        and all(isinstance(worker, asyncio.Task) and worker.done() for worker in workers)
    )


def _is_handler_stopping(handler: MyHOMEGatewayHandler) -> bool:
    """Whether the gateway has stopped accepting or sending requests."""
    return (
        getattr(handler, "_terminate_listener", False) is True
        or getattr(handler, "_auth_refused", False) is True
        or getattr(handler, "_terminate_sender", False) is True
        or getattr(getattr(handler, "_command_pool", None), "_terminate_sender", False) is True
        or getattr(getattr(handler, "send_buffer", None), "_is_shutdown", False) is True
        or _all_sending_workers_done(handler)
    )


def _resolve_written(task: dict[str, Any], when: float) -> None:
    """Complete a queued frame's delivery future with the write timestamp."""
    written = task.get("written")
    if isinstance(written, asyncio.Future) and not written.done():
        written.set_result(when)


def _cancel_written(task: dict[str, Any], *, not_written: bool = False) -> None:
    """Cancel a queued frame's delivery future.

    ``not_written=True`` records that zero bytes of this frame were handed to a
    command session (superseded in the queue, queue closed before dequeue, or
    the command session could not be opened before ``send()``).
    """
    written = task.get("written")
    if isinstance(written, asyncio.Future) and not written.done():
        if not_written:
            setattr(written, "_not_written", True)
        written.cancel()


def _session_is_open(session: Any) -> bool:
    """Whether an OWNd session has an open socket or serial adapter.

    Not ``is_connected``: OWNd's ``close()`` only drops the streams and leaves
    that flag as ``connect()`` last set it, so after the idle close it still
    reads ``True``. The streams are what ``send()`` would reopen.
    """
    is_open = getattr(session, "is_session_open", None)
    if isinstance(is_open, bool):
        return is_open
    return getattr(session, "_stream_reader", None) is not None and getattr(session, "_stream_writer", None) is not None


def _sync_event_session_trace(handler: Any, now_open: bool) -> None:
    """Emit event_connected / event_disconnected on state transitions without duplicates."""
    was_open = bool(getattr(handler, "_event_trace_open", False))
    if now_open == was_open:
        return
    setattr(handler, "_event_trace_open", now_open)
    if not now_open:
        setattr(
            handler,
            "_event_trace_disconnects",
            int(getattr(handler, "_event_trace_disconnects", 0)) + 1,
        )
    if (recorder := trace_recorder_of(handler)) is not None:
        recorder.record_session(
            "event",
            "event_connected" if now_open else "event_disconnected",
        )


class EventSessionRunner:
    """Manages the persistent background monitor session for a MyHOME gateway."""

    def __init__(
        self,
        handler: MyHOMEGatewayHandler,
        *,
        stall_timeout: float = EVENT_STALL_TIMEOUT,
    ) -> None:
        """Initialize the event session runner."""
        self.handler = handler
        self.stall_timeout = stall_timeout
        self._terminate_listener: bool = False
        self._event_session_ready: asyncio.Event = asyncio.Event()
        self._event_watchdog: asyncio.Timeout | None = None
        self._closing_session: bool = False
        self.is_connected: bool = False

    @property
    def gateway(self) -> OWNGateway:
        """Return the underlying OWNGateway instance."""
        return self.handler.gateway

    @property
    def bus_monitor(self) -> BusMonitor:
        """Return the bus monitor instance."""
        return self.handler.bus_monitor

    @property
    def log_id(self) -> str:
        """Return the gateway log id."""
        return str(self.handler.log_id)

    @property
    def event_session_ready(self) -> asyncio.Event:
        """Return the event session ready event."""
        return self._event_session_ready

    def _update_event_watchdog(self, *, progress: bool) -> None:
        """Arm the stall deadline while disconnected, disarm it while connected.

        ``progress`` means get_next() just returned, which restarts the deadline;
        a bare state change only arms it when it is not already running.
        """
        watchdog = self._event_watchdog
        if watchdog is None or watchdog.expired():
            return
        if self.is_connected:
            watchdog.reschedule(None)
        elif progress or watchdog.when() is None:
            from . import gateway as gw_module

            current_stall_timeout = float(getattr(gw_module, "EVENT_STALL_TIMEOUT", self.stall_timeout))
            watchdog.reschedule(asyncio.get_running_loop().time() + current_stall_timeout)

    async def listening_loop(self) -> None:
        """Run the event session, recreating it whenever it dies or stalls.

        OWNd re-establishes a dropped socket inside get_next(); this loop covers
        the rest: an exception escaping the read loop, or a connect() / get_next()
        that stays disconnected without returning.
        """
        self._terminate_listener = False
        self._event_session_ready.clear()

        LOGGER.debug("%s Creating listening worker.", self.log_id)

        try:
            from . import gateway as gw_module

            failures = 0
            started = time.monotonic()
            while await self._run_event_session():
                self.handler._on_event_connection_state_change(False)
                backoff_min = float(getattr(gw_module, "EVENT_RESTART_BACKOFF_MIN", EVENT_RESTART_BACKOFF_MIN))
                backoff_max = float(getattr(gw_module, "EVENT_RESTART_BACKOFF_MAX", EVENT_RESTART_BACKOFF_MAX))
                failures = 1 if time.monotonic() - started >= backoff_max else failures + 1
                delay = min(backoff_max, backoff_min * 2 ** (failures - 1))
                LOGGER.warning(
                    "%s Recreating the event session in %ss (attempt %d).",
                    self.log_id,
                    delay,
                    failures,
                )
                await asyncio.sleep(delay)
                started = time.monotonic()
        except asyncio.CancelledError:
            # Unload or shutdown: the gateway is going away, not losing its
            # connection, so no availability grace timer.
            self._terminate_listener = True
            raise
        finally:
            # Also when the task is cancelled mid back-off.
            self.handler._on_event_connection_state_change(False)
            LOGGER.debug("%s Destroying listening worker.", self.log_id)

    async def _run_event_session(self) -> bool:
        """Open one event session and dispatch its frames until it ends.

        Returns True when the session ended unexpectedly (an exception, or the
        stall watchdog) and should be recreated; False when the listener is
        terminating, or when the gateway refused the session outright.
        """
        if self._terminate_listener:
            return False
        from . import gateway as gw_module

        event_session_cls = getattr(gw_module, "OWNEventSession", OWNEventSession)
        inactivity_timeout = getattr(
            gw_module, "EVENT_INACTIVITY_TIMEOUT", EVENT_INACTIVITY_TIMEOUT
        )
        serial_runtime = getattr(self.handler, "serial_runtime", None)
        if (
            getattr(self.handler, "is_serial_transport", False) is True
            and serial_runtime is not None
        ):
            _event_session: Any = serial_runtime.create_event_session(
                on_state_change=self.handler._on_event_connection_state_change,
            )
        else:
            _event_session = event_session_cls(
                gateway=self.gateway,
                logger=LOGGER,
                inactivity_timeout=inactivity_timeout,
                on_state_change=self.handler._on_event_connection_state_change,
                # OWNd calls this from inside connect(), also on a reconnect within
                # get_next() (OpenWebNet-HA/OWNd#132): the one place a password that
                # stops working while Home Assistant runs becomes visible.
                on_auth_error=self._on_auth_error,
            )
        watchdog = asyncio.timeout(None)
        current_stall_timeout = float(getattr(gw_module, "EVENT_STALL_TIMEOUT", self.stall_timeout))
        try:
            async with watchdog:
                self._event_watchdog = watchdog
                # Armed before connect(): a connect that never returns is a stall too.
                self._update_event_watchdog(progress=True)
                await self._read_event_session(_event_session)
            return False
        except Exception as err:
            if isinstance(err, TimeoutError) and watchdog.expired():
                LOGGER.warning(
                    "%s Event session stalled: disconnected with no reconnect "
                    "progress for %ss.",
                    self.log_id,
                    current_stall_timeout,
                )
            else:
                LOGGER.exception("%s Event listener failed.", self.log_id)
        finally:
            self._event_watchdog = None
            self._closing_session = True
            try:
                with contextlib.suppress(Exception):
                    await asyncio.shield(_event_session.close())
            finally:
                self._closing_session = False
            _sync_event_session_trace(self.handler, False)
        return not self._terminate_listener

    def _on_auth_error(self, error: Any) -> None:
        """OWNd's ``on_auth_error`` hook: the gateway refused the password on the event session."""
        self.handler._on_auth_refused(getattr(error, "reason", None), "event")

    async def _read_event_session(self, _event_session: Any) -> None:
        """Connect ``_event_session`` and dispatch its frames.

        Returns when the listener terminates or the gateway refuses the session;
        any other end is an exception, which the caller answers by recreating it.
        """
        from . import gateway as gw_module

        session_is_open = getattr(gw_module, "_session_is_open", _session_is_open)

        res = await _event_session.connect()
        if (
            isinstance(res, dict)
            and res.get("Success", False)
            and getattr(_event_session, "is_connected", True)
        ):
            self.handler._on_event_connection_state_change(True)
            _sync_event_session_trace(self.handler, True)
            if getattr(self.handler, "is_zigbee_address_family", False) is not True:
                self.handler._request_gateway_identity()
            LOGGER.debug(
                "%s Event session ready, command sessions can now start.",
                self.log_id,
            )
        elif isinstance(res, dict) and not res.get("Success", True):
            if res.get("Message") in ("password_error", "password_required", "negotiation_refused", "connection_refused"):
                LOGGER.error(
                    "%s Event session authentication or connection refused (%s). "
                    "Terminating event listener to prevent gateway lockout.",
                    self.log_id,
                    res.get("Message"),
                )
                self.handler._on_event_connection_state_change(False)
                _sync_event_session_trace(self.handler, False)
                if res.get("Message") in AUTH_REFUSALS:
                    self.handler._on_auth_refused(res.get("Message"), "event")
                return
        else:
            LOGGER.warning(
                "%s Initial event session was not established; reconnecting "
                "without allowing command sessions to start.",
                self.log_id,
            )
        self._update_event_watchdog(progress=True)

        was_reachable = True
        while not self._terminate_listener:
            was_connected_before = bool(getattr(self.handler, "is_connected", False))
            conns_before = int(getattr(self.handler, "event_connections", 0))
            was_open_before = bool(getattr(self.handler, "_event_trace_open", False))
            disc_before = int(getattr(self.handler, "_event_trace_disconnects", 0))
            message = await _event_session.get_next()
            self._update_event_watchdog(progress=True)
            last_error = getattr(_event_session, "last_error", None)
            if message is None and isinstance(last_error, OWNAuthError):
                # The reconnect inside get_next() was refused for the password. Calling
                # get_next() again would present it again (once per RECONNECT_PAUSE_FATAL,
                # for as long as Home Assistant runs), so the listener ends here.
                _sync_event_session_trace(self.handler, False)
                self.handler._on_auth_refused(last_error.reason, "event")
                return
            if message is None:
                reachable = session_is_open(_event_session)
                if not self._terminate_listener:
                    if not reachable:
                        _sync_event_session_trace(self.handler, False)
                    else:
                        # SerialEventAdapter always reports drops and reconnects via
                        # explicit on_state_change(False/True); a queued None sentinel
                        # popped after reconnect is stale, not an OWNd in-band recycle.
                        is_serial = (
                            getattr(self.handler, "is_serial_transport", False) is True
                        )
                        disc_now = int(
                            getattr(self.handler, "_event_trace_disconnects", 0)
                        )
                        if not is_serial and was_open_before and disc_now == disc_before:
                            _sync_event_session_trace(self.handler, False)
                        _sync_event_session_trace(self.handler, True)
                        if (
                            not is_serial
                            and was_connected_before
                            and bool(getattr(self.handler, "is_connected", False))
                            and int(getattr(self.handler, "event_connections", 0)) == conns_before
                        ):
                            self.handler._on_event_inband_reconnect()
                if reachable != was_reachable:
                    LOGGER.info(
                        "%s Event session %s.",
                        self.log_id,
                        "reconnected" if reachable else "lost; gateway not reachable, retrying",
                    )
                else:
                    LOGGER.debug(
                        "%s Event session reconnect cycle finished (%s).",
                        self.log_id,
                        "connected" if reachable else "gateway not reachable",
                    )
                was_reachable = reachable
                continue
            parsed_msg = message if isinstance(message, OWNMessage) else None
            if (recorder := trace_recorder_of(self.handler)) is not None:
                recorder.record_frame(
                    channel="event",
                    direction="rx",
                    raw=str(message),
                    parsed=parsed_msg,
                )
            if getattr(self.handler, "is_serial_transport", False) is not True:
                self.bus_monitor.record_frame(
                    direction="rx",
                    raw=str(message),
                    parsed=parsed_msg,
                )
            LOGGER.debug("%s Message received: `%s`", self.log_id, message)
            try:
                await self.handler._process_message(message)
            except Exception:
                LOGGER.exception("%s Failed to process `%s`.", self.log_id, message)
            pool = getattr(self.handler, "_command_pool", None)
            if isinstance(pool, CommandWorkerPool) and parsed_msg is not None:
                pool.consume_pending_command_echo(parsed_msg)

    def close(self) -> None:
        """Signal listener termination and unblock waiting workers."""
        self._terminate_listener = True
        self._event_session_ready.set()
        if self._event_watchdog is not None:
            # An expired timeout cannot be rescheduled; unload racing the stall lands here.
            if not self._event_watchdog.expired():
                self._event_watchdog.reschedule(None)
            self._event_watchdog = None


_COVER_FRAME = re.compile(r"^\*(?P<who>#?2)\*(?P<a>[^*]+)(?:\*(?P<b>[^*]+))?(?:\*[^*]+)*##$")
_COVER_AREAS = frozenset({"00", "100", *"123456789"})


def _cover_frame_parts(message: Any) -> tuple[str, str] | None:
    """Return ``(what, where)`` of a WHO 2 write, or ``None`` for anything else.

    Covers ``*2*<WHAT>*<WHERE>##`` and dimension writes ``*#2*<WHERE>*#<DIM>*<V>##``;
    status and dimension requests carry no motion and are not cover frames.
    """
    match = _COVER_FRAME.match(str(message))
    if match is None:
        return None
    if match["who"] == "#2":
        # *#2*<WHERE>*#<DIM>*<VALUE>##: only a write (``*#`` dimension) moves the motor.
        raw = str(message)
        return ("#dim", match["a"]) if "*#" in raw[len("*#2*") :] else None
    if match["b"] is None:
        return None
    return match["a"], match["b"]


def _cover_where(message: Any) -> str | None:
    """The WHERE a WHO 2 motion frame addresses, or ``None`` if it is not one."""
    parts = _cover_frame_parts(message)
    return parts[1] if parts else None


def _is_cover_stop(message: Any) -> bool:
    """Whether ``message`` is a WHO 2 stop: ``*2*0*<WHERE>##`` or advanced ``*2*10#...*<WHERE>##``."""
    parts = _cover_frame_parts(message)
    return parts is not None and (parts[0] == "0" or parts[0] == "10" or parts[0].startswith("10#"))


def _split_where(where: str) -> tuple[str, str | None]:
    """Split ``11#4#02`` into ``("11", "2")``; an address on the main bus has no interface."""
    if "#4#" not in where:
        return where, None
    base, _, interface = where.rpartition("#4#")
    norm_if = (interface.lstrip("0") or "0") if interface.isdigit() else interface
    return base, norm_if


def _same_cover_where(first: str, second: str) -> bool:
    """Whether two WHO 2 WHEREs may address the same cover, for the overlap check only.

    Besides the same address on the same bus, two numbers with the same value count
    as one (``02`` and ``2``, ``0011`` and ``11``). They are different addresses:
    the WHO 2 WHERE table lists the areas (``2`` is area 2) and the four-digit point
    spelling (A=00 with PL 01-15, ``0002``; Encyclopedia
    ``who-2-automation/addressing.md``: leading zeroes are significant). The
    two-character spelling of such a point (``02``) is not in that table: a
    MyHomeServer1 local room keypad sends ``*2*2*02##`` at its actuator's point
    address (``tests/fixtures/traces/issue_445/README.md:43``). An F453 capture has
    ``*2*0*2##`` followed by the stops of ``21``..``25``
    (``tests/fixtures/traces/discussion_856``). Treating them as
    overlapping only costs a wait (``_wheres_overlap``); it must not decide which
    queued frame a cancel drops (``_PriorityQueueStorage.drop_superseded``).
    """
    if first == second:
        return True
    base_a, if_a = _split_where(first)
    base_b, if_b = _split_where(second)
    return if_a == if_b and (
        base_a == base_b
        or (
            base_a not in ("0", "00")
            and base_b not in ("0", "00")
            and base_a.isdigit()
            and base_b.isdigit()
            and int(base_a) == int(base_b)
        )
    )


def _wheres_overlap(first: str, second: str) -> bool:
    """Whether two WHO 2 WHEREs can move the same actuator (conservative: unknown means overlap).

    A group's membership lives in the actuators and is never seen on the bus, so a
    group overlaps every address on a compatible bus.
    """
    if _same_cover_where(first, second):
        return True
    base_a, if_a = _split_where(first)
    base_b, if_b = _split_where(second)
    compatible = if_a is None or if_b is None or if_a == if_b
    zb_a = parse_zigbee_where(base_a, address_family="zigbee") if if_a is None else None
    zb_b = parse_zigbee_where(base_b, address_family="zigbee") if if_b is None else None
    if (
        zb_a is not None
        and zb_b is not None
        and zb_a[0] != "0"
        and zb_a[0] == zb_b[0]
        and "00" in (zb_a[1], zb_b[1])
    ):
        return True

    def _is_scope(base: str) -> bool:
        return (
            base == "0"
            or base in _COVER_AREAS
            or base.startswith("#")
            or ZIGBEE_BROADCAST_WHERE_RE.fullmatch(base) is not None
        )

    for scope, scope_if, other, other_if in ((base_a, if_a, base_b, if_b), (base_b, if_b, base_a, if_a)):
        if not _is_scope(scope):
            continue
        zb_bcast = ZIGBEE_BROADCAST_WHERE_RE.fullmatch(scope)
        if zb_bcast is not None:
            if scope_if is None and other_if is None and is_zigbee_where(other, address_family="zigbee"):
                bcast_unit = zb_bcast.group(1)
                if bcast_unit in (None, "00"):
                    return True
                other_zb = parse_zigbee_where(other, address_family="zigbee")
                if (
                    other in ("0#9", "0#00#9")
                    or other.startswith("#")
                    or other.endswith(f"{bcast_unit}#9")
                    or (other_zb is not None and other_zb[1] == "00")
                ):
                    return True
            continue
        if scope == "0":
            if scope_if is None or scope_if == other_if:
                return True
        elif scope.startswith("#"):
            if compatible:
                return True
        elif scope_if == other_if and (other == scope or area_of_where(other) == scope):
            return True
    return False


_TIER_COMMANDS = 0
_TIER_FADE_STEPS = 1
_TIER_STATUS = 2
_TIER_OTHERS = 3

_FRAME_TARGET_RE = re.compile(
    r"^\*(?:#(?P<dim_who>\d+)\*(?P<dim_where>[^*]+)(?:\*.*)?|(?P<act_who>\d+)\*[^*]+\*(?P<act_where>[^*]+))##$"
)


def _is_withdrawn(item: Any) -> bool:
    """Return True when a queued envelope's delivery future has already been cancelled."""
    if not isinstance(item, dict):
        return False
    written = item.get("written")
    return isinstance(written, asyncio.Future) and written.cancelled()


def _classify_tier(item: Any) -> int:
    """Classify item into priority tier: 0 (commands), 1 (fade steps), 2 (status), 3 (others/sentinels).

    Expected envelope dictionaries are produced by CommandWorkerPool._enqueue:
    {
        "message": OWNCommand,
        "is_status_request": bool,
        "is_fade_step": bool (optional),
        "is_cancel": bool (optional),
        "written": asyncio.Future[float],
    }
    """
    if isinstance(item, dict):
        if item.get("tier_override") == _TIER_OTHERS:
            return _TIER_OTHERS
        if item.get("is_status_request", False):
            return _TIER_STATUS
        if item.get("is_fade_step", False):
            return _TIER_FADE_STEPS
        if "message" in item or "is_status_request" in item:
            return _TIER_COMMANDS
    return _TIER_OTHERS


def _normalize_target_where(who: int, raw_where: str) -> str:
    """Canonicalize a target WHERE string across OpenWebNet subsystems.

    Normalizes leading zeros on non-APL numeric addresses via ``normalize_where``,
    canonicalizes local bus interface suffixes (``#4#2`` -> ``#4#02``), strips
    leading zeros on group numbers (``#03`` -> ``#3``), and for WHO 1 / 2 writes the
    area-zero point spelling ``0009`` as ``09`` (``canonical_point_spelling``).
    """
    where_s = str(raw_where).strip()
    if not where_s:
        return ""
    if who != 22 and "#4#" in where_s:
        base, _, iface = where_s.rpartition("#4#")
        norm_iface = (iface.lstrip("0") or "0").zfill(2) if iface.isdigit() else iface
        suffix = f"#4#{norm_iface}"
    else:
        base = where_s
        suffix = ""

    norm_base = normalize_where(base)
    if who in (1, 2) and not (not suffix and is_zigbee_where(norm_base, address_family="zigbee")):
        norm_base = canonical_point_spelling(norm_base)
    if norm_base.startswith("#") and norm_base[1:].isdigit():
        norm_base = "#" + (norm_base[1:].lstrip("0") or "0")
    elif who not in (1, 2) and norm_base.isdigit() and norm_base not in ("0", "00", "100"):
        norm_base = str(int(norm_base))
    return f"{norm_base}{suffix}"


def _extract_target_key(item: Any) -> tuple[int, str] | None:
    """Extract a canonical (who, where) target key from an envelope dict."""
    if not isinstance(item, dict):
        return None
    target = item.get("target")
    if isinstance(target, tuple) and len(target) == 2:
        who_i = int(target[0])
        norm_w = _normalize_target_where(who_i, str(target[1]))
        return (who_i, norm_w) if norm_w else None
    msg = item.get("message")
    if msg is None:
        return None
    who = getattr(msg, "who", None)
    where = getattr(msg, "where", None)
    if who is not None and where is not None:
        wp = where_param(msg)
        raw_where = f"{where}#{'#'.join(str(p) for p in wp)}" if wp else str(where)
        who_i = int(who)
        norm_w = _normalize_target_where(who_i, raw_where)
        if norm_w:
            return (who_i, norm_w)
    raw = str(msg).strip()
    m = _FRAME_TARGET_RE.match(raw)
    if m:
        if m.group("dim_who") is not None:
            who_i = int(m.group("dim_who"))
            norm_w = _normalize_target_where(who_i, m.group("dim_where"))
        else:
            who_i = int(m.group("act_who"))
            norm_w = _normalize_target_where(who_i, m.group("act_where"))
        if norm_w:
            return (who_i, norm_w)
    return None


def _same_target(first: tuple[int, str], second: tuple[int, str]) -> bool:
    """Return True if two target keys may be one target (lenient for WHO 2, see ``_same_cover_where``).

    Used to release an in-flight lock. What a new frame supersedes is decided on
    the exact key instead (``_PriorityQueueStorage.drop_superseded``).
    """
    if first[0] != second[0]:
        return False
    if first[1] == second[1]:
        return True
    if first[0] == 2:
        return _same_cover_where(first[1], second[1])
    return False


def _targets_overlap(first: tuple[int, str], second: tuple[int, str]) -> bool:
    """Return True if two target keys overlap for in-flight worker serialization."""
    if first[0] != second[0]:
        return False
    if first[1] == second[1]:
        return True
    if first[0] == 2:
        return _wheres_overlap(first[1], second[1])
    if first[0] == 22:
        # WHO=22 audio commands share a single F441/F441M matrix and bt_multi daemon:
        # 2-frame routes (*22*0#4#<env>*6## -> *22*1#4#<env>*2#<S>##) and wake+route
        # sequences must leave strictly in FIFO order across multi-worker gateways.
        return True
    return False


def _is_cancel_item(item: Any) -> bool:
    """Return True if an envelope dict represents a cancellation or WHO=2 stop command."""
    if not isinstance(item, dict) or item.get("is_status_request", False):
        return False
    if "is_cancel" in item:
        return bool(item["is_cancel"])
    msg = item.get("message")
    return msg is not None and _is_cover_stop(msg)


def _parsed_item_message(item: Any, gateway: Any = None) -> OWNMessage | None:
    """Return parsed OWNMessage for an envelope dict, or None."""
    msg = item.get("message") if isinstance(item, dict) else None
    if isinstance(msg, OWNMessage):
        return msg
    return OWNMessage.parse(str(msg), gateway=gateway) if msg is not None else None


def _is_status_report_item(item: Any) -> bool:
    """Return True if envelope dict carries a state/dimension report rather than a read query."""
    parsed = _parsed_item_message(item)
    return bool(
        parsed is not None
        and not parsed.is_status_request
        and not parsed.is_dimension_request
    )


def _has_matching_dimension_reply(
    request_msg: Any,
    responses: Any,
    *,
    profile: Any = None,
) -> bool:
    """Return True if ``responses`` contains a dimension reply matching ``request_msg`` (#1158)."""
    if not responses or not isinstance(responses, list):
        return False
    req_parsed = (
        request_msg
        if isinstance(request_msg, OWNMessage)
        else OWNMessage.parse(str(request_msg), gateway=profile)
        if isinstance(request_msg, str)
        else request_msg
    )
    if req_parsed is None or getattr(req_parsed, "is_dimension_request", False) is not True:
        return False
    req_who = getattr(req_parsed, "who", None)
    req_dim = getattr(req_parsed, "dimension", None)
    if req_who is None or req_dim is None:
        return False
    req_target = _extract_target_key({"message": req_parsed})
    valid_req_iface, req_iface = bus_interface_from_message(req_parsed)
    for resp in responses:
        parsed = (
            resp
            if isinstance(resp, OWNMessage)
            else OWNMessage.parse(str(resp), gateway=profile)
            if isinstance(resp, str)
            else resp
        )
        if (
            parsed is None
            or getattr(parsed, "is_valid", True) is False
            or getattr(parsed, "is_dimension_request", False) is True
            or getattr(parsed, "is_status_request", False) is True
            or getattr(parsed, "is_dimension_writing", False) is True
        ):
            continue
        if (
            getattr(parsed, "who", None) != req_who
            or getattr(parsed, "dimension", None) != req_dim
        ):
            continue
        if message_is_broadcast_where(parsed):
            valid_resp_iface, resp_iface = bus_interface_from_message(parsed)
            if (
                valid_req_iface
                and valid_resp_iface
                and (resp_iface is None or resp_iface == req_iface)
            ):
                return True
            continue
        if req_target is not None and _extract_target_key({"message": parsed}) == req_target:
            return True
    return False


def _is_matching_anonymous_who1_dim_reply(
    request_msg: Any,
    resp: Any,
    *,
    profile: Any = None,
) -> bool:
    """Return True if ``resp`` is an anonymous WHERE=0/00/00#4#IF WHO 1 DIM 5/6/7 reply for ``request_msg``."""
    if not isinstance(resp, OWNMessage):
        return False
    req_parsed = (
        request_msg
        if isinstance(request_msg, OWNMessage)
        else OWNMessage.parse(str(request_msg), gateway=profile)
        if isinstance(request_msg, str)
        else request_msg
    )
    if (
        req_parsed is None
        or getattr(req_parsed, "is_dimension_request", False) is not True
        or getattr(req_parsed, "who", None) != 1
        or getattr(req_parsed, "dimension", None) not in _ANONYMOUS_REPLY_WHO1_DIMS
    ):
        return False
    if (
        getattr(resp, "is_valid", True) is False
        or getattr(resp, "is_dimension_request", False) is True
        or getattr(resp, "is_status_request", False) is True
        or getattr(resp, "is_dimension_writing", False) is True
        or getattr(resp, "who", None) != 1
        or getattr(resp, "dimension", None) != getattr(req_parsed, "dimension", None)
        or not message_is_broadcast_where(resp)
    ):
        return False
    valid_req_iface, req_iface = bus_interface_from_message(req_parsed)
    valid_resp_iface, resp_iface = bus_interface_from_message(resp)
    return (
        valid_req_iface
        and valid_resp_iface
        and (resp_iface is None or resp_iface == req_iface)
    )


_WHO4_QUERY_RE = re.compile(r"^\*#4\*(?P<where>[^#*]+(?:#[^#*]+)*)(?:\*(?P<dim>\d+))?##$")
_WHO4_REPLY_RE = re.compile(
    r"^\*(?:#4\*(?P<dim_where>[^*]+)\*.*|4\*[^*]+\*(?P<act_where>[^*]+))##$"
)


def _who4_zone_token(where_field: str) -> str | None:
    """Return the zone ``'1'..'99'`` or the probe ``'100'..'900'`` of a WHO 4 WHERE field, or None.

    A probe is a bare number, as in ``validate.py``: an external probe ``N00`` (``100``..``900``)
    or a probe ``PZZ`` (``101``..``899``). ``12#1`` is actuator 1 of zone 12.
    """
    if "#4#" in where_field:
        where_field, _, _ = where_field.rpartition("#4#")
    if where_field.isdigit() and 100 <= int(where_field) <= 900:
        return str(int(where_field))
    base = where_field.removeprefix("#").split("#", 1)[0]
    if base.isdigit() and 1 <= int(base) <= 99:
        return str(int(base))
    return None


def _mismatched_who4_reply_zones(request_msg: Any, collected: Any) -> set[str] | None:
    """Return foreign zone IDs when a WHO 4 zone query collects only another zone's replies (#886).

    On multi-session gateways whose internal SCS bus-request FIFO overflows or times out
    (MyHomeServer1 3.87.13 in #886), a closed session's delayed bus replies + ``*#*1##``
    can flush onto the next open command session. Only point-to-point WHO 4 reads for a
    concrete zone ``1..99`` or probe ``100..900`` are checked, and only when at least one
    zone-bearing WHO 4 frame was collected and zero frames match the queried zone or probe.

    A frame about a probe carries the probe's WHERE in every capture (``*#4*303*0*0232##``
    on a physical F455 plant in issue_932, ``*#4*105*15*0*0000*0000##`` on an MH201 3.3.6
    in issue_466, ``*#4*100*15*1*0200*0001##`` in #264), so the read of a probe is checked
    like the read of a zone.
    """
    if not collected or not isinstance(collected, list):
        return None
    m_req = _WHO4_QUERY_RE.match(str(request_msg).strip())
    if m_req is None:
        return None
    req_zone = _who4_zone_token(m_req.group("where"))
    if req_zone is None:
        return None
    reply_zones: set[str] = set()
    for resp in collected:
        m_resp = _WHO4_REPLY_RE.match(str(resp).strip())
        if m_resp is None:
            continue
        raw_where = m_resp.group("dim_where") or m_resp.group("act_where") or ""
        resp_zone = _who4_zone_token(raw_where)
        if resp_zone is not None:
            reply_zones.add(resp_zone)
    if reply_zones and req_zone not in reply_zones:
        return reply_zones
    return None


class _PriorityQueueStorage:
    """Multi-tier FIFO storage backing FrameScheduler.

    Implements the sequence and deque interface expected by queue inspection
    code and unit tests (e.g. list(handler.send_buffer._queue)).
    """

    def __init__(self) -> None:
        """Initialize empty priority tiers."""
        self._commands: collections.deque[Any] = collections.deque()
        self._fade_steps: collections.deque[Any] = collections.deque()
        self._status: collections.deque[Any] = collections.deque()
        self._others: collections.deque[Any] = collections.deque()

    def __len__(self) -> int:
        """Return total number of items across all tiers."""
        return (
            len(self._commands)
            + len(self._fade_steps)
            + len(self._status)
            + len(self._others)
        )

    def __bool__(self) -> bool:
        """Return True if any tier has items."""
        return bool(self._commands or self._fade_steps or self._status or self._others)

    def __iter__(self) -> Iterator[Any]:
        """Iterate in priority order: commands, fade_steps, status, others."""
        return itertools.chain(
            self._commands,
            self._fade_steps,
            self._status,
            self._others,
        )

    def __reversed__(self) -> Iterator[Any]:
        """Iterate in reverse priority order."""
        return itertools.chain(
            reversed(self._others),
            reversed(self._status),
            reversed(self._fade_steps),
            reversed(self._commands),
        )

    def __repr__(self) -> str:
        """Return string representation of priority tiers."""
        return (
            f"_PriorityQueueStorage(commands={list(self._commands)!r}, "
            f"fade_steps={list(self._fade_steps)!r}, "
            f"status={list(self._status)!r}, others={list(self._others)!r})"
        )

    def __eq__(self, other: object) -> bool:
        """Return True if other has identical items in the same priority order."""
        if isinstance(other, _PriorityQueueStorage):
            return (
                self._commands == other._commands
                and self._fade_steps == other._fade_steps
                and self._status == other._status
                and self._others == other._others
            )
        if isinstance(other, (collections.deque, list)):
            return list(self) == list(other)
        return False

    def __contains__(self, item: Any) -> bool:
        """Return True if item exists in any tier."""
        return (
            item in self._commands
            or item in self._fade_steps
            or item in self._status
            or item in self._others
        )

    def __getitem__(self, index: int | slice) -> Any:
        """Get item by index or slice in priority order."""
        if isinstance(index, slice):
            return list(self)[index]
        if not isinstance(index, int):
            raise TypeError(f"queue indices must be integers or slices, not {type(index).__name__}")
        total = len(self)
        if index < 0:
            index += total
        if index < 0 or index >= total:
            raise IndexError("queue index out of range")
        if index < len(self._commands):
            return self._commands[index]
        index -= len(self._commands)
        if index < len(self._fade_steps):
            return self._fade_steps[index]
        index -= len(self._fade_steps)
        if index < len(self._status):
            return self._status[index]
        index -= len(self._status)
        return self._others[index]

    def append(self, item: Any) -> None:
        """Append item to its corresponding priority tier.

        A WHO 2 stop is the exception inside the command tier (#645): it goes behind
        the contiguous run of stops at the head, behind any queued cover frame whose
        WHERE overlaps its own, or to the front when none does, so it never overtakes
        a frame it has to stop while allowing unrelated stops to jump ahead.
        """
        tier = _classify_tier(item)
        if tier == _TIER_COMMANDS:
            self._commands.insert(self._stop_position(item), item)
        elif tier == _TIER_FADE_STEPS:
            self._fade_steps.append(item)
        elif tier == _TIER_STATUS:
            self._status.append(item)
        else:
            self._others.append(item)

    def _stop_position(self, item: Any) -> int:
        """Index in the command tier for ``item``: its end, or earlier for a cover stop.

        Stops preserve FIFO with the run of stops at the head of the command tier,
        while ensuring a stop never overtakes earlier queued frames whose WHERE
        overlaps its own (including earlier stops for the same cover or overlapping
        scopes). Stops for unrelated covers can overtake non-overlapping frames even
        when earlier stops are queued deeper behind motion (#645).
        """
        end = len(self._commands)
        if not isinstance(item, dict) or not _is_cover_stop(item.get("message")):
            return end
        # ``_is_cover_stop`` guarantees a parsed frame, hence a WHERE.
        stop_where = str(_cover_where(item["message"]))
        head_run_end = 0
        while head_run_end < end:
            queued = self._commands[head_run_end]
            msg = queued.get("message") if isinstance(queued, dict) else None
            if not _is_cover_stop(msg):
                break
            head_run_end += 1
        overlap_pos = 0
        for index, queued in enumerate(self._commands):
            if _is_withdrawn(queued):
                continue
            msg = queued.get("message") if isinstance(queued, dict) else None
            queued_where = _cover_where(msg)
            if queued_where is not None and _wheres_overlap(stop_where, queued_where):
                overlap_pos = max(overlap_pos, index + 1)
        return max(overlap_pos, head_run_end)

    def appendleft(self, item: Any) -> None:
        """Append item to the head of its corresponding priority tier."""
        tier = _classify_tier(item)
        if tier == _TIER_COMMANDS:
            self._commands.appendleft(item)
        elif tier == _TIER_FADE_STEPS:
            self._fade_steps.appendleft(item)
        elif tier == _TIER_STATUS:
            self._status.appendleft(item)
        else:
            self._others.appendleft(item)

    def extend(self, iterable: Iterable[Any]) -> None:
        """Extend storage by appending elements from the iterable."""
        for item in iterable:
            self.append(item)

    def extendleft(self, iterable: Iterable[Any]) -> None:
        """Extend storage by prepending elements from the iterable."""
        for item in iterable:
            self.appendleft(item)

    def popleft(self) -> Any:
        """Pop and return the highest priority item."""
        if self._commands:
            return self._commands.popleft()
        if self._fade_steps:
            return self._fade_steps.popleft()
        if self._status:
            return self._status.popleft()
        if self._others:
            return self._others.popleft()
        raise IndexError("pop from an empty priority queue")

    def _find_eligible(
        self,
        in_flight_targets: set[tuple[int, str]],
        *,
        allow_status: bool = True,
    ) -> tuple[collections.deque[Any], int] | None:
        """Locate the highest priority item a worker may take now, as ``(tier, index)``.

        An item waits while its target overlaps one being written by another worker.
        It also waits while it overlaps an item queued ahead of it that is itself
        waiting, so frames that can reach the same actuator leave in queue order.
        Overlap is not transitive for WHO 2 (point ``11`` overlaps area ``1``, area
        ``1`` overlaps point ``12``, ``11`` and ``12`` do not overlap): with
        ``*2*1*11##`` in flight and ``[*2*1*1##, *2*0*12##]`` queued, checking the
        in-flight set alone handed the stop for 12 to the second worker ahead of the
        area frame it was queued behind, and the bus got stop 12, then area 1 up.
        That is the #645 rule ("a stop never overtakes an unwritten frame for a
        cover it stops") across workers, as the #694 review asked ("wait only for
        overlapping frames with an earlier ticket").
        A frame its caller withdrew (cancelled ``written`` future) is handed out at
        once, for the worker to discard, and holds nothing back.
        """
        tiers = (
            (self._commands, self._fade_steps, self._status, self._others)
            if allow_status
            else (self._commands, self._fade_steps, self._others)
        )
        waiting: list[tuple[int, str]] = []
        for q in tiers:
            for idx, item in enumerate(q):
                if not in_flight_targets:
                    return q, idx
                if _is_withdrawn(item):
                    return q, idx
                target = _extract_target_key(item)
                if target is None:
                    return q, idx
                if any(
                    _targets_overlap(target, held)
                    for held in itertools.chain(in_flight_targets, waiting)
                ):
                    waiting.append(target)
                    continue
                return q, idx
        return None

    def pop_eligible(
        self,
        in_flight_targets: set[tuple[int, str]],
        *,
        allow_status: bool = True,
    ) -> Any:
        """Pop and return the highest priority item eligible under target and status gates."""
        if not in_flight_targets and allow_status:
            return self.popleft()
        found = self._find_eligible(in_flight_targets, allow_status=allow_status)
        if found is None:
            raise IndexError("no eligible item in priority queue")
        q, idx = found
        item = q[idx]
        del q[idx]
        return item

    def has_eligible(
        self,
        in_flight_targets: set[tuple[int, str]],
        *,
        allow_status: bool = True,
    ) -> bool:
        """Return True if at least one queued item is eligible under target and status gates."""
        if not in_flight_targets and allow_status:
            return bool(self)
        return self._find_eligible(in_flight_targets, allow_status=allow_status) is not None

    def drop_superseded(self, new_item: Any) -> list[dict[str, Any]]:
        """Drop queued frames superseded by new_item for the same physical (who, where) target."""
        target = _extract_target_key(new_item)
        if target is None or not isinstance(new_item, dict):
            return []
        tier = _classify_tier(new_item)
        dropped: list[dict[str, Any]] = []
        # The same target is the same canonical key (``_extract_target_key``: interface
        # ``#4#2`` / ``#4#02`` and group ``#03`` / ``#3`` are already one spelling there).
        # A WHERE that merely has the same number is another address: a cancel for point
        # ``05`` used to drop a queued command for area ``5``, and one for ``0011`` a
        # command for ``11``, and their callers got a cancelled write. The one alias is
        # the area-zero point spelling (``0009`` is ``09``, ``_normalize_target_where``).
        if tier in (_TIER_COMMANDS, _TIER_FADE_STEPS) and self._fade_steps:
            kept_fades: collections.deque[Any] = collections.deque()
            for existing in self._fade_steps:
                existing_target = _extract_target_key(existing)
                if (
                    existing_target is not None
                    and existing_target == target
                    and isinstance(existing, dict)
                ):
                    dropped.append(existing)
                else:
                    kept_fades.append(existing)
            self._fade_steps = kept_fades
        if _is_cancel_item(new_item) and self._commands:
            kept_cmds: collections.deque[Any] = collections.deque()
            for existing in self._commands:
                existing_target = _extract_target_key(existing)
                if (
                    existing_target is not None
                    and existing_target == target
                    and isinstance(existing, dict)
                    and not _is_cancel_item(existing)
                ):
                    dropped.append(existing)
                else:
                    kept_cmds.append(existing)
            self._commands = kept_cmds
        if self._status and (
            tier in (_TIER_COMMANDS, _TIER_FADE_STEPS)
            or (tier == _TIER_STATUS and _is_status_report_item(new_item))
        ):
            new_parsed = _parsed_item_message(new_item)
            new_dim = getattr(new_parsed, "dimension", None)
            new_what = getattr(new_parsed, "_what", getattr(new_parsed, "what", None))
            drop_all_reports = tier in (_TIER_COMMANDS, _TIER_FADE_STEPS) or new_what == 0
            kept_status: collections.deque[Any] = collections.deque()
            for existing in self._status:
                existing_target = _extract_target_key(existing)
                if (
                    existing_target is not None
                    and existing_target == target
                    and isinstance(existing, dict)
                    and _is_status_report_item(existing)
                    and (
                        drop_all_reports
                        or getattr(_parsed_item_message(existing), "dimension", None)
                        == new_dim
                    )
                ):
                    dropped.append(existing)
                else:
                    kept_status.append(existing)
            self._status = kept_status
        return dropped

    def pop(self) -> Any:
        """Pop and return the lowest priority item from the tail."""
        if self._others:
            return self._others.pop()
        if self._status:
            return self._status.pop()
        if self._fade_steps:
            return self._fade_steps.pop()
        if self._commands:
            return self._commands.pop()
        raise IndexError("pop from an empty priority queue")

    def remove(self, value: Any) -> None:
        """Remove first occurrence of value."""
        tier = _classify_tier(value)
        if tier == _TIER_COMMANDS:
            tiers = (self._commands, self._fade_steps, self._status, self._others)
        elif tier == _TIER_FADE_STEPS:
            tiers = (self._fade_steps, self._commands, self._status, self._others)
        elif tier == _TIER_STATUS:
            tiers = (self._status, self._commands, self._fade_steps, self._others)
        else:
            tiers = (self._others, self._commands, self._fade_steps, self._status)
        for q in tiers:
            try:
                q.remove(value)
                return
            except ValueError:
                pass
        raise ValueError(f"{value!r} not in priority queue")

    def clear(self) -> None:
        """Clear all priority tiers."""
        self._commands.clear()
        self._fade_steps.clear()
        self._status.clear()
        self._others.clear()

    def copy(self) -> _PriorityQueueStorage:
        """Return shallow copy of storage."""
        new_storage = _PriorityQueueStorage()
        new_storage._commands = self._commands.copy()
        new_storage._fade_steps = self._fade_steps.copy()
        new_storage._status = self._status.copy()
        new_storage._others = self._others.copy()
        return new_storage

    def count(self, value: Any) -> int:
        """Return total occurrences of value across all tiers."""
        return (
            self._commands.count(value)
            + self._fade_steps.count(value)
            + self._status.count(value)
            + self._others.count(value)
        )

    def index(self, value: Any, start: int = 0, stop: int | None = None) -> int:
        """Return first index of value."""
        items = list(self)
        if stop is None:
            return items.index(value, start)
        return items.index(value, start, stop)


class FrameScheduler:
    """Standalone multi-tier frame scheduler with per-target worker serialization.

    Replaces the CPython-coupled ``asyncio.Queue`` subclass while providing a
    drop-in queue interface plus per-target ``(who, where)`` in-flight locking
    (including WHO=2 cover WHERE overlap rules) and stale-frame superseding
    across concurrent command workers.

    Command workers MUST dequeue via :meth:`acquire_next` / :meth:`acquire_nowait`
    and release via :meth:`complete_task` to enforce per-target serialization.
    Plain :meth:`get` and :meth:`get_nowait` remain lock-free for backwards-compatible
    queue inspection and shutdown draining.
    """

    def __init__(self, maxsize: int = 0, *, max_in_flight_status: int = 1) -> None:
        """Initialize the scheduler storage, waiter queues, and target/status locks."""
        self._maxsize = maxsize
        self._max_in_flight_status = max(1, int(max_in_flight_status))
        self._queue = _PriorityQueueStorage()
        self._getters: collections.deque[asyncio.Future[None]] = collections.deque()
        self._putters: collections.deque[asyncio.Future[None]] = collections.deque()
        self._unfinished_tasks = 0
        self._finished = asyncio.Event()
        self._finished.set()
        self._is_shutdown = False
        self._in_flight_targets: set[tuple[int, str]] = set()
        self._in_flight_status = 0
        self._status_resume_at = 0.0
        self._status_resume_handle: asyncio.TimerHandle | None = None
        self._status_echo_guard_at = 0.0
        self._status_echo_guard_handle: asyncio.TimerHandle | None = None

    @property
    def maxsize(self) -> int:
        """Number of items allowed in the queue."""
        return self._maxsize

    def qsize(self) -> int:
        """Number of items in the queue."""
        return len(self._queue)

    def empty(self) -> bool:
        """Return True if the queue is empty, False otherwise."""
        return not self._queue

    def full(self) -> bool:
        """Return True if there are maxsize items in the queue."""
        if self._maxsize <= 0:
            return False
        return self.qsize() >= self._maxsize

    @property
    def command_qsize(self) -> int:
        """Return the number of queued user commands."""
        return len(self._queue._commands)

    def has_tier0_commands(self) -> bool:
        """Return True when Tier 0 user commands are queued."""
        return bool(self._queue._commands)

    @property
    def fade_qsize(self) -> int:
        """Return the number of queued software fade steps."""
        return len(self._queue._fade_steps)

    @property
    def status_qsize(self) -> int:
        """Return the number of queued status requests."""
        return len(self._queue._status)

    @property
    def other_qsize(self) -> int:
        """Return the number of queued sentinels and unclassified items."""
        return len(self._queue._others)

    @property
    def in_flight_targets(self) -> frozenset[tuple[int, str]]:
        """Return the set of (who, where) targets currently executing on a worker."""
        return frozenset(self._in_flight_targets)

    @property
    def in_flight_status(self) -> int:
        """Return the number of status requests currently executing on workers."""
        return self._in_flight_status

    @property
    def status_paused(self) -> bool:
        """Return True while status requests are held back after a gateway timeout/desync."""
        return self._status_resume_at > time.monotonic()

    @property
    def status_echo_guarded(self) -> bool:
        """Return True while status requests are briefly held for a pending command-session echo."""
        return self._status_echo_guard_at > time.monotonic()

    @property
    def is_shutdown(self) -> bool:
        """Return True once shutdown() has been called on the scheduler."""
        return self._is_shutdown

    @property
    def _allow_status(self) -> bool:
        """Whether a worker may dequeue another status-tier item right now."""
        return (
            self._in_flight_status < self._max_in_flight_status
            and not self.status_paused
            and not self.status_echo_guarded
        )

    def pause_status(self, duration: float) -> None:
        """Hold back ``_TIER_STATUS`` items for ``duration`` seconds without blocking commands."""
        if duration <= 0 or self._is_shutdown:
            return
        resume_at = time.monotonic() + duration
        if resume_at <= self._status_resume_at and self._status_resume_handle is not None:
            return
        if self._status_resume_handle is not None:
            self._status_resume_handle.cancel()
        self._status_resume_at = resume_at
        self._status_resume_handle = asyncio.get_running_loop().call_later(
            duration, self._on_status_resume
        )

    def guard_status_echo(self, duration: float) -> None:
        """Briefly hold ``_TIER_STATUS`` while awaiting a potential event-session echo (#1158)."""
        if duration <= 0 or self._is_shutdown:
            return
        guard_until = time.monotonic() + duration
        if (
            guard_until <= self._status_echo_guard_at
            and self._status_echo_guard_handle is not None
        ):
            return
        if self._status_echo_guard_handle is not None:
            self._status_echo_guard_handle.cancel()
        self._status_echo_guard_at = guard_until
        self._status_echo_guard_handle = asyncio.get_running_loop().call_later(
            duration, self._on_status_echo_guard_resume
        )

    def clear_status_echo_guard(self) -> None:
        """Cancel any active command-to-event status echo guard timer."""
        if self._status_echo_guard_handle is not None:
            self._status_echo_guard_handle.cancel()
            self._status_echo_guard_handle = None
        self._status_echo_guard_at = 0.0

    def clear_status_pause(self) -> None:
        """Cancel any active status-tier cool-down or echo-guard timer."""
        if self._status_resume_handle is not None:
            self._status_resume_handle.cancel()
            self._status_resume_handle = None
        self._status_resume_at = 0.0
        self.clear_status_echo_guard()

    def resume_status_now(self) -> None:
        """Cancel any active status-tier cool-down timer and immediately wake eligible status waiters."""
        self.clear_status_pause()
        if self._queue.has_eligible(self._in_flight_targets, allow_status=self._allow_status):
            self._wakeup_all_getters()

    def _on_status_resume(self) -> None:
        """Re-enable status-tier dequeuing once the cool-down expires."""
        self._status_resume_handle = None
        self._status_resume_at = 0.0
        if self._queue.has_eligible(self._in_flight_targets, allow_status=self._allow_status):
            self._wakeup_all_getters()

    def _on_status_echo_guard_resume(self) -> None:
        """Re-enable status-tier dequeuing once the command-echo guard expires."""
        self._status_echo_guard_handle = None
        self._status_echo_guard_at = 0.0
        if self._queue.has_eligible(self._in_flight_targets, allow_status=self._allow_status):
            self._wakeup_all_getters()

    def _wakeup_next(self, waiters: collections.deque[asyncio.Future[Any]]) -> None:
        """Wake up the next waiter that is not cancelled."""
        while waiters:
            waiter = waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                break

    def _wakeup_all_getters(self) -> None:
        """Wake up all waiting getters when target locks or items change."""
        while self._getters:
            waiter = self._getters.popleft()
            if not waiter.done():
                waiter.set_result(None)

    def _drop_superseded_and_cancel(self, item: Any) -> bool:
        """Drop superseded queued frames for the same target and cancel their futures."""
        dropped = self._queue.drop_superseded(item)
        for old_item in dropped:
            _cancel_written(old_item, not_written=True)
            if self._unfinished_tasks > 0:
                self._unfinished_tasks -= 1
                if self._unfinished_tasks == 0:
                    self._finished.set()
        if dropped and self._getters:
            self._wakeup_all_getters()
        return bool(dropped)

    def put_nowait(self, item: Any) -> None:
        """Put an item into the queue without blocking."""
        if self._is_shutdown:
            raise getattr(asyncio, "QueueShutDown", Exception)
        self._drop_superseded_and_cancel(item)
        if self.full():
            raise asyncio.QueueFull
        self._queue.append(item)
        self._unfinished_tasks += 1
        self._finished.clear()
        if isinstance(item, dict):
            written = item.get("written")
            if isinstance(written, asyncio.Future) and not written.done():
                written.add_done_callback(self._on_written_done)
        self._wakeup_next(self._getters)
        if not self.full():
            self._wakeup_next(self._putters)

    def _on_written_done(self, written: asyncio.Future[Any]) -> None:
        """Wake the waiting workers when a queued frame is withdrawn: it may have held others back."""
        if written.cancelled() and self._getters:
            self._wakeup_all_getters()

    async def put(self, item: Any) -> None:
        """Put an item into the queue, prioritizing command waiters when full."""
        if not self._is_shutdown:
            self._drop_superseded_and_cancel(item)
        while self.full():
            if self._is_shutdown:
                raise getattr(asyncio, "QueueShutDown", Exception)
            putter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            is_cmd = _classify_tier(item) == _TIER_COMMANDS
            setattr(putter, "_is_cmd", is_cmd)
            if is_cmd:
                idx = 0
                for p in self._putters:
                    if getattr(p, "_is_cmd", False):
                        idx += 1
                    else:
                        break
                self._putters.insert(idx, putter)
            else:
                self._putters.append(putter)
            try:
                await putter
            except BaseException:
                putter.cancel()
                with contextlib.suppress(ValueError):
                    self._putters.remove(putter)
                if not self.full() and not putter.cancelled():
                    self._wakeup_next(self._putters)
                raise
            self._drop_superseded_and_cancel(item)
        return self.put_nowait(item)

    def get_nowait(self) -> Any:
        """Remove and return an item without target locking (for inspection/drain)."""
        if self.empty():
            raise asyncio.QueueEmpty
        item = self._queue.popleft()
        self._wakeup_next(self._putters)
        return item

    async def get(self) -> Any:
        """Remove and return the highest-priority item without target locking."""
        while self.empty():
            if self._is_shutdown:
                raise getattr(asyncio, "QueueShutDown", Exception)
            getter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._getters.append(getter)
            try:
                await getter
            except BaseException:
                getter.cancel()
                with contextlib.suppress(ValueError):
                    self._getters.remove(getter)
                if not self.empty() and not getter.cancelled():
                    self._wakeup_next(self._getters)
                raise
        return self.get_nowait()

    def acquire_nowait(self) -> Any:
        """Pop the highest-priority eligible item and lock its (who, where) target."""
        allow_status = self._allow_status
        if not self._queue.has_eligible(self._in_flight_targets, allow_status=allow_status):
            raise asyncio.QueueEmpty
        item = self._queue.pop_eligible(self._in_flight_targets, allow_status=allow_status)
        if _is_withdrawn(item):
            # A withdrawn frame is handed out only to be discarded; it must neither
            # take a target/status lock nor release another worker's active lock.
            item["_unlocked"] = True
        else:
            target = _extract_target_key(item)
            if target is not None:
                self._in_flight_targets.add(target)
            if _classify_tier(item) == _TIER_STATUS:
                self._in_flight_status += 1
        self._wakeup_next(self._putters)
        return item

    async def acquire_next(self) -> Any:
        """Wait for and pop the highest-priority item whose target/tier is eligible."""
        while not self._queue.has_eligible(
            self._in_flight_targets, allow_status=self._allow_status
        ):
            if self._is_shutdown and self.empty():
                raise getattr(asyncio, "QueueShutDown", Exception)
            getter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._getters.append(getter)
            try:
                await getter
            except BaseException:
                getter.cancel()
                with contextlib.suppress(ValueError):
                    self._getters.remove(getter)
                if not getter.cancelled() and self._queue.has_eligible(
                    self._in_flight_targets, allow_status=self._allow_status
                ):
                    self._wakeup_next(self._getters)
                raise
        return self.acquire_nowait()

    def release_target(self, target: tuple[int, str] | None) -> None:
        """Release an in-flight target key and wake blocked workers."""
        if target is None:
            return
        who_i = int(target[0])
        norm_w = _normalize_target_where(who_i, str(target[1]))
        norm_target = (who_i, norm_w) if norm_w else target
        matching = [
            t for t in self._in_flight_targets if t == norm_target or _same_target(t, norm_target)
        ]
        if matching:
            for t in matching:
                self._in_flight_targets.discard(t)
            if self._queue.has_eligible(
                self._in_flight_targets, allow_status=self._allow_status
            ):
                self._wakeup_all_getters()

    def complete_task(self, task: Any) -> None:
        """Release a task's target/status lock and mark the queue task done."""
        if isinstance(task, dict) and task.pop("_unlocked", False):
            self.task_done()
            return
        was_status = _classify_tier(task) == _TIER_STATUS
        if was_status and self._in_flight_status > 0:
            self._in_flight_status -= 1
        target = _extract_target_key(task)
        self.release_target(target)
        if was_status and self._queue.has_eligible(
            self._in_flight_targets, allow_status=self._allow_status
        ):
            self._wakeup_all_getters()
        self.task_done()

    def task_done(self) -> None:
        """Indicate that a formerly enqueued task is complete."""
        if self._unfinished_tasks <= 0:
            raise ValueError("task_done() called too many times")
        self._unfinished_tasks -= 1
        if self._unfinished_tasks == 0:
            self._finished.set()

    async def join(self) -> None:
        """Block until all items in the queue have been gotten and processed."""
        if self._unfinished_tasks > 0:
            await self._finished.wait()

    def shutdown(self, immediate: bool = False) -> None:
        """Shut down the queue."""
        self._is_shutdown = True
        self.clear_status_pause()
        if immediate:
            while not self.empty():
                item = self._queue.popleft()
                if isinstance(item, dict):
                    _cancel_written(item, not_written=True)
                if self._unfinished_tasks > 0:
                    self._unfinished_tasks -= 1
            self._in_flight_targets.clear()
            self._in_flight_status = 0
            if self._unfinished_tasks == 0:
                self._finished.set()
        self._wakeup_all_getters()
        while self._putters:
            putter = self._putters.popleft()
            if not putter.done():
                putter.set_result(None)


CommandPriorityQueue = FrameScheduler


async def _send_on_command_session(
    session: Any,
    message: Any,
    *,
    is_status_request: bool,
    timeout: float,
) -> Any:
    """Dispatch a command over a serial adapter that supports per-frame timeout."""
    return await session.send(
        message=message,
        is_status_request=is_status_request,
        timeout=timeout,
    )


class CommandWorkerPool:
    """Manages the pool of command workers, send queue, and session pacing."""

    def __init__(
        self,
        handler: MyHOMEGatewayHandler,
        event_session_ready: asyncio.Event | None = None,
    ) -> None:
        """Initialize the command worker pool."""
        self.handler = handler
        self._terminate_sender: bool = False
        self._sender_stop = asyncio.Event()
        self.sending_workers: list[asyncio.Task[None]] = []
        self._active_worker_loops: int = 0
        self._in_flight_messages: list[Any] = []
        self._claimed_in_flight_wheres: dict[int, str | None] = {}
        self._recent_acked_dimension_requests: collections.deque[tuple[float, Any]] = (
            collections.deque(maxlen=32)
        )
        self._anon_reply_pause_until: float = 0.0
        self._pending_command_echoes: collections.deque[
            tuple[float, int, int, str | None, str]
        ] = collections.deque(maxlen=16)
        self._recent_who1_polls: collections.deque[tuple[float, Any]] = collections.deque(maxlen=32)
        self._recent_who2_polls: collections.deque[tuple[float, Any]] = collections.deque(maxlen=16)
        # Set once the gateway refused the password: nothing is queued any more.
        self._auth_refused: bool = False
        self._auth_refused_reason: str | None = None
        # Pool-level cooldown after a fatal ``negotiation_error`` (60 s per login target).
        self._negotiation_error_until: float = 0.0
        self._negotiation_error_target: tuple[object, object, object] | None = None
        # Serializes command-session handshakes across workers so a changed password
        # is never presented by 2–4 workers concurrently (avoiding the 3-in-60s HMAC
        # gateway lockout, OpenWebNet Encyclopedia `protocol/authentication.md`).
        self._connect_lock: asyncio.Lock = asyncio.Lock()

        queue_max_size = (
            self.gateway.profile.max_queue_size
            if hasattr(self.gateway, "profile") and self.gateway.profile
            else 250
        )
        self.send_buffer: FrameScheduler | asyncio.Queue[Any] = FrameScheduler(maxsize=queue_max_size)

        self._event_session_ready = event_session_ready if event_session_ready is not None else asyncio.Event()

    @property
    def _cover_in_flight(self) -> list[str]:
        """List of cover WHEREs currently in flight on a worker."""
        if isinstance(self.send_buffer, FrameScheduler):
            return [where for who, where in self.send_buffer.in_flight_targets if who == 2]
        return []

    def claim_in_flight_dimension_where(
        self,
        who: int,
        dimension: int,
        *,
        interface: Any = _UNSET_INTERFACE,
        request_frame: str | None = None,
    ) -> str | None:
        """Claim the sole point-to-point WHERE with an active or just-ACKed dimension request (#777, #1096, #1158).

        Some standalone detectors (such as Legrand 067226 on F454 and BTicino K4659 / HS4659
        in Stand-alone mode on F461 / MyHomeServer1) answer point-to-point dimension queries
        (``*#1*<WHERE>*5|6|7##``) with an anonymous ``WHERE=0`` / ``WHERE=00`` (local bus) or
        ``WHERE=00#4#<IF>`` (behind an F422 interface) frame. Gateways deliver that reply in
        one of three ways:

        1. Synchronously on the **command session** (before ``*#*1##`` ACK or ``*#*0##`` NACK,
           preserving ``_status_request_frame`` on the dispatched reply). When ``request_frame``
           is supplied, correlation is deterministic from that request frame without touching
           ``_in_flight_messages`` or ``_recent_acked_dimension_requests`` (and a mismatched or
           invalid ``request_frame`` returns ``None`` rather than stealing another entry).
        2. On the **event session** while the command session is still open (held ~2 s before
           NACK, leaving the request in ``_in_flight_messages``).
        3. On the **event session** ~140-170 ms after an immediate ``*#*1##`` ACK (MH202 010024,
           MH201 030644, L4686SDK 012001) or a fast NACK (< ``RECENT_ACKED_DIMENSION_WINDOW_S``)
           with no command-session reply (tracked in ``_recent_acked_dimension_requests``).

        When ``interface`` is supplied as a non-empty F422 interface string (e.g. ``"02"``
        from ``*#1*00#4#02*6*253##``), only requests targeting that same bus interface are
        matched; when ``interface`` is ``None`` (a bare ``*#1*0*...##`` / ``*#1*00*...##``
        reply, which some gateways such as MH202 emit even for F422-routed sensors across
        DIM 5, 6, and 7), any matching point-to-point target is matched.
        When exactly one target ``WHERE`` matches ``(who, dimension)``, consume it so the reply
        can be routed once and any second/ambiguous frame is dropped.
        """
        if getattr(self.handler, "is_zigbee_address_family", False) is True:
            return None
        profile = getattr(getattr(self.handler, "gateway", None), "profile", None)
        filter_iface = isinstance(interface, str) and bool(interface)
        expected_iface: str | None = (
            (interface.lstrip("0") or "0") if interface.isdigit() else interface
        ) if filter_iface else None

        if request_frame is not None:
            raw_req = request_frame.strip()
            if not raw_req:
                return None
            parsed_req = OWNMessage.parse(raw_req, gateway=profile)
            if (
                parsed_req is None
                or getattr(parsed_req, "is_valid", True) is False
                or not getattr(parsed_req, "is_dimension_request", False)
                or getattr(parsed_req, "who", None) != who
                or getattr(parsed_req, "dimension", None) != dimension
                or not getattr(parsed_req, "where", None)
            ):
                return None
            if who in (1, 2):
                valid_iface, _ = bus_interface_from_message(parsed_req)
                if not valid_iface:
                    return None
            req_where = parsed_req.where
            req_wp = where_param(parsed_req)
            raw_where = (
                f"{req_where}#{'#'.join(str(p) for p in req_wp)}"
                if req_wp
                else str(req_where)
            )
            norm = _normalize_target_where(who, raw_where)
            base, req_iface = _split_where(norm)
            if req_iface is not None and not (req_iface.isdigit() and int(req_iface) <= 15):
                return None
            if filter_iface and req_iface != expected_iface:
                return None
            if (
                not norm
                or base in ("0", "00")
                or base.startswith("#")
                or (who in (1, 2) and not is_apl_address(base))
            ):
                return None
            return norm

        now = time.monotonic()
        if self._pending_command_echoes and self._consume_pending_command_echo_claim(
            who, dimension, expected_iface, now=now
        ):
            return None
        while (
            self._recent_acked_dimension_requests
            and (now - self._recent_acked_dimension_requests[0][0]) > RECENT_ACKED_DIMENSION_WINDOW_S
        ):
            self._recent_acked_dimension_requests.popleft()

        candidates: list[tuple[str, Any, Any]] = [
            ("in_flight", msg, msg) for msg in list(self._in_flight_messages)
        ]
        for entry in list(self._recent_acked_dimension_requests):
            ts, msg = entry
            if (now - ts) <= RECENT_ACKED_DIMENSION_WINDOW_S:
                candidates.append(("recent", entry, msg))

        matched_in_flight: list[Any] = []
        matched_recent: list[tuple[float, Any]] = []
        wheres: set[str] = set()
        for source, token, msg in candidates:
            parsed = (
                msg
                if isinstance(msg, OWNMessage)
                else OWNMessage.parse(str(msg), gateway=profile)
            )
            if (
                parsed is None
                or getattr(parsed, "is_valid", True) is False
                or not getattr(parsed, "is_dimension_request", False)
                or getattr(parsed, "who", None) != who
                or getattr(parsed, "dimension", None) != dimension
                or not getattr(parsed, "where", None)
            ):
                continue
            if who in (1, 2):
                valid_iface, _ = bus_interface_from_message(parsed)
                if not valid_iface:
                    continue
            where = parsed.where
            wp = where_param(parsed)
            raw_where = f"{where}#{'#'.join(str(p) for p in wp)}" if wp else str(where)
            norm = _normalize_target_where(who, raw_where)
            base, req_iface = _split_where(norm)
            if req_iface is not None and not (req_iface.isdigit() and int(req_iface) <= 15):
                continue
            if filter_iface and req_iface != expected_iface:
                continue
            if not norm or base in ("0", "00") or base.startswith("#") or (who in (1, 2) and not is_apl_address(base)):
                return None
            wheres.add(norm)
            if source == "in_flight":
                matched_in_flight.append(token)
            else:
                matched_recent.append(token)
        if len(wheres) != 1:
            return None
        attributed = next(iter(wheres))
        for msg in matched_in_flight:
            with contextlib.suppress(ValueError):
                self._in_flight_messages.remove(msg)
            if id(msg) in self._claimed_in_flight_wheres:
                self._claimed_in_flight_wheres[id(msg)] = attributed
        for entry in matched_recent:
            with contextlib.suppress(ValueError):
                self._recent_acked_dimension_requests.remove(entry)
        if (
            matched_recent
            and not self._recent_acked_dimension_requests
            and isinstance(self.send_buffer, FrameScheduler)
            and 0.0 < self.send_buffer._status_resume_at <= self._anon_reply_pause_until
        ):
            self._anon_reply_pause_until = 0.0
            self.send_buffer.resume_status_now()
        return attributed

    @property
    def gateway(self) -> OWNGateway:
        """Return the underlying OWNGateway instance."""
        return self.handler.gateway

    @property
    def hass(self) -> HomeAssistant:
        """Return HomeAssistant instance."""
        return self.handler.hass

    @property
    def bus_monitor(self) -> BusMonitor:
        """Return the bus monitor instance."""
        return self.handler.bus_monitor

    @property
    def log_id(self) -> str:
        """Return the gateway log id."""
        return str(self.handler.log_id)

    @property
    def mac(self) -> str:
        """Return the gateway MAC."""
        return str(self.handler.mac)

    @property
    def sender_stop(self) -> asyncio.Event:
        """Return the sender stop event."""
        return self._sender_stop

    @property
    def command_session_idle_timeout(self) -> float | None:
        """Idle timeout before releasing the command session socket (``None`` disables idle close)."""
        val = self.handler.command_session_idle_timeout
        return float(val) if val is not None else None

    async def send(
        self, message: OWNCommand, *, is_cancel: bool = False, guard: Callable[[], bool] | None = None
    ) -> asyncio.Future[float]:
        """Queue a command; the returned future resolves to the monotonic write time."""
        return await self._enqueue(message, is_status_request=False, is_cancel=is_cancel, guard=guard)

    async def send_fade_step(self, message: OWNCommand) -> asyncio.Future[float]:
        """Queue an intermediate software fade step; superseded by newer steps or commands."""
        return await self._enqueue(message, is_status_request=False, is_fade_step=True)

    async def send_status_request(self, message: OWNCommand) -> asyncio.Future[float]:
        """Queue a status request; the returned future resolves to the monotonic write time."""
        return await self._enqueue(message, is_status_request=True)

    async def _enqueue(
        self,
        message: OWNCommand,
        *,
        is_status_request: bool,
        is_fade_step: bool = False,
        is_cancel: bool = False,
        guard: Callable[[], bool] | None = None,
    ) -> asyncio.Future[float]:
        """Put a frame on the send queue and hand back its delivery future."""
        written: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        if self._auth_refused:
            # No worker is left to take it (see stop_after_auth_refusal): the frame is
            # reported as not written, like any frame that could not be sent, instead
            # of waiting in the queue until the entry is reloaded.
            LOGGER.debug(
                "%s Message `%s` not sent: the gateway refused the password; "
                "waiting for re-authentication.",
                self.log_id,
                message,
            )
            setattr(written, "_not_written", True)
            written.cancel()
            return written
        setattr(written, "_queued_in_pool", True)
        envelope: dict[str, Any] = {
            "message": message,
            "is_status_request": is_status_request,
            "written": written,
        }
        # The worker checks pre_check before reconnect and commits the guard
        # under the command lock immediately before transmission.
        if guard is not None:
            envelope["guard"] = guard
        if is_fade_step:
            envelope["is_fade_step"] = True
        if is_cancel:
            envelope["is_cancel"] = True
        try:
            await self.send_buffer.put(envelope)
        except Exception:
            if self._refused_meanwhile():
                LOGGER.debug(
                    "%s Message `%s` not sent: the gateway refused the password; "
                    "waiting for re-authentication.",
                    self.log_id,
                    message,
                )
                setattr(written, "_not_written", True)
                written.cancel()
                return written
            raise
        if self._refused_meanwhile():
            # The refusal landed while put() was suspended: drain anything put during
            # the race so no item leaks in the queue and no other producer stalls.
            self._drain_queue()
            LOGGER.debug(
                "%s Message `%s` not sent: the gateway refused the password; "
                "waiting for re-authentication.",
                self.log_id,
                message,
            )
            _cancel_written(envelope, not_written=True)
            return written
        LOGGER.debug(
            "%s Message `%s` was successfully queued.",
            self.log_id,
            message,
        )
        return written

    def _on_auth_error(self, error: Any) -> None:
        """OWNd's ``on_auth_error`` hook: the gateway refused the password on a command session."""
        reason = getattr(error, "reason", None)
        self._auth_refused_reason = reason if isinstance(reason, str) else "password_error"
        self.handler._on_auth_refused(reason, "command")

    def _connect_refused(self, result: Any, worker_id: int) -> bool:
        """A command-session ``connect()`` result the worker must not retry on."""
        if isinstance(result, dict) and not result.get("Success", True):
            if result.get("Message") in ("password_error", "password_required", "negotiation_refused", "connection_refused"):
                LOGGER.error(
                    "%s Command session authentication or connection refused (%s). "
                    "Terminating sending worker %s to prevent gateway lockout.",
                    self.log_id,
                    result.get("Message"),
                    worker_id,
                )
                if result.get("Message") in AUTH_REFUSALS:
                    self.handler._on_auth_refused(result.get("Message"), "command")
                return True
        return False

    def _is_exposed_target(self, task: dict[str, Any]) -> bool:
        """Return True if task targets a configured expose binding on this bus."""
        entry = getattr(self.handler, "config_entry", None)
        profile = getattr(getattr(self.handler, "gateway", None), "profile", None)
        parsed = _parsed_item_message(task, gateway=profile)
        if entry is None or parsed is None:
            return False
        who = getattr(parsed, "who", None)
        where = expose_message_where(parsed)
        if isinstance(who, int) and where:
            return is_exposed_on_bus(self.hass, entry, who, where)
        return False

    def _dispatch_collected_message(
        self,
        resp: OWNMessage,
        dispatcher_send: Any,
        *,
        is_status_request: bool = False,
    ) -> None:
        """Dispatch a collected response message to diagnostics, HA entities, and primary."""
        if is_status_request:
            setattr(resp, "_from_status_request", True)
            setattr(resp, "myhome_status_reply", True)
        if getattr(self.handler, "is_zigbee_address_family", False) is True:
            inv = getattr(self.handler, "zigbee_inventory", None)
            zb_addr = zigbee_frame_proves_reachability(resp)
            if inv is not None and zb_addr is not None:
                inv.mark_reachable(zb_addr, source_message=resp)
        if isinstance(resp, OWNGatewayEvent):
            self.handler._handle_gateway_diagnostics(resp)
        elif (
            getattr(resp, "who", None) == 1013
            and getattr(resp, "dimension", getattr(resp, "_dimension", None)) == 1
        ):
            self.handler._handle_gateway_identity_diagnostics(resp)
        # A central unit's report among the replies is noted before
        # the entities see it, as on the event session.
        events = getattr(self.handler, "_event_dispatcher", None)
        central = (
            events.note_central_unit(resp)
            if isinstance(events, GatewayEventDispatcher)
            else (False, False)
        )
        dispatcher_send(self.hass, f"myhome_message_{self.mac}", resp)
        if isinstance(events, GatewayEventDispatcher):
            events.tell_central_unit(resp, *central)
        # A reply to a request sent for an offline primary
        self.handler._bridge_to_primary(resp)
        echo_watchdog = echo_watchdog_of(self.handler)
        if echo_watchdog is not None:
            echo_watchdog.status_seen(resp)

    async def sending_loop(self, worker_id: int) -> None:
        """Run a single sending worker consuming from send_buffer."""
        from . import gateway as gw_module

        command_session_cls = getattr(gw_module, "OWNCommandSession", OWNCommandSession)
        event_ready_timeout = float(getattr(gw_module, "EVENT_READY_TIMEOUT", EVENT_READY_TIMEOUT))
        session_is_open = getattr(gw_module, "_session_is_open", _session_is_open)
        dispatcher_send = getattr(gw_module, "async_dispatcher_send", async_dispatcher_send)

        LOGGER.debug("%s Creating sending worker %s", self.log_id, worker_id)
        LOGGER.debug("%s Worker %s waiting for event session to be ready...", self.log_id, worker_id)

        while not self._terminate_sender and not self._event_session_ready.is_set():
            try:
                async with asyncio.timeout(event_ready_timeout):
                    await self._event_session_ready.wait()
            except TimeoutError:
                LOGGER.warning(
                    "%s Worker %s: event session was not ready after %ss; "
                    "continuing to wait without consuming queued commands.",
                    self.log_id,
                    worker_id,
                    event_ready_timeout,
                )

        if self._terminate_sender:
            return

        LOGGER.debug(
            "%s Worker %s: event session is ready, proceeding with command session.",
            self.log_id,
            worker_id,
        )

        cmd_logger = _CommandSessionLogger(LOGGER, self)
        serial_runtime = getattr(self.handler, "serial_runtime", None)
        if (
            getattr(self.handler, "is_serial_transport", False) is True
            and serial_runtime is not None
        ):
            _command_session: Any = serial_runtime.create_command_session()
        elif command_session_cls is OWNCommandSession:
            _command_session = _PooledCommandSession(
                self,
                gateway=self.gateway,
                logger=cast(logging.Logger, cmd_logger),
                on_auth_error=self._on_auth_error,
            )
        else:
            _command_session = command_session_cls(
                gateway=self.gateway,
                logger=cast(logging.Logger, cmd_logger),
                on_auth_error=self._on_auth_error,
            )
        cmd_logged_open = False

        def _sync_cmd_session_trace(now_open: bool) -> None:
            nonlocal cmd_logged_open
            if now_open == cmd_logged_open:
                return
            cmd_logged_open = now_open
            if (recorder := trace_recorder_of(self.handler)) is not None:
                recorder.record_session(
                    "cmd",
                    "cmd_connected" if now_open else "cmd_disconnected",
                    worker_id=worker_id,
                )

        self._active_worker_loops += 1
        try:
            try:
                res = await _command_session.connect()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception(
                    "%s Worker %s: initial command session connection raised; "
                    "queued commands will retry on send.",
                    self.log_id,
                    worker_id,
                )
                res = None

            if self._terminate_sender or self._auth_refused or self._connect_refused(res, worker_id):
                return
            _sync_cmd_session_trace(
                session_is_open(_command_session)
                or (isinstance(res, dict) and bool(res.get("Success")))
            )

            while not self._terminate_sender:
                idle_timeout = self.command_session_idle_timeout
                acquire_coro = (
                    self.send_buffer.acquire_next()
                    if isinstance(self.send_buffer, FrameScheduler)
                    else self.send_buffer.get()
                )
                if idle_timeout is None:
                    task = await acquire_coro
                else:
                    try:
                        task = await asyncio.wait_for(
                            acquire_coro,
                            timeout=idle_timeout,
                        )
                    except TimeoutError:
                        if session_is_open(_command_session):
                            LOGGER.debug(
                                "%s Command session idle for %ss; closing socket to release gateway resource",
                                self.log_id,
                                idle_timeout,
                            )
                            await _command_session.close()
                            _sync_cmd_session_trace(False)
                        continue

                sent_to_session = False
                try:
                    if task is None:
                        break
                    written = task.get("written")
                    if isinstance(written, asyncio.Future) and written.cancelled():
                        # The caller withdrew the frame (a door-entry unlock past its
                        # timeout): writing it now would act long after the caller gave up.
                        LOGGER.debug(
                            "%s Message `%s` was withdrawn before it was written; not sending.",
                            self.log_id,
                            task["message"],
                        )
                        continue

                    LOGGER.debug(
                        "%s Message `%s` was successfully unqueued by worker %s.",
                        self.log_id,
                        task["message"],
                        worker_id,
                    )
                    raw_frame = str(task["message"])
                    crash_verdict = evaluate_frame_safety(
                        self.handler, raw_frame, follow_routing=False
                    )
                    if crash_verdict.blocked and crash_verdict.severity == "crash":
                        LOGGER.error(
                            "%s Refusing to transmit crash frame `%s` on %s (%s): %s",
                            self.log_id,
                            raw_frame,
                            crash_verdict.target_model or "gateway",
                            crash_verdict.rule_id,
                            crash_verdict.reason,
                        )
                        _cancel_written(task, not_written=True)
                        continue
                    guard = task.get("guard")
                    pre_check = getattr(guard, "pre_check", guard) if guard is not None else None
                    if pre_check is not None and not pre_check():
                        _cancel_written(task, not_written=True)
                        continue
                    # Reopening a closed session (e.g. after COMMAND_SESSION_IDLE_TIMEOUT
                    # or a prior failed send) calls `connect()` directly, preserving
                    # OWNd's full MAX_CONNECT_ATTEMPTS=5 (~13.3 s) retry loop when
                    # single-slot gateways like MH201 momentarily close TCP during
                    # negotiation (OpenWebNet-HA/OWNd#132). Running `connect()` outside
                    # `command_lock` and before the committing `guard()` keeps a dead
                    # primary's reconnect from blocking a warm standby's emergency Stop
                    # on the shared calibration lock and prevents a failed connect from
                    # arming the 600 s reservation with zero bytes transmitted.
                    if not session_is_open(_command_session):
                        _sync_cmd_session_trace(False)
                        res = await _command_session.connect()
                        if (
                            self._terminate_sender
                            or self._auth_refused
                            or self._connect_refused(res, worker_id)
                        ):
                            _cancel_written(task, not_written=True)
                            return
                        if not session_is_open(_command_session):
                            LOGGER.warning(
                                "%s Command session unavailable; message `%s` not sent",
                                self.log_id,
                                task["message"],
                            )
                            _cancel_written(task, not_written=True)
                            continue
                        _sync_cmd_session_trace(True)
                        if isinstance(written, asyncio.Future) and written.cancelled():
                            # Re-check after `connect()`: OWNd's 5-attempt retry loop
                            # (~13.3 s + handshake latency) can outlast LOCK_WRITE_TIMEOUT,
                            # and zero bytes of this frame have been written yet.
                            LOGGER.debug(
                                "%s Message `%s` was withdrawn while opening command session; not sending",
                                self.log_id,
                                task["message"],
                            )
                            continue
                    async with task.get("command_lock", asyncio.Lock()):
                        if self._terminated_meanwhile() or self._refused_meanwhile():
                            _cancel_written(task, not_written=True)
                            return
                        if not session_is_open(_command_session):
                            _cancel_written(task, not_written=True)
                            continue
                        if isinstance(written, asyncio.Future) and written.cancelled():
                            continue
                        if guard is not None and not guard():
                            _cancel_written(task, not_written=True)
                            continue
                        is_serial = getattr(self.handler, "is_serial_transport", False) is True
                        is_zigbee = getattr(self.handler, "is_zigbee_address_family", False) is True
                        task_start = time.time()
                        tx_raw_str = str(task["message"])
                        tx_parsed = (
                            task["message"]
                            if isinstance(task["message"], OWNMessage)
                            else None
                        )
                        tx_mono_ns = time.monotonic_ns()
                        _pre_wire_msg = (
                            tx_parsed
                            if tx_parsed is not None
                            else OWNMessage.parse(
                                tx_raw_str,
                                gateway=getattr(self.gateway, "profile", None),
                            )
                        )
                        _skip_cmd_tx_trace = (
                            self._auth_refused
                            or self._terminate_sender
                            or not session_is_open(_command_session)
                            or (
                                callable(_ownd_destructive_frame_reason)
                                and _ownd_destructive_frame_reason(tx_raw_str) is not None
                            )
                            or _pre_wire_msg is None
                            or not getattr(_pre_wire_msg, "is_valid", False)
                            or isinstance(_pre_wire_msg, OWNSignaling)
                        )
                        _cmd_tx_logged = False
                        if (
                            not _skip_cmd_tx_trace
                            and (recorder := trace_recorder_of(self.handler)) is not None
                        ):
                            recorder.record_frame(
                                channel="cmd",
                                direction="tx",
                                raw=tx_raw_str,
                                parsed=tx_parsed,
                                worker_id=worker_id,
                            )
                            _cmd_tx_logged = True
                        if not is_serial:
                            self.bus_monitor.record_frame(
                                direction="tx",
                                raw=tx_raw_str,
                                parsed=tx_parsed,
                            )
                        written_at = time.monotonic()
                        event_session = getattr(self.handler, "event_connections", 0)
                        read_session = (
                            gw_module.who4_session(self.handler)
                            if task["is_status_request"] and getattr(task["message"], "who", None) == 4 else None
                        )
                        zb_inv = (
                            getattr(self.handler, "zigbee_inventory", None)
                            if is_zigbee and not task["is_status_request"]
                            else None
                        )
                        zb_rx_seq = (
                            zb_inv.snapshot_rx_seq(task["message"])
                            if zb_inv is not None
                            else None
                        )
                        is_exposed = self._is_exposed_target(task)
                        if isinstance(written, asyncio.Future) and not written.done():
                            # The gateway and the event session this frame is written under. A probe's
                            # refused read is latched against them, however long it waited in the queue.
                            setattr(
                                written,
                                "_written_under",
                                (self.handler, getattr(self.handler, "event_connections", None)),
                            )
                        sent_to_session = True
                        had_open_streams = session_is_open(_command_session)
                        prev_writer = getattr(_command_session, "_stream_writer", None)
                        sent_msg = task["message"]
                        gw_profile = getattr(self.gateway, "profile", None)
                        req_msg = _pre_wire_msg if _pre_wire_msg is not None else sent_msg
                        is_who1_anon_dim_req = (
                            not is_zigbee
                            and getattr(req_msg, "is_dimension_request", False) is True
                            and getattr(req_msg, "who", None) == 1
                            and getattr(req_msg, "dimension", None)
                            in _ANONYMOUS_REPLY_WHO1_DIMS
                        )
                        if not task["is_status_request"]:
                            tx_who = getattr(sent_msg, "who", None)
                            if tx_who == 1:
                                self._recent_who1_polls.clear()
                            elif tx_who == 2:
                                self._recent_who2_polls.clear()
                        self._in_flight_messages.append(sent_msg)
                        track_anon_nack = (
                            task["is_status_request"] or is_exposed
                        ) and is_who1_anon_dim_req
                        if track_anon_nack:
                            cmd_logger.active_message = sent_msg
                            self._claimed_in_flight_wheres[id(sent_msg)] = None
                        collected: Any = None
                        try:
                            send_timeout = task.get("timeout")
                            if is_serial and send_timeout is not None:
                                collected = await _send_on_command_session(
                                    _command_session,
                                    sent_msg,
                                    is_status_request=task["is_status_request"] or is_exposed,
                                    timeout=float(send_timeout),
                                )
                            else:
                                collected = await _command_session.send(
                                    message=sent_msg,
                                    is_status_request=task["is_status_request"] or is_exposed,
                                )
                        except BaseException as send_exc:
                            if not session_is_open(_command_session):
                                _sync_cmd_session_trace(False)
                            if _cmd_tx_logged and (
                                recorder := trace_recorder_of(self.handler)
                            ) is not None:
                                cmd_latency_ms = (
                                    time.monotonic_ns() - tx_mono_ns
                                ) / 1_000_000.0
                                recorder.record_session(
                                    "cmd",
                                    "cmd_done",
                                    tx_raw=tx_raw_str,
                                    outcome=(
                                        "cancelled"
                                        if isinstance(send_exc, asyncio.CancelledError)
                                        else "error"
                                    ),
                                    latency_ms=cmd_latency_ms,
                                    rx_frames=[],
                                    worker_id=worker_id,
                                )
                            raise
                        finally:
                            if track_anon_nack:
                                cmd_logger.active_message = None
                                self._claimed_in_flight_wheres.pop(id(sent_msg), None)
                            done_at = time.monotonic()
                            if isinstance(written, asyncio.Future) and not written.done():
                                setattr(
                                    written,
                                    "_cmd_latency_ms",
                                    round((time.monotonic_ns() - tx_mono_ns) / 1_000_000.0, 1),
                                )
                            still_unclaimed = sent_msg in self._in_flight_messages
                            with contextlib.suppress(ValueError):
                                self._in_flight_messages.remove(sent_msg)
                            if (collected is True or isinstance(collected, list)) and (
                                getattr(req_msg, "is_status_request", False) is True
                                or getattr(req_msg, "is_dimension_request", False) is True
                            ):
                                if (
                                    still_unclaimed
                                    and collected is True
                                    and getattr(req_msg, "is_dimension_request", False) is True
                                ):
                                    self._recent_acked_dimension_requests.append((done_at, sent_msg))
                                    if is_who1_anon_dim_req:
                                        self._pause_status_for_anonymous_reply()
                                elif (
                                    still_unclaimed
                                    and isinstance(collected, list)
                                    and task["is_status_request"]
                                    and is_who1_anon_dim_req
                                    and not _has_matching_dimension_reply(
                                        req_msg, collected, profile=gw_profile
                                    )
                                ):
                                    remaining = RECENT_ACKED_DIMENSION_WINDOW_S - max(
                                        0.0, done_at - written_at
                                    )
                                    if remaining > 0.0:
                                        self._recent_acked_dimension_requests.append(
                                            (written_at, sent_msg)
                                        )
                                        self._pause_status_for_anonymous_reply(remaining)
                                poll_who = getattr(req_msg, "who", None)
                                if poll_who == 2:
                                    self._recent_who2_polls.append((done_at, sent_msg))
                                elif poll_who == 1:
                                    self._recent_who1_polls.append((done_at, sent_msg))
                                    if getattr(req_msg, "is_status_request", False) is True:
                                        raw_where = expose_message_where(req_msg)
                                        if (
                                            raw_where == "0"
                                            or raw_where.partition("#4#")[0].strip() == "0"
                                        ):
                                            self._recent_who2_polls.append((done_at, sent_msg))
                        last_error = getattr(_command_session, "last_error", None)
                        bleed_zones = (
                            _mismatched_who4_reply_zones(task["message"], collected)
                            if task["is_status_request"] and not is_zigbee
                            else None
                        )
                        if (
                            had_open_streams
                            and session_is_open(_command_session)
                            and getattr(_command_session, "_stream_writer", None) is not prev_writer
                        ):
                            _sync_cmd_session_trace(False)
                            _sync_cmd_session_trace(True)
                        now_still_open = session_is_open(_command_session) or (
                            not had_open_streams
                            and cmd_logged_open
                            and not (
                                collected is None
                                and getattr(last_error, "reason", None)
                                in ("command_timeout", "connection_lost", "session_crash")
                            )
                        )
                        _sync_cmd_session_trace(now_still_open)
                        if (recorder := trace_recorder_of(self.handler)) is not None:
                            cmd_latency_ms = (time.monotonic_ns() - tx_mono_ns) / 1_000_000.0
                            raw_cmd_replies: list[Any] = (
                                collected
                                if isinstance(collected, list)
                                else list(getattr(last_error, "responses", None) or [])
                                if collected is None
                                else []
                            )
                            for cmd_resp in raw_cmd_replies:
                                recorder.record_frame(
                                    channel="cmd",
                                    direction="rx",
                                    raw=str(cmd_resp),
                                    parsed=cmd_resp if isinstance(cmd_resp, OWNMessage) else None,
                                    worker_id=worker_id,
                                )
                            if collected is None and isinstance(last_error, OWNAuthError):
                                cmd_outcome = str(getattr(last_error, "reason", None) or "password_error")
                            elif bleed_zones is not None:
                                cmd_outcome = "fifo_desync"
                            elif collected is None and not (
                                is_exposed
                                and last_error is None
                                and session_is_open(_command_session)
                            ):
                                err_reason = getattr(last_error, "reason", None)
                                if isinstance(err_reason, str) and err_reason:
                                    cmd_outcome = err_reason
                                elif type(last_error).__name__ == "OWNNackError":
                                    cmd_outcome = "nack"
                                else:
                                    cmd_outcome = "error"
                            else:
                                cmd_outcome = "ack"
                            recorder.record_session(
                                "cmd",
                                "cmd_done",
                                tx_raw=tx_raw_str,
                                outcome=cmd_outcome,
                                latency_ms=cmd_latency_ms,
                                rx_frames=[str(r) for r in raw_cmd_replies],
                                worker_id=worker_id,
                            )
                        if collected is None and isinstance(last_error, OWNAuthError):
                            # OWNd reopened the socket inside send() and the gateway refused the
                            # password: the frame was not written. The next frame would open the
                            # session again with the same password.
                            LOGGER.error(
                                "%s Command session authentication refused (%s). "
                                "Terminating sending worker %s to prevent gateway lockout",
                                self.log_id,
                                last_error.reason,
                                worker_id,
                            )
                            _cancel_written(task, not_written=True)
                            self.handler._on_auth_refused(last_error.reason, "command")
                            return
                        if bleed_zones is not None:
                            LOGGER.warning(
                                "%s Gateway FIFO desync on `%s`: command session returned delayed replies for zone(s) %s instead of target zone; backing off status queue",
                                self.log_id,
                                task["message"],
                                ", ".join(sorted(bleed_zones, key=int)),
                            )
                            if isinstance(written, asyncio.Future) and not written.done():
                                setattr(written, "_gateway_desync", True)
                            _cancel_written(task)
                            self._pause_status_after_desync()
                        elif collected is None and not (is_exposed and session_is_open(_command_session)):
                            reason = getattr(last_error, "reason", None)
                            if (
                                task["is_status_request"]
                                and reason == "command_timeout"
                            ):
                                if isinstance(written, asyncio.Future) and not written.done():
                                    setattr(written, "_command_timeout", True)
                                self._pause_status_after_desync()
                            elif (
                                reason == "command_timeout"
                                and isinstance(written, asyncio.Future)
                                and not written.done()
                            ):
                                # A written command the gateway did not answer in time.
                                setattr(written, "_no_answer", True)
                            elif (
                                reason in ("nack", "busy_nack")
                                and isinstance(written, asyncio.Future)
                                and not written.done()
                            ):
                                # The gateway answered the frame, a read or a command, with a NACK
                                # (OWNd's `OWNNackError` of a written frame; a refused negotiation
                                # has another reason). Every other cancellation here is a frame that
                                # was not written or whose socket was lost: a probe's fallback read,
                                # a setpoint write and an action that reports the failure
                                # (command_delivery.py) tell the two apart.
                                setattr(written, "_gateway_nack", True)
                                err_responses = getattr(last_error, "responses", None)
                                if reason == "busy_nack" or getattr(last_error, "busy", False) is True:
                                    setattr(written, "_gateway_busy", True)
                                elif (
                                    getattr(last_error, "busy", None) is False
                                    and err_responses == []
                                    and session_is_open(_command_session)
                                    and getattr(_command_session, "is_connected", None) is not False
                                    and getattr(_command_session, "_stream_writer", None) is prev_writer
                                    and getattr(self.handler, "is_connected", False) is True
                                    and event_session == getattr(self.handler, "event_connections", 0)
                                ):
                                    # Only a plain refusal on an uninterrupted connection
                                    # can establish absence of a local thermostat dial.
                                    setattr(written, "_clean_refusal", True)
                                if isinstance(err_responses, list) and err_responses:
                                    setattr(written, "_collected_responses", list(err_responses))
                            is_plain_nack = reason == "nack" or (
                                reason is None
                                and type(last_error).__name__ == "OWNNackError"
                                and getattr(last_error, "busy", False) is not True
                            )
                            if (
                                is_plain_nack
                                and still_unclaimed
                                and task["is_status_request"]
                                and is_who1_anon_dim_req
                                and not _has_matching_dimension_reply(
                                    req_msg,
                                    getattr(last_error, "responses", None),
                                    profile=gw_profile,
                                )
                            ):
                                # A fast NACK (< RECENT_ACKED_DIMENSION_WINDOW_S) with no
                                # command-session reply can close the command session before
                                # the detector's ~140-170 ms anonymous WHERE=0 event-session
                                # reply arrives (#1158). Hold _TIER_STATUS only for the
                                # remaining window; normal ~2 s NACKs incur zero delay.
                                remaining = RECENT_ACKED_DIMENSION_WINDOW_S - max(
                                    0.0, done_at - written_at
                                )
                                if remaining > 0.0:
                                    self._recent_acked_dimension_requests.append(
                                        (written_at, sent_msg)
                                    )
                                    self._pause_status_for_anonymous_reply(remaining)
                            not_written = reason in _PRE_WIRE_SEND_REASONS
                            _cancel_written(task, not_written=not_written)
                        else:
                            if (
                                not is_zigbee
                                and task["is_status_request"]
                                and collected is True
                                and isinstance(written, asyncio.Future)
                                and not written.done()
                            ):
                                # OWNd returns True for an ACK that closed the request with no frame
                                # on the command session. The silent-zone poll reads this mark.
                                setattr(written, "_empty_reply", True)
                                if read_session is not None and getattr(sent_msg, "dimension", None) == 13:
                                    # A successful send may have reopened its streams.
                                    # Keep the ACK for polling, but never infer dial absence.
                                    setattr(written, "_dial_interrupted", not (
                                        had_open_streams and session_is_open(_command_session)
                                        and getattr(_command_session, "is_connected", None) is not False
                                        and getattr(_command_session, "_stream_writer", None) is prev_writer
                                        and self.handler.is_connected is True
                                        and read_session == gw_module.who4_session(self.handler)
                                    ))
                            if isinstance(written, asyncio.Future) and not written.done():
                                setattr(written, "_collected_responses", collected)
                            _resolve_written(task, written_at)
                            self.handler._record_tx(written_at, task["message"])
                            if zb_inv is not None:
                                zb_inv.note_unicast_command_sent(
                                    task["message"], written_at, rx_seq_before=zb_rx_seq
                                )
                            else:
                                echo_watchdog = echo_watchdog_of(self.handler)
                                if (
                                    echo_watchdog is not None
                                    and not task["is_status_request"]
                                    and not is_exposed
                                ):
                                    # An acknowledged light command whose status never arrives is
                                    # read back, on every gateway model (measured on an F455, which
                                    # leaves statuses out of a burst).
                                    echo_watchdog.command_acknowledged(task["message"], written_at)
                            if not task["is_status_request"] and not is_exposed:
                                actuator_locks = actuator_locks_of(self.handler)
                                if (
                                    actuator_locks is None
                                    and getattr(self.handler, "is_standby", False) is True
                                ):
                                    pri_gw = self.handler._get_primary_gateway()
                                    if (
                                        pri_gw is not None
                                        and pri_gw._get_standby_gateway() is self.handler
                                    ):
                                        actuator_locks = actuator_locks_of(pri_gw)
                                if actuator_locks is not None:
                                    actuator_locks.observe(task["message"])
                        responses_to_dispatch: Any = collected
                        if responses_to_dispatch is None and task["is_status_request"]:
                            # A standalone zone status request (*#4*Z##) that answers only some of
                            # bt_H4690's four bus queries ends with *#*0## on the command session;
                            # OWNd preserves the partial frames in OWNNackError.responses.
                            responses_to_dispatch = getattr(
                                getattr(_command_session, "last_error", None),
                                "responses",
                                None,
                            )
                        if responses_to_dispatch and isinstance(responses_to_dispatch, list):
                            task_epoch = task.get("op_epoch")
                            owned_dim66 = task.get("zigbee_owned_dim66") is True
                            dispatched_anon_who1_dim_reply = False
                            for resp in responses_to_dispatch:
                                if isinstance(resp, OWNMessage):
                                    if isinstance(task_epoch, int) and not isinstance(
                                        task_epoch, bool
                                    ):
                                        setattr(resp, "_op_epoch", task_epoch)
                                    if owned_dim66:
                                        setattr(resp, "_zigbee_owned_dim66", True)
                                    # Tag collected replies before serial dispatch or TCP
                                    # deduplication. An event copy alone cannot identify a poll.
                                    if getattr(resp, "_source_gateway", None) is None:
                                        setattr(resp, "_source_gateway", self.handler)
                                    if task["is_status_request"]:
                                        setattr(resp, "_from_status_request", True)
                                        setattr(resp, "_status_request_frame", str(task["message"]))
                                        setattr(resp, "_status_request_session", event_session)
                                        if read_session is not None:
                                            setattr(resp, "_who4_read_session", read_session)
                                        setattr(resp, "_status_request_at", time.monotonic())
                                if is_serial:
                                    if isinstance(resp, OWNMessage):
                                        self._dispatch_collected_message(
                                            resp,
                                            dispatcher_send,
                                            is_status_request=bool(task["is_status_request"]),
                                        )
                                    continue
                                raw_resp = str(resp)
                                is_anon_who1_reply = (
                                    task["is_status_request"]
                                    and is_who1_anon_dim_req
                                    and _is_matching_anonymous_who1_dim_reply(
                                        req_msg, resp, profile=gw_profile
                                    )
                                )
                                duplicate = self.bus_monitor.has_frame_since(
                                    task_start, direction="rx", raw=raw_resp
                                )
                                if not duplicate:
                                    frame = self.bus_monitor.record_frame(
                                        direction="rx",
                                        raw=raw_resp,
                                        parsed=resp if isinstance(resp, OWNMessage) else None,
                                    )
                                    duplicate = getattr(frame, "is_duplicate", False)
                                if is_anon_who1_reply and (
                                    not still_unclaimed or dispatched_anon_who1_dim_reply
                                ):
                                    # Event session already claimed ``sent_msg`` while
                                    # ``send()`` was in progress (Order A), or an earlier
                                    # anonymous reply in this batch was already dispatched:
                                    # never dispatch a second copy or arm an echo guard (#1158).
                                    continue
                                if duplicate:
                                    # Back-to-back WHO 1 DIM 5/6/7 polls on different sensors
                                    # can return identical anonymous WHERE=0 bytes (e.g.
                                    # ``*#1*0*5*3##`` or ``*#1*0*6*0##``) within BusMonitor's
                                    # 200 ms dedup window. When the event session did not
                                    # already claim this request (``still_unclaimed`` is True),
                                    # dispatch the tagged command-session reply once (#1158).
                                    if is_anon_who1_reply and isinstance(resp, OWNMessage):
                                        dispatched_anon_who1_dim_reply = True
                                        self._record_pending_command_echo(resp)
                                        self._dispatch_collected_message(
                                            resp,
                                            dispatcher_send,
                                            is_status_request=True,
                                        )
                                        continue
                                    # Only the CU that saw the event copy needs the missing
                                    # provenance. Never dispatch a second general bus event.
                                    if (
                                        task["is_status_request"]
                                        and isinstance(resp, OWNMessage)
                                        and str(task["message"]).startswith("*#4*#0#")
                                    ):
                                        source = getattr(resp, "_source_gateway")
                                        listeners = gw_module.four_zone_topology(source).poll_listeners
                                        ref = listeners.get(str(task["message"]))
                                        if ref is not None and (notify := ref()) is not None:
                                            setattr(resp, "_status_request_duplicate", True)
                                            notify(resp)
                                    continue
                                if isinstance(resp, OWNMessage):
                                    if is_anon_who1_reply:
                                        dispatched_anon_who1_dim_reply = True
                                        self._record_pending_command_echo(resp)
                                    self._dispatch_collected_message(
                                        resp,
                                        dispatcher_send,
                                        is_status_request=bool(task["is_status_request"]),
                                    )
                except asyncio.CancelledError:
                    _cancel_written(task, not_written=not sent_to_session)
                    raise
                except Exception:
                    _cancel_written(task, not_written=not sent_to_session)
                    LOGGER.exception(
                        "%s Worker %s: unexpected error while sending `%s`; "
                        "delivery is unconfirmed.",
                        self.log_id,
                        worker_id,
                        task.get("message") if isinstance(task, dict) else task,
                    )
                finally:
                    if isinstance(self.send_buffer, FrameScheduler):
                        self.send_buffer.complete_task(task)
                    else:
                        self.send_buffer.task_done()

                if (
                    hasattr(self.gateway, "profile")
                    and self.gateway.profile.command_queue_delay > 0
                ):
                    await asyncio.sleep(self.gateway.profile.command_queue_delay)
        finally:
            self._active_worker_loops = max(0, self._active_worker_loops - 1)
            if (
                isinstance(self.send_buffer, FrameScheduler)
                and (self._active_worker_loops == 0 or self._terminate_sender)
            ):
                self.send_buffer.clear_status_pause()
            if self._active_worker_loops == 0 or self._terminate_sender:
                # No worker is left to write a status read-back: drop the pending ones.
                echo_watchdog = echo_watchdog_of(self.handler)
                if echo_watchdog is not None:
                    echo_watchdog.cancel_all()
            with contextlib.suppress(Exception):
                await asyncio.shield(_command_session.close())
            _sync_cmd_session_trace(False)
            LOGGER.debug("%s Destroying sending worker %s", self.log_id, worker_id)

    def _prune_expired_command_echoes(self, now: float) -> None:
        """Evict expired one-shot command-session echo markers."""
        while self._pending_command_echoes and self._pending_command_echoes[0][0] <= now:
            self._pending_command_echoes.popleft()

    def _on_pending_command_echo_consumed(self) -> None:
        """Release the post-command echo guard early once all pending echoes arrive."""
        if self._pending_command_echoes or not isinstance(self.send_buffer, FrameScheduler):
            return
        if not self.send_buffer.status_paused:
            self.send_buffer.resume_status_now()
        else:
            self.send_buffer.clear_status_echo_guard()

    def _record_pending_command_echo(self, resp: OWNMessage) -> None:
        """Arm a short status echo guard + one-shot echo marker after an unclaimed command reply (#1158)."""
        if self._terminate_sender:
            return
        _valid_if, raw_if = bus_interface_from_message(resp)
        norm_if: str | None = (
            (raw_if.lstrip("0") or "0") if raw_if.isdigit() else raw_if
        ) if isinstance(raw_if, str) and raw_if else None
        now = time.monotonic()
        self._prune_expired_command_echoes(now)
        self._pending_command_echoes.append(
            (
                now + COMMAND_ANONYMOUS_ECHO_GUARD_S,
                int(getattr(resp, "who", 1) or 1),
                int(getattr(resp, "dimension", 0) or 0),
                norm_if,
                str(resp).strip(),
            )
        )
        if isinstance(self.send_buffer, FrameScheduler):
            self.send_buffer.guard_status_echo(COMMAND_ANONYMOUS_ECHO_GUARD_S)

    def _consume_pending_command_echo_claim(
        self,
        who: int,
        dimension: int,
        expected_iface: str | None,
        *,
        now: float,
    ) -> bool:
        """Consume one matching unexpired command-echo marker for an untagged event claim."""
        self._prune_expired_command_echoes(now)
        for entry in list(self._pending_command_echoes):
            _exp, e_who, e_dim, e_if, _raw = entry
            if e_who == who and e_dim == dimension and e_if == expected_iface:
                self._pending_command_echoes.remove(entry)
                self._on_pending_command_echo_consumed()
                return True
        return False

    def consume_pending_command_echo(self, message: OWNMessage) -> bool:
        """Consume one matching unexpired command-echo marker from an event-session frame."""
        if not self._pending_command_echoes:
            return False
        now = time.monotonic()
        self._prune_expired_command_echoes(now)
        if not self._pending_command_echoes:
            return False
        dim = getattr(message, "dimension", None)
        if (
            getattr(message, "is_valid", True) is False
            or getattr(message, "is_dimension_request", False) is True
            or getattr(message, "is_status_request", False) is True
            or getattr(message, "is_dimension_writing", False) is True
            or getattr(message, "who", None) != 1
            or not isinstance(dim, int)
            or dim not in _ANONYMOUS_REPLY_WHO1_DIMS
            or not message_is_broadcast_where(message)
        ):
            return False
        valid_if, raw_if = bus_interface_from_message(message)
        if not valid_if:
            return False
        norm_if: str | None = (
            (raw_if.lstrip("0") or "0") if raw_if.isdigit() else raw_if
        ) if isinstance(raw_if, str) and raw_if else None
        raw_str = str(message).strip()
        for entry in list(self._pending_command_echoes):
            _exp, e_who, e_dim, e_if, e_raw = entry
            if e_who == 1 and e_dim == dim and e_if == norm_if and e_raw == raw_str:
                self._pending_command_echoes.remove(entry)
                self._on_pending_command_echo_consumed()
                return True
        return False

    def _pause_status_for_anonymous_reply(self, window: float | None = None) -> None:
        """Hold back queued status reads until an immediate-ACK or fast-NACK WHO 1 DIM 5/6/7 window clears.

        On MH202 (010024), MH201 (030644), and L4686SDK (012001), WHO 1 DIMENSION 5/6/7
        reads return ``*#*1##`` immediately while the detector's anonymous ``WHERE=0 / 00 /
        00#4#IF`` event-session reply arrives ~140-170 ms later. On topologies where a query
        to an unused address NACKs faster than ``RECENT_ACKED_DIMENSION_WINDOW_S``, ``window``
        holds ``_TIER_STATUS`` only for the remaining correlation window. Holding ``_TIER_STATUS``
        until either ``claim_in_flight_dimension_where`` consumes the reply or the window
        expires prevents concurrent periodic illuminance polls and motion DIM 5/7 probes from
        overlapping and becoming ambiguous (without delaying user commands).
        """
        if self._terminate_sender or not isinstance(self.send_buffer, FrameScheduler):
            return
        remaining = RECENT_ACKED_DIMENSION_WINDOW_S if window is None else max(0.0, float(window))
        if remaining <= 0.0:
            return
        hold = remaining + 0.02
        prev_until = self.send_buffer._status_resume_at
        self.send_buffer.pause_status(hold)
        if self.send_buffer._status_resume_at > prev_until:
            self._anon_reply_pause_until = self.send_buffer._status_resume_at

    def _pause_status_after_desync(self) -> None:
        """Hold back queued status reads briefly after a gateway command_timeout or FIFO bleed."""
        if getattr(self.handler, "is_zigbee_address_family", False) is True:
            return
        if self._terminate_sender or not isinstance(self.send_buffer, FrameScheduler):
            return
        from . import gateway as gw_module

        backoff = float(
            getattr(gw_module, "STATUS_TIMEOUT_BACKOFF", STATUS_TIMEOUT_BACKOFF)
        )
        if backoff > 0:
            self.send_buffer.pause_status(backoff)

    def _refused_meanwhile(self) -> bool:
        """The refusal flag, read again after an await (it can be set while ``put()`` is suspended)."""
        return self._auth_refused

    def _terminated_meanwhile(self) -> bool:
        """The shutdown flag, read again after an await (it can be set while ``connect()`` is suspended)."""
        return self._terminate_sender

    def stop_after_auth_refusal(self) -> None:
        """Stop every worker and refuse new frames: the gateway refused the password."""
        self._auth_refused = True
        if self._auth_refused_reason is None:
            self._auth_refused_reason = "password_error"
        self.close()
        # A worker in connect()'s retry delay, or holding a dequeued frame while its
        # session reopens, would log in again or write that frame: cancel it (not
        # awaited). A refusal reported from inside a worker returns by itself.
        current = asyncio.current_task()
        for worker in self.sending_workers:
            if not worker.done() and worker is not current:
                worker.cancel()
        # Shut down the queue (waking every suspended producer in put() with
        # QueueShutDown) and drain any remaining items so nothing leaks.
        if isinstance(self.send_buffer, FrameScheduler):
            self.send_buffer.shutdown(immediate=True)
        self._drain_queue()

    def _drain_queue(self) -> None:
        """Take every queued item off the send queue, cancelling its delivery future."""
        while True:
            try:
                task = self.send_buffer.get_nowait()
            except asyncio.QueueEmpty:
                break
            if task is not None:
                _cancel_written(task, not_written=True)
            self.send_buffer.task_done()

    def close(self) -> None:
        """Cancel queued frames and unblock workers."""
        self._terminate_sender = True
        self._sender_stop.set()

        self._drain_queue()

        if isinstance(self.send_buffer, FrameScheduler):
            self.send_buffer._in_flight_targets.clear()
            self.send_buffer._in_flight_status = 0
            self.send_buffer.clear_status_pause()
        self._in_flight_messages.clear()
        self._claimed_in_flight_wheres.clear()
        self._recent_acked_dimension_requests.clear()
        self._anon_reply_pause_until = 0.0
        self._pending_command_echoes.clear()
        self._recent_who1_polls.clear()
        self._recent_who2_polls.clear()

        for _ in range(max(1, len(self.sending_workers))):
            try:
                self.send_buffer.put_nowait(None)
            except (asyncio.QueueFull, Exception):
                pass
