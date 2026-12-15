"""Regression and concurrency tests for PR B (H4 WHO=22 arbitration, H5 lock hierarchy, L5 OWNd builders)."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.media_player.const import MediaPlayerState, MediaType
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity import EntityPlatformState
from OWNd.message import OWNMessage, OWNSoundCommand, OWNSoundDiffusionCommand

from custom_components.myhome.const import (
    CONF_AUTO_JOIN_STREAMING,
    CONF_SOURCE_DEFAULTS,
    CONF_SOURCE_NAME,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.decoder_pool import DecoderPool
from custom_components.myhome.discovery import KnownDevices
from custom_components.myhome.media_player_announce import (
    AnnouncementCoordinator,
    AnnouncementRequest,
)
from custom_components.myhome.media_player_routing import (
    PendingWho22Echo,
    async_send_who22_route,
    parse_who22_routing,
    who22_routing_listener,
)
from custom_components.myhome.sound_source import MyHOMESoundSource
from tests.conftest import attach_platform
from tests.test_component_media_player import _create_test_zone


def _done_future() -> asyncio.Future[float]:
    fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    fut.set_result(time.monotonic())
    return fut


def _make_gateway() -> MagicMock:
    gw = MagicMock()
    gw.mac = "00:11:22:33:44:55"
    gw.log_id = "[MYHOME gateway - 192.168.1.5]"
    gw.send = AsyncMock(side_effect=lambda _cmd: _done_future())
    gw.send_status_request = AsyncMock()
    gw.close = AsyncMock()
    gw.close_listener = AsyncMock(return_value=True)
    return gw


def _make_env(
    hass: HomeAssistant,
    *,
    decoders: dict[str, int] | None = None,
    options: dict[str, Any] | None = None,
) -> tuple[MagicMock, MyHOMERuntimeData, DecoderPool, AnnouncementCoordinator]:
    gw = _make_gateway()
    opts = options if options is not None else {
        CONF_SOURCE_NAME.format(1): "Radio",
        CONF_SOURCE_NAME.format(2): "Streamer",
        CONF_SOURCE_NAME.format(3): "TV",
        CONF_SOURCE_DEFAULTS: {"1": 2, "2": 2, "3": 2},
    }
    gw.config_entry = MagicMock(options=dict(opts))
    runtime = MyHOMERuntimeData(gateway=gw)
    pool = DecoderPool(
        hass,
        decoders if decoders is not None else {"media_player.dec1": 2},
    )
    runtime.decoder_pool = pool
    coord = AnnouncementCoordinator(hass, runtime, entry_title="Test Gateway")
    runtime.announcement_coordinator = coord
    return gw, runtime, pool, coord


def _make_zone(
    hass: HomeAssistant,
    gw: MagicMock,
    runtime: MyHOMERuntimeData,
    where: str,
    entity_id: str,
    *,
    options: dict[str, Any] | None = None,
):
    zone = _create_test_zone(hass, gw, runtime, where, entity_id)
    opts = options if options is not None else dict(gw.config_entry.options)
    zone._options = lambda: dict(opts)
    zone._gateway_handler.config_entry.options = dict(opts)
    return zone


# ── H4: WHO 22 confirmed-only routing & co-environment passive RCA sync ──────


@pytest.mark.asyncio
async def test_h4_rejected_who22_arbitration_and_unconfirmed_command_do_not_teardown_stream(
    hass: HomeAssistant,
) -> None:
    """H4: Unconfirmed WHAT 21 (Channel Request) and WHAT 1 (Command) must never tear down active groups."""
    gw, runtime, pool, _ = _make_env(hass)
    z21 = _make_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z31 = _make_zone(hass, gw, runtime, "31", "media_player.zone_31")
    z21.async_on_remove(runtime.router.subscribe("16", ["21#16"], z21.handle_event))

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim(z21.entity_id, preferred_source=2, environment="2")
    await pool.add_member(z21.entity_id, z31.entity_id, "3")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z21._active_decoder = "media_player.dec1"
    z21._attr_state = MediaPlayerState.ON
    z21._attr_source = "Streamer"
    z31._attr_state = MediaPlayerState.ON
    z31._attr_source = "Streamer"

    known = KnownDevices()
    known.add("21#16")
    listener = who22_routing_listener(runtime.router, known)

    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock
    ) as mock_call:
        # 1. Unconfirmed channel request (*22*21#4#2*5#2#1##) & command (*22*1#4#2*2#1##)
        #    followed by arbitration winner staying on Source 2 (*22*23#4#2*5#2#2##)
        req_msg = OWNMessage.parse("*22*21#4#2*5#2#1##")
        cmd_msg = OWNMessage.parse("*22*1#4#2*2#1##")
        assert parse_who22_routing(req_msg) is None
        assert parse_who22_routing(cmd_msg) is None

        listener(req_msg)
        z21.handle_event(req_msg)
        listener(cmd_msg)
        z21.handle_event(cmd_msg)
        await hass.async_block_till_done()

        assert z21.source == "Streamer"
        assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
        assert pool.get_members(z21.entity_id) == [z31.entity_id]
        mock_call.assert_not_called()

        # Arbitration resolves to existing Source 2 (WHAT 23) — stream continues uninterrupted
        listener(OWNMessage.parse("*22*23#4#2*5#2#2##"))
        await hass.async_block_till_done()
        assert z21.source == "Streamer"
        assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
        assert pool.get_members(z21.entity_id) == [z31.entity_id]
        mock_call.assert_not_called()

        # 2. Confirmed OK (*22*2#4#2*5#2#1##) genuinely switches env 2 to Source 1 -> transfers leadership to z31
        listener(OWNMessage.parse("*22*2#4#2*5#2#1##"))
        await hass.async_block_till_done()
        assert z21.source == "Radio"
        assert pool.owned_decoder(z21.entity_id) is None
        assert pool.owned_decoder(z31.entity_id) == "media_player.dec1"
        mock_call.assert_not_called()


@pytest.mark.asyncio
async def test_h4_confirm_env_hw_source_syncs_co_env_siblings_on_passive_rca(
    hass: HomeAssistant,
) -> None:
    """H4: _confirm_env_hw_source propagates _attr_source and clears _selected_source_while_off on co-env siblings."""
    gw, runtime, _, _ = _make_env(hass)
    z21 = _make_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z22 = _make_zone(hass, gw, runtime, "22", "media_player.zone_22")
    z31 = _make_zone(hass, gw, runtime, "31", "media_player.zone_31")

    z21._attr_state = MediaPlayerState.ON
    z22._attr_state = MediaPlayerState.OFF
    z22._attr_source = "Radio"
    z22._selected_source_while_off = 1
    z22._platform_state = EntityPlatformState.ADDED
    z22.async_write_ha_state()
    z31._attr_state = MediaPlayerState.ON
    z31._attr_source = "Radio"
    z31._platform_state = EntityPlatformState.ADDED
    z31.async_write_ha_state()

    with (
        patch.object(
            z22,
            "async_schedule_update_ha_state",
            wraps=z22.async_schedule_update_ha_state,
        ) as z22_sched,
        patch.object(
            z31,
            "async_schedule_update_ha_state",
            wraps=z31.async_schedule_update_ha_state,
        ) as z31_sched,
    ):
        z21._confirm_env_hw_source("2", 2)

        assert z21._confirmed_hw_source == 2
        assert z22._confirmed_hw_source is None
        assert z22._attr_source == "Streamer"
        assert z22._selected_source_while_off is None
        assert z22_sched.call_count == 1
        # HA MediaPlayerEntity omits the 'source' state attribute while OFF, so
        # verify the state write fired and check the live attribute once ON below.
        assert hass.states.get(z22.entity_id) is not None
        # Zone in another environment is untouched
        assert z31._confirmed_hw_source is None
        assert z31._attr_source == "Radio"
        z31_sched.assert_not_called()

        # Re-confirming identical source does not emit a redundant HA state push
        z21._confirm_env_hw_source("2", 2)
        assert z22_sched.call_count == 1

        # When sibling is ON, _attr_source, HA state attribute, and _confirmed_hw_source propagate
        z22._attr_state = MediaPlayerState.ON
        z22.async_write_ha_state()
        st22_before = hass.states.get(z22.entity_id)
        assert st22_before is not None and st22_before.attributes.get("source") == "Streamer"
        z21._confirm_env_hw_source("2", 3)
        assert z22._attr_source == "TV"
        assert z22._confirmed_hw_source == 3
        assert z22_sched.call_count == 2
        st22 = hass.states.get(z22.entity_id)
        assert st22 is not None and st22.attributes.get("source") == "TV"


# ── H5: DecoderPool allow_borrowed + 3-tier lock hierarchy & races ───────────


@pytest.mark.asyncio
async def test_h5_decoder_pool_allow_borrowed_flag(hass: HomeAssistant) -> None:
    """H5: remove_member, transfer_leadership, and release enforce borrowed guard unless allow_borrowed=True."""
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim("media_player.z1", preferred_source=1, environment="1")
    await pool.add_member("media_player.z1", "media_player.z2", "2")
    await pool.add_member("media_player.z1", "media_player.z3", "3")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    pool.reserve_borrowed_decoder("media_player.dec1")

    # Default allow_borrowed=False refuses all three mutations
    assert await pool.remove_member("media_player.z2") is None
    assert await pool.transfer_leadership("media_player.z1", "media_player.z2") is None
    assert await pool.release("media_player.z1") is None

    # Explicit allow_borrowed=True permits coordinator-owned cleanup mutations
    assert await pool.remove_member("media_player.z2", allow_borrowed=True) == "media_player.dec1"
    assert await pool.transfer_leadership(
        "media_player.z1", "media_player.z3", allow_borrowed=True
    ) == ("media_player.dec1", 1)
    assert await pool.release("media_player.z3", allow_borrowed=True) == "media_player.dec1"
    assert pool.get_decoder_owner("media_player.dec1") is None
    pool.release_borrowed_decoder("media_player.dec1")


@pytest.mark.asyncio
async def test_h5_coordinator_sorted_teardown_locks_retry_and_deferred_borrowed_release(
    hass: HomeAssistant,
) -> None:
    """H5: Coordinator retries sorted _teardown_lock acquisition on registry change and holds borrowed lock across detach."""
    gw, runtime, pool, coord = _make_env(hass)
    z11 = _make_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _make_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z41 = _make_zone(hass, gw, runtime, "41", "media_player.zone_41")
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    await pool.add_member(z11.entity_id, z21.entity_id, "2")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON
    z41._attr_state = MediaPlayerState.OFF

    # Hold z21._teardown_lock while announcement starts, add z31 dynamically so retry path triggers
    orig_transfer = pool.transfer_leadership
    saw_borrowed_in_detach = False
    untouched_claim_blocked = False

    async def _spy_transfer(
        old_leader: str, new_leader: str, *, allow_borrowed: bool = False
    ):
        nonlocal saw_borrowed_in_detach, untouched_claim_blocked
        saw_borrowed_in_detach = pool.is_borrowed("media_player.dec1")
        # Untouched zone MUST NOT be able to steal the borrowed decoder mid-detach
        untouched_claim = await pool.claim(
            z41.entity_id, preferred_source=2, environment="4"
        )
        untouched_claim_blocked = untouched_claim is None
        return await orig_transfer(
            old_leader, new_leader, allow_borrowed=allow_borrowed
        )

    async def _play_mark_ext_off(*_args: Any, **_kwargs: Any) -> None:
        coord.record_external_off(z11.entity_id)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", side_effect=_play_mark_ext_off),
        patch.object(pool, "transfer_leadership", side_effect=_spy_transfer),
    ):
        async with z21._teardown_lock:
            ann_task = asyncio.create_task(
                coord.async_announce(
                    AnnouncementRequest(
                        target_zones=(z11.entity_id,),
                        media_content_id="https://cdn.example.com/chime.mp3",
                        lead_in_ms=0,
                        restore=True,
                    )
                )
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            # Dynamically add a new zone while coordinator is waiting on z21._teardown_lock
            z31 = _make_zone(hass, gw, runtime, "31", "media_player.zone_31")
            z31._attr_state = MediaPlayerState.OFF

        await asyncio.wait_for(ann_task, timeout=5.0)

    assert saw_borrowed_in_detach is True
    assert untouched_claim_blocked is True
    assert pool.is_borrowed("media_player.dec1") is False
    # Leadership transferred cleanly to z21 despite borrowed protection
    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    assert z11._announcing is False
    assert z21._announcing is False
    assert z31._announcing is False


@pytest.mark.asyncio
async def test_h5_turn_on_unpark_deadlock_free_and_announce_guards(
    hass: HomeAssistant,
) -> None:
    """H5: async_turn_on releases _teardown_lock before awaiting members_task and respects announce/borrowed guards."""
    gw, runtime, pool, coord = _make_env(hass)
    z11 = _make_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _make_zone(hass, gw, runtime, "21", "media_player.zone_21")
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    await pool.add_member(z11.entity_id, z21.entity_id, "2")
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.OFF
    z11._parked = True
    z21._attr_state = MediaPlayerState.OFF
    z21._parked = True

    # 1. Deadlock-free concurrent async_turn_on() + announcement on member z21
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
    ):
        await asyncio.wait_for(
            asyncio.gather(
                z11.async_turn_on(),
                coord.async_announce(
                    AnnouncementRequest(
                        target_zones=(z21.entity_id,),
                        media_content_id="https://cdn.example.com/bell.mp3",
                        lead_in_ms=0,
                    )
                ),
            ),
            timeout=5.0,
        )
    assert z11._announcing is False
    assert z21._announcing is False
    assert z11._wake_pending is False
    assert z21._wake_pending is False

    # 2. async_turn_on suspended on _teardown_lock aborts when _announcing latches
    z11._attr_state = MediaPlayerState.OFF
    z11._parked = False
    gw.send.reset_mock()
    async with z11._teardown_lock:
        t_on = asyncio.create_task(z11.async_turn_on())
        await asyncio.sleep(0)
        z11._announcing = True
    await t_on
    gw.send.assert_not_called()
    z11._announcing = False

    # 3. _async_unpark_group returns None immediately when decoder is borrowed
    z11._parked = True
    z21._parked = True
    pool.reserve_borrowed_decoder("media_player.dec1")
    gw.send.reset_mock()
    assert await z11._async_unpark_group() is None
    gw.send.assert_not_called()
    pool.release_borrowed_decoder("media_player.dec1")

    # 4. _async_unpark_group skips routing/members if decoder becomes borrowed mid-wake
    async def _borrow_on_wake() -> None:
        pool.reserve_borrowed_decoder("media_player.dec1")

    with patch.object(z11, "_async_wake_zone", side_effect=_borrow_on_wake):
        assert await z11._async_unpark_group() is None
    pool.release_borrowed_decoder("media_player.dec1")

    # 5. _async_wake_parked_members skips member when borrowed before wake or between wake and route
    z21._attr_state = MediaPlayerState.OFF
    gw.send.reset_mock()
    pool.reserve_borrowed_decoder("media_player.dec1")
    await z11._async_wake_parked_members(
        [z21], 2, set(), pool=pool, decoder_id="media_player.dec1"
    )
    gw.send.assert_not_called()
    pool.release_borrowed_decoder("media_player.dec1")

    async def _borrow_after_member_wake() -> None:
        pool.reserve_borrowed_decoder("media_player.dec1")

    with (
        patch.object(z21, "_async_wake_zone", side_effect=_borrow_after_member_wake),
        patch.object(z21, "_route_to", new_callable=AsyncMock) as route_mock,
    ):
        await z11._async_wake_parked_members(
            [z21], 2, set(), pool=pool, decoder_id="media_player.dec1"
        )
        route_mock.assert_not_called()
    pool.release_borrowed_decoder("media_player.dec1")
    for z in (z11, z21):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_h5_group_join_unjoin_park_drop_autojoin_and_play_turnoff_races(
    hass: HomeAssistant,
) -> None:
    """H5: Cover per-member lock/borrowed guards in join, unjoin, park, drop, auto-join, play_media, and turn_off."""
    gw, runtime, pool, _ = _make_env(hass)
    z11 = _make_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _make_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z31 = _make_zone(hass, gw, runtime, "31", "media_player.zone_31")
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 1. async_join_players: decoder borrowed mid-member _route_to skips _async_wake_zone
    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON

    async def _borrow_during_join_route(*_args: Any, **_kwargs: Any) -> None:
        pool.reserve_borrowed_decoder("media_player.dec1")

    with (
        patch.object(z21, "_route_to", side_effect=_borrow_during_join_route),
        patch.object(z21, "_async_wake_zone", new_callable=AsyncMock) as wake_mock,
    ):
        await z11.async_join_players([z21.entity_id])
        wake_mock.assert_not_called()
    pool.release_borrowed_decoder("media_player.dec1")

    # 2. async_unjoin_player (member): aborts if _announcing flips while waiting on _teardown_lock
    async with z21._teardown_lock:
        t_unjoin = asyncio.create_task(z21.async_unjoin_player())
        await asyncio.sleep(0)
        z21._announcing = True
    await t_unjoin
    assert pool.get_leader(z21.entity_id) == z11.entity_id
    assert z21._pending_off_task is None
    z21._announcing = False

    # 3. async_unjoin_player (member): aborts cleanly if decoder is borrowed (remove_group_member refuses)
    pool.reserve_borrowed_decoder("media_player.dec1")
    await z21.async_unjoin_player()
    assert pool.get_leader(z21.entity_id) == z11.entity_id
    assert z21._pending_off_task is None
    pool.release_borrowed_decoder("media_player.dec1")

    # 4. _async_drop_from_group: aborts when _announcing or when decoder borrowed
    async with z21._teardown_lock:
        t_drop = asyncio.create_task(z21._async_drop_from_group(pool, z11.entity_id))
        await asyncio.sleep(0)
        z21._announcing = True
    await t_drop
    assert pool.get_leader(z21.entity_id) == z11.entity_id
    z21._announcing = False

    pool.reserve_borrowed_decoder("media_player.dec1")
    await z21._async_drop_from_group(pool, z11.entity_id)
    assert pool.get_leader(z21.entity_id) == z11.entity_id
    pool.release_borrowed_decoder("media_player.dec1")

    # 5. _async_park_group: skips announcing member without touching it
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON
    z21._announcing = True
    await z11._async_park_group()
    assert z11._parked is True
    assert z21._parked is False
    assert z21._attr_state == MediaPlayerState.ON
    z11._parked = False
    z11._attr_state = MediaPlayerState.ON
    z21._announcing = False

    # 6. _async_auto_join_active_stream: re-validation under _teardown_lock + add_member None guard
    opts_aj = {**gw.config_entry.options, CONF_AUTO_JOIN_STREAMING: True}
    z31._options = lambda: dict(opts_aj)
    z31._attr_state = MediaPlayerState.ON
    z31._attr_source = "Streamer"
    z31._bus_wake_seq = pool.claim_seq("media_player.dec1") + 5
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)

    async with z31._teardown_lock:
        t_aj = asyncio.create_task(z31._async_auto_join_active_stream())
        await asyncio.sleep(0)
        z31._announcing = True
    await t_aj
    assert pool.get_leader(z31.entity_id) is None
    z31._announcing = False

    with patch.object(pool, "add_member", AsyncMock(return_value=None)):
        await z31._async_auto_join_active_stream()
    assert pool.get_leader(z31.entity_id) is None

    # 7. _async_play_media Step 3: borrowed decoder flip after _async_wake_zone aborts before _route_to;
    #    and flip after _route_to aborts before forwarding play_media
    await pool.release(z11.entity_id)
    z11._active_decoder = None
    z11._attr_state = MediaPlayerState.OFF
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    async def _borrow_in_wake() -> None:
        pool.reserve_borrowed_decoder("media_player.dec1")

    with (
        patch.object(z11, "_async_wake_zone", side_effect=_borrow_in_wake),
        patch.object(z11, "_route_to", new_callable=AsyncMock) as route_mock,
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc_mock,
    ):
        await z11.async_play_media(MediaType.MUSIC, "https://cdn.example.com/song.mp3")
        route_mock.assert_not_called()
        svc_mock.assert_not_called()
    pool.release_borrowed_decoder("media_player.dec1")
    await pool.release(z11.entity_id)
    z11._active_decoder = None

    async def _borrow_in_route(*_args: Any, **_kwargs: Any) -> None:
        pool.reserve_borrowed_decoder("media_player.dec1")

    with (
        patch.object(z11, "_route_to", side_effect=_borrow_in_route),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as svc_mock,
    ):
        await z11.async_play_media(MediaType.MUSIC, "https://cdn.example.com/song.mp3")
        svc_mock.assert_not_called()
    pool.release_borrowed_decoder("media_player.dec1")

    # 8. _async_handle_turn_off: skips announcing member and preserves borrowed decoder
    z11._attr_state = MediaPlayerState.ON
    z11._parked = True  # parked leader dissolves group instead of handing over
    z21._attr_state = MediaPlayerState.ON
    z21._announcing = True
    await pool.add_member(z11.entity_id, z21.entity_id, "2")

    async def _borrow_on_send(_cmd: Any) -> asyncio.Future[float]:
        pool.reserve_borrowed_decoder("media_player.dec1")
        return _done_future()

    with (
        patch.object(gw, "send", AsyncMock(side_effect=_borrow_on_send)),
        patch.object(z11, "_async_stop_decoder", new_callable=AsyncMock) as stop_mock,
    ):
        await z11._async_handle_turn_off(from_bus=False)
        stop_mock.assert_not_called()
    assert z21._attr_state == MediaPlayerState.ON
    assert pool.owned_decoder(z11.entity_id) == "media_player.dec1"
    z21._announcing = False
    pool.release_borrowed_decoder("media_player.dec1")
    await pool.release(z11.entity_id)
    for z in (z11, z21, z31):
        z._cancel_auto_off()
        z._cancel_pending_off()


# ── L5: OWNd builder migrations & area-scoped WHO 22 disconnect ──────────────


@pytest.mark.asyncio
async def test_l5_ownd_builders_and_area_scoped_who22_disconnect(
    hass: HomeAssistant,
) -> None:
    """L5: Verify OWNd builders in sound_source, media_player_zone, and area-scoped disconnect in media_player_routing."""
    gw = _make_gateway()
    runtime = MyHOMERuntimeData(gateway=gw)

    # 1. WHO 22 sound_source seek_up / seek_down via OWNSoundDiffusionCommand builders
    gw_who22 = _make_gateway()
    gw_who22.profile_supports_who = MagicMock(side_effect=lambda who: who == 22)
    who22_tuner = MyHOMESoundSource(
        hass=hass,
        name="FM 22",
        device_id="101#16",
        who="16",
        where="101",
        manufacturer="BTicino",
        model="Audio Source",
        gateway=gw_who22,
    )
    who22_tuner.hass = hass
    who22_tuner.entity_id = "media_player.fm_22"
    who22_tuner.async_schedule_update_ha_state = MagicMock()
    entry = MagicMock()
    entry.data = {CONF_MAC: gw.mac}
    entry.runtime_data = runtime
    attach_platform(who22_tuner, entry)

    await who22_tuner.async_seek_up()
    await who22_tuner.async_seek_down()
    assert [str(c.args[0]) for c in gw_who22.send.call_args_list] == [
        str(OWNSoundDiffusionCommand.seek_up("2#1")),
        str(OWNSoundDiffusionCommand.seek_down("2#1")),
    ]

    # 2. WHO 16 sound_source store_station via OWNSoundCommand.store_station
    gw.send.reset_mock()
    who16_tuner = MyHOMESoundSource(
        hass=hass,
        name="FM 16",
        device_id="101#16",
        who="16",
        where="101",
        manufacturer="BTicino",
        model="Audio Source",
        gateway=gw,
    )
    who16_tuner.hass = hass
    who16_tuner.entity_id = "media_player.fm_16"
    who16_tuner.async_schedule_update_ha_state = MagicMock()
    attach_platform(who16_tuner, entry)

    await who16_tuner.async_store_station(4)
    assert [str(c.args[0]) for c in gw.send.call_args_list] == [
        str(OWNSoundCommand.store_station("101", 4))
    ]

    # 3. media_player_zone._cmd_status_requests() guards empty _where and uses OWNSoundCommand.status
    z11 = _create_test_zone(hass, gw, runtime, "11", "media_player.zone_11")
    assert [str(c) for c in z11._cmd_status_requests()] == [str(OWNSoundCommand.status("11"))]
    z11._where = ""
    assert z11._cmd_status_requests() == ()

    # 4. async_send_who22_route emits area-scoped *22*0#4#<env>*6## (NEVER global area 0) + OWNd route frame
    gw.send.reset_mock()
    recent: dict[str, float] = {}
    echoes: dict[str, deque[PendingWho22Echo]] = {}
    await async_send_who22_route(
        gw.send,
        "2",
        3,
        routing_recent=recent,
        who22_disconnect_echoes=echoes,
    )
    sent_frames = [str(c.args[0]) for c in gw.send.call_args_list]
    assert sent_frames == [
        "*22*0#4#2*6##",
        str(
            OWNSoundDiffusionCommand.turn_on_with_source(
                OWNSoundDiffusionCommand.source_address(3), 2
            )
        ),
    ]
    assert "*22*0#4#0*6##" not in sent_frames


# ── Round-2 PR #1119 concurrency regressions (split-lock + dynamic removal) ──


@pytest.mark.asyncio
async def test_h5_zero_split_lock_window_across_turn_off_parked_handover_and_source_drop(
    hass: HomeAssistant,
) -> None:
    """Round-2 #1: borrow_for_announcement() runs inside zone_locks so no split-lock window exists."""
    gw, runtime, pool, coord = _make_env(hass)
    z11 = _make_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _make_zone(hass, gw, runtime, "21", "media_player.zone_21")
    z31 = _make_zone(hass, gw, runtime, "31", "media_player.zone_31")

    # ── 1. Standalone async_turn_off() suspended at gw.send(turn_off) ────────
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.OFF
    z31._attr_state = MediaPlayerState.OFF

    in_off_send = asyncio.Event()
    resume_off_send = asyncio.Event()
    orig_send = gw.send.side_effect

    async def _blocking_z11_off(cmd: Any) -> asyncio.Future[float]:
        if str(cmd) == "*16*13*11##" and not in_off_send.is_set():
            in_off_send.set()
            await resume_off_send.wait()
        return orig_send(cmd)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
        patch.object(gw, "send", AsyncMock(side_effect=_blocking_z11_off)),
    ):
        t_off = asyncio.create_task(z11.async_turn_off())
        await in_off_send.wait()
        t_ann = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=(z21.entity_id,),
                    media_content_id="https://cdn.example.com/s1.mp3",
                    lead_in_ms=0,
                    restore=True,
                )
            )
        )
        for _ in range(5):
            await asyncio.sleep(0)
        # Coordinator MUST NOT borrow dec1 until z11 releases _teardown_lock
        assert pool.is_borrowed("media_player.dec1") is False
        resume_off_send.set()
        await asyncio.wait_for(asyncio.gather(t_off, t_ann), timeout=5.0)

    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._active_decoder is None
    assert pool.get_decoder_owner("media_player.dec1") is None

    # ── 2. Parked leader async_turn_off() + defensive borrowed guard ─────────
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    await pool.add_member(z11.entity_id, z21.entity_id, "2")
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.OFF
    z11._parked = True
    z21._attr_state = MediaPlayerState.OFF
    z21._parked = True

    in_park_off = asyncio.Event()
    resume_park_off = asyncio.Event()

    async def _blocking_park_off(cmd: Any) -> asyncio.Future[float]:
        if str(cmd) == "*16*13*11##" and not in_park_off.is_set():
            in_park_off.set()
            await resume_park_off.wait()
        return orig_send(cmd)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
        patch.object(gw, "send", AsyncMock(side_effect=_blocking_park_off)),
    ):
        t_off = asyncio.create_task(z11.async_turn_off())
        await in_park_off.wait()
        t_ann = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=(z31.entity_id,),
                    media_content_id="https://cdn.example.com/s2.mp3",
                    lead_in_ms=0,
                    restore=True,
                )
            )
        )
        for _ in range(5):
            await asyncio.sleep(0)
        assert pool.is_borrowed("media_player.dec1") is False
        resume_park_off.set()
        await asyncio.wait_for(asyncio.gather(t_off, t_ann), timeout=5.0)

    assert z11._parked is False
    assert z21._parked is False
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert pool.get_members(z11.entity_id) == []

    # Defensive guard at media_player.py:1356: if initial_owned IS borrowed while
    # a non-announcing member is in a parked group, member is NOT turned off/unparked.
    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    await pool.add_member(z11.entity_id, z21.entity_id, "2")
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.OFF
    z11._parked = True
    z21._attr_state = MediaPlayerState.OFF
    z21._parked = True
    z21._announcing = False

    async def _borrow_on_leader_off(_cmd: Any) -> asyncio.Future[float]:
        pool.reserve_borrowed_decoder("media_player.dec1")
        return _done_future()

    with patch.object(gw, "send", AsyncMock(side_effect=_borrow_on_leader_off)) as send_mock:
        await z11._async_handle_turn_off(from_bus=False)
        # Only z11's own turn-off went out; z21 was skipped because initial_owned was borrowed
        assert [str(c.args[0]) for c in send_mock.call_args_list] == ["*16*13*11##"]
    assert z21._parked is True
    assert pool.owned_decoder(z11.entity_id) == "media_player.dec1"
    pool.release_borrowed_decoder("media_player.dec1")
    await pool.release(z11.entity_id)
    z11._active_decoder = None
    z21._parked = False

    # ── 3. Active ON leader wall-panel OFF (from_bus=True) vs borrow inside zone_locks ─
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    await pool.add_member(z11.entity_id, z21.entity_id, "2")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.ON

    in_borrow = asyncio.Event()
    resume_borrow = asyncio.Event()
    orig_borrow = pool.borrow_for_announcement

    async def _slow_borrow(*args: Any, **kwargs: Any):
        result = await orig_borrow(*args, **kwargs)
        in_borrow.set()
        await resume_borrow.wait()
        return result

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
        patch.object(pool, "borrow_for_announcement", side_effect=_slow_borrow),
    ):
        t_ann = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=(z31.entity_id,),
                    media_content_id="https://cdn.example.com/s3.mp3",
                    lead_in_ms=0,
                    restore=True,
                )
            )
        )
        await in_borrow.wait()
        # Wall-panel OFF arrives while coordinator already borrowed dec1 inside zone_locks:
        # must wait on z11._teardown_lock until _announcing=True and then record_external_off!
        t_bus_off = asyncio.create_task(z11._async_handle_turn_off(from_bus=True))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not t_bus_off.done()
        resume_borrow.set()
        await asyncio.wait_for(asyncio.gather(t_ann, t_bus_off), timeout=5.0)

    # z11 MUST stay OFF (never resurrected ON) and leadership transfers to z21
    assert z11._attr_state == MediaPlayerState.OFF
    assert z11._active_decoder is None
    assert pool.owned_decoder(z21.entity_id) == "media_player.dec1"
    await pool.release(z21.entity_id)
    z21._active_decoder = None

    # ── 4. Wall-panel source change suspended at _async_stop_decoder() ───────
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    await pool.claim(z11.entity_id, preferred_source=2, environment="1")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    z11._active_decoder = "media_player.dec1"
    z11._attr_state = MediaPlayerState.ON
    z21._attr_state = MediaPlayerState.OFF

    in_stop = asyncio.Event()
    resume_stop = asyncio.Event()
    orig_stop = z11._async_stop_decoder

    async def _blocking_stop(dec_id: str | None) -> None:
        if not in_stop.is_set():
            in_stop.set()
            await resume_stop.wait()
        await orig_stop(dec_id)

    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
        patch.object(z11, "_async_stop_decoder", side_effect=_blocking_stop),
    ):
        t_drop = asyncio.create_task(
            z11._async_drop_leader_on_source_change(pool, 1, "1")
        )
        await in_stop.wait()
        t_ann = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=(z21.entity_id,),
                    media_content_id="https://cdn.example.com/s4.mp3",
                    lead_in_ms=0,
                    restore=True,
                )
            )
        )
        for _ in range(5):
            await asyncio.sleep(0)
        assert pool.is_borrowed("media_player.dec1") is False
        resume_stop.set()
        await asyncio.wait_for(asyncio.gather(t_drop, t_ann), timeout=5.0)

    assert z11._active_decoder is None
    assert pool.get_decoder_owner("media_player.dec1") is None
    for z in (z11, z21, z31):
        z._cancel_auto_off()
        z._cancel_pending_off()


