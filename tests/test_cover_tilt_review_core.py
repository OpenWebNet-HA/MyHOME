"""Regression tests for PR #1072 review findings 1, 4, 5, and 7 (core cover tilt)."""

from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from OWNd.message import OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry
from voluptuous import Invalid

from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES, DOMAIN
from custom_components.myhome.cover import MyHOMECover
from custom_components.myhome.cover_motion import (
    PULSE_EPSILON,
    TILT_ELAPSED_EPSILON,
    pulse_below_minimum,
    resolve_tilt_geometry,
    slat_min_step_pulse,
    validate_slat_pulse_budget,
)
from custom_components.myhome.cover_strategies import (
    NativePositionStrategy,
    VenetianTiltStrategy,
)
from custom_components.myhome.validate import cover_schema


def _make_gateway(hass: HomeAssistant | None = None) -> MagicMock:
    gw = MagicMock()
    gw.mac = "00:03:50:aa:bb:cc"
    gw.log_id = "[gw]"
    gw.model = "F454"
    gw.emits_cover_pre_move_stop = True
    gw.is_connected = True
    gw.availability_signal = "myhome_avail_test"
    gw.send = AsyncMock(return_value=None)
    gw.send_status_request = AsyncMock(return_value=None)
    gw._terminate_sender = False
    gw.config_entry = None
    if hass is not None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={"mac": gw.mac},
            unique_id="pr1072_review_core_entry",
            options={},
        )
        entry.add_to_hass(hass)
        gw.config_entry = entry
    return gw


def _wire_instant_futures(
    gateway: MagicMock,
    *,
    echo_to: list[MyHOMECover] | None = None,
    clock_fn=time.monotonic,
) -> list[str]:
    """Have gateway.send resolve immediately with clock_fn() and record sent frames."""
    sent: list[str] = []

    async def _send(cmd, **_kwargs):
        frame = str(cmd)
        sent.append(frame)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.set_result(clock_fn())
        if echo_to and (frame.startswith("*2*1*") or frame.startswith("*2*2*")):
            event = OWNEvent.parse(frame)
            target_where = frame.split("*")[3].removesuffix("##")

            def _deliver(ev=event, tw=target_where) -> None:
                for entity in echo_to:
                    if entity._full_where == tw:
                        entity.handle_event(ev)

            loop.call_soon(_deliver)
        return fut

    gateway.send.side_effect = _send
    return sent


def _make_blind(
    gateway: MagicMock,
    *,
    hass: HomeAssistant | None = None,
    where: str = "11",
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
    allow_auto_advanced: bool = False,
) -> MyHOMECover:
    cover = MyHOMECover(
        hass=hass,
        name=f"Blind {where}",
        entity_name=None,
        device_id=f"2-{where}",
        who="2",
        where=where,
        interface=None,
        advanced=advanced,
        manufacturer="BTicino",
        model="F401" if advanced else "F411/2",
        gateway=gateway,
        travel_time=travel_time,
        slat_tilt=slat_tilt,
        slat_time=slat_time,
        min_motor_pulse=min_motor_pulse,
        calibration=calibration,
        allow_auto_advanced=allow_auto_advanced,
        open_tilt_position=open_tilt_position,
        closed_tilt_positions=closed_tilt_positions,
        tilt_start_angle=tilt_start_angle,
        tilt_end_angle=tilt_end_angle,
    )
    cover.entity_id = f"cover.blind_{where}"
    if hass is not None:
        cover.hass = hass
        cover._hass = hass
        cover._on_remove = []
    return cover


# ============================================================================
# Finding 1: Entity rename (#1062) must not break two-step unknown-tilt open
# ============================================================================


