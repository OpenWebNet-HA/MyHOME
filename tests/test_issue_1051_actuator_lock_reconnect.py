"""Tests for Issue #1051 / PR #1052: WHO=14 actuator lock reconnect resync & delayed scope self-heal.

Covers:
1. Replay of @ermanno00's MH201 (3.6.44) + L4671/2 Area 6 (61-64) logs and Review #2 `1.3`/`4.1`
   delayed scope end-stop self-heal & false-positive guards.
2. Dimension 10 (`F401` / `K4672M2S`) reconnect re-read (`*#2*<WHERE>*10##`), strictly gated to
   gateways supporting WHO 2 Dimension 10 (`3488`, `F454`, `F459`, `F460`, `F461`, `MH202`,
   `MyHomeServer1`, `MH201`, `L4686SDK`) with `WHO = 2` TX allowed (`2 not in remote_blocked_who`),
   explicitly excluding `F455` and legacy `bt_luci` (`H4684`, `MH200`, `F453`, `F453AV`, `MH200N`).
3. Opt-in `reapply_actuator_locks=True` gateway option:
   - Startup re-application before bus sweep via `self._lock_resync_task`, immediate task/Future
     cancellation on mid-startup disconnect, and unsent `startup_keys` preservation.
   - Explicit WHO 14 unlock (`*14*1*...##` or `clear_lock_from_actuation`) discarding keys from
     `_deferred_startup_lock_keys` while sweep `SHUTTER_INFO=0` (`set_point_lock`) does not.
   - WHO 14 TX capability gating (`WHO14_COMMANDS_REFUSED` including `L4686SDK`, remote-LAN `F460`
     `BlockWho`, and `#1032` `_who14_secondary()` Tier 1 / Tier 3 alignment).
   - In-band & mid-sweep reconnect handling, including real `OWNd` loopback TCP test.
4. Options flow visibility (hidden on `secondary` / `standby` followers while preserving stored
   values) and persistence for `CONF_REAPPLY_ACTUATOR_LOCKS`.
5. Multi-gateway edge cases: secondary-before-primary boot race, warm-standby simultaneous-outage
   / active-failover race, and unregistered locked keys ownership when WHOs are split.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from OWNd.connection import OWNEventSession, OWNGateway
from OWNd.message import OWNActuatorLockCommand, OWNActuatorLockEvent, OWNEvent
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.myhome.cover as cover_module
from custom_components.myhome import button as button_mod
from custom_components.myhome.const import (
    CONF_ADDRESS,
    CONF_ADVANCED_SHUTTER,
    CONF_BROADCAST_RESYNC,
    CONF_BUS_INTERFACE,
    CONF_BUS_TOPOLOGY,
    CONF_DELEGATED_WHOS,
    CONF_GATEWAY_ROLE,
    CONF_GENERATE_EVENTS,
    CONF_MEMBERS,
    CONF_OWN_PASSWORD,
    CONF_PLATFORMS,
    CONF_PRIMARY_GATEWAY,
    CONF_REAPPLY_ACTUATOR_LOCKS,
    CONF_SLAT_TILT,
    CONF_SLAT_TIME,
    CONF_STRATEGY,
    CONF_TRANSITION_MODE,
    CONF_TRAVEL_TIME,
    CONF_WHERE,
    CONF_WHO,
    CONF_WORKER_COUNT,
    DOMAIN,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    ROLE_STANDBY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.cover import (
    PLATFORM as COVER_PLATFORM,
)
from custom_components.myhome.cover import (
    MyHOMECover,
    MyHOMEScopeCover,
)
from custom_components.myhome.cover import (
    async_setup_entry as async_setup_cover,
)
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.expose import ExposeBinding, ExposeManager
from custom_components.myhome.gateway import (
    WHO2_DIM10_REQUEST_SUPPORTED,
    WHO14_COMMANDS_REFUSED,
    MyHOMEGatewayHandler,
)
from custom_components.myhome.light import MyHOMELight
from custom_components.myhome.topology import (
    gateway_delegatable_whos,
    peer_handles_who,
    peer_handles_who_tx,
)
from tests.conftest import attach_platform, bind_entity


def _make_gateway(
    hass: HomeAssistant,
    *,
    model: str = "MH201",
    mac: str = "00:03:50:10:51:01",
    host: str = "192.0.2.51",
    platforms: dict[str, dict[str, Any]] | None = None,
    expose: dict[str, dict[str, Any]] | None = None,
    options: dict[str, Any] | None = None,
    reapply_actuator_locks: bool = False,
) -> tuple[MockConfigEntry, MyHOMEGatewayHandler]:
    entry_opts = dict(options or {})
    if reapply_actuator_locks and CONF_REAPPLY_ACTUATOR_LOCKS not in entry_opts:
        entry_opts[CONF_REAPPLY_ACTUATOR_LOCKS] = True
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: host,
            CONF_PORT: 20000,
            CONF_PASSWORD: "secret",
            CONF_MAC: mac,
            CONF_NAME: model,
        },
        options=entry_opts,
        unique_id=mac,
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(
        hass,
        entry,
        generate_events=False,
        broadcast_resync=False,
        reapply_actuator_locks=reapply_actuator_locks,
    )
    handler.is_connected = True
    handler._available = True
    handler._event_session_ready.set()
    handler._initial_discovery_done.set()
    runtime = MyHOMERuntimeData(
        gateway=handler,
        platforms=platforms or {},
    )
    if expose:
        exp_mgr = ExposeManager(hass, entry, handler)
        exp_mgr.bindings = [
            ExposeBinding(
                who=int(cfg[CONF_WHO]),
                where=str(cfg[CONF_WHERE]),
                entity_id=f"cover.virtual_{cfg[CONF_WHERE]}",
            )
            for cfg in expose.values()
        ]
        runtime.expose_manager = exp_mgr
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


def _make_light(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    handler: MyHOMEGatewayHandler,
    where: str,
    *,
    interface: str | None = None,
) -> MyHOMELight:
    light = MyHOMELight(
        hass=hass,
        name=f"Light {where}",
        entity_name=None,
        device_id=f"{where}#4#{interface}" if interface else where,
        who="1",
        where=where,
        interface=interface,
        manufacturer="BTicino",
        model="F411/4",
        gateway=handler,
        icon="mdi:lightbulb",
        icon_on="mdi:lightbulb-on",
        dimmable=False,
    )
    light.hass = hass
    light.entity_id = f"light.test_{where}"
    attach_platform(light, entry)
    light.async_write_ha_state = MagicMock()
    light.async_schedule_update_ha_state = MagicMock()
    bind_entity(hass, light, gateway=handler)
    light._register_availability_listener()
    return light


@pytest.mark.asyncio
async def test_ermanno00_mh201_area6_gateway_restart_and_bus_power_cut_self_heal(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay #1051 MH201 (3.6.44) Area 6 (61-64) logs:

    - Test 1 (gateway-only restart): lock survives, `*#14*` is never polled, area
      open/stop/close (`*2*0*6##` -> `+39 ms *2*0*62##`) never falsely unlocks `62`.
    - Long outage (bus power cut, `reapply_actuator_locks=False`): stale lock on `62`
      self-heals when unlocked `62` finishes moving with Area 6 (`*2*2*6##` -> `+61.2 s`
      `*2*0*62##`) and reconciles position from `100` to `0` (`closed`).
    """
    now_val = 1000.0
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", lambda: now_val)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time.monotonic", lambda: now_val)

    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:51:10",
        platforms={
            COVER_PLATFORM: {
                "61": {CONF_WHERE: "61", CONF_NAME: "Shutter 61", CONF_TRAVEL_TIME: 25},
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
                "63": {CONF_WHERE: "63", CONF_NAME: "Shutter 63", CONF_TRAVEL_TIME: 25},
                "64": {CONF_WHERE: "64", CONF_NAME: "Shutter 64", CONF_TRAVEL_TIME: 25},
                "6": {CONF_WHERE: "6", CONF_NAME: "Area 6", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    c61: MyHOMECover = covers["61"]
    c62: MyHOMECover = covers["62"]
    c63: MyHOMECover = covers["63"]
    c64: MyHOMECover = covers["64"]
    area6: MyHOMEScopeCover = covers["6"]

    for cov in (c61, c62, c63, c64):
        cov._attr_current_cover_position = 100
        cov._start_position = 100
        cov._attr_is_closed = False

    # 22:52:31: Lock 62 (*14*0*62## ACK -> *2*0*62##)
    assert handler._actuator_locks.observe(OWNActuatorLockCommand.parse("*14*0*62##")) is True
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is True
    assert c62.current_cover_position == 100

    # 22:53:19 -> 22:53:31: Area 6 OPEN -> +40ms locked 62 replies *2*0*62## -> +12s Area 6 STOP
    # -> +39ms locked 62 replies *2*0*62##! Must NOT unlock 62!
    for ent in (c61, c62, c63, c64, area6):
        ent.handle_event(OWNEvent.parse("*2*1*6##"))
    now_val += 0.04
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is True

    now_val += 12.10
    for ent in (c61, c62, c63, c64, area6):
        ent.handle_event(OWNEvent.parse("*2*0*6##"))
    now_val += 0.039
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is True
    assert c62.current_cover_position == 100

    # 22:53:32 -> 22:54:33: Area 6 CLOSE -> +41ms locked 62 replies *2*0*62## -> +61.2s 61/63/64 stop
    now_val += 1.05
    for ent in (c61, c62, c63, c64, area6):
        ent.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 0.041
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    now_val += 61.22
    c61.handle_event(OWNEvent.parse("*2*0*61##"))
    c63.handle_event(OWNEvent.parse("*2*0*63##"))
    c64.handle_event(OWNEvent.parse("*2*0*64##"))
    assert c62.actuator_locked is True
    assert c62.current_cover_position == 100

    # Test 1: Gateway-only restart (reapply_actuator_locks=False) -> zero *#14* or *14*0* sent; lock kept!
    sent_cmds: list[str] = []
    sent_reqs: list[str] = []
    handler.send = AsyncMock(side_effect=lambda cmd, **_kw: sent_cmds.append(str(cmd)))
    handler.send_status_request = AsyncMock(side_effect=lambda req: sent_reqs.append(str(req)))

    handler._on_event_connection_state_change(False)
    handler._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert sent_cmds == []
    assert sent_reqs == []
    assert c62.actuator_locked is True

    # After gateway-only restart, Area 6 CLOSE + +30ms *2*0*62## still keeps 62 locked at 100%
    now_val += 140.0
    for ent in (c61, c62, c63, c64, area6):
        ent.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 0.03
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is True
    assert c62.current_cover_position == 100

    # Long outage (bus power cut wiped volatile RAM on 62, HA still holds stale actuator_locked=True):
    # 22:20: Area 6 CLOSE (*2*2*6##); unlocked 62 moves down silently, then emits *2*0*62## at +61.2s!
    now_val += 3600.0
    for ent in (c61, c62, c63, c64, area6):
        ent.handle_event(OWNEvent.parse("*2*2*6##"))
    assert c62.actuator_locked is True  # not yet proven unlocked at t=0
    assert c62.current_cover_position == 100

    now_val += 61.2
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is False
    assert handler._actuator_locks.is_locked("62") is False
    assert c62.current_cover_position == 0
    assert c62.is_closed is True
    assert c62._position_drift_bound == 0.0
    await handler.close_listener()


@pytest.mark.asyncio
async def test_delayed_scope_end_stop_variants_and_false_positive_guards(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify M=0 partial-travel cutoff, opening, Venetian tilt, simple cover, and false-positive guards."""
    now_val = 2000.0
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", lambda: now_val)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time.monotonic", lambda: now_val)

    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:20",
        platforms={
            COVER_PLATFORM: {
                "61": {CONF_WHERE: "61", CONF_NAME: "Shutter 61", CONF_TRAVEL_TIME: 25},
                "62": {
                    CONF_WHERE: "62",
                    CONF_NAME: "Venetian 62",
                    CONF_TRAVEL_TIME: 20,
                    CONF_SLAT_TILT: True,
                    CONF_SLAT_TIME: 1.5,
                },
                "63": {
                    CONF_WHERE: "63",
                    CONF_NAME: "Simple 63",
                    CONF_STRATEGY: "simple",
                },
                "64": {
                    CONF_WHERE: "64",
                    CONF_NAME: "Dim10 64",
                    CONF_ADVANCED_SHUTTER: True,
                },
                "6": {CONF_WHERE: "6", CONF_NAME: "Area 6", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    c61: MyHOMECover = covers["61"]
    c62: MyHOMECover = covers["62"]
    c63: MyHOMECover = covers["63"]
    c64: MyHOMECover = covers["64"]
    area6: MyHOMEScopeCover = covers["6"]

    # 1a. Early stop at +10.0s on 25s shutter (< 24.5s) disarms without unlocking;
    # 1b. Long 75s shutter stopped by ~60s M=0 relay cutoff at +60.0s partial-travel reconciles & unlocks.
    c61._attr_current_cover_position = 100
    c61._start_position = 100
    c61._attr_is_closed = False
    handler._actuator_locks.set_point_lock("61", None, True, observed=True)
    c61.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 10.0
    c61.handle_event(OWNEvent.parse("*2*0*61##"))
    assert c61._scope_run_active_until is None
    assert c61.actuator_locked is True
    assert c61.current_cover_position == 100

    c61._travel_time_down = 75.0
    c61.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 60.0
    c61.handle_event(OWNEvent.parse("*2*0*61##"))
    assert c61.actuator_locked is False
    assert c61.current_cover_position == 20
    assert c61.is_closed is False
    c61._travel_time_down = 25.0

    # 2. Full opening run on Venetian blind (0 -> 100, slats rotated to 100)
    c62._attr_current_cover_position = 0
    c62._start_position = 0
    c62._attr_is_closed = True
    c62._attr_current_cover_tilt_position = 0
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    c62.handle_event(OWNEvent.parse("*2*1*6##"))
    now_val += 21.0
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is False
    assert c62.current_cover_position == 100
    assert c62.is_closed is False
    assert c62.current_cover_tilt_position == 100

    # 3. Simple (assumed_state) cover flips is_closed on M=0 cutoff (>= 55.0s)
    c63._attr_is_closed = False
    handler._actuator_locks.set_point_lock("63", None, True, observed=True)
    c63.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 60.0
    c63.handle_event(OWNEvent.parse("*2*0*63##"))
    assert c63.actuator_locked is False
    assert c63.is_closed is True

    # 4. Guard: stray *2*0*61## with no prior scope move does NOT unlock
    handler._actuator_locks.set_point_lock("61", None, True, observed=True)
    c61._attr_current_cover_position = 100
    c61._start_position = 100
    now_val += 10.0
    c61.handle_event(OWNEvent.parse("*2*0*61##"))
    assert c61.actuator_locked is True

    # 5. Guard: HA MyHOMEScopeCover.async_stop_cover() disarms scope window on locked member
    handler.send = AsyncMock(return_value=asyncio.get_running_loop().create_future())
    c61.handle_event(OWNEvent.parse("*2*2*6##"))
    assert c61._scope_run_active_until is not None
    await area6.async_stop_cover()
    assert c61._scope_run_active_until is None
    now_val += 25.0
    c61.handle_event(OWNEvent.parse("*2*0*61##"))
    assert c61.actuator_locked is True
    assert c61.current_cover_position == 100

    # 6. Guard: pending P2P command inside ECHO_WINDOW does NOT unlock on *2*0*61##
    c61.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 25.0
    c61._pending_cmd = "open"
    c61._echo_until = now_val + 1.5
    c61.handle_event(OWNEvent.parse("*2*0*61##"))
    assert c61.actuator_locked is True
    assert c61.current_cover_position == 100
    c61._end_echo_window()

    # 7. Guard: poll / sweep stop inside eligible elapsed window does NOT unlock
    c61.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 25.0
    poll_stop = OWNEvent.parse("*2*0*61##")
    setattr(poll_stop, "_from_status_request", True)
    c61.handle_event(poll_stop)
    assert c61.actuator_locked is True

    # 8. Guard: expired window does NOT unlock
    now_val += 120.0
    c61.handle_event(OWNEvent.parse("*2*0*61##"))
    assert c61.actuator_locked is True
    assert c61._scope_run_active_until is None

    # 9. Guard: Dimension 10 SHUTTER_INFO = 12 (locked) stop frame never unlocks
    handler._actuator_locks.set_point_lock("64", None, True, observed=True)
    c64.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 60.0
    c64.handle_event(OWNEvent.parse("*#2*64*10*10*100*001*12##"))
    assert c64.actuator_locked is True
    await handler.close_listener()


@pytest.mark.asyncio
async def test_dim10_locked_covers_polled_on_reconnect_and_cleared_by_shutter_info(
    hass: HomeAssistant,
) -> None:
    """With reapply_actuator_locks=False, reconnect polls locked Dim10 covers via `*#2*WHERE*10##`."""
    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:30",
        platforms={
            COVER_PLATFORM: {
                "21": {
                    CONF_WHERE: "21",
                    CONF_NAME: "Dim10 Local 21",
                    CONF_ADVANCED_SHUTTER: True,
                },
                "22#4#01": {
                    CONF_WHERE: "22",
                    CONF_BUS_INTERFACE: "01",
                    CONF_NAME: "Dim10 Iface 22",
                    CONF_ADVANCED_SHUTTER: True,
                },
                "62": {
                    CONF_WHERE: "62",
                    CONF_NAME: "Timed 62",
                    CONF_TRAVEL_TIME: 25,
                },
                "23": {
                    CONF_WHERE: "23",
                    CONF_NAME: "Dim10 Unlocked 23",
                    CONF_ADVANCED_SHUTTER: True,
                },
                "24": {
                    CONF_WHERE: "24",
                    CONF_NAME: "Dim10 Exposed 24",
                    CONF_ADVANCED_SHUTTER: True,
                },
            }
        },
        expose={
            "exp_24": {CONF_WHO: "2", CONF_WHERE: "24"},
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    dim21: MyHOMECover = covers["21"]
    dim22: MyHOMECover = covers["22#4#01"]
    timed62: MyHOMECover = covers["62"]
    dim23: MyHOMECover = covers["23"]

    handler._actuator_locks.set_point_lock("21", None, True, observed=True)
    handler._actuator_locks.set_point_lock("22", "01", True, observed=True)
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    handler._actuator_locks.set_point_lock("23", None, False, observed=True)
    handler._actuator_locks.set_point_lock("24", None, True, observed=True)

    sent_cmds: list[str] = []
    sent_reqs: list[str] = []
    handler.send = AsyncMock(side_effect=lambda cmd, **_kw: sent_cmds.append(str(cmd)))
    handler.send_status_request = AsyncMock(side_effect=lambda req: sent_reqs.append(str(req)))

    handler._on_event_connection_state_change(False)
    handler._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    # Never sends *#14* or *14*0*; polls only locked non-exposed Dim10 covers
    assert sent_cmds == []
    assert sent_reqs == ["*#2*21*10##", "*#2*22#4#01*10##"]
    assert timed62.actuator_locked is True
    assert dim23.actuator_locked is False

    # Dim10 reply with SHUTTER_INFO=0 immediately clears lock & updates position
    dim21.handle_event(OWNEvent.parse("*#2*21*10*10*40*001*0##"))
    assert dim21.actuator_locked is False
    assert dim21.current_cover_position == 40
    # Dim10 reply with SHUTTER_INFO=12 keeps lock True
    dim22.handle_event(OWNEvent.parse("*#2*22#4#01*10*10*100*001*12##"))
    assert dim22.actuator_locked is True
    await handler.close_listener()


@pytest.mark.asyncio
async def test_reapply_actuator_locks_on_reconnect_startup_and_concurrency_guards(
    hass: HomeAssistant,
) -> None:
    """With reapply_actuator_locks=True, re-sends `*14*0*WHERE##` on reconnect & startup."""
    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:51:40",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "61": {CONF_WHERE: "61", CONF_NAME: "Unlocked 61", CONF_TRAVEL_TIME: 25},
                "62": {CONF_WHERE: "62", CONF_NAME: "Locked 62", CONF_TRAVEL_TIME: 25},
                "12#4#01": {
                    CONF_WHERE: "12",
                    CONF_BUS_INTERFACE: "01",
                    CONF_NAME: "Locked F422 12",
                    CONF_TRAVEL_TIME: 25,
                },
                "63": {CONF_WHERE: "63", CONF_NAME: "Unseen 63", CONF_TRAVEL_TIME: 25},
                "64": {CONF_WHERE: "64", CONF_NAME: "Exposed 64", CONF_TRAVEL_TIME: 25},
            }
        },
        expose={
            "exp_64": {CONF_WHO: "2", CONF_WHERE: "64"},
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    _light06 = _make_light(hass, entry, handler, "06")

    handler._actuator_locks.set_point_lock("61", None, False, observed=True)
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    handler._actuator_locks.set_point_lock("12", "01", True, observed=True)
    handler._actuator_locks.set_point_lock("06", None, True, observed=True)
    handler._actuator_locks.set_point_lock("64", None, True, observed=True)  # exposed -> skipped

    sent_cmds: list[str] = []
    sent_reqs: list[str] = []
    handler.send = AsyncMock(side_effect=lambda cmd, **_kw: sent_cmds.append(str(cmd)))
    handler.send_status_request = AsyncMock(side_effect=lambda req: sent_reqs.append(str(req)))

    # 1. Short reconnect (< AVAILABILITY_GRACE, _available never became False — Test 2!)
    handler._on_event_connection_state_change(False)
    assert handler._available is True
    handler._on_event_connection_state_change(True)
    await hass.async_block_till_done()

    assert sent_cmds == ["*14*0*06##", "*14*0*62##", "*14*0*12#4#01##"]
    assert sent_reqs == []

    # 2. Startup initial_discovery() re-applies restored locks (e.g. full power outage)
    sent_cmds.clear()
    handler._initial_discovery_done.clear()
    handler._actuator_locks.clear()
    # Soft-restore via RestoreEntity path (observed=False)
    c62: MyHOMECover = covers["62"]
    c62._actuator_locked = None
    c62._restore_actuator_lock(State("cover.test_62", "open", {"actuator_locked": True}))
    assert handler._actuator_locks.is_locked("62") is True

    handler.send_paced = AsyncMock(return_value=[])
    await handler.initial_discovery()
    assert sent_cmds == ["*14*0*62##"]

    # 3. Concurrent unlock mid-resync skips the unlocked key; flapping reconnect cancels prior task
    sent_cmds.clear()
    handler._actuator_locks.set_point_lock("06", None, True, observed=True)
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    gate = asyncio.Event()
    entered_06 = asyncio.Event()

    async def _slow_send(cmd: Any, **_kw: Any) -> None:
        sent_cmds.append(str(cmd))
        if str(cmd) == "*14*0*06##":
            # User unlocks 62 while *14*0*06## is being sent
            handler._actuator_locks.set_point_lock("62", None, False, observed=True)
            entered_06.set()
            await gate.wait()

    handler.send = AsyncMock(side_effect=_slow_send)
    handler._on_event_connection_state_change(False)
    handler._on_event_connection_state_change(True)
    await asyncio.wait_for(entered_06.wait(), timeout=5.0)
    assert sent_cmds == ["*14*0*06##"]
    gate.set()
    await hass.async_block_till_done()
    assert sent_cmds == ["*14*0*06##"]  # 62 was unlocked mid-flight and skipped!

    # 4. Flapping reconnect cancels previous task cleanly & disconnect aborts remaining sends
    sent_cmds.clear()
    handler._actuator_locks.set_point_lock("06", None, True, observed=True)
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    block = asyncio.Event()
    send_entered = asyncio.Event()

    async def _blocking_send(cmd: Any, **_kw: Any) -> None:
        sent_cmds.append(str(cmd))
        send_entered.set()
        await block.wait()

    handler.send = AsyncMock(side_effect=_blocking_send)
    handler._on_event_connection_state_change(False)
    handler._on_event_connection_state_change(True)
    first_task = handler._lock_resync_task
    assert first_task is not None
    await asyncio.wait_for(send_entered.wait(), timeout=5.0)
    # Disconnect and reconnect again -> cancels first_task; re-scheduling while connected cancels second_task
    send_entered.clear()
    handler._on_event_connection_state_change(False)
    handler._on_event_connection_state_change(True)
    second_task = handler._lock_resync_task
    assert second_task is not None and second_task is not first_task
    await asyncio.gather(first_task, return_exceptions=True)
    assert first_task.cancelled()
    await asyncio.wait_for(send_entered.wait(), timeout=5.0)

    send_entered.clear()
    handler._schedule_actuator_lock_resync(startup=False)
    third_task = handler._lock_resync_task
    assert third_task is not None and third_task is not second_task
    await asyncio.gather(second_task, return_exceptions=True)
    assert second_task.cancelled()
    await asyncio.wait_for(send_entered.wait(), timeout=5.0)

    await handler.close_listener()
    await asyncio.gather(third_task, return_exceptions=True)
    assert third_task.cancelled()


@pytest.mark.asyncio
async def test_shared_bus_standby_and_secondary_lock_resync_routing(
    hass: HomeAssistant,
) -> None:
    """Passive standby stays silent; delegated secondary handles its WHOs using primary's option."""
    pri_mac = "00:03:50:10:51:50"
    sec_mac = "00:03:50:10:51:51"
    stb_mac = "00:03:50:10:51:52"

    pri_entry, pri_gw = _make_gateway(
        hass,
        model="F461",
        mac=pri_mac,
        reapply_actuator_locks=True,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    sec_entry, sec_gw = _make_gateway(
        hass,
        model="F461",
        mac=sec_mac,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: pri_mac,
            CONF_DELEGATED_WHOS: ["2"],
        },
    )
    _stb_entry, stb_gw = _make_gateway(
        hass,
        model="F461",
        mac=stb_mac,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: pri_mac,
        },
    )

    covers = await _setup_covers(hass, pri_entry, pri_gw)
    _dim21 = covers["21"]
    _light06 = _make_light(hass, pri_entry, pri_gw, "06")

    pri_gw._actuator_locks.set_point_lock("06", None, True, observed=True)
    pri_gw._actuator_locks.set_point_lock("21", None, True, observed=True)

    pri_cmds: list[str] = []
    pri_reqs: list[str] = []
    sec_cmds: list[str] = []
    sec_reqs: list[str] = []
    stb_cmds: list[str] = []
    stb_reqs: list[str] = []

    pri_gw.send = AsyncMock(side_effect=lambda cmd, **_kw: pri_cmds.append(str(cmd)))
    pri_gw.send_status_request = AsyncMock(side_effect=lambda req: pri_reqs.append(str(req)))
    sec_gw.send = AsyncMock(side_effect=lambda cmd, **_kw: sec_cmds.append(str(cmd)))
    sec_gw.send_status_request = AsyncMock(side_effect=lambda req: sec_reqs.append(str(req)))
    stb_gw.send = AsyncMock(side_effect=lambda cmd, **_kw: stb_cmds.append(str(cmd)))
    stb_gw.send_status_request = AsyncMock(side_effect=lambda req: stb_reqs.append(str(req)))

    # 1. Passive standby reconnecting while primary is connected -> zero frames
    stb_gw._on_event_connection_state_change(False)
    stb_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert stb_cmds == [] and stb_reqs == []

    # 2. Primary reconnecting when WHO=2 is delegated away -> only WHO=1 (light 06)
    pri_gw._on_event_connection_state_change(False)
    pri_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert pri_cmds == ["*14*0*06##"]
    assert pri_reqs == []

    # 3. Secondary (WHO=2 delegated) reconnecting -> re-applies WHO=2 lock & polls Dim10 21
    sec_gw._on_event_connection_state_change(False)
    sec_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert sec_cmds == ["*14*0*21##"]
    assert sec_reqs == ["*#2*21*10##"]

    await stb_gw.close_listener()
    await sec_gw.close_listener()
    await pri_gw.close_listener()
    assert sec_entry.entry_id is not None


@pytest.mark.asyncio
async def test_options_flow_reapply_actuator_locks_visibility_and_follower_preservation(
    hass: HomeAssistant,
) -> None:
    """Options flow exposes `reapply_actuator_locks` on standalone/primary gateways and hides
    it on shared-bus followers (`secondary` / `standby`) while preserving any stored value."""
    pri_mac = "00:03:50:10:51:99"
    sec_mac = "00:03:50:10:51:98"
    stb_mac = "00:03:50:10:51:97"

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.55",
            CONF_PORT: 20000,
            CONF_MAC: pri_mac,
            CONF_NAME: "MH201",
            CONF_PASSWORD: "secret",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BROADCAST_RESYNC: True,
            CONF_TRANSITION_MODE: "software_stepped",
        },
        unique_id=pri_mac,
    )
    entry.add_to_hass(hass)

    with patch.object(hass.config_entries, "async_reload", return_value=True):
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "user"})
        assert form["type"] == FlowResultType.FORM
        schema_keys = {getattr(k, "schema", k) for k in form["data_schema"].schema}
        assert CONF_REAPPLY_ACTUATOR_LOCKS in schema_keys

        # Validation error re-render preserves submitted CONF_REAPPLY_ACTUATOR_LOCKS suggestion
        err_form = await hass.config_entries.options.async_configure(
            form["flow_id"],
            {
                CONF_ADDRESS: "not_an_ip",
                CONF_NAME: "MH201",
                CONF_OWN_PASSWORD: "secret",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                CONF_BROADCAST_RESYNC: True,
                CONF_REAPPLY_ACTUATOR_LOCKS: True,
                CONF_TRANSITION_MODE: "software_stepped",
            },
        )
        assert err_form["type"] == FlowResultType.FORM

        res = await hass.config_entries.options.async_configure(
            form["flow_id"],
            {
                CONF_ADDRESS: "192.0.2.55",
                CONF_NAME: "MH201",
                CONF_OWN_PASSWORD: "secret",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                CONF_BROADCAST_RESYNC: True,
                CONF_REAPPLY_ACTUATOR_LOCKS: True,
                CONF_TRANSITION_MODE: "software_stepped",
            },
        )
        await hass.async_block_till_done()

    assert res["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_REAPPLY_ACTUATOR_LOCKS] is True
    assert cover_module.ECHO_WINDOW > 0

    # Follower entries (secondary & standby) hide CONF_REAPPLY_ACTUATOR_LOCKS and preserve stored True
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
        },
    )
    sec_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.56",
            CONF_PORT: 20000,
            CONF_MAC: sec_mac,
            CONF_NAME: "F461",
            CONF_PASSWORD: "secret",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BROADCAST_RESYNC: True,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: pri_mac,
            CONF_DELEGATED_WHOS: [2],
        },
        unique_id=sec_mac,
    )
    sec_entry.add_to_hass(hass)

    stb_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.0.2.57",
            CONF_PORT: 20000,
            CONF_MAC: stb_mac,
            CONF_NAME: "F461",
            CONF_PASSWORD: "secret",
        },
        options={
            CONF_WORKER_COUNT: 1,
            CONF_GENERATE_EVENTS: False,
            CONF_BROADCAST_RESYNC: True,
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: pri_mac,
        },
        unique_id=stb_mac,
    )
    stb_entry.add_to_hass(hass)

    with patch.object(hass.config_entries, "async_reload", return_value=True):
        # Primary on shared bus still shows CONF_REAPPLY_ACTUATOR_LOCKS
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        pri_form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "user"})
        pri_keys = {getattr(k, "schema", k) for k in pri_form["data_schema"].schema}
        assert CONF_REAPPLY_ACTUATOR_LOCKS in pri_keys

        # Secondary hides CONF_REAPPLY_ACTUATOR_LOCKS and preserves stored True across save
        menu = await hass.config_entries.options.async_init(sec_entry.entry_id)
        sec_form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "user"})
        sec_keys = {getattr(k, "schema", k) for k in sec_form["data_schema"].schema}
        assert CONF_REAPPLY_ACTUATOR_LOCKS not in sec_keys
        sec_res = await hass.config_entries.options.async_configure(
            sec_form["flow_id"],
            {
                CONF_ADDRESS: "192.0.2.56",
                CONF_NAME: "F461",
                CONF_OWN_PASSWORD: "secret",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: True,
                CONF_BROADCAST_RESYNC: True,
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_SECONDARY,
                CONF_PRIMARY_GATEWAY: pri_mac,
                CONF_DELEGATED_WHOS: ["2"],
            },
        )
        assert sec_res["type"] == FlowResultType.CREATE_ENTRY
        assert sec_entry.options[CONF_REAPPLY_ACTUATOR_LOCKS] is True

        # Standby hides CONF_REAPPLY_ACTUATOR_LOCKS and defaults unset option to False
        menu = await hass.config_entries.options.async_init(stb_entry.entry_id)
        stb_form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "user"})
        stb_keys = {getattr(k, "schema", k) for k in stb_form["data_schema"].schema}
        assert CONF_REAPPLY_ACTUATOR_LOCKS not in stb_keys
        stb_res = await hass.config_entries.options.async_configure(
            stb_form["flow_id"],
            {
                CONF_ADDRESS: "192.0.2.57",
                CONF_NAME: "F461",
                CONF_OWN_PASSWORD: "secret",
                CONF_WORKER_COUNT: 1,
                CONF_GENERATE_EVENTS: False,
                CONF_BROADCAST_RESYNC: True,
                CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
                CONF_GATEWAY_ROLE: ROLE_STANDBY,
                CONF_PRIMARY_GATEWAY: pri_mac,
            },
        )
        assert stb_res["type"] == FlowResultType.CREATE_ENTRY
        assert stb_entry.options[CONF_REAPPLY_ACTUATOR_LOCKS] is False


