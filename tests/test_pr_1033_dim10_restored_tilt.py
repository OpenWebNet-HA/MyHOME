"""Regression tests for PR #1033 N1: Dim 10 Venetian blind restored tilt + height across restart."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.cover import ATTR_TILT_POSITION
from homeassistant.const import (
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.restore_state import RestoredExtraData
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import DOMAIN
from custom_components.myhome.cover import MyHOMECover
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.gateway import MyHOMEGatewayHandler

MAC = "00:03:50:aa:33:10"
# Real F454 + F401 stopped Dimension 10 frame (index 40 of
# tests/fixtures/traces/discussion_770_f454_f401/myhome_trace_F454_all_2026-10-23T11-11-26.json).
DIM10_STOPPED_AT_0 = "*#2*21*10*10*0*001*15##"
# Real F454 + F401 stopped Dimension 10 frame (index 2 of the same trace).
DIM10_STOPPED_AT_2 = "*#2*21*10*10*2*001*15##"


def _make_cover(hass: HomeAssistant) -> MyHOMECover:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.34",
            CONF_PORT: 20000,
            CONF_PASSWORD: "secret",
            CONF_MAC: MAC,
            CONF_NAME: "F454",
        },
        options={},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    handler.send = AsyncMock()
    handler.send_status_request = AsyncMock()
    entry.runtime_data = MyHOMERuntimeData(gateway=handler)

    cov = MyHOMECover(
        hass=hass,
        name="Venetian 21",
        entity_name=None,
        device_id="21",
        who="2",
        where="21",
        interface=None,
        device_class=None,
        manufacturer="BTicino",
        model="F401",
        gateway=handler,
        advanced=True,
        slat_tilt=True,
        slat_time=2.0,
    )
    cov.entity_id = "cover.venetian_21"
    cov.async_schedule_update_ha_state = MagicMock()  # type: ignore[method-assign]
    return cov


async def test_dim10_restored_tilt_kept_when_first_poll_matches_saved_level(
    hass: HomeAssistant,
) -> None:
    """Restored slat tilt survives the first stopped Dim 10 frame when curtain height is unchanged."""
    cov_before = _make_cover(hass)
    cov_before._attr_current_cover_position = 0
    cov_before._attr_current_cover_tilt_position = 65
    extra = cov_before.extra_restore_state_data
    assert extra is not None
    assert extra.as_dict()["tilt"] == 65
    assert extra.as_dict()["tilt_level"] == 0

    cov = _make_cover(hass)
    cov.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(extra.as_dict()))  # type: ignore[method-assign]
    await cov.async_restore_last_state(
        State("cover.venetian_21", "closed", {"current_position": 0, "current_tilt_position": 65})
    )
    assert cov.current_cover_tilt_position == 65

    cov.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_0))
    assert cov.current_cover_position == 0
    assert cov.current_cover_tilt_position == 65


async def test_dim10_restored_tilt_from_unavailable_kept_at_same_level(
    hass: HomeAssistant,
) -> None:
    """Restoring from STATE_UNAVAILABLE uses extra_restore_state_data tilt_level too."""
    cov = _make_cover(hass)
    cov.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 65, "tilt_level": 0})
    )
    await cov.async_restore_last_state(State("cover.venetian_21", STATE_UNAVAILABLE, {}))
    assert cov.current_cover_tilt_position == 65

    cov.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_0))
    assert cov.current_cover_position == 0
    assert cov.current_cover_tilt_position == 65


async def test_dim10_restored_tilt_turns_when_curtain_moved_while_ha_was_down(
    hass: HomeAssistant,
) -> None:
    """If curtain height changed while HA was down, the first Dim 10 frame turns slats accordingly."""
    # Case 1: restore runs before the first Dim 10 frame (curtain lowered from 50 -> 0)
    cov_down = _make_cover(hass)
    cov_down.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 65, "tilt_level": 50})
    )
    await cov_down.async_restore_last_state(
        State("cover.venetian_21", "open", {"current_position": 50, "current_tilt_position": 65})
    )
    cov_down.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_0))
    assert cov_down.current_cover_position == 0
    assert cov_down.current_cover_tilt_position == 0

    # Case 2: restore runs before the first Dim 10 frame (curtain raised from 0 -> 2)
    cov_up = _make_cover(hass)
    cov_up.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 35, "tilt_level": 0})
    )
    await cov_up.async_restore_last_state(
        State("cover.venetian_21", "closed", {"current_position": 0, "current_tilt_position": 35})
    )
    cov_up.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_2))
    assert cov_up.current_cover_position == 2
    assert cov_up.current_cover_tilt_position == 100

    # Case 3: first Dim 10 frame (at 0) arrived before restore while saved height was 50 -> slats stay 0
    cov_race = _make_cover(hass)
    cov_race.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_0))
    assert cov_race.current_cover_position == 0
    assert cov_race.current_cover_tilt_position == 0
    cov_race.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 65, "tilt_level": 50})
    )
    await cov_race.async_restore_last_state(
        State("cover.venetian_21", "open", {"current_position": 50, "current_tilt_position": 65})
    )
    assert cov_race.current_cover_tilt_position == 0


async def test_dim10_first_end_poll_still_assumes_end_tilt_without_restore(
    hass: HomeAssistant,
) -> None:
    """Without restored tilt, a first stopped Dim 10 frame at an end still assumes end tilt."""
    cov = _make_cover(hass)
    cov.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_0))
    assert cov.current_cover_position == 0
    assert cov.current_cover_tilt_position == 0
    assert cov._tilt_assumed_from_end is True

    # Top end-stop 100 assumes tilt=100 too
    cov_top = _make_cover(hass)
    cov_top.handle_event(OWNEvent.parse("*#2*21*10*10*100*001*15##"))
    assert cov_top.current_cover_position == 100
    assert cov_top.current_cover_tilt_position == 100
    assert cov_top._tilt_assumed_from_end is True


async def test_b1_tilt_pulse_before_first_dim10_does_not_run_away(
    hass: HomeAssistant,
) -> None:
    """B1: Pre-move stopped Dim 10 after restart must NOT cancel _stop_task on an active slat pulse."""
    cov = _make_cover(hass)
    cov.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 50, "tilt_level": 50})
    )
    await cov.async_restore_last_state(
        State("cover.venetian_21", "open", {"current_position": 50, "current_tilt_position": 50})
    )
    assert cov.current_cover_position is None
    assert cov._restored_tilt_level == 50

    loop = asyncio.get_running_loop()
    sent_cmds: list[str] = []

    async def _send(cmd: object, **_kw: object) -> asyncio.Future[float]:
        sent_cmds.append(str(cmd))
        fut: asyncio.Future[float] = loop.create_future()
        fut.set_result(loop.time())
        return fut

    cov._gateway_handler.send = AsyncMock(side_effect=_send)
    with patch("custom_components.myhome.cover.asyncio.sleep", new=AsyncMock()):
        await cov.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 100})
        assert cov._is_tilting is True
        assert cov._stop_task is not None and not cov._stop_task.done()

        # Pre-move stopped Dim 10 reports 0 (blind moved while HA was down): must NOT cancel _stop_task!
        cov.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_0))
        assert cov._is_tilting is True
        assert cov._restored_tilt_level is None
        assert cov.current_cover_position == 0
        assert cov._stop_task is not None and not cov._stop_task.cancelled()

        # Motor starts and pulse completes cleanly, sending STOP (*2*0*21##).
        cov.handle_event(OWNEvent.parse("*#2*21*10*11*0*001*15##"))
        await asyncio.wait_for(cov._stop_task, timeout=2.0)

    assert "*2*1*21##" in sent_cmds
    assert "*2*0*21##" in sent_cmds
    assert cov._is_tilting is False

    # Scope-follower blind following a leader's pulse must also keep _is_tilting across pre-move Dim 10.
    leader = _make_cover(hass)
    follower = _make_cover(hass)
    follower.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 50, "tilt_level": 50})
    )
    await follower.async_restore_last_state(
        State("cover.venetian_21", "open", {"current_position": 50, "current_tilt_position": 50})
    )
    follower._follow_pulse(leader, "open")
    assert follower._is_tilting is True
    assert follower._tilt_follows is leader
    follower.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_0))
    assert follower._is_tilting is True
    assert follower._tilt_follows is leader
    assert follower._restored_tilt_level is None
    assert follower.current_cover_position == 0


async def test_m2_moving_dim10_after_restore_reconciles_pre_restart_height(
    hass: HomeAssistant,
) -> None:
    """M2: A moving Dim 10 frame arriving before any idle poll reconciles pre-restart height change."""
    cov = _make_cover(hass)
    cov.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 65, "tilt_level": 50})
    )
    await cov.async_restore_last_state(
        State("cover.venetian_21", "open", {"current_position": 50, "current_tilt_position": 65})
    )
    assert cov._restored_tilt_level == 50

    # Curtain lowered to 0 while HA was down; first frame after restart is moving UP from 0.
    cov.handle_event(OWNEvent.parse("*#2*21*10*11*0*001*15##"))
    assert cov.current_cover_position == 0
    assert cov.current_cover_tilt_position == 0
    assert cov._restored_tilt_level is None
    assert cov._ran_since_start is True


async def test_m3_stale_restored_tilt_level_cleared_by_plain_runs_pulses_info14_and_unknown(
    hass: HomeAssistant,
) -> None:
    """M3: Stale _restored_tilt_level never survives plain runs, slat pulses, info=14, or 255 unknown."""
    # 1. Plain WHAT=1 -> WHAT=0 short wall pulse turns slats partially and clears _restored_tilt_level
    cov = _make_cover(hass)
    cov.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 50, "tilt_level": 0})
    )
    await cov.async_restore_last_state(
        State("cover.venetian_21", "closed", {"current_position": 0, "current_tilt_position": 50})
    )
    assert cov._restored_tilt_level == 0
    t_now = 1000.0
    with patch("custom_components.myhome.cover.time.monotonic", side_effect=lambda: t_now):
        cov.handle_event(OWNEvent.parse("*2*1*21##"))
        t_now = 1000.5  # 0.5 s / 2.0 s slat_time = +25% -> tilt 75%
        cov.handle_event(OWNEvent.parse("*2*0*21##"))
        assert cov._ran_since_start is True
        assert cov._restored_tilt_level is None
        assert cov.current_cover_tilt_position == 75

        # Subsequent Dim 10 stopped @ level 1 must NOT see stale previous_position=0 and slam to 100%
        t_now = 1000.55
        cov.handle_event(OWNEvent.parse("*#2*21*10*10*1*001*15##"))
        assert cov.current_cover_position == 1
        assert cov.current_cover_tilt_position == 75

    # 2. _apply_tilt_stop clears _restored_tilt_level and _tilt_assumed_from_end
    cov_pulse = _make_cover(hass)
    cov_pulse._restored_tilt_level = 20
    cov_pulse._tilt_assumed_from_end = True
    cov_pulse._is_tilting = True
    cov_pulse._tilt_direction = "open"
    cov_pulse._tilt_start_time = 1000.0
    cov_pulse._apply_tilt_stop(1000.5)
    assert cov_pulse._restored_tilt_level is None
    assert cov_pulse._tilt_assumed_from_end is False

    # 3. dim10_info == 14 (position and position_unknown) clears _restored_tilt_level and reconciles slats
    cov_refused = _make_cover(hass)
    cov_refused._attr_current_cover_tilt_position = 50
    cov_refused._restored_tilt_level = 30
    cov_refused._attr_is_opening = True
    cov_refused._move_confirmed = False
    cov_refused.handle_event(OWNEvent.parse("*#2*21*10*10*40*001*14##"))
    assert cov_refused._restored_tilt_level is None
    assert cov_refused.current_cover_position == 40
    assert cov_refused.current_cover_tilt_position == 100
    assert cov_refused._ran_since_start is True

    cov_refused_down = _make_cover(hass)
    cov_refused_down._attr_current_cover_tilt_position = 50
    cov_refused_down._restored_tilt_level = 30
    cov_refused_down._attr_is_closing = True
    cov_refused_down._move_confirmed = False
    cov_refused_down.handle_event(OWNEvent.parse("*#2*21*10*10*10*001*14##"))
    assert cov_refused_down._restored_tilt_level is None
    assert cov_refused_down.current_cover_position == 10
    assert cov_refused_down.current_cover_tilt_position == 0

    cov_refused_same = _make_cover(hass)
    cov_refused_same._attr_current_cover_tilt_position = 50
    cov_refused_same._restored_tilt_level = 30
    cov_refused_same._attr_is_opening = True
    cov_refused_same._move_confirmed = False
    cov_refused_same.handle_event(OWNEvent.parse("*#2*21*10*10*30*001*14##"))
    assert cov_refused_same._restored_tilt_level is None
    assert cov_refused_same.current_cover_position == 30
    assert cov_refused_same.current_cover_tilt_position == 50

    cov_refused_unk = _make_cover(hass)
    cov_refused_unk._restored_tilt_level = 30
    cov_refused_unk._attr_is_opening = True
    cov_refused_unk._move_confirmed = False
    cov_refused_unk.handle_event(OWNEvent.parse("*#2*21*10*10*255*001*14##"))
    assert cov_refused_unk._restored_tilt_level is None

    # 4. Standalone position_unknown (255) clears _restored_tilt_level
    cov_unk = _make_cover(hass)
    cov_unk._restored_tilt_level = 30
    cov_unk.handle_event(OWNEvent.parse("*#2*21*10*10*255*001*15##"))
    assert cov_unk._restored_tilt_level is None
    assert cov_unk.current_cover_position is None

    # 5. _end_run_on_reversal sets _ran_since_start = True even on advanced covers
    cov_rev = _make_cover(hass)
    cov_rev._run_started_at = 1000.0
    cov_rev._end_run_on_reversal(1001.0)
    assert cov_rev._ran_since_start is True


async def test_restore_tilt_edge_cases_falsy_zero_overflow_migration_and_timed_race(
    hass: HomeAssistant,
) -> None:
    """Cover falsy tilt=0, OverflowError guard, timed->advanced migration fallback, and timed Dim10-before-restore."""
    # 1. Falsy tilt=0 is saved and restored cleanly
    cov_zero = _make_cover(hass)
    cov_zero._attr_current_cover_position = 50
    cov_zero._attr_current_cover_tilt_position = 0
    extra = cov_zero.extra_restore_state_data
    assert extra is not None and extra.as_dict()["tilt"] == 0 and extra.as_dict()["tilt_level"] == 50

    cov_zero2 = _make_cover(hass)
    cov_zero2.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(extra.as_dict()))  # type: ignore[method-assign]
    await cov_zero2.async_restore_last_state(
        State("cover.venetian_21", "open", {"current_position": 50, "current_tilt_position": 0})
    )
    assert cov_zero2.current_cover_tilt_position == 0

    # 2. OverflowError (float("inf")) is ignored without raising
    cov_ovf = _make_cover(hass)
    cov_ovf.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": float("inf"), "tilt_level": float("inf")})
    )
    await cov_ovf.async_restore_last_state(State("cover.venetian_21", STATE_UNAVAILABLE, {}))
    assert cov_ovf.current_cover_tilt_position is None


async def test_pre_move_dim10_rebases_tilt_initial_position_on_partial_pulse_before_first_poll(
    hass: HomeAssistant,
) -> None:
    """Pre-move stopped Dim 10 after an offline height change rebases _tilt_initial_position before motor start."""
    loop = asyncio.get_running_loop()

    async def _run_case(
        *,
        restored_level: int,
        restored_tilt: int,
        target_tilt: int,
        pre_move_level: int,
        expected_rebased_initial: int,
        expected_final_tilt: int,
    ) -> None:
        cov = _make_cover(hass)
        cov.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
            return_value=RestoredExtraData({"tilt": restored_tilt, "tilt_level": restored_level})
        )
        await cov.async_restore_last_state(
            State(
                "cover.venetian_21",
                "open",
                {"current_position": restored_level, "current_tilt_position": restored_tilt},
            )
        )

        async def _send(_cmd: object, **_kw: object) -> asyncio.Future[float]:
            fut: asyncio.Future[float] = loop.create_future()
            fut.set_result(1000.0)
            return fut

        cov._gateway_handler.send = AsyncMock(side_effect=_send)
        t_now = 1000.0
        with (
            patch("custom_components.myhome.cover.time.monotonic", side_effect=lambda: t_now),
            patch("custom_components.myhome.cover.asyncio.sleep", new=AsyncMock()),
        ):
            await cov.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: target_tilt})
            assert cov._is_tilting is True
            assert cov._move_confirmed is False
            assert cov._tilt_start_time is None

            # Pre-move stopped Dim 10 arrives before motor start
            cov.handle_event(OWNEvent.parse(f"*#2*21*10*10*{pre_move_level}*001*15##"))
            assert cov._is_tilting is True
            assert cov._stop_task is not None and not cov._stop_task.cancelled()
            assert cov._tilt_initial_position == expected_rebased_initial
            assert cov.current_cover_position == pre_move_level

            # Motor starts at t=1000.0 and stops 0.5 s later (25% of 2.0 s slat_time)
            cov._tilt_start_time = 1000.0
            t_now = 1000.5
            cov._cancel_stop_task()
            cov._apply_tilt_stop(1000.5)
            assert cov.current_cover_tilt_position == expected_final_tilt

    # 1. Lowered offline 50 -> 0, partial +25% pulse -> rebases to 0, lands at 25% (not 75%)
    await _run_case(
        restored_level=50,
        restored_tilt=50,
        target_tilt=75,
        pre_move_level=0,
        expected_rebased_initial=0,
        expected_final_tilt=25,
    )
    # 2. Raised offline 50 -> 80, partial -25% pulse -> rebases to 100, lands at 75% (not 25%)
    await _run_case(
        restored_level=50,
        restored_tilt=50,
        target_tilt=25,
        pre_move_level=80,
        expected_rebased_initial=100,
        expected_final_tilt=75,
    )
    # 3. Unchanged offline height 50 -> 50, partial +25% pulse -> keeps 50, lands at 75%
    await _run_case(
        restored_level=50,
        restored_tilt=50,
        target_tilt=75,
        pre_move_level=50,
        expected_rebased_initial=50,
        expected_final_tilt=75,
    )

    cov_ovf_lvl = _make_cover(hass)
    cov_ovf_lvl.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 40, "tilt_level": float("inf")})
    )
    await cov_ovf_lvl.async_restore_last_state(State("cover.venetian_21", STATE_UNAVAILABLE, {}))
    assert cov_ovf_lvl.current_cover_tilt_position == 40
    assert cov_ovf_lvl._restored_tilt_level is None

    # 3. Migrating timed -> advanced across STATE_UNAVAILABLE falls back to record["position"]
    cov_mig = _make_cover(hass)
    cov_mig.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 60, "position": 50})
    )
    await cov_mig.async_restore_last_state(State("cover.venetian_21", STATE_UNAVAILABLE, {}))
    assert cov_mig.current_cover_tilt_position == 60
    assert cov_mig._restored_tilt_level == 50

    # 4. advanced=False timed blind with Dim 10 arriving before restore uses record["position"]
    cov_timed = _make_cover(hass)
    cov_timed._advanced = False
    cov_timed._allow_auto_advanced = False
    cov_timed.handle_event(OWNEvent.parse(DIM10_STOPPED_AT_0))
    assert cov_timed._live_position_seen is True
    assert cov_timed.current_cover_position == 0
    cov_timed.async_get_last_extra_data = AsyncMock(  # type: ignore[method-assign]
        return_value=RestoredExtraData({"tilt": 65, "position": 50})
    )
    await cov_timed.async_restore_last_state(State("cover.venetian_21", STATE_UNAVAILABLE, {}))
    assert cov_timed.current_cover_tilt_position == 0
