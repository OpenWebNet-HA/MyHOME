"""Comprehensive tests for HA 2026.12 opt-in slat tilt geometry, homing, semantic state, and scope fan-out."""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.cover import (
    ATTR_CURRENT_TILT_POSITION,
)
from homeassistant.components.cover import (
    DOMAIN as PLATFORM,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from OWNd.message import OWNEvent, OWNMessage

from custom_components.myhome.const import (
    CONF_CLOSED_TILT_POSITIONS,
    CONF_OPEN_TILT_POSITION,
    CONF_PLATFORMS,
    CONF_SLAT_TILT,
    CONF_SLAT_TIME,
    CONF_TILT_END_ANGLE,
    CONF_TILT_START_ANGLE,
    CONF_WHERE,
    DOMAIN,
)
from custom_components.myhome.cover import (
    CoverFamily,
    CoverScope,
    MyHOMECover,
    MyHOMEScopeCover,
    async_setup_entry,
)
from custom_components.myhome.cover_motion import (
    DEFAULT_TILT_GEOMETRY,
    PRE_MOVE_STOP_SETTLE_DELAY,
    TiltGeometry,
    close_tilt_target,
    resolve_tilt_geometry,
    tilt_semantic_opening,
    validate_slat_pulse_budget,
)
from tests.conftest import attach_runtime


def _make_gateway() -> MagicMock:
    gw = MagicMock()
    gw.mac = "00:03:50:aa:bb:cc"
    gw.log_id = "[gw]"
    gw.model = "F454"
    gw.emits_cover_pre_move_stop = True
    gw.is_connected = True
    gw.send = AsyncMock(return_value=None)
    gw.send_status_request = AsyncMock(return_value=None)
    gw._terminate_sender = False
    gw.config_entry = None
    return gw


def _wire_instant_futures(
    gateway: MagicMock,
    *,
    fail_frames: set[str] | None = None,
    echo_to: list[MyHOMECover] | None = None,
) -> list[str]:
    """Have gateway.send resolve immediately with a monotonic timestamp future and record frames."""
    sent: list[str] = []

    async def _send(cmd, **_kwargs):
        frame = str(cmd)
        sent.append(frame)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        if fail_frames and frame in fail_frames:
            fut.set_exception(OSError("bus delivery failed"))
        else:
            fut.set_result(time.monotonic())
            if echo_to and (frame.startswith("*2*1*") or frame.startswith("*2*2*")):
                event = OWNEvent.parse(frame)
                target_where = frame.split("*")[3].removesuffix("##")

                def _deliver(ev=event, tw=target_where) -> None:
                    for entity in echo_to:
                        if entity._full_where == tw or (
                            entity._tilt_follows is not None
                            and entity._tilt_follows._full_where == tw
                        ):
                            entity.handle_event(ev)

                loop.call_soon(_deliver)
        return fut

    gateway.send.side_effect = _send
    return sent


def _make_blind(
    gateway: MagicMock,
    where: str = "31",
    *,
    interface: str | None = None,
    scope: CoverScope | None = None,
    advanced: bool = False,
    slat_tilt: bool = True,
    slat_time: float = 2.0,
    min_motor_pulse: float = 0.4,
    travel_time: int = 20,
    open_tilt_position: int | None = None,
    closed_tilt_positions: list[int] | None = None,
    tilt_start_angle: int | None = None,
    tilt_end_angle: int | None = None,
    calibration: dict | None = None,
) -> MyHOMECover:
    cls: type[MyHOMECover] = MyHOMEScopeCover if scope is not None else MyHOMECover
    extra: dict = {"scope": scope} if scope is not None else {}
    dev_id = f"2-{where}#4#{interface}" if interface else f"2-{where}"
    cover = cls(
        hass=None,
        name=f"Blind {where}",
        entity_name=None,
        device_id=dev_id,
        who="2",
        where=where,
        interface=interface,
        advanced=advanced,
        manufacturer="BTicino",
        model="F401" if advanced else "F411/2",
        gateway=gateway,
        travel_time=travel_time,
        slat_tilt=slat_tilt,
        slat_time=slat_time,
        min_motor_pulse=min_motor_pulse,
        calibration=calibration,
        open_tilt_position=open_tilt_position,
        closed_tilt_positions=closed_tilt_positions,
        tilt_start_angle=tilt_start_angle,
        tilt_end_angle=tilt_end_angle,
        **extra,
    )
    cover.entity_id = f"cover.blind_{where}_{interface or 'local'}"
    return cover


# ============================================================================
# Pure cover_motion.py geometry helpers
# ============================================================================


class TestPureTiltGeometryHelpers:
    """Direct unit tests for resolve_tilt_geometry, validate_slat_pulse_budget, semantic state, and close target."""

    def test_resolve_tilt_geometry_valid_forms(self) -> None:
        assert resolve_tilt_geometry() == DEFAULT_TILT_GEOMETRY

        g180 = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
        assert g180 == TiltGeometry(
            open_position=50,
            closed_positions=(0, 100),
            start_angle=-90,
            end_angle=90,
            raw_open_position=None,
            raw_closed_positions=None,
        )

        g_pos = resolve_tilt_geometry(open_tilt_position=50, closed_tilt_positions=[100, 0])
        assert g_pos.open_position == 50
        assert g_pos.closed_positions == (0, 100)
        assert g_pos.raw_open_position == 50
        assert g_pos.raw_closed_positions == (0, 100)

        g_pergola = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=60)
        assert g_pergola.open_position == 60
        assert g_pergola.closed_positions == (0,)

        g_rev = resolve_tilt_geometry(tilt_start_angle=0, tilt_end_angle=90)
        assert g_rev.open_position == 0
        assert g_rev.closed_positions == (100,)

        g_open0 = resolve_tilt_geometry(open_tilt_position=0)
        assert g_open0.open_position == 0
        assert g_open0.closed_positions == (100,)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"tilt_start_angle": -90},
            {"tilt_end_angle": 90},
            {"tilt_start_angle": True, "tilt_end_angle": 90},
            {"tilt_start_angle": -90, "tilt_end_angle": 45.5},
            {"tilt_start_angle": -91, "tilt_end_angle": 90},
            {"tilt_start_angle": -90, "tilt_end_angle": 91},
            {"tilt_start_angle": 0, "tilt_end_angle": 0},
            {"open_tilt_position": True},
            {"open_tilt_position": -1},
            {"open_tilt_position": 101},
            {"closed_tilt_positions": "0"},
            {"closed_tilt_positions": b"0"},
            {"closed_tilt_positions": 0},
            {"closed_tilt_positions": []},
            {"closed_tilt_positions": [50]},
            {"closed_tilt_positions": [True]},
            {"closed_tilt_positions": [100]},
            {"tilt_start_angle": -90, "tilt_end_angle": 90, "open_tilt_position": 100},
        ],
    )
    def test_resolve_tilt_geometry_rejects_invalid(self, kwargs: dict) -> None:
        with pytest.raises(ValueError):
            resolve_tilt_geometry(**kwargs)

    def test_validate_slat_pulse_budget_boundaries(self) -> None:
        g180 = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
        validate_slat_pulse_budget(0.5, 0.5, DEFAULT_TILT_GEOMETRY)
        validate_slat_pulse_budget(0.8, 0.4, g180)
        validate_slat_pulse_budget(0.5, 0.0, g180)
        with pytest.raises(ValueError, match="below min_motor_pulse"):
            validate_slat_pulse_budget(0.5, 0.6, DEFAULT_TILT_GEOMETRY)
        with pytest.raises(ValueError, match="below min_motor_pulse"):
            validate_slat_pulse_budget(0.6, 0.4, g180)

    def test_tilt_semantic_opening_and_close_tilt_target(self) -> None:
        g90 = DEFAULT_TILT_GEOMETRY
        g180 = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
        g_rev = resolve_tilt_geometry(tilt_start_angle=0, tilt_end_angle=90)
        g_asym = resolve_tilt_geometry(open_tilt_position=30, closed_tilt_positions=[0, 100])

        assert tilt_semantic_opening(0, 100, g90) is True
        assert tilt_semantic_opening(100, 0, g90) is False
        assert tilt_semantic_opening(20, 60, g90) is True
        assert tilt_semantic_opening(60, 20, g90) is False

        assert tilt_semantic_opening(0, 50, g180) is True
        assert tilt_semantic_opening(100, 50, g180) is True
        assert tilt_semantic_opening(50, 0, g180) is False
        assert tilt_semantic_opening(50, 100, g180) is False
        assert tilt_semantic_opening(70, 100, g180) is False
        assert tilt_semantic_opening(10, 40, g180) is True
        assert tilt_semantic_opening(30, 90, g180) is False
        assert tilt_semantic_opening(90, 60, g180) is True
        assert tilt_semantic_opening(None, 0, g180) is False
        assert tilt_semantic_opening(None, 100, g180) is False
        assert tilt_semantic_opening(None, 60, g180) is False  # effective_start = 40, |60-50|==|40-50|

        assert tilt_semantic_opening(100, 0, g_rev) is True
        assert tilt_semantic_opening(0, 100, g_rev) is False
        assert tilt_semantic_opening(90, 0, g_asym) is False

        assert close_tilt_target(50, g90) == 0
        assert close_tilt_target(50, g_rev) == 100
        assert close_tilt_target(None, g180) == 0
        assert close_tilt_target(0, g180) == 0
        assert close_tilt_target(30, g180) == 0
        assert close_tilt_target(50, g180) == 0
        assert close_tilt_target(51, g180) == 100
        assert close_tilt_target(100, g180) == 100


