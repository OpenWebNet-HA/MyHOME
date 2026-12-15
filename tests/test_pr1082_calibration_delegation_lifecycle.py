"""Regression tests for PR #1082 Pillar 3 calibration delegation, lifecycle, cutoffs, and stop service.

Covers H7 (delegation/failover in async_queue_calibration), H8 (CalibrationReservation &
close_limit cleanup across entry unload/remove), H9 (side-effect-free pre_check before
connect() and single committing guard() after lock/cancel/open checks), M9 (M=1 120 s+
actuator cutoffs in automatic/guided calibration), and M12 (myhome.stop_cover_calibration
closing active panel sessions across primary and shared-bus follower MACs).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_MAC,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
)
from OWNd.message import OWNAutomationCommand, OWNCommand
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import (
    CONF_BUS_TOPOLOGY,
    CONF_DEVICE_TYPE,
    CONF_FIRMWARE,
    CONF_GATEWAY_ROLE,
    CONF_MANUFACTURER,
    CONF_MANUFACTURER_URL,
    CONF_PRIMARY_GATEWAY,
    CONF_SSDP_LOCATION,
    CONF_SSDP_ST,
    CONF_UDN,
    DOMAIN,
    ROLE_SECONDARY,
    TOPOLOGY_SHARED,
)
from custom_components.myhome.cover_calibration import (
    START_SECONDS,
    async_stop_cover_calibration,
    begin,
)
from custom_components.myhome.cover_profiles import DATA_KEY, get_store, remove_entry, unload_entry
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.gateway import MyHOMEGatewayHandler
from tests.test_cover_profiles import plant as plant_fixture
from tests.test_panel_cover_calibration import act, bus
from tests.test_panel_cover_calibration import calibration as calibration_fixture

plant = plant_fixture
calibration = calibration_fixture


def _make_gateway_handler(hass, mac: str, host: str = "192.168.1.10") -> MyHOMEGatewayHandler:
    """Create a real MyHOMEGatewayHandler for command-pool and delegation tests."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: host,
            CONF_PORT: 20000,
            CONF_PASSWORD: "12345",
            CONF_SSDP_LOCATION: "",
            CONF_SSDP_ST: "",
            CONF_DEVICE_TYPE: "Gateway",
            CONF_FRIENDLY_NAME: "GW",
            CONF_MANUFACTURER: "Bticino",
            CONF_MANUFACTURER_URL: "",
            CONF_NAME: "F454",
            CONF_FIRMWARE: "2.0.51",
            CONF_MAC: mac,
            CONF_UDN: f"uuid:{mac}",
        },
    )
    entry.add_to_hass(hass)
    handler = MyHOMEGatewayHandler(hass, entry)
    handler._event_session_ready.set()
    handler._available = True
    handler.is_connected = True
    return handler


# ---------------------------------------------------------------------------
# H7: async_queue_calibration() delegation & warm-standby failover
# ---------------------------------------------------------------------------


async def test_async_queue_calibration_routes_to_delegated_who2_secondary(hass) -> None:
    """Calibration moves and emergency Stops follow WHO 2 shared-bus delegation (H7)."""
    primary = _make_gateway_handler(hass, "00:03:50:11:11:01", "192.168.1.10")
    secondary = _make_gateway_handler(hass, "00:03:50:11:11:02", "192.168.1.11")
    lock = asyncio.Lock()
    move = OWNAutomationCommand.raise_shutter("11")
    stop = OWNAutomationCommand.stop_shutter("11")

    with patch.object(primary, "_delegated_target", return_value=secondary):
        move_fut = primary.async_queue_calibration(move, lambda: True, lock)
        assert primary.send_buffer.empty()
        queued_move = secondary.send_buffer.get_nowait()
        assert queued_move["message"] is move
        assert queued_move["written"] is move_fut

        stop_fut = primary.async_queue_calibration(stop, lambda: True, lock)
        assert primary.send_buffer.empty()
        queued_stop = secondary.send_buffer.get_nowait()
        assert queued_stop["message"] is stop
        assert queued_stop["written"] is stop_fut

    assert isinstance(move_fut, asyncio.Future)
    assert isinstance(stop_fut, asyncio.Future)
    assert getattr(move, "_myhome_handed_to", None) is secondary
    assert getattr(stop, "_myhome_handed_to", None) is secondary


