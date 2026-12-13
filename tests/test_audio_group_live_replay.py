"""Replay of the live group lifecycle captured on a physical MH200 + F441M (2026-09-29).

Three rooms (badkamer 36 leads Bureau 21 and Eetkamer 23) on the Audio Decoder
decoder: pause, the anti-hiss switch-off that keeps the group, and the resume.
Every assertion here exists because the live run broke without it; the
fixture's ``findings`` say how (see also the README beside it).
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.media_player import MediaPlayerState
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from OWNd.message import OWNSoundEvent
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.decoder_pool import PAUSE_TAKEOVER_AFTER, DecoderPool
from tests.test_component_media_player import _create_test_zone

FIXTURE = json.loads(
    (
        Path(__file__).parent
        / "fixtures"
        / "traces"
        / "mh200_sound_f441m"
        / "live_2026-09-29_group_park_and_resume.json"
    ).read_text(encoding="utf-8")
)
DECODER = "media_player.audio_decoder"
LEADER = "36"
MEMBERS = ("21", "23")


def _entity_id(where: str) -> str:
    return f"media_player.audio_zone_{where}"


@pytest.fixture
def mock_gateway():
    gateway = MagicMock()
    gateway.mac = "00:11:22:33:44:55"
    gateway.log_id = "[MYHOME gateway - 192.168.1.40]"
    gateway.send = AsyncMock()
    gateway.send_status_request = AsyncMock()
    return gateway


async def _plant(hass, mock_gateway):
    """The three rooms grouped on the decoder, amplifiers on, decoder playing."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {DECODER: 2})
    runtime.decoder_pool = pool
    zones = {
        where: _create_test_zone(hass, mock_gateway, runtime, where, _entity_id(where))
        for where in (LEADER, *MEMBERS)
    }
    for zone in zones.values():
        zone._attr_state = MediaPlayerState.ON
    hass.states.async_set(DECODER, "on")
    assert await pool.claim(_entity_id(LEADER)) is not None
    for where in MEMBERS:
        await pool.add_member(_entity_id(LEADER), _entity_id(where))
    zones[LEADER]._active_decoder = DECODER
    hass.states.async_set(DECODER, "playing")
    return zones, pool


def _sent(mock_gateway) -> list[str]:
    return [str(call.args[0]) for call in mock_gateway.send.call_args_list]


def _replay(zones, frames) -> None:
    """Feed captured bus frames to the room they are addressed to."""
    for entry in frames:
        message = OWNSoundEvent.parse(entry["frame"])
        if message is None or getattr(message, "is_source_event", False):
            continue
        where = message.where or ""
        for zone in zones.values():
            if zone.where == where or where.startswith("1") and len(where) == 3:
                zone.handle_event(message)


async def _park(hass, zones) -> None:
    """The decoder has been paused for 60 s: run the anti-hiss timer."""
    leader = zones[LEADER]
    timers = []

    def call_later(_hass, delay, action):
        timers.append((delay, action))
        return MagicMock()

    hass.states.async_set(DECODER, "paused")
    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=call_later):
        leader._async_decoder_state_changed(
            MagicMock(data={"entity_id": DECODER, "new_state": State(DECODER, "paused")})
        )
        assert [delay for delay, _ in timers] == [60.0]
        timers[0][1](None)
    await hass.async_block_till_done()


@pytest.mark.parametrize("state", FIXTURE["decoder_states_seen"]["free"])
@pytest.mark.asyncio
async def test_a_decoder_in_these_states_is_free(hass, state):
    """Both live "all decoders busy" failures happened with the Audio Decoder in "on"."""
    pool = DecoderPool(hass, {DECODER: 2})
    hass.states.async_set(DECODER, state)
    assert await pool.claim(_entity_id(LEADER)) == (DECODER, 2)


@pytest.mark.asyncio
async def test_a_paused_decoder_is_free_only_after_five_minutes(hass):
    pool = DecoderPool(hass, {DECODER: 2})
    hass.states.async_set(DECODER, "paused")
    assert await pool.claim(_entity_id(LEADER)) is None
    later = dt_util.utcnow() + timedelta(seconds=PAUSE_TAKEOVER_AFTER + 1)
    with patch("custom_components.myhome.decoder_pool.dt_util.utcnow", return_value=later):
        assert await pool.claim(_entity_id(LEADER)) == (DECODER, 2)


@pytest.mark.parametrize("state", FIXTURE["decoder_states_seen"]["busy"])
@pytest.mark.asyncio
async def test_a_decoder_in_these_states_is_busy(hass, state):
    pool = DecoderPool(hass, {DECODER: 2})
    hass.states.async_set(DECODER, state)
    assert await pool.claim(_entity_id(LEADER)) is None


