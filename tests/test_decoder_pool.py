"""Unit tests for DecoderPool -- the thread-safe decoder allocation manager.

Tests cover:
- Basic claim / release lifecycle
- Idempotent re-claim (same zone gets same decoder back)
- Pool exhaustion (all decoders busy)
- Concurrent claims via asyncio (lock validation)
- Saving and restoring the books across restarts
- Not taking over a decoder another player paused
- Pre-gain lookup
- UNAVAILABLE state treated as busy (not idle)
"""

import asyncio
import platform
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Fix: pytest-homeassistant-custom-component overrides the event loop policy
# to IocpProactor on Windows, which requires socket.socketpair() at creation.
# pytest-socket blocks this call and causes SocketBlockedError.
# Switching to SelectorEventLoopPolicy avoids the socketpair call.
if platform.system() == "Windows":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from homeassistant.components.media_player import MediaPlayerState
from homeassistant.util import dt as dt_util

from custom_components.myhome.decoder_pool import (
    PAUSE_TAKEOVER_AFTER,
    STORAGE_VERSION,
    DecoderPool,
    EnvironmentBusyError,
    decoder_pool_store,
)

# -- Overrides ----------------------------------------------------------------


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Override conftest autouse to suppress Windows SocketBlockedError.

    DecoderPool tests are pure unit tests requiring no HA platform setup.
    Overriding prevents pytest-homeassistant-custom-component from
    initialising the IocpProactor event loop on Windows.
    """
    yield


# -- Helpers ------------------------------------------------------------------


def _make_hass(state_map: dict) -> MagicMock:
    """Build a minimal hass mock with pre-configured entity states.

    Args:
        state_map: {entity_id: state_string_or_None}

    Returns:
        A MagicMock where hass.states.get(entity_id) returns a state object
        whose .state attribute matches the mapping.
    """
    hass = MagicMock()

    def _get_state(entity_id: str):
        val = state_map.get(entity_id)
        if val is None:
            return None
        state_obj = MagicMock()
        state_obj.state = val
        return state_obj

    hass.states.get.side_effect = _get_state
    return hass


# -- Fixtures -----------------------------------------------------------------

DECODER_1 = "media_player.cambridge_audio_cxn"
DECODER_2 = "media_player.hifiberry_zone"
ZONE_A = "media_player.audio_zone_3"
ZONE_B = "media_player.audio_zone_4"
ZONE_C = "media_player.audio_zone_5"


@pytest.fixture
def pool_one_decoder():
    """Single decoder pool with Cambridge at source 1."""
    hass = _make_hass({DECODER_1: MediaPlayerState.IDLE})
    return DecoderPool(
        hass,
        decoder_map={DECODER_1: 1},
        pre_gain_map={DECODER_1: 0},
    )


@pytest.fixture
def pool_two_decoders():
    """Two-decoder pool -- Cambridge at source 1, HiFiBerry at source 2."""
    hass = _make_hass(
        {
            DECODER_1: MediaPlayerState.IDLE,
            DECODER_2: MediaPlayerState.IDLE,
        }
    )
    return DecoderPool(
        hass,
        decoder_map={DECODER_1: 1, DECODER_2: 2},
        pre_gain_map={DECODER_1: 0, DECODER_2: 15},
    )


# -- Tests: claim / release ---------------------------------------------------


@pytest.mark.asyncio
async def test_claim_idle_decoder(pool_one_decoder):
    """First claim on an idle decoder returns (entity_id, source_num: int)."""
    result = await pool_one_decoder.claim(ZONE_A)
    assert result is not None
    decoder_id, source_num = result
    assert decoder_id == DECODER_1
    assert source_num == 1
    assert isinstance(source_num, int), "source_num must be int, not string"


@pytest.mark.asyncio
async def test_claim_reuse_existing(pool_one_decoder):
    """Claiming again from the same zone returns the existing assignment."""
    await pool_one_decoder.claim(ZONE_A)
    result = await pool_one_decoder.claim(ZONE_A)  # second call -- idempotent
    assert result is not None
    decoder_id, source_num = result
    assert decoder_id == DECODER_1
    assert source_num == 1


@pytest.mark.asyncio
async def test_claim_all_busy(pool_one_decoder):
    """Returns None when all decoders are already claimed."""
    await pool_one_decoder.claim(ZONE_A)  # zone A takes the only decoder
    result = await pool_one_decoder.claim(ZONE_B)  # zone B should get None
    assert result is None


@pytest.mark.asyncio
async def test_release_frees_decoder(pool_one_decoder):
    """A released decoder can immediately be claimed by another zone."""
    await pool_one_decoder.claim(ZONE_A)
    await pool_one_decoder.release(ZONE_A)

    result = await pool_one_decoder.claim(ZONE_B)
    assert result is not None
    decoder_id, _ = result
    assert decoder_id == DECODER_1


@pytest.mark.asyncio
async def test_release_returns_decoder_id(pool_one_decoder):
    """release() returns the freed decoder entity_id."""
    await pool_one_decoder.claim(ZONE_A)
    freed = await pool_one_decoder.release(ZONE_A)
    assert freed == DECODER_1


@pytest.mark.asyncio
async def test_release_no_assignment_returns_none(pool_one_decoder):
    """release() on a zone with no assignment returns None gracefully."""
    freed = await pool_one_decoder.release(ZONE_C)  # never claimed
    assert freed is None


# -- Tests: multi-decoder -----------------------------------------------------


@pytest.mark.asyncio
async def test_two_zones_get_different_decoders(pool_two_decoders):
    """Two simultaneous zones each claim a different decoder."""
    result_a = await pool_two_decoders.claim(ZONE_A)
    result_b = await pool_two_decoders.claim(ZONE_B)

    assert result_a is not None
    assert result_b is not None
    assert result_a[0] != result_b[0], "Both zones claimed the same decoder!"


@pytest.mark.asyncio
async def test_concurrent_claims_no_race(pool_two_decoders):
    """asyncio.gather cannot cause two zones to claim the same decoder.

    The asyncio.Lock inside DecoderPool ensures only one claim succeeds per
    decoder even under concurrent await calls.
    """
    results = await asyncio.gather(
        pool_two_decoders.claim(ZONE_A),
        pool_two_decoders.claim(ZONE_B),
        pool_two_decoders.claim(ZONE_C),  # third zone -- should get None
    )
    claimed = [r[0] for r in results if r is not None]
    # No decoder should appear more than once
    assert len(claimed) == len(set(claimed)), "Race condition: same decoder claimed twice!"
    assert len(claimed) == 2  # only 2 decoders available


# -- Tests: pre-gain ----------------------------------------------------------


def test_get_pre_gain_configured(pool_two_decoders):
    """get_pre_gain returns the configured value."""
    assert pool_two_decoders.get_pre_gain(DECODER_1) == 0
    assert pool_two_decoders.get_pre_gain(DECODER_2) == 15


def test_get_pre_gain_unconfigured():
    """get_pre_gain returns 0 for decoders without explicit gain config."""
    hass = _make_hass({DECODER_1: MediaPlayerState.IDLE})
    pool = DecoderPool(hass, decoder_map={DECODER_1: 1})  # no pre_gain_map
    assert pool.get_pre_gain(DECODER_1) == 0


def test_get_pre_gain_unknown_entity(pool_two_decoders):
    """get_pre_gain returns 0 for unknown entity IDs (defensive default)."""
    assert pool_two_decoders.get_pre_gain("media_player.unknown") == 0


# -- Tests: UNAVAILABLE treated as busy ---------------------------------------


@pytest.mark.asyncio
async def test_unavailable_decoder_not_claimed():
    """UNAVAILABLE state is NOT idle -- the decoder must not be claimed.

    Prevents routing audio to a Cambridge that lost network connectivity.
    """
    hass = _make_hass({DECODER_1: "unavailable"})
    pool = DecoderPool(hass, decoder_map={DECODER_1: 1})
    result = await pool.claim(ZONE_A)
    assert result is None, "UNAVAILABLE decoder should not be claimable"


@pytest.mark.asyncio
async def test_playing_decoder_not_claimed():
    """A decoder in PLAYING state is not idle and must not be claimed."""
    hass = _make_hass({DECODER_1: MediaPlayerState.PLAYING})
    pool = DecoderPool(hass, decoder_map={DECODER_1: 1})
    result = await pool.claim(ZONE_A)
    assert result is None


# -- Tests: is_configured / decoder_entity_ids --------------------------------


def test_is_configured_true(pool_one_decoder):
    """is_configured is True when at least one decoder is mapped."""
    assert pool_one_decoder.is_configured is True


def test_is_configured_false():
    """is_configured is False when no decoders are configured."""
    hass = _make_hass({})
    pool = DecoderPool(hass, decoder_map={})
    assert pool.is_configured is False


def test_decoder_entity_ids(pool_two_decoders):
    """decoder_entity_ids returns all configured decoder entity IDs."""
    ids = pool_two_decoders.decoder_entity_ids
    assert DECODER_1 in ids
    assert DECODER_2 in ids
    assert len(ids) == 2


# -- Tests: get_assignment ----------------------------------------------------


@pytest.mark.asyncio
async def test_get_assignment_returns_decoder(pool_one_decoder):
    """get_assignment returns the claimed decoder for an active zone."""
    await pool_one_decoder.claim(ZONE_A)
    assert pool_one_decoder.get_assignment(ZONE_A) == DECODER_1


@pytest.mark.asyncio
async def test_get_assignment_none_when_not_claimed(pool_one_decoder):
    """get_assignment returns None for zones with no active decoder."""
    assert pool_one_decoder.get_assignment(ZONE_A) is None


@pytest.mark.asyncio
async def test_claim_prefers_a_decoder_on_the_requested_source(hass):
    """A zone gets the decoder wired to its preferred input when it is idle.

    Routing the matrix to the input the room already defaults to avoids an
    audible source switch, so slot order yields to the preference.
    """
    pool = DecoderPool(
        hass,
        {
            "media_player.slot_one": 1,
            "media_player.slot_two": 2,
        },
    )
    hass.states.async_set("media_player.slot_one", "idle")
    hass.states.async_set("media_player.slot_two", "idle")

    assert await pool.claim("media_player.zone", preferred_source=2) == (
        "media_player.slot_two",
        2,
    )


@pytest.mark.asyncio
async def test_claim_falls_back_when_the_preferred_decoder_is_busy(hass):
    """A busy preference does not block playback; slot order takes over."""
    pool = DecoderPool(
        hass,
        {
            "media_player.slot_one": 1,
            "media_player.slot_two": 2,
        },
    )
    hass.states.async_set("media_player.slot_one", "idle")
    hass.states.async_set("media_player.slot_two", "playing")

    assert await pool.claim("media_player.zone", preferred_source=2) == (
        "media_player.slot_one",
        1,
    )


@pytest.mark.asyncio
async def test_claim_is_refused_while_the_environment_streams(hass):
    """One environment listens to one matrix input, so it holds one decoder.

    Releasing the first zone frees the environment again, and a zone in a
    different environment is never affected.
    """
    pool = DecoderPool(hass, {"media_player.slot_one": 1, "media_player.slot_two": 2})
    hass.states.async_set("media_player.slot_one", "idle")
    hass.states.async_set("media_player.slot_two", "idle")

    assert await pool.claim("media_player.zone_22", environment="2") is not None
    # Re-claiming by the same zone stays idempotent
    assert await pool.claim("media_player.zone_22", environment="2") == ("media_player.slot_one", 1)
    assert pool.environment_owner("2") == "media_player.zone_22"
    assert pool.environment_owner("2", exclude="media_player.zone_22") is None

    with pytest.raises(EnvironmentBusyError) as err:
        await pool.claim("media_player.zone_23", environment="2")
    assert err.value.owner == "media_player.zone_22"
    assert err.value.environment == "2"
    assert pool.get_assignment("media_player.zone_23") is None

    assert await pool.claim("media_player.zone_31", environment="3") == ("media_player.slot_two", 2)

    await pool.release("media_player.zone_22")
    assert pool.environment_owner("2") is None

    await pool.release("media_player.zone_31")
    assert pool.environment_owner("3") is None


@pytest.mark.asyncio
async def test_claim_without_environment_keeps_the_old_behaviour(hass):
    """Callers that do not pass an environment are never refused for one."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1, "media_player.slot_two": 2})
    hass.states.async_set("media_player.slot_one", "idle")
    hass.states.async_set("media_player.slot_two", "idle")

    assert await pool.claim("media_player.zone_22") is not None
    assert await pool.claim("media_player.zone_23") is not None
    assert pool.environment_owner("2") is None


