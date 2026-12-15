"""Regression tests for PR #1082 Pillar 1 OpenZigBee & Serial Transport fixes (H1, H2, H3, M3, L3)."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import OWNGatewayEvent, OWNLightingEvent, OWNMessage
from OWNd.profiles import F454Profile, Legrand3578Profile
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome import cover, light
from custom_components.myhome import gateway as gw_module
from custom_components.myhome.const import (
    CONF_BAUDRATE,
    CONF_PLATFORMS,
    CONF_SERIAL_PORT,
    DEFAULT_BAUDRATE,
    DOMAIN,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_serial import (
    SERIAL_RECONNECT_BACKOFF_STEPS,
    SharedSerialRuntime,
)
from custom_components.myhome.light import MyHOMELight, _is_zigbee_motion_detector
from custom_components.myhome.zigbee_inventory import (
    ZIGBEE_NON_ACTUATOR_DEV_IDS,
    ZIGBEE_WHO1_ACTUATOR_DEV_IDS,
    ZIGBEE_WHO2_ACTUATOR_DEV_IDS,
    ZigbeeInventoryManager,
    zigbee_frame_proves_reachability,
)
from tests.conftest import attach_runtime

EUI64_MAC = "00:03:50:00:00:01:02:03"
SCS_MAC = "00:03:50:aa:bb:cc"
TEST_PORT = "/dev/serial/by-id/usb-BTicino_3578-if00"


class _InMemoryStore:
    """Minimal async HA Store test double."""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self.data = initial
        self.saved: list[dict[str, Any]] = []

    async def async_load(self) -> dict[str, Any] | None:
        return self.data

    async def async_save(self, data: dict[str, Any]) -> None:
        self.data = data
        self.saved.append(data)

    def async_delay_save(self, data_func: Any, _delay: float) -> None:
        self.data = data_func()
        self.saved.append(self.data)


class _FakeSerialTransport:
    """Minimal AsyncSerialTransport double honoring ``reconnect`` & ``auto_restore_supervisor``."""

    def __init__(
        self,
        *,
        port: str,
        baudrate: int,
        log_id: str,
        logger: Any,
        gateway: Any,
        on_state_change: Any,
        raw_frame_callback: Any,
        busy_retry: bool,
        auto_restore_supervisor: bool = True,
        reconnect: bool = True,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.log_id = log_id
        self.gateway = gateway
        self.on_state_change = on_state_change
        self.raw_frame_callback = raw_frame_callback
        self.busy_retry = busy_retry
        self.auto_restore_supervisor = auto_restore_supervisor
        self.reconnect = reconnect
        self.is_connected = False
        self.last_error: Any = None
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.connect_results: list[bool] = []
        self.connect_hook: Any = None
        self._listeners: list[Any] = []

    async def connect(self) -> bool:
        self.connect_calls += 1
        if self.connect_hook is not None:
            return bool(await self.connect_hook())
        ok = self.connect_results.pop(0) if self.connect_results else True
        self.is_connected = ok
        return ok

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.is_connected = False

    def register_listener(self, cb: Any):
        self._listeners.append(cb)

        def _unsub() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _unsub


def _make_runtime_handler(
    *,
    hass: HomeAssistant | None = None,
    mac: str = EUI64_MAC,
    zigbee: bool = True,
    inventory: Any = None,
) -> MagicMock:
    profile = Legrand3578Profile() if zigbee else F454Profile()
    handler = MagicMock()
    handler.hass = hass
    handler.mac = mac
    handler.log_id = f"[GW {mac}]"
    handler.profile = profile
    handler.gateway = SimpleNamespace(
        profile=profile, mac=mac, firmware="1.1.0", model_name="3578"
    )
    handler.is_connected = True
    handler.is_zigbee_address_family = zigbee
    handler.is_serial_transport = zigbee
    handler.zigbee_inventory = inventory
    handler.bus_monitor = MagicMock()
    handler.send_message = AsyncMock(return_value=True)
    handler.send_status_request = AsyncMock(return_value=True)
    handler.register_polling_target = MagicMock()
    handler.get_device_health = MagicMock(return_value=None)
    handler.device_info = {"identifiers": {(DOMAIN, mac)}, "name": "Gateway"}
    handler.config_entry = None
    return handler


def _dim66(addr: str, unit: str, index: int, dev_id: int) -> OWNGatewayEvent:
    parsed = OWNMessage.parse(
        f"*#13*{addr}{unit}#9*66*{index}*{dev_id}##", gateway=Legrand3578Profile()
    )
    assert isinstance(parsed, OWNGatewayEvent)
    return parsed


# ---------------------------------------------------------------------------
# H1: Explicit ZIGBEE_NON_ACTUATOR_DEV_IDS allowlist (unknown dev_id > 0 safe)
# ---------------------------------------------------------------------------


async def test_h1_unknown_dev_id_not_classified_or_pruned_as_non_actuator(
    hass: HomeAssistant,
) -> None:
    """Unknown post-2016 dev_id > 0 is never treated as confirmed non-actuator or pruned."""
    assert len(ZIGBEE_NON_ACTUATOR_DEV_IDS) == 19
    assert ZIGBEE_NON_ACTUATOR_DEV_IDS.isdisjoint(
        ZIGBEE_WHO1_ACTUATOR_DEV_IDS | ZIGBEE_WHO2_ACTUATOR_DEV_IDS
    )
    assert 259 not in ZIGBEE_NON_ACTUATOR_DEV_IDS
    assert 269 not in ZIGBEE_NON_ACTUATOR_DEV_IDS
    assert {266, 268, 270, 1024, 1536}.issubset(ZIGBEE_NON_ACTUATOR_DEV_IDS)

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    unknown_light = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{EUI64_MAC}-1-700099901#9", config_entry=entry
    )
    unknown_cover = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{EUI64_MAC}-2-700099902#9", config_entry=entry
    )
    control_ghost = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{EUI64_MAC}-1-700088801#9", config_entry=entry
    )

    handler = _make_runtime_handler(hass=hass)
    handler.config_entry = entry
    mgr = ZigbeeInventoryManager(handler, store=_InMemoryStore())
    handler.zigbee_inventory = mgr

    # Ingest DIM 66 for unknown post-2016 actuator (dev_id=299) and confirmed non-actuator (dev_id=266)
    mgr._ingest_dim66_frames(
        0,
        [_dim66("7000999", "01", 0, 299), _dim66("7000999", "02", 0, 299)],
        "2026-12-15T12:00:00+00:00",
    )
    mgr._ingest_dim66_frames(
        1, [_dim66("7000888", "01", 1, 266)], "2026-12-15T12:00:00+00:00"
    )

    # Unknown dev_id=299 is NOT classified as non-actuator and its entities survive!
    assert mgr.is_non_actuator_where("700099901#9") is False
    assert mgr.is_non_actuator_where("700099902#9") is False
    assert ent_reg.async_get(unknown_light.entity_id) is not None
    assert ent_reg.async_get(unknown_cover.entity_id) is not None

    # Confirmed non-actuator dev_id=266 IS classified and pruned!
    assert mgr.is_non_actuator_where("700088801#9") is True
    assert ent_reg.async_get(control_ghost.entity_id) is None

    # Cover and light platform setup also preserve unknown dev_id=299 entities
    hass.data[DOMAIN] = {
        EUI64_MAC: {
            "entity": handler,
            CONF_PLATFORMS: {"light": {}, "cover": {}},
        }
    }
    attach_runtime(hass, entry, EUI64_MAC, handler)
    added_lights: list[Any] = []
    added_covers: list[Any] = []
    await light.async_setup_entry(hass, entry, added_lights.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities
    await cover.async_setup_entry(hass, entry, added_covers.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities
    assert any(
        isinstance(e, MyHOMELight) and e.unique_id == f"{EUI64_MAC}-1-700099901#9"
        for e in added_lights
    )
    assert any(
        getattr(e, "unique_id", None) == f"{EUI64_MAC}-2-700099902#9"
        for e in added_covers
    )

    # Live non-toggle WHO 1 event & empty reconfigure entry for confirmed non-actuator
    # dev_id=266 (700088801#9) are rejected by both route_foreign() and accept()
    non_act_on = OWNMessage.parse("*1*1*700088801#9##", gateway=Legrand3578Profile())
    assert isinstance(non_act_on, OWNLightingEvent)
    async_dispatcher_send(hass, f"myhome_message_{EUI64_MAC}", non_act_on)
    entry.runtime_data.platforms["light"]["700088801#9"] = {}
    async_dispatcher_send(hass, f"myhome_reconfigure_{EUI64_MAC}")
    await hass.async_block_till_done()
    assert not any(
        isinstance(e, MyHOMELight) and e.unique_id == f"{EUI64_MAC}-1-700088801#9"
        for e in added_lights
    )


# ---------------------------------------------------------------------------
# H2: Combo switch+motion actuators (DEV_ID 259/269) & cold-start protection
# ---------------------------------------------------------------------------


async def test_h2_combo_motion_light_survives_early_motion_and_cold_start(
    hass: HomeAssistant,
) -> None:
    """DEV_ID 259/269 lights survive WHAT 32/34 before DIM 66 and cold-start .storage clear."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)

    # 1. Cold-start scenario: .storage cleared (inventory empty), registry already has
    #    both light & motion binary_sensor on combo 700050101#9.
    cold_light_row = ent_reg.async_get_or_create(
        "light", DOMAIN, f"{EUI64_MAC}-1-700050101#9", config_entry=entry
    )
    ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"{EUI64_MAC}-1-700050101#9-motion", config_entry=entry
    )

    handler = _make_runtime_handler(hass=hass)
    handler.config_entry = entry
    mgr = ZigbeeInventoryManager(handler, store=_InMemoryStore())
    handler.zigbee_inventory = mgr

    hass.data[DOMAIN] = {
        EUI64_MAC: {
            "entity": handler,
            CONF_PLATFORMS: {"light": {}, "binary_sensor": {}, "switch": {}, "sensor": {}},
        }
    }
    attach_runtime(hass, entry, EUI64_MAC, handler)

    added_lights: list[Any] = []
    await light.async_setup_entry(hass, entry, added_lights.extend)  # frenck-ignore: FRENCK-TST-01 - platform unit test capturing async_add_entities

    # Cold-start light MUST NOT be ghost-pruned before DIM 66 runs!
    assert ent_reg.async_get(cold_light_row.entity_id) is not None
    assert (
        sum(
            1
            for e in added_lights
            if isinstance(e, MyHOMELight) and e.unique_id == f"{EUI64_MAC}-1-700050101#9"
        )
        == 1
    )

    # Cold-start early WHAT 34 motion frame on 700050101#9 BEFORE DIM 66 MUST NOT evict
    # the restored light from PlatformDiscovery.known (preventing duplicate entity on DIM 66).
    cold_motion = OWNMessage.parse("*1*34*700050101#9##", gateway=Legrand3578Profile())
    assert isinstance(cold_motion, OWNLightingEvent)
    async_dispatcher_send(hass, f"myhome_message_{EUI64_MAC}", cold_motion)
    await hass.async_block_till_done()
    mgr._ingest_dim66_frames(
        0, [_dim66("7000501", "01", 0, 259)], "2026-12-15T12:00:00+00:00"
    )
    mgr.seed_configured_platforms(entry.runtime_data.platforms)
    async_dispatcher_send(hass, f"myhome_reconfigure_{EUI64_MAC}")
    await hass.async_block_till_done()
    assert (
        sum(
            1
            for e in added_lights
            if isinstance(e, MyHOMELight) and e.unique_id == f"{EUI64_MAC}-1-700050101#9"
        )
        == 1
    )

    # 2. Early WHAT 34 (motion) & WHAT 32 (toggle) arrive for a second combo actuator
    #    (700050301#9, DEV_ID 269) BEFORE DIM 66 enriches inventory.
    motion_msg = OWNMessage.parse("*1*34*700050301#9##", gateway=Legrand3578Profile())
    toggle_msg = OWNMessage.parse("*1*32*700050301#9##", gateway=Legrand3578Profile())
    assert isinstance(motion_msg, OWNLightingEvent)
    assert isinstance(toggle_msg, OWNLightingEvent)
    async_dispatcher_send(hass, f"myhome_message_{EUI64_MAC}", motion_msg)
    async_dispatcher_send(hass, f"myhome_message_{EUI64_MAC}", toggle_msg)
    await hass.async_block_till_done()

    # Now DIM 66 arrives and identifies 700050301#9 as DEV_ID 269 (combo switch+motion)!
    mgr._ingest_dim66_frames(
        1, [_dim66("7000503", "01", 1, 269)], "2026-12-15T12:00:00+00:00"
    )
    assert _is_zigbee_motion_detector(handler, "700050301#9") is False

    # Seeding platforms + firing myhome_reconfigure dynamically refreshes _ForeignAddresses
    mgr.seed_configured_platforms(entry.runtime_data.platforms)
    async_dispatcher_send(hass, f"myhome_reconfigure_{EUI64_MAC}")
    await hass.async_block_till_done()

    assert (
        sum(
            1
            for e in added_lights
            if isinstance(e, MyHOMELight) and e.unique_id == f"{EUI64_MAC}-1-700050301#9"
        )
        == 1
    )

    # Subsequent WHAT 32 toggle on DEV_ID 269 does NOT mark sensor or discard the light!
    async_dispatcher_send(hass, f"myhome_message_{EUI64_MAC}", toggle_msg)
    async_dispatcher_send(hass, f"myhome_reconfigure_{EUI64_MAC}")
    await hass.async_block_till_done()
    assert (
        sum(
            1
            for e in added_lights
            if isinstance(e, MyHOMELight) and e.unique_id == f"{EUI64_MAC}-1-700050301#9"
        )
        == 1
    )

    # Contrast: pure motion detector DEV_ID 268 IS still blocked by light.py on WHAT 32 & WHAT 1.
    mgr._ingest_dim66_frames(
        2, [_dim66("7000502", "01", 2, 268)], "2026-12-15T12:00:00+00:00"
    )
    assert _is_zigbee_motion_detector(handler, "700050201#9") is True
    pure_toggle = OWNMessage.parse("*1*32*700050201#9##", gateway=Legrand3578Profile())
    pure_on = OWNMessage.parse("*1*1*700050201#9##", gateway=Legrand3578Profile())
    assert isinstance(pure_toggle, OWNLightingEvent)
    assert isinstance(pure_on, OWNLightingEvent)
    async_dispatcher_send(hass, f"myhome_message_{EUI64_MAC}", pure_toggle)
    async_dispatcher_send(hass, f"myhome_message_{EUI64_MAC}", pure_on)
    await hass.async_block_till_done()
    assert not any(
        isinstance(e, MyHOMELight) and e.unique_id == f"{EUI64_MAC}-1-700050201#9"
        for e in added_lights
    )