@pytest.mark.asyncio
async def test_the_pause_switches_every_amplifier_off_and_keeps_the_group(hass, mock_gateway):
    zones, pool = await _plant(hass, mock_gateway)
    mock_gateway.send.reset_mock()

    await _park(hass, zones)

    assert _sent(mock_gateway) == FIXTURE["park"]["expected_tx"]
    assert pool.get_members(_entity_id(LEADER)) == [_entity_id(w) for w in MEMBERS]
    assert pool.owned_decoder(_entity_id(LEADER)) == DECODER

    # The amplifiers' own OFF echoes come back over the bus: nobody leaves the group.
    _replay(zones, FIXTURE["park"]["bus_rx"])
    await hass.async_block_till_done()
    assert pool.get_members(_entity_id(LEADER)) == [_entity_id(w) for w in MEMBERS]

    # Music Assistant dissolves a group whose leader (or a member) reports "off".
    for zone in zones.values():
        assert zone.state in (MediaPlayerState.PAUSED, MediaPlayerState.IDLE)
    assert zones[LEADER].group_members == [_entity_id(LEADER), *(_entity_id(w) for w in MEMBERS)]


@pytest.mark.asyncio
async def test_play_shows_every_room_on_before_the_slow_wake_frames_and_wakes_them_all(hass, mock_gateway):
    zones, pool = await _plant(hass, mock_gateway)
    await _park(hass, zones)
    mock_gateway.send.reset_mock()

    states_at_first_frame: list[MediaPlayerState] = []

    async def record(*_args, **_kwargs):
        if not states_at_first_frame:
            states_at_first_frame.extend(zone.state for zone in zones.values())

    mock_gateway.send.side_effect = record
    hass.states.async_set(DECODER, "on")  # what the decoder reports before a new stream
    async_mock_service(hass, "media_player", "play_media")
    async_mock_service(hass, "media_player", "turn_on")
    with patch("asyncio.sleep", return_value=None):
        await zones[LEADER].async_play_media("music", "http://example.invalid/stream.mp3")

    assert states_at_first_frame == [MediaPlayerState.ON] * 3
    sent = _sent(mock_gateway)
    for frame in FIXTURE["resume"]["expected_tx_contains"]:
        assert frame in sent, frame
    assert sent.index("*16*3*36##") < sent.index("*16*3*21##") < sent.index("*16*3*23##")
    assert pool.get_members(_entity_id(LEADER)) == [_entity_id(w) for w in MEMBERS]

    # What the bus said back (the MH200's wake burst) leaves everything on, at the captured volumes.
    _replay(zones, FIXTURE["resume"]["bus_rx"])
    for zone in zones.values():
        assert zone.state != MediaPlayerState.OFF
    for where, level in FIXTURE["resume"]["volumes_after"].items():
        assert zones[where]._attr_volume_level == pytest.approx(level / 31.0)


def _queue_only_send(mock_gateway, events: list[str]) -> list[asyncio.Future]:
    """``send`` as the real gateway does it: queue the frame, hand back its write future."""
    futures: list[asyncio.Future] = []

    async def send(command, *_args, **_kwargs):
        events.append(str(command).strip("*#").replace("*", "-"))
        future = asyncio.get_running_loop().create_future()
        futures.append(future)
        return future

    mock_gateway.send.side_effect = send
    return futures


async def _resume_by_play(hass, zones, events, play_media=None):
    hass.states.async_set(DECODER, "on")

    async def default_play_media(call):
        events.append("play_media")

    hass.services.async_register("media_player", "play_media", play_media or default_play_media)
    async_mock_service(hass, "media_player", "turn_on")
    with patch("asyncio.sleep", return_value=None):
        await zones[LEADER].async_play_media("music", "http://example.invalid/stream.mp3")


@pytest.mark.asyncio
async def test_play_queues_each_frame_once_and_the_leader_before_the_stream(hass, mock_gateway):
    """One OFF/ON per room, one route per environment and source, and the stream after the leader."""
    zones, _pool = await _plant(hass, mock_gateway)
    await _park(hass, zones)
    mock_gateway.send.reset_mock()
    events: list[str] = []
    _queue_only_send(mock_gateway, events)

    await _resume_by_play(hass, zones, events)

    frames = [e for e in events if e != "play_media"]
    assert frames == [
        "16-13-36",
        "16-3-36",
        "16-3-102",
        "16-3-132",
        "16-3-122",
        "16-13-21",
        "16-3-21",
        "16-13-23",
        "16-3-23",
    ], frames
    assert len(frames) == len(set(frames)), frames
    leader_frames = {"16-13-36", "16-3-36"}
    assert leader_frames <= set(events[: events.index("play_media")])
    assert events.index("16-3-36") < events.index("play_media")


