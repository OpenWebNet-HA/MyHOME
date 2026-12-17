"""WHO=1 per-area lighting discovery follow-up for MyHOME gateways.

On large SCS installations (measured on a live MyHomeServer1 with 75 lights across
areas 00 and 1..6), a single general lighting request (``*#1*0##``) can drop
individual actuators (such as an F429 dimmer at ``06``) or truncate under concurrent
bus traffic, whereas per-area status requests (``*#1*00##``, ``*#1*1##``..``*#1*9##``,
``*#1*100##``, and ``*#1*<A>#4#<II>##`` behind an F422 interface) recover every light.

Gateway behaviour verified across all 16 emulated firmware images in
``own-firmware-oracle`` plus live Bus 1 (``F461``, ``F455``) and Bus 2
(``MyHomeServer1``):

- Gen A (``H4684`` ``020054``, ``MH200`` ``020102``): ``*#1*00##`` and ``*#1*100##``
  are rejected with a fast NACK; areas ``1``..``9`` ACK in ~6.0 s when empty.
  ``H4684`` also misformats ``#4#II`` routed frames (Gen A1 ``$06E4`` bug).
- Gen B (``F453``, ``F453AV``, ``MH200N``), Gen C (``F454``, ``F459``), and
  Gen D (``3488``, ``F460`` loopback, ``F461``, ``MyHomeServer1``): ``00``, ``1``..``9``,
  ``100``, and ``#4#II`` all ACK in ~1.0 s when empty.
- Gen C-coso (``MH202`` ``010024``): populated areas ACK in ~1.1 s; empty areas
  return a fast NACK (``*#*0##``) in ~0.51 s, which is a clean empty-area result
  rather than a transport failure.
- Bare-metal ``F455`` (``010102``): populated areas reply in ~1.2-1.6 s while an empty
  area holds the command session for ~10.0 s; the slow-empty circuit breaker stops
  probing unseen areas after the first slow empty read (unless ``force=True``).
- Bare-metal ``MH201`` (``030644``) and ``L4686SDK`` (``012001``): ACK in 2-6 ms and
  stream point statuses on the event/serial session, so each area waits for bus quiet
  before classifying responses or issuing the next area read.
- ``F450`` (``020010``): no WHO=1 support (gated by ``_profile_supports_who_tx(1)``).
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from OWNd.message import OWNLightingCommand

from .const import BUS_ROUTING, DOMAIN, LOGGER, normalize_where
from .frame_safety import resolve_effective_target
from .gateway_resync import LightingResyncManager
from .gateway_sessions import _is_handler_stopping
from .topology import defined_callable
from .where_grammar import bus_interface_from_message

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

WHO1_ALL_AREAS: tuple[str, ...] = (
    "00",
    "1",
    "2",
    "3",
    "4",
    "5",
    "6",
    "7",
    "8",
    "9",
    "100",
)
WHO1_GEN_A_AREAS: tuple[str, ...] = ("1", "2", "3", "4", "5", "6", "7", "8", "9")
WHO1_NO_AREA00_100_MODELS: frozenset[str] = frozenset({"H4684", "MH200"})
WHO1_BROKEN_SUBBUS_MODELS: frozenset[str] = frozenset({"H4684"})
WHO1_EMPTY_AREA_SLOW_THRESHOLD_S: float = 5.0
WHO1_MAX_CONSECUTIVE_TRANSPORT_FAILURES: int = 2

_AREA_ORDER: dict[str, int] = {area: idx for idx, area in enumerate(WHO1_ALL_AREAS)}


@dataclass(frozen=True)
class Who1AreaPlan:
    """Ordered WHO=1 per-area follow-up scopes for a gateway."""

    populated_main: tuple[str, ...]
    populated_subbus: tuple[str, ...]
    unseen_main: tuple[str, ...]


@dataclass(frozen=True)
class _AreaProbeResult:
    """Outcome of one per-area WHO=1 status query."""

    responded: bool
    slow_empty: bool
    transport_failed: bool


def _parse_interface_token(raw: str) -> str | None:
    """Validate and zero-pad an F422 bus interface identifier (``01``..``15``)."""
    if raw.isascii() and raw.isdigit() and 1 <= len(raw) <= 2 and 1 <= int(raw) <= 15:
        return raw.zfill(2)
    return None


def who1_point_scope(message: Any) -> str | None:
    """Return the canonical WHO=1 area scope for a point-to-point lighting frame.

    Returns ``"00"``, ``"1"``..``"9"``, ``"100"``, or ``"<A>#4#<II>"``, or ``None`` for
    non-WHO=1 frames, ZigBee frames, requests, groups, or broadcast frames.
    """
    if getattr(message, "who", None) != 1:
        return None
    if getattr(message, "is_zigbee", False) is True:
        return None
    if (
        getattr(message, "is_status_request", False) is True
        or getattr(message, "is_dimension_request", False) is True
    ):
        return None
    raw_where = getattr(message, "where", None)
    if raw_where is None:
        return None
    where_str = str(raw_where).strip()
    if not where_str or where_str.startswith("#"):
        return None
    valid_bus, msg_iface = bus_interface_from_message(message)
    if not valid_bus or msg_iface == "00":
        return None
    base_part, has_routing, embedded_iface = where_str.partition(BUS_ROUTING)
    if has_routing:
        iface = _parse_interface_token(embedded_iface)
        if iface is None:
            return None
    else:
        iface = msg_iface
    if "#" in base_part:
        return None
    area = LightingResyncManager._point_area(normalize_where(base_part))
    if not area:
        return None
    return LightingResyncManager._area_scope(area, iface)


class _Who1ScopeObserver:
    """Collect point replies once per scope, including bridged and event-only replies."""

    def __init__(self, hass: HomeAssistant, observed: set[str]) -> None:
        self._hass = hass
        self._observed = observed
        self._listeners: dict[str, CALLBACK_TYPE] = {}

    @callback
    def _on_message(self, message: Any) -> None:
        scope = who1_point_scope(message)
        if scope is not None:
            self._observed.add(scope)

    def listen(self, mac: str) -> None:
        """Follow each distinct route until the sweep finishes."""
        if mac and mac not in self._listeners:
            self._listeners[mac] = async_dispatcher_connect(
                self._hass, f"myhome_message_{mac}", self._on_message,
            )

    def close(self) -> None:
        """Release all dispatcher subscriptions."""
        for unsubscribe in self._listeners.values():
            unsubscribe()


def _who1_transmitter(handler: MyHOMEGatewayHandler) -> MyHOMEGatewayHandler:
    """Resolve the route without requiring a currently connected gateway."""
    resolved, _ = resolve_effective_target(handler, OWNLightingCommand.status("0"))
    target: MyHOMEGatewayHandler = resolved or handler
    return target


def observe_who1_scopes(handler: MyHOMEGatewayHandler, observed: set[str]) -> CALLBACK_TYPE:
    """Observe the general request on the owning and transmitting gateways."""
    observer = _Who1ScopeObserver(handler.hass, observed)
    observer.listen(handler.mac)
    observer.listen(_who1_transmitter(handler).mac)
    return observer.close


def _normalize_area_scope(scope: str) -> tuple[str, str | None] | None:
    """Parse an area scope string into ``(base_area, interface)`` if valid."""
    cleaned = scope.strip()
    base_area, has_routing, raw_iface = cleaned.partition(BUS_ROUTING)
    if base_area not in _AREA_ORDER:
        return None
    if not has_routing:
        return base_area, None
    iface = _parse_interface_token(raw_iface)
    if iface is None:
        return None
    return base_area, iface


def _supported_areas(model_key: str, force: bool) -> tuple[str, ...]:
    """Restrict Gen A requests to single-digit areas unless explicitly overridden."""
    return WHO1_GEN_A_AREAS if not force and model_key in WHO1_NO_AREA00_100_MODELS else WHO1_ALL_AREAS


def build_who1_area_plan(
    model_key: str,
    *,
    observed_scopes: Iterable[str],
    known_scopes: Iterable[str],
    force: bool = False,
) -> Who1AreaPlan:
    """Build the ordered WHO=1 area probe plan for ``model_key``.

    Populated main-bus areas are queried first, then populated F422 sub-bus scopes
    (omitted on ``H4684`` unless ``force=True``), then unseen main-bus areas.
    """
    supported_main = _supported_areas(model_key, force)
    supported_main_set = set(supported_main)
    allow_subbus = force or model_key not in WHO1_BROKEN_SUBBUS_MODELS

    seen_main: set[str] = set()
    seen_subbus: set[tuple[str, str]] = set()
    for raw_scope in (*observed_scopes, *known_scopes):
        parsed = _normalize_area_scope(raw_scope)
        if parsed is None:
            continue
        base_area, iface = parsed
        if base_area not in supported_main_set:
            continue
        if iface is None:
            seen_main.add(base_area)
        elif allow_subbus:
            seen_subbus.add((base_area, iface))

    populated_main = tuple(area for area in supported_main if area in seen_main)
    populated_subbus = tuple(
        f"{area}{BUS_ROUTING}{iface}"
        for area, iface in sorted(seen_subbus, key=lambda pair: (pair[1], _AREA_ORDER[pair[0]]))
    )
    unseen_main = tuple(area for area in supported_main if area not in seen_main)
    return Who1AreaPlan(
        populated_main=populated_main,
        populated_subbus=populated_subbus,
        unseen_main=unseen_main,
    )


def _can_probe(handler: MyHOMEGatewayHandler, target: MyHOMEGatewayHandler) -> bool:
    """Only the transmitting gateway needs a live connection during failover."""
    if getattr(target, "is_connected", True) is False or _is_handler_stopping(target):
        return False
    for gateway in (handler, target):
        entry = getattr(gateway, "config_entry", None)
        state = getattr(entry, "state", None)
        if state is ConfigEntryState.UNLOAD_IN_PROGRESS or (
            state is ConfigEntryState.NOT_LOADED
            and getattr(getattr(entry, "runtime_data", None), "gateway", None) is not gateway
        ):
            return False
    return True


def who1_area_target(
    handler: MyHOMEGatewayHandler, *, force: bool = False
) -> MyHOMEGatewayHandler | None:
    """Return the connected SCS transmitter, allowing an offline primary to use standby."""
    target = _who1_transmitter(handler)
    if (
        not _can_probe(handler, target)
        or getattr(target, "is_zigbee_address_family", False) is True
        or (not force and not target._profile_supports_who_tx(1))
    ):
        return None
    return target


def _reserve_area_sweep(
    handler: MyHOMEGatewayHandler, target: MyHOMEGatewayHandler, scope: str
) -> list[Callable[[object], None]]:
    """Suppress status echoes on every listener sharing the transmitting bus."""
    peers = [handler, target]
    groups = {getattr(peer, "bus_group", None) for peer in peers}
    groups.discard(None)
    if groups:
        for entry in handler.hass.config_entries.async_entries(DOMAIN):
            gateway = getattr(getattr(entry, "runtime_data", None), "gateway", None)
            if gateway is not None and getattr(gateway, "bus_group", None) in groups:
                peers.append(gateway)
    managers = {getattr(peer, "_resync_manager", None) for peer in peers}
    return [
        manager.reserve_own_sweep(scope)
        for manager in managers
        if isinstance(manager, LightingResyncManager)
    ]


def _classify_written(written: object, scope: str) -> tuple[bool, bool, bool, bool, float | None]:
    """Extract delivery flags and on-wire RTT from a command future.

    Returns ``(answered, transport_failed, command_timeout, collected_match, wire_elapsed)``.
    """
    if not isinstance(written, asyncio.Future):
        return False, False, False, False, None

    resolved_clean = written.done() and not written.cancelled() and written.exception() is None
    wire_elapsed: float | None = None
    if resolved_clean:
        val = written.result()
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            wire_elapsed = max(0.0, time.monotonic() - float(val))

    not_written = getattr(written, "_not_written", False) is True
    gateway_nack = getattr(written, "_gateway_nack", False) is True
    if gateway_nack and wire_elapsed is None:
        latency_ms = getattr(written, "_cmd_latency_ms", None)
        if isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool):
            wire_elapsed = max(0.0, float(latency_ms) / 1000.0)
    command_timeout = getattr(written, "_command_timeout", False) is True
    gateway_desync = getattr(written, "_gateway_desync", False) is True
    collected = getattr(written, "_collected_responses", None)
    collected_match = isinstance(collected, list) and any(
        who1_point_scope(msg) == scope for msg in collected
    )
    has_exception = written.done() and not written.cancelled() and written.exception() is not None
    transport_failed = (
        not_written
        or gateway_desync
        or has_exception
        or (written.cancelled() and not gateway_nack and not command_timeout)
    )
    answered = resolved_clean or gateway_nack
    return answered, transport_failed, command_timeout, collected_match, wire_elapsed


async def _probe_who1_area(
    handler: MyHOMEGatewayHandler,
    scope: str,
    replies: set[str],
    target: MyHOMEGatewayHandler,
) -> _AreaProbeResult:
    """Send one ``*#1*<scope>##`` query, wait for bus quiet, and classify the outcome."""
    replies.discard(scope)
    cmd = OWNLightingCommand.status(scope)
    bindings = _reserve_area_sweep(handler, target, scope)
    written: object = None
    try:
        written = await handler.send_status_request(cmd)
    finally:
        for bind in bindings:
            bind(written)
    try:
        await handler._wait_for_write(written, cmd)
    except asyncio.CancelledError:
        if isinstance(written, asyncio.Future):
            written.cancel()
        raise

    answered, transport_failed, command_timeout, collected_match, wire_elapsed = (
        _classify_written(written, scope)
    )
    gateway_busy = isinstance(written, asyncio.Future) and (
        getattr(written, "_gateway_busy", False) is True
    )

    if not transport_failed and _can_probe(handler, target):
        await target._wait_for_bus_quiet(time.monotonic())

    responded = collected_match or scope in replies
    slow_empty = (
        not responded
        and not gateway_busy
        and (
            command_timeout
            or (
                answered
                and wire_elapsed is not None
                and wire_elapsed >= WHO1_EMPTY_AREA_SLOW_THRESHOLD_S
            )
        )
    )
    return _AreaProbeResult(
        responded=responded,
        slow_empty=slow_empty,
        transport_failed=transport_failed,
    )


