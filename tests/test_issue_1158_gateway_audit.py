"""Regression and 100% coverage tests for Issue #1158 / PR #1162 gateway & docs audit.

Covers:
1. Order A, Order B (command-session anonymous WHERE=0/00/00#4#IF reply completing before
   its event-session echo without cross-sensor theft or phantom illuminance creation,
   plus early resume on echo arrival), and Order C (command-only reply followed by an
   identical anonymous reply on the next sensor via either command or event session).
2. ``_has_matching_dimension_reply`` and ``_is_matching_anonymous_who1_dim_reply`` WHERE
   and F422 interface validation (ignoring unrelated Scenarios-mode pushes like
   ``*#1*2010*6*500##`` during fast-NACK queries).
3. Firmware-accurate WHO 1 motion documentation contracts in ``docs/configuration/binary-sensors.md``.
4. Full 100.0% statement coverage across ``custom_components/myhome/gateway_sessions.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_MAC, CONF_NAME, CONF_TIMEOUT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.connection import OWNCommandSession, OWNGateway
from OWNd.exceptions import OWNAuthError, OWNNackError, OWNProtocolError
from OWNd.message import OWNCommand, OWNEvent, OWNMessage
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.bus_monitor import BusMonitor
from custom_components.myhome.const import (
    CONF_BUS_INTERFACE,
    CONF_WHERE,
    CONF_WHO,
    DOMAIN,
    SUBENTRY_TYPE_MOTION_SENSOR,
)
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from custom_components.myhome.gateway_events import GatewayEventDispatcher
from custom_components.myhome.gateway_sessions import (
    _TIER_OTHERS,
    COMMAND_ANONYMOUS_ECHO_GUARD_S,
    NEGOTIATION_ERROR_COOLDOWN,
    CommandWorkerPool,
    EventSessionRunner,
    FrameScheduler,
    _all_sending_workers_done,
    _classify_tier,
    _CommandSessionLogger,
    _extract_target_key,
    _has_matching_dimension_reply,
    _is_cancel_item,
    _is_handler_stopping,
    _is_matching_anonymous_who1_dim_reply,
    _mismatched_who4_reply_zones,
    _parsed_item_message,
    _PooledCommandSession,
    _PoolTerminated,
    _PriorityQueueStorage,
    _same_target,
    _send_on_command_session,
    _session_is_open,
    _targets_overlap,
    _wheres_overlap,
    _who4_zone_token,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MAC = "00:03:50:11:58:99"


def _make_mock_handler(mac: str = MAC) -> MagicMock:
    """Build a realistic gateway handler mock wired for CommandWorkerPool & EventSessionRunner."""
    gw = MagicMock(spec=MyHOMEGatewayHandler)
    gw.mac = mac
    gw.unique_id = mac
    gw.name = "MyHomeServer1"
    gw.manufacturer = "BTicino"
    gw.firmware = "2.87.13"
    gw.log_id = f"[MyHomeServer1:{mac}]"
    gw.model = "MyHomeServer1"
    gw.is_connected = True
    gw.is_standby = False
    gw.is_serial_transport = False
    gw.is_zigbee_address_family = False
    gw.serial_runtime = None
    gw.zigbee_inventory = None
    gw.device_health = None
    gw.event_connections = 1
    gw.command_session_idle_timeout = 15.0
    gw.bus_monitor = BusMonitor()
    gw.gateway = MagicMock(spec=OWNGateway)
    gw.gateway.profile = SimpleNamespace(
        name="MyHomeServer1",
        max_queue_size=250,
        command_queue_delay=0.0,
        command_workers=1,
        supports_illuminance_Hib=True,
    )
    gw.test = AsyncMock(return_value={"Success": True})
    gw.test_connection = AsyncMock(return_value={"Success": True})
    gw.open_listener = AsyncMock(return_value=True)
    gw.close_listener = AsyncMock(return_value=True)
    gw.listening_loop = AsyncMock()
    gw.sending_loop = AsyncMock()
    gw.initial_discovery = AsyncMock()
    gw.sending_workers = []
    gw.delegated_away_whos = frozenset()
    gw.is_secondary = False
    gw.sync_remote_blocked_gateway_issue = MagicMock()
    gw._on_event_connection_state_change = MagicMock()
    gw._on_event_inband_reconnect = MagicMock()
    gw._on_auth_refused = MagicMock()
    gw._request_gateway_identity = MagicMock()
    gw._record_tx = MagicMock()
    gw._bridge_to_primary = MagicMock()
    gw._get_primary_gateway = MagicMock(return_value=None)
    gw._get_standby_gateway = MagicMock(return_value=None)
    gw._handle_gateway_diagnostics = MagicMock()
    gw._handle_gateway_identity_diagnostics = MagicMock()
    gw._event_dispatcher = None
    gw.config_entry = None
    return gw


async def _setup_entry_with_pool(
    hass: HomeAssistant,
    subentries: list[dict[str, Any]],
    *,
    fake_cmd_session: Any,
    fake_time: Any = None,
) -> tuple[MockConfigEntry, MagicMock, CommandWorkerPool, asyncio.Task[None]]:
    """Set up a full MyHOME config entry via hass.config_entries.async_setup backed by a real CommandWorkerPool."""
    gw = _make_mock_handler()
    gw.hass = hass
    gw.device_registry_id = None
    gw.supports_who = MagicMock(return_value=True)
    gw.is_gateway_silent_on_who1_dim6 = MagicMock(return_value=False)
    gw.register_platform = MagicMock()
    gw.async_setup = AsyncMock(return_value=True)
    gw.async_unload = AsyncMock(return_value=True)
    gw._correlate_shared_bus_traffic = MagicMock()
    gw._is_active_for_who = MagicMock(return_value=True)
    gw.generate_events = False
    gw.note_event_frame = MagicMock()

    ready = asyncio.Event()
    ready.set()
    pool = CommandWorkerPool(handler=gw, event_session_ready=ready)
    gw._command_pool = pool
    gw.send = pool.send
    gw.send_status_request = pool.send_status_request
    gw._who1_target = MagicMock(return_value=gw)
    dispatcher = GatewayEventDispatcher(gw)
    gw._event_dispatcher = dispatcher
    gw._process_message = dispatcher.process_message

    def _claim(
        who: int,
        dimension: int,
        *,
        interface: Any = None,
        request_frame: str | None = None,
    ) -> str | None:
        return MyHOMEGatewayHandler.claim_in_flight_dimension_where(
            gw,
            who,
            dimension,
            interface=interface,
            request_frame=request_frame,
        )

    gw.claim_in_flight_dimension_where = _claim

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: MAC,
            "host": "192.0.2.158",
            "port": 20000,
            "password": "12345",
            "name": "MyHomeServer1",
            "firmware": "2.87.13",
        },
        unique_id=MAC,
        subentries_data=subentries,
    )
    entry.add_to_hass(hass)
    gw.config_entry = entry

    patches: list[Any] = [
        patch("custom_components.myhome.MyHOMEGatewayHandler", return_value=gw),
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_cmd_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ]
    if fake_time is not None:
        patches.append(patch("custom_components.myhome.gateway_sessions.time", fake_time))

    stack = contextlib.ExitStack()
    for ctx in patches:
        stack.enter_context(ctx)
    setattr(pool, "_test_patch_stack", stack)

    worker = asyncio.create_task(pool.sending_loop(0))
    ok = await hass.config_entries.async_setup(entry.entry_id)
    assert ok is True
    await hass.async_block_till_done()
    return entry, gw, pool, worker


async def _teardown_entry_with_pool(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    pool: CommandWorkerPool,
    worker: asyncio.Task[None],
) -> None:
    """Cleanly stop worker pool, unload config entry, and exit patches."""
    pool.close()
    await asyncio.wait_for(worker, timeout=2.0)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    stack = getattr(pool, "_test_patch_stack", None)
    if stack is not None:
        stack.close()


# ── 1. Order A, Order B, and Order C End-to-End Correlation Audit Tests ────────


async def test_order_a_event_reply_before_command_completion_updates_once_zero_guard(
    hass: HomeAssistant,
) -> None:
    """Order A: event reply arrives at +10 ms (claiming 1015), command finishes at +30 ms -> 1 update, 0 guard."""
    clock = [1000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=lambda: clock[0],
    )

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    gw_holder: list[MagicMock] = []
    order_a_active = [False]
    order_a_lux_round = [0]

    async def fake_send(message: Any, is_status_request: bool = False) -> Any:
        raw = str(message)
        if order_a_active[0] and raw == "*#1*1015*5##":
            # Event session delivers at +10 ms WITHOUT pre-seeding BusMonitor (tests still_unclaimed=False guard!)
            clock[0] += 0.01
            async_dispatcher_send(
                hass, f"myhome_message_{MAC}", OWNEvent.parse("*#1*0*5*3##")
            )
            await asyncio.sleep(0)
            clock[0] += 0.02
            fake_session.last_error = OWNNackError(
                "NACK", frame=raw, responses=[OWNEvent.parse("*#1*0*5*3##")]
            )
            return None
        if order_a_active[0] and raw == "*#1*1015*6##":
            # Event session delivers via _process_message + BusMonitor at +10 ms
            lux_val = "300" if order_a_lux_round[0] >= 1 else "253"
            order_a_lux_round[0] += 1
            clock[0] += 0.01
            ev_frame = OWNEvent.parse(f"*#1*0*6*{lux_val}##")
            assert ev_frame is not None
            gw_holder[0].bus_monitor.record_frame(
                direction="rx", raw=str(ev_frame), parsed=ev_frame
            )
            await gw_holder[0]._process_message(ev_frame)
            clock[0] += 0.02
            fake_session.last_error = OWNNackError(
                "NACK", frame=raw, responses=[OWNEvent.parse(f"*#1*0*6*{lux_val}##")]
            )
            return None
        clock[0] += 2.0
        fake_session.last_error = OWNNackError("NACK", frame=raw, responses=[])
        return None

    fake_session.send = AsyncMock(side_effect=fake_send)

    subentries = [
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_1015",
            "title": "PIR 1015",
            "unique_id": None,
            "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
        },
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_1014",
            "title": "Empty 1014",
            "unique_id": None,
            "data": {CONF_WHO: "1", CONF_WHERE: "1014", CONF_TIMEOUT: 60},
        },
    ]

    # Temporarily hold status queue until gw_holder is populated
    entry, gw, pool, worker = await _setup_entry_with_pool(
        hass,
        subentries[:1],
        fake_cmd_session=fake_session,
        fake_time=fake_time,
    )
    gw_holder.append(gw)
    try:
        # Drain initial startup probes first, then activate Order A while tracking state writes
        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
        await hass.async_block_till_done()
        order_a_active[0] = True

        ent_reg = er.async_get(hass)
        mot_eid = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-1-1015-motion")
        assert mot_eid is not None

        events_seen: list[str] = []
        unsub = hass.bus.async_listen(
            "state_changed",
            lambda ev: events_seen.append(ev.data["entity_id"])
            if ev.data.get("entity_id") == mot_eid
            else None,
        )
        try:
            await pool.send_status_request(OWNCommand.parse("*#1*1015*5##"))  # type: ignore[arg-type]
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            await hass.async_block_till_done()
        finally:
            unsub()

        # Updated strictly once for Dim 5 (command copy skipped because still_unclaimed=False)
        assert len(events_seen) == 1

        # First Dim 6 Order A query creates sensor.illuminance_1015 (253 lx)
        await pool.send_status_request(OWNCommand.parse("*#1*1015*6##"))  # type: ignore[arg-type]
        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
        await hass.async_block_till_done()

        lux_eid = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-1015-illuminance")
        assert lux_eid is not None
        lux_state = hass.states.get(lux_eid)
        assert lux_state is not None and lux_state.state == "253"

        # Second Dim 6 Order A query updates existing illuminance sensor strictly once (300 lx)
        lux_events: list[str] = []
        unsub_lux = hass.bus.async_listen(
            "state_changed",
            lambda ev: lux_events.append(ev.data["entity_id"])
            if ev.data.get("entity_id") == lux_eid
            else None,
        )
        try:
            await pool.send_status_request(OWNCommand.parse("*#1*1015*6##"))  # type: ignore[arg-type]
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            await hass.async_block_till_done()
        finally:
            unsub_lux()

        assert len(lux_events) == 1
        assert pool.send_buffer.status_echo_guarded is False
        assert pool.send_buffer.status_paused is False
        assert len(pool._pending_command_echoes) == 0
        lux_state = hass.states.get(lux_eid)
        assert lux_state is not None and lux_state.state == "300"
    finally:
        await _teardown_entry_with_pool(hass, entry, pool, worker)


async def test_order_b_command_reply_before_event_echo_prevents_theft_and_phantom_illuminance(
    hass: HomeAssistant,
) -> None:
    """Order B (#43 §2 HIGH): Cmd finishes +10 ms (still_unclaimed=True), event echo arrives +25 ms -> 0 theft, early resume."""
    clock = [2000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=lambda: clock[0],
    )

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    cmd_replies = {
        "*#1*1015*5##": "*#1*0*5*3##",
        "*#1*1015*7##": "*#1*0*7*0*0*30##",
        "*#1*1015*6##": "*#1*0*6*253##",
        "*#1*41#4#02*5##": "*#1*00#4#02*5*2##",
        "*#1*41#4#02*7##": "*#1*00#4#02*7*0*0*45##",
        "*#1*41#4#02*6##": "*#1*00#4#02*6*180##",
    }

    echo_queue: asyncio.Queue[OWNMessage | None] = asyncio.Queue()
    send_log: list[tuple[str, float]] = []
    order_b_active = [False]

    async def fake_send(message: Any, is_status_request: bool = False) -> Any:
        raw = str(message)
        if not is_status_request:
            fake_session.last_error = None
            return True
        if not order_b_active[0]:
            clock[0] += 2.0
            fake_session.last_error = OWNNackError(f"NACK {raw}", frame=raw, responses=[])
            return None
        send_log.append((raw, round(clock[0], 3)))
        reply_raw = cmd_replies.get(raw)
        if reply_raw is not None:
            # Command session finishes first at +10 ms!
            clock[0] += 0.01
            parsed_echo = OWNEvent.parse(reply_raw)
            assert parsed_echo is not None
            # Schedule the simultaneous event-session echo to arrive 15 ms later (+25 ms)
            await echo_queue.put(parsed_echo)
            fake_session.last_error = OWNNackError(
                f"NACK {raw}", frame=raw, responses=[OWNEvent.parse(reply_raw)]
            )
            return None
        # Empty / unused addresses 1014 and 42#4#02 NACK cleanly after ~2 s with 0 replies
        clock[0] += 2.0
        fake_session.last_error = OWNNackError(f"NACK {raw}", frame=raw, responses=[])
        return None

    fake_session.send = AsyncMock(side_effect=fake_send)

    subentries = [
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_1015",
            "title": "Real PIR 1015",
            "unique_id": None,
            "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
        },
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_1014",
            "title": "Empty Address 1014",
            "unique_id": None,
            "data": {CONF_WHO: "1", CONF_WHERE: "1014", CONF_TIMEOUT: 60},
        },
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_41_i02",
            "title": "Sub-bus PIR 41#4#02",
            "unique_id": None,
            "data": {
                CONF_WHO: "1",
                CONF_WHERE: "41",
                CONF_BUS_INTERFACE: "02",
                CONF_NAME: "Sub-bus 41",
            },
        },
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_42_i02",
            "title": "Empty Sub-bus 42#4#02",
            "unique_id": None,
            "data": {
                CONF_WHO: "1",
                CONF_WHERE: "42",
                CONF_BUS_INTERFACE: "02",
                CONF_NAME: "Sub-bus 42",
            },
        },
    ]

    entry, gw, pool, worker = await _setup_entry_with_pool(
        hass,
        subentries,
        fake_cmd_session=fake_session,
        fake_time=fake_time,
    )
    runner = EventSessionRunner(gw)
    mock_ev_session = MagicMock()
    mock_ev_session.connect = AsyncMock(return_value={"Success": True})
    mock_ev_session.is_connected = True
    mock_ev_session.last_error = None

    async def _ev_get_next() -> Any:
        item = await echo_queue.get()
        if item is None:
            runner._terminate_listener = True
            return None
        # Yield once so sending_loop finishes dispatching the command copy and enters echo guard
        await asyncio.sleep(0)
        assert isinstance(pool.send_buffer, FrameScheduler)
        # Verify early-resume precondition: status echo guard IS active before echo arrives!
        assert pool.send_buffer.status_echo_guarded is True
        assert pool._in_flight_messages == []
        clock[0] += 0.015  # +25 ms total (< 50 ms!)
        return item

    mock_ev_session.get_next = AsyncMock(side_effect=_ev_get_next)
    ev_task = asyncio.create_task(runner._read_event_session(mock_ev_session))

    try:
        # Drain initial startup NACKs, then run interleaved Order B queries with ev_task active!
        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
        await hass.async_block_till_done()
        order_b_active[0] = True
        clock[0] = 2100.0

        for frame_raw in (
            "*#1*1015*5##",
            "*#1*1014*5##",
            "*#1*1015*7##",
            "*#1*1014*7##",
            "*#1*1015*6##",
            "*#1*1014*6##",
            "*#1*41#4#02*5##",
            "*#1*42#4#02*5##",
            "*#1*41#4#02*7##",
            "*#1*41#4#02*6##",
            "*#1*42#4#02*6##",
        ):
            await pool.send_status_request(OWNCommand.parse(frame_raw))  # type: ignore[arg-type]

        # Also verify Tier-0 user commands are NEVER blocked while status echo guard is active
        cmd_fut = await pool.send(OWNCommand.parse("*1*1*22##"))  # type: ignore[arg-type]
        await asyncio.wait_for(cmd_fut, timeout=2.0)

        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
        await echo_queue.put(None)
        await asyncio.wait_for(ev_task, timeout=2.0)
        await hass.async_block_till_done()

        assert pool.send_buffer.status_echo_guarded is False
        assert len(pool._pending_command_echoes) == 0

        ent_reg = er.async_get(hass)
        mot_1015_id = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-1-1015-motion")
        mot_1014_id = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-1-1014-motion")
        mot_41_id = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-1-41#4#02-motion")
        mot_42_id = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-1-42#4#02-motion")
        assert mot_1015_id and mot_1014_id and mot_41_id and mot_42_id

        st_1015 = hass.states.get(mot_1015_id)
        st_1014 = hass.states.get(mot_1014_id)
        st_41 = hass.states.get(mot_41_id)
        st_42 = hass.states.get(mot_42_id)
        assert st_1015 is not None and st_1014 is not None
        assert st_41 is not None and st_42 is not None

        # 1015 & 41#4#02 got their real attributes; empty 1014 & 42#4#02 stayed at default "medium" with 0 theft!
        assert st_1015.attributes.get("Sensitivity") == "very high"
        assert st_1015.attributes.get("Device timeout") == 30.0
        assert st_1014.attributes.get("Sensitivity") == "medium"
        assert "Device timeout" not in st_1014.attributes

        assert st_41.attributes.get("Sensitivity") == "high"
        assert st_41.attributes.get("Timeout") == 48.0
        assert st_42.attributes.get("Sensitivity") == "medium"

        # Illuminance created ONLY for 1015 (253 lx) and 41#4#02 (180 lx); ZERO phantom sensors on 1014 or 42#4#02!
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-1015-illuminance") is not None
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-41#4#02-illuminance") is not None
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-1014-illuminance") is None
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-42#4#02-illuminance") is None

        # Verify early resume: 1015's 3 queries each resumed at +0.025 s instead of waiting 0.10 s
        t_first = send_log[0][1]
        t_second = send_log[1][1]
        assert round(t_second - t_first, 3) == 0.025
    finally:
        if not ev_task.done():
            runner.close()
            await echo_queue.put(None)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ev_task, timeout=1.0)
        await _teardown_entry_with_pool(hass, entry, pool, worker)