# ---------------------------------------------------------------------------
# H3: SerialEventAdapter backoff, wakeup, idempotent close & stall watchdog
# ---------------------------------------------------------------------------


async def test_h3_serial_backoff_wakeup_cancel_and_idempotent_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SerialEventAdapter backs off (1,2,4,8,10), wakes on connect/close, and propagates external cancel."""
    delays: list[float] = []

    async def _record_backoff(_self: Any, delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(
        "custom_components.myhome.gateway_serial.SerialEventAdapter._wait_reconnect_backoff",
        _record_backoff,
    )
    handler = _make_runtime_handler()
    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        new=_FakeSerialTransport,
    ):
        runtime = SharedSerialRuntime(handler, TEST_PORT, DEFAULT_BAUDRATE, MagicMock())

    transport = runtime.transport
    assert isinstance(transport, _FakeSerialTransport)
    assert transport.reconnect is False
    assert transport.auto_restore_supervisor is False

    # 1. Failed initial connect -> get_next() steps through all SERIAL_RECONNECT_BACKOFF_STEPS
    transport.connect_results = [False] * 7 + [True]
    ev = runtime.create_event_session()
    assert await ev.connect() == {"Success": False, "Message": "cannot_connect"}
    for _ in range(6):
        assert await ev.get_next() is None
    assert delays == [*SERIAL_RECONNECT_BACKOFF_STEPS, SERIAL_RECONNECT_BACKOFF_STEPS[-1]]
    assert ev._held is False

    # Next attempt succeeds and resets backoff attempt counter to 0
    assert await ev.get_next() is None
    assert ev._held is True
    assert ev._reconnect_attempt == 0

    # Disconnect again -> first backoff resets to 1.0s
    delays.clear()
    transport.is_connected = False
    runtime._fanout_state_change(False)
    assert await ev.get_next() is None  # drains None sentinel
    transport.connect_results = [False]
    assert await ev.get_next() is None
    assert delays == [1.0]

    # Idempotent double-close: transport.disconnect() runs once, not twice
    await ev.close()
    disc_after_first = transport.disconnect_calls
    await ev.close()
    assert transport.disconnect_calls == disc_after_first

    # 2. Real sleep wakeup on _handle_state(True), close(), and external CancelledError
    monkeypatch.undo()
    ev_wake = runtime.create_event_session()
    transport.connect_results = [True]
    assert await ev_wake.connect() == {"Success": True, "Message": "connected"}
    transport.is_connected = False
    runtime._fanout_state_change(False)
    assert await ev_wake.get_next() is None  # sentinel

    # Start get_next() sleeping on 1.0s backoff, then reconnect via transport state callback
    wake_task = asyncio.create_task(ev_wake.get_next())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    transport.is_connected = True
    runtime._fanout_state_change(True)
    assert await asyncio.wait_for(wake_task, timeout=0.5) is None
    assert ev_wake._reconnect_attempt == 0

    # Drop again and cancel get_next() externally -> CancelledError must propagate!
    transport.is_connected = False
    runtime._fanout_state_change(False)
    assert await ev_wake.get_next() is None
    ext_task = asyncio.create_task(ev_wake.get_next())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    ext_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ext_task

    # Start sleeping again, then close() cancels sleep cleanly without propagating CancelledError
    close_sleep_task = asyncio.create_task(ev_wake.get_next())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await ev_wake.close()
    assert await asyncio.wait_for(close_sleep_task, timeout=0.5) is None

    # 3. Unheld adapter close() while unhealthy still disconnects transport via disconnect_unhealthy()
    ev_unheld = runtime.create_event_session()
    transport.connect_results = [False]
    assert await ev_unheld.connect() == {"Success": False, "Message": "cannot_connect"}
    assert ev_unheld._held is False
    before_disc = transport.disconnect_calls
    await ev_unheld.close()
    assert transport.disconnect_calls == before_disc + 1
    # Second close on already-closed unheld adapter is a no-op
    await ev_unheld.close()
    assert transport.disconnect_calls == before_disc + 1


async def test_h3_event_stall_timeout_fires_and_disconnects_shared_transport(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hung connect() inside SerialEventAdapter.get_next() trips EVENT_STALL_TIMEOUT and disconnects."""
    monkeypatch.setattr(gw_module, "EVENT_STALL_TIMEOUT", 0.08)
    monkeypatch.setattr(gw_module, "EVENT_RESTART_BACKOFF_MIN", 0.0)
    monkeypatch.setattr(
        "custom_components.myhome.gateway_serial.SERIAL_RECONNECT_BACKOFF_STEPS",
        (0.01,),
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "ZigBee 3578",
            CONF_MAC: EUI64_MAC,
            CONF_SERIAL_PORT: TEST_PORT,
            CONF_BAUDRATE: DEFAULT_BAUDRATE,
        },
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        new=_FakeSerialTransport,
    ):
        handler = MyHOMEGatewayHandler(hass, entry, generate_events=False)

    runtime = handler.serial_runtime
    assert runtime is not None
    transport = runtime.transport
    assert isinstance(transport, _FakeSerialTransport)

    # Command adapter holds a reference (_refcount == 1) alongside the event session
    cmd_adapter = runtime.create_command_session()
    assert await cmd_adapter.connect() == {"Success": True, "Message": "connected"}
    assert runtime._refcount == 1

    hang_gate = asyncio.Event()
    connect_attempt = 0

    async def _connect_hook() -> bool:
        nonlocal connect_attempt
        connect_attempt += 1
        if connect_attempt == 1:
            # Hang inside get_next() reconnect attempt so EVENT_STALL_TIMEOUT must fire!
            await hang_gate.wait()
            return False
        # Session 2 reconnects and terminates listener cleanly
        transport.is_connected = True
        handler._event_runner._terminate_listener = True
        return True

    transport.connect_hook = _connect_hook

    # Drop transport right after the first session connects so get_next() enters reconnect hang
    orig_on_state = handler._on_event_connection_state_change
    dropped_once = False

    def _drop_after_first_up(connected: bool) -> None:
        nonlocal dropped_once
        orig_on_state(connected)
        if connected and not dropped_once:
            dropped_once = True
            transport.is_connected = False
            runtime._fanout_state_change(False)

    caplog.set_level(logging.WARNING)
    with patch.object(
        handler, "_on_event_connection_state_change", side_effect=_drop_after_first_up
    ):
        await asyncio.wait_for(handler.listening_loop(), timeout=3.0)

    assert "Event session stalled" in caplog.text
    # Stall teardown disconnected transport even while cmd_adapter held a reference!
    assert transport.disconnect_calls >= 1
    await cmd_adapter.close()
    await handler.close_listener()