async def test_async_queue_calibration_routes_to_warm_standby_on_failover(hass) -> None:
    """Calibration moves and emergency Stops follow warm-standby failover when primary is down (H7)."""
    primary = _make_gateway_handler(hass, "00:03:50:11:12:01", "192.168.1.20")
    standby = _make_gateway_handler(hass, "00:03:50:11:12:02", "192.168.1.21")
    lock = asyncio.Lock()
    stop = OWNAutomationCommand.stop_shutter("11")

    with (
        patch.object(primary, "_delegated_target", return_value=None),
        patch.object(primary, "_failover_target", return_value=standby),
    ):
        stop_fut = primary.async_queue_calibration(stop, lambda: True, lock)

    assert getattr(stop, "_myhome_handed_to", None) is standby
    assert primary.send_buffer.empty()
    queued = standby.send_buffer.get_nowait()
    assert queued["message"] is stop
    assert queued["written"] is stop_fut


# ---------------------------------------------------------------------------
# H9: guard() pre_check vs post-connect commit & non-blocking connect()
# ---------------------------------------------------------------------------


async def test_calibration_pre_check_false_skips_connect_and_never_arms(hass, plant) -> None:
    """An already-invalidated move fails pre_check before opening a closed command session (H9)."""
    gw = _make_gateway_handler(hass, plant.entries[0].data[CONF_MAC])
    plant.covers[0]._gateway_handler = gw
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    req = {
        "id": 100,
        "entry_id": plant.entries[0].entry_id,
        "entity_id": plant.records[0].entity_id,
        "revision": 0,
        "mode": "guided",
    }
    session = await begin(hass, connection, req)
    try:
        written = session.queue_move("open")
        session.interrupt("unexpected_stop", send_stop=False)
        gw.send_buffer.put_nowait(None)

        with (
            patch("custom_components.myhome.gateway.OWNCommandSession") as factory,
            patch("custom_components.myhome.gateway._session_is_open", return_value=False),
        ):
            cmd_session = factory.return_value
            cmd_session.connect = AsyncMock(return_value={"Success": True})
            cmd_session.close = AsyncMock()
            cmd_session.send = AsyncMock()
            await gw.sending_loop(0)
            # Only the initial worker startup connect ran; the invalidated move skipped reconnect.
            assert cmd_session.connect.await_count == 1
            cmd_session.send.assert_not_awaited()

        assert written.cancelled()
        assert session.armed is False
        assert session.reservation.pending is False
    finally:
        session.cancel_for_unload("cover_unavailable")


async def test_calibration_connect_failure_does_not_arm_reservation(hass, plant) -> None:
    """Failed command-session connect() transmits zero bytes and never arms the 600 s reservation (H9)."""
    gw = _make_gateway_handler(hass, plant.entries[0].data[CONF_MAC])
    plant.covers[0]._gateway_handler = gw
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    req = {
        "id": 1,
        "entry_id": plant.entries[0].entry_id,
        "entity_id": plant.records[0].entity_id,
        "revision": 0,
        "mode": "guided",
    }
    session = await begin(hass, connection, req)
    try:
        await session.action({"action": "open", "sequence": session.sequence})
        gw.send_buffer.put_nowait(None)

        with (
            patch("custom_components.myhome.gateway.OWNCommandSession") as factory,
            patch("custom_components.myhome.gateway._session_is_open", return_value=False),
        ):
            cmd_session = factory.return_value
            cmd_session.connect = AsyncMock(return_value={"Success": False})
            cmd_session.close = AsyncMock()
            cmd_session.send = AsyncMock()
            await gw.sending_loop(0)
            cmd_session.send.assert_not_awaited()

        assert session.armed is False
        assert session.reservation.pending is False
        session.close("cancelled", send_stop=False)
        assert session.store.calibration is None
    finally:
        session.cancel_for_unload("cover_unavailable")