class TestFinding1RenameLifecycle:
    """Two-step unknown-tilt homing survives HA entity_id rename (remove + re-add)."""

    @pytest.mark.asyncio
    async def test_rename_readd_180_blind_completes_two_step_open_cover_tilt(
        self, hass: HomeAssistant
    ) -> None:
        """Removing and re-adding a 180° blind keeps _has_been_removed=True yet completes Step 1 + Step 2."""
        gw = _make_gateway(hass)
        blind = _make_blind(
            gw,
            hass=hass,
            where="11",
            slat_time=2.0,
            min_motor_pulse=0.4,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        sent = _wire_instant_futures(gw, echo_to=[blind])

        await blind.async_added_to_hass()
        assert blind._unloading is False
        assert blind._has_been_removed is False

        # Simulate HA UI entity_id rename (#1062): will_remove + on_remove callbacks, then re-add.
        await blind.async_will_remove_from_hass()
        assert blind._unloading is True
        for cb in list(blind._on_remove):
            cb()
        blind._on_remove.clear()
        assert blind._has_been_removed is True

        blind.entity_id = "cover.blind_11_renamed"
        await blind.async_added_to_hass()
        assert blind._has_been_removed is True  # preserved intentionally across renames
        assert blind._unloading is False

        assert blind.current_cover_tilt_position is None
        with patch("asyncio.sleep", new=AsyncMock()):
            await blind.async_open_cover_tilt()
            await blind._async_wait_pulse_end()

        assert sent == ["*2*2*11##", "*2*0*11##", "*2*1*11##", "*2*0*11##"]
        assert blind.current_cover_tilt_position == 50

        await blind.async_will_remove_from_hass()
        for cb in list(blind._on_remove):
            cb()
        blind._on_remove.clear()

    @pytest.mark.asyncio
    async def test_unload_without_readd_still_aborts_two_step_followup(
        self, hass: HomeAssistant
    ) -> None:
        """Removing an entity without re-adding sets _unloading=True and blocks Step 2."""
        gw = _make_gateway(hass)
        blind = _make_blind(
            gw,
            hass=hass,
            where="11",
            slat_time=2.0,
            min_motor_pulse=0.4,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        sent = _wire_instant_futures(gw, echo_to=[blind])
        await blind.async_added_to_hass()

        # Case A: removal while Step 2 settle delay is pending
        entered_settle = asyncio.Event()
        release_settle = asyncio.Event()

        async def _pause_on_settle(delay: float) -> None:
            if delay == pytest.approx(0.6):
                entered_settle.set()
                await release_settle.wait()

        with patch("asyncio.sleep", side_effect=_pause_on_settle):
            await blind.async_open_cover_tilt()
            await asyncio.wait_for(entered_settle.wait(), timeout=2.0)
            await blind.async_will_remove_from_hass()
            assert blind._unloading is True
            release_settle.set()
            await blind._async_wait_pulse_end()

        assert sent == ["*2*2*11##", "*2*0*11##"]
        assert blind.current_cover_tilt_position == 0

        for cb in list(blind._on_remove):
            cb()
        blind._on_remove.clear()


# ============================================================================
# Finding 4: IEEE-754 exact equality in pulse budget
# ============================================================================


class TestFinding4PulseBudgetFloatPrecision:
    """Exact pulse-budget equality must be accepted despite binary64 representation error."""

    @pytest.mark.parametrize(
        ("open_pos", "closed_positions", "slat_time", "min_motor_pulse"),
        [
            (40, [0, 100], 0.7, 0.28),
            (30, [0, 100], 1.5, 0.45),
            (20, [0, 100], 1.4, 0.28),
            (15, [0, 100], 3.0, 0.45),
            (40, [0], 0.7, 0.28),
            (70, [100], 1.5, 0.45),
        ],
    )
    @pytest.mark.asyncio
    async def test_reviewer_exact_equality_cases_accepted_everywhere(
        self,
        open_pos: int,
        closed_positions: list[int],
        slat_time: float,
        min_motor_pulse: float,
    ) -> None:
        """All reviewer exact-equality triples pass helper, validator, strategy, schema, and service."""
        geom = resolve_tilt_geometry(
            open_tilt_position=open_pos,
            closed_tilt_positions=closed_positions,
        )
        min_span, step_pulse = slat_min_step_pulse(slat_time, geom)
        assert pulse_below_minimum(step_pulse, min_motor_pulse) is False
        assert pulse_below_minimum(step_pulse, round(min_motor_pulse + 0.01, 2)) is True

        # 1. Pure validator accepts exact equality and rejects +0.01 s
        validate_slat_pulse_budget(slat_time, min_motor_pulse, geom)
        with pytest.raises(ValueError, match="below min_motor_pulse"):
            validate_slat_pulse_budget(slat_time, round(min_motor_pulse + 0.01, 2), geom)

        # 2. Both Venetian and Native strategies accept the exact-equality step
        start_closed = closed_positions[0] if abs(open_pos - closed_positions[0]) == min_span else closed_positions[-1]
        for strategy in (
            VenetianTiltStrategy(slat_time=slat_time, min_motor_pulse=min_motor_pulse),
            NativePositionStrategy(slat_time=slat_time, min_motor_pulse=min_motor_pulse),
        ):
            dur = strategy.tilt_pulse_duration_for(start_closed, open_pos)
            assert dur == pytest.approx(min_motor_pulse, abs=PULSE_EPSILON * 10)
            assert dur > 0.0

        for strategy_too_high in (
            VenetianTiltStrategy(slat_time=slat_time, min_motor_pulse=round(min_motor_pulse + 0.01, 2)),
            NativePositionStrategy(slat_time=slat_time, min_motor_pulse=round(min_motor_pulse + 0.01, 2)),
        ):
            assert strategy_too_high.tilt_pulse_duration_for(start_closed, open_pos) == 0.0

        # 3. YAML cover_schema accepts exact equality and rejects +0.01 s
        base_cfg = {
            "where": "11",
            "name": "Venetian",
            "slat_tilt": True,
            "slat_time": slat_time,
            "min_motor_pulse": min_motor_pulse,
            "open_tilt_position": open_pos,
            "closed_tilt_positions": closed_positions,
        }
        validated = cover_schema({"blind": base_cfg})
        assert validated["2-11"]["slat_time"] == slat_time
        assert validated["2-11"]["min_motor_pulse"] == min_motor_pulse

        with pytest.raises(Invalid, match="below min_motor_pulse"):
            cover_schema({"blind": {**base_cfg, "min_motor_pulse": round(min_motor_pulse + 0.01, 2)}})

        # 4. myhome.set_cover_travel_time accepts exact equality and rejects +0.01 s without mutation
        gw = _make_gateway()
        blind = _make_blind(
            gw,
            slat_time=5.0,
            min_motor_pulse=0.1,
            open_tilt_position=open_pos,
            closed_tilt_positions=closed_positions,
        )
        res = await blind.async_set_travel_time(slat_time=slat_time, min_motor_pulse=min_motor_pulse)
        assert res["slat_time"] == slat_time
        assert res["min_motor_pulse"] == min_motor_pulse

        with pytest.raises(ServiceValidationError) as err:
            await blind.async_set_travel_time(min_motor_pulse=round(min_motor_pulse + 0.01, 2))
        assert err.value.translation_key == "slat_time_below_min_motor_pulse"
        assert blind._min_motor_pulse == min_motor_pulse

    def test_sweep_no_exact_equality_combination_is_rejected(self) -> None:
        """Exhaustive sweep over 5% spans, 0.1 s slat_time, and 0.01 s min_motor_pulse exact equalities."""
        raw_float_failures = 0
        checked = 0
        for min_span in range(5, 100, 5):
            # Choose open_pos so min_span is the exact smallest open/close span
            geom = resolve_tilt_geometry(
                open_tilt_position=min_span,
                closed_tilt_positions=[0, 100] if min_span <= 50 else [0],
            )
            for slat_tenths in range(5, 101):
                if (min_span * slat_tenths) % 10 != 0:
                    continue
                slat_time = slat_tenths / 10.0
                exact_min_pulse = (min_span * slat_tenths) / 1000.0
                if not (0.01 <= exact_min_pulse <= 5.0):
                    continue
                checked += 1
                raw_step = (min_span / 100.0) * slat_time
                if raw_step < exact_min_pulse:
                    raw_float_failures += 1

                # Must be accepted by validate_slat_pulse_budget and tilt_pulse_duration_for
                validate_slat_pulse_budget(slat_time, exact_min_pulse, geom)
                strat = VenetianTiltStrategy(slat_time=slat_time, min_motor_pulse=exact_min_pulse)
                assert strat.tilt_pulse_duration_for(0, min_span) > 0.0

                # Strictly above (+0.01 s) must still be rejected
                too_high = round(exact_min_pulse + 0.01, 2)
                with pytest.raises(ValueError, match="below min_motor_pulse"):
                    validate_slat_pulse_budget(slat_time, too_high, geom)
                strat_high = VenetianTiltStrategy(slat_time=slat_time, min_motor_pulse=too_high)
                assert strat_high.tilt_pulse_duration_for(0, min_span) == 0.0

        assert checked > 200
        # Sanity check that the sweep genuinely exercises the raw IEEE-754 underflow cases
        assert raw_float_failures >= 82

    @pytest.mark.asyncio
    async def test_two_step_open_with_exact_equality_40_07_028_completes(self) -> None:
        """Two-step open_cover_tilt on (40%, 0.7 s, 0.28 s) sends Step 1 and Step 2 instead of skipping."""
        gw = _make_gateway()
        blind = _make_blind(
            gw,
            where="11",
            slat_time=0.7,
            min_motor_pulse=0.28,
            open_tilt_position=40,
            closed_tilt_positions=[0, 100],
        )
        sent = _wire_instant_futures(gw, echo_to=[blind])
        with patch("asyncio.sleep", new=AsyncMock()):
            await blind.async_open_cover_tilt()
            await blind._async_wait_pulse_end()
        assert sent == ["*2*2*11##", "*2*0*11##", "*2*1*11##", "*2*0*11##"]
        assert blind.current_cover_tilt_position == 40


# ============================================================================
# Finding 5: IEEE-754 uptime underflow in _interpolated_tilt
# ============================================================================


class TestFinding5UptimeUnderflow:
    """Two-step unknown-tilt open completes even when (start + slat_time) - start < slat_time."""

    @pytest.mark.parametrize(
        ("uptime", "slat_time"),
        [
            (500_000.0, 1.6),
            (500_000.0, 2.3),
            (31_536_000.0, 1.2),
        ],
    )
    @pytest.mark.asyncio
    async def test_two_step_open_completes_at_realistic_host_uptime(
        self, uptime: float, slat_time: float
    ) -> None:
        """Patched time.monotonic() at high host uptime must not leave Step 1 tilt None or abort Step 2."""
        # Confirm this uptime/slat_time pair actually exhibits IEEE-754 underflow
        assert (uptime + slat_time) - uptime < slat_time
        assert (uptime + slat_time) - uptime + TILT_ELAPSED_EPSILON >= slat_time

        gw = _make_gateway()
        blind = _make_blind(
            gw,
            where="11",
            slat_time=slat_time,
            min_motor_pulse=0.4,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        sent = _wire_instant_futures(gw, echo_to=[blind], clock_fn=lambda: uptime)

        with (
            patch("custom_components.myhome.cover.time.monotonic", return_value=uptime),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            await blind.async_open_cover_tilt()
            await blind._async_wait_pulse_end()

        assert sent == ["*2*2*11##", "*2*0*11##", "*2*1*11##", "*2*0*11##"]
        assert blind.current_cover_tilt_position == 50

    def test_genuine_early_stop_from_unknown_tilt_still_returns_none(self) -> None:
        """Tolerance only absorbs binary64 rounding; an actual mid-pulse stop keeps tilt unknown."""
        gw = _make_gateway()
        blind = _make_blind(gw, slat_time=1.6, tilt_start_angle=-90, tilt_end_angle=90)
        blind._is_tilting = True
        blind._tilt_initial_position = None
        blind._tilt_direction = "close"
        blind._tilt_start_time = 500_000.0

        assert blind._interpolated_tilt(500_000.0 + 0.8) is None
        assert blind._interpolated_tilt(500_000.0 + 1.6) == 0


# ============================================================================
# Finding 7: advanced: true + slat_tilt: true min_motor_pulse service support
# ============================================================================


class TestFinding7AdvancedSlatTiltMinMotorPulse:
    """Advanced (F401/K4672M2S) covers with slat_tilt allow slat_time and/or min_motor_pulse."""

    @pytest.mark.asyncio
    async def test_advanced_slat_tilt_allows_min_motor_pulse_and_slat_time_persists_and_resets(
        self, hass: HomeAssistant, caplog
    ) -> None:
        """Startup warning advice works end-to-end on advanced: true + slat_tilt: true."""
        gw = _make_gateway(hass)
        with caplog.at_level(logging.WARNING, logger="custom_components.myhome"):
            blind = _make_blind(
                gw,
                hass=hass,
                where="21",
                advanced=True,
                slat_tilt=True,
                slat_time=0.6,
                min_motor_pulse=0.4,
                tilt_start_angle=-90,
                tilt_end_angle=90,
                allow_auto_advanced=True,
            )
        assert any("update slat_time or min_motor_pulse via myhome.set_cover_travel_time" in r.message for r in caplog.records)
        assert isinstance(blind._strategy, NativePositionStrategy)
        assert blind._allow_auto_advanced is False
        assert blind.extra_state_attributes["min_motor_pulse"] == 0.4
        # Before lowering min_motor_pulse, Step 2 (0.3 s) is blocked by 0.4 s floor
        assert blind._strategy.tilt_pulse_duration_for(0, 50) == 0.0

        # 1. Lower min_motor_pulse alone via myhome.set_cover_travel_time
        res1 = await blind.async_set_travel_time(min_motor_pulse=0.2)
        assert res1["min_motor_pulse"] == 0.2
        assert res1["slat_time"] == 0.6
        assert blind._min_motor_pulse == 0.2
        assert blind._strategy.min_pulse_for() == 0.2
        assert blind._allow_auto_advanced is False
        assert blind.extra_state_attributes["min_motor_pulse"] == 0.2
        assert blind._strategy.tilt_pulse_duration_for(0, 50) == pytest.approx(0.3)

        stored1 = gw.config_entry.options[CONF_COVER_TRAVEL_TIMES]["2-21"]
        assert stored1 == {"min_motor_pulse": 0.2}
        assert "down" not in stored1 and "up" not in stored1

        # 2. Update slat_time alone — keeps stored min_motor_pulse without creating down/up
        res2 = await blind.async_set_travel_time(slat_time=1.0)
        assert res2["slat_time"] == 1.0
        assert res2["min_motor_pulse"] == 0.2
        assert gw.config_entry.options[CONF_COVER_TRAVEL_TIMES]["2-21"] == {
            "min_motor_pulse": 0.2,
            "slat_time": 1.0,
        }

        # 3. Update both slat_time and min_motor_pulse together (exact equality 0.7 / 0.35 on 180°)
        res3 = await blind.async_set_travel_time(slat_time=0.7, min_motor_pulse=0.35)
        assert res3["slat_time"] == 0.7
        assert res3["min_motor_pulse"] == 0.35
        stored3 = gw.config_entry.options[CONF_COVER_TRAVEL_TIMES]["2-21"]
        assert stored3 == {"min_motor_pulse": 0.35, "slat_time": 0.7}

        # 4. Reload restores both slat_time and min_motor_pulse onto NativePositionStrategy
        reloaded = _make_blind(
            gw,
            hass=hass,
            where="21",
            advanced=True,
            slat_tilt=True,
            slat_time=2.0,
            min_motor_pulse=0.4,
            tilt_start_angle=-90,
            tilt_end_angle=90,
            calibration=stored3,
        )
        assert isinstance(reloaded._strategy, NativePositionStrategy)
        assert reloaded._slat_time == 0.7
        assert reloaded._min_motor_pulse == 0.35
        assert reloaded._strategy.min_pulse_for() == 0.35
        assert reloaded.extra_state_attributes["min_motor_pulse"] == 0.35

        # 5. Reset restores both slat_time and min_motor_pulse to defaults and clears options
        await blind.async_reset_travel_time()
        assert blind._slat_time == 2.0
        assert blind._min_motor_pulse == 0.4
        assert blind._strategy.min_pulse_for() == 0.4
        assert blind.extra_state_attributes["slat_time"] == 2.0
        assert blind.extra_state_attributes["min_motor_pulse"] == 0.4
        assert "2-21" not in gw.config_entry.options.get(CONF_COVER_TRAVEL_TIMES, {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"travel_time": 20.0},
            {"travel_time_down": 20.0},
            {"travel_time_up": 20.0},
            {"travel_time": 20.0, "min_motor_pulse": 0.2},
            {"travel_time_down": 20.0, "slat_time": 2.0},
            {"travel_time_up": 20.0, "slat_time": 2.0, "min_motor_pulse": 0.2},
            {},
        ],
    )
    async def test_advanced_slat_tilt_rejects_travel_time_and_empty_calls(
        self, kwargs: dict[str, float]
    ) -> None:
        """Any travel_time* parameter (or empty call) stays rejected on advanced + slat_tilt."""
        gw = _make_gateway()
        blind = _make_blind(
            gw,
            where="22",
            advanced=True,
            slat_tilt=True,
            slat_time=2.0,
            min_motor_pulse=0.4,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        with pytest.raises(ServiceValidationError) as err:
            await blind.async_set_travel_time(**kwargs)
        assert err.value.translation_key == "cover_reports_position"
        assert blind._slat_time == 2.0
        assert blind._min_motor_pulse == 0.4

    @pytest.mark.asyncio
    async def test_advanced_slat_tilt_validates_range_and_pulse_budget_before_mutation(
        self, hass: HomeAssistant
    ) -> None:
        """Range and pulse-budget failures leave advanced + slat_tilt state and options untouched."""
        gw = _make_gateway(hass)
        blind = _make_blind(
            gw,
            hass=hass,
            where="23",
            advanced=True,
            slat_tilt=True,
            slat_time=2.0,
            min_motor_pulse=0.4,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        # Out-of-range min_motor_pulse fails before budget check, zero mutation
        with pytest.raises(ServiceValidationError) as err_range:
            await blind.async_set_travel_time(slat_time=3.0, min_motor_pulse=5.1)
        assert err_range.value.translation_key == "travel_time_out_of_range"
        assert blind._slat_time == 2.0
        assert blind._min_motor_pulse == 0.4

        # Pulse-budget failure when raising min_motor_pulse past 50% of 2.0 s (= 1.0 s)
        with pytest.raises(ServiceValidationError) as err_budget:
            await blind.async_set_travel_time(slat_time=1.2, min_motor_pulse=0.7)
        assert err_budget.value.translation_key == "slat_time_below_min_motor_pulse"
        assert blind._slat_time == 2.0
        assert blind._min_motor_pulse == 0.4
        assert CONF_COVER_TRAVEL_TIMES not in gw.config_entry.options

    @pytest.mark.asyncio
    async def test_advanced_without_slat_tilt_keeps_current_rejections(self) -> None:
        """Advanced cover WITHOUT slat_tilt keeps rejecting min_motor_pulse, travel_time, and empty calls."""
        gw = _make_gateway()
        shutter = _make_blind(
            gw,
            where="24",
            advanced=True,
            slat_tilt=False,
            min_motor_pulse=0.4,
        )
        assert "min_motor_pulse" not in shutter.extra_state_attributes

        for kwargs in (
            {"min_motor_pulse": 0.2},
            {"travel_time": 25.0},
            {"travel_time_down": 25.0},
            {"travel_time_up": 25.0},
            {},
        ):
            with pytest.raises(ServiceValidationError) as err:
                await shutter.async_set_travel_time(**kwargs)
            assert err.value.translation_key == "cover_reports_position"

        with pytest.raises(ServiceValidationError) as err_slat:
            await shutter.async_set_travel_time(slat_time=2.0)
        assert err_slat.value.translation_key == "slat_tilt_not_enabled"
        assert shutter._min_motor_pulse == 0.4
