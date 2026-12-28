"""Support for MyHome audio zones with Dynamic Proxy for streaming services.

Architecture
------------
The MyHOME BTicino F441M (and similar) is a **hardware-only analog matrix** — it cannot
decode IP streams directly.  This module bridges Music Assistant, Spotify Connect,
and other sources to the matrix by implementing a *Dynamic Proxy* pattern:

**Recommended model — "Hardware Routing First"**

1. Physically wire your network decoder(s) (squeezelite, Cambridge Audio, etc.)
   to the desired F441M source input(s) (Source 1–4).
2. Configure each decoder's physical source number in the integration Options.
3. Use physical wall panels (or a gateway power-on scenario) to route zones
   to the streaming source input. This is the cleanest, hiss-free approach.
4. When Music Assistant calls ``play_media`` on a zone, the proxy:
   a. Claims an idle backend decoder from the shared :class:`~.decoder_pool.DecoderPool`.
   b. Wakes the decoder if it is in standby.
   c. Activates the BTicino zone amplifier with a simple OFF → ON sequence.
      Once the matrix is described in the options (a source name or an
      environment default), the zone's environment is also routed to the
      decoder's input.  Without that the routing set at the wall panels is
      trusted, as in earlier releases.
   d. Forwards the stream URL to the backend decoder via the HA service bus.
5. State and metadata (title, artist, album art) are mirrored from
   the backend decoder back to the BTicino zone entity.
6. Gain staging keeps the backend decoder at a fixed high line-level feed
   (``min(1.0, 0.75 + pre_gain / 100)`` when ``pre_gain > 0``) while room
   volume controls only the BTicino zone amplifier, maximising signal-to-noise
   ratio and eliminating analog bus hiss.
7. When the zone is turned off, the decoder is released back to the pool.

Source selection
----------------
Selecting a source sends the same two frames a wall panel puts on the bus:
``*16*3*10S##`` activates source ``S`` and ``*16*3*1ES##`` routes environment
``E`` to it.  The routing address carries the *environment* digit of the
amplifier address, not the amplifier digit: zone ``23`` lives in environment
``2``, so source 1 is ``121`` and source 2 is ``122``.  The F441M switches per
output and an output serves a whole environment, so every amplifier in that
environment follows the switch; that is matrix hardware behaviour.

Two consequences are enforced here rather than left to chance:

- One environment carries one stream.  A zone cannot claim a decoder while
  another zone of its environment holds one, and a default source is not
  applied over an environment that is streaming.
- Environment 0 (amplifiers ``01``-``09``) has no routing address: ``10S`` is
  the source device itself.  Selecting a source there is refused.

Earlier versions refused to send these frames, believing they caused relay
hiss on MH200-class gateways.  Bus captures on an MH200 show clean switching;
the real problem was a routing address built from the wrong digit, which
addressed an environment that does not exist.

Unconfigured sources
--------------------
A wall panel can route a room to a matrix input that has nothing wired to it,
which sounds like silence or amplifier noise.  When the user has named their
sources in the options, the entity labels such a zone as unconfigured and logs
it once, but never overrides the choice: silently re-routing a room the user
just switched by hand would be its own kind of surprise.

Backward compatibility
----------------------
If no decoders are configured in Options Flow the entity behaves exactly as
before — it controls the BTicino amplifier zone via WHO=16 commands only.
``PLAY_MEDIA`` is not advertised and Music Assistant will not try to use it.

Module layout
-------------
The zone entity is one class cut into layers, each in its own module and each
extending the one above it in this list (they are a chain, not independent
mixins). The layers reach each other through ``self``; calls that go down the
chain are declared as hooks on ``ZoneBase``::

    media_player_zone     ZoneBase          state every layer reads, pool access
    media_player_source   ZoneSourceLayer   source names, matrix routing frames
    media_player_decoder  ZoneDecoderLayer  decoder state mirroring, anti-hiss auto-off
    media_player_group    ZoneGroupLayer    join / hand-over / park / wake of a group
    media_player          MyHOMEMediaPlayer setup, service entry points, power, bus events

``media_player_routing`` holds the pure address helpers and ``media_player_pool``
builds the :class:`~.decoder_pool.DecoderPool` from the options.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
from typing import Any

import voluptuous as vol
from homeassistant.components import media_source
from homeassistant.components.media_player.browse_media import (
    async_process_play_media_url,
)
from homeassistant.components.media_player.const import (
    MediaPlayerEnqueue,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.const import CONF_MAC, CONF_NAME, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from OWNd.message import OWNSoundDiffusionEvent, OWNSoundEvent

from .const import (
    CONF_DEVICE_MODEL,
    CONF_ENTITY_NAME,
    CONF_MANUFACTURER,
    CONF_OUTPUT_AREA,
    CONF_SOURCE_NAME,
    CONF_SOURCE_SLOTS,
    CONF_SOURCE_TUNER,
    CONF_TUNER_PICTURES,
    DOMAIN,
    LOGGER,
    SERVICE_TUNER_SEEK_DOWN,
    SERVICE_TUNER_SEEK_UP,
    SERVICE_TUNER_SET_FREQUENCY,
    SERVICE_TUNER_STORE_STATION,
)
from .data import MyHOMEConfigEntry, MyHOMERuntimeData, get_runtime_data
from .decoder_pool import DecoderPool, EnvironmentBusyError
from .discovery import Address, DeviceContext, PlatformDiscovery, parse_unique_id, prune_entity
from .media_player_announce import AnnouncementCoordinator, is_music_assistant_announce
from .media_player_decoder import DEFAULT_DECODER_FEED_LEVEL, decoder_feed_volume
from .media_player_group import ZoneGroupLayer
from .media_player_pool import (
    build_pool,
    install_pool_companion_watcher,
    refresh_pool_companions,
    sync_multiple_audio_gateways,
)
from .media_player_power import (
    WAKE_ECHO_WINDOW,
    PowerTransition,
    determine_power_transition,
    is_volume_rocker_up,
)
from .media_player_routing import (
    parse_routing_address,
    parse_who22_routing,
    parse_who22_zone_routing,
    route_pseudo_zones,
    source_off_cache_listener,
    who22_routing_listener,
)
from .myhome_device import bind_entity_lifecycle
from .sound_source import (
    MyHOMESoundSource,
    is_who_remote_blocked,
    parse_station_slot,
    source_address,
    uses_who22_commands,
    who22_tuner_listener,
    who22_zones_enabled,
)
from .tuner_decode import parse_tuner_pictures
from .typing_compat import (
    MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE,
    MEDIA_PLAYER_SERVICE_ARG_EXTRA,
)
from .where_grammar import bus_interface_from_message, who22_event_zone

PARALLEL_UPDATES = 0

# The amplifier wake sequence starts with an OFF frame, and the gateway reports
# that frame back on the event session like any other bus traffic. An OFF that
# arrives this soon after a wake is our own and must not tear the zone down.
_WAKE_ECHO_WINDOW = WAKE_ECHO_WINDOW  # seconds (centralised in media_player_power)
_WAKE_ECHO_PENDING_CAP = 15.0  # safety cap while wake OFF waits in the command queue
_RESTORE_CONFIRM_WINDOW = 120.0  # seconds a restored zone has to show up on the bus

__all__ = [
    "DEFAULT_DECODER_FEED_LEVEL",
    "MyHOMEMediaPlayer",
    "async_setup_entry",
    "decoder_feed_volume",
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyHOMEConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the MyHOME media player platform and initialise the decoder pool."""
    runtime = config_entry.runtime_data

    # ── Build and store the decoder pool ─────────────────────────────────────
    # Load persisted pool books (including auto-discovered companions) BEFORE the
    # initial companion resolution so a cold-boot DHCP split never churns
    # ISSUE_INCOMPATIBLE_DECODER transiently on startup.
    pool = build_pool(hass, config_entry, resolve_companions=False)
    # The amplifiers keep playing through a restart or reload: pick the groups
    # up again, and let the bus vouch for each zone (or not) as it reports.
    await pool.async_load()
    refresh_pool_companions(
        hass, config_entry, pool, runtime.media_players, persist=False
    )
    # A zone renamed or deleted meanwhile cannot report under its old id.
    ent_reg = er.async_get(hass)
    await pool.drop_unregistered(lambda entity_id: ent_reg.async_get(entity_id) is not None)
    runtime.decoder_pool = pool
    install_pool_companion_watcher(hass, config_entry)
    coord = AnnouncementCoordinator(
        hass, runtime, config_entry=config_entry, entry_title=config_entry.title
    )
    runtime.announcement_coordinator = coord

    async def _async_stop_announcements(_event: Any) -> None:
        await coord.async_stop()

    config_entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop_announcements)
    )
    if pool.has_unconfirmed:

        @callback
        def _drop_unconfirmed(_now: datetime) -> None:
            hass.async_create_task(pool.drop_unconfirmed())

        config_entry.async_on_unload(
            async_call_later(hass, _RESTORE_CONFIRM_WINDOW, _drop_unconfirmed)
        )

    LOGGER.info(
        "MyHOME media player: decoder pool initialised with %d decoder(s)",
        len(pool.decoder_entity_ids),
    )

    def build(ctx: DeviceContext) -> MyHOMEMediaPlayer:
        zone = ctx.address.where
        cfg = ctx.cfg if isinstance(ctx.cfg, Mapping) else {}
        raw_output_area = cfg.get(CONF_OUTPUT_AREA)
        output_area = (
            raw_output_area
            if isinstance(raw_output_area, int)
            and not isinstance(raw_output_area, bool)
            and 1 <= raw_output_area <= 9
            else None
        )
        return MyHOMEMediaPlayer(
            hass=hass,
            name=str(cfg.get(CONF_NAME) or f"Audio Zone {zone}"),
            entity_name=cfg.get(CONF_ENTITY_NAME),
            device_id=ctx.key,
            who=ctx.who,
            where=zone,
            manufacturer=str(cfg.get(CONF_MANUFACTURER) or "BTicino"),
            model=str(cfg.get(CONF_DEVICE_MODEL) or "Audio System"),
            gateway=runtime.gateway,
            output_area=output_area,
        )

    # Declared tuner sources exist before any bus traffic; zones are discovered.
    sound_sources = _build_sound_sources(hass, config_entry, runtime.gateway)
    runtime.sound_sources = {source._where: source for source in sound_sources}
    mac = str(config_entry.data.get(CONF_MAC) or runtime.mac)
    _prune_unchecked_tuner_entities(
        hass,
        ent_reg,
        config_entry,
        (f"{runtime.gateway.mac}-", f"{mac}-"),
    )
    for source in sound_sources:
        bind_entity_lifecycle(
            source,
            partial(runtime.router.subscribe, "16", [source.device_key], source.handle_event),
        )
    if sound_sources:
        async_add_entities(sound_sources)
        # An F500 mirrors its reports onto WHO=22; a plant may deliver only those.
        config_entry.async_on_unload(
            async_dispatcher_connect(
                hass, f"myhome_message_{mac}", who22_tuner_listener(sound_sources)
            )
        )

    if who22_zones_enabled(runtime.gateway):
        discovery = _build_who22_zone_discovery(
            hass, config_entry, async_add_entities, runtime, mac, build
        )
        discovery.start()
        config_entry.async_on_unload(
            async_dispatcher_connect(
                hass,
                f"myhome_message_{mac}",
                who22_routing_listener(
                    runtime.router,
                    discovery.known,
                    target_who="22",
                    media_players=runtime.media_players,
                ),
            )
        )
    elif uses_who22_commands(runtime.gateway):
        if getattr(runtime.gateway, "is_follower", False) is True:
            _prune_primary_owned_who22_zones(
                hass,
                ent_reg,
                config_entry,
                _build_who22_zone_discovery(
                    hass, config_entry, async_add_entities, runtime, mac, build
                ),
                runtime,
                mac,
            )
    else:
        discovery = PlatformDiscovery(
            hass,
            config_entry,
            async_add_entities,
            platform=Platform.MEDIA_PLAYER,
            who="16",
            event_type=OWNSoundEvent,
            build=build,
            address=_zone_address,
            pre_message=route_pseudo_zones(runtime.router),
            route_keys=_sound_route_keys,
            key_suffix="#16",
            peer_spellings=_audio_zone_peer_spellings,
            accept=lambda ctx: (
                ctx.who == "16"
                and ctx.address.interface is None
                and _is_valid_zone_where(ctx.address.clean_where)
            ),
            reject_registry_entry=(
                lambda _entry, ctx: not (
                    ctx.address.interface is None
                    and (
                        _is_valid_zone_where(ctx.address.clean_where)
                        or ctx.address.clean_where in runtime.sound_sources
                    )
                )
            ),
        )
        # Audio zones are keyed "<zone>#16" in unique ids; the registry restore reads that key back.
        discovery.start()
        config_entry.async_on_unload(
            async_dispatcher_connect(
                hass,
                f"myhome_message_{mac}",
                who22_routing_listener(runtime.router, discovery.known),
            )
        )
    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"myhome_message_{mac}",
            source_off_cache_listener(
                runtime.routing_recent,
                runtime.media_players,
                who22_disconnect_echoes=runtime.who22_disconnect_echoes,
            ),
        )
    )

    platform = entity_platform.current_platform.get()
    if platform is not None:
        platform.async_register_entity_service(
            SERVICE_TUNER_SEEK_UP,
            {},
            "async_seek_up",
        )
        platform.async_register_entity_service(
            SERVICE_TUNER_SEEK_DOWN,
            {},
            "async_seek_down",
        )
        platform.async_register_entity_service(
            SERVICE_TUNER_SET_FREQUENCY,
            cv.make_entity_service_schema(
                {vol.Required("frequency"): _coerce_tuner_frequency}
            ),
            "async_set_frequency",
        )
        platform.async_register_entity_service(
            SERVICE_TUNER_STORE_STATION,
            cv.make_entity_service_schema(
                {vol.Required("station"): _coerce_tuner_station}
            ),
            "async_store_station",
        )