@pytest.mark.asyncio
async def test_the_wake_echo_window_starts_when_the_off_is_written_not_when_it_is_queued(hass, mock_gateway):
    """Behind other frames the OFF reaches the bus late; its echo is still ours."""
    zones, _pool = await _plant(hass, mock_gateway)
    await _park(hass, zones)
    events: list[str] = []
    futures = _queue_only_send(mock_gateway, events)
    member = zones["23"]

    with patch("custom_components.myhome.media_player.time.monotonic", return_value=100.0):
        await member._async_wake_zone()
    off_written = futures[0]
    off_written.set_result(106.0)  # six seconds behind the other rooms' frames
    await hass.async_block_till_done()

    with patch("custom_components.myhome.media_player.time.monotonic", return_value=107.0):
        assert member._is_wake_echo()
    with patch("custom_components.myhome.media_player.time.monotonic", return_value=110.0):
        assert not member._is_wake_echo()


@pytest.mark.asyncio
async def test_a_failed_play_leaves_no_room_showing_on_while_its_amplifier_is_off(hass, mock_gateway):
    zones, _pool = await _plant(hass, mock_gateway)
    await _park(hass, zones)
    events: list[str] = []
    _queue_only_send(mock_gateway, events)

    async def failing_play_media(call):
        raise RuntimeError("refused")

    with pytest.raises(HomeAssistantError):
        await _resume_by_play(hass, zones, events, failing_play_media)
    assert _pool.owned_decoder(_entity_id(LEADER)) is None  # released, not stuck busy
    await hass.async_block_till_done()

    for zone in zones.values():
        assert not zone._wake_pending
        assert (zone.state == MediaPlayerState.ON) != zone._parked  # on only if its frames went out
    assert not [t for t in asyncio.all_tasks() if "wake group members" in (t.get_name() or "")]


@pytest.mark.asyncio
async def test_a_play_that_finds_every_decoder_busy_does_not_leave_the_group_showing_on(hass, mock_gateway):
    zones, pool = await _plant(hass, mock_gateway)
    await _park(hass, zones)
    events: list[str] = []
    _queue_only_send(mock_gateway, events)
    hass.states.async_set(DECODER, "playing")  # someone else's stream: nothing to claim

    with patch.object(pool, "claim", AsyncMock(return_value=None)), pytest.raises(HomeAssistantError):
        await zones["21"].async_play_media("music", "http://example.invalid/stream.mp3")

    for zone in zones.values():
        assert not zone._wake_pending
        assert zone.state in (MediaPlayerState.PAUSED, MediaPlayerState.IDLE)


@pytest.mark.asyncio
async def test_a_wake_that_is_interrupted_leaves_the_room_parked(hass, mock_gateway):
    zones, _pool = await _plant(hass, mock_gateway)
    await _park(hass, zones)
    mock_gateway.send.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await zones["23"]._async_wake_zone()

    assert zones["23"]._parked


def test_the_fixture_records_the_matrix_source_and_the_hardware_note():
    assert FIXTURE["meta"]["zones"][LEADER]["role"] == "leader"
    assert any("OFF then ON" in note for note in FIXTURE["meta"]["findings"])