async def test_calibration_connect_outlasting_start_window_does_not_arm_reservation(hass, plant) -> None:
    """A slow connect() that outlasts START_SECONDS cancels cleanly without arming the 600 s guard (H9)."""
    gw = _make_gateway_handler(hass, plant.entries[0].data[CONF_MAC])
    plant.covers[0]._gateway_handler = gw
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    req = {
        "id": 2,
        "entry_id": plant.entries[0].entry_id,
        "entity_id": plant.records[0].entity_id,
        "revision": 0,
        "mode": "guided",
    }
    clock = [100.0]
    with patch("custom_components.myhome.cover_calibration.monotonic", side_effect=lambda: clock[0]):
        session = await begin(hass, connection, req)
        try:
            await session.action({"action": "open", "sequence": session.sequence})
            gw.send_buffer.put_nowait(None)

            attempts: list[bool] = []

            async def slow_connect():
                attempts.append(True)
                if len(attempts) == 2:
                    # Simulate OWNd's 5-attempt retry loop (~13.3 s) exceeding START_SECONDS (10 s)
                    clock[0] += START_SECONDS + 2.0
                return {"Success": True}

            with (
                patch("custom_components.myhome.gateway.OWNCommandSession") as factory,
                patch(
                    "custom_components.myhome.gateway._session_is_open",
                    side_effect=lambda _: len(attempts) >= 2,
                ),
            ):
                cmd_session = factory.return_value
                cmd_session.connect = AsyncMock(side_effect=slow_connect)
                cmd_session.close = AsyncMock()
                cmd_session.send = AsyncMock()
                await gw.sending_loop(0)
                cmd_session.send.assert_not_awaited()

            assert len(attempts) == 2
            assert session.armed is False
            assert session.reservation.pending is False
        finally:
            session.cancel_for_unload("cover_unavailable")


async def test_calibration_cancelled_or_closed_while_waiting_lock_never_arms(hass, plant) -> None:
    """Cancelling written or closing session while waiting for command_lock never calls committing guard() (H9)."""
    gw = _make_gateway_handler(hass, plant.entries[0].data[CONF_MAC])
    plant.covers[0]._gateway_handler = gw
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    req = {
        "id": 3,
        "entry_id": plant.entries[0].entry_id,
        "entity_id": plant.records[0].entity_id,
        "revision": 0,
        "mode": "guided",
    }
    session = await begin(hass, connection, req)
    try:
        # Case 1: written is cancelled while awaiting command_lock
        await session.store.calibration_command_lock.acquire()
        written = session.queue_move("open")
        gw.send_buffer.put_nowait(None)
        with patch("custom_components.myhome.gateway.OWNCommandSession") as factory:
            cmd_session = factory.return_value
            cmd_session.connect = AsyncMock(return_value={"Success": True})
            cmd_session.close = AsyncMock()
            cmd_session.send = AsyncMock()
            worker = asyncio.create_task(gw.sending_loop(0))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            written.cancel()
            session.store.calibration_command_lock.release()
            await asyncio.wait_for(worker, 2)
            cmd_session.send.assert_not_awaited()
        assert session.armed is False
        assert session.reservation.pending is False

        # Case 2: command session drops while awaiting command_lock
        await session.store.calibration_command_lock.acquire()
        session.phase = "confirm_closed"
        written2 = session.queue_move("open")
        gw.send_buffer.put_nowait(None)
        session_open = [True]
        with (
            patch("custom_components.myhome.gateway.OWNCommandSession") as factory,
            patch(
                "custom_components.myhome.gateway._session_is_open",
                side_effect=lambda _: session_open[0],
            ),
        ):
            cmd_session = factory.return_value
            cmd_session.connect = AsyncMock(return_value={"Success": True})
            cmd_session.close = AsyncMock()
            cmd_session.send = AsyncMock()
            worker2 = asyncio.create_task(gw.sending_loop(0))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            session_open[0] = False
            session.store.calibration_command_lock.release()
            await asyncio.wait_for(worker2, 2)
            cmd_session.send.assert_not_awaited()
        assert written2.cancelled()
        assert session.armed is False
        assert session.reservation.pending is False
    finally:
        if session.store.calibration_command_lock.locked():
            session.store.calibration_command_lock.release()
        session.cancel_for_unload("cover_unavailable")