def _coerce_tuner_frequency(value: Any) -> float:
    """Coerce a finite FM frequency in MHz, rejecting booleans and NaN/Inf."""
    if isinstance(value, bool):
        raise vol.Invalid("boolean is not a valid FM frequency")
    freq = float(vol.Coerce(float)(value))
    if not math.isfinite(freq):
        raise vol.Invalid("expected finite FM frequency")
    return freq


def _coerce_tuner_station(value: Any) -> int:
    """Coerce an integer preset slot, rejecting booleans and fractional floats."""
    slot = parse_station_slot(value)
    if slot is None:
        raise vol.Invalid("expected whole-integer station number")
    return slot


def _is_source_where(where: str) -> bool:
    """Return True when ``where`` is a matrix source input address (101-109)."""
    return where.isascii() and where.isdigit() and 101 <= int(where) <= 109


def _is_valid_zone_where(where: str) -> bool:
    """Return True when ``where`` is an individual WHO=16 amplifier address (01-99 / 1-99)."""
    return where.isascii() and where.isdigit() and len(where) <= 2 and 1 <= int(where) <= 99


def _is_valid_who22_zone_where(where: str) -> bool:
    """Return True when ``where`` is a canonical two-digit WHO=22 speaker address (01-99)."""
    return len(where) == 2 and where.isascii() and where.isdigit() and where != "00"


def _who22_zone_address(message: Any) -> Address | None:
    """Extract canonical two-digit zone ``EA`` from a WHO=22 speaker or zone-control frame."""
    zone = who22_event_zone(message)
    if zone is None:
        return None
    return Address(zone, key_suffix="#22")


def _who22_registry_address(
    runtime_mac: str, entry_mac: str
) -> Callable[[er.RegistryEntry], Address | None]:
    """Parse WHO=22 zone registry entries while preserving WHO=16 tuner entries."""

    def _parse(reg_entry: er.RegistryEntry) -> Address | None:
        parsed_who, dev_id = parse_unique_id(reg_entry.unique_id, runtime_mac, entry_mac)
        if parsed_who != "22":
            return None
        return Address.from_device_id(dev_id, "#22")

    return _parse


def _audio_zone_peer_spellings(unique_id: str) -> list[str]:
    """Symmetric peer spellings between WHO=22 (``{mac}-22-{EA}#22``) and WHO=16 (``{mac}-16-{EA}#16``) zones."""
    head, sep, rest = unique_id.rpartition("-")
    if not sep or not head or not rest:
        return []
    if head.endswith("-22") and rest.endswith("#22"):
        mac_part = head[:-3]
        zone = rest[:-3]
        if not mac_part or "-" in mac_part or not _is_valid_who22_zone_where(zone):
            return []
        alt_zones = (zone, str(int(zone))) if zone.startswith("0") else (zone,)
        return [f"{mac_part}-16-{z}#16" for z in alt_zones]
    if head.endswith("-16") and rest.endswith("#16"):
        mac_part = head[:-3]
        zone = rest[:-3]
        if not mac_part or "-" in mac_part or not _is_valid_zone_where(zone):
            return []
        return [f"{mac_part}-22-{zone.zfill(2)}#22"]
    return []


