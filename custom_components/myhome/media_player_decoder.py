"""A MyHOME audio zone mirroring the decoder it listens to, and the anti-hiss auto-off."""

from __future__ import annotations

import asyncio
import math
from datetime import datetime
from typing import Any

from homeassistant.components import media_source
from homeassistant.components.media_player.const import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import LOGGER
from .decoder_pool import DecoderPool
from .media_player_pool import STREAM_INCOMPATIBLE_PLATFORMS
from .media_player_power import (
    AUTO_OFF_IDLE_DELAY,
    AUTO_OFF_PAUSED_DELAY,
    DECODER_PLAYING_STATES,
    calculate_auto_off_delay,
)
from .media_player_source import ZoneSourceLayer

# Anti-hiss auto-off delays and states (centralised in media_player_power)
_AUTO_OFF_IDLE_DELAY = AUTO_OFF_IDLE_DELAY
_AUTO_OFF_PAUSED_DELAY = AUTO_OFF_PAUSED_DELAY
_DECODER_PLAYING_STATES = DECODER_PLAYING_STATES
_ACTIVE_PLAYBACK_STATES: tuple[MediaPlayerState, ...] = (
    MediaPlayerState.PLAYING,
    MediaPlayerState.PAUSED,
    MediaPlayerState.BUFFERING,
)

# Baseline line-level feed volume (75%) applied to backend streaming decoders
# before adding the configured pre-gain offset (0 = Pre-Amp OFF / untouched).
DEFAULT_DECODER_FEED_LEVEL = 0.75
_DECODER_STOP_TIMEOUT = 5.0  # seconds cap for blocking decoder stop/pause calls


def decoder_feed_volume(pre_gain_pct: Any) -> float | None:
    """Return the fixed line-level decoder volume for ``pre_gain_pct``, or ``None``.

    When ``pre_gain_pct <= 0`` (``0 = Pre-Amp OFF``), the integration leaves the
    backend decoder's volume untouched (returns ``None``).  For ``pre_gain_pct > 0``,
    the decoder is driven at a fixed high line-level feed above the 75% baseline:
    ``min(1.0, 0.75 + pre_gain_pct / 100.0)``.  This keeps the analog signal on the
    2-wire SCS bus strong regardless of any individual room's listening volume, so
    room amplifiers operate at lower gain without amplifying bus hiss.
    """
    if isinstance(pre_gain_pct, bool) or not isinstance(pre_gain_pct, (int, float)):
        return None
    if not math.isfinite(pre_gain_pct) or pre_gain_pct <= 0:
        return None
    return min(1.0, round(DEFAULT_DECODER_FEED_LEVEL + float(pre_gain_pct) / 100.0, 4))