async def test_primary_connect_does_not_block_standby_emergency_stop_on_shared_lock(hass) -> None:
    """Dead primary stuck in connect() must not block warm standby's emergency Stop on shared lock (H7+H9)."""
    primary = _make_gateway_handler(hass, "00:03:50:11:13:01", "192.168.1.30")
    standby = _make_gateway_handler(hass, "00:03:50:11:13:02", "192.168.1.31")
    shared_lock = asyncio.Lock()

    primary_connecting = asyncio.Event()
    release_primary_connect = asyncio.Event()

    async def hanging_connect():
        primary_connecting.set()
        await release_primary_connect.wait()
        return {"Success": False}

    move_cmd = MagicMock(spec=OWNCommand)
    stop_cmd = MagicMock(spec=OWNCommand)
    move_written = primary.async_queue_calibration(move_cmd, lambda: True, shared_lock)
    primary.send_buffer.put_nowait(None)

    stop_written = standby.async_queue_calibration(stop_cmd, lambda: True, shared_lock)
    standby.send_buffer.put_nowait(None)

    primary_session = MagicMock()
    primary_session.close = AsyncMock()
    primary_session.send = AsyncMock()

    # Use a stateful side effect for connect: first call (worker boot) returns True, second blocks
    connect_calls = [0]

    async def primary_connect_impl():
        connect_calls[0] += 1
        if connect_calls[0] == 1:
            return {"Success": True}
        return await hanging_connect()

    primary_session.connect = AsyncMock(side_effect=primary_connect_impl)

    standby_session = MagicMock()
    standby_session.connect = AsyncMock(return_value={"Success": True})
    standby_session.close = AsyncMock()
    standby_session.send = AsyncMock(return_value=[])

    sessions = iter([primary_session, standby_session])

    def fake_session_is_open(sess):
        return sess is standby_session

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", side_effect=lambda *a, **k: next(sessions)),
        patch("custom_components.myhome.gateway._session_is_open", side_effect=fake_session_is_open),
    ):
        primary_worker = asyncio.create_task(primary.sending_loop(0))
        await asyncio.wait_for(primary_connecting.wait(), 2)

        # Standby must transmit Stop immediately while primary is still blocked in connect()!
        await asyncio.wait_for(standby.sending_loop(0), 2)
        assert isinstance(stop_written.result(), float)
        standby_session.send.assert_awaited_once_with(message=stop_cmd, is_status_request=False)

        release_primary_connect.set()
        await asyncio.wait_for(primary_worker, 2)
        assert move_written.cancelled()
        primary_session.send.assert_not_awaited()


async def test_h9_auth_refused_while_awaiting_command_lock_exits_worker_without_arming(hass) -> None:
    """If _auth_refused flips True while waiting on command_lock, the worker cancels and exits cleanly (H9)."""
    gw = _make_gateway_handler(hass, "00:03:50:aa:00:55", "192.168.1.55")
    gw.command_queue_delay = 0.0
    gw._is_connected = True
    gw.is_connected = True

    shared_lock = asyncio.Lock()
    guard_calls: list[bool] = []
    cmd = MagicMock(spec=OWNCommand)
    pre_checked = asyncio.Event()

    def commit_guard() -> bool:
        guard_calls.append(True)
        return True

    def pre_check() -> bool:
        pre_checked.set()
        return True

    commit_guard.pre_check = pre_check  # type: ignore[attr-defined]
    written = gw.async_queue_calibration(cmd, commit_guard, shared_lock)
    gw.send_buffer.put_nowait(None)

    session = MagicMock()
    session.connect = AsyncMock(return_value={"Success": True})
    session.close = AsyncMock()
    session.send = AsyncMock()

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        async with shared_lock:
            worker = asyncio.create_task(gw.sending_loop(0))
            await asyncio.wait_for(pre_checked.wait(), 2)
            await asyncio.sleep(0)
            # Auth refusal arrives while the worker is blocked awaiting shared_lock.
            gw._auth_refused = True
            gw._command_pool._auth_refused = True
        await asyncio.wait_for(worker, 2)

    assert written.cancelled()
    assert getattr(written, "_not_written", False) is True
    assert guard_calls == []
    session.send.assert_not_awaited()