# ============================================================================
# MyHOMECover properties, build(ctx), semantic moving state, toggle & kinematics
# ============================================================================


class TestMyHOMECoverTiltGeometryRuntime:
    """Verify entity properties, setup forwarding, semantic motion, toggle, WHO=14, and physical kinematics."""

    def test_constructor_requires_slat_tilt_for_geometry(self) -> None:
        gw = _make_gateway()
        with pytest.raises(ValueError, match="tilt geometry requires slat_tilt"):
            _make_blind(gw, slat_tilt=False, tilt_start_angle=-90, tilt_end_angle=90)

    def test_unconfigured_blind_exposes_none_properties(self) -> None:
        gw = _make_gateway()
        blind = _make_blind(gw)
        assert blind.open_tilt_position is None
        assert blind.closed_tilt_positions is None
        assert blind.tilt_start_angle is None
        assert blind.tilt_end_angle is None

    @pytest.mark.asyncio
    async def test_setup_entry_forwards_tilt_geometry_and_never_duplicates_extra_attrs(
        self, hass: HomeAssistant
    ) -> None:
        gw = _make_gateway()
        hass.data = {
            DOMAIN: {
                gw.mac: {
                    "entity": gw,
                    CONF_PLATFORMS: {
                        PLATFORM: {
                            "31": {
                                CONF_WHERE: "31",
                                CONF_NAME: "BSO 31",
                                CONF_SLAT_TILT: True,
                                CONF_SLAT_TIME: 2.0,
                                CONF_OPEN_TILT_POSITION: 50,
                                CONF_CLOSED_TILT_POSITIONS: [0, 100],
                                CONF_TILT_START_ANGLE: -90,
                                CONF_TILT_END_ANGLE: 90,
                            },
                        }
                    },
                }
            }
        }
        entry = MagicMock()
        entry.data = {"mac": gw.mac}
        entry.options = {}
        entry.entry_id = "entry_tilt_geom"
        added: list[MyHOMECover] = []
        with (
            patch("homeassistant.helpers.entity_registry.async_entries_for_config_entry", return_value=[]),
            patch("homeassistant.helpers.entity_registry.async_get", return_value=MagicMock()),
        ):
            attach_runtime(hass, entry)
            await async_setup_entry(hass, entry, added.extend)

        assert len(added) == 1
        blind = added[0]
        assert blind.open_tilt_position == 50
        assert blind.closed_tilt_positions == [0, 100]
        assert blind.tilt_start_angle == -90
        assert blind.tilt_end_angle == 90
        extra = blind.extra_state_attributes
        for key in (
            CONF_OPEN_TILT_POSITION,
            CONF_CLOSED_TILT_POSITIONS,
            CONF_TILT_START_ANGLE,
            CONF_TILT_END_ANGLE,
        ):
            assert key not in extra

        # Under HA 2026.12+, capability_attributes exposes the 4 tilt attributes automatically.
        cap_attrs = getattr(blind, "capability_attributes", None) or {}
        if "open_tilt_position" in cap_attrs:
            assert cap_attrs["open_tilt_position"] == 50
            assert cap_attrs["closed_tilt_positions"] == [0, 100]
            assert cap_attrs["tilt_start_angle"] == -90
            assert cap_attrs["tilt_end_angle"] == 90

    @pytest.mark.asyncio
    async def test_180_open_close_toggle_and_semantic_moving_state(self) -> None:
        gw = _make_gateway()
        sent = _wire_instant_futures(gw)
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)
        blind._attr_current_cover_position = blind._start_position = 0

        # Open from 100 -> 50: physical DOWN (*2*2*), semantic is_opening=True across echo & Dim 10
        blind._attr_current_cover_tilt_position = 100
        with patch("asyncio.sleep", new=AsyncMock()):
            await blind.async_open_cover_tilt()
            assert sent[-1] == "*2*2*31##"
            assert blind._tilt_direction == "close"
            assert blind.is_opening is True
            assert blind.is_closing is False
            # Bus echo preserves semantic is_opening=True
            blind.handle_event(OWNEvent.parse("*2*2*31##"))
            assert blind.is_opening is True
            assert blind.is_closing is False
            # Second moving frame (past echo window) hits handle_event is_closing branch -> stays is_opening
            blind.handle_event(OWNEvent.parse("*2*2*31##"))
            assert blind.is_opening is True
            assert blind.is_closing is False
            # extra_restore_state_data has no motion_direction/motion_started_at while tilting
            restore_dict = blind.extra_restore_state_data.as_dict()
            assert "motion_direction" not in restore_dict
            assert "motion_started_at" not in restore_dict
            await blind._stop_task
        assert blind.current_cover_tilt_position == 50
        assert blind.is_opening is False
        assert blind.is_closing is False

        # Close from 70 -> 100: physical UP (*2*1*), semantic is_closing=True across echo & moving event
        sent.clear()
        blind._attr_current_cover_tilt_position = 70
        with patch("asyncio.sleep", new=AsyncMock()):
            await blind.async_close_cover_tilt()
            assert sent[-1] == "*2*1*31##"
            assert blind._tilt_direction == "open"
            assert blind.is_closing is True
            assert blind.is_opening is False
            blind.handle_event(OWNEvent.parse("*2*1*31##"))
            assert blind.is_closing is True
            assert blind.is_opening is False
            blind.handle_event(OWNEvent.parse("*2*1*31##"))
            assert blind.is_closing is True
            assert blind.is_opening is False
            restore_dict = blind.extra_restore_state_data.as_dict()
            assert "motion_direction" not in restore_dict
            assert "motion_started_at" not in restore_dict
            await blind._stop_task
        assert blind.current_cover_tilt_position == 100

        # Close from 30 -> 0 (DOWN), from 50 -> 0 (DOWN), from 0/100 -> no-op, from None -> 0
        sent = _wire_instant_futures(gw, echo_to=[blind])
        for start, expected_frame, expected_end in (
            (30, "*2*2*31##", 0),
            (50, "*2*2*31##", 0),
            (None, "*2*2*31##", 0),
        ):
            sent.clear()
            blind._attr_current_cover_tilt_position = start
            with patch("asyncio.sleep", new=AsyncMock()):
                await blind.async_close_cover_tilt()
                assert sent[0] == expected_frame
                assert blind.is_closing is True
                await blind._stop_task
            assert blind.current_cover_tilt_position == expected_end

        for already_closed in (0, 100):
            sent.clear()
            blind._attr_current_cover_tilt_position = already_closed
            await blind.async_close_cover_tilt()
            assert sent == []

        # async_toggle_tilt parity across HA 2026.8-2026.12+: opens from 0 AND 100, closes from 50/70/None
        for start, expected_end in ((0, 50), (100, 50), (50, 0), (70, 100), (None, 0)):
            blind._attr_current_cover_tilt_position = start
            with patch("asyncio.sleep", new=AsyncMock()):
                await blind.async_toggle_tilt()
                await blind._stop_task
            assert blind.current_cover_tilt_position == expected_end

    @pytest.mark.asyncio
    async def test_mid_pulse_same_direction_retarget_flips_semantic_state(self) -> None:
        gw = _make_gateway()
        sent = _wire_instant_futures(gw)
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)
        blind._attr_current_cover_tilt_position = 10

        sleep_hold = asyncio.Event()

        async def _hold_sleep(_delay: float) -> None:
            await sleep_hold.wait()

        with patch("asyncio.sleep", side_effect=_hold_sleep):
            await blind.async_set_cover_tilt_position(tilt_position=40)
            blind.handle_event(OWNEvent.parse("*2*1*31##"))
            assert blind.is_opening is True
            assert blind.is_closing is False
            assert len(sent) == 1

            # Retarget 10 -> 40 to 90 while still moving physically UP: flips semantic opening -> closing
            await blind.async_set_cover_tilt_position(tilt_position=90)
            assert len(sent) == 1  # zero extra frames
            assert blind._tilt_direction == "open"
            assert blind.is_opening is False
            assert blind.is_closing is True

            sleep_hold.set()
            await blind._stop_task
        assert blind.current_cover_tilt_position == 90

    @pytest.mark.asyncio
    async def test_queued_stop_race_on_close_cover_tilt_chooses_post_stop_nearest_end(self) -> None:
        """close_cover_tilt waits for a queued stop write before choosing 0 vs 100."""
        gw = _make_gateway()
        loop = asyncio.get_running_loop()
        stop_fut: asyncio.Future[float] = loop.create_future()
        sent: list[str] = []

        async def _send(cmd, **_kwargs):
            frame = str(cmd)
            sent.append(frame)
            if frame == "*2*0*31##" and not stop_fut.done():
                return stop_fut
            fut = loop.create_future()
            fut.set_result(time.monotonic())
            return fut

        gw.send.side_effect = _send
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)
        blind._attr_current_cover_tilt_position = 20

        # Simulate pulse 20 -> 80 whose stop is queued (not yet written) at t+1.2 s (= 80%)
        t0 = time.monotonic()
        blind._is_tilting = True
        blind._tilt_initial_position = 20
        blind._tilt_target_position = 80
        blind._tilt_direction = "open"
        blind._tilt_start_time = t0
        await blind.async_stop_cover(at=t0 + 1.2)
        assert blind._pulse_stop_written is stop_fut

        # Before stop_fut resolves, tilt looks like 20 (or interpolated); close_cover_tilt waits for stop_fut
        orig_sleep = asyncio.sleep
        with patch("asyncio.sleep", new=AsyncMock()):
            close_task = asyncio.create_task(blind.async_close_cover_tilt())
            await orig_sleep(0)
            # Now stop write finishes at t0 + 1.2 -> settles blind at 80%
            stop_fut.set_result(t0 + 1.2)
            await close_task
            await blind._stop_task
        # Because post-stop tilt is 80 > 50, close_cover_tilt chose 100 (*2*1*31##), NOT 0!
        assert blind.current_cover_tilt_position == 100
        assert "*2*1*31##" in sent

    @pytest.mark.asyncio
    async def test_reversed_90_and_pergola_geometries(self) -> None:
        gw = _make_gateway()
        _wire_instant_futures(gw)

        # Reversed 90 deg (0, 90): open=0, closed=(100,)
        rev = _make_blind(gw, where="32", tilt_start_angle=0, tilt_end_angle=90)
        pergola = _make_blind(gw, where="33", tilt_start_angle=-90, tilt_end_angle=60)
        _wire_instant_futures(gw, echo_to=[rev, pergola])
        assert rev.tilt_start_angle == 0
        assert rev.tilt_end_angle == 90
        rev._attr_current_cover_tilt_position = 100
        with patch("asyncio.sleep", new=AsyncMock()):
            await rev.async_toggle_tilt()
            assert rev.is_opening is True
            assert rev._tilt_direction == "close"
            await rev._stop_task
        assert rev.current_cover_tilt_position == 0

        with patch("asyncio.sleep", new=AsyncMock()):
            await rev.async_toggle_tilt()
            assert rev.is_closing is True
            assert rev._tilt_direction == "open"
            await rev._stop_task
        assert rev.current_cover_tilt_position == 100

        # Pergola (-90, 60): open=60, closed=(0,)
        pergola._attr_current_cover_tilt_position = 0
        with patch("asyncio.sleep", new=AsyncMock()):
            await pergola.async_toggle_tilt()
            await pergola._stop_task
        assert pergola.current_cover_tilt_position == 60
        with patch("asyncio.sleep", new=AsyncMock()):
            await pergola.async_toggle_tilt()
            await pergola._stop_task
        assert pergola.current_cover_tilt_position == 0

    @pytest.mark.asyncio
    async def test_who14_actuator_lock_self_heal_preserved_on_180_blind(self) -> None:
        gw = _make_gateway()
        _wire_instant_futures(gw)
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)
        blind.handle_actuator_lock(True)
        blind._attr_current_cover_tilt_position = 100

        sleep_hold = asyncio.Event()

        async def _hold(_delay: float) -> None:
            await sleep_hold.wait()

        with patch("asyncio.sleep", side_effect=_hold):
            await blind.async_open_cover_tilt()
            # Locked actuator must withhold optimistic is_opening/is_closing
            assert blind.is_opening is False
            assert blind.is_closing is False
            # Same-direction retarget while still locked must also withhold optimistic state
            await blind.async_set_cover_tilt_position(tilt_position=40)
            assert blind.is_opening is False
            assert blind.is_closing is False
            # Echo clears lock and applies semantic is_opening=True
            blind.handle_event(OWNEvent.parse("*2*2*31##"))
            assert blind.actuator_locked is False
            assert blind.is_opening is True
            assert blind.is_closing is False
            sleep_hold.set()
            await blind._stop_task
        assert blind.current_cover_tilt_position == 40

        # Also verify unknown-tilt Step 1 while locked withholds moving state until echo clears lock
        blind.handle_actuator_lock(True)
        blind._attr_current_cover_tilt_position = None
        sleep_hold.clear()
        with patch("asyncio.sleep", side_effect=_hold):
            await blind.async_open_cover_tilt()
            assert blind.is_opening is False
            assert blind.is_closing is False
            blind.handle_event(OWNEvent.parse("*2*2*31##"))
            assert blind.actuator_locked is False
            assert blind.is_closing is True
            assert blind.is_opening is False
            sleep_hold.set()
            await blind._async_wait_pulse_end()
        assert blind.current_cover_tilt_position == 50

    def test_physical_curtain_kinematics_invariant_on_180_blind(self) -> None:
        """Curtain lead_time, overshoot carry, Dim 10 pulse claim, end-stop settle, and restore stay physical."""
        gw = _make_gateway()
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90, travel_time=20, slat_time=2.0)
        blind._attr_current_cover_position = blind._start_position = 50
        blind._attr_current_cover_tilt_position = 50

        # Venetian lead_time_for: 50% of 2.0 s = 1.0 s both up and down
        assert blind._strategy.lead_time_for(True, entity=blind) == pytest.approx(1.0)
        assert blind._strategy.lead_time_for(False, entity=blind) == pytest.approx(1.0)

        # Overshoot carry: starting at tilt=50 going UP for 2.8 s -> 1.0 s slat + 1.8 s curtain
        t0 = time.monotonic()
        blind._tilt_direction = "open"
        blind._tilt_initial_position = 50
        blind._tilt_start_time = t0
        assert blind._interpolated_tilt(t0 + 1.0) == 100
        blind._carry_overshoot_into_curtain(t0 + 2.8)
        assert blind.current_cover_position > 50

        # End-of-run settle pins slats at physical 100 (up) / 0 (down)
        blind._finish_end_of_run_settle(opening=True)
        assert blind.current_cover_tilt_position == 100
        blind._finish_end_of_run_settle(opening=False)
        assert blind.current_cover_tilt_position == 0

        # _level_change_is_own_pulse matches physical _pulse_ended_direction
        now = time.monotonic()
        blind._pulse_ended_at = now
        blind._pulse_ended_direction = "close"
        assert blind._level_change_is_own_pulse(now + 0.1, 50, 49) is True
        assert blind._level_change_is_own_pulse(now + 0.1, 50, 51) is False

        # _restore_tilt_from_state restores numeric tilt cleanly
        blind._attr_current_cover_tilt_position = None
        blind._ran_since_start = False
        last_state = SimpleNamespace(attributes={ATTR_CURRENT_TILT_POSITION: 50}, state="open")
        blind._restore_tilt_from_state(last_state, {}, saved_unavailable=False)
        assert blind.current_cover_tilt_position == 50


