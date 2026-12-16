"""Regression tests for PR #1082 M10, M11, and M13 nonlinear cover restore, is_closed, and pre-move stop."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import STATE_OPEN, STATE_OPENING, STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.restore_state import RestoredExtraData
from homeassistant.util import dt as dt_util

from custom_components.myhome.cover import (
    MyHOMECover,
    _motion_fingerprint,
    _MoveSuperseded,
)
from custom_components.myhome.cover_motion import CoverMotionModel, MotionPosition
from custom_components.myhome.cover_profiles import bind_cover
from tests.test_cover_nonlinear_backend import nonlinear
from tests.test_cover_profiles import plant as plant_fixture
from tests.test_cover_travel_scaling import write

plant = plant_fixture


async def _make_nonlinear_cover(
    hass,
    plant,
    *,
    slat_tilt: bool = False,
    stop_before_move: bool = False,
) -> MyHOMECover:
    """Create a cover bound to a nonlinear slat_roll profile."""
    await write(hass, plant, profile=nonlinear(reference_travel_cm=None))
    cover = MyHOMECover(
        hass,
        "Nonlinear cover",
        "Nonlinear cover",
        "11",
        "2",
        "11",
        None,
        False,
        "BTicino",
        "Standard",
        plant.gateways[0],
        travel_time=30,
        slat_tilt=slat_tilt,
        stop_before_move=stop_before_move,
    )
    cover.entity_id = plant.records[0].entity_id
    cover.hass = hass
    cover.async_write_ha_state = MagicMock()
    cover.async_schedule_update_ha_state = MagicMock()
    cover.async_on_remove = MagicMock()
    plant.covers.append(cover)
    await bind_cover(hass, cover)
    assert isinstance(cover._motion.model, CoverMotionModel)
    return cover


# ---------------------------------------------------------------------------
# M10: async_restore_last_state() restores tilt & M=0 relay-hold on nonlinear covers
# ---------------------------------------------------------------------------


async def test_nonlinear_restore_preserves_venetian_tilt_and_m0_relay_hold(hass, plant) -> None:
    """Nonlinear slat_roll covers restore Venetian tilt and M=0 relay-hold state across restart (M10)."""
    cover = await _make_nonlinear_cover(hass, plant, slat_tilt=True)
    hold_until = (dt_util.utcnow() + timedelta(seconds=45)).isoformat()
    extra = {
        "motion": {
            "height": 0.4,
            "slats": 1.0,
            "model": _motion_fingerprint(cover._motion.model),
        },
        "tilt": 65,
        "relay_hold_until": hold_until,
        "relay_hold_direction": "open",
    }
    cover.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(extra))

    # Restoring from STATE_UNAVAILABLE reads tilt + relay_hold_until from extra restore record
    await cover.async_restore_last_state(
        SimpleNamespace(state=STATE_UNAVAILABLE, attributes={})
    )
    assert cover._motion.position == MotionPosition(0.4, 1.0)
    assert cover.current_cover_position == 40
    assert cover.current_cover_tilt_position == 65
    assert cover._relay_hold_until is not None
    assert cover._relay_hold_opening is True

    # Restoring from STATE_OPENING arms relay hold and reads live attribute tilt
    cover2 = await _make_nonlinear_cover(hass, plant, slat_tilt=True)
    cover2.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData({}))
    await cover2.async_restore_last_state(
        SimpleNamespace(state=STATE_OPENING, attributes={"current_tilt_position": 80})
    )
    assert cover2.current_cover_tilt_position == 80
    assert cover2._relay_hold_until is not None
    assert cover2._relay_hold_opening is True


async def test_nonlinear_restore_respects_live_frame_during_or_before_restore(hass, plant) -> None:
    """If a real frame ran during nonlinear restore await, motion position and relay-hold are not overwritten (M10)."""
    cover = await _make_nonlinear_cover(hass, plant, slat_tilt=True)
    hold_until = (dt_util.utcnow() + timedelta(seconds=45)).isoformat()

    async def fake_extra():
        # Simulate live bus frame starting motion while restore cache is awaited
        cover._run_generation += 1
        cover._motion.prepare(True)
        cover._motion.start(100.0)
        return RestoredExtraData(
            {
                "motion": {
                    "height": 0.2,
                    "slats": 1.0,
                    "model": _motion_fingerprint(cover._motion.model),
                },
                "tilt": 30,
                "relay_hold_until": hold_until,
                "relay_hold_direction": "close",
            }
        )

    cover.async_get_last_extra_data = AsyncMock(side_effect=fake_extra)
    await cover.async_restore_last_state(
        SimpleNamespace(state=STATE_OPEN, attributes={"current_tilt_position": 30})
    )
    assert cover._motion.position is None
    assert cover._relay_hold_until is None


# ---------------------------------------------------------------------------
# M11: is_closed invariant on slat_tilt: true vs non-slat_tilt roller shutters
# ---------------------------------------------------------------------------


async def test_nonlinear_venetian_is_closed_follows_curtain_height_not_slat_phase(hass, plant) -> None:
    """Venetian blinds (slat_tilt=True) keep is_closed tied to current_cover_position == 0 (M11)."""
    cover = await _make_nonlinear_cover(hass, plant, slat_tilt=True)
    assert cover.is_closed is None

    # Stopped on the sill with partially open slat_roll phase (height=0, slats=0.25)
    cover._motion.confirm(0)
    with patch("custom_components.myhome.cover.time.monotonic", return_value=100.0):
        await cover.async_open_cover()
        cover._anchor_run(100.0)
        cover._freeze_position(100.5)  # 0.5 s / 2.0 s slat phase -> height=0.0, slats=0.25
    assert cover._motion.position == MotionPosition(0.0, 0.25)
    assert cover.current_cover_position == 0
    assert cover._attr_is_closed is True
    assert cover.is_closed is True

    # Raised curtain (height > 0) reports is_closed == False
    cover._motion.position = MotionPosition(0.25, 1.0)
    assert cover.current_cover_position == 25
    assert cover.is_closed is False

    # Restore at MotionPosition(0, 0.4) also restores _attr_is_closed == True for slat_tilt=True
    restored = await _make_nonlinear_cover(hass, plant, slat_tilt=True)
    restored.async_get_last_extra_data = AsyncMock(
        return_value=RestoredExtraData(
            {
                "motion": {
                    "height": 0.0,
                    "slats": 0.4,
                    "model": _motion_fingerprint(restored._motion.model),
                }
            }
        )
    )
    await restored.async_restore_last_state(SimpleNamespace(state=STATE_OPEN, attributes={}))
    assert restored.current_cover_position == 0
    assert restored._attr_is_closed is True
    assert restored.is_closed is True


async def test_nonlinear_roller_shutter_keeps_open_on_sill_with_open_slats(hass, plant) -> None:
    """Non-slat_tilt roller shutters keep is_closed == False at MotionPosition(0, 0.4) (M11)."""
    cover = await _make_nonlinear_cover(hass, plant, slat_tilt=False)
    cover._motion.confirm(0)
    with patch("custom_components.myhome.cover.time.monotonic", return_value=100.0):
        await cover.async_open_cover()
        cover._anchor_run(100.0)
        cover._freeze_position(100.5)  # height=0.0, slats=0.25
    assert cover._motion.position == MotionPosition(0.0, 0.25)
    assert cover.current_cover_position == 0
    assert cover._attr_is_closed is False
    assert cover.is_closed is False

    cover._motion.position = MotionPosition(0.0, 0.0)
    assert cover.is_closed is True


# ---------------------------------------------------------------------------
# M13: _async_set_profile_position() computes direction AFTER _async_stop_before_move()
# ---------------------------------------------------------------------------


async def test_profile_position_recomputes_direction_after_pre_move_stop(hass, plant) -> None:
    """When stop_before_move settles past the target, _async_set_profile_position reverses instead of kicking forward (M13)."""
    cover = await _make_nonlinear_cover(hass, plant, stop_before_move=True)
    cover._motion.position = MotionPosition(0.48, 1.0)
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 48

    sent_frames: list[str] = []

    async def fake_send(cmd):
        sent_frames.append(str(cmd))
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(200.0)
        return fut

    plant.gateways[0].send = AsyncMock(side_effect=fake_send)

    async def fake_stop_before_move():
        # While pre-move STOP is queued/settling on MH201/MH202, opening motion crosses 50% to 52%
        sent_frames.append("PRE_STOP")
        cover._attr_is_opening = False
        cover._motion.position = MotionPosition(0.52, 1.0)
        cover._motion.anchor = None

    with (
        patch.object(cover, "_stops_before_move", return_value=True),
        patch.object(cover, "_async_stop_before_move", side_effect=fake_stop_before_move),
    ):
        await cover.async_set_cover_position(position=50)
        cover._cancel_stop_task()

    # Must send CLOSE (*2*2*11##), NOT OPEN (*2*1*11##), and must not double-stop!
    assert sent_frames == ["PRE_STOP", "*2*2*11##"]


async def test_profile_position_returns_early_when_pre_move_stop_lands_on_target(hass, plant) -> None:
    """If pre-move STOP settles right on target_motion, no direction command is sent (M13)."""
    cover = await _make_nonlinear_cover(hass, plant, stop_before_move=True)
    cover._motion.position = MotionPosition(0.48, 1.0)
    cover._attr_is_opening = True

    plant.gateways[0].send = AsyncMock()

    async def settle_at_target():
        cover._attr_is_opening = False
        cover._motion.position = MotionPosition(0.50, 1.0)
        cover._motion.anchor = None

    with (
        patch.object(cover, "_stops_before_move", return_value=True),
        patch.object(cover, "_async_stop_before_move", side_effect=settle_at_target),
    ):
        await cover.async_set_cover_position(position=50)

    plant.gateways[0].send.assert_not_awaited()


async def test_profile_position_handles_superseded_and_unknown_after_pre_move_stop(hass, plant) -> None:
    """Cover _MoveSuperseded and unknown post-stop position cleanly in _async_set_profile_position (M13)."""
    cover = await _make_nonlinear_cover(hass, plant, stop_before_move=True)
    cover._motion.position = MotionPosition(0.48, 1.0)
    cover._attr_is_opening = True
    plant.gateways[0].send = AsyncMock()

    # 1. Superseded during _async_stop_before_move -> returns cleanly without moving
    with (
        patch.object(cover, "_stops_before_move", return_value=True),
        patch.object(cover, "_async_stop_before_move", side_effect=_MoveSuperseded),
    ):
        await cover.async_set_cover_position(position=50)
    plant.gateways[0].send.assert_not_awaited()
    assert cover._pending_timed_target is None

    # 2. Position becomes unknown during _async_stop_before_move -> raises cover_position_unknown
    async def clear_position():
        cover._motion.position = None
        cover._motion.anchor = None

    with (
        patch.object(cover, "_stops_before_move", return_value=True),
        patch.object(cover, "_async_stop_before_move", side_effect=clear_position),
        pytest.raises(HomeAssistantError, match="full opening"),
    ):
        await cover.async_set_cover_position(position=50)
    plant.gateways[0].send.assert_not_awaited()


async def test_nonlinear_external_stop_and_abort_align_attr_is_closed_with_motion_model(
    hass, plant
) -> None:
    """#1116-NB1: External stops and aborts align internal _attr_is_closed with _motion_is_closed()."""
    from OWNd.message import OWNAutomationEvent

    # Non-slat_tilt roller shutter resting on the sill with open ventilation slots
    shutter = await _make_nonlinear_cover(hass, plant, slat_tilt=False)
    shutter._motion.position = MotionPosition(0.0, 0.25)
    shutter._attr_current_cover_position = 0

    # 1. External bus STOP frame (*2*0*11##) while idle at height=0, slats=0.25
    shutter.handle_event(OWNAutomationEvent.parse("*2*0*11##"))
    assert shutter._attr_is_closed is False
    assert shutter.is_closed is False

    # 2. _settle_unconfirmed_stop() keeps _attr_is_closed aligned with _motion_is_closed()
    shutter._attr_is_closed = True
    shutter._settle_unconfirmed_stop()
    assert shutter._attr_is_closed is False

    # 3. _abort_motion() keeps _attr_is_closed aligned with _motion_is_closed()
    shutter._attr_is_closed = True
    shutter._abort_motion()
    assert shutter._attr_is_closed is False

    # 4. _apply_scope_interlock_stop() path (line 2358)
    shutter._attr_is_closed = True
    shutter._motion.position = MotionPosition(0.0, 0.25)
    shutter._attr_current_cover_position = 0
    shutter._apply_scope_interlock_stop(100.0)
    assert shutter._attr_is_closed is False

    # 5. Venetian blind (slat_tilt=True) at height=0, slats=0.25 stays _attr_is_closed is True
    blind = await _make_nonlinear_cover(hass, plant, slat_tilt=True)
    blind._motion.position = MotionPosition(0.0, 0.25)
    blind._attr_current_cover_position = 0
    blind.handle_event(OWNAutomationEvent.parse("*2*0*11##"))
    assert blind._attr_is_closed is True
    assert blind.is_closed is True


