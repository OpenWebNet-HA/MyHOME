"""Regression tests for PR #1072 review findings 2, 3, and 6 on MyHOMEScopeCover."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from OWNd.message import OWNEvent

from custom_components.myhome.cover_motion import PRE_MOVE_STOP_SETTLE_DELAY
from custom_components.myhome.cover_scope import (
    CoverFamily,
    CoverScope,
    MyHOMEScopeCover,
)
from tests.test_cover_tilt_geometry import (
    _make_blind,
    _make_gateway,
    _wire_instant_futures,
)


def _setup_local_180_scope(
    *,
    explicit_scope: bool = False,
    member_180: bool = True,
) -> tuple[MagicMock, MyHOMEScopeCover, object, object, list[str]]:
    """Build local-bus area '1' with members '11' and '12'."""
    gw = _make_gateway()
    family = CoverFamily()
    m_kwargs = {"tilt_start_angle": -90, "tilt_end_angle": 90} if member_180 else {}
    s_kwargs = (
        {"open_tilt_position": 50, "closed_tilt_positions": [0, 100]}
        if explicit_scope
        else {}
    )
    m11 = _make_blind(gw, where="11", **m_kwargs)
    m12 = _make_blind(gw, where="12", **m_kwargs)
    area = _make_blind(
        gw,
        where="1",
        scope=CoverScope.of("1"),
        slat_tilt=True,
        **s_kwargs,
    )
    assert isinstance(area, MyHOMEScopeCover)
    for cov in (m11, m12, area):
        family.add(cov)
    sent = _wire_instant_futures(gw, echo_to=[area, m11, m12])
    return gw, area, m11, m12, sent


def _setup_f422_scope(
    *,
    interface: str = "01",
    explicit_scope_kwargs: dict | None = None,
    m11_kwargs: dict | None = None,
    m12_kwargs: dict | None = None,
) -> tuple[MagicMock, MyHOMEScopeCover, object, object, list[str]]:
    """Build F422 area '1' behind ``interface`` with members '11' and '12'."""
    gw = _make_gateway()
    family = CoverFamily()
    m11 = _make_blind(gw, where="11", interface=interface, **(m11_kwargs or {}))
    m12 = _make_blind(gw, where="12", interface=interface, **(m12_kwargs or {}))
    area = _make_blind(
        gw,
        where="1",
        interface=interface,
        scope=CoverScope.of("1", interface),
        slat_tilt=True,
        **(explicit_scope_kwargs or {}),
    )
    assert isinstance(area, MyHOMEScopeCover)
    for cov in (m11, m12, area):
        family.add(cov)
    sent = _wire_instant_futures(gw, echo_to=[m11, m12])
    return gw, area, m11, m12, sent


# ============================================================================
# Finding 2: Homogeneous 180 deg scope with split-closed [0, 100] members
# ============================================================================


class TestFinding2SplitClosedAndLocalBusFallback:
    """Verify toggle_tilt, close_cover_tilt, open_cover_tilt, and set_tilt on [0, 100]."""

    @pytest.mark.asyncio
    async def test_local_bus_homogeneous_180_split_closed_toggle_open_and_close(self) -> None:
        """Reviewer repro (local bus): [0, 100] mean=50 toggles to OPEN serially and closes without overshoot."""
        _gw, area, m11, m12, sent = _setup_local_180_scope()
        m11._attr_current_cover_position = m11._start_position = 50
        m12._attr_current_cover_position = m12._start_position = 50
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 100
        assert area.current_cover_tilt_position == 50

        # 1. close_cover_tilt on [0, 100] must NOT broadcast half-pulse or overshoot m11's curtain.
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_close_cover_tilt()
        assert sent == []
        assert m11.current_cover_tilt_position == 0
        assert m12.current_cover_tilt_position == 100
        assert m11.current_cover_position == 50
        assert m12.current_cover_position == 50

        # 2. toggle_tilt on [0, 100] sees every known tiltable member closed -> OPENS serially!
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()
        assert sent == [
            "*2*1*11##",
            "*2*0*11##",
            "*2*2*12##",
            "*2*0*12##",
        ]
        assert m11.current_cover_tilt_position == 50
        assert m12.current_cover_tilt_position == 50
        assert area.current_cover_tilt_position == 50
        assert m11.current_cover_position == 50
        assert m12.current_cover_position == 50

        # 3. toggle_tilt again while both open at [50, 50] -> single broadcast CLOSE to 0.
        sent.clear()
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()
            await area._stop_task
        assert sent == ["*2*2*1##", "*2*0*1##"]
        assert m11.current_cover_tilt_position == 0
        assert m12.current_cover_tilt_position == 0
        assert area.current_cover_tilt_position == 0

        # 4. toggle_tilt while both closed at [0, 0] -> single broadcast OPEN to 50.
        sent.clear()
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()
            await area._stop_task
        assert sent == ["*2*1*1##", "*2*0*1##"]
        assert m11.current_cover_tilt_position == 50
        assert m12.current_cover_tilt_position == 50

        # 5. Direct open_cover_tilt on [0, 100] -> serial per-member pulses in opposite directions.
        sent.clear()
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 100
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
        assert sent == [
            "*2*1*11##",
            "*2*0*11##",
            "*2*2*12##",
            "*2*0*12##",
        ]
        assert m11.current_cover_tilt_position == 50
        assert m12.current_cover_tilt_position == 50

    @pytest.mark.asyncio
    async def test_f422_homogeneous_180_split_closed_toggle_and_close(self) -> None:
        """Reviewer repro (F422): [0, 100] toggle_tilt OPENS both to 50 (no longer frames=[])."""
        _gw, area, f11, f12, sent = _setup_f422_scope(
            interface="01",
            m11_kwargs={"tilt_start_angle": -90, "tilt_end_angle": 90},
            m12_kwargs={"tilt_start_angle": -90, "tilt_end_angle": 90},
        )
        f11._attr_current_cover_position = f11._start_position = 50
        f12._attr_current_cover_position = f12._start_position = 50
        f11._attr_current_cover_tilt_position = 0
        f12._attr_current_cover_tilt_position = 100
        assert area.current_cover_tilt_position == 50

        # 1. toggle_tilt on [0, 100] -> OPENS both to 50.
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()
        assert sent == [
            "*2*1*11#4#01##",
            "*2*0*11#4#01##",
            "*2*2*12#4#01##",
            "*2*0*12#4#01##",
        ]
        assert f11.current_cover_tilt_position == 50
        assert f12.current_cover_tilt_position == 50
        assert area.current_cover_tilt_position == 50

        # 2. close_cover_tilt on [0, 100] -> no-op, no overshoot.
        sent.clear()
        f11._attr_current_cover_tilt_position = 0
        f12._attr_current_cover_tilt_position = 100
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_close_cover_tilt()
        assert sent == []
        assert f11.current_cover_tilt_position == 0
        assert f12.current_cover_tilt_position == 100
        assert f11.current_cover_position == 50
        assert f12.current_cover_position == 50

        # 3. toggle_tilt when all members unknown -> closes to anchor at 0.
        sent.clear()
        f11._attr_current_cover_tilt_position = None
        f12._attr_current_cover_tilt_position = None
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()
        assert sent == [
            "*2*2*11#4#01##",
            "*2*0*11#4#01##",
            "*2*2*12#4#01##",
            "*2*0*12#4#01##",
        ]
        assert f11.current_cover_tilt_position == 0
        assert f12.current_cover_tilt_position == 0

    @pytest.mark.asyncio
    async def test_local_bus_direction_disagreement_edge_cases_and_memberless_toggle(self) -> None:
        """Cover opposite close/set directions, already-at-target split, locked skew, and memberless toggle."""
        gw = _make_gateway()
        family = CoverFamily()
        m11 = _make_blind(gw, where="11", tilt_start_angle=-90, tilt_end_angle=90)
        m12 = _make_blind(gw, where="12", tilt_start_angle=-90, tilt_end_angle=90)
        m13_non_tilt = _make_blind(gw, where="13", slat_tilt=False)
        area = _make_blind(gw, where="1", scope=CoverScope.of("1"), slat_tilt=True)
        assert isinstance(area, MyHOMEScopeCover)
        for cov in (m11, m12, m13_non_tilt, area):
            family.add(cov)
        sent = _wire_instant_futures(gw, echo_to=[area, m11, m12])

        # Missing tilt_position kwarg is a clean no-op
        await area.async_set_cover_tilt_position()
        assert sent == []

        # [30, 70] -> close_cover_tilt moves each to its nearest closed end (0 and 100)
        m11._attr_current_cover_tilt_position = 30
        m12._attr_current_cover_tilt_position = 70
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_close_cover_tilt()
        assert sent == [
            "*2*2*11##",
            "*2*0*11##",
            "*2*1*12##",
            "*2*0*12##",
        ]
        assert m11.current_cover_tilt_position == 0
        assert m12.current_cover_tilt_position == 100

        # [0, 70] -> close_cover_tilt leaves 11 at 0 and closes 12 to 100
        sent.clear()
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 70
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_close_cover_tilt()
        assert sent == ["*2*1*12##", "*2*0*12##"]
        assert m11.current_cover_tilt_position == 0
        assert m12.current_cover_tilt_position == 100

        # [0, 50] -> open_cover_tilt moves 11 to 50 and keeps 12 at 50 (not pushed to 75)
        sent.clear()
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 50
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
        assert sent == ["*2*1*11##", "*2*0*11##"]
        assert m11.current_cover_tilt_position == 50
        assert m12.current_cover_tilt_position == 50

        # [20, 80] -> set_cover_tilt_position(50) falls back to serial pulses
        sent.clear()
        m11._attr_current_cover_tilt_position = 20
        m12._attr_current_cover_tilt_position = 80
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_set_cover_tilt_position(tilt_position=50)
        assert sent == [
            "*2*1*11##",
            "*2*0*11##",
            "*2*2*12##",
            "*2*0*12##",
        ]
        assert m11.current_cover_tilt_position == 50
        assert m12.current_cover_tilt_position == 50

        # Locked member at 0 skews scope mean to 50 while unlocked m12 sits at 100 -> serial fallback moves m12!
        sent.clear()
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 100
        m11.handle_actuator_lock(True)
        with patch("asyncio.sleep", new=AsyncMock()):
            # Simulate m11 staying locked (no motor_started echo) while m12 echoes normally
            orig_send = gw.send.side_effect

            async def _send_locked_m11(cmd, **kw):
                frame = str(cmd)
                if frame == "*2*1*11##":
                    sent.append(frame)
                    fut = asyncio.get_running_loop().create_future()
                    fut.set_result(time.monotonic())
                    return fut
                return await orig_send(cmd, **kw)

            gw.send.side_effect = _send_locked_m11
            with patch("custom_components.myhome.cover.ECHO_WINDOW", 0.0):
                await area.async_open_cover_tilt()
            gw.send.side_effect = orig_send
        assert m11.current_cover_tilt_position == 0
        assert m12.current_cover_tilt_position == 50
        m11.handle_actuator_lock(False)

        # Local-bus serial set_cover_tilt_position skips locked unknown member when others can run
        sent.clear()
        m14_locked = _make_blind(gw, where="14", tilt_start_angle=-90, tilt_end_angle=90)
        family.add(m14_locked)
        m14_locked._attr_current_cover_tilt_position = None
        m14_locked.handle_actuator_lock(True)
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 100
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_set_cover_tilt_position(tilt_position=50)
        assert sent == [
            "*2*1*11##",
            "*2*0*11##",
            "*2*2*12##",
            "*2*0*12##",
        ]
        assert m11.current_cover_tilt_position == 50
        assert m12.current_cover_tilt_position == 50
        assert m14_locked.current_cover_tilt_position is None

        # Memberless scope async_toggle_tilt delegates to super()
        gw2 = _make_gateway()
        solo = _make_blind(
            gw2,
            where="2",
            scope=CoverScope.of("2"),
            slat_tilt=True,
            tilt_start_angle=-90,
            tilt_end_angle=90,
        )
        sent2 = _wire_instant_futures(gw2, echo_to=[solo])
        solo._attr_current_cover_tilt_position = 0
        with patch("asyncio.sleep", new=AsyncMock()):
            await solo.async_toggle_tilt()
            await solo._stop_task
        assert sent2 == ["*2*1*2##", "*2*0*2##"]
        assert solo.current_cover_tilt_position == 50
        sent2.clear()
        with patch("asyncio.sleep", new=AsyncMock()):
            await solo.async_toggle_tilt()
            await solo._stop_task
        assert sent2 == ["*2*2*2##", "*2*0*2##"]
        assert solo.current_cover_tilt_position == 0


# ============================================================================
# Finding 6: Explicit tilt geometry on F422 and local-bus serial fallback
# ============================================================================


class TestFinding6ExplicitGeometryFanOut:
    """Verify explicit scope tilt geometry drives F422 and local-bus serial fan-outs."""

    @pytest.mark.asyncio
    async def test_f422_explicit_180_geometry_overrides_default_90_members(self) -> None:
        """Reviewer repro: F422 scope with explicit open=50, closed=[0,100] drives 90 deg member to 50%."""
        _gw, area, f11, f12, sent = _setup_f422_scope(
            interface="01",
            explicit_scope_kwargs={
                "open_tilt_position": 50,
                "closed_tilt_positions": [0, 100],
            },
        )
        assert area.open_tilt_position == 50
        assert area.closed_tilt_positions == [0, 100]

        # 1. Open from [0, 100] drives default-90 deg members to scope's 50% (NOT 100%!).
        f11._attr_current_cover_tilt_position = 0
        f12._attr_current_cover_tilt_position = 100
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
        assert sent == [
            "*2*1*11#4#01##",
            "*2*0*11#4#01##",
            "*2*2*12#4#01##",
            "*2*0*12#4#01##",
        ]
        assert f11.current_cover_tilt_position == 50
        assert f12.current_cover_tilt_position == 50
        assert area.current_cover_tilt_position == 50

        # 2. Open from unknown runs two-step homing to 50% on default-90 deg member.
        sent.clear()
        f11._attr_current_cover_tilt_position = None
        f12._attr_current_cover_tilt_position = 50
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
        assert sent == [
            "*2*2*11#4#01##",
            "*2*0*11#4#01##",
            "*2*1*11#4#01##",
            "*2*0*11#4#01##",
        ]
        assert f11.current_cover_tilt_position == 50
        assert f12.current_cover_tilt_position == 50

        # 3. Close from [30, 70] uses scope's closed_positions=(0, 100) nearest end per member.
        sent.clear()
        f11._attr_current_cover_tilt_position = 30
        f12._attr_current_cover_tilt_position = 70
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_close_cover_tilt()
        assert sent == [
            "*2*2*11#4#01##",
            "*2*0*11#4#01##",
            "*2*1*12#4#01##",
            "*2*0*12#4#01##",
        ]
        assert f11.current_cover_tilt_position == 0
        assert f12.current_cover_tilt_position == 100

        # 4. Toggle from [0, 100] checks scope's explicit closed_positions=(0, 100) -> OPENS to 50!
        sent.clear()
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_toggle_tilt()
        assert sent == [
            "*2*1*11#4#01##",
            "*2*0*11#4#01##",
            "*2*2*12#4#01##",
            "*2*0*12#4#01##",
        ]
        assert f11.current_cover_tilt_position == 50
        assert f12.current_cover_tilt_position == 50

        # 5. _filter_open_tilt_members uses scope's explicit open_position (0 < 50 < 100) to skip locked unknown 90 deg member!
        sent.clear()
        f11._attr_current_cover_tilt_position = None
        f11.handle_actuator_lock(True)
        f12._attr_current_cover_tilt_position = 0
        with patch("asyncio.sleep", new=AsyncMock()):
            await area.async_open_cover_tilt()
        assert sent == ["*2*1*12#4#01##", "*2*0*12#4#01##"]
        assert f11.current_cover_tilt_position is None
        assert f12.current_cover_tilt_position == 50
        f11.handle_actuator_lock(False)

    @pytest.mark.asyncio
    async def test_f422_explicit_reversed_90_and_local_bus_explicit_180_serial_fallback(
        self,
    ) -> None:
        """Explicit endpoint open=0, closed=[100] on F422 and explicit 180 deg local-bus serial fallback."""
        # 1. F422 explicit reversed 90 deg (open=0, closed=[100]) over default-90 deg members
        _gw, area_rev, f11, f12, sent = _setup_f422_scope(
            interface="01",
            explicit_scope_kwargs={
                "open_tilt_position": 0,
                "closed_tilt_positions": [100],
            },
        )
        f11._attr_current_cover_tilt_position = 100
        f12._attr_current_cover_tilt_position = 100
        with patch("asyncio.sleep", new=AsyncMock()):
            await area_rev.async_open_cover_tilt()
        assert sent == [
            "*2*2*11#4#01##",
            "*2*0*11#4#01##",
            "*2*2*12#4#01##",
            "*2*0*12#4#01##",
        ]
        assert f11.current_cover_tilt_position == 0
        assert f12.current_cover_tilt_position == 0

        sent.clear()
        with patch("asyncio.sleep", new=AsyncMock()):
            await area_rev.async_close_cover_tilt()
        assert sent == [
            "*2*1*11#4#01##",
            "*2*0*11#4#01##",
            "*2*1*12#4#01##",
            "*2*0*12#4#01##",
        ]
        assert f11.current_cover_tilt_position == 100
        assert f12.current_cover_tilt_position == 100

        # 2. Local-bus scope with explicit 180 deg geometry over default-90 deg members at [0, 100]
        _gw2, local_area, m11, m12, sent2 = _setup_local_180_scope(
            explicit_scope=True,
            member_180=False,
        )
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 100
        with patch("asyncio.sleep", new=AsyncMock()):
            await local_area.async_toggle_tilt()
        assert sent2 == [
            "*2*1*11##",
            "*2*0*11##",
            "*2*2*12##",
            "*2*0*12##",
        ]
        assert m11.current_cover_tilt_position == 50
        assert m12.current_cover_tilt_position == 50

        sent2.clear()
        m11._attr_current_cover_tilt_position = 30
        m12._attr_current_cover_tilt_position = 70
        with patch("asyncio.sleep", new=AsyncMock()):
            await local_area.async_close_cover_tilt()
        assert sent2 == [
            "*2*2*11##",
            "*2*0*11##",
            "*2*1*12##",
            "*2*0*12##",
        ]
        assert m11.current_cover_tilt_position == 0
        assert m12.current_cover_tilt_position == 100


# ============================================================================
# Finding 3: Stop / supersede / removal aborts serial & paced fan-outs
# ============================================================================


class TestFinding3FanOutCancellationAndSupersede:
    """Verify stop_cover_tilt, stop_cover, curtain moves, new tilt cmds, and removal abort fan-outs."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "interrupt",
        [
            "stop_tilt",
            "stop_cover",
            "open_cover",
            "close_cover",
            "set_position",
            "remove",
        ],
    )
    async def test_local_bus_heterogeneous_serial_fanout_aborted_mid_pulse(
        self, interrupt: str
    ) -> None:
        """Reviewer repro (local bus): interrupt during member 11 aborts fan-out before member 12 starts."""
        gw = _make_gateway()
        family = CoverFamily()
        m11 = _make_blind(gw, where="11", tilt_start_angle=-90, tilt_end_angle=90)
        m12 = _make_blind(gw, where="12")
        area = _make_blind(gw, where="1", scope=CoverScope.of("1"), slat_tilt=True)
        assert isinstance(area, MyHOMEScopeCover)
        for cov in (m11, m12, area):
            family.add(cov)
        sent = _wire_instant_futures(gw, echo_to=[area, m11, m12])

        m11._attr_current_cover_position = m11._start_position = 50
        m12._attr_current_cover_position = m12._start_position = 50
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 0

        pulse_entered = asyncio.Event()
        release_pulse = asyncio.Event()

        async def _sleep(_delay: float) -> None:
            pulse_entered.set()
            await release_pulse.wait()

        with patch("asyncio.sleep", side_effect=_sleep):
            task = asyncio.create_task(area.async_open_cover_tilt())
            await pulse_entered.wait()
            assert m11._is_tilting is True
            assert sent == ["*2*1*11##"]

            if interrupt == "stop_tilt":
                await area.async_stop_cover_tilt()
            elif interrupt == "stop_cover":
                await area.async_stop_cover()
            elif interrupt == "open_cover":
                await area.async_open_cover()
            elif interrupt == "close_cover":
                await area.async_close_cover()
            elif interrupt == "set_position":
                await area.async_set_cover_position(position=80)
            elif interrupt == "remove":
                await area.async_will_remove_from_hass()
                release_pulse.set()

            await task
            release_pulse.set()
            for cov in (area, m11, m12):
                cov._cancel_stop_task()

        assert "*2*1*12##" not in sent
        assert m12.current_cover_tilt_position == 0
        if interrupt in ("stop_tilt", "stop_cover"):
            assert sent == ["*2*1*11##", "*2*0*1##"]
        elif interrupt == "open_cover":
            assert sent == ["*2*1*11##", "*2*1*1##"]
        elif interrupt == "close_cover":
            assert sent == ["*2*1*11##", "*2*2*1##"]
        elif interrupt == "set_position":
            assert sent == ["*2*1*11##", "*2*1*1##"]
        elif interrupt == "remove":
            assert sent == ["*2*1*11##", "*2*0*11##"]

    @pytest.mark.asyncio
    async def test_f422_stop_cover_tilt_and_supersede_abort_serial_tilt_fanout(self) -> None:
        """Reviewer repro (F422): stop_cover_tilt and superseding tilt commands abort stale fan-out."""
        _gw, area, f11, f12, sent = _setup_f422_scope(
            interface="01",
            m11_kwargs={"tilt_start_angle": -90, "tilt_end_angle": 90},
        )
        f11._attr_current_cover_tilt_position = 0
        f12._attr_current_cover_tilt_position = 0

        # 1. stop_cover_tilt mid-pulse of f11 aborts before f12 starts tilting
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _sleep_hold(_delay: float) -> None:
            entered.set()
            await release.wait()

        with patch("asyncio.sleep", side_effect=_sleep_hold):
            task = asyncio.create_task(area.async_open_cover_tilt())
            await entered.wait()
            assert sent == ["*2*1*11#4#01##"]
            await area.async_stop_cover_tilt()
            await task
        assert sent == [
            "*2*1*11#4#01##",
            "*2*0*11#4#01##",
            "*2*0*12#4#01##",
        ]
        assert f12.current_cover_tilt_position == 0

        # 2. Superseding tilt command arriving while prior fan-out is mid-pulse on f12
        # stops f12 before starting f11 so frames never interleave.
        sent.clear()
        f11._attr_current_cover_tilt_position = 0
        f12._attr_current_cover_tilt_position = 40
        f12_entered = asyncio.Event()
        release_f12 = asyncio.Event()
        sleep_count = 0

        async def _sleep_on_second(_delay: float) -> None:
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count == 2:
                f12_entered.set()
                await release_f12.wait()

        with patch("asyncio.sleep", side_effect=_sleep_on_second):
            open_task = asyncio.create_task(area.async_open_cover_tilt())
            await f12_entered.wait()
            assert area._fan_out_active_member is f12
            assert f12._is_tilting is True
            # Now supersede with close_cover_tilt while f12 is tilting!
            close_task = asyncio.create_task(area.async_close_cover_tilt())
            await asyncio.gather(open_task, close_task)
        assert f11.current_cover_tilt_position == 0
        assert f12.current_cover_tilt_position == 0
        # f12's stop frame was sent before f11's close frame, then f12 closed cleanly
        assert sent == [
            "*2*1*11#4#01##",
            "*2*0*11#4#01##",
            "*2*1*12#4#01##",
            "*2*0*12#4#01##",
            "*2*2*11#4#01##",
            "*2*0*11#4#01##",
            "*2*2*12#4#01##",
            "*2*0*12#4#01##",
        ]

    @pytest.mark.asyncio
    async def test_f422_explicit_close_aborts_if_stopped_while_waiting_pulse_stop_write(
        self,
    ) -> None:
        """Explicit-geometry close breaks cleanly if superseded during _async_wait_pulse_stop_written."""
        _gw, area, f11, f12, sent = _setup_f422_scope(
            interface="01",
            explicit_scope_kwargs={
                "open_tilt_position": 50,
                "closed_tilt_positions": [0, 100],
            },
        )
        f11._attr_current_cover_tilt_position = 30
        f12._attr_current_cover_tilt_position = 70
        pending_stop: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        f11._pulse_stop_written = pending_stop

        close_task = asyncio.create_task(area.async_close_cover_tilt())
        await asyncio.sleep(0)
        await area.async_stop_cover_tilt()
        pending_stop.set_result(time.monotonic())
        await close_task

        # Only the stop_cover_tilt frames went out; no close tilt direction frame started!
        assert sent == ["*2*0*11#4#01##", "*2*0*12#4#01##"]

    @pytest.mark.asyncio
    async def test_local_bus_broadcast_tilt_superseded_by_serial_fanout(self) -> None:
        """Entering serial fan-out stops any active local-bus broadcast pulse and pending follow-up."""
        _gw, area, m11, m12, sent = _setup_local_180_scope()
        m11._attr_current_cover_tilt_position = 0
        m12._attr_current_cover_tilt_position = 0

        pulse_entered = asyncio.Event()
        release = asyncio.Event()

        async def _hold_first(_delay: float) -> None:
            if not pulse_entered.is_set():
                pulse_entered.set()
                await release.wait()

        with patch("asyncio.sleep", side_effect=_hold_first):
            # Start a broadcast open pulse on [0, 0]
            await area.async_open_cover_tilt()
            await pulse_entered.wait()
            assert area._is_tilting is True
            assert sent == ["*2*1*1##"]

            # Schedule a dummy pending followup task to verify cancellation too
            area._schedule_tilt_followup(50, 0, area._tilt_request_seq)
            assert area._tilt_followup_task is not None

            # Simulate members diverging (e.g. m12 moved externally to 100) so next open needs serial
            m11._attr_current_cover_tilt_position = 0
            m12._attr_current_cover_tilt_position = 100
            m11._tilt_initial_position = 0
            m12._tilt_initial_position = 100
            m11._tilt_start_time = None
            m12._tilt_start_time = None
            await area.async_open_cover_tilt()
            release.set()

        assert area._tilt_followup_task is None
        assert area._is_tilting is False
        # Broadcast stop sent before per-member serial pulses!
        assert sent == [
            "*2*1*1##",
            "*2*0*1##",
            "*2*1*11##",
            "*2*0*11##",
            "*2*2*12##",
            "*2*0*12##",
        ]
        assert m11.current_cover_tilt_position == 50
        assert m12.current_cover_tilt_position == 50

    @pytest.mark.asyncio
    async def test_local_bus_broadcast_tilt_cancels_member_step1_settle_followup(
        self,
    ) -> None:
        """Broadcast set_cover_tilt_position(0) during Step 1->Step 2 settle cancels Step 2 and aborts fan-out."""
        gw = _make_gateway()
        family = CoverFamily()
        m11 = _make_blind(gw, where="11", tilt_start_angle=-90, tilt_end_angle=90)
        m12 = _make_blind(gw, where="12")
        area = _make_blind(gw, where="1", scope=CoverScope.of("1"), slat_tilt=True)
        assert isinstance(area, MyHOMEScopeCover)
        for cov in (m11, m12, area):
            family.add(cov)
        sent = _wire_instant_futures(gw, echo_to=[area, m11, m12])

        m11._attr_current_cover_tilt_position = None
        m12._attr_current_cover_tilt_position = 0

        settle_entered = asyncio.Event()
        release_settle = asyncio.Event()

        async def _sleep(delay: float) -> None:
            if delay == PRE_MOVE_STOP_SETTLE_DELAY:
                settle_entered.set()
                await release_settle.wait()

        with patch("asyncio.sleep", side_effect=_sleep):
            open_task = asyncio.create_task(area.async_open_cover_tilt())
            await settle_entered.wait()
            assert m11._is_tilting is False
            assert m11.current_cover_tilt_position == 0
            assert m11._tilt_followup_task is not None
            assert sent == ["*2*2*11##", "*2*0*11##"]

            # Commanding tilt_position=0 takes local-bus broadcast no-op path (both at 0):
            # it must still abort the serial fan-out AND cancel m11's pending Step 2!
            await area.async_set_cover_tilt_position(tilt_position=0)
            release_settle.set()
            await open_task
            await m11._async_wait_pulse_end()

        assert m11._tilt_followup_task is None
        assert m11.current_cover_tilt_position == 0
        assert m12.current_cover_tilt_position == 0
        assert sent == ["*2*2*11##", "*2*0*11##"]

    @pytest.mark.asyncio
    async def test_paced_curtain_fanout_loops_abort_on_superseding_command(self) -> None:
        """Paced open, close, stop, and set_cover_position F422 fan-outs break when superseded."""
        _gw, area, f11, f12, sent = _setup_f422_scope(interface="01")
        f11._attr_current_cover_position = f11._start_position = 50
        f12._attr_current_cover_position = f12._start_position = 50

        async def _run_paced_and_interrupt(start_coro, interrupt_coro) -> list[str]:
            sent.clear()
            sleep_hit = asyncio.Event()
            release_sleep = asyncio.Event()

            async def _paced_sleep(_delay: float) -> None:
                sleep_hit.set()
                await release_sleep.wait()

            with patch("custom_components.myhome.cover_scope.PACED_FANOUT_DELAY", 0.5), patch(
                "asyncio.sleep", side_effect=_paced_sleep
            ):
                t1 = asyncio.create_task(start_coro())
                await sleep_hit.wait()
                # Run interrupt with PACED_FANOUT_DELAY=0 so it finishes without hitting _paced_sleep
                with patch("custom_components.myhome.cover_scope.PACED_FANOUT_DELAY", 0.0):
                    await interrupt_coro()
                release_sleep.set()
                await t1
            for cov in (f11, f12):
                cov._cancel_stop_task()
                cov.handle_event(OWNEvent.parse(f"*2*0*{cov._full_where}##"))
            return list(sent)

        # 1. open_cover interrupted by stop_cover -> f12 never receives open (*2*1*12#4#01##)
        frames = await _run_paced_and_interrupt(area.async_open_cover, area.async_stop_cover)
        assert frames == ["*2*1*11#4#01##", "*2*0*11#4#01##", "*2*0*12#4#01##"]

        # 2. close_cover interrupted by stop_cover -> f12 never receives close (*2*2*12#4#01##)
        frames = await _run_paced_and_interrupt(area.async_close_cover, area.async_stop_cover)
        assert frames == ["*2*2*11#4#01##", "*2*0*11#4#01##", "*2*0*12#4#01##"]

        # 3. stop_cover interrupted by open_cover -> f12 never receives stop (*2*0*12#4#01##)
        frames = await _run_paced_and_interrupt(area.async_stop_cover, area.async_open_cover)
        assert frames == ["*2*0*11#4#01##", "*2*1*11#4#01##", "*2*1*12#4#01##"]

        # 4. set_cover_position interrupted by stop_cover -> f12 never receives position move
        f11._attr_current_cover_position = f11._start_position = 50
        f12._attr_current_cover_position = f12._start_position = 50
        frames = await _run_paced_and_interrupt(
            lambda: area.async_set_cover_position(position=80),
            area.async_stop_cover,
        )
        assert frames == ["*2*1*11#4#01##", "*2*0*11#4#01##", "*2*0*12#4#01##"]