WAKE_FIXTURE = json.loads(
    (
        Path(__file__).parent
        / "fixtures"
        / "traces"
        / "mh200_sound_f441m"
        / "live_2026-09-29_group_wake_by_play.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.asyncio
async def test_play_writes_the_same_frames_as_the_live_wake(hass, mock_gateway):
    """The frames the integration wrote on the plant are the ones a replayed play queues."""
    live = [
        f["frame"].strip("*#").replace("*", "-")
        for f in WAKE_FIXTURE["second_play_after_auto_off"]
        if f["dir"] == "tx"
    ]
    zones, _pool = await _plant(hass, mock_gateway)
    await _park(hass, zones)
    mock_gateway.send.reset_mock()
    events: list[str] = []
    _queue_only_send(mock_gateway, events)

    await _resume_by_play(hass, zones, events)

    assert [e for e in events if e != "play_media"] == live


@pytest.mark.asyncio
async def test_multi_cycle_park_and_resume_preserves_topology(hass, mock_gateway):
    """Multiple park and resume cycles keep the group books intact across pause/wake cycles."""
    zones, pool = await _plant(hass, mock_gateway)

    # --- Cycle 1: Park via 60s pause timeout, resume via async_turn_on ---
    await _park(hass, zones)
    for zone in zones.values():
        assert zone.state in (MediaPlayerState.PAUSED, MediaPlayerState.IDLE)
    assert pool.get_members(_entity_id(LEADER)) == [_entity_id(w) for w in MEMBERS]

    # Resume via leader turn_on
    mock_gateway.send.reset_mock()
    with patch("asyncio.sleep", return_value=None):
        await zones[LEADER].async_turn_on()
    await hass.async_block_till_done()

    for zone in zones.values():
        assert zone._attr_state == MediaPlayerState.ON
    assert pool.get_members(_entity_id(LEADER)) == [_entity_id(w) for w in MEMBERS]

    # --- Cycle 2: Park again, receive bus volume report while parked, then resume via play ---
    await _park(hass, zones)
    for zone in zones.values():
        assert zone.state in (MediaPlayerState.PAUSED, MediaPlayerState.IDLE)

    # Dimension 1 volume report arrives during parked state: must NOT wake or dissolve
    vol_msg = OWNSoundEvent.parse("*#16*36*1*15##")
    zones[LEADER].handle_event(vol_msg)
    await hass.async_block_till_done()

    assert zones[LEADER].state in (MediaPlayerState.PAUSED, MediaPlayerState.IDLE)
    assert pool.get_members(_entity_id(LEADER)) == [_entity_id(w) for w in MEMBERS]

    # Resume via play_media
    mock_gateway.send.reset_mock()
    events: list[str] = []
    _queue_only_send(mock_gateway, events)
    await _resume_by_play(hass, zones, events)
    await hass.async_block_till_done()

    for zone in zones.values():
        assert zone._attr_state == MediaPlayerState.ON
    assert pool.get_members(_entity_id(LEADER)) == [_entity_id(w) for w in MEMBERS]

    # --- Cycle 3: Park and explicit turn_off disbands group ---
    await _park(hass, zones)
    await zones[LEADER].async_turn_off()
    await hass.async_block_till_done()

    assert pool.get_members(_entity_id(LEADER)) == []
    assert pool.owned_decoder(_entity_id(LEADER)) is None
    assert zones[LEADER].state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_anti_hiss_auto_off_for_owned_and_unowned_rooms(hass, mock_gateway):
    """Anti-hiss auto-off (3s) shuts down both owned and unowned rooms hearing a stopped decoder."""
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(hass, {DECODER: 2})
    runtime.decoder_pool = pool

    # Owned room (holds decoder claim)
    owned_zone = _create_test_zone(hass, mock_gateway, runtime, "36", _entity_id("36"))
    owned_zone._attr_state = MediaPlayerState.ON
    owned_zone._active_decoder = DECODER
    await pool.claim(_entity_id("36"))

    # Unowned room (hearing Source 2 on the matrix, but not in any group)
    unowned_zone = _create_test_zone(hass, mock_gateway, runtime, "21", _entity_id("21"))
    unowned_zone._attr_state = MediaPlayerState.ON
    unowned_zone._attr_source = "Cambridge"

    # Tuner room (hearing Source 1 on the matrix, where no decoder is wired)
    tuner_zone = _create_test_zone(hass, mock_gateway, runtime, "14", _entity_id("14"))
    tuner_zone._attr_state = MediaPlayerState.ON
    tuner_zone._attr_source = "Radio"

    # Mock timers to capture anti-hiss callbacks
    owned_timers = []
    unowned_timers = []
    tuner_timers = []

    def mock_call_later_owned(_hass, delay, action):
        owned_timers.append((delay, action))
        return MagicMock()

    def mock_call_later_unowned(_hass, delay, action):
        unowned_timers.append((delay, action))
        return MagicMock()

    def mock_call_later_tuner(_hass, delay, action):
        tuner_timers.append((delay, action))
        return MagicMock()

    # Decoder transitions to idle
    hass.states.async_set(DECODER, "idle")

    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=mock_call_later_owned):
        owned_zone._async_decoder_state_changed(
            MagicMock(data={"entity_id": DECODER, "new_state": State(DECODER, "idle"), "old_state": State(DECODER, "playing")})
        )

    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=mock_call_later_unowned):
        unowned_zone._async_decoder_state_changed(
            MagicMock(data={"entity_id": DECODER, "new_state": State(DECODER, "idle"), "old_state": State(DECODER, "playing")})
        )

    with patch("custom_components.myhome.media_player_decoder.async_call_later", side_effect=mock_call_later_tuner):
        tuner_zone._async_decoder_state_changed(
            MagicMock(data={"entity_id": DECODER, "new_state": State(DECODER, "idle"), "old_state": State(DECODER, "playing")})
        )

    # 1. Both owned and unowned rooms armed the 3.0s anti-hiss timer
    assert [d for d, _ in owned_timers] == [3.0]
    assert [d for d, _ in unowned_timers] == [3.0]

    # Tuner room does not hear this decoder, so no timer was armed
    assert tuner_timers == []

    # 2. Fire the auto-off timers
    with patch.object(owned_zone, "async_turn_off", new_callable=AsyncMock) as mock_off_owned, \
         patch.object(unowned_zone, "async_turn_off", new_callable=AsyncMock) as mock_off_unowned:
        owned_timers[0][1](None)
        unowned_timers[0][1](None)
        await hass.async_block_till_done()

        mock_off_owned.assert_called_once()
        mock_off_unowned.assert_called_once()