async def test_order_c_command_only_gateway_never_swallows_next_sensor_event_or_command_reply(
    hass: HomeAssistant,
) -> None:
    """Order C: Cmd-only 1015 finishes at +10 ms (no event echo); after 0.10 s guard, 1014 receives identical *#1*0*5*3## cleanly."""
    clock = [3000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=lambda: clock[0],
    )

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    mode = ["startup"]
    in_flight_1014 = asyncio.Event()
    release_1014 = asyncio.Event()

    async def fake_send(message: Any, is_status_request: bool = False) -> Any:
        raw = str(message)
        if mode[0] == "startup":
            clock[0] += 2.0
            fake_session.last_error = OWNNackError("NACK", frame=raw, responses=[])
            return None
        if mode[0] == "order_c_event":
            if raw == "*#1*1015*5##":
                # Command-only reply at +10 ms (NO event echo!)
                clock[0] += 0.01
                fake_session.last_error = OWNNackError(
                    "NACK", frame=raw, responses=[OWNEvent.parse("*#1*0*5*3##")]
                )
                return None
            if raw == "*#1*1014*5##":
                # Hold in flight so 1014 answers on EVENT session with identical *#1*0*5*3##!
                in_flight_1014.set()
                await release_1014.wait()
                clock[0] += 2.0
                fake_session.last_error = OWNNackError("NACK", frame=raw, responses=[])
                return None
        if mode[0] == "order_c_cmd":
            # Both 1015 and 1014 answer with identical *#1*0*5*2## on COMMAND session within <200 ms!
            clock[0] += 0.01
            fake_session.last_error = OWNNackError(
                "NACK", frame=raw, responses=[OWNEvent.parse("*#1*0*5*2##")]
            )
            return None
        fake_session.last_error = OWNNackError("NACK", frame=raw, responses=[])
        return None

    fake_session.send = AsyncMock(side_effect=fake_send)

    subentries = [
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_1015",
            "title": "PIR 1015",
            "unique_id": None,
            "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
        },
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_1014",
            "title": "PIR 1014",
            "unique_id": None,
            "data": {CONF_WHO: "1", CONF_WHERE: "1014", CONF_TIMEOUT: 60},
        },
    ]

    entry, gw, pool, worker = await _setup_entry_with_pool(
        hass,
        subentries,
        fake_cmd_session=fake_session,
        fake_time=fake_time,
    )
    try:
        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
        await hass.async_block_till_done()
        assert isinstance(pool.send_buffer, FrameScheduler)

        # Subcase C1: 1015 answers on command session (+10 ms, no echo); guard expires at +110 ms;
        # 1014 answers with identical *#1*0*5*3## on EVENT session at +130 ms (< 200 ms BusMonitor window!)
        mode[0] = "order_c_event"
        clock[0] = 3100.0
        await pool.send_status_request(OWNCommand.parse("*#1*1015*5##"))  # type: ignore[arg-type]
        await pool.send_status_request(OWNCommand.parse("*#1*1014*5##"))  # type: ignore[arg-type]
        # Yield until 1015 finishes and 1014 is held by the 0.10 s status echo guard
        while pool.send_buffer.status_qsize == 2 or pool._in_flight_messages:
            await asyncio.sleep(0)
        assert pool.send_buffer.status_echo_guarded is True
        assert pool.send_buffer.status_qsize == 1
        assert len(pool._pending_command_echoes) == 1

        # Advance deterministic clock by exact COMMAND_ANONYMOUS_ECHO_GUARD_S (0.10 s -> +110 ms)
        clock[0] += COMMAND_ANONYMOUS_ECHO_GUARD_S
        if pool.send_buffer._status_echo_guard_handle is not None:
            pool.send_buffer._status_echo_guard_handle.cancel()
        pool.send_buffer._on_status_echo_guard_resume()

        await asyncio.wait_for(in_flight_1014.wait(), timeout=2.0)
        # 1014's identical *#1*0*5*3## arrives on the event session at +130 ms (still <200 ms after 1015!)
        clock[0] += 0.02
        ev_1014 = OWNEvent.parse("*#1*0*5*3##")
        assert ev_1014 is not None
        dup_frame = gw.bus_monitor.record_frame(direction="rx", raw=str(ev_1014), parsed=ev_1014)
        assert dup_frame.is_duplicate is True  # Inside BusMonitor's 200 ms dedup window!
        await gw._process_message(ev_1014)
        release_1014.set()
        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
        await hass.async_block_till_done()

        ent_reg = er.async_get(hass)
        mot_1015_id = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-1-1015-motion")
        mot_1014_id = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{MAC}-1-1014-motion")
        assert mot_1015_id and mot_1014_id
        assert hass.states.get(mot_1015_id).attributes.get("Sensitivity") == "very high"  # type: ignore[union-attr]
        assert hass.states.get(mot_1014_id).attributes.get("Sensitivity") == "very high"  # type: ignore[union-attr]

        # Subcase C2: 1015 and 1014 both answer with identical *#1*0*5*2## on COMMAND session within <200 ms
        mode[0] = "order_c_cmd"
        clock[0] = 3200.0
        await pool.send_status_request(OWNCommand.parse("*#1*1015*5##"))  # type: ignore[arg-type]
        await pool.send_status_request(OWNCommand.parse("*#1*1014*5##"))  # type: ignore[arg-type]
        while pool.send_buffer.status_qsize == 2 or pool._in_flight_messages:
            await asyncio.sleep(0)
        clock[0] += COMMAND_ANONYMOUS_ECHO_GUARD_S
        if pool.send_buffer._status_echo_guard_handle is not None:
            pool.send_buffer._status_echo_guard_handle.cancel()
        pool.send_buffer._on_status_echo_guard_resume()
        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
        await hass.async_block_till_done()

        assert hass.states.get(mot_1015_id).attributes.get("Sensitivity") == "high"  # type: ignore[union-attr]
        assert hass.states.get(mot_1014_id).attributes.get("Sensitivity") == "high"  # type: ignore[union-attr]
    finally:
        release_1014.set()
        await _teardown_entry_with_pool(hass, entry, pool, worker)


