"""Support for MyHome scope covers (general, area, group WHEREs)."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from OWNd.message import OWNMessage

from .const import BUS_ROUTING, DOMAIN, PACED_FANOUT_DELAY, area_of_where
from .cover_motion import (
    DEFAULT_TILT_GEOMETRY,
    TiltGeometry,
    close_tilt_target,
    resolve_tilt_geometry,
    tilt_semantic_opening,
)
from .myhome_device import bind_entity_lifecycle
from .typing_compat import (
    COVER_SERVICE_ARG_POSITION,
    COVER_SERVICE_ARG_TILT_POSITION,
)
from .where_grammar import (
    ZIGBEE_BROADCAST_WHERE_RE,
    canonical_point_spelling,
    normalize_where,
)

if TYPE_CHECKING:
    from .cover import MyHOMECover

_AREA_WHERES = frozenset({"00", "100", *"123456789"})


def _mean_position(values: Sequence[int]) -> int | None:
    """Return truncated mean matching HA Core group.util.mean_position (core#193614).

    Returns None when empty, 0 iff every value is 0, and 100 iff every value is 100
    (for values in 0..100).
    """
    if not values:
        return None
    mean = int(sum(values) / len(values))
    if mean == 0 and max(values) > 0:
        return 1
    return mean


def _normalize_scope_iface(interface: Any) -> str | None:
    """Normalize an optional bus interface to zero-padded two digits when numeric."""
    if interface is None or isinstance(interface, bool):
        return None
    text = str(interface).strip()
    if not text:
        return None
    return f"{int(text):02d}" if text.isascii() and text.isdigit() else text


def _canonical_point_key(where: str, interface: str | None) -> str:
    """Return canonical router key for a point cover address (``0004`` -> ``04``)."""
    canon = canonical_point_spelling(normalize_where(where) or str(where))
    norm_iface = _normalize_scope_iface(interface)
    return f"{canon}{BUS_ROUTING}{norm_iface}" if norm_iface else canon


@dataclass(frozen=True)
class CoverScope:
    """The point-to-point covers a general, area or group WHERE moves.

    WHO_2.pdf §3.0.1: an Up or Down to ``GEN``, ``A`` or ``GR`` ends with a stop
    from every Automation Object it moved ("as many frames as automation
    objects"), never with one for the scope WHERE itself.
    """

    kind: str  # "general", "area" or "group"
    where: str
    interface: str | None = None
    #: Group only: the address keys ``myhome.yaml`` declares as members; a
    #: group's membership is programmed in the actuators, never seen on the bus.
    members: frozenset[str] = frozenset()

    @classmethod
    def of(cls, where: str, interface: str | None = None, members: Iterable[str] = ()) -> CoverScope | None:
        """The scope a WHERE addresses, or ``None`` for a point-to-point address."""
        where = str(where)
        norm_iface = _normalize_scope_iface(interface)
        if where == "0" or ZIGBEE_BROADCAST_WHERE_RE.fullmatch(where) is not None:
            return cls("general", where, norm_iface)
        if where in _AREA_WHERES:
            return cls("area", where, norm_iface)
        if where.startswith("#"):
            keys = frozenset(_canonical_point_key(str(m), norm_iface) for m in members)
            return cls("group", where, norm_iface, keys)
        return None

    def contains(self, cover: MyHOMECover) -> bool:
        """Whether this scope moves ``cover`` (point-to-point covers only)."""
        if cover.scope is not None:
            return False
        own_iface = _normalize_scope_iface(self.interface)
        cov_iface = _normalize_scope_iface(cover._interface)
        if self.kind == "general":
            zb_bcast = ZIGBEE_BROADCAST_WHERE_RE.fullmatch(self.where)
            if zb_bcast is not None:
                bcast_unit = zb_bcast.group(1) or "00"
                return (
                    cov_iface is None
                    and cover._zb_parts is not None
                    and (bcast_unit == "00" or cover._zb_parts[1] == bcast_unit)
                )
            # as relay_general delivers it; behind an interface, that interface's covers
            return own_iface is None or cov_iface == own_iface
        if self.kind == "area":
            canon = canonical_point_spelling(normalize_where(cover._where) or cover._where)
            return cov_iface == own_iface and area_of_where(canon) == self.where
        return _canonical_point_key(cover._where, cov_iface) in self.members


class CoverFamily:
    """The covers of one gateway, so a scope cover can find and follow its members."""

    def __init__(self) -> None:
        self._covers: list[MyHOMECover] = []

    def add(self, cover: MyHOMECover) -> None:
        cover._family = self

        @callback
        def _attach() -> CALLBACK_TYPE:
            if cover not in self._covers:
                self._covers.append(cover)

            @callback
            def _removed() -> None:
                if cover in self._covers:
                    self._covers.remove(cover)
                self.membership_changed()

            return _removed

        bind_entity_lifecycle(cover, _attach)

    def members(self, scope: CoverScope) -> list[MyHOMECover]:
        return [c for c in self._covers if scope.contains(c)]

    def keys_moved_by(self, where: str, interface: str | None) -> list[str]:
        """Router keys of the covers a scope frame moves: an area's by address, a group's as declared."""
        norm_iface = _normalize_scope_iface(interface)
        scopes = [
            c.scope
            for c in self._covers
            if c.scope is not None
            and (c.scope.where, _normalize_scope_iface(c.scope.interface)) == (where, norm_iface)
        ]
        if (own := CoverScope.of(where, norm_iface)) is not None:
            scopes.append(own)
        return [c._device_id for c in self._covers if any(s.contains(c) for s in scopes)]

    def group_members(self, where: str, interface: str | None) -> frozenset[str] | None:
        """The address keys `myhome.yaml` declares for a group, or None when no group cover declares any."""
        declared = frozenset[str]().union(*(
            c.scope.members for c in self._covers
            if c.scope is not None and c.scope.kind == "group" and (c.scope.where, c.scope.interface) == (where, interface)
        ))
        return declared or None

    @callback
    def membership_changed(self) -> None:
        """A cover joined or left Home Assistant: every scope cover re-resolves whom it follows."""
        for cover in self._covers:
            if isinstance(cover, MyHOMEScopeCover):
                cover._follow_members()


from .cover import MyHOMECover, _MoveSuperseded  # noqa: E402


class MyHOMEScopeCover(MyHOMECover):
    """A cover on a general, area or group WHERE: one command, many actuators.

    Only the actuators report back. At the end of travel each sends its own
    stop and none arrives for the scope WHERE (WHO_2.pdf §3.0.1), so a scope
    cover that waited for one stayed "opening" for good (issue #433). Its state
    follows its members instead, the way core's cover group does: opening or
    closing while any member is, closed when all are, at their mean position.
    A scope with no known members ends a run after its travel time.
    """

    # No position of its own to settle: timed members settle on their own travel
    # timer, armed by _async_run_members_to_end for a scope frame the gateway relays.
    _settles_open_close = False

    def __init__(self, *args: Any, scope: CoverScope, **kwargs: Any) -> None:
        self._run_timeout: CALLBACK_TYPE | None = None
        self._run_timeout_direction: str | None = None
        super().__init__(*args, **kwargs)
        self.scope = scope
        self._refresh_device_info()
        self._attr_extra_state_attributes["scope"] = scope.kind
        self._unsub_members: CALLBACK_TYPE | None = None
        self._pulse_followers: list[MyHOMECover] = []
        self._followup_members: list[MyHOMECover] = []
        self._fan_out_generation: int = 0
        self._fan_out_active_member: MyHOMECover | None = None
        self._fan_out_abort_event: asyncio.Event | None = None
        # A member can join before this cover is in Home Assistant (no hass yet).
        self._added = False

    def _members(self) -> list[MyHOMECover]:
        return self._family.members(self.scope) if self._family is not None and self.scope is not None else []

    def _tracks_own_live_refresh(self) -> bool:
        """With members, each timed member's ticker triggers ``_member_changed``; only a memberless scope runs its own."""
        return not self._members()

    async def async_added_to_hass(self) -> None:
        self._added = True
        await super().async_added_to_hass()  # ends with membership_changed(): follows the members
        if self._family is None:
            self._follow_members()

    @callback
    def _follow_members(self) -> None:
        """Repaint on every state change of the current members, as core's cover group does."""
        if self._unsub_members is not None:
            self._unsub_members()
            self._unsub_members = None
        members = self._members()
        if members:
            self._stop_live_refresh()
        if not self._added:
            return
        if entity_ids := [m.entity_id for m in members if m.entity_id]:
            self._cancel_run_timeout()
            self._unsub_members = async_track_state_change_event(self.hass, entity_ids, self._member_changed)
        elif (
            not members
            and (self._attr_is_opening or self._attr_is_closing)
            and not self._is_tilting
            and self._pending_cmd != "stop"
            and (self._stop_task is None or self._stop_task.done())
        ):
            self._watch_run()
            if self._live_refresh_unsub is None:
                self._start_live_refresh()
        self._publish_state()

    @callback
    def _member_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._publish_state()

    @property
    def current_cover_position(self) -> int | None:
        if not (members := self._members()):
            return super().current_cover_position
        positions = [p for m in members if (p := m.current_cover_position) is not None]
        return _mean_position(positions)

    @property
    def is_opening(self) -> bool:
        if not (members := self._members()):
            return super().is_opening
        return any(m.is_opening for m in members)

    @property
    def is_closing(self) -> bool:
        if not (members := self._members()):
            return super().is_closing
        return any(m.is_closing for m in members)

    @property
    def is_closed(self) -> bool | None:
        """Closed when every member with a known state is; unknown when none has one.

        As HA Core's CoverGroup: a member whose state is unknown (a timed cover
        before its first full run) does not count, so the scope is not reported
        ``open`` on the strength of members that have no state at all.
        """
        if not (members := self._members()):
            return super().is_closed
        known = [closed for m in members if (closed := m.is_closed) is not None]
        if not known:
            return None
        return all(known)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(super().extra_state_attributes or {})
        attrs["members"] = [m.entity_id for m in self._members() if m.entity_id]
        return attrs

    def _fan_out(self) -> list[MyHOMECover]:
        """The members to command one by one when a scope command cannot cross an F422.

        General commands (WHERE=0) cross F422 interfaces natively (*2*WHAT*0#4#<bus>##),
        proven on physical MH200 firmware 2.1.0 where *2*0*0#4#02## moved all actuators on bus 02.
        Only area and group scope covers behind an interface fan out to point commands.
        """
        if self.scope is None or self.scope.kind == "general":
            return []
        return self._members() if self.scope.interface is not None else []

    def _fan_out_position_members(self) -> list[MyHOMECover]:
        """Members to position individually: OpenWebNet has no broadcast percentage position."""
        return self._members() if self.scope is not None and self.scope.interface is not None else []

    def _stops_before_move(self, is_tilting: bool) -> bool:
        """Return True when a local scope run must send a scope stop before moving (#959)."""
        if is_tilting or self._advanced or self._calibrating:
            return False
        if self._stop_before_move is True:
            return True
        if self._stop_before_move is False:
            return False
        if members := self._members():
            return any(not m._is_scope_excluded() and m._stops_before_move(False) for m in members)
        return super()._stops_before_move(False)

    def _next_fan_out_generation(self) -> int:
        """Invalidate any in-flight paced or serial fan-out and return the new generation."""
        self._fan_out_generation += 1
        if self._fan_out_abort_event is not None:
            self._fan_out_abort_event.set()
            self._fan_out_abort_event = None
        return self._fan_out_generation

    def _fan_out_aborted(self, generation: int) -> bool:
        """Return True if gateway unloaded or a newer scope command superseded ``generation``."""
        return (
            getattr(self._gateway_handler, "_terminate_sender", False) is True
            or self._fan_out_generation != generation
        )

    async def async_open_cover(self, **kwargs: Any) -> None:
        gen = self._next_fan_out_generation()
        if members := self._fan_out():
            for i, member in enumerate(members):
                if i > 0 and PACED_FANOUT_DELAY > 0:
                    await asyncio.sleep(PACED_FANOUT_DELAY)
                if self._fan_out_aborted(gen):
                    return
                await member.async_open_cover(**kwargs)
            return
        with suppress(_MoveSuperseded):
            await self._async_run_members_to_end(True)

    async def async_close_cover(self, **kwargs: Any) -> None:
        gen = self._next_fan_out_generation()
        if members := self._fan_out():
            for i, member in enumerate(members):
                if i > 0 and PACED_FANOUT_DELAY > 0:
                    await asyncio.sleep(PACED_FANOUT_DELAY)
                if self._fan_out_aborted(gen):
                    return
                await member.async_close_cover(**kwargs)
            return
        with suppress(_MoveSuperseded):
            await self._async_run_members_to_end(False)

    async def _async_run_members_to_end(
        self, opening: bool, *, pre_stopped: bool = False
    ) -> asyncio.Future[Any] | None:
        """One scope frame runs every member to its end stop (no F422 fan-out: the main bus,
        or a general frame, which crosses the interface natively).

        The gateway relays the frame to the members. Each timed member opens its run on the
        scope's frame and settles on its own travel timer (#770, #795); an early stop on a
        known member still freezes its interpolated position, while an early stop on an
        unknown member keeps settling to the end stop.
        """
        if not pre_stopped and self._stops_before_move(False):
            await self._async_stop_before_move()
        direction = "open" if opening else "close"
        # The scope's frame takes every member's motor over from a slat pulse: the scope's
        # own (its followers with it), and a member's own, whose auto-stop would stop the run.
        self._end_pulse_for_takeover()
        follower_gens: list[tuple[MyHOMECover, int]] = []
        for member in self._members():
            if not member._is_scope_excluded() and member._settles_full_run(opening):
                member._begin_run(direction)
                follower_gens.append((member, member._run_generation))
        gen_box: list[int] = []
        try:
            written = await self._async_move(direction, pre_stopped=True, _gen_out=gen_box)
        except Exception:
            for member, m_gen in follower_gens:
                if member._run_generation == m_gen and not member._is_scope_excluded() and not member._advanced:
                    member._abort_motion()  # the scope frame never reached the bus: nothing moved
            raise
        if not gen_box or self._run_generation != gen_box[0]:
            for member, m_gen in follower_gens:
                if member._run_generation == m_gen and not member._is_scope_excluded() and not member._advanced:
                    member._abort_motion()
            return written
        scope_gen = gen_box[0]
        if isinstance(written, asyncio.Future):

            @callback
            def _on_scope_written(fut: asyncio.Future[Any]) -> None:
                if fut.cancelled() or fut.exception() is not None:
                    return
                if self._run_generation != scope_gen:
                    return
                res = fut.result()
                write_ts = (
                    float(res)
                    if isinstance(res, (int, float)) and not isinstance(res, bool)
                    else time.monotonic()
                )
                for member in self._members():
                    member._note_scope_run_for_unconfirmed(write_ts, opening)

            written.add_done_callback(_on_scope_written)
        else:
            now_scope = time.monotonic()
            for member in self._members():
                member._note_scope_run_for_unconfirmed(now_scope, opening)
        for member, m_gen in follower_gens:
            if (
                member._run_generation == m_gen
                and not member._is_scope_excluded()
                and member._settles_full_run(opening)
            ):
                member._follow_scope_run_to_end(opening, written)
        return written

    async def _async_run_to_end(self, opening: bool, *, pre_stopped: bool = False) -> None:
        """`set_cover_position: 0` / `100` with one scope frame: the members settle too."""
        with suppress(_MoveSuperseded):
            written = await self._async_run_members_to_end(opening, pre_stopped=pre_stopped)
            if self._pending_cmd != ("open" if opening else "close"):
                return
            self._cancel_run_timeout()
            self._settle_run_to_end(opening, written)

    async def _async_stop_local_scope(self, **kwargs: Any) -> tuple[Any, int]:
        """Send a broadcast stop on this scope and freeze its timed/tilting members."""
        if not self._is_tilting:
            self._cancel_run_timeout()
        at = kwargs.get("at")
        queued_at = time.monotonic()
        follower_gens: list[tuple[MyHOMECover, int]] = []
        tilting_leaders: list[tuple[MyHOMECover, int, str | None, Any]] = []
        fallback_targets: list[tuple[MyHOMECover, int, str | None, Any]] = []
        protected_members = [
            (m, prot) for m in self._members() if (prot := m._owed_protection()) is not None
        ]
        seen_leaders: set[int] = set()
        for member in self._members():
            if member._is_tilting:
                if member._tilt_follows is not self:
                    leader = member._tilt_follows if member._tilt_follows is not None else member
                    if id(leader) not in seen_leaders:
                        seen_leaders.add(id(leader))
                        leader_dir = leader._tilt_direction
                        leader_pulse = leader._tilt_pulse
                        if leader_pulse is not None:
                            leader_pulse.armed = False
                        leader._cancel_stop_task()
                        leader._cancel_tilt_followup(invalidate=True, propagate_scope=False)
                        entry = (leader, leader._run_generation, leader_dir, leader_pulse)
                        tilting_leaders.append(entry)
                        fallback_targets.append(entry)
                if (
                    member._tilt_follows is not None
                    and (m_pulse := member._tilt_pulse) is not None
                    and not m_pulse.is_committed
                    and (m_dir := m_pulse.protective_direction()) is not None
                ):
                    fallback_targets.append((member, member._run_generation, m_dir, m_pulse))
            elif not member._advanced and not member._calibrating:
                if member._is_scope_excluded() and not (
                    member._attr_is_opening or member._attr_is_closing
                ):
                    member._clear_scope_run_window()
                    continue
                # Cancel each member's end-of-run settle and track the scope stop write
                # so known members freeze (even without relayed stop frames or inside
                # ECHO_WINDOW) and unknown members stay unknown (#770). Retain any active
                # protective point STOP until the broadcast STOP is actually delivered.
                member._begin_stop(
                    scope_where=self._full_where,
                    clear_protective=member._owed_protection() is None,
                )
                follower_gens.append((member, member._run_generation))
            else:
                member._clear_scope_run_window()
                member._cancel_stop_task()
                member._cancel_tilt_followup(invalidate=True, propagate_scope=False)
        for leader, leader_gen, _, _ in tilting_leaders:
            leader._pulse_stop_inflight_gen = leader_gen

        def _stop_members_individually() -> None:
            for target, t_gen, t_dir, t_pulse in fallback_targets:
                target._arm_fallback_protective_stop(t_gen, t_dir, t_pulse)
            for member in self._members():
                member._rearm_undelivered_protection()

        try:
            try:
                written = await self._async_stop(**kwargs)
            except (Exception, asyncio.CancelledError):
                for member, m_gen in follower_gens:
                    if member._run_generation == m_gen:
                        member._end_echo_window()
                _stop_members_individually()
                raise
            if protected_members:
                def _clear_protected(fut: asyncio.Future[Any] | None = None) -> None:
                    if fut is not None and (fut.cancelled() or fut.exception() is not None):
                        return
                    for member, prot in protected_members:
                        if member._owed_protection() is prot:
                            member._clear_protection()

                if isinstance(written, asyncio.Future) and not written.done():
                    written.add_done_callback(_clear_protected)
                else:
                    _clear_protected(written if isinstance(written, asyncio.Future) else None)
            stop_gen = self._last_stop_generation
            for member, m_gen in follower_gens:
                if member._run_generation == m_gen and not member._advanced:
                    member._follow_scope_stop(written)
            not_before = max(at, queued_at) if at is not None else queued_at
            for leader, leader_gen, _, _ in tilting_leaders:
                if leader_gen == leader._run_generation:
                    if isinstance(written, asyncio.Future) and not written.done():
                        leader._pulse_stop_written = written
                    leader._settle_pulse_on_write(written, leader_gen, not_before)
            if isinstance(written, asyncio.Future):
                def _fallback_on_failure(fut: asyncio.Future[Any]) -> None:
                    if fut.cancelled() or fut.exception() is not None:
                        _stop_members_individually()

                if written.done():
                    _fallback_on_failure(written)
                else:
                    written.add_done_callback(_fallback_on_failure)
            return written, stop_gen
        finally:
            for leader, leader_gen, _, _ in tilting_leaders:
                if leader._pulse_stop_inflight_gen == leader_gen:
                    leader._pulse_stop_inflight_gen = None

    async def _async_send_stop_for_pre_move(self) -> tuple[Any, int]:
        """Stop the local scope and its members ahead of a scope direction frame (#959)."""
        return await self._async_stop_local_scope()

    async def async_stop_cover(self, **kwargs: Any) -> None:
        gen = self._next_fan_out_generation()
        if members := self._fan_out():
            for i, member in enumerate(members):
                if i > 0 and PACED_FANOUT_DELAY > 0:
                    await asyncio.sleep(PACED_FANOUT_DELAY)
                if self._fan_out_aborted(gen):
                    return
                await member.async_stop_cover(**kwargs)
            return
        await self._async_stop_local_scope(**kwargs)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        if all_fan_out := self._fan_out_position_members():
            members = list(all_fan_out)
            if COVER_SERVICE_ARG_POSITION in kwargs:
                target_pos = kwargs[COVER_SERVICE_ARG_POSITION]
                if 0 < target_pos < 100:
                    runnable = [
                        m
                        for m in members
                        if not (
                            m._is_scope_excluded()
                            and not m._advanced
                            and not m._strategy.assumed_state
                            and m.current_cover_position is None
                        )
                    ]
                    if runnable:
                        members = runnable
                # Refuse before the first member moves: a member with an unknown
                # position cannot be timed to a partial target.
                for member in members:
                    member._check_position_target(target_pos)
            gen = self._next_fan_out_generation()
            for i, member in enumerate(members):
                if i > 0 and PACED_FANOUT_DELAY > 0:
                    await asyncio.sleep(PACED_FANOUT_DELAY)
                if self._fan_out_aborted(gen):
                    return
                await member.async_set_cover_position(**kwargs)
            return
        self._next_fan_out_generation()
        await super().async_set_cover_position(**kwargs)

    def _resolved_tilt_geometry(self) -> TiltGeometry:
        """Return explicit scope geometry, shared homogeneous member geometry, or default."""
        if self._has_explicit_tilt_geometry:
            return self._tilt_geometry
        tilt_members = [m for m in self._members() if m._slat_tilt]
        if not tilt_members:
            return DEFAULT_TILT_GEOMETRY
        geoms = [m._resolved_tilt_geometry() for m in tilt_members]
        first = geoms[0]
        if any(
            (g.open_position, g.closed_positions) != (first.open_position, first.closed_positions)
            for g in geoms[1:]
        ):
            return DEFAULT_TILT_GEOMETRY
        if first.start_angle is not None and all(
            (g.start_angle, g.end_angle) == (first.start_angle, first.end_angle)
            for g in geoms[1:]
        ):
            if all(
                (g.raw_open_position, g.raw_closed_positions)
                == (first.raw_open_position, first.raw_closed_positions)
                for g in geoms[1:]
            ):
                return first
            return resolve_tilt_geometry(
                open_tilt_position=first.open_position,
                closed_tilt_positions=first.closed_positions,
                tilt_start_angle=first.start_angle,
                tilt_end_angle=first.end_angle,
            )
        if (first.open_position, first.closed_positions) == (100, (0,)):
            return DEFAULT_TILT_GEOMETRY
        return resolve_tilt_geometry(
            open_tilt_position=first.open_position,
            closed_tilt_positions=first.closed_positions,
        )

    def _has_heterogeneous_tilt_members(self) -> bool:
        """Return True when tiltable members disagree on resolved open/closed geometry."""
        if self._has_explicit_tilt_geometry:
            return False
        geoms = {
            (m._resolved_tilt_geometry().open_position, m._resolved_tilt_geometry().closed_positions)
            for m in self._members()
            if m._slat_tilt
        }
        return len(geoms) >= 2

    def _check_not_curtain_moving(self) -> None:
        """Refuse tilt commands while any member curtain is running."""
        if self._is_curtain_moving():
            raise HomeAssistantError(
                f"{self._display_name} is moving; stop it before tilting the slats",
                translation_domain=DOMAIN,
                translation_key="cover_busy_moving",
                translation_placeholders={"name": self._display_name},
            )

    def _member_tilt_geometry(self, member: MyHOMECover) -> TiltGeometry:
        """Return the tilt geometry governing ``member`` under this scope."""
        if self._has_explicit_tilt_geometry:
            return self._tilt_geometry
        return member._resolved_tilt_geometry()

    @staticmethod
    def _tilt_target_for(
        action: str,
        current_tilt: int | None,
        geom: TiltGeometry,
        target_tilt: int | None = None,
    ) -> int:
        """Resolve the target tilt position for ``action`` under ``geom``."""
        if action == "open":
            return geom.open_position
        if action == "close":
            return close_tilt_target(current_tilt, geom)
        assert target_tilt is not None
        return target_tilt

    def _needs_serial_tilt_fanout(
        self,
        action: str,
        target_tilt: int | None = None,
    ) -> bool:
        """Return True when a local-bus homogeneous scope cannot use one broadcast pulse.

        A broadcast pulse turns every non-excluded tiltable member in one
        physical direction for one duration derived from the scope's mean tilt.
        Fall back to serial per-member pulses when known non-excluded members
        need different targets or directions (e.g. opposite ends ``[0, 100]``
        opening to ``50`` or closing to their nearest end, one member already at
        the target, or a locked member skewing the scope mean past the target).
        """
        geom = self._resolved_tilt_geometry()
        now = time.monotonic()
        targets: set[int] = set()
        signs: set[int] = set()
        all_tilts: list[int] = []
        for member in self._members():
            if not member._slat_tilt:
                continue
            live = member._live_tilt(now)
            if live is None:
                continue
            all_tilts.append(live)
            if member._is_scope_excluded():
                continue
            member_target = self._tilt_target_for(action, live, geom, target_tilt)
            diff = member_target - live
            targets.add(member_target)
            signs.add(1 if diff > 0 else (-1 if diff < 0 else 0))
        if not signs:
            return False
        if len(signs) > 1 or len(targets) > 1:
            return True
        scope_curr = _mean_position(all_tilts)
        assert scope_curr is not None
        scope_target = self._tilt_target_for(action, scope_curr, geom, target_tilt)
        scope_diff = scope_target - scope_curr
        scope_sign = 1 if scope_diff > 0 else (-1 if scope_diff < 0 else 0)
        return scope_target not in targets or scope_sign not in signs

    def _filter_open_tilt_members(self, tiltable: list[MyHOMECover]) -> list[MyHOMECover]:
        """Skip locked unknown mid-open members when other tiltable members can run."""
        runnable = [
            m
            for m in tiltable
            if not (
                m._is_scope_excluded()
                and not m._is_tilting
                and m.current_cover_tilt_position is None
                and 0 < self._member_tilt_geometry(m).open_position < 100
            )
        ]
        return runnable if runnable else tiltable

    @staticmethod
    def _filter_set_tilt_members(
        tiltable: list[MyHOMECover], target_tilt: int
    ) -> list[MyHOMECover]:
        """Skip locked unknown members on partial tilt targets when others can run."""
        if 0 < target_tilt < 100:
            runnable = [
                m
                for m in tiltable
                if not (
                    m._is_scope_excluded()
                    and not m._is_tilting
                    and m.current_cover_tilt_position is None
                )
            ]
            if runnable:
                return runnable
        return tiltable

    def _prepare_local_broadcast_tilt(self) -> None:
        """Invalidate any in-flight fan-out and cancel pending member tilt follow-ups."""
        self._next_fan_out_generation()
        for member in self._members():
            if member._tilt_followup_task is not None:
                member._cancel_tilt_followup(invalidate=True)

    async def async_open_cover_tilt(self, **kwargs: Any) -> None:
        if all_fan_out := self._fan_out():
            tiltable = self._filter_open_tilt_members([m for m in all_fan_out if m._slat_tilt])
            await self._pulse_members_one_by_one(tiltable, kwargs, action="open")
            return
        if not self._slat_tilt:
            return
        self._check_not_curtain_moving()
        if self._has_heterogeneous_tilt_members() or self._needs_serial_tilt_fanout("open"):
            tiltable = self._filter_open_tilt_members(
                [m for m in self._members() if m._slat_tilt]
            )
            await self._pulse_members_one_by_one(tiltable, kwargs, action="open")
            return
        self._prepare_local_broadcast_tilt()
        await super().async_open_cover_tilt(**kwargs)

    async def async_close_cover_tilt(self, **kwargs: Any) -> None:
        if all_fan_out := self._fan_out():
            tiltable = [m for m in all_fan_out if m._slat_tilt]
            await self._pulse_members_one_by_one(tiltable, kwargs, action="close")
            return
        if not self._slat_tilt:
            return
        self._check_not_curtain_moving()
        if self._has_heterogeneous_tilt_members() or self._needs_serial_tilt_fanout("close"):
            tiltable = [m for m in self._members() if m._slat_tilt]
            await self._pulse_members_one_by_one(tiltable, kwargs, action="close")
            return
        self._prepare_local_broadcast_tilt()
        await super().async_close_cover_tilt(**kwargs)

    async def async_toggle_tilt(self, **kwargs: Any) -> None:
        """Toggle cover tilt from member states whenever the scope has tiltable members."""
        tilt_members = [m for m in self._members() if m._slat_tilt]
        if tilt_members:
            known = [m for m in tilt_members if m.current_cover_tilt_position is not None]
            if known and all(
                m.current_cover_tilt_position in self._member_tilt_geometry(m).closed_positions
                for m in known
            ):
                await self.async_open_cover_tilt(**kwargs)
            else:
                await self.async_close_cover_tilt(**kwargs)
            return
        await super().async_toggle_tilt(**kwargs)

    def _is_curtain_moving(self) -> bool:
        if members := self._members():
            return any(m._is_curtain_moving() for m in members)
        return super()._is_curtain_moving()

    def _any_tilting(self) -> bool:
        return self._is_tilting or any(m._is_tilting for m in self._members())

    def _live_tilt(self, now: float) -> int | None:
        if not (members := self._members()):
            return super()._live_tilt(now)
        tilts = [t for m in members if m._slat_tilt and (t := m._live_tilt(now)) is not None]
        return _mean_position(tilts)

    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        if COVER_SERVICE_ARG_TILT_POSITION not in kwargs:
            return
        target_tilt = max(
            0, min(100, int(round(float(kwargs[COVER_SERVICE_ARG_TILT_POSITION]))))
        )
        if all_fan_out := self._fan_out():
            tiltable = self._filter_set_tilt_members(
                [m for m in all_fan_out if m._slat_tilt], target_tilt
            )
            await self._pulse_members_one_by_one(tiltable, kwargs)
            return
        if not self._slat_tilt:
            return
        self._check_not_curtain_moving()
        if self._needs_serial_tilt_fanout("set", target_tilt):
            tiltable = self._filter_set_tilt_members(
                [m for m in self._members() if m._slat_tilt], target_tilt
            )
            await self._pulse_members_one_by_one(tiltable, kwargs)
            return
        self._prepare_local_broadcast_tilt()
        await super().async_set_cover_tilt_position(**kwargs)

    @staticmethod
    async def _async_wait_member_pulse_end(
        member: MyHOMECover,
        abort_event: asyncio.Event,
    ) -> None:
        """Wait for ``member``'s pulse to end, or return immediately on fan-out abort."""
        wait_task = asyncio.create_task(member._async_wait_pulse_end())
        abort_task = asyncio.create_task(abort_event.wait())
        try:
            _done, pending = await asyncio.wait(
                {wait_task, abort_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            wait_task.cancel()
            abort_task.cancel()

    async def _pulse_members_one_by_one(
        self,
        members: list[MyHOMECover],
        kwargs: dict[str, Any],
        *,
        action: str = "set",
    ) -> None:
        """Pulse tiltable members serially so stops never wait behind other direction frames.

        Behind an F422, on a local-bus scope with heterogeneous tilt geometries,
        or when homogeneous local-bus members disagree on tilt direction/target,
        every blind needs its own pulse: queued together, each blind's stop would
        wait in the FIFO send queue behind the other blinds' direction frames, and
        its slats would turn on (or its curtain move) until then.
        """
        gen = self._next_fan_out_generation()
        abort_event = asyncio.Event()
        self._fan_out_abort_event = abort_event
        if self._tilt_followup_task is not None:
            self._cancel_tilt_followup(invalidate=True)
        if self._is_tilting:
            await self._async_stop_local_scope()
            await self._async_wait_pulse_stop_written()
        first = members[0] if members else None
        active = self._fan_out_active_member
        if (
            active is not None
            and active is not first
            and (active._is_tilting or active._tilt_followup_task is not None)
        ):
            await active.async_stop_cover_tilt()
            await active._async_wait_pulse_stop_written()
        errors: list[HomeAssistantError] = []
        try:
            for member in members:
                if self._fan_out_aborted(gen):
                    break
                self._fan_out_active_member = member
                try:
                    if action == "open":
                        if self._has_explicit_tilt_geometry:
                            open_pos = self._tilt_geometry.open_position
                            open_kwargs: dict[str, Any] = {
                                COVER_SERVICE_ARG_TILT_POSITION: open_pos
                            }
                            if 0 < open_pos < 100:
                                open_kwargs["_home_if_unknown"] = True
                            await member.async_set_cover_tilt_position(**open_kwargs)
                        else:
                            await member.async_open_cover_tilt(**kwargs)
                    elif action == "close":
                        if self._has_explicit_tilt_geometry:
                            await member._async_wait_pulse_stop_written()
                            if self._fan_out_aborted(gen):
                                break
                            close_target = close_tilt_target(
                                member._live_tilt(time.monotonic()),
                                self._tilt_geometry,
                            )
                            await member.async_set_cover_tilt_position(
                                **{COVER_SERVICE_ARG_TILT_POSITION: close_target}
                            )
                        else:
                            await member.async_close_cover_tilt(**kwargs)
                    else:
                        await member.async_set_cover_tilt_position(**kwargs)
                    await self._async_wait_member_pulse_end(member, abort_event)
                except HomeAssistantError as err:
                    errors.append(err)
                finally:
                    if (
                        self._fan_out_active_member is member
                        and self._fan_out_generation == gen
                    ):
                        self._fan_out_active_member = None
        finally:
            if self._fan_out_abort_event is abort_event:
                self._fan_out_abort_event = None
        if errors:
            raise errors[0]

    async def _async_move(
        self,
        direction: str,
        is_tilting: bool = False,
        *,
        pre_stopped: bool = False,
        expected_run_duration: float | None = None,
        _gen_out: list[int] | None = None,
    ) -> asyncio.Future[Any] | None:
        if is_tilting and not self._fan_out():
            # On the local bus one scope frame turns every member's slats: they
            # follow this pulse instead of reading its frames as a curtain run.
            self._pulse_followers = [
                m for m in self._members() if m._slat_tilt and not m._is_scope_excluded()
            ]
            for member in self._pulse_followers:
                member._follow_pulse(
                    self,
                    direction,
                    target_tilt=self._tilt_target_position,
                    semantic_opening=self._tilt_semantic_opening,
                )
        written = await super()._async_move(
            direction,
            is_tilting=is_tilting,
            pre_stopped=pre_stopped,
            expected_run_duration=expected_run_duration,
            _gen_out=_gen_out,
        )
        if not is_tilting:
            self._watch_run()
        return written

    def _end_pulse_for_takeover(self) -> None:
        """A scope curtain or level frame takes over every member's running slat pulse and claim."""
        # Ending our own pulse settles its followers, which then look idle below.
        self._release_member_protection()
        super()._end_pulse_for_takeover()
        for member in self._members():
            was_tilting = member._is_tilting
            if was_tilting:
                member._cancel_stop_task()
            if (
                was_tilting
                or member._owed_protection() is not None
                or member._pulse_ended_at is not None
                or member._tilt_followup_task is not None
            ):
                member._end_pulse_for_takeover()
                if was_tilting:
                    member._publish_state()

    def _release_member_protection(self) -> None:
        """No STOP owed to a member's earlier pulse may halt what the scope frame starts."""
        for member in self._members():
            if member._tilt_follows is self or member._owed_protection() is not None:
                member._run_generation += 1
                member._clear_protection()

    def _pulse_started(self) -> None:
        for member in self._pulse_followers:
            if member._tilt_follows is self and member._is_tilting:
                member._tilt_start_time = self._tilt_start_time

    def _pulse_retargeted(self, target_tilt: int) -> None:
        for member in self._pulse_followers:
            if member._tilt_follows is self and member._is_tilting:
                member._tilt_target_position = target_tilt
                member._tilt_semantic_opening = (
                    self._tilt_semantic_opening
                    if member._tilt_initial_position is None
                    else tilt_semantic_opening(
                        member._live_tilt(time.monotonic()),
                        target_tilt,
                        member._resolved_tilt_geometry(),
                    )
                )
                member._apply_tilt_moving_state()
                member._publish_state()

    def _apply_tilt_stop(
        self,
        at: float | None = None,
        *,
        record_end: bool = True,
        unstopped: bool = False,
        direction_failed: bool | None = None,
        stop_delivered: bool = False,
    ) -> None:
        start = self._tilt_start_time
        # The members' levels come on their own addresses: what ends this pulse without a
        # level of its own (a failed direction frame, an undelivered stop, a takeover)
        # ends theirs the same way. Compute failure before super() clears _pulse_written.
        failed = self._pulse_direction_failed() if direction_failed is None else direction_failed
        record_end = record_end and not failed
        super()._apply_tilt_stop(
            at, record_end=record_end, unstopped=unstopped, direction_failed=failed, stop_delivered=stop_delivered
        )
        followers, self._pulse_followers = self._pulse_followers, []
        self._followup_members = list(followers) if (record_end and not unstopped) else []
        for member in followers:
            if member._tilt_follows is self and member._is_tilting:
                if member._tilt_start_time is None:
                    member._tilt_start_time = start
                member._apply_tilt_stop(
                    at, record_end=record_end, unstopped=unstopped, direction_failed=failed, stop_delivered=stop_delivered
                )
                member._publish_state()

    def _followup_ready(self, expected_tilt: int, *, allow_unconfirmed: bool = False) -> bool:
        members = self._followup_members
        if not members:
            return super()._followup_ready(expected_tilt, allow_unconfirmed=allow_unconfirmed)
        return all(
            m._followup_ready(expected_tilt, allow_unconfirmed=allow_unconfirmed)
            for m in members
        )

    def _abort_tilt(self, *, cancel_followup: bool = True) -> None:
        leader_pulse = self._tilt_pulse
        scope_protects = (
            leader_pulse is not None
            and not leader_pulse.is_committed
            and leader_pulse.prior_direction is not None
        )
        if cancel_followup:
            self._followup_members = []
        super()._abort_tilt(cancel_followup=cancel_followup)
        followers, self._pulse_followers = self._pulse_followers, []
        for member in followers:
            if member._tilt_follows is self and member._is_tilting:
                if scope_protects:
                    member._abort_tilt(cancel_followup=cancel_followup)
                else:
                    member._withdraw_tilt(cancel_followup=cancel_followup)

    async def async_stop_cover_tilt(self, **kwargs: Any) -> None:
        self._next_fan_out_generation()
        if all_fan_out := self._fan_out():
            await asyncio.gather(
                *(
                    m.async_stop_cover_tilt(**kwargs)
                    for m in all_fan_out
                    if m._slat_tilt
                )
            )
            return
        if self._slat_tilt:
            await super().async_stop_cover_tilt(**kwargs)

    @property
    def current_cover_tilt_position(self) -> int | None:
        if not (members := self._members()):
            return super().current_cover_tilt_position
        tilts = [t for m in members if m._slat_tilt and (t := m.current_cover_tilt_position) is not None]
        return _mean_position(tilts)

    @callback
    def handle_event(self, message: OWNMessage) -> None:
        super().handle_event(message)
        if not self._is_tilting:
            self._watch_run()

    async def async_will_remove_from_hass(self) -> None:
        self._next_fan_out_generation()
        self._added = False
        self._cancel_run_timeout()
        if self._unsub_members is not None:
            self._unsub_members()
            self._unsub_members = None
        await super().async_will_remove_from_hass()

    def _cancel_wall_settle(self) -> None:
        self._cancel_run_timeout()
        super()._cancel_wall_settle()

    def _recompute_active_settle(self) -> None:
        super()._recompute_active_settle()
        if (
            (self._attr_is_opening or self._attr_is_closing)
            and not self._is_tilting
            and self._pending_cmd != "stop"
            and (self._stop_task is None or self._stop_task.done())
        ):
            self._watch_run(force_rearm=True)

    @callback
    def _watch_run(self, *, force_rearm: bool = False) -> None:
        """Without members nothing reports the end of a run: end it after the travel time."""
        moving = "open" if self._attr_is_opening else "close" if self._attr_is_closing else None
        opening = moving == "open"
        if (
            moving is None
            or self.hass is None
            or self._members()
            or self._is_tilting
            or not self._settles_on_timer
            or self._travel_for(opening) <= 0
            or (self._stop_task is not None and not self._stop_task.done())
        ):
            self._cancel_run_timeout()
            return
        if not force_rearm and self._run_timeout is not None and self._run_timeout_direction == moving:
            return
        self._cancel_run_timeout()
        elapsed = max(0.0, time.monotonic() - self._run_started_at) if self._run_started_at is not None else 0.0
        delay = max(0.0, self._travel_for(opening) - elapsed)
        self._run_timeout_direction = moving
        self._run_timeout = async_call_later(self.hass, delay, self._end_run)

    @callback
    def _cancel_run_timeout(self) -> None:
        if self._run_timeout is not None:
            self._run_timeout()
        self._run_timeout = None
        self._run_timeout_direction = None

    @callback
    def _end_run(self, _now: Any) -> None:
        direction = self._run_timeout_direction
        self._run_timeout = None
        self._run_timeout_direction = None
        opening = bool(self._attr_is_opening)
        if direction != ("open" if opening else "close" if self._attr_is_closing else None):
            return  # stopped or reversed meanwhile
        end = 100 if opening else 0
        travel = self._travel_for(opening)
        at = time.monotonic()
        if self._run_started_at is not None:
            at = max(at, self._run_started_at + travel)
        confirmed = (
            not self._strategy.assumed_state
            and self._run_started_at is not None
            and travel > 0
        )
        self._freeze_position(at)
        if not self._strategy.assumed_state:
            # A full run by the model; the anchor may trail the timer by the queue delay.
            self._attr_current_cover_position = self._start_position = end
            if not confirmed:
                self._strategy.on_position_confirmed(self, end, "end_stop")
        if self._slat_tilt:
            self._attr_current_cover_tilt_position = end
        self._attr_is_closed = not opening
        self._publish_state()
