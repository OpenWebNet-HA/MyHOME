"""Shared serial transport runtime and session adapters for USB OpenZigBee gateways."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import inspect
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from OWNd.exceptions import OWNError
from OWNd.message import OWNMessage
from OWNd.transport.serial import AsyncSerialTransport

from .bus_monitor import redact_raw_bus_frame

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

__all__ = [
    "SERIAL_RECONNECT_BACKOFF_STEPS",
    "SerialCommandAdapter",
    "SerialEventAdapter",
    "SharedSerialRuntime",
]

# Exponential backoff matching OWNd AsyncSerialTransport.RECONNECT_BACKOFF_STEPS
# so failed initial connects and USB unplugs share one bounded retry cadence.
SERIAL_RECONNECT_BACKOFF_STEPS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 10.0)


class SharedSerialRuntime:
    """Owns the single ``AsyncSerialTransport`` shared by event and command adapters."""

    def __init__(
        self,
        handler: MyHOMEGatewayHandler,
        port: str,
        baudrate: int,
        logger: logging.Logger,
    ) -> None:
        """Initialize the shared serial runtime for ``handler``."""
        self.handler = handler
        self.port = port
        self.baudrate = baudrate
        self._logger = logger
        self._lock = asyncio.Lock()
        self._refcount = 0
        self._preflight_held = False
        self._state_callbacks: set[Callable[[bool], None]] = set()
        self.unparsed_raw_frames: collections.deque[str] = collections.deque(maxlen=100)
        transport_kwargs: dict[str, Any] = {
            "port": port,
            "baudrate": baudrate,
            "log_id": handler.log_id,
            "logger": logger,
            "gateway": handler.profile,
            "on_state_change": self._fanout_state_change,
            "raw_frame_callback": self._on_raw_frame,
            "busy_retry": True,
        }
        transport_params = inspect.signature(AsyncSerialTransport).parameters
        if "auto_restore_supervisor" in transport_params:
            transport_kwargs["auto_restore_supervisor"] = False
        if "reconnect" in transport_params:
            transport_kwargs["reconnect"] = False
        self.transport = AsyncSerialTransport(**transport_kwargs)

    def _fanout_state_change(self, connected: bool) -> None:
        for cb in tuple(self._state_callbacks):
            cb(connected)

    def _on_raw_frame(self, first: str, second: str | None = None) -> None:
        """Record every raw ``##`` token once in ``BusMonitor``."""
        direction, raw = ("rx", first) if second is None else (first, second)
        raw_clean = str(raw).strip()
        if direction.lower() == "tx" and raw_clean in ("*13*65*##", "*13*66*##"):
            zb_inv = getattr(self.handler, "zigbee_inventory", None)
            note_fn = getattr(zb_inv, "note_rf_broadcast_sent", None)
            if callable(note_fn):
                note_fn()
        try:
            parsed = OWNMessage.parse(raw, gateway=self.handler.profile)
        except (ValueError, IndexError, TypeError):
            parsed = None
        if parsed is None:
            self.unparsed_raw_frames.append(redact_raw_bus_frame(raw_clean))
        self.handler.bus_monitor.record_frame(direction=direction, raw=raw, parsed=parsed)

    async def _acquire_internal(
        self,
        *,
        adopt_preflight: bool = False,
        already_held: bool = False,
    ) -> tuple[bool, bool]:
        """Acquire or retain a reference, returning ``(connected, held)``."""
        async with self._lock:
            if already_held:
                if self.transport.is_connected:
                    return True, True
                return await self.transport.connect(), True
            if adopt_preflight and self._preflight_held:
                self._preflight_held = False
                if self.transport.is_connected:
                    return True, True
                ok = await self.transport.connect()
                if not ok:
                    self._refcount = max(0, self._refcount - 1)
                return ok, ok
            if self.transport.is_connected:
                self._refcount += 1
                return True, True
            ok = await self.transport.connect()
            if ok:
                self._refcount += 1
            return ok, ok

    async def acquire(
        self, *, adopt_preflight: bool = False, already_held: bool = False
    ) -> bool:
        """Acquire a reference to the shared serial transport, connecting if closed."""
        ok, _ = await self._acquire_internal(
            adopt_preflight=adopt_preflight,
            already_held=already_held,
        )
        return ok

    async def release(self, *, force_disconnect: bool = False) -> None:
        """Release a transport reference and disconnect once no holder remains or forced."""
        async with self._lock:
            if self._refcount > 0:
                self._refcount -= 1
            if force_disconnect or (self._refcount == 0 and not self._preflight_held):
                await self.transport.disconnect()

    async def disconnect_unhealthy(self) -> None:
        """Disconnect an unhealthy transport even when other adapters hold references."""
        async with self._lock:
            if not self.transport.is_connected:
                await self.transport.disconnect()

    async def shutdown(self) -> None:
        """Drop all references and close the underlying serial transport."""
        async with self._lock:
            self._preflight_held = False
            self._refcount = 0
            await self.transport.disconnect()

    async def test_connection(self) -> dict[str, Any]:
        """Connect during setup preflight and keep the open port for ``SerialEventAdapter``."""
        async with self._lock:
            if self.transport.is_connected:
                return {"Success": True, "Message": "connected"}
            was_preflight = self._preflight_held
            ok = await self.transport.connect()
            if not ok:
                if was_preflight:
                    self._preflight_held = False
                    self._refcount = max(0, self._refcount - 1)
                reason = (
                    getattr(self.transport.last_error, "reason", None)
                    or "cannot_connect"
                )
                return {"Success": False, "Message": reason}
            if not was_preflight:
                self._refcount += 1
            self._preflight_held = True
            return {"Success": True, "Message": "connected"}

    def create_event_session(
        self, *, on_state_change: Callable[[bool], None] | None = None
    ) -> SerialEventAdapter:
        """Create an ``OWNEventSession``-compatible adapter over the shared runtime."""
        return SerialEventAdapter(self, on_state_change=on_state_change)

    def create_command_session(self) -> SerialCommandAdapter:
        """Create an ``OWNCommandSession``-compatible adapter over the shared runtime."""
        return SerialCommandAdapter(self)