@pytest.mark.asyncio
async def test_actuator_lock_resync_and_reconcile_edge_guards(
    hass: HomeAssistant,
) -> None:
    """Cover defensive edge guards in ActuatorLockManager and MyHOMEGatewayHandler."""
    entry, gw = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:88",
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHO: "2", CONF_WHERE: "21", CONF_ADVANCED_SHUTTER: True},
                "22": {CONF_WHO: "2", CONF_WHERE: "22", CONF_TRAVEL_TIME: 20.0},
                "23": {CONF_WHO: "2", CONF_WHERE: "23", CONF_ADVANCED_SHUTTER: True},
                "24": {CONF_WHO: "2", CONF_WHERE: "24", CONF_ADVANCED_SHUTTER: True},
            }
        },
        reapply_actuator_locks=True,
    )
    covers = await _setup_covers(hass, entry, gw)
    adv_cov_2 = covers["23"]
    adv_cov_3 = covers["24"]
    gw.is_connected = True
    mgr = gw._actuator_locks

    # 1. ActuatorLockManager.locked_keys: unregistered locked key with non-1/2 whos vs {2} vs include_unregistered=False
    mgr.set_point_lock("91", None, True, observed=True)
    assert mgr.locked_keys(whos=frozenset({4})) == []
    assert mgr.locked_keys(whos=frozenset({2})) == [("91", None)]
    assert mgr.locked_keys(whos=frozenset({2}), include_unregistered=False) == []

    # clear_lock_from_actuation fallback when entity has _scope_run_active_until vs _clear_scope_run_window
    fallback_ent = MagicMock(
        spec=[
            "_who",
            "_platform",
            "_where",
            "_interface",
            "_actuator_locked",
            "_attr_extra_state_attributes",
            "_scope_run_active_until",
            "_publish_state",
        ]
    )
    fallback_ent._who = "2"
    fallback_ent._platform = "cover"
    fallback_ent._where = "91"
    fallback_ent._interface = None
    fallback_ent._actuator_locked = True
    fallback_ent._attr_extra_state_attributes = {"actuator_locked": True}
    fallback_ent._scope_run_active_until = 123.0
    mgr.register(fallback_ent)
    mgr.clear_lock_from_actuation("91", None)
    assert fallback_ent._scope_run_active_until is None
    mgr.unregister(fallback_ent)

    window_ent = MagicMock(
        spec=[
            "_who",
            "_platform",
            "_where",
            "_interface",
            "_actuator_locked",
            "_attr_extra_state_attributes",
            "_actuation_unconfirmed",
            "_clear_scope_run_window",
            "_publish_state",
        ]
    )
    window_ent._who = "2"
    window_ent._platform = "cover"
    window_ent._where = "92"
    window_ent._interface = None
    window_ent._actuator_locked = True
    window_ent._attr_extra_state_attributes = {"actuator_locked": True}
    window_ent._actuation_unconfirmed = True
    mgr.set_point_lock("92", None, True, observed=True)
    mgr.register(window_ent)
    mgr.clear_lock_from_actuation("92", None)
    window_ent._clear_scope_run_window.assert_called_once()
    mgr.unregister(window_ent)

    # dim10_lock_poll_targets skips unregistered locked keys
    mgr.set_point_lock("99", None, True, observed=True)
    assert ("99", None) not in mgr.dim10_lock_poll_targets()
    mgr.set_point_lock("99", None, False, observed=True)

    # 2. Gateway _schedule_actuator_lock_resync, _run_startup_lock_reapply & async_resync_actuator_locks early guards
    gw.is_connected = False
    gw._schedule_actuator_lock_resync()
    await gw.async_resync_actuator_locks()
    assert gw._lock_resync_task is None

    gw.is_connected = True
    with patch("custom_components.myhome.gateway.actuator_locks_of", return_value=None):
        gw._schedule_actuator_lock_resync()
        await gw.async_resync_actuator_locks()
        await gw._run_startup_lock_reapply()

    with (
        patch.object(gw, "_actuator_lock_resync_whos", return_value=frozenset()),
        patch.object(gw, "_can_poll_dim10_locks", return_value=False),
    ):
        gw._schedule_actuator_lock_resync()
        await gw.async_resync_actuator_locks()

    # 3. Mid-loop disconnect, concurrent unlock in dim10 loop, and OWNCommand.parse -> None
    mgr.set_point_lock("21", None, True, observed=True)
    mgr.set_point_lock("23", None, True, observed=True)

    # OWNCommand.parse returning None skips both loops without raising
    sent_cmds: list[str] = []
    sent_reqs: list[str] = []
    gw.send = AsyncMock(side_effect=lambda m: sent_cmds.append(str(m)))
    gw.send_status_request = AsyncMock(side_effect=lambda m: sent_reqs.append(str(m)))
    with patch("custom_components.myhome.gateway.OWNCommand.parse", return_value=None):
        await gw.async_resync_actuator_locks()
    assert sent_cmds == []
    assert sent_reqs == []

    # Transport exceptions inside send / send_status_request are caught and logged without aborting
    gw.send = AsyncMock(side_effect=RuntimeError("boom"))
    gw.send_status_request = AsyncMock(side_effect=RuntimeError("boom"))
    await gw.async_resync_actuator_locks()

    # Disconnect mid-reapply loop (after first key)
    async def _send_then_disconnect(msg: Any) -> None:
        sent_cmds.append(str(msg))
        gw.is_connected = False

    gw.send = AsyncMock(side_effect=_send_then_disconnect)
    await gw.async_resync_actuator_locks()
    assert sent_cmds == ["*14*0*21##"]
    assert sent_reqs == []

    # Reconnect, disable reapply, test concurrent unlock + mid-loop disconnect in Dim10 loop
    gw.is_connected = True
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_REAPPLY_ACTUATOR_LOCKS: False}
    )
    gw.reapply_actuator_locks = False
    mgr.set_point_lock("24", None, True, observed=True)
    sent_reqs.clear()

    async def _req_unlock_and_disconnect(msg: Any) -> None:
        sent_reqs.append(str(msg))
        if "*21*" in str(msg):
            # Unlock 23 before its iteration, then disconnect during 24
            mgr.set_point_lock("23", None, False, observed=True)
            gw.is_connected = False

    gw.send_status_request = AsyncMock(side_effect=_req_unlock_and_disconnect)
    await gw.async_resync_actuator_locks()
    assert sent_reqs == ["*#2*21*10##"]

    # Also cover concurrent unlock without disconnecting (skips unlocked 23, polls 24)
    gw.is_connected = True
    mgr.set_point_lock("23", None, True, observed=True)
    sent_reqs.clear()

    async def _req_unlock_23(msg: Any) -> None:
        sent_reqs.append(str(msg))
        if "*21*" in str(msg):
            mgr.set_point_lock("23", None, False, observed=True)

    gw.send_status_request = AsyncMock(side_effect=_req_unlock_23)
    await gw.async_resync_actuator_locks()
    assert sent_reqs == ["*#2*21*10##", "*#2*24*10##"]

    assert adv_cov_2._where == "23"
    assert adv_cov_3._where == "24"
    await gw.close_listener()