# ---------------------------------------------------------------------------
# H8: CalibrationReservation & close_limit cleanup on entry unload / remove
# ---------------------------------------------------------------------------


async def test_unload_entry_clears_reservation_timer_and_keeps_stop_authorised(hass, calibration) -> None:
    """Unloading a config entry cancels the 600 s timer, releases store.calibration, and flushes Stop (H8)."""
    cal, session = calibration, calibration.session
    await act(cal, "open")
    assert cal.queue[-1][1]()
    bus(cal, "*2*1*11##")
    assert session.reservation.pending
    timer = session.reservation.timer
    assert timer is not None

    stop_future: asyncio.Future[float] = asyncio.get_running_loop().create_future()

    def queue_with_future(message, guard, lock):
        cal.queue.append((message, guard, lock))
        return stop_future

    cal.plant.gateways[0].async_queue_calibration = queue_with_future
    cal.plant.gateways[0].is_connected = True

    # Simulate entity removal during async_unload_platforms -> queues Stop, keeps reservation
    with patch("custom_components.myhome.myhome_device.MyHOMEEntity.async_will_remove_from_hass", new=AsyncMock()):
        await cal.cover.async_will_remove_from_hass()
    stop_guard = cal.queue[-1][1]
    assert session.reservation.pending and session.store.calibration is session

    async def deliver_stop():
        await asyncio.sleep(0)
        # Worker checks Stop guard AFTER store.calibration was already cleared by cancel_for_unload!
        assert session.store.calibration is None
        assert stop_guard() is True
        stop_future.set_result(123.0)

    deliverer = asyncio.create_task(deliver_stop())
    await unload_entry(hass, session.entry_id)
    await deliverer

    assert timer.cancelled()
    assert not session.reservation.pending
    assert session.store.calibration is None
    assert cal.cover._calibration is None

    # Idempotent when no session / unknown entry exists
    await unload_entry(hass, session.entry_id)
    await unload_entry(hass, "nonexistent-entry-id")


async def test_unload_entry_waits_for_in_flight_save_success_and_releases_reservation(
    hass, calibration
) -> None:
    """Unloading during an in-flight save lets the save finish as 'saved' and still cancels the 600 s reservation (H8/#1101)."""
    cal, session = calibration, calibration.session
    await act(cal, "open")
    assert cal.queue[-1][1]()
    bus(cal, "*2*1*11##")
    cal.clock[0] += 12.0
    await act(cal, "endpoint")
    bus(cal, "*2*0*11##")
    await act(cal, "close")
    assert cal.queue[-1][1]()
    bus(cal, "*2*2*11##")
    cal.clock[0] += 13.0
    await act(cal, "endpoint")
    # Closing endpoint queued Stop without a bus Stop yet, so the 600 s reservation is still pending.
    assert session.phase == "review"
    timer = session.reservation.timer
    assert timer is not None and session.reservation.pending

    save_entered = asyncio.Event()
    release_save = asyncio.Event()
    real_async_save = session.store.store.async_save

    async def delayed_save(data):
        save_entered.set()
        await release_save.wait()
        return await real_async_save(data)

    before_events = len(cal.connection.send_event.call_args_list)

    with patch.object(session.store.store, "async_save", side_effect=delayed_save):
        save_task = asyncio.create_task(act(cal, "save", name="Kitchen"))
        await asyncio.wait_for(save_entered.wait(), 2)
        assert session.writing is not None

        unload_task = asyncio.create_task(unload_entry(hass, session.entry_id))
        await asyncio.sleep(0)
        assert not unload_task.done(), "unload_entry must wait for in-flight save"

        release_save.set()
        save_view = await asyncio.wait_for(save_task, 2)
        await asyncio.wait_for(unload_task, 2)

    seen_phases = [
        call.args[1]["phase"]
        for call in cal.connection.send_event.call_args_list[before_events:]
    ]
    assert save_view["phase"] == "saved"
    assert session.phase == "saved"
    assert seen_phases[0] == "saving"
    assert seen_phases[-1] == "saved"
    assert "cancelled" not in seen_phases
    assert len(session.store.data["profiles"]) == 1
    assert timer.cancelled()
    assert not session.reservation.pending
    assert session.store.calibration is None