# -- Tests: Grouping & Members ------------------------------------------------


@pytest.mark.asyncio
async def test_add_member_when_leader_not_assigned(hass):
    """add_member returns None if the leader has no active decoder."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1})
    assert await pool.add_member("media_player.leader", "media_player.member") is None


@pytest.mark.asyncio
async def test_add_member_success_and_idempotent(hass):
    """add_member successfully adds member and is idempotent when called again."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1})
    hass.states.async_set("media_player.slot_one", "idle")

    # Leader claims slot_one
    claimed = await pool.claim("media_player.leader", environment="1")
    assert claimed == ("media_player.slot_one", 1)

    # Member joins
    joined = await pool.add_member("media_player.leader", "media_player.member", environment="2")
    assert joined == ("media_player.slot_one", 1)
    assert pool.get_members("media_player.leader") == ["media_player.member"]
    assert pool.environment_owner("2") == "media_player.member"

    # Idempotent call
    joined_again = await pool.add_member(
        "media_player.leader", "media_player.member", environment="2"
    )
    assert joined_again == ("media_player.slot_one", 1)


@pytest.mark.asyncio
async def test_add_member_environment_busy_conflict(hass):
    """add_member raises EnvironmentBusyError if member environment is locked by another decoder."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1, "media_player.slot_two": 2})
    hass.states.async_set("media_player.slot_one", "idle")
    hass.states.async_set("media_player.slot_two", "idle")

    # Leader 1 in env 1 gets slot 1
    await pool.claim("media_player.leader1", environment="1")
    # Zone in env 2 gets slot 2
    await pool.claim("media_player.zone_env2", environment="2")

    # Leader 1 tries to add a member in env 2 (which is already on slot 2)
    with pytest.raises(EnvironmentBusyError) as err:
        await pool.add_member("media_player.leader1", "media_player.member_env2", environment="2")
    assert err.value.owner == "media_player.zone_env2"
    assert err.value.environment == "2"


@pytest.mark.asyncio
async def test_release_member_directly(hass):
    """Calling release() on a member removes the member and frees its environment."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1})
    hass.states.async_set("media_player.slot_one", "idle")

    await pool.claim("media_player.leader", environment="1")
    await pool.add_member("media_player.leader", "media_player.member", environment="2")

    # Releasing member zone directly
    freed = await pool.release("media_player.member")
    assert freed == "media_player.slot_one"
    assert pool.get_members("media_player.leader") == []
    assert pool.environment_owner("2") is None


@pytest.mark.asyncio
async def test_release_leader_disbands_members(hass):
    """Calling release() on the leader disbands all members and clears their environments."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1})
    hass.states.async_set("media_player.slot_one", "idle")

    await pool.claim("media_player.leader", environment="1")
    await pool.add_member("media_player.leader", "media_player.member", environment="2")

    freed = await pool.release("media_player.leader")
    assert freed == "media_player.slot_one"
    assert pool.get_members("media_player.leader") == []
    assert pool.environment_owner("1") is None
    assert pool.environment_owner("2") is None


@pytest.mark.asyncio
async def test_remove_member_explicit(hass):
    """Calling remove_member() directly removes the member and returns the decoder."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1})
    hass.states.async_set("media_player.slot_one", "idle")

    await pool.claim("media_player.leader")
    await pool.add_member("media_player.leader", "media_player.member")
    assert pool.get_assignment("media_player.member") == "media_player.slot_one"

    freed = await pool.remove_member("media_player.member")
    assert freed == "media_player.slot_one"
    assert pool.get_assignment("media_player.member") is None

    # Removing nonexistent member returns None
    assert await pool.remove_member("media_player.nonexistent") is None


def test_decoder_source_lookups(hass):
    """Test get_members, get_decoder_for_source and decoder_source lookups."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1, "media_player.slot_two": 2})

    assert pool.get_members("media_player.nonexistent") == []
    assert pool.decoder_source("media_player.slot_one") == 1
    assert pool.decoder_source("media_player.unknown") is None
    assert pool.get_decoder_for_source(1) == "media_player.slot_one"
    assert pool.get_decoder_for_source(99) is None


@pytest.mark.asyncio
async def test_get_group_members_and_leader(hass):
    """Test get_group_members and get_leader for standalone and grouped zones."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1})
    hass.states.async_set("media_player.slot_one", "idle")

    # Standalone zone
    assert pool.get_group_members("media_player.standalone") is None
    assert pool.get_leader("media_player.standalone") is None

    # Group zones
    await pool.add_member("media_player.leader", "media_player.member1")
    await pool.add_member("media_player.leader", "media_player.member2")

    expected = ["media_player.leader", "media_player.member1", "media_player.member2"]
    assert pool.get_group_members("media_player.leader") == expected
    assert pool.get_group_members("media_player.member1") == expected
    assert pool.get_group_members("media_player.member2") == expected

    assert pool.get_leader("media_player.leader") is None
    assert pool.get_leader("media_player.member1") == "media_player.leader"
    assert pool.get_leader("media_player.member2") == "media_player.leader"


@pytest.mark.asyncio
async def test_add_member_steals_and_releases_decoder(hass):
    """Adding a member that already leads a group or holds a decoder cleanly reassigns."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1, "media_player.slot_two": 2})
    hass.states.async_set("media_player.slot_one", "idle")
    hass.states.async_set("media_player.slot_two", "idle")

    # Leader A claims slot 1
    await pool.claim("media_player.leaderA")
    # Zone X claims slot 2 and leads a group with member Y
    await pool.claim("media_player.zoneX")
    await pool.add_member("media_player.zoneX", "media_player.memberY")

    # Leader A now adds zoneX as a member
    await pool.add_member("media_player.leaderA", "media_player.zoneX")

    # zoneX's previous group with memberY was disbanded, and zoneX's decoder was released
    assert pool.get_assignment("media_player.memberY") is None
    assert pool.get_members("media_player.zoneX") == []
    # slot 2 is now free
    assert pool.get_assignment("media_player.zoneX") == "media_player.slot_one"
    assert pool.get_members("media_player.leaderA") == ["media_player.zoneX"]


@pytest.mark.asyncio
async def test_disband_group_explicit(hass):
    """disband_group clears the group and the environments of its members."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1})
    hass.states.async_set("media_player.slot_one", "idle")

    await pool.claim("media_player.leader", environment="1")
    await pool.add_member("media_player.leader", "media_player.member", environment="2")

    disbanded = await pool.disband_group("media_player.leader")
    assert disbanded == ["media_player.member"]
    assert pool.get_members("media_player.leader") == []
    assert pool.environment_owner("2") is None