# ── 2. _has_matching_dimension_reply WHERE/Interface Filtering & Fast-NACK Push ─


async def test_fast_nack_with_unrelated_scenarios_push_still_opens_window_for_queried_sensor(
    hass: HomeAssistant,
) -> None:
    """#43 §2 LOW: Unrelated *#1*2010*6*500## in fast-NACK responses returns False and opens 1015's post-NACK window."""
    clock = [4000.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        time=lambda: clock[0],
    )

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True})
    fake_session.close = AsyncMock()
    fake_session.last_error = None
    phase = ["startup"]

    async def fake_send(message: Any, is_status_request: bool = False) -> Any:
        raw = str(message)
        if phase[0] == "fast_nack_with_foreign_push" and raw == "*#1*1015*6##":
            # Fast NACK at +100 ms (< 0.75 s) with an unrelated Scenarios push from 2010!
            clock[0] += 0.10
            fake_session.last_error = OWNNackError(
                "NACK",
                frame=raw,
                responses=[OWNEvent.parse("*#1*2010*6*500##")],
            )
            return None
        clock[0] += 2.0
        fake_session.last_error = OWNNackError("NACK", frame=raw, responses=[])
        return None

    fake_session.send = AsyncMock(side_effect=fake_send)

    subentries = [
        {
            "subentry_type": SUBENTRY_TYPE_MOTION_SENSOR,
            "subentry_id": "sub_1015",
            "title": "PIR 1015",
            "unique_id": None,
            "data": {CONF_WHO: "1", CONF_WHERE: "1015", CONF_TIMEOUT: 60},
        }
    ]

    entry, gw, pool, worker = await _setup_entry_with_pool(
        hass,
        subentries,
        fake_cmd_session=fake_session,
        fake_time=fake_time,
    )
    try:
        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
        await hass.async_block_till_done()

        phase[0] = "fast_nack_with_foreign_push"
        clock[0] = 4100.0
        await pool.send_status_request(OWNCommand.parse("*#1*1015*6##"))  # type: ignore[arg-type]
        await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)

        # Post-NACK window MUST be open for 1015 despite 2010's push!
        assert len(pool._recent_acked_dimension_requests) == 1
        assert pool.send_buffer.status_paused is True

        # 1015's anonymous WHERE=0 event reply arrives 60 ms later (+160 ms total)
        clock[0] += 0.06
        await gw._process_message(OWNEvent.parse("*#1*0*6*253##"))
        await hass.async_block_till_done()

        assert len(pool._recent_acked_dimension_requests) == 0
        assert pool.send_buffer.status_paused is False

        ent_reg = er.async_get(hass)
        lux_1015_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{MAC}-1015-illuminance")
        assert lux_1015_id is not None
        st_1015 = hass.states.get(lux_1015_id)
        assert st_1015 is not None and st_1015.state == "253"
    finally:
        await _teardown_entry_with_pool(hass, entry, pool, worker)


@pytest.mark.parametrize(
    ("request_raw", "reply_raw", "expected"),
    [
        ("*#1*1015*6##", "*#1*0*6*253##", True),
        ("*#1*1015*6##", "*#1*00*6*253##", True),
        ("*#1*1015*6##", "*#1*1015*6*253##", True),
        ("*#1*0004*6##", "*#1*04*6*253##", True),
        ("*#1*41#4#2*6##", "*#1*41#4#02*6*253##", True),
        ("*#1*41#4#02*6##", "*#1*00#4#02*6*253##", True),
        ("*#1*41#4#02*6##", "*#1*00*6*253##", True),  # MH202 bare reply
        ("*#1*1015*6##", "*#1*2010*6*500##", False),  # Foreign Scenarios push
        ("*#1*41#4#02*6##", "*#1*41*6*253##", False),  # Wrong bus (local vs #4#02)
        ("*#1*41#4#02*6##", "*#1*41#4#01*6*253##", False),  # Wrong F422 interface
        ("*#1*1015*6##", "*#1*00#4#02*6*253##", False),  # Sub-bus broadcast on local query
        ("*#1*41#4#01*6##", "*#1*00#4#02*6*253##", False),  # Sub-bus broadcast on other IF
    ],
)
def test_has_matching_dimension_reply_where_and_interface_matrix(
    request_raw: str,
    reply_raw: str,
    expected: bool,
) -> None:
    """_has_matching_dimension_reply validates canonical target WHERE and F422 interface compatibility."""
    assert _has_matching_dimension_reply(request_raw, [reply_raw]) is expected


def test_is_matching_anonymous_who1_dim_reply_filters_non_broadcast_and_interface_mismatch() -> None:
    """_is_matching_anonymous_who1_dim_reply rejects addressed replies, writes, and mismatched F422 interfaces."""
    assert (
        _is_matching_anonymous_who1_dim_reply(
            "*#1*1015*6##", OWNEvent.parse("*#1*2010*6*500##")
        )
        is False
    )
    assert (
        _is_matching_anonymous_who1_dim_reply(
            "*#1*1015*6##", OWNEvent.parse("*#1*00#4#02*6*253##")
        )
        is False
    )
    assert (
        _is_matching_anonymous_who1_dim_reply(
            "*#1*41#4#02*6##", OWNEvent.parse("*#1*00#4#02*6*253##")
        )
        is True
    )
    assert (
        _is_matching_anonymous_who1_dim_reply(
            "*#1*41#4#02*6##", OWNEvent.parse("*#1*0*6*253##")
        )
        is True
    )


# ── 3. Documentation Accuracy Contract for docs/configuration/binary-sensors.md ─


def test_binary_sensors_docs_cover_firmware_caveats_0lx_disable_and_device_timeout() -> None:
    """Verify binary-sensors.md accurately documents F453/MH200/F450/H4684, 0 lx Object 119, Device timeout, and IP SCS scope."""
    doc_text = (REPO_ROOT / "docs" / "configuration" / "binary-sensors.md").read_text(
        encoding="utf-8"
    )
    assert "`F453` and `F453AV` emit `WHAT = 34`" in doc_text
    assert "`MH200` emits `WHAT = 32` instead of `WHAT = 34` / `39`" in doc_text
    assert "drops outbound `DIMENSION 6` and `DIMENSION 7` queries" in doc_text
    assert "`F450` and `H4684` emit no OpenWebNet presence frames" in doc_text
    assert "disable that auto-created `0 lx` illuminance entity" in doc_text
    assert "`MyHomeServer1`" in doc_text
    assert "`Device timeout`" in doc_text
    assert "IP SCS gateway" in doc_text
    assert "OpenZigBee" in doc_text
    assert "parent gateway entry" in doc_text


# ── 4. 100.0% Statement Coverage Unit Tests for gateway_sessions.py ────────────


