"""Matrix routing addresses of the WHO=16 sound system.

Amplifier addresses are ``EA`` (environment digit, amplifier digit), and the
F441M routes per environment with a ``1ES`` pseudo address.  These helpers are
pure functions of an address, kept apart from the entities that use them.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from homeassistant.core import callback

from .const import CONF_SOURCE_SLOTS
from .discovery import Address, KnownDevices
from .media_player_power import WAKE_ECHO_WINDOW
from .sound_source import who22_source_id
from .where_grammar import bus_interface_from_message

_WHO22_ECHO_SEQ = itertools.count(1)

# WHO=22 WHAT base codes that announce or command an active area-to-source route:
# 1 = Turn On (baseband), 2 = Turn On (high quality),
# 21 = Active Source Notification (baseband), 23 = Active Source Notification (high quality).
_WHO22_ACTIVE_AREA_WHAT_CODES = ("1", "2", "21", "23")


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
    canonical WHO=22 active-source notification ``*22*23#4#<area>*5#2#<S>##``
    (or ``*22*21#4#<area>*5#2#<S>##`` / ``*22*1#4#<area>*2#<S>##``).

    Only area-scoped active source frames (``<cmd>#4#<area>`` with ``<cmd>`` in
    ``1``, ``2``, ``21``, ``23`` and ``<area>`` in ``1``-``9``) are matched;
    general area ``0`` and inactive notifications (``22#4#<area>``) are ignored.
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
        if parsed is None:
            return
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
            player = by_device_id.get(player_id) or by_where.get(
                player_id.split("#", 1)[0].split("-")[-1]
            )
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


def record_who22_disconnect_echo(
    routing_recent: dict[str, float],
    disconnect_frame: str,
    now: float,
) -> str:
    """Record one expected self-echo for a WHO=22 disconnect frame and return its key."""
    prefix = f"echo:{disconnect_frame}:"
    for key in [
        k
        for k, ts in routing_recent.items()
        if k.startswith(prefix) and now - ts >= WAKE_ECHO_WINDOW
    ]:
        routing_recent.pop(key, None)
    token_key = f"{prefix}{next(_WHO22_ECHO_SEQ)}"
    routing_recent[token_key] = now
    return token_key


def refresh_who22_echo_when_written(
    routing_recent: dict[str, float],
    token_key: str,
    written: Any,
) -> None:
    """Refresh ``token_key`` with the wire-write timestamp when ``written`` resolves."""
    if not isinstance(written, asyncio.Future):
        return

    def _on_written(fut: asyncio.Future[float]) -> None:
        if (
            not fut.cancelled()
            and fut.exception() is None
            and token_key in routing_recent
        ):
            routing_recent[token_key] = fut.result()

    written.add_done_callback(_on_written)


def consume_who22_disconnect_echo(
    routing_recent: dict[str, float],
    disconnect_frame: str,
    now: float,
) -> bool:
    """Consume the oldest unexpired self-echo token for ``disconnect_frame``."""
    prefix = f"echo:{disconnect_frame}:"
    for key in [k for k in routing_recent if k.startswith(prefix)]:
        if now - routing_recent.pop(key) < WAKE_ECHO_WINDOW:
            return True
    return False


def source_off_cache_listener(
    routing_recent: dict[str, float],
    media_players: Mapping[str, Any] | None = None,
) -> Callable[[Any], None]:
    """Evict stale routing stamps from ``routing_recent`` on WHO=16/22 source-OFF bus events.

    Echoed ``*22*0#4#<area>*6##`` (all-sources disconnect, which precedes
    ``*22*1#4#<area>*2#<S>##`` in our own 2-frame WHO=22 route) consumes one
    recorded self-echo token without evicting the environment's route stamp,
    while any external ``*22*0#4#<area>*6##`` (or broadcast ``*22*0#4#0*6##``)
    evicts the environment's recent routing cache immediately without touching
    zone state.
    """

    @callback
    def listener(message: Any) -> None:
        source_where = parse_source_off_address(message)
        if source_where is not None:
            routing_recent.pop(f"*16*3*{source_where}##", None)
            if str(getattr(message, "who", "")) == "22":
                source_num = int(source_where) - 100
                affected_areas = _who22_areas_for_eviction(message)
                for env in affected_areas:
                    routing_recent.pop(f"*22*1#4#{env}*2#{source_num}##", None)
                if media_players is not None:
                    raw_area = getattr(message, "output_area", None)
                    is_single_env = (
                        isinstance(raw_area, int)
                        and not isinstance(raw_area, bool)
                        and 1 <= raw_area <= 9
                    )
                    for zone in list(media_players.values()):
                        if getattr(zone, "_confirmed_hw_source", None) != source_num:
                            continue
                        if not is_single_env:
                            zone._confirmed_hw_source = None
                        else:
                            env_fn = getattr(zone, "_matrix_environment", None)
                            z_env = env_fn() if callable(env_fn) else None
                            if z_env == str(raw_area):
                                zone._confirmed_hw_source = None
            elif media_players is not None:
                source_num = int(source_where[2])
                for zone in list(media_players.values()):
                    if getattr(zone, "_confirmed_hw_source", None) == source_num:
                        zone._confirmed_hw_source = None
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
            for env in _who22_areas_for_eviction(message):
                if is_single_env and consume_who22_disconnect_echo(
                    routing_recent, f"*22*0#4#{env}*6##", now
                ):
                    continue
                for slot in range(1, CONF_SOURCE_SLOTS + 1):
                    routing_recent.pop(f"*22*1#4#{env}*2#{slot}##", None)
                if media_players is not None:
                    for zone in list(media_players.values()):
                        if not is_single_env:
                            zone._confirmed_hw_source = None
                        else:
                            env_fn = getattr(zone, "_matrix_environment", None)
                            z_env = env_fn() if callable(env_fn) else None
                            if z_env == env:
                                zone._confirmed_hw_source = None

    return listener