@pytest.mark.asyncio
async def test_add_member_idempotent_without_leader_decoder(hass):
    """Calling add_member twice when leader has no decoder assigned returns None on second call."""
    pool = DecoderPool(hass, {})
    await pool.add_member("media_player.leader", "media_player.member")
    # Second call hits dec_id is None -> return None
    result = await pool.add_member("media_player.leader", "media_player.member")
    assert result is None


@pytest.mark.asyncio
async def test_environment_without_a_stream_does_not_block(hass):
    """A zone booked in an environment but listening to no decoder is not streaming.

    Members of a group whose leader has not claimed a decoder yet are in that
    state; they must not make other zones of their environment report
    ``environment_busy`` while nothing plays.
    """
    pool = DecoderPool(hass, {"media_player.slot_one": 1})
    hass.states.async_set("media_player.slot_one", "idle")
    await pool.claim("media_player.leader", environment="1")

    # A passive group: its member is booked in environment 2, nothing streams.
    await pool.add_member("media_player.passive_leader", "media_player.passive", environment="2")
    assert pool.environment_owner("2") is None

    assert await pool.add_member("media_player.leader", "media_player.member", environment="2") == (
        "media_player.slot_one",
        1,
    )
    assert pool.environment_owner("2", exclude="media_player.passive") == "media_player.member"


@pytest.mark.asyncio
async def test_refused_join_changes_nothing(hass):
    """An environment conflict is raised before the pool is touched.

    The joining zone keeps its own decoder and group, and the leader stays in
    the group it belonged to: a refused ``media_player.join`` is a no-op.
    """
    pool = DecoderPool(
        hass,
        {"media_player.slot_one": 1, "media_player.slot_two": 2, "media_player.slot_three": 3},
    )
    for dec in ("media_player.slot_one", "media_player.slot_two", "media_player.slot_three"):
        hass.states.async_set(dec, "idle")

    await pool.add_member("media_player.outer", "media_player.leader", environment="1")
    await pool.claim("media_player.joiner", environment="3")
    await pool.add_member("media_player.joiner", "media_player.joiner_member", environment="3")
    await pool.claim("media_player.other", environment="2")
    before = (
        dict(pool._assignments),
        {k: set(v) for k, v in pool._groups.items()},
        dict(pool._environments),
    )

    with pytest.raises(EnvironmentBusyError) as err:
        await pool.set_group(
            "media_player.leader",
            {"media_player.joiner": "3", "media_player.blocked": "2"},
        )
    assert err.value.owner == "media_player.other"
    after = (
        dict(pool._assignments),
        {k: set(v) for k, v in pool._groups.items()},
        dict(pool._environments),
    )
    assert after == before


@pytest.mark.asyncio
async def test_set_group_reports_what_changed(hass):
    """set_group applies a snapshot and returns the zones and decoders to act on."""
    pool = DecoderPool(hass, {"media_player.slot_one": 1, "media_player.slot_two": 2})
    hass.states.async_set("media_player.slot_one", "idle")
    hass.states.async_set("media_player.slot_two", "idle")

    await pool.claim("media_player.leader", environment="1")
    await pool.set_group(
        "media_player.leader", {"media_player.stays": "2", "media_player.goes": "3"}
    )
    # A zone that leads its own streaming group joins: it gives up both.
    await pool.claim("media_player.joiner", environment="4")
    await pool.add_member("media_player.joiner", "media_player.orphan", environment="5")

    change = await pool.set_group(
        "media_player.leader",
        {"media_player.stays": "2", "media_player.joiner": "4", "media_player.no_env": None},
    )

    assert sorted(change.joined) == ["media_player.joiner", "media_player.no_env"]
    assert change.left == ["media_player.goes"]
    assert change.orphaned == ["media_player.orphan"]
    assert change.released == ["media_player.slot_two"]
    assert pool.get_members("media_player.leader") == [
        "media_player.joiner",
        "media_player.no_env",
        "media_player.stays",
    ]
    assert pool.get_assignment("media_player.joiner") == "media_player.slot_one"
    assert pool.get_assignment("media_player.orphan") is None
    assert pool.environment_owner("5") is None

    # An empty snapshot dissolves the group.
    change = await pool.set_group("media_player.leader", {})
    assert sorted(change.left) == [
        "media_player.joiner",
        "media_player.no_env",
        "media_player.stays",
    ]
    assert pool.get_group_members("media_player.leader") is None


@pytest.mark.asyncio
async def test_claim_skips_excluded_decoders(hass):
    """A decoder that cannot play the media is passed over, not claimed and failed."""
    pool = DecoderPool(
        hass,
        {"media_player.cxn": 1, "media_player.dlna": 2},
        stream_incompatible={"media_player.cxn"},
    )
    hass.states.async_set("media_player.cxn", "idle")
    hass.states.async_set("media_player.dlna", "idle")

    assert pool.stream_incompatible == frozenset({"media_player.cxn"})
    assert await pool.claim(
        "media_player.zone", preferred_source=1, exclude={"media_player.cxn"}
    ) == ("media_player.dlna", 2)


@pytest.mark.asyncio
async def test_failed_claim_keeps_the_member_in_its_group(hass):
    """A member leaves its group only once it has a decoder of its own.

    Both ways a claim fails (no idle decoder, environment already streaming)
    must leave the group exactly as it was; a successful claim detaches.
    """
    pool = DecoderPool(hass, {"media_player.slot_one": 1, "media_player.slot_two": 2})
    hass.states.async_set("media_player.slot_one", "idle")
    hass.states.async_set("media_player.slot_two", "playing")  # busy elsewhere

    await pool.claim("media_player.leader", environment="1")
    await pool.add_member("media_player.leader", "media_player.member", environment="2")
    await pool.add_member("media_player.leader", "media_player.neighbour", environment="3")
    group = ["media_player.leader", "media_player.member", "media_player.neighbour"]

    # No idle decoder left.
    assert await pool.claim("media_player.member", environment="2") is None
    assert pool.get_group_members("media_player.leader") == group

    # A decoder is free, but a second member in environment 3 cannot take it:
    # switching the environment would take the neighbour off the group stream.
    hass.states.async_set("media_player.slot_two", "idle")
    await pool.add_member("media_player.leader", "media_player.second", environment="3")
    with pytest.raises(EnvironmentBusyError):
        await pool.claim("media_player.second", environment="3")
    assert pool.get_members("media_player.leader") == [
        "media_player.member",
        "media_player.neighbour",
        "media_player.second",
    ]
    await pool.remove_member("media_player.second")

    # Success: the member takes the free decoder and leaves.
    assert await pool.claim("media_player.member", environment="2") == ("media_player.slot_two", 2)
    assert pool.get_members("media_player.leader") == ["media_player.neighbour"]
    assert pool.environment_owner("2") == "media_player.member"


@pytest.mark.asyncio
async def test_claim_detaches_member_role_even_if_already_assigned(hass):
    """Calling claim() removes any lingering group membership even if the zone already has a claim."""
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    hass.states.async_set("media_player.dec1", "idle")

    # Zone claims dec1
    await pool.claim("media_player.zone1")
    assert pool.get_assignment("media_player.zone1") == "media_player.dec1"

    # Simulate an abnormal dual-role state where zone1 is also listed as a member in another group
    pool._groups["media_player.other_leader"] = {"media_player.zone1"}

    # Calling claim again reuses the claim, but detaches member role
    claimed = await pool.claim("media_player.zone1")
    assert claimed == ("media_player.dec1", 1)
    assert "media_player.zone1" not in pool.get_members("media_player.other_leader")


@pytest.mark.asyncio
async def test_companion_map_and_streaming_decoder(hass):
    """Test companion_map property, get_streaming_decoder, and decoder_entity_ids with companions."""
    pool = DecoderPool(
        hass,
        decoder_map={"media_player.cxn": 1},
        companion_map={"media_player.cxn": "media_player.cxn_dlna"},
    )
    assert pool.companion_map == {"media_player.cxn": "media_player.cxn_dlna"}
    assert pool.get_streaming_decoder("media_player.cxn") == "media_player.cxn_dlna"
    assert pool.get_streaming_decoder("media_player.other") == "media_player.other"
    assert pool.decoder_entity_ids == ["media_player.cxn", "media_player.cxn_dlna"]