async def test_pooled_command_session_connect_and_negotiate_all_branches() -> None:
    """Exercise every guard, race, cooldown, and auth-refusal branch in _PooledCommandSession."""
    gw = _make_mock_handler()
    pool = CommandWorkerPool(gw)
    sess = _PooledCommandSession(pool, gateway=gw.gateway, logger=MagicMock())
    sess._login_target = MagicMock(return_value=("192.0.2.1", 20000, "12345"))  # type: ignore[method-assign]
    sess._close_streams = AsyncMock()  # type: ignore[method-assign]

    # 1. Pool already terminated
    pool._terminate_sender = True
    assert await sess.connect() == {"Success": False, "Message": "pool_terminated"}
    with pytest.raises(_PoolTerminated, match="^$"):
        await sess._negotiate()
    pool._terminate_sender = False

    # 2. Auth refused (return dict vs raise_on_error)
    pool._auth_refused = True
    pool._auth_refused_reason = "password_required"
    assert await sess.connect() == {"Success": False, "Message": "password_required"}
    with pytest.raises(OWNAuthError, match="password_required"):
        await sess.connect(raise_on_error=True)
    assert await sess._negotiate() == {"Success": False, "Message": "password_required"}
    pool._auth_refused = False

    # 3. Negotiation error cooldown (matching target vs different target)
    pool._negotiation_error_until = 1e18
    pool._negotiation_error_target = ("192.0.2.1", 20000, "12345")
    assert await sess.connect() == {"Success": False, "Message": "negotiation_error"}
    with pytest.raises(OWNProtocolError, match="negotiation_error"):
        await sess.connect(raise_on_error=True)
    assert await sess._negotiate() == {"Success": False, "Message": "negotiation_error"}

    # Different target clears cooldown and delegates to super().connect()
    pool._negotiation_error_target = ("192.0.2.99", 20000, "12345")
    with patch.object(
        OWNCommandSession, "connect", new=AsyncMock(return_value={"Success": True})
    ):
        assert await sess.connect() == {"Success": True}
    assert pool._negotiation_error_until == 0.0
    assert pool._negotiation_error_target is None

    # 4. connect() completing after _terminated_meanwhile() becomes True (including exception suppression)
    async def _connect_then_term(_self: Any, **_kw: Any) -> dict[str, Any]:
        pool._terminate_sender = True
        raise RuntimeError("boom after terminate")

    with patch.object(OWNCommandSession, "connect", new=_connect_then_term):
        assert await sess.connect() == {"Success": False, "Message": "pool_terminated"}
    sess._close_streams.assert_awaited()
    pool._terminate_sender = False
    sess._close_streams.reset_mock()

    # 5. connect() interrupted mid-flight by _sender_stop.set()
    started_ev = asyncio.Event()
    never_done: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

    async def _hanging_connect(_self: Any, **_kw: Any) -> dict[str, Any]:
        started_ev.set()
        return await never_done

    with patch.object(OWNCommandSession, "connect", new=_hanging_connect):
        ctask = asyncio.create_task(sess.connect())
        await started_ev.wait()
        pool._sender_stop.set()
        assert await ctask == {"Success": False, "Message": "pool_terminated"}
    sess._close_streams.assert_awaited()
    pool._sender_stop.clear()

    # 6. _negotiate outcomes: Success, AUTH_REFUSALS, negotiation_error, other
    pool._negotiation_error_until = 999.0
    pool._negotiation_error_target = ("192.0.2.1", 20000, "12345")
    with patch.object(
        OWNCommandSession, "_negotiate", new=AsyncMock(return_value={"Success": True})
    ):
        with patch("custom_components.myhome.gateway_sessions.time.monotonic", return_value=2000.0):
            assert await sess._negotiate() == {"Success": True}
    assert pool._negotiation_error_until == 0.0

    with patch.object(
        OWNCommandSession,
        "_negotiate",
        new=AsyncMock(return_value={"Success": False, "Message": "password_error"}),
    ):
        res_auth = await sess._negotiate()
    assert res_auth["Message"] == "password_error"
    gw._on_auth_refused.assert_called_with("password_error", "command")

    with (
        patch.object(
            OWNCommandSession,
            "_negotiate",
            new=AsyncMock(return_value={"Success": False, "Message": "negotiation_error"}),
        ),
        patch("custom_components.myhome.gateway_sessions.time.monotonic", return_value=500.0),
    ):
        res_neg = await sess._negotiate()
    assert res_neg["Message"] == "negotiation_error"
    assert pool._negotiation_error_until == 500.0 + NEGOTIATION_ERROR_COOLDOWN

    pool._negotiation_error_until = 0.0
    with patch.object(
        OWNCommandSession,
        "_negotiate",
        new=AsyncMock(return_value={"Success": False, "Message": "other_error"}),
    ):
        assert (await sess._negotiate())["Message"] == "other_error"


async def test_session_stopping_and_event_runner_remaining_branches() -> None:
    """Cover _all_sending_workers_done, _is_handler_stopping, _session_is_open, and EventSessionRunner branches."""
    done_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
    await done_task
    h = SimpleNamespace(sending_workers=[done_task])
    assert _all_sending_workers_done(h) is True  # type: ignore[arg-type]
    assert _is_handler_stopping(h) is True  # type: ignore[arg-type]
    assert _session_is_open(SimpleNamespace(is_session_open=True)) is True
    assert _session_is_open(SimpleNamespace(is_session_open=False)) is False

    # EventSessionRunner: CancelledError in listening_loop
    gw = _make_mock_handler()
    runner = EventSessionRunner(gw)
    runner._on_auth_error(OWNAuthError("bad pw", reason="password_error"))
    gw._on_auth_refused.assert_called_with("password_error", "event")

    hang_ev = asyncio.Event()

    async def _cancel_me() -> bool:
        hang_ev.set()
        await asyncio.Future()
        return False

    with patch.object(runner, "_run_event_session", side_effect=_cancel_me):
        ltask = asyncio.create_task(runner.listening_loop())
        await hang_ev.wait()
        ltask.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ltask
    assert runner._terminate_listener is True

    # _run_event_session on serial transport returning False cleanly
    gw_ser = _make_mock_handler()
    gw_ser.is_serial_transport = True
    ser_ev_sess = MagicMock()
    ser_ev_sess.connect = AsyncMock(
        return_value={"Success": False, "Message": "connection_refused"}
    )
    ser_ev_sess.close = AsyncMock()
    gw_ser.serial_runtime = SimpleNamespace(
        create_event_session=MagicMock(return_value=ser_ev_sess)
    )
    runner_ser = EventSessionRunner(gw_ser)
    assert await runner_ser._run_event_session() is False
    gw_ser.serial_runtime.create_event_session.assert_called_once()

    # _read_event_session: non-established connect warning, in-band reconnect, trace recorder,
    # post-_process_message consume_pending_command_echo, and OWNAuthError on get_next()
    gw_ev = _make_mock_handler()
    recorder = MagicMock()
    gw_ev._trace_recorder = recorder
    pool_ev = CommandWorkerPool(gw_ev)
    gw_ev._command_pool = pool_ev
    # Seed a pending echo marker so EventSessionRunner consumes it directly post-_process_message
    echo_msg = OWNEvent.parse("*#1*0*6*253##")
    assert echo_msg is not None
    pool_ev._record_pending_command_echo(echo_msg)
    assert len(pool_ev._pending_command_echoes) == 1

    gw_ev._process_message = AsyncMock()
    runner_ev = EventSessionRunner(gw_ev)
    ev_sess = MagicMock()
    ev_sess.connect = AsyncMock(return_value=None)  # triggers line 498 warning
    ev_sess.is_session_open = True
    ev_sess.last_error = None

    step = [0]

    async def _next_step() -> Any:
        step[0] += 1
        if step[0] == 1:
            # First frame: triggers recorder.record_frame and pool.consume_pending_command_echo
            gw_ev._event_trace_open = True
            return echo_msg
        if step[0] == 2:
            # None while open & connected -> triggers _on_event_inband_reconnect (line 545)
            return None
        # None with OWNAuthError -> triggers lines 518-520 return
        ev_sess.last_error = OWNAuthError("pw changed", reason="password_error")
        return None

    ev_sess.get_next = AsyncMock(side_effect=_next_step)
    with patch(
        "custom_components.myhome.gateway_sessions.trace_recorder_of",
        return_value=recorder,
    ):
        await runner_ev._read_event_session(ev_sess)

    assert len(pool_ev._pending_command_echoes) == 0
    gw_ev._on_event_inband_reconnect.assert_called_once()
    gw_ev._on_auth_refused.assert_called_with("password_error", "event")
    recorder.record_frame.assert_called_once()
    pool_ev.close()


def test_where_overlap_target_helpers_and_who4_bleed_helpers() -> None:
    """Cover ZigBee _wheres_overlap, _classify_tier, _extract_target_key, _same_target, _targets_overlap, and WHO 4 helpers."""
    # ZigBee unicast 00 unit overlap & broadcast unit overlap
    assert _wheres_overlap("1234500#9", "1234501#9") is True
    assert _wheres_overlap("0#9", "1234501#9") is True
    assert _wheres_overlap("0#00#9", "1234501#9") is True
    assert _wheres_overlap("0#01#9", "0#9") is True
    assert _wheres_overlap("0#01#9", "#5#9") is True
    assert _wheres_overlap("0#01#9", "1234501#9") is True
    assert _wheres_overlap("0#01#9", "1234500#9") is True
    assert _wheres_overlap("0#01#9", "1234502#9") is False

    # _classify_tier, _extract_target_key, _same_target, _targets_overlap, _is_cancel_item, _parsed_item_message
    assert _classify_tier({"tier_override": _TIER_OTHERS, "message": "*1*1*11##"}) == _TIER_OTHERS
    assert _classify_tier({"is_fade_step": True, "message": "*1*1*11##"}) == 1
    assert _extract_target_key({"target": (1, "0004")}) == (1, "04")
    assert _extract_target_key({"target": (1, "   ")}) is None
    assert _extract_target_key({"other": 1}) is None

    assert _same_target((1, "11"), (2, "11")) is False
    assert _same_target((1, "11"), (1, "11")) is True
    assert _same_target((2, "02"), (2, "2")) is True
    assert _same_target((1, "11"), (1, "12")) is False

    assert _targets_overlap((1, "11"), (2, "11")) is False
    assert _targets_overlap((1, "11"), (1, "11")) is True
    assert _targets_overlap((2, "1"), (2, "11")) is True
    assert _targets_overlap((22, "3#1#1"), (22, "3#2#2")) is True
    assert _targets_overlap((1, "11"), (1, "12")) is False

    assert _is_cancel_item({"is_cancel": True, "message": "*1*0*11##"}) is True
    assert _is_cancel_item({"is_cancel": False, "message": "*2*0*11##"}) is False
    parsed_str = _parsed_item_message({"message": "*1*1*11##"})
    assert isinstance(parsed_str, OWNMessage)

    # WHO 4 zone token & FIFO bleed detection
    assert _who4_zone_token("12#4#01") == "12"
    assert _who4_zone_token("303") == "303"
    assert _who4_zone_token("#5#1") == "5"
    assert _who4_zone_token("0") is None
    assert _who4_zone_token("999") is None

    assert _mismatched_who4_reply_zones("*#4*1##", []) is None
    assert _mismatched_who4_reply_zones("*#1*11##", ["*#4*2*0*0210##"]) is None
    assert _mismatched_who4_reply_zones("*#4*#0##", ["*#4*2*0*0210##"]) is None
    assert _mismatched_who4_reply_zones("*#4*0*20##", ["*#4*2*0*0210##"]) is None
    assert _mismatched_who4_reply_zones(
        "*#4*1##", ["*1*1*11##", "*#4*#0*20*0##", "*#4*2*0*0210##", "*4*1*3##"]
    ) == {"2", "3"}
    assert _mismatched_who4_reply_zones("*#4*1##", ["*#4*1*0*0210##", "*#4*2*0*0210##"]) is None