def _build_who22_zone_discovery(
    hass: HomeAssistant,
    config_entry: MyHOMEConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    runtime: MyHOMERuntimeData,
    mac: str,
    build: Callable[[DeviceContext], MyHOMEMediaPlayer],
) -> PlatformDiscovery:
    """Build the WHO=22 room-amplifier PlatformDiscovery with cross-WHO peer deduplication."""
    return PlatformDiscovery(
        hass,
        config_entry,
        async_add_entities,
        platform=Platform.MEDIA_PLAYER,
        who="22",
        event_type=OWNSoundDiffusionEvent,
        build=build,
        address=_who22_zone_address,
        key_suffix="#22",
        registry_address=_who22_registry_address(str(runtime.mac), mac),
        peer_spellings=_audio_zone_peer_spellings,
        accept=lambda ctx: (
            ctx.who == "22"
            and ctx.address.interface is None
            and _is_valid_who22_zone_where(ctx.address.clean_where)
        ),
        reject_registry_entry=(
            lambda _entry, ctx: not (
                ctx.address.interface is None
                and _is_valid_who22_zone_where(ctx.address.clean_where)
            )
        ),
    )


def _prune_primary_owned_who22_zones(
    hass: HomeAssistant,
    ent_reg: er.EntityRegistry,
    config_entry: MyHOMEConfigEntry,
    discovery: PlatformDiscovery,
    runtime: MyHOMERuntimeData,
    mac: str,
) -> None:
    """Prune stale follower ``#22`` zone registry entries already owned by the primary gateway."""
    parse_reg = _who22_registry_address(str(runtime.mac), mac)
    for reg_entry in list(er.async_entries_for_config_entry(ent_reg, config_entry.entry_id)):
        if reg_entry.domain != Platform.MEDIA_PLAYER or not reg_entry.unique_id:
            continue
        if parse_reg(reg_entry) is None:
            continue
        if discovery._owned_by_primary(ent_reg, reg_entry.unique_id):
            LOGGER.info(
                "Media player pruned duplicate secondary entity %s in favor of primary gateway %s",
                reg_entry.entity_id,
                getattr(runtime, "primary_gateway_mac", None),
            )
            prune_entity(hass, ent_reg, reg_entry, config_entry.entry_id)


def _prune_unchecked_tuner_entities(
    hass: HomeAssistant,
    ent_reg: er.EntityRegistry,
    config_entry: MyHOMEConfigEntry,
    mac_prefixes: tuple[str, ...],
) -> None:
    """Remove stale tuner media_player / number / button entries when a tuner slot is unchecked."""
    options = getattr(config_entry, "options", None)
    if not isinstance(options, Mapping):
        return
    unchecked_wheres = {
        source_address(i)
        for i in range(1, CONF_SOURCE_SLOTS + 1)
        if options.get(CONF_SOURCE_TUNER.format(i)) is not True
    }
    if not unchecked_wheres:
        return
    entries = list(er.async_entries_for_config_entry(ent_reg, config_entry.entry_id))
    for reg_entry in entries:
        uid = getattr(reg_entry, "unique_id", "") or ""
        matched = False
        for prefix in mac_prefixes:
            if not uid.startswith(prefix):
                continue
            tail = uid[len(prefix):]
            for where in unchecked_wheres:
                base = f"16-{where}#16"
                if tail in (
                    base,
                    f"{base}-frequency",
                    f"{base}-seek-up",
                    f"{base}-seek-down",
                ):
                    matched = True
                    break
            if matched:
                break
        if matched:
            prune_entity(hass, ent_reg, reg_entry, config_entry.entry_id)


def _zone_address(message: Any) -> Address | None:
    """Sound-system frames address a zone (amplifier); sources are never devices.

    Reads ``where``, not ``zone``: ``where`` is the frame's address in every
    OWNd version, whereas ``zone`` is OWNd's reading of it, and a routing frame
    (``1ES``) must reach ``route_pseudo_zones`` whatever OWNd calls it.
    Frames carrying F422 bus routing (``#4#II``) or any foreign ``where_param``
    are rejected so they never create or route into local WHO=16 zones.
    """
    zone = getattr(message, "where", None)
    if not zone or getattr(message, "is_source_event", False):
        return None
    valid_iface, interface = bus_interface_from_message(message)
    if not valid_iface or interface is not None:
        return None
    return Address(str(zone), key_suffix="#16")


def _sound_route_keys(message: Any, address: Address | None) -> list[str]:
    """Return the entity keys a WHO=16 frame belongs to.

    Source frames carry no zone address, so without an explicit key they would
    be dropped before reaching a declared tuner entity.
    """
    if getattr(message, "is_source_event", False):
        where = str(getattr(message, "zone", "") or "")
        return [f"{where}#16"] if where else []
    return [address.key] if address is not None else []


def _build_sound_sources(
    hass: HomeAssistant, config_entry: MyHOMEConfigEntry, gateway: Any
) -> list[MyHOMESoundSource]:
    """Create an entity for every matrix input the user declared to be a tuner."""
    options = config_entry.options
    pictures = parse_tuner_pictures(options.get(CONF_TUNER_PICTURES))
    sources: list[MyHOMESoundSource] = []
    for i in range(1, CONF_SOURCE_SLOTS + 1):
        if not options.get(CONF_SOURCE_TUNER.format(i)):
            continue
        where = source_address(i)
        name = str(options.get(CONF_SOURCE_NAME.format(i), "") or "").strip()
        sources.append(
            MyHOMESoundSource(
                hass=hass,
                name=name or f"Audio Source {i}",
                device_id=f"{where}#16",
                who="16",
                where=where,
                manufacturer="BTicino",
                model="Audio Source",
                gateway=gateway,
                pictures=pictures,
            )
        )
    return sources


async def async_unload_entry(hass: HomeAssistant, config_entry: MyHOMEConfigEntry) -> bool:
    """Unload media player platform."""
    runtime = get_runtime_data(config_entry)
    if runtime is not None:
        runtime.sound_sources.clear()
    return True