TAKEOVER_FIXTURE = json.loads(
    (
        Path(__file__).parent
        / "fixtures"
        / "traces"
        / "mh200_sound_f441m"
        / "live_2026-10-16_parked_group_decoder_takeover.json"
    ).read_text(encoding="utf-8")
)


async def _plant_from_takeover_diagnostics(hass, mock_gateway):
    """Reconstruct the exact plant state from the 2026-10-16 diagnostics snapshot."""
    audio_diag = TAKEOVER_FIXTURE["audio_diagnostics"]
    runtime = MyHOMERuntimeData(gateway=mock_gateway)
    pool = DecoderPool(
        hass,
        {DECODER: audio_diag["decoder_pool"]["decoders"]["decoder_1"]["source"]},
        pre_gain_map={DECODER: audio_diag["decoder_pool"]["decoders"]["decoder_1"]["pre_gain_pct"]},
    )
    runtime.decoder_pool = pool

    zones = {}
    for where, meta in TAKEOVER_FIXTURE["meta"]["zones"].items():
        diag_zone = audio_diag["zones"][f"zone_{where}"]
        zone = _create_test_zone(hass, mock_gateway, runtime, where, _entity_id(where))
        zone._environment = str(meta["environment"])
        zone._attr_state = MediaPlayerState(diag_zone["state"])
        zone._attr_volume_level = diag_zone["volume_level"]
        zone._attr_is_volume_muted = diag_zone["is_volume_muted"]
        zone._parked = diag_zone["parked"]
        zone._wake_pending = diag_zone["wake_pending"]
        zone._status_seen = diag_zone["status_seen"]
        if diag_zone["has_decoder"]:
            zone._active_decoder = DECODER
        zones[where] = zone

    # Decoder hardware is off, held by parked group leader zone_17 with member zone_18
    hass.states.async_set(DECODER, audio_diag["decoder_pool"]["decoders"]["decoder_1"]["state"])
    assert await pool.claim(_entity_id("17"), environment="1") == (DECODER, 2)
    await pool.add_member(_entity_id("17"), _entity_id("18"), environment="1")

    # Sync all zones' computed properties into HA state machine (zone_17 and zone_18 report 'idle')
    for zone in zones.values():
        def _sync_state(z=zone):
            hass.states.async_set(z.entity_id, z.state)
        zone.async_write_ha_state = MagicMock(side_effect=_sync_state)
        zone.async_write_ha_state()

    return zones, pool


@pytest.mark.asyncio
async def test_live_2026_10_16_parked_group_yields_decoder_to_bathroom_multiroom_play(hass, mock_gateway):
    """Replay the 2026-10-16 09:27:21 Music Assistant attempt 1 against the captured diagnostics state."""
    zones, pool = await _plant_from_takeover_diagnostics(hass, mock_gateway)
    attempt_1 = TAKEOVER_FIXTURE["music_assistant_attempts"][0]

    # Pre-condition from diagnostics: zone_17 and zone_18 are parked and report 'idle' in HA
    assert zones["17"].state == MediaPlayerState.IDLE
    assert zones["18"].state == MediaPlayerState.IDLE
    assert hass.states.get(_entity_id("17")).state == MediaPlayerState.IDLE
    assert hass.states.get(_entity_id("18")).state == MediaPlayerState.IDLE
    assert pool.owned_decoder(_entity_id("17")) == DECODER

    mock_gateway.send.reset_mock()
    async_mock_service(hass, "media_player", "play_media")

    async def _turn_on_side_effect(call):
        hass.states.async_set(call.data["entity_id"], "on")

    hass.services.async_register("media_player", "turn_on", _turn_on_side_effect)
    async_mock_service(hass, "media_player", "volume_set")

    with patch("asyncio.sleep", return_value=None):
        # Step 1: Music Assistant calls set_members on badkamer (36) adding 21, 23, 22, 35
        await zones["36"].async_join_players(attempt_1["set_members_add"])
        # Step 2: Music Assistant starts Spotify playback on badkamer (36)
        await zones["36"].async_play_media("music", "http://example.invalid/spotify_discovery.mp3")
        await hass.async_block_till_done()

    # 1. Decoder 1 is reassigned to badkamer (36)
    assert pool.owned_decoder(_entity_id("36")) == DECODER
    assert pool.owned_decoder(_entity_id("17")) is None
    assert pool.get_members(_entity_id("17")) == []
    assert set(pool.get_members(_entity_id("36"))) == set(attempt_1["set_members_add"])

    # 2. Displaced parked group (17 + 18) cleanly unparks and transitions to 'off' in HA
    for displaced_where in TAKEOVER_FIXTURE["expected_after_fix"]["displaced_parked_zones"]:
        z = zones[displaced_where]
        assert not z._parked
        assert z._active_decoder is None
        assert z.state == MediaPlayerState.OFF
        assert hass.states.get(_entity_id(displaced_where)).state == MediaPlayerState.OFF

    # 3. No redundant OFF frames were sent to already-off amplifiers 17 and 18
    sent = _sent(mock_gateway)
    for forbidden in TAKEOVER_FIXTURE["expected_after_fix"]["forbidden_tx"]:
        assert forbidden not in sent

    # 4. Expected wake and matrix routing frames were sent for 36 and its newly joined members
    for expected in TAKEOVER_FIXTURE["expected_after_fix"]["expected_attempt_1_tx"]:
        assert expected in sent, expected