class ZoneDecoderLayer(ZoneSourceLayer):
    """Playback state, metadata and volume of the decoder a zone hears."""

    def _needs_feed_volume_sync(self, entity_id: str, feed_volume: float) -> bool:
        """Return ``True`` when ``entity_id`` is online, supports volume_set, and differs from ``feed_volume``."""
        state = self.hass.states.get(entity_id) if self.hass else None
        if state is None:
            return True
        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        raw_features = state.attributes.get(ATTR_SUPPORTED_FEATURES)
        if (
            isinstance(raw_features, int)
            and not isinstance(raw_features, bool)
            and not (raw_features & int(MediaPlayerEntityFeature.VOLUME_SET))
        ):
            return False
        cur_vol = state.attributes.get("volume_level")
        if isinstance(cur_vol, bool) or not isinstance(cur_vol, (int, float)):
            return True
        return not math.isfinite(cur_vol) or abs(float(cur_vol) - feed_volume) >= 1e-3

    async def _async_apply_decoder_feed_volume(
        self,
        decoder_id: str | None = None,
        *,
        suppress_errors: bool = False,
    ) -> None:
        """Drive the backend decoder at its configured fixed line-level feed volume."""
        dec_id = decoder_id or self._active_decoder
        if not dec_id:
            return
        pool = self._get_pool()
        if not pool:
            return
        feed_volume = decoder_feed_volume(pool.get_pre_gain(dec_id))
        if feed_volume is None:
            return
        target_dec = self._streaming_target(dec_id) or dec_id
        need_target = self._needs_feed_volume_sync(target_dec, feed_volume)
        need_hw = target_dec != dec_id and self._needs_feed_volume_sync(dec_id, feed_volume)
        if not need_target and not need_hw:
            return
        self._syncing_volume = True
        try:
            if need_target:
                if suppress_errors:
                    try:
                        await self.hass.services.async_call(
                            "media_player",
                            "volume_set",
                            {"entity_id": target_dec, "volume_level": feed_volume},
                        )
                    except Exception as err:
                        LOGGER.debug(
                            "%s: failed to set feed volume on %s: %s",
                            self.entity_id,
                            target_dec,
                            err,
                        )
                else:
                    await self.hass.services.async_call(
                        "media_player",
                        "volume_set",
                        {"entity_id": target_dec, "volume_level": feed_volume},
                    )
            if need_hw:
                try:
                    await self.hass.services.async_call(
                        "media_player",
                        "volume_set",
                        {"entity_id": dec_id, "volume_level": feed_volume},
                    )
                except Exception as err:
                    LOGGER.debug(
                        "%s: failed to set feed volume on hardware decoder %s: %s",
                        self.entity_id,
                        dec_id,
                        err,
                    )
        finally:
            self._syncing_volume = False

    @property
    def _effective_decoder(self) -> str | None:
        """Return the active decoder, or the decoder associated with the current source."""
        if self._active_decoder:
            return self._active_decoder
        pool = self._get_pool()
        source_num = (
            self._source_number(self._attr_source)
            if self._attr_source
            else self._default_source()
        )
        if pool and source_num is not None:
            assigned = pool.get_assignment(self.entity_id)
            # A group member listens to the leader's decoder only while its
            # environment is routed there. Without automatic routing it may
            # still be on another input, and an input never reported on the
            # bus is not evidence either way, so only a known match mirrors.
            if assigned and source_num == pool.decoder_source(assigned):
                return assigned
        if (
            self._attr_state == MediaPlayerState.ON
            and self._pending_off_task is None
            and source_num is not None
            and pool
        ):
            return pool.get_decoder_for_source(source_num)
        return None

    def _decoders_refusing(
        self, pool: DecoderPool, media_type: str, media_id: str = ""
    ) -> set[str]:
        """Return the decoders whose integration cannot play ``media_type`` / ``media_id``."""
        is_media_src = bool(media_id) and media_source.is_media_source_id(media_id)
        refusing: set[str] = set()
        for decoder_id in pool.stream_incompatible:
            companion_id = self._streaming_target(decoder_id)
            if companion_id and companion_id != decoder_id:
                continue
            accepted = STREAM_INCOMPATIBLE_PLATFORMS.get(
                self._decoder_platform(decoder_id) or "", frozenset()
            )
            if is_media_src or media_type not in accepted:
                refusing.add(decoder_id)
        return refusing

    def _resolve_decoder_play_target(
        self, decoder_id: str, media_type: str, media_id: str
    ) -> str:
        """Return the entity (primary or companion) that should execute ``play_media``."""
        companion_id = self._streaming_target(decoder_id)
        if not companion_id or companion_id == decoder_id:
            return decoder_id
        accepted = STREAM_INCOMPATIBLE_PLATFORMS.get(
            self._decoder_platform(decoder_id) or "", frozenset()
        )
        if (
            media_type not in accepted
            or (bool(media_id) and media_source.is_media_source_id(media_id))
        ):
            return companion_id
        dec_state = self.hass.states.get(decoder_id) if self.hass else None
        if (
            dec_state is not None
            and dec_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            and media_id.startswith(("http://", "https://"))
        ):
            return companion_id
        return decoder_id

    def _decoders_requiring_offline_primary(
        self, pool: DecoderPool, media_type: str, media_id: str = ""
    ) -> set[str]:
        """Return companion-paired decoders whose primary is required for this media but offline."""
        if not self.hass:
            return set()
        offline: set[str] = set()
        for decoder_id in pool.configured_decoder_ids:
            companion_id = self._streaming_target(decoder_id)
            if not companion_id or companion_id == decoder_id:
                continue
            if self._resolve_decoder_play_target(decoder_id, media_type, media_id) == decoder_id:
                dec_state = self.hass.states.get(decoder_id)
                if dec_state is not None and dec_state.state in (
                    STATE_UNAVAILABLE,
                    STATE_UNKNOWN,
                ):
                    offline.add(decoder_id)
        return offline

    @callback
    def _track_decoders(self) -> None:
        """Watch the state of the current pool's decoders, replacing any earlier watch."""
        self._untrack_decoders()
        pool = self._get_pool()
        if pool and hasattr(pool, "companion_map") and isinstance(pool.companion_map, dict):
            self._companion_cache = dict(pool.companion_map)
        else:
            self._companion_cache = {}
        if pool and pool.is_configured:
            self._unsub_decoders = async_track_state_change_event(
                self.hass,
                pool.decoder_entity_ids,
                self._async_decoder_state_changed,
            )

    @callback
    def _untrack_decoders(self) -> None:
        """Stop watching decoder state."""
        if self._unsub_decoders is not None:
            self._unsub_decoders()
            self._unsub_decoders = None

    def _entity_supports_feature(
        self, entity_id: str, feature: MediaPlayerEntityFeature
    ) -> bool:
        """Return True if ``entity_id`` is available and advertises ``feature``."""
        state = self.hass.states.get(entity_id) if self.hass else None
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        raw_features = state.attributes.get(ATTR_SUPPORTED_FEATURES)
        if isinstance(raw_features, bool) or not isinstance(raw_features, int):
            return True
        return bool(raw_features & int(feature))

    async def _async_call_decoder_service(
        self, entity_id: str, service: str
    ) -> bool:
        """Best-effort bounded blocking call of a media_player service on a backend decoder."""
        try:
            async with asyncio.timeout(_DECODER_STOP_TIMEOUT):
                await self.hass.services.async_call(
                    "media_player", service, {"entity_id": entity_id}, blocking=True
                )
            return True
        except Exception as err:  # noqa: BLE001
            LOGGER.debug(
                "%s: failed to call %s on decoder %s: %s",
                self.entity_id,
                service,
                entity_id,
                err,
            )
            return False

    async def _async_stop_decoder(self, decoder_id: str | None) -> None:
        """Best-effort stop of a backend decoder and its streaming companion.

        Checks ``MediaPlayerEntityFeature.STOP`` before invoking ``media_stop`` so
        players without stop support (such as ``cambridge_audio`` on Cast/Spotify/idle)
        never trigger HA Core ``ServiceNotSupported`` error logs. Falls back to
        ``media_pause`` only while the player is actively playing/buffering, lacks
        ``STOP`` (or ``media_stop`` failed at runtime), supports ``PAUSE``, and no
        actively playing companion stop is already handling it.
        """
        if not decoder_id or not self.hass:
            return
        target_dec = self._streaming_target(decoder_id) or decoder_id
        companion_stopped = False
        target_state = self.hass.states.get(target_dec)
        target_was_playing = (
            target_state is not None and target_state.state in _DECODER_PLAYING_STATES
        )

        target_stopped = False
        if self._entity_supports_feature(target_dec, MediaPlayerEntityFeature.STOP):
            target_stopped = await self._async_call_decoder_service(target_dec, "media_stop")
            if target_stopped:
                companion_stopped = target_dec != decoder_id and target_was_playing
        if (
            not target_stopped
            and target_was_playing
            and self._entity_supports_feature(target_dec, MediaPlayerEntityFeature.PAUSE)
        ):
            if await self._async_call_decoder_service(target_dec, "media_pause"):
                companion_stopped = target_dec != decoder_id

        if target_dec != decoder_id:
            hw_stopped = False
            if self._entity_supports_feature(decoder_id, MediaPlayerEntityFeature.STOP):
                hw_stopped = await self._async_call_decoder_service(decoder_id, "media_stop")
            if (
                not hw_stopped
                and not companion_stopped
                and self._entity_supports_feature(decoder_id, MediaPlayerEntityFeature.PAUSE)
                and (hw_st := self.hass.states.get(decoder_id)) is not None
                and hw_st.state in _DECODER_PLAYING_STATES
            ):
                await self._async_call_decoder_service(decoder_id, "media_pause")

    async def _forward_to_decoder(self, service: str) -> None:
        """Forward a media_player service call to the active backend decoder.

        Args:
            service: HA service name e.g. ``"media_pause"``.
        """
        if self._announcing:
            return
        pool = self._get_pool()
        if pool:
            leader_id = pool.get_leader(self.entity_id)
            if leader_id and leader_id != self.entity_id:
                LOGGER.debug(
                    "%s: ignoring %s on group member; transport is managed by leader %s",
                    self.entity_id,
                    service,
                    leader_id,
                )
                return

        eff_dec = self._effective_decoder
        if eff_dec and not (pool is not None and pool.is_borrowed(eff_dec)):
            if service == "media_stop":
                await self._async_stop_decoder(eff_dec)
                return
            target_dec = self._streaming_target(eff_dec) or eff_dec
            await self.hass.services.async_call("media_player", service, {"entity_id": target_dec})

    def _resolve_playback_state(
        self, decoder_id: str, allow_idle: bool = False
    ) -> MediaPlayerState | None:
        """Resolve playback state from decoder and optional streaming companion."""
        if not self.hass:
            return None
        companion = self._streaming_target(decoder_id)
        comp_state = (
            self.hass.states.get(companion)
            if companion and companion != decoder_id
            else None
        )
        if comp_state is not None and comp_state.state in _ACTIVE_PLAYBACK_STATES:
            return MediaPlayerState(comp_state.state)

        dec_state = self.hass.states.get(decoder_id)
        if dec_state is not None and dec_state.state in _ACTIVE_PLAYBACK_STATES:
            return MediaPlayerState(dec_state.state)

        if allow_idle:
            if dec_state is not None and dec_state.state == MediaPlayerState.IDLE:
                return MediaPlayerState.IDLE
            if comp_state is not None and comp_state.state == MediaPlayerState.IDLE:
                return MediaPlayerState.IDLE
        return None

    @property
    def state(self) -> MediaPlayerState | None:
        """Mirror the decoder's playback state when streaming.

        When the zone is actively streaming or passively routed to a decoder, the
        playback state (PLAYING, PAUSED, BUFFERING) is mirrored from the
        decoder.  A directly claimed decoder also mirrors IDLE.  The zone's
        own ON/OFF state (from BTicino hardware events) is used as the fallback.
        """
        if self._announce_hold_state is not None:
            return self._announce_hold_state
        if self._attr_state == MediaPlayerState.OFF:
            # A parked room has its amplifier off but its group intact. Music
            # Assistant dissolves a group whose leader reports "off", so a
            # parked room says what is true of the music: it can resume.
            if self._wake_pending:
                return MediaPlayerState.ON
            return self._parked_state() if self._parked else MediaPlayerState.OFF
        if self._active_decoder:
            active_state = self._resolve_playback_state(self._active_decoder, allow_idle=True)
            if active_state is not None:
                return active_state
        eff_dec = self._effective_decoder
        if eff_dec:
            eff_state = self._resolve_playback_state(eff_dec, allow_idle=False)
            if eff_state is not None:
                return eff_state
        return self._attr_state

    def _parked_state(self) -> MediaPlayerState:
        """State shown for a parked room: paused if its decoder is paused, else idle."""
        pool = self._get_pool()
        if pool is not None:
            leader_id = pool.get_leader(self.entity_id) or self.entity_id
            decoder_id = pool.owned_decoder(leader_id)
            if decoder_id:
                for entity_id in {decoder_id, self._streaming_target(decoder_id) or decoder_id}:
                    state = self.hass.states.get(entity_id)
                    if state is not None and state.state == MediaPlayerState.PAUSED:
                        return MediaPlayerState.PAUSED
        return MediaPlayerState.IDLE

    def _should_mirror_decoder_media(self) -> bool:
        """Return True when decoder media attributes may be mirrored onto this zone.

        Suppressed while an announcement owns the zone (``self._announcing``) so
        ephemeral ``/api/myhome/announce/...`` clips are never misread by Music
        Assistant as external playback takeover and never corrupt Flow Mode
        timelines or artwork during announcements.
        """
        return not self._announcing and self.state != MediaPlayerState.OFF

    @property
    def media_content_id(self) -> str | None:
        """Return the current media content ID from the active decoder."""
        if not self._should_mirror_decoder_media():
            return None
        val = self._get_decoder_attr("media_content_id")
        return val if isinstance(val, str) and val else None

    @property
    def media_content_type(self) -> str | None:
        """Return the current media content type from the active decoder."""
        if not self._should_mirror_decoder_media():
            return None
        val = self._get_decoder_attr("media_content_type")
        return val if isinstance(val, str) and val else None

    @property
    def media_duration(self) -> int | None:
        """Return the current track duration in seconds from the active decoder."""
        if not self._should_mirror_decoder_media():
            return None
        raw = self._get_decoder_attr("media_duration")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        if not math.isfinite(raw) or raw <= 0:
            return None
        duration = int(raw)
        return duration if duration > 0 else None

    @property
    def media_position(self) -> int | None:
        """Return the current playback position in seconds from the active decoder."""
        if not self._should_mirror_decoder_media():
            return None
        raw = self._get_decoder_attr("media_position")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        if not math.isfinite(raw) or raw < 0:
            return None
        return int(raw)

    @property
    def media_position_updated_at(self) -> datetime | None:
        """Return the UTC timestamp when ``media_position`` was last updated."""
        if not self._should_mirror_decoder_media() or self.media_position is None:
            return None
        raw = self._get_decoder_attr("media_position_updated_at")
        if isinstance(raw, datetime):
            return dt_util.as_utc(raw) if raw.tzinfo is not None else None
        if isinstance(raw, str):
            parsed = dt_util.parse_datetime(raw)
            if parsed is not None and parsed.tzinfo is not None:
                return dt_util.as_utc(parsed)
        return None

    @property
    def media_title(self) -> str | None:
        """Return the current track title from the active decoder."""
        if not self._should_mirror_decoder_media():
            return None
        val = self._get_decoder_attr("media_title")
        return str(val) if val is not None else None

    @property
    def media_artist(self) -> str | None:
        """Return the current artist name from the active decoder."""
        if not self._should_mirror_decoder_media():
            return None
        val = self._get_decoder_attr("media_artist")
        return str(val) if val is not None else None

    @property
    def media_album_name(self) -> str | None:
        """Return the current album name from the active decoder."""
        if not self._should_mirror_decoder_media():
            return None
        val = self._get_decoder_attr("media_album_name")
        return str(val) if val is not None else None

    @property
    def entity_picture(self) -> str | None:
        """Return the album art URL from the active decoder."""
        if not self._should_mirror_decoder_media():
            return None
        val = self._get_decoder_attr("entity_picture")
        return str(val) if val is not None else None

    def _get_decoder_attr(self, attr: str) -> Any:
        """Read an attribute from the active or effective decoder's current HA state.

        Companion-vs-primary precedence matches :meth:`_resolve_playback_state`:
        an actively playing/paused/buffering companion wins (falling back to the
        primary if the companion omits ``attr``); when only the primary is
        actively playing/paused/buffering, read strictly from the primary so an
        idle/off companion cannot shadow it with stale metadata; otherwise check
        the primary first and fall back to the companion.

        Args:
            attr: The state attribute name (e.g. ``"media_title"``).

        Returns:
            The attribute value, or ``None`` if no decoder is active or the
            attribute is not present.
        """
        eff_dec = self._effective_decoder
        if not eff_dec or not self.hass:
            return None
        raw_primary = self.hass.states.get(eff_dec)
        primary_state = (
            raw_primary
            if raw_primary is not None
            and raw_primary.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            else None
        )
        companion = self._streaming_target(eff_dec)
        raw_comp = (
            self.hass.states.get(companion)
            if companion and companion != eff_dec
            else None
        )
        comp_state = (
            raw_comp
            if raw_comp is not None
            and raw_comp.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            else None
        )
        if comp_state is not None and comp_state.state in _ACTIVE_PLAYBACK_STATES:
            val = comp_state.attributes.get(attr)
            if val is not None:
                return val
            return primary_state.attributes.get(attr) if primary_state is not None else None
        if primary_state is not None and primary_state.state in _ACTIVE_PLAYBACK_STATES:
            return primary_state.attributes.get(attr)
        if primary_state is not None:
            val = primary_state.attributes.get(attr)
            if val is not None:
                return val
        if comp_state is not None:
            return comp_state.attributes.get(attr)
        return None

    def _effective_pair_auto_off_state(
        self,
        watched: str,
        target_dec: str,
        event_entity: str,
        new_state_val: str,
    ) -> str:
        """Resolve combined anti-hiss state across a decoder and its streaming companion.

        Single-entity decoders pass ``new_state_val`` through unchanged. For companion
        pairs, an active ``playing``/``buffering`` partner cancels anti-hiss, and a
        ``paused`` partner preserves the 60 s pause delay against an ``idle``/``off``
        partner.
        """
        if (
            target_dec == watched
            or not self.hass
            or new_state_val in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        ):
            return new_state_val
        partner_id = target_dec if event_entity == watched else watched
        partner_state = self.hass.states.get(partner_id)
        partner_val = partner_state.state if partner_state is not None else None
        if partner_val in (None, STATE_UNAVAILABLE, STATE_UNKNOWN):
            return new_state_val
        states = {new_state_val, partner_val}
        if states & _DECODER_PLAYING_STATES:
            return MediaPlayerState.PLAYING
        if MediaPlayerState.PAUSED in states or "paused" in states:
            return MediaPlayerState.PAUSED
        return new_state_val

    def _is_decoder_pair_playing(self, decoder_id: str | None) -> bool:
        """Return True if ``decoder_id`` or its streaming companion is playing/buffering."""
        if not decoder_id or not self.hass:
            return False
        target_dec = self._streaming_target(decoder_id) or decoder_id
        for entity_id in {decoder_id, target_dec}:
            st = self.hass.states.get(entity_id)
            if st is not None and st.state in _DECODER_PLAYING_STATES:
                return True
        return False

    @callback
    def _async_decoder_state_changed(self, event: Event[EventStateChangedData]) -> None:
        """Update UI when the active decoder changes playback state or metadata.

        This fires whenever *any* configured decoder changes state (all are
        tracked).  The handler ignores events from decoders that are not
        currently assigned to this zone.

        Room volume is owned exclusively by the BTicino zone amplifier on the
        SCS bus (``*#16*<WHERE>*1*<0..31>##``); the backend decoder outputs a
        fixed line-level feed into the F441M matrix and never overwrites the
        zone's ``_attr_volume_level``.
        """
        watched = self._active_decoder or self._stray_decoder()
        eff_dec = self._effective_decoder or watched
        if not eff_dec:
            return
        companion = self._streaming_target(eff_dec)
        event_entity = event.data.get("entity_id")
        if event_entity != eff_dec and event_entity != companion:
            return

        if not self._announcing:
            # Auto power-off when decoder stops playing (anti-hiss). Applies to the
            # zone that owns the decoder and to any other room that is on and
            # listening to its input (see _stray_decoder).
            new_state = event.data.get("new_state")
            if watched and new_state and event_entity:
                target_dec = self._streaming_target(watched) or watched
                if event_entity in (watched, target_dec):
                    old_state = event.data.get("old_state")
                    unchanged = old_state is not None and old_state.state == new_state.state
                    # A room without a claim only follows real transitions: an
                    # attribute update on an idle decoder (volume, position) must
                    # not switch off a room someone just turned on to start playing.
                    if not (unchanged and not self._active_decoder):
                        effective_state = self._effective_pair_auto_off_state(
                            watched, target_dec, event_entity, new_state.state
                        )
                        self._apply_decoder_state(effective_state, watched)

            if (
                new_state
                and new_state.state in _DECODER_PLAYING_STATES
                and self._attr_state == MediaPlayerState.ON
                and not self._active_decoder
                and not self._parked
                and not self._turning_off
                and not self._dropping_decoder
                and self._pending_off_task is None
            ):
                pool = self._get_pool()
                if (
                    pool is not None
                    and not pool.get_leader(self.entity_id)
                    and self._bus_wake_seq > pool.claim_seq(eff_dec)
                ):
                    self.hass.async_create_task(self._async_auto_join_active_stream())

        self.async_schedule_update_ha_state()

    @callback
    def _apply_decoder_state(self, new_state_val: str, decoder_id: str | None = None) -> None:
        """Arm or cancel the anti-hiss auto-off for a decoder state this zone hears.

        ``decoder_id`` is the decoder being heard. A timer only switches the
        room off if the room still hears that decoder when the timer fires:
        the input can be changed at a wall panel, or the room given a decoder
        of its own, while the timer runs.

        A decoder that goes ``off`` gets the short timer rather than an
        immediate OFF: decoder integrations report ``off`` while reloading or
        reconnecting, and a decoder that comes back playing within the delay
        should not have taken every room down with it. ``unavailable`` and
        ``unknown`` say nothing about playback and are ignored.
        """
        delay = calculate_auto_off_delay(new_state_val)
        if delay is None:
            if new_state_val in _DECODER_PLAYING_STATES:
                self._cancel_auto_off()
        else:
            self._arm_auto_off(delay, decoder_id)

    @callback
    def _cancel_auto_off(self) -> None:
        """Drop a pending anti-hiss auto-off: the music is (about to be) playing."""
        if self._auto_off_unsub:
            self._auto_off_unsub()
            self._auto_off_unsub = None
        self._auto_off_key = None

    @callback
    def _arm_auto_off(self, delay: float, decoder_id: str | None) -> None:
        """Switch this room off in ``delay`` seconds unless the music resumes first.

        A timer already running for the same decoder and delay is kept, so
        repeated state reports do not push the deadline back. One for another
        decoder (the room was moved to another input) or another delay (a
        pause turned into a stop, or the other way round) is replaced.
        """
        if (
            self._attr_state == MediaPlayerState.OFF
            or self._turning_off
            or self._dropping_decoder
            or self._announcing
        ):
            return
        key = (delay, decoder_id)
        if self._auto_off_unsub:
            if self._auto_off_key == key:
                return
            self._cancel_auto_off()
        self._auto_off_key = key

        @callback
        def _auto_turn_off(_now: Any) -> None:
            self._auto_off_unsub = None
            self._auto_off_key = None
            if (
                self._attr_state == MediaPlayerState.OFF
                or self._turning_off
                or self._dropping_decoder
                or self._announcing
            ):
                return
            if (self._active_decoder or self._stray_decoder()) != decoder_id:
                return  # re-routed, grouped or given a decoder of its own meanwhile
            if self._is_decoder_pair_playing(decoder_id):
                return
            pool = self._get_pool()
            if pool is not None and pool.get_members(self.entity_id):
                self.hass.async_create_task(self._async_park_group())
            else:
                self.hass.async_create_task(self.async_turn_off())

        self._auto_off_unsub = async_call_later(self.hass, delay, _auto_turn_off)

    def _stray_decoder(self) -> str | None:
        """Return the decoder this room hears without holding a claim on it.

        A room that is on plays whatever its environment is routed to, whether
        or not Home Assistant or Music Assistant grouped it: after a restart
        the group books are empty while the amplifiers stay on, and a wall
        panel can switch a room onto a decoder's input at any time. Such a
        room has no decoder assigned, so nothing would ever turn it off when
        the music stops.

        The input is the one reported on the bus, or else the environment's
        default source from the options: nothing is reported after a restart
        and the bus has no query for it, so the default is the best evidence
        there is. ``None`` when the room is off, is about to be switched off
        anyway, is a member of a group (its leader handles it), or listens to
        an input no decoder is wired to (a tuner, say).
        """
        if self._attr_state != MediaPlayerState.ON or self._pending_off_task is not None:
            return None
        pool = self._get_pool()
        if pool is None or pool.get_leader(self.entity_id) is not None:
            return None  # a group member goes off with its leader
        source_num = self._source_number(self._attr_source) if self._attr_source else None
        if source_num is None:
            source_num = self._default_source()
        if source_num is None:
            return None
        return pool.get_decoder_for_source(source_num)

    @callback
    def _mark_status_seen(self) -> None:
        """Note the first word from the bus about this room, and tell the pool.

        The pool restores its books after a restart but only trusts a zone once
        its amplifier has been heard from.
        """
        self._status_seen = True
        pool = self._get_pool()
        if pool is not None:
            pool.confirm_zone(self.entity_id)

    @callback
    def _restore_claim(self) -> None:
        """Take back the decoder the restored books say this room holds.

        The room was playing it before the restart and its amplifier is still
        on, so the claim is as good as ever; the decoder's own state decides
        whether that music is still going (see :meth:`_check_stray_at_startup`).
        """
        pool = self._get_pool()
        if pool is not None and self._active_decoder is None:
            self._active_decoder = pool.owned_decoder(self.entity_id)

    @callback
    def _check_stray_at_startup(self) -> None:
        """Switch a room off that was found on while its decoder is not playing.

        Runs once, on the first status report after the entity is added:
        there is no "decoder stopped" moment to react to after a restart.
        Later ON reports (a wall panel, or Home Assistant's own turn-on) are
        left alone, since the music may be about to start.
        """
        decoder_id = self._active_decoder or self._stray_decoder()
        if decoder_id is None:
            return
        # A decoder can be two entities (hardware and streaming companion),
        # one of which may be idle while the other plays: the room is only a
        # leftover if none of them is playing. An entity that does not report
        # yet says nothing; the state change that follows covers it.
        states = {
            state.state
            for entity_id in {decoder_id, self._streaming_target(decoder_id) or decoder_id}
            if (state := self.hass.states.get(entity_id)) is not None
            and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        }
        if not states or states & _DECODER_PLAYING_STATES:
            return
        for candidate in (MediaPlayerState.PAUSED, MediaPlayerState.IDLE, "standby", MediaPlayerState.OFF):
            if candidate in states:
                LOGGER.info(
                    "%s: found on at startup while decoder %s is %s — switching it off",
                    self.entity_id,
                    decoder_id,
                    candidate,
                )
                self._apply_decoder_state(str(candidate), decoder_id)
                return