async def test_unload_entry_waits_for_in_flight_save_failure_and_closes_cancelled(
    hass, calibration
) -> None:
    """When an in-flight save fails during entry unload, session closes as cancelled and frees store.calibration (H8/#1101)."""
    cal, session = calibration, calibration.session
    await act(cal, "open")
    assert cal.queue[-1][1]()
    bus(cal, "*2*1*11##")
    cal.clock[0] += 12.0
    await act(cal, "endpoint")
    bus(cal, "*2*0*11##")
    await act(cal, "close")
    assert cal.queue[-1][1]()
    bus(cal, "*2*2*11##")
    cal.clock[0] += 13.0
    await act(cal, "endpoint")
    assert session.phase == "review"

    save_entered = asyncio.Event()
    release_save = asyncio.Event()

    async def failing_save(_data):
        save_entered.set()
        await release_save.wait()
        raise OSError("disk full")

    with patch.object(session.store.store, "async_save", side_effect=failing_save):
        save_task = asyncio.create_task(act(cal, "save", name="Broken"))
        await asyncio.wait_for(save_entered.wait(), 2)
        unload_task = asyncio.create_task(unload_entry(hass, session.entry_id))
        await asyncio.sleep(0)
        assert not unload_task.done()

        release_save.set()
        with pytest.raises(OSError, match="disk full"):
            await asyncio.wait_for(save_task, 2)
        await asyncio.wait_for(unload_task, 2)

    assert session.closed
    assert session.phase == "cancelled"
    assert session.reason == "cover_unavailable"
    assert not session.reservation.pending
    assert session.store.calibration is None


async def test_unload_entry_cancels_in_flight_save_close_limit_timer(hass, calibration) -> None:
    """When an in-flight save hangs past SAVE_CLOSE_SECONDS, unload cancels close_limit and frees store.calibration (H8)."""
    cal, session = calibration, calibration.session
    await act(cal, "open")
    assert cal.queue[-1][1]()
    bus(cal, "*2*1*11##")
    cal.clock[0] += 12.0
    await act(cal, "endpoint")
    bus(cal, "*2*0*11##")
    await act(cal, "close")
    assert cal.queue[-1][1]()
    bus(cal, "*2*2*11##")
    cal.clock[0] += 13.0
    await act(cal, "endpoint")
    assert session.phase == "review"

    save_entered = asyncio.Event()
    release_save = asyncio.Event()
    real_async_save = session.store.store.async_save

    async def stalled_save(data):
        save_entered.set()
        await release_save.wait()
        return await real_async_save(data)

    with patch.object(session.store.store, "async_save", side_effect=stalled_save):
        save_task = asyncio.create_task(act(cal, "save", name="Stalled"))
        await asyncio.wait_for(save_entered.wait(), 2)
        # Simulate MyHOMECover.async_will_remove_from_hass() arming the 10 s close_limit timer first.
        session.close("cover_unavailable")
        close_limit = session.close_limit
        assert close_limit is not None and not session.closed

        with patch("custom_components.myhome.cover_calibration.SAVE_CLOSE_SECONDS", 0.02):
            await unload_entry(hass, session.entry_id)

        assert close_limit.cancelled()
        assert session.closed
        assert session.phase == "cancelled"
        assert session.reason == "cover_unavailable"
        assert session.close_limit is None
        assert not session.reservation.pending
        assert session.store.calibration is None

        release_save.set()
        late_view = await asyncio.wait_for(save_task, 2)
        assert late_view["phase"] == "cancelled"


async def test_remove_entry_cancels_reservation_timer_and_releases_calibration(hass, calibration) -> None:
    """Deleting a config entry cancels the 600 s reservation timer immediately (H8)."""
    cal, session = calibration, calibration.session
    await act(cal, "open")
    assert cal.queue[-1][1]()
    timer = session.reservation.timer
    assert timer is not None and session.reservation.pending

    await remove_entry(hass, session.entry_id)
    assert timer.cancelled()
    assert not session.reservation.pending
    assert session.store.calibration is None