@pytest.mark.asyncio
async def test_immediate_locked_reply_disarms_window_and_atomic_reconcile(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify immediate < ECHO_WINDOW stop disarms scope window, atomic unlock+position publish,
    advanced scope-stop disarm, and consecutive opposite scope moves."""
    now_val = 5000.0
    monkeypatch.setattr("custom_components.myhome.cover.time.monotonic", lambda: now_val)
    monkeypatch.setattr("custom_components.myhome.cover_scope.time.monotonic", lambda: now_val)

    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:51:61",
        platforms={
            COVER_PLATFORM: {
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
                "64": {CONF_WHERE: "64", CONF_NAME: "Dim10 64", CONF_ADVANCED_SHUTTER: True},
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

    # 1. Locked 62 rejects *2*2*6## at +40ms (< ECHO_WINDOW): window MUST disarm immediately so
    #    a later external *2*0*62## (e.g. external *14*0*62## re-lock on MH201) never unlocks it.
    c62.handle_event(OWNEvent.parse("*2*2*6##"))
    assert c62._scope_run_active_until is not None
    now_val += 0.04
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62._scope_run_active_until is None
    assert c62.actuator_locked is True

    now_val += 5.0
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62.actuator_locked is True
    assert c62.current_cover_position == 100

    # 2. Two consecutive opposite scope moves (*2*2*6## -> +5s *2*1*6## -> +40ms *2*0*62##):
    #    interlock stop disarms window without falsely unlocking or reversing position.
    c62.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 5.0
    c62.handle_event(OWNEvent.parse("*2*1*6##"))
    now_val += 0.04
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    assert c62._scope_run_active_until is None
    assert c62.actuator_locked is True
    assert c62.current_cover_position == 100

    # 3. Atomic state publication on delayed scope end-stop: the very first write where
    #    actuator_locked transitions to False already carries reconciled position=0, is_closed=True.
    snapshots: list[tuple[bool | None, int | None, bool | None]] = []

    def _capture_state(*_args: Any, **_kwargs: Any) -> None:
        snapshots.append((c62.actuator_locked, c62.current_cover_position, c62.is_closed))

    c62.async_schedule_update_ha_state = MagicMock(side_effect=_capture_state)
    c62._actuation_unconfirmed = True
    c62.handle_event(OWNEvent.parse("*2*2*6##"))
    now_val += 61.2
    c62.handle_event(OWNEvent.parse("*2*0*62##"))
    unlocked_snaps = [s for s in snapshots if s[0] is False]
    assert unlocked_snaps
    assert all(pos == 0 and closed is True for _locked, pos, closed in unlocked_snaps)

    # 4. MyHOMEScopeCover.async_stop_cover() disarms scope window on locked _advanced (Dim10) member.
    handler.send = AsyncMock(return_value=asyncio.get_running_loop().create_future())
    handler._actuator_locks.set_point_lock("64", None, True, observed=True)
    c64.handle_event(OWNEvent.parse("*2*2*6##"))
    assert c64._scope_run_active_until is not None
    await area6.async_stop_cover()
    assert c64._scope_run_active_until is None
    now_val += 5.0
    c64.handle_event(OWNEvent.parse("*2*0*64##"))
    assert c64.actuator_locked is True

    # 5. Direct cover helper edge guards: unlocked _note_scope_run_for_unconfirmed, advanced & travel <= 0 reconcile
    c62._note_scope_run_for_unconfirmed(100.0, True)
    assert c62._scope_run_active_until is None
    c64._attr_current_cover_position = 40
    c64._reconcile_position_from_scope_end_stop(150.0, 100.0, False)
    assert c64._attr_current_cover_position == 40
    c62._attr_current_cover_position = 55
    with patch.object(c62, "_travel_for", return_value=0.0):
        c62._reconcile_position_from_scope_end_stop(150.0, 100.0, False)
    assert c62._attr_current_cover_position == 55

    await handler.close_listener()


@pytest.mark.asyncio
async def test_warm_standby_active_failover_lock_resync_and_simultaneous_outage_race(
    hass: HomeAssistant,
) -> None:
    """Standby reconciles only primary's non-delegated WHOs on failover, including when
    primary disconnects while standby is already connected or when _record_failover_active fires."""
    pri_mac = "00:03:50:10:51:70"
    sec_mac = "00:03:50:10:51:71"
    stb_mac = "00:03:50:10:51:72"

    pri_entry, pri_gw = _make_gateway(
        hass,
        model="F461",
        mac=pri_mac,
        reapply_actuator_locks=True,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    _sec_entry, sec_gw = _make_gateway(
        hass,
        model="F461",
        mac=sec_mac,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: pri_mac,
            CONF_DELEGATED_WHOS: ["2"],
        },
    )
    _stb_entry, stb_gw = _make_gateway(
        hass,
        model="F461",
        mac=stb_mac,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_STANDBY,
            CONF_PRIMARY_GATEWAY: pri_mac,
        },
    )

    await _setup_covers(hass, pri_entry, pri_gw)
    _make_light(hass, pri_entry, pri_gw, "06")
    pri_gw._actuator_locks.set_point_lock("06", None, True, observed=True)
    pri_gw._actuator_locks.set_point_lock("21", None, True, observed=True)

    # Passive while primary is connected
    assert stb_gw._actuator_lock_resync_whos() == frozenset()
    assert stb_gw._can_poll_dim10_locks() is False

    stb_cmds: list[str] = []
    stb_reqs: list[str] = []
    pri_gw.send = AsyncMock()
    pri_gw.send_status_request = AsyncMock()
    sec_gw.send = AsyncMock()
    sec_gw.send_status_request = AsyncMock()
    stb_gw.send = AsyncMock(side_effect=lambda cmd, **_kw: stb_cmds.append(str(cmd)))
    stb_gw.send_status_request = AsyncMock(side_effect=lambda req: stb_reqs.append(str(req)))

    # 1. Simultaneous-outage race: standby is ALREADY connected when primary disconnects!
    #    Standby immediately triggers resync for primary's non-delegated WHO=1 (and not delegated WHO=2).
    pri_gw._on_event_connection_state_change(False)
    await hass.async_block_till_done()
    assert stb_cmds == ["*14*0*06##"]
    assert stb_reqs == []

    # Subsequent _record_failover_active (after grace expiry) does NOT send a duplicate burst
    stb_cmds.clear()
    pri_gw._record_failover_active(stb_gw)
    await hass.async_block_till_done()
    assert stb_cmds == []

    # 2. If WHO=2 secondary also disconnects, standby reconnecting carries BOTH WHO=1 and Dim 10 WHO=2!
    sec_gw.is_connected = False
    stb_gw._on_event_connection_state_change(False)
    stb_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert stb_cmds == ["*14*0*06##", "*14*0*21##"]
    assert stb_reqs == ["*#2*21*10##"]

    # 3. Primary reconnects -> clears failover state; cold-offline _record_failover_active triggers standby resync
    pri_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    sec_gw.is_connected = True
    stb_cmds.clear()
    stb_reqs.clear()
    pri_gw.is_connected = False
    pri_gw._available = False
    pri_gw._record_failover_active(stb_gw)
    await hass.async_block_till_done()
    assert stb_cmds == ["*14*0*06##"]
    assert stb_reqs == []

    await stb_gw.close_listener()
    await sec_gw.close_listener()
    await pri_gw.close_listener()


@pytest.mark.asyncio
async def test_real_command_worker_pool_resync_ordering_nack_and_disconnect_withdrawal(
    hass: HomeAssistant,
) -> None:
    """Exercise async_resync_actuator_locks through real 2-worker CommandWorkerPool:

    1. With 2 concurrent workers, `*14*0*21##` completes on the wire BEFORE `*#2*21*10##` is
       dispatched (no race between re-lock and Dim10 read).
    2. A gateway NACK on `*14*0*06##` does not stall `*14*0*21##` or clear lock state.
    3. Mid-flight disconnect cancels `_lock_resync_task` and withdraws any unqueued frame cleanly.
    """
    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:80",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    dim21: MyHOMECover = covers["21"]
    _make_light(hass, entry, handler, "06")

    handler._actuator_locks.set_point_lock("06", None, True, observed=True)
    handler._actuator_locks.set_point_lock("21", None, True, observed=True)

    wire_events: list[str] = []
    connected_workers = 0
    workers_ready = asyncio.Event()

    class _FakeCommandSession:
        def __init__(self, **_kwargs: Any) -> None:
            self._stream_reader: Any = None
            self._stream_writer: Any = None
            self.last_error: Any = None

        async def connect(self) -> dict[str, Any]:
            nonlocal connected_workers
            self._stream_reader = object()
            self._stream_writer = MagicMock(is_closing=MagicMock(return_value=False))
            connected_workers += 1
            if connected_workers >= 2:
                workers_ready.set()
            return {"Success": True}

        async def close(self) -> None:
            self._stream_reader = None
            self._stream_writer = None

        async def send(self, *, message: Any, is_status_request: bool = False) -> Any:
            raw = str(message)
            wire_events.append(f"start:{raw}")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            wire_events.append(f"end:{raw}")
            if raw == "*14*0*06##":
                self.last_error = MagicMock(reason="nack", responses=[])
                return None
            self.last_error = None
            if is_status_request and raw == "*#2*21*10##":
                return [OWNEvent.parse("*#2*21*10*10*75*001*12##")]
            return True

    with patch("custom_components.myhome.gateway.OWNCommandSession", _FakeCommandSession):
        w0 = asyncio.create_task(handler.sending_loop(0))
        w1 = asyncio.create_task(handler.sending_loop(1))
        try:
            await asyncio.wait_for(workers_ready.wait(), timeout=5.0)
            handler._on_event_connection_state_change(False)
            handler._on_event_connection_state_change(True)
            resync_task = handler._lock_resync_task
            assert resync_task is not None
            await asyncio.wait_for(resync_task, timeout=5.0)
            await hass.async_block_till_done()
        finally:
            w0.cancel()
            w1.cancel()
            await asyncio.gather(w0, w1, return_exceptions=True)

    # Order guarantee even with 2 workers: *14*0*21## finishes BEFORE *#2*21*10## starts
    assert wire_events.index("end:*14*0*21##") < wire_events.index("start:*#2*21*10##")
    # NACK on 06 did not stall 21 or clear 06's tracked lock
    assert "end:*14*0*06##" in wire_events
    assert handler._actuator_locks.is_locked("06") is True
    assert dim21.actuator_locked is True

    # Mid-flight disconnect cancels _lock_resync_task and withdraws pending Future cleanly
    pending_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    send_called = asyncio.Event()

    async def _return_pending_fut(*_args: Any, **_kwargs: Any) -> asyncio.Future[float]:
        send_called.set()
        return pending_fut

    handler.send = AsyncMock(side_effect=_return_pending_fut)
    handler._on_event_connection_state_change(False)
    handler._on_event_connection_state_change(True)
    task = handler._lock_resync_task
    assert task is not None
    await asyncio.wait_for(send_called.wait(), timeout=5.0)
    await asyncio.sleep(0)
    handler._on_event_connection_state_change(False)
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert pending_fut.cancelled()

    await handler.close_listener()


@pytest.mark.asyncio
async def test_inband_event_session_reconnect_triggers_lock_resync_without_disconnect_flip(
    hass: HomeAssistant,
) -> None:
    """OWNd in-band reconnects (get_next() -> None while is_connected stays True, Test 2)
    must trigger both opt-in `*14*0*WHERE##` re-apply and Dim 10 `*#2*WHERE*10##` polls
    without double-firing on full disconnect -> reconnect cycles."""
    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:51:81",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    await _setup_covers(hass, entry, handler)
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    handler._actuator_locks.set_point_lock("21", None, True, observed=True)

    sent_cmds: list[str] = []
    sent_reqs: list[str] = []
    handler.send = AsyncMock(side_effect=lambda cmd, **_kw: sent_cmds.append(str(cmd)))
    handler.send_status_request = AsyncMock(side_effect=lambda req: sent_reqs.append(str(req)))

    runner = handler._event_runner
    runner._terminate_listener = False
    handler._terminate_listener = False

    # Phase 1: Before initial_discovery completes, in-band reconnect does NOT schedule resync.
    handler._initial_discovery_done.clear()

    class _FakeInbandEventSession:
        def __init__(self, steps: list[str]) -> None:
            self._steps = list(steps)
            self._stream_reader: Any = object()
            self._stream_writer: Any = MagicMock(is_closing=MagicMock(return_value=False))
            self.is_connected = True
            self.last_error: Any = None

        async def connect(self) -> dict[str, Any]:
            self.is_connected = True
            return {"Success": True}

        async def get_next(self) -> Any:
            if not self._steps:
                runner._terminate_listener = True
                return None
            step = self._steps.pop(0)
            if step == "inband_reconnect":
                return None
            if step == "full_reconnect":
                handler._on_event_connection_state_change(False)
                handler._on_event_connection_state_change(True)
                return None
            return None

    sess1 = _FakeInbandEventSession(["inband_reconnect"])
    await runner._read_event_session(sess1)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert sent_cmds == []
    assert sent_reqs == []
    assert handler._lock_resync_task is None

    # Phase 2: After initial_discovery completes, in-band reconnect triggers both
    # `*14*0*WHERE##` re-apply and Dim 10 `*#2*21*10##` poll even though is_connected stayed True!
    handler._initial_discovery_done.set()
    runner._terminate_listener = False
    sess2 = _FakeInbandEventSession(["inband_reconnect"])
    await runner._read_event_session(sess2)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert handler.is_connected is True
    assert sent_cmds == ["*14*0*21##", "*14*0*62##"]
    assert sent_reqs == ["*#2*21*10##"]

    # Phase 3: With reapply_actuator_locks=False, in-band reconnect still polls Dim 10 cover 21
    # without sending `*14*0*...##`.
    sent_cmds.clear()
    sent_reqs.clear()
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_REAPPLY_ACTUATOR_LOCKS: False}
    )
    handler.reapply_actuator_locks = False
    runner._terminate_listener = False
    sess3 = _FakeInbandEventSession(["inband_reconnect"])
    await runner._read_event_session(sess3)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert sent_cmds == []
    assert sent_reqs == ["*#2*21*10##"]

    # Phase 4: Full disconnect -> reconnect inside get_next() must NOT double-schedule lock resync.
    schedule_calls = 0
    orig_schedule = handler._schedule_actuator_lock_resync

    def _counting_schedule(*, startup: bool = False) -> None:
        nonlocal schedule_calls
        schedule_calls += 1
        orig_schedule(startup=startup)

    handler._schedule_actuator_lock_resync = _counting_schedule  # type: ignore[method-assign]
    runner._terminate_listener = False
    sess4 = _FakeInbandEventSession(["full_reconnect"])
    await runner._read_event_session(sess4)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert schedule_calls == 1

    await handler.close_listener()


@pytest.mark.asyncio
async def test_startup_reapply_locks_before_sweep_and_explicit_unlock_precedence(
    hass: HomeAssistant,
) -> None:
    """On startup with reapply_actuator_locks=True:
    1. `*14*0*WHERE##` runs before `*#2*0##` via `self._lock_resync_task` so power-wiped Dim 10
       `SHUTTER_INFO=0` sweep replies never cancel startup lock re-application.
    2. Explicit WHO 14 unlocks (`*14*1*...##` point/area/group/general via `observe()`, or
       `clear_lock_from_actuation`) discard keys from `_deferred_startup_lock_keys` so explicit
       user unlocks during boot ALWAYS win over deferred startup re-application.
    3. Mid-startup disconnect cancels `self._lock_resync_task` and any in-flight Future immediately
       without crashing `initial_discovery()`, preserving ONLY unsent keys in `_deferred_startup_lock_keys`."""
    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:82",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
                "22": {CONF_WHERE: "22", CONF_NAME: "Shutter 22", CONF_TRAVEL_TIME: 25},
                "31": {CONF_WHERE: "31", CONF_NAME: "Shutter 31", CONF_TRAVEL_TIME: 25},
                "41": {CONF_WHERE: "41", CONF_NAME: "Shutter 41", CONF_TRAVEL_TIME: 25},
                "#5": {CONF_WHERE: "#5", CONF_NAME: "Group 5", CONF_MEMBERS: ["31"]},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    dim21: MyHOMECover = covers["21"]

    # Part 1: Cold startup waiting on event session -> lock re-apply runs BEFORE sweep
    handler._initial_discovery_done.clear()
    handler._actuator_locks.clear()
    dim21._actuator_locked = None
    dim21._restore_actuator_lock(State("cover.dim10_21", "open", {"actuator_locked": True}))
    assert handler._actuator_locks.is_locked("21") is True
    handler.is_connected = False
    handler._event_session_ready.clear()

    timeline: list[str] = []
    dim21_locked_in_ram = False

    async def _fake_send(cmd: Any, **_kw: Any) -> None:
        nonlocal dim21_locked_in_ram
        raw = str(cmd)
        timeline.append(f"send:{raw}")
        if raw == "*14*0*21##":
            dim21_locked_in_ram = True
            handler._actuator_locks.observe(cmd)

    async def _fake_send_paced(frames: Any, **_kw: Any) -> list[str]:
        frame_list = list(frames)
        timeline.append(f"sweep:{','.join(frame_list)}")
        info = 12 if dim21_locked_in_ram else 0
        dim21.handle_event(OWNEvent.parse(f"*#2*21*10*10*80*001*{info}##"))
        return frame_list

    handler.send = AsyncMock(side_effect=_fake_send)
    handler.send_paced = AsyncMock(side_effect=_fake_send_paced)

    discovery_task = asyncio.create_task(handler.initial_discovery())
    await asyncio.sleep(0)
    assert handler._awaiting_startup_event_session is True
    assert timeline == []

    handler._on_event_connection_state_change(True)
    await asyncio.wait_for(discovery_task, timeout=5.0)

    assert timeline[0] == "send:*14*0*21##"
    assert timeline[1].startswith("sweep:")
    assert dim21_locked_in_ram is True
    assert dim21.actuator_locked is True
    assert dim21.current_cover_position == 80

    # Part 2: Explicit WHO 14 unlocks (point, area, group, general, clear_lock_from_actuation)
    # discard from _deferred_startup_lock_keys, whereas sweep SHUTTER_INFO=0 does NOT!
    mgr = handler._actuator_locks
    for w in ("21", "22", "31", "41"):
        mgr.set_point_lock(w, None, True, observed=False)
    handler._deferred_startup_lock_keys = {
        ("21", None),
        ("22", None),
        ("31", None),
        ("41", None),
    }

    # Sweep SHUTTER_INFO=0 on 21 sets _locks[("21", None)]=False WITHOUT discarding deferred key
    mgr.set_point_lock("21", None, False, observed=True)
    assert ("21", None) in handler._deferred_startup_lock_keys

    # Area 2 unlock (*14*1*2##) discards 22 (and 21 in Area 2!)
    assert mgr.observe(OWNActuatorLockEvent.parse("*14*1*2##")) is True
    assert ("21", None) not in handler._deferred_startup_lock_keys
    assert ("22", None) not in handler._deferred_startup_lock_keys

    # Group #5 unlock (*14*1*#5##) discards 31
    assert mgr.observe(OWNActuatorLockEvent.parse("*14*1*#5##")) is True
    assert ("31", None) not in handler._deferred_startup_lock_keys

    # Point actuation self-heal discards 41
    mgr.clear_lock_from_actuation("41", None)
    assert ("41", None) not in handler._deferred_startup_lock_keys

    # General 0 unlock (*14*1*0##) and point *14*1*21## also discard deferred keys
    mgr.set_point_lock("21", None, True, observed=False)
    mgr.set_point_lock("22", None, True, observed=False)
    handler._deferred_startup_lock_keys = {("21", None), ("22", None)}
    assert mgr.observe(OWNActuatorLockEvent.parse("*14*1*21##")) is True
    assert ("21", None) not in handler._deferred_startup_lock_keys
    assert mgr.observe(OWNActuatorLockEvent.parse("*14*1*0##")) is True
    assert handler._deferred_startup_lock_keys == set()

    # Part 3: Mid-startup disconnect cancels in-flight Future immediately (0s, not PACED_WRITE_TIMEOUT)
    # and preserves ONLY unsent keys (`31`), discarding already-sent `21`!
    mgr.clear()
    covers["21"]._actuator_locked = None
    covers["31"]._actuator_locked = None
    mgr.set_point_lock("21", None, True, observed=False)
    mgr.set_point_lock("31", None, True, observed=False)
    handler._initial_discovery_done.clear()
    handler.is_connected = True
    handler._event_session_ready.set()

    sent_startup: list[str] = []
    pending_31_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    reached_31 = asyncio.Event()

    async def _send_21_ok_then_hang_31(cmd: Any, **_kw: Any) -> Any:
        raw = str(cmd)
        sent_startup.append(raw)
        if raw == "*14*0*21##":
            fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
            fut.set_result(1.0)
            return fut
        reached_31.set()
        return pending_31_fut

    handler.send = AsyncMock(side_effect=_send_21_ok_then_hang_31)
    handler.send_paced = AsyncMock(return_value=[])

    disc_task2 = asyncio.create_task(handler.initial_discovery())
    await asyncio.wait_for(reached_31.wait(), timeout=2.0)
    assert handler._lock_resync_task is not None
    # Disconnect while *14*0*31## Future is pending -> cancels task & Future immediately!
    handler._on_event_connection_state_change(False)
    await asyncio.wait_for(disc_task2, timeout=1.0)
    assert pending_31_fut.cancelled()
    # 21 succeeded before disconnect; only unsent 31 remains deferred!
    assert handler._deferred_startup_lock_keys == {("31", None)}

    # Part 4: Cancelling initial_discovery() itself cancels the active startup _lock_resync_task
    handler.is_connected = True
    handler._event_session_ready.set()
    hang_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    hang_entered = asyncio.Event()

    async def _hang_send(_cmd: Any, **_kw: Any) -> Any:
        hang_entered.set()
        return hang_fut

    handler.send = AsyncMock(side_effect=_hang_send)
    disc_task3 = asyncio.create_task(handler.initial_discovery())
    await asyncio.wait_for(hang_entered.wait(), timeout=2.0)
    inner_resync = handler._lock_resync_task
    assert inner_resync is not None
    disc_task3.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disc_task3
    await asyncio.gather(inner_resync, return_exceptions=True)
    assert inner_resync.cancelled()
    assert hang_fut.cancelled()

    await handler.close_listener()


@pytest.mark.asyncio
async def test_real_ownd_event_session_inband_reconnect_triggers_lock_resync(
    hass: HomeAssistant,
) -> None:
    """Exercise the real pinned OWNd OWNEventSession over loopback TCP to prove an in-band
    socket drop + reconnect keeps is_connected=True yet fires lock re-apply and Dim 10 polls."""
    connections_seen = 0
    conn1_established = asyncio.Event()
    drop_conn1 = asyncio.Event()
    reconnected_event = asyncio.Event()
    release_second_conn = asyncio.Event()

    async def _handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal connections_seen
        connections_seen += 1
        conn_num = connections_seen
        try:
            with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
                writer.write(b"*#*1##")
                await writer.drain()
                data = await asyncio.wait_for(reader.readuntil(b"##"), timeout=5.0)
                assert data == b"*99*1##"
                writer.write(b"*#*1##")
                await writer.drain()
                if conn_num == 1:
                    conn1_established.set()
                    await asyncio.wait_for(drop_conn1.wait(), timeout=5.0)
                    writer.close()
                    await writer.wait_closed()
                    return
                reconnected_event.set()
                await asyncio.wait_for(release_second_conn.wait(), timeout=5.0)
        finally:
            if not writer.is_closing():
                writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(_handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:51:83",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    await _setup_covers(hass, entry, handler)
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)
    handler._actuator_locks.set_point_lock("21", None, True, observed=True)
    handler._initial_discovery_done.clear()
    handler._event_session_ready.clear()

    sent_cmds: list[str] = []
    sent_reqs: list[str] = []
    resync_done = asyncio.Event()

    async def _fake_send(cmd: Any, **_kw: Any) -> None:
        sent_cmds.append(str(cmd))

    async def _fake_send_req(req: Any) -> None:
        sent_reqs.append(str(req))
        if str(req) == "*#2*21*10##":
            resync_done.set()

    handler.send = AsyncMock(side_effect=_fake_send)
    handler.send_status_request = AsyncMock(side_effect=_fake_send_req)

    disconnect_flips = 0
    orig_state_change = handler._on_event_connection_state_change

    def _spy_state_change(connected: bool) -> None:
        nonlocal disconnect_flips
        if not connected:
            disconnect_flips += 1
        orig_state_change(connected)

    handler._on_event_connection_state_change = _spy_state_change  # type: ignore[method-assign]

    inband_reconnect_calls = 0
    orig_inband_reconnect = handler._on_event_inband_reconnect

    def _spy_inband_reconnect() -> None:
        nonlocal inband_reconnect_calls
        inband_reconnect_calls += 1
        orig_inband_reconnect()

    handler._on_event_inband_reconnect = _spy_inband_reconnect  # type: ignore[method-assign]
    handler.is_connected = False
    handler._event_runner.is_connected = False

    real_gw = OWNGateway({"address": "127.0.0.1", "port": port, "password": ""})
    session = OWNEventSession(
        gateway=real_gw,
        on_state_change=handler._on_event_connection_state_change,
    )
    runner = handler._event_runner
    runner._terminate_listener = False
    handler._terminate_listener = False

    read_task = asyncio.create_task(runner._read_event_session(session))
    disconnect_flips_during_reconnect = -1
    connections_during_test = 0
    inband_calls_during_reconnect = -1
    try:
        await asyncio.wait_for(conn1_established.wait(), timeout=5.0)
        await asyncio.wait_for(handler._event_session_ready.wait(), timeout=5.0)
        await hass.async_block_till_done()
        assert connections_seen == 1
        assert handler.is_connected is True
        assert handler.event_connections == 1
        assert disconnect_flips == 0
        assert inband_reconnect_calls == 0
        assert sent_cmds == []
        assert sent_reqs == []
        assert handler._lock_resync_task is None

        handler._initial_discovery_done.set()
        drop_conn1.set()

        await asyncio.wait_for(reconnected_event.wait(), timeout=5.0)
        await asyncio.wait_for(resync_done.wait(), timeout=5.0)
        resync_task = handler._lock_resync_task
        assert resync_task is not None
        await asyncio.wait_for(resync_task, timeout=5.0)
        await hass.async_block_till_done()
        disconnect_flips_during_reconnect = disconnect_flips
        connections_during_test = connections_seen
        inband_calls_during_reconnect = inband_reconnect_calls
        assert handler.is_connected is True
        assert handler.event_connections == 2
        assert handler.connected_since is not None
    finally:
        runner._terminate_listener = True
        read_task.cancel()
        drop_conn1.set()
        release_second_conn.set()
        await session.close()
        await asyncio.gather(read_task, return_exceptions=True)
        server.close()
        await server.wait_closed()

    assert connections_during_test == 2
    assert disconnect_flips_during_reconnect == 0
    assert inband_calls_during_reconnect == 1
    assert inband_reconnect_calls == 1
    assert sent_cmds == ["*14*0*21##", "*14*0*62##"]
    assert sent_reqs == ["*#2*21*10##"]

    await handler.close_listener()


@pytest.mark.asyncio
async def test_startup_reapply_timeout_defers_locks_across_sweep_and_unload_cancels_cleanly(
    hass: HomeAssistant,
) -> None:
    """If `_event_session_ready.wait()` times out in `initial_discovery()`, restored locked
    keys are deferred and still re-applied when the event session connects (even before
    `_initial_discovery_done` is set and even if a racing `*#2*0##` sent `SHUTTER_INFO=0`);
    `close_listener()` cancels the wait immediately without hanging or deferring."""
    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:84",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    dim21: MyHOMECover = covers["21"]
    cov62: MyHOMECover = covers["62"]

    handler._initial_discovery_done.clear()
    handler._actuator_locks.clear()
    dim21._actuator_locked = None
    cov62._actuator_locked = None
    dim21._restore_actuator_lock(State("cover.dim10_21", "open", {"actuator_locked": True}))
    cov62._restore_actuator_lock(State("cover.shutter_62", "open", {"actuator_locked": True}))
    handler.is_connected = False
    handler._event_session_ready.clear()

    sent_cmds: list[str] = []

    async def _fake_send(cmd: Any, **_kw: Any) -> None:
        sent_cmds.append(str(cmd))
        handler._actuator_locks.observe(cmd)

    sweep_entered = asyncio.Event()
    sweep_continue = asyncio.Event()

    async def _slow_send_paced(frames: Any, **_kw: Any) -> list[str]:
        sweep_entered.set()
        dim21.handle_event(OWNEvent.parse("*#2*21*10*10*80*001*0##"))
        assert handler._actuator_locks.is_locked("21") is False
        handler._on_event_connection_state_change(True)
        await asyncio.wait_for(sweep_continue.wait(), timeout=5.0)
        return list(frames)

    handler.send = AsyncMock(side_effect=_fake_send)
    handler.send_paced = AsyncMock(side_effect=_slow_send_paced)

    with patch("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.02):
        disc_task = asyncio.create_task(handler.initial_discovery())
        await asyncio.wait_for(sweep_entered.wait(), timeout=5.0)
        resync_task = handler._lock_resync_task
        assert resync_task is not None
        await asyncio.wait_for(resync_task, timeout=5.0)
        sweep_continue.set()
        await asyncio.wait_for(disc_task, timeout=5.0)

    assert sent_cmds == ["*14*0*21##", "*14*0*62##"]
    assert handler._deferred_startup_lock_keys == set()
    assert dim21.actuator_locked is True
    assert cov62.actuator_locked is True

    # Part B: close_listener() while waiting on _event_session_ready wakes immediately
    sent_cmds.clear()
    handler._initial_discovery_done.clear()
    handler.is_connected = False
    handler._event_session_ready.clear()
    handler.send_paced = AsyncMock(return_value=[])
    disc_task2 = asyncio.create_task(handler.initial_discovery())
    await asyncio.sleep(0)
    assert handler._awaiting_startup_event_session is True
    await handler.close_listener()
    await asyncio.wait_for(disc_task2, timeout=2.0)
    assert sent_cmds == []
    assert handler._deferred_startup_lock_keys == set()


@pytest.mark.asyncio
async def test_secondary_startup_reapply_and_secondary_before_primary_boot_race(
    hass: HomeAssistant,
) -> None:
    """Verify both directions of secondary-before-primary startup:
    1. Secondary has its own restored entity before primary loads -> reads primary's option and
       re-applies before sweep without duplicating when primary later runs initial_discovery().
    2. Secondary (`delegated_whos={2}` or Tier-3 `_who14_secondary`) finishes `initial_discovery()`
       BEFORE primary loads/restores entities into `primary._actuator_locks` -> primary's startup
       and late RestoreEntity/`_sync_secondary_gateways` trigger lock catch-up on the secondary!"""
    primary_mac = "00:03:50:10:51:85"
    primary_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: primary_mac,
            CONF_HOST: "192.168.1.185",
            CONF_PORT: 20000,
            CONF_NAME: "F461",
            CONF_PASSWORD: "12345",
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_PLATFORMS: {},
        },
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
        unique_id=primary_mac,
    )
    primary_entry.add_to_hass(hass)

    sec_entry, secondary = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:51:86",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: primary_mac,
            CONF_DELEGATED_WHOS: [2],
        },
        reapply_actuator_locks=False,
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "Sec Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    covers = await _setup_covers(hass, sec_entry, secondary)
    dim21: MyHOMECover = covers["21"]

    assert secondary._get_primary_gateway() is None
    assert secondary._reapply_actuator_locks_enabled() is True

    secondary._initial_discovery_done.clear()
    secondary._actuator_locks.clear()
    secondary._actuator_locks.register(dim21)
    dim21._actuator_locked = None
    dim21._restore_actuator_lock(State("cover.sec_dim10_21", "open", {"actuator_locked": True}))
    secondary.is_connected = True
    secondary._event_session_ready.set()

    sec_timeline: list[str] = []
    secondary.send = AsyncMock(side_effect=lambda cmd, **_kw: sec_timeline.append(f"send:{cmd}"))
    secondary.send_paced = AsyncMock(
        side_effect=lambda frames, **_kw: (
            sec_timeline.append(f"sweep:{','.join(frames)}"),
            list(frames),
        )[1]
    )

    await secondary.initial_discovery()
    assert sec_timeline[0] == "send:*14*0*21##"
    assert sec_timeline[1].startswith("sweep:")

    # Now primary loads AFTER secondary already finished initial_discovery()!
    # Primary restores WHO=1 light "06" AND WHO=2 cover "22" (owned by primary entry).
    pri_gw = MyHOMEGatewayHandler(
        hass,
        primary_entry,
        generate_events=False,
        broadcast_resync=False,
        reapply_actuator_locks=True,
    )
    pri_gw.is_connected = True
    pri_gw._available = True
    pri_gw._event_session_ready.set()
    pri_runtime = MyHOMERuntimeData(
        gateway=pri_gw,
        platforms={
            COVER_PLATFORM: {
                "22": {CONF_WHERE: "22", CONF_NAME: "Pri Cover 22", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    primary_entry.runtime_data = pri_runtime
    hass.data.setdefault(DOMAIN, {})[primary_mac] = {
        "entity": pri_gw,
        CONF_PLATFORMS: pri_runtime.platforms,
    }
    pri_covers = await _setup_covers(hass, primary_entry, pri_gw)
    cov22: MyHOMECover = pri_covers["22"]
    light06 = _make_light(hass, primary_entry, pri_gw, "06")
    cov22._actuator_locked = None
    cov22._restore_actuator_lock(State("cover.pri_22", "open", {"actuator_locked": True}))
    light06._actuator_locked = None
    pri_gw._actuator_locks.set_point_lock("06", None, True, observed=False)

    sec_timeline.clear()
    pri_cmds: list[str] = []
    pri_gw.send = AsyncMock(side_effect=lambda cmd, **_kw: pri_cmds.append(str(cmd)))
    pri_gw.send_paced = AsyncMock(return_value=[])

    await pri_gw.initial_discovery()
    # Primary sends WHO=1 (*14*0*06##); secondary catches up ONLY newly restored WHO=2 (*14*0*22##)
    # without re-sending *14*0*21##!
    assert pri_cmds == ["*14*0*06##"]
    assert sec_timeline == ["send:*14*0*22##"]

    # Late RestoreEntity / _sync_secondary_gateways catch-up after pri_gw._initial_discovery_done is set:
    sec_timeline.clear()
    cov23_ent = MagicMock(
        spec=[
            "_who",
            "_platform",
            "_where",
            "_interface",
            "_actuator_locked",
            "_attr_extra_state_attributes",
            "_publish_state",
        ]
    )
    cov23_ent._who = "2"
    cov23_ent._platform = "cover"
    cov23_ent._where = "23"
    cov23_ent._interface = None
    cov23_ent._actuator_locked = None
    cov23_ent._attr_extra_state_attributes = {}
    pri_gw._actuator_locks.register(cov23_ent)
    pri_gw._actuator_locks.set_point_lock("23", None, True, observed=False)
    await hass.async_block_till_done()
    assert sec_timeline == ["send:*14*0*23##"]

    # Also test Tier-3 secondary (F461 with delegated_whos={22}) booting before F455 refusing primary,
    # including when secondary is disconnected during catch-up (defers until secondary reconnects)
    f455_mac = "00:03:50:10:51:90"
    _, f455_pri = _make_gateway(
        hass,
        model="F455",
        mac=f455_mac,
        reapply_actuator_locks=True,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
    )
    _, tier3_sec = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:91",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: f455_mac,
            CONF_DELEGATED_WHOS: [22],
        },
    )
    tier3_cmds: list[str] = []
    f455_cmds: list[str] = []
    tier3_sec.send = AsyncMock(side_effect=lambda cmd, **_kw: tier3_cmds.append(str(cmd)))
    f455_pri.send = AsyncMock(side_effect=lambda cmd, **_kw: f455_cmds.append(str(cmd)))
    f455_pri.send_paced = AsyncMock(return_value=[])

    # Secondary temporarily disconnected when primary runs initial_discovery() -> deferred on secondary!
    tier3_sec.is_connected = False
    f455_pri._initial_discovery_done.clear()
    _make_light(hass, primary_entry, f455_pri, "11")
    f455_pri._actuator_locks.set_point_lock("11", None, True, observed=False)
    await f455_pri.initial_discovery()
    assert f455_cmds == []
    assert tier3_sec._deferred_startup_lock_keys == {("11", None)}

    tier3_sec._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert tier3_cmds == ["*14*0*11##"]
    assert tier3_sec._deferred_startup_lock_keys == set()

    # Also cover _sync_secondary_gateways adopting unobserved lock from secondary manager after discovery
    tier3_cmds.clear()
    tier3_sec._actuator_locks._locks[("15", None)] = True
    tier3_sec._actuator_locks._lock_seq[("15", None)] = 999999
    f455_pri._actuator_locks._sync_secondary_gateways()
    await hass.async_block_till_done()
    assert tier3_cmds == ["*14*0*15##"]

    # Orphan follower whose primary entry does not exist at all -> False
    _, orphan = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:51:87",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: "00:03:50:99:99:99",
            CONF_DELEGATED_WHOS: [2],
        },
        reapply_actuator_locks=False,
    )
    assert orphan._reapply_actuator_locks_enabled() is False
    assert orphan._loaded_secondaries() == []

    # Cover secondary catch-up edge branches:
    # - _schedule_secondary_startup_lock_catchup when reapply_actuator_locks is False
    # - secondary with _initial_discovery_done unset (not yet discovered)
    # - secondary with empty reapply scope (delegated_whos={22} on WHO 14-capable primary)
    # - secondary whose keys are already in _startup_reapplied_keys (not pending_keys)
    # - cancelling a prior pending _lock_resync_task in both primary startup and secondary catch-up
    # - unloaded secondary ConfigEntry (sec is None in _secondary_handles_who14_for)
    pri_gw.reapply_actuator_locks = False
    hass.config_entries.async_update_entry(
        primary_entry, options={**primary_entry.options, CONF_REAPPLY_ACTUATOR_LOCKS: False}
    )
    pri_gw._schedule_secondary_startup_lock_catchup()
    hass.config_entries.async_update_entry(
        primary_entry, options={**primary_entry.options, CONF_REAPPLY_ACTUATOR_LOCKS: True}
    )
    pri_gw.reapply_actuator_locks = True

    _, undis_sec = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:92",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: primary_mac,
            CONF_DELEGATED_WHOS: [1],
        },
    )
    undis_sec._initial_discovery_done.clear()
    _, audio_sec = _make_gateway(
        hass,
        model="MH202",
        mac="00:03:50:10:51:93",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: primary_mac,
            CONF_DELEGATED_WHOS: [22],
        },
    )
    unloaded_sec_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MAC: "00:03:50:10:51:94", CONF_HOST: "192.0.2.94", CONF_PORT: 20000, CONF_NAME: "F461"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: primary_mac,
            CONF_DELEGATED_WHOS: [1],
        },
        unique_id="00:03:50:10:51:94",
    )
    unloaded_sec_entry.add_to_hass(hass)
    await undis_sec.close_listener()
    await hass.config_entries.async_remove(undis_sec.config_entry.entry_id)
    assert pri_gw._secondary_handles_who14_for(1) is False
    await hass.config_entries.async_remove(unloaded_sec_entry.entry_id)

    # Re-add an undis_sec (not yet discovered) + pre-existing pending tasks on pri_gw & secondary
    _, undis_sec2 = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:95",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: primary_mac,
            CONF_DELEGATED_WHOS: [9],
        },
    )
    undis_sec2._initial_discovery_done.clear()
    # First trigger with all secondary keys already in _startup_reapplied_keys -> not pending_keys
    secondary._startup_reapplied_keys.update({("21", None), ("22", None), ("23", None)})
    pri_gw._schedule_secondary_startup_lock_catchup()

    # Now add a new WHO=2 key "24" while secondary has an unfinished _lock_resync_task -> cancels old task!
    never_done_sec = asyncio.create_task(asyncio.Event().wait())
    secondary._lock_resync_task = never_done_sec
    cov24_ent = MagicMock(
        spec=[
            "_who",
            "_platform",
            "_where",
            "_interface",
            "_actuator_locked",
            "_attr_extra_state_attributes",
            "_publish_state",
        ]
    )
    cov24_ent._who = "2"
    cov24_ent._platform = "cover"
    cov24_ent._where = "24"
    cov24_ent._interface = None
    cov24_ent._actuator_locked = None
    cov24_ent._attr_extra_state_attributes = {}
    pri_gw._actuator_locks.register(cov24_ent)
    pri_gw._actuator_locks.set_point_lock("24", None, True, observed=False)
    await asyncio.gather(never_done_sec, return_exceptions=True)
    assert never_done_sec.cancelled()
    await hass.async_block_till_done()

    # Also cover pre-existing unfinished _lock_resync_task on pri_gw when _run_startup_lock_reapply starts
    never_done_pri = asyncio.create_task(asyncio.Event().wait())
    pri_gw._lock_resync_task = never_done_pri
    await pri_gw._run_startup_lock_reapply()
    await asyncio.gather(never_done_pri, return_exceptions=True)
    assert never_done_pri.cancelled()

    await undis_sec2.close_listener()
    await audio_sec.close_listener()
    await orphan.close_listener()
    await tier3_sec.close_listener()
    await f455_pri.close_listener()
    await secondary.close_listener()
    await pri_gw.close_listener()


@pytest.mark.asyncio
async def test_mid_sweep_inband_and_full_reconnect_triggers_lock_resync(
    hass: HomeAssistant,
) -> None:
    """In-band and full reconnects occurring during the startup sweep window (after startup
    lock resync ran or was deferred, before `_initial_discovery_done` is set) must still
    trigger lock re-apply and Dim 10 polls without firing on a late cold-start first connect."""
    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:51:88",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    covers = await _setup_covers(hass, entry, handler)
    dim21: MyHOMECover = covers["21"]

    handler._actuator_locks.set_point_lock("21", None, True, observed=True)
    handler._actuator_locks.set_point_lock("62", None, True, observed=True)

    sent_cmds: list[str] = []
    sent_reqs: list[str] = []

    async def _fake_send(cmd: Any, **_kw: Any) -> None:
        sent_cmds.append(str(cmd))
        handler._actuator_locks.observe(cmd)

    async def _fake_send_req(req: Any) -> None:
        sent_reqs.append(str(req))

    handler.send = AsyncMock(side_effect=_fake_send)
    handler.send_status_request = AsyncMock(side_effect=_fake_send_req)

    # 1. Mid-sweep in-band reconnect AFTER startup lock resync ran (reapply_actuator_locks=True)
    handler._initial_discovery_done.clear()
    sweep_entered = asyncio.Event()
    sweep_release = asyncio.Event()

    async def _sweep_pause(frames: Any, **_kw: Any) -> list[str]:
        sweep_entered.set()
        await asyncio.wait_for(sweep_release.wait(), timeout=5.0)
        return list(frames)

    handler.send_paced = AsyncMock(side_effect=_sweep_pause)
    disc_task = asyncio.create_task(handler.initial_discovery())
    await asyncio.wait_for(sweep_entered.wait(), timeout=5.0)
    assert sent_cmds == ["*14*0*21##", "*14*0*62##"]
    assert sent_reqs == []
    assert not handler._initial_discovery_done.is_set()
    assert handler._startup_sweep_in_progress is True

    sent_cmds.clear()
    handler._on_event_inband_reconnect()
    resync_task = handler._lock_resync_task
    assert resync_task is not None
    await asyncio.wait_for(resync_task, timeout=5.0)
    assert sent_cmds == ["*14*0*21##", "*14*0*62##"]
    assert sent_reqs == ["*#2*21*10##"]

    # 2. Mid-sweep full disconnect -> reconnect in the same startup sweep window
    sent_cmds.clear()
    sent_reqs.clear()
    handler._on_event_connection_state_change(False)
    assert handler._startup_sweep_disconnected is True
    handler._on_event_connection_state_change(True)
    assert handler._startup_sweep_disconnected is False
    resync_task2 = handler._lock_resync_task
    assert resync_task2 is not None
    await asyncio.wait_for(resync_task2, timeout=5.0)
    assert sent_cmds == ["*14*0*21##", "*14*0*62##"]
    assert sent_reqs == ["*#2*21*10##"]

    sweep_release.set()
    await asyncio.wait_for(disc_task, timeout=5.0)
    assert handler._startup_sweep_in_progress is False
    assert handler._startup_sweep_disconnected is False
    assert handler._initial_discovery_done.is_set()

    # 3. Mid-sweep in-band reconnect when startup lock resync was DEFERRED after timeout
    sent_cmds.clear()
    sent_reqs.clear()
    handler._initial_discovery_done.clear()
    handler.is_connected = False
    handler._event_session_ready.clear()
    sweep_entered.clear()
    sweep_release.clear()

    with patch("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.02):
        disc_task3 = asyncio.create_task(handler.initial_discovery())
        await asyncio.wait_for(sweep_entered.wait(), timeout=5.0)
    assert handler._deferred_startup_lock_keys == {("21", None), ("62", None)}
    dim21.handle_event(OWNEvent.parse("*#2*21*10*10*75*001*0##"))
    assert handler._actuator_locks.is_locked("21") is False
    handler.is_connected = True
    handler._on_event_inband_reconnect()
    resync_task3 = handler._lock_resync_task
    assert resync_task3 is not None
    await asyncio.wait_for(resync_task3, timeout=5.0)
    assert sent_cmds == ["*14*0*21##", "*14*0*62##"]
    assert sent_reqs == ["*#2*21*10##"]
    assert handler._deferred_startup_lock_keys == set()
    sweep_release.set()
    await asyncio.wait_for(disc_task3, timeout=5.0)

    # 4. Mid-sweep in-band reconnect with reapply_actuator_locks=False polls Dim 10 only;
    #    late cold-start first connect (never disconnected during sweep) does NOT fire resync.
    sent_cmds.clear()
    sent_reqs.clear()
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_REAPPLY_ACTUATOR_LOCKS: False}
    )
    handler.reapply_actuator_locks = False
    handler._initial_discovery_done.clear()
    handler.is_connected = False
    handler._event_session_ready.clear()
    sweep_entered.clear()
    sweep_release.clear()

    disc_task4 = asyncio.create_task(handler.initial_discovery())
    await asyncio.wait_for(sweep_entered.wait(), timeout=5.0)
    handler._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert sent_cmds == []
    assert sent_reqs == []
    handler._on_event_inband_reconnect()
    resync_task4 = handler._lock_resync_task
    assert resync_task4 is not None
    await asyncio.wait_for(resync_task4, timeout=5.0)
    assert sent_cmds == []
    assert sent_reqs == ["*#2*21*10##"]
    sweep_release.set()
    await asyncio.wait_for(disc_task4, timeout=5.0)

    # 5. Disconnect halfway through startup async_resync_actuator_locks preserves startup_keys
    sent_cmds.clear()
    sent_reqs.clear()
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_REAPPLY_ACTUATOR_LOCKS: True}
    )
    handler.reapply_actuator_locks = True
    handler._initial_discovery_done.clear()
    handler.is_connected = True
    handler._event_session_ready.set()
    sweep_entered.clear()
    sweep_release.clear()

    async def _drop_on_first_send(cmd: Any, **_kw: Any) -> None:
        sent_cmds.append(str(cmd))
        handler._on_event_connection_state_change(False)

    handler.send = AsyncMock(side_effect=_drop_on_first_send)
    disc_task5 = asyncio.create_task(handler.initial_discovery())
    await asyncio.wait_for(sweep_entered.wait(), timeout=5.0)
    assert sent_cmds == ["*14*0*21##"]
    assert handler._deferred_startup_lock_keys == {("21", None), ("62", None)}

    sent_cmds.clear()
    handler.send = AsyncMock(side_effect=_fake_send)
    handler._on_event_connection_state_change(True)
    resync_task5 = handler._lock_resync_task
    assert resync_task5 is not None
    await asyncio.wait_for(resync_task5, timeout=5.0)
    assert sent_cmds == ["*14*0*21##", "*14*0*62##"]
    assert handler._deferred_startup_lock_keys == set()
    sweep_release.set()
    await asyncio.wait_for(disc_task5, timeout=5.0)

    await handler.close_listener()


@pytest.mark.asyncio
async def test_who14_tx_capability_dim10_model_gates_remote_blocked_and_multi_gateway_ownership(
    hass: HomeAssistant,
) -> None:
    """Verify Review #2 Items 3.1, 4.4 & 5:
    1. `L4686SDK` (and aliases) is in `WHO14_COMMANDS_REFUSED`, omits `14` from
       `gateway_delegatable_whos`, omits Lock/Unlock buttons, and never sends `*14*0*W##` NACKs,
       yet DOES poll `*#2*W*10##` on reconnect.
    2. Standalone `F455` and `F450` send neither `*14*0*W##` nor `*#2*W*10##`.
    3. `F460` over remote LAN (`BlockWho`) sends neither `*14*0*W##` nor `*#2*W*10##` and reports
       `is_who_available(14) is False` / `peer_handles_who(..., 14) is False`, whereas `F460` over
       loopback (`127.0.0.1`) allows both!
    4. `*#2*W*10##` reconnect polls run strictly on the 9 Dimension 10-capable models and are
       skipped on `F455`, `F450`, `Generic`, and legacy `bt_luci` (`H4684`, `MH200`, `F453`,
       `F453AV`, `MH200N`).
    5. Tier 1 (`delegated_whos={14}`), Tier 3 (WHO 14-refusing primary + capable secondary),
       WHO 14-refusing WHO=2 secondary (`L4686SDK`), and unregistered locked keys (`locked_keys`)
       send `*14*0*W##` exactly once without duplicating or NACKing."""
    assert WHO14_COMMANDS_REFUSED == frozenset({"F450", "F455", "L4686SDK"})
    assert WHO2_DIM10_REQUEST_SUPPORTED == frozenset(
        {"3488", "F454", "F459", "F460", "F461", "L4686SDK", "MH201", "MH202", "MYHOMESERVER1"}
    )
    for sdk_alias in ("L4686SDK", "3559", "088230", "N4686SDK"):
        assert 14 not in gateway_delegatable_whos(sdk_alias)

    # 1. L4686SDK omits WHO=14 buttons, never sends *14*0*W##, yet polls *#2*21*10## on reconnect
    sdk_entry, sdk_gw = _make_gateway(
        hass,
        model="L4686SDK",
        mac="00:03:50:10:52:01",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "SDK Dim10 21", CONF_ADVANCED_SHUTTER: True},
            },
            "button": {
                "05": {CONF_WHO: "1", CONF_WHERE: "05", CONF_NAME: "Light 05"},
            },
        },
    )
    assert sdk_gw.supports_who14_commands is False
    assert sdk_gw.is_who_available(14) is False
    btn_added: list[Any] = []
    assert await button_mod.async_setup_entry(hass, sdk_entry, btn_added.extend) is True
    assert not any(
        isinstance(e, (button_mod.DisableCommandButtonEntity, button_mod.EnableCommandButtonEntity))
        for e in btn_added
    )

    await _setup_covers(hass, sdk_entry, sdk_gw)
    sdk_gw._actuator_locks.set_point_lock("21", None, True, observed=True)
    sdk_cmds: list[str] = []
    sdk_reqs: list[str] = []
    sdk_gw.send = AsyncMock(side_effect=lambda c, **_kw: sdk_cmds.append(str(c)))
    sdk_gw.send_status_request = AsyncMock(side_effect=lambda r: sdk_reqs.append(str(r)))
    sdk_gw._on_event_connection_state_change(False)
    sdk_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert sdk_cmds == []
    assert sdk_reqs == ["*#2*21*10##"]
    await sdk_gw.close_listener()

    # 2. F460 remote LAN vs F460 loopback (127.0.0.1)
    for host, expect_allowed, mac_sfx in (
        ("192.168.1.60", False, "02"),
        ("127.0.0.1", True, "03"),
    ):
        f460_entry, f460_gw = _make_gateway(
            hass,
            model="F460",
            mac=f"00:03:50:10:52:{mac_sfx}",
            host=host,
            reapply_actuator_locks=True,
            platforms={
                COVER_PLATFORM: {
                    "21": {CONF_WHERE: "21", CONF_NAME: "F460 Dim10", CONF_ADVANCED_SHUTTER: True},
                }
            },
        )
        assert f460_gw._own_supports_who14_commands is expect_allowed
        assert peer_handles_who(f460_gw, 14) is expect_allowed
        assert peer_handles_who_tx(f460_gw, 14) is expect_allowed
        assert f460_gw.is_who_available(14) is expect_allowed
        await _setup_covers(hass, f460_entry, f460_gw)
        f460_gw._actuator_locks.set_point_lock("21", None, True, observed=True)
        cmds: list[str] = []
        reqs: list[str] = []
        f460_gw.send = AsyncMock(side_effect=lambda c, **_kw: cmds.append(str(c)))
        f460_gw.send_status_request = AsyncMock(side_effect=lambda r: reqs.append(str(r)))
        f460_gw._on_event_connection_state_change(False)
        f460_gw._on_event_connection_state_change(True)
        await hass.async_block_till_done()
        assert cmds == (["*14*0*21##"] if expect_allowed else [])
        assert reqs == (["*#2*21*10##"] if expect_allowed else [])
        await f460_gw.close_listener()

    # 3. Exhaustive Dim 10 model gate check across supported vs excluded models
    for idx, (model, should_poll_dim10) in enumerate(
        (
            ("3488", True),
            ("F454", True),
            ("F459", True),
            ("F461", True),
            ("MH202", True),
            ("MyHomeServer1", True),
            ("MH201", True),
            ("F455", False),
            ("F450", False),
            ("H4684", False),
            ("MH200", False),
            ("F453", False),
            ("F453AV", False),
            ("MH200N", False),
            ("Generic", False),
        ),
        start=10,
    ):
        _, m_gw = _make_gateway(
            hass,
            model=model,
            mac=f"00:03:50:10:52:{idx:02x}",
            reapply_actuator_locks=False,
        )
        assert m_gw._can_poll_dim10_locks() is should_poll_dim10, f"Mismatch for {model}"
        await m_gw.close_listener()

    # 4. Tier 1 explicit WHO 14 delegation (`delegated_whos={14}`) + unregistered key ownership
    t1_pri_mac = "00:03:50:10:52:40"
    t1_pri_entry, t1_pri = _make_gateway(
        hass,
        model="F461",
        mac=t1_pri_mac,
        reapply_actuator_locks=True,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "T1 Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    _, t1_sec = _make_gateway(
        hass,
        model="MH202",
        mac="00:03:50:10:52:41",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: t1_pri_mac,
            CONF_DELEGATED_WHOS: [14],
        },
    )
    await _setup_covers(hass, t1_pri_entry, t1_pri)
    _make_light(hass, t1_pri_entry, t1_pri, "06")
    t1_pri._actuator_locks.set_point_lock("06", None, True, observed=True)
    t1_pri._actuator_locks.set_point_lock("21", None, True, observed=True)
    t1_pri._actuator_locks.set_point_lock("91", None, True, observed=True)  # unregistered!

    t1_pri_cmds: list[str] = []
    t1_pri_reqs: list[str] = []
    t1_sec_cmds: list[str] = []
    t1_sec_reqs: list[str] = []
    t1_pri.send = AsyncMock(side_effect=lambda c, **_kw: t1_pri_cmds.append(str(c)))
    t1_pri.send_status_request = AsyncMock(side_effect=lambda r: t1_pri_reqs.append(str(r)))
    t1_sec.send = AsyncMock(side_effect=lambda c, **_kw: t1_sec_cmds.append(str(c)))
    t1_sec.send_status_request = AsyncMock(side_effect=lambda r: t1_sec_reqs.append(str(r)))

    # Primary reconnects -> polls Dim 10 (it owns WHO=2) without duplicating *14*0* writes!
    t1_pri._on_event_connection_state_change(False)
    t1_pri._on_event_connection_state_change(True)
    t1_sec._on_event_connection_state_change(False)
    t1_sec._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert t1_pri_cmds == []
    assert t1_pri_reqs == ["*#2*21*10##"]
    assert t1_sec_cmds == ["*14*0*06##", "*14*0*21##", "*14*0*91##"]
    assert t1_sec_reqs == []
    await t1_sec.close_listener()
    await t1_pri.close_listener()

    # 5. Split WHOs (`Primary F461` WHO=1 + `Secondary F461` WHO=2): unregistered key `"91"` sent
    #    ONLY by primary, never duplicated by secondary; AND if WHO=2 secondary is `L4686SDK`
    #    (refuses WHO=14 TX), primary retains WHO=14 re-apply for WHO=2 while L4686SDK polls Dim 10!
    sp_pri_mac = "00:03:50:10:52:50"
    sp_pri_entry, sp_pri = _make_gateway(
        hass,
        model="F461",
        mac=sp_pri_mac,
        reapply_actuator_locks=True,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "SP Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    sp_sec_entry, sp_sec = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:52:51",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: sp_pri_mac,
            CONF_DELEGATED_WHOS: [2],
        },
    )
    await _setup_covers(hass, sp_pri_entry, sp_pri)
    _make_light(hass, sp_pri_entry, sp_pri, "06")
    sp_pri._actuator_locks.set_point_lock("06", None, True, observed=True)
    sp_pri._actuator_locks.set_point_lock("21", None, True, observed=True)
    sp_pri._actuator_locks.set_point_lock("91", None, True, observed=True)  # unregistered!

    sp_pri_cmds: list[str] = []
    sp_sec_cmds: list[str] = []
    sp_pri.send = AsyncMock(side_effect=lambda c, **_kw: sp_pri_cmds.append(str(c)))
    sp_pri.send_status_request = AsyncMock()
    sp_sec.send = AsyncMock(side_effect=lambda c, **_kw: sp_sec_cmds.append(str(c)))
    sp_sec.send_status_request = AsyncMock()

    sp_pri._on_event_connection_state_change(False)
    sp_pri._on_event_connection_state_change(True)
    sp_sec._on_event_connection_state_change(False)
    sp_sec._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert sp_pri_cmds == ["*14*0*06##", "*14*0*91##"]
    assert sp_sec_cmds == ["*14*0*21##"]
    await sp_sec.close_listener()
    await hass.config_entries.async_remove(sp_sec_entry.entry_id)

    # Replace secondary with L4686SDK delegating WHO=2 (refuses WHO=14 TX, supports Dim 10!)
    _, sdk_sec = _make_gateway(
        hass,
        model="L4686SDK",
        mac="00:03:50:10:52:52",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: sp_pri_mac,
            CONF_DELEGATED_WHOS: [2],
        },
    )
    sp_pri_cmds.clear()
    sdk_sec_cmds: list[str] = []
    sdk_sec_reqs: list[str] = []
    sdk_sec.send = AsyncMock(side_effect=lambda c, **_kw: sdk_sec_cmds.append(str(c)))
    sdk_sec.send_status_request = AsyncMock(side_effect=lambda r: sdk_sec_reqs.append(str(r)))

    sp_pri._on_event_connection_state_change(False)
    sp_pri._on_event_connection_state_change(True)
    sdk_sec._on_event_connection_state_change(False)
    sdk_sec._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    assert sp_pri_cmds == ["*14*0*06##", "*14*0*21##", "*14*0*91##"]
    assert sdk_sec_cmds == []
    assert sdk_sec_reqs == ["*#2*21*10##"]

    # Also cover remote-blocked WHO=1/2 filtering when _own_supports_who14_commands is True
    with patch.object(sp_pri, "_profile_supports_who_tx", return_value=False):
        assert sp_pri._actuator_lock_reapply_scope() == (frozenset(), False)

    await sdk_sec.close_listener()
    await sp_pri.close_listener()


@pytest.mark.asyncio
async def test_inband_reconnect_during_startup_lock_reapply_and_deferred_state(
    hass: HomeAssistant,
) -> None:
    """Review #6134863327 Item 3:
    1. Cold-start `_on_event_inband_reconnect()` before `initial_discovery()` with empty
       `_deferred_startup_lock_keys` does nothing.
    2. Mid-flight `_on_event_inband_reconnect()` during `initial_discovery()` ->
       `_run_startup_lock_reapply()` (after `*14*0*06##` resolved and while `*14*0*62##` is
       blocked on an unresolved `Future`) cancels the initial task and `62`'s pending `Future`
       immediately, clears `_startup_reapplied_keys`, re-sends BOTH `*14*0*06##` and `*14*0*62##`
       on a replacement `startup=True` task, and holds `send_paced` (`*#1*0##` / `*#2*0##`) until
       the replacement task finishes.
    3. `_on_event_inband_reconnect()` when `_startup_reapply_in_progress`, `_initial_discovery_done`,
       and `_startup_sweep_in_progress` are all `False` while `_deferred_startup_lock_keys` is
       non-empty schedules `startup=True` resync (unless `_awaiting_startup_event_session` is True)."""
    entry, handler = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:52:60",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
                "21": {CONF_WHERE: "21", CONF_NAME: "Dim10 21", CONF_ADVANCED_SHUTTER: True},
            }
        },
    )
    await _setup_covers(hass, entry, handler)
    _make_light(hass, entry, handler, "06")
    mgr = handler._actuator_locks

    # 1. Cold-start before discovery with empty _deferred_startup_lock_keys -> no-op
    handler._initial_discovery_done.clear()
    mgr.clear()
    mgr.set_point_lock("06", None, True, observed=False)
    mgr.set_point_lock("62", None, True, observed=False)
    assert handler._startup_reapply_in_progress is False
    assert handler._startup_sweep_in_progress is False
    assert handler._deferred_startup_lock_keys == set()
    assert handler._lock_resync_task is None

    handler._on_event_inband_reconnect()
    assert handler._lock_resync_task is None

    # 2. Mid-flight in-band reconnect during initial_discovery() -> _run_startup_lock_reapply()
    loop = asyncio.get_running_loop()
    timeline: list[str] = []
    sent_reqs: list[str] = []
    first_62_fut: asyncio.Future[float] = loop.create_future()
    second_62_fut: asyncio.Future[float] = loop.create_future()
    first_62_entered = asyncio.Event()
    second_62_entered = asyncio.Event()
    attempts_62 = 0

    async def _staged_startup_send(cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        nonlocal attempts_62
        raw = str(cmd)
        if raw == "*14*0*06##":
            timeline.append("send:*14*0*06##")
            ok_fut: asyncio.Future[float] = loop.create_future()
            ok_fut.set_result(1.0)
            return ok_fut
        assert raw == "*14*0*62##"
        attempts_62 += 1
        timeline.append(f"send{attempts_62}:*14*0*62##")
        if attempts_62 == 1:
            first_62_entered.set()
            return first_62_fut
        second_62_entered.set()
        return second_62_fut

    async def _record_sweep(frames: Any, **_kw: Any) -> list[str]:
        frame_list = list(frames)
        timeline.append(f"sweep:{','.join(frame_list)}")
        return frame_list

    handler.send = AsyncMock(side_effect=_staged_startup_send)
    handler.send_paced = AsyncMock(side_effect=_record_sweep)
    handler.send_status_request = AsyncMock(side_effect=lambda r: sent_reqs.append(str(r)))

    disc_task = asyncio.create_task(handler.initial_discovery())
    await asyncio.wait_for(first_62_entered.wait(), timeout=5.0)
    await asyncio.sleep(0)

    # At this point *14*0*06## succeeded and *14*0*62## is blocked on first_62_fut
    assert handler._startup_reapply_in_progress is True
    assert handler._startup_sweep_in_progress is False
    assert handler._startup_reapplied_keys == {("06", None)}
    assert handler._deferred_startup_lock_keys == {("62", None)}
    initial_task = handler._lock_resync_task
    assert initial_task is not None and not initial_task.done()
    assert not first_62_fut.done()
    assert timeline == ["send:*14*0*06##", "send1:*14*0*62##"]

    # Fire in-band reconnect mid-flight!
    handler._on_event_inband_reconnect()
    assert handler._startup_reapplied_keys == set()
    replacement_task = handler._lock_resync_task
    assert replacement_task is not None and replacement_task is not initial_task

    await asyncio.gather(initial_task, return_exceptions=True)
    assert initial_task.cancelled()
    assert first_62_fut.cancelled()

    # Replacement startup=True task re-sends BOTH *14*0*06## and *14*0*62##;
    # send_paced (*#1*0## / *#2*0##) MUST NOT start while replacement_task is still running!
    await asyncio.wait_for(second_62_entered.wait(), timeout=5.0)
    await asyncio.sleep(0)
    assert not replacement_task.done()
    assert not disc_task.done()
    assert handler._startup_reapply_in_progress is True
    assert handler._startup_sweep_in_progress is False
    assert handler.send_paced.call_count == 0
    assert timeline == [
        "send:*14*0*06##",
        "send1:*14*0*62##",
        "send:*14*0*06##",
        "send2:*14*0*62##",
    ]

    second_62_fut.set_result(1.0)
    await asyncio.wait_for(disc_task, timeout=5.0)

    assert replacement_task.done() and not replacement_task.cancelled()
    assert handler._startup_reapply_in_progress is False
    assert handler._startup_reapplied_keys == {("06", None), ("62", None)}
    assert handler._deferred_startup_lock_keys == set()
    assert sent_reqs == []
    assert len(timeline) == 5 and timeline[4].startswith("sweep:")
    assert "*#1*0##" in timeline[4] and "*#2*0##" in timeline[4]

    # 3. _on_event_inband_reconnect() with _startup_reapply_in_progress=False,
    #    _initial_discovery_done=False, _startup_sweep_in_progress=False, and non-empty
    #    _deferred_startup_lock_keys schedules startup=True resync.
    deferred_cmds: list[str] = []
    sent_reqs.clear()
    handler.send = AsyncMock(side_effect=lambda c, **_kw: deferred_cmds.append(str(c)))

    handler._initial_discovery_done.clear()
    handler._startup_sweep_in_progress = False
    handler._startup_reapply_in_progress = False
    handler._lock_resync_task = None
    mgr.set_point_lock("21", None, True, observed=True)
    mgr.set_point_lock("62", None, False, observed=True)
    handler._startup_reapplied_keys = {("06", None)}
    handler._deferred_startup_lock_keys = {("62", None)}

    scheduled_startup_flags: list[bool] = []
    orig_schedule = handler._schedule_actuator_lock_resync

    def _spy_schedule(*, startup: bool = False) -> None:
        scheduled_startup_flags.append(startup)
        orig_schedule(startup=startup)

    handler._schedule_actuator_lock_resync = _spy_schedule  # type: ignore[method-assign]

    # Guard: while _awaiting_startup_event_session is True, in-band reconnect does not schedule
    handler._awaiting_startup_event_session = True
    handler._on_event_inband_reconnect()
    assert scheduled_startup_flags == []
    assert handler._lock_resync_task is None
    assert handler._startup_reapplied_keys == {("06", None)}

    # Once not awaiting startup session, non-empty _deferred_startup_lock_keys schedules startup=True
    handler._awaiting_startup_event_session = False
    handler._on_event_inband_reconnect()
    assert scheduled_startup_flags == [True]
    deferred_task = handler._lock_resync_task
    assert deferred_task is not None
    await asyncio.wait_for(deferred_task, timeout=5.0)
    assert deferred_cmds == ["*14*0*06##", "*14*0*21##", "*14*0*62##"]
    assert sent_reqs == []
    assert handler._deferred_startup_lock_keys == set()
    assert handler._startup_reapplied_keys == {("06", None), ("21", None), ("62", None)}

    await handler.close_listener()


@pytest.mark.asyncio
async def test_failed_cancelled_and_timed_out_send_preserves_deferred_startup_locks(
    hass: HomeAssistant,
) -> None:
    """Review #6134863327 Item 4:
    When `_can_resync_actuator_locks()` stays `True` during `async_resync_actuator_locks()`,
    any undelivered send (`OSError`, cancelled `Future`, exception `Future`, or timed-out
    `Future` after `_await_resync_write`) must NOT add `key` to `_startup_reapplied_keys` or
    discard `key` from `_deferred_startup_lock_keys`, so the next reconnect retries it."""
    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:52:61",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    await _setup_covers(hass, entry, handler)
    mgr = handler._actuator_locks
    loop = asyncio.get_running_loop()
    key = ("62", None)

    for failure_mode in (
        "raise_oserror",
        "cancelled_future",
        "exception_future",
        "timeout_future",
    ):
        sent_cmds: list[str] = []
        timed_out_fut: asyncio.Future[float] | None = None

        # Clear live lock state in mgr so retry relies strictly on _deferred_startup_lock_keys
        mgr.set_point_lock("62", None, False, observed=True)
        handler._startup_reapplied_keys.clear()
        handler._deferred_startup_lock_keys = {key}
        handler.is_connected = True
        handler._terminate_listener = False

        async def _failing_send(
            cmd: Any,
            *,
            _mode: str = failure_mode,
            _cmds: list[str] = sent_cmds,
        ) -> asyncio.Future[float]:
            nonlocal timed_out_fut
            _cmds.append(str(cmd))
            if _mode == "raise_oserror":
                raise OSError("send failed")
            fut: asyncio.Future[float] = loop.create_future()
            if _mode == "cancelled_future":
                fut.cancel()
            elif _mode == "exception_future":
                fut.set_exception(RuntimeError("write error"))
            else:
                assert _mode == "timeout_future"
                timed_out_fut = fut
            return fut

        handler.send = AsyncMock(side_effect=_failing_send)
        if failure_mode == "timeout_future":
            with patch("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.005):
                await handler.async_resync_actuator_locks(startup=True)
            assert timed_out_fut is not None and timed_out_fut.cancelled()
        else:
            await handler.async_resync_actuator_locks(startup=True)

        assert handler._can_resync_actuator_locks() is True, failure_mode
        assert sent_cmds == ["*14*0*62##"], failure_mode
        assert key not in handler._startup_reapplied_keys, failure_mode
        assert key in handler._deferred_startup_lock_keys, failure_mode

        # Subsequent reconnect with a succeeding Future retries *14*0*62## and clears deferral
        sent_cmds.clear()

        async def _succeeding_send(
            cmd: Any,
            *,
            _cmds: list[str] = sent_cmds,
        ) -> asyncio.Future[float]:
            _cmds.append(str(cmd))
            mgr.observe(cmd)
            ok_fut: asyncio.Future[float] = loop.create_future()
            ok_fut.set_result(1.0)
            return ok_fut

        handler.send = AsyncMock(side_effect=_succeeding_send)
        handler._on_event_connection_state_change(False)
        handler._on_event_connection_state_change(True)
        retry_task = handler._lock_resync_task
        assert retry_task is not None, failure_mode
        await asyncio.wait_for(retry_task, timeout=5.0)

        assert sent_cmds == ["*14*0*62##"], failure_mode
        assert key in handler._startup_reapplied_keys, failure_mode
        assert key not in handler._deferred_startup_lock_keys, failure_mode
        assert mgr.is_locked("62") is True, failure_mode

    await handler.close_listener()


@pytest.mark.asyncio
async def test_secondary_catchup_inband_reconnect_and_disconnect_abort_windows(
    hass: HomeAssistant,
) -> None:
    """Review #6137358866 Note 1:
    1. `_startup_reapply_in_progress` stays `True` across `_await_secondary_startup_lock_catchup()`,
       and if primary suffers an in-band reconnect while awaiting secondary catch-up, primary loops
       to await its own replacement `startup=True` `_lock_resync_task` before `send_paced(frames)`.
    2. If a shared-bus secondary suffers an in-band reconnect mid-catchup (replacing
       `sec._lock_resync_task`), `_await_secondary_startup_lock_catchup()` awaits the replacement
       `sec._lock_resync_task` to completion before primary starts `send_paced(frames)`.
    3. Secondary disconnect, primary disconnect, or primary termination during secondary catch-up
       exits immediately without hanging."""
    pri_mac = "00:03:50:10:52:70"
    sec_mac = "00:03:50:10:52:71"

    pri_entry, pri_gw = _make_gateway(
        hass,
        model="F461",
        mac=pri_mac,
        reapply_actuator_locks=True,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
        platforms={
            COVER_PLATFORM: {
                "21": {CONF_WHERE: "21", CONF_NAME: "Pri Dim10 21", CONF_ADVANCED_SHUTTER: True},
                "22": {CONF_WHERE: "22", CONF_NAME: "Pri Shutter 22", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    _sec_entry, sec_gw = _make_gateway(
        hass,
        model="F461",
        mac=sec_mac,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: pri_mac,
            CONF_DELEGATED_WHOS: [2],
        },
    )
    await _setup_covers(hass, pri_entry, pri_gw)
    _make_light(hass, pri_entry, pri_gw, "06")
    mgr = pri_gw._actuator_locks
    loop = asyncio.get_running_loop()

    # --- Part A: Primary in-band reconnect while awaiting secondary startup catch-up ---
    pri_gw._initial_discovery_done.clear()
    sec_gw._initial_discovery_done.set()
    sec_gw._startup_reapplied_keys = {("21", None)}
    mgr.set_point_lock("06", None, True, observed=False)
    mgr.set_point_lock("21", None, True, observed=True)
    mgr.set_point_lock("22", None, True, observed=False)

    timeline_a: list[str] = []
    pri_attempts = 0
    pri_second_entered = asyncio.Event()
    pri_fut_2: asyncio.Future[float] = loop.create_future()
    sec_entered_a = asyncio.Event()
    sec_fut_a: asyncio.Future[float] = loop.create_future()

    async def _pri_send_a(cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        nonlocal pri_attempts
        pri_attempts += 1
        timeline_a.append(f"pri{pri_attempts}:{cmd}")
        if pri_attempts == 1:
            ok: asyncio.Future[float] = loop.create_future()
            ok.set_result(1.0)
            return ok
        pri_second_entered.set()
        return pri_fut_2

    async def _sec_send_a(cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        timeline_a.append(f"sec:{cmd}")
        sec_entered_a.set()
        return sec_fut_a

    async def _pri_sweep_a(frames: Any, **_kw: Any) -> list[str]:
        frame_list = list(frames)
        timeline_a.append(f"sweep:{','.join(frame_list)}")
        return frame_list

    pri_gw.send = AsyncMock(side_effect=_pri_send_a)
    pri_gw.send_paced = AsyncMock(side_effect=_pri_sweep_a)
    pri_gw.send_status_request = AsyncMock()
    sec_gw.send = AsyncMock(side_effect=_sec_send_a)
    sec_gw.send_status_request = AsyncMock()

    disc_a = asyncio.create_task(pri_gw.initial_discovery())
    await asyncio.wait_for(sec_entered_a.wait(), timeout=5.0)
    await asyncio.sleep(0)

    # Primary finished its initial *14*0*06## task and is now awaiting secondary catch-up:
    # _startup_reapply_in_progress MUST still be True!
    assert pri_gw._lock_resync_task is not None and pri_gw._lock_resync_task.done()
    assert pri_gw._startup_reapply_in_progress is True
    assert pri_gw._startup_sweep_in_progress is False
    assert pri_gw._startup_reapplied_keys == {("06", None)}
    assert timeline_a == ["pri1:*14*0*06##", "sec:*14*0*22##"]

    # Primary experiences in-band reconnect while blocked in _await_secondary_startup_lock_catchup
    pri_gw._on_event_inband_reconnect()
    assert pri_gw._startup_reapplied_keys == set()
    pri_replacement = pri_gw._lock_resync_task
    assert pri_replacement is not None and not pri_replacement.done()
    await asyncio.wait_for(pri_second_entered.wait(), timeout=5.0)

    # Secondary catch-up finishes FIRST while primary's replacement task is STILL pending:
    # initial_discovery() MUST NOT advance to send_paced yet!
    sec_fut_a.set_result(1.0)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not disc_a.done()
    assert pri_gw._startup_reapply_in_progress is True
    assert pri_gw.send_paced.call_count == 0

    pri_fut_2.set_result(1.0)
    await asyncio.wait_for(disc_a, timeout=5.0)
    assert pri_gw._startup_reapply_in_progress is False
    assert pri_gw._startup_reapplied_keys == {("06", None)}
    assert sec_gw._startup_reapplied_keys == {("21", None), ("22", None)}
    assert timeline_a[:3] == ["pri1:*14*0*06##", "sec:*14*0*22##", "pri2:*14*0*06##"]
    assert timeline_a[3].startswith("sweep:")

    # --- Part B: Secondary in-band reconnect replacing sec._lock_resync_task mid-catchup ---
    pri_gw._initial_discovery_done.clear()
    sec_gw._initial_discovery_done.set()
    sec_gw._startup_reapplied_keys = {("21", None)}
    sec_gw._deferred_startup_lock_keys.clear()
    mgr.set_point_lock("06", None, False, observed=True)
    mgr.set_point_lock("21", None, True, observed=True)
    mgr.set_point_lock("22", None, True, observed=False)

    timeline_b: list[str] = []
    sec_reqs_b: list[str] = []
    sec_b_attempts = 0
    sec_b_first_entered = asyncio.Event()
    sec_b_second_entered = asyncio.Event()
    sec_b_fut_1: asyncio.Future[float] = loop.create_future()
    sec_b_fut_2: asyncio.Future[float] = loop.create_future()

    async def _sec_send_b(cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        nonlocal sec_b_attempts
        raw = str(cmd)
        timeline_b.append(f"sec:{raw}")
        if raw == "*14*0*21##":
            ok: asyncio.Future[float] = loop.create_future()
            ok.set_result(1.0)
            return ok
        assert raw == "*14*0*22##"
        sec_b_attempts += 1
        if sec_b_attempts == 1:
            sec_b_first_entered.set()
            return sec_b_fut_1
        sec_b_second_entered.set()
        return sec_b_fut_2

    async def _sec_req_b(req: Any) -> asyncio.Future[float]:
        sec_reqs_b.append(str(req))
        ok: asyncio.Future[float] = loop.create_future()
        ok.set_result(1.0)
        return ok

    async def _pri_sweep_b(frames: Any, **_kw: Any) -> list[str]:
        frame_list = list(frames)
        timeline_b.append(f"sweep:{','.join(frame_list)}")
        return frame_list

    pri_gw.send = AsyncMock()
    pri_gw.send_paced = AsyncMock(side_effect=_pri_sweep_b)
    sec_gw.send = AsyncMock(side_effect=_sec_send_b)
    sec_gw.send_status_request = AsyncMock(side_effect=_sec_req_b)

    disc_b = asyncio.create_task(pri_gw.initial_discovery())
    await asyncio.wait_for(sec_b_first_entered.wait(), timeout=5.0)
    await asyncio.sleep(0)

    sec_initial_task = sec_gw._lock_resync_task
    assert sec_initial_task is not None and not sec_initial_task.done()
    assert pri_gw._startup_reapply_in_progress is True

    # Secondary suffers in-band reconnect mid-catchup -> swaps sec._lock_resync_task!
    sec_gw._on_event_inband_reconnect()
    sec_replacement_task = sec_gw._lock_resync_task
    assert sec_replacement_task is not None and sec_replacement_task is not sec_initial_task
    await asyncio.gather(sec_initial_task, return_exceptions=True)
    assert sec_initial_task.cancelled()
    assert sec_b_fut_1.cancelled()

    await asyncio.wait_for(sec_b_second_entered.wait(), timeout=5.0)
    await asyncio.sleep(0)
    assert not disc_b.done()
    assert pri_gw.send_paced.call_count == 0

    sec_b_fut_2.set_result(1.0)
    await asyncio.wait_for(disc_b, timeout=5.0)
    assert sec_replacement_task.done() and not sec_replacement_task.cancelled()
    assert sec_reqs_b == ["*#2*21*10##"]
    assert timeline_b == [
        "sec:*14*0*22##",
        "sec:*14*0*21##",
        "sec:*14*0*22##",
        f"sweep:{','.join(pri_gw._discovery_frames())}",
    ]

    # --- Part C1: Secondary disconnect during catch-up exits immediately & preserves deferral ---
    pri_gw._initial_discovery_done.clear()
    sec_gw._startup_reapplied_keys = {("21", None)}
    sec_gw._deferred_startup_lock_keys.clear()
    sec_c1_entered = asyncio.Event()
    sec_c1_fut: asyncio.Future[float] = loop.create_future()

    async def _sec_send_c1(_cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        sec_c1_entered.set()
        return sec_c1_fut

    sec_gw.send = AsyncMock(side_effect=_sec_send_c1)
    pri_gw.send_paced = AsyncMock(return_value=[])

    disc_c1 = asyncio.create_task(pri_gw.initial_discovery())
    await asyncio.wait_for(sec_c1_entered.wait(), timeout=5.0)
    sec_gw._on_event_connection_state_change(False)
    await asyncio.wait_for(disc_c1, timeout=2.0)
    assert sec_c1_fut.cancelled()
    assert sec_gw._deferred_startup_lock_keys == {("22", None)}

    # --- Part C2: Primary disconnect while connected secondary catch-up is still blocked ---
    sec_gw._on_event_connection_state_change(True)
    await hass.async_block_till_done()
    pri_gw._initial_discovery_done.clear()
    sec_gw._startup_reapplied_keys = {("21", None)}
    sec_gw._deferred_startup_lock_keys.clear()
    sec_c2_entered = asyncio.Event()
    sec_c2_fut: asyncio.Future[float] = loop.create_future()

    async def _sec_send_c2(_cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        sec_c2_entered.set()
        return sec_c2_fut

    sec_gw.send = AsyncMock(side_effect=_sec_send_c2)
    disc_c2 = asyncio.create_task(pri_gw.initial_discovery())
    await asyncio.wait_for(sec_c2_entered.wait(), timeout=5.0)
    await asyncio.sleep(0)

    # Primary disconnects while sec_c2_fut is STILL pending -> wakes via _startup_catchup_abort!
    pri_gw._on_event_connection_state_change(False)
    await asyncio.wait_for(disc_c2, timeout=2.0)
    assert not sec_c2_fut.done()
    sec_c2_fut.set_result(1.0)
    await hass.async_block_till_done()

    # --- Part C3: Primary close_listener() while connected secondary catch-up is blocked ---
    pri_gw._on_event_connection_state_change(True)
    pri_gw._initial_discovery_done.clear()
    sec_gw._startup_reapplied_keys = {("21", None)}
    sec_gw._deferred_startup_lock_keys.clear()
    sec_c3_entered = asyncio.Event()
    sec_c3_fut: asyncio.Future[float] = loop.create_future()

    async def _sec_send_c3(_cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        sec_c3_entered.set()
        return sec_c3_fut

    sec_gw.send = AsyncMock(side_effect=_sec_send_c3)
    disc_c3 = asyncio.create_task(pri_gw.initial_discovery())
    await asyncio.wait_for(sec_c3_entered.wait(), timeout=5.0)
    await asyncio.sleep(0)

    await pri_gw.close_listener()
    await asyncio.wait_for(disc_c3, timeout=2.0)
    sec_c3_fut.set_result(1.0)
    await sec_gw.close_listener()


@pytest.mark.asyncio
async def test_direct_initial_discovery_cancellation_cancels_swapped_resync_task(
    hass: HomeAssistant,
) -> None:
    """Review #6137358866 Note 2:
    1. When `_on_event_inband_reconnect()` swaps `self._lock_resync_task` in the same tick that
       `initial_discovery()` is directly cancelled, BOTH the prior `resync_task` and the newly
       swapped `self._lock_resync_task` are cancelled before `CancelledError` propagates.
    2. Also covers cancellation when `resync_task` already completed before `CancelledError`
       resumes, and when `resync_task` / `self._lock_resync_task` are `None` during secondary
       catch-up."""
    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:52:75",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    await _setup_covers(hass, entry, handler)
    mgr = handler._actuator_locks
    loop = asyncio.get_running_loop()

    # 1. Same-tick _on_event_inband_reconnect() swap + disc_task.cancel() while task_1 not done
    handler._initial_discovery_done.clear()
    mgr.set_point_lock("62", None, True, observed=False)
    fut_1: asyncio.Future[float] = loop.create_future()
    fut_2: asyncio.Future[float] = loop.create_future()
    entered_1 = asyncio.Event()
    calls_1 = 0

    async def _blocking_send_1(_cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        nonlocal calls_1
        calls_1 += 1
        if calls_1 == 1:
            entered_1.set()
            return fut_1
        return fut_2

    handler.send = AsyncMock(side_effect=_blocking_send_1)
    handler.send_paced = AsyncMock(return_value=[])

    disc_task = asyncio.create_task(handler.initial_discovery())
    await asyncio.wait_for(entered_1.wait(), timeout=5.0)
    await asyncio.sleep(0)

    task_1 = handler._lock_resync_task
    assert task_1 is not None and not task_1.done()

    # Same tick: swap self._lock_resync_task via in-band reconnect AND cancel disc_task!
    handler._on_event_inband_reconnect()
    task_2 = handler._lock_resync_task
    assert task_2 is not None and task_2 is not task_1
    disc_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await disc_task
    await asyncio.gather(task_1, task_2, return_exceptions=True)
    assert task_1.cancelled()
    assert task_2.cancelled()
    assert fut_1.cancelled()
    assert handler._startup_reapply_in_progress is False

    # 2. Same-tick cancellation when initial resync_task already finished right as disc_task cancels
    handler._initial_discovery_done.clear()
    handler._deferred_startup_lock_keys.clear()
    handler._startup_reapplied_keys.clear()
    mgr.set_point_lock("62", None, True, observed=False)
    fut_2a: asyncio.Future[float] = loop.create_future()
    fut_2b: asyncio.Future[float] = loop.create_future()
    entered_2a = asyncio.Event()
    calls_2 = 0

    async def _blocking_send_2(_cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        nonlocal calls_2
        calls_2 += 1
        if calls_2 == 1:
            entered_2a.set()
            return fut_2a
        return fut_2b

    handler.send = AsyncMock(side_effect=_blocking_send_2)
    disc_task2 = asyncio.create_task(handler.initial_discovery())
    await asyncio.wait_for(entered_2a.wait(), timeout=5.0)
    await asyncio.sleep(0)

    task_2a = handler._lock_resync_task
    assert task_2a is not None
    # As soon as task_2a completes, swap self._lock_resync_task and cancel disc_task2
    # before disc_task2's asyncio.wait step resumes:
    task_2a.add_done_callback(
        lambda _t: (handler._on_event_inband_reconnect(), disc_task2.cancel())
    )
    fut_2a.set_result(1.0)

    with pytest.raises(asyncio.CancelledError):
        await disc_task2
    task_2b = handler._lock_resync_task
    assert task_2a.done() and not task_2a.cancelled()
    assert task_2b is not None and task_2b is not task_2a
    await asyncio.gather(task_2b, return_exceptions=True)
    assert task_2b.cancelled()
    assert handler._startup_reapply_in_progress is False
    await handler.close_listener()

    # 3. Cancellation when resync_task is None & self._lock_resync_task is None (F455 primary
    #    awaiting secondary catch-up)
    f455_mac = "00:03:50:10:52:76"
    pri_entry, f455_pri = _make_gateway(
        hass,
        model="F455",
        mac=f455_mac,
        reapply_actuator_locks=True,
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
    )
    _sec_entry, tier3_sec = _make_gateway(
        hass,
        model="F461",
        mac="00:03:50:10:52:77",
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: f455_mac,
            CONF_DELEGATED_WHOS: [22],
        },
    )
    _make_light(hass, pri_entry, f455_pri, "11")
    f455_pri._actuator_locks.set_point_lock("11", None, True, observed=False)
    f455_pri._initial_discovery_done.clear()
    tier3_sec._initial_discovery_done.set()

    sec_entered_3 = asyncio.Event()
    sec_fut_3: asyncio.Future[float] = loop.create_future()

    async def _sec_send_3(_cmd: Any, **_kw: Any) -> asyncio.Future[float]:
        sec_entered_3.set()
        return sec_fut_3

    tier3_sec.send = AsyncMock(side_effect=_sec_send_3)
    f455_pri.send_paced = AsyncMock(return_value=[])

    pri_disc = asyncio.create_task(f455_pri.initial_discovery())
    await asyncio.wait_for(sec_entered_3.wait(), timeout=5.0)
    await asyncio.sleep(0)
    assert f455_pri._lock_resync_task is None

    pri_disc.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pri_disc
    assert f455_pri._startup_reapply_in_progress is False
    sec_fut_3.set_result(1.0)
    await tier3_sec.close_listener()
    await f455_pri.close_listener()


@pytest.mark.asyncio
async def test_wait_for_write_timeout_cancels_queued_future_in_command_pool(
    hass: HomeAssistant,
) -> None:
    """Review #6137358866 Note 3:
    When `_wait_for_write()` times out waiting for a queued command write in `_command_pool`,
    it cancels `written` (matching `command_delivery.async_confirm_delivery`) so a late worker
    skips sending the stale frame while keeping `delivered_ok == False` and preserving deferral."""
    entry, handler = _make_gateway(
        hass,
        model="MH201",
        mac="00:03:50:10:52:78",
        reapply_actuator_locks=True,
        platforms={
            COVER_PLATFORM: {
                "62": {CONF_WHERE: "62", CONF_NAME: "Shutter 62", CONF_TRAVEL_TIME: 25},
            }
        },
    )
    await _setup_covers(hass, entry, handler)
    mgr = handler._actuator_locks
    key = ("62", None)

    mgr.set_point_lock("62", None, False, observed=True)
    handler._startup_reapplied_keys.clear()
    handler._deferred_startup_lock_keys = {key}
    handler.is_connected = True
    handler._terminate_listener = False

    # 1. Real MyHOMEGatewayHandler.send() queues into handler._command_pool with no worker yet:
    #    timeout inside _wait_for_write cancels the queued Future while keeping key deferred.
    with patch("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.005):
        await handler.async_resync_actuator_locks(startup=True)

    assert handler.send_buffer.qsize() == 1
    queued_envelope = handler.send_buffer._queue[0]
    queued_fut = queued_envelope["written"]
    assert isinstance(queued_fut, asyncio.Future)
    assert queued_fut.cancelled()
    assert key not in handler._startup_reapplied_keys
    assert key in handler._deferred_startup_lock_keys

    # 2. Start a real CommandWorkerPool sending_loop worker: the withdrawn envelope is skipped
    #    without transmitting *14*0*62##, and a subsequent reconnect sends *14*0*62## cleanly.
    sent_on_wire: list[str] = []
    wire_sent_event = asyncio.Event()

    class _FakeCommandSession:
        def __init__(self, **_kwargs: Any) -> None:
            self._stream_reader = object()
            self._stream_writer = object()
            self.last_error = None

        async def connect(self, **_kwargs: Any) -> dict[str, Any]:
            return {"Success": True, "Message": "ok"}

        async def send(self, *, message: Any, is_status_request: bool = False) -> Any:
            sent_on_wire.append(str(message))
            wire_sent_event.set()
            return [] if is_status_request else True

        async def close(self) -> None:
            self._stream_reader = None
            self._stream_writer = None

    with patch("custom_components.myhome.gateway.OWNCommandSession", _FakeCommandSession):
        worker_task = asyncio.create_task(handler._command_pool.sending_loop(0))
        try:
            await handler.send_buffer.join()
            assert handler.send_buffer.qsize() == 0
            assert sent_on_wire == []

            handler._on_event_connection_state_change(False)
            handler._on_event_connection_state_change(True)
            retry_task = handler._lock_resync_task
            assert retry_task is not None
            await asyncio.wait_for(wire_sent_event.wait(), timeout=5.0)
            await asyncio.wait_for(retry_task, timeout=5.0)

            assert sent_on_wire == ["*14*0*62##"]
            assert key in handler._startup_reapplied_keys
            assert key not in handler._deferred_startup_lock_keys
        finally:
            handler._command_pool.close()
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)

    await handler.close_listener()


@pytest.mark.asyncio
async def test_secondary_startup_catchup_preserves_inflight_reconnect_resync_and_dim10_polls(
    hass: HomeAssistant,
) -> None:
    """Primary startup catch-up superseding an active reconnect resync preserves startup=False/catchup_only=False."""
    from types import SimpleNamespace

    from tests.conftest import attach_runtime

    pri_mac = "00:03:50:aa:91:01"
    sec_mac = "00:03:50:aa:91:02"
    pri_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.91", "port": 20000, "mac": pri_mac, "name": "F455"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_PRIMARY,
            CONF_REAPPLY_ACTUATOR_LOCKS: True,
        },
        unique_id=pri_mac,
    )
    sec_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.92", "port": 20000, "mac": sec_mac, "name": "F454"},
        options={
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: pri_mac,
            CONF_DELEGATED_WHOS: [2],
        },
        unique_id=sec_mac,
    )
    pri_entry.add_to_hass(hass)
    sec_entry.add_to_hass(hass)

    pri_gw = MyHOMEGatewayHandler(
        hass=hass,
        config_entry=pri_entry,
        reapply_actuator_locks=True,
    )
    sec_gw = MyHOMEGatewayHandler(
        hass=hass,
        config_entry=sec_entry,
        reapply_actuator_locks=False,
    )
    attach_runtime(hass, pri_entry, pri_mac, pri_gw)
    attach_runtime(hass, sec_entry, sec_mac, sec_gw)

    pri_gw.is_connected = True
    sec_gw.is_connected = True
    sec_gw._initial_discovery_done.set()

    # Register a Dimension 10 WHO=2 cover at "21" (already startup-reapplied earlier)
    dim10_cover = SimpleNamespace(
        _who="2",
        _where="21",
        _interface=None,
        _platform="cover",
        _advanced=True,
        _dim10_seen=True,
        _actuator_locked=None,
        handle_actuator_lock=MagicMock(),
    )
    mgr = pri_gw._actuator_locks
    mgr.register(dim10_cover)
    mgr.set_point_lock("21", None, True, observed=True)
    sec_gw._startup_reapplied_keys.add(("21", None))

    # Secondary reconnects after an outage and starts an in-flight reconnect resync
    # (startup=False, catchup_only=False) paused on the first send.
    first_send_entered = asyncio.Event()
    release_send = asyncio.Event()
    sent_cmds: list[str] = []
    sent_status: list[str] = []

    async def _controlled_send(msg: Any, **_kwargs: Any) -> asyncio.Future[float]:
        sent_cmds.append(str(msg))
        if not first_send_entered.is_set():
            first_send_entered.set()
            await release_send.wait()
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_result(1.0)
        return fut

    async def _controlled_status(msg: Any) -> asyncio.Future[float]:
        sent_status.append(str(msg))
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        fut.set_result(1.0)
        return fut

    sec_gw.send = _controlled_send  # type: ignore[method-assign]
    sec_gw.send_status_request = _controlled_status  # type: ignore[method-assign]

    sec_gw._on_event_connection_state_change(False)
    sec_gw._on_event_connection_state_change(True)
    first_task = sec_gw._lock_resync_task
    assert first_task is not None
    assert sec_gw._lock_resync_startup is False
    assert sec_gw._lock_resync_catchup_only is False
    await asyncio.wait_for(first_send_entered.wait(), timeout=5.0)

    # Primary adds another locked WHO=2 actuator ("22") and invokes _prepare_secondary_startup_catchup
    # while secondary's reconnect resync is still in flight.
    cover_22 = SimpleNamespace(
        _who="2",
        _where="22",
        _interface=None,
        _platform="cover",
        _advanced=False,
        _dim10_seen=False,
        _actuator_locked=None,
        handle_actuator_lock=MagicMock(),
    )
    mgr.register(cover_22)
    mgr.set_point_lock("22", None, True, observed=True)

    sent_cmds.clear()
    sent_status.clear()
    catchup_tasks = pri_gw._prepare_secondary_startup_catchup(mgr)
    assert len(catchup_tasks) == 1
    replacement = sec_gw._lock_resync_task
    assert replacement is catchup_tasks[0]
    assert replacement is not first_task
    # Preserved full reconnect semantics instead of downgrading to startup=True, catchup_only=True
    assert sec_gw._lock_resync_startup is False
    assert sec_gw._lock_resync_catchup_only is False

    release_send.set()
    await asyncio.gather(first_task, replacement, return_exceptions=True)

    # Both already-startup-reapplied "21" AND new catch-up "22" were re-applied,
    # AND post-reconnect Dimension 10 poll *#2*21*10## executed.
    assert "*14*0*21##" in sent_cmds
    assert "*14*0*22##" in sent_cmds
    assert "*#2*21*10##" in sent_status
    assert sec_gw._lock_resync_startup is None
    assert sec_gw._lock_resync_catchup_only is None

    await sec_gw.close_listener()
    await pri_gw.close_listener()