@pytest.mark.asyncio
async def test_transfer_leadership(hass):
    """transfer_leadership atomically moves decoder and remaining members to new leader."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "idle")

    # Set up group with leader and 2 members
    await pool.claim("media_player.zone1")
    await pool.set_group(
        "media_player.zone1", {"media_player.zone2": "2", "media_player.zone3": "3"}
    )
    assert pool.is_leader("media_player.zone1")
    assert pool.get_members("media_player.zone1") == ["media_player.zone2", "media_player.zone3"]

    # Transfer leadership from zone1 to zone2
    result = await pool.transfer_leadership("media_player.zone1", "media_player.zone2")
    assert result == ("media_player.dec", 1)
    assert not pool.is_leader("media_player.zone1")
    assert pool.is_leader("media_player.zone2")
    assert pool.get_members("media_player.zone2") == ["media_player.zone3"]
    assert pool.get_assignment("media_player.zone2") == "media_player.dec"
    assert pool.get_assignment("media_player.zone1") is None

    # Invalid transfers
    assert await pool.transfer_leadership("media_player.not_a_leader", "media_player.zone3") is None
    assert await pool.transfer_leadership("media_player.zone2", "media_player.stranger") is None


@pytest.mark.asyncio
async def test_claim_idle_states_paused_and_standby(hass):
    """Standby is idle; a decoder paused long enough is idle too."""
    pool = DecoderPool(hass, {"media_player.dec_paused": 1, "media_player.dec_standby": 2})
    hass.states.async_set("media_player.dec_paused", "paused")
    hass.states.async_set("media_player.dec_standby", "standby")

    # The fresh pause is somebody's music: standby is taken first.
    assert await pool.claim("media_player.zone1") == ("media_player.dec_standby", 2)

    later = dt_util.utcnow() + timedelta(seconds=PAUSE_TAKEOVER_AFTER + 1)
    with patch("custom_components.myhome.decoder_pool.dt_util.utcnow", return_value=later):
        assert await pool.claim("media_player.zone2") == ("media_player.dec_paused", 1)


@pytest.mark.asyncio
async def test_pre_gain_up_to_100_percent(hass):
    """pre_gain allows up to 100% (locking source volume at 100% line level for max SNR)."""
    pool = DecoderPool(
        hass,
        decoder_map={"media_player.streamer": 1},
        pre_gain_map={"media_player.streamer": 100},
    )
    assert pool.get_pre_gain("media_player.streamer") == 100


@pytest.mark.asyncio
async def test_transfer_leadership_last_member(hass):
    """transfer_leadership when only one member remains dissolves group into standalone player."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "idle")

    # Set up group with leader and exactly 1 member
    await pool.claim("media_player.zone1")
    await pool.set_group("media_player.zone1", {"media_player.zone2": "2"})
    assert pool.get_members("media_player.zone1") == ["media_player.zone2"]

    # Transfer leadership from zone1 to zone2: remaining members is empty
    result = await pool.transfer_leadership("media_player.zone1", "media_player.zone2")
    assert result == ("media_player.dec", 1)
    assert not pool.is_leader("media_player.zone1")
    assert not pool.is_leader("media_player.zone2")
    assert pool.get_members("media_player.zone2") == []
    assert pool.get_assignment("media_player.zone2") == "media_player.dec"
    assert pool.get_assignment("media_player.zone1") is None


@pytest.mark.asyncio
async def test_transfer_leadership_without_decoder(hass):
    """transfer_leadership when old leader has no active decoder returns None."""
    pool = DecoderPool(hass, {})
    pool._groups["media_player.zone1"] = {"media_player.zone2"}

    result = await pool.transfer_leadership("media_player.zone1", "media_player.zone2")
    assert result is None
    assert pool.get_assignment("media_player.zone2") is None


@pytest.mark.asyncio
async def test_claim_reassigns_idle_decoder_from_powered_off_owner(hass):
    """claim reassigns an idle decoder from an owner zone that is powered off."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "idle")
    hass.states.async_set("media_player.zone1", "off")

    # Force zone1 as assignment
    pool._assignments["media_player.dec"] = "media_player.zone1"
    pool._environments["media_player.zone1"] = "1"
    pool._groups["media_player.zone1"] = {"media_player.orphan"}

    # zone2 now claims: zone1 is off and dec is idle, so dec is reassigned to zone2
    claimed = await pool.claim("media_player.zone2", environment="2")
    assert claimed == ("media_player.dec", 1)
    assert pool.get_assignment("media_player.zone2") == "media_player.dec"
    assert pool.get_assignment("media_player.zone1") is None
    assert pool.get_members("media_player.zone1") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("parked_state", ["idle", "paused"])
async def test_claim_reassigns_idle_decoder_from_parked_owner(hass, parked_state):
    """A parked group leader reports idle/paused in HA; another room can claim its idle decoder."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "off")
    hass.states.async_set("media_player.zone17", parked_state)
    hass.states.async_set("media_player.zone18", parked_state)

    pool._assignments["media_player.dec"] = "media_player.zone17"
    pool._environments["media_player.zone17"] = "1"
    pool._environments["media_player.zone18"] = "1"
    pool._groups["media_player.zone17"] = {"media_player.zone18"}

    # Environment 1 is not considered actively streaming while parked
    assert pool.environment_owner("1") is None

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        claimed = await pool.claim("media_player.zone36", environment="3")
        assert claimed == ("media_player.dec", 1)
        assert pool.get_assignment("media_player.zone36") == "media_player.dec"
        assert pool.get_assignment("media_player.zone17") is None
        assert pool.get_members("media_player.zone17") == []
        assert pool.pop_displaced_zones() == {"media_player.zone17", "media_player.zone18"}
        assert pool.pop_displaced_zones() == set()
        # Parked rooms already have their physical amplifiers off; no turn_off service call needed
        mock_call.assert_not_called()


@pytest.mark.asyncio
async def test_claim_by_member_of_passive_group_records_displaced_leader(hass):
    """When the only member of a passive/unowned group claims a decoder on its own, its former leader is displaced."""
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    hass.states.async_set("media_player.dec1", "idle")
    hass.states.async_set("media_player.dec2", "idle")

    # Case 1: zone18 is a member of passive group led by zone17 (no decoder owned by zone17)
    pool._groups["media_player.zone17"] = {"media_player.zone18"}
    claimed = await pool.claim("media_player.zone18", environment="1")
    assert claimed == ("media_player.dec1", 1)
    assert pool.pop_displaced_zones() == {"media_player.zone17"}

    # Case 2: zone18 already owns dec1, was re-added to passive group of zone17, and re-claims dec1
    pool._groups["media_player.zone17"] = {"media_player.zone18"}
    claimed_again = await pool.claim("media_player.zone18", environment="1")
    assert claimed_again == ("media_player.dec1", 1)
    assert pool.pop_displaced_zones() == {"media_player.zone17"}



@pytest.mark.asyncio
async def test_claim_handover_from_former_leader_turns_off_displaced_leader(hass):
    """When a leader's last member is removed and immediately claims the decoder, it takes over."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "idle")
    hass.states.async_set("media_player.zone1", "on")

    # zone1 claims dec and groups zone2
    await pool.claim("media_player.zone1", environment="1")
    await pool.add_member("media_player.zone1", "media_player.zone2", environment="2")

    # MA unselects zone1: removes zone2 from group
    await pool.set_group("media_player.zone1", {})

    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as mock_call:
        # zone2 now claims the decoder within the handover window
        claimed = await pool.claim("media_player.zone2", environment="2")
        assert claimed == ("media_player.dec", 1)
        assert pool.get_assignment("media_player.zone2") == "media_player.dec"
        assert pool.get_assignment("media_player.zone1") is None

        # Verify displaced leader was instructed to turn off to prevent hiss
        mock_call.assert_called_once_with(
            "media_player", "turn_off", {"entity_id": "media_player.zone1"}
        )


@pytest.mark.asyncio
async def test_claim_handover_survives_turn_off_service_failure(hass):
    """A failure turning off the displaced leader is logged, not raised."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "idle")
    hass.states.async_set("media_player.zone1", "on")

    await pool.claim("media_player.zone1", environment="1")
    await pool.add_member("media_player.zone1", "media_player.zone2", environment="2")
    await pool.set_group("media_player.zone1", {})

    with patch(
        "homeassistant.core.ServiceRegistry.async_call",
        new_callable=AsyncMock,
        side_effect=RuntimeError("boom"),
    ):
        claimed = await pool.claim("media_player.zone2", environment="2")

    assert claimed == ("media_player.dec", 1)
    assert pool.get_assignment("media_player.zone2") == "media_player.dec"



# -- Tests: a decoder another player paused ------------------------------------


@pytest.mark.asyncio
async def test_a_decoder_paused_by_another_player_is_not_taken_over_at_once(hass):
    """Spotify Connect straight to the decoder, paused: play_media must not steal it."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "paused")

    assert await pool.claim("media_player.zone_22") is None

    later = dt_util.utcnow() + timedelta(seconds=PAUSE_TAKEOVER_AFTER + 1)
    with patch("custom_components.myhome.decoder_pool.dt_util.utcnow", return_value=later):
        assert await pool.claim("media_player.zone_22") == ("media_player.dec", 1)


@pytest.mark.asyncio
async def test_a_pause_that_began_while_our_zone_held_the_decoder_is_not_foreign(hass):
    """Pause in Music Assistant, the room switches itself off, play again: the decoder is free.

    Found live on the MH200: the room's own paused stream locked the decoder
    for 5 minutes and play_media failed with "all decoders busy".
    """
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "idle")
    assert await pool.claim("media_player.zone_22") == ("media_player.dec", 1)

    hass.states.async_set("media_player.dec", "paused")
    await pool.release("media_player.zone_22")  # the 60 s auto-off

    assert await pool.claim("media_player.zone_22") == ("media_player.dec", 1)


@pytest.mark.asyncio
async def test_a_pause_that_began_after_our_zone_let_go_is_foreign(hass):
    """A Spotify Connect session paused after the release still locks the decoder."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "idle")
    assert await pool.claim("media_player.zone_22") == ("media_player.dec", 1)
    await pool.release("media_player.zone_22")

    later = dt_util.utcnow() + timedelta(seconds=5)
    with patch("custom_components.myhome.decoder_pool.dt_util.utcnow", return_value=later):
        hass.states.async_set("media_player.dec", "paused")
    assert await pool.claim("media_player.zone_22") is None