async def test_priority_queue_storage_and_frame_scheduler_full_coverage() -> None:
    """Exercise all remaining _PriorityQueueStorage and FrameScheduler branches without raw sleeps."""
    loop = asyncio.get_running_loop()
    storage = _PriorityQueueStorage()

    fade_a = {"message": OWNCommand.parse("*#1*11*#1*120##"), "is_fade_step": True}
    fade_b = {"message": OWNCommand.parse("*#1*12*#1*130##"), "is_fade_step": True}
    storage.append(fade_a)
    storage.appendleft(fade_b)
    assert storage[0] is fade_b
    storage.remove(fade_b)
    assert storage.popleft() is fade_a

    storage.append(fade_a)
    assert storage.pop() is fade_a

    # _stop_position with a withdrawn cover frame in _commands
    withdrawn_fut: asyncio.Future[float] = loop.create_future()
    withdrawn_fut.cancel()
    withdrawn_cov = {"message": OWNCommand.parse("*2*1*11##"), "written": withdrawn_fut}
    stop_cov = {"message": OWNCommand.parse("*2*0*11##")}
    storage.append(withdrawn_cov)
    storage.append(stop_cov)
    assert len(storage) == 2

    # _find_eligible: empty in_flight_targets, withdrawn item, targetless item, and no eligible item
    s2 = _PriorityQueueStorage()
    s2.append({"message": OWNCommand.parse("*1*1*11##")})
    assert s2._find_eligible(set()) is not None

    s3 = _PriorityQueueStorage()
    s3.append(withdrawn_cov)
    assert s3._find_eligible({(2, "11")}) is not None

    s4 = _PriorityQueueStorage()
    s4.append({"tier_override": _TIER_OTHERS})
    assert s4._find_eligible({(1, "11")}) is not None

    s5 = _PriorityQueueStorage()
    s5.append({"message": OWNCommand.parse("*1*1*11##")})
    with pytest.raises(IndexError, match="no eligible item"):
        s5.pop_eligible({(1, "11")})

    # drop_superseded: fade steps, command cancellation preserving prior cancels, and status reports
    ds = _PriorityQueueStorage()
    f1 = {"message": OWNCommand.parse("*#1*11*#1*120##"), "is_fade_step": True}
    f2 = {"message": OWNCommand.parse("*#1*12*#1*120##"), "is_fade_step": True}
    c_move = {"message": OWNCommand.parse("*2*1*11##")}
    c_prev_stop = {"message": OWNCommand.parse("*2*0*11##")}
    c_other = {"message": OWNCommand.parse("*2*1*12##")}
    rep_dim1 = {"message": OWNEvent.parse("*#1*11*1*100*0##"), "is_status_request": True}
    rep_dim14 = {"message": OWNEvent.parse("*#1*11*14*250##"), "is_status_request": True}
    ds.extend([f1, f2, c_move, c_prev_stop, c_other, rep_dim1, rep_dim14])

    # Same-dim status report drops only rep_dim1 while keeping rep_dim14
    dropped_rep = ds.drop_superseded(
        {"message": OWNEvent.parse("*#1*11*1*150*0##"), "is_status_request": True}
    )
    assert dropped_rep == [rep_dim1]
    assert rep_dim14 in ds

    # Command for (1, "11") drops f1 and rep_dim14 while keeping f2
    dropped_cmd = ds.drop_superseded({"message": OWNCommand.parse("*1*0*11##")})
    assert f1 in dropped_cmd and rep_dim14 in dropped_cmd
    assert f2 in ds

    # Cover stop for (2, "11") drops c_move while keeping c_prev_stop and c_other
    dropped_stop = ds.drop_superseded({"message": OWNCommand.parse("*2*0*11##")})
    assert dropped_stop == [c_move]
    assert c_prev_stop in ds and c_other in ds

    # FrameScheduler properties, guards, superseding wakeup, full queue putters, get/acquire cancellation
    sched = FrameScheduler(maxsize=1)
    assert sched.has_tier0_commands() is False
    assert sched.fade_qsize == 0
    assert sched.in_flight_status == 0

    sched.pause_status(0.0)
    sched.pause_status(0.5)
    sched.pause_status(1.0)  # cancels previous handle and replaces
    assert sched.status_paused is True
    sched.clear_status_pause()

    sched.guard_status_echo(0.0)
    assert sched.status_echo_guarded is False
    sched.guard_status_echo(0.5)
    sched.guard_status_echo(0.1)  # shorter guard ignored while handle active
    sched.guard_status_echo(1.0)  # longer guard cancels previous handle and replaces
    assert sched.status_echo_guarded is True
    sched.clear_status_echo_guard()
    assert sched.status_echo_guarded is False

    # Superseding the sole item in sched decrements _unfinished_tasks to 0 and wakes waiting getters
    fut_f1: asyncio.Future[float] = loop.create_future()
    sched.put_nowait(
        {"message": OWNCommand.parse("*#1*11*#1*120##"), "is_fade_step": True, "written": fut_f1}
    )
    with pytest.raises(asyncio.QueueFull, match="^$"):
        sched.put_nowait({"message": OWNCommand.parse("*1*1*99##")})

    # Add a dummy getter so _drop_superseded_and_cancel exercises _wakeup_all_getters
    dummy_getter: asyncio.Future[None] = loop.create_future()
    sched._getters.append(dummy_getter)
    sched.put_nowait({"message": OWNCommand.parse("*1*1*11##")})
    assert fut_f1.cancelled()
    assert dummy_getter.done()

    # Full queue put() prioritization (status putter behind command putters) + putter cancellation
    put_status = asyncio.create_task(
        sched.put({"message": OWNCommand.parse("*#1*21##"), "is_status_request": True})
    )
    await asyncio.sleep(0)
    put_cmd1 = asyncio.create_task(sched.put({"message": OWNCommand.parse("*1*1*22##")}))
    await asyncio.sleep(0)
    put_cmd2 = asyncio.create_task(sched.put({"message": OWNCommand.parse("*1*1*23##")}))
    await asyncio.sleep(0)

    put_cmd2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await put_cmd2

    # Drain initial item so put_cmd1 lands, then drain again so put_status lands
    _ = sched.get_nowait()
    sched.task_done()
    await asyncio.wait_for(put_cmd1, timeout=1.0)
    _ = sched.get_nowait()
    sched.task_done()
    await asyncio.wait_for(put_status, timeout=1.0)
    _ = sched.get_nowait()
    sched.task_done()

    # Putter wakes with RuntimeError when space is free -> wakes next putter
    sched2 = FrameScheduler(maxsize=1)
    sched2.put_nowait({"message": OWNCommand.parse("*1*1*11##")})
    p_err_task = asyncio.create_task(sched2.put({"message": OWNCommand.parse("*1*1*12##")}))
    p_next_task = asyncio.create_task(sched2.put({"message": OWNCommand.parse("*1*1*13##")}))
    await asyncio.sleep(0)
    _ = sched2._queue.popleft()
    sched2._unfinished_tasks -= 1
    sched2._putters[0].set_exception(RuntimeError("inject putter error"))
    with pytest.raises(RuntimeError, match="inject putter error"):
        await p_err_task
    await asyncio.wait_for(p_next_task, timeout=1.0)
    _ = sched2.get_nowait()
    sched2.task_done()

    # get() on empty queue: normal wakeup, exception wakeup with remaining item, and QueueShutDown
    sched3 = FrameScheduler()
    g1 = asyncio.create_task(sched3.get())
    g2 = asyncio.create_task(sched3.get())
    await asyncio.sleep(0)
    sched3._queue.append({"message": OWNCommand.parse("*1*1*11##")})
    sched3._unfinished_tasks += 1
    sched3._getters[0].set_exception(RuntimeError("inject getter error"))
    with pytest.raises(RuntimeError, match="inject getter error"):
        await g1
    got = await asyncio.wait_for(g2, timeout=1.0)
    assert str(got["message"]) == "*1*1*11##"
    sched3.task_done()

    # acquire_nowait: QueueEmpty + withdrawn _unlocked + complete_task(_unlocked) + task_done overflow
    with pytest.raises(asyncio.QueueEmpty, match="^$"):
        sched3.acquire_nowait()

    w_fut: asyncio.Future[float] = loop.create_future()
    sched3.put_nowait({"message": OWNCommand.parse("*1*1*11##"), "written": w_fut})
    # Park an acquire_next waiter blocked by held target (1, "11") so cancelling w_fut triggers _on_written_done
    sched3._in_flight_targets.add((1, "11"))
    acq_task = asyncio.create_task(sched3.acquire_next())
    await asyncio.sleep(0)
    w_fut.cancel()  # triggers _on_written_done -> wakes acq_task -> pops withdrawn item with _unlocked=True
    unlocked_item = await asyncio.wait_for(acq_task, timeout=1.0)
    sched3.complete_task(unlocked_item)
    sched3._in_flight_targets.clear()

    with pytest.raises(ValueError, match="called too many times"):
        sched3.task_done()

    # acquire_next exception handoff when another eligible item exists + QueueShutDown
    sched4 = FrameScheduler()
    sched4._in_flight_targets.add((1, "11"))
    sched4.put_nowait({"message": OWNCommand.parse("*1*1*11##")})
    a1 = asyncio.create_task(sched4.acquire_next())
    a2 = asyncio.create_task(sched4.acquire_next())
    await asyncio.sleep(0)
    sched4._in_flight_targets.clear()
    sched4._getters[0].set_exception(RuntimeError("acquire boom"))
    with pytest.raises(RuntimeError, match="acquire boom"):
        await a1
    got_a2 = await asyncio.wait_for(a2, timeout=1.0)
    sched4.complete_task(got_a2)

    # Shutdown wakes blocked putter/getter/acquire_next and rejects put_nowait
    sched5 = FrameScheduler(maxsize=1)
    f_drain: asyncio.Future[float] = loop.create_future()
    sched5.put_nowait({"message": OWNCommand.parse("*1*1*11##"), "written": f_drain})
    blocked_put = asyncio.create_task(sched5.put({"message": OWNCommand.parse("*1*1*12##")}))
    await asyncio.sleep(0)
    sched5.shutdown(immediate=True)
    assert f_drain.cancelled()
    with pytest.raises(asyncio.QueueShutDown, match="^$"):
        await blocked_put
    with pytest.raises(asyncio.QueueShutDown, match="^$"):
        sched5.put_nowait({"message": OWNCommand.parse("*1*1*13##")})
    with pytest.raises(asyncio.QueueShutDown, match="^$"):
        await sched5.get()
    with pytest.raises(asyncio.QueueShutDown, match="^$"):
        await sched5.acquire_next()