# ---------------------------------------------------------------------------
# M3: Serialized _async_discover_joined_node() under _scan_lock
# ---------------------------------------------------------------------------


async def test_m3_joined_node_discovery_serialized_and_deduplicated(
    hass: HomeAssistant,
) -> None:
    """Concurrent join bursts serialize under _scan_lock, reuse known index, and drain queues."""
    handler = _make_runtime_handler(hass=hass)
    mgr = ZigbeeInventoryManager(handler, store=_InMemoryStore())

    dim67_calls = 0
    dim66_calls: list[int] = []
    first_scan_entered = asyncio.Event()
    release_first_scan = asyncio.Event()

    async def _fake_send(cmd: Any, *, timeout: float = 0.0) -> Any:
        nonlocal dim67_calls
        raw = str(cmd)
        if raw == "*#13**67##":
            dim67_calls += 1
            first_scan_entered.set()
            await release_first_scan.wait()
            return SimpleNamespace(
                responses=[SimpleNamespace(network_product_count=2)]
            )
        if raw.startswith("*#13**66*"):
            idx = int(raw.split("*")[4].rstrip("#"))
            dim66_calls.append(idx)
            if idx == 0:
                return SimpleNamespace(responses=[_dim66("7001001", "01", 0, 256)])
            if idx == 1:
                return SimpleNamespace(responses=[_dim66("7001002", "01", 1, 256)])
        return SimpleNamespace(responses=[])

    mgr._send_lowest_tier = _fake_send  # type: ignore[method-assign]

    # Launch two concurrent _async_discover_joined_node tasks (simulating burst before lock).
    sup_sched_calls = 0
    orig_sched_sup = mgr._schedule_supervisor_restore

    def _spy_sched_sup() -> None:
        nonlocal sup_sched_calls
        sup_sched_calls += 1
        orig_sched_sup()

    mgr._schedule_supervisor_restore = _spy_sched_sup  # type: ignore[method-assign]
    t1 = asyncio.create_task(mgr._async_discover_joined_node("7001002"))
    await asyncio.wait_for(first_scan_entered.wait(), timeout=1.0)
    # While t1 holds _scan_lock, t2 waits on _scan_lock AND a mid-scan join for 7001009 queues
    # into _pending_join_addrs + _pending_supervisor_restore for post-lock drain!
    mgr._handle_zigbee_join("7001009")
    assert "7001009" in mgr._pending_join_addrs
    assert mgr._pending_supervisor_restore is True
    t2 = asyncio.create_task(mgr._async_discover_joined_node("7001001"))
    await asyncio.sleep(0)
    release_first_scan.set()
    await asyncio.gather(t1, t2)
    # Drain background task spawned for queued 7001009 join and cancel debounce timer
    await hass.async_block_till_done()
    mgr.cancel()
    await hass.async_block_till_done()

    # t2 saw 7001001 already enriched inside _scan_lock; queued join & supervisor restore drained!
    assert "7001009" not in mgr._pending_join_addrs
    assert mgr._pending_supervisor_restore is False
    assert sup_sched_calls == 1
    assert dim66_calls[:2] == [0, 1]

    # Reset dim67/dim66 counters after queued-join drain to test known-index fast path & shift self-heal
    dim67_calls = 0
    dim66_calls.clear()
    mgr._data["products"]["7001002"]["units"] = {}
    mgr._data["products"]["7001002"]["index"] = 1
    await mgr._async_discover_joined_node("7001002")
    assert dim67_calls == 0  # NO DIM 67 needed!
    assert dim66_calls == [1]
    assert "01" in mgr._data["products"]["7001002"]["units"]

    # Self-healing shifted known_idx: cached index=0 now returns 7001001 instead of 7001002 ->
    # clears stale index=None and falls through to DIM 67 + tail/fallback loop to find index=1!
    mgr._data["products"]["7001002"]["units"] = {}
    mgr._data["products"]["7001002"]["index"] = 0
    mgr._data["product_count"] = 0
    dim67_calls = 0
    dim66_calls.clear()
    await mgr._async_discover_joined_node("7001002")
    assert dim67_calls == 1
    assert dim66_calls == [0, 0, 1]
    assert mgr._data["products"]["7001002"]["index"] == 1
    assert "01" in mgr._data["products"]["7001002"]["units"]

    # Mid-loop break when addr is enriched or forgotten while awaiting DIM 67
    mgr._data["products"].pop("7001003", None)
    mgr._data["products"].pop("7001004", None)
    mgr._data["product_count"] = 0

    async def _send_enriches_before_loop(cmd: Any, *, timeout: float = 0.0) -> Any:
        raw = str(cmd)
        if raw == "*#13**67##":
            # Enrich target addr out-of-band right before loop begins
            mgr._data["products"]["7001003"] = {
                "index": 1,
                "reachable": True,
                "units": {
                    "01": {"unit": "01", "where": "700100301#9", "who": 1, "dev_id": 256}
                },
            }
            return SimpleNamespace(responses=[SimpleNamespace(network_product_count=2)])
        raise AssertionError(f"Unexpected extra probe: {raw}")

    mgr._send_lowest_tier = _send_enriches_before_loop  # type: ignore[method-assign]
    await mgr._async_discover_joined_node("7001003")

    # Forget-epoch mid-loop abort check
    async def _send_forgets_mid_loop(cmd: Any, *, timeout: float = 0.0) -> Any:
        raw = str(cmd)
        if raw == "*#13**67##":
            mgr._forgotten_at_epoch["7001004"] = 999
            return SimpleNamespace(responses=[SimpleNamespace(network_product_count=2)])
        raise AssertionError(f"Should abort before probing after forget: {raw}")

    mgr._send_lowest_tier = _send_forgets_mid_loop  # type: ignore[method-assign]
    await mgr._async_discover_joined_node("7001004", op_epoch=1)