@pytest.mark.asyncio
async def test_live_2026_10_16_parked_group_yields_decoder_to_bathroom_two_room_play(hass, mock_gateway):
    """Replay the 2026-10-16 09:27:40 Music Assistant attempt 2 (badkamer 36 + 35 in Environment 3)."""
    zones, pool = await _plant_from_takeover_diagnostics(hass, mock_gateway)
    attempt_2 = TAKEOVER_FIXTURE["music_assistant_attempts"][1]

    mock_gateway.send.reset_mock()
    async_mock_service(hass, "media_player", "play_media")

    async def _turn_on_side_effect(call):
        hass.states.async_set(call.data["entity_id"], "on")

    hass.services.async_register("media_player", "turn_on", _turn_on_side_effect)
    async_mock_service(hass, "media_player", "volume_set")

    with patch("asyncio.sleep", return_value=None):
        await zones["36"].async_join_players(attempt_2["set_members_add"])
        await zones["36"].async_play_media("music", "http://example.invalid/spotify_discovery.mp3")
        await hass.async_block_till_done()

    assert pool.owned_decoder(_entity_id("36")) == DECODER
    assert pool.owned_decoder(_entity_id("17")) is None
    assert zones["17"].state == MediaPlayerState.OFF
    assert zones["18"].state == MediaPlayerState.OFF
    sent = _sent(mock_gateway)
    for forbidden in TAKEOVER_FIXTURE["expected_after_fix"]["forbidden_tx"]:
        assert forbidden not in sent
    for expected in TAKEOVER_FIXTURE["expected_after_fix"]["expected_leader_tx"]:
        assert expected in sent


@pytest.mark.asyncio
async def test_unparked_paused_group_yields_decoder_within_60s_and_powers_off_amplifiers(hass, mock_gateway):
    """Music Assistant has no Stop button: pausing Room A (17+18) and starting Room B (36) within <60s
    claims the paused decoder immediately, cancels Room A's 60s timer, silences 17 & 18 immediately
    BEFORE play_media forwards audio to the backend decoder (no 5s audio blast), and prevents Room A
    from mirroring or auto-joining Room B's stream.
    """
    zones, pool = await _plant_from_takeover_diagnostics(hass, mock_gateway)

    # Simulate Room A (17 + 18) having just been paused in Music Assistant (< 60s ago):
    # physical amplifiers are still ON (_parked = False), decoder is paused, 60s timer is running.
    for where in ("17", "18"):
        zones[where]._parked = False
        zones[where]._attr_state = MediaPlayerState.ON
        zones[where]._attr_source = "Cambridge"
    zones["17"]._active_decoder = DECODER
    hass.states.async_set(DECODER, MediaPlayerState.PAUSED)

    unsub_mock = MagicMock()
    zones["17"]._auto_off_unsub = unsub_mock
    zones["17"]._auto_off_key = (60.0, DECODER)

    for where in ("17", "18"):
        zones[where].async_write_ha_state()
        assert zones[where].state == MediaPlayerState.PAUSED
        assert hass.states.get(_entity_id(where)).state == MediaPlayerState.PAUSED

    mock_gateway.send.reset_mock()
    sent_before_play: list[str] = []

    async def _play_media_side_effect(call):
        sent_before_play.extend(_sent(mock_gateway))
        hass.states.async_set(call.data["entity_id"], MediaPlayerState.PLAYING)

    hass.services.async_register("media_player", "play_media", _play_media_side_effect)
    async_mock_service(hass, "media_player", "turn_on")
    async_mock_service(hass, "media_player", "volume_set")

    await zones["36"].async_play_media("music", "http://example.invalid/new_room_stream.mp3")
    # Trigger decoder state change event to PLAYING after takeover
    for where in ("17", "18"):
        zones[where]._async_decoder_state_changed(
            MagicMock(
                data={
                    "entity_id": DECODER,
                    "old_state": State(DECODER, MediaPlayerState.PAUSED),
                    "new_state": State(DECODER, MediaPlayerState.PLAYING),
                }
            )
        )
    await hass.async_block_till_done()

    # 1. Decoder 1 is immediately reassigned to zone 36
    assert pool.owned_decoder(_entity_id("36")) == DECODER
    assert pool.owned_decoder(_entity_id("17")) is None
    assert pool.get_members(_entity_id("17")) == []

    # 2. Displaced zones 17 & 18 cleared _active_decoder, cancelled the 60s timer,
    # were silenced IMMEDIATELY before play_media reached the decoder, and did NOT auto-join
    unsub_mock.assert_called_once()
    assert "*16*13*17##" in sent_before_play
    assert "*16*13*18##" in sent_before_play
    for where in ("17", "18"):
        assert zones[where]._active_decoder is None
        assert zones[where]._pending_off_task is None
        assert pool.get_leader(_entity_id(where)) is None
        assert zones[where].state == MediaPlayerState.OFF
        assert hass.states.get(_entity_id(where)).state == MediaPlayerState.OFF