# ============================================================================
# Two-step unknown-tilt homing and complete cancellation surface
# ============================================================================


class TestTwoStepUnknownTiltHoming:
    """Verify two-step home-then-open on mid-open blinds and every cancellation/interruption path."""

    @pytest.mark.asyncio
    async def test_set_tilt_position_unknown_still_raises_while_open_tilt_runs_two_steps(self) -> None:
        gw = _make_gateway()
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)
        sent = _wire_instant_futures(gw, echo_to=[blind])
        assert blind.current_cover_tilt_position is None

        # Direct set_cover_tilt_position(50) while unhomed still raises ServiceValidationError
        with pytest.raises(ServiceValidationError) as err:
            await blind.async_set_cover_tilt_position(tilt_position=50)
        assert err.value.translation_key == "cover_tilt_position_unknown"
        assert sent == []

        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)

        with patch("asyncio.sleep", side_effect=_record_sleep):
            await blind.async_open_cover_tilt()
            assert blind._is_tilting is True
            assert blind.is_closing is True  # Step 1 homes to 0
            await blind._async_wait_pulse_end()

        assert sent == ["*2*2*31##", "*2*0*31##", "*2*1*31##", "*2*0*31##"]
        assert PRE_MOVE_STOP_SETTLE_DELAY in sleeps
        assert blind.current_cover_tilt_position == 50
        assert blind.is_opening is False
        assert blind.is_closing is False
        assert blind._tilt_followup_task is None

    @pytest.mark.asyncio
    async def test_step1_own_stop_and_dim10_do_not_cancel_step2(self) -> None:
        # 1. Timed cover: Step 1's own relayed *2*0*31## during 0.6 s settle does NOT cancel Step 2
        gw = _make_gateway()
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)
        sent = _wire_instant_futures(gw, echo_to=[blind])
        settle_entered = asyncio.Event()
        release_settle = asyncio.Event()

        async def _sleep(delay: float) -> None:
            if delay == PRE_MOVE_STOP_SETTLE_DELAY:
                settle_entered.set()
                await release_settle.wait()

        with patch("asyncio.sleep", side_effect=_sleep):
            await blind.async_open_cover_tilt()
            await settle_entered.wait()
            # Relayed plain stop and paired command-translation stop of Step 1 arrive during settle
            blind.handle_event(OWNEvent.parse("*2*0*31##"))
            assert blind._tilt_followup_task is not None
            release_settle.set()
            await blind._async_wait_pulse_end()
        assert sent == ["*2*2*31##", "*2*0*31##", "*2*1*31##", "*2*0*31##"]
        assert blind.current_cover_tilt_position == 50

        # 2. Advanced F401/K4672M2S cover: Step 1's own stopped Dim 10 frame (50 -> 49) does NOT cancel Step 2
        gw2 = _make_gateway()
        adv = _make_blind(gw2, where="32", advanced=True, tilt_start_angle=-90, tilt_end_angle=90)
        sent2 = _wire_instant_futures(gw2, echo_to=[adv])
        adv._attr_current_cover_position = 50
        settle_entered.clear()
        release_settle.clear()

        with patch("asyncio.sleep", side_effect=_sleep):
            await adv.async_open_cover_tilt()
            await settle_entered.wait()
            # Own stopped Dim 10 (downward 50 -> 49 matching Step 1 direction="close")
            adv.handle_event(OWNMessage.parse("*#2*32*10*10*49*001*0##"))
            assert adv._tilt_followup_task is not None
            release_settle.set()
            await adv._async_wait_pulse_end()
        assert sent2 == ["*2*2*32##", "*2*0*32##", "*2*1*32##", "*2*0*32##"]
        assert adv.current_cover_tilt_position == 50

    @pytest.mark.asyncio
    async def test_mid_step1_open_deduplicates_and_close_cancels_step2(self) -> None:
        gw = _make_gateway()
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)
        sent = _wire_instant_futures(gw, echo_to=[blind])
        orig_sleep = asyncio.sleep
        hold = asyncio.Event()

        async def _sleep(delay: float) -> None:
            if delay > 0 and delay != PRE_MOVE_STOP_SETTLE_DELAY:
                await hold.wait()

        # Second open_cover_tilt mid-Step-1 deduplicates and keeps Step 2
        with patch("asyncio.sleep", side_effect=_sleep):
            await blind.async_open_cover_tilt()
            await orig_sleep(0)
            await blind.async_open_cover_tilt()
            assert sent == ["*2*2*31##"]
            hold.set()
            await blind._async_wait_pulse_end()
        assert sent == ["*2*2*31##", "*2*0*31##", "*2*1*31##", "*2*0*31##"]
        assert blind.current_cover_tilt_position == 50

        # close_cover_tilt mid-Step-1 retargets to 0 and drops Step 2
        sent.clear()
        blind._attr_current_cover_tilt_position = None
        hold.clear()
        with patch("asyncio.sleep", side_effect=_sleep):
            await blind.async_open_cover_tilt()
            await orig_sleep(0)
            await blind.async_close_cover_tilt()
            hold.set()
            await blind._async_wait_pulse_end()
        assert sent == ["*2*2*31##", "*2*0*31##"]
        assert blind.current_cover_tilt_position == 0

    @pytest.mark.asyncio
    async def test_user_stop_while_step1_auto_stop_send_is_suspended_cancels_step2(self) -> None:
        """Atomic _in_tilt_auto_stop consumption ensures a concurrent user stop never spawns Step 2."""
        gw = _make_gateway()
        loop = asyncio.get_running_loop()
        sent: list[str] = []
        stop_entered = asyncio.Event()
        release_stop = asyncio.Event()
        first_stop = True

        async def _send(cmd, **_kwargs):
            nonlocal first_stop
            frame = str(cmd)
            sent.append(frame)
            if frame == "*2*0*31##" and first_stop:
                first_stop = False
                stop_entered.set()
                await release_stop.wait()
            fut = loop.create_future()
            fut.set_result(time.monotonic())
            return fut

        gw.send.side_effect = _send
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)

        with patch("asyncio.sleep", new=AsyncMock()):
            await blind.async_open_cover_tilt()
            await stop_entered.wait()
            # Step 1 auto-stop already consumed _in_tilt_auto_stop -> user stop bumps seq!
            assert blind._in_tilt_auto_stop is False
            await blind.async_stop_cover_tilt()
            release_stop.set()
            await blind._async_wait_pulse_end()

        assert blind._tilt_followup_task is None
        assert "*2*1*31##" not in sent

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "interruption",
        [
            "user_stop",
            "lock",
            "ext_open",
            "ext_close",
            "dim11",
            "dim10_down",
            "dim10_up",
            "translation_stop",
            "remove",
            "manual_timing",
            "scope_interlock",
            "curtain_open",
        ],
    )
    async def test_settle_gap_interruptions_cancel_step2(self, interruption: str) -> None:
        gw = _make_gateway()
        advanced = interruption in ("dim11", "dim10_down", "dim10_up")
        blind = _make_blind(
            gw,
            advanced=advanced,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        sent = _wire_instant_futures(gw, echo_to=[blind])
        if advanced:
            blind._attr_current_cover_position = 50

        settle_entered = asyncio.Event()
        release_settle = asyncio.Event()

        async def _sleep(delay: float) -> None:
            if delay == PRE_MOVE_STOP_SETTLE_DELAY:
                settle_entered.set()
                await release_settle.wait()

        with patch("asyncio.sleep", side_effect=_sleep):
            await blind.async_open_cover_tilt()
            await settle_entered.wait()
            assert blind._tilt_followup_task is not None

            if interruption == "user_stop":
                await blind.async_stop_cover_tilt()
            elif interruption == "lock":
                blind.handle_actuator_lock(True)
            elif interruption == "ext_open":
                blind.handle_event(OWNEvent.parse("*2*1*31##"))
            elif interruption == "ext_close":
                blind.handle_event(OWNEvent.parse("*2*2*31##"))
            elif interruption == "dim11":
                blind._clear_pulse_end()  # even if Dim 10 already cleared _pulse_ended_at
                blind.handle_event(OWNMessage.parse("*#2*31*#11#001*70##"))
            elif interruption == "dim10_down":
                blind._clear_pulse_end()
                blind.handle_event(OWNMessage.parse("*#2*31*10*10*30*001*0##"))
            elif interruption == "dim10_up":
                blind._clear_pulse_end()
                blind.handle_event(OWNMessage.parse("*#2*31*10*10*80*001*0##"))
            elif interruption == "translation_stop":
                blind._clear_stop_pair()  # non-pair keypad translation stop
                msg = MagicMock()
                msg.is_translation = True
                msg.effective_what = 0
                msg.is_opening = False
                msg.is_closing = False
                msg.where = "31"
                msg.interface = None
                msg.current_position = None
                msg._what = 0
                blind.handle_event(msg)
            elif interruption == "remove":
                await blind.async_will_remove_from_hass()
            elif interruption == "manual_timing":
                assert blind.begin_manual_timing("owner") is True
            elif interruption == "scope_interlock":
                blind._apply_scope_interlock_stop(time.monotonic())
            elif interruption == "curtain_open":
                await blind.async_open_cover()
                blind._cancel_stop_task()

            release_settle.set()
            await blind._async_wait_pulse_end()

        assert blind._tilt_followup_task is None
        if interruption != "curtain_open":
            assert "*2*1*31##" not in sent

    @pytest.mark.asyncio
    async def test_step1_delivery_failure_and_sub_min_pulse_precheck_and_followup_guards(
        self, caplog
    ) -> None:
        # 1. Step 1 direction delivery failure aborts without Step 2
        gw = _make_gateway()
        sent = _wire_instant_futures(gw, fail_frames={"*2*2*31##"})
        blind = _make_blind(gw, tilt_start_angle=-90, tilt_end_angle=90)
        with pytest.raises(HomeAssistantError):
            await blind.async_open_cover_tilt()
        assert blind._tilt_followup_task is None
        assert sent == ["*2*2*31##"]

        # 2. Legacy misconfigured blind whose Step 2 < min_motor_pulse skips cleanly with DEBUG log
        gw2 = _make_gateway()
        sent2 = _wire_instant_futures(gw2)
        legacy = _make_blind(
            gw2,
            slat_time=0.6,
            min_motor_pulse=0.4,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        with caplog.at_level(logging.DEBUG, logger="custom_components.myhome"):
            await legacy.async_open_cover_tilt()
        assert sent2 == []
        assert any("Skipping two-step unknown-tilt open" in rec.message for rec in caplog.records)

        # 3. _run_followup pre-sleep guard abort (current_cover_tilt_position != home_end)
        gw3 = _make_gateway()
        sent3 = _wire_instant_futures(gw3)
        blind3 = _make_blind(gw3, tilt_start_angle=-90, tilt_end_angle=90)
        blind3._attr_current_cover_tilt_position = 40  # does not match expected_tilt=0
        blind3._schedule_tilt_followup(50, 0, blind3._tilt_request_seq)
        await blind3._async_wait_pulse_end()
        assert sent3 == []

        # 4. _run_followup post-sleep guard abort (becomes calibrating while sleeping)
        blind3._attr_current_cover_tilt_position = 0

        async def _sleep_and_calibrate(_delay: float) -> None:
            blind3._calibrating = True

        with patch("asyncio.sleep", side_effect=_sleep_and_calibrate):
            blind3._schedule_tilt_followup(50, 0, blind3._tilt_request_seq)
            await blind3._async_wait_pulse_end()
        assert sent3 == []
        blind3._calibrating = False

        # 5. _run_followup catches HomeAssistantError from Step 2 cleanly
        blind3._attr_current_cover_tilt_position = 0
        gw3.send.side_effect = HomeAssistantError("step 2 failed")
        with (
            patch("asyncio.sleep", new=AsyncMock()),
            caplog.at_level(logging.ERROR, logger="custom_components.myhome"),
        ):
            blind3._schedule_tilt_followup(50, 0, blind3._tilt_request_seq)
            await blind3._async_wait_pulse_end()
        assert any("Two-step tilt open follow-up aborted" in rec.message for rec in caplog.records)

        # 6. async_calibrate cancels pending follow-up
        gw4 = _make_gateway()
        _wire_instant_futures(gw4)
        blind4 = _make_blind(gw4, tilt_start_angle=-90, tilt_end_angle=90)
        hold = asyncio.Event()

        async def _hold_sleep(_delay: float) -> None:
            await hold.wait()

        with patch("asyncio.sleep", side_effect=_hold_sleep):
            blind4._attr_current_cover_tilt_position = 0
            blind4._schedule_tilt_followup(50, 0, blind4._tilt_request_seq)
            assert blind4._tilt_followup_task is not None
            with patch.object(
                MyHOMECover, "_calibration_run", new=AsyncMock(side_effect=HomeAssistantError("stop"))
            ):
                with pytest.raises(HomeAssistantError):
                    await blind4.async_calibrate()
            assert blind4._tilt_followup_task is None
            hold.set()


# ============================================================================
# MyHOMEScopeCover geometry inheritance & homogeneous / heterogeneous fan-out
# ============================================================================


class TestScopeCoverTiltGeometry:
    """Verify scope geometry inheritance, local-bus 180° broadcast/homing/retarget, and heterogeneous fan-out."""

    def test_scope_tilt_geometry_inheritance_all_modes(self) -> None:
        gw = _make_gateway()
        family = CoverFamily()
        area = _make_blind(gw, where="1", scope=CoverScope.of("1"), slat_tilt=True)
        family.add(area)

        # No members -> DEFAULT_TILT_GEOMETRY (all None)
        assert area.open_tilt_position is None
        assert area.closed_tilt_positions is None
        assert area.tilt_start_angle is None
        assert area.tilt_end_angle is None
        assert area._has_heterogeneous_tilt_members() is False

        # Homogeneous 180 deg via identical angles (-90, 90)
        b1 = _make_blind(gw, where="11", tilt_start_angle=-90, tilt_end_angle=90)
        b2 = _make_blind(gw, where="12", tilt_start_angle=-90, tilt_end_angle=90)
        family.add(b1)
        family.add(b2)
        assert area.tilt_start_angle == -90
        assert area.tilt_end_angle == 90
        assert area.open_tilt_position is None
        assert area.closed_tilt_positions is None
        assert area._has_heterogeneous_tilt_members() is False

        # Homogeneous 180 deg with identical angles but different raw overrides (one specifies open=50)
        b2._tilt_geometry = resolve_tilt_geometry(
            open_tilt_position=50, tilt_start_angle=-90, tilt_end_angle=90
        )
        assert area.open_tilt_position == 50
        assert area.closed_tilt_positions == [0, 100]
        assert area.tilt_start_angle == -90
        assert area.tilt_end_angle == 90

        # Homogeneous 180 deg: one with angles, one with position-only -> inherits open/closed without angles
        b2._tilt_geometry = resolve_tilt_geometry(open_tilt_position=50, closed_tilt_positions=[0, 100])
        assert area.open_tilt_position == 50
        assert area.closed_tilt_positions == [0, 100]
        assert area.tilt_start_angle is None
        assert area.tilt_end_angle is None

        # Homogeneous 90 deg: one with angles (-90, 0), one default -> falls back to DEFAULT_TILT_GEOMETRY
        b1._tilt_geometry = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=0)
        b2._tilt_geometry = DEFAULT_TILT_GEOMETRY
        assert area.open_tilt_position is None
        assert area.closed_tilt_positions is None
        assert area.tilt_start_angle is None
        assert area.tilt_end_angle is None

        # Heterogeneous 90 deg + 180 deg -> all None and _has_heterogeneous_tilt_members() is True
        b1._tilt_geometry = resolve_tilt_geometry(tilt_start_angle=-90, tilt_end_angle=90)
        b2._tilt_geometry = DEFAULT_TILT_GEOMETRY
        assert area._has_heterogeneous_tilt_members() is True
        assert area.open_tilt_position is None
        assert area.closed_tilt_positions is None
        assert area.tilt_start_angle is None
        assert area.tilt_end_angle is None

        # Explicit scope YAML overrides heterogeneous members
        explicit_area = _make_blind(
            gw,
            where="2",
            scope=CoverScope.of("2"),
            slat_tilt=True,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        b3 = _make_blind(gw, where="21", tilt_start_angle=-90, tilt_end_angle=90)
        b4 = _make_blind(gw, where="22")
        for c in (explicit_area, b3, b4):
            family.add(c)
        assert explicit_area._has_heterogeneous_tilt_members() is False
        assert explicit_area.tilt_start_angle == -90
        assert explicit_area.tilt_end_angle == 90

    @pytest.mark.asyncio
    async def test_homogeneous_180_local_bus_scope_broadcast_followers_retarget_and_homing(self) -> None:
        gw = _make_gateway()
        family = CoverFamily()
        p1 = _make_blind(gw, where="11", tilt_start_angle=-90, tilt_end_angle=90)
        p2 = _make_blind(gw, where="12", tilt_start_angle=-90, tilt_end_angle=90)
        area = _make_blind(gw, where="1", scope=CoverScope.of("1"), slat_tilt=True)
        for c in (p1, p2, area):
            family.add(c)
        sent = _wire_instant_futures(gw, echo_to=[area, p1, p2])

        # 1. Open from 100 -> 50 (p1=100, p2=None): semantic is_opening=True on scope AND both followers
        p1._attr_current_cover_tilt_position = 100
        p2._attr_current_cover_tilt_position = None
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
            assert sent == ["*2*2*1##"]
            assert p1.is_opening is True and p1.is_closing is False
            assert p2.is_opening is True and p2.is_closing is False
            assert area.is_opening is True and area.is_closing is False
            await area._stop_task
        assert p1.current_cover_tilt_position == 50
        assert p2.current_cover_tilt_position is None  # partial pulse from unknown stays unknown

        # 2. Mid-pulse same-direction retarget on local-bus scope flips followers' semantic state
        sent.clear()
        p1._attr_current_cover_tilt_position = 10
        p2._attr_current_cover_tilt_position = 10
        hold = asyncio.Event()

        async def _hold(_delay: float) -> None:
            await hold.wait()

        with patch("asyncio.sleep", side_effect=_hold):
            await area.async_set_cover_tilt_position(tilt_position=40)
            area.handle_event(OWNEvent.parse("*2*1*1##"))
            assert area.is_opening is True and area.is_closing is False
            await area.async_set_cover_tilt_position(tilt_position=90)
            assert area.is_opening is False and area.is_closing is True
            assert p1.is_closing is True and p2.is_closing is True
            hold.set()
            await area._stop_task
        assert p1.current_cover_tilt_position == 90
        assert p2.current_cover_tilt_position == 90

        # 3. Homogeneous 180 deg local-bus two-step homing from None
        sent.clear()
        p1._attr_current_cover_tilt_position = None
        p2._attr_current_cover_tilt_position = None
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
            await area._async_wait_pulse_end()
        assert sent == ["*2*2*1##", "*2*0*1##", "*2*1*1##", "*2*0*1##"]
        assert p1.current_cover_tilt_position == 50
        assert p2.current_cover_tilt_position == 50
        assert area.current_cover_tilt_position == 50

        # 4. Homogeneous scope async_toggle_tilt (delegates to super())
        sent.clear()
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()  # at 50 -> closes to 0
            await area._stop_task
        assert area.current_cover_tilt_position == 0

    @pytest.mark.asyncio
    async def test_scope_stop_and_takeover_cancel_member_followup_and_guards(self) -> None:
        gw = _make_gateway()
        _wire_instant_futures(gw)
        family = CoverFamily()
        p_timed = _make_blind(gw, where="11", tilt_start_angle=-90, tilt_end_angle=90)
        p_adv = _make_blind(gw, where="12", advanced=True, tilt_start_angle=-90, tilt_end_angle=90)
        area = _make_blind(gw, where="1", scope=CoverScope.of("1"), slat_tilt=True)
        for c in (p_timed, p_adv, area):
            family.add(c)

        # Scope without slat_tilt ignores open/close tilt
        no_tilt = _make_blind(gw, where="2", scope=CoverScope.of("2"), slat_tilt=False)
        await no_tilt.async_open_cover_tilt()
        await no_tilt.async_close_cover_tilt()

        # Scope refuses open/close tilt while member curtain moves
        p_timed.handle_event(OWNEvent.parse("*2*1*11##"))
        with pytest.raises(HomeAssistantError) as err:
            await area.async_open_cover_tilt()
        assert err.value.translation_key == "cover_busy_moving"
        with pytest.raises(HomeAssistantError) as err:
            await area.async_close_cover_tilt()
        assert err.value.translation_key == "cover_busy_moving"
        p_timed.handle_event(OWNEvent.parse("*2*0*11##"))

        # Scope stop cancels pending follow-up on both timed and advanced members
        hold = asyncio.Event()

        async def _hold(_delay: float) -> None:
            await hold.wait()

        with patch("asyncio.sleep", side_effect=_hold):
            p_timed._attr_current_cover_tilt_position = 0
            p_adv._attr_current_cover_tilt_position = 0
            p_timed._schedule_tilt_followup(50, 0, p_timed._tilt_request_seq)
            p_adv._schedule_tilt_followup(50, 0, p_adv._tilt_request_seq)
            await area.async_stop_cover()
            assert p_timed._tilt_followup_task is None
            assert p_adv._tilt_followup_task is None

            # Scope curtain takeover cancels pending member follow-up
            p_timed._schedule_tilt_followup(50, 0, p_timed._tilt_request_seq)
            await area.async_close_cover()
            assert p_timed._tilt_followup_task is None
            p_timed._cancel_stop_task()
            hold.set()

    @pytest.mark.asyncio
    async def test_heterogeneous_local_bus_and_f422_serial_fanout_and_toggle(self) -> None:
        # 1. Local-bus heterogeneous scope: 90 deg + 180 deg (no explicit scope YAML)
        gw = _make_gateway()
        family = CoverFamily()
        b90 = _make_blind(gw, where="11")
        b180 = _make_blind(gw, where="12", tilt_start_angle=-90, tilt_end_angle=90)
        area = _make_blind(gw, where="1", scope=CoverScope.of("1"), slat_tilt=True)
        for c in (b90, b180, area):
            family.add(c)
        sent = _wire_instant_futures(gw, echo_to=[b90, b180])

        assert area._has_heterogeneous_tilt_members() is True
        assert area.open_tilt_position is None

        # Open tilt: b90 opens to 100, unhomed b180 runs full 2-step homing to 50 serially!
        b90._attr_current_cover_tilt_position = 0
        b180._attr_current_cover_tilt_position = None
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
        assert b90.current_cover_tilt_position == 100
        assert b180.current_cover_tilt_position == 50
        # Member 11 completes before member 12 starts, and member 12 completes both steps
        assert sent == [
            "*2*1*11##",
            "*2*0*11##",
            "*2*2*12##",
            "*2*0*12##",
            "*2*1*12##",
            "*2*0*12##",
        ]

        # Close tilt: b90 -> 0, b180 at 70 -> nearest closed end 100!
        sent.clear()
        b180._attr_current_cover_tilt_position = 70
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_close_cover_tilt()
        assert b90.current_cover_tilt_position == 0
        assert b180.current_cover_tilt_position == 100

        # Heterogeneous async_toggle_tilt: b90 at 0 (closed) & b180 at 100 (closed) -> OPENS both!
        sent.clear()
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()
        assert b90.current_cover_tilt_position == 100
        assert b180.current_cover_tilt_position == 50

        # Toggle again while open -> CLOSES both!
        sent.clear()
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()
        assert b90.current_cover_tilt_position == 0
        assert b180.current_cover_tilt_position == 0

        # Locked unknown 180 deg member is skipped on open when 90 deg member can run
        sent.clear()
        b90._attr_current_cover_tilt_position = 0
        b180._attr_current_cover_tilt_position = None
        b180.handle_actuator_lock(True)
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
        assert b90.current_cover_tilt_position == 100
        assert sent == ["*2*1*11##", "*2*0*11##"]
        b180.handle_actuator_lock(False)

        # 2. F422 heterogeneous scope fan-out
        gw2 = _make_gateway()
        f2 = CoverFamily()
        f90 = _make_blind(gw2, where="11", interface="02")
        f180 = _make_blind(gw2, where="12", interface="02", tilt_start_angle=-90, tilt_end_angle=90)
        f_area = _make_blind(gw2, where="1", interface="02", scope=CoverScope.of("1", "02"), slat_tilt=True)
        for c in (f90, f180, f_area):
            f2.add(c)
        sent2 = _wire_instant_futures(gw2, echo_to=[f90, f180])
        f90._attr_current_cover_tilt_position = 0
        f180._attr_current_cover_tilt_position = None
        with patch("asyncio.sleep", new=AsyncMock()):
            await f_area.async_open_cover_tilt()
        assert f90.current_cover_tilt_position == 100
        assert f180.current_cover_tilt_position == 50
        assert sent2 == [
            "*2*1*11#4#02##",
            "*2*0*11#4#02##",
            "*2*2*12#4#02##",
            "*2*0*12#4#02##",
            "*2*1*12#4#02##",
            "*2*0*12#4#02##",
        ]

        sent2.clear()
        f180._attr_current_cover_tilt_position = 80
        with patch("asyncio.sleep", new=AsyncMock()):
            await f_area.async_close_cover_tilt()
        assert f90.current_cover_tilt_position == 0
        assert f180.current_cover_tilt_position == 100
