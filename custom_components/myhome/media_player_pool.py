"""Build the shared decoder pool of a MyHOME gateway from its options."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    CoreState,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    CONF_DECODER_COMPANION,
    CONF_DECODER_ENTITY,
    CONF_DECODER_PRE_GAIN,
    CONF_DECODER_SLOTS,
    CONF_DECODER_SOURCE,
    DOMAIN,
    LOGGER,
)
from .data import MyHOMEConfigEntry, get_runtime_data
from .decoder_companion import (
    CompanionMatch,
    async_decoder_platform_problem,
    async_resolve_streaming_companion,
    is_streaming_companion_entry,
)
from .decoder_pool import DecoderPool, decoder_pool_store
from .repairs import (
    ISSUE_AMBIGUOUS_COMPANION,
    ISSUE_INVALID_DECODER,
    async_create_decoder_config_issue,
    async_create_incompatible_decoder_issue,
    async_delete_incompatible_decoder_issue,
    async_prune_incompatible_decoder_issues,
    async_sync_decoder_config_issues,
    async_sync_multiple_audio_gateways_issue,
)

# Integrations that cannot play a stream URL, and the media types they do take.
# ``cambridge_audio`` (StreamMagic) accepts presets, Airable and internet radio
# only; a Music Assistant stream is refused with ``unsupported_media_type``.
STREAM_INCOMPATIBLE_PLATFORMS: dict[str, frozenset[str]] = {
    "cambridge_audio": frozenset({"preset", "airable", "internet_radio"}),
}


def sync_multiple_audio_gateways(hass: HomeAssistant) -> None:
    """Raise or clear the repair for sound zones spread over several gateways (#426)."""
    ent_reg = er.async_get(hass)
    entry_ids = {
        entity.config_entry_id
        for entity in ent_reg.entities.values()
        if entity.platform == DOMAIN
        and entity.domain == "media_player"
        and entity.config_entry_id
        and ("#16" in str(entity.unique_id) or "#22" in str(entity.unique_id))
    }
    titles = [
        cfg.title for entry_id in entry_ids if (cfg := hass.config_entries.async_get_entry(entry_id)) is not None
    ]
    async_sync_multiple_audio_gateways_issue(hass, titles)


# Match steps backed by explicit user config or hardware identity (device/MAC)
# that are safe to supersede a previously paired companion while the primary
# hardware decoder is offline on a potentially stale DHCP IP.
_STRONG_OFFLINE_MATCH_STEPS: frozenset[str] = frozenset(
    {"override", "same_device", "mac"}
)


def _is_primary_decoder_offline(hass: HomeAssistant, entity_id: str) -> bool:
    """Return True when ``entity_id`` has no state yet or is unavailable/unknown."""
    state = hass.states.get(entity_id)
    return state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)