async def test_command_worker_pool_helpers_enqueue_races_and_echo_consumption_branches(
    hass: HomeAssistant,
) -> None:
    """Cover CommandWorkerPool helper methods, _enqueue auth-refusal races, and echo marker edge branches."""
    # _send_on_command_session helper
    mock_ser = MagicMock()
    mock_ser.send = AsyncMock(return_value=["ok"])
    assert (
        await _send_on_command_session(
            mock_ser, "*1*1*11##", is_status_request=True, timeout=1.5
        )
        == ["ok"]
    )

    gw = _make_mock_handler()
    gw.hass = hass
    pool = CommandWorkerPool(gw)

    # _cover_in_flight with non-FrameScheduler send_buffer
    orig_buf = pool.send_buffer
    pool.send_buffer = asyncio.Queue()
    assert pool._cover_in_flight == []
    pool.send_buffer = orig_buf

    # claim_in_flight_dimension_where: ZigBee early return & non-APL in-flight request return None
    gw.is_zigbee_address_family = True
    assert pool.claim_in_flight_dimension_where(1, 5) is None
    gw.is_zigbee_address_family = False

    pool._in_flight_messages.append(OWNMessage.parse("*#1*0*5##"))
    assert pool.claim_in_flight_dimension_where(1, 5) is None
    pool._in_flight_messages.clear()

    # send_fade_step, guard, is_cancel
    f_fade = await pool.send_fade_step(OWNCommand.parse("*#1*11*#1*150##"))  # type: ignore[arg-type]
    assert not f_fade.done()
    f_guarded = await pool.send(
        OWNCommand.parse("*1*0*11##"),  # type: ignore[arg-type]
        is_cancel=True,
        guard=lambda: True,
    )
    assert not f_guarded.done()

    # _on_auth_error and stop_after_auth_refusal cancelling live worker & rejecting subsequent _enqueue
    async def _forever_worker() -> None:
        await asyncio.Future()

    dummy_worker: asyncio.Task[None] = asyncio.create_task(_forever_worker())
    pool.sending_workers.append(dummy_worker)
    pool._on_auth_error(OWNAuthError("refused", reason="password_error"))
    pool._auth_refused_reason = None
    pool.stop_after_auth_refusal()
    await asyncio.sleep(0)
    assert dummy_worker.cancelled()

    f_after_refusal = await pool.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]
    assert f_after_refusal.cancelled()
    assert getattr(f_after_refusal, "_not_written", False) is True

    # _enqueue: put() raises when _refused_meanwhile() is False vs True, and _refused_meanwhile() post-put
    pool2 = CommandWorkerPool(gw)
    with patch.object(pool2.send_buffer, "put", side_effect=RuntimeError("queue error")):
        with pytest.raises(RuntimeError, match="queue error"):
            await pool2.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]

    async def _put_then_refuse_raise(_env: Any) -> None:
        pool2._auth_refused = True
        raise RuntimeError("shutdown during auth refusal")

    with patch.object(pool2.send_buffer, "put", side_effect=_put_then_refuse_raise):
        fut_r1 = await pool2.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]
    assert fut_r1.cancelled() and getattr(fut_r1, "_not_written", False) is True

    pool2._auth_refused = False
    orig_put = pool2.send_buffer.put

    async def _put_then_refuse_ok(env: Any) -> None:
        await orig_put(env)
        pool2._auth_refused = True

    with patch.object(pool2.send_buffer, "put", side_effect=_put_then_refuse_ok):
        fut_r2 = await pool2.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]
    assert fut_r2.cancelled() and getattr(fut_r2, "_not_written", False) is True

    # _is_exposed_target True & False, _dispatch_collected_message ZigBee/dispatcher/watchdog
    pool3 = CommandWorkerPool(gw)
    gw.config_entry = MagicMock()
    with patch("custom_components.myhome.gateway_sessions.is_exposed_on_bus", return_value=True):
        assert pool3._is_exposed_target({"message": OWNCommand.parse("*1*1*11##")}) is True
    assert pool3._is_exposed_target({"message": OWNMessage.parse("*#13**22##")}) is False

    gw.is_zigbee_address_family = True
    gw.zigbee_inventory = MagicMock()
    gw._event_dispatcher = MagicMock(spec=GatewayEventDispatcher)
    gw._event_dispatcher.note_central_unit.return_value = (True, False)
    watchdog = MagicMock()
    with (
        patch(
            "custom_components.myhome.gateway_sessions.zigbee_frame_proves_reachability",
            return_value="1234501#9",
        ),
        patch(
            "custom_components.myhome.gateway_sessions.echo_watchdog_of",
            return_value=watchdog,
        ),
    ):
        zb_msg = OWNEvent.parse("*1*1*1234501#9##")
        assert zb_msg is not None
        pool3._dispatch_collected_message(zb_msg, MagicMock(), is_status_request=True)
    gw.zigbee_inventory.mark_reachable.assert_called_once()
    gw._event_dispatcher.tell_central_unit.assert_called_once()
    watchdog.status_seen.assert_called_once()
    gw.is_zigbee_address_family = False

    # Echo marker edge cases: _terminate_sender early return, status_paused coexistence,
    # non-matching claim, expired marker pruning, invalid/non-broadcast frames, and close() QueueFull
    pool3._terminate_sender = True
    echo_5 = OWNEvent.parse("*#1*0*5*3##")
    assert echo_5 is not None
    pool3._record_pending_command_echo(echo_5)
    assert len(pool3._pending_command_echoes) == 0
    pool3._terminate_sender = False

    assert pool3.consume_pending_command_echo(echo_5) is False

    # Expired marker evicted cleanly inside consume_pending_command_echo
    pool3._pending_command_echoes.append((0.0, 1, 5, None, "*#1*0*5*3##"))
    assert pool3.consume_pending_command_echo(echo_5) is False

    # Active marker: test non-matching frames, bad interface, non-matching claim, and consumption while status_paused
    echo_f422 = OWNEvent.parse("*#1*00#4#02*6*253##")
    assert echo_f422 is not None
    pool3._record_pending_command_echo(echo_f422)
    assert pool3._consume_pending_command_echo_claim(1, 5, None, now=0.0) is False
    assert pool3.consume_pending_command_echo(OWNMessage.parse("*#1*1015*6##")) is False  # request
    assert pool3.consume_pending_command_echo(OWNEvent.parse("*#1*1015*6*253##")) is False  # non-broadcast
    bad_if_msg = OWNEvent.parse("*#1*00#4#02*6*253##")
    assert bad_if_msg is not None
    bad_if_msg._where_param = ["4", "99"]
    bad_if_msg._interface = "99"
    assert pool3.consume_pending_command_echo(bad_if_msg) is False
    assert pool3.consume_pending_command_echo(OWNEvent.parse("*#1*00#4#02*6*999##")) is False  # different raw

    assert isinstance(pool3.send_buffer, FrameScheduler)
    pool3.send_buffer.pause_status(5.0)
    assert pool3.consume_pending_command_echo(echo_f422) is True
    assert pool3.send_buffer.status_echo_guarded is False
    assert pool3.send_buffer.status_paused is True  # 5.0 s desync pause preserved!

    # _on_pending_command_echo_consumed early return when non-empty
    pool3._pending_command_echoes.append((1e18, 1, 5, None, "*#1*0*5*3##"))
    pool3._on_pending_command_echo_consumed()

    # _pause_status_after_desync: ZigBee skip, terminated skip, and active backoff
    gw.is_zigbee_address_family = True
    pool3._pause_status_after_desync()
    gw.is_zigbee_address_family = False
    pool3._terminate_sender = True
    pool3._pause_status_after_desync()
    pool3._terminate_sender = False
    pool3.send_buffer.clear_status_pause()
    pool3._pause_status_after_desync()
    assert pool3.send_buffer.status_paused is True
    pool3.send_buffer.clear_status_pause()

    # close() suppressing QueueFull when putting None sentinel
    pool3.send_buffer = FrameScheduler(maxsize=1)
    with patch.object(pool3.send_buffer, "put_nowait", side_effect=asyncio.QueueFull):
        pool3.close()