@pytest.mark.asyncio
async def test_a_paused_streaming_companion_counts_as_well(hass):
    """The pause can sit on the streaming companion of a hardware decoder."""
    pool = DecoderPool(
        hass,
        {"media_player.cx": 1},
        companion_map={"media_player.cx": "media_player.cx_dlna"},
    )
    hass.states.async_set("media_player.cx", "idle")
    hass.states.async_set("media_player.cx_dlna", "paused")

    assert await pool.claim("media_player.zone_22") is None


# -- Tests: the books survive a restart ----------------------------------------


def _fake_store(loaded=None):
    store = MagicMock()
    store.async_load = AsyncMock(return_value=loaded)
    store.async_save = AsyncMock()
    store.async_delay_save = MagicMock()
    return store


def test_decoder_pool_store_is_keyed_by_the_config_entry(hass):
    store = decoder_pool_store(hass, "abc")
    assert store.key == "myhome.decoder_pool.abc"
    assert store.version == STORAGE_VERSION


@pytest.mark.asyncio
async def test_books_are_saved_after_a_change_and_only_then(hass):
    store = _fake_store()
    pool = DecoderPool(hass, {"media_player.dec": 1}, store=store)
    hass.states.async_set("media_player.dec", "idle")

    await pool.claim("media_player.zone_22", environment="2")
    store.async_delay_save.assert_called_once()
    books = store.async_delay_save.call_args.args[0]()
    assert books == {
        "assignments": {"media_player.dec": "media_player.zone_22"},
        "sources": {"media_player.dec": 1},
        "groups": {},
        "environments": {"media_player.zone_22": "2"},
    }

    store.async_delay_save.reset_mock()
    await pool.claim("media_player.zone_22", environment="2")  # nothing changed
    store.async_delay_save.assert_not_called()

    await pool.add_member("media_player.zone_22", "media_player.zone_31", environment="3")
    store.async_delay_save.assert_called_once()
    assert store.async_delay_save.call_args.args[0]()["groups"] == {
        "media_player.zone_22": ["media_player.zone_31"]
    }


@pytest.mark.asyncio
async def test_load_and_save_go_through_the_store(hass):
    # No store: nothing to do, nothing to fail.
    bare = DecoderPool(hass, {"media_player.dec": 1})
    await bare.async_load()
    await bare.async_save()
    assert not bare.has_unconfirmed

    store = _fake_store({"assignments": {"media_player.dec": "media_player.zone_22"}})
    pool = DecoderPool(hass, {"media_player.dec": 1}, store=store)
    await pool.async_load()
    assert pool.get_assignment("media_player.zone_22") == "media_player.dec"
    assert pool.owned_decoder("media_player.zone_22") == "media_player.dec"
    store.async_delay_save.assert_not_called()  # what was just loaded is not a change

    await pool.async_save()
    store.async_save.assert_awaited_once_with(
        {
            "assignments": {"media_player.dec": "media_player.zone_22"},
            "sources": {"media_player.dec": 1},
            "groups": {},
            "environments": {},
        }
    )


def test_restore_drops_a_claim_whose_decoder_was_rewired_while_ha_was_down(hass):
    """A decoder moved to another matrix input no longer feeds the rooms that were on it."""
    pool = DecoderPool(hass, {"media_player.dec1": 3, "media_player.dec2": 2})
    pool.restore(
        {
            "assignments": {
                "media_player.dec1": "media_player.zone_22",  # was on input 2, now 3
                "media_player.dec2": "media_player.zone_23",  # unchanged
            },
            "sources": {"media_player.dec1": 2, "media_player.dec2": 2},
            "groups": {"media_player.zone_22": ["media_player.zone_31"]},
            "environments": {
                "media_player.zone_22": "2",
                "media_player.zone_31": "3",
                "media_player.zone_23": "2",
            },
        }
    )

    assert pool.get_assignment("media_player.zone_22") is None
    assert pool.get_members("media_player.zone_22") == []  # its group went with it
    assert pool.environment_owner("3") is None
    assert pool.get_assignment("media_player.zone_23") == "media_player.dec2"
    assert pool.has_unconfirmed


def test_restore_without_saved_sources_trusts_the_assignment(hass):
    """Books saved before the sources were recorded cannot be checked, so they stay."""
    pool = DecoderPool(hass, {"media_player.dec": 3})
    pool.restore({"assignments": {"media_player.dec": "media_player.zone_22"}})
    assert pool.get_assignment("media_player.zone_22") == "media_player.dec"


def test_restore_takes_over_valid_books_and_ignores_the_rest(hass):
    pool = DecoderPool(hass, {"media_player.dec": 1})
    pool.restore(
        {
            "assignments": {
                "media_player.dec": "media_player.zone_22",
                "media_player.gone": "media_player.zone_23",  # decoder no longer configured
            },
            "groups": {
                "media_player.zone_22": ["media_player.zone_31", "media_player.zone_22", 5],
                "media_player.zone_23": ["media_player.zone_31"],  # already taken
                "media_player.zone_24": "not a list",
                7: [],
            },
            "environments": {
                "media_player.zone_22": "2",
                "media_player.zone_31": "3",
                "media_player.bad": 3,
                4: "x",
            },
        }
    )

    assert pool.get_assignment("media_player.zone_22") == "media_player.dec"
    assert pool.get_assignment("media_player.zone_23") is None
    assert pool.get_members("media_player.zone_22") == ["media_player.zone_31"]
    assert pool.get_members("media_player.zone_23") == []
    assert pool.environment_owner("2") == "media_player.zone_22"
    assert pool.environment_owner("3") == "media_player.zone_31"
    assert pool.has_unconfirmed


@pytest.mark.parametrize(
    "junk",
    [None, "junk", {"assignments": [], "groups": [], "environments": []}],
)
def test_restore_ignores_books_of_the_wrong_shape(hass, junk):
    pool = DecoderPool(hass, {"media_player.dec": 1})
    pool.restore(junk)
    assert not pool.has_unconfirmed
    assert pool.get_assignment("media_player.zone_22") is None


@pytest.mark.asyncio
async def test_a_restored_claim_keeps_another_stream_out_of_its_environment(hass):
    """The amplifiers kept playing: a second decoder must not re-route the room."""
    hass.states.async_set("media_player.dec1", "playing")
    hass.states.async_set("media_player.dec2", "idle")
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    pool.restore(
        {
            "assignments": {"media_player.dec1": "media_player.zone_22"},
            "environments": {"media_player.zone_22": "2"},
        }
    )

    with pytest.raises(EnvironmentBusyError) as err:
        await pool.claim("media_player.zone_23", environment="2")
    assert err.value.owner == "media_player.zone_22"


@pytest.mark.asyncio
async def test_restored_zones_missing_from_the_registry_are_dropped_at_once(hass):
    """A renamed or deleted zone frees its decoder and environment without waiting out the window."""
    store = _fake_store()
    pool = DecoderPool(hass, {"media_player.dec": 1}, store=store)
    pool.restore(
        {
            "assignments": {"media_player.dec": "media_player.old_name"},
            "groups": {"media_player.old_name": ["media_player.zone_31"]},
            "environments": {"media_player.old_name": "2", "media_player.zone_31": "3"},
        }
    )

    gone = await pool.drop_unregistered(lambda entity_id: entity_id != "media_player.old_name")

    assert gone == ["media_player.old_name"]
    assert pool.get_assignment("media_player.old_name") is None
    assert pool.environment_owner("2") is None
    assert pool.get_leader("media_player.zone_31") is None  # its group went with the leader
    assert pool.has_unconfirmed  # the member is still waiting for the bus
    store.async_delay_save.assert_called_once()
    assert await pool.drop_unregistered(lambda _entity_id: True) == []


@pytest.mark.asyncio
async def test_zones_the_bus_never_reports_are_dropped(hass):
    store = _fake_store()
    pool = DecoderPool(hass, {"media_player.dec": 1}, store=store)
    pool.restore(
        {
            "assignments": {"media_player.dec": "media_player.zone_22"},
            "groups": {"media_player.zone_22": ["media_player.zone_31", "media_player.zone_32"]},
            "environments": {
                "media_player.zone_22": "2",
                "media_player.zone_31": "3",
                "media_player.zone_32": "3",
            },
        }
    )
    pool.confirm_zone("media_player.zone_31")

    assert await pool.drop_unconfirmed() == ["media_player.zone_22", "media_player.zone_32"]

    assert pool.get_assignment("media_player.zone_22") is None  # the decoder is free again
    assert pool.get_leader("media_player.zone_31") is None  # its group went with the leader
    assert pool.environment_owner("2") is None
    assert not pool.has_unconfirmed
    store.async_delay_save.assert_called_once()

    assert await pool.drop_unconfirmed() == []


@pytest.mark.asyncio
async def test_a_decoder_that_is_powered_on_but_not_playing_can_be_claimed(hass):
    """Found live: the Audio Decoder stays in "on" after a stream and reports "playing" when it plays."""
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "on")
    assert await pool.claim("media_player.zone_22") == ("media_player.dec", 1)