@callback
def refresh_pool_companions(
    hass: HomeAssistant,
    config_entry: MyHOMEConfigEntry,
    pool: DecoderPool,
    media_players: Mapping[str, Any] | None = None,
    *,
    persist: bool = True,
) -> bool:
    """Re-evaluate streaming companions for all configured decoders in ``pool``.

    Uses a two-pass resolution strategy:
    - **Pass 1 (Authoritative):** Resolves all online primaries and strong
      hardware/explicit matches (``override``, ``same_device``, ``mac``).
    - **Pass 2 (Offline fallback):** For remaining offline primaries, retains a
      previously auto-discovered companion ahead of weak ``host``/``name`` or
      ambiguous matches (preventing stale-IP hijacking by unrelated renderers),
      and never steals a companion authoritatively claimed in Pass 1.

    Explicit ``override`` pairings are kept in ``pool.companion_map`` but
    excluded from ``.storage``/``restored_companions`` so clearing an override
    while the primary is offline takes effect immediately and across reloads.

    Returns ``True`` when ``pool.companion_map``, ``pool.stream_incompatible``,
    or persisted auto-discovered companions changed.
    """
    options = config_entry.options
    ent_reg = er.async_get(hass)
    companion_map: dict[str, str] = {}
    persistable_companions: dict[str, str] = {}
    stream_incompatible: set[str] = set()
    ambiguous: set[str] = set()
    prev_companions = pool.companion_map
    prev_incompatible = pool.stream_incompatible
    restored_companions = pool.restored_companions
    configured_ids = pool.configured_decoder_ids
    deferred_offline: list[tuple[str, er.RegistryEntry | None, CompanionMatch]] = []
    seen_slots: set[str] = set()

    def _record_unpaired(
        entity_id: str,
        reg_entry: er.RegistryEntry | None,
        match: CompanionMatch,
    ) -> None:
        if match.ambiguous:
            if entity_id not in prev_incompatible or entity_id in prev_companions:
                LOGGER.warning(
                    "MyHOME media player: decoder %s matches several possible companions (%s); "
                    "none is used until one is chosen in the decoder options",
                    entity_id,
                    ", ".join(match.ambiguous),
                )
            ambiguous.add(entity_id)
            stream_incompatible.add(entity_id)
            async_delete_incompatible_decoder_issue(
                hass, config_entry.entry_id, entity_id
            )
            async_create_decoder_config_issue(
                hass,
                config_entry.entry_id,
                entity_id,
                ISSUE_AMBIGUOUS_COMPANION,
                {"candidates": ", ".join(match.ambiguous)},
            )
        else:
            stream_incompatible.add(entity_id)
            async_create_incompatible_decoder_issue(
                hass,
                config_entry.entry_id,
                entity_id,
                reg_entry.platform if reg_entry else "unknown",
            )

    # Pass 1: Authoritative matches across all configured slots.
    for i in range(1, CONF_DECODER_SLOTS + 1):
        entity_id = str(options.get(CONF_DECODER_ENTITY.format(i), "") or "").strip()
        if not entity_id or entity_id not in configured_ids or entity_id in seen_slots:
            continue
        seen_slots.add(entity_id)
        reg_entry = ent_reg.async_get(entity_id)
        override = str(options.get(CONF_DECODER_COMPANION.format(i), "") or "").strip() or None
        wants_companion = bool(override) or (
            reg_entry is not None and reg_entry.platform in STREAM_INCOMPATIBLE_PLATFORMS
        )
        if not wants_companion:
            async_delete_incompatible_decoder_issue(hass, config_entry.entry_id, entity_id)
            continue

        # An explicit choice is authoritative for any platform: control and
        # volume stay on the decoder, stream URLs go to the companion.
        match = async_resolve_streaming_companion(hass, entity_id, override)
        is_offline = _is_primary_decoder_offline(hass, entity_id)
        if match.entity_id and (
            not is_offline or match.step in _STRONG_OFFLINE_MATCH_STEPS
        ):
            if prev_companions.get(entity_id) != match.entity_id:
                LOGGER.info(
                    "MyHOME media player: decoder %s has streaming companion %s (matched by %s) — dynamic DLNA bridge enabled",
                    entity_id,
                    match.entity_id,
                    match.step,
                )
            companion_map[entity_id] = match.entity_id
            if match.step != "override":
                persistable_companions[entity_id] = match.entity_id
            async_delete_incompatible_decoder_issue(hass, config_entry.entry_id, entity_id)
        elif is_offline:
            deferred_offline.append((entity_id, reg_entry, match))
        else:
            _record_unpaired(entity_id, reg_entry, match)

    # Pass 2: Offline primary fallback against the completed Pass 1 map.
    for entity_id, reg_entry, match in deferred_offline:
        prior_comp = restored_companions.get(entity_id)
        prior_reg = ent_reg.async_get(prior_comp) if prior_comp else None
        if (
            prior_comp
            and prior_comp != entity_id
            and prior_comp not in companion_map.values()
            and prior_reg is not None
            and is_streaming_companion_entry(prior_reg)
        ):
            if prev_companions.get(entity_id) != prior_comp:
                LOGGER.info(
                    "MyHOME media player: retaining previously paired streaming companion %s "
                    "for offline decoder %s until DHCP/config converges",
                    prior_comp,
                    entity_id,
                )
            companion_map[entity_id] = prior_comp
            persistable_companions[entity_id] = prior_comp
            async_delete_incompatible_decoder_issue(hass, config_entry.entry_id, entity_id)
        elif match.entity_id and match.entity_id not in companion_map.values():
            if prev_companions.get(entity_id) != match.entity_id:
                LOGGER.info(
                    "MyHOME media player: decoder %s has streaming companion %s (matched by %s) — dynamic DLNA bridge enabled",
                    entity_id,
                    match.entity_id,
                    match.step,
                )
            companion_map[entity_id] = match.entity_id
            persistable_companions[entity_id] = match.entity_id
            async_delete_incompatible_decoder_issue(hass, config_entry.entry_id, entity_id)
        else:
            _record_unpaired(entity_id, reg_entry, match)

    async_sync_decoder_config_issues(
        hass, config_entry.entry_id, ISSUE_AMBIGUOUS_COMPANION, ambiguous
    )
    changed = pool.update_companions(
        companion_map,
        stream_incompatible,
        persistable_companions=persistable_companions,
        persist=persist,
    )
    if changed and media_players:
        for zone in list(media_players.values()):
            zone._track_decoders()
            if getattr(zone, "hass", None) is not None:
                zone.async_write_ha_state()
    return changed