class MyHOMEMediaPlayer(ZoneGroupLayer):
    """MyHome media player with optional Dynamic Proxy for streaming services.

    When decoders are configured via Options Flow this entity acts as a proxy:
    it intercepts ``play_media`` calls from Music Assistant / Spotify, claims
    an idle backend decoder, routes the BTicino analog matrix, and mirrors
    playback state back to the zone UI.

    Without decoders configured it behaves exactly like the original entity —
    full WHO=16 hardware control with no streaming features advertised.
    """

    def diagnostics_state(self) -> dict[str, Any]:
        """Return what a bug report needs to know about this zone (no entity ids)."""
        state: dict[str, Any] = {
            "state": str(self._attr_state) if self._attr_state is not None else None,
            "source": self._source_number(self._attr_source) if self._attr_source else None,
            "volume_level": self._attr_volume_level,
            "is_volume_muted": self._attr_is_volume_muted,
            "has_decoder": self._active_decoder is not None,
            "parked": self._parked,
            "wake_pending": self._wake_pending,
            "status_seen": self._status_seen,
            "announcing": self._announcing,
        }
        if self._who22_output_area is not None:
            state["output_area"] = self._who22_output_area
        return state

    def _has_announce_compatible_decoder(self, pool: DecoderPool) -> bool:
        """Return True if at least one configured decoder can stream announcements."""
        exclude = self._decoders_refusing(pool, MediaType.MUSIC) if self.hass else set()
        return pool.has_compatible_decoder(exclude)

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Return supported features, adding streaming controls when decoders are configured.

        Music Assistant inspects ``supported_features`` to decide whether this
        entity is a valid playback target.  Streaming features are only
        advertised when at least one decoder is configured, which keeps the
        entity backward-compatible for users without a streaming setup.
        """
        features = self._attr_supported_features
        if self._matrix_environment() in (None, "0"):
            features &= ~MediaPlayerEntityFeature.GROUPING
        pool = self._get_pool()
        if pool and pool.is_configured:
            features |= (
                MediaPlayerEntityFeature.PLAY_MEDIA
                | MediaPlayerEntityFeature.PAUSE
                | MediaPlayerEntityFeature.PLAY
                | MediaPlayerEntityFeature.STOP
                | MediaPlayerEntityFeature.NEXT_TRACK
                | MediaPlayerEntityFeature.PREVIOUS_TRACK
            )
            if self._has_announce_compatible_decoder(pool):
                features |= MediaPlayerEntityFeature.MEDIA_ANNOUNCE
        return features

    async def async_added_to_hass(self) -> None:
        """Register listeners when entity is added to Home Assistant."""
        self._register_availability_listener()
        runtime = self._runtime_data
        if runtime is not None:
            runtime.media_players[self.entity_id] = self
        pool = self._get_pool()
        if pool is not None:
            pool.clear_renamed_zone(self.entity_id)
        sync_multiple_audio_gateways(self.hass)

        # ── Decoder state listener ────────────────────────────────────────
        self._track_decoders()
        self.async_on_remove(self._untrack_decoders)

        # Ask the bus whether this amplifier is on when the startup sweep will
        # not: profiles that skip the collective WHO=16 status request (the
        # MH200's) would otherwise leave every room looking off after a
        # restart, whatever the amplifier is doing. Gateways that do send it
        # get one frame for all zones instead of one per zone.
        active_who = 22 if self._uses_who22_commands() else 16
        if (
            not self._has_been_removed
            and not self._gateway_handler.profile_supports_who(active_who)
            and not is_who_remote_blocked(self._gateway_handler, active_who)
        ):
            await self.async_update()

    async def async_will_remove_from_hass(self) -> None:
        """Update or clear this zone's pool bookkeeping when the entity goes away.

        Removal happens on integration reload, options change, entity disable /
        delete, and live ``entity_id`` rename, none of which is a request to
        silence a room, so no frame is sent.  A live rename re-keys the pool so
        active streams and groups survive seamlessly; any other removal releases
        the zone from the pool and clears stale proxy / parked state on it and
        any disbanded members.
        """
        self._cancel_pending_off()
        self._cancel_auto_off()
        reg_entry = self.registry_entry
        new_entity_id = (
            reg_entry.entity_id
            if (
                reg_entry is not None
                and not reg_entry.disabled
                and isinstance(reg_entry.entity_id, str)
                and reg_entry.entity_id
                and reg_entry.entity_id != self.entity_id
            )
            else None
        )
        runtime = self._runtime_data
        if runtime is not None:
            runtime.media_players.pop(self.entity_id, None)
        pool = self._get_pool()
        if pool:
            group_peers = [
                zone_id
                for zone_id in (pool.get_group_members(self.entity_id) or ())
                if zone_id != self.entity_id
            ]
            if new_entity_id is not None:
                await pool.rename_zone(self.entity_id, new_entity_id)
            else:
                await pool.release(self.entity_id)
                self._active_decoder = None
                self._claim_gen += 1
                self._parked = False
                self._wake_pending = False
            for zone_id in group_peers:
                zone_ent = runtime.media_players.get(zone_id) if runtime else None
                if zone_ent is None:
                    continue
                if (
                    new_entity_id is None
                    and not pool.is_leader(zone_id)
                    and pool.get_leader(zone_id) is None
                    and pool.owned_decoder(zone_id) is None
                ):
                    zone_ent._parked = False
                    zone_ent._wake_pending = False
                if zone_ent.hass is not None:
                    zone_ent.async_write_ha_state()
        elif new_entity_id is None:
            self._active_decoder = None
            self._claim_gen += 1
            self._parked = False
            self._wake_pending = False
        await super().async_will_remove_from_hass()

    def _prepare_play_media_extra(self, target_decoder: str, extra: Any) -> Any:
        """Copy ``extra`` and translate MA ``imageUrl`` artwork for ``dlna_dmr`` targets."""
        if not isinstance(extra, Mapping):
            return extra
        extra_out: dict[str, Any] = dict(extra)
        raw_meta = extra_out.get("metadata")
        if isinstance(raw_meta, Mapping):
            meta_out: dict[str, Any] = dict(raw_meta)
            extra_out["metadata"] = meta_out
            if self._decoder_platform(target_decoder) == "dlna_dmr":
                image_url = meta_out.get("imageUrl")
                if isinstance(image_url, str) and image_url.strip():
                    meta_out.setdefault("album_art_uri", image_url)
                    extra_out.setdefault("thumb", image_url)
        return extra_out

    async def async_play_media(
        self,
        media_type: MediaType | str,
        media_id: str,
        enqueue: MediaPlayerEnqueue | None = None,
        announce: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """Play media, showing a parked group as on for as long as the wake takes.

        When ``announce=True`` is passed (``MediaPlayerEntityFeature.MEDIA_ANNOUNCE``),
        delegates to the gateway's :class:`AnnouncementCoordinator` so concurrent
        multi-room calls coalesce and hardware state is restored afterward.
        """
        pool = self._get_pool()
        if announce:
            runtime = self._runtime_data
            if (
                pool
                and pool.is_configured
                and runtime is not None
                and runtime.announcement_coordinator is not None
            ):
                extra = kwargs.get(MEDIA_PLAYER_SERVICE_ARG_EXTRA)
                extra_map: Mapping[str, Any] = extra if isinstance(extra, Mapping) else {}
                from_ma = is_music_assistant_announce(
                    self.hass, (self.entity_id,), media_id, extra_map
                )
                members = pool.get_members(self.entity_id) if from_ma else []
                target_ids = (self.entity_id, *members) if members else (self.entity_id,)
                context_id = self._context.id if self._context is not None else None
                await runtime.announcement_coordinator.async_enqueue_entity_announce(
                    target_ids,
                    context_id=context_id,
                    media_type=media_type,
                    media_id=media_id,
                    extra=extra_map,
                )
                return
        if self._announcing:
            return
        woken_group: list[MyHOMEMediaPlayer] = []
        try:
            await self._async_play_media(
                media_type,
                media_id,
                enqueue=enqueue,
                announce=announce,
                _woken_group=woken_group,
                **kwargs,
            )
        finally:
            for ent in woken_group:
                if ent._wake_pending:
                    ent._wake_pending = False
                    ent.async_write_ha_state()

    async def _async_play_media(
        self,
        media_type: MediaType | str,
        media_id: str,
        *,
        enqueue: MediaPlayerEnqueue | None = None,
        announce: bool | None = None,
        _woken_group: list[MyHOMEMediaPlayer] | None = None,
        **kwargs: Any,
    ) -> None:
        """Intercept a Music Assistant / Spotify play command and route it.

        Steps
        -----
        1. Claim an idle decoder from the pool (thread-safe).
        2. Wake the decoder if it is in standby / off.
        3. Turn on the BTicino zone amplifier and route the matrix to the
           decoder's source input.
        4. Forward the stream URL to the backend decoder.

        Args:
            media_type: The media content type (e.g. ``"music"``, ``"internet_radio"``).
            media_id: The stream URL, content identifier, or ``media-source://`` URI.
            enqueue: Optional queue mode forwarded when the target supports
                ``MediaPlayerEntityFeature.MEDIA_ENQUEUE``.
            announce: Optional announcement flag forwarded to the target decoder.
            **kwargs: Additional kwargs forwarded to the decoder's play_media call
                (e.g. ``extra``).

        Raises:
            HomeAssistantError: If all decoders are busy or the decoder fails
                to start playback.
        """
        self._cancel_auto_off()

        pool = self._get_pool()
        if not pool or not pool.is_configured:
            LOGGER.warning(
                "%s: play_media called but no decoders configured — ignoring",
                self.entity_id,
            )
            return

        # 1. Claim an idle decoder (thread-safe via asyncio.Lock) while serialized
        #    against any in-flight teardown on this zone so a blocking stop +
        #    finally pool.release() can never race with or clobber a fresh claim.
        #    With routing configured the claim is per environment: the zones of one
        #    environment share a matrix output, so they cannot play two streams.
        async with self._teardown_lock:
            if self._announcing:
                return
            if _woken_group is not None:
                _woken_group.extend(self._group_entities(pool))
                self._begin_wake_of_parked_group(pool)
            route = self._routing_configured()
            # Decoders whose integration cannot take this media are skipped rather
            # than claimed and failed, so another idle decoder can play it.
            incompatible_exclude = self._decoders_refusing(
                pool, str(media_type), media_id
            )
            offline_primary_exclude = self._decoders_requiring_offline_primary(
                pool, str(media_type), media_id
            )
            exclude = incompatible_exclude | offline_primary_exclude
            # Playing on a member takes it out of its group (claim() detaches it);
            # the leader's group_members has to be republished.
            old_leader = pool.get_leader(self.entity_id)
            try:
                result = await pool.claim(
                    self.entity_id,
                    preferred_source=self._default_source(),
                    environment=self._matrix_environment() if route else None,
                    exclude=exclude,
                )
            except EnvironmentBusyError as err:
                raise self._environment_busy_error(err.owner, err.environment) from err
            self._write_zone_state(old_leader)
            displaced_on = self._reconcile_pool_loss(pool, schedule_off=False)
            if result is None:
                self._schedule_displaced_fallback_off(pool, displaced_on)
                if incompatible_exclude and not pool.has_compatible_decoder(
                    incompatible_exclude
                ):
                    # Nothing is busy: no configured decoder can take this media.
                    decoder_id = sorted(incompatible_exclude)[0]
                    platform = self._decoder_platform(decoder_id)
                    raise HomeAssistantError(
                        f"{self.entity_id}: decoder {decoder_id} ({platform}) does not support "
                        "streaming URLs; configure it via DLNA DMR instead",
                        translation_domain=DOMAIN,
                        translation_key="decoder_incompatible_platform",
                        translation_placeholders={
                            "entity_id": str(self.entity_id),
                            "decoder": str(decoder_id),
                            "platform": str(platform),
                        },
                    )
                raise HomeAssistantError(
                    f"{self.entity_id}: All audio matrix inputs are currently in use by other rooms!",
                    translation_domain=DOMAIN,
                    translation_key="decoders_busy",
                    translation_placeholders={"entity_id": str(self.entity_id)},
                )
            decoder_id, source_num = result
            self._active_decoder = decoder_id
            self._claim_gen += 1
            claim_gen = self._claim_gen

        target_decoder = self._resolve_decoder_play_target(
            decoder_id, str(media_type), media_id
        )

        def _claim_still_valid() -> bool:
            return (
                self._claim_gen == claim_gen
                and self._active_decoder == decoder_id
                and pool.owned_decoder(self.entity_id) == decoder_id
                and not self._turning_off
                and not self._dropping_decoder
                and not self._is_announcing()
                and not pool.is_borrowed(decoder_id)
            )

        # 2. Resolve media-source:// URIs, wake the target decoder (IDLE decoders
        #    are already ready to play), and silence any stray or displaced ON
        #    rooms listening to this matrix source (or sharing a target
        #    environment) before playback starts.  The finally block ensures any
        #    still-ON displaced room falls back to delayed-off if resolution,
        #    wake, or silencing aborts, cancels, loses ownership, or fails.
        try:
            if media_source.is_media_source_id(media_id):
                try:
                    play_item = await media_source.async_resolve_media(
                        self.hass, media_id, target_decoder
                    )
                    media_id = async_process_play_media_url(self.hass, play_item.url)
                    media_type = play_item.mime_type
                except Exception:
                    await self._async_release_after_failure(
                        pool, decoder_id=decoder_id, claim_gen=claim_gen
                    )
                    raise
                if not _claim_still_valid():
                    return

            if target_decoder != decoder_id:
                hw_state = self.hass.states.get(decoder_id)
                if (
                    hw_state is not None
                    and hw_state.state in (MediaPlayerState.OFF, "standby")
                    and self._entity_supports_feature(
                        decoder_id, MediaPlayerEntityFeature.TURN_ON
                    )
                ):
                    try:
                        await self.hass.services.async_call(
                            "media_player", "turn_on", {"entity_id": decoder_id}
                        )
                    except Exception as err:  # noqa: BLE001
                        LOGGER.debug(
                            "%s: failed to wake hardware decoder %s: %s",
                            self.entity_id,
                            decoder_id,
                            err,
                        )

            dec_state = self.hass.states.get(target_decoder)
            if (
                dec_state
                and dec_state.state == MediaPlayerState.OFF
                and self._entity_supports_feature(
                    target_decoder, MediaPlayerEntityFeature.TURN_ON
                )
            ):
                try:
                    await self.hass.services.async_call(
                        "media_player", "turn_on", {"entity_id": target_decoder}
                    )
                except Exception:
                    await self._async_release_after_failure(
                        pool, decoder_id=decoder_id, claim_gen=claim_gen
                    )
                    raise
                # Poll until the decoder wakes up (max 5 seconds)
                for _ in range(10):
                    await asyncio.sleep(0.5)
                    if not _claim_still_valid():
                        return
                    dec_state = self.hass.states.get(target_decoder)
                    if dec_state and dec_state.state != MediaPlayerState.OFF:
                        break
                else:
                    LOGGER.warning(
                        "%s: decoder %s did not wake up within 5 s",
                        self.entity_id,
                        target_decoder,
                    )
                    await self._async_release_after_failure(
                        pool, decoder_id=decoder_id, claim_gen=claim_gen
                    )
                    raise HomeAssistantError(
                        f"{self.entity_id}: decoder {target_decoder} did not wake up within 5 seconds",
                        translation_domain=DOMAIN,
                        translation_key="decoder_wake_timeout",
                        translation_placeholders={
                            "entity_id": str(self.entity_id),
                            "decoder": str(target_decoder),
                        },
                    )

            await self._async_silence_stray_zones_on_source(
                pool,
                decoder_id,
                source_num,
                route=route,
                displaced_ids=displaced_on,
                claim_gen=claim_gen,
            )
        finally:
            self._schedule_displaced_fallback_off(
                pool, displaced_on, source_num=source_num
            )

        # 3. Re-validate ownership under _teardown_lock after Step 2 awaits, then
        #    activate the BTicino zone amplifier and route it to the decoder.
        #
        # The zone has to listen to the input this decoder is wired to,
        # otherwise the stream plays into a room that is listening elsewhere.
        # Unconfigured installations keep trusting the wall-panel routing.
        members_task = None
        async with self._teardown_lock:
            if not _claim_still_valid():
                return
            await self._async_wake_zone()
            self.async_write_ha_state()
            if not _claim_still_valid():
                return
            sent: set[str] = set()
            if route:
                await self._route_to(source_num, sent)
                if not _claim_still_valid():
                    return
            else:
                self._forget_recent_routing()

            # If this zone is a group leader, wake and route the members too. The
            # gateway takes ~0.8 s per frame, so this runs next to the stream start
            # instead of in front of it: the leader is audible right away and the
            # members join as their frames go out.
            if pool and pool.get_members(self.entity_id):
                members_task = self.hass.async_create_background_task(
                    self._async_wake_members(pool, decoder_id, source_num, route, sent),
                    f"{self.entity_id} wake group members",
                )

        # 4. Forward the stream URL to the target decoder (companion or primary)
        service_data: dict[str, Any] = {
            "entity_id": target_decoder,
            "media_content_type": media_type,
            "media_content_id": media_id,
        }
        if announce is not None:
            service_data[MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE] = announce
        if enqueue is not None and self._entity_supports_feature(
            target_decoder, MediaPlayerEntityFeature.MEDIA_ENQUEUE
        ):
            service_data["enqueue"] = enqueue
        if (extra := kwargs.get(MEDIA_PLAYER_SERVICE_ARG_EXTRA)) is not None:
            service_data[MEDIA_PLAYER_SERVICE_ARG_EXTRA] = self._prepare_play_media_extra(
                target_decoder, extra
            )

        # Error recovery: if the play_media call fails, release the decoder so
        # it does not remain permanently "stuck" as busy.
        try:
            # Blocking: a service error only reaches this except when the call is
            # awaited to completion, and the release below depends on it.
            await self.hass.services.async_call("media_player", "play_media", service_data, blocking=True)
        except Exception as err:
            LOGGER.error(
                "%s: failed to forward play_media to %s: %s — releasing decoder",
                self.entity_id,
                target_decoder,
                err,
            )
            if members_task is not None:
                members_task.cancel()
                await asyncio.gather(members_task, return_exceptions=True)
            await self._async_release_after_failure(
                pool, decoder_id=decoder_id, claim_gen=claim_gen
            )
            raise HomeAssistantError(
                f"{self.entity_id}: decoder {target_decoder} failed to start playback: {err}",
                translation_domain=DOMAIN,
                translation_key="decoder_start_failed",
                translation_placeholders={
                    "entity_id": str(self.entity_id),
                    "decoder": str(target_decoder),
                    "error": str(err),
                },
            ) from err

        await self._async_apply_decoder_feed_volume(decoder_id, suppress_errors=True)
        if members_task is not None:
            await members_task
        self.async_schedule_update_ha_state()

    async def async_media_pause(self) -> None:
        """Pause playback on the active decoder."""
        await self._forward_to_decoder("media_pause")

    async def async_media_play(self) -> None:
        """Resume playback on the active decoder."""
        if self._announcing:
            return
        self._cancel_auto_off()
        pool = self._get_pool()
        claimed_decoder: str | None = None
        claim_gen: int | None = None
        if pool is not None:
            leader_id = pool.get_leader(self.entity_id)
            if not (leader_id and leader_id != self.entity_id):
                decoder_id = pool.owned_decoder(self.entity_id)
                source_num = pool.decoder_source(decoder_id) if decoder_id else None
                if decoder_id and source_num is not None:
                    claimed_decoder = decoder_id
                    claim_gen = self._claim_gen
                    pool.mark_claim_epoch(decoder_id)
                    await self._async_silence_stray_zones_on_source(
                        pool,
                        decoder_id,
                        source_num,
                        route=self._routing_configured(),
                        claim_gen=claim_gen,
                    )
        members_task = None
        async with self._teardown_lock:
            if self._is_announcing() or (
                claimed_decoder is not None
                and pool is not None
                and (
                    self._turning_off
                    or self._dropping_decoder
                    or self._claim_gen != claim_gen
                    or pool.owned_decoder(self.entity_id) != claimed_decoder
                    or pool.is_borrowed(claimed_decoder)
                )
            ):
                return
            if self._parked:
                members_task = await self._async_unpark_group()
            elif self._attr_state == MediaPlayerState.OFF:
                await self._async_wake_zone()
        await self._async_finish_group_wake(members_task, self._forward_to_decoder("media_play"))
        await self._async_apply_decoder_feed_volume(self._effective_decoder, suppress_errors=True)

    async def async_media_stop(self) -> None:
        """Stop playback on the active decoder, or leave group if caller is a member."""
        if self._announcing:
            return
        pool = self._get_pool()
        if pool:
            leader_id = pool.get_leader(self.entity_id)
            if leader_id and leader_id != self.entity_id:
                await self.async_turn_off()
                return

        await self._forward_to_decoder("media_stop")

    async def async_media_next_track(self) -> None:
        """Skip to next track on the active decoder."""
        await self._forward_to_decoder("media_next_track")

    async def async_media_previous_track(self) -> None:
        """Go to previous track on the active decoder."""
        await self._forward_to_decoder("media_previous_track")

    async def _async_wake_zone(self) -> None:
        """Wake a zone amplifier using the hardware-required OFF → ON sequence.

        The gateway reports the OFF back on the event session. The time it was
        sent is kept so :meth:`handle_event` can tell that echo from a wall
        switch; treating it as a real OFF would release the decoder this
        zone just claimed, or drop the member that is joining a group.

        Cancels a pending group-leave OFF unconditionally, even when the zone
        is already on and the wake sequence below is skipped: this is called
        exactly where a zone is put back to work, which is what a pending OFF
        is waiting to find out about.
        """
        self._cancel_pending_off()
        was_parked = self._parked
        self._parked = False
        self._cancel_auto_off()  # put to work: a timer from before no longer applies
        self._mark_status_seen()  # switched on from here: not a leftover of before
        if self._attr_state != MediaPlayerState.ON or was_parked:
            self._wake_off_gen += 1
            wake_gen = self._wake_off_gen
            self._wake_off_sent_at = time.monotonic()
            self._wake_off_pending = True
            fallback_gen: int | None = None
            try:
                # No pause between the two: the command worker waits for the
                # gateway's ACK (~0.8 s per audio frame) after each frame.
                written = await self._gateway_handler.send(self._cmd_turn_off())
                self._stamp_wake_echo_when_written(written, wake_gen)
                fallback_gen = self._arm_fallback_area_echo()
                on_written = await self._gateway_handler.send(self._cmd_turn_on())
                self._stamp_fallback_area_echo_when_written(on_written, fallback_gen)
            except BaseException:
                if self._wake_off_gen == wake_gen:
                    self._parked = was_parked  # cancelled mid-wake: the amplifier is not on
                    self._clear_wake_echo()
                if fallback_gen is not None:
                    self._clear_fallback_area_echo(fallback_gen)
                raise
            self._attr_state = MediaPlayerState.ON
        self._wake_pending = False

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the zone amplifier on.

        Uses a simple OFF → ON sequence.  When a default source is configured
        for this zone's environment the matrix is routed there as well, so a
        room left on a stale input by a wall panel comes back on the right
        source.  Without that setting the existing routing is kept untouched,
        and a zone that is already on is never re-routed: the route is shared
        by the whole environment and may be carrying a stream.
        """
        if self._announcing:
            return
        members_task: asyncio.Task[None] | None = None
        unparked = False
        async with self._teardown_lock:
            if self._is_announcing():
                return
            self._cancel_auto_off()
            if self._parked:
                unparked = True
                members_task = await self._async_unpark_group()
            elif self._attr_state != MediaPlayerState.ON:
                await self._async_wake_zone()
                if not self._is_announcing():
                    await self._apply_default_source()
        if unparked:
            await self._async_finish_group_wake(members_task)

    async def _async_handle_announcing_turn_off(self, from_bus: bool) -> None:
        """Silence this room locally during an announcement without touching the decoder."""
        self._cancel_pending_off()
        self._clear_wake_echo()
        self._parked = False
        self._wake_pending = False
        self._announce_hold_state = None
        self._bus_wake_seq = 0
        self._attr_state = MediaPlayerState.OFF
        runtime = self._runtime_data
        if runtime is not None and runtime.announcement_coordinator is not None:
            runtime.announcement_coordinator.record_external_off(self.entity_id)
        if not from_bus:
            await self._gateway_handler.send(self._cmd_turn_off())
        self.async_write_ha_state()

    async def _async_handle_turn_off(self, from_bus: bool = False) -> None:
        """Coordinated turn-off sequence for zones, groups, and decoders."""
        self._cancel_auto_off()
        if self._turning_off:
            return
        if self._announcing:
            await self._async_handle_announcing_turn_off(from_bus)
            return
        self._turning_off = True
        try:
            self._clear_wake_echo()
            async with self._teardown_lock:
                if self._is_announcing():
                    await self._async_handle_announcing_turn_off(from_bus)
                    return
                # A leader that goes off while rooms are still listening hands the
                # group on instead of stopping it (same path as unjoin). A parked
                # group is silent already: turning its leader off is the "I want
                # silence" and dissolves it, as before.
                handover_pool = self._get_pool()
                if handover_pool is not None and not self._parked:
                    handover_members = handover_pool.get_members(self.entity_id)
                    if handover_members:
                        await self._async_hand_over_leadership_locked(
                            handover_pool, handover_members, from_bus
                        )
                        return
                self._parked = False
                self._wake_pending = False
                # A room that merely leaves an active group does not change what the others
                # listen to (evict only its own environment route so 10S and other rooms
                # stay intact); a leader or standalone/non-decoder zone turning off clears
                # stale routing stamps so the next turn-on/select_source is not coalesced away.
                leaving_pool = self._get_pool()
                if leaving_pool is None or leaving_pool.get_leader(self.entity_id) is None:
                    self._forget_recent_routing()
                else:
                    env = self._matrix_environment()
                    if env is not None:
                        self._evict_env_routing_recent(env)
                active_dec = self._active_decoder
                self._active_decoder = None
                self._claim_gen += 1
                self._bus_wake_seq = 0
                self._attr_state = MediaPlayerState.OFF
                pool = self._get_pool()
                runtime = self._runtime_data
                initial_leader = pool.get_leader(self.entity_id) if pool else None
                initial_owned = pool.owned_decoder(self.entity_id) if pool else None
                try:
                    if not from_bus:
                        await self._gateway_handler.send(self._cmd_turn_off())
                    if active_dec and not (
                        pool is not None and pool.is_borrowed(active_dec)
                    ):
                        await self._async_stop_decoder(active_dec)
                finally:
                    if pool:
                        members = pool.get_members(self.entity_id)
                        if members:
                            member_ents: list[MyHOMEMediaPlayer] = []
                            try:
                                for member_id in members:
                                    member_ent = (
                                        runtime.media_players.get(member_id) if runtime else None
                                    )
                                    if (
                                        member_ent
                                        and not member_ent._is_announcing()
                                        and not (
                                            initial_owned is not None
                                            and pool.is_borrowed(initial_owned)
                                        )
                                    ):
                                        # The member's OFF echo runs its own turn-off later;
                                        # all that does is leave a group released below.
                                        member_ent._parked = False
                                        member_ent._wake_pending = False
                                        member_ent._cancel_pending_off()
                                        member_ent._cancel_auto_off()
                                        member_ent._clear_wake_echo()
                                        member_ent._bus_wake_seq = 0
                                        member_ent._attr_state = MediaPlayerState.OFF
                                        try:
                                            await member_ent._gateway_handler.send(
                                                member_ent._cmd_turn_off()
                                            )
                                        except Exception:  # noqa: BLE001
                                            pass
                                        member_ents.append(member_ent)
                            finally:
                                if not (
                                    initial_owned is not None
                                    and pool.is_borrowed(initial_owned)
                                ):
                                    await pool.release(self.entity_id)
                                for member_ent in member_ents:
                                    member_ent.async_write_ha_state()
                        else:
                            leader_id = pool.get_leader(self.entity_id)
                            if (
                                (
                                    initial_owned is not None
                                    and pool.owned_decoder(self.entity_id) == initial_owned
                                    and not pool.is_borrowed(initial_owned)
                                )
                                or (
                                    initial_leader is not None
                                    and leader_id == initial_leader
                                )
                            ):
                                await pool.release(self.entity_id)
                                if leader_id and runtime:
                                    leader_ent = runtime.media_players.get(leader_id)
                                    if leader_ent:
                                        leader_ent.async_write_ha_state()
                    self.async_schedule_update_ha_state()
        finally:
            self._turning_off = False

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the zone amplifier off and release any claimed decoder.

        Stops playback on the decoder before releasing it so that it returns
        to the idle pool in a clean state.
        """
        await self._async_handle_turn_off(from_bus=False)

    async def async_volume_up(self) -> None:
        """Increase zone volume one step."""
        await self._gateway_handler.send(self._cmd_volume_up())

    async def async_volume_down(self) -> None:
        """Decrease zone volume one step."""
        await self._gateway_handler.send(self._cmd_volume_down())

    async def async_set_volume_level(self, volume: float) -> None:
        """Set zone volume and ensure fixed line-level gain staging on the active decoder.

        Gain staging strategy
        ---------------------
        Drive the backend decoder at a fixed high line-level feed
        (``min(1.0, 0.75 + pre_gain / 100)`` when ``pre_gain > 0``) independent
        of the BTicino room amplifier's variable listening volume.  This keeps
        the signal-to-noise ratio on the 2-wire SCS analog bus as high as
        possible so room amplifiers do not need to be turned up to 75%+ where
        analog hiss becomes audible, and prevents a quiet room in a multi-room
        group from throttling the shared streamer feed.

        Args:
            volume: Target volume in the range 0.0–1.0.

        Raises:
            HomeAssistantError: If ``volume`` is not a finite number.
        """
        if not math.isfinite(volume):
            raise HomeAssistantError(
                f"{self.entity_id}: volume level {volume} is not a valid finite number",
                translation_domain=DOMAIN,
                translation_key="volume_not_finite",
                translation_placeholders={
                    "entity_id": str(self.entity_id),
                    "volume": str(volume),
                },
            )

        # Auto-unmute if the user slides the volume up
        if self._attr_is_volume_muted and volume > 0:
            self._attr_is_volume_muted = False

        # BTicino hardware uses a 0–31 integer scale
        hw_volume = max(0, min(31, int(round(volume * 31.0))))
        await self._gateway_handler.send(self._cmd_set_volume(hw_volume))

        # Gain staging: maintain fixed high line-level feed on the backend decoder
        # when the room is audible (never pull the shared feed down to 0).
        if volume > 0 and self._active_decoder and not self._announcing:
            await self._async_apply_decoder_feed_volume(self._active_decoder)

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute the zone and propagate to the active decoder when solo.

        Muting is emulated by driving the BTicino zone volume to 0 (or
        restoring it).  If the active decoder supports hardware mute and this
        zone is not leading a multi-room group, mute is also applied to the
        decoder for immediate effect.

        Args:
            mute: ``True`` to mute, ``False`` to unmute.
        """
        if mute:
            # A repeated mute must not remember the 0.0 the first one produced.
            if not self._attr_is_volume_muted and (self._attr_volume_level or 0.0) > 0.0:
                self._pre_mute_volume = self._attr_volume_level
            elif self._pre_mute_volume is None:
                self._pre_mute_volume = 0.5
            await self.async_set_volume_level(0.0)
        else:
            restore_volume = self._pre_mute_volume if self._pre_mute_volume is not None else 0.3
            await self.async_set_volume_level(restore_volume)

        self._attr_is_volume_muted = mute

        # Propagate mute to decoder only when this zone is not leading a group
        # and not currently participating in an active announcement.
        if self._active_decoder and not self._announcing:
            pool = self._get_pool()
            members = pool.get_members(self.entity_id) if pool else []
            if not (isinstance(members, list) and members):
                target_dec = self._streaming_target(self._active_decoder) or self._active_decoder
                dec_state = self.hass.states.get(target_dec)
                if dec_state and dec_state.attributes.get("is_volume_muted") is not None:
                    try:
                        await self.hass.services.async_call(
                            "media_player",
                            "volume_mute",
                            {"entity_id": target_dec, "is_volume_muted": mute},
                        )
                    except Exception:  # pylint: disable=broad-except
                        pass  # Not all decoders support mute; volume=0 covers the rest

        self.async_schedule_update_ha_state()

    async def async_update(self) -> None:
        """Request a status update from the gateway."""
        for cmd in self._cmd_status_requests():
            await self._gateway_handler.send_status_request(cmd)

    def _stamp_wake_echo_when_written(self, written: Any, gen: int | None = None) -> None:
        """Start the echo window when the OFF is written, not when it is queued.

        ``send`` only queues; behind a few audio frames the OFF reaches the bus
        seconds later, and its echo would otherwise arrive after the window.
        """
        expected_gen = self._wake_off_gen if gen is None else gen
        if not isinstance(written, asyncio.Future):
            if self._wake_off_gen == expected_gen:
                self._wake_off_pending = False
            return

        def _on_written(fut: asyncio.Future[float]) -> None:
            if self._wake_off_gen != expected_gen:
                return
            self._wake_off_pending = False
            if (
                fut.cancelled()
                or fut.exception() is not None
                or getattr(fut, "_not_written", False)
                or getattr(fut, "_gateway_nack", False)
                or getattr(fut, "_no_answer", False)
            ):
                self._wake_off_sent_at = None
            else:
                self._wake_off_sent_at = fut.result()

        written.add_done_callback(_on_written)

    def _is_wake_echo(self) -> bool:
        """Return ``True`` while an OFF frame is most likely our wake sequence's own.

        While the wake OFF is still queued (``_wake_off_pending``), the echo
        window stays open up to ``_WAKE_ECHO_PENDING_CAP`` so an event-session
        echo arriving before the command ACK after a >3 s queue wait is still
        recognized. A wall-switch OFF inside the same window is taken for the
        echo too; the zone's next status report corrects that rare case.
        """
        sent = self._wake_off_sent_at
        if sent is None:
            return False
        window = _WAKE_ECHO_PENDING_CAP if self._wake_off_pending else _WAKE_ECHO_WINDOW
        return time.monotonic() - sent < window

    def _arm_fallback_area_echo(self) -> int | None:
        """Open a short self-echo window when WHO=22 power-on uses placeholder area 1."""
        if not self._uses_who22_fallback_area():
            return None
        self._fallback_area_gen += 1
        self._fallback_area_sent_at = time.monotonic()
        self._fallback_area_pending = True
        return self._fallback_area_gen

    def _clear_fallback_area_echo(self, gen: int) -> None:
        """Invalidate the fallback area-1 turn-on echo window if ``gen`` is still current."""
        if self._fallback_area_gen != gen:
            return
        self._fallback_area_gen += 1
        self._fallback_area_pending = False
        self._fallback_area_sent_at = None

    def _stamp_fallback_area_echo_when_written(
        self, written: Any, gen: int | None
    ) -> None:
        """Anchor the fallback area-1 echo window when the ON frame is written, or clear on failure."""
        if gen is None:
            return
        if not isinstance(written, asyncio.Future):
            if self._fallback_area_gen == gen:
                self._fallback_area_pending = False
                self._fallback_area_sent_at = time.monotonic()
            return

        def _on_written(fut: asyncio.Future[float]) -> None:
            if self._fallback_area_gen != gen:
                return
            self._fallback_area_pending = False
            if (
                fut.cancelled()
                or fut.exception() is not None
                or getattr(fut, "_not_written", False)
                or getattr(fut, "_gateway_nack", False)
                or getattr(fut, "_no_answer", False)
            ):
                self._fallback_area_sent_at = None
            else:
                self._fallback_area_sent_at = fut.result()

        written.add_done_callback(_on_written)

    def _is_fallback_area_echo(
        self, message: OWNSoundEvent | OWNSoundDiffusionEvent
    ) -> bool:
        """Return ``True`` when ``message`` is our own area-1 fallback turn-on echo."""
        sent = self._fallback_area_sent_at
        if sent is None:
            return False
        window = (
            _WAKE_ECHO_PENDING_CAP
            if self._fallback_area_pending
            else _WAKE_ECHO_WINDOW
        )
        if time.monotonic() - sent >= window:
            return False
        what = getattr(message, "what", getattr(message, "_what", None))
        return what == 1 and getattr(message, "output_area", None) == 1

    @callback
    def handle_event(self, message: OWNSoundEvent | OWNSoundDiffusionEvent) -> None:
        """Handle incoming state updates directly from the bus."""
        # `where`, not `zone`: the frame's own address, in every OWNd version.
        zone_str = message.where or ""
        if getattr(message, "is_source_event", False):
            # *16*3*10S## reports a source device switching on or off. It says
            # nothing about this zone: acting on it would turn zones on that
            # were never addressed.
            return
        # Learn dynamic WHO=22 matrix output area (1..9) from zone-addressed
        # frames (WHAT 1/2/0/34 output_area, WHAT 35 matrix_area) for 2-channel
        # F441 and area-0 (3#0#P) installations; ignore broadcast area 0 and
        # frames arriving while an announcement is mutating the matrix.
        if (
            self._uses_who22_commands()
            and not self._announcing
            and str(getattr(message, "who", "")) == "22"
            and getattr(message, "target_type", None) not in ("source", "all_sources")
            and not self._is_fallback_area_echo(message)
            and who22_event_zone(message) in (None, self._where)
        ):
            learned_area = getattr(message, "output_area", None)
            if not (
                isinstance(learned_area, int)
                and not isinstance(learned_area, bool)
                and 1 <= learned_area <= 9
            ):
                learned_area = getattr(message, "matrix_area", None)
            if (
                isinstance(learned_area, int)
                and not isinstance(learned_area, bool)
                and 1 <= learned_area <= 9
            ):
                old_env = self._matrix_environment()
                self._who22_output_area = learned_area
                new_env = self._matrix_environment()
                if new_env != old_env:
                    self._confirmed_hw_source = None
                    if (pool := self._get_pool()) is not None:
                        pool.update_zone_environment(self.entity_id, new_env)
        # Parse matrix routing events (e.g. 121 -> route the amplifiers of
        # environment 2 to source 1). These come from wall panels or
        # scenarios.
        # NOTE: Only update the source label here, NOT the state. The F441M
        # matrix re-broadcasts routing info for ALL zones whenever ANY zone
        # changes source. If we unconditionally set state=ON here, a zone
        # that was just turned OFF would be resurrected as a ghost "On" entity
        # whenever a different zone turns on.
        trigger_auto_join = False
        routing = (
            parse_routing_address(zone_str)
            or parse_who22_zone_routing(message)
            or parse_who22_routing(message)
        )
        if routing is not None:
            source_num, environment = routing
            if self._matrix_environment() != environment or self._announcing:
                pass
            elif 1 <= source_num <= CONF_SOURCE_SLOTS:
                self._evict_env_routing_recent(environment, keep_source=source_num)
                if (
                    self._attr_state == MediaPlayerState.ON
                    or self._selected_source_while_off != source_num
                ):
                    self._selected_source_while_off = None
                previous_source = self._source_number(self._attr_source) if self._attr_source else None
                self._attr_source = self._source_label(source_num)
                if self._attr_state == MediaPlayerState.ON:
                    self._confirmed_hw_source = source_num
                elif self._confirmed_hw_source != source_num:
                    self._confirmed_hw_source = None
                self._warn_unconfigured_source(source_num)
                dropping = False
                pool = self._get_pool()
                if pool and not self._turning_off and not self._dropping_decoder:
                    leader_id = pool.get_leader(self.entity_id)
                    if leader_id:
                        runtime = self._runtime_data
                        leader_ent = runtime.media_players.get(leader_id) if runtime else None
                        expected_source = None
                        if leader_ent:
                            if leader_ent._active_decoder:
                                expected_source = pool.decoder_source(leader_ent._active_decoder)
                            if expected_source is None and leader_ent._attr_source:
                                expected_source = leader_ent._source_number(leader_ent._attr_source)
                        if expected_source is not None and expected_source != source_num:
                            LOGGER.info(
                                "%s: source changed to %d on bus while grouped with %s (source %s) — leaving group",
                                self.entity_id,
                                source_num,
                                leader_id,
                                expected_source,
                            )
                            dropping = True
                            self.hass.async_create_task(
                                self._async_drop_from_group(pool, leader_id)
                            )
                    elif pool.is_leader(self.entity_id) or self._active_decoder or pool.owned_decoder(self.entity_id):
                        active_dec = self._active_decoder or pool.owned_decoder(self.entity_id)
                        expected_source = None
                        if active_dec:
                            expected_source = pool.decoder_source(active_dec)
                        if expected_source is None:
                            expected_source = previous_source
                        if expected_source is not None and expected_source != source_num:
                            LOGGER.info(
                                "%s: leader source changed to %d on bus while streaming on source %s — leaving group/session",
                                self.entity_id,
                                source_num,
                                expected_source,
                            )
                            dropping = True
                            self.hass.async_create_task(
                                self._async_drop_leader_on_source_change(pool, source_num, environment)
                            )
                if (
                    not dropping
                    and not self._turning_off
                    and not self._dropping_decoder
                    and not self._announcing
                    and self._attr_state == MediaPlayerState.ON
                    and previous_source != source_num
                ):
                    if pool is not None:
                        self._bus_wake_seq = pool.next_seq()
                    trigger_auto_join = True
            else:
                # The F441M has inputs S1-S4; anything else is not a source
                # this zone can be on, so the label is left as it was, while
                # stale S1-S4 routing stamps for this environment are evicted.
                self._confirmed_hw_source = None
                self._evict_env_routing_recent(environment, keep_source=None)
                LOGGER.debug(
                    "%s: ignoring routing to matrix source %d outside S1-S%d",
                    self.entity_id,
                    source_num,
                    CONF_SOURCE_SLOTS,
                )
        else:
            transition = determine_power_transition(
                message=message,
                is_parked=self._parked,
                is_wake_echo=self._is_wake_echo(),
            )
            if transition == PowerTransition.WAKE_ON:
                was_status_seen = self._status_seen
                was_off_or_parked = (
                    self._attr_state != MediaPlayerState.ON or self._parked
                )
                self._cancel_pending_off()  # confirmed on: nothing left to time out
                self._parked = False
                self._selected_source_while_off = None
                self._attr_state = MediaPlayerState.ON
                is_who22_status_reply = (
                    str(getattr(message, "who", "")) == "22"
                    and getattr(message, "dimension", None) == 12
                )
                is_fallback_echo = self._is_fallback_area_echo(message)
                physical_activation = (
                    not self._turning_off
                    and not self._announcing
                    and not is_who22_status_reply
                    and not is_fallback_echo
                    and (
                        is_volume_rocker_up(message)
                        or (was_status_seen and was_off_or_parked and not self._is_wake_echo())
                    )
                )
                if physical_activation:
                    pool = self._get_pool()
                    if pool is not None:
                        self._bus_wake_seq = pool.next_seq()
                if not was_status_seen:
                    self._mark_status_seen()
                    self._restore_claim()
                    self._check_stray_at_startup()
                if physical_activation:
                    trigger_auto_join = True
            elif transition == PowerTransition.WAKE_ECHO_OFF:
                # Our own wake sequence's OFF: the ON follows it.
                LOGGER.debug("%s: ignoring the OFF echo of the wake sequence", self.entity_id)
            elif transition == PowerTransition.PARKED_CONFIRM_OFF:
                # The anti-hiss OFF we sent ourselves: the room stays in its group.
                self._mark_status_seen()
                self._bus_wake_seq = 0
                self._attr_state = MediaPlayerState.OFF
            elif transition == PowerTransition.REAL_OFF:
                self._mark_status_seen()
                was_off_idle = (
                    self._attr_state == MediaPlayerState.OFF
                    and not self._parked
                    and not self._wake_pending
                    and self._active_decoder is None
                    and self._pending_off_task is None
                )
                # A real OFF (wall switch or otherwise) makes any pending
                # group-leave OFF redundant; _async_handle_turn_off below
                # covers the same cleanup.
                self._cancel_pending_off()
                self._cancel_auto_off()
                self._selected_source_while_off = None
                self._bus_wake_seq = 0
                self._attr_state = MediaPlayerState.OFF
                pool = self._get_pool()
                has_pool_state = pool is not None and (
                    pool.owned_decoder(self.entity_id) is not None
                    or pool.get_leader(self.entity_id) is not None
                    or pool.is_leader(self.entity_id)
                )
                if self._announcing:
                    self._parked = False
                    self._wake_pending = False
                    self._announce_hold_state = None
                    runtime = self._runtime_data
                    if runtime is not None and runtime.announcement_coordinator is not None:
                        runtime.announcement_coordinator.record_external_off(self.entity_id)
                elif not self._turning_off and (not was_off_idle or has_pool_state):
                    self.hass.async_create_task(self._async_handle_turn_off(from_bus=True))

        volume = getattr(message, "volume", None)
        if volume is not None and 0 <= volume <= 31:
            self._attr_volume_level = volume / 31.0
            # Volume 0 is not a mute: only async_mute_volume() mutes. Music
            # Assistant locks the slider of a muted player and leaves it out of
            # the grouped volume, so a room turned down to 0 would be stuck
            # there. A volume raised above 0 (a wall panel, say) does end a mute.
            if volume > 0 and self._attr_is_volume_muted:
                self._attr_is_volume_muted = False

        if trigger_auto_join:
            self.hass.async_create_task(self._async_auto_join_active_stream())

        self._publish_state()

    async def async_seek_up(self) -> None:
        """Seek forward on the tuner; only valid on tuner source entities."""
        raise HomeAssistantError(
            f"{self.entity_id}: seek is only supported on tuner source entities",
            translation_domain=DOMAIN,
            translation_key="seek_not_supported",
            translation_placeholders={"entity_id": str(self.entity_id)},
        )

    async def async_seek_down(self) -> None:
        """Seek backward on the tuner; only valid on tuner source entities."""
        raise HomeAssistantError(
            f"{self.entity_id}: seek is only supported on tuner source entities",
            translation_domain=DOMAIN,
            translation_key="seek_not_supported",
            translation_placeholders={"entity_id": str(self.entity_id)},
        )

    async def async_set_frequency(self, frequency: float) -> None:
        """Tune directly to an FM frequency; only valid on tuner source entities."""
        raise HomeAssistantError(
            f"{self.entity_id}: setting FM frequency is only supported on tuner source entities",
            translation_domain=DOMAIN,
            translation_key="tuner_only_operation",
            translation_placeholders={"entity_id": str(self.entity_id)},
        )

    async def async_store_station(self, station: int) -> None:
        """Store an FM preset station; only valid on tuner source entities."""
        raise HomeAssistantError(
            f"{self.entity_id}: storing FM presets is only supported on tuner source entities",
            translation_domain=DOMAIN,
            translation_key="tuner_only_operation",
            translation_placeholders={"entity_id": str(self.entity_id)},
        )