async def test_nonlinear_scope_end_stop_reconciliation_advances_motion_model(
    hass, plant
) -> None:
    """WHO 14-locked nonlinear cover receiving delayed *2*0*WHERE## advances self._motion and aligns is_closed."""
    from OWNd.message import OWNAutomationEvent

    from custom_components.myhome.actuator_lock import apply_actuator_lock_state

    # 1. End-to-end live bus flow on a 70 s nonlinear roller shutter (opening_roll=3, slat_time_s=12):
    #    60 s M=0 relay cutoff (>= 55 s min_elapsed, < 70 s travel -> partial run branch!)
    await write(
        hass,
        plant,
        profile=nonlinear(
            opening_time=70,
            closing_time=70,
            reference_travel_cm=None,
            geometry={"slat_time_s": 12, "opening_roll": 3, "closing_roll": 3},
        ),
    )
    shutter = MyHOMECover(
        hass,
        "Tall nonlinear shutter",
        "Tall nonlinear shutter",
        "11",
        "2",
        "11",
        None,
        False,
        "BTicino",
        "Standard",
        plant.gateways[0],
        travel_time=70,
        slat_tilt=False,
    )
    shutter.entity_id = plant.records[0].entity_id
    shutter.hass = hass
    shutter.async_write_ha_state = MagicMock()
    shutter.async_schedule_update_ha_state = MagicMock()
    shutter.async_on_remove = MagicMock()
    plant.covers.append(shutter)
    await bind_cover(hass, shutter)
    model = shutter._motion.model
    assert isinstance(model, CoverMotionModel)

    # Start closed at MotionPosition(0.0, 0.0), lock via WHO 14, emit scope OPEN (*2*1*0##) at t=100,
    # then receive delayed M=0 actuator stop (*2*0*11##) at t=160 (60 s elapsed < 70 s travel).
    shutter._motion.confirm(0)
    shutter._attr_current_cover_position = 0
    shutter._attr_is_closed = True
    apply_actuator_lock_state(shutter, True)
    assert shutter.actuator_locked is True

    with patch("custom_components.myhome.cover.time.monotonic", return_value=100.0):
        shutter.handle_event(OWNAutomationEvent.parse("*2*1*0##"))
    assert shutter.is_opening is False

    expected_open = model.advance(MotionPosition(0.0, 0.0), opening=True, motor_seconds=60.0)
    with patch("custom_components.myhome.cover.time.monotonic", return_value=160.0):
        shutter.handle_event(OWNAutomationEvent.parse("*2*0*11##"))

    # Nonlinear height ~75.6% (round(expected_open.height * 100) == 76), NOT linear round(60/70*100) == 86
    # and NOT clobbered back to 0 by _freeze_position()!
    assert shutter.actuator_locked is False
    assert shutter._motion.position == expected_open
    assert shutter.current_cover_position == round(expected_open.height * 100) == 76
    assert shutter._attr_current_cover_position == 76
    assert shutter._attr_is_closed is False
    assert shutter.is_closed is False

    # 2. Partial closing run from full open (MotionPosition(1.0, 1.0)) stopping after 60 s on the sill
    #    with ventilation slots still partially open (coordinate 70 - 60 = 10 s < slat_time_s 12 s):
    #    height == 0 (0%), slats == 10/12 > 0 -> non-slat_tilt shutter MUST report is_closed is False!
    shutter._motion.confirm(100)
    shutter._attr_current_cover_position = 100
    shutter._attr_is_closed = False
    apply_actuator_lock_state(shutter, True)
    with patch("custom_components.myhome.cover.time.monotonic", return_value=200.0):
        shutter.handle_event(OWNAutomationEvent.parse("*2*2*0##"))
    with patch("custom_components.myhome.cover.time.monotonic", return_value=260.0):
        shutter.handle_event(OWNAutomationEvent.parse("*2*0*11##"))

    assert shutter._motion.position == MotionPosition(0.0, 10.0 / 12.0)
    assert shutter.current_cover_position == 0
    assert shutter._attr_current_cover_position == 0
    assert shutter._attr_is_closed is False
    assert shutter.is_closed is False

    # 3. Same sill-with-open-slats stop on a slat_tilt=True Venetian blind keeps is_closed is True and updates tilt
    blind = MyHOMECover(
        hass,
        "Tall nonlinear blind",
        "Tall nonlinear blind",
        "11",
        "2",
        "11",
        None,
        False,
        "BTicino",
        "Standard",
        plant.gateways[0],
        travel_time=70,
        slat_tilt=True,
        slat_time=2.0,
    )
    blind.entity_id = plant.records[0].entity_id
    blind.hass = hass
    blind.async_write_ha_state = MagicMock()
    blind.async_schedule_update_ha_state = MagicMock()
    blind.async_on_remove = MagicMock()
    plant.covers.append(blind)
    await bind_cover(hass, blind)
    blind._motion.confirm(100)
    blind._attr_current_cover_position = 100
    blind._attr_current_cover_tilt_position = 100
    blind._attr_is_closed = False
    blind._reconcile_position_from_scope_end_stop(360.0, 300.0, False)
    assert blind._motion.position == MotionPosition(0.0, 10.0 / 12.0)
    assert blind.current_cover_position == 0
    assert blind._attr_is_closed is True
    assert blind.is_closed is True
    assert blind.current_cover_tilt_position == 0

    # 4. Partial run from UNKNOWN nonlinear position (_motion.position is None) stays unknown
    shutter._motion.position = None
    shutter._attr_current_cover_position = None
    shutter._attr_is_closed = False
    shutter._position_drift_bound = 2.0
    shutter._reconcile_position_from_scope_end_stop(460.0, 400.0, True)
    assert shutter._motion.position is None
    assert shutter.current_cover_position is None
    assert shutter._attr_is_closed is None
    assert shutter._position_drift_bound is None

    # 5. Full end_stop from UNKNOWN nonlinear position within END_STOP_TOLERANCE (69.7 s + 0.5 >= 70.0 s)
    #    re-anchors self._motion via confirm(end_pos) in both directions
    shutter._reconcile_position_from_scope_end_stop(569.7, 500.0, True)
    assert shutter._motion.position == MotionPosition(1.0, 1.0)
    assert shutter.current_cover_position == 100
    assert shutter._attr_is_closed is False
    assert shutter.is_closed is False
    assert shutter._position_drift_bound == 0.0

    shutter._motion.position = None
    shutter._attr_current_cover_position = None
    shutter._reconcile_position_from_scope_end_stop(669.7, 600.0, False)
    assert shutter._motion.position == MotionPosition(0.0, 0.0)
    assert shutter.current_cover_position == 0
    assert shutter._attr_is_closed is True
    assert shutter.is_closed is True

    # 6. Scope reconciliation during async_restore_last_state await bumps _run_generation so disk state never clobbers it
    restoring = await _make_nonlinear_cover(hass, plant, slat_tilt=False)

    async def restore_during_scope_reconcile():
        restoring._reconcile_position_from_scope_end_stop(130.0, 100.0, True)
        return RestoredExtraData(
            {
                "motion": {
                    "height": 0.0,
                    "slats": 0.0,
                    "model": _motion_fingerprint(restoring._motion.model),
                }
            }
        )

    restoring.async_get_last_extra_data = AsyncMock(side_effect=restore_during_scope_reconcile)
    await restoring.async_restore_last_state(SimpleNamespace(state=STATE_OPEN, attributes={}))
    assert restoring._motion.position == MotionPosition(1.0, 1.0)
    assert restoring.current_cover_position == 100
    assert restoring.is_closed is False