# ---------------------------------------------------------------------------
# L3: Reachability widening, unit != "00" guards & public transport.gateway
# ---------------------------------------------------------------------------


def test_l3_reachability_unit00_guards_and_transport_gateway_property(
    hass: HomeAssistant,
) -> None:
    """L3: widened reachability frames, unit=='00' guards, and public transport.gateway setter."""
    # Widened WHO 13 reachability frames return the ZigBee node address
    for raw in (
        "*#13*700010101#9*16*1*0*0##",
        "*#13*700010101#9*17*1##",
        "*#13*700010101#9*26*1##",
        "*#13*700010101#9*66*0*256##",
        "*#13*700010101#9*72*3##",
        "*13*31*700010101#9##",
        "*13*32*700010101#9##",
        "*13*33*700010101#9##",
        "*13*66*700010101#9##",
        "*13*67*700010101#9##",
    ):
        msg = OWNMessage.parse(raw, gateway=Legrand3578Profile())
        assert isinstance(msg, OWNGatewayEvent)
        assert zigbee_frame_proves_reachability(msg) == "7000101", raw

    # Unrelated WHO 13 frames still return None
    non_reach = OWNMessage.parse("*#13**15*45##", gateway=Legrand3578Profile())
    assert zigbee_frame_proves_reachability(non_reach) is None

    # unit == "00" is excluded from reachable_light_wheres() and seed_configured_platforms()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: EUI64_MAC})
    entry.add_to_hass(hass)
    handler = _make_runtime_handler(hass=hass)
    handler.config_entry = entry
    hass.data[DOMAIN] = {
        EUI64_MAC: {
            "entity": handler,
            CONF_PLATFORMS: {"light": {}, "cover": {}, "binary_sensor": {}},
        }
    }
    attach_runtime(hass, entry, EUI64_MAC, handler)

    mgr = ZigbeeInventoryManager(handler, store=_InMemoryStore())
    mgr._data["products"]["7002001"] = {
        "index": 0,
        "reachable": True,
        "units": {
            "00": {
                "unit": "00",
                "where": "700200100#9",
                "who": 1,
                "dev_id": 256,
                "dimmable": False,
            },
            "01": {
                "unit": "01",
                "where": "700200101#9",
                "who": 1,
                "dev_id": 256,
                "dimmable": False,
            },
        },
    }
    assert mgr.reachable_light_wheres() == ["700200101#9"]
    mgr.seed_configured_platforms(entry.runtime_data.platforms)
    assert "700200100#9" not in entry.runtime_data.platforms["light"]
    assert "700200101#9" in entry.runtime_data.platforms["light"]

    # Public transport.gateway property setter is used when available (OWNd >= 2.1.0b4)
    class _PropTransport:
        def __init__(self) -> None:
            self._gw: Any = None
            self.firmware_version = "2.3.4"
            self.setter_calls = 0

        @property
        def gateway(self) -> Any:
            return self._gw

        @gateway.setter
        def gateway(self, value: Any) -> None:
            self.setter_calls += 1
            self._gw = value

    serial_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_NAME: "ZigBee 3578",
            CONF_MAC: EUI64_MAC,
            CONF_SERIAL_PORT: TEST_PORT,
            CONF_BAUDRATE: DEFAULT_BAUDRATE,
        },
    )
    serial_entry.add_to_hass(hass)
    with patch(
        "custom_components.myhome.gateway_serial.AsyncSerialTransport",
        new=_FakeSerialTransport,
    ):
        real_handler = MyHOMEGatewayHandler(
            hass,
            serial_entry,
            generate_events=False,
        )
    prop_transport = _PropTransport()
    assert real_handler.serial_runtime is not None
    real_handler.serial_runtime.transport = prop_transport  # type: ignore[assignment]
    real_handler._sync_serial_transport_firmware()
    assert prop_transport.setter_calls == 1
    assert prop_transport.gateway is real_handler.gateway.profile