async def test_sending_loop_lifecycle_guards_reconnects_traces_desync_and_serial_branches(
    hass: HomeAssistant,
) -> None:
    """Exercise all remaining sending_loop branches (event wait, serial, reconnect, guards, traces, desync, locks)."""
    # 1. Event-ready timeout warning + terminate before ready
    gw1 = _make_mock_handler()
    gw1.hass = hass
    ready1 = asyncio.Event()
    pool1 = CommandWorkerPool(gw1, event_session_ready=ready1)

    orig_timeout = asyncio.timeout
    calls = [0]

    def _fast_timeout(_delay: float | None) -> Any:
        calls[0] += 1
        if calls[0] == 1:
            return orig_timeout(0.0)
        pool1._terminate_sender = True
        ready1.set()
        return orig_timeout(1.0)

    with patch("custom_components.myhome.gateway_sessions.asyncio.timeout", side_effect=_fast_timeout):
        await pool1.sending_loop(0)

    # 2. Initial connect CancelledError, initial connect Exception + _connect_refused, and default _PooledCommandSession
    gw2 = _make_mock_handler()
    gw2.hass = hass
    ready2 = asyncio.Event()
    ready2.set()
    pool2 = CommandWorkerPool(gw2, event_session_ready=ready2)
    with patch.object(
        _PooledCommandSession, "connect", new=AsyncMock(side_effect=asyncio.CancelledError)
    ):
        with pytest.raises(asyncio.CancelledError):
            await pool2.sending_loop(0)

    sess_refused = MagicMock()
    sess_refused.connect = AsyncMock(
        return_value={"Success": False, "Message": "password_error"}
    )
    sess_refused.close = AsyncMock()
    with patch("custom_components.myhome.gateway.OWNCommandSession", return_value=sess_refused):
        await pool2.sending_loop(0)
    gw2._on_auth_refused.assert_called_with("password_error", "command")

    # 3. Serial transport sending_loop with per-task timeout + serial collected dispatch + plain Queue + queue delay
    gw_ser = _make_mock_handler()
    gw_ser.hass = hass
    gw_ser.is_serial_transport = True
    gw_ser.command_session_idle_timeout = None
    gw_ser.gateway.profile.command_queue_delay = 0.05
    ser_cmd_sess = MagicMock()
    ser_cmd_sess.connect = AsyncMock(side_effect=RuntimeError("initial serial connect boom"))
    ser_cmd_sess.is_session_open = True
    ser_cmd_sess.send = AsyncMock(return_value=[OWNEvent.parse("*1*1*11##")])
    ser_cmd_sess.close = AsyncMock()
    gw_ser.serial_runtime = SimpleNamespace(
        create_command_session=MagicMock(return_value=ser_cmd_sess)
    )
    ready_ser = asyncio.Event()
    ready_ser.set()
    pool_ser = CommandWorkerPool(gw_ser, event_session_ready=ready_ser)
    pool_ser.send_buffer = asyncio.Queue()

    fut_ser: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    await pool_ser.send_buffer.put(
        {
            "message": OWNCommand.parse("*#1*11##"),
            "is_status_request": True,
            "timeout": 1.25,
            "written": fut_ser,
        }
    )
    await pool_ser.send_buffer.put(None)
    with patch("custom_components.myhome.gateway_sessions.asyncio.sleep", new=AsyncMock()):
        await pool_ser.sending_loop(0)
    assert fut_ser.done() and not fut_ser.cancelled()
    ser_cmd_sess.send.assert_awaited_once()

    # 4. Comprehensive TCP sending_loop: idle close, withdrawn, crash frame, pre_check/guard,
    #    session reopen branches, trace recorder outcomes, FIFO bleed, timeouts, busy_nack,
    #    WHO 2 / WHO 1 WHERE=0 polls, WHO 4 Dim 13, ZigBee inv, echo watchdog, standby locks,
    #    #0#N duplicate poll listener, and send exceptions.
    gw = _make_mock_handler()
    gw.hass = hass
    gw.is_standby = True
    pri_gw = _make_mock_handler("00:03:50:11:58:00")
    pri_gw._get_standby_gateway = MagicMock(return_value=gw)
    gw._get_primary_gateway = MagicMock(return_value=pri_gw)

    recorder = MagicMock()
    echo_watchdog = MagicMock()
    pri_locks = MagicMock()
    zb_inv = MagicMock()
    zb_inv.snapshot_rx_seq.return_value = 7

    ready = asyncio.Event()
    ready.set()
    pool = CommandWorkerPool(gw, event_session_ready=ready)

    sess = MagicMock()
    open_state = [True]
    writer_obj = [object()]
    sess.close = AsyncMock(side_effect=lambda: open_state.__setitem__(0, False))
    sess.last_error = None

    @property
    def _dyn_writer(_self: Any) -> Any:
        return writer_obj[0]

    type(sess)._stream_writer = _dyn_writer

    connect_outcomes: list[Any] = [
        {"Success": True},  # initial connect
        {"Success": False, "Message": "transient"},  # reopen 1: stays closed -> not sent warning
        {"Success": True},  # reopen 2: succeeds, but written was withdrawn during connect
        {"Success": True},  # reopen 3: normal reopen for remaining tasks
    ]

    w_during_connect: asyncio.Future[float] = asyncio.get_running_loop().create_future()

    async def _connect_seq() -> Any:
        res = connect_outcomes.pop(0)
        if res.get("Success"):
            open_state[0] = True
            if not w_during_connect.done() and len(connect_outcomes) == 1:
                w_during_connect.cancel()
        return res

    sess.connect = AsyncMock(side_effect=_connect_seq)

    cu_notified: list[Any] = []

    def _cu_cb(msg: Any) -> None:
        cu_notified.append(msg)

    topology = SimpleNamespace(poll_listeners={"*#4*#0#1##": weakref.ref(_cu_cb)})

    class _CustomNackError(Exception):
        pass

    _CustomNackError.__name__ = "OWNNackError"

    async def _send_router(message: Any, is_status_request: bool = False) -> Any:
        raw = str(message)
        sess.last_error = None
        if raw == "*#2*11##":
            # Swap stream writer mid-send to cover lines 2656-2657
            writer_obj[0] = object()
            return True
        if raw == "*#1*0##":
            return True
        if raw == "*#4*1*13##":
            return True
        if raw == "*#4*2##":
            # Foreign zone 5 reply -> FIFO bleed!
            sess.last_error = None
            return [OWNEvent.parse("*#4*5*0*0210##")]
        if raw == "*#1*31##":
            sess.last_error = OWNProtocolError("timeout", reason="command_timeout")
            return None
        if raw == "*1*1*31##":
            sess.last_error = OWNProtocolError("timeout", reason="command_timeout")
            return None
        if raw == "*1*1*32##":
            sess.last_error = OWNNackError("busy", frame=raw, busy=True)
            return None
        if raw == "*1*1*33##":
            err_nack = _CustomNackError("raw nack")
            setattr(err_nack, "reason", None)
            setattr(err_nack, "responses", [])
            sess.last_error = err_nack
            return None
        if raw == "*1*1*34##":
            sess.last_error = RuntimeError("no reason error")
            return None
        if raw == "*1*1*35##":
            open_state[0] = False
            raise RuntimeError("socket exploded mid-send")
        if raw == "*#4*#0#1##":
            ev_cu = OWNEvent.parse("*4*110*#0#1##")
            assert ev_cu is not None
            gw.bus_monitor.record_frame(direction="rx", raw=str(ev_cu), parsed=ev_cu)
            return [ev_cu]
        if raw == "*1*1*1234501#9##":
            return [OWNEvent.parse("*1*1*1234501#9##")]
        return [OWNEvent.parse("*1*1*11##")]

    sess.send = AsyncMock(side_effect=_send_router)

    def _echo_lookup(target_gw: Any) -> Any:
        return echo_watchdog

    def _locks_lookup(target_gw: Any) -> Any:
        return pri_locks if target_gw is pri_gw else None

    orig_wait_for = asyncio.wait_for
    idle_triggered = [False]

    async def _fast_idle_wait_for(coro: Any, timeout: float | None) -> Any:
        if not idle_triggered[0] and timeout == 15.0 and pool.send_buffer.empty():
            idle_triggered[0] = True
            coro.close()
            raise TimeoutError
        return await orig_wait_for(coro, timeout=timeout)

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=sess),
        patch("custom_components.myhome.gateway._session_is_open", side_effect=lambda _s: open_state[0]),
        patch("custom_components.myhome.gateway.four_zone_topology", return_value=topology),
        patch("custom_components.myhome.gateway.who4_session", return_value=1),
        patch("custom_components.myhome.gateway_sessions.trace_recorder_of", return_value=recorder),
        patch("custom_components.myhome.gateway_sessions.echo_watchdog_of", side_effect=_echo_lookup),
        patch("custom_components.myhome.gateway_sessions.actuator_locks_of", side_effect=_locks_lookup),
        patch("custom_components.myhome.gateway_sessions.asyncio.wait_for", side_effect=_fast_idle_wait_for),
    ):
        w_task = asyncio.create_task(pool.sending_loop(0))
        # Let idle timeout fire once and close the session!
        while not idle_triggered[0] or open_state[0]:
            await asyncio.sleep(0)

        loop = asyncio.get_running_loop()

        # a) Reopen 1 fails (session stays closed) -> cancelled not_written
        f_unavail = await pool.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]
        await orig_wait_for(pool.send_buffer.join(), timeout=2.0)
        assert f_unavail.cancelled() and getattr(f_unavail, "_not_written", False) is True

        # b) Reopen 2 succeeds, but w_during_connect cancelled inside connect() -> skipped!
        assert isinstance(pool.send_buffer, FrameScheduler)
        pool.send_buffer.put_nowait(
            {
                "message": OWNCommand.parse("*1*1*12##"),
                "is_status_request": False,
                "written": w_during_connect,
            }
        )
        await orig_wait_for(pool.send_buffer.join(), timeout=2.0)

        # c) Reopen 3 succeeds and sends normal command (triggers echo_watchdog + standby pri_locks)
        open_state[0] = False
        f_ok = await pool.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]
        await orig_wait_for(pool.send_buffer.join(), timeout=2.0)
        assert f_ok.done() and not f_ok.cancelled()

        # d) Withdrawn before dequeue, crash frame blocked, pre_check False, and lock-time session/withdrawn/guard checks
        f_pre_withdrawn: asyncio.Future[float] = loop.create_future()
        f_pre_withdrawn.cancel()
        pool.send_buffer.put_nowait(
            {
                "message": OWNCommand.parse("*1*1*13##"),
                "is_status_request": False,
                "written": f_pre_withdrawn,
            }
        )

        # Crash frame blocked by evaluate_frame_safety
        f_crash: asyncio.Future[float] = loop.create_future()
        with patch(
            "custom_components.myhome.gateway_sessions.evaluate_frame_safety",
            return_value=SimpleNamespace(
                blocked=True,
                severity="crash",
                target_model="MH202",
                rule_id="test_crash",
                reason="simulated crash frame",
            ),
        ):
            pool.send_buffer.put_nowait(
                {
                    "message": OWNCommand.parse("*1*1*14##"),
                    "is_status_request": False,
                    "written": f_crash,
                }
            )
            await orig_wait_for(pool.send_buffer.join(), timeout=2.0)
        assert f_crash.cancelled()

        # pre_check returns False vs pre_check True + committing guard() returns False
        f_pre_false = await pool.send(
            OWNCommand.parse("*1*1*15##"),  # type: ignore[arg-type]
            guard=SimpleNamespace(pre_check=lambda: False, __call__=lambda: True),  # type: ignore[arg-type]
        )
        await orig_wait_for(pool.send_buffer.join(), timeout=2.0)
        assert f_pre_false.cancelled()

        class _CommitFalseGuard:
            def pre_check(self) -> bool:
                return True

            def __call__(self) -> bool:
                return False

        f_guard_false = await pool.send(
            OWNCommand.parse("*1*1*16##"),  # type: ignore[arg-type]
            guard=_CommitFalseGuard(),
        )
        await orig_wait_for(pool.send_buffer.join(), timeout=2.0)
        assert f_guard_false.cancelled()

        # Inside command_lock: session drops while waiting for command_lock, and written cancelled while waiting
        lock1 = asyncio.Lock()
        await lock1.acquire()
        f_lock_closed: asyncio.Future[float] = loop.create_future()
        pool.send_buffer.put_nowait(
            {
                "message": OWNCommand.parse("*1*1*17##"),
                "is_status_request": False,
                "command_lock": lock1,
                "written": f_lock_closed,
            }
        )
        await asyncio.sleep(0)
        open_state[0] = False
        lock1.release()
        await orig_wait_for(pool.send_buffer.join(), timeout=2.0)
        assert f_lock_closed.cancelled()
        open_state[0] = True
        connect_outcomes.append({"Success": True})

        lock2 = asyncio.Lock()
        await lock2.acquire()
        f_lock_cancel: asyncio.Future[float] = loop.create_future()
        pool.send_buffer.put_nowait(
            {
                "message": OWNCommand.parse("*1*1*18##"),
                "is_status_request": False,
                "command_lock": lock2,
                "written": f_lock_cancel,
            }
        )
        await asyncio.sleep(0)
        f_lock_cancel.cancel()
        lock2.release()
        await orig_wait_for(pool.send_buffer.join(), timeout=2.0)

        # e) Polls, op_epoch + zigbee_owned_dim66, WHO 4 Dim 13, #0#1 duplicate listener,
        #    FIFO desync, status/command timeouts, busy_nack, custom OWNNackError, generic error, and send exception
        for frame_str, is_stat, extra in (
            ("*#2*11##", True, {}),
            ("*#1*0##", True, {}),
            ("*#4*1*13##", True, {}),
            ("*#4*#0#1##", True, {"op_epoch": 3, "zigbee_owned_dim66": True}),
            ("*#4*2##", True, {}),
            ("*#1*31##", True, {}),
            ("*1*1*31##", False, {}),
            ("*1*1*32##", False, {}),
            ("*1*1*33##", False, {}),
            ("*1*1*34##", False, {}),
            ("*1*1*35##", False, {}),
        ):
            pool.send_buffer.clear_status_pause()
            if not open_state[0]:
                connect_outcomes.append({"Success": True})
            pool.send_buffer.put_nowait(
                {
                    "message": OWNCommand.parse(frame_str),
                    "is_status_request": is_stat,
                    "written": loop.create_future(),
                    **extra,
                }
            )
            await orig_wait_for(pool.send_buffer.join(), timeout=2.0)

        # ZigBee unicast command tracking in sending_loop
        gw.is_zigbee_address_family = True
        gw.zigbee_inventory = zb_inv
        connect_outcomes.append({"Success": True})
        f_zb = await pool.send(OWNCommand.parse("*1*1*1234501#9##"))  # type: ignore[arg-type]
        await orig_wait_for(pool.send_buffer.join(), timeout=2.0)
        assert f_zb.done()
        zb_inv.note_unicast_command_sent.assert_called_once()
        gw.is_zigbee_address_family = False

        assert len(cu_notified) == 1
        assert getattr(cu_notified[0], "_status_request_duplicate", False) is True
        assert getattr(cu_notified[0], "_op_epoch", None) == 3
        assert getattr(cu_notified[0], "_zigbee_owned_dim66", False) is True
        assert getattr(cu_notified[0], "_who4_read_session", None) == 1

        pool.close()
        await orig_wait_for(w_task, timeout=2.0)

    echo_watchdog.cancel_all.assert_called()
    pri_locks.observe.assert_called()

    # 5. Reopen _connect_refused, _terminated_meanwhile under command_lock, OWNAuthError during send(),
    #    and CancelledError during send() (with trace_recorder active!)
    for mode_case in ("reopen_refused", "term_under_lock", "send_auth_err", "send_cancelled"):
        gw_c = _make_mock_handler()
        gw_c.hass = hass
        ready_c = asyncio.Event()
        ready_c.set()
        pool_c = CommandWorkerPool(gw_c, event_session_ready=ready_c)
        sess_c = MagicMock()
        is_open_c = [True]
        sess_c.close = AsyncMock()
        sess_c.last_error = None

        if mode_case == "reopen_refused":
            sess_c.connect = AsyncMock(
                side_effect=[
                    {"Success": True},
                    {"Success": False, "Message": "connection_refused"},
                ]
            )
        else:
            sess_c.connect = AsyncMock(return_value={"Success": True})

        send_started = asyncio.Event()

        async def _send_case(
            message: Any,
            is_status_request: bool = False,
            _mode: str = mode_case,
            _sess: Any = sess_c,
        ) -> Any:
            if _mode == "send_auth_err":
                _sess.last_error = OWNAuthError("pw expired", reason="password_error")
                return None
            if _mode == "send_cancelled":
                send_started.set()
                await asyncio.Future()
            return True

        sess_c.send = AsyncMock(side_effect=_send_case)

        with (
            patch("custom_components.myhome.gateway.OWNCommandSession", return_value=sess_c),
            patch(
                "custom_components.myhome.gateway._session_is_open",
                side_effect=lambda _s, _st=is_open_c: _st[0],
            ),
            patch(
                "custom_components.myhome.gateway_sessions.trace_recorder_of",
                return_value=recorder,
            ),
        ):
            wt = asyncio.create_task(pool_c.sending_loop(0))
            await asyncio.sleep(0)
            assert isinstance(pool_c.send_buffer, FrameScheduler)

            if mode_case == "reopen_refused":
                is_open_c[0] = False
                f_c = await pool_c.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]
                await asyncio.wait_for(wt, timeout=2.0)
                assert f_c.cancelled()
            elif mode_case == "term_under_lock":
                lk = asyncio.Lock()
                await lk.acquire()
                f_c = asyncio.get_running_loop().create_future()
                pool_c.send_buffer.put_nowait(
                    {
                        "message": OWNCommand.parse("*1*1*11##"),
                        "is_status_request": False,
                        "command_lock": lk,
                        "written": f_c,
                    }
                )
                await asyncio.sleep(0)
                pool_c._terminate_sender = True
                lk.release()
                await asyncio.wait_for(wt, timeout=2.0)
                assert f_c.cancelled()
            elif mode_case == "send_auth_err":
                f_c = await pool_c.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]
                await asyncio.wait_for(wt, timeout=2.0)
                assert f_c.cancelled()
                gw_c._on_auth_refused.assert_called_with("password_error", "command")
            else:
                f_c = await pool_c.send(OWNCommand.parse("*1*1*11##"))  # type: ignore[arg-type]
                await send_started.wait()
                wt.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await wt
                assert f_c.cancelled()