@pytest.mark.asyncio
async def test_h5_target_zone_removed_or_renamed_while_awaiting_zone_locks(
    hass: HomeAssistant,
) -> None:
    """Round-2 #2: Removing/renaming target zone while awaiting zone_locks never raises KeyError."""
    gw, runtime, pool, coord = _make_env(hass)
    z11 = _make_zone(hass, gw, runtime, "11", "media_player.zone_11")
    z21 = _make_zone(hass, gw, runtime, "21", "media_player.zone_21")
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    z11._attr_state = MediaPlayerState.OFF
    z21._attr_state = MediaPlayerState.OFF

    # 1. Sole target zone removed while awaiting z21._teardown_lock -> clean ServiceValidationError
    async with z21._teardown_lock:
        ann_task = asyncio.create_task(
            coord.async_announce(
                AnnouncementRequest(
                    target_zones=(z11.entity_id,),
                    media_content_id="https://cdn.example.com/gone.mp3",
                    lead_in_ms=0,
                )
            )
        )
        for _ in range(3):
            await asyncio.sleep(0)
        runtime.media_players.pop(z11.entity_id)

    with pytest.raises(ServiceValidationError) as err_info:
        await asyncio.wait_for(ann_task, timeout=5.0)
    assert err_info.value.translation_key == "announce_no_target_zones"
    assert not z21._teardown_lock.locked()
    assert pool.is_borrowed("media_player.dec1") is False

    # 2. One of two target zones removed while awaiting z21._teardown_lock -> proceeds on surviving z21
    runtime.media_players[z11.entity_id] = z11
    with (
        patch("custom_components.myhome.media_player_announce.DEFAULT_RELAY_SETTLE_DELAY", 0.0),
        patch(
            "custom_components.myhome.media_player_announce.async_process_play_media_url",
            side_effect=lambda _h, u: u,
        ),
        patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock),
        patch.object(coord, "_async_wait_for_playback", new_callable=AsyncMock),
    ):
        async with z21._teardown_lock:
            ann_partial = asyncio.create_task(
                coord.async_announce(
                    AnnouncementRequest(
                        target_zones=(z11.entity_id, z21.entity_id),
                        media_content_id="https://cdn.example.com/survive.mp3",
                        lead_in_ms=0,
                    )
                )
            )
            for _ in range(3):
                await asyncio.sleep(0)
            runtime.media_players.pop(z11.entity_id)

        await asyncio.wait_for(ann_partial, timeout=5.0)

    assert not z21._teardown_lock.locked()
    assert z21._announcing is False
    assert pool.is_borrowed("media_player.dec1") is False
    z21._cancel_auto_off()
    z21._cancel_pending_off()
