"""Tests for Issue #1051 & PR #1052 Review #2: cover/scope WHO=14 self-heal & reconciliation.

Covers:
1. Replay of @ermanno00's MH201 (3.6.44) + L4671/2 Area 6 (61-64) traces:
   - Immediate `< ECHO_WINDOW` locked rejection (`+39..41 ms *2*0*62##`) disarms window.
   - Post-power-cut unlocked `M=0` relay cutoff (`+61.2 s *2*0*62##`) atomically reconciles
     position (`100 -> 0`, `is_closed=True`, `drift=0.0`) BEFORE clearing `actuator_locked`.
2. @gdluck Review #2 Item 1.3 — Live `F461 2.0.11` + locked actuator `06` reproduction:
   - Area `00` CLOSE (`+186 ms *2*0*00##`, `+190 ms *2*0*06##`, `+228 ms *2*2*00##`, no
     post-move `< ECHO_WINDOW` `*2*0*06##`) followed by external P2P command translations
     (`*2*1000#0*06##`, `*2*1000#1*06##`, `*2*1000#2*06##`, `*2*1000#10#001#1*06##`),
     scope stop translations (`*2*1000#0*00##`), external `*#2*06## -> *2*0*06##` at `+2.0 s`,
     and external `*14*0*62## -> *2*0*62##` re-lock disarm WITHOUT unlocking or changing position.
   - Delayed end-stop timing threshold matrix across `25 s`, `1.6 s`, `70 s` (`M=0` capped at
     `55.0 s`), `travel <= 0` (`simple` / `assumed_state`), and `_advanced` covers.
3. @gdluck Review #2 Item 4.1 — `_reconcile_position_from_scope_end_stop`:
   - `end_stop = elapsed + END_STOP_TOLERANCE >= travel` confirms `0` / `100`, zeroes drift,
     updates Venetian slats, and invokes `on_run_ended("end_stop")` + `on_position_confirmed`.
   - `not end_stop` with known position uses `_slat_lead_time` + `strategy.position_after`,
     accumulates drift bound, updates Venetian slats, and invokes `on_run_ended("stop")`
     (including custom strategy returning `None`).
   - `not end_stop` with unknown position (`_attr_current_cover_position is None`) preserves
     `None` position and `is_closed=None` (#795) while still turning Venetian slats.
4. @gdluck Review #2 Item 4.2 — `MyHOMEScopeCover` wire write timestamp:
   - Arms `_note_scope_run_for_unconfirmed` in a `done_callback` on wire completion (`float`/`int`
     write timestamp, non-numeric `bool`/`None` fallback to `time.monotonic()`), never at enqueue
     time, and skips cancelled, failed, or superseded Futures while supporting non-Future sends.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from OWNd.message import OWNActuatorLockCommand, OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import (
    CONF_ADVANCED_SHUTTER,
    CONF_PLATFORMS,
    CONF_SLAT_TILT,
    CONF_SLAT_TIME,
    CONF_STRATEGY,
    CONF_TRAVEL_TIME,
    CONF_WHERE,
    DOMAIN,
)
from custom_components.myhome.cover import (
    PLATFORM as COVER_PLATFORM,
)
from custom_components.myhome.cover import (
    MyHOMECover,
)
from custom_components.myhome.cover import (
    async_setup_entry as async_setup_cover,
)
from custom_components.myhome.cover_scope import MyHOMEScopeCover
from custom_components.myhome.cover_strategies.timed import TimedCurtainStrategy
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from tests.conftest import attach_platform, bind_entity


def _make_gateway(
    hass: HomeAssistant,
    *,
    model: str = "F461",
    mac: str = "00:03:50:10:52:01",
    platforms: dict[str, dict[str, Any]] | None = None,
) -> tuple[MockConfigEntry, MyHOMEGatewayHandler]:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.52",
            CONF_PORT: 20000,
            CONF_PASSWORD: "secret",
            CONF_MAC: mac,
            CONF_NAME: model,
        },
        options={},
        unique_id=mac,
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(
        hass,
        entry,
        generate_events=False,
        broadcast_resync=False,
    )
    handler.is_connected = True
    handler._available = True
    handler._event_session_ready.set()
    handler._initial_discovery_done.set()
    runtime = MyHOMERuntimeData(
        gateway=handler,
        platforms=platforms or {},
    )
    entry.runtime_data = runtime
    hass.data.setdefault(DOMAIN, {})[mac] = {
        "entity": handler,
        CONF_PLATFORMS: runtime.platforms,
    }
    return entry, handler


async def _setup_covers(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    handler: MyHOMEGatewayHandler,
) -> dict[str, Any]:
    added: list[Any] = []

    def _add(entities: list[Any], _update: bool = False) -> None:
        added.extend(entities)

    with patch("custom_components.myhome.cover.async_dispatcher_connect", return_value=lambda: None):
        await async_setup_cover(hass, entry, _add)

    by_key: dict[str, Any] = {}
    for ent in added:
        ent.hass = hass
        key = getattr(ent, "_full_where", ent._where)
        ent.entity_id = f"cover.test_{key.replace('#', '_')}"
        attach_platform(ent, entry)
        ent.async_write_ha_state = MagicMock()
        ent.async_schedule_update_ha_state = MagicMock()
        if isinstance(ent, MyHOMECover):
            ent._poll_on_add = False
        bind_entity(hass, ent, gateway=handler)
        ent._register_availability_listener()
        by_key[key] = ent
    return by_key


@pytest.mark.asyncio
async def test_ermanno00_mh201_area6_trace_and_atomic_end_stop_reconcile(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay #1051 MH201 (3.6.44) + L4671/2 Area 6 trace & verify atomic state publication."""
    now_val = 1000.0
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", lambda: now_val)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time.monotonic", lambda: now_val)

    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:52:10",
        platforms={
            COVER_PLATFORM: {
                "61": {CONF_WHERE: "61", CONF_NAME: "Shutter 61", CONF_TRAVEL_TIME: 25},
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
                "6": {CONF_WHERE: "6", CONF_NAME: "Area 6", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    c61: MyHOMECover = covers["61"]
    c62: MyHOMECover = covers["62"]
    area6: MyHOMEScopeCover = covers["6"]

    for cov in (c61, c62):
        cov._attr_current_cover_position = 100
        cov._start_position = 100
        cov._attr_is_closed = False

    # Lock 62 (*14*0*62## -> *2*0*62##)
    assert handler._actuator_locks.observe(OWNActuatorLockCommand.parse("*14*0*62##")) is True
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is True

    # Area 6 OPEN -> +40ms locked 62 rejects with *2*0*62## -> disarms window immediately
    for ent in (c61, c62, area6):
        ent.handle_event(OWNEvent.parse("*2*1*6##"))
    assert c62._scope_run_active_until is not None
    now_val += 0.04
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62._scope_run_active_until is None
    assert c62.actuator_locked is True

    # +12.1s Area 6 STOP -> +39ms locked 62 replies *2*0*62## -> stays locked at 100%
    now_val += 12.1
    for ent in (c61, c62, area6):
        ent.handle_event(OWNEvent.parse("*2*0*6##"))
    now_val += 0.039
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is True
    assert c62.current_cover_position == 100

    # External *14*0*62## re-lock on MH201 emitting *2*0*62## 5.0 s after an un-answered scope move
    # (e.g. if a bus glitch dropped the +40ms reply) STILL disarms without unlocking (< 24.5 s)!
    now_val += 2.0
    c62.handle_event(OWNEvent.parse("*2*2*6##"))
    assert c62._scope_run_active_until is not None
    now_val += 5.0
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62._scope_run_active_until is None
    assert c62.actuator_locked is True
    assert c62.current_cover_position == 100

    # Bus power cut wiped volatile RAM lock on 62; Area 6 CLOSE runs 62 to M=0 cutoff (+61.2 s):
    # every state write after unlock already reflects position=0, is_closed=True!
    snapshots: list[tuple[bool | None, int | None, bool | None]] = []

    def _spy_publish(*_args: Any, **_kwargs: Any) -> None:
        snapshots.append((c62.actuator_locked, c62.current_cover_position, c62.is_closed))

    c62.async_schedule_update_ha_state = MagicMock(side_effect=_spy_publish)
    now_val += 100.0
    for ent in (c61, c62, area6):
        ent.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 61.2
    c62.handle_event(OWNEvent.parse("*2*0*62##"))

    assert c62.actuator_locked is False
    assert handler._actuator_locks.is_locked("62") is False
    assert c62.current_cover_position == 0
    assert c62.is_closed is True
    assert c62._position_drift_bound == 0.0
    assert c62.extra_state_attributes["last_run_seconds"] == 61.2
    assert c62.extra_state_attributes["last_run_direction"] == "close"
    unlocked_snapshots = [s for s in snapshots if s[0] is False]
    assert unlocked_snapshots
    assert all(pos == 0 and closed is True for _lck, pos, closed in unlocked_snapshots)

    await handler.close_listener()


@pytest.mark.asyncio
async def test_f461_live_area00_locked_06_command_translations_and_external_polls(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review #2 Item 1.3: Reproduce live F461 2.0.11 + locked actuator 06 trace.

    On F461, Area 00 CLOSE (*2*2*00##) emits:
      +186ms *2*0*00##, +190ms *2*0*06## (before *2*2*00##), +228ms *2*2*00##,
      and NO < ECHO_WINDOW *2*0*06## after *2*2*00##.
    Subsequent external P2P command translations (*2*1000#0/1/2/10*06##), scope stop
    translations (*2*1000#0*00##), external *#2*06## -> *2*0*06## polls, and mid-window
    per-actuator stops (< 24.5 s) MUST disarm without unlocking or corrupting position.
    """
    now_val = 3000.0
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", lambda: now_val)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time.monotonic", lambda: now_val)

    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:52:20",
        platforms={
            COVER_PLATFORM: {
                "06": {CONF_WHERE: "06", CONF_NAME: "Shutter 06", CONF_TRAVEL_TIME: 25},
                "00": {CONF_WHERE: "00", CONF_NAME: "Area 00", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    c06: MyHOMECover = covers["06"]
    area00: MyHOMEScopeCover = covers["00"]

    c06._attr_current_cover_position = 100
    c06._start_position = 100
    c06._attr_is_closed = False
    handler._actuator_locks.set_point_lock("06", None, True, observed=True)

    def _replay_f461_area00_close() -> None:
        nonlocal now_val
        now_val += 0.186
        area00.handle_event(OWNEvent.parse("*2*0*00##"))
        c06.handle_event(OWNEvent.parse("*2*0*00##"))
        now_val += 0.004  # +190ms: *2*0*06## arrives BEFORE *2*2*00##
        c06.handle_event(OWNEvent.parse("*2*0*06##"))
        now_val += 0.038  # +228ms: *2*2*00## arms scope window, no *2*0*06## follows
        area00.handle_event(OWNEvent.parse("*2*2*00##"))
        c06.handle_event(OWNEvent.parse("*2*2*00##"))
        assert c06._scope_run_active_until is not None

    # 1. Live F461 reproduction at +2.0 s: external P2P STOP (*2*1000#0*06## + *2*0*06##)
    _replay_f461_area00_close()
    now_val += 2.0
    c06.handle_event(OWNEvent.parse("*2*1000#0*06##"))
    assert c06._scope_run_active_until is None
    now_val += 0.04
    c06.handle_event(OWNEvent.parse("*2*0*06##"))
    assert c06.actuator_locked is True
    assert c06.current_cover_position == 100

    # 2. Even at +25.0 s (>= 24.5 s!), *2*1000#0*06##, *2*1000#1*06##, *2*1000#2*06##, and
    #    advanced keypad *2*1000#10#001#1*06## disarm BEFORE the trailing *2*0*06## arrives!
    for trans_frame in (
        "*2*1000#0*06##",
        "*2*1000#1*06##",
        "*2*1000#2*06##",
        "*2*1000#10#001#1*06##",
    ):
        _replay_f461_area00_close()
        now_val += 25.0
        c06.handle_event(OWNEvent.parse(trans_frame))
        assert c06._scope_run_active_until is None
        now_val += 0.04
        c06.handle_event(OWNEvent.parse("*2*0*06##"))
        assert c06.actuator_locked is True
        assert c06.current_cover_position == 100

    # 3. Scope STOP command translation (*2*1000#0*00##) also disarms _scope_run_active_until
    _replay_f461_area00_close()
    now_val += 25.0
    c06.handle_event(OWNEvent.parse("*2*1000#0*00##"))
    assert c06._scope_run_active_until is None
    now_val += 0.04
    c06.handle_event(OWNEvent.parse("*2*0*06##"))
    assert c06.actuator_locked is True
    assert c06.current_cover_position == 100

    # 4. External TCP client sending *#2*06## -> *2*0*06## (no 1000# translation, not in HA pool)
    #    at +2.0 s AND at +24.49 s disarms without unlocking or changing position!
    for delay_s in (2.0, 24.49):
        _replay_f461_area00_close()
        now_val += delay_s
        c06.handle_event(OWNEvent.parse("*2*0*06##"))
        assert c06._scope_run_active_until is None
        assert c06.actuator_locked is True
        assert c06.current_cover_position == 100
        # Subsequent *2*0*06## after disarm also stays locked at 100%
        now_val += 25.0
        c06.handle_event(OWNEvent.parse("*2*0*06##"))
        assert c06.actuator_locked is True
        assert c06.current_cover_position == 100

    # 5. At +24.50 s (travel - END_STOP_TOLERANCE = 24.5 s), genuine physical end-stop self-heals!
    _replay_f461_area00_close()
    now_val += 24.50
    c06.handle_event(OWNEvent.parse("*2*0*06##"))
    assert c06.actuator_locked is False
    assert c06.current_cover_position == 0
    assert c06.is_closed is True
    assert c06._position_drift_bound == 0.0

    await handler.close_listener()


@pytest.mark.asyncio
async def test_delayed_end_stop_threshold_matrix_fast_long_simple_and_advanced(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review #2 Item 1.3: Verify min_elapsed across 1.6 s fast, 70 s M=0-capped, simple, and advanced covers."""
    now_val = 5000.0
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", lambda: now_val)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time.monotonic", lambda: now_val)

    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:52:30",
        platforms={
            COVER_PLATFORM: {
                "11": {CONF_WHERE: "11", CONF_NAME: "Fast 11", CONF_TRAVEL_TIME: 2},
                "12": {CONF_WHERE: "12", CONF_NAME: "Long 12", CONF_TRAVEL_TIME: 70},
                "13": {CONF_WHERE: "13", CONF_NAME: "Simple 13", CONF_STRATEGY: "simple"},
                "14": {CONF_WHERE: "14", CONF_NAME: "Adv 14", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    fast11: MyHOMECover = covers["11"]
    long12: MyHOMECover = covers["12"]
    simp13: MyHOMECover = covers["13"]
    adv14: MyHOMECover = covers["14"]

    # 1. Fast 1.6 s shutter: min(1.6 - 0.5, 55.0) = 1.1 -> clamped up to ECHO_WINDOW (1.5 s)
    fast11._travel_time_up = 1.6
    fast11._travel_time_down = 1.6
    fast11._attr_current_cover_position = 0
    fast11._start_position = 0
    fast11._attr_is_closed = True
    handler._actuator_locks.set_point_lock("11", None, True, observed=True)

    fast11.handle_event(OWNEvent.parse("*2*1*1##"))
    now_val += 1.49
    fast11.handle_event(OWNEvent.parse("*2*0*11##"))
    assert fast11.actuator_locked is True
    assert fast11.current_cover_position == 0

    fast11.handle_event(OWNEvent.parse("*2*1*1##"))
    now_val += 1.50
    fast11.handle_event(OWNEvent.parse("*2*0*11##"))
    assert fast11.actuator_locked is False
    assert fast11.current_cover_position == 100
    assert fast11.is_closed is False

    # 2. Long 70 s shutter capped by M=0 (~60 s relay-hold): requires >= 55.0 s
    long12._attr_current_cover_position = 100
    long12._start_position = 100
    long12._attr_is_closed = False
    long12._position_drift_bound = 0.0
    handler._actuator_locks.set_point_lock("12", None, True, observed=True)

    long12.handle_event(OWNEvent.parse("*2*2*1##"))
    now_val += 54.9
    long12.handle_event(OWNEvent.parse("*2*0*12##"))
    assert long12.actuator_locked is True
    assert long12.current_cover_position == 100

    long12.handle_event(OWNEvent.parse("*2*2*1##"))
    now_val += 60.0
    long12.handle_event(OWNEvent.parse("*2*0*12##"))
    assert long12.actuator_locked is False
    # 60.0 + 0.5 < 70.0 -> not end_stop -> interpolated 100 - round(60/70*100) = 14, drift accumulated!
    assert long12.current_cover_position == 14
    assert long12.is_closed is False
    assert long12._position_drift_bound == pytest.approx(0.5 + 0.15 * 60.0)

    # 3. Simple (assumed_state, travel <= 0) cover: requires >= 55.0 s
    simp13._attr_is_closed = False
    handler._actuator_locks.set_point_lock("13", None, True, observed=True)

    simp13.handle_event(OWNEvent.parse("*2*2*1##"))
    now_val += 30.0
    simp13.handle_event(OWNEvent.parse("*2*0*13##"))
    assert simp13.actuator_locked is True
    assert simp13.is_closed is False

    simp13.handle_event(OWNEvent.parse("*2*2*1##"))
    now_val += 55.0
    simp13.handle_event(OWNEvent.parse("*2*0*13##"))
    assert simp13.actuator_locked is False
    assert simp13.is_closed is True

    # 4. Advanced (Dim 10) cover: < 55.0 s bare *2*0*14## keeps locked; SHUTTER_INFO=12 at 60 s keeps locked;
    #    bare *2*0*14## at 60 s clears lock without fabricating dead-reckoned position.
    adv14._attr_current_cover_position = 55
    handler._actuator_locks.set_point_lock("14", None, True, observed=True)
    adv14.handle_event(OWNEvent.parse("*2*2*1##"))
    now_val += 20.0
    adv14.handle_event(OWNEvent.parse("*2*0*14##"))
    assert adv14.actuator_locked is True

    adv14.handle_event(OWNEvent.parse("*2*2*1##"))
    now_val += 60.0
    adv14.handle_event(OWNEvent.parse("*#2*14*10*10*55*001*12##"))
    assert adv14.actuator_locked is True

    adv14.handle_event(OWNEvent.parse("*2*2*1##"))
    now_val += 60.0
    adv14.handle_event(OWNEvent.parse("*2*0*14##"))
    assert adv14.actuator_locked is False
    assert adv14.current_cover_position == 55

    await handler.close_listener()


@pytest.mark.asyncio
async def test_reconcile_position_from_scope_end_stop_venetian_unknown_and_strategy_hooks(
    hass: HomeAssistant,
) -> None:
    """Review #2 Item 4.1: Verify end_stop, partial Venetian lead, unknown position (#795), and strategy hooks."""
    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:52:40",
        platforms={
            COVER_PLATFORM: {
                "21": {
                    CONF_WHERE: "21",
                    CONF_NAME: "Venetian 70s",
                    CONF_TRAVEL_TIME: 70,
                    CONF_SLAT_TILT: True,
                    CONF_SLAT_TIME: 2.0,
                },
                "22": {
                    CONF_WHERE: "22",
                    CONF_NAME: "Venetian Fast",
                    CONF_TRAVEL_TIME: 2,
                    CONF_SLAT_TILT: True,
                    CONF_SLAT_TIME: 1.8,
                },
                "23": {
                    CONF_WHERE: "23",
                    CONF_NAME: "Timed 25s",
                    CONF_TRAVEL_TIME: 25,
                },
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    ven70: MyHOMECover = covers["21"]
    ven_fast: MyHOMECover = covers["22"]
    timed25: MyHOMECover = covers["23"]

    # 1. Partial run (`not end_stop`) on 70 s Venetian blind with KNOWN position:
    #    curtain_travel = 70 - 2 = 68 s; lead from tilt=100 on close = 2.0 s;
    #    60 s run spends 2.0 s turning slats (100 -> 0) and 58.0 s moving curtain:
    #    100 - round(58 / 68 * 100) = 15 (NOT 14 from naive 60/70!).
    ven70._attr_current_cover_position = 100
    ven70._start_position = 100
    ven70._attr_is_closed = False
    ven70._attr_current_cover_tilt_position = 100
    ven70._position_drift_bound = 0.0
    with (
        patch.object(ven70._strategy, "on_run_ended", wraps=ven70._strategy.on_run_ended) as spy_ended,
        patch.object(
            ven70._strategy,
            "on_position_confirmed",
            wraps=ven70._strategy.on_position_confirmed,
        ) as spy_confirmed,
    ):
        ven70._reconcile_position_from_scope_end_stop(160.0, 100.0, False)
        assert ven70.current_cover_position == 15
        assert ven70._start_position == 15
        assert ven70.is_closed is False
        assert ven70.current_cover_tilt_position == 0
        assert ven70._position_drift_bound == pytest.approx(0.5 + 0.15 * 60.0)
        spy_ended.assert_called_once_with(ven70, "stop", 15, 160.0)
        spy_confirmed.assert_not_called()

    # 2. Partial run (`not end_stop`) on 70 s Venetian blind with UNKNOWN position (#795):
    #    _attr_current_cover_position is None (even if _attr_is_closed was False from restored "open")
    #    -> keeps _attr_current_cover_position=None and sets _attr_is_closed=None, while updating slats!
    ven70._attr_current_cover_position = None
    ven70._start_position = None
    ven70._attr_is_closed = False
    ven70._attr_current_cover_tilt_position = 0
    ven70._position_drift_bound = 1.0
    ven70._reconcile_position_from_scope_end_stop(260.0, 200.0, True)
    assert ven70.current_cover_position is None
    assert ven70._start_position is None
    assert ven70.is_closed is None
    assert ven70._position_drift_bound is None
    assert ven70.current_cover_tilt_position == 100

    # 3. Full end_stop (`elapsed + END_STOP_TOLERANCE >= travel`) from UNKNOWN position on Venetian:
    #    even when elapsed (1.6 s) < slat_time (1.8 s) on a 2.0 s cover (`1.6 + 0.5 >= 2.0`),
    #    end_stop anchors position=100, tilt=100, drift=0.0, and calls on_position_confirmed!
    ven_fast._attr_current_cover_position = None
    ven_fast._start_position = None
    ven_fast._attr_is_closed = None
    ven_fast._attr_current_cover_tilt_position = 0
    with (
        patch.object(
            ven_fast._strategy, "on_run_ended", wraps=ven_fast._strategy.on_run_ended
        ) as spy_end2,
        patch.object(
            ven_fast._strategy,
            "on_position_confirmed",
            wraps=ven_fast._strategy.on_position_confirmed,
        ) as spy_conf2,
    ):
        ven_fast._reconcile_position_from_scope_end_stop(301.6, 300.0, True)
        assert ven_fast.current_cover_position == 100
        assert ven_fast._start_position == 100
        assert ven_fast.is_closed is False
        assert ven_fast.current_cover_tilt_position == 100
        assert ven_fast._position_drift_bound == 0.0
        spy_end2.assert_called_once_with(ven_fast, "end_stop", 100, 301.6)
        spy_conf2.assert_called_once_with(ven_fast, 100, "end_stop")

    # 4. Custom strategy returning None from position_after on partial run resets position & drift to None
    class _UnknownMidRunStrategy(TimedCurtainStrategy):
        def position_after(
            self,
            start: int,
            elapsed: float,
            direction: str,
            *,
            entity: Any = None,
            lead: float | None = None,
        ) -> int | None:
            return None

    timed25._strategy = _UnknownMidRunStrategy(travel_time=25.0)
    timed25._attr_current_cover_position = 80
    timed25._start_position = 80
    timed25._attr_is_closed = False
    timed25._position_drift_bound = 0.0
    timed25._reconcile_position_from_scope_end_stop(410.0, 400.0, False)
    assert timed25.current_cover_position is None
    assert timed25._start_position is None
    assert timed25.is_closed is None
    assert timed25._position_drift_bound is None

    # 5. Degenerate travel <= 0 on non-assumed strategy is a clean no-op
    timed25._attr_current_cover_position = 50
    timed25._start_position = 50
    with patch.object(timed25, "_travel_for", return_value=0.0):
        timed25._reconcile_position_from_scope_end_stop(510.0, 500.0, False)
    assert timed25.current_cover_position == 50

    await handler.close_listener()


@pytest.mark.asyncio
async def test_scope_cover_arms_unconfirmed_window_on_wire_write_future_completion(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review #2 Item 4.2: MyHOMEScopeCover arms _note_scope_run_for_unconfirmed on wire write, not enqueue."""
    now_val = 8000.0
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", lambda: now_val)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time.monotonic", lambda: now_val)

    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:52:50",
        platforms={
            COVER_PLATFORM: {
                "62": {CONF_WHERE: "62", CONF_NAME: "Locked 62", CONF_TRAVEL_TIME: 25},
                "64": {CONF_WHERE: "64", CONF_NAME: "Locked Dim10 64", CONF_ADVANCED_SHUTTER: True},
                "6": {CONF_WHERE: "6", CONF_NAME: "Area 6", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    c62: MyHOMECover = covers["62"]
    c64: MyHOMECover = covers["64"]
    area6: MyHOMEScopeCover = covers["6"]

    c62._attr_current_cover_position = 100
    c62._start_position = 100
    c62._attr_is_closed = False
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    handler._actuator_locks.set_point_lock("64", None, True, observed=True)

    loop = asyncio.get_running_loop()

    # 1. Cancelled Future after enqueue -> NEVER arms _note_scope_run_for_unconfirmed
    fut_cancel: asyncio.Future[Any] = loop.create_future()
    handler.send = AsyncMock(return_value=fut_cancel)
    await area6.async_close_cover()
    assert c62._scope_run_started_at is None
    assert c62._scope_run_active_until is None
    fut_cancel.cancel()
    await asyncio.sleep(0)
    assert c62._scope_run_started_at is None
    assert c62._scope_run_active_until is None

    # 2. Failed Future after enqueue -> consumes exception & NEVER arms _note_scope_run_for_unconfirmed
    fut_err: asyncio.Future[Any] = loop.create_future()
    handler.send = AsyncMock(return_value=fut_err)
    await area6.async_close_cover()
    assert c62._scope_run_active_until is None
    fut_err.set_exception(RuntimeError("command socket dropped"))
    await asyncio.sleep(0)
    assert c62._scope_run_started_at is None
    assert c62._scope_run_active_until is None

    # 3. Superseded scope run (async_stop_cover called before queued move Future resolves) -> does NOT arm
    fut_superseded: asyncio.Future[Any] = loop.create_future()
    fut_stop: asyncio.Future[Any] = loop.create_future()
    handler.send = AsyncMock(side_effect=[fut_superseded, fut_stop])
    await area6.async_close_cover()
    assert c62._scope_run_active_until is None
    await area6.async_stop_cover()
    fut_superseded.set_result(now_val + 1.0)
    fut_stop.set_result(now_val + 1.1)
    await asyncio.sleep(0)
    assert c62._scope_run_active_until is None

    # 4. Queued Future resolving 6.0 s after enqueue with wire monotonic float timestamp:
    #    - Not armed while queued at t=8000.0
    #    - Armed at wire_ts=8006.0 when written completes
    #    - M=0 cutoff 61.2 s after wire write (t=8067.2, which is > 8000+65 if anchored at enqueue!)
    #      falls inside [8006.0 + 24.5, 8006.0 + 65.0] and self-heals cleanly!
    fut_wire: asyncio.Future[Any] = loop.create_future()
    handler.send = AsyncMock(return_value=fut_wire)
    await area6.async_close_cover()
    assert c62._scope_run_started_at is None
    assert c62._scope_run_active_until is None

    now_val += 6.0
    wire_ts = now_val
    fut_wire.set_result(wire_ts)
    await asyncio.sleep(0)
    assert c62._scope_run_started_at == wire_ts
    assert c62._scope_run_opening is False
    assert c62._scope_run_active_until == pytest.approx(wire_ts + 65.0)
    assert c64._scope_run_started_at == wire_ts

    # Also verify async_stop_cover disarms both c62 (non-advanced) and c64 (advanced)
    fut_stop2: asyncio.Future[Any] = loop.create_future()
    fut_stop2.set_result(now_val)
    handler.send = AsyncMock(return_value=fut_stop2)
    await area6.async_stop_cover()
    assert c62._scope_run_active_until is None
    assert c64._scope_run_active_until is None

    # Re-run queued delayed wire write through to +61.2 s M=0 cutoff self-heal
    fut_wire2: asyncio.Future[Any] = loop.create_future()
    handler.send = AsyncMock(return_value=fut_wire2)
    enqueue_ts = now_val
    await area6.async_close_cover()
    assert c62._scope_run_active_until is None
    now_val = enqueue_ts + 6.0
    fut_wire2.set_result(now_val)
    await asyncio.sleep(0)
    now_val += 61.2  # 67.2 s after enqueue, 61.2 s after wire write!
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is False
    assert c62.current_cover_position == 0
    assert c62.is_closed is True

    # 5. Future resolving to bool `True` (isinstance(True, int)!) falls back to time.monotonic(), NOT 1.0!
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    fut_bool: asyncio.Future[Any] = loop.create_future()
    handler.send = AsyncMock(return_value=fut_bool)
    await area6.async_open_cover()
    now_val += 2.5
    fut_bool.set_result(True)
    await asyncio.sleep(0)
    assert c62._scope_run_started_at == pytest.approx(now_val)
    assert c62._scope_run_opening is True

    # 6. Non-Future return value from gateway.send (e.g. None) arms synchronously at time.monotonic()
    c62._clear_scope_run_window()
    now_val += 5.0
    handler.send = AsyncMock(return_value=None)
    await area6.async_open_cover()
    assert c62._scope_run_started_at == pytest.approx(now_val)
    assert c62._scope_run_opening is True

    await handler.close_listener()