async def test_async_unload_entry_releases_panel_calibration_before_closing_gateway(hass, plant) -> None:
    """myhome.async_unload_entry invokes unload_entry before gateway_handler.close_listener() (H8)."""
    entry = plant.entries[0]
    store = get_store(hass, entry.entry_id)
    connection = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    plant.gateways[0].async_queue_calibration = lambda *args: asyncio.get_running_loop().create_future()
    plant.gateways[0].is_connected = False
    session = await begin(
        hass,
        connection,
        {
            "id": 9,
            "entry_id": entry.entry_id,
            "entity_id": plant.records[0].entity_id,
            "revision": 0,
            "mode": "guided",
        },
    )
    session.reservation.dispatched()
    timer = session.reservation.timer
    assert timer is not None

    events: list[str] = []

    async def fake_close_listener():
        # By the time gateway closes, store.calibration must already be released
        events.append(f"close_listener:cal={store.calibration is None}")
        return True

    fake_gw = SimpleNamespace(
        mac=entry.data[CONF_MAC],
        device_health=None,
        close_listener=AsyncMock(side_effect=fake_close_listener),
    )
    entry.runtime_data = MyHOMERuntimeData(gateway=fake_gw)

    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)):
        ok = await hass.config_entries.async_unload(entry.entry_id)

    assert ok is True
    assert timer.cancelled()
    assert store.calibration is None
    assert events == ["close_listener:cal=True"]


# ---------------------------------------------------------------------------
# M9: M=1 120 s+ actuator cutoffs in automatic and guided calibration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("calibration", ["automatic"], indirect=True)
@pytest.mark.parametrize("duration", [59.0, 65.0, 119.0, 125.5, 130.0, 179.5])
async def test_automatic_calibration_detects_60s_120s_and_180s_cutoffs(calibration, duration: float) -> None:
    """Automatic calibration rejects M=0 (60 s), M=1 (120 s), and early M=2 (180 s) cutoffs (M9)."""
    cal = calibration
    await act(cal, "run")
    assert cal.queue[-1][1]()
    bus(cal, "*2*1*11##")
    cal.clock[0] += duration
    bus(cal, "*2*0*11##")
    assert cal.session.phase == "interrupted"
    assert cal.session.reason == "automatic_cutoff"
    assert cal.session.values == {}


@pytest.mark.parametrize("calibration", ["automatic"], indirect=True)
@pytest.mark.parametrize("duration", [115.0, 135.0])
async def test_automatic_calibration_accepts_non_cutoff_long_runs(calibration, duration: float) -> None:
    """Legitimate long runs outside actuator cutoff windows still advance normally (M9)."""
    cal = calibration
    await act(cal, "run")
    assert cal.queue[-1][1]()
    bus(cal, "*2*1*11##")
    cal.clock[0] += duration
    bus(cal, "*2*0*11##")
    assert cal.session.phase == "settling"
    assert cal.session.run_index == 1


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [(61.0, True), (125.5, True), (185.0, True), (245.0, True), (110.0, False), (140.0, False)],
)
async def test_guided_at_relay_timer_covers_all_actuator_cutoffs(calibration, elapsed: float, expected: bool) -> None:
    """Guided at_relay_timer() uses _actuator_cutoff() across M=0/M=1/M=2/M=3 windows (M9)."""
    calibration.session.stopped_elapsed = elapsed
    assert calibration.session.at_relay_timer() is expected


# ---------------------------------------------------------------------------
# M12: myhome.stop_cover_calibration closes active panel calibration sessions
# ---------------------------------------------------------------------------