@pytest.mark.asyncio
async def test_a_playing_decoder_is_still_busy(hass):
    pool = DecoderPool(hass, {"media_player.dec": 1})
    hass.states.async_set("media_player.dec", "playing")
    assert await pool.claim("media_player.zone_22") is None


@pytest.mark.asyncio
async def test_get_decoder_owner(hass):
    pool = DecoderPool(hass, {"media_player.dec": 1, "media_player.dec2": 2})
    hass.states.async_set("media_player.dec", "off")
    hass.states.async_set("media_player.dec2", "off")

    assert pool.get_decoder_owner("media_player.dec") is None
    assert pool.get_decoder_owner("media_player.nonexistent") is None

    await pool.claim("media_player.zone_22")
    assert pool.get_decoder_owner("media_player.dec") == "media_player.zone_22"
    assert pool.get_decoder_owner("media_player.dec2") is None

    await pool.release("media_player.zone_22")
    assert pool.get_decoder_owner("media_player.dec") is None


@pytest.mark.asyncio
async def test_event_seq_and_claim_epoch_monotonic_across_claim_reclaim_and_restore(hass):
    """Pool event sequence and per-decoder claim epochs advance monotonically."""
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    hass.states.async_set("media_player.dec1", "idle")
    hass.states.async_set("media_player.dec2", "idle")

    assert pool.claim_seq("media_player.dec1") == 0
    s1 = pool.next_seq()
    assert s1 == 1

    # Fresh claim advances epoch past s1
    assert await pool.claim("media_player.zone_22", preferred_source=1) == ("media_player.dec1", 1)
    c1 = pool.claim_seq("media_player.dec1")
    assert c1 > s1
    assert pool.claim_seq("media_player.dec2") == 0

    # Re-claiming own decoder advances epoch again
    assert await pool.claim("media_player.zone_22", preferred_source=1) == ("media_player.dec1", 1)
    c2 = pool.claim_seq("media_player.dec1")
    assert c2 > c1

    # Manual mark_claim_epoch (used on resume) advances epoch
    c3 = pool.mark_claim_epoch("media_player.dec1")
    assert c3 > c2
    assert pool.claim_seq("media_player.dec1") == c3

    # Restored assignments receive non-zero claim epochs while unassigned stay 0
    restored = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    restored.restore(
        {
            "assignments": {"media_player.dec1": "media_player.zone_22"},
            "sources": {"media_player.dec1": 1},
            "groups": {},
            "environments": {"media_player.zone_22": "2"},
        }
    )
    assert restored.claim_seq("media_player.dec1") > 0
    assert restored.claim_seq("media_player.dec2") == 0


@pytest.mark.asyncio
async def test_snapshot_and_restore_books(hass):
    """Scoped snapshot_books and restore_books preserve untouched decoders and startup _unconfirmed."""
    store = _fake_store()
    pool = DecoderPool(
        hass,
        {"media_player.dec1": 1, "media_player.dec2": 2},
        store=store,
    )
    hass.states.async_set("media_player.dec1", "idle")
    hass.states.async_set("media_player.dec2", "idle")

    # Simulate an unconfirmed zone from startup restore
    pool._unconfirmed.add("media_player.zone_startup")

    await pool.claim("media_player.zone_11", preferred_source=1, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    snap = await pool.snapshot_books("media_player.dec1")

    # Concurrently mutate dec1 AND start new playback + group on untouched dec2
    await pool.release("media_player.zone_11")
    await pool.claim("media_player.zone_41", preferred_source=1, environment="4")
    await pool.add_member("media_player.zone_41", "media_player.zone_42", environment="4")
    await pool.claim("media_player.zone_31", preferred_source=2, environment="3")
    await pool.add_member("media_player.zone_31", "media_player.zone_32", environment="3")

    # Restore dec1 snapshot: dec1 & its group restored, dec2 & _unconfirmed untouched!
    await pool.restore_books(snap)
    assert pool.get_assignment("media_player.zone_11") == "media_player.dec1"
    assert pool.get_members("media_player.zone_11") == ["media_player.zone_21"]
    assert pool.get_members("media_player.zone_41") == []
    assert pool.get_assignment("media_player.zone_31") == "media_player.dec2"
    assert pool.get_members("media_player.zone_31") == ["media_player.zone_32"]
    assert "media_player.zone_startup" in pool._unconfirmed

    # Restoring solo owner (no members) clears temporary group; invalid decoder_id is a no-op
    snap_solo = {
        "decoder_id": "media_player.dec1",
        "owner": "media_player.zone_11",
        "members": [],
        "environments": {"media_player.zone_11": "1"},
    }
    await pool.restore_books(snap_solo)
    assert pool.get_members("media_player.zone_11") == []
    await pool.restore_books({"decoder_id": "media_player.unknown"})


@pytest.mark.asyncio
async def test_borrow_for_announcement_and_pause_lock(hass):
    """borrow_for_announcement reserves decoders against concurrent claim/release without mutating books."""
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    # All excluded -> None
    assert (
        await pool.borrow_for_announcement(
            preferred_source=1, exclude={"media_player.dec1", "media_player.dec2"}
        )
        is None
    )

    # Prefers unassigned idle decoder matching preferred_source and marks it borrowed
    assert await pool.borrow_for_announcement(preferred_source=2) == ("media_player.dec2", 2)
    assert pool.is_borrowed("media_player.dec2") is True
    assert pool.get_decoder_owner("media_player.dec2") is None

    # Concurrent claim cannot steal borrowed dec2 (falls back to dec1)
    assert await pool.claim("media_player.zone_other", preferred_source=2, environment="9") == (
        "media_player.dec1",
        1,
    )
    await pool.release("media_player.zone_other")
    pool.release_borrowed_decoder("media_player.dec2")
    assert pool.is_borrowed("media_player.dec2") is False

    # When preferred decoder is owned/playing, picks other unassigned idle decoder
    await pool.claim("media_player.zone_21", preferred_source=2, environment="2")
    hass.states.async_set("media_player.dec2", MediaPlayerState.PLAYING)
    assert await pool.borrow_for_announcement(preferred_source=2) == ("media_player.dec1", 1)
    pool.release_borrowed_decoder("media_player.dec1")

    # When every decoder is busy, falls back to preferred candidate; borrowed owner cannot be stolen/released
    hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
    assert await pool.borrow_for_announcement(preferred_source=2) == ("media_player.dec2", 2)
    assert pool.get_decoder_owner("media_player.dec2") == "media_player.zone_21"
    assert await pool.claim("media_player.zone_21", preferred_source=2, environment="2") is None
    assert await pool.release("media_player.zone_21") is None
    assert pool.get_decoder_owner("media_player.dec2") == "media_player.zone_21"
    pool.release_borrowed_decoder("media_player.dec2")

    # Recently paused decoder is protected from normal claim(), while borrow_for_announcement() can still use it
    pool_paused = DecoderPool(hass, {"media_player.dec1": 1})
    hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED)
    assert await pool_paused.claim("media_player.zone_11") is None
    assert await pool_paused.borrow_for_announcement(preferred_source=1) == (
        "media_player.dec1",
        1,
    )
    # Already-borrowed decoder is excluded from a second borrow_for_announcement()
    assert await pool_paused.borrow_for_announcement(preferred_source=1) is None
    pool_paused.release_borrowed_decoder("media_player.dec1")


@pytest.mark.asyncio
async def test_borrowed_decoder_guards_and_restore_books_rename_delete(hass):
    """Borrowed decoders block concurrent group/release ops; restore_books handles renames & deletions."""
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    assert pool.has_compatible_decoder() is True
    assert pool.has_compatible_decoder({"media_player.dec1", "media_player.dec2"}) is False

    # Setup group on dec1 (zone_11 leads [zone_21]) and solo zone_31 on dec2
    await pool.claim("media_player.zone_11", preferred_source=1, environment="1")
    await pool.add_member("media_player.zone_11", "media_player.zone_21", environment="2")
    await pool.claim("media_player.zone_31", preferred_source=2, environment="3")

    snap_dec1 = await pool.snapshot_books("media_player.dec1")
    pool.reserve_borrowed_decoder("media_player.dec1")
    pool.reserve_borrowed_decoder("media_player.nonexistent")
    assert pool.is_borrowed("media_player.dec1") is True
    assert pool.is_borrowed("media_player.nonexistent") is False

    # All concurrent mutation paths must refuse to touch borrowed dec1's owner/group
    hass.states.async_set("media_player.zone_11", MediaPlayerState.PAUSED)
    assert pool.environment_owner("1") == "media_player.zone_11"
    assert await pool.claim("media_player.zone_11", preferred_source=2, environment="1") is None
    assert await pool.claim("media_player.zone_21", preferred_source=2, environment="2") is None
    assert await pool.release("media_player.zone_11") is None
    assert await pool.release("media_player.zone_21") is None
    assert await pool.remove_member("media_player.zone_21") is None
    assert await pool.disband_group("media_player.zone_11") == []
    assert await pool.transfer_leadership("media_player.zone_11", "media_player.zone_21") is None
    assert await pool.add_member("media_player.zone_11", "media_player.zone_41", "4") is None
    assert await pool.add_member("media_player.zone_31", "media_player.zone_21", "2") is None
    chg_leader = await pool.set_group("media_player.zone_11", {"media_player.zone_41": "4"})
    assert chg_leader.joined == [] and chg_leader.released == []
    chg_join_borrowed = await pool.set_group(
        "media_player.zone_31", {"media_player.zone_11": "1"}
    )
    assert chg_join_borrowed.joined == [] and chg_join_borrowed.released == []
    # Books remained completely intact
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_11"
    assert pool.get_members("media_player.zone_11") == ["media_player.zone_21"]
    pool.release_borrowed_decoder("media_player.dec1")

    # 1. Owner deleted/disabled mid-announcement -> restore_books promotes surviving member zone_21
    await pool.restore_books(snap_dec1, valid_zones={"media_player.zone_21"})
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_21"
    assert pool.get_members("media_player.zone_21") == []

    # 2. All zones in snapshot deleted/disabled -> restore_books unassigns decoder (no deadlock!)
    await pool.restore_books(snap_dec1, valid_zones=set())
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert await pool.claim("media_player.zone_99", preferred_source=1, environment="9") == (
        "media_player.dec1",
        1,
    )
    await pool.release("media_player.zone_99")

    # 3. Chained live rename (zone_11 -> zone_mid -> zone_renamed) while borrowed followed by restore_books
    pool.reserve_borrowed_decoder("media_player.dec1")
    assert await pool.rename_zone("media_player.zone_11", "media_player.zone_mid") is False
    assert await pool.rename_zone("media_player.zone_mid", "media_player.zone_renamed") is False
    assert await pool.rename_zone("media_player.zone_21", "media_player.zone_21_new") is False
    await pool.restore_books(
        snap_dec1,
        valid_zones={"media_player.zone_renamed", "media_player.zone_21_new"},
    )
    pool.release_borrowed_decoder("media_player.dec1")
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.zone_renamed"
    assert pool.get_members("media_player.zone_renamed") == ["media_player.zone_21_new"]
    assert pool.resolve_zone_id("media_player.zone_11") == "media_player.zone_11"


