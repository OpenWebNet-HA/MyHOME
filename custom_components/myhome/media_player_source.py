"""Source names and matrix routing of a MyHOME audio zone."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from homeassistant.components.media_player.const import MediaPlayerState
from homeassistant.exceptions import HomeAssistantError
from OWNd.message import OWNSoundCommand, OWNSoundDiffusionCommand

from .const import (
    CONF_SOURCE_DEFAULTS,
    CONF_SOURCE_NAME,
    CONF_SOURCE_SLOTS,
    DOMAIN,
    LOGGER,
    SOURCE_UNCONFIGURED_SUFFIX,
)
from .media_player_routing import (
    async_send_who22_route,
    routing_address,
    zone_environment,
)
from .media_player_zone import ZoneBase

# Music Assistant turns on and joins the rooms of a group one call at a time. A routing
# frame is not sent again while the previous copy is younger than this (seconds).
_ROUTE_REPEAT_WINDOW = 8.0


def _rollback_frame_stamp(
    recent: dict[str, float],
    frame: str,
    stamped_at: float,
) -> None:
    """Drop ``recent[frame]`` only if no newer concurrent task overwrote it."""
    if recent.get(frame) == stamped_at:
        recent.pop(frame, None)


class ZoneSourceLayer(ZoneBase):
    """Which matrix input a zone listens to, and how it is switched."""

    def _options(self) -> dict[str, Any]:
        """Return the config entry options, or an empty mapping when unavailable."""
        entry = getattr(getattr(self, "platform", None), "config_entry", None)
        return dict(getattr(entry, "options", None) or {})

    def _source_names(self) -> dict[int, str]:
        """Return ``{source_number: name}`` for every source the user configured.

        An empty mapping means the installation has not been described yet; the
        entity then falls back to the legacy ``Source N`` labels and assumes
        nothing about which matrix inputs are wired.
        """
        options = self._options()
        names: dict[int, str] = {}
        for i in range(1, CONF_SOURCE_SLOTS + 1):
            name = str(options.get(CONF_SOURCE_NAME.format(i), "") or "").strip()
            if name:
                names[i] = name
        return names

    def _source_label(self, source_num: int) -> str:
        """Return the label to show for ``source_num``.

        Once the user has named their sources, a zone routed to an input that
        was left blank is labelled as unconfigured rather than as a plausible
        looking "Source N" — a wall panel can route a room to an input that has
        nothing wired to it, and the resulting silence or hiss should be
        visible in Home Assistant instead of unexplained.
        """
        names = self._source_names()
        if source_num in names:
            return names[source_num]
        if names:
            return f"Source {source_num}{SOURCE_UNCONFIGURED_SUFFIX}"
        return f"Source {source_num}"

    def _warn_unconfigured_source(self, source_num: int) -> None:
        """Log once when this zone is routed to an input that has no source.

        A wall panel can route a room to a matrix input that nothing is wired
        to; the room then plays silence or amplified noise with no indication
        of why.  The integration deliberately does not "fix" this — the user
        made that choice at the panel — but it does say so, once per source,
        so the cause is findable.
        """
        names = self._source_names()
        if not names or source_num in names:
            return
        if source_num in self._warned_sources:
            return
        self._warned_sources.add(source_num)
        LOGGER.warning(
            "%s: routed to matrix source %d, which is not configured in the "
            "MyHOME options. If nothing is wired to that input the zone will "
            "play silence or noise. Select a configured source, or name this "
            "input in the integration options if it does exist.",
            self.entity_id,
            source_num,
        )

    def _source_number(self, source: str) -> int | None:
        """Resolve a source label back to its BTicino source number.

        Once sources are named only those names resolve, so an input left
        blank — nothing wired to it — cannot be selected under its legacy
        ``Source N`` label either.
        """
        names = self._source_names()
        if names:
            for number, name in names.items():
                if name == source:
                    return number
            return None
        prefix = "Source "
        if source.startswith(prefix):
            candidate = source[len(prefix) :]
            if candidate.isdigit() and 1 <= int(candidate) <= CONF_SOURCE_SLOTS:
                return int(candidate)
        return None

    def _default_source(self) -> int | None:
        """Return the source this zone's environment should default to.

        Configured per environment rather than per zone: the matrix routes per
        output and an output serves a whole environment, so two amplifiers in
        the same room cannot sit on different inputs. ``None`` means "leave the
        routing alone", which is the default.
        """
        defaults = self._options().get(CONF_SOURCE_DEFAULTS) or {}
        if not isinstance(defaults, dict):
            return None
        matrix_env = self._matrix_environment()
        zone_env = zone_environment(self._where)
        value = defaults.get(matrix_env) if matrix_env is not None else None
        if value is None and zone_env is not None and zone_env != matrix_env:
            value = defaults.get(zone_env)
        try:
            source = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return source if 1 <= source <= CONF_SOURCE_SLOTS else None

    def _routing_configured(self) -> bool:
        """Return ``True`` once the user has described the matrix in the options.

        Naming a source or setting an environment default is the opt-in for
        automatic routing.  Until then the integration keeps its original
        behaviour and trusts the routing set at the wall panels, so upgrading
        does not start switching rooms on decoder slot numbers nobody checked.
        """
        return bool(self._source_names()) or self._default_source() is not None

    def _routing_frames(self, source_num: int) -> list[str] | None:
        """Return the activate + route frames for ``source_num``.

        ``None`` when no valid pair exists: the source is outside S1-S4 (for
        instance a decoder slot saved as ``0`` by an older options form), or
        the zone has no routing address (see :func:`routing_address`).

        On WHO=22-only gateways, emits the two immediate-ACK matrix frames
        (``*22*0#4#<env>*6##`` followed by ``*22*1#4#<env>*2#<S>##``), matching
        the exact two SCS telegrams produced by ``*16*3*1ES##`` without
        triggering ``bt_multi``'s ``WHAT 35`` 750 ms passive-AUX NACK.
        """
        if isinstance(source_num, bool) or not 1 <= source_num <= CONF_SOURCE_SLOTS:
            return None
        if self._uses_who22_commands():
            env = self._matrix_environment()
            if env is None or env == "0":
                return None
            return [
                str(OWNSoundDiffusionCommand.turn_off_area("6", int(env))),
                str(
                    OWNSoundDiffusionCommand.turn_on_with_source(
                        OWNSoundDiffusionCommand.source_address(source_num), int(env)
                    )
                ),
            ]
        route = routing_address(self._where, source_num)
        if route is None:
            return None
        return [f"*16*3*{100 + source_num}##", f"*16*3*{route}##"]

    def _evict_env_routing_recent(
        self, environment: str, keep_source: int | None = None
    ) -> None:
        """Drop stale routing stamps for ``environment`` targeting other sources."""
        if self._runtime_data is None or environment == "0":
            return
        recent = self._runtime_data.routing_recent
        for slot in range(1, CONF_SOURCE_SLOTS + 1):
            if slot != keep_source:
                recent.pop(f"*16*3*1{environment}{slot}##", None)
                recent.pop(f"*22*1#4#{environment}*2#{slot}##", None)

    def _confirm_env_hw_source(self, env: str | None, source_num: int) -> None:
        """Update ``_confirmed_hw_source`` and source label on this zone and co-environment siblings."""
        is_on = self._attr_state == MediaPlayerState.ON
        if is_on:
            self._confirmed_hw_source = source_num
        elif self._confirmed_hw_source != source_num:
            self._confirmed_hw_source = None
        if self._runtime_data is not None and env is not None:
            for other in list(self._runtime_data.media_players.values()):
                if (
                    other is not self
                    and isinstance(other, ZoneSourceLayer)
                    and other._matrix_environment() == env
                ):
                    if (
                        other._attr_state == MediaPlayerState.ON
                        or other._selected_source_while_off != source_num
                    ):
                        other._selected_source_while_off = None
                    new_label = other._source_label(source_num)
                    source_changed = other._attr_source != new_label
                    other._attr_source = new_label
                    if other._confirmed_hw_source != source_num:
                        other._confirmed_hw_source = (
                            source_num
                            if is_on and other._attr_state == MediaPlayerState.ON
                            else None
                        )
                    if source_changed and other.hass is not None and other.entity_id:
                        other.async_schedule_update_ha_state()

    def _rollback_env_hw_source(
        self, env: str | None, source_num: int | None
    ) -> None:
        """Clear ``_confirmed_hw_source`` on this zone and co-environment siblings."""
        if source_num is None or self._confirmed_hw_source == source_num:
            self._confirmed_hw_source = None
        if self._runtime_data is not None and env is not None:
            for other in list(self._runtime_data.media_players.values()):
                if (
                    other is not self
                    and isinstance(other, ZoneSourceLayer)
                    and other._matrix_environment() == env
                    and (
                        source_num is None
                        or other._confirmed_hw_source == source_num
                    )
                ):
                    other._confirmed_hw_source = None

    async def _route_to(
        self, source_num: int, sent: set[str] | None = None, *, coalesce: bool = False
    ) -> bool:
        """Send the routing frames for ``source_num``; ``False`` if impossible.

        ``sent`` collects the frames already sent while waking a group. The
        source-on frame is the same for every room and the route is the same
        for every room of an environment, and each frame costs a full gateway
        round trip (~0.8 s on the MH200), so a frame is sent once per group.
        ``coalesce`` (implied by ``sent``) also skips a frame the gateway was given
        within ``_ROUTE_REPEAT_WINDOW`` by an earlier call, whichever zone sent it.
        """
        frames = self._routing_frames(source_num)
        if frames is None:
            LOGGER.warning(
                "%s: cannot route amplifier %s to matrix source %s; leaving the routing unchanged",
                self.entity_id,
                self._where,
                source_num,
            )
            return False
        env = self._matrix_environment()
        if self._uses_who22_commands() and env is not None:
            route_frame = frames[1]
            if sent is not None:
                if route_frame in sent:
                    self._attr_source = self._source_label(source_num)
                    self._confirm_env_hw_source(env, source_num)
                    return True
                sent.add(route_frame)
            runtime = self._runtime_data
            sent_count = 0

            async def _send_who22_cmd(cmd: Any) -> Any:
                nonlocal sent_count
                written = await self._gateway_handler.send(cmd)
                sent_count += 1
                return written

            try:
                await async_send_who22_route(
                    _send_who22_cmd,
                    env,
                    source_num,
                    routing_recent=(
                        runtime.routing_recent if runtime is not None else None
                    ),
                    who22_disconnect_echoes=(
                        runtime.who22_disconnect_echoes
                        if runtime is not None
                        else None
                    ),
                    coalesce_window=(
                        _ROUTE_REPEAT_WINDOW
                        if (coalesce or sent is not None)
                        else None
                    ),
                    on_route_failed=lambda: self._rollback_env_hw_source(
                        env, source_num
                    ),
                )
            except BaseException:
                if sent_count > 0:
                    self._rollback_env_hw_source(env, None)
                raise
            self._attr_source = self._source_label(source_num)
            self._confirm_env_hw_source(env, source_num)
            return True
        for frame in frames:
            if sent is not None:
                if frame in sent:
                    continue
                sent.add(frame)
            if env is not None and frame == frames[-1]:
                self._evict_env_routing_recent(env, keep_source=source_num)
            recent: dict[str, float] | None = None
            prev_ts: float | None = None
            now = 0.0
            if self._runtime_data is not None:
                recent = self._runtime_data.routing_recent
                now = time.monotonic()
                prev_ts = recent.get(frame)
                if (
                    (coalesce or sent is not None)
                    and prev_ts is not None
                    and now - prev_ts < _ROUTE_REPEAT_WINDOW
                ):
                    continue
                recent[frame] = now
            try:
                written = await self._gateway_handler.send(OWNSoundCommand(frame))
            except BaseException:
                if recent is not None:
                    _rollback_frame_stamp(recent, frame, now)
                raise
            if isinstance(written, asyncio.Future) and recent is not None:

                def _on_route_written(
                    fut: asyncio.Future[float],
                    *,
                    _recent: dict[str, float] = recent,
                    _frame: str = frame,
                    _stamped_at: float = now,
                    _source_num: int = source_num,
                    _env: str | None = env,
                ) -> None:
                    if (
                        fut.cancelled()
                        or fut.exception() is not None
                        or getattr(fut, "_not_written", False)
                        or getattr(fut, "_gateway_nack", False)
                        or getattr(fut, "_no_answer", False)
                    ):
                        if _recent.get(_frame) == _stamped_at:
                            self._rollback_env_hw_source(_env, _source_num)
                        _rollback_frame_stamp(_recent, _frame, _stamped_at)

                written.add_done_callback(_on_route_written)
        self._attr_source = self._source_label(source_num)
        self._confirm_env_hw_source(env, source_num)
        return True

    def _environment_streamer(self) -> str | None:
        """Return another zone that streams from a decoder in this environment."""
        pool = self._get_pool()
        environment = self._matrix_environment()
        if pool is None or environment is None:
            return None
        return pool.environment_owner(environment, exclude=self.entity_id)

    def _environment_busy_error(self, owner: str, environment: str) -> HomeAssistantError:
        """Build the refusal for a zone whose environment already streams elsewhere.

        Music Assistant only shows this text, so it names the rooms instead of
        talking about entity ids and matrix inputs: the zones of one environment
        hang off one matrix output and cannot hear two different streams.
        """

        def label(entity_id: str) -> str:
            state = self.hass.states.get(entity_id)
            return str(state.attributes.get("friendly_name") or entity_id) if state else entity_id

        runtime = self._runtime_data
        sharing = sorted(
            {
                label(entity_id)
                for entity_id, zone in (runtime.media_players.items() if runtime else ())
                if entity_id not in (self.entity_id, owner)
                and (
                    zone._matrix_environment()
                    if hasattr(zone, "_matrix_environment")
                    else zone_environment(getattr(zone, "_where", ""))
                )
                == environment
            }
        )
        rooms = ", ".join(sharing) if sharing else "no other room"
        return HomeAssistantError(
            f"{self.entity_id}: {label(owner)} is already streaming in environment "
            f"{environment}, and zones in one environment share a matrix input "
            f"(also on it: {rooms})",
            translation_domain=DOMAIN,
            translation_key="environment_busy",
            translation_placeholders={
                "entity_id": str(self.entity_id),
                "owner_name": label(owner),
                "environment": environment,
                "rooms": rooms,
            },
        )

    async def _apply_default_source(self) -> None:
        """Route this zone's environment to its pending or default source, if set.

        Only called when the zone is switched on from Home Assistant. If the
        user explicitly selected a source while the zone was off, that choice
        takes precedence and is re-sent unconditionally after the amplifier
        wake sequence (which wakes the hardware on its stored input and would
        otherwise clobber the earlier route within ``_ROUTE_REPEAT_WINDOW``).
        Routing announced by a wall panel is left untouched — see
        :func:`_warn_unconfigured_source` — and so is an environment where
        another zone is streaming: the route is shared, and switching it would
        take that zone off its stream.
        """
        pending = self._selected_source_while_off
        self._selected_source_while_off = None
        target = pending if pending is not None else self._default_source()
        if target is None:
            return
        streamer = self._environment_streamer()
        if streamer is not None:
            LOGGER.info(
                "%s: not applying default source %d, %s is streaming in the same environment",
                self.entity_id,
                target,
                streamer,
            )
            return
        await self._route_to(target, coalesce=(pending is None))

    @property
    def source_list(self) -> list[str]:
        """Return the sources that can be selected.

        Once sources are named in the options only those are offered: an input
        with nothing wired to it is not a valid destination, and offering it
        would let the user route a room to silence or tuner hiss.  Without any
        configuration the legacy ``Source 1..4`` list is returned unchanged.
        """
        names = self._source_names()
        if names:
            return [names[number] for number in sorted(names)]
        return [f"Source {number}" for number in range(1, CONF_SOURCE_SLOTS + 1)]

    async def async_select_source(self, source: str) -> None:
        """Route this zone's environment to ``source``.

        Two frames are sent, the same pair a wall panel puts on the bus:
        ``*16*3*10S##`` activates the source device and ``*16*3*1ES##`` routes
        environment ``E`` to it.  The F441M switches per output, so every
        amplifier sharing this zone's environment follows along — that is
        matrix hardware behaviour, not a limitation of this integration.
        For the same reason the switch is refused while another zone of the
        environment streams from a decoder: it would take that zone off its
        stream while Home Assistant still showed it playing.

        Raises:
            HomeAssistantError: If ``source`` is not a known source label, the
                zone has no routing address (environment 0, or not a two-digit
                amplifier), or another zone of the environment is streaming.
        """
        if self._announcing:
            return
        source_num = self._source_number(source)
        if source_num is None:
            raise HomeAssistantError(
                f'{self.entity_id}: unknown source "{source}"',
                translation_domain=DOMAIN,
                translation_key="unknown_source",
                translation_placeholders={
                    "entity_id": str(self.entity_id),
                    "source": str(source),
                },
            )
        if self._routing_frames(source_num) is None:
            raise HomeAssistantError(
                f"{self.entity_id}: amplifier {self._where} has no matrix routing address",
                translation_domain=DOMAIN,
                translation_key="routing_unsupported",
                translation_placeholders={
                    "entity_id": str(self.entity_id),
                    "where": str(self._where),
                },
            )
        streamer = self._environment_streamer()
        if streamer is not None:
            environment = str(self._matrix_environment())
            raise self._environment_busy_error(streamer, environment)

        self._selected_source_while_off = (
            source_num if self._attr_state != MediaPlayerState.ON else None
        )
        if self._selected_source_while_off is not None:
            self._confirmed_hw_source = None
        await self._route_to(source_num, coalesce=True)
        self.async_schedule_update_ha_state()