class SerialEventAdapter:
    """``OWNEventSession``-compatible adapter fed by ``AsyncSerialTransport`` listeners."""

    def __init__(
        self,
        runtime: SharedSerialRuntime,
        *,
        on_state_change: Callable[[bool], None] | None = None,
    ) -> None:
        """Initialize the serial event session adapter."""
        self._runtime = runtime
        self._on_state_change = on_state_change
        self._queue: asyncio.Queue[OWNMessage | str | None] = asyncio.Queue()
        self._unsub: Callable[[], None] | None = None
        self._held = False
        self._closed = False
        self._notified_connected = False
        self._reconnect_attempt = 0
        self._wake_event = asyncio.Event()

    @property
    def is_connected(self) -> bool:
        """Return True while the shared serial transport is connected."""
        return bool(self._runtime.transport.is_connected)

    @property
    def is_session_open(self) -> bool:
        """Return True while this adapter holds an open, active transport."""
        return (
            self._held
            and not self._closed
            and bool(self._runtime.transport.is_connected)
        )

    def _ensure_subscriptions(self) -> None:
        self._runtime._state_callbacks.add(self._handle_state)
        if self._unsub is None:
            self._unsub = self._runtime.transport.register_listener(
                self._queue.put_nowait
            )

    def _clear_subscriptions(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        self._runtime._state_callbacks.discard(self._handle_state)

    def _handle_state(self, connected: bool) -> None:
        if self._closed or (connected and (not self._held or self._notified_connected)):
            return
        self._notified_connected = connected
        if connected:
            self._reconnect_attempt = 0
            self._wake_event.set()
        if self._on_state_change is not None:
            self._on_state_change(connected)
        if not connected:
            self._queue.put_nowait(None)

    async def connect(self) -> dict[str, Any]:
        """Adopt preflight or open the shared serial transport and start receiving."""
        self._closed = False
        self._ensure_subscriptions()
        ok, held = await self._runtime._acquire_internal(
            adopt_preflight=not self._held,
            already_held=self._held,
        )
        self._held = held
        if ok:
            self._reconnect_attempt = 0
            self._notified_connected = True
            return {"Success": True, "Message": "connected"}
        if not self._held:
            self._clear_subscriptions()
        reason = (
            getattr(self._runtime.transport.last_error, "reason", None)
            or "cannot_connect"
        )
        return {"Success": False, "Message": reason}

    async def _wait_reconnect_backoff(self, delay: float) -> None:
        """Wait up to ``delay`` seconds, returning early on reconnect or close."""
        self._wake_event.clear()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(delay):
                await self._wake_event.wait()

    async def get_next(self) -> OWNMessage | str | None:
        """Return the next inbound OpenWebNet message or ``None`` on disconnect."""
        if self._closed:
            return None
        if not self.is_connected and self._queue.empty():
            delay = SERIAL_RECONNECT_BACKOFF_STEPS[
                min(self._reconnect_attempt, len(SERIAL_RECONNECT_BACKOFF_STEPS) - 1)
            ]
            self._reconnect_attempt += 1
            await self._wait_reconnect_backoff(delay)
            if not self._closed and (not self._held or not self.is_connected):
                self._ensure_subscriptions()
                ok, held = await self._runtime._acquire_internal(
                    already_held=self._held,
                )
                self._held = held
                if not self._held:
                    self._clear_subscriptions()
                if ok:
                    self._reconnect_attempt = 0
                    self._handle_state(True)
            return None
        return await self._queue.get()

    async def close(self) -> None:
        """Unsubscribe from transport listeners and release the runtime reference."""
        was_closed = self._closed
        self._closed = True
        self._notified_connected = False
        self._reconnect_attempt = 0
        self._clear_subscriptions()
        self._wake_event.set()
        if was_closed:
            return
        self._queue.put_nowait(None)
        unhealthy = not self.is_connected
        if self._held:
            self._held = False
            await self._runtime.release(force_disconnect=unhealthy)
        elif unhealthy:
            await self._runtime.disconnect_unhealthy()


class SerialCommandAdapter:
    """``OWNCommandSession``-compatible adapter sharing ``SharedSerialRuntime``."""

    def __init__(self, runtime: SharedSerialRuntime) -> None:
        """Initialize the serial command session adapter."""
        self._runtime = runtime
        self._held = False

    @property
    def is_connected(self) -> bool:
        """Return True while the shared serial transport is connected."""
        return bool(self._runtime.transport.is_connected)

    @property
    def is_session_open(self) -> bool:
        """Return True while this adapter holds an open transport."""
        return self._held and bool(self._runtime.transport.is_connected)

    @property
    def last_error(self) -> OWNError | None:
        """Return the last transport error observed on the serial link."""
        return self._runtime.transport.last_error

    async def connect(self) -> dict[str, Any]:
        """Acquire a reference to the shared serial transport."""
        if self._held:
            if self._runtime.transport.is_connected:
                return {"Success": True, "Message": "connected"}
            ok = await self._runtime.acquire(already_held=True)
        else:
            ok = await self._runtime.acquire()
            self._held = ok
        if ok:
            return {"Success": True, "Message": "connected"}
        reason = (
            getattr(self._runtime.transport.last_error, "reason", None)
            or "cannot_connect"
        )
        return {"Success": False, "Message": reason}

    async def send(
        self,
        message: str | OWNMessage,
        is_status_request: bool = False,
        *,
        timeout: float | None = None,
        raise_on_error: bool = False,
    ) -> list[OWNMessage | str] | bool | None:
        """Send an OpenWebNet command over the shared serial transport."""
        return await self._runtime.transport.send(
            message,
            is_status_request=is_status_request,
            timeout=timeout,
            raise_on_error=raise_on_error,
        )

    async def close(self) -> None:
        """Release the adapter's reference on the shared serial transport."""
        if self._held:
            self._held = False
            await self._runtime.release()