async def async_sweep_who1_areas(
    handler: MyHOMEGatewayHandler,
    *,
    observed_scopes: Iterable[str] = (),
    force: bool = False,
    restart_subbus: tuple[str, ...] | None = None,
) -> list[str]:
    """Query WHO=1 lighting areas to catch actuators dropped by ``*#1*0##``.

    On an established plant, ``restart_subbus`` limits discovery to the supplied
    F422 scopes from before the general sweep. Return the scopes queried.
    """
    target = who1_area_target(handler, force=force)
    if target is None:
        return []

    plan = build_who1_area_plan(
        getattr(target, "_model_key", ""),
        observed_scopes=observed_scopes if restart_subbus is None else (),
        known_scopes=handler._known_light_areas() if restart_subbus is None else restart_subbus,
        force=force,
    )
    if restart_subbus is not None:
        plan = Who1AreaPlan((), plan.populated_subbus, ())
    replies: set[str] = set()
    observer = _Who1ScopeObserver(handler.hass, replies)
    queried: list[str] = []
    consecutive_failures = 0
    saw_slow_empty = False
    # Startup already reserved an epoch before it released discovery waiters.
    begin = defined_callable(handler, "_begin_sweep")
    end = defined_callable(handler, "_end_sweep")
    task = asyncio.current_task()
    claimed: list[MyHOMEGatewayHandler] = []

    def claim(gateway: MyHOMEGatewayHandler) -> bool:
        # A cancelled startup sweep may still be unwinding when a manual sweep starts.
        active = gateway._who1_area_sweep_task
        if active is not None and not active.cancelling():
            return False
        gateway._who1_area_sweep_task = task
        claimed.append(gateway)
        return True

    if not claim(handler):
        return []
    reserved = getattr(handler, "_who1_area_followup_task", None) is task
    epoch = begin() if not reserved and begin and end else None
    try:
        observer.listen(handler.mac)
        observer.listen(target.mac)
        for is_unseen, scopes in (
            (False, (*plan.populated_main, *plan.populated_subbus)),
            (True, plan.unseen_main),
        ):
            if is_unseen and saw_slow_empty and not force:
                LOGGER.info(
                    "%s Stopping unseen WHO=1 area probes: gateway holds empty areas >= %.0fs",
                    handler.log_id,
                    WHO1_EMPTY_AREA_SLOW_THRESHOLD_S,
                )
                break
            for scope in scopes:
                target = who1_area_target(handler, force=force)
                if target is None or (target not in claimed and not claim(target)):
                    return queried
                # A switch to a Gen A transmitter can invalidate the original plan.
                model = getattr(target, "_model_key", "")
                area, routed, _ = scope.partition(BUS_ROUTING)
                if area not in _supported_areas(model, force) or (
                    routed and not force and model in WHO1_BROKEN_SUBBUS_MODELS
                ):
                    continue
                observer.listen(target.mac)
                queried.append(scope)
                result = await _probe_who1_area(handler, scope, replies, target)
                if result.transport_failed:
                    consecutive_failures += 1
                    if consecutive_failures >= WHO1_MAX_CONSECUTIVE_TRANSPORT_FAILURES:
                        LOGGER.debug(
                            "%s Stopping WHO=1 area discovery after %d consecutive transport failures",
                            handler.log_id,
                            consecutive_failures,
                        )
                        return queried
                else:
                    consecutive_failures = 0
                if result.slow_empty:
                    saw_slow_empty = True
                    if is_unseen and not force:
                        LOGGER.info(
                            "%s Stopping remaining unseen WHO=1 area probes after slow empty area %s",
                            handler.log_id,
                            scope,
                        )
                        return queried
    except asyncio.QueueShutDown:
        return queried
    finally:
        for gateway in claimed:
            if gateway._who1_area_sweep_task is task:
                gateway._who1_area_sweep_task = None
        observer.close()
        if epoch is not None and end:
            end(epoch)
    return queried