@callback
def install_pool_companion_watcher(
    hass: HomeAssistant, config_entry: MyHOMEConfigEntry
) -> None:
    """Subscribe unload-scoped listeners to converge companions after cold boot or DHCP changes."""
    runtime = get_runtime_data(config_entry)
    pool = runtime.decoder_pool if runtime is not None else None
    if runtime is None or pool is None or not pool.is_configured:
        return

    @callback
    def _refresh() -> None:
        live_pool = runtime.decoder_pool
        if live_pool is not None and live_pool.is_configured:
            refresh_pool_companions(hass, config_entry, live_pool, runtime.media_players)

    @callback
    def _on_config_entry_changed(
        _change: ConfigEntryChange, changed_entry: ConfigEntry[Any]
    ) -> None:
        if changed_entry.domain != DOMAIN:
            _refresh()

    @callback
    def _on_entity_registry_updated(
        event: Event[er.EventEntityRegistryUpdatedData],
    ) -> None:
        entity_id = event.data.get("entity_id")
        if isinstance(entity_id, str) and entity_id.startswith("media_player."):
            _refresh()

    @callback
    def _on_device_registry_updated(
        _event: Event[dr.EventDeviceRegistryUpdatedData],
    ) -> None:
        _refresh()

    @callback
    def _on_primary_decoder_state(event: Event[EventStateChangedData]) -> None:
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        was_offline = old_state is None or old_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )
        is_online = new_state is not None and new_state.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )
        if was_offline and is_online:
            _refresh()

    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_config_entry_changed
        )
    )
    config_entry.async_on_unload(
        hass.bus.async_listen(
            er.EVENT_ENTITY_REGISTRY_UPDATED, _on_entity_registry_updated
        )
    )
    config_entry.async_on_unload(
        hass.bus.async_listen(
            dr.EVENT_DEVICE_REGISTRY_UPDATED, _on_device_registry_updated
        )
    )
    config_entry.async_on_unload(
        async_track_state_change_event(
            hass,
            sorted(pool.configured_decoder_ids),
            _on_primary_decoder_state,
        )
    )
    if hass.state is not CoreState.running:
        started_unsub: CALLBACK_TYPE | None = None

        @callback
        def _on_started(_event: Event[Any]) -> None:
            nonlocal started_unsub
            started_unsub = None
            _refresh()

        started_unsub = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_started
        )

        @callback
        def _unsub_started() -> None:
            nonlocal started_unsub
            if started_unsub is not None:
                started_unsub()
                started_unsub = None

        config_entry.async_on_unload(_unsub_started)


def build_pool(
    hass: HomeAssistant,
    config_entry: MyHOMEConfigEntry,
    *,
    resolve_companions: bool = True,
) -> DecoderPool:
    """Build a :class:`DecoderPool` from the current options entry.

    Called from :func:`~.media_player.async_setup_entry`, which an options change
    re-runs by reloading the entry.

    Args:
        hass: Home Assistant instance.
        config_entry: The active config entry for this MyHOME gateway.

    Returns:
        A fully configured :class:`DecoderPool` (may have zero decoders if
        nothing is configured yet).
    """
    options = config_entry.options
    decoder_map: dict[str, int] = {}
    pre_gain_map: dict[str, int] = {}
    invalid: set[str] = set()

    for i in range(1, CONF_DECODER_SLOTS + 1):
        entity_id = options.get(CONF_DECODER_ENTITY.format(i), "").strip()
        source_num = options.get(CONF_DECODER_SOURCE.format(i), i)  # int
        pre_gain = options.get(CONF_DECODER_PRE_GAIN.format(i), 0)  # int

        if entity_id and entity_id.startswith("media_player."):
            # The options flow refuses these, but a slot saved before that check,
            # imported, or pointed at an entity that later changed platform still
            # reaches here. Routing a zone back into itself loops the audio.
            bad_platform = async_decoder_platform_problem(hass, entity_id)
            if bad_platform:
                LOGGER.warning(
                    "MyHOME media player: decoder slot %s (%s) is a %s entity and is ignored; "
                    "a decoder must be the physical streamer wired to the matrix",
                    i,
                    entity_id,
                    bad_platform,
                )
                invalid.add(entity_id)
                async_create_decoder_config_issue(
                    hass, config_entry.entry_id, entity_id, ISSUE_INVALID_DECODER, {"platform": bad_platform}
                )
                continue
            decoder_map[entity_id] = int(source_num)  # always int — never f"Source N"
            pre_gain_map[entity_id] = int(pre_gain)

    # Clean up any previously flagged decoder issues that are no longer configured
    async_prune_incompatible_decoder_issues(hass, config_entry.entry_id, decoder_map)
    async_sync_decoder_config_issues(hass, config_entry.entry_id, ISSUE_INVALID_DECODER, invalid)

    pool = DecoderPool(
        hass,
        decoder_map,
        pre_gain_map,
        store=decoder_pool_store(hass, config_entry.entry_id),
    )
    if resolve_companions:
        refresh_pool_companions(hass, config_entry, pool, persist=False)
    return pool