@pytest.mark.asyncio
async def test_join_before_play_keeps_reused_displaced_zone_on_and_silences_unkept_room(hass, mock_gateway):
    """In Music Assistant's real sync-group switch order (set_members/join BEFORE play_media),
    a previously paused room kept in the new group (18) stays ON without power-cycling,
    while the unkept displaced room (17) is silenced immediately before audio starts.
    """
    zones, pool = await _plant_from_takeover_diagnostics(hass, mock_gateway)

    for where in ("17", "18"):
        zones[where]._parked = False
        zones[where]._attr_state = MediaPlayerState.ON
        zones[where]._attr_source = "Cambridge"
    zones["17"]._active_decoder = DECODER
    hass.states.async_set(DECODER, MediaPlayerState.PAUSED)
    for where in ("17", "18"):
        zones[where].async_write_ha_state()

    mock_gateway.send.reset_mock()
    sent_before_play: list[str] = []

    async def _play_media_side_effect(call):
        sent_before_play.extend(_sent(mock_gateway))
        hass.states.async_set(call.data["entity_id"], MediaPlayerState.PLAYING)

    hass.services.async_register("media_player", "play_media", _play_media_side_effect)
    async_mock_service(hass, "media_player", "turn_on")
    async_mock_service(hass, "media_player", "volume_set")

    # Step 1 (real MA order): join zone 18 into zone 36's group first
    await zones["36"].async_join_players([_entity_id("18")])
    # Step 2: start playback on zone 36 -> zone 17 is displaced & silenced before play_media;
    # zone 18 is already in zone 36's group and stays ON without an OFF->ON power cycle.
    await zones["36"].async_play_media("music", "http://example.invalid/new_room_stream.mp3")
    await hass.async_block_till_done()

    assert "*16*13*17##" in sent_before_play
    assert "*16*13*18##" not in _sent(mock_gateway)
    assert zones["17"].state == MediaPlayerState.OFF
    assert zones["18"]._attr_state == MediaPlayerState.ON
    assert pool.get_members(_entity_id("36")) == [_entity_id("18")]


@pytest.mark.asyncio
async def test_unjoined_member_rejoined_within_5s_grace_cancels_delayed_off_without_power_cycle(hass, mock_gateway):
    """Departing a group via async_unjoin_player() keeps the 5s _GROUP_LEAVE_GRACE window so
    rejoining the room within 5s cancels _pending_off_task without an OFF->ON cycle.
    """
    zones, pool = await _plant_from_takeover_diagnostics(hass, mock_gateway)

    for where in ("17", "18"):
        zones[where]._parked = False
        zones[where]._attr_state = MediaPlayerState.ON
        zones[where]._attr_source = "Cambridge"
    zones["17"]._active_decoder = DECODER
    hass.states.async_set(DECODER, MediaPlayerState.PLAYING)
    for where in ("17", "18"):
        zones[where].async_write_ha_state()

    mock_gateway.send.reset_mock()
    grace_gate = asyncio.Event()
    real_sleep = asyncio.sleep

    async def _controlled_sleep(delay):
        if delay == 5.0:
            await grace_gate.wait()
        else:
            await real_sleep(0)

    with patch("custom_components.myhome.media_player_group.asyncio.sleep", side_effect=_controlled_sleep):
        await zones["18"].async_unjoin_player()
        assert zones["18"]._pending_off_task is not None
        assert "*16*13*18##" not in _sent(mock_gateway)

        # Rejoin zone 18 within the 5s grace window -> cancels pending OFF with no power cycle
        await zones["17"].async_join_players([_entity_id("18")])
        assert zones["18"]._pending_off_task is None
        grace_gate.set()
        await hass.async_block_till_done()

    assert "*16*13*18##" not in _sent(mock_gateway)
    assert zones["18"]._attr_state == MediaPlayerState.ON
    assert pool.get_members(_entity_id("17")) == [_entity_id("18")]


