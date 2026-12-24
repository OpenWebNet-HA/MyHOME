"""Test the MyHOME media player platform and dynamic proxy."""
import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.components.media_player import (
    DOMAIN as PLATFORM,
)
from homeassistant.components.media_player import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.const import CONF_MAC
from homeassistant.core import Event, EventStateChangedData, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import (
    OWNEvent,
    OWNMessage,
    OWNSoundCommand,
    OWNSoundEvent,
)

from custom_components.myhome.const import (
    CONF_AUTO_JOIN_STREAMING,
    CONF_DECODER_ENTITY,
    CONF_DECODER_PRE_GAIN,
    CONF_DECODER_SOURCE,
    CONF_ENTITY,
    CONF_SOURCE_DEFAULTS,
    CONF_SOURCE_NAME,
    CONF_SOURCE_TUNER,
    DOMAIN,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.decoder_pool import DecoderPool
from custom_components.myhome.media_player import (
    MyHOMEMediaPlayer,
    _zone_address,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.myhome.media_player_pool import build_pool
from tests.conftest import attach_platform, attach_runtime


@pytest.fixture
def mock_gateway():
    gateway = MagicMock()
    gateway.mac = "00:11:22:33:44:55"
    gateway.log_id = "[MYHOME gateway - 192.168.1.5]"
    gateway.send = AsyncMock()
    gateway.send_status_request = AsyncMock()
    return gateway


@pytest.fixture
def mock_config_entry():
    entry = MagicMock()
    entry.entry_id = "test_entry_id"
    entry.data = {CONF_MAC: "00:11:22:33:44:55"}
    entry.options = {
        CONF_DECODER_ENTITY.format(1): "media_player.squeezelite_1",
        CONF_DECODER_SOURCE.format(1): 1,
        CONF_DECODER_PRE_GAIN.format(1): 15,
        CONF_DECODER_ENTITY.format(2): "media_player.cambridge_2",
        CONF_DECODER_SOURCE.format(2): 2,
        CONF_DECODER_PRE_GAIN.format(2): 10,
    }
    return entry


@pytest.fixture
def player(hass, mock_gateway):
    p = MyHOMEMediaPlayer(
        hass=hass,
        name="Audio Zone 1",
        entity_name=None,
        device_id="1#16",
        who="16",
        where="1",
        manufacturer="BTicino",
        model="Audio System",
        gateway=mock_gateway,
    )
    p.hass = hass
    p.entity_id = "media_player.audio_zone_1"
    # Entities reach the decoder pool through self.platform.config_entry.runtime_data
    entry = MagicMock()
    entry.data = {CONF_MAC: mock_gateway.mac}
    entry.runtime_data = MyHOMERuntimeData(gateway=mock_gateway)
    attach_platform(p, entry)
    return p


def _set_pool(player, pool):
    """Install ``pool`` as the entry's decoder pool (None = not configured)."""
    player.platform.config_entry.runtime_data.decoder_pool = pool


def test_build_pool(hass, mock_config_entry):
    """Test building decoder pool from config entry options."""
    pool = build_pool(hass, mock_config_entry)
    assert pool._store.key == "myhome.decoder_pool.test_entry_id"  # its books outlive a restart
    assert pool.is_configured is True
    assert len(pool.decoder_entity_ids) == 2
    assert pool._decoder_map["media_player.squeezelite_1"] == 1
    assert pool.get_pre_gain("media_player.squeezelite_1") == 15
    assert pool._decoder_map["media_player.cambridge_2"] == 2
    assert pool.get_pre_gain("media_player.cambridge_2") == 10


@pytest.mark.asyncio
async def test_setup_and_unload_entry_with_restored_entities(hass, mock_config_entry, mock_gateway):
    """Test setup entry restoring existing entities from registry and unloading."""
    hass.data = {
        DOMAIN: {
            mock_config_entry.data[CONF_MAC]: {
                CONF_ENTITY: mock_gateway,
            }
        }
    }

    registry_entry = MagicMock()
    registry_entry.domain = PLATFORM
    registry_entry.unique_id = f"{mock_gateway.mac}-1#16"

    async_add_entities = MagicMock()

    with patch("homeassistant.helpers.entity_registry.async_get") as mock_er_get, \
         patch("homeassistant.helpers.entity_registry.async_entries_for_config_entry", return_value=[registry_entry]):
        mock_er_get.return_value = MagicMock()
        attach_runtime(hass, mock_config_entry)
        await async_setup_entry(hass, mock_config_entry, async_add_entities)

    async_add_entities.assert_called_once()
    entities = async_add_entities.call_args[0][0]
    assert len(entities) == 1
    assert entities[0]._display_name == "Audio Zone 1"

    # Unload
    attach_runtime(hass, mock_config_entry)
    assert await async_unload_entry(hass, mock_config_entry) is True


@pytest.mark.asyncio
async def test_dynamic_discovery_listener(hass, mock_config_entry, mock_gateway):
    """Test dynamic discovery and filtering of media players from bus messages."""
    hass.data = {
        DOMAIN: {
            mock_config_entry.data[CONF_MAC]: {
                CONF_ENTITY: mock_gateway,
            }
        }
    }

    registry_entry = MagicMock()
    registry_entry.domain = PLATFORM
    # Amplifier 11: environment 1, so the 111 routing frame below reaches it
    registry_entry.unique_id = f"{mock_gateway.mac}-11#16"

    async_add_entities = MagicMock()

    with patch("homeassistant.helpers.entity_registry.async_get"), \
         patch("homeassistant.helpers.entity_registry.async_entries_for_config_entry", return_value=[registry_entry]):
        attach_runtime(hass, mock_config_entry)
        await async_setup_entry(hass, mock_config_entry, async_add_entities)

    mac = mock_config_entry.data[CONF_MAC]

    # Test filtering out message without zone
    no_zone_msg = MagicMock(spec=OWNSoundEvent, is_source_event=False, where=None)
    async_dispatcher_send(hass, f"myhome_message_{mac}", "RAW_STRING")
    async_dispatcher_send(hass, f"myhome_message_{mac}", no_zone_msg)

    # Test filtering out source event early (line 154)
    src_msg = MagicMock(spec=OWNSoundEvent, where="101", is_source_event=True)
    async_dispatcher_send(hass, f"myhome_message_{mac}", src_msg)

    # Test pseudo-zone routing event matching known player 11#16 (environment 1)
    routing_msg = MagicMock(spec=OWNSoundEvent, where="111", is_source_event=False)
    async_dispatcher_send(hass, f"myhome_message_{mac}", routing_msg)

    # Test source event filter before unique_id (line 173)
    src_msg_late = MagicMock(spec=OWNSoundEvent, where="2", is_source_event=True)
    async_dispatcher_send(hass, f"myhome_message_{mac}", src_msg_late)

    # Test standard zone event discovery
    zone_msg = MagicMock(
        spec=OWNSoundEvent,
        where="2",
        who="16",
        is_source_event=False,
        is_on=True,
        is_off=False,
        volume=None,
    )
    async_dispatcher_send(hass, f"myhome_message_{mac}", zone_msg)

    # Restored (1) + Discovered (1)
    assert async_add_entities.call_count == 2
    new_players = async_add_entities.call_args[0][0]
    assert len(new_players) == 1
    assert new_players[0]._display_name == "Audio Zone 2"


@pytest.mark.asyncio
async def test_media_player_features_with_and_without_pool(hass, player, mock_gateway):
    """Test feature advertisement depending on decoder pool configuration."""
    _set_pool(player, None)
    assert MediaPlayerEntityFeature.PLAY_MEDIA not in player.supported_features
    assert MediaPlayerEntityFeature.TURN_ON in player.supported_features
    assert MediaPlayerEntityFeature.SELECT_SOURCE in player.supported_features

    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.is_configured = True
    mock_pool.decoder_entity_ids = ["media_player.squeezelite_1"]
    _set_pool(player, mock_pool)

    assert MediaPlayerEntityFeature.PLAY_MEDIA in player.supported_features
    assert MediaPlayerEntityFeature.PAUSE in player.supported_features
    assert MediaPlayerEntityFeature.NEXT_TRACK in player.supported_features


@pytest.mark.asyncio
async def test_async_added_to_hass_watches_the_pool_decoders(hass, player, mock_gateway):
    """Adding the zone starts watching the pool's decoders."""
    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.is_configured = True
    mock_pool.decoder_entity_ids = ["media_player.squeezelite_1"]
    _set_pool(player, mock_pool)

    await player.async_added_to_hass()

    assert player._unsub_decoders is not None


@pytest.mark.asyncio
async def test_play_media_without_configured_pool(hass, player, mock_gateway):
    """Test play_media does nothing if pool is not configured."""
    _set_pool(player, None)

    await player.async_play_media("music", "http://stream.url")
    assert player._active_decoder is None


@pytest.mark.asyncio
async def test_play_media_all_decoders_busy(hass, player, mock_gateway):
    """Test play_media raises HomeAssistantError when all decoders are busy."""
    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.is_configured = True
    mock_pool.claim = AsyncMock(return_value=None)
    _set_pool(player, mock_pool)

    with pytest.raises(HomeAssistantError, match="All audio matrix inputs are currently in use"):
        await player.async_play_media("music", "http://stream.url")


@pytest.mark.asyncio
async def test_play_media_success_and_wake_off_decoder(hass, player, mock_gateway):
    """Test play_media claiming decoder, waking it from off, waking amp, and playing."""
    player.async_write_ha_state = MagicMock()
    player.async_schedule_update_ha_state = MagicMock()

    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.is_configured = True
    mock_pool.claim = AsyncMock(return_value=("media_player.squeezelite_1", 1))
    mock_pool.owned_decoder.return_value = "media_player.squeezelite_1"
    mock_pool.is_borrowed.return_value = False
    _set_pool(player, mock_pool)

    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.OFF)

    async def mock_sleep_wake(seconds):
        hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.IDLE)

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call, \
         patch("asyncio.sleep", side_effect=mock_sleep_wake):
        await player.async_play_media(
            "music",
            "http://stream.url",
            announce=True,
            enqueue="replace",
            extra={"test": 123},
        )

    assert player._active_decoder == "media_player.squeezelite_1"
    assert player.state == MediaPlayerState.IDLE

    calls = mock_call.call_args_list
    assert len(calls) == 2
    assert calls[0].args == ("media_player", "turn_on", {"entity_id": "media_player.squeezelite_1"})
    assert calls[1].args[0] == "media_player"
    assert calls[1].args[1] == "play_media"
    assert calls[1].args[2]["entity_id"] == "media_player.squeezelite_1"
    assert calls[1].args[2]["media_content_id"] == "http://stream.url"
    assert calls[1].args[2]["announce"] is True
    assert calls[1].args[2]["enqueue"] == "replace"


@pytest.mark.asyncio
async def test_play_media_failure_releases_decoder(hass, player, mock_gateway):
    """Test play_media error recovery when decoder fails to start playback."""
    player._attr_state = MediaPlayerState.ON

    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.is_configured = True
    mock_pool.claim = AsyncMock(return_value=("media_player.squeezelite_1", 1))
    mock_pool.owned_decoder.return_value = "media_player.squeezelite_1"
    mock_pool.is_borrowed.return_value = False
    mock_pool.release = AsyncMock()
    _set_pool(player, mock_pool)

    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.IDLE)

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock, side_effect=RuntimeError("Connection refused")):
        with pytest.raises(HomeAssistantError, match="failed to start playback"):
            await player.async_play_media("music", "http://stream.url")

    mock_pool.release.assert_called_once_with(player.entity_id)
    assert player._active_decoder is None


@pytest.mark.asyncio
async def test_transport_controls_forwarding(hass, player):
    """Test forwarding play/pause/stop/next/prev controls to active decoder."""
    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.PLAYING)
    player._active_decoder = "media_player.squeezelite_1"

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await player.async_media_pause()
        await player.async_media_play()
        await player.async_media_stop()
        await player.async_media_next_track()
        await player.async_media_previous_track()

        assert mock_call.call_count == 5
        services_called = [c.args[1] for c in mock_call.call_args_list]
        assert services_called == [
            "media_pause",
            "media_play",
            "media_stop",
            "media_next_track",
            "media_previous_track",
        ]


@pytest.mark.asyncio
async def test_turn_on_and_turn_off_with_active_decoder(hass, player, mock_gateway):
    """Test turning zone on and turning off with clean decoder release."""
    player.async_schedule_update_ha_state = MagicMock()

    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.release = AsyncMock()
    mock_pool.get_members.return_value = []
    mock_pool.is_borrowed.return_value = False
    _set_pool(player, mock_pool)

    # Turn on
    with patch("asyncio.sleep", return_value=None):
        await player.async_turn_on()
    assert mock_gateway.send.call_count >= 2

    # Set active decoder and turn off
    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.PLAYING)
    player._active_decoder = "media_player.squeezelite_1"
    player._attr_state = MediaPlayerState.ON

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await player.async_turn_off()
        assert player.state == MediaPlayerState.OFF
        mock_call.assert_called_once_with(
            "media_player", "media_stop", {"entity_id": "media_player.squeezelite_1"}, blocking=True
        )
        mock_pool.release.assert_called_once_with(player.entity_id)
        assert player._active_decoder is None


@pytest.mark.asyncio
async def test_volume_controls_and_gain_staging(hass, player, mock_gateway):
    """Test volume up/down, fixed-level decoder feed gain staging, and mute propagation."""
    from custom_components.myhome.media_player import decoder_feed_volume

    # Verify decoder_feed_volume helper across edge cases
    assert decoder_feed_volume(None) is None
    assert decoder_feed_volume(True) is None
    assert decoder_feed_volume(0) is None
    assert decoder_feed_volume(-10) is None
    assert decoder_feed_volume(float("nan")) is None
    assert decoder_feed_volume(20) == 0.95
    assert decoder_feed_volume(25) == 1.0
    assert decoder_feed_volume(100) == 1.0

    player.async_schedule_update_ha_state = MagicMock()

    # Step volume
    await player.async_volume_up()
    await player.async_volume_down()
    assert mock_gateway.send.call_count == 2

    # Set volume with active decoder and pre-gain staging (+20% -> 0.75 + 0.20 = 0.95 fixed feed)
    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.get_pre_gain.return_value = 20  # +20% pre-gain -> 0.95 fixed line-level feed
    _set_pool(player, mock_pool)

    player._active_decoder = "media_player.squeezelite_1"
    player._attr_is_volume_muted = True

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await player.async_set_volume_level(0.2)
        assert player._attr_is_volume_muted is False

        # Fixed line-level feed is independent of room volume (0.75 + 0.20 = 0.95)
        mock_call.assert_called_once_with(
            "media_player",
            "volume_set",
            {"entity_id": "media_player.squeezelite_1", "volume_level": 0.95},
        )

        # Mute volume: sets room hardware volume to 0 without pulling down decoder volume_level,
        # and propagates volume_mute when solo.
        mock_call.reset_mock()
        hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.PLAYING, {"is_volume_muted": False})

        await player.async_mute_volume(True)
        assert player._attr_is_volume_muted is True
        mock_call.assert_called_once_with(
            "media_player", "volume_mute", {"entity_id": "media_player.squeezelite_1", "is_volume_muted": True}
        )

        # Unmute volume: restores room volume and re-applies fixed feed volume + unmute
        mock_call.reset_mock()
        await player.async_mute_volume(False)
        assert player._attr_is_volume_muted is False
        mock_call.assert_any_call(
            "media_player",
            "volume_set",
            {"entity_id": "media_player.squeezelite_1", "volume_level": 0.95},
        )
        mock_call.assert_any_call(
            "media_player", "volume_mute", {"entity_id": "media_player.squeezelite_1", "is_volume_muted": False}
        )

        # When leading a multi-room group, muting the leader room does NOT mute the shared decoder
        mock_call.reset_mock()
        mock_pool.get_members.return_value = ["media_player.zone_2"]
        await player.async_mute_volume(True)
        mock_call.assert_not_called()
        mock_pool.get_members.return_value = []

        # Out-of-range volume inputs are clamped to hardware 0..31;
        # pre_gain = 25% clamps decoder feed volume to 1.0
        mock_pool.get_pre_gain.return_value = 25
        mock_gateway.send.reset_mock()
        mock_call.reset_mock()
        await player.async_set_volume_level(1.5)
        assert str(mock_gateway.send.call_args.args[0]) == "*#16*1*#1*31##"
        mock_call.assert_called_once_with(
            "media_player",
            "volume_set",
            {"entity_id": "media_player.squeezelite_1", "volume_level": 1.0},
        )

        # Once the decoder state already reports volume_level == 1.0, room volume changes
        # skip redundant volume_set calls on the streamer (non-chatty deduplication)
        hass.states.async_set(
            "media_player.squeezelite_1",
            MediaPlayerState.PLAYING,
            {"volume_level": 1.0},
        )
        mock_gateway.send.reset_mock()
        mock_call.reset_mock()
        await player.async_set_volume_level(0.35)
        assert str(mock_gateway.send.call_args.args[0]) == "*#16*1*#1*11##"
        mock_call.assert_not_called()

        # If external app lowered decoder volume (e.g. to 0.50), feed volume is restored
        hass.states.async_set(
            "media_player.squeezelite_1",
            MediaPlayerState.PLAYING,
            {"volume_level": 0.50},
        )
        mock_call.reset_mock()
        await player.async_set_volume_level(0.35)
        mock_call.assert_called_once_with(
            "media_player",
            "volume_set",
            {"entity_id": "media_player.squeezelite_1", "volume_level": 1.0},
        )

        # Negative / zero room volume clamps hardware to 0 and leaves decoder feed untouched
        mock_gateway.send.reset_mock()
        mock_call.reset_mock()
        await player.async_set_volume_level(-0.5)
        assert str(mock_gateway.send.call_args.args[0]) == "*#16*1*#1*0##"
        mock_call.assert_not_called()

        # Non-finite volume inputs (NaN, ±inf) raise HomeAssistantError without sending frames
        mock_gateway.send.reset_mock()
        mock_call.reset_mock()
        for non_finite in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(HomeAssistantError) as exc_vol:
                await player.async_set_volume_level(non_finite)
            assert exc_vol.value.translation_key == "volume_not_finite"
        mock_gateway.send.assert_not_called()
        mock_call.assert_not_called()

    # Verify _async_apply_decoder_feed_volume guards, companion forwarding, and error suppression
    player._active_decoder = None
    await player._async_apply_decoder_feed_volume(None)
    player._active_decoder = "media_player.squeezelite_1"
    _set_pool(player, None)
    await player._async_apply_decoder_feed_volume("media_player.squeezelite_1")

    _set_pool(player, mock_pool)
    mock_pool.get_pre_gain.return_value = 25
    hass.states.async_set(
        "media_player.squeezelite_1",
        MediaPlayerState.PLAYING,
        {"volume_level": float("nan")},
    )
    player._companion_cache = {"media_player.squeezelite_1": "media_player.squeezelite_1_dlna"}
    with patch(
        "homeassistant.core.ServiceRegistry.async_call",
        new_callable=AsyncMock,
        side_effect=RuntimeError("volume_set not supported"),
    ) as mock_err_call:
        await player._async_apply_decoder_feed_volume(
            "media_player.squeezelite_1", suppress_errors=True
        )
        assert mock_err_call.await_count == 2
    player._companion_cache = {}


def test_diagnostics_state_reports_the_zone_without_an_entity_id(player):
    """The diagnostics view of a zone: state, source number, volume, mute, parked - no names."""
    _name_sources(player, s1="Camebridge")
    player._attr_state = MediaPlayerState.ON
    player._attr_source = "Camebridge"
    player._attr_volume_level = 0.0
    player._parked = True

    assert player.diagnostics_state() == {
        "state": "on",
        "source": 1,
        "volume_level": 0.0,
        "is_volume_muted": False,
        "has_decoder": False,
        "parked": True,
        "wake_pending": False,
        "status_seen": False,
        "announcing": False,
    }


def _name_sources(player, **names):
    """Give the entry configured matrix source names, e.g. ``_name_sources(p, s2="Cambridge")``."""
    options = dict(player.platform.config_entry.options or {})
    for key, value in names.items():
        options[CONF_SOURCE_NAME.format(int(key[1:]))] = value
    player.platform.config_entry.options = options


@pytest.mark.asyncio
async def test_select_source_routes_environment(hass, player, mock_gateway):
    """Selecting a source activates it and routes the zone's environment to it.

    A wall panel sends ``*16*3*102##`` + ``*16*3*122##`` for zone 23; the
    routing address carries the environment digit, not the amplifier digit.
    """
    player._where = "23"
    _name_sources(player, s2="Cambridge")

    await player.async_select_source("Cambridge")

    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert sent == ["*16*3*102##", "*16*3*122##"]
    assert player.source == "Cambridge"


@pytest.mark.asyncio
async def test_select_source_legacy_labels_without_configuration(hass, player, mock_gateway):
    """Without configured names the legacy ``Source N`` labels still work."""
    player._where = "11"
    assert player.source_list == ["Source 1", "Source 2", "Source 3", "Source 4"]

    await player.async_select_source("Source 2")

    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert sent == ["*16*3*102##", "*16*3*112##"]


@pytest.mark.asyncio
async def test_select_source_rejects_unknown_source(hass, player, mock_gateway):
    """An unknown label is refused rather than silently sending a bogus frame."""
    _name_sources(player, s2="Cambridge")

    assert player.source_list == ["Cambridge"]
    with pytest.raises(HomeAssistantError):
        await player.async_select_source("Radio")
    mock_gateway.send.assert_not_called()


def test_unconfigured_source_is_visible_and_logged(hass, player, mock_gateway, caplog):
    """A zone routed to an empty matrix input says so, and warns once.

    The integration never corrects the routing: the user chose it at the wall
    panel, and silently overriding that would be its own surprise.
    """
    player.async_schedule_update_ha_state = MagicMock()
    player._where = "23"
    _name_sources(player, s2="Cambridge")

    # Wall panel routes environment 2 to source 1, which has nothing wired to it
    player.handle_event(MagicMock(spec=OWNSoundEvent, is_source_event=False, where="121", is_on=False, is_off=False, volume=None))

    assert player.source == "Source 1 (not configured)"
    assert "not configured" in caplog.text
    mock_gateway.send.assert_not_called()

    # The warning is logged once per source, not on every re-broadcast
    caplog.clear()
    player.handle_event(MagicMock(spec=OWNSoundEvent, is_source_event=False, where="121", is_on=False, is_off=False, volume=None))
    assert "not configured" not in caplog.text


def test_routing_event_targets_the_environment(hass, player, mock_gateway):
    """Routing is announced per environment: zone 23 follows 12S, not 13S."""
    player.async_schedule_update_ha_state = MagicMock()
    player._where = "23"
    _name_sources(player, s2="Cambridge")

    player.handle_event(MagicMock(spec=OWNSoundEvent, is_source_event=False, where="132", is_on=False, is_off=False, volume=None))
    assert player.source is None

    player.handle_event(MagicMock(spec=OWNSoundEvent, is_source_event=False, where="122", is_on=False, is_off=False, volume=None))
    assert player.source == "Cambridge"


def test_parsed_routing_frame_routes_whatever_owned_reports_as_zone(hass, player, mock_gateway):
    """Routing is read from ``where``, not from OWNd's ``zone``.

    Real parsed frames, so this holds whatever the installed OWNd reports as
    ``zone`` for a ``1ES`` frame (OWNd#51 briefly made it ``None``).
    """
    player.async_schedule_update_ha_state = MagicMock()
    player._where = "23"
    player._attr_state = MediaPlayerState.OFF
    _name_sources(player, s2="Cambridge")

    routing = OWNEvent.parse("*16*3*122##")
    assert isinstance(routing, OWNSoundEvent)
    assert _zone_address(routing).where == "122"

    player.handle_event(routing)

    assert player.source == "Cambridge"
    # A routing frame says nothing about this zone's power: an ON routing
    # frame must not resurrect a zone that was switched off.
    assert player.state == MediaPlayerState.OFF

    # Source 0 is no matrix input: still routing, never an amplifier `120`.
    player.handle_event(OWNEvent.parse("*16*3*120##"))
    assert player.source == "Cambridge"
    assert player.state == MediaPlayerState.OFF


def test_metadata_and_state_mirroring(hass, player, mock_gateway):
    """Test state and track metadata mirrored from backend decoder."""
    # Zone off -> state is OFF regardless of decoder
    player._attr_state = MediaPlayerState.OFF
    player._active_decoder = "media_player.squeezelite_1"
    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.PLAYING)
    assert player.state == MediaPlayerState.OFF

    # Zone on -> mirrors PLAYING from decoder
    player._attr_state = MediaPlayerState.ON
    assert player.state == MediaPlayerState.PLAYING

    # Check track metadata
    hass.states.async_set(
        "media_player.squeezelite_1",
        MediaPlayerState.PLAYING,
        {
            "media_title": "Test Title",
            "media_artist": "Test Artist",
            "media_album_name": "Test Album",
            "entity_picture": "http://album.art/pic.jpg",
        },
    )
    assert player.media_title == "Test Title"
    assert player.media_artist == "Test Artist"
    assert player.media_album_name == "Test Album"
    assert player.entity_picture == "http://album.art/pic.jpg"

    # When decoder state is missing, metadata returns None (line 713)
    player._active_decoder = "media_player.missing"
    assert player.media_title is None


def test_decoder_state_changed_reverse_sync(hass, player, mock_gateway):
    """Test decoder state changes update zone UI without corrupting BTicino room volume."""
    # Return early if no active decoder
    player._active_decoder = None
    player._async_decoder_state_changed(MagicMock())

    player._active_decoder = "media_player.squeezelite_1"
    player._attr_volume_level = 0.3
    player.async_schedule_update_ha_state = MagicMock()

    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.get_pre_gain.return_value = 25
    _set_pool(player, mock_pool)

    # Ignore if not active decoder
    event_other = MagicMock()
    event_other.data = {"entity_id": "media_player.other", "new_state": None}
    player._async_decoder_state_changed(event_other)
    player.async_schedule_update_ha_state.assert_not_called()

    # Decoder state changes schedule HA state update while preserving room's _attr_volume_level
    for ext_vol in (0.60, 1.0, 0.05, float("nan")):
        new_state = State(
            "media_player.squeezelite_1",
            MediaPlayerState.PLAYING,
            {"volume_level": ext_vol},
        )
        event = MagicMock()
        event.data = {"entity_id": "media_player.squeezelite_1", "new_state": new_state}
        player._async_decoder_state_changed(event)
        assert player._attr_volume_level == 0.3
    assert player.async_schedule_update_ha_state.call_count == 4


@pytest.mark.asyncio
async def test_handle_event_bus_messages(hass, player, mock_gateway):
    """Test handling bus messages for routing, state, and volume."""
    player.async_schedule_update_ha_state = MagicMock()
    player._where = "11"

    # Async update
    await player.async_update()
    mock_gateway.send_status_request.assert_called_once()

    # Matrix routing event (112 -> route the amplifiers of environment 1 to source 2)
    msg_routing = MagicMock(spec=OWNSoundEvent, is_source_event=False, where="112", is_on=False, is_off=False, volume=None)
    player.handle_event(msg_routing)
    assert player.source == "Source 2"

    # Turn on event
    msg_on = MagicMock(spec=OWNSoundEvent, is_source_event=False, where="1", is_on=True, is_off=False, volume=None)
    player.handle_event(msg_on)
    assert player.state == MediaPlayerState.ON

    # Turn off event with active decoder
    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.release = AsyncMock()
    _set_pool(player, mock_pool)
    player._active_decoder = "media_player.squeezelite_1"

    msg_off = MagicMock(spec=OWNSoundEvent, is_source_event=False, where="1", is_on=False, is_off=True, volume=None)
    player.handle_event(msg_off)
    assert player.state == MediaPlayerState.OFF
    assert player._active_decoder is None

    # Volume 0 on the bus is a volume, not a mute: Music Assistant locks the
    # slider of a muted player, so a room turned down to 0 could not come back.
    msg_vol_0 = MagicMock(spec=OWNSoundEvent, is_source_event=False, where="1", is_on=False, is_off=False, volume=0)
    player.handle_event(msg_vol_0)
    assert player._attr_volume_level == 0.0
    assert player.is_volume_muted is False

    # An explicit mute survives its own volume-0 echo and ends when the bus
    # reports the volume raised again (a wall panel, say).
    player._attr_is_volume_muted = True
    player.handle_event(msg_vol_0)
    assert player.is_volume_muted is True

    # Out-of-range bus volume reports outside 0..31 are ignored
    for bad_vol in (32, 100, -1):
        msg_bad_vol = MagicMock(spec=OWNSoundEvent, is_source_event=False, where="1", is_on=False, is_off=False, volume=bad_vol)
        player.handle_event(msg_bad_vol)
        assert player._attr_volume_level == 0.0
        assert player.is_volume_muted is True

    msg_vol_15 = MagicMock(spec=OWNSoundEvent, is_source_event=False, where="1", is_on=False, is_off=False, volume=15)
    player.handle_event(msg_vol_15)
    assert pytest.approx(player._attr_volume_level, 0.01) == 15 / 31.0
    assert player.is_volume_muted is False

    # Catch RuntimeError in async_schedule_update_ha_state
    player.async_schedule_update_ha_state.side_effect = RuntimeError("HA state error")
    player.handle_event(msg_vol_15)


@pytest.mark.asyncio
async def test_play_media_decoder_fails_to_wake_warning(hass, player, mock_gateway):
    """Test play_media when decoder does not wake up within timeout raises HomeAssistantError."""
    player.async_write_ha_state = MagicMock()
    player.async_schedule_update_ha_state = MagicMock()

    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.is_configured = True
    mock_pool.claim = AsyncMock(return_value=("media_player.squeezelite_1", 1))
    mock_pool.owned_decoder.return_value = "media_player.squeezelite_1"
    mock_pool.is_borrowed.return_value = False
    mock_pool.release = AsyncMock()
    _set_pool(player, mock_pool)

    # Decoder stays off
    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.OFF)

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock), \
         patch("asyncio.sleep", return_value=None), \
         pytest.raises(HomeAssistantError) as exc_info:
        await player.async_play_media("music", "http://stream.url")

    assert exc_info.value.translation_key == "decoder_wake_timeout"
    assert player._active_decoder is None
    mock_pool.release.assert_awaited_once_with(player.entity_id)


@pytest.mark.asyncio
async def test_turn_off_decoder_stop_error_handled(hass, player, mock_gateway):
    """Test turn_off handles exception when stopping decoder playback."""
    player.async_schedule_update_ha_state = MagicMock()

    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.release = AsyncMock()
    mock_pool.get_members.return_value = []
    mock_pool.is_borrowed.return_value = False
    _set_pool(player, mock_pool)

    player._active_decoder = "media_player.squeezelite_1"
    player._attr_state = MediaPlayerState.ON

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock, side_effect=RuntimeError("Decoder unreachable")):
        await player.async_turn_off()

    assert player.state == MediaPlayerState.OFF
    mock_pool.release.assert_called_once_with(player.entity_id)
    assert player._active_decoder is None


@pytest.mark.asyncio
async def test_mute_volume_decoder_error_handled(hass, player, mock_gateway):
    """Test mute_volume handles exception when calling decoder volume_mute."""
    player.async_schedule_update_ha_state = MagicMock()

    mock_pool = MagicMock(spec=DecoderPool)
    mock_pool.get_pre_gain.return_value = 0
    _set_pool(player, mock_pool)

    player._active_decoder = "media_player.squeezelite_1"
    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.PLAYING, {"is_volume_muted": False})

    # async_call succeeds for volume_set, but raises for volume_mute
    async def mock_call(domain, service, data):
        if service == "volume_mute":
            raise RuntimeError("Mute not supported")

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock, side_effect=mock_call):
        await player.async_mute_volume(True)

    assert player._attr_is_volume_muted is True



def _set_default_source(player, environment, source):
    """Configure the per-environment default matrix source."""
    options = dict(player.platform.config_entry.options or {})
    options[CONF_SOURCE_DEFAULTS] = {environment: source}
    player.platform.config_entry.options = options


@pytest.mark.asyncio
async def test_turn_on_applies_the_environment_default_source(hass, player, mock_gateway):
    """Turning a zone on from HA routes it to the configured default source."""
    player._where = "23"
    _name_sources(player, s2="Cambridge")
    _set_default_source(player, "2", 2)

    await player.async_turn_on()

    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert sent[-2:] == ["*16*3*102##", "*16*3*122##"]
    assert player.source == "Cambridge"


@pytest.mark.asyncio
async def test_turn_on_leaves_routing_alone_without_a_default(hass, player, mock_gateway):
    """Without a configured default the existing routing is untouched."""
    player._where = "23"
    _name_sources(player, s2="Cambridge")

    await player.async_turn_on()

    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert all("*16*3*1" not in frame or frame.endswith("*23##") for frame in sent)
    assert player.source is None


def test_wall_panel_routing_is_not_corrected(hass, player, mock_gateway):
    """A default source never overrides a choice made at a wall panel.

    The user pressed a button in the room; silently routing the zone back
    would be the surprise this design set out to avoid.
    """
    player.async_schedule_update_ha_state = MagicMock()
    player._where = "23"
    _name_sources(player, s2="Cambridge")
    _set_default_source(player, "2", 2)

    player.handle_event(
        MagicMock(spec=OWNSoundEvent, is_source_event=False, where="121",
                  is_on=False, is_off=False, volume=None)
    )

    assert player.source == "Source 1 (not configured)"
    mock_gateway.send.assert_not_called()


@pytest.mark.asyncio
async def test_play_media_routes_to_the_claimed_decoder(hass, player, mock_gateway):
    """Streaming routes the zone to the input its decoder is wired to."""
    player._where = "23"
    _name_sources(player, s1="Streamer")
    pool = MagicMock()
    pool.is_configured = True
    pool.claim = AsyncMock(return_value=("media_player.squeezelite_1", 1))
    pool.owned_decoder = MagicMock(return_value="media_player.squeezelite_1")
    pool.is_borrowed = MagicMock(return_value=False)
    pool.get_pre_gain = MagicMock(return_value=0)
    _set_pool(player, pool)
    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.IDLE)

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await player.async_play_media("music", "http://stream")

    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert sent[-2:] == ["*16*3*101##", "*16*3*121##"]


@pytest.mark.asyncio
async def test_pool_claim_prefers_the_default_source(hass, player, mock_gateway):
    """The zone asks the pool for a decoder on its default input."""
    player._where = "23"
    _set_default_source(player, "2", 2)
    pool = MagicMock()
    pool.is_configured = True
    pool.claim = AsyncMock(return_value=("media_player.cambridge_2", 2))
    pool.owned_decoder = MagicMock(return_value="media_player.cambridge_2")
    pool.is_borrowed = MagicMock(return_value=False)
    _set_pool(player, pool)
    hass.states.async_set("media_player.cambridge_2", MediaPlayerState.IDLE)

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await player.async_play_media("music", "http://stream")

    assert pool.claim.call_args.kwargs["preferred_source"] == 2


def _streaming_pool(decoder="media_player.squeezelite_1", source=1):
    """A mock pool that hands out one decoder."""
    pool = MagicMock()
    pool.is_configured = True
    pool.claim = AsyncMock(return_value=(decoder, source))
    pool.owned_decoder = MagicMock(return_value=decoder)
    pool.is_borrowed = MagicMock(return_value=False)
    pool.get_pre_gain = MagicMock(return_value=0)
    pool.environment_owner = MagicMock(return_value=None)
    return pool


def _sent(mock_gateway):
    return [str(call.args[0]) for call in mock_gateway.send.call_args_list]


@pytest.mark.asyncio
async def test_play_media_without_configuration_trusts_the_wall_panels(hass, player, mock_gateway):
    """An installation that never described its matrix is not routed on upgrade.

    The decoder slot numbers of such an entry were never used before, so
    nobody checked them; routing on them would switch rooms to wrong inputs.
    """
    player._where = "23"
    pool = _streaming_pool()
    _set_pool(player, pool)
    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.IDLE)

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock), \
         patch("asyncio.sleep", return_value=None):
        await player.async_play_media("music", "http://stream")

    assert not any(frame.startswith("*16*3*1") for frame in _sent(mock_gateway))
    # Without configuration the environment is not claimed either
    assert pool.claim.call_args.kwargs["environment"] is None


@pytest.mark.asyncio
async def test_play_media_never_routes_to_an_invalid_decoder_source(hass, player, mock_gateway, caplog):
    """A decoder slot saved as 0 by the old options form sends no frame."""
    player._where = "23"
    _name_sources(player, s1="Streamer")
    _set_pool(player, _streaming_pool(source=0))
    hass.states.async_set("media_player.squeezelite_1", MediaPlayerState.IDLE)

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock), \
         patch("asyncio.sleep", return_value=None):
        await player.async_play_media("music", "http://stream")

    assert "*16*3*100##" not in _sent(mock_gateway)
    assert "*16*3*120##" not in _sent(mock_gateway)
    assert "cannot route" in caplog.text


@pytest.mark.asyncio
async def test_play_media_is_refused_while_the_environment_streams(hass, player, mock_gateway):
    """Zones of one environment share a matrix output, so one stream at a time.

    Handing zone 23 a second decoder would re-route zone 22 onto the new stream
    while Home Assistant still showed zone 22 playing its own.
    """
    player._where = "23"
    _name_sources(player, s1="Streamer", s2="Cambridge")
    pool = DecoderPool(hass, {"media_player.dec_a": 1, "media_player.dec_b": 2})
    hass.states.async_set("media_player.dec_a", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec_b", MediaPlayerState.IDLE)
    await pool.claim("media_player.audio_zone_22", environment="2")
    _set_pool(player, pool)

    with pytest.raises(HomeAssistantError) as err:
        await player.async_play_media("music", "http://stream")

    assert err.value.translation_key == "environment_busy"
    assert err.value.translation_placeholders["owner_name"] == "media_player.audio_zone_22"
    mock_gateway.send.assert_not_called()
    assert pool.get_assignment(player.entity_id) is None


@pytest.mark.asyncio
async def test_turn_on_does_not_reroute_a_zone_that_is_already_on(hass, player, mock_gateway):
    """Turning an ON zone on again sends nothing: the route may carry a stream."""
    player._where = "23"
    _name_sources(player, s2="Cambridge")
    _set_default_source(player, "2", 2)
    player._attr_state = MediaPlayerState.ON

    await player.async_turn_on()

    mock_gateway.send.assert_not_called()


@pytest.mark.asyncio
async def test_turn_on_keeps_the_route_of_a_streaming_environment(hass, player, mock_gateway):
    """A default source is not applied over another zone's stream."""
    player._where = "23"
    _name_sources(player, s2="Cambridge")
    _set_default_source(player, "2", 2)
    pool = _streaming_pool()
    pool.environment_owner = MagicMock(return_value="media_player.audio_zone_22")
    _set_pool(player, pool)

    with patch("asyncio.sleep", return_value=None):
        await player.async_turn_on()

    assert not any(frame.startswith("*16*3*1") for frame in _sent(mock_gateway))
    pool.environment_owner.assert_called_once_with("2", exclude=player.entity_id)


@pytest.mark.asyncio
async def test_select_source_refuses_environment_zero(hass, player, mock_gateway):
    """Amplifiers 01-09 would be routed with 10S, the source device address."""
    player._where = "05"

    with pytest.raises(HomeAssistantError) as err:
        await player.async_select_source("Source 2")

    assert err.value.translation_key == "routing_unsupported"
    mock_gateway.send.assert_not_called()


@pytest.mark.asyncio
async def test_select_source_refuses_unnamed_inputs_once_sources_are_named(hass, player, mock_gateway):
    """Neither the legacy label nor the "not configured" label selects a blank input."""
    player._where = "23"
    _name_sources(player, s2="Cambridge")

    for label in ("Source 3", "Source 3 (not configured)"):
        with pytest.raises(HomeAssistantError):
            await player.async_select_source(label)
    mock_gateway.send.assert_not_called()


@pytest.mark.asyncio
async def test_select_source_legacy_label_outside_the_matrix_is_refused(hass, player, mock_gateway):
    """``Source 0`` or ``Source 9`` is not a matrix input, configured or not."""
    for label in ("Source 0", "Source 9"):
        with pytest.raises(HomeAssistantError):
            await player.async_select_source(label)
    mock_gateway.send.assert_not_called()


@pytest.mark.asyncio
async def test_select_source_is_refused_while_the_environment_streams(hass, player, mock_gateway):
    """A source change on zone 23 would take zone 22 off its stream."""
    player._where = "23"
    pool = _streaming_pool()
    pool.environment_owner = MagicMock(return_value="media_player.audio_zone_22")
    _set_pool(player, pool)

    with pytest.raises(HomeAssistantError) as err:
        await player.async_select_source("Source 2")

    assert err.value.translation_key == "environment_busy"
    assert err.value.translation_placeholders == {
        "entity_id": player.entity_id,
        "owner_name": "media_player.audio_zone_22",
        "environment": "2",
        "rooms": "no other room",
    }
    mock_gateway.send.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_play_media_in_one_environment(hass, player, mock_gateway):
    """Two zones of one environment starting together: exactly one wins.

    The environment check runs under the pool lock, so the second claim sees
    the first one even when both requests are in flight at the same time.
    """
    pool = DecoderPool(hass, {"media_player.dec_a": 1, "media_player.dec_b": 2})
    hass.states.async_set("media_player.dec_a", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec_b", MediaPlayerState.IDLE)

    zone_22 = player
    zone_22._where = "22"
    _name_sources(zone_22, s1="Streamer", s2="Cambridge")
    _set_pool(zone_22, pool)

    zone_23 = MyHOMEMediaPlayer(
        hass=hass, name="Audio Zone 23", entity_name=None, device_id="23#16",
        who="16", where="23", manufacturer="BTicino", model="Audio System",
        gateway=mock_gateway,
    )
    zone_23.hass = hass
    zone_23.entity_id = "media_player.audio_zone_23"
    attach_platform(zone_23, zone_22.platform.config_entry)

    for zone in (zone_22, zone_23):
        zone.async_write_ha_state = MagicMock()
        zone.async_schedule_update_ha_state = MagicMock()

    import asyncio

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock), \
         patch("asyncio.sleep", return_value=None):
        results = await asyncio.gather(
            zone_22.async_play_media("music", "http://a"),
            zone_23.async_play_media("music", "http://b"),
            return_exceptions=True,
        )

    errors = [r for r in results if isinstance(r, HomeAssistantError)]
    assert len(errors) == 1
    assert errors[0].translation_key == "environment_busy"
    assert sum(r is None for r in results) == 1
    owners = {pool.get_assignment(z.entity_id) for z in (zone_22, zone_23)}
    assert len(owners - {None}) == 1


def test_routing_to_a_source_outside_the_matrix_is_not_labelled(hass, player, mock_gateway):
    """``159`` is a routing frame, but S9 is not an F441M input."""
    player.async_schedule_update_ha_state = MagicMock()
    player._where = "53"

    player.handle_event(MagicMock(spec=OWNSoundEvent, is_source_event=False, where="159",
                                  is_on=False, is_off=False, volume=None))
    assert player.source is None

    player.handle_event(MagicMock(spec=OWNSoundEvent, is_source_event=False, where="152",
                                  is_on=False, is_off=False, volume=None))
    assert player.source == "Source 2"


def test_environment_zero_has_no_routing_address():
    """``10S`` is a source device; environment 0 and invalid source slots have no ``1ES`` form."""
    from custom_components.myhome.media_player_routing import routing_address

    assert routing_address("05", 2) is None
    assert routing_address("15", 0) is None
    assert routing_address("15", 5) is None
    assert routing_address("15", True) is None
    assert routing_address("15", 2) == "112"


# ── Golden corpus: our addressing against frames captured on real hardware ────

def _golden_sound_fixtures():
    """Load the WHO=16 fixtures captured on real F441M installations."""
    import json
    from pathlib import Path

    corpus = Path(__file__).resolve().parent / "golden" / "corpus.json"
    return [f for f in json.loads(corpus.read_text(encoding="utf-8"))
            if f.get("who") == 16]


@pytest.mark.parametrize(
    ("environment", "source", "frame"),
    [
        ("1", 1, "*16*3*111##"),
        ("1", 2, "*16*3*112##"),
        ("2", 1, "*16*3*121##"),
        ("2", 2, "*16*3*122##"),
        ("3", 1, "*16*3*131##"),
        ("8", 1, "*16*3*181##"),
    ],
)
def test_routing_address_matches_captured_frames(environment, source, frame):
    """Our routing address reproduces frames captured on two installations.

    Plant B pins the digit order on its own: amplifier 11 is routed to source 2
    with 112 and to source 1 with 111, and a general power-on sweeps 111..181.
    """
    from custom_components.myhome.media_player_routing import parse_routing_address, routing_address

    # A two-digit amplifier address in that environment, e.g. environment 2 -> "23"
    zone = f"{environment}3"
    assert routing_address(zone, source) == frame.removeprefix("*16*3*").removesuffix("##")
    assert parse_routing_address(frame.removeprefix("*16*3*").removesuffix("##")) == (source, environment)


def test_source_addresses_are_not_routing_addresses():
    """101-109 are source devices; decoding them as routing invents a source 0."""
    from custom_components.myhome.media_player_routing import parse_routing_address

    for fixture in _golden_sound_fixtures():
        where = str(fixture.get("where"))
        if where.startswith("10") and len(where) == 3:
            assert parse_routing_address(where) is None, where


def test_captured_amplifier_addresses_resolve_to_their_environment():
    """Amplifier addresses are EA: the environment is the first digit."""
    from custom_components.myhome.media_player_routing import zone_environment

    assert zone_environment("23") == "2"   # plant A, eetkamer
    assert zone_environment("11") == "1"   # plant B
    assert zone_environment("36") == "3"   # plant A, badkamer



@pytest.mark.parametrize(
    ("where", "environment", "route_s2"),
    [
        ("11", "1", "112"),     # amplifier 1 of environment 1
        ("23", "2", "122"),
        ("01", "0", None),      # environment 0: 10S is the source device
        ("09", "0", None),
        ("1", None, None),      # not in the WHERE table: 01 or 11?
        ("7", None, None),
        ("0", None, None),      # general amplifier address
        ("#1", None, None),     # environment command, not an amplifier
        ("123", None, None),
    ],
)
def test_only_two_digit_amplifiers_are_routed(where, environment, route_s2):
    """The WHO=16 WHERE table lists amplifiers as 01-99, and OWNd keeps the
    padding.  A single digit would have to be guessed into an environment, and
    a wrong guess switches somebody else's room, so it is never routed.
    """
    from custom_components.myhome.media_player_routing import routing_address, zone_environment

    assert zone_environment(where) == environment
    assert routing_address(where, 2) == route_s2


@pytest.mark.asyncio
async def test_select_source_refuses_a_single_digit_address(hass, player, mock_gateway):
    """A hand-written ``1`` is refused with the address in the message."""
    player._where = "1"

    with pytest.raises(HomeAssistantError) as err:
        await player.async_select_source("Source 2")

    assert err.value.translation_key == "routing_unsupported"
    assert err.value.translation_placeholders["where"] == "1"
    mock_gateway.send.assert_not_called()


# ── WHO=22 mirrors: the other dialect spells the addressing out ──────────────

@pytest.mark.parametrize(
    ("who16", "environment", "source", "who22"),
    [
        ("*16*3*111##", "1", 1, "*22*2#4#1*5#2#1##"),
        ("*16*3*112##", "1", 2, "*22*2#4#1*5#2#2##"),
        ("*16*3*121##", "2", 1, "*22*2#4#2*5#2#1##"),
        ("*16*3*181##", "8", 1, "*22*2#4#8*5#2#1##"),
    ],
)
def test_routing_agrees_with_the_who22_mirror(who16, environment, source, who22):
    """Our decoding of a routing frame matches its WHO=22 twin.

    An MH200N announces every sound event in both dialects. WHO=22 writes the
    environment and the source into separate, separator-delimited fields, so
    the pair is independent evidence for how the WHO=16 pseudo address packs
    them - this is not our inference, it is the protocol restating itself.
    WHAT is ``2#MULTIMEDIA_TYPE#AREA`` and WHERE ``5#2#SOURCE_ID``.
    """
    from custom_components.myhome.media_player_routing import parse_routing_address

    pseudo = who16.removeprefix("*16*3*").removesuffix("##")
    assert parse_routing_address(pseudo) == (source, environment)

    what_param = who22.split("*")[2].split("#")      # ["2", "4", AREA]
    where_param = who22.split("*")[3].split("#")     # ["5", "2", SOURCE]
    assert what_param[2] == environment
    assert int(where_param[2]) == source


@pytest.mark.parametrize(
    ("amplifier", "area", "point"),
    [("11", "1", "1"), ("12", "1", "2"), ("31", "3", "1")],
)
def test_amplifier_address_agrees_with_the_who22_speaker_form(amplifier, area, point):
    """Amplifier ``EA`` is area then point, as WHO=22 writes it as ``3#AREA#POINT``."""
    from custom_components.myhome.media_player_routing import zone_environment

    assert zone_environment(amplifier) == area
    assert amplifier == f"{area}{point}"


def test_default_source_ignores_malformed_options(hass, player):
    """A malformed default-source option is ignored rather than acted on."""
    player._where = "23"

    def _set(value):
        options = dict(player.platform.config_entry.options or {})
        options[CONF_SOURCE_DEFAULTS] = value
        player.platform.config_entry.options = options

    _set("not-a-mapping")
    assert player._default_source() is None

    _set({"2": "radio"})
    assert player._default_source() is None

    _set({"2": 0})          # 0 is not a source; 101-109 start at 1
    assert player._default_source() is None

    _set({"2": 99})
    assert player._default_source() is None

    _set({"3": 2})          # another environment's default does not apply here
    assert player._default_source() is None

    _set({"2": 2})
    assert player._default_source() == 2


def _create_test_zone(hass, mock_gateway, runtime, where, entity_id):
    if runtime.decoder_pool is None:
        runtime.decoder_pool = DecoderPool(hass, {})
    p = MyHOMEMediaPlayer(
        hass=hass,
        name=f"Audio Zone {where}",
        entity_name=None,
        device_id=f"{where}#16",
        who="16",
        where=where,
        manufacturer="BTicino",
        model="Audio System",
        gateway=mock_gateway,
    )
    p.hass = hass
    p.entity_id = entity_id
    entry = MagicMock()
    entry.entry_id = "test_entry_id"
    entry.data = {CONF_MAC: mock_gateway.mac}
    entry.options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    entry.runtime_data = runtime
    attach_platform(p, entry)
    runtime.media_players[entity_id] = p
    return p


@pytest.mark.asyncio
async def test_grouping_feature_advertised(hass, mock_gateway):
    """GROUPING is advertised for zones with routing address, omitted for env 0."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z01 = _create_test_zone(hass, mock_gateway, runtime, "01", "media_player.audio_zone_01")
    assert z22.supported_features & MediaPlayerEntityFeature.GROUPING
    assert not (z01.supported_features & MediaPlayerEntityFeature.GROUPING)
    _set_pool(z22, DecoderPool(hass, {"media_player.dec": 1}))
    assert z22.supported_features & MediaPlayerEntityFeature.GROUPING


@pytest.mark.asyncio
async def test_group_members_property(hass, mock_gateway):
    """group_members returns None when standalone, and [leader, *members] when grouped."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.audio_zone_23")

    assert z22.group_members is None
    assert z23.group_members is None

    await z22.async_join_players(["media_player.audio_zone_23"])
    assert z22.group_members == ["media_player.audio_zone_22", "media_player.audio_zone_23"]
    assert z23.group_members == ["media_player.audio_zone_22", "media_player.audio_zone_23"]


@pytest.mark.asyncio
async def test_join_players_single_environment(hass, mock_gateway):
    """Joining zones in the same environment routes matrix and turns on member amplifier."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.audio_zone_23")
    z22._attr_source = "Cambridge"  # Source 2

    mock_gateway.send.reset_mock()
    await z22.async_join_players(["media_player.audio_zone_23"])

    # Frames sent: *16*3*102## (activate source 2), *16*3*122## (route env 2 to src 2), *16*3*23## (turn on amp 23)
    sent_frames = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert "*16*3*102##" in sent_frames
    assert "*16*3*122##" in sent_frames
    assert "*16*3*23##" in sent_frames
    assert z23.state == MediaPlayerState.ON
    assert z23.source == "Cambridge"


@pytest.mark.asyncio
async def test_rooms_turned_on_and_joined_one_by_one_route_once(hass, mock_gateway):
    """Music Assistant turns on and joins each room in turn; the shared frames go out once (live capture)."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zones = {w: _create_test_zone(hass, mock_gateway, runtime, w, f"media_player.audio_zone_{w}") for w in ("21", "22", "23")}
    zones["21"]._attr_source = "Cambridge"
    zones["22"]._default_source_number = zones["23"]._default_source_number = 2

    mock_gateway.send.reset_mock()
    with patch("custom_components.myhome.media_player.time.monotonic", return_value=100.0):
        await zones["22"]._route_to(2, coalesce=True)  # the turn_on's default source
        await zones["21"].async_join_players(["media_player.audio_zone_22"])
        await zones["23"]._route_to(2, coalesce=True)
        await zones["21"].async_join_players(["media_player.audio_zone_23"])
    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert sent.count("*16*3*102##") == 1, sent
    assert sent.count("*16*3*122##") == 1, sent
    assert "*16*3*22##" in sent and "*16*3*23##" in sent

    # Well after the burst the routing may have been changed elsewhere: send it again.
    mock_gateway.send.reset_mock()
    with patch("custom_components.myhome.media_player.time.monotonic", return_value=200.0):
        await zones["22"]._route_to(2, coalesce=True)
    assert [str(call.args[0]) for call in mock_gateway.send.call_args_list] == ["*16*3*102##", "*16*3*122##"]

    # A group that is switched off starts from scratch.
    zones["21"]._forget_recent_routing()
    assert runtime.routing_recent == {}


@pytest.mark.asyncio
async def test_a_member_leaving_keeps_the_routing_memory_but_a_stopping_leader_clears_it(hass, mock_gateway):
    """Live 2026-09-29: a room unchecked in Music Assistant must not make the next play repeat the routes."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", "idle")
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.audio_zone_23")
    for zone in (z21, z22, z23):
        zone._attr_state = MediaPlayerState.ON
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z21.async_play_media("music", "http://stream")
    await z21.async_join_players(["media_player.audio_zone_22", "media_player.audio_zone_23"])
    assert runtime.routing_recent

    await z22.async_turn_off()  # unchecked in Music Assistant
    assert runtime.routing_recent

    await z21.async_turn_off()  # the leader hands the group on: the routes stay valid
    assert runtime.routing_recent
    assert pool.get_assignment("media_player.audio_zone_23") == "media_player.dec"

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z23.async_turn_off()  # the last room stops the stream
    assert runtime.routing_recent == {}


@pytest.mark.asyncio
async def test_join_players_cross_environment(hass, mock_gateway):
    """Joining zones across environments routes member environment and powers on."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", "idle")

    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z35 = _create_test_zone(hass, mock_gateway, runtime, "35", "media_player.audio_zone_35")

    # z22 plays media (claiming decoder on source 2)
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z22.async_play_media("music", "http://stream")

    assert z22._active_decoder == "media_player.dec"

    mock_gateway.send.reset_mock()
    await z22.async_join_players(["media_player.audio_zone_35"])

    # Environment 3 should be routed to source 2: *16*3*132##, and amp 35 turned on: *16*3*35##
    sent_frames = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    # The source-on frame went out with the play a moment ago and is not repeated.
    assert "*16*3*102##" not in sent_frames
    assert "*16*3*132##" in sent_frames
    assert "*16*3*35##" in sent_frames
    assert z35.state == MediaPlayerState.ON
    assert z35.source == "Cambridge"
    assert pool.get_assignment("media_player.audio_zone_35") == "media_player.dec"


@pytest.mark.asyncio
async def test_join_players_environment_conflict(hass, mock_gateway):
    """Joining a zone whose environment is already streaming another decoder raises an error."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", "idle")
    hass.states.async_set("media_player.dec2", "idle")

    z14 = _create_test_zone(hass, mock_gateway, runtime, "14", "media_player.audio_zone_14")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    _create_test_zone(hass, mock_gateway, runtime, "17", "media_player.audio_zone_17")

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z14.async_play_media("music", "http://stream1")
        await z22.async_play_media("music", "http://stream2")

    # z14 holds dec1 in Env 1, z22 holds dec2 in Env 2.
    # Joining z17 (in Env 1) to z22 conflicts with z14's stream.
    with pytest.raises(HomeAssistantError) as exc_info:
        await z22.async_join_players(["media_player.audio_zone_17"])
    assert exc_info.value.translation_key == "environment_busy"


@pytest.mark.asyncio
async def test_unjoin_player_member(hass, mock_gateway):
    """Member unjoining removes it from the group and grants a grace period.

    The amplifier is not switched off immediately — see _GROUP_LEAVE_GRACE —
    since the same room may be reassigned elsewhere (e.g. as a new leader)
    right after leaving. Deselecting the leader itself goes through the
    separate transfer_leadership handover (test_unjoin_player_leader_disbands)
    and is unaffected by this.
    """
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", "idle")

    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.audio_zone_23")

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z22.async_play_media("music", "http://stream")

    await z22.async_join_players(["media_player.audio_zone_23"])
    assert pool.get_assignment("media_player.audio_zone_23") == "media_player.dec"

    mock_gateway.send.reset_mock()
    await z23.async_unjoin_player()

    # No frame yet: the amplifier stays on through the grace period.
    sent_frames = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert "*16*0*23##" not in sent_frames and "*16*13*23##" not in sent_frames
    assert z23.state == MediaPlayerState.ON
    assert z23._pending_off_task is not None
    assert z23.group_members is None
    assert z22.group_members is None
    assert pool.get_assignment("media_player.audio_zone_23") is None
    # Leader is still streaming
    assert pool.get_assignment("media_player.audio_zone_22") == "media_player.dec"

    # Nothing reclaims zone23 in this test; cancel the real grace timer.
    z23._cancel_pending_off()


@pytest.mark.asyncio
async def test_unjoin_player_leader_disbands(hass, mock_gateway):
    """Leader unjoining transfers leadership to the next member and leaves remaining members playing."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", "idle")

    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.audio_zone_23")
    z35 = _create_test_zone(hass, mock_gateway, runtime, "35", "media_player.audio_zone_35")

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z22.async_play_media("music", "http://stream")

    await z22.async_join_players(["media_player.audio_zone_23", "media_player.audio_zone_35"])

    mock_gateway.send.reset_mock()
    await z22.async_unjoin_player()

    sent_frames = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    # Leader turns off its own amplifier
    assert any("22##" in f for f in sent_frames)
    # Remaining members are NOT turned off
    assert not any("23##" in f for f in sent_frames)
    assert not any("35##" in f for f in sent_frames)
    assert z22.state == MediaPlayerState.OFF
    assert z22.group_members is None
    # Leadership transferred to z23
    assert pool.is_leader("media_player.audio_zone_23")
    assert pool.get_members("media_player.audio_zone_23") == ["media_player.audio_zone_35"]
    assert z23.group_members == ["media_player.audio_zone_23", "media_player.audio_zone_35"]
    assert z35.group_members == ["media_player.audio_zone_23", "media_player.audio_zone_35"]
    assert z23._active_decoder == "media_player.dec"
    assert pool.get_assignment("media_player.audio_zone_23") == "media_player.dec"
    assert pool.get_assignment("media_player.audio_zone_22") is None


@pytest.mark.asyncio
async def test_turn_off_leader_disbands_group(hass, mock_gateway):
    """Calling async_turn_off on the leader disbands group members."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.audio_zone_23")

    await z22.async_join_players(["media_player.audio_zone_23"])
    assert z22.group_members == ["media_player.audio_zone_22", "media_player.audio_zone_23"]

    await z22.async_turn_off()
    assert z22.group_members is None
    assert z23.group_members is None
    assert z23.state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_bus_off_cleans_up_group(hass, mock_gateway):
    """Bus OFF frame received for a zone cleans up group tracking."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.audio_zone_23")

    await z22.async_join_players(["media_player.audio_zone_23"])
    assert z23.group_members is not None

    # Off frame for 23 from wall switch
    event = MagicMock(spec=OWNSoundEvent)
    event.where = "23"
    event.is_source_event = False
    event.is_on = False
    event.is_off = True
    event.volume = None
    z23.handle_event(event)
    await asyncio.sleep(0)

    assert z23.group_members is None


@pytest.mark.asyncio
async def test_cambridge_audio_incompatible_warning_and_error(hass, mock_gateway):
    """Configuring a cambridge_audio entity creates a repair issue, and play_media raises error."""
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "unique_cxn", suggested_object_id="cambridge_cxn"
    )

    entry = MagicMock()
    entry.entry_id = "test_gw"
    entry.options = {
        CONF_DECODER_ENTITY.format(1): "media_player.cambridge_cxn",
        CONF_DECODER_SOURCE.format(1): 2,
    }

    with patch("custom_components.myhome.media_player_pool.async_create_incompatible_decoder_issue") as mock_issue:
        pool = build_pool(hass, entry)
        mock_issue.assert_called_once_with(
            hass, "test_gw", "media_player.cambridge_cxn", "cambridge_audio"
        )

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.cambridge_cxn", "idle")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")

    with pytest.raises(HomeAssistantError) as exc_info:
        await z22.async_play_media("music", "http://stream")
    assert exc_info.value.translation_key == "decoder_incompatible_platform"
    # Verify decoder was released and is not stuck as busy
    assert pool.get_assignment("media_player.audio_zone_22") is None


@pytest.mark.asyncio
async def test_cambridge_audio_with_companion_dlna_bridges_stream(hass, mock_gateway):
    """When a cambridge_audio entity has a companion DLNA entity, play_media bridges seamlessly."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    cam_entry = MockConfigEntry(domain="cambridge_audio")
    cam_entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    device = dev_reg.async_get_or_create(
        config_entry_id=cam_entry.entry_id,
        identifiers={("cambridge_audio", "cxn_hw")},
    )
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "cxn_hw", device_id=device.id, suggested_object_id="cambridge_cxn"
    )
    ent_reg.async_get_or_create(
        "media_player", "dlna_dmr", "cxn_hw_dlna", device_id=device.id, suggested_object_id="cambridge_cxn_dlna"
    )

    entry = MagicMock()
    entry.entry_id = "test_gw"
    entry.options = {
        CONF_DECODER_ENTITY.format(1): "media_player.cambridge_cxn",
        CONF_DECODER_SOURCE.format(1): 2,
    }

    with patch("custom_components.myhome.media_player_pool.async_create_incompatible_decoder_issue") as mock_issue:
        pool = build_pool(hass, entry)
        # Repair issue is NOT created because companion is detected!
        mock_issue.assert_not_called()

    assert pool.companion_map == {"media_player.cambridge_cxn": "media_player.cambridge_cxn_dlna"}
    assert "media_player.cambridge_cxn" not in pool.stream_incompatible

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.cambridge_cxn", "idle")
    hass.states.async_set("media_player.cambridge_cxn_dlna", "idle")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await z22.async_play_media("music", "http://stream")

        # Verify play_media was forwarded to the companion DLNA entity
        calls = [c for c in mock_call.call_args_list if c.args[0] == "media_player" and c.args[1] == "play_media"]
        assert len(calls) == 1
        assert calls[0].args[2]["entity_id"] == "media_player.cambridge_cxn_dlna"
        assert calls[0].args[2]["media_content_id"] == "http://stream"

        # Verify streaming target null and cache branches
        assert z22._streaming_target(None) is None
        z22._companion_cache = {"media_player.cambridge_cxn": "media_player.cambridge_cxn_dlna"}
        assert z22._streaming_target("media_player.cambridge_cxn") == "media_player.cambridge_cxn_dlna"

        # Verify media_stop signals companion, then signals hardware decoder
        mock_call.reset_mock()
        await z22.async_media_stop()
        stop_calls = [c for c in mock_call.call_args_list if c.args[0] == "media_player" and c.args[1] == "media_stop"]
        assert len(stop_calls) == 2
        assert stop_calls[0].args[2]["entity_id"] == "media_player.cambridge_cxn_dlna"
        assert stop_calls[1].args[2]["entity_id"] == "media_player.cambridge_cxn"

        # Verify exception during secondary hardware stop is safely caught and logged
        mock_call.reset_mock()
        mock_call.side_effect = [None, RuntimeError("Secondary stop failed")]
        await z22.async_media_stop()

        # Verify turn_off stops companion and hardware decoder
        mock_call.reset_mock()
        mock_call.side_effect = None
        z22._attr_state = MediaPlayerState.ON
        await z22.async_turn_off()
        turn_off_stops = [c for c in mock_call.call_args_list if c.args[0] == "media_player" and c.args[1] == "media_stop"]
        assert len(turn_off_stops) == 2
        assert turn_off_stops[0].args[2]["entity_id"] == "media_player.cambridge_cxn_dlna"
        assert turn_off_stops[1].args[2]["entity_id"] == "media_player.cambridge_cxn"

        # Verify exception during secondary hardware stop in turn_off is safely caught
        mock_call.reset_mock()
        mock_call.side_effect = [None, RuntimeError("Secondary turn_off stop failed")]
        z22._attr_state = MediaPlayerState.ON
        z22._active_decoder = "media_player.cambridge_cxn"
        await z22.async_turn_off()

        # Test _resolve_playback_state with companion in playing state
        hass.states.async_set("media_player.cambridge_cxn_dlna", "playing")
        assert z22._resolve_playback_state("media_player.cambridge_cxn") == MediaPlayerState.PLAYING

        # Test _resolve_playback_state with no hass
        with patch.object(z22, "hass", None):
            assert z22._resolve_playback_state("media_player.cambridge_cxn") is None

        # Test _get_decoder_attr with companion metadata
        z22._active_decoder = "media_player.cambridge_cxn"
        hass.states.async_set(
            "media_player.cambridge_cxn_dlna",
            "playing",
            {"media_title": "Direct Companion Title"},
        )
        assert z22._get_decoder_attr("media_title") == "Direct Companion Title"


@pytest.mark.asyncio
async def test_passive_metadata_mirroring_and_transport(hass, mock_gateway):
    """A zone turned on and routed to a decoder source passively mirrors track info and transport."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set(
        "media_player.streamer",
        "playing",
        {
            "media_title": "Comfortably Numb",
            "media_artist": "Pink Floyd",
            "media_album_name": "The Wall",
            "entity_picture": "http://art.jpg",
        },
    )

    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"  # Source 2

    assert z22._effective_decoder == "media_player.streamer"
    assert z22.state == MediaPlayerState.PLAYING
    assert z22.media_title == "Comfortably Numb"
    assert z22.media_artist == "Pink Floyd"
    assert z22.media_album_name == "The Wall"
    assert z22.entity_picture == "http://art.jpg"

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_service:
        await z22.async_media_pause()
        mock_service.assert_called_once_with(
            "media_player", "media_pause", {"entity_id": "media_player.streamer"}
        )

    # Group member also mirrors leader's decoder
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.audio_zone_23")
    await z22.async_join_players(["media_player.audio_zone_23"])

    assert z23._effective_decoder == "media_player.streamer"
    assert z23.media_title == "Comfortably Numb"
    assert z23.state == MediaPlayerState.PLAYING


def test_get_group_members_none_runtime():
    """_get_group_members returns None when runtime is None."""
    from custom_components.myhome.media_player_group import _get_group_members
    assert _get_group_members(None, "media_player.any") is None


@pytest.mark.asyncio
async def test_async_will_remove_from_hass_cleans_groups(hass, mock_gateway):
    """Removing entity from hass cleans up groups in DecoderPool for both leaders and members."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {})
    runtime.decoder_pool = pool
    z1 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone1")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.zone2")
    z3 = _create_test_zone(hass, mock_gateway, runtime, "31", "media_player.zone3")

    await pool.add_group_member("media_player.zone1", "media_player.zone2")
    await pool.add_group_member("media_player.zone1", "media_player.zone3")

    # Member z3 removed (leaving z2)
    await z3.async_will_remove_from_hass()
    assert pool.get_members("media_player.zone1") == ["media_player.zone2"]

    # Member z2 removed (last member, so group deleted)
    await z2.async_will_remove_from_hass()
    assert pool.get_group_members("media_player.zone1") is None

    # Leader z1 removed when it was in group
    await pool.add_group_member("media_player.zone1", "media_player.zone2")
    await z1.async_will_remove_from_hass()
    assert pool.get_group_members("media_player.zone1") is None


@pytest.mark.asyncio
async def test_async_play_media_leader_with_existing_group_members(hass, mock_gateway):
    """async_play_media routes and powers on existing group members when leader starts new playback."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")

    z1 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone1")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.zone2")
    z2._attr_state = MediaPlayerState.OFF

    await pool.add_group_member("media_player.zone1", "media_player.zone2", environment="2")

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z1.async_play_media("music", "http://stream")

    assert z2._attr_state == MediaPlayerState.ON
    assert z2.state == MediaPlayerState.ON

    # Test member environment collision during play_media: member is dropped from group and its HA state updated
    _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone3")
    await pool.add_group_member("media_player.zone1", "media_player.zone3", environment="3")
    with patch.object(pool, "environment_owner", return_value="media_player.other"), \
         patch.object(pool, "get_assignment", return_value="media_player.other_decoder"):
        with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
            await z1.async_play_media("music", "http://stream")
    assert "media_player.zone3" not in pool.get_members("media_player.zone1")


@pytest.mark.asyncio
async def test_async_join_and_unjoin_edge_cases(hass, mock_gateway):
    """Test defensive guards in async_join_players and async_unjoin_player."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {})
    runtime.decoder_pool = pool
    z = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone1")

    # runtime is None
    with patch.object(MyHOMEMediaPlayer, "_runtime_data", new_callable=PropertyMock, return_value=None):
        await z.async_join_players(["media_player.zone2"])
        await z.async_unjoin_player()

    # pool is None
    with patch.object(z, "_get_pool", return_value=None):
        with pytest.raises(HomeAssistantError) as err:
            await z.async_join_players(["media_player.zone2"])
        assert err.value.translation_key == "grouping_unavailable"
        await z.async_unjoin_player()

    # new_members empty (only contains self)
    await z.async_join_players(["media_player.zone1"])
    assert pool.get_members("media_player.zone1") == []


def test_source_event_ignored_on_zone(hass, mock_gateway):
    """A source switching event (*16*3*10S##) is ignored and returns immediately (line 1359)."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    z = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone1")
    z._attr_state = MediaPlayerState.OFF

    event = MagicMock(spec=OWNSoundEvent)
    event.where = "101"
    event.is_source_event = True
    z.handle_event(event)

    assert z._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_async_join_passive_environment_busy_conflict(hass, mock_gateway):
    """Passive join raises HomeAssistantError if member environment is locked by another zone."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")

    # Another zone owns environment 2 on pool
    await pool.claim("media_player.other_zone", environment="2")

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone1")
    z1._attr_source = "Source 1"
    _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.zone2")

    with pytest.raises(HomeAssistantError) as exc_info:
        await z1.async_join_players(["media_player.zone2"])
    assert exc_info.value.translation_key == "environment_busy"


@pytest.mark.asyncio
async def test_async_join_member_stealing_from_other_group(hass, mock_gateway):
    """Joining a member already in a group cleans it from the old group."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {})
    runtime.decoder_pool = pool
    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone1")
    z1._attr_source = "Source 1"
    _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone2")
    z3 = _create_test_zone(hass, mock_gateway, runtime, "31", "media_player.zone3")
    z3._attr_source = "Source 2"

    await z1.async_join_players(["media_player.zone2"])
    assert pool.get_members("media_player.zone1") == ["media_player.zone2"]

    # z3 joins z2
    await z3.async_join_players(["media_player.zone2"])
    assert pool.get_members("media_player.zone1") == []
    assert pool.get_members("media_player.zone3") == ["media_player.zone2"]


@pytest.mark.asyncio
async def test_async_turn_off_member_and_leader_with_pool(hass, mock_gateway):
    """Turning off member removes it from group; turning off leader disbands members via pool."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone1")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone2")

    # Set up group with pool
    await pool.claim("media_player.zone1")
    await z1.async_join_players(["media_player.zone2"])
    z1._attr_state = MediaPlayerState.ON
    z2._attr_state = MediaPlayerState.ON

    # Member turns off: removes self from group & disbands empty group
    await z2.async_turn_off()
    assert pool.get_members("media_player.zone1") == []
    assert z1.group_members is None

    # Re-group
    await z1.async_join_players(["media_player.zone2"])
    z1._active_decoder = "media_player.streamer"
    z2._attr_state = MediaPlayerState.ON

    # Leader turns off: the group and decoder pass to the member, nothing stops
    mock_gateway.send.reset_mock()
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_service:
        await z1.async_turn_off()
        mock_service.assert_not_called()
    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == ["*16*13*11##"]
    assert pool.get_members("media_player.zone1") == []
    assert pool.get_assignment("media_player.zone2") == "media_player.streamer"
    assert z1._attr_state == MediaPlayerState.OFF
    assert z2._attr_state == MediaPlayerState.ON
    assert z2._active_decoder == "media_player.streamer"


@pytest.mark.asyncio
async def test_bus_off_event_on_leader_and_member_with_pool(hass, mock_gateway):
    """Bus OFF frame cleanly disbands leader group, stops decoder via media_stop, and removes member from group."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone1")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone2")
    z3 = _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone3")

    await pool.claim("media_player.zone1")
    z1._active_decoder = "media_player.streamer"
    await z1.async_join_players(["media_player.zone2", "media_player.zone3"])

    # The wall switch is pressed well after the join woke the room, not
    # inside the window where an OFF is taken for the wake sequence's echo.
    z2._wake_off_sent_at = None

    # Member z2 receives bus OFF event
    ev2 = MagicMock(spec=OWNSoundEvent)
    ev2.where = "22"
    ev2.is_source_event = False
    ev2.is_on = False
    ev2.is_off = True
    ev2.volume = None
    z2.handle_event(ev2)
    await asyncio.sleep(0)
    assert pool.get_members("media_player.zone1") == ["media_player.zone3"]

    # Leader z1 receives bus OFF event
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_service:
        ev1 = MagicMock(spec=OWNSoundEvent)
        ev1.where = "11"
        ev1.is_source_event = False
        ev1.is_on = False
        ev1.is_off = True
        ev1.volume = None
        z1.handle_event(ev1)
        await asyncio.sleep(0)
        # The leader going off at the wall hands the stream to z3: no stop
        mock_service.assert_not_called()
    assert pool.get_members("media_player.zone1") == []
    assert pool.get_assignment("media_player.zone3") == "media_player.streamer"
    assert z3._active_decoder == "media_player.streamer"
    assert z3._attr_state != MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_env_0_omits_grouping_feature_and_rejects_join(hass, mock_gateway):
    """Environment 0 (unroutable) omits GROUPING and rejects async_join_players."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {})
    runtime.decoder_pool = pool
    z0 = _create_test_zone(hass, mock_gateway, runtime, "01", "media_player.zone01")
    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")

    # Environment 0 omits GROUPING feature flag
    assert not (z0.supported_features & MediaPlayerEntityFeature.GROUPING)
    assert bool(z1.supported_features & MediaPlayerEntityFeature.GROUPING)

    # Leader in env 0 cannot join others
    with pytest.raises(HomeAssistantError) as exc:
        await z0.async_join_players(["media_player.zone11"])
    assert exc.value.translation_key == "routing_unsupported"

    # Member in env 0 cannot be joined
    with pytest.raises(HomeAssistantError) as exc:
        await z1.async_join_players(["media_player.zone01"])
    assert exc.value.translation_key == "routing_unsupported"


@pytest.mark.asyncio
async def test_async_join_rejects_foreign_entity(hass, mock_gateway):
    """async_join_players rejects foreign entities not in runtime.media_players."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {})
    runtime.decoder_pool = pool
    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")

    with pytest.raises(HomeAssistantError) as exc:
        await z1.async_join_players(["media_player.sonos_living_room"])
    assert exc.value.translation_key == "foreign_entity_not_supported"


@pytest.mark.asyncio
async def test_callee_as_leader_leaves_previous_group(hass, mock_gateway):
    """When a member calls async_join_players, it leaves its previous group first."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {})
    runtime.decoder_pool = pool
    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone33")

    # z1 groups with z2
    await z1.async_join_players(["media_player.zone22"])
    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]

    # z2 now calls async_join_players with z3 (becoming leader of its own group)
    await z2.async_join_players(["media_player.zone33"])
    assert pool.get_members("media_player.zone11") == []
    assert pool.get_members("media_player.zone22") == ["media_player.zone33"]


@pytest.mark.asyncio
async def test_member_holding_decoder_releases_when_joining_group(hass, mock_gateway):
    """A member holding an active decoder stops and releases it when joining a group."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer1": 1, "media_player.streamer2": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer1", "idle")
    hass.states.async_set("media_player.streamer2", "idle")

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")

    await pool.claim("media_player.zone11")
    z1._active_decoder = "media_player.streamer1"

    await pool.claim("media_player.zone22")
    z2._active_decoder = "media_player.streamer2"

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_service:
        await z1.async_join_players(["media_player.zone22"])
        mock_service.assert_called_with(
            "media_player", "media_stop", {"entity_id": "media_player.streamer2"}, blocking=True
        )

    assert z2._active_decoder is None
    assert pool.get_assignment("media_player.zone22") == "media_player.streamer1"


@pytest.mark.asyncio
async def test_bus_routing_different_source_drops_member_from_group(hass, mock_gateway):
    """When a member receives a matrix routing frame pointing to a different source, it drops from the group."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer1": 1})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z1._attr_source = "Radio"
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")

    # Case 1: leader has no active decoder, expected_source resolved via _attr_source (line 1413)
    await z1.async_join_players(["media_player.zone22"])
    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]

    event = MagicMock(spec=OWNSoundEvent)
    event.where = "122"  # 1 + env 2 + src 2
    event.is_source_event = False
    event.is_on = False
    event.is_off = False
    event.volume = None
    z2.handle_event(event)
    await asyncio.sleep(0)

    assert pool.get_members("media_player.zone11") == []
    assert z2.group_members is None

    # Case 2: leader has active decoder, expected_source resolved via decoder_source (line 1411)
    z1._active_decoder = "media_player.streamer1"
    await z1.async_join_players(["media_player.zone22"])
    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]

    z2.handle_event(event)
    await asyncio.sleep(0)

    assert pool.get_members("media_player.zone11") == []
    assert z2.group_members is None



@pytest.mark.asyncio
async def test_options_reload_cleans_orphaned_repair_issues(hass, mock_gateway):
    """build_pool removes orphaned incompatible decoder repair issues when decoder is removed."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.myhome.repairs import (
        ISSUE_INCOMPATIBLE_DECODER,
        async_create_incompatible_decoder_issue,
    )

    entry = MagicMock()
    entry.entry_id = "gw_clean"
    entry.options = {}  # Empty options — decoder was removed

    # Pre-create an issue for an old decoder
    async_create_incompatible_decoder_issue(hass, "gw_clean", "media_player.old_cxn", "cambridge_audio")
    issue_reg = ir.async_get(hass)
    assert (DOMAIN, f"{ISSUE_INCOMPATIBLE_DECODER}_gw_clean_media_player_old_cxn") in issue_reg.issues

    # Building pool clears the orphaned issue
    build_pool(hass, entry)
    assert (DOMAIN, f"{ISSUE_INCOMPATIBLE_DECODER}_gw_clean_media_player_old_cxn") not in issue_reg.issues


@pytest.mark.asyncio
async def test_error_handling_in_join_and_turn_off(hass, mock_gateway):
    """Test exception handling when stopping decoder or sending off frame."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")

    # Member z2 has active decoder, and stopping it raises an exception (lines 923-924)
    z2._active_decoder = "media_player.dec2"
    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=RuntimeError("stop failed")):
        await z1.async_join_players(["media_player.zone22"])
    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]
    assert z2._active_decoder is None

    # Leader z1 turns off, but member z2 gateway send raises an exception (lines 1064-1065)
    orig_send = mock_gateway.send

    async def selective_send(cmd):
        if "22" in str(cmd):
            raise RuntimeError("bus failed for member")
        return await orig_send(cmd)

    mock_gateway.send = AsyncMock(side_effect=selective_send)
    await z1.async_turn_off()
    assert z2.state == MediaPlayerState.OFF
    assert pool.get_members("media_player.zone11") == []


@pytest.mark.asyncio
async def test_join_players_is_additive_not_a_snapshot(hass, mock_gateway):
    """Joining a new member keeps every existing one — group_members means "add", not "replace".

    Reported live: adding a third room to an already-playing two-room group
    silently dropped the second room instead of ending up with three. Music
    Assistant's HA player only ever calls join with the newly added entities
    (verified against its source), never the full desired membership, and
    removes a room with a separate unjoin call — never a smaller
    group_members list. A snapshot interpretation of group_members breaks on
    exactly that call shape.
    """
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    z3 = _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone33")
    z1._attr_source = "Radio"

    with patch("asyncio.sleep", return_value=None):
        # Start a group with one member.
        await z1.async_join_players(["media_player.zone22"])
        assert pool.get_members("media_player.zone11") == ["media_player.zone22"]
        assert z2.state == MediaPlayerState.ON

        # Add a second: zone22 must stay, zone33 must be added — this is the
        # exact call Music Assistant makes and the exact case that broke.
        mock_gateway.send.reset_mock()
        await z1.async_join_players(["media_player.zone33"])
        assert pool.get_members("media_player.zone11") == ["media_player.zone22", "media_player.zone33"]
        assert z2.state == MediaPlayerState.ON
        assert z3.state == MediaPlayerState.ON
        assert "*16*13*22##" not in _sent(mock_gateway)  # zone22 never touched

        # Joining an already-present member again is a harmless no-op.
        await z1.async_join_players(["media_player.zone22"])
        assert pool.get_members("media_player.zone11") == ["media_player.zone22", "media_player.zone33"]

        # Naming only the leader adds nothing and drops nobody (unjoin is the
        # only way to shrink a group).
        await z1.async_join_players(["media_player.zone11"])
        assert pool.get_members("media_player.zone11") == ["media_player.zone22", "media_player.zone33"]
        assert z2.state == MediaPlayerState.ON
        assert z3.state == MediaPlayerState.ON


@pytest.mark.asyncio
async def test_member_transport_controls_split(hass, mock_gateway):
    """Member transport controls (pause/play/next/prev) are no-ops; stop leaves group and turns off amp."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")

    # Claim decoder for leader z1
    z1._active_decoder = "media_player.dec1"
    z1._attr_state = MediaPlayerState.ON

    with patch("asyncio.sleep", return_value=None):
        await z1.async_join_players(["media_player.zone22"])
    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]
    assert pool.get_leader("media_player.zone22") == "media_player.zone11"

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        # Non-stop transport controls on member should be ignored (no-op)
        await z2.async_media_pause()
        await z2.async_media_play()
        await z2.async_media_next_track()
        await z2.async_media_previous_track()
        mock_call.assert_not_called()

        # Stop on member leaves the group and turns off member room
        await z2.async_media_stop()
        assert z2.state == MediaPlayerState.OFF
        assert pool.get_members("media_player.zone11") == []
        assert pool.get_leader("media_player.zone22") is None
        # Leader remains playing and claims decoder
        assert z1._active_decoder == "media_player.dec1"


@pytest.mark.asyncio
async def test_leader_entity_removed_keeps_rooms_playing(hass, mock_gateway):
    """Removing an entity clears the group books but sends nothing to the bus.

    Removal happens on every reload, options change and entity_id rename;
    none of those is a request to silence the member rooms.
    """
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    z3 = _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone33")
    z1._attr_source = "Radio"

    with patch("asyncio.sleep", return_value=None):
        await z1.async_join_players(["media_player.zone22", "media_player.zone33"])
    assert z2.state == MediaPlayerState.ON

    # A member going away republishes the leader's shrunken group.
    z1.async_write_ha_state = MagicMock()
    await z3.async_will_remove_from_hass()
    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]
    z1.async_write_ha_state.assert_called()

    mock_gateway.send.reset_mock()
    z2.async_write_ha_state = MagicMock()
    await z1.async_will_remove_from_hass()
    mock_gateway.send.assert_not_called()
    assert z2.state == MediaPlayerState.ON
    assert pool.get_members("media_player.zone11") == []
    z2.async_write_ha_state.assert_called()


@pytest.mark.asyncio
async def test_dampen_leader_off_and_bus_off_recursion(hass, mock_gateway):
    """_turning_off flag dampens recursive task creation from bus OFF frames."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z1._turning_off = True

    # If _turning_off is already True, handle_event on is_off frame skips scheduling task
    with patch.object(hass, "async_create_task") as mock_task:
        off_event = MagicMock(spec=OWNSoundEvent)
        off_event.where = "11"
        off_event.is_off = True
        off_event.is_on = False
        off_event.is_source_event = False
        off_event.volume = None
        z1.handle_event(off_event)
        mock_task.assert_not_called()

    # Direct call to _async_handle_turn_off returns early if already turning off
    mock_gateway.send.reset_mock()
    await z1._async_handle_turn_off()
    mock_gateway.send.assert_not_called()


@pytest.mark.asyncio
async def test_join_wake_sequence_sends_off_then_on(hass, mock_gateway):
    """Joining a member sends the hardware-required OFF then ON wake sequence."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    z1._attr_source = "Radio"
    z2._attr_state = MediaPlayerState.OFF

    with patch("asyncio.sleep", return_value=None):
        await z1.async_join_players(["media_player.zone22"])

    sent_cmds = [str(call.args[0]) for call in mock_gateway.send.call_args_list if "22" in str(call.args[0])]
    assert "*16*13*22##" in sent_cmds
    assert "*16*3*22##" in sent_cmds
    off_idx = sent_cmds.index("*16*13*22##")
    on_idx = sent_cmds.index("*16*3*22##")
    assert off_idx < on_idx


@pytest.mark.asyncio
async def test_play_media_routes_and_wakes_passive_group_members(hass, mock_gateway):
    """Calling play_media on a leader that formed a passive group routes and wakes members."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    z1._options = lambda: {"source_1_name": "Streamer"}
    z2._options = lambda: {"source_1_name": "Streamer"}

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    with patch("asyncio.sleep", return_value=None):
        # Join passively (z1 has no active decoder or source yet)
        await z1.async_join_players(["media_player.zone22"])
        assert pool.get_members("media_player.zone11") == ["media_player.zone22"]

        # Now play_media is called on leader
        with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
            await z1.async_play_media("music", "http://stream.url")

    assert z1._active_decoder == "media_player.dec1"
    assert z2.state == MediaPlayerState.ON
    assert z2._attr_source == "Streamer"


def test_wall_panel_source_change_on_leader(hass, mock_gateway):
    """Source change on leader updates leader source label without crashing."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")

    # Routing event 112 -> environment 1 to source 2
    event = MagicMock(spec=OWNSoundEvent)
    event.where = "112"
    event.is_source_event = False
    event.is_on = False
    event.is_off = False
    event.volume = None
    z1.handle_event(event)
    assert z1._attr_source == "Cambridge"


def test_public_accessors_and_properties(hass, player):
    """Test active_decoder and where public properties."""
    player._where = "14"
    player._active_decoder = "media_player.custom_dec"
    assert player.where == "14"
    assert player.active_decoder == "media_player.custom_dec"




# ── Audit follow-up: bus echo, atomic joins, routing opt-in ───────────────────


def _echo_to_zones(mock_gateway, runtime):
    """Report amplifier ON/OFF commands back to their zone, as the event session does.

    The gateway puts every command it executes on the bus, so the OFF of the
    wake sequence reaches the zone that sent it (see the iMyHome captures in
    tests/golden/frames/who16_sound.yaml).
    """
    async def send(command):
        who, what, where = str(command).strip("*#").split("*")[:3]
        if who != "16" or what not in ("3", "13") or len(where) != 2:
            return
        for zone in list(runtime.media_players.values()):
            if zone._where == where:
                zone.handle_event(MagicMock(
                    spec=OWNSoundEvent, is_source_event=False, where=where,
                    is_on=what == "3", is_off=what == "13", volume=None,
                ))

    mock_gateway.send = AsyncMock(side_effect=send)


@pytest.mark.asyncio
async def test_join_survives_the_wake_sequence_echo(hass, mock_gateway):
    """A room that was off stays in the group after its own wake OFF comes back."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    z1._attr_source = "Radio"
    _echo_to_zones(mock_gateway, runtime)

    with patch("asyncio.sleep", return_value=None):
        await z1.async_join_players(["media_player.zone22"])
    await hass.async_block_till_done()

    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]
    assert z2.state == MediaPlayerState.ON


@pytest.mark.asyncio
async def test_play_media_from_an_off_leader_survives_the_echo(hass, mock_gateway):
    """The leader keeps its decoder and its members through its own wake OFF."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    _echo_to_zones(mock_gateway, runtime)

    with patch("asyncio.sleep", return_value=None):
        await z1.async_join_players(["media_player.zone22"])
        with patch(
            "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
        ) as service:
            await z1.async_play_media("music", "http://stream")
            await hass.async_block_till_done()

    assert [call.args[1] for call in service.call_args_list] == ["play_media"]
    assert z1._active_decoder == "media_player.dec1"
    assert pool.get_assignment("media_player.zone11") == "media_player.dec1"
    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]


@pytest.mark.asyncio
async def test_off_after_the_wake_window_still_turns_the_zone_off(hass, mock_gateway):
    """Only an OFF right after a wake is taken for its echo; a later one is real."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    runtime.decoder_pool = DecoderPool(hass, {})
    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    off = MagicMock(spec=OWNSoundEvent, is_source_event=False, where="11",
                    is_on=False, is_off=True, volume=None)

    with patch("asyncio.sleep", return_value=None):
        await z1.async_turn_on()
    z1._attr_state = MediaPlayerState.ON  # the ON the bus reports next
    assert z1._is_wake_echo()
    z1.handle_event(off)
    assert z1._attr_state == MediaPlayerState.ON

    with patch(
        "custom_components.myhome.media_player.time.monotonic",
        return_value=z1._wake_off_sent_at + 10,
    ):
        z1.handle_event(off)
    await hass.async_block_till_done()
    assert z1._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_refused_join_leaves_rooms_and_decoders_alone(hass, mock_gateway):
    """An environment conflict is found before any frame or decoder call goes out."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", "idle")
    hass.states.async_set("media_player.dec2", "idle")

    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    streaming = _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone33")
    _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.zone21")
    _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    leader._attr_source = "Radio"
    await pool.claim("media_player.zone21", environment="2")
    await pool.claim("media_player.zone33", environment="3")
    streaming._active_decoder = pool.get_assignment("media_player.zone33")

    mock_gateway.send.reset_mock()
    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ) as service, pytest.raises(HomeAssistantError) as err:
        # zone33 would give up its stream; zone22 collides with zone21.
        await leader.async_join_players(["media_player.zone33", "media_player.zone22"])

    assert err.value.translation_key == "environment_busy"
    mock_gateway.send.assert_not_called()
    service.assert_not_called()
    assert streaming._active_decoder == "media_player.dec2"
    assert pool.get_assignment("media_player.zone33") == "media_player.dec2"
    assert pool.get_members("media_player.zone11") == []


@pytest.mark.asyncio
async def test_join_turns_off_rooms_of_a_disbanded_group(hass, mock_gateway):
    """A joining zone's old group loses its stream, so its rooms are switched off."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", "idle")
    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    joiner = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    orphan = _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone33")
    leader._attr_source = "Radio"
    joiner._attr_source = "Radio"

    with patch("asyncio.sleep", return_value=None):
        await joiner.async_join_players(["media_player.zone33"])
        assert orphan.state == MediaPlayerState.ON
        with patch(
            "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
        ):
            await leader.async_join_players(["media_player.zone22"])

    assert orphan.state == MediaPlayerState.OFF
    assert "*16*13*33##" in _sent(mock_gateway)
    assert pool.get_group_members("media_player.zone33") is None


@pytest.mark.asyncio
async def test_join_stops_the_decoder_a_joining_zone_held(hass, mock_gateway):
    """A zone that streamed on its own gives its decoder back when it joins."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    runtime.decoder_pool = pool
    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    joiner = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    await pool.claim("media_player.zone22")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    joiner._active_decoder = "media_player.dec1"

    with patch("asyncio.sleep", return_value=None), patch(
        "homeassistant.core.ServiceRegistry.async_call",
        new_callable=AsyncMock,
        side_effect=HomeAssistantError("unreachable"),
    ) as service:
        await leader.async_join_players(["media_player.zone22"])

    assert [
        (c.args[0], c.args[1], c.args[2], c.kwargs) for c in service.call_args_list
    ] == [
        ("media_player", "media_stop", {"entity_id": "media_player.dec1"}, {"blocking": True}),
        ("media_player", "media_pause", {"entity_id": "media_player.dec1"}, {"blocking": True}),
    ]
    assert joiner._active_decoder is None
    assert pool.get_assignment("media_player.zone22") is None
    assert pool.get_members("media_player.zone11") == ["media_player.zone22"]


@pytest.mark.asyncio
async def test_join_without_routing_configured_only_wakes_members(hass, mock_gateway):
    """Until the matrix is described in the options, joins send no routing frames."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    runtime.decoder_pool = DecoderPool(hass, {})
    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    member = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    leader._options = lambda: {}
    leader._attr_source = "Source 1"

    mock_gateway.send.reset_mock()
    with patch("asyncio.sleep", return_value=None):
        await leader.async_join_players(["media_player.zone22"])

    assert _sent(mock_gateway) == ["*16*13*22##", "*16*3*22##"]
    assert member.state == MediaPlayerState.ON


@pytest.mark.asyncio
async def test_play_media_without_routing_configured_wakes_members(hass, mock_gateway):
    """Members are switched on for the stream, and left on the input they are on."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", "idle")
    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    member = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    leader._options = lambda: {}
    await pool.add_member("media_player.zone11", "media_player.zone22", environment="2")

    mock_gateway.send.reset_mock()
    with patch("asyncio.sleep", return_value=None), patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ):
        await leader.async_play_media("music", "http://stream")

    sent = _sent(mock_gateway)
    assert "*16*3*22##" in sent
    assert not any(frame.startswith("*16*3*12") for frame in sent)
    assert member.state == MediaPlayerState.ON


@pytest.mark.asyncio
async def test_member_on_another_input_does_not_mirror_the_group(hass, mock_gateway):
    """A member mirrors the leader's decoder only while it listens to that input."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING, {"media_title": "Song"})
    _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    member = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    await pool.claim("media_player.zone11")
    await pool.add_member("media_player.zone11", "media_player.zone22")
    member._attr_state = MediaPlayerState.ON

    member._attr_source = "Radio"  # source 1, where dec1 is wired
    assert member.state == MediaPlayerState.PLAYING
    assert member.media_title == "Song"

    member._attr_source = "Cambridge"  # source 2: the room hears something else
    assert member.state == MediaPlayerState.ON
    assert member.media_title is None

    # Joined without routing, before any routing frame: the input is unknown,
    # which is no evidence the room hears the group, so nothing is mirrored.
    member._attr_source = None
    assert member.state == MediaPlayerState.ON
    assert member.media_title is None


@pytest.mark.asyncio
async def test_play_media_passes_over_a_decoder_that_refuses_streams(hass, mock_gateway):
    """cambridge_audio is skipped for a stream URL but used for internet radio."""
    from homeassistant.helpers import entity_registry as er

    er.async_get(hass).async_get_or_create(
        "media_player", "cambridge_audio", "unique_cxn", suggested_object_id="cxn"
    )
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.cxn": 1, "media_player.dlna": 2},
        stream_incompatible={"media_player.cxn"},
    )
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.cxn", "idle")
    hass.states.async_set("media_player.dlna", "idle")
    z11 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")

    with patch("asyncio.sleep", return_value=None), patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ):
        await z11.async_play_media("music", "http://stream")
        await z22.async_play_media("internet_radio", "http://radio")

    assert z11._active_decoder == "media_player.dlna"
    assert z22._active_decoder == "media_player.cxn"


@pytest.mark.asyncio
async def test_play_media_on_a_member_republishes_its_old_leader(hass, mock_gateway):
    """A member that starts its own stream leaves the group, and the leader shows it."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", "idle")
    hass.states.async_set("media_player.dec2", "idle")
    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    member = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    await pool.claim("media_player.zone11")
    await pool.add_member("media_player.zone11", "media_player.zone22")
    leader.async_write_ha_state = MagicMock()

    with patch("asyncio.sleep", return_value=None), patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ):
        await member.async_play_media("music", "http://stream")

    assert pool.get_members("media_player.zone11") == []
    assert member._active_decoder == "media_player.dec2"
    leader.async_write_ha_state.assert_called()


# ── Audit round 4: failed claims, listeners follow the pool ──────────────────


@pytest.mark.asyncio
async def test_play_media_on_a_member_that_cannot_claim_stays_grouped(hass, mock_gateway):
    """All decoders busy: the member gets decoders_busy and is still in its group."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", "idle")
    _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    member = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    await pool.claim("media_player.zone11")
    await pool.add_member("media_player.zone11", "media_player.zone22")

    with pytest.raises(HomeAssistantError) as err:
        await member.async_play_media("music", "http://stream")

    assert err.value.translation_key == "decoders_busy"
    assert member.group_members == ["media_player.zone11", "media_player.zone22"]
    assert member._active_decoder is None


@pytest.mark.asyncio
async def test_failed_start_republishes_the_disbanded_group(hass, mock_gateway):
    """A leader whose decoder never wakes gives it back, and its members show that."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.OFF)
    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    member = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    await pool.add_member("media_player.zone11", "media_player.zone22")
    member.async_write_ha_state = MagicMock()

    with patch("asyncio.sleep", return_value=None), patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ), pytest.raises(HomeAssistantError) as err:
        await leader.async_play_media("music", "http://stream")

    assert err.value.translation_key == "decoder_wake_timeout"
    assert pool.get_assignment("media_player.zone11") is None
    assert member.group_members is None
    member.async_write_ha_state.assert_called()


@pytest.mark.asyncio
async def test_decoder_watch_reaches_the_zone_and_stops_on_remove(hass, player, mock_gateway):
    """The zone follows its decoder's state, and removing the entity ends the watch.

    Saving options reloads the entry, so a zone never has to swap its watch for
    a rebuilt pool: it is created against the pool it will use.
    """
    _set_pool(player, DecoderPool(hass, {}))
    await player.async_added_to_hass()
    assert player._unsub_decoders is None  # no decoder configured: nothing to watch
    player._untrack_decoders()

    _set_pool(player, DecoderPool(hass, {"media_player.new": 1}))
    player.async_write_ha_state = MagicMock()
    player.async_schedule_update_ha_state = MagicMock()
    await player.async_added_to_hass()
    assert player._unsub_decoders is not None

    player._active_decoder = "media_player.new"
    hass.states.async_set("media_player.new", MediaPlayerState.PLAYING, {"media_title": "Song"})
    await hass.async_block_till_done()
    player.async_schedule_update_ha_state.assert_called()

    for remove in player._on_remove or []:
        remove()
    assert player._unsub_decoders is None


@pytest.mark.asyncio
async def test_decoders_refusing_companion_coverage(hass, mock_gateway):
    """Test coverage for _decoders_refusing when a companion exists."""
    from custom_components.myhome.decoder_pool import DecoderPool
    from custom_components.myhome.media_player import MyHOMEMediaPlayer

    pool = DecoderPool(hass, {})
    pool._stream_incompatible = frozenset(["media_player.cambridge_cxn"])
    pool.companion_map["media_player.cambridge_cxn"] = "media_player.cambridge_dlna"

    p = MyHOMEMediaPlayer(
        hass=hass,
        name="Test",
        entity_name=None,
        device_id="22#16",
        who="16",
        where="22",
        manufacturer="BTicino",
        model="Audio System",
        gateway=mock_gateway,
    )
    # mock the runtime data so pool is found
    from custom_components.myhome.data import MyHOMERuntimeData
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    runtime.decoder_pool = pool
    p._companion_cache = {"media_player.cambridge_cxn": "media_player.cambridge_dlna"}
    p.hass = hass

    refusing = p._decoders_refusing(pool, "music")
    assert "media_player.cambridge_cxn" not in refusing


@pytest.mark.asyncio
async def test_auto_power_off_anti_hiss_on_decoder_states(hass, player, mock_gateway):
    """Test anti-hiss auto power-off when decoder stops, goes idle, or pauses."""
    from homeassistant.core import State

    player._active_decoder = "media_player.squeezelite_1"
    player._attr_state = MediaPlayerState.ON
    player.async_turn_off = AsyncMock()

    # 1. State change from unassigned decoder is ignored
    unassigned_event = MagicMock(
        data={
            "entity_id": "media_player.other_dec",
            "new_state": State("media_player.other_dec", "idle"),
        }
    )
    player._async_decoder_state_changed(unassigned_event)
    assert player._auto_off_unsub is None
    player.async_turn_off.assert_not_called()

    callbacks = []

    def mock_call_later(_hass, delay, action):
        callbacks.append((delay, action))
        return MagicMock()

    # 2. Decoder transitions to OFF: the same short timer as idle, so a
    #    decoder that reports "off" while reconnecting can come back first.
    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=mock_call_later):
        off_event = MagicMock(
            data={
                "entity_id": "media_player.squeezelite_1",
                "new_state": State("media_player.squeezelite_1", "off"),
            }
        )
        player._async_decoder_state_changed(off_event)
        assert [delay for delay, _ in callbacks] == [3.0]
        callbacks.pop()[1](None)
        await hass.async_block_till_done()
        player.async_turn_off.assert_called_once()
        player.async_turn_off.reset_mock()

    # 3. Decoder transitions to IDLE: schedules 3s timer
    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=mock_call_later):
        idle_event = MagicMock(
            data={
                "entity_id": "media_player.squeezelite_1",
                "new_state": State("media_player.squeezelite_1", "idle"),
            }
        )
        player._async_decoder_state_changed(idle_event)
        assert len(callbacks) == 1
        assert callbacks[0][0] == 3.0
        # Trigger timer callback
        callbacks[0][1](None)
        await hass.async_block_till_done()
        player.async_turn_off.assert_called_once()
        player.async_turn_off.reset_mock()

    # 4. Decoder transitions to PLAYING: cancels scheduled auto-off
    mock_unsub = MagicMock()
    player._auto_off_unsub = mock_unsub
    play_event = MagicMock(
        data={
            "entity_id": "media_player.squeezelite_1",
            "new_state": State("media_player.squeezelite_1", "playing"),
        }
    )
    player._async_decoder_state_changed(play_event)
    mock_unsub.assert_called_once()
    assert player._auto_off_unsub is None

    # 5. Decoder transitions to PAUSED: schedules 60s timer
    callbacks.clear()
    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=mock_call_later):
        paused_event = MagicMock(
            data={
                "entity_id": "media_player.squeezelite_1",
                "new_state": State("media_player.squeezelite_1", "paused"),
            }
        )
        player._async_decoder_state_changed(paused_event)
        assert len(callbacks) == 1
        assert callbacks[0][0] == 60.0
        # Trigger timer callback
        callbacks[0][1](None)
        await hass.async_block_till_done()
        player.async_turn_off.assert_called_once()


@pytest.mark.asyncio
async def test_async_media_play_wakes_zone_if_off(hass, player):
    """Test async_media_play wakes the zone when it is in OFF state."""
    player._active_decoder = "media_player.squeezelite_1"
    player._attr_state = MediaPlayerState.OFF
    player._async_wake_zone = AsyncMock()
    player._forward_to_decoder = AsyncMock()
    mock_unsub = MagicMock()
    player._auto_off_unsub = mock_unsub

    await player.async_media_play()

    mock_unsub.assert_called_once()
    assert player._auto_off_unsub is None
    player._async_wake_zone.assert_called_once()
    player._forward_to_decoder.assert_called_once_with("media_play")


@pytest.mark.asyncio
async def test_auto_off_unsub_cancelled_on_turn_on(hass, player, mock_gateway):
    """A pending auto-off timer is cancelled when the zone is explicitly turned on."""
    mock_unsub = MagicMock()
    player._auto_off_unsub = mock_unsub
    player._attr_state = MediaPlayerState.ON  # skip the wake sequence

    await player.async_turn_on()

    mock_unsub.assert_called_once()
    assert player._auto_off_unsub is None


@pytest.mark.asyncio
async def test_auto_off_unsub_cancelled_on_handle_turn_off(hass, player, mock_gateway):
    """A pending auto-off timer is cancelled by the coordinated turn-off sequence."""
    mock_unsub = MagicMock()
    player._auto_off_unsub = mock_unsub

    await player._async_handle_turn_off()

    mock_unsub.assert_called_once()
    assert player._auto_off_unsub is None


@pytest.mark.asyncio
async def test_auto_off_unsub_cancelled_on_will_remove_from_hass(hass, player, mock_gateway):
    """A pending auto-off timer is cancelled when the entity is removed from hass."""
    mock_unsub = MagicMock()
    player._auto_off_unsub = mock_unsub

    await player.async_will_remove_from_hass()

    mock_unsub.assert_called_once()
    assert player._auto_off_unsub is None


@pytest.mark.asyncio
async def test_auto_off_unsub_cancelled_on_play_media(hass, player, mock_gateway):
    """A pending auto-off timer is cancelled when new playback is requested."""
    mock_unsub = MagicMock()
    player._auto_off_unsub = mock_unsub
    _set_pool(player, None)  # short-circuit right after the cancellation

    await player.async_play_media("music", "http://stream.url")

    mock_unsub.assert_called_once()
    assert player._auto_off_unsub is None


@pytest.mark.asyncio
async def test_auto_power_off_cancels_pending_timer_on_off_transition(hass, player, mock_gateway):
    """A decoder going to OFF replaces a pending pause timer with the short one."""
    player._active_decoder = "media_player.squeezelite_1"
    player._attr_state = MediaPlayerState.ON
    player.async_turn_off = AsyncMock()
    mock_unsub = MagicMock()
    player._auto_off_unsub = mock_unsub
    player._auto_off_key = (60.0, "media_player.squeezelite_1")

    off_event = MagicMock(
        data={
            "entity_id": "media_player.squeezelite_1",
            "new_state": State("media_player.squeezelite_1", "off"),
        }
    )
    timers, patcher = _capture_timers()
    with patcher:
        player._async_decoder_state_changed(off_event)
        mock_unsub.assert_called_once()
        assert [delay for delay, _ in timers] == [3.0]
        timers[0][1](None)
    await hass.async_block_till_done()
    player.async_turn_off.assert_called_once()



# ── Group-leave grace period: a departing member keeps playing ──────────────
#
# Motivated by a captured trace (music-assistant.log, single-decoder install,
# decoder_1 on source 2, source_defaults routing every environment to it)
# where deselecting the current leader in the Music Assistant UI produced:
#
#   Transferring leadership of badkamer to audio_zone_23 (1 remaining member(s))
#   Calling set_members on native player badkamer with add=[], remove=['audio_zone_23']
#   Clearing active output protocol on badkamer
#   Setting active output protocol on Eetkamer to Native      (+2.0s)
#   Start Queue Flow stream for Queue Eetkamer                (+1.3s)
#
# Deselecting the leader itself is handled elsewhere: DecoderPool.transfer_leadership
# hands the decoder to the first remaining member atomically the moment the
# leader calls unjoin, with no timing window needed (see
# test_unjoin_player_leader_disbands). What still needs protecting is a plain
# member being dropped from its group without becoming the new leader in the
# same call — its own unjoin, or being left out of a join snapshot — since
# Music Assistant (and other players) may still remove a room from a group
# and only decide what to do with it a couple of seconds later. Turning the
# room off immediately in that window silences it and then wakes it again
# for no reason.


def _echo_to_zones(mock_gateway, runtime):
    """Report amplifier ON/OFF commands back to their zone, as the event session does.

    The gateway puts every command it executes on the bus, so the OFF of the
    wake sequence reaches the zone that sent it.
    """
    async def send(command):
        who, what, where = str(command).strip("*#").split("*")[:3]
        if who != "16" or what not in ("3", "13") or len(where) != 2:
            return
        for zone in list(runtime.media_players.values()):
            if zone._where == where:
                zone.handle_event(MagicMock(
                    spec=OWNSoundEvent, is_source_event=False, where=where,
                    is_on=what == "3", is_off=what == "13", volume=None,
                ))

    mock_gateway.send = AsyncMock(side_effect=send)


@pytest.mark.asyncio
async def test_member_departure_survives_the_wake_sequence_echo(hass, mock_gateway):
    """A member dropped from its group and reclaimed stays on through its own wake echo."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    member = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    _echo_to_zones(mock_gateway, runtime)

    with patch("asyncio.sleep", return_value=None), patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ):
        await leader.async_play_media("music", "http://stream")
        await leader.async_join_players(["media_player.zone22"])
        assert member.state == MediaPlayerState.ON

    mock_gateway.send.reset_mock()
    await member.async_unjoin_player()

    # The room must not go silent: no OFF frame yet, state still ON.
    # (No hass.async_block_till_done() here: it waits for every background
    # task, including the real 5s grace timer just scheduled, which would
    # defeat this very assertion.)
    assert "*16*13*22##" not in _sent(mock_gateway)
    assert member.state == MediaPlayerState.ON
    assert member._pending_off_task is not None
    assert pool.get_leader("media_player.zone22") is None

    # The old leader stops (releasing decoder_1), and play_media targets the
    # departed member shortly after — well within the grace window. Its
    # amplifier was never turned off, so the wake sequence is skipped.
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await leader.async_turn_off()
    assert pool.get_assignment("media_player.zone11") is None

    mock_gateway.send.reset_mock()
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await member.async_play_media("music", "http://stream.new")

    assert member._active_decoder == "media_player.dec1"
    assert member._pending_off_task is None
    assert "*16*13*22##" not in _sent(mock_gateway)
    assert "*16*3*22##" not in _sent(mock_gateway)


@pytest.mark.asyncio
async def test_group_departure_turns_off_after_the_grace_period(hass, mock_gateway):
    """A member that leaves and is never reused is still switched off — just later."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    member = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    await pool.add_member("media_player.zone11", "media_player.zone22")
    member._attr_state = MediaPlayerState.ON

    with patch(
        "custom_components.myhome.media_player_group._GROUP_LEAVE_GRACE", 0.01
    ):
        mock_gateway.send.reset_mock()
        await member.async_unjoin_player()
        assert "*16*13*22##" not in _sent(mock_gateway)

        await asyncio.sleep(0.05)
        await hass.async_block_till_done()

    assert "*16*13*22##" in _sent(mock_gateway)
    assert member._attr_state == MediaPlayerState.OFF
    assert member._pending_off_task is None


@pytest.mark.asyncio
async def test_join_does_not_drop_members_reaching_three(hass, mock_gateway):
    """A group already at two members accepts a third without dropping either.

    Same scenario reported live: badkamer (leader) + eetkamer already
    playing, adding keuken must end with all three grouped.
    """
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", "idle")
    leader = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    third = _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone33")
    leader._attr_source = "Radio"

    with patch("asyncio.sleep", return_value=None):
        await leader.async_join_players(["media_player.zone22"])
        await leader.async_join_players(["media_player.zone33"])

    assert pool.get_members("media_player.zone11") == ["media_player.zone22", "media_player.zone33"]
    assert third.state == MediaPlayerState.ON


@pytest.mark.asyncio
async def test_rejoining_during_the_grace_period_cancels_the_off(hass, mock_gateway):
    """A departing member that is immediately joined into a new group is not switched off."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec2", "idle")
    _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11")
    zone = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22")
    new_leader = _create_test_zone(hass, mock_gateway, runtime, "44", "media_player.zone44")
    await pool.add_member("media_player.zone11", "media_player.zone22")
    zone._attr_state = MediaPlayerState.ON
    new_leader._attr_source = "Cambridge"

    await zone.async_unjoin_player()
    assert zone._pending_off_task is not None

    with patch("asyncio.sleep", return_value=None):
        await new_leader.async_join_players(["media_player.zone22"])

    assert zone._pending_off_task is None
    assert pool.get_leader("media_player.zone22") == "media_player.zone44"


# ── Stray rooms: on, listening to a decoder, but holding no claim on it ─────
#
# Live trace (single decoder on source 2, every environment defaulting to it):
# Home Assistant restarted while an environment-2 amplifier was on. The group
# books came back empty, so Music Assistant showed badkamer alone in its group,
# yet the environment-2 room played badkamer's stream because an amplifier that
# is on simply plays what its environment is routed to. When the music stopped
# only badkamer went off (it owned the decoder), and the other room kept
# running: nothing owned it.


def _stray_setup(hass, mock_gateway, *, options=None):
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 2})
    runtime.decoder_pool = pool
    zone = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.zone23")
    if options:
        zone.platform.config_entry.options.update(options)
    zone._attr_state = MediaPlayerState.ON
    zone.async_turn_off = AsyncMock()
    return zone


def _dec_event(state):
    return MagicMock(
        data={
            "entity_id": "media_player.dec1",
            "new_state": State("media_player.dec1", state),
        }
    )


def _capture_timers():
    timers = []

    def call_later(_hass, delay, action):
        timers.append((delay, action))
        return MagicMock()

    # Setup arms the restore-confirm timer, the decoder layer the anti-hiss ones.
    class _Patcher:
        """Re-usable: a test may enter it more than once."""

        def __enter__(self):
            self._stack = contextlib.ExitStack()
            for module in ("media_player", "media_player_decoder"):
                self._stack.enter_context(
                    patch(f"custom_components.myhome.{module}.async_call_later", side_effect=call_later)
                )
            return self

        def __exit__(self, *exc):
            return self._stack.__exit__(*exc)

    return timers, _Patcher()


@pytest.mark.asyncio
async def test_stray_room_is_switched_off_when_its_decoder_goes_idle(hass, mock_gateway):
    """A room that is on, unclaimed, and routed to the decoder follows it off."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"  # source 2, reported on the bus
    assert zone._active_decoder is None

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("idle"))
        assert [delay for delay, _ in timers] == [3.0]
        timers[0][1](None)
    await hass.async_block_till_done()
    zone.async_turn_off.assert_called_once()

    zone.async_turn_off.reset_mock()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("off"))
        assert [delay for delay, _ in timers] == [3.0, 3.0]
        timers[1][1](None)
    await hass.async_block_till_done()
    zone.async_turn_off.assert_called_once()


@pytest.mark.asyncio
async def test_stray_room_falls_back_to_the_environment_default_source(hass, mock_gateway):
    """After a restart no routing was reported yet: the configured default stands in."""
    zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    zone._attr_source = None
    assert zone._stray_decoder() == "media_player.dec1"

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("off"))
        timers[0][1](None)
    await hass.async_block_till_done()
    zone.async_turn_off.assert_called_once()


@pytest.mark.asyncio
async def test_stray_room_is_left_alone_when_it_hears_no_decoder(hass, mock_gateway):
    """A room on the tuner input, an unknown input, or already off is never touched."""
    zone = _stray_setup(hass, mock_gateway)

    zone._attr_source = "Radio"  # source 1: nothing streams there
    assert zone._stray_decoder() is None
    zone._attr_source = None  # unknown, and no default configured
    assert zone._stray_decoder() is None

    zone._attr_source = "Cambridge"
    zone._attr_state = MediaPlayerState.OFF
    assert zone._stray_decoder() is None

    zone._async_decoder_state_changed(_dec_event("off"))
    await hass.async_block_till_done()
    zone.async_turn_off.assert_not_called()


@pytest.mark.asyncio
async def test_stray_room_keeps_playing_while_the_decoder_plays(hass, mock_gateway):
    """A playing decoder cancels a pending auto-off, stray or not."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"
    unsub = MagicMock()
    zone._auto_off_unsub = unsub

    zone._async_decoder_state_changed(_dec_event("playing"))

    unsub.assert_called_once()
    assert zone._auto_off_unsub is None
    zone.async_turn_off.assert_not_called()


@pytest.mark.asyncio
async def test_room_waiting_out_a_group_leave_grace_is_not_a_stray(hass, mock_gateway):
    """A dropped member has its own pending OFF, and may be reclaimed within it."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"
    zone._pending_off_task = MagicMock()

    assert zone._stray_decoder() is None
    zone._async_decoder_state_changed(_dec_event("off"))
    await hass.async_block_till_done()
    zone.async_turn_off.assert_not_called()
    zone._pending_off_task = None


def _on_report(zone):
    zone.handle_event(
        MagicMock(
            spec=OWNSoundEvent,
            is_source_event=False,
            where=zone._where,
            is_on=True,
            is_off=False,
            volume=None,
        )
    )


@pytest.mark.asyncio
async def test_room_found_on_at_startup_is_switched_off_when_the_decoder_is_idle(hass, mock_gateway):
    """Status hydration finds an amplifier on with nothing playing: no stop event will come."""
    zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    zone._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", "idle")

    timers, patcher = _capture_timers()
    with patcher:
        _on_report(zone)
        assert [delay for delay, _ in timers] == [3.0]
        timers[0][1](None)
        # Only the first report is a startup finding.
        zone._auto_off_unsub = None
        _on_report(zone)
        assert len(timers) == 1
    await hass.async_block_till_done()
    zone.async_turn_off.assert_called_once()


@pytest.mark.asyncio
async def test_room_found_on_at_startup_stays_on_while_the_decoder_plays(hass, mock_gateway):
    """A decoder that is playing (or not reporting yet) is no reason to switch a room off."""
    for decoder_state in ("playing", "buffering", "unavailable", "unknown"):
        zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
        zone._attr_state = MediaPlayerState.OFF
        hass.states.async_set("media_player.dec1", decoder_state)

        timers, patcher = _capture_timers()
        with patcher:
            _on_report(zone)
        await hass.async_block_till_done()
        assert timers == [], decoder_state
        zone.async_turn_off.assert_not_called()

    # No state at all for the decoder yet.
    hass.states.async_remove("media_player.dec1")
    zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    zone._attr_state = MediaPlayerState.OFF
    _on_report(zone)
    zone.async_turn_off.assert_not_called()


@pytest.mark.asyncio
async def test_room_found_on_before_its_decoder_reports_goes_off_once_the_decoder_is_idle(hass, mock_gateway):
    """Decoder not reporting at startup: its first real state (idle) still takes the room off."""
    zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    zone._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", "unknown")

    timers, patcher = _capture_timers()
    with patcher:
        _on_report(zone)
        assert timers == []
        zone._async_decoder_state_changed(
            MagicMock(
                data={
                    "entity_id": "media_player.dec1",
                    "old_state": State("media_player.dec1", "unknown"),
                    "new_state": State("media_player.dec1", "idle"),
                }
            )
        )
        assert [delay for delay, _ in timers] == [3.0]
        timers[0][1](None)
    await hass.async_block_till_done()
    zone.async_turn_off.assert_called_once()


@pytest.mark.asyncio
async def test_cancelling_the_auto_off_forgets_its_key_so_the_same_timer_can_be_rearmed(hass, mock_gateway):
    """A cancelled timer must not make an identical re-arm look like a running one."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"
    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("idle"))
        zone._cancel_auto_off()
        assert zone._auto_off_key is None
        zone._async_decoder_state_changed(_dec_event("idle"))
    assert len(timers) == 2
    assert zone._auto_off_unsub is not None


@pytest.mark.asyncio
async def test_joining_players_cancels_a_stray_room_timer_on_the_new_leader(hass, mock_gateway):
    """A room armed as stray that then leads a group must not be switched off by the old timer."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"
    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("idle"))
        assert zone._auto_off_unsub is not None
        # Refused early (no matrix routing address) — after the leader was put to work.
        zone._where = "0"
        with pytest.raises(HomeAssistantError):
            await zone.async_join_players(["media_player.other"])
    assert zone._auto_off_unsub is None


@pytest.mark.asyncio
async def test_turning_a_room_on_from_home_assistant_is_not_a_startup_finding(hass, mock_gateway):
    """The ON echo of our own wake sequence must not arm the auto-off."""
    zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    zone._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", "idle")
    _echo_to_zones(mock_gateway, zone._runtime_data)

    timers, patcher = _capture_timers()
    with patcher, patch("asyncio.sleep", return_value=None):
        await zone.async_turn_on()

    assert zone._attr_state == MediaPlayerState.ON
    assert timers == []


@pytest.mark.asyncio
async def test_stray_room_ignores_attribute_only_updates_of_an_idle_decoder(hass, mock_gateway):
    """Spotify Connect straight to the decoder: an idle decoder's volume change is not a stop."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"
    same_state = MagicMock(
        data={
            "entity_id": "media_player.dec1",
            "old_state": State("media_player.dec1", "idle", {"volume_level": 0.2}),
            "new_state": State("media_player.dec1", "idle", {"volume_level": 0.3}),
        }
    )

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(same_state)
        assert timers == []

        # The same decoder really stopping is still followed, by a room ...
        stop = MagicMock(
            data={
                "entity_id": "media_player.dec1",
                "old_state": State("media_player.dec1", "playing"),
                "new_state": State("media_player.dec1", "idle"),
            }
        )
        zone._async_decoder_state_changed(stop)
        assert [delay for delay, _ in timers] == [3.0]
        zone._auto_off_unsub = None

        # ... and a pause is followed after a minute, not at once.
        pause = MagicMock(
            data={
                "entity_id": "media_player.dec1",
                "old_state": State("media_player.dec1", "playing"),
                "new_state": State("media_player.dec1", "paused"),
            }
        )
        zone._async_decoder_state_changed(pause)
        assert [delay for delay, _ in timers] == [3.0, 60.0]
    zone.async_turn_off.assert_not_called()


# ── Stray rooms: audit follow-ups ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_zone_asks_the_bus_for_its_own_status_when_added(hass, mock_gateway):
    """Profiles without the collective WHO=16 query (MH200) would leave every room 'off'."""
    zone = _stray_setup(hass, mock_gateway)
    mock_gateway.profile_supports_who = MagicMock(return_value=False)
    mock_gateway.send_status_request.reset_mock()

    await zone.async_added_to_hass()

    mock_gateway.profile_supports_who.assert_called_once_with(16)
    mock_gateway.send_status_request.assert_called_once()
    assert str(mock_gateway.send_status_request.call_args.args[0]) == "*#16*23*5##"


@pytest.mark.asyncio
async def test_zone_leaves_its_status_to_the_collective_sweep_when_there_is_one(hass, mock_gateway):
    """Gateways that send *#16*0*5## at startup get one frame, not one per zone."""
    zone = _stray_setup(hass, mock_gateway)
    mock_gateway.profile_supports_who = MagicMock(return_value=True)
    mock_gateway.send_status_request.reset_mock()

    await zone.async_added_to_hass()

    mock_gateway.send_status_request.assert_not_called()


@pytest.mark.asyncio
async def test_decoder_reporting_late_is_followed_by_its_state_change(hass, mock_gateway):
    """The status reply can beat the decoder's first state: unavailable -> idle still arms it."""
    zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    zone._attr_state = MediaPlayerState.OFF
    _on_report(zone)  # no decoder state yet: nothing to decide

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(
            MagicMock(
                data={
                    "entity_id": "media_player.dec1",
                    "old_state": State("media_player.dec1", "unavailable"),
                    "new_state": State("media_player.dec1", "idle"),
                }
            )
        )
    assert [delay for delay, _ in timers] == [3.0]


@pytest.mark.asyncio
async def test_pending_auto_off_is_dropped_when_the_room_moves_to_another_input(hass, mock_gateway):
    """A pause starts a 60 s timer; switching the room to the tuner meanwhile cancels its effect."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("paused"))
        assert [delay for delay, _ in timers] == [60.0]
        zone._attr_source = "Radio"  # a wall panel routed the room to source 1
        timers[0][1](None)
    await hass.async_block_till_done()
    zone.async_turn_off.assert_not_called()


@pytest.mark.asyncio
async def test_pending_auto_off_is_cancelled_when_the_room_joins_a_group(hass, mock_gateway):
    """Waking a room (join, play_media, turn_on) drops an auto-off timer from before."""
    zone = _stray_setup(hass, mock_gateway)
    unsub = MagicMock()
    zone._auto_off_unsub = unsub

    with patch("asyncio.sleep", return_value=None):
        await zone._async_wake_zone()

    unsub.assert_called_once()
    assert zone._auto_off_unsub is None


@pytest.mark.asyncio
async def test_startup_check_treats_a_playing_companion_as_playing(hass, mock_gateway):
    """Cambridge playing Spotify Connect natively: hardware entity playing, DLNA companion idle."""
    zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    zone._attr_state = MediaPlayerState.OFF
    zone._companion_cache = {"media_player.dec1": "media_player.dec1_dlna"}
    hass.states.async_set("media_player.dec1", "playing")
    hass.states.async_set("media_player.dec1_dlna", "idle")

    timers, patcher = _capture_timers()
    with patcher:
        _on_report(zone)
    assert timers == []

    # Both quiet: paused outranks idle, so the longer timer wins.
    zone._status_seen = False
    hass.states.async_set("media_player.dec1", "idle")
    hass.states.async_set("media_player.dec1_dlna", "paused")
    with patcher:
        _on_report(zone)
    assert [delay for delay, _ in timers] == [60.0]


@pytest.mark.asyncio
async def test_group_member_is_left_to_its_leader(hass, mock_gateway):
    """A member goes off with its leader; it does not run a timer of its own."""
    zone = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    pool = zone._get_pool()
    leader = _create_test_zone(hass, mock_gateway, zone._runtime_data, "36", "media_player.zone36")
    await pool.claim(leader.entity_id)
    await pool.add_member(leader.entity_id, zone.entity_id)
    assert zone._stray_decoder() is None

    zone._async_decoder_state_changed(_dec_event("off"))
    await hass.async_block_till_done()
    zone.async_turn_off.assert_not_called()


@pytest.mark.asyncio
async def test_auto_off_is_not_armed_twice_or_for_a_room_already_off(hass, mock_gateway):
    """One timer per room; nothing is armed for a room that is off or turning off."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("idle"))
        zone._async_decoder_state_changed(_dec_event("idle"))  # already pending
        assert len(timers) == 1

        zone._auto_off_unsub = None
        zone._turning_off = True
        zone._arm_auto_off(3.0, "media_player.dec1")
        zone._turning_off = False
        zone._attr_state = MediaPlayerState.OFF
        zone._arm_auto_off(3.0, "media_player.dec1")
        assert len(timers) == 1


@pytest.mark.asyncio
async def test_auto_off_timer_does_nothing_if_the_room_went_off_meanwhile(hass, mock_gateway):
    """A room switched off (or switching off) while the timer runs is not switched off again."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("idle"))
        zone._attr_state = MediaPlayerState.OFF
        timers[0][1](None)

        zone._attr_state = MediaPlayerState.ON
        zone._async_decoder_state_changed(_dec_event("idle"))
        zone._turning_off = True
        timers[1][1](None)
        zone._turning_off = False
    await hass.async_block_till_done()
    zone.async_turn_off.assert_not_called()



@pytest.mark.asyncio
async def test_stray_timer_does_not_switch_off_a_room_that_got_its_own_decoder(hass, mock_gateway):
    """Armed as a stray of dec1; the room claims dec2 meanwhile: the old timer is void."""
    zone = _stray_setup(hass, mock_gateway)
    zone._get_pool()._decoder_map["media_player.dec2"] = 1
    zone._attr_source = "Cambridge"

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("idle"))
        zone._active_decoder = "media_player.dec2"  # claimed without a wake
        timers[0][1](None)
    await hass.async_block_till_done()
    zone.async_turn_off.assert_not_called()


@pytest.mark.asyncio
async def test_auto_off_timer_is_replaced_when_the_decoder_or_delay_changes(hass, mock_gateway):
    """Idle A, then moved to idle B, re-arms for B; paused/idle swaps re-arm; the same pair is kept."""
    zone = _stray_setup(hass, mock_gateway)
    zone._get_pool()._decoder_map["media_player.dec2"] = 1
    zone._attr_source = "Cambridge"

    timers, patcher = _capture_timers()
    with patcher:
        zone._arm_auto_off(3.0, "media_player.dec1")
        first = zone._auto_off_unsub
        zone._arm_auto_off(3.0, "media_player.dec1")  # same pair: kept
        assert zone._auto_off_unsub is first
        assert len(timers) == 1

        zone._attr_source = "Radio"  # a wall panel moved the room to dec2's input
        zone._arm_auto_off(3.0, "media_player.dec2")
        first.assert_called_once()  # the dec1 timer is cancelled
        assert len(timers) == 2

        zone._arm_auto_off(60.0, "media_player.dec2")  # idle -> paused
        zone._arm_auto_off(3.0, "media_player.dec2")  # paused -> idle
        assert [delay for delay, _ in timers] == [3.0, 3.0, 60.0, 3.0]

        timers[-1][1](None)
    await hass.async_block_till_done()
    zone.async_turn_off.assert_called_once()


@pytest.mark.asyncio
async def test_buffering_counts_as_playing(hass, mock_gateway):
    """A track change or Spotify Connect handshake passes through buffering: keep the room on."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("idle"))
        pending = zone._auto_off_unsub
        zone._async_decoder_state_changed(_dec_event("buffering"))
    pending.assert_called_once()
    assert zone._auto_off_unsub is None

    # The owner path follows the same rule.
    zone._active_decoder = "media_player.dec1"
    with patcher:
        zone._async_decoder_state_changed(_dec_event("idle"))
        pending = zone._auto_off_unsub
        zone._async_decoder_state_changed(_dec_event("buffering"))
    pending.assert_called_once()
    zone.async_turn_off.assert_not_called()


@pytest.mark.asyncio
async def test_unavailable_or_unknown_decoder_arms_nothing(hass, mock_gateway):
    """A decoder integration reloading says nothing about playback."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_source = "Cambridge"

    timers, patcher = _capture_timers()
    with patcher:
        zone._async_decoder_state_changed(_dec_event("unavailable"))
        zone._async_decoder_state_changed(_dec_event("unknown"))
    assert timers == []


@pytest.mark.asyncio
async def test_setup_restores_the_books_and_drops_zones_the_bus_never_reports(
    hass, hass_storage, mock_config_entry, mock_gateway
):
    """Groups come back after a restart; a zone that never reports is dropped after the window."""
    key = "myhome.decoder_pool.test_entry_id"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {
            "assignments": {"media_player.squeezelite_1": "media_player.ghost"},
            "groups": {"media_player.ghost": ["media_player.ghost_member"]},
            "environments": {"media_player.ghost": "2"},
        },
    }
    hass.data = {DOMAIN: {mock_config_entry.data[CONF_MAC]: {CONF_ENTITY: mock_gateway}}}

    timers, patcher = _capture_timers()
    with patch("homeassistant.helpers.entity_registry.async_get"), patch(
        "homeassistant.helpers.entity_registry.async_entries_for_config_entry", return_value=[]
    ), patcher:
        attach_runtime(hass, mock_config_entry)
        await async_setup_entry(hass, mock_config_entry, MagicMock())

    pool = mock_config_entry.runtime_data.decoder_pool
    assert pool.get_assignment("media_player.ghost") == "media_player.squeezelite_1"
    assert pool.get_members("media_player.ghost") == ["media_player.ghost_member"]
    assert [delay for delay, _ in timers] == [120.0]

    timers[0][1](None)
    await hass.async_block_till_done()
    assert pool.get_assignment("media_player.ghost") is None
    assert pool.get_members("media_player.ghost") == []


@pytest.mark.asyncio
async def test_setup_drops_restored_zones_that_are_no_longer_registered(
    hass, hass_storage, mock_config_entry, mock_gateway
):
    """A zone renamed while Home Assistant was down does not hold its decoder for the confirm window."""
    key = "myhome.decoder_pool.test_entry_id"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {
            "assignments": {"media_player.squeezelite_1": "media_player.old_name"},
            "environments": {"media_player.old_name": "2"},
        },
    }
    hass.data = {DOMAIN: {mock_config_entry.data[CONF_MAC]: {CONF_ENTITY: mock_gateway}}}

    timers, patcher = _capture_timers()
    with patch("homeassistant.helpers.entity_registry.async_get") as get_registry, patch(
        "homeassistant.helpers.entity_registry.async_entries_for_config_entry", return_value=[]
    ), patcher:
        get_registry.return_value.async_get.return_value = None
        attach_runtime(hass, mock_config_entry)
        await async_setup_entry(hass, mock_config_entry, MagicMock())

    pool = mock_config_entry.runtime_data.decoder_pool
    assert pool.get_assignment("media_player.old_name") is None
    assert not pool.has_unconfirmed
    assert timers == []  # nothing left to wait for


@pytest.mark.asyncio
async def test_restored_owner_takes_its_claim_back_when_its_amplifier_reports(hass, mock_gateway):
    """The room was playing before the restart; the decoder still plays: nothing to switch off."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_state = MediaPlayerState.OFF
    pool = zone._get_pool()
    pool.restore({"assignments": {"media_player.dec1": "media_player.zone23"}})
    hass.states.async_set("media_player.dec1", "playing")

    timers, patcher = _capture_timers()
    with patcher:
        _on_report(zone)

    assert zone._active_decoder == "media_player.dec1"
    assert not pool.has_unconfirmed  # the bus vouched for it
    assert timers == []


@pytest.mark.asyncio
async def test_restored_group_is_visible_to_music_assistant_on_leader_and_member(hass, mock_gateway):
    """group_members is pool-backed: the state written after each ON report carries the restored group."""
    leader = _stray_setup(hass, mock_gateway)
    leader._attr_state = MediaPlayerState.OFF
    pool = leader._get_pool()
    runtime = leader._runtime_data
    member = _create_test_zone(hass, mock_gateway, runtime, "24", "media_player.zone24")
    member._attr_state = MediaPlayerState.OFF
    pool.restore(
        {
            "assignments": {"media_player.dec1": "media_player.zone23"},
            "groups": {"media_player.zone23": ["media_player.zone24"]},
        }
    )
    hass.states.async_set("media_player.dec1", "playing")
    expected = ["media_player.zone23", "media_player.zone24"]

    for zone in (leader, member):
        zone._publish_state = MagicMock()
        _on_report(zone)
        zone._publish_state.assert_called_once()
        assert zone.group_members == expected

    assert leader._active_decoder == "media_player.dec1"
    assert not pool.has_unconfirmed


@pytest.mark.asyncio
async def test_restored_owner_follows_an_idle_decoder_off(hass, mock_gateway):
    """The music stopped while Home Assistant was down: the room owning it goes off, not just strays."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_state = MediaPlayerState.OFF
    zone._get_pool().restore({"assignments": {"media_player.dec1": "media_player.zone23"}})
    hass.states.async_set("media_player.dec1", "idle")

    timers, patcher = _capture_timers()
    with patcher:
        _on_report(zone)
        assert [delay for delay, _ in timers] == [3.0]
        timers[0][1](None)
    await hass.async_block_till_done()
    zone.async_turn_off.assert_called_once()


@pytest.mark.asyncio
async def test_restored_zone_found_off_gives_up_its_books(hass, mock_gateway):
    """A stale claim for an amplifier that is off is released by the zone's own turn-off."""
    zone = _stray_setup(hass, mock_gateway)
    zone.async_schedule_update_ha_state = MagicMock()
    pool = zone._get_pool()
    pool.restore({"assignments": {"media_player.dec1": "media_player.zone23"}})
    hass.states.async_set("media_player.dec1", "playing")
    hass.services.async_register("media_player", "media_stop", AsyncMock())

    zone.handle_event(
        MagicMock(spec=OWNSoundEvent, is_source_event=False, where="23", is_on=False, is_off=True, volume=None)
    )
    await hass.async_block_till_done()

    assert not pool.has_unconfirmed
    assert pool.get_assignment("media_player.zone23") is None


@pytest.mark.asyncio
async def test_group_leave_off_is_the_full_turn_off(hass, mock_gateway):
    """After the grace period the room is switched off and cleaned up, not just sent an OFF frame."""
    zone = _stray_setup(hass, mock_gateway)
    zone._attr_state = MediaPlayerState.ON
    zone._async_handle_turn_off = AsyncMock()
    zone.async_write_ha_state = MagicMock()

    with patch("custom_components.myhome.media_player.asyncio.sleep", new=AsyncMock()):
        await zone._async_delayed_off()

    zone._async_handle_turn_off.assert_awaited_once_with(from_bus=False)
    assert zone._pending_off_task is None


@pytest.mark.asyncio
async def test_group_leave_off_skips_the_frame_for_a_room_that_is_already_off(hass, mock_gateway):
    """A parked room leaving a group is cleaned up without a second OFF frame; a room mid-wake still gets one."""
    zone = _stray_setup(hass, mock_gateway)
    zone._async_handle_turn_off = AsyncMock()
    zone.async_write_ha_state = MagicMock()

    with patch("custom_components.myhome.media_player.asyncio.sleep", new=AsyncMock()):
        zone._attr_state = MediaPlayerState.OFF
        await zone._async_delayed_off()
        zone._async_handle_turn_off.assert_awaited_once_with(from_bus=True)

        zone._async_handle_turn_off.reset_mock()
        zone._wake_pending = True  # its amplifier is about to come on
        await zone._async_delayed_off()
        zone._async_handle_turn_off.assert_awaited_once_with(from_bus=False)


# -- Tests: anti-hiss switch-off that keeps the group ----------------------------


async def _leader_with_member(hass, mock_gateway):
    """Zone 23 leads media_player.zone36 on dec1 (both amplifiers on)."""
    leader = _stray_setup(hass, mock_gateway, options={CONF_SOURCE_DEFAULTS: {"2": 2}})
    member = _create_test_zone(hass, mock_gateway, leader._runtime_data, "36", "media_player.zone36")
    member._attr_state = MediaPlayerState.ON
    pool = leader._get_pool()
    hass.states.async_set("media_player.dec1", "idle")
    await pool.claim(leader.entity_id)
    await pool.add_member(leader.entity_id, member.entity_id)
    leader._active_decoder = "media_player.dec1"
    return leader, member, pool


def _off_frame():
    return MagicMock(where="36", is_source_event=False, is_on=False, is_off=True, volume=None)


@pytest.mark.asyncio
async def test_auto_off_of_a_leader_switches_the_amplifiers_off_but_keeps_the_group(hass, mock_gateway):
    """Hiss protection silences the rooms; the group Music Assistant built stays."""
    leader, member, pool = await _leader_with_member(hass, mock_gateway)

    timers, patcher = _capture_timers()
    with patcher:
        leader._arm_auto_off(60.0, "media_player.dec1")
        timers[0][1](None)
    await hass.async_block_till_done()

    leader.async_turn_off.assert_not_called()
    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert "*16*13*23##" in sent and "*16*13*36##" in sent
    assert leader._attr_state == member._attr_state == MediaPlayerState.OFF
    assert pool.get_members(leader.entity_id) == [member.entity_id]
    assert pool.owned_decoder(leader.entity_id) == "media_player.dec1"
    assert leader.group_members == [leader.entity_id, member.entity_id]


@pytest.mark.asyncio
async def test_the_off_echo_of_a_parked_member_does_not_take_it_out_of_the_group(hass, mock_gateway):
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    timers, patcher = _capture_timers()
    with patcher:
        leader._arm_auto_off(60.0, "media_player.dec1")
        timers[0][1](None)
    await hass.async_block_till_done()

    member.handle_event(_off_frame())
    await hass.async_block_till_done()

    assert pool.get_leader(member.entity_id) == leader.entity_id


@pytest.mark.asyncio
async def test_resuming_a_parked_leader_wakes_the_whole_group(hass, mock_gateway):
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    timers, patcher = _capture_timers()
    with patcher:
        leader._arm_auto_off(60.0, "media_player.dec1")
        timers[0][1](None)
    await hass.async_block_till_done()
    mock_gateway.send.reset_mock()

    leader._forward_to_decoder = AsyncMock()
    with patch("asyncio.sleep", return_value=None):
        await leader.async_media_play()

    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert "*16*3*23##" in sent and "*16*3*36##" in sent
    assert not leader._parked and not member._parked
    leader._forward_to_decoder.assert_awaited_once_with("media_play")


@pytest.mark.asyncio
async def test_resuming_a_parked_group_starts_the_stream_before_the_members_wake(hass, mock_gateway):
    """Only the leader's frames are in front of the stream; the members follow next to it."""
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    await leader._async_park_group()
    mock_gateway.send.reset_mock()

    async def _slow_send(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(0)  # the real command worker waits for the gateway's ACK

    mock_gateway.send.side_effect = _slow_send
    seen_at_play: list[str] = []

    async def _play(service: str) -> None:
        seen_at_play.extend(str(call.args[0]) for call in mock_gateway.send.call_args_list)

    leader._forward_to_decoder = _play
    await leader.async_media_play()

    assert "*16*3*23##" in seen_at_play
    assert "*16*3*36##" not in seen_at_play
    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert "*16*3*36##" in sent
    assert not leader._parked and not member._parked
    assert not member._wake_pending


@pytest.mark.asyncio
async def test_a_failed_resume_of_a_parked_group_stops_the_members_wake(hass, mock_gateway):
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    await leader._async_park_group()
    mock_gateway.send.reset_mock()

    async def _slow_send(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(0)

    mock_gateway.send.side_effect = _slow_send
    leader._forward_to_decoder = AsyncMock(side_effect=HomeAssistantError("no stream"))

    with pytest.raises(HomeAssistantError):
        await leader.async_media_play()
    await hass.async_block_till_done()

    assert not member._wake_pending
    assert not leader._wake_pending


@pytest.mark.asyncio
async def test_resuming_a_parked_leader_without_members_has_nothing_left_to_wake(hass, mock_gateway):
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    await pool.remove_group_member(member.entity_id)
    leader._parked = True
    leader._forward_to_decoder = AsyncMock()

    await leader.async_media_play()

    assert not leader._parked
    leader._forward_to_decoder.assert_awaited_once_with("media_play")


@pytest.mark.asyncio
async def test_switching_a_parked_leader_off_yourself_disbands_the_group(hass, mock_gateway):
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    leader.async_turn_off = MyHOMEMediaPlayer.async_turn_off.__get__(leader)
    timers, patcher = _capture_timers()
    with patcher:
        leader._arm_auto_off(60.0, "media_player.dec1")
        timers[0][1](None)
    await hass.async_block_till_done()

    await leader.async_turn_off()

    assert pool.get_members(leader.entity_id) == []
    assert not leader._parked


@pytest.mark.asyncio
async def test_parked_rooms_do_not_report_off_so_music_assistant_keeps_the_group(hass, mock_gateway):
    """Found live: an "off" leader made Music Assistant dissolve the group 6 ms after the park."""
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    hass.states.async_set("media_player.dec1", "paused")
    timers, patcher = _capture_timers()
    with patcher:
        leader._arm_auto_off(60.0, "media_player.dec1")
        timers[0][1](None)
    await hass.async_block_till_done()

    assert leader.state == MediaPlayerState.PAUSED
    assert member.state == MediaPlayerState.PAUSED
    hass.states.async_set("media_player.dec1", "idle")
    assert leader.state == MediaPlayerState.IDLE

    # a real turn-off (or a wall-panel OFF) is off again
    leader.async_turn_off = MyHOMEMediaPlayer.async_turn_off.__get__(leader)
    await leader.async_turn_off()
    assert leader.state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_another_room_playing_takes_the_decoder_and_dissolves_the_parked_group(hass, mock_gateway):
    """Found live: a parked group on zone 17+18 reported idle and blocked zone 36 from claiming the decoder."""
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    other = _create_test_zone(hass, mock_gateway, leader._runtime_data, "21", "media_player.zone21")
    hass.states.async_set("media_player.dec1", "off")

    timers, patcher = _capture_timers()
    with patcher:
        leader._arm_auto_off(60.0, "media_player.dec1")
        timers[0][1](None)
    await hass.async_block_till_done()

    # Record parked leader and member states in hass.states as HA does in production
    hass.states.async_set(leader.entity_id, leader.state)
    hass.states.async_set(member.entity_id, member.state)
    assert leader.state == MediaPlayerState.IDLE
    assert member.state == MediaPlayerState.IDLE
    assert leader._parked and member._parked

    async def _fake_service(domain, service, data, blocking=False):
        if service == "turn_on":
            hass.states.async_set(data["entity_id"], "idle")
        elif service == "play_media":
            hass.states.async_set(data["entity_id"], "playing")

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service):
        await other.async_play_media("music", "http://stream/1.flac")

    # The other room claimed the decoder, and the parked group was dissolved and unparked
    assert other._active_decoder == "media_player.dec1"
    assert pool.owned_decoder(other.entity_id) == "media_player.dec1"
    assert pool.owned_decoder(leader.entity_id) is None
    assert pool.get_members(leader.entity_id) == []
    assert leader._active_decoder is None
    assert not leader._parked and not member._parked
    assert leader.state == MediaPlayerState.OFF
    assert member.state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_members_of_a_parked_group_say_on_before_their_slow_wake_frames_go_out(hass, mock_gateway):
    """Music Assistant dropped a member that still reported paused when the leader came on."""
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    timers, patcher = _capture_timers()
    with patcher:
        leader._arm_auto_off(60.0, "media_player.dec1")
        timers[0][1](None)
    await hass.async_block_till_done()
    assert member.state == MediaPlayerState.IDLE

    leader._begin_wake_of_parked_group(pool)
    assert leader.state == MediaPlayerState.ON
    assert member.state == MediaPlayerState.ON
    assert member._parked  # the amplifier is still off: the wake frames follow

    mock_gateway.send.reset_mock()
    with patch("asyncio.sleep", return_value=None):
        await member._async_wake_zone()
    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert sent == ["*16*13*36##", "*16*3*36##"]
    assert not member._parked and not member._wake_pending
    assert member.state == MediaPlayerState.ON


@pytest.mark.asyncio
async def test_turn_on_of_a_parked_leader_wakes_the_whole_group(hass, mock_gateway):
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    await leader._async_park_group()
    mock_gateway.send.reset_mock()

    with patch("asyncio.sleep", return_value=None):
        await leader.async_turn_on()

    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert "*16*3*23##" in sent and "*16*3*36##" in sent
    assert not leader._parked and not member._parked


@pytest.mark.asyncio
async def test_parking_without_a_pool_or_while_turning_off_does_nothing(hass, mock_gateway):
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    mock_gateway.send.reset_mock()

    leader._turning_off = True
    await leader._async_park_group()
    leader._turning_off = False
    leader._runtime_data.decoder_pool = None
    await leader._async_park_group()

    mock_gateway.send.assert_not_called()
    assert not leader._parked


@pytest.mark.asyncio
async def test_a_gateway_error_while_parking_does_not_keep_the_other_rooms_on(hass, mock_gateway):
    leader, member, pool = await _leader_with_member(hass, mock_gateway)
    mock_gateway.send.side_effect = [RuntimeError("gateway busy"), None]

    await leader._async_park_group()

    assert leader._parked and member._parked
    assert leader._attr_state == member._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_unparking_without_a_pool_just_wakes_the_zone(hass, mock_gateway):
    leader, _member, _pool = await _leader_with_member(hass, mock_gateway)
    leader._parked = True
    leader._runtime_data.decoder_pool = None
    mock_gateway.send.reset_mock()

    with patch("asyncio.sleep", return_value=None):
        await leader._async_unpark_group()

    sent = [str(call.args[0]) for call in mock_gateway.send.call_args_list]
    assert sent == ["*16*13*23##", "*16*3*23##"]


async def _leader_with_members(hass, mock_gateway, count):
    """Return (runtime, pool, zones) with zone1 leading ``count`` playing members."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 1})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")
    zones = [
        _create_test_zone(hass, mock_gateway, runtime, str(11 * (i + 1)), f"media_player.zone{i + 1}")
        for i in range(count + 1)
    ]
    await pool.claim("media_player.zone1")
    zones[0]._active_decoder = "media_player.streamer"
    await zones[0].async_join_players([f"media_player.zone{i + 2}" for i in range(count)])
    for zone in zones:
        zone._attr_state = MediaPlayerState.ON
        zone._wake_off_sent_at = None
    return runtime, pool, zones


@pytest.mark.asyncio
async def test_leader_off_with_two_members_puts_only_its_own_frame_on_the_wire(hass, mock_gateway):
    """Leader OFF hands on to the first member; the middle room and the decoder are left alone."""
    _runtime, pool, (z1, z2, z3) = await _leader_with_members(hass, mock_gateway, 2)
    mock_gateway.send.reset_mock()

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_service:
        await z1.async_turn_off()
        mock_service.assert_not_called()

    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == ["*16*13*11##"]
    assert pool.get_members("media_player.zone2") == ["media_player.zone3"]
    assert z2._active_decoder == "media_player.streamer"
    assert z3._attr_state == MediaPlayerState.ON
    assert z1._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_last_room_off_still_stops_and_releases_the_decoder(hass, mock_gateway):
    """After the hand-over the new leader has no members: its OFF ends the stream."""
    _runtime, pool, (z1, z2) = await _leader_with_members(hass, mock_gateway, 1)
    await z1.async_turn_off()

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_service:
        await z2.async_turn_off()
        mock_service.assert_called_with(
            "media_player", "media_stop", {"entity_id": "media_player.streamer"}, blocking=True
        )
    assert pool.get_assignment("media_player.zone2") is None
    assert z2._active_decoder is None


@pytest.mark.asyncio
async def test_bus_off_of_the_leader_sends_no_second_frame(hass, mock_gateway):
    """A wall-panel OFF already is the frame on the wire: the hand-over must not repeat it."""
    _runtime, pool, (z1, z2) = await _leader_with_members(hass, mock_gateway, 1)
    mock_gateway.send.reset_mock()

    await z1._async_handle_turn_off(from_bus=True)

    assert mock_gateway.send.call_count == 0
    assert pool.get_assignment("media_player.zone2") == "media_player.streamer"
    assert z1._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_parked_leader_off_disbands_the_group(hass, mock_gateway):
    """A parked group is silent already; turning its leader off dissolves it instead of handing it on."""
    _runtime, pool, (z1, z2) = await _leader_with_members(hass, mock_gateway, 1)
    z1._parked = True
    z2._parked = True

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z1.async_turn_off()

    assert pool.get_members("media_player.zone1") == []
    assert pool.get_assignment("media_player.zone2") is None
    assert z2._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_hand_over_that_finds_the_group_already_moved_changes_nothing(hass, mock_gateway):
    """A second OFF that loses the race must not blank the decoder of the room that took over."""
    _runtime, pool, (z1, z2) = await _leader_with_members(hass, mock_gateway, 1)
    z2._active_decoder = "media_player.streamer"
    await z1.async_turn_off()
    z1._attr_state = MediaPlayerState.ON
    z1._active_decoder = "media_player.streamer"
    mock_gateway.send.reset_mock()

    with patch.object(pool, "transfer_leadership", AsyncMock(return_value=None)):
        await z1._async_hand_over_leadership(pool, ["media_player.zone2"])

    assert mock_gateway.send.call_count == 0
    assert z1._active_decoder == "media_player.streamer"
    assert z1._turning_off is False


@pytest.mark.asyncio
async def test_hand_over_ignores_a_second_off_while_the_first_is_handing_over(hass, mock_gateway):
    """HA's turn_off and the bus echo can overlap: the second one must not start another hand-over."""
    _runtime, pool, (z1, z2) = await _leader_with_members(hass, mock_gateway, 1)
    z1._turning_off = True
    mock_gateway.send.reset_mock()

    with patch.object(pool, "transfer_leadership", AsyncMock()) as transfer:
        await z1._async_hand_over_leadership(pool, ["media_player.zone2"])

    transfer.assert_not_called()
    assert mock_gateway.send.call_count == 0


@pytest.mark.asyncio
async def test_parked_leader_off_still_disbands_when_a_member_frame_fails(hass, mock_gateway):
    """A member that does not take its OFF frame must not keep the group from being released."""
    _runtime, pool, (z1, z2) = await _leader_with_members(hass, mock_gateway, 1)
    z1._parked = True
    z2._parked = True
    mock_gateway.send.side_effect = [None, OSError("bus down")]

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z1.async_turn_off()

    assert pool.get_members("media_player.zone1") == []
    assert z2._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_layer_hooks_are_owned_by_the_layer_above_and_fail_clearly_without_it(player):
    """The hooks a lower layer calls are declared on ZoneBase and overridden further up.

    Calling one on a layer that does not own it raises NotImplementedError rather
    than an AttributeError, and the real entity never falls back to the base stub.
    """
    from custom_components.myhome.media_player_zone import ZoneBase

    hooks = (
        "_async_park_group",
        "_async_wake_zone",
        "_async_handle_turn_off",
        "_async_auto_join_active_stream",
    )
    for name in hooks:
        assert getattr(MyHOMEMediaPlayer, name) is not getattr(ZoneBase, name), name

    with pytest.raises(NotImplementedError):
        await ZoneBase._async_park_group(player)
    with pytest.raises(NotImplementedError):
        await ZoneBase._async_wake_zone(player)
    with pytest.raises(NotImplementedError):
        await ZoneBase._async_handle_turn_off(player)
    with pytest.raises(NotImplementedError):
        await ZoneBase._async_auto_join_active_stream(player)


# ── Automatic streaming group synchronization tests ──────────────────────────


async def _setup_streaming_environment(hass, mock_gateway, options=None):
    """Set up a streaming group environment with a leader on Source 2 and a member in Env 3."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.IDLE)

    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"3": 2},
    }
    if options:
        base_options.update(options)

    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    leader._options = lambda: dict(base_options)
    leader._gateway_handler.config_entry.options = dict(base_options)
    leader._attr_state = MediaPlayerState.ON
    leader._attr_source = "Cambridge"
    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)

    zone36 = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.audio_zone_36")
    zone36._options = lambda: dict(base_options)
    zone36._gateway_handler.config_entry.options = dict(base_options)
    zone36._mark_status_seen()  # initial startup sweep already confirmed zone36 OFF
    zone36._track_decoders()

    return runtime, pool, leader, zone36


@pytest.mark.asyncio
async def test_wall_button_power_on_auto_joins_active_streaming_group(hass, mock_gateway):
    """Scenario 1: Living room streaming on Source 2. Zone 36 sends power ON and auto-joins."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)
    assert zone36.state == MediaPlayerState.OFF

    msg = OWNSoundEvent.parse("*16*3*36##")
    zone36.handle_event(msg)
    await hass.async_block_till_done()

    assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]
    assert zone36.group_members == ["media_player.living_room", "media_player.audio_zone_36"]
    assert zone36.state == MediaPlayerState.PLAYING
    assert zone36._attr_source == "Cambridge"


@pytest.mark.asyncio
async def test_volume_status_report_when_off_updates_level_without_waking(hass, mock_gateway):
    """Scenario 2: Zone 36 initially OFF receives Dimension 1 volume report, updates volume without waking or joining."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)
    assert zone36.state == MediaPlayerState.OFF

    msg = OWNSoundEvent.parse("*#16*36*1*20##")
    zone36.handle_event(msg)
    await hass.async_block_till_done()

    assert zone36._attr_state == MediaPlayerState.OFF
    assert zone36.volume_level == pytest.approx(20 / 31.0)
    assert pool.get_leader("media_player.audio_zone_36") is None
    assert leader.group_members is None
    assert zone36.state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_wall_button_relative_volume_step_powers_on_and_auto_joins(hass, mock_gateway):
    """Scenario 3: Zone 36 initially OFF receives relative volume step (1001), wakes to ON and auto-joins."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)
    assert zone36.state == MediaPlayerState.OFF

    msg = OWNSoundEvent.parse("*16*1001*36##")
    zone36.handle_event(msg)
    await hass.async_block_till_done()

    assert zone36._attr_state == MediaPlayerState.ON
    assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]
    assert zone36.state == MediaPlayerState.PLAYING


@pytest.mark.asyncio
async def test_wall_button_on_tuner_source_does_not_auto_join(hass, mock_gateway):
    """Scenario 4: Zone 36 routed to Tuner (Source 1) powers ON but does not join streaming group."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(
        hass,
        mock_gateway,
        options={
            CONF_SOURCE_DEFAULTS: {"3": 1},
            CONF_SOURCE_TUNER.format(1): True,
        },
    )
    zone36._attr_source = "Radio"
    assert zone36.state == MediaPlayerState.OFF

    msg = OWNSoundEvent.parse("*16*3*36##")
    zone36.handle_event(msg)
    await hass.async_block_till_done()

    assert zone36._attr_state == MediaPlayerState.ON
    assert leader.group_members is None
    assert pool.get_leader("media_player.audio_zone_36") is None


@pytest.mark.asyncio
async def test_wall_panel_source_switch_leaves_and_rejoins_streaming_group(hass, mock_gateway):
    """Scenario 5: Zone 36 switches to Tuner (*16*3*131##) -> drops; switches back (*16*3*132##) -> rejoins."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)

    # First, turn on zone36 so it auto-joins source 2 group
    zone36.handle_event(OWNSoundEvent.parse("*16*3*36##"))
    await hass.async_block_till_done()
    assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]

    # Wall panel switches environment 3 to Tuner (Source 1): *16*3*131##
    zone36.handle_event(OWNSoundEvent.parse("*16*3*131##"))
    await hass.async_block_till_done()

    assert pool.get_leader("media_player.audio_zone_36") is None
    assert leader.group_members is None
    assert zone36._attr_source == "Radio"

    # Wall panel switches environment 3 back to Streamer (Source 2): *16*3*132##
    zone36.handle_event(OWNSoundEvent.parse("*16*3*132##"))
    await hass.async_block_till_done()

    assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]
    assert zone36._attr_source == "Cambridge"
    assert zone36.state == MediaPlayerState.PLAYING


@pytest.mark.asyncio
async def test_wall_button_power_off_leaves_group_cleanly(hass, mock_gateway):
    """Scenario 6: Zone 36 sends *16*13*36## -> leaves group without interrupting leader."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)

    zone36.handle_event(OWNSoundEvent.parse("*16*3*36##"))
    await hass.async_block_till_done()
    assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]

    off_msg = OWNSoundEvent.parse("*16*13*36##")
    zone36.handle_event(off_msg)
    await hass.async_block_till_done()

    assert zone36.state == MediaPlayerState.OFF
    assert pool.get_leader("media_player.audio_zone_36") is None
    assert leader.group_members is None
    assert leader.state == MediaPlayerState.PLAYING
    assert leader._active_decoder == "media_player.streamer"


@pytest.mark.asyncio
async def test_delayed_stream_start_auto_joins_pre_activated_zone(hass, mock_gateway):
    """Scenario 7: Zone 36 turned ON while decoder is IDLE; when decoder transitions to PLAYING, Zone 36 auto-joins."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.IDLE)

    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"3": 2},
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))
    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    leader._options = lambda: dict(base_options)
    leader._gateway_handler.config_entry.options = dict(base_options)
    leader._attr_state = MediaPlayerState.ON
    leader._attr_source = "Cambridge"
    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"

    zone36 = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.audio_zone_36")
    zone36._options = lambda: dict(base_options)
    zone36._gateway_handler.config_entry.options = dict(base_options)
    zone36._mark_status_seen()
    zone36._track_decoders()

    zone36.handle_event(OWNSoundEvent.parse("*16*3*36##"))
    await hass.async_block_till_done()

    assert pool.get_leader("media_player.audio_zone_36") is None
    assert leader.group_members is None

    old_state = hass.states.get("media_player.streamer")
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)
    new_state = hass.states.get("media_player.streamer")

    event = Event(
        "state_changed",
        EventStateChangedData(
            entity_id="media_player.streamer",
            old_state=old_state,
            new_state=new_state,
        ),
    )
    zone36._async_decoder_state_changed(event)
    await hass.async_block_till_done()

    assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]
    assert zone36.state == MediaPlayerState.PLAYING


@pytest.mark.asyncio
async def test_auto_join_disabled_via_options(hass, mock_gateway):
    """Scenario 8: When CONF_AUTO_JOIN_STREAMING is False, Zone 36 powers ON without auto-joining."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(
        hass, mock_gateway, options={CONF_AUTO_JOIN_STREAMING: False}
    )
    assert zone36.state == MediaPlayerState.OFF

    msg = OWNSoundEvent.parse("*16*3*36##")
    zone36.handle_event(msg)
    await hass.async_block_till_done()

    assert zone36._attr_state == MediaPlayerState.ON
    assert pool.get_leader("media_player.audio_zone_36") is None
    assert leader.group_members is None


@pytest.mark.asyncio
async def test_volume_change_while_already_playing_does_not_retrigger_auto_join(hass, mock_gateway):
    """Volume update while already in group updates volume without redundant auto-join."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)

    # First join the group
    zone36.handle_event(OWNSoundEvent.parse("*16*3*36##"))
    await hass.async_block_till_done()
    assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]

    with patch.object(zone36, "_async_auto_join_active_stream", wraps=zone36._async_auto_join_active_stream) as mock_auto_join:
        # Volume change event arrives on the bus while playing
        zone36.handle_event(OWNSoundEvent.parse("*#16*36*1*25##"))
        await hass.async_block_till_done()

        # Volume updated
        assert zone36.volume_level == pytest.approx(25 / 31.0)
        # Auto-join was NOT called because zone is already ON
        mock_auto_join.assert_not_called()
        assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]


@pytest.mark.asyncio
async def test_volume_down_when_off_does_not_wake_or_join(hass, mock_gateway):
    """Relative volume down (1101) when amplifier is OFF must not wake zone or join group."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)
    assert zone36.state == MediaPlayerState.OFF

    msg = OWNSoundEvent.parse("*16*1101*36##")
    zone36.handle_event(msg)
    await hass.async_block_till_done()

    assert zone36.state == MediaPlayerState.OFF
    assert pool.get_leader("media_player.audio_zone_36") is None
    assert leader.group_members is None


@pytest.mark.asyncio
async def test_volume_zero_when_off_does_not_wake_or_join(hass, mock_gateway):
    """Volume 0 report when amplifier is OFF must not wake zone or join group."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)
    assert zone36.state == MediaPlayerState.OFF

    msg = OWNSoundEvent.parse("*#16*36*1*0##")
    zone36.handle_event(msg)
    await hass.async_block_till_done()

    assert zone36.state == MediaPlayerState.OFF
    assert pool.get_leader("media_player.audio_zone_36") is None
    assert leader.group_members is None


@pytest.mark.asyncio
async def test_rapid_volume_up_burst_is_safe(hass, mock_gateway):
    """Rapid volume up frames sent in quick succession cleanly wake and join without error."""
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)
    assert zone36.state == MediaPlayerState.OFF

    # Simulate burst of 3 volume-up frames arriving before loop iteration completes
    zone36.handle_event(OWNSoundEvent.parse("*16*1001*36##"))
    zone36.handle_event(OWNSoundEvent.parse("*16*1001*36##"))
    zone36.handle_event(OWNSoundEvent.parse("*16*1001*36##"))
    await hass.async_block_till_done()

    assert zone36._attr_state == MediaPlayerState.ON
    assert leader.group_members == ["media_player.living_room", "media_player.audio_zone_36"]
    assert zone36.state == MediaPlayerState.PLAYING


@pytest.mark.asyncio
async def test_effective_decoder_with_default_source_fallback(hass, mock_gateway):
    """_effective_decoder resolves assigned decoder via _default_source when _attr_source is None."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)

    base_options = {
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"3": 2},
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    leader._options = lambda: dict(base_options)
    leader._gateway_handler.config_entry.options = dict(base_options)
    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"

    zone36 = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.audio_zone_36")
    zone36._options = lambda: dict(base_options)
    zone36._gateway_handler.config_entry.options = dict(base_options)

    # Add zone36 as member in pool
    await pool.add_member("media_player.living_room", "media_player.audio_zone_36", "3")
    # Simulate post-restart: _attr_source is None
    zone36._attr_source = None
    zone36._attr_state = MediaPlayerState.ON

    # _effective_decoder must find the decoder via default source fallback
    assert zone36._effective_decoder == "media_player.streamer"
    assert zone36.state == MediaPlayerState.PLAYING


@pytest.mark.asyncio
async def test_member_source_switch_to_tuner_only_switches_that_room_and_keeps_group(hass, mock_gateway):
    """When a member switches to Tuner, only that room drops from the group; leader and other members stay playing."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)

    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_TUNER.format(1): True,
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    mem1 = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")
    mem2 = _create_test_zone(hass, mock_gateway, runtime, "41", "media_player.kitchen")

    for z in (leader, mem1, mem2):
        z._options = lambda: dict(base_options)
        z._gateway_handler.config_entry.options = dict(base_options)
        z._attr_state = MediaPlayerState.ON
        z._attr_source = "Cambridge"

    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"
    await leader.async_join_players(["media_player.badkamer", "media_player.kitchen"])

    assert leader.group_members == [
        "media_player.living_room",
        "media_player.badkamer",
        "media_player.kitchen",
    ]

    # Badkamer (env 3) switches source on wall switch to Source 1 (Tuner) -> *16*3*131##
    mem1.handle_event(OWNSoundEvent.parse("*16*3*131##"))
    await hass.async_block_till_done()

    # Badkamer dropped from group, stayed ON on Radio
    assert pool.get_leader("media_player.badkamer") is None
    assert mem1.group_members is None
    assert mem1._attr_source == "Radio"
    assert mem1.state == MediaPlayerState.ON

    # Leader and Kitchen stay grouped on Cambridge and playing
    assert leader.group_members == ["media_player.living_room", "media_player.kitchen"]
    assert leader.state == MediaPlayerState.PLAYING
    assert mem2.state == MediaPlayerState.PLAYING


@pytest.mark.asyncio
async def test_leader_source_switch_to_tuner_transfers_leadership_and_leaves_group(hass, mock_gateway):
    """When a leader switches to Tuner, leadership is transferred to the next member and remaining members keep playing."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")

    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_TUNER.format(1): True,
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    mem1 = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")
    mem2 = _create_test_zone(hass, mock_gateway, runtime, "41", "media_player.kitchen")

    for z in (leader, mem1, mem2):
        z._options = lambda: dict(base_options)
        z._gateway_handler.config_entry.options = dict(base_options)
        z._attr_state = MediaPlayerState.ON
        z._attr_source = "Cambridge"

    await pool.claim("media_player.living_room", preferred_source=2)
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)
    leader._active_decoder = "media_player.streamer"
    await leader.async_join_players(["media_player.badkamer", "media_player.kitchen"])

    # Living room (env 2) switches source on wall switch to Source 1 (Tuner) -> *16*3*121##
    leader.handle_event(OWNSoundEvent.parse("*16*3*121##"))
    await hass.async_block_till_done()

    # Living room handed over group, stayed ON on Radio, no decoder
    assert leader._active_decoder is None
    assert leader.group_members is None
    assert leader._attr_source == "Radio"
    assert leader.state == MediaPlayerState.ON

    # Badkamer is the new leader, holds the decoder, kitchen is still member
    assert mem1._active_decoder == "media_player.streamer"
    assert mem1.group_members == ["media_player.badkamer", "media_player.kitchen"]
    assert mem1.state == MediaPlayerState.PLAYING
    assert mem2.state == MediaPlayerState.PLAYING


@pytest.mark.asyncio
async def test_leader_source_switch_with_same_environment_member(hass, mock_gateway):
    """When leader switches source, members in the same environment also switch to Tuner; other envs transfer leadership."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")

    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_TUNER.format(1): True,
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    lr_front = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_front")
    lr_rear = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.living_rear")
    kitchen = _create_test_zone(hass, mock_gateway, runtime, "41", "media_player.kitchen")

    for z in (lr_front, lr_rear, kitchen):
        z._options = lambda: dict(base_options)
        z._gateway_handler.config_entry.options = dict(base_options)
        z._attr_state = MediaPlayerState.ON
        z._attr_source = "Cambridge"

    await pool.claim("media_player.living_front", preferred_source=2)
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)
    lr_front._active_decoder = "media_player.streamer"
    await lr_front.async_join_players(["media_player.living_rear", "media_player.kitchen"])

    # Environment 2 routes to Source 1 (Tuner) -> *16*3*121##
    lr_front.handle_event(OWNSoundEvent.parse("*16*3*121##"))
    lr_rear.handle_event(OWNSoundEvent.parse("*16*3*121##"))
    await hass.async_block_till_done()

    # Both living room zones are now ON on Radio, not grouped
    assert lr_front.group_members is None
    assert lr_front._attr_source == "Radio"
    assert lr_front._active_decoder is None
    assert lr_front.state == MediaPlayerState.ON

    assert lr_rear.group_members is None
    assert lr_rear._attr_source == "Radio"
    assert lr_rear.state == MediaPlayerState.ON

    # Kitchen (env 4) took over leadership of the streamer
    assert kitchen._active_decoder == "media_player.streamer"
    assert kitchen.state == MediaPlayerState.PLAYING


@pytest.mark.asyncio
async def test_solo_leader_source_switch_releases_and_stops_decoder(hass, mock_gateway):
    """When a solo playing zone switches to Tuner, decoder is stopped and released; zone stays ON on Tuner."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)

    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_TUNER.format(1): True,
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    leader._options = lambda: dict(base_options)
    leader._gateway_handler.config_entry.options = dict(base_options)
    leader._attr_state = MediaPlayerState.ON
    leader._attr_source = "Cambridge"

    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_service:
        leader.handle_event(OWNSoundEvent.parse("*16*3*121##"))
        await hass.async_block_till_done()
        mock_service.assert_called_with(
            "media_player", "media_stop", {"entity_id": "media_player.streamer"}, blocking=True
        )

    assert leader._active_decoder is None
    assert pool.get_assignment("media_player.living_room") is None
    assert leader._attr_source == "Radio"
    assert leader.state == MediaPlayerState.ON


@pytest.mark.asyncio
async def test_handle_event_invalid_what_string(hass, mock_gateway):
    """Event with non-numeric what string is handled gracefully without exception."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    zone._attr_state = MediaPlayerState.OFF

    mock_msg = MagicMock()
    mock_msg.where = "21"
    mock_msg.is_source_event = False
    mock_msg.is_off = False
    mock_msg.is_on = False
    mock_msg.volume = None
    mock_msg.what = "not_a_number"
    mock_msg._what = "not_a_number"

    zone.handle_event(mock_msg)
    assert zone.state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_leader_source_change_fallback_to_previous_source(hass, mock_gateway):
    """When leader has no active decoder in pool, expected source falls back to previous source."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool

    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_TUNER.format(1): True,
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    mem = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")

    for z in (leader, mem):
        z._options = lambda: dict(base_options)
        z._gateway_handler.config_entry.options = dict(base_options)
        z._attr_state = MediaPlayerState.ON
        z._attr_source = "Cambridge"

    await pool.claim("media_player.living_room", preferred_source=2)
    await leader.async_join_players(["media_player.badkamer"])

    # Simulate active decoder being None or not in pool.decoder_source map
    leader._active_decoder = None
    with patch.object(pool, "owned_decoder", return_value=None):
        leader.handle_event(OWNSoundEvent.parse("*16*3*121##"))
        await hass.async_block_till_done()

    assert leader._attr_source == "Radio"
    assert leader.group_members is None


@pytest.mark.asyncio
async def test_solo_leader_source_switch_handles_stop_errors_and_separate_proxy(hass, mock_gateway):
    """Solo leader source change handles exceptions from media_stop and stops companion proxy target."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool

    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_TUNER.format(1): True,
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    leader._options = lambda: dict(base_options)
    leader._gateway_handler.config_entry.options = dict(base_options)
    leader._attr_state = MediaPlayerState.ON
    leader._attr_source = "Cambridge"

    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"

    # Streaming target returns separate proxy player, and media_stop raises on both
    with (
        patch.object(leader, "_streaming_target", return_value="media_player.proxy_companion"),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=Exception("stop error")),
    ):
        leader.handle_event(OWNSoundEvent.parse("*16*3*121##"))
        await hass.async_block_till_done()

    assert leader._active_decoder is None
    assert pool.get_assignment("media_player.living_room") is None
    assert leader._attr_source == "Radio"


@pytest.mark.asyncio
async def test_auto_join_reentrancy_and_guards(hass, mock_gateway):
    """Test re-entrancy guard, state guards, and missing source in _async_auto_join_active_stream."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool

    zone = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")

    # 1. Re-entrancy guard: if _auto_joining is True, early return
    zone._auto_joining = True
    await zone._async_auto_join_active_stream()
    assert zone._auto_joining is True
    zone._auto_joining = False

    # 2. State guards: not ON
    zone._attr_state = MediaPlayerState.OFF
    await zone._async_auto_join_active_stream()
    assert zone.group_members is None

    # 3. Source is None and _default_source is None
    zone._attr_state = MediaPlayerState.ON
    zone._attr_source = None
    with patch.object(zone, "_default_source", return_value=None):
        await zone._async_auto_join_active_stream()
    assert zone.group_members is None


@pytest.mark.asyncio
async def test_auto_join_streaming_disabled(hass, mock_gateway):
    """Auto-join is skipped when CONF_AUTO_JOIN_STREAMING is False."""
    from custom_components.myhome.const import CONF_AUTO_JOIN_STREAMING

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)

    base_options = {
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_AUTO_JOIN_STREAMING: False,
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    zone = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")

    for z in (leader, zone):
        z._options = lambda: dict(base_options)
        z._gateway_handler.config_entry.options = dict(base_options)
        z._attr_state = MediaPlayerState.ON
        z._attr_source = "Cambridge"

    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"

    # Zone turns on via bus
    zone._attr_state = MediaPlayerState.OFF
    zone.handle_event(OWNSoundEvent.parse("*16*3*36##"))
    await hass.async_block_till_done()

    assert zone.group_members is None
    assert pool.get_leader("media_player.badkamer") is None


@pytest.mark.asyncio
async def test_auto_join_decoder_not_playing(hass, mock_gateway):
    """Auto-join is skipped when decoder is paused or idle."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")

    base_options = {
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    zone = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")

    for z in (leader, zone):
        z._options = lambda: dict(base_options)
        z._gateway_handler.config_entry.options = dict(base_options)
        z._attr_state = MediaPlayerState.ON
        z._attr_source = "Cambridge"

    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"

    # Decoder is paused: _resolve_playback_state returns PAUSED
    zone._bus_wake_seq = pool.next_seq()
    hass.states.async_set("media_player.streamer", MediaPlayerState.PAUSED)
    await zone._async_auto_join_active_stream()

    assert zone.group_members is None
    assert pool.get_leader("media_player.badkamer") is None
    zone._cancel_auto_off()


@pytest.mark.asyncio
async def test_auto_join_leader_not_found_in_runtime(hass, mock_gateway):
    """Auto-join returns cleanly if leader entity is not in runtime.media_players."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)

    base_options = {CONF_SOURCE_NAME.format(2): "Cambridge"}
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    zone = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")
    zone._options = lambda: dict(base_options)
    zone._gateway_handler.config_entry.options = dict(base_options)
    zone._attr_state = MediaPlayerState.ON
    zone._attr_source = "Cambridge"

    with patch.object(pool, "get_decoder_owner", return_value="media_player.missing_leader"):
        await zone._async_auto_join_active_stream()

    assert zone.group_members is None


@pytest.mark.asyncio
async def test_auto_join_handles_environment_busy_and_exception(hass, mock_gateway):
    """Auto-join handles EnvironmentBusyError and generic exceptions without crashing."""
    from custom_components.myhome.decoder_pool import EnvironmentBusyError

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", "idle")

    base_options = {CONF_SOURCE_NAME.format(2): "Cambridge"}
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    zone = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")

    for z in (leader, zone):
        z._options = lambda: dict(base_options)
        z._gateway_handler.config_entry.options = dict(base_options)
        z._attr_state = MediaPlayerState.ON
        z._attr_source = "Cambridge"

    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)
    zone._bus_wake_seq = pool.next_seq()

    # 1. EnvironmentBusyError
    with patch.object(pool, "add_member", side_effect=EnvironmentBusyError("3", "media_player.other")):
        await zone._async_auto_join_active_stream()
    assert zone.group_members is None

    # 2. Generic Exception
    with patch.object(pool, "add_member", side_effect=RuntimeError("unexpected")):
        await zone._async_auto_join_active_stream()
    assert zone.group_members is None


@pytest.mark.asyncio
async def test_mute_volume_remembers_previous_volume(hass, player):
    """Muting when volume > 0 records pre-mute volume; unmuting restores it."""
    player._attr_volume_level = 0.8
    player._attr_is_volume_muted = False
    with patch.object(player, "async_set_volume_level", new_callable=AsyncMock) as set_vol:
        await player.async_mute_volume(True)
        set_vol.assert_called_with(0.0)
        assert player._pre_mute_volume == 0.8

        await player.async_mute_volume(False)
        set_vol.assert_called_with(0.8)


@pytest.mark.asyncio
async def test_issue_669_intercom_video_stream_volume_ducking_leaves_amplifiers_off(
    hass, mock_gateway
):
    """#669: Video intercom audio ducking and volume restoration frames must keep OFF zones OFF.

    Authentic frames from issue #669 trace where starting intercom stream broadcasts
    Dimension 1 volume reports (*#16*WHERE*1*1##, *#22*3#AREA#POINT*1*1##) and stream
    stop restores volume (*#16*41*1*6##, *#22*3#4#1*1*6##, etc.).
    Amplifiers must remain MediaPlayerState.OFF across both dialects.
    """
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)

    base_options = {
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"3": 2, "4": 2, "5": 2, "6": 2, "7": 2, "8": 2},
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    # An active streaming leader playing in living room (zone 21)
    leader = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.living_room")
    leader._options = lambda: dict(base_options)
    leader._gateway_handler.config_entry.options = dict(base_options)
    leader._attr_state = MediaPlayerState.ON
    leader._attr_source = "Cambridge"
    await pool.claim("media_player.living_room", preferred_source=2)
    leader._active_decoder = "media_player.streamer"

    # Six amplifier zones that are currently OFF in the house
    zones = {}
    for where in ("31", "41", "51", "61", "71", "81"):
        z = _create_test_zone(hass, mock_gateway, runtime, where, f"media_player.zone_{where}")
        z._options = lambda: dict(base_options)
        z._gateway_handler.config_entry.options = dict(base_options)
        z._attr_state = MediaPlayerState.OFF
        zones[where] = z

    def _target_where(raw: str) -> str:
        """Resolve amplifier WHERE from WHO 16 (*#16*EA*...) or WHO 22 (*#22*3#A#P*...)."""
        if raw.startswith("*#16*"):
            return raw.split("*")[2]
        if raw.startswith("*#22*3#"):
            _, area, point = raw.split("*")[2].split("#")
            return f"{area}{point}"
        raise ValueError(f"Unrecognized frame: {raw}")

    # 1. Video intercom stream starts: matrix ducks all amplifiers to volume 1.
    # The authentic MH202 trace (#669) interleaves WHO 22 status frames (*#22*3#A#P*1*1##)
    # with classic WHO 16 volume reports (*#16*AP*1*1##).
    stream_start_frames = [
        "*#22*3#4#1*1*1##",
        "*#16*41*1*1##",
        "*#22*3#3#1*1*1##",
        "*#16*31*1*1##",
        "*#16*61*1*1##",
        "*#22*3#6#1*1*1##",
        "*#22*3#5#1*1*1##",
        "*#16*51*1*1##",
        "*#16*71*1*1##",
        "*#22*3#7#1*1*1##",
        "*#22*3#8#1*1*1##",
        "*#16*81*1*1##",
    ]
    for raw in stream_start_frames:
        msg = OWNSoundEvent.parse(raw)
        where = _target_where(raw)
        zones[where].handle_event(msg)

    await hass.async_block_till_done()

    # Verify all 6 amplifiers remain OFF, volume level is updated to 1/31, and none joined the stream
    for where, z in zones.items():
        assert z.state == MediaPlayerState.OFF, f"Zone {where} woke to {z.state} on volume ducking"
        assert z.volume_level == pytest.approx(1 / 31.0)
        assert pool.get_leader(z.entity_id) is None

    # Group leader was unaffected
    assert leader.group_members is None

    # 2. Video intercom stream stops: matrix restores volumes (*6*9**## camera off).
    # Interleaved WHO 16 and WHO 22 restoration frames across the zones.
    stream_stop_frames = [
        "*#22*3#5#1*1*0##",
        "*#16*51*1*0##",
        "*#16*31*1*1##",
        "*#22*3#3#1*1*1##",
        "*#16*41*1*6##",
        "*#22*3#4#1*1*6##",
        "*#22*3#6#1*1*7##",
        "*#16*61*1*7##",
    ]
    for raw in stream_stop_frames:
        msg = OWNSoundEvent.parse(raw)
        where = _target_where(raw)
        zones[where].handle_event(msg)

    await hass.async_block_till_done()

    # Verify amplifiers remain OFF with updated restored volume levels
    assert zones["51"].state == MediaPlayerState.OFF
    assert zones["51"].volume_level == pytest.approx(0.0)

    assert zones["31"].state == MediaPlayerState.OFF
    assert zones["31"].volume_level == pytest.approx(1 / 31.0)

    assert zones["41"].state == MediaPlayerState.OFF
    assert zones["41"].volume_level == pytest.approx(6 / 31.0)

    assert zones["61"].state == MediaPlayerState.OFF
    assert zones["61"].volume_level == pytest.approx(7 / 31.0)

    for where, z in zones.items():
        assert z.state == MediaPlayerState.OFF
        assert pool.get_leader(z.entity_id) is None


@pytest.mark.asyncio
async def test_who22_volume_reports_do_not_wake_amplifiers(hass, mock_gateway):
    """Confirm WHO 22 volume status reports do not wake OFF amplifiers or bypass guards.

    In systems with intercom and sound diffusion, ducking and volume restoration frames
    are broadcast in both WHO 16 and WHO 22 dialects.
    - If parsed as OWNSoundEvent and dispatched to an amplifier entity (Area 3, Point 6),
      it updates volume without waking or auto-joining.
    - On the live gateway bus, OWNMessage.parse produces an OWNEvent (WHO=22) which is
      safely ignored by PlatformDiscovery (who="16", event_type=OWNSoundEvent).
    """
    _runtime, pool, leader, zone36 = await _setup_streaming_environment(hass, mock_gateway)
    assert zone36.state == MediaPlayerState.OFF

    # 1. Direct handle_event on amplifier entity with parsed WHO 22 sound event (Area 3, Point 6)
    msg22 = OWNSoundEvent.parse("*#22*3#3#6*1*20##")
    zone36.handle_event(msg22)
    await hass.async_block_till_done()

    assert zone36._attr_state == MediaPlayerState.OFF
    assert zone36.volume_level == pytest.approx(20 / 31.0)
    assert pool.get_leader("media_player.audio_zone_36") is None
    assert leader.group_members is None
    assert zone36.state == MediaPlayerState.OFF

    # 2. Live bus frame parsing via OWNMessage.parse produces an OWNEvent (WHO=22)
    # which is not an OWNSoundEvent, confirming the gateway discovery filtering.
    live_msg = OWNMessage.parse("*#22*3#3#6*1*20##")
    assert not isinstance(live_msg, OWNSoundEvent)


@pytest.mark.asyncio
async def test_parked_state_checks_streaming_companion_for_paused(hass, mock_gateway):
    """A parked zone whose hardware decoder is idle/on but whose streaming companion is paused reports PAUSED."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.cxn": 1},
        companion_map={"media_player.cxn": "media_player.cxn_dlna"},
    )
    runtime.decoder_pool = pool

    zone = _create_test_zone(hass, mock_gateway, runtime, "17", "media_player.zone_17")
    hass.states.async_set("media_player.cxn", MediaPlayerState.ON)
    hass.states.async_set("media_player.cxn_dlna", MediaPlayerState.IDLE)

    await pool.claim("media_player.zone_17", environment="1")
    zone._attr_state = MediaPlayerState.OFF
    zone._parked = True

    assert zone.state == MediaPlayerState.IDLE
    hass.states.async_set("media_player.cxn_dlna", MediaPlayerState.PAUSED)
    assert zone.state == MediaPlayerState.PAUSED


def test_parse_who22_routing_variants():
    """Verify parse_who22_routing handles OWNd messages, fallback where_param, and rejects non-routing frames."""
    from types import SimpleNamespace

    from custom_components.myhome.media_player_routing import parse_who22_routing

    # Confirmed WHO 22 routing notifications (WHAT 2 OK, WHAT 23 BUSY)
    assert parse_who22_routing(OWNMessage.parse("*22*23#4#2*5#2#2##")) == (2, "2")
    assert parse_who22_routing(OWNMessage.parse("*22*2#4#1*2#3##")) == (3, "1")
    # Unconfirmed requests/commands (WHAT 21 Channel Request, WHAT 1 Command) must NOT tear down active streams
    assert parse_who22_routing(OWNMessage.parse("*22*21#4#2*5#2#1##")) is None
    assert parse_who22_routing(OWNMessage.parse("*22*1#4#3*2#4##")) is None

    # Fallback parsing when source_id is absent and what/where use # or _what_param/_where_param
    assert parse_who22_routing(
        SimpleNamespace(who="22", what="23#4#2", where="5#2#2")
    ) == (2, "2")
    assert parse_who22_routing(
        SimpleNamespace(who="22", what="2", _what_param=["4", "3"], where="2", _where_param=["1"])
    ) == (1, "3")
    assert parse_who22_routing(
        SimpleNamespace(who="22", what="23", what_param=["4", "2"], where="5", where_param=["2", "4"])
    ) == (4, "2")

    # Rejections: wrong WHO, missing what/where, unconfirmed 1/21, inactive notification (22#4#0), point scope (3#2#1), area 0
    assert parse_who22_routing(SimpleNamespace(who="16", what="23#4#2", where="5#2#1")) is None
    assert parse_who22_routing(SimpleNamespace(who="22", what=None, where="5#2#1")) is None
    assert parse_who22_routing(SimpleNamespace(who="22", what="21", _what_param=["4", "3"], where="2", _where_param=["1"])) is None
    assert parse_who22_routing(SimpleNamespace(who="22", what="1", what_param=["4", "2"], where="5", where_param=["2", "4"])) is None
    assert parse_who22_routing(OWNMessage.parse("*22*22#4#0*5#2#1##")) is None
    assert parse_who22_routing(OWNMessage.parse("*22*0#3#2#1*6##")) is None
    assert parse_who22_routing(OWNMessage.parse("*#22*3#2#1*1*0##")) is None
    assert parse_who22_routing(SimpleNamespace(who="22", what="23#4#2", where=None)) is None
    assert parse_who22_routing(SimpleNamespace(who="22", what="23#4#2", where="6", where_param=[])) is None


@pytest.mark.asyncio
async def test_who22_routing_listener_updates_zone_source_on_hl4684_wake(hass, mock_gateway):
    """#466 (08-54-06): H/L4684 emits *22*23#4#2*5#2#2## when Zone 21 wakes on stored Source 2 without *16*3*122##."""
    from custom_components.myhome.discovery import KnownDevices
    from custom_components.myhome.media_player_routing import who22_routing_listener

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "TV",
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    zone21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone21._options = lambda: dict(base_options)
    zone21._gateway_handler.config_entry.options = dict(base_options)
    zone21.async_on_remove(
        runtime.router.subscribe("16", ["21#16"], zone21.handle_event)
    )

    known = KnownDevices()
    known.add("21#16")
    listener = who22_routing_listener(runtime.router, known)

    # Non-routing or unmatched environment frames are ignored
    listener(OWNMessage.parse("*22*22#4#0*5#2#1##"))
    listener(OWNMessage.parse("*22*23#4#9*5#2#1##"))
    assert zone21.source is None

    # Replay frames[92..98] of myhome_trace_HL4684_all_2026-11-07T08-54-06.json:
    # 92 rx *22*21#4#2*5#2#1## (unconfirmed channel request — MUST NOT switch source yet!)
    listener(OWNMessage.parse("*22*21#4#2*5#2#1##"))
    assert zone21.source is None
    assert zone21.state == MediaPlayerState.OFF

    # Pre-stamp stale Source 1 route; incoming confirmed WHO=22 switch to Source 2 must evict it
    runtime.routing_recent["*16*3*121##"] = 123.0

    # 93 rx *22*23#4#2*5#2#2## (+118 ms: Amplifier 21 confirms stored Source 2; bt_difson omits *16*3*122##!)
    listener(OWNMessage.parse("*22*23#4#2*5#2#2##"))
    assert zone21.source == "TV"
    assert zone21.state == MediaPlayerState.OFF
    assert "*16*3*121##" not in runtime.routing_recent

    # 97 rx *16*3*21##, 98 rx *#16*21*1*16##
    zone21.handle_event(OWNSoundEvent.parse("*16*3*21##"))
    zone21.handle_event(OWNSoundEvent.parse("*#16*21*1*16##"))
    assert zone21.state == MediaPlayerState.ON
    assert zone21.source == "TV"
    assert zone21.volume_level == pytest.approx(16 / 31.0)

    # Now selecting "Radio" in HA sends *16*3*101## and *16*3*121## and updates source to "Radio"
    mock_gateway.send.reset_mock()
    await zone21.async_select_source("Radio")
    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == [
        "*16*3*101##",
        "*16*3*121##",
    ]
    assert zone21.source == "Radio"


@pytest.mark.asyncio
async def test_select_source_while_off_reapplies_after_turn_on_wake(hass, mock_gateway):
    """#466: Selecting a source while a zone is OFF must re-apply that route after async_turn_on wakes the amplifier."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    base_options = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "TV",
    }
    mock_gateway.config_entry = MagicMock(options=dict(base_options))

    zone21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone21._options = lambda: dict(base_options)
    zone21._gateway_handler.config_entry.options = dict(base_options)
    assert zone21.state == MediaPlayerState.OFF

    # 1. User selects "Radio" (Source 1) while Zone 21 is OFF
    await zone21.async_select_source("Radio")
    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == [
        "*16*3*101##",
        "*16*3*121##",
    ]
    assert zone21._selected_source_while_off == 1

    # Gateway echoes *16*3*121## and confirmed *22*2#4#2*5#2#1## (plus unconfirmed *22*21#4#2*5#2#1##)
    # on the bus while zone is still OFF: _selected_source_while_off must be preserved!
    zone21.handle_event(OWNSoundEvent.parse("*16*3*121##"))
    zone21.handle_event(OWNMessage.parse("*22*21#4#2*5#2#1##"))
    zone21.handle_event(OWNMessage.parse("*22*2#4#2*5#2#1##"))
    assert zone21._selected_source_while_off == 1

    # 2. User immediately turns Zone 21 ON (within _ROUTE_REPEAT_WINDOW = 8.0 s, and with no default_source configured).
    # Even if the amplifier briefly reports its stored Source 2 (*22*23#4#2*5#2#2##) during wake,
    # _apply_default_source re-sends *16*3*101## and *16*3*121## with coalesce=False!
    mock_gateway.send.reset_mock()
    with patch("asyncio.sleep", return_value=None):
        await zone21.async_turn_on()

    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == [
        "*16*13*21##",
        "*16*3*21##",
        "*16*3*101##",
        "*16*3*121##",
    ]
    assert zone21.state == MediaPlayerState.ON
    assert zone21.source == "Radio"
    assert zone21._selected_source_while_off is None

    # 3. If a wall panel switches the environment to a different source while OFF,
    # the pending off-selection is cleared so a later turn_on respects the wall panel.
    await zone21.async_turn_off()
    await zone21.async_select_source("Radio")
    assert zone21._selected_source_while_off == 1
    zone21.handle_event(OWNSoundEvent.parse("*16*3*122##"))
    assert zone21.source == "TV"
    assert zone21._selected_source_while_off is None
    mock_gateway.send.reset_mock()
    with patch("asyncio.sleep", return_value=None):
        await zone21.async_turn_on()
    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == [
        "*16*13*21##",
        "*16*3*21##",
    ]


# ── v2.1.0 Phase 1: Bug 1, Bug 2, and Bug 3 hardening ────────────────────────


@pytest.mark.asyncio
async def test_media_stop_skips_hardware_decoder_without_stop_feature(hass, mock_gateway):
    """Bug 1: _async_stop_decoder checks STOP feature and falls back to PAUSE only when playing."""
    from homeassistant.const import ATTR_SUPPORTED_FEATURES

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.hw_cambridge": 2},
        companion_map={"media_player.hw_cambridge": "media_player.cast_mxn10"},
    )
    runtime.decoder_pool = pool
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON
    zone._active_decoder = "media_player.hw_cambridge"

    # _entity_supports_feature edge cases: missing state -> False (F-21), missing/bool features -> True
    assert zone._entity_supports_feature("media_player.nonexistent", MediaPlayerEntityFeature.STOP) is False
    hass.states.async_set("media_player.legacy_no_feat", MediaPlayerState.PLAYING, {})
    assert zone._entity_supports_feature("media_player.legacy_no_feat", MediaPlayerEntityFeature.STOP) is True
    hass.states.async_set(
        "media_player.legacy_bool_feat",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: True},
    )
    assert zone._entity_supports_feature("media_player.legacy_bool_feat", MediaPlayerEntityFeature.STOP) is True

    # Empty decoder_id is a clean no-op
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        await zone._async_stop_decoder(None)
        svc.assert_not_awaited()

    # Case 1: Companion supports STOP, hardware decoder omits STOP -> only companion gets media_stop
    hass.states.async_set(
        "media_player.cast_mxn10",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP | MediaPlayerEntityFeature.PAUSE)},
    )
    hass.states.async_set(
        "media_player.hw_cambridge",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PAUSE)},
    )
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        await zone.async_media_stop()
        assert [c.args for c in svc.await_args_list] == [
            ("media_player", "media_stop", {"entity_id": "media_player.cast_mxn10"})
        ]

    # Case 2: Companion omits STOP but supports PAUSE while playing -> pauses companion, skips hw
    hass.states.async_set(
        "media_player.cast_mxn10",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PAUSE)},
    )
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        await zone._async_stop_decoder("media_player.hw_cambridge")
        assert [c.args for c in svc.await_args_list] == [
            ("media_player", "media_pause", {"entity_id": "media_player.cast_mxn10"})
        ]

    # Case 3: Companion supports neither STOP nor PAUSE (or fails), hw lacks STOP but plays with PAUSE
    hass.states.async_set(
        "media_player.cast_mxn10",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: 0},
    )
    hass.states.async_set(
        "media_player.hw_cambridge",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PAUSE)},
    )
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        await zone._async_stop_decoder("media_player.hw_cambridge")
        assert [c.args for c in svc.await_args_list] == [
            ("media_player", "media_pause", {"entity_id": "media_player.hw_cambridge"})
        ]

    # Case 4: Both support STOP -> both receive media_stop; exception on call returns False safely
    hass.states.async_set(
        "media_player.cast_mxn10",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )
    hass.states.async_set(
        "media_player.hw_cambridge",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )
    with patch(
        "homeassistant.core.ServiceRegistry.async_call",
        new_callable=AsyncMock,
        side_effect=RuntimeError("boom"),
    ) as svc:
        await zone._async_stop_decoder("media_player.hw_cambridge")
        assert [c.args for c in svc.await_args_list] == [
            ("media_player", "media_stop", {"entity_id": "media_player.cast_mxn10"}),
            ("media_player", "media_stop", {"entity_id": "media_player.hw_cambridge"}),
        ]

    # Case 5: _async_handle_turn_off and _async_drop_leader_on_source_change delegate to _async_stop_decoder
    hass.states.async_set(
        "media_player.hw_cambridge",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PAUSE)},
    )
    await pool.claim("media_player.audio_zone_21", preferred_source=2, environment="2")
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        await zone._async_drop_leader_on_source_change(pool, 1, "2")
        assert [c.args for c in svc.await_args_list] == [
            ("media_player", "media_stop", {"entity_id": "media_player.cast_mxn10"})
        ]

    await pool.claim("media_player.audio_zone_21", preferred_source=2, environment="2")
    zone._active_decoder = "media_player.hw_cambridge"
    zone._attr_state = MediaPlayerState.ON
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        await zone._async_handle_turn_off(from_bus=True)
        assert [c.args for c in svc.await_args_list] == [
            ("media_player", "media_stop", {"entity_id": "media_player.cast_mxn10"})
        ]


@pytest.mark.asyncio
async def test_join_players_releases_decoder_via_feature_checked_stop(hass, mock_gateway):
    """Bug 1: async_join_players stops released decoder companions via _async_stop_decoder."""
    from homeassistant.const import ATTR_SUPPORTED_FEATURES

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.dec1": 1, "media_player.hw_dec2": 2},
        companion_map={"media_player.hw_dec2": "media_player.cast_dec2"},
    )
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set(
        "media_player.hw_dec2",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PAUSE)},
    )
    hass.states.async_set(
        "media_player.cast_dec2",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )

    z1 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.audio_zone_11")
    z2 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    z1._attr_state = MediaPlayerState.ON
    z2._attr_state = MediaPlayerState.ON
    await pool.claim("media_player.audio_zone_11", preferred_source=1, environment="1")
    await pool.claim("media_player.audio_zone_21", preferred_source=2, environment="2")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    hass.states.async_set(
        "media_player.cast_dec2",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )
    z1._active_decoder = "media_player.dec1"
    z2._active_decoder = "media_player.hw_dec2"

    with patch("asyncio.sleep", return_value=None), patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ) as svc:
        await z1.async_join_players(["media_player.audio_zone_21"])
        assert [c.args for c in svc.await_args_list] == [
            ("media_player", "media_stop", {"entity_id": "media_player.cast_dec2"})
        ]
    assert z2._active_decoder is None


@pytest.mark.asyncio
async def test_select_source_after_turn_on_coalesces_duplicate_routing_frames(hass, mock_gateway):
    """Bug 2: async_select_source coalesces duplicate routing frames right after async_turn_on."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"2": 2},
    }
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone.platform.config_entry.options = dict(opts)

    with patch("asyncio.sleep", return_value=None):
        await zone.async_turn_on()
    assert [str(c.args[0]) for c in mock_gateway.send.call_args_list] == [
        "*16*13*21##",
        "*16*3*21##",
        "*16*3*102##",
        "*16*3*122##",
    ]

    # Immediately selecting the same source again coalesces both routing frames
    mock_gateway.send.reset_mock()
    await zone.async_select_source("Cambridge")
    mock_gateway.send.assert_not_awaited()

    # _evict_env_routing_recent is a safe no-op when runtime_data is absent
    zone.platform.config_entry.runtime_data = None
    zone._evict_env_routing_recent("2", keep_source=1)


@pytest.mark.asyncio
async def test_select_source_rapid_flip_s2_s1_s2_not_coalesced(hass, mock_gateway):
    """Bug 2: rapid S2 -> S1 -> S2 flip evicts stale S2 stamp so S2 is re-sent."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON

    await zone.async_select_source("Cambridge")
    await zone.async_select_source("Radio")
    assert "*16*3*122##" not in runtime.routing_recent

    mock_gateway.send.reset_mock()
    await zone.async_select_source("Cambridge")
    sent = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*3*122##" in sent


@pytest.mark.asyncio
async def test_wall_panel_bus_routing_evicts_stale_routing_recent(hass, mock_gateway):
    """Bug 2: wall-panel bus routing event evicts conflicting routing_recent stamps."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON

    await zone.async_select_source("Cambridge")
    assert "*16*3*122##" in runtime.routing_recent

    # Wall panel switches env 2 to Source 1 (Radio)
    zone.handle_event(OWNSoundEvent.parse("*16*3*121##"))
    assert "*16*3*122##" not in runtime.routing_recent

    # Switching back to Cambridge in HA within 8 s must emit *16*3*122##
    mock_gateway.send.reset_mock()
    await zone.async_select_source("Cambridge")
    sent = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*3*122##" in sent


@pytest.mark.asyncio
async def test_companion_playing_suppresses_hardware_decoder_idle_auto_off(hass, mock_gateway):
    """Bug 3: companion PLAYING suppresses hardware decoder IDLE anti-hiss auto-off."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.hw_cambridge": 2},
        companion_map={"media_player.hw_cambridge": "media_player.cast_mxn10"},
    )
    runtime.decoder_pool = pool
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON
    zone._active_decoder = "media_player.hw_cambridge"

    # Companion is actively playing; hardware decoder transitions to idle
    hass.states.async_set("media_player.cast_mxn10", MediaPlayerState.PLAYING)
    hass.states.async_set("media_player.hw_cambridge", MediaPlayerState.IDLE)
    zone._async_decoder_state_changed(
        Event(
            "state_changed",
            {
                "entity_id": "media_player.hw_cambridge",
                "old_state": State("media_player.hw_cambridge", MediaPlayerState.PLAYING),
                "new_state": State("media_player.hw_cambridge", MediaPlayerState.IDLE),
            },
        )
    )
    assert zone._auto_off_unsub is None
    assert zone._is_decoder_pair_playing("media_player.hw_cambridge") is True
    assert zone._is_decoder_pair_playing(None) is False

    # Partner unavailable / unknown passes through new_state_val unchanged
    hass.states.async_set("media_player.cast_mxn10", "unavailable")
    assert (
        zone._effective_pair_auto_off_state(
            "media_player.hw_cambridge",
            "media_player.cast_mxn10",
            "media_player.hw_cambridge",
            MediaPlayerState.IDLE,
        )
        == MediaPlayerState.IDLE
    )

    # Both idle returns new_state_val and _is_decoder_pair_playing returns False
    hass.states.async_set("media_player.cast_mxn10", MediaPlayerState.IDLE)
    assert (
        zone._effective_pair_auto_off_state(
            "media_player.hw_cambridge",
            "media_player.cast_mxn10",
            "media_player.hw_cambridge",
            MediaPlayerState.IDLE,
        )
        == MediaPlayerState.IDLE
    )
    assert zone._is_decoder_pair_playing("media_player.hw_cambridge") is False


@pytest.mark.asyncio
async def test_companion_idle_preserves_hardware_decoder_paused_delay(hass, mock_gateway):
    """Bug 3: companion IDLE keeps the 60 s PAUSED anti-hiss delay while hardware decoder is PAUSED."""
    from custom_components.myhome.media_player_power import AUTO_OFF_PAUSED_DELAY

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.hw_cambridge": 2},
        companion_map={"media_player.hw_cambridge": "media_player.cast_mxn10"},
    )
    runtime.decoder_pool = pool
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON
    zone._active_decoder = "media_player.hw_cambridge"

    hass.states.async_set("media_player.hw_cambridge", MediaPlayerState.PAUSED)
    hass.states.async_set("media_player.cast_mxn10", MediaPlayerState.IDLE)

    captured_delays: list[float] = []

    def _capture_call_later(_hass, delay, _cb):
        captured_delays.append(delay)
        return MagicMock()

    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=_capture_call_later):
        zone._async_decoder_state_changed(
            Event(
                "state_changed",
                {
                    "entity_id": "media_player.cast_mxn10",
                    "old_state": State("media_player.cast_mxn10", MediaPlayerState.PAUSED),
                    "new_state": State("media_player.cast_mxn10", MediaPlayerState.IDLE),
                },
            )
        )
    assert captured_delays == [AUTO_OFF_PAUSED_DELAY]


@pytest.mark.asyncio
async def test_auto_turn_off_rechecks_companion_playing_before_killing(hass, mock_gateway):
    """Bug 3: _auto_turn_off aborts if the streaming companion started playing before timer fired."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.hw_cambridge": 2},
        companion_map={"media_player.hw_cambridge": "media_player.cast_mxn10"},
    )
    runtime.decoder_pool = pool
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON
    zone._active_decoder = "media_player.hw_cambridge"

    scheduled_cb = None

    def _capture_call_later(_hass, _delay, cb):
        nonlocal scheduled_cb
        scheduled_cb = cb
        return MagicMock()

    hass.states.async_set("media_player.hw_cambridge", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.cast_mxn10", MediaPlayerState.IDLE)

    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=_capture_call_later):
        zone._arm_auto_off(3.0, "media_player.hw_cambridge")
    assert scheduled_cb is not None

    # Before timer fires, companion begins playing -> pre-fire check cancels kill
    hass.states.async_set("media_player.cast_mxn10", MediaPlayerState.PLAYING)
    scheduled_cb(None)
    await asyncio.sleep(0)
    mock_gateway.send.assert_not_awaited()
    assert zone._attr_state == MediaPlayerState.ON

    # When _announcing is True, _arm_auto_off and _auto_turn_off are completely suspended
    zone._announcing = True
    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=_capture_call_later):
        zone._arm_auto_off(3.0, "media_player.hw_cambridge")
    assert zone._auto_off_unsub is None

    # Arm while not announcing, then set _announcing=True before callback fires
    zone._announcing = False
    scheduled_cb = None
    hass.states.async_set("media_player.cast_mxn10", MediaPlayerState.IDLE)
    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=_capture_call_later):
        zone._arm_auto_off(3.0, "media_player.hw_cambridge")
    zone._announcing = True
    assert scheduled_cb is not None
    scheduled_cb(None)
    await asyncio.sleep(0)
    mock_gateway.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_decoder_blocking_and_failed_companion_falls_back_to_hw_pause(
    hass, mock_gateway
):
    """Audit #2: _async_call_decoder_service uses blocking=True; failed companion stop falls back to hw pause."""
    from homeassistant.const import ATTR_SUPPORTED_FEATURES

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.hw_cambridge": 2},
        companion_map={"media_player.hw_cambridge": "media_player.cast_mxn10"},
    )
    runtime.decoder_pool = pool
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON
    zone._active_decoder = "media_player.hw_cambridge"

    hass.states.async_set(
        "media_player.cast_mxn10",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )
    hass.states.async_set(
        "media_player.hw_cambridge",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PAUSE)},
    )

    calls: list[tuple[tuple, dict]] = []

    async def _fail_companion(domain, service, data, **kwargs):
        calls.append(((domain, service, data), kwargs))
        if data["entity_id"] == "media_player.cast_mxn10":
            raise RuntimeError("cast socket dead")

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fail_companion):
        await zone._async_stop_decoder("media_player.hw_cambridge")

    assert calls == [
        (("media_player", "media_stop", {"entity_id": "media_player.cast_mxn10"}), {"blocking": True}),
        (("media_player", "media_pause", {"entity_id": "media_player.hw_cambridge"}), {"blocking": True}),
    ]


@pytest.mark.asyncio
async def test_non_tuner_source_off_and_unconfigured_source_evict_routing_recent(
    hass, mock_gateway
):
    """Audit #11: non-tuner WHO=16/22 source-OFF and S5..S9 routing evict stale routing_recent stamps."""
    from types import SimpleNamespace

    from custom_components.myhome.media_player_routing import (
        parse_source_off_address,
        source_off_cache_listener,
    )

    # 1. parse_source_off_address branches (WHO=16 valid/invalid, WHO=22 valid/invalid, non-off, other WHO)
    assert parse_source_off_address(OWNSoundEvent.parse("*16*3*102##")) is None
    assert parse_source_off_address(OWNSoundEvent.parse("*16*13*102##")) == "102"
    assert parse_source_off_address(OWNSoundEvent.parse("*16*13*21##")) is None
    assert parse_source_off_address(OWNSoundEvent.parse("*16*13*100##")) is None
    assert (
        parse_source_off_address(
            SimpleNamespace(who="22", is_off=True, where="2", where_param=["2"])
        )
        == "102"
    )
    assert (
        parse_source_off_address(
            SimpleNamespace(who="22", is_off=True, where="3", where_param=["1", "1"])
        )
        is None
    )
    assert parse_source_off_address(SimpleNamespace(who="1", is_off=True, where="102")) is None

    # 2. source_off_cache_listener evicts *16*3*102## on both WHO=16 and WHO=22 source-OFF
    routing_recent: dict[str, float] = {"*16*3*102##": 100.0, "*16*3*122##": 100.0}
    listener = source_off_cache_listener(routing_recent)
    listener(OWNSoundEvent.parse("*16*3*102##"))
    assert "*16*3*102##" in routing_recent

    listener(OWNSoundEvent.parse("*16*13*102##"))
    assert "*16*3*102##" not in routing_recent
    assert "*16*3*122##" in routing_recent

    routing_recent["*16*3*102##"] = 101.0
    listener(SimpleNamespace(who="22", is_off=True, where="5", where_param=["2", "2"]))
    assert "*16*3*102##" not in routing_recent

    # 3. Unconfigured source S5..S9 routing (WHO=16 *16*3*125## and WHO=22 *22*23#4#2*5#2#5##)
    #    evicts stale S1..S4 routing stamps for that environment
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON

    runtime.routing_recent["*16*3*122##"] = 200.0
    zone.handle_event(OWNSoundEvent.parse("*16*3*125##"))
    assert "*16*3*122##" not in runtime.routing_recent

    runtime.routing_recent["*16*3*122##"] = 201.0
    zone.handle_event(OWNMessage.parse("*22*23#4#2*5#2#5##"))
    assert "*16*3*122##" not in runtime.routing_recent


@pytest.mark.asyncio
async def test_stop_decoder_idle_companion_does_not_suppress_playing_hardware_pause(
    hass, mock_gateway
):
    """F-4: stopping an idle Cast companion must still fall back to media_pause on playing hardware."""
    from homeassistant.const import ATTR_SUPPORTED_FEATURES

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.hw_cambridge": 2},
        companion_map={"media_player.hw_cambridge": "media_player.cast_mxn10"},
    )
    runtime.decoder_pool = pool
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON
    zone._active_decoder = "media_player.hw_cambridge"

    # Companion is IDLE (supports STOP); hardware decoder is PLAYING native stream (PAUSE only)
    hass.states.async_set(
        "media_player.cast_mxn10",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP | MediaPlayerEntityFeature.PAUSE)},
    )
    hass.states.async_set(
        "media_player.hw_cambridge",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PAUSE)},
    )

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc:
        await zone._async_stop_decoder("media_player.hw_cambridge")

    assert [
        (c.args[1], c.args[2]["entity_id"]) for c in svc.call_args_list
    ] == [
        ("media_stop", "media_player.cast_mxn10"),
        ("media_pause", "media_player.hw_cambridge"),
    ]


@pytest.mark.asyncio
async def test_route_to_rolls_back_routing_recent_on_send_failure(hass, mock_gateway):
    """F-12 / PR #1078 #3b: failed gateway.send() pops invalidated routing_recent stamps."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON

    # Case 1: no prior stamp -> failed send pops the newly stamped key so retries are not skipped
    mock_gateway.send = AsyncMock(side_effect=RuntimeError("bus disconnect"))
    with pytest.raises(RuntimeError, match="bus disconnect"):
        await zone._route_to(2, coalesce=True)
    assert "*16*3*102##" not in runtime.routing_recent
    assert "*16*3*122##" not in runtime.routing_recent

    # Case 2: prior timestamp exists on uncoalesced resend -> failed send pops the invalidated
    # stamp instead of restoring stale prev_ts (which would cause coalesce=True retries to skip)
    old_ts = 1.0
    runtime.routing_recent["*16*3*102##"] = old_ts
    with pytest.raises(RuntimeError, match="bus disconnect"):
        await zone._route_to(2, coalesce=False)
    assert "*16*3*102##" not in runtime.routing_recent


@pytest.mark.asyncio
async def test_wake_echo_pending_window_and_failure_rollback(hass, mock_gateway):
    """R-2B / R-3B: pending wake OFF tolerates >3 s queue wait; NACK/cancel/failure clears echo."""
    import time

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.OFF

    # 1. Queued OFF (>3 s old, still pending) stays within _WAKE_ECHO_PENDING_CAP (15 s)
    pending_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    now = time.monotonic()
    zone._wake_off_sent_at = now - 5.0
    zone._wake_off_pending = True
    zone._stamp_wake_echo_when_written(pending_fut)
    assert zone._is_wake_echo() is True

    # Past 15 s pending cap -> False
    zone._wake_off_sent_at = now - 20.0
    assert zone._is_wake_echo() is False

    # 2. Clean Future resolution clears _wake_off_pending and adopts write timestamp
    zone._wake_off_sent_at = now - 5.0
    pending_fut.set_result(now)
    await asyncio.sleep(0)
    assert zone._wake_off_pending is False
    assert zone._wake_off_sent_at == now
    assert zone._is_wake_echo() is True

    # 3. Cancelled, exception, _not_written, _gateway_nack, and _no_answer futures clear echo
    for mode in ("cancel", "exc", "not_written", "nack", "no_answer"):
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        zone._wake_off_sent_at = time.monotonic()
        zone._wake_off_pending = True
        zone._stamp_wake_echo_when_written(fut)
        if mode == "cancel":
            fut.cancel()
        elif mode == "exc":
            fut.set_exception(RuntimeError("io error"))
        elif mode == "not_written":
            setattr(fut, "_not_written", True)
            fut.set_result(time.monotonic())
        elif mode == "nack":
            setattr(fut, "_gateway_nack", True)
            fut.set_result(time.monotonic())
        else:
            setattr(fut, "_no_answer", True)
            fut.set_result(time.monotonic())
        await asyncio.sleep(0)
        assert zone._wake_off_pending is False
        assert zone._wake_off_sent_at is None
        assert zone._is_wake_echo() is False

    # 4. Non-Future mock return clears _wake_off_pending immediately
    zone._wake_off_sent_at = time.monotonic()
    zone._wake_off_pending = True
    zone._stamp_wake_echo_when_written(None)
    assert zone._wake_off_pending is False
    assert zone._is_wake_echo() is True

    # 5. Mid-wake exception in _async_wake_zone invalidates fut1 (no failed-wake resurrection)
    failed_wake_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mock_gateway.send = AsyncMock(side_effect=[failed_wake_fut, RuntimeError("turn_on failed")])
    zone._attr_state = MediaPlayerState.OFF
    with pytest.raises(RuntimeError, match="turn_on failed"):
        await zone._async_wake_zone()
    assert zone._wake_off_pending is False
    assert zone._wake_off_sent_at is None
    assert zone._is_wake_echo() is False
    # Even when fut1 completes later, stale generation must NOT resurrect _wake_off_sent_at
    failed_wake_fut.set_result(time.monotonic())
    await asyncio.sleep(0)
    assert zone._wake_off_sent_at is None
    assert zone._is_wake_echo() is False

    # 6. Stale Wake #1 future cannot clobber Wake #2 pending window
    fut1: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    fut2: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mock_gateway.send = AsyncMock(side_effect=[fut1, None, fut2, None])
    zone._attr_state = MediaPlayerState.OFF
    await zone._async_wake_zone()
    zone._attr_state = MediaPlayerState.OFF
    await zone._async_wake_zone()
    wake2_ts = zone._wake_off_sent_at
    assert zone._wake_off_pending is True
    fut1.cancel()
    await asyncio.sleep(0)
    assert zone._wake_off_pending is True
    assert zone._wake_off_sent_at == wake2_ts
    # And non-Future with stale gen does not clear current pending
    zone._stamp_wake_echo_when_written(None, gen=zone._wake_off_gen - 1)
    assert zone._wake_off_pending is True
    fut2.set_result(time.monotonic())
    await asyncio.sleep(0)
    assert zone._wake_off_pending is False

    # 7. Immediate async_turn_off() clears wake echo so real OFF echo is not swallowed
    fut3: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mock_gateway.send = AsyncMock(side_effect=[fut3, None, None])
    zone._attr_state = MediaPlayerState.OFF
    await zone._async_wake_zone()
    assert zone._wake_off_pending is True
    await zone.async_turn_off()
    assert zone._wake_off_pending is False
    assert zone._wake_off_sent_at is None
    assert zone._is_wake_echo() is False
    fut3.set_result(time.monotonic())
    await asyncio.sleep(0)
    assert zone._wake_off_sent_at is None


@pytest.mark.asyncio
async def test_route_to_async_future_rollback_and_interleaving(hass, mock_gateway):
    """PR #1078 High #1: async Future delivery failures roll back without clobbering newer stamps."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON

    # 1. Async delivery future failures (cancel, exc, _not_written, _gateway_nack, _no_answer)
    for mode in ("cancel", "exc", "not_written", "nack", "no_answer"):
        f1: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        f2: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        mock_gateway.send = AsyncMock(side_effect=[f1, f2])
        runtime.routing_recent.clear()
        await zone._route_to(2, coalesce=True)
        assert "*16*3*102##" in runtime.routing_recent
        assert "*16*3*122##" in runtime.routing_recent
        if mode == "cancel":
            f1.cancel()
            f2.cancel()
        elif mode == "exc":
            f1.set_exception(RuntimeError("tx err"))
            f2.set_exception(RuntimeError("tx err"))
        else:
            flag = {
                "not_written": "_not_written",
                "nack": "_gateway_nack",
                "no_answer": "_no_answer",
            }[mode]
            setattr(f1, flag, True)
            setattr(f2, flag, True)
            f1.set_result(1.0)
            f2.set_result(1.0)
        await asyncio.sleep(0)
        assert "*16*3*102##" not in runtime.routing_recent
        assert "*16*3*122##" not in runtime.routing_recent

    # 2. Failed Task A future does NOT clobber newer Task B stamp on the same frame
    fa1: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    fa2: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mock_gateway.send = AsyncMock(side_effect=[fa1, fa2])
    runtime.routing_recent.clear()
    await zone._route_to(2, coalesce=False)
    # Task B overwrites stamp with a newer monotonic value
    newer_ts = runtime.routing_recent["*16*3*122##"] + 10.0
    runtime.routing_recent["*16*3*122##"] = newer_ts
    fa2.cancel()
    await asyncio.sleep(0)
    assert runtime.routing_recent["*16*3*122##"] == newer_ts
    fa1.set_result(1.0)
    await asyncio.sleep(0)

    # 3. Coalesced hit does NOT extend the original stamp timestamp
    runtime.routing_recent.clear()
    mock_gateway.send = AsyncMock(return_value=None)
    with patch("custom_components.myhome.media_player_source.time.monotonic", return_value=100.0):
        await zone._route_to(2, coalesce=True)
    assert runtime.routing_recent["*16*3*122##"] == 100.0
    with patch("custom_components.myhome.media_player_source.time.monotonic", return_value=105.0):
        await zone._route_to(2, coalesce=True)
    # Stamp stayed at 100.0, NOT refreshed to 105.0
    assert runtime.routing_recent["*16*3*122##"] == 100.0
    mock_gateway.send.reset_mock()
    with patch("custom_components.myhome.media_player_source.time.monotonic", return_value=108.5):
        await zone._route_to(2, coalesce=True)
    assert len(mock_gateway.send.call_args_list) == 2

    # 4. Concurrent interleaving: Task 1 (S2) pauses after frame 1 while Task 2 (S1) completes;
    #    when Task 1 resumes frame 2 (*16*3*122##), it evicts *16*3*121## before stamping 122.
    runtime.routing_recent.clear()
    gate = asyncio.Event()
    entered_t1 = asyncio.Event()

    async def _interleaved_send(cmd):
        raw = str(cmd)
        if raw == "*16*3*102##":
            entered_t1.set()
            await gate.wait()
        return None

    mock_gateway.send = AsyncMock(side_effect=_interleaved_send)
    t1 = asyncio.create_task(zone._route_to(2, coalesce=True))
    await entered_t1.wait()
    await zone._route_to(1, coalesce=True)
    assert "*16*3*121##" in runtime.routing_recent
    gate.set()
    await t1
    assert "*16*3*122##" in runtime.routing_recent
    assert "*16*3*121##" not in runtime.routing_recent


@pytest.mark.asyncio
async def test_decoder_stop_timeout_fallback_and_cleanup_races(hass, mock_gateway):
    """PR #1078 High #3 & Medium #5/#6/#7: timeout, cleanup order, cancellation, unavailable, F422."""
    from homeassistant.const import ATTR_SUPPORTED_FEATURES, STATE_UNAVAILABLE, STATE_UNKNOWN
    from OWNd.message import OWNMessage

    from custom_components.myhome.media_player_routing import parse_source_off_address

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.hw_dec": 2, "media_player.dec_b": 3},
        companion_map={"media_player.hw_dec": "media_player.cast_dec"},
    )
    runtime.decoder_pool = pool
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.audio_zone_22")
    z31 = _create_test_zone(hass, mock_gateway, runtime, "31", "media_player.audio_zone_31")
    runtime.media_players.update(
        {
            z21.entity_id: z21,
            z22.entity_id: z22,
            z31.entity_id: z31,
        }
    )

    # Medium #5a: _entity_supports_feature rejects unavailable/unknown even without supported_features
    hass.states.async_set("media_player.hw_dec", STATE_UNAVAILABLE)
    assert z21._entity_supports_feature("media_player.hw_dec", MediaPlayerEntityFeature.STOP) is False
    hass.states.async_set("media_player.hw_dec", STATE_UNKNOWN)
    assert z21._entity_supports_feature("media_player.hw_dec", MediaPlayerEntityFeature.STOP) is False

    # Medium #5b: _async_stop_decoder guards missing hass
    orig_hass = z21.hass
    z21.hass = None  # type: ignore[assignment]
    await z21._async_stop_decoder("media_player.hw_dec")
    z21.hass = orig_hass

    # High #3a: _async_call_decoder_service times out cleanly on stalled socket
    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    with (
        patch("custom_components.myhome.media_player_decoder._DECODER_STOP_TIMEOUT", 0.02),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_hang),
    ):
        assert await z21._async_call_decoder_service("media_player.hw_dec", "media_stop") is False

    # Medium #5c: single-entity decoder (STOP | PAUSE) falls back to media_pause when media_stop fails
    hass.states.async_set(
        "media_player.dec_b",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP | MediaPlayerEntityFeature.PAUSE)},
    )
    calls: list[tuple[str, str]] = []

    async def _fail_stop_ok_pause(_domain, service, data, **_kw):
        calls.append((service, data["entity_id"]))
        if service == "media_stop":
            raise RuntimeError("stop unsupported at runtime")

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fail_stop_ok_pause):
        await z21._async_stop_decoder("media_player.dec_b")
    assert calls == [
        ("media_stop", "media_player.dec_b"),
        ("media_pause", "media_player.dec_b"),
    ]

    # Companion pair: idle companion stop fails, playing hw STOP fails -> falls back to hw PAUSE
    hass.states.async_set(
        "media_player.cast_dec",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP)},
    )
    hass.states.async_set(
        "media_player.hw_dec",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.STOP | MediaPlayerEntityFeature.PAUSE)},
    )
    calls.clear()
    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fail_stop_ok_pause):
        await z21._async_stop_decoder("media_player.hw_dec")
    assert calls == [
        ("media_stop", "media_player.cast_dec"),
        ("media_stop", "media_player.hw_dec"),
        ("media_pause", "media_player.hw_dec"),
    ]

    # Medium #6: _effective_pair_auto_off_state ignores unavailable/unknown new_state_val
    hass.states.async_set("media_player.hw_dec", MediaPlayerState.PAUSED)
    assert (
        z21._effective_pair_auto_off_state(
            "media_player.hw_dec",
            "media_player.cast_dec",
            "media_player.cast_dec",
            STATE_UNAVAILABLE,
        )
        == STATE_UNAVAILABLE
    )
    assert (
        z21._effective_pair_auto_off_state(
            "media_player.hw_dec",
            "media_player.cast_dec",
            "media_player.cast_dec",
            STATE_UNKNOWN,
        )
        == STATE_UNKNOWN
    )

    # Medium #7: parse_source_off_address ignores remote F422 bus frames (*16*13*102#4#01##)
    f422_off = OWNMessage.parse("*16*13*102#4#01##")
    assert parse_source_off_address(f422_off) is None

    # High #3b: _async_drop_leader_on_source_change clears _active_decoder before stop,
    #           deduplicates concurrent dual-stack calls, and releases pool on CancelledError
    hass.states.async_set("media_player.hw_dec", MediaPlayerState.IDLE)
    await pool.claim(z21.entity_id, preferred_source=2, environment="2")
    z21._attr_state = MediaPlayerState.ON
    z21._active_decoder = "media_player.hw_dec"
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    stop_count = 0

    async def _slow_stop(_dec_id):
        nonlocal stop_count
        stop_count += 1
        assert z21._active_decoder is None  # already cleared before stop!
        stop_started.set()
        await stop_release.wait()

    with patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop):
        t_drop1 = asyncio.create_task(z21._async_drop_leader_on_source_change(pool, 1, "2"))
        await stop_started.wait()
        # Concurrent dual-stack WHO=22 frame arrives while drop1 is awaiting stop
        await z21._async_drop_leader_on_source_change(pool, 1, "2")
        assert stop_count == 1
        # Cancelling drop1 still releases pool and resets _dropping_decoder
        t_drop1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_drop1
    assert z21._dropping_decoder is False
    assert pool.owned_decoder(z21.entity_id) is None

    # High #3c: async_join_players clears joined member's _active_decoder before stop,
    #           skips stopping already-reclaimed decoders, and powers off orphans on cancel
    hass.states.async_set("media_player.dec_b", MediaPlayerState.IDLE)
    await pool.claim(z21.entity_id, preferred_source=2, environment="2")
    z21._attr_state = MediaPlayerState.ON
    z21._active_decoder = "media_player.hw_dec"
    await pool.claim(z31.entity_id, preferred_source=3, environment="3")
    z31._attr_state = MediaPlayerState.ON
    z31._active_decoder = "media_player.dec_b"
    await pool.add_member(z31.entity_id, z22.entity_id)
    z22._attr_state = MediaPlayerState.ON

    async def _cancel_on_stop(_dec_id):
        assert z31._active_decoder is None  # cleared before stop!
        raise asyncio.CancelledError

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_cancel_on_stop),
        patch.object(z21, "_async_power_off_zone", new_callable=AsyncMock) as power_off_mock,
    ):
        with pytest.raises(asyncio.CancelledError):
            await z21.async_join_players([z31.entity_id])
    # Orphaned z22 was still powered off in finally despite cancellation!
    power_off_mock.assert_awaited_once_with(z22)

    # High #3d: _async_handle_turn_off releases pool and powers off members on CancelledError
    await pool.release(z21.entity_id)
    await pool.claim(z21.entity_id, preferred_source=2, environment="2")
    await pool.add_member(z21.entity_id, z31.entity_id)
    z21._attr_state = MediaPlayerState.ON
    z21._parked = True  # parked leader dissolves group on turn_off rather than handover
    z21._active_decoder = "media_player.hw_dec"
    z31._attr_state = MediaPlayerState.ON
    mock_gateway.send = AsyncMock(return_value=None)

    async def _cancel_turn_off_stop(_dec_id):
        assert z21._active_decoder is None
        raise asyncio.CancelledError

    with patch.object(z21, "_async_stop_decoder", side_effect=_cancel_turn_off_stop):
        with pytest.raises(asyncio.CancelledError):
            await z21._async_handle_turn_off(from_bus=True)
    assert z21._turning_off is False
    assert pool.owned_decoder(z21.entity_id) is None
    assert z31._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_select_source_after_non_decoder_power_cycle_and_unconfigured_routing(
    hass, mock_gateway
):
    """PR #1078 High #4: non-decoder turn_off and unconfigured-routing play_media clear cache."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    zone = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    zone._attr_state = MediaPlayerState.ON

    # 1. Standalone non-decoder zone: select S1 -> turn OFF -> turn ON -> select S1 must send!
    zone._options = lambda: {}
    mock_gateway.send = AsyncMock(return_value=None)
    await zone.async_select_source("Source 1")
    assert "*16*3*121##" in runtime.routing_recent
    await zone.async_turn_off()
    assert runtime.routing_recent == {}
    await zone.async_turn_on()
    mock_gateway.send.reset_mock()
    await zone.async_select_source("Source 1")
    sent_frames = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*3*121##" in sent_frames

    # 2. Unconfigured routing (_routing_configured() == False): play_media forgets prior route
    pool = DecoderPool(hass, {"media_player.dec1": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    runtime.routing_recent["*16*3*121##"] = 999999.0
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await zone.async_play_media("music", "http://example.com/a.mp3")
    assert runtime.routing_recent == {}
    await pool.release(zone.entity_id)


@pytest.mark.asyncio
async def test_same_zone_play_media_serialized_with_teardown_and_drop(hass, mock_gateway):
    """PR #1078 audit HIGH #1: same-zone play_media waits for blocking teardown/drop + release."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    z31 = _create_test_zone(hass, mock_gateway, runtime, "31", "media_player.audio_zone_31")
    z21._options = lambda: {CONF_SOURCE_NAME.format(2): "Streamer"}
    z31._options = lambda: {CONF_SOURCE_NAME.format(2): "Streamer"}
    mock_gateway.send = AsyncMock(return_value=None)

    # 1a. async_turn_off() blocking inside _async_stop_decoder vs same-zone async_play_media()
    await pool.claim(z21.entity_id, preferred_source=2, environment="2")
    z21._attr_state = MediaPlayerState.ON
    z21._active_decoder = "media_player.dec1"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)

    events: list[str] = []
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()

    async def _slow_stop(_dec_id):
        events.append("stop_start")
        stop_started.set()
        await stop_release.wait()
        hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
        events.append("stop_end")

    async def _fake_service(domain, service, data=None, **kwargs):
        if service == "play_media":
            events.append("play_media")

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service),
    ):
        t_off = asyncio.create_task(z21.async_turn_off())
        await stop_started.wait()
        t_play = asyncio.create_task(z21.async_play_media("music", "http://example.com/new.mp3"))
        await asyncio.sleep(0)
        assert not t_play.done()
        assert z21._active_decoder is None
        assert "play_media" not in events
        stop_release.set()
        await asyncio.gather(t_off, t_play)

    assert events == ["stop_start", "stop_end", "play_media"]
    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    assert z21._active_decoder == "media_player.dec1"
    assert z21._turning_off is False

    # 1b. _async_drop_leader_on_source_change() blocking stop vs same-zone async_play_media()
    events.clear()
    stop_started.clear()
    stop_release.clear()
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service),
    ):
        t_drop = asyncio.create_task(z21._async_drop_leader_on_source_change(pool, 1, "2"))
        await stop_started.wait()
        t_play2 = asyncio.create_task(z21.async_play_media("music", "http://example.com/new2.mp3"))
        await asyncio.sleep(0)
        assert not t_play2.done()
        assert z21._active_decoder is None
        assert "play_media" not in events
        stop_release.set()
        await asyncio.gather(t_drop, t_play2)

    assert events == ["stop_start", "stop_end", "play_media"]
    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    assert z21._active_decoder == "media_player.dec1"
    assert z21._dropping_decoder is False

    # 1c. Dissolving parked group vs same-zone async_play_media(): old members turned off,
    #     new claim survives cleanly without stale _wake_pending.
    await pool.add_member(z21.entity_id, z31.entity_id, "3")
    z21._parked = True
    z31._parked = True
    z31._attr_state = MediaPlayerState.OFF
    stop_started.clear()
    stop_release.clear()
    events.clear()

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service),
    ):
        t_off_parked = asyncio.create_task(z21.async_turn_off())
        await stop_started.wait()
        t_play3 = asyncio.create_task(z21.async_play_media("music", "http://example.com/new3.mp3"))
        await asyncio.sleep(0)
        assert not t_play3.done()
        stop_release.set()
        await asyncio.gather(t_off_parked, t_play3)

    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    assert z21._active_decoder == "media_player.dec1"
    assert pool.get_members(z21.entity_id) == []
    assert z21._wake_pending is False
    assert z31._wake_pending is False
    assert z31._parked is False
    assert z31.state == MediaPlayerState.OFF
    assert z31.group_members is None

    # 1d. Stale _async_release_after_failure() does not release a newer claim_gen
    play1_entered = asyncio.Event()
    play1_fail = asyncio.Event()
    play_call_idx = 0

    async def _interleaved_play(domain, service, data=None, **kwargs):
        nonlocal play_call_idx
        if service == "play_media":
            play_call_idx += 1
            if play_call_idx == 1:
                play1_entered.set()
                await play1_fail.wait()
                raise RuntimeError("stale play_media failed")

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_interleaved_play):
        t_stale = asyncio.create_task(z21.async_play_media("music", "http://example.com/old.mp3"))
        await play1_entered.wait()
        # Newer concurrent play_media increments _claim_gen and succeeds
        await z21.async_play_media("music", "http://example.com/fresh.mp3")
        play1_fail.set()
        with pytest.raises(HomeAssistantError):
            await t_stale

    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    assert z21._active_decoder == "media_player.dec1"

    # 1e. Cancelled teardown still releases pool + lock so queued async_play_media proceeds
    stop_started.clear()
    stop_release.clear()
    events.clear()
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service),
    ):
        t_off_cancel = asyncio.create_task(z21.async_turn_off())
        await stop_started.wait()
        t_play4 = asyncio.create_task(z21.async_play_media("music", "http://example.com/after.mp3"))
        await asyncio.sleep(0)
        t_off_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_off_cancel
        await t_play4

    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    assert z21._active_decoder == "media_player.dec1"

    # 1f. Failed async_play_media on a parked group clears _wake_pending in finally
    await pool.add_member(z21.entity_id, z31.entity_id, "3")
    z21._parked = True
    z31._parked = True
    with (
        patch.object(pool, "claim", side_effect=RuntimeError("claim error")),
        pytest.raises(RuntimeError, match="claim error"),
    ):
        await z21.async_play_media("music", "http://example.com/fail.mp3")
    assert z21._wake_pending is False
    assert z31._wake_pending is False
    z21._parked = False
    z31._parked = False
    await pool.release(z21.entity_id)


@pytest.mark.asyncio
async def test_turning_off_and_dropping_decoder_cross_guards(hass, mock_gateway):
    """PR #1078 audit HIGH #2: cross-guards between _turning_off and _dropping_decoder."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    z31 = _create_test_zone(hass, mock_gateway, runtime, "31", "media_player.audio_zone_31")
    z21._options = lambda: {CONF_SOURCE_NAME.format(1): "Radio", CONF_SOURCE_NAME.format(2): "Streamer"}
    z31._options = lambda: {CONF_SOURCE_NAME.format(1): "Radio", CONF_SOURCE_NAME.format(2): "Streamer"}
    mock_gateway.send = AsyncMock(return_value=None)

    # 2a. Bus routing frame during dissolving parked group's _async_handle_turn_off() must NOT
    #     spawn _async_drop_leader_on_source_change() or transfer leadership to z31
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    await pool.add_member(z21.entity_id, z31.entity_id, "3")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z21._attr_state = MediaPlayerState.OFF
    z21._parked = True
    z21._active_decoder = "media_player.dec1"
    z31._attr_state = MediaPlayerState.OFF
    z31._parked = True

    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    stop_count = 0

    async def _slow_stop(_dec_id):
        nonlocal stop_count
        stop_count += 1
        stop_started.set()
        await stop_release.wait()

    route_ev = MagicMock(
        where="121",
        is_source_event=False,
        is_on=False,
        is_off=False,
        volume=None,
        who="16",
    )
    published_member_snapshots: list[tuple[MediaPlayerState | None, list[str] | None, bool]] = []
    orig_z31_write = z31.async_write_ha_state

    def _capture_z31_write() -> None:
        published_member_snapshots.append((z31.state, z31.group_members, z31._parked))
        orig_z31_write()

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop),
        patch.object(z31, "async_write_ha_state", side_effect=_capture_z31_write),
    ):
        t_off = asyncio.create_task(z21.async_turn_off())
        await stop_started.wait()
        # Deliver bus routing frame via handle_event AND call drop directly while turning off
        z21.handle_event(route_ev)
        await z21._async_drop_leader_on_source_change(pool, 1, "2")
        await asyncio.sleep(0)
        assert pool.owned_decoder(z31.entity_id) is None
        assert pool.get_members(z21.entity_id) == [z31.entity_id]
        stop_release.set()
        await t_off

    assert stop_count == 1
    assert pool.owned_decoder(z21.entity_id) is None
    assert pool.owned_decoder(z31.entity_id) is None
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert z31._active_decoder is None
    assert z31._parked is False
    assert z31._attr_state == MediaPlayerState.OFF
    assert z31.state == MediaPlayerState.OFF
    assert z31.group_members is None
    assert published_member_snapshots == [(MediaPlayerState.OFF, None, False)]

    # 2b. Solo zone bus routing frame during _async_handle_turn_off() does not double-stop
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z21._attr_state = MediaPlayerState.ON
    z21._active_decoder = "media_player.dec1"
    stop_started.clear()
    stop_release.clear()
    stop_count = 0

    with patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop):
        t_off_solo = asyncio.create_task(z21.async_turn_off())
        await stop_started.wait()
        z21.handle_event(route_ev)
        await asyncio.sleep(0)
        stop_release.set()
        await t_off_solo

    assert stop_count == 1
    assert pool.owned_decoder(z21.entity_id) is None

    # 2c. async_turn_off() during _async_drop_leader_on_source_change() blocking stop waits for
    #     the stop to finish instead of prematurely calling pool.release(); also auto-join is
    #     guarded while leader is dropping decoder.
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z21._attr_state = MediaPlayerState.ON
    z21._active_decoder = "media_player.dec1"
    z31._attr_state = MediaPlayerState.ON
    z31._attr_source = "Streamer"
    stop_started.clear()
    stop_release.clear()
    mock_gateway.send.reset_mock()

    # 2d. Also verify _dropping_decoder stays True during await pool.release()
    orig_release = pool.release
    dropping_during_release: list[bool] = []

    async def _checked_release(entity_id: str):
        if entity_id == z21.entity_id and not dropping_during_release:
            dropping_during_release.append(z21._dropping_decoder)
        return await orig_release(entity_id)

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop),
        patch.object(pool, "release", side_effect=_checked_release),
        patch.object(pool, "get_decoder_owner", wraps=pool.get_decoder_owner) as owner_spy,
        patch.object(
            z31, "_resolve_playback_state", wraps=z31._resolve_playback_state
        ) as resolve_spy,
    ):
        t_drop = asyncio.create_task(z21._async_drop_leader_on_source_change(pool, 1, "2"))
        await stop_started.wait()
        # z31 (unparked, ON, on Streamer) must genuinely reach leader_ent._dropping_decoder
        # without short-circuiting on _parked, and bail before _resolve_playback_state!
        assert z31._parked is False
        z31._bus_wake_seq = pool.next_seq()
        await z31._async_auto_join_active_stream()
        owner_spy.assert_called_once_with("media_player.dec1")
        resolve_spy.assert_not_called()
        assert pool.get_members(z21.entity_id) == []
        # z21 must not arm auto-off while dropping
        z21._arm_auto_off(3.0, "media_player.dec1")
        assert z21._auto_off_unsub is None
        # Now async_turn_off() arrives while _async_stop_decoder is still blocked
        t_off_during_drop = asyncio.create_task(z21.async_turn_off())
        await asyncio.sleep(0)
        # Decoder MUST still be held in pool until stop completes!
        assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
        assert not t_off_during_drop.done()
        assert z21._dropping_decoder is True
        stop_release.set()
        await asyncio.gather(t_drop, t_off_during_drop)

    assert dropping_during_release == [True]
    assert z21._dropping_decoder is False
    assert z21._turning_off is False
    assert pool.owned_decoder(z21.entity_id) is None
    assert z21._attr_state == MediaPlayerState.OFF
    sent_frames = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert str(OWNSoundCommand.turn_off("21")) in sent_frames

    # 2c-ii. Genuinely exercise self._dropping_decoder in _async_auto_join_active_stream
    #        (with pool.owned_decoder(z21) is None so it cannot short-circuit on owned_decoder)
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    assert await pool.claim(z31.entity_id, preferred_source=2, environment="3") is not None
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z31._attr_state = MediaPlayerState.ON
    z31._active_decoder = "media_player.dec1"
    z21._attr_state = MediaPlayerState.ON
    z21._parked = False
    z21._attr_source = "Streamer"
    z21._bus_wake_seq = pool.next_seq()
    z21._dropping_decoder = True
    with patch.object(
        pool, "get_decoder_for_source", wraps=pool.get_decoder_for_source
    ) as dec_src_spy:
        await z21._async_auto_join_active_stream()
    dec_src_spy.assert_not_called()
    assert pool.get_members(z31.entity_id) == []
    # Clearing _dropping_decoder allows auto-join to proceed normally
    z21._dropping_decoder = False
    await z21._async_auto_join_active_stream()
    assert pool.get_members(z31.entity_id) == [z21.entity_id]
    await pool.release(z31.entity_id)
    z31._active_decoder = None

    # 2e. _async_drop_leader_on_source_change queued on _teardown_lock aborts if _turning_off
    #     becomes True while waiting
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    z21._active_decoder = "media_player.dec1"
    async with z21._teardown_lock:
        t_drop_queued = asyncio.create_task(z21._async_drop_leader_on_source_change(pool, 1, "2"))
        await asyncio.sleep(0)
        z21._turning_off = True
    await t_drop_queued
    z21._turning_off = False
    assert z21._dropping_decoder is False
    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    await pool.release(z21.entity_id)

    # 2f. Cross-zone async_join_players([z21]) while z21 is dropping waits for z21's
    #     _teardown_lock (no mid-stop unassign, no double-stop, z21 joins z31 cleanly)
    pool2 = DecoderPool(hass, {"media_player.dec1": 2, "media_player.dec2": 3})
    runtime.decoder_pool = pool2
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    assert await pool2.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    z21._attr_state = MediaPlayerState.ON
    z21._active_decoder = "media_player.dec1"
    assert await pool2.claim(z31.entity_id, preferred_source=3, environment="3") is not None
    hass.states.async_set("media_player.dec2", MediaPlayerState.PLAYING)
    z31._attr_state = MediaPlayerState.ON
    z31._active_decoder = "media_player.dec2"
    stop_started.clear()
    stop_release.clear()

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop),
        patch.object(z31, "_async_stop_decoder", new_callable=AsyncMock) as z31_stop_mock,
    ):
        t_drop_ext = asyncio.create_task(z21._async_drop_leader_on_source_change(pool2, 1, "2"))
        await stop_started.wait()
        t_join = asyncio.create_task(z31.async_join_players([z21.entity_id]))
        await asyncio.sleep(0)
        assert not t_join.done()
        assert pool2.owned_decoder(z21.entity_id) == "media_player.dec1"
        z31_stop_mock.assert_not_awaited()
        stop_release.set()
        await asyncio.gather(t_drop_ext, t_join)

    z31_stop_mock.assert_not_awaited()
    assert pool2.get_decoder_owner("media_player.dec1") is None
    assert pool2.get_leader(z21.entity_id) == z31.entity_id
    await pool2.release(z31.entity_id)


@pytest.mark.asyncio
async def test_routing_recent_eviction_on_member_off_handover_and_uncoalesced_rollback(
    hass, mock_gateway
):
    """PR #1078 audit MEDIUM #3: env-only eviction on member off/handover + uncoalesced rollback."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    z11 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.audio_zone_11")
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    z31 = _create_test_zone(hass, mock_gateway, runtime, "31", "media_player.audio_zone_31")
    opts = {CONF_SOURCE_NAME.format(1): "Radio", CONF_SOURCE_NAME.format(2): "Streamer"}
    for z in (z11, z21, z31):
        z._options = lambda: opts
        z._attr_state = MediaPlayerState.ON
    mock_gateway.send = AsyncMock(return_value=None)

    assert await pool.claim(z11.entity_id, preferred_source=2, environment="1") is not None
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"
    await pool.add_member(z11.entity_id, z21.entity_id, "2")
    await pool.add_member(z11.entity_id, z31.entity_id, "3")

    # 3a-i. Group member turn-off evicts ONLY departing member's env route, keeping 10S & others
    now = 500.0
    runtime.routing_recent.update({
        "*16*3*102##": now,
        "*16*3*112##": now,
        "*16*3*122##": now,
        "*16*3*132##": now,
    })
    await z21.async_turn_off()
    assert "*16*3*122##" not in runtime.routing_recent
    assert runtime.routing_recent["*16*3*102##"] == now
    assert runtime.routing_recent["*16*3*112##"] == now
    assert runtime.routing_recent["*16*3*132##"] == now

    # Re-selecting Source 2 on z21 within 8 s actually sends *16*3*122##
    mock_gateway.send.reset_mock()
    with patch("custom_components.myhome.media_player_source.time.monotonic", return_value=now + 1.0):
        await z21.async_select_source("Streamer")
    sent_frames = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*3*122##" in sent_frames

    # Re-add z21 so group is [z11 -> z21, z31] for handover tests
    await pool.add_member(z11.entity_id, z21.entity_id, "2")
    runtime.routing_recent.update({
        "*16*3*102##": now,
        "*16*3*112##": now,
        "*16*3*122##": now,
        "*16*3*132##": now,
    })

    # 3a-ii. Active leader handover via async_turn_off() evicts ONLY departing leader's env route
    await z11.async_turn_off()
    assert "*16*3*112##" not in runtime.routing_recent
    assert runtime.routing_recent["*16*3*102##"] == now
    assert runtime.routing_recent["*16*3*122##"] == now
    assert runtime.routing_recent["*16*3*132##"] == now

    # 3a-iii. Active leader handover via async_unjoin_player() evicts ONLY departing leader's env
    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    await z21.async_unjoin_player()
    assert "*16*3*122##" not in runtime.routing_recent
    assert runtime.routing_recent["*16*3*102##"] == now
    assert runtime.routing_recent["*16*3*132##"] == now

    # Safety: _evict_env_routing_recent("0") never evicts source device stamps (10S)
    z31._evict_env_routing_recent("0")
    assert runtime.routing_recent["*16*3*102##"] == now
    await pool.release(z31.entity_id)

    # 3b. Failed uncoalesced _apply_default_source(pending) pops invalidated stamp instead of
    #     restoring prev_ts (both sync failure and async NACK future) so coalesce=True retry sends
    z21._attr_state = MediaPlayerState.OFF
    runtime.routing_recent.clear()
    mock_gateway.send = AsyncMock(return_value=None)
    with patch("custom_components.myhome.media_player_source.time.monotonic", return_value=100.0):
        await z21.async_select_source("Streamer")
    assert z21._selected_source_while_off == 2
    assert runtime.routing_recent["*16*3*122##"] == 100.0

    # Wake + _apply_default_source(pending=2, coalesce=False) fails on async NACK future
    f_src: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    f_route: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mock_gateway.send = AsyncMock(side_effect=[None, None, f_src, f_route])
    with patch("custom_components.myhome.media_player_source.time.monotonic", return_value=102.0):
        await z21.async_turn_on()
    setattr(f_route, "_gateway_nack", True)
    f_src.set_result(102.0)
    f_route.set_result(102.0)
    await asyncio.sleep(0)
    assert "*16*3*122##" not in runtime.routing_recent

    # Immediate coalesce=True retry at t=103.0 (< 100.0 + 8.0) MUST send *16*3*122##!
    mock_gateway.send = AsyncMock(return_value=None)
    with patch("custom_components.myhome.media_player_source.time.monotonic", return_value=103.0):
        await z21.async_select_source("Streamer")
    retry_frames = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*3*122##" in retry_frames


@pytest.mark.asyncio
async def test_wake_echo_cleared_on_unjoin_handover_park_and_guarded_on_wake_rollback(
    hass, mock_gateway
):
    """PR #1078 audit MEDIUM #4: wake-echo cleared on unjoin handover & park; wake rollback guarded."""
    import time

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    z11 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.audio_zone_11")
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON
    mock_gateway.send = AsyncMock(return_value=None)

    assert await pool.claim(z11.entity_id, preferred_source=2, environment="1") is not None
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"
    await pool.add_member(z11.entity_id, z21.entity_id, "2")

    # 4a-i. async_unjoin_player() leader handover clears wake echo before sending turn_off
    pending_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    z11._wake_off_gen += 1
    z11._wake_off_sent_at = time.monotonic()
    z11._wake_off_pending = True
    z11._stamp_wake_echo_when_written(pending_fut, z11._wake_off_gen)
    assert z11._is_wake_echo() is True

    await z11.async_unjoin_player()
    assert z11._wake_off_pending is False
    assert z11._wake_off_sent_at is None
    assert z11._is_wake_echo() is False
    # Late resolution of the old wake OFF future must not resurrect the window
    pending_fut.set_result(time.monotonic())
    await asyncio.sleep(0)
    assert z11._wake_off_sent_at is None

    # 4a-ii. _async_park_group() clears wake echo on leader & members so OFF echo hits
    #        PARKED_CONFIRM_OFF (marking _status_seen) instead of WAKE_ECHO_OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.add_member(z21.entity_id, z11.entity_id, "1")
    for z in (z21, z11):
        z._attr_state = MediaPlayerState.ON
        z._status_seen = False
        z._wake_off_gen += 1
        z._wake_off_sent_at = time.monotonic()
        z._wake_off_pending = True
        assert z._is_wake_echo() is True

    await z21._async_park_group()
    assert z21._parked is True and z11._parked is True
    assert z21._is_wake_echo() is False and z11._is_wake_echo() is False

    off_z21 = MagicMock(
        where="21", is_source_event=False, is_on=False, is_off=True, volume=None, who="16"
    )
    off_z11 = MagicMock(
        where="11", is_source_event=False, is_on=False, is_off=True, volume=None, who="16"
    )
    z21.handle_event(off_z21)
    z11.handle_event(off_z11)
    assert z21._status_seen is True and z11._status_seen is True
    assert pool.get_members(z21.entity_id) == [z11.entity_id]

    # 4b. _async_wake_zone() failure rollback does NOT clobber a newer concurrent wake's
    #     wake-echo window or _parked state
    wake1_started = asyncio.Event()
    wake1_fail = asyncio.Event()
    send_calls = 0

    async def _interleaved_wake_send(cmd):
        nonlocal send_calls
        send_calls += 1
        if send_calls == 1:
            wake1_started.set()
            await wake1_fail.wait()
            raise RuntimeError("stale wake 1 failed")
        return None

    z21._attr_state = MediaPlayerState.OFF
    z21._parked = True
    mock_gateway.send = AsyncMock(side_effect=_interleaved_wake_send)

    t_wake1 = asyncio.create_task(z21._async_wake_zone())
    await wake1_started.wait()
    # Newer concurrent wake 2 completes while wake 1 is still stuck on turn_off
    await z21._async_wake_zone()
    wake2_gen = z21._wake_off_gen
    wake2_ts = z21._wake_off_sent_at
    assert wake2_ts is not None
    assert z21._parked is False
    assert z21._is_wake_echo() is True

    # Now wake 1 fails — must NOT clear wake 2's echo or restore _parked=True!
    wake1_fail.set()
    with pytest.raises(RuntimeError, match="stale wake 1 failed"):
        await t_wake1
    assert z21._wake_off_gen == wake2_gen
    assert z21._wake_off_sent_at == wake2_ts
    assert z21._is_wake_echo() is True
    assert z21._parked is False

    # Conversely, when no newer wake intervened (_wake_off_gen == wake_gen), failure rolls back
    z21._attr_state = MediaPlayerState.OFF
    z21._parked = True
    mock_gateway.send = AsyncMock(side_effect=RuntimeError("sole wake failed"))
    with pytest.raises(RuntimeError, match="sole wake failed"):
        await z21._async_wake_zone()
    assert z21._parked is True
    assert z21._is_wake_echo() is False
    await pool.release(z21.entity_id)


@pytest.mark.asyncio
async def test_round3_audit_cross_zone_join_park_and_handover(hass, mock_gateway):
    """PR #1078 Round-3 audit (#1-#4): cross-zone join locking, turn_off defense, park, handover."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 2, "media_player.dec2": 3})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    z11 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.audio_zone_11")
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.audio_zone_21")
    z31 = _create_test_zone(hass, mock_gateway, runtime, "31", "media_player.audio_zone_31")
    opts = {
        CONF_SOURCE_NAME.format(2): "Streamer1",
        CONF_SOURCE_NAME.format(3): "Streamer2",
    }
    for z in (z11, z21, z31):
        z._options = lambda: opts
        z._attr_state = MediaPlayerState.ON
    mock_gateway.send = AsyncMock(return_value=None)

    # R3-1a. Cross-zone z31.async_join_players([z21]) during z21.async_turn_off() waits for
    #        z21's _teardown_lock -> no double-stop, no mid-stop unassign, z21 stays in z31 group
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    z21._active_decoder = "media_player.dec1"
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    assert await pool.claim(z31.entity_id, preferred_source=3, environment="3") is not None
    z31._active_decoder = "media_player.dec2"
    hass.states.async_set("media_player.dec2", MediaPlayerState.PLAYING)

    stop_started = asyncio.Event()
    stop_release = asyncio.Event()

    async def _slow_stop(_dec_id):
        stop_started.set()
        await stop_release.wait()

    with (
        patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop),
        patch.object(z31, "_async_stop_decoder", new_callable=AsyncMock) as z31_stop_mock,
    ):
        t_off = asyncio.create_task(z21.async_turn_off())
        await stop_started.wait()
        t_join = asyncio.create_task(z31.async_join_players([z21.entity_id]))
        await asyncio.sleep(0)
        assert not t_join.done()
        assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
        z31_stop_mock.assert_not_awaited()
        stop_release.set()
        await asyncio.gather(t_off, t_join)

    z31_stop_mock.assert_not_awaited()
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert pool.get_leader(z21.entity_id) == z31.entity_id
    assert z21._attr_state == MediaPlayerState.ON
    await pool.release(z31.entity_id)
    z31._active_decoder = None

    # R3-1b. Concurrent opposite-direction joins acquire locks in canonical sorted order (no deadlock)
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    z21._active_decoder = "media_player.dec1"
    assert await pool.claim(z31.entity_id, preferred_source=3, environment="3") is not None
    z31._active_decoder = "media_player.dec2"
    with (
        patch.object(z21, "_async_stop_decoder", new_callable=AsyncMock),
        patch.object(z31, "_async_stop_decoder", new_callable=AsyncMock),
    ):
        async with asyncio.timeout(2.0):
            await asyncio.gather(
                z21.async_join_players([z31.entity_id]),
                z31.async_join_players([z21.entity_id]),
            )
    await pool.release(z21.entity_id)
    await pool.release(z31.entity_id)
    z21._active_decoder = None
    z31._active_decoder = None

    # R3-1c. Defense-in-depth in _async_handle_turn_off() finally: if pool.set_group() bypasses
    #        _teardown_lock and moves z21 into z31's group mid-stop, finally does NOT kick z21 out
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    z21._active_decoder = "media_player.dec1"
    assert await pool.claim(z31.entity_id, preferred_source=3, environment="3") is not None
    z31._active_decoder = "media_player.dec2"
    stop_started.clear()
    stop_release.clear()

    with patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop):
        t_off_bypass = asyncio.create_task(z21.async_turn_off())
        await stop_started.wait()
        await pool.set_group(z31.entity_id, {z21.entity_id: "2"})
        stop_release.set()
        await t_off_bypass

    assert pool.get_leader(z21.entity_id) == z31.entity_id
    await pool.release(z31.entity_id)
    z31._active_decoder = None

    # Defense-in-depth for _async_drop_leader_on_source_change_locked when pool.set_group bypasses
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)
    assert await pool.claim(z21.entity_id, preferred_source=2, environment="2") is not None
    z21._active_decoder = "media_player.dec1"
    assert await pool.claim(z31.entity_id, preferred_source=3, environment="3") is not None
    z31._active_decoder = "media_player.dec2"
    stop_started.clear()
    stop_release.clear()

    with patch.object(z21, "_async_stop_decoder", side_effect=_slow_stop):
        t_drop_bypass = asyncio.create_task(z21._async_drop_leader_on_source_change(pool, 1, "2"))
        await stop_started.wait()
        await pool.set_group(z31.entity_id, {z21.entity_id: "2"})
        stop_release.set()
        await t_drop_bypass

    assert pool.get_leader(z21.entity_id) == z31.entity_id
    await pool.release(z31.entity_id)
    z31._active_decoder = None

    # R3-3a. _async_park_group() acquires _teardown_lock BEFORE setting _turning_off so an
    #        arriving async_turn_off() is NOT dropped, and re-validates _turning_off inside lock
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    assert await pool.claim(z11.entity_id, preferred_source=2, environment="1") is not None
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON
    await pool.add_member(z11.entity_id, z21.entity_id, "2")
    mock_gateway.send.reset_mock()

    async with z11._teardown_lock:
        t_park = asyncio.create_task(z11._async_park_group())
        await asyncio.sleep(0)
        # _turning_off MUST still be False while waiting for _teardown_lock!
        assert z11._turning_off is False
        t_off_real = asyncio.create_task(z11.async_turn_off())
        await asyncio.sleep(0)
        assert z11._turning_off is True
    await asyncio.gather(t_park, t_off_real)

    # Real turn_off handed leadership to z21 instead of being dropped; z11 was NOT parked!
    assert z11._parked is False
    assert z21._parked is False
    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"

    # R3-3b. _async_park_group() re-validates OFF / _wake_pending / empty members / playing state
    z21._attr_state = MediaPlayerState.ON
    await pool.add_member(z21.entity_id, z31.entity_id, "3")
    mock_gateway.send.reset_mock()

    # Playing decoder -> must NOT park
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    await z21._async_park_group()
    assert z21._parked is False and z31._parked is False

    # _wake_pending -> must NOT park
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    z21._wake_pending = True
    await z21._async_park_group()
    assert z21._parked is False
    z21._wake_pending = False

    # Already OFF -> must NOT park
    z21._attr_state = MediaPlayerState.OFF
    await z21._async_park_group()
    assert z21._parked is False
    z21._attr_state = MediaPlayerState.ON

    # Disbanded group (no members) -> must NOT park
    await pool.remove_group_member(z31.entity_id)
    await z21._async_park_group()
    assert z21._parked is False
    mock_gateway.send.assert_not_called()

    # R3-4a. _async_hand_over_leadership_locked() re-reads live pool.get_members() inside lock
    await pool.add_member(z21.entity_id, z11.entity_id, "1")
    await pool.add_member(z21.entity_id, z31.entity_id, "3")
    z21._attr_state = MediaPlayerState.ON
    mock_gateway.send.reset_mock()
    async with z21._teardown_lock:
        # Snapshot outside lock has [z11, z31]; z11 leaves while z21 waits on _teardown_lock
        t_unjoin = asyncio.create_task(z21.async_unjoin_player())
        await asyncio.sleep(0)
        await pool.remove_group_member(z11.entity_id)
    await t_unjoin
    assert pool.owned_decoder(z31.entity_id) == "media_player.dec1"
    assert pool.owned_decoder(z11.entity_id) is None

    # R3-4b. Group emptied while waiting on _teardown_lock -> handover aborts cleanly
    await pool.add_member(z31.entity_id, z11.entity_id, "1")
    z31._attr_state = MediaPlayerState.ON
    mock_gateway.send.reset_mock()
    async with z31._teardown_lock:
        t_unjoin_empty = asyncio.create_task(z31.async_unjoin_player())
        await asyncio.sleep(0)
        await pool.remove_group_member(z11.entity_id)
    await t_unjoin_empty
    mock_gateway.send.assert_not_called()
    assert pool.owned_decoder(z31.entity_id) == "media_player.dec1"

    # R3-4c. Live members non-empty but transfer_leadership returns None -> returns cleanly
    await pool.add_member(z31.entity_id, z11.entity_id, "1")
    with patch.object(pool, "transfer_leadership", AsyncMock(return_value=None)):
        await z31._async_hand_over_leadership(pool, [z11.entity_id])
    mock_gateway.send.assert_not_called()
    assert z31._turning_off is False
    await pool.release(z31.entity_id)


@pytest.mark.asyncio
async def test_exclusive_playback_silences_stray_on_same_source_co_env_and_preserves_others(
    hass, mock_gateway
):
    """Starting playback silences stray ON rooms on the same source or target env before audio starts."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec_s2": 2, "media_player.dec_s3": 3})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec_s2", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec_s3", MediaPlayerState.IDLE)

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_NAME.format(3): "WiiM",
        CONF_SOURCE_DEFAULTS: {"4": 2},
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    def _mk(where: str, eid: str) -> MyHOMEMediaPlayer:
        z = _create_test_zone(hass, mock_gateway, runtime, where, eid)
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        return z

    # Leader (35) + group member (36) in Env 3
    z35 = _mk("35", "media_player.slaapkamer")
    z36 = _mk("36", "media_player.badkamer")
    # Co-env stray ON room (37) in Env 3 listening to Radio -> Env 3 will switch to S2 so must silence
    z37 = _mk("37", "media_player.dressing")
    z37._attr_state = MediaPlayerState.ON
    z37._attr_source = "Radio"
    # Stray ON room (22, Env 2) explicitly on Source 2 with pending_off_task
    z22 = _mk("22", "media_player.keuken")
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"
    pending_task = MagicMock()
    z22._pending_off_task = pending_task
    # Stray ON room (41, Env 4) with unknown _attr_source and default source 2
    z41 = _mk("41", "media_player.bureau")
    z41._attr_state = MediaPlayerState.ON
    z41._attr_source = None
    # Stray ON room (51, Env 5) with unconfigured label but _confirmed_hw_source == 2
    z51 = _mk("51", "media_player.hall")
    z51._attr_state = MediaPlayerState.ON
    z51._attr_source = "Source 2 (not configured)"
    z51._confirmed_hw_source = 2
    # Unrelated Radio room (17, Env 1) -> MUST stay ON!
    z17 = _mk("17", "media_player.living")
    z17._attr_state = MediaPlayerState.ON
    z17._attr_source = "Radio"
    # Active stream on another decoder (61, Env 6 on S3) -> MUST stay ON!
    z61 = _mk("61", "media_player.terras")
    z61._attr_state = MediaPlayerState.ON
    z61._attr_source = "WiiM"
    await pool.claim(z61.entity_id, preferred_source=3, environment="6")
    z61._active_decoder = "media_player.dec_s3"
    hass.states.async_set("media_player.dec_s3", MediaPlayerState.PLAYING)
    # Parked room (18, Env 1) -> amp already OFF, MUST NOT send redundant OFF
    z18 = _mk("18", "media_player.salon")
    z18._attr_state = MediaPlayerState.OFF
    z18._parked = True
    z18._attr_source = "Cambridge"

    await z35.async_join_players([z36.entity_id])
    mock_gateway.send.reset_mock()

    sent_before_play: list[str] = []

    async def _fake_service(domain, service, data=None, blocking=False, **kwargs):
        if domain == "media_player" and service == "play_media":
            sent_before_play.extend(str(c.args[0]) for c in mock_gateway.send.call_args_list)

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service):
        await z35.async_play_media("music", "http://example.invalid/stream.mp3")

    # Stray ON zones on S2 (22, 41, 51) + co-env ON room (37) silenced BEFORE play_media
    for where in ("22", "37", "41", "51"):
        assert f"*16*13*{where}##" in sent_before_play
    pending_task.cancel.assert_called_once()
    for z in (z22, z37, z41, z51):
        assert z._attr_state == MediaPlayerState.OFF
        assert z._bus_wake_seq == 0

    # Radio room (17), other-decoder room (61), and parked room (18) were untouched
    all_sent = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*13*17##" not in all_sent
    assert "*16*13*61##" not in all_sent
    assert "*16*13*18##" not in all_sent
    assert z17._attr_state == MediaPlayerState.ON
    assert z61._attr_state == MediaPlayerState.ON
    assert z18._parked is False
    assert z18._attr_state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_exclusive_playback_async_media_play_resumes_silencing_stray_and_skips_member(
    hass, mock_gateway
):
    """Resuming a leader via async_media_play() bumps claim_seq and silences stray ON rooms; members skip."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", MediaPlayerState.IDLE)

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    def _mk(where: str, eid: str) -> MyHOMEMediaPlayer:
        z = _create_test_zone(hass, mock_gateway, runtime, where, eid)
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        return z

    leader = _mk("35", "media_player.leader")
    member = _mk("36", "media_player.member")
    stray = _mk("22", "media_player.stray")
    radio = _mk("17", "media_player.radio_room")

    await pool.claim(leader.entity_id, preferred_source=2, environment="3")
    await pool.add_member(leader.entity_id, member.entity_id, "3")
    leader._active_decoder = "media_player.dec"
    hass.states.async_set("media_player.dec", MediaPlayerState.PAUSED)
    leader._attr_state = MediaPlayerState.OFF
    leader._parked = True
    member._attr_state = MediaPlayerState.OFF
    member._parked = True

    stray._attr_state = MediaPlayerState.ON
    stray._attr_source = "Cambridge"
    stray._bus_wake_seq = pool.next_seq()
    radio._attr_state = MediaPlayerState.ON
    radio._attr_source = "Radio"

    # Calling async_media_play on a member must NOT silence stray rooms or bump claim_seq
    epoch_before = pool.claim_seq("media_player.dec")
    mock_gateway.send.reset_mock()
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await member.async_media_play()
    assert pool.claim_seq("media_player.dec") == epoch_before
    assert stray._attr_state == MediaPlayerState.ON

    # Calling async_media_play on the leader bumps claim_seq and silences stray before resume
    mock_gateway.send.reset_mock()
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await leader.async_media_play()
    assert pool.claim_seq("media_player.dec") > stray._bus_wake_seq
    assert stray._attr_state == MediaPlayerState.OFF
    assert radio._attr_state == MediaPlayerState.ON
    sent = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*13*22##" in sent
    assert "*16*13*17##" not in sent


@pytest.mark.asyncio
async def test_exclusive_playback_passive_group_stray_zones_and_concurrency_guards(
    hass, mock_gateway
):
    """Cover passive-group cleanup, teardown-lock races, send failures, timeout futures, and fallback off."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", MediaPlayerState.IDLE)

    opts = {CONF_SOURCE_NAME.format(1): "Radio", CONF_SOURCE_NAME.format(2): "Cambridge"}
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    def _mk(where: str, eid: str) -> MyHOMEMediaPlayer:
        z = _create_test_zone(hass, mock_gateway, runtime, where, eid)
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        return z

    leader = _mk("35", "media_player.leader")
    p_lead = _mk("21", "media_player.p_lead")
    p_mem = _mk("22", "media_player.p_mem")
    p_mem2 = _mk("23", "media_player.p_mem2")
    p_radio_lead = _mk("17", "media_player.p_radio_lead")
    p_stray_mem = _mk("41", "media_player.p_stray_mem")

    # 1. runtime is None / unowned decoder / claim_gen mismatch -> early returns
    no_rt = MyHOMEMediaPlayer(
        hass=hass,
        name="NoRT",
        entity_name=None,
        device_id="99#16",
        who="16",
        where="99",
        manufacturer="BTicino",
        model="Audio System",
        gateway=mock_gateway,
    )
    no_rt.entity_id = "media_player.no_rt"
    await no_rt._async_silence_stray_zones_on_source(pool, "media_player.dec", 2, route=True)
    no_rt._schedule_displaced_fallback_off(pool, ["media_player.p_lead"])

    await leader._async_silence_stray_zones_on_source(pool, "media_player.dec", 2, route=True)
    await pool.claim(leader.entity_id, preferred_source=2, environment="3")
    leader._active_decoder = "media_player.dec"
    leader._claim_gen = 5
    await leader._async_silence_stray_zones_on_source(
        pool, "media_player.dec", 2, route=True, claim_gen=4
    )

    # 2. Passive leader (p_lead -> p_mem) + passive member (p_radio_lead on Radio -> p_stray_mem on S2)
    await pool.add_member(p_lead.entity_id, p_mem.entity_id, "2")
    await pool.add_member(p_radio_lead.entity_id, p_stray_mem.entity_id, "4")
    p_lead._attr_state = MediaPlayerState.ON
    p_lead._attr_source = "Cambridge"
    p_mem._attr_state = MediaPlayerState.ON
    p_mem._attr_source = "Cambridge"
    p_radio_lead._attr_state = MediaPlayerState.ON
    p_radio_lead._attr_source = "Radio"
    p_stray_mem._attr_state = MediaPlayerState.ON
    p_stray_mem._attr_source = "Cambridge"

    await leader._async_silence_stray_zones_on_source(
        pool, "media_player.dec", 2, route=True, claim_gen=5
    )
    assert p_lead._attr_state == MediaPlayerState.OFF
    assert p_mem._attr_state == MediaPlayerState.OFF
    assert p_stray_mem._attr_state == MediaPlayerState.OFF
    assert p_radio_lead._attr_state == MediaPlayerState.ON
    assert pool.is_leader(p_lead.entity_id) is False
    assert pool.get_leader(p_stray_mem.entity_id) is None

    # 3. Race while waiting on zone._teardown_lock: zone turns off before lock acquired -> skipped
    p_mem2._attr_state = MediaPlayerState.ON
    p_mem2._attr_source = "Cambridge"
    mock_gateway.send.reset_mock()
    async with p_mem2._teardown_lock:
        task = asyncio.create_task(
            leader._async_silence_stray_zones_on_source(
                pool, "media_player.dec", 2, route=True, claim_gen=5
            )
        )
        await asyncio.sleep(0)
        p_mem2._attr_state = MediaPlayerState.OFF
    await task
    mock_gateway.send.assert_not_called()

    # 4. Race while waiting on zone._teardown_lock: leader loses claim_gen -> breaks inside lock
    p_mem2._attr_state = MediaPlayerState.ON
    p_mem2._attr_source = "Cambridge"
    async with p_mem2._teardown_lock:
        task2 = asyncio.create_task(
            leader._async_silence_stray_zones_on_source(
                pool, "media_player.dec", 2, route=True, claim_gen=5
            )
        )
        await asyncio.sleep(0)
        leader._claim_gen = 6
    await task2
    mock_gateway.send.assert_not_called()
    assert p_mem2._attr_state == MediaPlayerState.ON

    # 5. Lost claim_gen between candidates in outer loop -> breaks before next zone
    p_lead._attr_state = MediaPlayerState.ON
    p_lead._attr_source = "Cambridge"
    p_mem._attr_state = MediaPlayerState.ON
    p_mem._attr_source = "Cambridge"

    async def _send_and_bump(cmd):
        leader._claim_gen = 7
        return None

    mock_gateway.send = AsyncMock(side_effect=_send_and_bump)
    await leader._async_silence_stray_zones_on_source(
        pool, "media_player.dec", 2, route=True, claim_gen=6
    )
    assert p_lead._attr_state == MediaPlayerState.OFF
    assert p_mem._attr_state == MediaPlayerState.ON

    # 6. send() failure leaves zone ON, resets _turning_off, and does not raise
    mock_gateway.send = AsyncMock(side_effect=RuntimeError("bus error"))
    await leader._async_silence_stray_zones_on_source(
        pool, "media_player.dec", 2, route=True, claim_gen=7
    )
    assert p_mem._attr_state == MediaPlayerState.ON
    assert p_mem._turning_off is False

    # 7. Unresolved off_future times out non-fatally and logs debug
    never_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mock_gateway.send = AsyncMock(return_value=never_fut)

    async def _fast_wait(futs, timeout=None):
        return set(), set(futs)

    with patch("custom_components.myhome.media_player_group.asyncio.wait", side_effect=_fast_wait):
        await leader._async_silence_stray_zones_on_source(
            pool, "media_player.dec", 2, route=True, claim_gen=7
        )
    assert p_mem._attr_state == MediaPlayerState.OFF
    never_fut.set_exception(RuntimeError("late nack"))
    await asyncio.sleep(0)

    # 8. Displaced zone with route=False and unknown source is still silenced via displaced_ids
    p_unrouted = _mk("45", "media_player.p_unrouted")
    p_unrouted._options = lambda: {}
    p_unrouted._attr_state = MediaPlayerState.ON
    p_unrouted._attr_source = None
    p_unrouted._confirmed_hw_source = None
    mock_gateway.send = AsyncMock(return_value=None)
    await leader._async_silence_stray_zones_on_source(
        pool,
        "media_player.dec",
        2,
        route=False,
        displaced_ids=[p_unrouted.entity_id],
        claim_gen=7,
    )
    assert p_unrouted._attr_state == MediaPlayerState.OFF

    # 9. Step-2 decoder wake timeout triggers _schedule_displaced_fallback_off so displaced zone isn't stranded
    await pool.release(leader.entity_id)
    p_old = _mk("18", "media_player.p_old")
    p_old._attr_state = MediaPlayerState.ON
    p_old._attr_source = "Cambridge"
    await pool.claim(p_old.entity_id, preferred_source=2, environment="1")
    p_old._active_decoder = "media_player.dec"
    p_old.async_write_ha_state()
    hass.states.async_set(p_old.entity_id, MediaPlayerState.PAUSED)
    hass.states.async_set("media_player.dec", MediaPlayerState.OFF)

    with (
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch("custom_components.myhome.media_player.asyncio.sleep", new=AsyncMock()),
    ):
        with pytest.raises(HomeAssistantError):
            await leader.async_play_media("music", "http://example.invalid/stream.mp3")
    assert p_old._pending_off_task is not None
    # Re-calling fallback skips already-pending / already-off / non-existent zones cleanly
    leader._schedule_displaced_fallback_off(
        pool, [p_old.entity_id, p_mem.entity_id, "media_player.missing"]
    )
    p_old._cancel_pending_off()

    # 10. _reconcile_pool_loss(schedule_off=True) (used by async_join_players) schedules delayed-off
    p_old._attr_state = MediaPlayerState.ON
    p_old._parked = False
    p_old._active_decoder = "media_player.dec"
    reconciled = leader._reconcile_pool_loss(pool, schedule_off=True)
    assert reconciled == {p_old.entity_id}
    assert p_old._pending_off_task is not None
    p_old._cancel_pending_off()


@pytest.mark.asyncio
async def test_auto_join_epoch_guard_blocks_preexisting_on_and_preserves_wall_button_579(
    hass, mock_gateway
):
    """Pre-existing ON rooms never auto-join when decoder goes PLAYING; post-claim wall activations do."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.streamer": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.streamer", MediaPlayerState.IDLE)

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"2": 2, "3": 2},
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    leader = _create_test_zone(hass, mock_gateway, runtime, "35", "media_player.slaapkamer")
    keuken = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.keuken")
    badkamer = _create_test_zone(hass, mock_gateway, runtime, "36", "media_player.badkamer")
    for z in (leader, keuken, badkamer):
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        z._mark_status_seen()
        z._track_decoders()

    # 1. Keuken was turned ON BEFORE leader claimed the decoder (e.g. earlier intercom / wall press)
    keuken.handle_event(OWNSoundEvent.parse("*16*3*22##"))
    await hass.async_block_till_done()
    assert keuken._bus_wake_seq > 0

    # Leader claims decoder -> claim_seq advances strictly past keuken._bus_wake_seq
    await pool.claim(leader.entity_id, preferred_source=2, environment="3")
    leader._active_decoder = "media_player.streamer"
    leader._attr_state = MediaPlayerState.ON
    assert pool.claim_seq("media_player.streamer") > keuken._bus_wake_seq

    # Redundant F441M re-broadcast of the SAME source (*16*3*122##) must NOT advance keuken._bus_wake_seq
    keuken._attr_source = "Cambridge"
    prev_seq = keuken._bus_wake_seq
    keuken.handle_event(OWNSoundEvent.parse("*16*3*122##"))
    assert keuken._bus_wake_seq == prev_seq

    # Decoder transitions IDLE -> PLAYING: pre-existing ON keuken must NOT auto-join!
    old_st = hass.states.get("media_player.streamer")
    hass.states.async_set("media_player.streamer", MediaPlayerState.PLAYING)
    new_st = hass.states.get("media_player.streamer")
    keuken._async_decoder_state_changed(
        Event(
            "state_changed",
            EventStateChangedData(
                entity_id="media_player.streamer", old_state=old_st, new_state=new_st
            ),
        )
    )
    await hass.async_block_till_done()
    assert pool.get_leader(keuken.entity_id) is None
    assert leader.group_members is None

    # 2. Post-claim wall switch source change (Radio -> Cambridge) DOES bump _bus_wake_seq & auto-join
    badkamer._attr_state = MediaPlayerState.ON
    badkamer._attr_source = "Radio"
    badkamer.handle_event(OWNSoundEvent.parse("*16*3*132##"))
    await hass.async_block_till_done()
    assert badkamer._bus_wake_seq > pool.claim_seq("media_player.streamer")
    assert pool.get_leader(badkamer.entity_id) == leader.entity_id

    # 3. WAKE_ON while _turning_off does NOT bump _bus_wake_seq; PARKED_CONFIRM_OFF clears it
    keuken._turning_off = True
    keuken._bus_wake_seq = 0
    keuken.handle_event(OWNSoundEvent.parse("*16*3*22##"))
    assert keuken._bus_wake_seq == 0
    keuken._turning_off = False

    badkamer._parked = True
    badkamer.handle_event(OWNSoundEvent.parse("*16*13*36##"))
    assert badkamer._bus_wake_seq == 0


@pytest.mark.asyncio
async def test_confirmed_hw_source_tracking_shared_hooks_and_source_off_listener(
    hass, mock_gateway
):
    """Verify _confirmed_hw_source lifecycle, ZoneBase shared hooks, and source_off_cache_listener."""
    from custom_components.myhome.media_player_routing import source_off_cache_listener

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    opts = {CONF_SOURCE_NAME.format(1): "Radio", CONF_SOURCE_NAME.format(2): "Cambridge"}
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.z22")
    z23 = _create_test_zone(hass, mock_gateway, runtime, "23", "media_player.z23")
    z24 = _create_test_zone(hass, mock_gateway, runtime, "24", "media_player.z24")
    z35 = _create_test_zone(hass, mock_gateway, runtime, "35", "media_player.z35")
    for z in (z22, z23, z24, z35):
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)

    # 1. Shared hooks on ZoneBase (reused by #1079 and #1081)
    assert z22._matrix_environment() == "2"
    assert str(z22._cmd_turn_off()) == "*16*13*22##"
    assert str(z22._cmd_request_volume()) == "*#16*22*1##"

    # 2. _route_to while ON sets _confirmed_hw_source on self & co-env ON sibling, clears co-env OFF sibling
    z22._attr_state = MediaPlayerState.ON
    z23._attr_state = MediaPlayerState.ON
    z23._confirmed_hw_source = 1
    z24._attr_state = MediaPlayerState.OFF
    z24._confirmed_hw_source = 1
    z35._attr_state = MediaPlayerState.ON
    z35._confirmed_hw_source = 1

    await z22._route_to(2)
    assert z22._confirmed_hw_source == 2
    assert z23._confirmed_hw_source == 2
    assert z24._confirmed_hw_source is None
    assert z35._confirmed_hw_source == 1

    # 3. Failed async write future rolls back _confirmed_hw_source on self AND co-env ON siblings
    f1: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    f2: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mock_gateway.send = AsyncMock(side_effect=[f1, f2])
    runtime.routing_recent.clear()
    await z22._route_to(2, coalesce=False)
    assert z22._confirmed_hw_source == 2
    assert z23._confirmed_hw_source == 2
    f2.cancel()
    await asyncio.sleep(0)
    assert z22._confirmed_hw_source is None
    assert z23._confirmed_hw_source is None

    # 4. Bus routing while ON sets _confirmed_hw_source; while OFF clears mismatched confirmed source; S5 clears
    z22.handle_event(OWNSoundEvent.parse("*16*3*122##"))
    assert z22._confirmed_hw_source == 2
    z24._confirmed_hw_source = 1
    z24.handle_event(OWNSoundEvent.parse("*16*3*122##"))
    assert z24._confirmed_hw_source is None
    z22.handle_event(OWNSoundEvent.parse("*16*3*125##"))
    assert z22._confirmed_hw_source is None

    # 5. async_select_source while OFF clears _confirmed_hw_source on self AND mismatched co-env siblings
    mock_gateway.send = AsyncMock(return_value=None)
    z22._attr_state = MediaPlayerState.ON
    z22._confirmed_hw_source = 2
    z24._attr_state = MediaPlayerState.OFF
    z24._confirmed_hw_source = 2
    await z24.async_select_source("Radio")
    assert z24._confirmed_hw_source is None
    assert z22._confirmed_hw_source is None
    assert z35._confirmed_hw_source == 1

    # 6. source_off_cache_listener clears _confirmed_hw_source only on matching source
    z22._confirmed_hw_source = 2
    z35._confirmed_hw_source = 1
    runtime.routing_recent["*16*3*102##"] = 100.0
    listener = source_off_cache_listener(runtime.routing_recent, runtime.media_players)
    listener(OWNSoundEvent.parse("*16*13*102##"))
    assert "*16*3*102##" not in runtime.routing_recent
    assert z22._confirmed_hw_source is None
    assert z35._confirmed_hw_source == 1


@pytest.mark.asyncio
async def test_verifier_regressions_displaced_default_source_step2b_fallback_and_wake_seq_guards(
    hass, mock_gateway
):
    """Cover verifier findings #1-#3: displaced default-source mismatch, Step 2b fallback, and WAKE_ON guards."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", MediaPlayerState.IDLE)

    # Env 1 defaults to Source 1 (Radio), while decoder is on Source 2 (Cambridge)
    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"1": 1, "2": 2},
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    def _mk(where: str, eid: str) -> MyHOMEMediaPlayer:
        z = _create_test_zone(hass, mock_gateway, runtime, where, eid)
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        z._track_decoders()
        return z

    z17 = _mk("17", "media_player.displaced_unknown_src")
    z18 = _mk("18", "media_player.displaced_radio")
    z22 = _mk("22", "media_player.status_poll_zone")
    z35 = _mk("35", "media_player.new_leader")

    # Finding #1: Displaced ON zone with unknown bus source & _default_source() == 1 (Radio != 2)
    # MUST still be silenced on takeover; displaced zone bus-confirmed on Radio (1) is skipped.
    await pool.claim(z17.entity_id, preferred_source=2, environment="1")
    await pool.add_member(z17.entity_id, z18.entity_id, "1")
    z17._active_decoder = "media_player.dec"
    z17._attr_state = MediaPlayerState.ON
    z17._attr_source = None
    z17._confirmed_hw_source = None
    z18._attr_state = MediaPlayerState.ON
    z18._attr_source = "Radio"
    hass.states.async_set(z17.entity_id, MediaPlayerState.PAUSED)
    hass.states.async_set("media_player.dec", MediaPlayerState.PAUSED)

    mock_gateway.send.reset_mock()
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z35.async_play_media("music", "http://example.invalid/stream.mp3")

    sent = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*13*17##" in sent
    assert z17._attr_state == MediaPlayerState.OFF
    assert "*16*13*18##" not in sent
    assert z18._attr_state == MediaPlayerState.ON
    assert z18._pending_off_task is None

    # Finding #2: Step 2b send() failure on a displaced zone falls back to delayed-off via finally
    await pool.release(z35.entity_id)
    z35._active_decoder = None
    hass.states.async_set("media_player.dec", MediaPlayerState.IDLE)
    await pool.claim(z17.entity_id, preferred_source=2, environment="1")
    z17._active_decoder = "media_player.dec"
    z17._attr_state = MediaPlayerState.ON
    z17._attr_source = "Cambridge"
    hass.states.async_set(z17.entity_id, MediaPlayerState.PAUSED)
    hass.states.async_set("media_player.dec", MediaPlayerState.PAUSED)

    async def _fail_z17_off(cmd):
        if str(cmd) == "*16*13*17##":
            raise RuntimeError("transient tx error")
        return None

    mock_gateway.send = AsyncMock(side_effect=_fail_z17_off)
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        await z35.async_play_media("music", "http://example.invalid/stream2.mp3")

    assert z17._attr_state == MediaPlayerState.ON
    assert z17._pending_off_task is not None
    z17._cancel_pending_off()

    # Finding #3: Already-ON zone receiving status-poll *16*3*22## or OFF-zone inside wake echo
    # must NOT bump _bus_wake_seq, whereas volume-up rocker *16*1001*22## DOES bump it.
    z22._mark_status_seen()
    z22._attr_state = MediaPlayerState.ON
    z22._parked = False
    z22._bus_wake_seq = 1
    assert pool.claim_seq("media_player.dec") > z22._bus_wake_seq

    # Status poll / reconnect / HA wake ON echo on already-ON zone -> _bus_wake_seq unchanged
    z22.handle_event(OWNSoundEvent.parse("*16*3*22##"))
    assert z22._bus_wake_seq == 1

    # OFF zone inside active wake echo window -> _bus_wake_seq unchanged
    z22._attr_state = MediaPlayerState.OFF
    z22._wake_off_sent_at = 1e18  # far future monotonic -> _is_wake_echo() is True
    z22._wake_off_pending = True
    z22.handle_event(OWNSoundEvent.parse("*16*3*22##"))
    assert z22._bus_wake_seq == 1
    z22._clear_wake_echo()

    # Physical volume-up rocker (*16*1001*22##) on already-ON zone -> bumps _bus_wake_seq!
    z22.handle_event(OWNSoundEvent.parse("*16*1001*22##"))
    assert z22._bus_wake_seq > pool.claim_seq("media_player.dec")
    for z in (z17, z18, z22, z35):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_auto_join_blocked_on_turn_on_wake_echo_before_default_source(
    hass, mock_gateway
):
    """MEDIUM-1 (a): HA async_turn_on() wake echo before _apply_default_source() must NOT auto-join."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", MediaPlayerState.IDLE)

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"2": 1},  # Env 2 defaults to FM Radio (Source 1)
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    z35 = _create_test_zone(hass, mock_gateway, runtime, "35", "media_player.zone_35")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone_22")
    for z in (z35, z22):
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        z._track_decoders()

    # zone_35 is actively PLAYING on Source 2 (Cambridge)
    await pool.claim(z35.entity_id, preferred_source=2, environment="3")
    z35._active_decoder = "media_player.dec"
    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    hass.states.async_set("media_player.dec", MediaPlayerState.PLAYING)

    # zone_22 is OFF with stale _attr_source="Cambridge" and default source 1 (Radio)
    z22._attr_state = MediaPlayerState.OFF
    z22._attr_source = "Cambridge"
    z22._bus_wake_seq = 0

    orig_apply_default = z22._apply_default_source

    async def _send_with_early_wake_echo(cmd):
        # Gateway echoes *16*3*22## right as _async_wake_zone sends turn_on (while still OFF + _is_wake_echo)
        if str(cmd) == "*16*3*22##":
            z22.handle_event(OWNSoundEvent.parse("*16*3*22##"))
        return None

    async def _apply_default_with_mid_yield_echo():
        # Gateway echoes *16*3*22## after _async_wake_zone set _attr_state=ON, before _route_to(1)
        assert z22._attr_state == MediaPlayerState.ON
        assert z22._attr_source == "Cambridge"
        z22.handle_event(OWNSoundEvent.parse("*16*3*22##"))
        await asyncio.sleep(0)
        # Even a direct call during the window must be blocked by the epoch check
        await z22._async_auto_join_active_stream()
        await orig_apply_default()

    mock_gateway.send = AsyncMock(side_effect=_send_with_early_wake_echo)
    with (
        patch.object(z22, "_apply_default_source", side_effect=_apply_default_with_mid_yield_echo),
        patch.object(
            z22,
            "_async_auto_join_active_stream",
            wraps=z22._async_auto_join_active_stream,
        ) as auto_join_spy,
    ):
        await z22.async_turn_on()
        await hass.async_block_till_done()

    # Only the single explicit direct probe above ran; neither wake echo triggered auto-join
    assert auto_join_spy.call_count == 1
    assert z22._attr_state == MediaPlayerState.ON
    assert z22._attr_source == "Radio"
    assert z22._bus_wake_seq == 0
    assert pool.get_leader(z22.entity_id) is None
    assert z35.group_members is None
    for z in (z35, z22):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_auto_join_blocked_on_same_source_rebroadcast_and_status_poll_while_playing(
    hass, mock_gateway
):
    """MEDIUM-1 (b): Same-source re-broadcast and status poll while PLAYING must NOT auto-join."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec", MediaPlayerState.IDLE)

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"2": 2, "3": 2},
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    z35 = _create_test_zone(hass, mock_gateway, runtime, "35", "media_player.zone_35")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone_22")
    for z in (z35, z22):
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        z._track_decoders()

    # Pre-existing ON zone_22 on Source 2 BEFORE zone_35 claims the decoder
    z22._mark_status_seen()
    z22._attr_source = "Cambridge"
    z22.handle_event(OWNSoundEvent.parse("*16*3*22##"))
    await hass.async_block_till_done()
    pre_claim_seq = z22._bus_wake_seq
    assert pre_claim_seq > 0

    # zone_35 claims decoder and is ALREADY PLAYING on Source 2
    await pool.claim(z35.entity_id, preferred_source=2, environment="3")
    z35._active_decoder = "media_player.dec"
    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    hass.states.async_set("media_player.dec", MediaPlayerState.PLAYING)
    assert pool.claim_seq("media_player.dec") > pre_claim_seq

    with patch.object(
        z22,
        "_async_auto_join_active_stream",
        wraps=z22._async_auto_join_active_stream,
    ) as auto_join_spy:
        # 1. Same-source F441M re-broadcast (*16*3*122##) while PLAYING -> ignored
        z22.handle_event(OWNSoundEvent.parse("*16*3*122##"))
        await hass.async_block_till_done()
        auto_join_spy.assert_not_called()
        assert z22._bus_wake_seq == pre_claim_seq
        assert pool.get_leader(z22.entity_id) is None

        # 2. WAKE_ON status poll (*16*3*22##) on already-ON zone while PLAYING -> ignored
        z22.handle_event(OWNSoundEvent.parse("*16*3*22##"))
        await hass.async_block_till_done()
        auto_join_spy.assert_not_called()
        assert z22._bus_wake_seq == pre_claim_seq
        assert pool.get_leader(z22.entity_id) is None

    # 3. Direct _async_auto_join_active_stream() with stale _bus_wake_seq <= claim_seq -> blocked
    await z22._async_auto_join_active_stream()
    assert pool.get_leader(z22.entity_id) is None
    assert z35.group_members is None

    # 4. Positive control (#579): physical volume-up rocker while PLAYING DOES bump epoch and auto-join
    z22.handle_event(OWNSoundEvent.parse("*16*1001*22##"))
    await hass.async_block_till_done()
    assert z22._bus_wake_seq > pool.claim_seq("media_player.dec")
    assert pool.get_leader(z22.entity_id) == z35.entity_id
    for z in (z35, z22):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_join_players_silences_ungrouped_co_env_on_room_before_routing(
    hass, mock_gateway
):
    """MEDIUM-2: async_join_players() silences ungrouped co-env ON rooms before routing joined members."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec_s2": 2, "media_player.dec_s3": 3})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec_s2", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec_s3", MediaPlayerState.IDLE)

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_NAME.format(3): "WiiM",
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    def _mk(where: str, eid: str) -> MyHOMEMediaPlayer:
        z = _create_test_zone(hass, mock_gateway, runtime, where, eid)
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        z._track_decoders()
        return z

    # Leader z35 (Env 3) + existing member z36 (Env 3) actively playing Source 2
    z35 = _mk("35", "media_player.zone_35")
    z36 = _mk("36", "media_player.zone_36")
    # Env 2 rooms: z21 (OFF, to be joined), z22 (ON on FM Radio — MUST be silenced!),
    # z23 (ON, owned by paused dec_s3 — different decoder, MUST stay untouched!),
    # z24 (OFF, parked — MUST NOT receive redundant OFF).
    z21 = _mk("21", "media_player.zone_21")
    z22 = _mk("22", "media_player.zone_22")
    z23 = _mk("23", "media_player.zone_23")
    z24 = _mk("24", "media_player.zone_24")
    # Env 1 rooms (other env — MUST NEVER be silenced on join, even on Source 2!)
    z17 = _mk("17", "media_player.zone_17")
    z18 = _mk("18", "media_player.zone_18")

    await pool.claim(z35.entity_id, preferred_source=2, environment="3")
    await pool.add_member(z35.entity_id, z36.entity_id, "3")
    z35._active_decoder = "media_player.dec_s2"
    z35._attr_state = MediaPlayerState.ON
    z35._attr_source = "Cambridge"
    z36._attr_state = MediaPlayerState.ON
    z36._attr_source = "Cambridge"
    hass.states.async_set("media_player.dec_s2", MediaPlayerState.PLAYING)

    z21._attr_state = MediaPlayerState.OFF
    z21._attr_source = "Radio"
    z21._confirmed_hw_source = 1

    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Radio"
    z22._bus_wake_seq = pool.next_seq()

    # z23 in Env 2 holds dec_s3 in PAUSED state (so set_group allows Env 2 join, but z23 belongs to dec_s3)
    await pool.claim(z23.entity_id, preferred_source=3, environment="2")
    z23._active_decoder = "media_player.dec_s3"
    z23._attr_state = MediaPlayerState.ON
    z23._attr_source = "WiiM"
    hass.states.async_set("media_player.dec_s3", MediaPlayerState.PAUSED)
    hass.states.async_set(z23.entity_id, MediaPlayerState.PAUSED)

    z24._attr_state = MediaPlayerState.OFF
    z24._parked = True

    z17._attr_state = MediaPlayerState.ON
    z17._attr_source = "Radio"
    z18._attr_state = MediaPlayerState.ON
    z18._attr_source = "Cambridge"

    # Track exact wire ordering and confirm z22 OFF delivery future completes BEFORE *16*3*122##
    sent_frames: list[str] = []
    z22_off_future: asyncio.Future[float] | None = None
    z22_off_done_before_route = False

    async def _tracked_send(cmd):
        nonlocal z22_off_future, z22_off_done_before_route
        frame = str(cmd)
        sent_frames.append(frame)
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        if frame == "*16*13*22##":
            z22_off_future = fut
            asyncio.get_running_loop().call_soon(fut.set_result, 1.0)
        else:
            if frame == "*16*3*122##" and z22_off_future is not None:
                z22_off_done_before_route = z22_off_future.done()
            fut.set_result(1.0)
        return fut

    mock_gateway.send = AsyncMock(side_effect=_tracked_send)
    await z35.async_join_players([z21.entity_id])

    # 1. z22 silenced BEFORE Env 2 routed to Source 2, with OFF delivery future awaited
    assert "*16*13*22##" in sent_frames
    assert "*16*3*122##" in sent_frames
    assert sent_frames.index("*16*13*22##") < sent_frames.index("*16*3*122##")
    assert z22_off_done_before_route is True
    assert z22._attr_state == MediaPlayerState.OFF
    assert z22._bus_wake_seq == 0

    # 2. Replaying bus echoes for OFF + Env-2 route must NOT resurrect or auto-join z22
    z22.handle_event(OWNSoundEvent.parse("*16*13*22##"))
    z22.handle_event(OWNSoundEvent.parse("*16*3*122##"))
    await hass.async_block_till_done()
    assert z22._attr_state == MediaPlayerState.OFF
    assert pool.get_leader(z22.entity_id) is None
    assert z35.group_members == [z35.entity_id, z21.entity_id, z36.entity_id]

    # 3. Existing group member (36), other-env rooms (17, 18), other-decoder room (23), and parked (24) untouched
    for untouched_where in ("17", "18", "23", "24", "36"):
        assert f"*16*13*{untouched_where}##" not in sent_frames
    assert z17._attr_state == MediaPlayerState.ON
    assert z18._attr_state == MediaPlayerState.ON
    assert z23._attr_state == MediaPlayerState.ON
    assert z36._attr_state == MediaPlayerState.ON

    # 4. Passive join without an active decoder (decoder_id=None) also silences co-env ON rooms,
    #    while preserving _GROUP_LEAVE_GRACE for orphaned members in other environments.
    z41 = _mk("41", "media_player.zone_41")
    z42 = _mk("42", "media_player.zone_42")
    z51 = _mk("51", "media_player.zone_51")
    z61 = _mk("61", "media_player.zone_61")
    z41._attr_state = MediaPlayerState.ON
    z41._attr_source = "Radio"
    z51._attr_state = MediaPlayerState.OFF
    z61._attr_state = MediaPlayerState.ON
    z61._attr_source = "Cambridge"
    z42._attr_state = MediaPlayerState.ON
    z42._attr_source = "Cambridge"
    # z51 passively leads z61 (Env 6); when z41 joins z51 (Env 5), z61 is orphaned with grace period,
    # while co-env stray z52 in Env 5 is silenced immediately before *16*3*151##.
    z52 = _mk("52", "media_player.zone_52")
    z52._attr_state = MediaPlayerState.ON
    z52._attr_source = "Cambridge"
    await pool.add_member(z51.entity_id, z61.entity_id, "6")

    sent_frames.clear()
    await z41.async_join_players([z51.entity_id])
    assert "*16*13*52##" in sent_frames
    assert "*16*3*151##" in sent_frames
    assert sent_frames.index("*16*13*52##") < sent_frames.index("*16*3*151##")
    assert z52._attr_state == MediaPlayerState.OFF
    assert "*16*13*61##" not in sent_frames
    assert z61._pending_off_task is not None
    assert z42._attr_state == MediaPlayerState.ON

    for z in (z17, z18, z21, z22, z23, z24, z35, z36, z41, z42, z51, z52, z61):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_route_to_while_off_clears_stale_confirmed_hw_source(hass, mock_gateway):
    """LOW-1: _route_to() while OFF clears mismatched self._confirmed_hw_source and preserves matching."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    opts = {CONF_SOURCE_NAME.format(1): "Radio", CONF_SOURCE_NAME.format(2): "Cambridge"}
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.z21")
    z21._options = lambda: dict(opts)
    z21._gateway_handler.config_entry.options = dict(opts)

    # OFF with stale _confirmed_hw_source=1 routed to source 2 -> cleared to None
    z21._attr_state = MediaPlayerState.OFF
    z21._confirmed_hw_source = 1
    assert await z21._route_to(2) is True
    assert z21._attr_source == "Cambridge"
    assert z21._confirmed_hw_source is None

    # OFF with matching _confirmed_hw_source=2 routed to source 2 -> preserved
    z21._confirmed_hw_source = 2
    assert await z21._route_to(2) is True
    assert z21._confirmed_hw_source == 2


@pytest.mark.asyncio
async def test_get_decoder_attr_companion_vs_primary_precedence(hass, mock_gateway):
    """Gap #5: _get_decoder_attr matches _resolve_playback_state companion-vs-primary precedence."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.cambridge": 1},
        companion_map={"media_player.cambridge": "media_player.cambridge_dlna"},
    )
    runtime.decoder_pool = pool
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.z21")
    z21._attr_state = MediaPlayerState.ON

    # No effective decoder -> None
    assert z21._get_decoder_attr("media_title") is None

    z21._active_decoder = "media_player.cambridge"
    z21._companion_cache = {"media_player.cambridge": "media_player.cambridge_dlna"}

    # Missing hass -> None
    with patch.object(z21, "hass", None):
        assert z21._get_decoder_attr("media_title") is None

    # 1. Companion actively playing -> companion wins; missing attr falls back to primary
    hass.states.async_set(
        "media_player.cambridge",
        MediaPlayerState.PLAYING,
        {"media_title": "Primary Title", "media_artist": "Primary Artist"},
    )
    hass.states.async_set(
        "media_player.cambridge_dlna",
        MediaPlayerState.PLAYING,
        {"media_title": "Companion Title"},
    )
    assert z21._get_decoder_attr("media_title") == "Companion Title"
    assert z21._get_decoder_attr("media_artist") == "Primary Artist"
    assert z21._get_decoder_attr("media_album_name") is None

    # Companion active with missing primary state -> None when companion omits attr
    hass.states.async_remove("media_player.cambridge")
    assert z21._get_decoder_attr("media_artist") is None

    # 2. Primary actively playing, companion idle/off with stale MA metadata -> primary ONLY
    hass.states.async_set(
        "media_player.cambridge",
        MediaPlayerState.PLAYING,
        {"media_title": "Spotify Track"},
    )
    hass.states.async_set(
        "media_player.cambridge_dlna",
        MediaPlayerState.IDLE,
        {
            "media_title": "Stale MA Title",
            "media_content_id": "http://ma:8097/stale_flow.flac",
            "entity_picture": "http://ma:8097/stale.jpg",
        },
    )
    assert z21._get_decoder_attr("media_title") == "Spotify Track"
    assert z21._get_decoder_attr("media_content_id") is None
    assert z21._get_decoder_attr("entity_picture") is None

    # Same when companion is OFF and primary is PAUSED
    hass.states.async_set("media_player.cambridge", MediaPlayerState.PAUSED, {"media_title": "Paused Native"})
    hass.states.async_set("media_player.cambridge_dlna", MediaPlayerState.OFF, {"media_content_id": "http://stale"})
    assert z21._get_decoder_attr("media_title") == "Paused Native"
    assert z21._get_decoder_attr("media_content_id") is None

    # 3. Neither actively playing -> primary first, then fallback to companion
    hass.states.async_set(
        "media_player.cambridge",
        MediaPlayerState.IDLE,
        {"media_title": "Idle Primary"},
    )
    hass.states.async_set(
        "media_player.cambridge_dlna",
        MediaPlayerState.IDLE,
        {"media_title": "Idle Companion", "media_artist": "Companion Fallback Artist"},
    )
    assert z21._get_decoder_attr("media_title") == "Idle Primary"
    assert z21._get_decoder_attr("media_artist") == "Companion Fallback Artist"
    assert z21._get_decoder_attr("media_album_name") is None

    # Neither active and companion state missing -> returns primary attr or None
    hass.states.async_remove("media_player.cambridge_dlna")
    assert z21._get_decoder_attr("media_title") == "Idle Primary"
    assert z21._get_decoder_attr("media_artist") is None


@pytest.mark.asyncio
async def test_decoder_media_properties_mirroring_and_off_guard(hass, mock_gateway):
    """Gaps #2, #4, #7: mirrored media properties, type/range/tz guards, and OFF suppression."""
    from datetime import UTC, datetime, timedelta, timezone

    from homeassistant.components.media_player.const import MediaType

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.squeezelite_1": 1})
    runtime.decoder_pool = pool
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.z21")
    z21._active_decoder = "media_player.squeezelite_1"

    tz_plus2 = timezone(timedelta(hours=2))
    sample_dt = datetime(2026, 10, 16, 12, 30, 0, tzinfo=tz_plus2)
    expected_utc = datetime(2026, 10, 16, 10, 30, 0, tzinfo=UTC)

    hass.states.async_set(
        "media_player.squeezelite_1",
        MediaPlayerState.PLAYING,
        {
            "media_title": "Time",
            "media_artist": "Pink Floyd",
            "media_album_name": "The Dark Side of the Moon",
            "media_content_id": "http://ma:8097/stream/abc.flac",
            "media_content_type": MediaType.MUSIC,
            "media_duration": 245.8,
            "media_position": 42.9,
            "media_position_updated_at": sample_dt,
            "entity_picture": "/api/media_player_proxy/media_player.squeezelite_1?token=abc",
        },
    )

    # Zone OFF -> all 9 mirrored properties return None (including title/artist/album & entity_picture)
    z21._attr_state = MediaPlayerState.OFF
    assert z21.state == MediaPlayerState.OFF
    assert z21._should_mirror_decoder_media() is False
    assert z21.media_title is None
    assert z21.media_artist is None
    assert z21.media_album_name is None
    assert z21.media_content_id is None
    assert z21.media_content_type is None
    assert z21.media_duration is None
    assert z21.media_position is None
    assert z21.media_position_updated_at is None
    assert z21.entity_picture is None

    # Zone ON -> mirrors all 9 properties cleanly with UTC normalization and int coercion
    z21._attr_state = MediaPlayerState.ON
    assert z21._should_mirror_decoder_media() is True
    assert z21.media_title == "Time"
    assert z21.media_artist == "Pink Floyd"
    assert z21.media_album_name == "The Dark Side of the Moon"
    assert z21.media_content_id == "http://ma:8097/stream/abc.flac"
    assert z21.media_content_type == MediaType.MUSIC
    assert z21.media_duration == 245
    assert isinstance(z21.media_duration, int)
    assert z21.media_position == 42
    assert isinstance(z21.media_position, int)
    assert z21.media_position_updated_at == expected_utc
    assert z21.media_position_updated_at.tzinfo == UTC
    assert z21.entity_picture == "/api/media_player_proxy/media_player.squeezelite_1?token=abc"

    # Subclass / hook override (_should_mirror_decoder_media() -> False while PLAYING, e.g. #1079)
    with patch.object(z21, "_should_mirror_decoder_media", return_value=False):
        assert z21.state == MediaPlayerState.PLAYING
        assert z21.media_title is None
        assert z21.media_artist is None
        assert z21.media_album_name is None
        assert z21.media_content_id is None
        assert z21.media_content_type is None
        assert z21.media_duration is None
        assert z21.media_position is None
        assert z21.media_position_updated_at is None
        assert z21.entity_picture is None

    # ISO string tz-aware timestamp + radio content type + zero position + int duration
    hass.states.async_set(
        "media_player.squeezelite_1",
        MediaPlayerState.PLAYING,
        {
            "media_content_id": "http://radio.example/live.mp3",
            "media_content_type": "radio",
            "media_duration": 180,
            "media_position": 0,
            "media_position_updated_at": "2026-10-16T12:30:00+02:00",
        },
    )
    assert z21.media_content_type == "radio"
    assert z21.media_duration == 180
    assert z21.media_position == 0
    assert z21.media_position_updated_at == expected_utc

    # Edge cases for media_content_id / media_content_type (empty string, non-str)
    hass.states.async_set(
        "media_player.squeezelite_1",
        MediaPlayerState.PLAYING,
        {"media_content_id": "", "media_content_type": 123},
    )
    assert z21.media_content_id is None
    assert z21.media_content_type is None

    # Edge cases for media_duration: bool, <= 0, sub-second < 1, NaN, inf, non-numeric
    for bad_dur in (True, False, 0, -5, 0.5, float("nan"), float("inf"), float("-inf"), "120", None):
        hass.states.async_set(
            "media_player.squeezelite_1",
            MediaPlayerState.PLAYING,
            {"media_duration": bad_dur},
        )
        assert z21.media_duration is None, f"Expected None for duration={bad_dur!r}"

    # Edge cases for media_position: bool, negative, NaN, inf, non-numeric
    for bad_pos in (True, False, -1, -0.5, float("nan"), float("inf"), float("-inf"), "10", None):
        hass.states.async_set(
            "media_player.squeezelite_1",
            MediaPlayerState.PLAYING,
            {"media_position": bad_pos, "media_position_updated_at": expected_utc},
        )
        assert z21.media_position is None, f"Expected None for position={bad_pos!r}"
        # media_position_updated_at MUST stay None whenever media_position is None
        assert z21.media_position_updated_at is None

    # Edge cases for media_position_updated_at with valid media_position:
    # naive datetime, naive ISO string, garbage string, non-str/non-datetime
    for bad_ts in (
        datetime(2026, 10, 16, 12, 30, 0),
        "2026-10-16T12:30:00",
        "not-a-timestamp",
        1234567890,
        None,
    ):
        hass.states.async_set(
            "media_player.squeezelite_1",
            MediaPlayerState.PLAYING,
            {"media_position": 15, "media_position_updated_at": bad_ts},
        )
        assert z21.media_position == 15
        assert z21.media_position_updated_at is None, f"Expected None for ts={bad_ts!r}"


@pytest.mark.asyncio
async def test_play_media_dlna_artwork_translation_and_no_mutation(hass, mock_gateway):
    """Gap #6: translate MA metadata.imageUrl for dlna_dmr without mutating caller dicts."""
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "cxn_uid", suggested_object_id="cxn"
    )
    ent_reg.async_get_or_create(
        "media_player", "dlna_dmr", "cxn_dlna_uid", suggested_object_id="cxn_dlna"
    )
    ent_reg.async_get_or_create(
        "media_player", "cast", "cast_uid", suggested_object_id="cast_box"
    )

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.cxn": 1},
        companion_map={"media_player.cxn": "media_player.cxn_dlna"},
    )
    runtime.decoder_pool = pool
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.z21")
    z21._companion_cache = {"media_player.cxn": "media_player.cxn_dlna"}

    hass.states.async_set(
        "media_player.cxn_dlna",
        MediaPlayerState.IDLE,
        {"supported_features": int(MediaPlayerEntityFeature.PLAY_MEDIA)},
    )

    caller_meta = {"title": "Bohemian Rhapsody", "imageUrl": "http://ma:8095/cover.jpg"}
    caller_extra = {"metadata": caller_meta}

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await z21.async_play_media("music", "http://ma:8097/stream.flac", extra=caller_extra)

    mock_call.assert_awaited_once()
    forwarded = mock_call.call_args.args[2]
    assert forwarded["entity_id"] == "media_player.cxn_dlna"
    assert forwarded["extra"]["thumb"] == "http://ma:8095/cover.jpg"
    assert forwarded["extra"]["metadata"]["album_art_uri"] == "http://ma:8095/cover.jpg"
    assert forwarded["extra"]["metadata"]["imageUrl"] == "http://ma:8095/cover.jpg"
    # Original caller dicts MUST NOT be mutated
    assert "thumb" not in caller_extra
    assert "album_art_uri" not in caller_meta
    assert forwarded["extra"] is not caller_extra
    assert forwarded["extra"]["metadata"] is not caller_meta

    # Explicit thumb / album_art_uri are preserved via setdefault
    explicit_extra = {
        "thumb": "http://explicit/thumb.jpg",
        "metadata": {
            "imageUrl": "http://ma:8095/cover.jpg",
            "album_art_uri": "http://explicit/art.jpg",
        },
    }
    prepared = z21._prepare_play_media_extra("media_player.cxn_dlna", explicit_extra)
    assert prepared["thumb"] == "http://explicit/thumb.jpg"
    assert prepared["metadata"]["album_art_uri"] == "http://explicit/art.jpg"

    # Empty / whitespace / non-str imageUrl is ignored
    for bad_img in ("", "   ", 123, None):
        out = z21._prepare_play_media_extra(
            "media_player.cxn_dlna", {"metadata": {"imageUrl": bad_img}}
        )
        assert "thumb" not in out
        assert "album_art_uri" not in out["metadata"]

    # Non-dlna_dmr target copies dicts without injecting DLNA artwork keys
    cast_meta = {"title": "Track", "imageUrl": "http://ma:8095/cover.jpg"}
    cast_extra = {"metadata": cast_meta}
    cast_out = z21._prepare_play_media_extra("media_player.cast_box", cast_extra)
    assert cast_out is not cast_extra
    assert cast_out["metadata"] is not cast_meta
    assert "thumb" not in cast_out
    assert "album_art_uri" not in cast_out["metadata"]

    # Non-Mapping extra passes through unchanged
    assert z21._prepare_play_media_extra("media_player.cxn_dlna", "raw") == "raw"


@pytest.mark.asyncio
async def test_play_media_enqueue_feature_gating_and_typed_signature(hass, mock_gateway):
    """Gaps #6 & #9: forward enqueue only when target advertises MEDIA_ENQUEUE."""
    from homeassistant.components.media_player.const import MediaPlayerEnqueue

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    runtime.decoder_pool = pool
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.z21")

    # Target lacks MEDIA_ENQUEUE (e.g. dlna_dmr) -> enqueue omitted
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.IDLE,
        {"supported_features": int(MediaPlayerEntityFeature.PLAY_MEDIA)},
    )
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await z21.async_play_media(
            "music",
            "http://stream.example/1.flac",
            enqueue=MediaPlayerEnqueue.REPLACE,
            announce=False,
        )
    forwarded_no_enq = mock_call.call_args.args[2]
    assert "enqueue" not in forwarded_no_enq
    assert forwarded_no_enq["announce"] is False

    # Target advertises MEDIA_ENQUEUE -> enqueue forwarded
    hass.states.async_set(
        "media_player.dec1",
        MediaPlayerState.IDLE,
        {
            "supported_features": int(
                MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.MEDIA_ENQUEUE
            )
        },
    )
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await z21.async_play_media(
            "music",
            "http://stream.example/2.flac",
            enqueue=MediaPlayerEnqueue.ADD,
        )
    forwarded_enq = mock_call.call_args.args[2]
    assert forwarded_enq["enqueue"] == MediaPlayerEnqueue.ADD
    assert "announce" not in forwarded_enq


@pytest.mark.asyncio
async def test_play_media_resolves_media_source_uri_and_releases_on_error(hass, mock_gateway):
    """Gap #6: resolve media-source:// URIs for target_decoder and release claim on error."""
    from homeassistant.components.media_source.models import PlayMedia
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "cxn_ms_uid", suggested_object_id="cxn_ms"
    )
    ent_reg.async_get_or_create(
        "media_player", "dlna_dmr", "cxn_ms_dlna_uid", suggested_object_id="cxn_ms_dlna"
    )

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.cxn_ms": 1},
        companion_map={"media_player.cxn_ms": "media_player.cxn_ms_dlna"},
    )
    runtime.decoder_pool = pool
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.z21")
    z21._companion_cache = {"media_player.cxn_ms": "media_player.cxn_ms_dlna"}

    hass.states.async_set(
        "media_player.cxn_ms_dlna",
        MediaPlayerState.IDLE,
        {"supported_features": int(MediaPlayerEntityFeature.PLAY_MEDIA)},
    )

    # 1. media-source:// resolves via companion target_decoder and processes URL
    resolved = PlayMedia(url="/media/local/alert.mp3", mime_type="audio/mpeg")
    with (
        patch(
            "custom_components.myhome.media_player.media_source.async_resolve_media",
            new_callable=AsyncMock,
            return_value=resolved,
        ) as mock_resolve,
        patch(
            "custom_components.myhome.media_player.async_process_play_media_url",
            return_value="http://192.168.1.10:8123/media/local/alert.mp3",
        ) as mock_process,
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call,
    ):
        await z21.async_play_media("music", "media-source://media_source/local/alert.mp3")

    mock_resolve.assert_awaited_once_with(
        hass, "media-source://media_source/local/alert.mp3", "media_player.cxn_ms_dlna"
    )
    mock_process.assert_called_once_with(hass, "/media/local/alert.mp3")
    forwarded = mock_call.call_args.args[2]
    assert forwarded["entity_id"] == "media_player.cxn_ms_dlna"
    assert forwarded["media_content_id"] == "http://192.168.1.10:8123/media/local/alert.mp3"
    assert forwarded["media_content_type"] == "audio/mpeg"

    # 2. Resolution failure releases decoder cleanly and never calls play_media
    await pool.release(z21.entity_id)
    z21._active_decoder = None
    z21._attr_state = MediaPlayerState.OFF

    with (
        patch(
            "custom_components.myhome.media_player.media_source.async_resolve_media",
            new_callable=AsyncMock,
            side_effect=HomeAssistantError("Unresolvable media source"),
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call,
    ):
        with pytest.raises(HomeAssistantError, match="Unresolvable media source"):
            await z21.async_play_media("music", "media-source://media_source/local/missing.mp3")

    mock_call.assert_not_awaited()
    assert z21._active_decoder is None
    assert pool.owned_decoder(z21.entity_id) is None
    assert z21._attr_state == MediaPlayerState.OFF

    # 3. Regular HTTP URL does not invoke media_source resolution
    with (
        patch(
            "custom_components.myhome.media_player.media_source.async_resolve_media",
            new_callable=AsyncMock,
        ) as mock_resolve,
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call,
    ):
        await z21.async_play_media("music", "http://stream.example/live.flac")

    mock_resolve.assert_not_awaited()
    assert mock_call.call_args.args[2]["media_content_id"] == "http://stream.example/live.flac"
    assert mock_call.call_args.args[2]["media_content_type"] == "music"


@pytest.mark.asyncio
async def test_play_media_and_media_play_recheck_ownership_after_step2_and_turn_on_failure(
    hass, mock_gateway
):
    """PR #1078 Round-4 High #1: stale/turned-off play_media & media_play never wake or hijack decoder."""
    from homeassistant.components.media_source.models import PlayMedia

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec1": 2})
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    def _mk(where: str, eid: str) -> MyHOMEMediaPlayer:
        z = _create_test_zone(hass, mock_gateway, runtime, where, eid)
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        z._mark_status_seen()
        return z

    z35 = _mk("35", "media_player.z35")
    z22 = _mk("22", "media_player.z22")
    z17 = _mk("17", "media_player.z17")

    # 1a. async_turn_off() + another zone claiming dec1 while Task 1 awaits stray OFF future in Step 2
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"
    stray_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    stray_sent = asyncio.Event()

    async def _send_hold_stray(cmd):
        if str(cmd) == "*16*13*22##":
            stray_sent.set()
            return stray_fut
        return None

    mock_gateway.send = AsyncMock(side_effect=_send_hold_stray)
    played_calls: list[dict[str, object]] = []

    async def _record_service(domain, service, data=None, **kwargs):
        if service == "play_media":
            played_calls.append(dict(data or {}))

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_record_service):
        t_stale = asyncio.create_task(
            z35.async_play_media("music", "http://example.invalid/trackA.flac")
        )
        await stray_sent.wait()
        await asyncio.sleep(0)

        # User turns z35 OFF while t_stale is suspended in Step 2, and z17 claims dec1 next
        await z35.async_turn_off()
        assert z35._attr_state == MediaPlayerState.OFF
        assert pool.owned_decoder(z35.entity_id) is None

        await z17.async_play_media("music", "http://example.invalid/z17_track.flac")
        assert pool.owned_decoder(z17.entity_id) == "media_player.dec1"

        # Now stray OFF future resolves -> t_stale MUST abort without waking z35 or hijacking dec1
        stray_fut.set_result(1.0)
        await t_stale

    assert z35._attr_state == MediaPlayerState.OFF
    assert z35._active_decoder is None
    assert pool.owned_decoder(z17.entity_id) == "media_player.dec1"
    assert [c["media_content_id"] for c in played_calls] == ["http://example.invalid/z17_track.flac"]
    sent_frames = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*3*35##" not in sent_frames
    assert "*16*3*132##" not in sent_frames

    # Clean up z17 before next scenario
    mock_gateway.send = AsyncMock(return_value=None)
    await z17.async_turn_off()
    played_calls.clear()

    # 1b. Newer play_media("trackB") during media_source.async_resolve_media() of "trackA"
    resolve_entered = asyncio.Event()
    resolve_release = asyncio.Event()

    async def _slow_resolve(_hass, _media_id, _target):
        resolve_entered.set()
        await resolve_release.wait()
        return PlayMedia(url="http://example.invalid/trackA.mp3", mime_type="audio/mpeg")

    with (
        patch(
            "custom_components.myhome.media_player.media_source.async_resolve_media",
            side_effect=_slow_resolve,
        ),
        patch(
            "custom_components.myhome.media_player.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_record_service),
    ):
        t_track_a = asyncio.create_task(
            z35.async_play_media("music", "media-source://media_source/local/trackA.mp3")
        )
        await resolve_entered.wait()
        # Newer play_media("trackB") bumps _claim_gen and plays trackB
        await z35.async_play_media("music", "http://example.invalid/trackB.flac")
        resolve_release.set()
        await t_track_a

    assert [c["media_content_id"] for c in played_calls] == ["http://example.invalid/trackB.flac"]
    assert z35._active_decoder == "media_player.dec1"

    # 1c. Ownership lost during Step 2 decoder wake poll aborts immediately without timeout error
    await z35.async_turn_off()
    played_calls.clear()
    hass.states.async_set("media_player.dec1", MediaPlayerState.OFF)
    poll_entered = asyncio.Event()
    poll_release = asyncio.Event()

    async def _pause_first_poll(_secs):
        poll_entered.set()
        await poll_release.wait()

    with (
        patch("custom_components.myhome.media_player.asyncio.sleep", side_effect=_pause_first_poll),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_record_service),
    ):
        t_wake_stale = asyncio.create_task(
            z35.async_play_media("music", "http://example.invalid/wake_stale.flac")
        )
        await poll_entered.wait()
        await z35.async_turn_off()
        poll_release.set()
        await t_wake_stale

    assert z35._attr_state == MediaPlayerState.OFF
    assert z35._active_decoder is None
    assert played_calls == []

    # 1d. turn_on service failure in Step 2 releases decoder claim cleanly
    hass.states.async_set("media_player.dec1", MediaPlayerState.OFF)

    async def _fail_turn_on(domain, service, data=None, **kwargs):
        if service == "turn_on":
            raise RuntimeError("decoder offline")

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fail_turn_on):
        with pytest.raises(RuntimeError, match="decoder offline"):
            await z35.async_play_media("music", "http://example.invalid/turn_on_fail.flac")

    assert z35._active_decoder is None
    assert pool.owned_decoder(z35.entity_id) is None

    # 1e. _turning_off set during Step 3 wake/route aborts cleanly before Step 4 play_media
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    played_calls.clear()

    async def _set_turning_off_on_route(cmd):
        if str(cmd) == "*16*3*132##":
            z35._turning_off = True
        return None

    mock_gateway.send = AsyncMock(side_effect=_set_turning_off_on_route)
    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_record_service):
        await z35.async_play_media("music", "http://example.invalid/mid_step3.flac")

    assert played_calls == []
    z35._turning_off = False
    mock_gateway.send = AsyncMock(return_value=None)
    await z35.async_turn_off()

    # 1f. async_media_play() loses ownership while awaiting stray OFF future -> aborts cleanly
    await pool.claim(z35.entity_id, preferred_source=2, environment="3")
    z35._active_decoder = "media_player.dec1"
    z35._attr_state = MediaPlayerState.OFF
    z35._parked = True
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"

    mp_stray_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    mp_stray_sent = asyncio.Event()

    async def _send_hold_mp_stray(cmd):
        if str(cmd) == "*16*13*22##":
            mp_stray_sent.set()
            return mp_stray_fut
        return None

    mock_gateway.send = AsyncMock(side_effect=_send_hold_mp_stray)
    mp_services: list[str] = []

    async def _record_mp_service(domain, service, data=None, **kwargs):
        mp_services.append(service)

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_record_mp_service):
        t_resume = asyncio.create_task(z35.async_media_play())
        await mp_stray_sent.wait()
        await asyncio.sleep(0)

        # User turns z35 OFF while async_media_play() is awaiting stray OFF confirmation
        await z35.async_turn_off()
        mp_stray_fut.set_result(1.0)
        await t_resume

    assert z35._attr_state == MediaPlayerState.OFF
    assert z35._parked is False
    assert "media_play" not in mp_services
    sent_mp = [str(c.args[0]) for c in mock_gateway.send.call_args_list]
    assert "*16*3*35##" not in sent_mp

    # 1g. _still_authorized() in _async_silence_stray_zones_on_source aborts when _turning_off is True
    await pool.claim(z35.entity_id, preferred_source=2, environment="3")
    z35._active_decoder = "media_player.dec1"
    z22._attr_state = MediaPlayerState.ON
    z22._attr_source = "Cambridge"
    mock_gateway.send = AsyncMock(return_value=None)
    z35._turning_off = True
    await z35._async_silence_stray_zones_on_source(pool, "media_player.dec1", 2, route=True)
    z35._turning_off = False
    assert z22._attr_state == MediaPlayerState.ON
    mock_gateway.send.assert_not_called()


@pytest.mark.asyncio
async def test_startup_status_sweep_does_not_auto_join_restored_stream(hass, mock_gateway):
    """PR #1078 Round-4 Medium #2: initial startup *16*3*<WHERE>## must not auto-join restored streams."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {"media_player.dec": 2})
    runtime.decoder_pool = pool

    # Restored streaming session on z35 (marks claim_seq(dec) = 1 and adds z35 to _unconfirmed)
    pool.restore({"assignments": {"media_player.dec": "media_player.z35"}})
    assert pool.claim_seq("media_player.dec") == 1
    assert pool.has_unconfirmed is True
    hass.states.async_set("media_player.dec", MediaPlayerState.PLAYING)

    opts = {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Cambridge",
        CONF_SOURCE_DEFAULTS: {"2": 2, "3": 2},
    }
    mock_gateway.config_entry = MagicMock(options=dict(opts))

    def _mk(where: str, eid: str) -> MyHOMEMediaPlayer:
        z = _create_test_zone(hass, mock_gateway, runtime, where, eid)
        z._options = lambda: dict(opts)
        z._gateway_handler.config_entry.options = dict(opts)
        z._track_decoders()
        return z

    z35 = _mk("35", "media_player.z35")
    z22 = _mk("22", "media_player.z22")
    z23 = _mk("23", "media_player.z23")
    z24 = _mk("24", "media_player.z24")
    z25 = _mk("25", "media_player.z25")

    # 1. Pre-existing ON room z22 reports during startup sweep while pool.has_unconfirmed is True
    assert z22._status_seen is False
    z22.handle_event(OWNSoundEvent.parse("*16*3*22##"))
    await hass.async_block_till_done()
    assert z22._attr_state == MediaPlayerState.ON
    assert z22._status_seen is True
    assert z22._bus_wake_seq == 0
    assert pool.get_leader(z22.entity_id) is None

    # 2. Restored leader z35 reports ON -> pool.has_unconfirmed becomes False
    z35.handle_event(OWNSoundEvent.parse("*16*3*35##"))
    await hass.async_block_till_done()
    assert z35._active_decoder == "media_player.dec"
    assert pool.has_unconfirmed is False

    # 3. Another pre-existing ON room z23 reports later in the SAME startup sweep (_status_seen=False)
    assert z23._status_seen is False
    z23.handle_event(OWNSoundEvent.parse("*16*3*23##"))
    await hass.async_block_till_done()
    assert z23._attr_state == MediaPlayerState.ON
    assert z23._status_seen is True
    assert z23._bus_wake_seq == 0
    assert pool.get_leader(z23.entity_id) is None

    # 4. Subsequent decoder IDLE -> PLAYING transition still does NOT auto-join z22 or z23
    hass.states.async_set("media_player.dec", MediaPlayerState.IDLE)
    old_st = hass.states.get("media_player.dec")
    hass.states.async_set("media_player.dec", MediaPlayerState.PLAYING)
    new_st = hass.states.get("media_player.dec")
    play_evt = Event(
        "state_changed",
        EventStateChangedData(entity_id="media_player.dec", old_state=old_st, new_state=new_st),
    )
    z22._async_decoder_state_changed(play_evt)
    z23._async_decoder_state_changed(play_evt)
    await hass.async_block_till_done()
    assert pool.get_leader(z22.entity_id) is None
    assert pool.get_leader(z23.entity_id) is None

    # 5. Positive control (#579): physical volume-up rocker (*16*1001*24##) IS always physical
    assert z24._status_seen is False
    z24.handle_event(OWNSoundEvent.parse("*16*1001*24##"))
    await hass.async_block_till_done()
    assert z24._bus_wake_seq > pool.claim_seq("media_player.dec")
    assert pool.get_leader(z24.entity_id) == z35.entity_id

    # 6. Positive control (#579): zone confirmed OFF at startup (*16*13*25##), then wall ON (*16*3*25##)
    z25.handle_event(OWNSoundEvent.parse("*16*13*25##"))
    await hass.async_block_till_done()
    assert z25._status_seen is True
    z25.handle_event(OWNSoundEvent.parse("*16*3*25##"))
    await hass.async_block_till_done()
    assert z25._bus_wake_seq > pool.claim_seq("media_player.dec")
    assert pool.get_leader(z25.entity_id) == z35.entity_id

    for z in (z35, z22, z23, z24, z25):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_decoders_refusing_skips_companionless_incompatible_for_media_source_uri(
    hass, mock_gateway
):
    """PR #1078 Round-4 Low #4: media-source:// skips companionless stream-incompatible decoders."""
    from homeassistant.components.media_source.models import PlayMedia
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "cxn_ms_refuse_uid", suggested_object_id="cxn_ref"
    )
    ent_reg.async_get_or_create(
        "media_player", "dlna_dmr", "dlna_ms_refuse_uid", suggested_object_id="dlna_ref"
    )

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.cxn_ref": 1, "media_player.dlna_ref": 2},
        stream_incompatible={"media_player.cxn_ref"},
    )
    runtime.decoder_pool = pool
    hass.states.async_set("media_player.cxn_ref", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dlna_ref", MediaPlayerState.IDLE)

    z11 = _create_test_zone(hass, mock_gateway, runtime, "11", "media_player.zone11_ref")
    z22 = _create_test_zone(hass, mock_gateway, runtime, "22", "media_player.zone22_ref")

    # 1. media-source:// with media_type="internet_radio" skips companionless cambridge_audio -> claims dlna
    resolved = PlayMedia(url="/media/local/station.mp3", mime_type="audio/mpeg")
    with (
        patch(
            "custom_components.myhome.media_player.media_source.async_resolve_media",
            new_callable=AsyncMock,
            return_value=resolved,
        ),
        patch(
            "custom_components.myhome.media_player.async_process_play_media_url",
            return_value="http://192.168.1.10:8123/media/local/station.mp3",
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call,
    ):
        await z11.async_play_media(
            "internet_radio", "media-source://media_source/local/station.mp3"
        )

    assert z11._active_decoder == "media_player.dlna_ref"
    assert mock_call.call_args.args[2]["entity_id"] == "media_player.dlna_ref"

    # 2. Direct non-media-source internet_radio URL still claims companionless cambridge_audio
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await z22.async_play_media("internet_radio", "http://radio.example/stream.mp3")

    assert z22._active_decoder == "media_player.cxn_ref"
    assert mock_call.call_args.args[2]["entity_id"] == "media_player.cxn_ref"

    # 3. Only companionless cambridge_audio configured -> media-source:// raises incompatible error
    only_cxn_pool = DecoderPool(
        hass,
        {"media_player.cxn_ref": 1},
        stream_incompatible={"media_player.cxn_ref"},
    )
    runtime.decoder_pool = only_cxn_pool
    z33 = _create_test_zone(hass, mock_gateway, runtime, "33", "media_player.zone33_ref")
    with pytest.raises(HomeAssistantError) as exc_info:
        await z33.async_play_media(
            "internet_radio", "media-source://media_source/local/station.mp3"
        )
    assert exc_info.value.translation_key == "decoder_incompatible_platform"


@pytest.mark.asyncio
async def test_case_a_power_outage_unavailable_primary_full_companion_lifecycle(
    hass, mock_gateway
):
    """Case A end-to-end: unavailable primary + online Cast companion plays, mirrors, stops, and auto-offs."""
    from homeassistant.const import ATTR_SUPPORTED_FEATURES
    from homeassistant.core import State
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "cxn_po_uid", suggested_object_id="cxn_po"
    )
    ent_reg.async_get_or_create(
        "media_player", "cast", "cast_po_uid", suggested_object_id="cast_po"
    )

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    opts = {CONF_SOURCE_NAME.format(2): "Cambridge"}
    mock_gateway.config_entry = MagicMock(options=dict(opts))
    pool = DecoderPool(
        hass,
        {"media_player.cxn_po": 2},
        pre_gain_map={"media_player.cxn_po": 25},
        companion_map={"media_player.cxn_po": "media_player.cast_po"},
    )
    runtime.decoder_pool = pool

    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.zone_21_po")
    z21._options = lambda: dict(opts)
    runtime.media_players[z21.entity_id] = z21

    # Primary Cambridge is unavailable on old DHCP IP (with stale attributes);
    # Cast companion is OFF, supports TURN_ON | PLAY_MEDIA | STOP, fixed line-out (no VOLUME_SET).
    hass.states.async_set(
        "media_player.cxn_po",
        "unavailable",
        {"media_title": "Stale Pre-Outage Title", "media_artist": "Stale Artist"},
    )
    cast_features = int(
        MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.STOP
    )
    hass.states.async_set(
        "media_player.cast_po",
        MediaPlayerState.OFF,
        {ATTR_SUPPORTED_FEATURES: cast_features},
    )

    assert z21.supported_features & MediaPlayerEntityFeature.PLAY_MEDIA
    assert z21.supported_features & MediaPlayerEntityFeature.MEDIA_ANNOUNCE

    service_calls: list[tuple[str, dict]] = []

    async def _fake_service_call(domain, service, data=None, **kwargs):
        payload = dict(data or {})
        service_calls.append((service, payload))
        if service == "turn_on" and payload.get("entity_id") == "media_player.cast_po":
            hass.states.async_set(
                "media_player.cast_po",
                MediaPlayerState.IDLE,
                {ATTR_SUPPORTED_FEATURES: cast_features},
            )
        elif service == "play_media" and payload.get("entity_id") == "media_player.cast_po":
            hass.states.async_set(
                "media_player.cast_po",
                MediaPlayerState.PLAYING,
                {
                    ATTR_SUPPORTED_FEATURES: cast_features,
                    "media_title": "Post-Outage Stream",
                    "media_content_id": payload["media_content_id"],
                },
            )

    with (
        patch("asyncio.sleep", return_value=None),
        patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service_call),
    ):
        await z21.async_play_media("music", "http://192.0.2.10:8097/flow.flac")
        # Room volume change must NOT call volume_set on unavailable primary or fixed-volume Cast
        await z21.async_set_volume_level(0.5)

    assert z21._active_decoder == "media_player.cxn_po"
    assert ("turn_on", {"entity_id": "media_player.cast_po"}) in service_calls
    assert ("turn_on", {"entity_id": "media_player.cxn_po"}) not in service_calls
    assert not [c for c in service_calls if c[0] == "volume_set"]

    # State and metadata mirror Cast companion; missing attr does NOT leak stale unavailable primary attr
    assert z21.state == MediaPlayerState.PLAYING
    assert z21.media_title == "Post-Outage Stream"
    assert z21.media_artist is None

    # Between tracks: Cast goes IDLE while primary is unavailable -> zone mirrors IDLE (allow_idle=True)
    hass.states.async_set(
        "media_player.cast_po",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: cast_features},
    )
    assert z21.state == MediaPlayerState.IDLE
    assert z21.media_title is None

    # If companion also drops unavailable while primary is unavailable -> _get_decoder_attr returns None
    hass.states.async_set("media_player.cast_po", "unavailable")
    assert z21._get_decoder_attr("media_title") is None

    # Anti-hiss: Cast playing + primary recovers unavailable -> idle mid-stream cancels auto-off
    hass.states.async_set(
        "media_player.cast_po",
        MediaPlayerState.PLAYING,
        {ATTR_SUPPORTED_FEATURES: cast_features},
    )
    z21._async_decoder_state_changed(
        MagicMock(
            data={
                "entity_id": "media_player.cxn_po",
                "old_state": State("media_player.cxn_po", "unavailable"),
                "new_state": State("media_player.cxn_po", MediaPlayerState.IDLE),
            }
        )
    )
    assert z21._auto_off_unsub is None

    # Primary drops unavailable again; Cast pauses -> arms 60 s anti-hiss timer
    hass.states.async_set("media_player.cxn_po", "unavailable")
    hass.states.async_set("media_player.cast_po", MediaPlayerState.PAUSED)
    z21._async_decoder_state_changed(
        MagicMock(
            data={
                "entity_id": "media_player.cast_po",
                "old_state": State("media_player.cast_po", MediaPlayerState.PLAYING),
                "new_state": State("media_player.cast_po", MediaPlayerState.PAUSED),
            }
        )
    )
    assert z21._auto_off_key == (60.0, "media_player.cxn_po")
    z21._cancel_auto_off()

    # Startup stray check when primary is unavailable and Cast is idle -> arms 3 s auto-off
    hass.states.async_set(
        "media_player.cast_po",
        MediaPlayerState.IDLE,
        {ATTR_SUPPORTED_FEATURES: cast_features},
    )
    z21._check_stray_at_startup()
    assert z21._auto_off_key == (3.0, "media_player.cxn_po")
    z21._cancel_auto_off()

    # Turn off stops online Cast companion only and skips unavailable primary
    service_calls.clear()
    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_fake_service_call):
        await z21.async_turn_off()
    stop_targets = [c[1]["entity_id"] for c in service_calls if c[0] == "media_stop"]
    assert stop_targets == ["media_player.cast_po"]


@pytest.mark.asyncio
async def test_play_media_primary_only_preset_vs_http_radio_fallback_and_hw_wake(
    hass, mock_gateway
):
    """Offline primary falls back to companion for HTTP internet_radio, skips offline preset, and wakes standby hw."""
    from homeassistant.const import ATTR_SUPPORTED_FEATURES
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "media_player", "cambridge_audio", "cxn_p1_uid", suggested_object_id="cxn_p1"
    )
    ent_reg.async_get_or_create(
        "media_player", "cast", "cast_p1_uid", suggested_object_id="cast_p1"
    )
    ent_reg.async_get_or_create(
        "media_player", "squeezelite", "sq_solo_uid", suggested_object_id="sq_solo"
    )

    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {"media_player.cxn_p1": 1, "media_player.sq_solo": 2},
        companion_map={"media_player.cxn_p1": "media_player.cast_p1"},
    )
    runtime.decoder_pool = pool
    z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.zone_21_p1")

    # Guard when hass is None
    with patch.object(z21, "hass", None):
        assert z21._decoders_requiring_offline_primary(pool, "preset", "1") == set()

    # 1. Offline primary + online Cast: HTTP internet_radio falls back to Cast companion!
    hass.states.async_set("media_player.cxn_p1", "unavailable")
    hass.states.async_set("media_player.cast_p1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.sq_solo", "unavailable")

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        await z21.async_play_media("internet_radio", "http://radio.example/live.mp3")
    assert mock_call.call_args.args[2]["entity_id"] == "media_player.cast_p1"
    await pool.release(z21.entity_id)
    z21._active_decoder = None

    # 2. Offline primary + online Cast: non-URL proprietary preset ("1") skips offline primary -> decoders_busy
    with pytest.raises(HomeAssistantError) as exc_preset:
        await z21.async_play_media("preset", "1")
    assert exc_preset.value.translation_key == "decoders_busy"

    # 3. Online standby primary (with TURN_ON) + OFF companion lacking TURN_ON:
    #    wakes primary best-effort (tolerating error) and skips turn_on on companion without TURN_ON.
    hass.states.async_set(
        "media_player.cxn_p1",
        "standby",
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.TURN_ON)},
    )
    hass.states.async_set(
        "media_player.cast_p1",
        MediaPlayerState.OFF,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA)},
    )

    calls: list[tuple[str, str]] = []

    async def _call_hw_wake(domain, service, data=None, **kwargs):
        eid = (data or {}).get("entity_id", "")
        calls.append((service, eid))
        if service == "turn_on" and eid == "media_player.cxn_p1":
            raise RuntimeError("transient StreamMagic wake error")

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_call_hw_wake):
        await z21.async_play_media("music", "http://stream.example/track.flac")

    assert calls == [
        ("turn_on", "media_player.cxn_p1"),
        ("play_media", "media_player.cast_p1"),
    ]


@pytest.mark.asyncio
async def test_case_d_late_companion_convergence_and_dhcp_split_retention(
    hass, mock_gateway
):
    """Case D: late companion discovery, DHCP IP convergence, and DHCP-split retention across events."""
    from homeassistant.const import (
        CONF_HOST,
        CONF_MAC,
        CONF_NAME,
        CONF_PASSWORD,
        CONF_PORT,
        EVENT_HOMEASSISTANT_STARTED,
    )
    from homeassistant.core import CoreState
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import (
        CONF_DECODER_ENTITY,
        CONF_DECODER_SOURCE,
        CONF_FIRMWARE,
    )
    from custom_components.myhome.media_player_pool import (
        install_pool_companion_watcher,
        refresh_pool_companions,
    )
    from custom_components.myhome.repairs import (
        ISSUE_AMBIGUOUS_COMPANION,
        ISSUE_INCOMPATIBLE_DECODER,
    )

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    issue_reg = ir.async_get(hass)

    # Guard: install_pool_companion_watcher no-op when runtime/pool unconfigured
    empty_entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: "00:03:50:00:99:00"}, options={})
    empty_entry.add_to_hass(hass)
    empty_entry.runtime_data = MyHOMERuntimeData(
        gateway=mock_gateway, decoder_pool=DecoderPool(hass, {})
    )
    install_pool_companion_watcher(hass, empty_entry)

    # 1. Cold boot (CoreState.starting): cambridge_audio at old IP 192.0.2.203, no companion yet!
    cam_entry = MockConfigEntry(domain="cambridge_audio", data={"host": "192.0.2.203"})
    cam_entry.add_to_hass(hass)
    cam_dev = dev_reg.async_get_or_create(
        config_entry_id=cam_entry.entry_id,
        identifiers={("cambridge_audio", "cxn_cold_1")},
        name="Audio Streamer",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "cambridge_audio",
        "cxn_cold_uid",
        config_entry=cam_entry,
        device_id=cam_dev.id,
        suggested_object_id="cxn_cold",
    )
    hass.states.async_set("media_player.cxn_cold", "unavailable")

    mac_cold = "00:03:50:00:99:01"
    myhome_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="gw_cold",
        unique_id=mac_cold,
        title="MH200 Cold",
        data={
            CONF_HOST: "192.0.2.40",
            CONF_PORT: 20000,
            CONF_PASSWORD: None,
            CONF_MAC: mac_cold,
            CONF_NAME: "MH200 Cold",
            CONF_FIRMWARE: "2.0",
        },
        options={
            CONF_DECODER_ENTITY.format(1): "media_player.cxn_cold",
            CONF_DECODER_SOURCE.format(1): 1,
            CONF_DECODER_ENTITY.format(2): "media_player.plain_sq",
            CONF_DECODER_SOURCE.format(2): 2,
        },
    )
    myhome_entry.add_to_hass(hass)
    ent_reg.async_get_or_create(
        "media_player", "squeezelite", "plain_sq_uid", suggested_object_id="plain_sq"
    )

    prev_state = hass.state
    hass.set_state(CoreState.starting)
    try:
        with (
            patch(
                "custom_components.myhome.gateway.OWNSession.test_connection",
                return_value={"Success": True, "Message": None},
            ),
            patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
            patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
        ):
            assert await hass.config_entries.async_setup(myhome_entry.entry_id)
            await hass.async_block_till_done()
        runtime = myhome_entry.runtime_data
        pool = runtime.decoder_pool
        assert pool is not None
        assert "media_player.cxn_cold" in pool.stream_incompatible
        assert pool.companion_map == {}
        incompat_issue = f"{ISSUE_INCOMPATIBLE_DECODER}_gw_cold_media_player_cxn_cold"
        assert (DOMAIN, incompat_issue) in issue_reg.issues

        # Add a live zone; seed a stale _companion_cache entry to prove pool.companion_map wins
        z21 = _create_test_zone(hass, mock_gateway, runtime, "21", "media_player.z21_cold")
        z21.hass = hass
        z21.async_write_ha_state = MagicMock()
        z21._track_decoders()
        z21._companion_cache = {"media_player.plain_sq": "media_player.plain_sq"}
        runtime.media_players[z21.entity_id] = z21

        # Unrelated non-media_player registry update and MyHOME config update do not adopt anything
        ent_reg.async_get_or_create("sensor", "demo", "s1", suggested_object_id="temp_1")
        hass.config_entries.async_update_entry(myhome_entry, title="Renamed GW")
        await hass.async_block_till_done()
        assert pool.companion_map == {}

        # EVENT_HOMEASSISTANT_STARTED fires while still no companion -> stays stream_incompatible
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        assert pool.companion_map == {}
    finally:
        hass.set_state(prev_state)

    # 2. DLNA DMR arrives on new DHCP IP 192.0.2.17 (mismatch with 192.0.2.203), then Zeroconf
    #    updates cambridge_audio to 192.0.2.17 -> SIGNAL_CONFIG_ENTRY_CHANGED auto-converges!
    dlna_entry = MockConfigEntry(
        domain="dlna_dmr",
        data={"url": "http://192.0.2.17:8080/description.xml"},
    )
    dlna_entry.add_to_hass(hass)
    dlna_dev = dev_reg.async_get_or_create(
        config_entry_id=dlna_entry.entry_id,
        connections={(dr.CONNECTION_UPNP, "uuid:cxn-cold-17")},
        name="MXN10 Renderer",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "dlna_dmr",
        "dlna_cold_uid",
        config_entry=dlna_entry,
        device_id=dlna_dev.id,
        suggested_object_id="cxn_cold_dlna",
    )
    await hass.async_block_till_done()
    assert pool.companion_map == {}

    with patch.object(
        pool._store, "async_delay_save", wraps=pool._store.async_delay_save
    ) as spy_delay_save:
        hass.config_entries.async_update_entry(
            cam_entry, data={"host": "192.0.2.17"}
        )
        await hass.async_block_till_done()
        spy_delay_save.assert_called_once()
        assert spy_delay_save.call_args.args[0]()["companions"] == {
            "media_player.cxn_cold": "media_player.cxn_cold_dlna"
        }

    assert pool.companion_map == {"media_player.cxn_cold": "media_player.cxn_cold_dlna"}
    assert "media_player.cxn_cold" not in pool.stream_incompatible
    assert (DOMAIN, incompat_issue) not in issue_reg.issues
    assert z21._streaming_target("media_player.cxn_cold") == "media_player.cxn_cold_dlna"
    z21.async_write_ha_state.assert_called()

    # 3. Second power outage / DHCP split: dlna_dmr moves to 192.0.2.88 while cxn_cold is unavailable
    #    on 192.0.2.17 -> DHCP-split protection RETAINS cxn_cold_dlna!
    hass.states.async_set("media_player.cxn_cold", "unavailable")
    hass.config_entries.async_update_entry(
        dlna_entry, data={"url": "http://192.0.2.88:8080/description.xml"}
    )
    await hass.async_block_till_done()
    assert pool.companion_map == {"media_player.cxn_cold": "media_player.cxn_cold_dlna"}
    assert "media_player.cxn_cold" not in pool.stream_incompatible

    # 4. Cold-boot .storage restoration test (and unload before EVENT_HOMEASSISTANT_STARTED fires):
    #    Simulate a fresh MyHOME setup while hosts STILL differ (.17 vs .88) and cxn_cold is unavailable,
    #    with saved books containing {"companions": {"media_player.cxn_cold": "media_player.cxn_cold_dlna"}}!
    saved_books = pool.books()
    assert saved_books["companions"] == {"media_player.cxn_cold": "media_player.cxn_cold_dlna"}
    z21._untrack_decoders()
    runtime.media_players.pop(z21.entity_id, None)
    assert await hass.config_entries.async_unload(myhome_entry.entry_id)
    await hass.async_block_till_done()

    mac_reboot = "00:03:50:00:99:02"
    myhome_reboot = MockConfigEntry(
        domain=DOMAIN,
        entry_id="gw_reboot",
        unique_id=mac_reboot,
        title="MH200 Reboot",
        data={
            CONF_HOST: "192.0.2.41",
            CONF_PORT: 20000,
            CONF_PASSWORD: None,
            CONF_MAC: mac_reboot,
            CONF_NAME: "MH200 Reboot",
            CONF_FIRMWARE: "2.0",
        },
        options={
            CONF_DECODER_ENTITY.format(1): "media_player.cxn_cold",
            CONF_DECODER_SOURCE.format(1): 1,
        },
    )
    myhome_reboot.add_to_hass(hass)

    mock_store = MagicMock()
    mock_store.async_load = AsyncMock(return_value=saved_books)
    mock_store.async_save = AsyncMock()
    mock_store.async_delay_save = MagicMock()

    prev_state = hass.state
    hass.set_state(CoreState.starting)
    try:
        with (
            patch(
                "custom_components.myhome.media_player_pool.decoder_pool_store",
                return_value=mock_store,
            ),
            patch(
                "custom_components.myhome.gateway.OWNSession.test_connection",
                return_value={"Success": True, "Message": None},
            ),
            patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
            patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
        ):
            assert await hass.config_entries.async_setup(myhome_reboot.entry_id)
            await hass.async_block_till_done()
        reboot_runtime = myhome_reboot.runtime_data
        reboot_pool = reboot_runtime.decoder_pool
        assert reboot_pool is not None
        assert reboot_pool.companion_map == {
            "media_player.cxn_cold": "media_player.cxn_cold_dlna"
        }
        assert "media_player.cxn_cold" not in reboot_pool.stream_incompatible
        reboot_incompat = f"{ISSUE_INCOMPATIBLE_DECODER}_gw_reboot_media_player_cxn_cold"
        assert (DOMAIN, reboot_incompat) not in issue_reg.issues
        # Matching saved_books["companions"] on disk scheduled zero spurious writes at setup
        mock_store.async_delay_save.assert_not_called()

        # 5. Once cxn_cold comes back ONLINE ("unavailable" -> "idle") still on .17 (while dlna is on .88),
        #    live state recovery watcher re-evaluates, drops the mismatched companion, and persists!
        hass.states.async_set("media_player.cxn_cold", MediaPlayerState.IDLE)
        await hass.async_block_till_done()
        assert reboot_pool.companion_map == {}
        assert "media_player.cxn_cold" in reboot_pool.stream_incompatible
        assert (DOMAIN, reboot_incompat) in issue_reg.issues
        mock_store.async_delay_save.assert_called_once()
        assert "companions" not in mock_store.async_delay_save.call_args.args[0]()

        # 6. Ambiguous companion via device rename (EVENT_DEVICE_REGISTRY_UPDATED) and deduplicated refresh
        cast_e1 = MockConfigEntry(domain="cast")
        cast_e1.add_to_hass(hass)
        cast_d1 = dev_reg.async_get_or_create(
            config_entry_id=cast_e1.entry_id, identifiers={("cast", "c1")}, name="Other 1"
        )
        ent_reg.async_get_or_create(
            "media_player", "cast", "c1_uid", device_id=cast_d1.id, suggested_object_id="c1"
        )
        cast_e2 = MockConfigEntry(domain="cast")
        cast_e2.add_to_hass(hass)
        cast_d2 = dev_reg.async_get_or_create(
            config_entry_id=cast_e2.entry_id, identifiers={("cast", "c2")}, name="Other 2"
        )
        ent_reg.async_get_or_create(
            "media_player", "cast", "c2_uid", device_id=cast_d2.id, suggested_object_id="c2"
        )
        dev_reg.async_update_device(cast_d1.id, name_by_user="Audio Streamer")
        await hass.async_block_till_done()
        assert reboot_pool.companion_map == {"media_player.cxn_cold": "media_player.c1"}

        dev_reg.async_update_device(cast_d2.id, name_by_user="Audio Streamer")
        await hass.async_block_till_done()
        ambig_issue = f"{ISSUE_AMBIGUOUS_COMPANION}_gw_reboot_media_player_cxn_cold"
        assert (DOMAIN, ambig_issue) in issue_reg.issues
        # Second refresh while already ambiguous returns False without re-warning
        assert refresh_pool_companions(hass, myhome_reboot, reboot_pool) is False

        # Unload while still in CoreState.starting covers _unsub_started cancellation branch
        assert await hass.config_entries.async_unload(myhome_reboot.entry_id)
        await hass.async_block_till_done()
    finally:
        hass.set_state(prev_state)


@pytest.mark.asyncio
async def test_companion_refresh_review_hardening_stale_ip_override_prune_and_two_pass(hass):
    """Cover PR #1176 review blockers: stale-IP hijack protection, drop/override pruning, 2-pass slots, zero startup churn."""
    from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PASSWORD, CONF_PORT
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import (
        CONF_DECODER_COMPANION,
        CONF_FIRMWARE,
    )
    from custom_components.myhome.media_player_pool import (
        build_pool,
        refresh_pool_companions,
    )
    from custom_components.myhome.repairs import (
        ISSUE_AMBIGUOUS_COMPANION,
        ISSUE_INCOMPATIBLE_DECODER,
    )

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    issue_reg = ir.async_get(hass)

    # --- 1. Offline primary stale-IP host match must NOT hijack valid prior Cast companion ---
    cam_entry = MockConfigEntry(domain="cambridge_audio", data={"host": "192.0.2.203"})
    cam_entry.add_to_hass(hass)
    cam_dev = dev_reg.async_get_or_create(
        config_entry_id=cam_entry.entry_id,
        identifiers={("cambridge_audio", "cxn-hijack")},
        name="Living Streamer",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "cambridge_audio",
        "cxn_hijack_uid",
        config_entry=cam_entry,
        device_id=cam_dev.id,
        suggested_object_id="cxn_hijack",
    )
    cast_entry = MockConfigEntry(domain="cast", data={"host": "192.0.2.17"})
    cast_entry.add_to_hass(hass)
    cast_dev = dev_reg.async_get_or_create(
        config_entry_id=cast_entry.entry_id,
        identifiers={("cast", "cxn-hijack-cast")},
        name="Living Streamer",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "cast",
        "cxn_hijack_cast_uid",
        config_entry=cast_entry,
        device_id=cast_dev.id,
        suggested_object_id="cxn_hijack_cast",
    )
    hass.states.async_set("media_player.cxn_hijack", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.cxn_hijack_cast", MediaPlayerState.IDLE)

    myhome_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="gw_review_1",
        options={
            CONF_DECODER_ENTITY.format(1): "media_player.cxn_hijack",
            CONF_DECODER_SOURCE.format(1): 1,
        },
    )
    myhome_entry.add_to_hass(hass)
    pool = build_pool(hass, myhome_entry)
    assert pool.companion_map == {"media_player.cxn_hijack": "media_player.cxn_hijack_cast"}
    assert pool.restored_companions == {"media_player.cxn_hijack": "media_player.cxn_hijack_cast"}

    # Primary goes offline on stale .203 while an unrelated bedroom TV takes DHCP lease .203!
    hass.states.async_set("media_player.cxn_hijack", "unavailable")
    tv_entry = MockConfigEntry(
        domain="dlna_dmr",
        data={"url": "http://192.0.2.203:8080/description.xml"},
    )
    tv_entry.add_to_hass(hass)
    tv_dev = dev_reg.async_get_or_create(
        config_entry_id=tv_entry.entry_id,
        identifiers={("dlna_dmr", "bedroom-tv")},
        name="Bedroom TV",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "dlna_dmr",
        "bedroom_tv_uid",
        config_entry=tv_entry,
        device_id=tv_dev.id,
        suggested_object_id="bedroom_tv",
    )
    assert refresh_pool_companions(hass, myhome_entry, pool, persist=False) is False
    # Valid prior Cast companion is retained; bedroom TV does NOT hijack it!
    assert pool.companion_map == {"media_player.cxn_hijack": "media_player.cxn_hijack_cast"}

    # Once primary returns online on .17 (still no matching DLNA at .17, matches Cast by name),
    # or on .203, authoritative host matching resumes cleanly.
    hass.config_entries.async_update_entry(cam_entry, data={"host": "192.0.2.17"})
    hass.states.async_set("media_player.cxn_hijack", MediaPlayerState.IDLE)
    assert refresh_pool_companions(hass, myhome_entry, pool, persist=False) is False
    assert pool.companion_map == {"media_player.cxn_hijack": "media_player.cxn_hijack_cast"}

    # --- 2a. Rejected / ambiguous online pairing is pruned from _restored_companions & never resurrects ---
    cast2_entry = MockConfigEntry(domain="cast", data={"host": "192.0.2.99"})
    cast2_entry.add_to_hass(hass)
    cast2_dev = dev_reg.async_get_or_create(
        config_entry_id=cast2_entry.entry_id,
        identifiers={("cast", "cxn-hijack-cast2")},
        name="Living Streamer",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "cast",
        "cxn_hijack_cast2_uid",
        config_entry=cast2_entry,
        device_id=cast2_dev.id,
        suggested_object_id="cxn_hijack_cast2",
    )
    # Remove host match so name match becomes ambiguous while online
    hass.config_entries.async_update_entry(cam_entry, data={"host": "192.0.2.250"})
    assert refresh_pool_companions(hass, myhome_entry, pool, persist=False) is True
    assert pool.companion_map == {}
    assert pool.restored_companions == {}
    assert "media_player.cxn_hijack" in pool.stream_incompatible
    ambig_id = f"{ISSUE_AMBIGUOUS_COMPANION}_gw_review_1_media_player_cxn_hijack"
    assert (DOMAIN, ambig_id) in issue_reg.issues

    # Subsequent brief offline flap must NOT resurrect the dropped companion (also covers offline ambiguous Pass 2!)
    hass.states.async_set("media_player.cxn_hijack", "unavailable")
    assert refresh_pool_companions(hass, myhome_entry, pool, persist=False) is False
    assert pool.companion_map == {}
    assert pool.restored_companions == {}
    assert (DOMAIN, ambig_id) in issue_reg.issues

    # --- 2b. Explicit override is never persisted to restored_companions and clearing it while offline sticks ---
    hass.config_entries.async_update_entry(
        myhome_entry,
        options={
            **myhome_entry.options,
            CONF_DECODER_COMPANION.format(1): "media_player.bedroom_tv",
        },
    )
    assert refresh_pool_companions(hass, myhome_entry, pool, persist=False) is True
    assert pool.companion_map == {"media_player.cxn_hijack": "media_player.bedroom_tv"}
    assert pool.restored_companions == {}
    assert "companions" not in pool.books()

    # Clear override while primary is still offline -> bedroom_tv does NOT resurrect!
    hass.config_entries.async_update_entry(
        myhome_entry,
        options={
            CONF_DECODER_ENTITY.format(1): "media_player.cxn_hijack",
            CONF_DECODER_SOURCE.format(1): 1,
        },
    )
    assert refresh_pool_companions(hass, myhome_entry, pool, persist=False) is True
    assert pool.companion_map == {}
    assert pool.restored_companions == {}

    # Offline primary with NO prior_comp still accepts an unclaimed host/name match in Pass 2
    dev_reg.async_update_device(cast2_dev.id, name_by_user="Unrelated Speaker")
    assert refresh_pool_companions(hass, myhome_entry, pool, persist=False) is True
    assert pool.companion_map == {"media_player.cxn_hijack": "media_player.cxn_hijack_cast"}
    assert pool.restored_companions == {"media_player.cxn_hijack": "media_player.cxn_hijack_cast"}

    # --- 3. Two-pass slot resolution: offline Slot 1 cannot steal a companion claimed by online Slot 2 ---
    slot2_entry = MockConfigEntry(domain="cambridge_audio", data={"host": "192.0.2.17"})
    slot2_entry.add_to_hass(hass)
    slot2_dev = dev_reg.async_get_or_create(
        config_entry_id=slot2_entry.entry_id,
        identifiers={("cambridge_audio", "cxn-slot2")},
        name="Dining Streamer",
    )
    ent_reg.async_get_or_create(
        "media_player",
        "cambridge_audio",
        "cxn_slot2_uid",
        config_entry=slot2_entry,
        device_id=slot2_dev.id,
        suggested_object_id="cxn_slot2",
    )
    hass.states.async_set("media_player.cxn_hijack", "unavailable")
    hass.states.async_set("media_player.cxn_slot2", MediaPlayerState.IDLE)
    # Remove name match on slot1 so slot1 only has prior_comp=cxn_hijack_cast, while slot2 matches it by host .17!
    dev_reg.async_update_device(cast_dev.id, name_by_user="Shared Cast")
    two_slot_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="gw_review_2slot",
        options={
            CONF_DECODER_ENTITY.format(1): "media_player.cxn_hijack",
            CONF_DECODER_SOURCE.format(1): 1,
            CONF_DECODER_ENTITY.format(2): "media_player.cxn_slot2",
            CONF_DECODER_SOURCE.format(2): 2,
        },
    )
    two_slot_entry.add_to_hass(hass)
    two_pool = build_pool(hass, two_slot_entry, resolve_companions=False)
    two_pool.restore({"companions": {"media_player.cxn_hijack": "media_player.cxn_hijack_cast"}})
    assert refresh_pool_companions(hass, two_slot_entry, two_pool, persist=False) is True
    # Slot 2 claimed cxn_hijack_cast in Pass 1; offline Slot 1 does NOT duplicate-bind it in Pass 2!
    assert two_pool.companion_map == {"media_player.cxn_slot2": "media_player.cxn_hijack_cast"}
    assert "media_player.cxn_hijack" in two_pool.stream_incompatible
    assert "media_player.cxn_slot2" not in two_pool.stream_incompatible

    # --- 4. Zero startup repair-issue churn when saved .storage["companions"] covers an offline primary ---
    mac_nochurn = "00:03:50:00:99:03"
    nochurn_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="gw_nochurn",
        unique_id=mac_nochurn,
        title="MH200 NoChurn",
        data={
            CONF_HOST: "192.0.2.42",
            CONF_PORT: 20000,
            CONF_PASSWORD: None,
            CONF_MAC: mac_nochurn,
            CONF_NAME: "MH200 NoChurn",
            CONF_FIRMWARE: "2.0",
        },
        options={
            CONF_DECODER_ENTITY.format(1): "media_player.cxn_hijack",
            CONF_DECODER_SOURCE.format(1): 1,
        },
    )
    nochurn_entry.add_to_hass(hass)
    nochurn_store = MagicMock()
    nochurn_store.async_load = AsyncMock(
        return_value={"companions": {"media_player.cxn_hijack": "media_player.cxn_hijack_cast"}}
    )
    nochurn_store.async_save = AsyncMock()
    nochurn_store.async_delay_save = MagicMock()

    with (
        patch(
            "custom_components.myhome.media_player_pool.decoder_pool_store",
            return_value=nochurn_store,
        ),
        patch(
            "custom_components.myhome.media_player_pool.async_create_incompatible_decoder_issue"
        ) as spy_create_incompat,
        patch(
            "custom_components.myhome.gateway.OWNSession.test_connection",
            return_value={"Success": True, "Message": None},
        ),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop"),
    ):
        assert await hass.config_entries.async_setup(nochurn_entry.entry_id)
        await hass.async_block_till_done()
        spy_create_incompat.assert_not_called()
        assert nochurn_entry.runtime_data.decoder_pool.companion_map == {
            "media_player.cxn_hijack": "media_player.cxn_hijack_cast"
        }
        assert (
            DOMAIN,
            f"{ISSUE_INCOMPATIBLE_DECODER}_gw_nochurn_media_player_cxn_hijack",
        ) not in issue_reg.issues
        assert await hass.config_entries.async_unload(nochurn_entry.entry_id)
        await hass.async_block_till_done()