async def test_multiple_distinct_anonymous_who1_replies_dispatch_only_first(
    hass: HomeAssistant,
) -> None:
    """Only the first anonymous WHO 1 DIM 5/6/7 reply in one collected batch is dispatched (#1158)."""
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    gw = _make_mock_handler("00:03:50:11:58:a1")
    gw.hass = hass
    gw.bus_monitor = BusMonitor()
    ready = asyncio.Event()
    ready.set()
    pool = CommandWorkerPool(gw, event_session_ready=ready)
    gw._command_pool = pool

    dispatched: list[str] = []
    unsub = async_dispatcher_connect(
        hass,
        f"myhome_message_{gw.mac}",
        lambda msg: dispatched.append(str(msg)),
    )

    sess = MagicMock()
    sess.connect = AsyncMock(return_value={"Success": True})
    sess.close = AsyncMock()
    sess.last_error = None
    sess.send = AsyncMock(
        return_value=[
            OWNEvent.parse("*#1*0*6*253##"),
            OWNEvent.parse("*#1*0*6*500##"),
        ]
    )

    try:
        with (
            patch("custom_components.myhome.gateway.OWNCommandSession", return_value=sess),
            patch("custom_components.myhome.gateway._session_is_open", return_value=True),
        ):
            worker = asyncio.create_task(pool.sending_loop(0))
            try:
                await pool.send_status_request(OWNCommand.parse("*#1*1015*6##"))  # type: ignore[arg-type]
                await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
                await hass.async_block_till_done()
                assert dispatched == ["*#1*0*6*253##"]
                assert len(pool._pending_command_echoes) == 1
                assert pool._pending_command_echoes[0][4] == "*#1*0*6*253##"
            finally:
                pool.close()
                await asyncio.wait_for(worker, timeout=2.0)
    finally:
        unsub()


@pytest.mark.asyncio
async def test_attributed_anonymous_event_reply_rewords_command_session_nack_debug_log(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reword OWNd's generic status-NACK debug line when an anonymous event reply was attributed (#1158)."""
    gw = _make_mock_handler("00:03:50:11:58:b2")
    gw.hass = hass
    gw.bus_monitor = BusMonitor()
    ready = asyncio.Event()
    ready.set()
    pool = CommandWorkerPool(gw, event_session_ready=ready)
    gw._command_pool = pool

    # Direct unit test of _CommandSessionLogger delegation and non-matching passthrough
    backing_logger = MagicMock()
    proxy_logger = _CommandSessionLogger(backing_logger, pool)
    proxy_logger.warning("forwarded %s", "warn")
    backing_logger.warning.assert_called_once_with("forwarded %s", "warn")
    proxy_logger.debug("unrelated debug %s", "x")
    backing_logger.debug.assert_called_once_with("unrelated debug %s", "x")

    # End-to-end test using a real OWNCommandSession (from OWNd) inside sending_loop
    def _make_fake_writer() -> MagicMock:
        writer = MagicMock()
        writer.is_closing.return_value = False
        writer.write = MagicMock()
        writer.drain = AsyncMock()
        writer.close = MagicMock()
        writer.wait_closed = AsyncMock()
        return writer

    sent_frames: list[str] = []
    stray_on_next_dim5 = [False]

    async def _fake_read_command_response(self_sess: Any, *, timeout: float | None = None) -> tuple[Any, list[Any]]:
        raw_written = self_sess._stream_writer.write.call_args[0][0].decode()
        sent_frames.append(raw_written)
        if raw_written == "*#1*1015*5##":
            # HS4659 answers *#1*0*5*3## on the event session ~150 ms after TX,
            # attributed to 1015 BEFORE MyHomeServer1 NACKs the command session at ~2 s.
            claimed = pool.claim_in_flight_dimension_where(1, 5, interface=None)
            assert claimed == "1015"
            if stray_on_next_dim5[0]:
                stray_on_next_dim5[0] = False
                return OWNMessage.parse("*#*0##"), [OWNEvent.parse("*1*34*1015##")]
        elif raw_written == "*#1*1015*7##":
            claimed = pool.claim_in_flight_dimension_where(1, 7, interface=None)
            assert claimed == "1015"
        elif raw_written == "*#1*1015*6##":
            claimed = pool.claim_in_flight_dimension_where(1, 6, interface=None)
            assert claimed == "1015"
        # All requests end with command-session NACK (0 collected responses)
        return OWNMessage.parse("*#*0##"), []

    async def _fake_connect(self_sess: Any, *, raise_on_error: bool = False) -> dict[str, Any]:
        self_sess._stream_reader = MagicMock()
        self_sess._stream_writer = _make_fake_writer()
        self_sess._connected = True
        return {"Success": True}

    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.myhome"),
        patch.object(_PooledCommandSession, "connect", new=_fake_connect),
        patch.object(
            OWNCommandSession,
            "_read_command_response",
            new=_fake_read_command_response,
        ),
    ):
        worker = asyncio.create_task(pool.sending_loop(0))
        try:
            # 1. Attributed HS4659 DIM 5, DIM 7, and DIM 6 queries -> clarified DEBUG message
            for frame in ("*#1*1015*5##", "*#1*1015*7##", "*#1*1015*6##"):
                caplog.clear()
                fut = await pool.send_status_request(OWNCommand.parse(frame))  # type: ignore[arg-type]
                await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
                assert fut.cancelled()
                assert getattr(fut, "_gateway_nack", False) is True
                assert (
                    f"Status request {frame} ended with expected command-session NACK after "
                    "anonymous event-session reply was attributed to 1015."
                ) in caplog.text
                assert f"Gateway rejected status request {frame}" not in caplog.text
                assert "Subsystem or device may not be present" not in caplog.text
                assert pool._claimed_in_flight_wheres == {}

            # 1b. Attributed DIM 5 query where a stray bus frame leaked into collected before NACK
            caplog.clear()
            stray_on_next_dim5[0] = True
            fut_stray = await pool.send_status_request(OWNCommand.parse("*#1*1015*5##"))  # type: ignore[arg-type]
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            assert fut_stray.cancelled()
            assert (
                "Status request *#1*1015*5## ended with expected command-session NACK "
                "(1 response(s)) after anonymous event-session reply was attributed to 1015."
            ) in caplog.text
            assert "Subsystem or device may not be present" not in caplog.text
            assert pool._claimed_in_flight_wheres == {}

            # 2. Truly silent / absent WHO=1 address -> verbatim OWNd NACK debug line preserved
            caplog.clear()
            fut_absent = await pool.send_status_request(OWNCommand.parse("*#1*1016*5##"))  # type: ignore[arg-type]
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            assert fut_absent.cancelled()
            assert (
                "Gateway rejected status request *#1*1016*5## (NACK, 0 response(s)). "
                "Subsystem or device may not be present."
            ) in caplog.text
            assert pool._claimed_in_flight_wheres == {}

            # 3. Non-WHO=1 status request NACK -> verbatim OWNd NACK debug line preserved
            caplog.clear()
            fut_who4 = await pool.send_status_request(OWNCommand.parse("*#4*2*20##"))  # type: ignore[arg-type]
            await asyncio.wait_for(pool.send_buffer.join(), timeout=2.0)
            assert fut_who4.cancelled()
            assert (
                "Gateway rejected status request *#4*2*20## (NACK, 0 response(s)). "
                "Subsystem or device may not be present."
            ) in caplog.text
            assert pool._claimed_in_flight_wheres == {}
        finally:
            pool.close()
            await asyncio.wait_for(worker, timeout=2.0)

    assert sent_frames == [
        "*#1*1015*5##",
        "*#1*1015*7##",
        "*#1*1015*6##",
        "*#1*1015*5##",
        "*#1*1016*5##",
        "*#4*2*20##",
    ]