async def test_stop_cover_calibration_closes_panel_sessions_all_and_filtered(hass, plant) -> None:
    """async_stop_cover_calibration stops active panel sessions (all gateways and MAC-filtered) (M12)."""
    queue_0: list = []
    queue_1: list = []
    plant.gateways[0].async_queue_calibration = lambda m, g, lock: queue_0.append((m, g, lock))
    plant.gateways[1].async_queue_calibration = lambda m, g, lock: queue_1.append((m, g, lock))
    conn = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))

    s0 = await begin(
        hass,
        conn,
        {
            "id": 10,
            "entry_id": plant.entries[0].entry_id,
            "entity_id": plant.records[0].entity_id,
            "revision": 0,
            "mode": "guided",
        },
    )
    s1 = await begin(
        hass,
        conn,
        {
            "id": 11,
            "entry_id": plant.entries[1].entry_id,
            "entity_id": plant.records[2].entity_id,
            "revision": 0,
            "mode": "automatic",
        },
    )
    try:
        # Unrelated MAC stops neither
        assert await async_stop_cover_calibration(hass, gateway_mac="ff:ff:ff:ff:ff:ff") is False
        assert not s0.closed and not s1.closed

        # Target gateway 0 by formatted/uppercase MAC: closes s0 (with Stop), leaves s1 running
        assert await async_stop_cover_calibration(hass, gateway_mac="00-03-50-00-00-01") is True
        assert s0.closed and s0.phase == "cancelled" and s0.reason == "cancelled"
        assert len(queue_0) == 1
        assert "*2*0*11##" in str(queue_0[0][0])
        assert not s1.closed

        # Calling again with gateway 0 skips already-closed s0
        assert await async_stop_cover_calibration(hass, gateway_mac="00:03:50:00:00:01") is False

        # Unfiltered call stops remaining s1
        assert await async_stop_cover_calibration(hass) is True
        assert s1.closed and len(queue_1) == 1
    finally:
        s0.cancel_for_unload("cover_unavailable")
        s1.cancel_for_unload("cover_unavailable")


async def test_stop_cover_calibration_matches_shared_bus_secondary_mac(hass, plant) -> None:
    """Passing a shared-bus secondary/standby MAC stops the primary entry's panel session (M12)."""
    queue_0: list = []
    plant.gateways[0].async_queue_calibration = lambda m, g, lock: queue_0.append((m, g, lock))
    primary_mac = plant.entries[0].data[CONF_MAC]
    secondary_entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MAC: "00:03:50:99:88:77",
            CONF_BUS_TOPOLOGY: TOPOLOGY_SHARED,
            CONF_GATEWAY_ROLE: ROLE_SECONDARY,
            CONF_PRIMARY_GATEWAY: primary_mac,
        },
        state=ConfigEntryState.LOADED,
    )
    secondary_entry.add_to_hass(hass)

    conn = MagicMock(subscriptions={}, user=SimpleNamespace(is_admin=True))
    s0 = await begin(
        hass,
        conn,
        {
            "id": 12,
            "entry_id": plant.entries[0].entry_id,
            "entity_id": plant.records[0].entity_id,
            "revision": 0,
            "mode": "guided",
        },
    )
    try:
        # Interrupt at rest (no pending reservation) and stop via secondary MAC -> closes without extra Stop
        s0.interrupt("unexpected_stop", send_stop=False)
        assert not s0.closed and not s0.active and not s0.reservation.pending
        assert await async_stop_cover_calibration(hass, gateway_mac="00:03:50:99:88:77") is True
        assert s0.closed
        assert s0.store.calibration is None
        assert queue_0 == []
    finally:
        s0.cancel_for_unload("cover_unavailable")


async def test_stop_cover_calibration_matches_without_config_entries_api(plant) -> None:
    """Helper handles lightweight hass doubles without config_entries cleanly (M12)."""
    queue_0: list = []
    plant.gateways[0].async_queue_calibration = lambda m, g, lock: queue_0.append((m, g, lock))
    fake_store = SimpleNamespace(
        calibration=SimpleNamespace(
            closed=False,
            active=True,
            reservation=SimpleNamespace(pending=False),
            cover=SimpleNamespace(_gateway_handler=SimpleNamespace(mac="00:03:50:aa:bb:cc")),
            close=MagicMock(),
        )
    )
    fake_hass = SimpleNamespace(data={DATA_KEY: {"e1": fake_store}})
    assert await async_stop_cover_calibration(fake_hass, gateway_mac="00:03:50:aa:bb:cc") is True
    fake_store.calibration.close.assert_called_once_with("cancelled", send_stop=True)
