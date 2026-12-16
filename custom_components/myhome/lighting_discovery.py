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
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from OWNd.message import OWNLightingCommand

from .const import BUS_ROUTING, LOGGER, normalize_where
from .gateway_resync import LightingResyncManager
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
    """Validate and zero-pad an F422 bus interface identifier (``00``..``15``)."""
    if raw.isascii() and raw.isdigit() and 1 <= len(raw) <= 2 and int(raw) <= 15:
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
    if not valid_bus:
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


def observe_who1_scopes(
    hass: HomeAssistant,
    mac: str,
    observed: set[str],
) -> CALLBACK_TYPE:
    """Subscribe to ``myhome_message_<mac>`` and record WHO=1 point-to-point area scopes."""

    @callback
    def _on_message(message: Any) -> None:
        scope = who1_point_scope(message)
        if scope is not None:
            observed.add(scope)

    return async_dispatcher_connect(hass, f"myhome_message_{mac}", _on_message)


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
    supported_main = (
        WHO1_ALL_AREAS
        if force or model_key not in WHO1_NO_AREA00_100_MODELS
        else WHO1_GEN_A_AREAS
    )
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


def _is_handler_stopping(handler: MyHOMEGatewayHandler, *, start_connected: bool) -> bool:
    """Return True when the gateway handler is unloading, disconnected, or shut down."""
    if start_connected and getattr(handler, "is_connected", True) is False:
        return True
    workers = getattr(handler, "sending_workers", None)
    return (
        getattr(handler, "_terminate_listener", False) is True
        or getattr(handler, "_auth_refused", False) is True
        or getattr(handler, "_terminate_sender", False) is True
        or getattr(getattr(handler, "send_buffer", None), "_is_shutdown", False) is True
        or (
            isinstance(workers, list)
            and bool(workers)
            and all(isinstance(worker, asyncio.Task) and worker.done() for worker in workers)
        )
    )


def _classify_written(written: object, scope: str) -> tuple[bool, bool, bool, bool, float | None]:
    """Extract delivery flags and on-wire RTT from a command future.

    Returns ``(resolved_clean, transport_failed, command_timeout, collected_match, wire_elapsed)``.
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
    return resolved_clean, transport_failed, command_timeout, collected_match, wire_elapsed


async def _probe_who1_area(
    handler: MyHOMEGatewayHandler,
    scope: str,
    replies_by_scope: dict[str, int],
    *,
    start_connected: bool,
) -> _AreaProbeResult:
    """Send one ``*#1*<scope>##`` query, wait for bus quiet, and classify the outcome."""
    before_count = replies_by_scope.get(scope, 0)
    cmd = OWNLightingCommand.status(scope)
    written: object = await handler.send_status_request(cmd)
    resync_mgr = getattr(handler, "_resync_manager", None)
    if isinstance(resync_mgr, LightingResyncManager):
        resync_mgr.register_own_sweep(scope, written)
    await handler._wait_for_write(written, cmd)

    resolved_clean, transport_failed, command_timeout, collected_match, wire_elapsed = (
        _classify_written(written, scope)
    )
    gateway_busy = isinstance(written, asyncio.Future) and (
        getattr(written, "_gateway_busy", False) is True
    )

    if not transport_failed and not _is_handler_stopping(handler, start_connected=start_connected):
        await handler._wait_for_bus_quiet(time.monotonic())

    responded = collected_match or replies_by_scope.get(scope, 0) > before_count
    slow_empty = (
        not responded
        and not gateway_busy
        and (
            command_timeout
            or (
                resolved_clean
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
) -> list[str]:
    """Query WHO=1 lighting areas to catch actuators dropped by ``*#1*0##``.

    Returns the list of area scopes queried during this pass.
    """
    if getattr(handler, "is_zigbee_address_family", False) is True:
        return []
    if not force and not handler._profile_supports_who_tx(1):
        return []
    start_connected = getattr(handler, "is_connected", None) is True
    if _is_handler_stopping(handler, start_connected=start_connected):
        return []

    plan = build_who1_area_plan(
        getattr(handler, "_model_key", ""),
        observed_scopes=observed_scopes,
        known_scopes=handler._known_light_areas(),
        force=force,
    )
    replies_by_scope: dict[str, int] = {}

    @callback
    def _on_message(message: Any) -> None:
        scope = who1_point_scope(message)
        if scope is not None:
            replies_by_scope[scope] = replies_by_scope.get(scope, 0) + 1

    unsub = async_dispatcher_connect(
        handler.hass,
        f"myhome_message_{handler.mac}",
        _on_message,
    )
    queried: list[str] = []
    consecutive_failures = 0
    saw_slow_empty = False
    try:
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
                if _is_handler_stopping(handler, start_connected=start_connected):
                    return queried
                queried.append(scope)
                result = await _probe_who1_area(
                    handler,
                    scope,
                    replies_by_scope,
                    start_connected=start_connected,
                )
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
        unsub()
    return queried
