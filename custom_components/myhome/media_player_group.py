"""Multi-room grouping of MyHOME audio zones: join, hand-over, park and wake."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Coroutine, Iterable
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from homeassistant.components.media_player.const import MediaPlayerState
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from .command_delivery import _consume_future_exception
from .const import (
    CONF_AUTO_JOIN_STREAMING,
    DEFAULT_AUTO_JOIN_STREAMING,
    DOMAIN,
    LOGGER,
)
from .data import MyHOMERuntimeData
from .decoder_pool import DecoderPool, EnvironmentBusyError
from .media_player_decoder import ZoneDecoderLayer

if TYPE_CHECKING:
    from .media_player import MyHOMEMediaPlayer

# A member dropped from a group without an explicit handover to it — its own
# unjoin, or left out of a join snapshot — is not switched off right away.
# Music Assistant sometimes removes a departing member from its old group
# first and only starts play_media on it as a new leader a couple of seconds
# later (the leader->member handover in async_unjoin_player, via
# DecoderPool.transfer_leadership, already covers the deselect-the-leader
# case atomically and needs no grace period). Sending the OFF immediately
# here would silence the room and immediately wake it again. Waiting lets a
# follow-up play_media (or turn_on/join) cancel the OFF and keep playing
# without a gap. A room that is not reused this way is switched off once the
# grace period elapses, same as before, just delayed.
_GROUP_LEAVE_GRACE = 5.0  # seconds


def _get_group_members(runtime: MyHOMERuntimeData | None, entity_id: str) -> list[str] | None:
    """Return group members for entity_id (leader first), or None if not grouped."""
    if runtime is None or runtime.decoder_pool is None:
        return None
    return runtime.decoder_pool.get_group_members(entity_id)


class ZoneGroupLayer(ZoneDecoderLayer):
    """The group a zone leads or belongs to, and its power-down and wake-up."""

    @property
    def group_members(self) -> list[str] | None:
        """Return a list of entity ids belonging to this entity's group, leader first."""
        return _get_group_members(self._runtime_data, self.entity_id)

    def _reconcile_pool_loss(
        self, pool: DecoderPool, *, schedule_off: bool = True
    ) -> set[str]:
        """Clear parked/decoder state and optionally schedule power-off on displaced zones."""
        displaced = pool.pop_displaced_zones() if isinstance(pool, DecoderPool) else set()
        reconciled_on: set[str] = set()
        runtime = self._runtime_data
        for zone in list(runtime.media_players.values()) if runtime is not None else ():
            if zone is self or not isinstance(zone, ZoneGroupLayer):
                continue
            has_group = pool.is_leader(zone.entity_id) or pool.get_leader(zone.entity_id) is not None
            owned = pool.owned_decoder(zone.entity_id)
            if not has_group and owned is None and (
                zone._parked
                or zone._active_decoder is not None
                or zone.entity_id in displaced
            ):
                was_parked = zone._parked
                zone._parked = False
                zone._wake_pending = False
                zone._active_decoder = None
                zone._claim_gen += 1
                zone._cancel_auto_off()
                if not was_parked and zone._attr_state == MediaPlayerState.ON:
                    reconciled_on.add(zone.entity_id)
                    if schedule_off:
                        zone._schedule_delayed_off()
                zone.async_write_ha_state()
        return reconciled_on

    @callback
    def _schedule_displaced_fallback_off(
        self,
        pool: DecoderPool,
        displaced_ids: Collection[str],
        *,
        source_num: int | None = None,
    ) -> None:
        """Fall back to delayed-off if playback aborts before silencing displaced zones."""
        runtime = self._runtime_data
        if runtime is None or not displaced_ids:
            return
        for zone_id in sorted(displaced_ids):
            zone = runtime.media_players.get(zone_id)
            if (
                zone is None
                or zone is self
                or not isinstance(zone, ZoneGroupLayer)
                or zone._attr_state != MediaPlayerState.ON
                or zone._parked
                or zone._turning_off
                or zone._is_announcing()
                or zone._pending_off_task is not None
                or pool.is_leader(zone_id)
                or pool.get_leader(zone_id) is not None
                or pool.owned_decoder(zone_id) is not None
            ):
                continue
            if source_num is not None:
                known_src = zone._known_source_number()
                if known_src is not None and known_src != source_num:
                    continue
            zone._schedule_delayed_off()

    def _known_source_number(self) -> int | None:
        """Return the bus/route-confirmed matrix source for this zone, or None if unknown."""
        if self._attr_source:
            parsed = self._source_number(self._attr_source)
            if parsed is not None:
                return parsed
        return self._confirmed_hw_source

    def _should_silence_stray_zone(
        self,
        zone: ZoneGroupLayer,
        pool: DecoderPool,
        decoder_id: str | None,
        source_num: int,
        *,
        group_ids: set[str],
        target_envs: set[str],
        displaced_ids: set[str],
        co_env_only: bool = False,
    ) -> bool:
        """Return True if ``zone`` is a stray/displaced ON amplifier that must be silenced."""
        if (
            zone is self
            or zone.entity_id in group_ids
            or zone._attr_state != MediaPlayerState.ON
            or zone._parked
            or zone._turning_off
            or zone._is_announcing()
        ):
            return False
        if pool.get_assignment(zone.entity_id) not in (None, decoder_id):
            return False
        zone_env = zone._matrix_environment()
        if co_env_only:
            return bool(target_envs and zone_env is not None and zone_env in target_envs)
        known_src = zone._known_source_number()
        if zone.entity_id in displaced_ids and known_src in (None, source_num):
            return True
        effective_src = known_src if known_src is not None else zone._default_source()
        if effective_src == source_num:
            return True
        return bool(target_envs and zone_env is not None and zone_env in target_envs)

    async def _async_silence_stray_zones_on_source(
        self,
        pool: DecoderPool,
        decoder_id: str | None,
        source_num: int,
        *,
        route: bool,
        displaced_ids: Collection[str] = (),
        claim_gen: int | None = None,
        only_envs: Collection[str] | None = None,
    ) -> None:
        """Turn off any ungrouped/displaced ON rooms listening to ``source_num`` before playback.

        On an analog F441M matrix every powered amplifier routed to ``source_num``
        immediately plays whatever the decoder outputs. Silencing stray rooms and
        awaiting their command ACK futures before starting the stream (or before
        re-routing a newly joined member's environment) prevents unrequested rooms
        from blasting audio.
        """
        runtime = self._runtime_data
        if runtime is None:
            return
        def _still_authorized() -> bool:
            if self._is_announcing() or self._turning_off or self._dropping_decoder:
                return False
            if decoder_id is not None and (
                pool.is_borrowed(decoder_id)
                or pool.owned_decoder(self.entity_id) != decoder_id
            ):
                return False
            return claim_gen is None or self._claim_gen == claim_gen

        if not _still_authorized():
            return

        displaced_set = set(displaced_ids)
        co_env_only = only_envs is not None
        scoped_envs = set(only_envs) if only_envs is not None else None

        def _active_scope() -> tuple[set[str], set[str]]:
            group_entities = self._group_entities(pool)
            group_ids = {ent.entity_id for ent in group_entities}
            if scoped_envs is not None:
                return group_ids, scoped_envs
            target_envs: set[str] = set()
            if route:
                for ent in group_entities:
                    env = ent._matrix_environment()
                    if env is not None and env != "0":
                        target_envs.add(env)
            return group_ids, target_envs

        group_ids, target_envs = _active_scope()
        candidates = sorted(
            (
                zone
                for zone in runtime.media_players.values()
                if isinstance(zone, ZoneGroupLayer)
                and self._should_silence_stray_zone(
                    zone,
                    pool,
                    decoder_id,
                    source_num,
                    group_ids=group_ids,
                    target_envs=target_envs,
                    displaced_ids=displaced_set,
                    co_env_only=co_env_only,
                )
            ),
            key=lambda z: z.entity_id,
        )
        if not candidates:
            return

        off_futures: list[asyncio.Future[Any]] = []
        for zone in candidates:
            if not _still_authorized():
                break
            async with zone._teardown_lock:
                if not _still_authorized():
                    break
                live_group_ids, live_target_envs = _active_scope()
                if not self._should_silence_stray_zone(
                    zone,
                    pool,
                    decoder_id,
                    source_num,
                    group_ids=live_group_ids,
                    target_envs=live_target_envs,
                    displaced_ids=displaced_set,
                    co_env_only=co_env_only,
                ):
                    continue
                zone._turning_off = True
                try:
                    zone._cancel_pending_off()
                    zone._cancel_auto_off()
                    zone._clear_wake_echo()
                    zone._parked = False
                    zone._wake_pending = False
                    zone._active_decoder = None
                    zone._claim_gen += 1
                    zone._bus_wake_seq = 0
                    zone_env = zone._matrix_environment()
                    if zone_env is not None:
                        zone._evict_env_routing_recent(zone_env)
                    written = await zone._gateway_handler.send(zone._cmd_turn_off())
                    if isinstance(written, asyncio.Future):
                        written.add_done_callback(_consume_future_exception)
                        off_futures.append(written)
                    zone._attr_state = MediaPlayerState.OFF
                    passive_peers: list[str] = []
                    if pool.is_leader(zone.entity_id):
                        passive_peers = pool.get_members(zone.entity_id)
                        await pool.release(zone.entity_id)
                    elif (passive_leader := pool.get_leader(zone.entity_id)) is not None:
                        passive_peers = [passive_leader]
                        await pool.release(zone.entity_id)
                    zone.async_write_ha_state()
                    for peer_id in passive_peers:
                        zone._write_zone_state(peer_id)
                    LOGGER.info(
                        "%s: silenced stray zone %s on source %d before starting playback",
                        self.entity_id,
                        zone.entity_id,
                        source_num,
                    )
                except Exception as err:  # noqa: BLE001
                    LOGGER.debug(
                        "%s: could not silence stray zone %s before playback: %s",
                        self.entity_id,
                        zone.entity_id,
                        err,
                    )
                finally:
                    zone._turning_off = False

        if off_futures:
            timeout = max(5.0, len(off_futures) * 2.5)
            _done, pending = await asyncio.wait(off_futures, timeout=timeout)
            if pending:
                LOGGER.debug(
                    "%s: timed out waiting %.1fs for %d stray zone OFF confirmation(s)",
                    self.entity_id,
                    timeout,
                    len(pending),
                )

    def _validate_join_members(
        self, runtime: MyHOMERuntimeData, member_ids: Iterable[str]
    ) -> None:
        """Ensure every member in ``member_ids`` is a routable MyHOME sound zone."""
        for member_id in member_ids:
            if member_id not in runtime.media_players:
                raise HomeAssistantError(
                    f"{self.entity_id}: cannot join foreign entity {member_id}; only MyHOME sound zones can be grouped",
                    translation_domain=DOMAIN,
                    translation_key="foreign_entity_not_supported",
                    translation_placeholders={
                        "entity_id": str(self.entity_id),
                        "member": str(member_id),
                    },
                )
            member_ent = runtime.media_players[member_id]
            member_env = member_ent._matrix_environment()
            if member_env in (None, "0"):
                raise HomeAssistantError(
                    f"{member_id}: amplifier {member_ent._where} has no matrix routing address",
                    translation_domain=DOMAIN,
                    translation_key="routing_unsupported",
                    translation_placeholders={
                        "entity_id": str(member_id),
                        "where": str(member_ent._where),
                    },
                )

    async def async_join_players(self, group_members: list[str]) -> None:
        """Add players to this zone's group (additive; existing members stay).

        ``group_members`` is treated as the members to add, not the desired
        total membership: Music Assistant's own HA player provider calls this
        with only the newly added entities, and removes a member with a
        separate ``unjoin`` call rather than a smaller ``group_members`` list
        (confirmed against its source — see ``set_members`` in
        ``music_assistant/providers/hass_players/player.py``, upstream). A
        snapshot interpretation silently dropped every existing member on the
        next add: adding a third zone to a two-zone group replaced the second
        zone instead of joining the third.

        Any newly specified member is validated, routed to the leader's source
        (once matrix routing is configured), and turned on. All members are
        validated before any of them is touched.
        """
        runtime = self._runtime_data
        if runtime is None or self._announcing:
            return

        pool = self._get_pool()
        if not pool:
            raise HomeAssistantError(
                f"{self.entity_id}: audio grouping is not available yet; "
                "the decoder pool has not been initialised",
                translation_domain=DOMAIN,
                translation_key="grouping_unavailable",
                translation_placeholders={"entity_id": str(self.entity_id)},
            )

        # Leading a group means this zone is in active use, even though the
        # loop below never calls _async_wake_zone() on self (it is presumed
        # already playing).
        self._cancel_pending_off()
        self._cancel_auto_off()  # a stray-room timer must not take the new leader down

        leader_env = self._matrix_environment()
        if leader_env in (None, "0"):
            raise HomeAssistantError(
                f"{self.entity_id}: amplifier {self._where} has no matrix routing address",
                translation_domain=DOMAIN,
                translation_key="routing_unsupported",
                translation_placeholders={
                    "entity_id": str(self.entity_id),
                    "where": str(self._where),
                },
            )

        # Additive: keep every current member, add the newly requested ones.
        # Validate requested members up front, then acquire all participating
        # zones' _teardown_lock in canonical sorted entity_id order so cross-zone
        # joins wait for any in-flight member teardown/drop without deadlocking.
        requested_members = {m for m in group_members if m != self.entity_id}
        self._validate_join_members(runtime, requested_members)
        lock_ids = sorted({self.entity_id, *pool.get_members(self.entity_id), *requested_members})
        async with AsyncExitStack() as stack:
            for zone_id in lock_ids:
                zone_ent = self if zone_id == self.entity_id else runtime.media_players.get(zone_id)
                if zone_ent is not None:
                    await stack.enter_async_context(zone_ent._teardown_lock)
            if self._is_announcing():
                return
            current_members = set(pool.get_members(self.entity_id))
            desired_members = current_members | requested_members
            self._validate_join_members(runtime, desired_members)
            if any(runtime.media_players[m]._announcing for m in desired_members):
                return

            # Book the whole group in one step. The pool checks every member's
            # environment before it changes anything, so a refused join leaves
            # groups, decoders and amplifiers exactly as they were.
            old_leader = pool.get_leader(self.entity_id)
            try:
                change = await pool.set_group(
                    self.entity_id,
                    {
                        member_id: runtime.media_players[member_id]._matrix_environment()
                        for member_id in sorted(desired_members)
                    },
                )
            except EnvironmentBusyError as err:
                raise self._environment_busy_error(err.owner, err.environment) from err
            self._write_zone_state(old_leader)
            self._reconcile_pool_loss(pool)

            # Clear joined members' old decoder ownership & anti-hiss timers BEFORE any
            # blocking stop call so a >3 s stop cannot arm anti-hiss and power them off.
            for member_id in change.joined:
                member_ent = runtime.media_players[member_id]
                member_ent._active_decoder = None
                member_ent._claim_gen += 1
                member_ent._cancel_pending_off()
                member_ent._cancel_auto_off()

        # Decoders the joining zones held are no longer anyone's: stop them only
        # if still unowned (skip if another zone claimed them meanwhile). Ensure
        # orphaned rooms are powered off even if a blocking stop is cancelled.
        try:
            for decoder_id in change.released:
                if (
                    pool.get_decoder_owner(decoder_id) is None
                    and not pool.is_borrowed(decoder_id)
                ):
                    await self._async_stop_decoder(decoder_id)
        finally:
            # change.left is always empty via this additive call (desired_members
            # is a superset of current_members); kept for symmetry with
            # set_group's general contract. Rooms of a group a joining zone used
            # to lead (change.orphaned) would keep listening to a stream nobody
            # controls any more.
            for zone_id in [*change.left, *change.orphaned]:
                zone_ent = runtime.media_players.get(zone_id)
                if zone_ent and not zone_ent._is_announcing():
                    await self._async_power_off_zone(zone_ent)

        source_num: int | None = None
        if self._active_decoder:
            source_num = pool.decoder_source(self._active_decoder)
        if source_num is None and self._attr_source:
            source_num = self._source_number(self._attr_source)
        if source_num is None:
            source_num = self._default_source()

        if (
            self._active_decoder
            and not self._is_announcing()
            and not pool.is_borrowed(self._active_decoder)
        ):
            await self._async_apply_decoder_feed_volume(
                self._active_decoder, suppress_errors=True
            )

        # Routing follows the opt-in of _routing_configured(): until the matrix
        # is described in the options, the wall-panel routing is trusted.
        route = self._routing_configured()
        if route and source_num is not None and change.joined:
            joined_envs = {
                env
                for member_id in change.joined
                if member_id in runtime.media_players
                and (env := runtime.media_players[member_id]._matrix_environment()) is not None
            }
            if joined_envs:
                await self._async_silence_stray_zones_on_source(
                    pool,
                    self._active_decoder or pool.owned_decoder(self.entity_id),
                    source_num,
                    route=True,
                    only_envs=joined_envs,
                )
        for member_id in change.joined:
            member_ent = runtime.media_players[member_id]
            async with member_ent._teardown_lock:
                active_dec = self._active_decoder or pool.owned_decoder(self.entity_id)
                if (
                    source_num is not None
                    and not self._is_announcing()
                    and not member_ent._is_announcing()
                    and not (active_dec is not None and pool.is_borrowed(active_dec))
                ):
                    if route:
                        await member_ent._route_to(source_num, coalesce=True)
                        active_dec = self._active_decoder or pool.owned_decoder(
                            self.entity_id
                        )
                        if (
                            self._is_announcing()
                            or member_ent._is_announcing()
                            or (active_dec is not None and pool.is_borrowed(active_dec))
                        ):
                            member_ent.async_write_ha_state()
                            continue
                    await member_ent._async_wake_zone()
                member_ent.async_write_ha_state()

        self.async_write_ha_state()

    async def _async_hand_over_leadership(
        self, pool: DecoderPool, members: list[str], from_bus: bool = False
    ) -> None:
        """Switch this leader's amplifier off and pass the group to its first member.

        The bus audio does not run through the leader's amplifier, so the decoder
        keeps streaming and the other rooms keep their routes: only this room
        goes quiet. Music Assistant cannot deselect its group leader, and a
        leader turned off from Home Assistant or a wall panel must not take the
        whole house down with it.

        The bus side is uninterrupted, but Music Assistant still moves its queue
        to the new leader by stopping it and starting a new stream, so the
        listener hears a short gap. That is inherent to a room owning the queue
        and is documented in docs/configuration/media_player.md ("Why
        deselecting the group leader gives a short gap"); do not try to hide it
        here.
        """
        if self._turning_off or self._announcing:
            return  # a second OFF (HA plus the bus echo) while the first is handing over
        self._turning_off = True
        try:
            async with self._teardown_lock:
                await self._async_hand_over_leadership_locked(pool, members, from_bus)
        finally:
            self._turning_off = False

    async def _async_hand_over_leadership_locked(
        self, pool: DecoderPool, members: list[str], from_bus: bool = False
    ) -> None:
        """Hand over group leadership while holding ``_teardown_lock`` and ``_turning_off``."""
        if self._announcing:
            return
        live_members = pool.get_members(self.entity_id)
        if not live_members:
            LOGGER.debug("%s: the group was already handed on; nothing to do", self.entity_id)
            return
        members = live_members
        runtime = self._runtime_data
        new_leader_id = members[0]
        new_leader_ent = runtime.media_players.get(new_leader_id) if runtime else None
        if new_leader_ent is None:
            LOGGER.warning(
                "%s: handing the group to %s, which is not a MyHOME sound zone here",
                self.entity_id,
                new_leader_id,
            )

        result = await pool.transfer_leadership(self.entity_id, new_leader_id)
        if result is None:
            LOGGER.debug("%s: the group was already handed on; nothing to do", self.entity_id)
            return
        if new_leader_ent:
            new_leader_ent._active_decoder = result[0]
            new_leader_ent._claim_gen += 1
            await new_leader_ent._async_apply_decoder_feed_volume(
                result[0], suppress_errors=True
            )

        self._cancel_pending_off()
        self._cancel_auto_off()
        self._clear_wake_echo()
        env = self._matrix_environment()
        if env is not None:
            self._evict_env_routing_recent(env)
        self._parked = False
        self._wake_pending = False
        self._active_decoder = None
        self._claim_gen += 1
        self._bus_wake_seq = 0
        if not from_bus:
            await self._gateway_handler.send(self._cmd_turn_off())
        self._attr_state = MediaPlayerState.OFF
        self.async_write_ha_state()

        if new_leader_ent:
            new_leader_ent.async_write_ha_state()
        for mem_id in members[1:]:
            mem_ent = runtime.media_players.get(mem_id) if runtime else None
            if mem_ent:
                mem_ent.async_write_ha_state()

    async def async_unjoin_player(self) -> None:
        """Unjoin this player from whichever group it belongs to.

        A departing member's amplifier is not switched off immediately — see
        :data:`_GROUP_LEAVE_GRACE` — since it may be dropped from its old
        group right before becoming a new leader elsewhere.
        """
        pool = self._get_pool()
        if not pool or self._announcing:
            return
        runtime = self._runtime_data
        members = pool.get_members(self.entity_id)
        if members:
            # We are the leader: handover to the first remaining member
            await self._async_hand_over_leadership(pool, members)
        else:
            # We are a member: leave our group (or standalone: power off cleanly)
            if pool.get_leader(self.entity_id):
                async with self._teardown_lock:
                    leader_id = pool.get_leader(self.entity_id)
                    if self._is_announcing() or not leader_id:
                        return
                    await pool.remove_group_member(self.entity_id)
                    if pool.get_leader(self.entity_id) is not None:
                        return
                    self._schedule_delayed_off()
                    self.async_write_ha_state()
                    leader_ent = (
                        runtime.media_players.get(leader_id) if runtime else None
                    )
                    if leader_ent:
                        leader_ent.async_write_ha_state()
            else:
                # Standalone player: power off cleanly
                await self.async_turn_off()

    async def _async_power_off_zone(self, zone: MyHOMEMediaPlayer) -> None:
        """Schedule ``zone``'s amplifier off because its group no longer includes it.

        Not sent immediately: see :data:`_GROUP_LEAVE_GRACE`.
        """
        zone._schedule_delayed_off()

    @callback
    def _schedule_delayed_off(self) -> None:
        """Turn this zone off after :data:`_GROUP_LEAVE_GRACE`, unless reclaimed first.

        Replaces any grace period already pending, so repeated departures
        (e.g. dropped from one group, then another) do not stack up timers.
        """
        self._cancel_pending_off()
        self._pending_off_task = self.hass.async_create_task(
            self._async_delayed_off(), f"{self.entity_id} group-leave OFF"
        )

    async def _async_delayed_off(self) -> None:
        """Switch the room off once the grace period elapses without a reclaim.

        The full turn-off, not just the frame: it also releases whatever the
        room still holds and stops a decoder it owns, instead of leaving that
        to the bus echo of the OFF, which may never arrive.
        """
        await asyncio.sleep(_GROUP_LEAVE_GRACE)
        self._pending_off_task = None
        # A room that is already off (parked, say) needs no second OFF frame:
        # each one costs the single command session about 0.8 s.
        already_off = self._attr_state == MediaPlayerState.OFF and not self._wake_pending
        await self._async_handle_turn_off(from_bus=already_off)
        self.async_write_ha_state()

    @callback
    def _cancel_pending_off(self) -> None:
        """Cancel a scheduled group-leave OFF: the zone is in use again.

        Called wherever a zone is woken, joined, or otherwise put back to
        work — see :data:`_GROUP_LEAVE_GRACE` for why the OFF is delayed at
        all. Cancelling a task that already finished sending its OFF is a
        harmless no-op; the reference is cleared either way.
        """
        if self._pending_off_task is not None:
            self._pending_off_task.cancel()
            self._pending_off_task = None

    def _group_entities(self, pool: DecoderPool) -> list[MyHOMEMediaPlayer]:
        """Return this room and the entities of its group members."""
        runtime = self._runtime_data
        members = [
            runtime.media_players[member_id]
            for member_id in pool.get_members(self.entity_id)
            if runtime and member_id in runtime.media_players
        ]
        return [self, *members]

    def _forget_recent_routing(self) -> None:
        """Forget the routing frames sent lately: the amplifiers are about to go off."""
        if self._runtime_data is not None:
            self._runtime_data.routing_recent.clear()

    async def _async_park_group(self) -> None:
        """Switch the amplifiers of a leader and its members off, but keep the group.

        The anti-hiss timer must silence the rooms once the music has stopped,
        yet the group is something the listener built (in Music Assistant, say)
        and expects to find again when they press play. So the amplifiers go
        off and the books stay as they are: the leader keeps its decoder and
        its members, and the next play, resume or turn-on wakes them all.
        """
        async with self._teardown_lock:
            pool = self._get_pool()
            owned_dec = (
                self._active_decoder or pool.owned_decoder(self.entity_id)
                if pool is not None
                else None
            )
            if (
                pool is None
                or self._turning_off
                or self._dropping_decoder
                or self._is_announcing()
                or self._attr_state == MediaPlayerState.OFF
                or self._wake_pending
                or not pool.get_members(self.entity_id)
                or (owned_dec is not None and pool.is_borrowed(owned_dec))
                or self._is_decoder_pair_playing(
                    owned_dec or self._stray_decoder()
                )
            ):
                return
            self._turning_off = True
            try:
                self._forget_recent_routing()
                LOGGER.info(
                    "%s: decoder stopped — switching the group's amplifiers off and keeping the group",
                    self.entity_id,
                )
                for ent in self._group_entities(pool):
                    if (
                        self._is_announcing()
                        or ent._is_announcing()
                        or (owned_dec is not None and pool.is_borrowed(owned_dec))
                    ):
                        continue
                    ent._parked = True  # before the frame: its OFF echo must not leave the group
                    ent._wake_pending = False
                    ent._cancel_auto_off()
                    ent._clear_wake_echo()
                    ent._bus_wake_seq = 0
                    ent._attr_state = MediaPlayerState.OFF
                    try:
                        await ent._gateway_handler.send(ent._cmd_turn_off())
                    except Exception as err:  # noqa: BLE001
                        LOGGER.debug(
                            "%s: could not switch off while parking: %s", ent.entity_id, err
                        )
                    ent.async_write_ha_state()
            finally:
                self._turning_off = False

    def _begin_wake_of_parked_group(self, pool: DecoderPool) -> None:
        """Show every parked room of this group as on before the slow wake frames go out.

        Waking an amplifier takes about a second a frame. Music Assistant looks
        at the group the moment the leader is on, and drops a member that is
        still reporting paused or idle, so the members must already say "on".
        """
        for ent in self._group_entities(pool):
            if ent._parked and not ent._is_announcing():
                ent._wake_pending = True
                ent.async_write_ha_state()

    async def _async_unpark_group(self) -> asyncio.Task[None] | None:
        """Wake the leader of a parked group on its input and start waking the members.

        Only the leader's frames go out in front of the caller: it is audible
        after about three frames, and the caller can start the stream while the
        members' frames follow in a background task. That task is returned (None
        when there is none) and has to be handed to :meth:`_async_finish_group_wake`.
        """
        pool = self._get_pool()
        if pool is None:
            await self._async_wake_zone()
            return None
        decoder_id = self._active_decoder or pool.owned_decoder(self.entity_id)
        if self._is_announcing() or (
            decoder_id is not None and pool.is_borrowed(decoder_id)
        ):
            return None
        self._begin_wake_of_parked_group(pool)
        source_num = pool.decoder_source(decoder_id) if decoder_id else None
        route = self._routing_configured() and source_num is not None
        sent: set[str] = set()
        await self._async_wake_zone()
        if route and source_num is not None and not (
            self._is_announcing()
            or (decoder_id is not None and pool.is_borrowed(decoder_id))
        ):
            await self._route_to(source_num, sent)
        if decoder_id and not (
            self._is_announcing() or pool.is_borrowed(decoder_id)
        ):
            await self._async_apply_decoder_feed_volume(decoder_id, suppress_errors=True)
        self.async_write_ha_state()
        members = self._group_entities(pool)[1:]
        if (
            not members
            or self._is_announcing()
            or (decoder_id is not None and pool.is_borrowed(decoder_id))
        ):
            return None
        return self.hass.async_create_background_task(
            self._async_wake_parked_members(
                members,
                source_num if route else None,
                sent,
                pool=pool,
                decoder_id=decoder_id,
            ),
            f"{self.entity_id} wake parked group members",
        )

    async def _async_wake_parked_members(
        self,
        members: list[MyHOMEMediaPlayer],
        source_num: int | None,
        sent: set[str],
        *,
        pool: DecoderPool | None = None,
        decoder_id: str | None = None,
    ) -> None:
        """Wake the members of a parked group one after another, routing each to the source."""
        for ent in members:
            async with ent._teardown_lock:
                if (
                    self._is_announcing()
                    or ent._is_announcing()
                    or (
                        pool is not None
                        and decoder_id is not None
                        and pool.is_borrowed(decoder_id)
                    )
                ):
                    continue
                await ent._async_wake_zone()
                if source_num is not None and not (
                    self._is_announcing()
                    or ent._is_announcing()
                    or (
                        pool is not None
                        and decoder_id is not None
                        and pool.is_borrowed(decoder_id)
                    )
                ):
                    await ent._route_to(source_num, sent)
                ent.async_write_ha_state()

    async def _async_finish_group_wake(
        self,
        members_task: asyncio.Task[None] | None,
        play: Coroutine[Any, Any, None] | None = None,
    ) -> None:
        """Run ``play`` next to the members' wake, then wait for the wake to end.

        Whatever way it ends, no room is left reporting on while its amplifier is
        still off, and a failed or cancelled play stops the members' wake.
        """
        try:
            if play is not None:
                await play
            if members_task is not None:
                await members_task
        except BaseException:
            if members_task is not None:
                members_task.cancel()
                await asyncio.gather(members_task, return_exceptions=True)
            raise
        finally:
            pool = self._get_pool()
            for ent in self._group_entities(pool) if pool else [self]:
                if ent._wake_pending:
                    ent._wake_pending = False
                    ent.async_write_ha_state()

    async def _async_drop_from_group(self, pool: DecoderPool, leader_id: str) -> None:
        """Drop this member from group when its source changes on the bus."""
        async with self._teardown_lock:
            current_leader = pool.get_leader(self.entity_id)
            if self._is_announcing() or current_leader is None:
                return
            await pool.remove_group_member(self.entity_id)
            if pool.get_leader(self.entity_id) is not None:
                return
            self._cancel_pending_off()
            self._cancel_auto_off()
            self._parked = False
            self._wake_pending = False
            self.async_write_ha_state()
            runtime = self._runtime_data
            leader_ent = (
                runtime.media_players.get(current_leader) if runtime else None
            )
            if leader_ent:
                leader_ent.async_write_ha_state()

    async def _async_drop_leader_on_source_change(
        self, pool: DecoderPool, source_num: int, environment: str
    ) -> None:
        """Drop this leader from its streaming session when its source changes on the bus."""
        if self._turning_off or self._dropping_decoder or self._announcing:
            return
        self._dropping_decoder = True
        try:
            async with self._teardown_lock:
                await self._async_drop_leader_on_source_change_locked(
                    pool, source_num, environment
                )
        finally:
            self._dropping_decoder = False

    async def _async_drop_leader_on_source_change_locked(
        self, pool: DecoderPool, source_num: int, environment: str
    ) -> None:
        """Execute leader source-change drop while holding ``_teardown_lock``."""
        if self._turning_off or self._announcing:
            return
        runtime = self._runtime_data
        members = pool.get_members(self.entity_id)

        # Any members sharing this environment also switch to source_num
        same_env_members: list[str] = []
        if runtime is not None:
            same_env_members = [
                m
                for m in members
                if m in runtime.media_players
                and runtime.media_players[m]._matrix_environment() == environment
            ]
            for same_m in same_env_members:
                await pool.remove_group_member(same_m)
                same_ent = runtime.media_players.get(same_m)
                if same_ent:
                    same_ent._attr_source = self._source_label(source_num)
                    same_ent._cancel_pending_off()
                    same_ent._cancel_auto_off()
                    same_ent._parked = False
                    same_ent._wake_pending = False
                    same_ent.async_write_ha_state()

        remaining_members = [m for m in members if m not in same_env_members]

        if remaining_members:
            new_leader_id = remaining_members[0]
            new_leader_ent = runtime.media_players.get(new_leader_id) if runtime else None
            result = await pool.transfer_leadership(self.entity_id, new_leader_id)
            if result and new_leader_ent:
                new_leader_ent._active_decoder = result[0]
                new_leader_ent._claim_gen += 1
                new_leader_ent._cancel_pending_off()
                new_leader_ent._cancel_auto_off()

            self._active_decoder = None
            self._claim_gen += 1
            self._cancel_pending_off()
            self._cancel_auto_off()
            self._parked = False
            self._wake_pending = False
            self.async_write_ha_state()

            if new_leader_ent:
                new_leader_ent.async_write_ha_state()
            for mem_id in remaining_members[1:]:
                mem_ent = runtime.media_players.get(mem_id) if runtime else None
                if mem_ent:
                    mem_ent.async_write_ha_state()

            LOGGER.info(
                "%s: leader source changed to %d on bus — transferred leadership to %s",
                self.entity_id,
                source_num,
                new_leader_id,
            )
        else:
            # Standalone leader or solo player on decoder: detach local state BEFORE
            # stopping playback, keeping the pool claim held until the stop finishes
            # (and releasing in finally while _dropping_decoder stays True).
            active_dec = self._active_decoder or pool.owned_decoder(self.entity_id)
            self._active_decoder = None
            self._claim_gen += 1
            self._cancel_pending_off()
            self._cancel_auto_off()
            self._parked = False
            self._wake_pending = False
            try:
                if active_dec and not pool.is_borrowed(active_dec):
                    await self._async_stop_decoder(active_dec)
            finally:
                if pool.get_leader(self.entity_id) is None and (
                    active_dec is None or pool.owned_decoder(self.entity_id) == active_dec
                ):
                    await pool.release(self.entity_id)
                self.async_write_ha_state()
            LOGGER.info(
                "%s: source changed to %d on bus — released streaming decoder",
                self.entity_id,
                source_num,
            )

    async def _async_wake_members(
        self,
        pool: DecoderPool,
        decoder_id: str,
        source_num: int,
        route: bool,
        sent: set[str],
    ) -> None:
        """Wake and route the members of this leader's group, one after another."""
        runtime = self._runtime_data
        for member_id in pool.get_members(self.entity_id):
            member_ent = runtime.media_players.get(member_id) if runtime else None
            member_env = member_ent._matrix_environment() if member_ent else None
            if member_env:
                owner = pool.environment_owner(member_env, exclude=member_id)
                if owner is not None and pool.get_assignment(owner) != decoder_id:
                    LOGGER.warning(
                        "%s: dropping member %s from group — environment %s is already streaming to %s",
                        self.entity_id,
                        member_id,
                        member_env,
                        owner,
                    )
                    await pool.remove_group_member(member_id)
                    if member_ent:
                        member_ent.async_write_ha_state()
                    continue

            # Routing follows the same opt-in as the leader's own; the
            # member's amplifier is switched on either way.
            if member_ent:
                async with member_ent._teardown_lock:
                    if (
                        not self._is_announcing()
                        and not member_ent._is_announcing()
                        and not pool.is_borrowed(decoder_id)
                    ):
                        if route:
                            await member_ent._route_to(source_num, sent)
                            if (
                                self._is_announcing()
                                or member_ent._is_announcing()
                                or pool.is_borrowed(decoder_id)
                            ):
                                continue
                        await member_ent._async_wake_zone()
                        member_ent.async_write_ha_state()

    async def _async_release_after_failure(
        self,
        pool: DecoderPool,
        *,
        decoder_id: str | None = None,
        claim_gen: int | None = None,
    ) -> None:
        """Give back a decoder that could not be started, and republish the group.

        Releasing a leader disbands its group, so the members' ``group_members``
        change as well as this zone's.
        """
        async with self._teardown_lock:
            if (
                self._is_announcing()
                or (decoder_id is not None and pool.is_borrowed(decoder_id))
                or (
                    claim_gen is not None
                    and (self._claim_gen != claim_gen or self._active_decoder != decoder_id)
                )
            ):
                return
            members = pool.get_members(self.entity_id)
            await pool.release(self.entity_id)
            self._active_decoder = None
            self._claim_gen += 1
            self.async_write_ha_state()
            for member_id in members:
                self._write_zone_state(member_id)

    async def _async_auto_join_active_stream(self) -> None:
        """Auto-join an active streaming group when this room turns on or adjusts volume."""
        if self._auto_joining or self._announcing:
            return
        self._auto_joining = True
        try:
            options = self._options()
            if not options.get(CONF_AUTO_JOIN_STREAMING, DEFAULT_AUTO_JOIN_STREAMING):
                return

            pool = self._get_pool()
            runtime = self._runtime_data
            if pool is None or runtime is None or not pool.is_configured:
                return

            # Already in a group or owns a decoder
            if (
                pool.get_leader(self.entity_id)
                or pool.is_leader(self.entity_id)
                or self._active_decoder
                or pool.owned_decoder(self.entity_id)
            ):
                return

            if (
                self._attr_state != MediaPlayerState.ON
                or self._parked
                or self._turning_off
                or self._dropping_decoder
                or self._pending_off_task is not None
            ):
                return

            source_num = (
                self._source_number(self._attr_source)
                if self._attr_source
                else None
            )
            if source_num is None:
                source_num = self._default_source()
            if source_num is None:
                return

            decoder_id = pool.get_decoder_for_source(source_num)
            if decoder_id is None or pool.is_borrowed(decoder_id):
                return

            leader_id = pool.get_decoder_owner(decoder_id)
            if not leader_id or leader_id == self.entity_id:
                return

            leader_ent = runtime.media_players.get(leader_id)
            if (
                leader_ent is None
                or leader_ent._turning_off
                or leader_ent._dropping_decoder
                or leader_ent._is_announcing()
            ):
                return

            if self._bus_wake_seq <= pool.claim_seq(decoder_id):
                return

            dec_state = self._resolve_playback_state(decoder_id, allow_idle=False)
            if dec_state not in (
                MediaPlayerState.PLAYING,
                MediaPlayerState.BUFFERING,
            ):
                return

            async with self._teardown_lock:
                if (
                    self._is_announcing()
                    or self._attr_state != MediaPlayerState.ON
                    or self._parked
                    or self._turning_off
                    or self._dropping_decoder
                    or self._pending_off_task is not None
                    or pool.get_leader(self.entity_id)
                    or pool.is_leader(self.entity_id)
                    or self._active_decoder
                    or pool.owned_decoder(self.entity_id)
                    or pool.is_borrowed(decoder_id)
                    or pool.get_decoder_owner(decoder_id) != leader_id
                    or leader_ent._turning_off
                    or leader_ent._dropping_decoder
                    or leader_ent._is_announcing()
                    or self._bus_wake_seq <= pool.claim_seq(decoder_id)
                ):
                    return

                member_env = self._matrix_environment()
                try:
                    added = await pool.add_member(leader_id, self.entity_id, member_env)
                except EnvironmentBusyError as err:
                    LOGGER.debug(
                        "%s: cannot auto-join group of %s: %s",
                        self.entity_id,
                        leader_id,
                        err,
                    )
                    return
                except Exception as err:  # noqa: BLE001
                    LOGGER.warning(
                        "%s: unexpected error auto-joining group of %s: %s",
                        self.entity_id,
                        leader_id,
                        err,
                    )
                    return
                if added is None:
                    return

                self._active_decoder = None
                self._cancel_auto_off()
                self._cancel_pending_off()
                if self._attr_source is None:
                    self._attr_source = self._source_label(source_num)

                await leader_ent._async_apply_decoder_feed_volume(
                    decoder_id, suppress_errors=True
                )
                self.async_write_ha_state()
                leader_ent.async_write_ha_state()
                LOGGER.info(
                    "%s: physical wall activation auto-joined active streaming group of %s on source %d",
                    self.entity_id,
                    leader_id,
                    source_num,
                )
        finally:
            self._auto_joining = False
