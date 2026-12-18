"""Matrix routing addresses of the WHO=16 sound system.

Amplifier addresses are ``EA`` (environment digit, amplifier digit), and the
F441M routes per environment with a ``1ES`` pseudo address.  These helpers are
pure functions of an address, kept apart from the entities that use them.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.core import callback
from OWNd.message import OWNSoundDiffusionCommand

from .const import CONF_SOURCE_SLOTS
from .discovery import Address, KnownDevices
from .media_player_power import WAKE_ECHO_WINDOW
from .sound_source import who22_source_id
from .where_grammar import bus_interface_from_message, who22_event_zone

# Maximum time an un-ACKed (still queued) WHO=22 disconnect echo stays live
# before pruning, preventing >3 s command-queue backlogs from prematurely
# expiring self-echoes while bounding memory if a write callback never arrives.
_WHO22_ECHO_PENDING_CAP = 60.0


@dataclass
class PendingWho22Echo:
    """In-flight WHO=22 all-sources disconnect self-echo for an output environment."""

    enqueued_at: float
    written_at: float | None = None

# WHO=22 WHAT base codes that confirm an active area-to-source route
# (bt_multi disassembly & H/L4684 / MH202 traces):
# 2 = confirmed ON ("Source turned on", ownkb:claim:c002711),
# 23 = BUSY / occupying source reply (observed in H/L4684 & H4890 traces
# when an occupying source replies 23#4#<area> to a channel request,
# matching *16*3*1ES##). Unconfirmed pre-arbitration WHAT 21 (Channel
# Request) and WHAT 1 (Command) are excluded so rejected arbitration
# requests never tear down playing streams or groups.
_WHO22_ACTIVE_AREA_WHAT_CODES = ("2", "23")


def zone_environment(zone: str) -> str | None:
    """Return the environment (room) an amplifier address belongs to.

    Amplifier addresses are ``EA`` — environment digit followed by the
    amplifier number within that environment (``23`` = environment 2,
    amplifier 3).  The F441M ties environments to its outputs one to one
    (OUT n serves environment n), which is why matrix routing is announced
    per environment, not per amplifier.

    The WHO=16 WHERE table only knows two-digit amplifiers (``01``-``99``),
    and OWNd hands the address through unpadded.  Anything else — the general
    address ``0``, an environment command ``#E`` or a hand-written ``1`` — has
    no environment we can be sure of, so ``None`` is returned rather than a
    guess that could switch the wrong room.
    """
    if len(zone) == 2 and zone.isdigit():
        return zone[0]
    return None


def routing_address(zone: str, source: int) -> str | None:
    """Return the pseudo address that routes ``zone``'s environment to ``source``.

    The address is ``1`` + environment + source: zone ``23`` (environment 2)
    on source 2 gives ``122``, and on source 1 ``121`` — exactly what a wall
    panel puts on the bus when it switches that room's source.

    Returns ``None`` when the zone has no routing address: source outside
    ``1..CONF_SOURCE_SLOTS``, not a two-digit amplifier (see
    :func:`zone_environment`), or environment 0 (amplifiers ``01``-``09``),
    where ``10S`` is the source device address itself.
    """
    if isinstance(source, bool) or not 1 <= source <= CONF_SOURCE_SLOTS:
        return None
    environment = zone_environment(zone)
    if environment is None or environment == "0":
        return None
    return f"1{environment}{source}"


def parse_routing_address(pseudo: str) -> tuple[int, str] | None:
    """Split a ``1ES`` matrix routing address into ``(source, environment)``.

    ``10S`` is not a routing address but a source device (``101``-``109``),
    so environment 0 is excluded.  The source digit is returned as sent, even
    outside S1-S4: the frame is still a routing frame and must not fall
    through to zone discovery as a phantom amplifier ``1ES``.

    Returns ``None`` when ``pseudo`` is not a routing address.
    """
    if len(pseudo) == 3 and pseudo[0] == "1" and pseudo.isdigit() and pseudo[1] != "0":
        return int(pseudo[2]), pseudo[1]
    return None


def route_pseudo_zones(router: Any) -> Callable[[Any, Address, KnownDevices], bool]:
    """Stereo-module pseudo zones (10x-14x) select the source for an environment."""

    @callback
    def handler(message: Any, address: Address, known: KnownDevices) -> bool:
        parsed = parse_routing_address(address.where)
        if parsed is None:
            return False
        _source, environment = parsed
        zones = [
            player_id
            for player_id in known
            if zone_environment(player_id.split("#")[0]) == environment
        ]
        if zones:
            router.publish("16", zones, message)
        return True

    return handler


def parse_who22_routing(message: Any) -> tuple[int, str] | None:
    """Extract ``(source, environment)`` from a WHO=22 area-source routing event.

    Dual-stack gateways (such as the H/L4684 on FW 5.0) sometimes omit or
    mis-translate the WHO=16 ``*16*3*1ES##`` pseudo-zone frame when an
    amplifier wakes up on its stored source, while ``bt_multi`` still emits the
    canonical WHO=22 confirmed active-source notification
    ``*22*2#4#<area>*5#2#<S>##`` or occupying-source reply
    ``*22*23#4#<area>*5#2#<S>##``.

    Only area-scoped confirmed active source frames (``<cmd>#4#<area>`` with
    ``<cmd>`` in ``2``, ``23`` and ``<area>`` in ``1``-``9``) are matched;
    general area ``0``, unconfirmed arbitration requests/commands (``21``,
    ``1``), and inactive notifications (``22#4#<area>``) are ignored.
    """
    if str(getattr(message, "who", "")) != "22":
        return None
    raw_what = getattr(message, "what", None)
    if raw_what is None:
        return None
    what_str = str(raw_what)
    if "#" in what_str:
        what_parts = what_str.split("#")
    else:
        what_param = getattr(message, "what_param", None)
        if what_param is None:
            what_param = getattr(message, "_what_param", None)
        what_parts = [what_str, *(str(p) for p in (what_param or []))]
    if (
        len(what_parts) != 3
        or what_parts[0] not in _WHO22_ACTIVE_AREA_WHAT_CODES
        or what_parts[1] != "4"
        or len(what_parts[2]) != 1
        or not what_parts[2].isdigit()
        or what_parts[2] == "0"
    ):
        return None

    source = who22_source_id(message)
    if source is None:
        return None
    return source, what_parts[2]


def parse_who22_zone_routing(message: Any) -> tuple[int, str] | None:
    """Extract ``(source, environment)`` from a zone-addressed WHO=22 ``WHAT 35`` route.

    Matches ``*22*35#4#<matrix_area>#<source>*3#A#P##`` using OWNd's public
    ``is_route_source``, ``requested_source``, and ``matrix_area`` properties
    (only reading ``requested_source`` when ``is_route_source`` is ``True``, so
    no deprecation warning is emitted on ``WHAT 1`` power-on frames).
    """
    if str(getattr(message, "who", "")) != "22":
        return None
    if getattr(message, "is_route_source", False) is not True:
        return None
    source = getattr(message, "requested_source", None)
    area = getattr(message, "matrix_area", None)
    if (
        isinstance(source, int)
        and not isinstance(source, bool)
        and source >= 1
        and isinstance(area, int)
        and not isinstance(area, bool)
        and 1 <= area <= 9
    ):
        return source, str(area)
    return None


def who22_routing_listener(
    router: Any,
    known: Iterable[str],
    *,
    target_who: str = "16",
    media_players: Mapping[str, Any] | None = None,
) -> Callable[[Any], None]:
    """Forward WHO=22 area-source routing events to the environment's audio zones."""

    @callback
    def listener(message: Any) -> None:
        parsed = parse_who22_routing(message)
        addressed_zone: str | None = None
        if parsed is None:
            parsed = parse_who22_zone_routing(message)
            if parsed is None:
                return
            addressed_zone = who22_event_zone(message)
        _source, environment = parsed
        by_device_id = (
            {
                getattr(player, "_device_id", ""): player
                for player in media_players.values()
            }
            if media_players
            else {}
        )
        by_where = (
            {
                getattr(player, "_where", ""): player
                for player in media_players.values()
            }
            if media_players
            else {}
        )
        zones: list[str] = []
        for player_id in known:
            raw_where = player_id.split("#", 1)[0].split("-")[-1]
            player = by_device_id.get(player_id) or by_where.get(raw_where)
            if (
                target_who == "22"
                and addressed_zone is not None
                and (
                    raw_where == addressed_zone
                    or (
                        player is not None
                        and getattr(player, "_where", None) == addressed_zone
                    )
                )
            ):
                continue
            env_fn = (
                getattr(player, "_matrix_environment", None)
                if player is not None
                else None
            )
            zone_env = (
                env_fn()
                if callable(env_fn)
                else zone_environment(player_id.split("#")[0])
            )
            if zone_env == environment:
                zones.append(player_id)
        if zones:
            router.publish(target_who, zones, message)

    return listener


def parse_source_off_address(message: Any) -> str | None:
    """Return the WHO=16 source address (``"10S"``) if ``message`` powers a source OFF.

    Matches both WHO=16 (``*16*13*10S##``, ``*16*10*10S##``) and WHO=22
    (``*22*0#4#<area>*2#S##``, ``*#22*5#2#S*12*0*...##``) source power-off
    events so non-tuner matrix inputs (such as streamer inputs without a
    :class:`~.sound_source.MyHOMESoundSource` entity) still evict stale
    ``*16*3*10S##`` stamps from ``runtime.routing_recent``.
    """
    if getattr(message, "is_off", False) is not True:
        return None
    who = str(getattr(message, "who", ""))
    if who == "16":
        iface_ok, bus_iface = bus_interface_from_message(message)
        if not iface_ok or bus_iface is not None:
            return None
        where = str(getattr(message, "where", "") or "")
        if (
            len(where) == 3
            and where.startswith("10")
            and where.isascii()
            and where.isdigit()
            and where[2] != "0"
        ):
            return where
        return None
    if who == "22":
        source_id = who22_source_id(message)
        if source_id is not None and 1 <= source_id <= 9:
            return str(100 + source_id)
    return None


def _who22_areas_for_eviction(message: Any) -> tuple[str, ...]:
    """Return output environment digit(s) ``"1"``..``"9"`` affected by a WHO=22 OFF event."""
    area = getattr(message, "output_area", None)
    if isinstance(area, int) and not isinstance(area, bool) and 1 <= area <= 9:
        return (str(area),)
    return tuple(str(i) for i in range(1, 10))


def _is_who22_echo_expired(entry: PendingWho22Echo, now: float) -> bool:
    """Return True if ``entry`` exceeded its pending cap or post-write echo window."""
    if entry.written_at is None:
        return now - entry.enqueued_at >= _WHO22_ECHO_PENDING_CAP
    return now - entry.written_at >= WAKE_ECHO_WINDOW


def record_who22_disconnect_echo(
    echoes: dict[str, deque[PendingWho22Echo]],
    env: str,
    now: float,
) -> PendingWho22Echo:
    """Record one expected self-echo for a WHO=22 disconnect frame in ``env``."""
    queue = echoes.setdefault(env, deque())
    while queue and _is_who22_echo_expired(queue[0], now):
        queue.popleft()
    pending = PendingWho22Echo(enqueued_at=now)
    queue.append(pending)
    return pending


def discard_who22_disconnect_echo(
    echoes: dict[str, deque[PendingWho22Echo]],
    env: str,
    pending: PendingWho22Echo,
) -> None:
    """Remove the exact ``pending`` echo entry for ``env`` if still queued."""
    queue = echoes.get(env)
    if queue is None:
        return
    for idx, item in enumerate(queue):
        if item is pending:
            del queue[idx]
            break
    if not queue:
        echoes.pop(env, None)


def refresh_who22_echo_when_written(
    echoes: dict[str, deque[PendingWho22Echo]],
    env: str,
    pending: PendingWho22Echo,
    written: Any,
) -> None:
    """Stamp ``pending.written_at`` when ``written`` resolves, or discard on failure."""
    if not isinstance(written, asyncio.Future):
        pending.written_at = time.monotonic()
        return

    def _on_written(fut: asyncio.Future[float]) -> None:
        if (
            fut.cancelled()
            or fut.exception() is not None
            or getattr(fut, "_not_written", False)
            or getattr(fut, "_gateway_nack", False)
            or getattr(fut, "_no_answer", False)
        ):
            discard_who22_disconnect_echo(echoes, env, pending)
        else:
            pending.written_at = fut.result()

    written.add_done_callback(_on_written)


def consume_who22_disconnect_echo(
    echoes: dict[str, deque[PendingWho22Echo]],
    env: str,
    now: float,
) -> bool:
    """Consume the oldest unexpired self-echo entry for ``env``."""
    queue = echoes.get(env)
    if not queue:
        return False
    while queue:
        entry = queue.popleft()
        if not _is_who22_echo_expired(entry, now):
            if not queue:
                echoes.pop(env, None)
            return True
    echoes.pop(env, None)
    return False


def _rollback_route_stamp(
    routing_recent: dict[str, float],
    frame: str,
    stamped_at: float,
) -> None:
    """Drop ``routing_recent[frame]`` only if no newer concurrent task overwrote it."""
    if routing_recent.get(frame) == stamped_at:
        routing_recent.pop(frame, None)


async def async_send_who22_route(
    send_command: Callable[[OWNSoundDiffusionCommand], Awaitable[Any]],
    env: str,
    source_num: int,
    *,
    routing_recent: dict[str, float] | None = None,
    who22_disconnect_echoes: dict[str, deque[PendingWho22Echo]] | None = None,
    coalesce_window: float | None = None,
    on_route_failed: Callable[[], None] | None = None,
) -> bool:
    """Send a 2-frame WHO=22 matrix route (disconnect + connect) with echo tracking.

    Evicts stale routing stamps for other sources in ``env``, optionally
    coalesces repeat routes within ``coalesce_window`` seconds, records a
    :class:`PendingWho22Echo` for ``*22*0#4#<env>*6##``, stamps it when
    ``written`` resolves, and rolls back both the pending echo and
    ``routing_recent`` stamp if sending raises, is cancelled, or fails delivery.
    When ``on_route_failed`` is supplied, it is invoked if the connect frame's
    delivery future fails while this route's stamp is still current.

    Returns ``True`` if frames were sent, or ``False`` if skipped by coalescing.
    """
    # Area-scoped all-sources disconnect; OWNd.turn_off_atomic("6") hardcodes
    # area 0 (*22*0#4#0*6##, house-wide disconnect) and cannot target one env.
    disconnect_cmd = OWNSoundDiffusionCommand.turn_off_area("6", int(env))
    route_cmd = OWNSoundDiffusionCommand.turn_on_with_source(
        OWNSoundDiffusionCommand.source_address(source_num), int(env)
    )
    route_frame = str(route_cmd)
    now = time.monotonic()
    if routing_recent is not None:
        for slot in range(1, CONF_SOURCE_SLOTS + 1):
            if slot != source_num:
                routing_recent.pop(f"*16*3*1{env}{slot}##", None)
                routing_recent.pop(f"*22*1#4#{env}*2#{slot}##", None)
        prev_ts = routing_recent.get(route_frame)
        if (
            coalesce_window is not None
            and prev_ts is not None
            and now - prev_ts < coalesce_window
        ):
            return False
        routing_recent[route_frame] = now

    pending_echo: PendingWho22Echo | None = None
    if who22_disconnect_echoes is not None:
        pending_echo = record_who22_disconnect_echo(who22_disconnect_echoes, env, now)

    try:
        written = await send_command(disconnect_cmd)
        if pending_echo is not None and who22_disconnect_echoes is not None:
            refresh_who22_echo_when_written(
                who22_disconnect_echoes, env, pending_echo, written
            )
        route_written = await send_command(route_cmd)
    except BaseException:
        if pending_echo is not None and who22_disconnect_echoes is not None:
            discard_who22_disconnect_echo(who22_disconnect_echoes, env, pending_echo)
        if routing_recent is not None:
            _rollback_route_stamp(routing_recent, route_frame, now)
        raise
    if isinstance(route_written, asyncio.Future) and (
        routing_recent is not None or on_route_failed is not None
    ):

        def _on_route_written(
            fut: asyncio.Future[Any],
            *,
            _recent: dict[str, float] | None = routing_recent,
            _frame: str = route_frame,
            _stamped_at: float = now,
            _on_failed: Callable[[], None] | None = on_route_failed,
        ) -> None:
            if (
                fut.cancelled()
                or fut.exception() is not None
                or getattr(fut, "_not_written", False)
                or getattr(fut, "_gateway_nack", False)
                or getattr(fut, "_no_answer", False)
            ):
                stamp_current = _recent is None or _recent.get(_frame) == _stamped_at
                if stamp_current and _on_failed is not None:
                    _on_failed()
                if _recent is not None:
                    _rollback_route_stamp(_recent, _frame, _stamped_at)

        route_written.add_done_callback(_on_route_written)
    return True


def _clear_confirmed_source_for_zones(
    media_players: Mapping[str, Any] | None,
    *,
    source_num: int | None = None,
    env: str | None = None,
) -> None:
    """Clear ``_confirmed_hw_source`` on matching zones (optionally scoped by source/env)."""
    if media_players is None:
        return
    for zone in list(media_players.values()):
        if (
            source_num is not None
            and getattr(zone, "_confirmed_hw_source", None) != source_num
        ):
            continue
        if env is not None:
            env_fn = getattr(zone, "_matrix_environment", None)
            if (env_fn() if callable(env_fn) else None) != env:
                continue
        zone._confirmed_hw_source = None


def source_off_cache_listener(
    routing_recent: dict[str, float],
    media_players: Mapping[str, Any] | None = None,
    *,
    who22_disconnect_echoes: dict[str, deque[PendingWho22Echo]] | None = None,
) -> Callable[[Any], None]:
    """Evict stale routing stamps and confirmed sources on WHO=16/22 source-OFF bus events.

    Echoed ``*22*0#4#<area>*6##`` (all-sources disconnect, which precedes
    ``*22*1#4#<area>*2#<S>##`` in our own 2-frame WHO=22 route) consumes one
    recorded self-echo entry from ``who22_disconnect_echoes`` without evicting
    the environment's route stamp or confirmed source, while any external
    ``*22*0#4#<area>*6##`` (or broadcast ``*22*0#4#0*6##``) evicts the
    environment's recent routing cache and clears ``_confirmed_hw_source``
    immediately without touching zone power state.
    """

    @callback
    def listener(message: Any) -> None:
        source_where = parse_source_off_address(message)
        if source_where is not None:
            routing_recent.pop(f"*16*3*{source_where}##", None)
            if str(getattr(message, "who", "")) == "22":
                source_num = int(source_where) - 100
                raw_area = getattr(message, "output_area", None)
                single_env = (
                    str(raw_area)
                    if isinstance(raw_area, int)
                    and not isinstance(raw_area, bool)
                    and 1 <= raw_area <= 9
                    else None
                )
                for env in _who22_areas_for_eviction(message):
                    routing_recent.pop(f"*22*1#4#{env}*2#{source_num}##", None)
                _clear_confirmed_source_for_zones(
                    media_players, source_num=source_num, env=single_env
                )
            else:
                _clear_confirmed_source_for_zones(
                    media_players, source_num=int(source_where[2])
                )
            return
        if (
            str(getattr(message, "who", "")) == "22"
            and getattr(message, "is_off", False) is True
            and getattr(message, "target_type", None) == "all_sources"
        ):
            raw_area = getattr(message, "output_area", None)
            is_single_env = (
                isinstance(raw_area, int)
                and not isinstance(raw_area, bool)
                and 1 <= raw_area <= 9
            )
            now = time.monotonic()
            evicted_any = False
            for env in _who22_areas_for_eviction(message):
                if (
                    is_single_env
                    and who22_disconnect_echoes is not None
                    and consume_who22_disconnect_echo(who22_disconnect_echoes, env, now)
                ):
                    continue
                evicted_any = True
                for slot in range(1, CONF_SOURCE_SLOTS + 1):
                    routing_recent.pop(f"*22*1#4#{env}*2#{slot}##", None)
                if is_single_env:
                    _clear_confirmed_source_for_zones(media_players, env=env)
            if not is_single_env and evicted_any:
                _clear_confirmed_source_for_zones(media_players)

    return listener