@pytest.mark.asyncio
async def test_live_exclusive_playback_silences_stray_on_keuken_eetkamer_and_preserves_radio(hass, mock_gateway):
    """Replay reported MH200 + F441M plant bug: Keuken (22) & Eetkamer (23) left physically ON
    on Source 2 after an earlier intercom announcement while Living Room (17) plays FM Radio on
    Source 1. Starting Slaapkamer (35) + Badkamer (36) on Source 2 must silence 22 & 23 BEFORE
    audio starts, prevent them from auto-joining when the decoder goes PLAYING, and leave
    Living Room (17, Source 1) completely untouched.
    """
    zones, pool = await _plant_from_takeover_diagnostics(hass, mock_gateway)
    # Clear parked group on 17+18 so decoder is idle and 17 can listen to FM Radio (Source 1)
    await pool.release(_entity_id("17"))
    for where in ("17", "18"):
        zones[where]._parked = False
        zones[where]._active_decoder = None
        zones[where]._attr_state = MediaPlayerState.OFF

    # Living room (17, Env 1) actively listening to FM Radio (Source 1)
    zones["17"]._attr_state = MediaPlayerState.ON
    zones["17"]._attr_source = "Radio"
    zones["17"].async_write_ha_state()

    # Keuken (22) & Eetkamer (23) in Env 2 left physically ON on Source 2 from earlier intercom
    for where in ("22", "23"):
        zones[where]._attr_state = MediaPlayerState.ON
        zones[where]._attr_source = "Cambridge"
        zones[where]._bus_wake_seq = pool.next_seq()
        zones[where].async_write_ha_state()

    hass.states.async_set(DECODER, MediaPlayerState.IDLE)
    mock_gateway.send.reset_mock()

    # Track exact wire ordering: OFF futures must resolve BEFORE play_media is called
    off_futures: dict[str, asyncio.Future[float]] = {}
    sent_before_play: list[str] = []

    async def _send_side_effect(cmd):
        frame = str(cmd)
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        if frame in ("*16*13*22##", "*16*13*23##"):
            off_futures[frame] = fut
            asyncio.get_running_loop().call_soon(fut.set_result, 1.0)
        else:
            fut.set_result(1.0)
        return fut

    mock_gateway.send = AsyncMock(side_effect=_send_side_effect)

    async def _play_media_side_effect(call):
        sent_before_play.extend(_sent(mock_gateway))
        # Both stray OFF ACK futures MUST already be done before audio starts!
        assert off_futures["*16*13*22##"].done()
        assert off_futures["*16*13*23##"].done()
        hass.states.async_set(call.data["entity_id"], MediaPlayerState.PLAYING)

    hass.services.async_register("media_player", "play_media", _play_media_side_effect)
    async_mock_service(hass, "media_player", "turn_on")
    async_mock_service(hass, "media_player", "volume_set")

    # Music Assistant starts Slaapkamer (35) + Badkamer (36) sync group on Source 2
    await zones["36"].async_join_players([_entity_id("35")])
    await zones["36"].async_play_media("music", "http://example.invalid/ma_stream.mp3")
    await hass.async_block_till_done()

    # 1. Keuken (22) and Eetkamer (23) were turned OFF before play_media reached the decoder
    assert "*16*13*22##" in sent_before_play
    assert "*16*13*23##" in sent_before_play
    assert zones["22"].state == MediaPlayerState.OFF
    assert zones["23"].state == MediaPlayerState.OFF
    assert pool.get_members(_entity_id("36")) == [_entity_id("35")]

    # 2. Living Room (17) on FM Radio (Source 1) was NOT touched
    assert "*16*13*17##" not in _sent(mock_gateway)
    assert zones["17"]._attr_state == MediaPlayerState.ON
    assert zones["17"]._attr_source == "Radio"

    # 3. Bus echo of our own stray OFF frames must NOT wipe routing_recent
    assert zones["36"]._runtime_data.routing_recent
    zones["22"].handle_event(OWNSoundEvent.parse("*16*13*22##"))
    zones["23"].handle_event(OWNSoundEvent.parse("*16*13*23##"))
    await hass.async_block_till_done()
    assert zones["36"]._runtime_data.routing_recent

    # 4. Pressing the physical wall button in Keuken (22) WHILE music is playing still auto-joins (#579)
    zones["22"].handle_event(OWNSoundEvent.parse("*16*3*22##"))
    await hass.async_block_till_done()
    assert set(pool.get_members(_entity_id("36"))) == {_entity_id("35"), _entity_id("22")}
    assert zones["22"].state == MediaPlayerState.PLAYING