@pytest.mark.asyncio
async def test_renamed_zones_scoped_to_active_borrows_and_clear_on_readd(hass):
    """_renamed_zones only tracks renames while borrowed, clears on last release, and supports clear_renamed_zone."""
    pool = DecoderPool(hass, {"media_player.dec1": 1, "media_player.dec2": 2})
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    # Rename outside any announcement re-keys books without populating _renamed_zones
    await pool.claim("media_player.audio_zone_11", preferred_source=1, environment="1")
    assert await pool.rename_zone("media_player.audio_zone_11", "media_player.kitchen") is True
    assert pool.get_decoder_owner("media_player.dec1") == "media_player.kitchen"
    assert pool.resolve_zone_id("media_player.audio_zone_11") == "media_player.audio_zone_11"
    await pool.release("media_player.kitchen")

    # Transitive chain A -> B -> C recorded while multiple decoders are borrowed
    pool.reserve_borrowed_decoder("media_player.dec1")
    pool.reserve_borrowed_decoder("media_player.dec2")
    await pool.rename_zone("media_player.zone_a", "media_player.zone_b")
    await pool.rename_zone("media_player.zone_b", "media_player.zone_c")
    assert pool.resolve_zone_id("media_player.zone_a") == "media_player.zone_c"
    assert pool.resolve_zone_id("media_player.zone_b") == "media_player.zone_c"

    # Releasing one of two borrows keeps _renamed_zones intact
    pool.release_borrowed_decoder("media_player.dec1")
    assert pool.resolve_zone_id("media_player.zone_a") == "media_player.zone_c"

    # Re-adding zone_a pops only zone_a (leaving zone_b -> zone_c)
    pool.clear_renamed_zone("media_player.zone_a")
    assert pool.resolve_zone_id("media_player.zone_a") == "media_player.zone_a"
    assert pool.resolve_zone_id("media_player.zone_b") == "media_player.zone_c"

    # Releasing the final borrow clears _renamed_zones completely
    pool.release_borrowed_decoder("media_player.dec2")
    assert pool.resolve_zone_id("media_player.zone_b") == "media_player.zone_b"


@pytest.mark.asyncio
async def test_restore_books_deleted_owner_and_mark_decoder_released_avoid_pause_lockout(hass):
    """Deleted-owner unassign in restore_books and mark_decoder_released stamp _released_at."""
    pool = DecoderPool(hass, {"media_player.dec1": 1})
    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)

    # 1. Deleted owner in restore_books stamps _released_at so a paused decoder is immediately claimable
    await pool.claim("media_player.zone_11", preferred_source=1, environment="1")
    snap = await pool.snapshot_books("media_player.dec1")
    hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED)
    assert pool.is_externally_paused("media_player.dec1") is False

    await pool.restore_books(snap, valid_zones=set())
    assert pool.get_decoder_owner("media_player.dec1") is None
    assert await pool.claim("media_player.zone_99", preferred_source=1, environment="9") == (
        "media_player.dec1",
        1,
    )

    # 2. mark_decoder_released is a no-op for owned or unknown decoders
    pool.mark_decoder_released("media_player.dec1")
    pool.mark_decoder_released("media_player.unknown")
    assert pool.is_externally_paused("media_player.unknown") is False
    await pool.release("media_player.zone_99")

    # 3. External pause on unassigned decoder locks claim until mark_decoder_released stamps it
    later = dt_util.utcnow() + timedelta(seconds=5)
    with patch("custom_components.myhome.decoder_pool.dt_util.utcnow", return_value=later):
        hass.states.async_set("media_player.dec1", MediaPlayerState.PLAYING)
        hass.states.async_set("media_player.dec1", MediaPlayerState.PAUSED)
        assert pool.is_externally_paused("media_player.dec1") is True
        assert await pool.claim("media_player.zone_22") is None

        pool.mark_decoder_released("media_player.dec1")
        assert pool.is_externally_paused("media_player.dec1") is False
        assert await pool.claim("media_player.zone_22") == ("media_player.dec1", 1)


# -- Tests: Multi-entity companion resilience (Cases A, B, C, persistence) ----


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_state", ["unavailable", "unknown"])
@pytest.mark.parametrize("companion_state", ["off", "idle", "on", "standby"])
async def test_case_a_offline_primary_with_healthy_idle_companion_is_claimable(
    hass, primary_state, companion_state
):
    """Case A: offline primary decoder + online idle streaming companion is claimable and borrowable."""
    pool = DecoderPool(
        hass,
        {"media_player.cambridge": 1},
        companion_map={"media_player.cambridge": "media_player.cambridge_cast"},
    )
    hass.states.async_set("media_player.cambridge", primary_state)
    hass.states.async_set("media_player.cambridge_cast", companion_state)

    assert await pool.claim("media_player.zone_21", environment="2") == (
        "media_player.cambridge",
        1,
    )
    await pool.release("media_player.zone_21")

    borrowed = await pool.borrow_for_announcement(preferred_source=1)
    assert borrowed == ("media_player.cambridge", 1)
    pool.release_borrowed_decoder("media_player.cambridge")


@pytest.mark.asyncio
async def test_case_a_offline_primary_respects_companion_pause_takeover_and_unregistered_guard(
    hass,
):
    """Case A: PAUSE_TAKEOVER_AFTER protects a paused companion; unregistered companion is not claimed."""
    pool = DecoderPool(
        hass,
        {"media_player.cambridge": 1},
        companion_map={"media_player.cambridge": "media_player.cambridge_cast"},
    )
    hass.states.async_set("media_player.cambridge", "unavailable")

    # 1. Offline primary + unregistered companion (state is None) -> NOT claimable or borrowable
    assert await pool.claim("media_player.zone_21") is None
    assert await pool.borrow_for_announcement(preferred_source=1) is None

    # 2. Offline primary + externally paused companion (< PAUSE_TAKEOVER_AFTER) -> blocked for claim,
    #    allowed for urgent announcement borrow, and claimable once PAUSE_TAKEOVER_AFTER elapses.
    hass.states.async_set("media_player.cambridge_cast", MediaPlayerState.PAUSED)
    assert await pool.claim("media_player.zone_21") is None

    borrowed = await pool.borrow_for_announcement(preferred_source=1)
    assert borrowed == ("media_player.cambridge", 1)
    pool.release_borrowed_decoder("media_player.cambridge")

    later = dt_util.utcnow() + timedelta(seconds=PAUSE_TAKEOVER_AFTER + 1)
    with patch("custom_components.myhome.decoder_pool.dt_util.utcnow", return_value=later):
        assert await pool.claim("media_player.zone_21") == ("media_player.cambridge", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("companion_state", ["unavailable", "unknown"])
async def test_case_b_healthy_primary_with_offline_companion_not_claimed_or_borrowed(
    hass, companion_state
):
    """Case B: healthy primary + unavailable/unknown streaming companion is never claimed for streams."""
    pool_single = DecoderPool(
        hass,
        {"media_player.cambridge": 1},
        companion_map={"media_player.cambridge": "media_player.cambridge_cast"},
    )
    hass.states.async_set("media_player.cambridge", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.cambridge_cast", companion_state)

    assert await pool_single.claim("media_player.zone_21") is None
    assert await pool_single.borrow_for_announcement(preferred_source=1) is None

    # With a second decoder: claim picks idle dec2; borrow picks playing dec2 over dead companion!
    pool_dual = DecoderPool(
        hass,
        {"media_player.cambridge": 1, "media_player.squeezelite": 2},
        companion_map={"media_player.cambridge": "media_player.cambridge_cast"},
    )
    hass.states.async_set("media_player.squeezelite", MediaPlayerState.IDLE)
    assert await pool_dual.claim("media_player.zone_21", preferred_source=1) == (
        "media_player.squeezelite",
        2,
    )
    hass.states.async_set("media_player.squeezelite", MediaPlayerState.PLAYING)
    borrowed = await pool_dual.borrow_for_announcement(preferred_source=1)
    assert borrowed == ("media_player.squeezelite", 2)
    pool_dual.release_borrowed_decoder("media_player.squeezelite")


@pytest.mark.asyncio
@pytest.mark.parametrize("offline_state", ["unavailable", "unknown"])
async def test_case_c_single_entity_offline_decoder_not_claimed_or_borrowed(
    hass, offline_state
):
    """Case C: single-entity decoder in unavailable/unknown state is never claimed or borrowed."""
    pool = DecoderPool(hass, {"media_player.solo": 1})
    hass.states.async_set("media_player.solo", offline_state)

    assert await pool.claim("media_player.zone_21") is None
    assert await pool.borrow_for_announcement(preferred_source=1) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("native_active", ["playing", "buffering"])
async def test_native_playback_on_primary_blocks_claim_even_when_companion_is_idle(
    hass, native_active
):
    """Active native playback (e.g. Spotify Connect) on primary blocks claim even if companion is idle."""
    pool = DecoderPool(
        hass,
        {"media_player.cambridge": 1},
        companion_map={"media_player.cambridge": "media_player.cambridge_cast"},
    )
    hass.states.async_set("media_player.cambridge", native_active)
    hass.states.async_set("media_player.cambridge_cast", MediaPlayerState.OFF)

    assert await pool.claim("media_player.zone_21") is None


def test_companion_books_persistence_and_live_update_companions(hass):
    """books()/restore() persist non-empty companions and update_companions tracks diffs."""
    pool = DecoderPool(
        hass,
        {"media_player.cxn": 1, "media_player.sq": 2},
        companion_map={"media_player.cxn": "media_player.cxn_cast"},
    )
    assert pool.configured_decoder_ids == frozenset({"media_player.cxn", "media_player.sq"})
    assert pool.restored_companions == {"media_player.cxn": "media_player.cxn_cast"}
    saved = pool.books()
    assert saved["companions"] == {"media_player.cxn": "media_player.cxn_cast"}

    # No-op update returns False (ignoring unconfigured / self-referential entries)
    assert (
        pool.update_companions(
            {
                "media_player.cxn": "media_player.cxn_cast",
                "media_player.unknown": "media_player.other",
                "media_player.sq": "media_player.sq",
            },
            stream_incompatible={"media_player.unknown"},
        )
        is False
    )

    # Real change returns True and updates companion_map, stream_incompatible, and restored_companions
    assert (
        pool.update_companions(
            {"media_player.cxn": "media_player.cxn_dlna"},
            stream_incompatible={"media_player.sq"},
        )
        is True
    )
    assert pool.companion_map == {"media_player.cxn": "media_player.cxn_dlna"}
    assert pool.stream_incompatible == frozenset({"media_player.sq"})
    assert pool.restored_companions["media_player.cxn"] == "media_player.cxn_dlna"

    # Restoring into a fresh pool loads valid companions and ignores malformed ones
    fresh = DecoderPool(hass, {"media_player.cxn": 1})
    fresh.restore(
        {
            "companions": {
                "media_player.cxn": "media_player.cxn_dlna",
                "media_player.unconfigured": "media_player.other",
                "media_player.bad_self": "media_player.bad_self",
            }
        }
    )
    assert fresh.restored_companions == {"media_player.cxn": "media_player.cxn_dlna"}


@pytest.mark.asyncio
async def test_legacy_storage_upgrade_and_live_update_companions_persist_to_store(hass):
    """Legacy .storage without 'companions' flushes on drop_unregistered; live update_companions persists."""
    # 1a. Legacy v2.1.1 .storage dict has no 'companions' key while build_pool already bound a companion:
    #     async_load() keeps _saved aligned with disk so drop_unregistered() flushes 'companions'.
    legacy_disk = {
        "assignments": {"media_player.cxn": "media_player.zone_22"},
        "sources": {"media_player.cxn": 1},
        "groups": {},
        "environments": {"media_player.zone_22": "2"},
    }
    store = _fake_store(loaded=legacy_disk)
    pool = DecoderPool(
        hass,
        {"media_player.cxn": 1, "media_player.cxn2": 2},
        companion_map={"media_player.cxn": "media_player.cxn_dlna"},
        store=store,
    )
    await pool.async_load()
    store.async_delay_save.assert_not_called()

    await pool.drop_unregistered(lambda _eid: True)
    store.async_delay_save.assert_called_once()
    flushed = store.async_delay_save.call_args.args[0]()
    assert flushed["companions"] == {"media_player.cxn": "media_player.cxn_dlna"}

    # When disk ALREADY had matching 'companions', async_load() + drop_unregistered() does NOT re-write
    store_in_sync = _fake_store(
        loaded={
            **legacy_disk,
            "companions": {"media_player.cxn": "media_player.cxn_dlna"},
        }
    )
    pool_in_sync = DecoderPool(
        hass,
        {"media_player.cxn": 1},
        companion_map={"media_player.cxn": "media_player.cxn_dlna"},
        store=store_in_sync,
    )
    await pool_in_sync.async_load()
    await pool_in_sync.drop_unregistered(lambda _eid: True)
    store_in_sync.async_delay_save.assert_not_called()

    # 1b. Live Case D convergence (update_companions with default persist=True) schedules async_delay_save,
    #     while persist=False (used during build_pool before async_load) does not.
    store.async_delay_save.reset_mock()
    assert (
        pool.update_companions(
            {
                "media_player.cxn": "media_player.cxn_dlna",
                "media_player.cxn2": "media_player.cxn2_cast",
            },
            stream_incompatible=(),
            persist=False,
        )
        is True
    )
    store.async_delay_save.assert_not_called()

    assert (
        pool.update_companions(
            {
                "media_player.cxn": "media_player.cxn_cast",
                "media_player.cxn2": "media_player.cxn2_cast",
            },
            stream_incompatible=(),
        )
        is True
    )
    store.async_delay_save.assert_called_once()
    assert store.async_delay_save.call_args.args[0]()["companions"] == {
        "media_player.cxn": "media_player.cxn_cast",
        "media_player.cxn2": "media_player.cxn2_cast",
    }

    # 1c. Pruning dropped companions & excluding explicit overrides from persistable_companions
    store.async_delay_save.reset_mock()
    assert (
        pool.update_companions(
            {"media_player.cxn": "media_player.wrong_tv"},
            stream_incompatible=(),
            persistable_companions={},
        )
        is True
    )
    assert pool.companion_map == {"media_player.cxn": "media_player.wrong_tv"}
    assert pool.restored_companions == {}
    assert "companions" not in pool.books()
    store.async_delay_save.assert_called_once()


@pytest.mark.asyncio
async def test_claim_fast_path_rechecks_exclude_offline_and_pins_mid_stream_target(hass):
    """claim() pins active companion until release and drops already-owned excluded/offline decoders."""
    from homeassistant.const import STATE_UNAVAILABLE

    hass.states.async_set("media_player.dec1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.cast1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dlna1", MediaPlayerState.IDLE)
    hass.states.async_set("media_player.dec2", MediaPlayerState.IDLE)

    pool = DecoderPool(
        hass,
        {"media_player.dec1": 1, "media_player.dec2": 2},
        companion_map={"media_player.dec1": "media_player.cast1"},
    )
    # 1. Zone claims dec1 -> pins active target cast1 even if companion_map re-pairs mid-stream
    res = await pool.claim("media_player.zone_1", preferred_source=1)
    assert res == ("media_player.dec1", 1)
    assert pool.get_streaming_decoder("media_player.dec1") == "media_player.cast1"

    pool.update_companions(
        {"media_player.dec1": "media_player.dlna1"},
        stream_incompatible=(),
        persist=False,
    )
    # Still pinned to cast1 while zone_1 owns dec1, and both cast1 & dlna1 remain tracked
    assert pool.get_streaming_decoder("media_player.dec1") == "media_player.cast1"
    assert "media_player.cast1" in pool.decoder_entity_ids
    assert "media_player.dlna1" in pool.decoder_entity_ids

    # Releasing clears the pin so subsequent streams use the converged dlna1 companion
    assert await pool.release("media_player.zone_1") == "media_player.dec1"
    assert pool.get_streaming_decoder("media_player.dec1") == "media_player.dlna1"

    # 2. Fast-path re-claim respects exclude (e.g. offline primary excluded for native preset)
    assert await pool.claim("media_player.zone_1", preferred_source=1) == ("media_player.dec1", 1)
    reclaimed = await pool.claim(
        "media_player.zone_1",
        preferred_source=1,
        exclude={"media_player.dec1"},
    )
    assert reclaimed == ("media_player.dec2", 2)
    assert pool.get_decoder_owner("media_player.dec1") is None

    # 3. Fast-path re-claim detects when already-owned streaming target went offline
    hass.states.async_set("media_player.dec2", STATE_UNAVAILABLE)
    reclaimed_online = await pool.claim("media_player.zone_1", preferred_source=2)
    assert reclaimed_online == ("media_player.dec1", 1)
    assert pool.get_decoder_owner("media_player.dec2") is None



