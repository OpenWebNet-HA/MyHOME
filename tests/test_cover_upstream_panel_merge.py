"""Upstream full-run timers must coexist with panel calibration and profiles."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.file import WriteError

from custom_components.myhome.const import DOMAIN
from custom_components.myhome.cover_calibration import begin, ready_cover
from custom_components.myhome.cover_calibration_batch import begin_batch
from custom_components.myhome.cover_motion import CoverMotionModel
from custom_components.myhome.cover_profile_catalogue import manage_profile
from custom_components.myhome.cover_profiles import (
    ProfileError,
    get_store,
    write_native_timing,
    write_profile,
)
from custom_components.myhome.repairs import (
    ISSUE_COVER_CALIBRATION_CUTOFF,
    async_create_cover_cutoff_issue,
)
from tests.test_cover_profiles import message
from tests.test_cover_profiles import plant as plant_fixture
from tests.test_panel_cover_calibration import act, bus
from tests.test_panel_cover_calibration import calibration as calibration_fixture

plant = plant_fixture
calibration = calibration_fixture


@pytest.mark.parametrize("modelled", [False, True])
async def test_guided_run_does_not_arm_the_previous_travel_timer(calibration, modelled):
    """A measurement longer than the old travel remains owned by the operator."""
    cal = calibration
    if modelled:
        cal.cover._motion.configure(CoverMotionModel(30, 30, 2))
    await act(cal, "open")
    assert cal.queue[-1][1]()
    with patch("custom_components.myhome.cover.time.monotonic", side_effect=lambda: cal.clock[0]):
        bus(cal, "*2*1*11##")
        assert not cal.cover._settles_on_timer
        assert cal.cover._wall_settle_unsub is None
        assert cal.cover._stop_task is None
        cal.clock[0] += 45
        bus(cal, "*2*1*11##")
        assert cal.session.phase == "opening"
        assert cal.cover.is_opening
        assert cal.cover._wall_settle_unsub is None
        await act(cal, "endpoint")
        bus(cal, "*2*0*11##")
    assert cal.session.values["opening_time"] == 45
    cal.session.close()
    assert cal.cover._settles_on_timer


async def test_finished_full_run_releases_task_and_allows_guided_calibration(hass, plant):
    cover = plant.covers[0]
    with (
        patch.object(cover, "_await_motion_anchor", AsyncMock(return_value=100)),
        patch("custom_components.myhome.cover.time.monotonic", return_value=200),
    ):
        await cover.async_open_cover()
        task = cover._stop_task
        assert task is not None
        await task
    assert cover.current_cover_position == 100
    assert cover._stop_task is None
    assert not cover.is_opening
    store = get_store(hass, plant.entries[0].entry_id)
    assert ready_cover(hass, store, plant.entries[0].entry_id, cover.entity_id) is cover


async def test_full_run_applies_a_profile_waiting_for_the_end_stop(hass, plant):
    cover = plant.covers[0]
    release = asyncio.Event()

    async def anchor(_written):
        await release.wait()
        return 100

    with (
        patch.object(cover, "_await_motion_anchor", side_effect=anchor),
        patch("custom_components.myhome.cover.time.monotonic", return_value=200),
    ):
        await cover.async_open_cover()
        task = cover._stop_task
        pending = await write_profile(hass, message(plant))
        assert pending["pending"]
        assert cover._travel_time_up == 30
        release.set()
        await task
    assert cover._pending_profile is None
    assert cover._travel_time_up == 42.5
    assert cover.current_cover_position == 100


async def test_gateway_panel_calibration_blocks_begin_manual_timing_on_sibling_cover(hass, calibration):
    """A panel calibration on Cover A blocks begin_manual_timing() on Cover A and sibling Cover B, not another gateway."""
    cal = calibration
    cover_a = cal.plant.covers[0]
    cover_b = cal.plant.covers[1]  # Same gateway, _calibration is None.
    cover_other_gw = cal.plant.covers[2]  # Independent gateway.
    cal.plant.gateways[0].config_entry = cal.plant.entries[0]

    assert cover_a._calibration is cal.session
    assert cover_b._calibration is None
    assert cal.session.store.calibration is cal.session

    assert cover_a.is_panel_calibration_busy() is True
    assert cover_b.is_panel_calibration_busy() is True
    assert cover_other_gw.is_panel_calibration_busy() is False
    assert cover_a.is_panel_timing_managed() is True
    assert cover_b.is_panel_timing_managed() is True

    # Both same cover and sibling cover on the same gateway reject begin_manual_timing().
    assert cover_a.begin_manual_timing("repair_flow") is False
    assert cover_b.begin_manual_timing("repair_flow") is False
    # Another gateway remains independent.
    assert cover_other_gw.begin_manual_timing("repair_flow") is True
    cover_other_gw.end_manual_timing("repair_flow")

    # During waiting_for_stop reservation (closed=True, active=False, reservation.pending=True), still blocked.
    await act(cal, "open")
    assert cal.queue[-1][1]()
    await act(cal, "cancel")
    assert cal.session.closed and cal.session.reservation.pending
    assert cover_a.is_panel_calibration_busy() is True
    assert cover_b.is_panel_calibration_busy() is True
    assert cover_a.begin_manual_timing("repair_flow") is False
    assert cover_b.begin_manual_timing("repair_flow") is False

    # Once stop feedback arrives and releases store.calibration, both covers allow manual timing again.
    bus(cal, "*2*0*11##")
    assert cal.session.store.calibration is None
    assert cover_a.is_panel_calibration_busy() is False
    assert cover_b.is_panel_calibration_busy() is False
    assert cover_b.begin_manual_timing("repair_flow") is True
    cover_b.end_manual_timing("repair_flow")


async def _start_panel_session(hass, plant, *, index=0):
    """Start a guided panel session on plant.covers[index] with a mocked calibration queue."""
    queue = []

    def enqueue(msg, guard, lock):
        fut = hass.loop.create_future()
        queue.append((msg, guard, lock, fut))
        return fut

    plant.gateways[0].async_queue_calibration = enqueue
    store = get_store(hass, plant.entries[0].entry_id)
    session = await begin(
        hass,
        MagicMock(subscriptions={}),
        {
            "id": 91,
            "entry_id": plant.entries[0].entry_id,
            "entity_id": plant.covers[index].entity_id,
            "revision": store.data["revision"],
        },
    )
    return session, queue


@pytest.mark.parametrize("target_index", [0, 1], ids=["same_cover", "sibling_cover"])
async def test_interrupted_at_rest_panel_session_released_by_calibrate_and_native_writes(
    hass, plant, target_index
):
    """Interrupted-at-rest unclosed panel sessions close cleanly as cancelled on calibrate_cover and native writes."""
    plant.gateways[0].config_entry = plant.entries[0]
    cover_a, cover_b = plant.covers[0], plant.covers[1]
    target_cover = plant.covers[target_index]
    store = get_store(hass, plant.entries[0].entry_id)

    # 1. Interrupted-at-rest session on Cover A -> async_calibrate() on same or sibling cover.
    session, queue = await _start_panel_session(hass, plant, index=0)
    session.interrupt("stopped", send_stop=False)
    assert session.phase == "interrupted" and not session.closed and not session.reservation.pending
    assert store.calibration is session and cover_a._calibration is session

    since = len(queue)
    with (
        patch.object(target_cover, "_calibration_run", AsyncMock(side_effect=[14.0, 20.5, 21.5])),
        patch("custom_components.myhome.cover.CALIBRATION_SETTLE", 0),
    ):
        result = await target_cover.async_calibrate()
    assert result["down"] == 20.5 and result["up"] == 21.5
    assert len(queue) == since, "no Stop frame queued when closing an idle interrupted session"
    assert session.closed is True and session.phase == "cancelled" and session.reason == "cancelled"
    assert session.reservation.pending is False
    assert store.calibration is None and cover_a._calibration is None

    # 2. Interrupted-at-rest session on Cover A -> async_set_travel_time() & async_reset_travel_time().
    for native_op in ("set", "reset", "direct_write"):
        session2, queue2 = await _start_panel_session(hass, plant, index=0)
        session2.interrupt("stopped", send_stop=False)
        assert store.calibration is session2 and cover_a._calibration is session2
        since2 = len(queue2)
        if native_op == "set":
            await target_cover.async_set_travel_time(travel_time_down=19.0, travel_time_up=20.0)
        elif native_op == "reset":
            await target_cover.async_reset_travel_time()
        else:
            await write_native_timing(
                hass, plant.entries[0], target_cover, {"down": 18.0, "up": 19.0, "source": "manual"}
            )
        assert len(queue2) == since2
        assert session2.closed is True and session2.phase == "cancelled"
        assert store.calibration is None and cover_a._calibration is None
        assert cover_a.is_panel_calibration_busy() is False
        assert cover_b.is_panel_calibration_busy() is False


async def test_active_and_pending_panel_sessions_are_never_closed_by_native_entrypoints(hass, calibration):
    """Active sessions and pending stop reservations keep blocking and are never closed by native calls."""
    cal = calibration
    cover_a, cover_b = cal.plant.covers[0], cal.plant.covers[1]
    cal.plant.gateways[0].config_entry = cal.plant.entries[0]

    # Active session: release_interrupted_panel_session() is a no-op and native writes raise panel_timing_managed.
    cover_a.release_interrupted_panel_session()
    cover_b.release_interrupted_panel_session()
    assert cal.session.active and not cal.session.closed
    for cover in (cover_a, cover_b):
        with pytest.raises(ServiceValidationError) as exc_set:
            await cover.async_set_travel_time(travel_time=20.0)
        assert exc_set.value.translation_key == "panel_timing_managed"
        with pytest.raises(ServiceValidationError) as exc_reset:
            await cover.async_reset_travel_time()
        assert exc_reset.value.translation_key == "panel_timing_managed"
        with pytest.raises(ServiceValidationError) as exc_cal:
            await cover.async_calibrate()
        assert exc_cal.value.translation_key == "panel_timing_managed"
    assert cal.session.active and cal.session.store.calibration is cal.session

    # Interrupted WITH pending reservation (stop not yet arrived): still blocked and never closed.
    await act(cal, "open")
    assert cal.queue[-1][1]()
    cal.session.interrupt("stopped", send_stop=False)
    assert not cal.session.active and not cal.session.closed and cal.session.reservation.pending
    cover_a.release_interrupted_panel_session()
    assert not cal.session.closed
    assert cover_a.begin_manual_timing("repair_flow") is False
    assert cover_b.begin_manual_timing("repair_flow") is False
    with pytest.raises(ServiceValidationError) as exc_pending:
        await cover_b.async_set_travel_time(travel_time=20.0)
    assert exc_pending.value.translation_key == "panel_timing_managed"

    # Closed WITH pending reservation: bus_event() MUST keep observing until the actuator's stop arrives.
    cal.session.close("cancelled", send_stop=False)
    assert cal.session.closed and cal.session.reservation.pending
    assert cal.session.store.calibration is cal.session
    bus(cal, "*2*1*11##")
    assert cal.session.reservation.pending and cal.session.store.calibration is cal.session
    bus(cal, "*2*0*11##")
    assert not cal.session.reservation.pending and cal.session.store.calibration is None


async def test_repairs_manual_timing_blocks_sibling_panel_writes_calibration_and_native_calibrate(hass, plant):
    """Active Repairs manual timing on Cover A blocks gateway-wide panel, sibling Repairs, and calibrate_cover."""
    entry = plant.entries[0]
    plant.gateways[0].config_entry = entry
    cover_a, cover_b, cover_other_gw = plant.covers[0], plant.covers[1], plant.covers[2]
    store = get_store(hass, entry.entry_id)
    hub = cover_a.calibration_hub

    # Pre-create a shared profile and an open cutoff Repair Issue on Cover A.
    snap = await write_profile(
        hass,
        {
            "entry_id": entry.entry_id,
            "entity_id": cover_b.entity_id,
            "revision": store.data["revision"],
            "action": "save",
            "profile": {"name": "Window", "opening_time": 22.0, "closing_time": 21.0},
        },
    )
    profile_id = snap["assigned_profile_id"]
    preview_assign = await manage_profile(
        hass,
        {
            "entry_id": entry.entry_id,
            "profile_id": profile_id,
            "revision": snap["revision"],
            "action": "preview_assign",
            "entity_ids": [cover_a.entity_id],
        },
    )
    preview_update = await manage_profile(
        hass,
        {
            "entry_id": entry.entry_id,
            "profile_id": profile_id,
            "revision": snap["revision"],
            "action": "preview",
            "profile": {"name": "Window", "opening_time": 24.0, "closing_time": 23.0},
        },
    )
    async_create_cover_cutoff_issue(hass, entry.entry_id, "11", cover_a.entity_id, "Cover A", 60.0, 61.0)
    issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_11"
    issue_reg = ir.async_get(hass)
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None

    # Start Repairs stopwatch on Cover A.
    flow_a, flow_b = object(), object()
    assert cover_a.begin_manual_timing(flow_a) is True
    assert cover_a.begin_manual_timing(flow_a) is True  # Re-entry by same owner on same cover succeeds.
    assert hub.manual_timing_owners == {cover_a: flow_a}
    assert hub.has_manual_timing() is True
    assert hub.has_manual_timing(exclude_owner=flow_a) is False
    assert hub.has_manual_timing(exclude_owner=flow_b) is True
    assert hub.has_manual_timing(exclude_cover=cover_a) is False
    assert hub.has_manual_timing(exclude_cover=cover_b) is True

    # Symmetric gateway-wide native_calibration_busy() on Cover A & sibling Cover B, not other gateway.
    assert cover_a.native_calibration_busy() is True
    assert cover_b.native_calibration_busy() is True
    assert cover_other_gw.native_calibration_busy() is False

    # Second Repairs stopwatch on sibling Cover B is rejected (both different owner and same owner).
    assert cover_b.begin_manual_timing(flow_b) is False
    assert cover_b.begin_manual_timing(flow_a) is False

    # Panel calibration (single & batch) on Cover A and sibling Cover B are rejected.
    for target in (cover_a, cover_b):
        with pytest.raises(ProfileError, match="calibration_busy"):
            ready_cover(hass, store, entry.entry_id, target.entity_id)
        with pytest.raises(ProfileError, match="calibration_busy"):
            await begin(
                hass,
                MagicMock(subscriptions={}),
                {
                    "id": 92,
                    "entry_id": entry.entry_id,
                    "entity_id": target.entity_id,
                    "revision": snap["revision"],
                },
            )
    with pytest.raises(ProfileError, match="calibration_busy"):
        await begin_batch(
            hass,
            MagicMock(subscriptions={}),
            {
                "id": 93,
                "entry_id": entry.entry_id,
                "entity_ids": [cover_b.entity_id],
                "revision": snap["revision"],
            },
        )

    # Panel profile/override/assignment/catalogue writes on Cover A and sibling Cover B are blocked,
    # protecting Cover A's open Repair Issue from being deleted mid-run.
    for target in (cover_a, cover_b):
        with pytest.raises(ProfileError, match="calibration_busy"):
            await write_profile(
                hass,
                {
                    "entry_id": entry.entry_id,
                    "entity_id": target.entity_id,
                    "revision": snap["revision"],
                    "action": "overrides",
                    "overrides": {"opening": 22.0, "closing": 21.0},
                },
            )
    with pytest.raises(ProfileError, match="calibration_busy"):
        await manage_profile(
            hass,
            {
                "entry_id": entry.entry_id,
                "profile_id": profile_id,
                "revision": snap["revision"],
                "action": "assign",
                "entity_ids": [cover_a.entity_id],
                "confirmation": preview_assign["confirmation"],
            },
        )
    with pytest.raises(ProfileError, match="calibration_busy"):
        await manage_profile(
            hass,
            {
                "entry_id": entry.entry_id,
                "profile_id": profile_id,
                "revision": snap["revision"],
                "action": "update",
                "profile": {"name": "Window", "opening_time": 24.0, "closing_time": 23.0},
                "confirmation": preview_update["confirmation"],
            },
        )
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None

    # Native myhome.calibrate_cover on sibling Cover B (without assigned profile) is blocked!
    # Clear profile on Cover B first after ending manual timing, then re-test calibrate_cover contention.
    cover_a.end_manual_timing(flow_b)  # Wrong owner: must NOT release!
    assert hub.has_manual_timing() is True
    cover_a.end_manual_timing(flow_a)
    assert hub.has_manual_timing() is False
    assert cover_a.native_calibration_busy() is False
    assert cover_b.native_calibration_busy() is False

    # Unassign profile on Cover B so Cover B is eligible for native calibrate_cover.
    unassigned = await write_profile(
        hass,
        {
            "entry_id": entry.entry_id,
            "entity_id": cover_b.entity_id,
            "revision": snap["revision"],
            "action": "assign",
            "profile_id": None,
        },
    )
    assert unassigned["assigned_profile_id"] is None

    # Direct pre-lock rejection on sibling Cover B during Cover A manual timing.
    assert cover_a.begin_manual_timing(flow_a) is True
    with pytest.raises(HomeAssistantError) as exc_direct:
        await cover_b.async_calibrate()
    assert exc_direct.value.translation_key == "calibration_in_progress"
    cover_a.end_manual_timing(flow_a)

    # Post-lock race: Cover B queues on hub.lock while Cover A acquires manual timing before lock release.
    async with hub.lock:
        task = asyncio.create_task(cover_b.async_calibrate())
        await asyncio.sleep(0)
        assert cover_b in hub.queued_covers
        hub.begin_manual_timing(cover_a, flow_a)
    with pytest.raises(HomeAssistantError) as exc_queued:
        await task
    assert exc_queued.value.translation_key == "calibration_in_progress"
    hub.end_manual_timing(cover_a, flow_a)


async def test_manual_timing_hub_cleanup_on_timeout_removal_and_hub_cleanup(hass, plant):
    """Failsafe timeout, entity removal, hub.cleanup, active_cover, and direct _manual_timing_owner are all guarded."""
    entry = plant.entries[0]
    plant.gateways[0].config_entry = entry
    cover_a, cover_b = plant.covers[0], plant.covers[1]
    store = get_store(hass, entry.entry_id)
    hub = cover_a.calibration_hub

    # 1. Failsafe timeout callback releases hub manual timing tracking.
    captured_jobs = []

    def _capture_call_later(_hass, _delay, action):
        captured_jobs.append(action)
        return lambda: None

    owner = object()
    with patch("custom_components.myhome.cover.async_call_later", side_effect=_capture_call_later):
        assert cover_a.begin_manual_timing(owner) is True
    assert hub.has_manual_timing() is True
    captured_jobs[0].target(None)
    assert cover_a._manual_timing_owner is None
    assert hub.has_manual_timing() is False

    # 2. async_will_remove_from_hass() releases hub manual timing tracking.
    assert cover_a.begin_manual_timing(owner) is True
    assert hub.has_manual_timing() is True
    await cover_a.async_will_remove_from_hass()
    assert cover_a._manual_timing_owner is None
    assert hub.has_manual_timing() is False

    # 3. hub.cleanup() clears manual timing owners.
    assert cover_b.begin_manual_timing(owner) is True
    assert hub.has_manual_timing() is True
    hub.cleanup()
    assert hub.has_manual_timing() is False
    cover_b._manual_timing_owner = None

    # 4. hub.active_cover blocks begin_manual_timing() even without _calibrating flag.
    hub.active_cover = cover_a
    assert cover_b.begin_manual_timing(owner) is False
    hub.active_cover = None

    # 5. ready_cover() blocks sibling Cover B even if Cover A's _manual_timing_owner was set directly.
    cover_a._manual_timing_owner = owner
    with pytest.raises(ProfileError, match="calibration_busy"):
        ready_cover(hass, store, entry.entry_id, cover_b.entity_id)
    cover_a._manual_timing_owner = None


async def test_batch_calibration_blocks_panel_and_repairs_while_allowing_sequential_calibrate_cover(hass, plant):
    """hub.is_batch_running blocks panel & Repairs between covers without breaking CalibrateAllCoversButtonEntity."""
    entry = plant.entries[0]
    plant.gateways[0].config_entry = entry
    cover_a, cover_b = plant.covers[0], plant.covers[1]
    store = get_store(hass, entry.entry_id)
    hub = cover_a.calibration_hub

    gen = hub.begin_batch()
    try:
        assert hub.active_cover is None and hub.is_batch_running is True
        assert cover_a.native_calibration_busy() is True
        assert cover_b.native_calibration_busy() is True
        assert cover_a.begin_manual_timing("repair_flow") is False
        with pytest.raises(ProfileError, match="calibration_busy"):
            ready_cover(hass, store, entry.entry_id, cover_b.entity_id)
        with pytest.raises(ProfileError, match="calibration_busy"):
            await write_profile(hass, message(plant))

        # Sequential calibrate_cover calls issued by CalibrateAllCoversButtonEntity still succeed!
        with (
            patch.object(cover_a, "_calibration_run", AsyncMock(side_effect=[14.0, 20.0, 21.0])),
            patch("custom_components.myhome.cover.CALIBRATION_SETTLE", 0),
        ):
            res = await cover_a.async_calibrate()
        assert res["down"] == 20.0 and res["up"] == 21.0
    finally:
        hub.end_batch(gen)
    assert cover_a.native_calibration_busy() is False


async def test_persist_calibration_wraps_oserror_and_profile_error_into_ha_error(hass, plant):
    """Real _persist_calibration() wraps (OSError, ProfileError) into HomeAssistantError without swallowing ServiceValidationError."""
    entry = plant.entries[0]
    plant.gateways[0].config_entry = entry
    cover = plant.covers[0]
    store = get_store(hass, entry.entry_id)

    # 1. Real ProfileStorage WriteError -> OSError -> wrapped in HomeAssistantError.
    with patch.object(
        store.store,
        "_async_write_data",
        AsyncMock(side_effect=OSError("disk full")),
    ):
        with pytest.raises(HomeAssistantError, match="could not save cover travel times") as exc_set_os:
            await cover.async_set_travel_time(travel_time_down=20.0, travel_time_up=21.0)
        assert isinstance(exc_set_os.value.__cause__, OSError)

        with pytest.raises(HomeAssistantError, match="could not save cover travel times") as exc_reset_os:
            await cover.async_reset_travel_time()
        assert isinstance(exc_reset_os.value.__cause__, OSError)

    # Also verify real WriteError inside ProfileStorage._async_write_data -> OSError -> HomeAssistantError.
    with patch(
        "homeassistant.helpers.storage.Store._async_write_data",
        AsyncMock(side_effect=WriteError("readonly fs")),
    ):
        with pytest.raises(HomeAssistantError, match="could not save cover travel times") as exc_write_err:
            await cover.async_set_travel_time(travel_time_down=20.0, travel_time_up=21.0)
        assert isinstance(exc_write_err.value.__cause__, OSError)

    # 2. Real ProfileError("target_not_found") from write_native_timing() -> wrapped in HomeAssistantError.
    stale_entry = SimpleNamespace(entry_id=entry.entry_id)
    plant.gateways[0].config_entry = stale_entry
    try:
        with pytest.raises(HomeAssistantError, match="could not save cover travel times") as exc_prof:
            await cover.async_set_travel_time(travel_time_down=20.0, travel_time_up=21.0)
        assert isinstance(exc_prof.value.__cause__, ProfileError)
    finally:
        plant.gateways[0].config_entry = entry

    # 3. ServiceValidationError (panel_timing_managed) is NOT swallowed or downgraded.
    await write_profile(hass, message(plant))
    with pytest.raises(ServiceValidationError) as exc_managed:
        await write_native_timing(hass, entry, cover, {"down": 20.0, "up": 21.0, "source": "manual"})
    assert exc_managed.value.translation_key == "panel_timing_managed"
    with pytest.raises(ServiceValidationError) as exc_managed_persist:
        await cover._persist_calibration({"down": 20.0, "up": 21.0, "source": "manual"})
    assert exc_managed_persist.value.translation_key == "panel_timing_managed"


async def test_saving_panel_session_with_pending_close_blocks_native_repairs_and_batch(
    hass, calibration
):
    """Post-#1101 saving+close_asked keeps blocking native calibration, manual timing, and batch runs."""
    from custom_components.myhome.button import CalibrateAllCoversButtonEntity
    from custom_components.myhome.const import SERVICE_CALIBRATE_COVER
    from custom_components.myhome.cover import _panel_session_holds_bus, _release_idle_panel_session

    cal = calibration
    session = cal.session
    entry = cal.plant.entries[0]
    gateway = cal.plant.gateways[0]
    gateway.config_entry = entry
    cover_a, cover_b = cal.plant.covers[0], cal.plant.covers[1]
    store = session.store
    hub = cover_a.calibration_hub

    # Drive the real panel session to review.
    await act(cal, "open")
    assert cal.queue[-1][1]()
    bus(cal, "*2*1*11##")
    cal.clock[0] += 20
    await act(cal, "endpoint")
    bus(cal, "*2*0*11##")
    await act(cal, "close")
    assert cal.queue[-1][1]()
    bus(cal, "*2*2*11##")
    cal.clock[0] += 21
    await act(cal, "endpoint")
    bus(cal, "*2*0*11##")
    assert session.phase == "review"

    # Hold save_profiles BEFORE store.lock is acquired so store.lock.locked() is False,
    # reproducing the exact race window where only _panel_session_holds_bus() protects the bus.
    gate, entered = asyncio.Event(), asyncio.Event()
    real_save_profiles = session.save_profiles

    async def _slow_save(msg):
        entered.set()
        await gate.wait()
        return await real_save_profiles(msg)

    session.save_profiles = _slow_save
    save_task = asyncio.ensure_future(
        session.action({"action": "save", "name": "InFlight", "sequence": session.sequence})
    )
    await entered.wait()

    # Cancel/close while saving: close_asked is queued, active flips False, closed stays False.
    session.close("cancelled", send_stop=False)
    assert session.phase == "saving"
    assert session.writing is not None
    assert session.close_asked == ("cancelled", False)
    assert session.active is False
    assert session.closed is False
    assert session.reservation.pending is False
    assert store.lock.locked() is False

    try:
        assert _panel_session_holds_bus(session) is True
        assert cover_a.is_panel_calibration_busy() is True
        assert cover_b.is_panel_calibration_busy() is True
        assert cover_a.begin_manual_timing("repair_flow") is False
        assert cover_b.begin_manual_timing("repair_flow") is False

        # Releasing idle sessions MUST be a strict no-op while saving.
        cover_a.release_interrupted_panel_session()
        cover_b.release_interrupted_panel_session()
        assert session.closed is False
        assert store.calibration is session

        for target in (cover_a, cover_b):
            with pytest.raises(ServiceValidationError) as exc_cal:
                await target.async_calibrate()
            assert exc_cal.value.translation_key == "panel_timing_managed"
            with pytest.raises(ServiceValidationError) as exc_set:
                await target.async_set_travel_time(travel_time_down=20.0, travel_time_up=21.0)
            assert exc_set.value.translation_key == "panel_timing_managed"
            with pytest.raises(ServiceValidationError) as exc_reset:
                await target.async_reset_travel_time()
            assert exc_reset.value.translation_key == "panel_timing_managed"

        # Pressing Calibrate all covers MUST return early without flipping hub.is_batch_running.
        called: list[str] = []

        async def _fake_calibrate(call):
            called.append(str(call.data.get("entity_id")))

        hass.services.async_register(DOMAIN, SERVICE_CALIBRATE_COVER, _fake_calibrate)
        btn_all = CalibrateAllCoversButtonEntity(hass=hass, config_entry=entry, gateway=gateway)
        with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
            await btn_all.async_press()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hub.is_batch_running is False
        assert called == []
        mock_notify.assert_called_once()
        assert "already in progress" in mock_notify.call_args.args[1]
        assert session.closed is False
        assert store.calibration is session
    finally:
        gate.set()
        with pytest.raises(ProfileError, match="calibration_expired"):
            await save_task

    assert session.closed is True
    assert session.phase == "cancelled"
    assert store.calibration is None
    assert cover_a.is_panel_calibration_busy() is False
    assert cover_b.is_panel_calibration_busy() is False

    # Non-interrupted sessions (e.g. saved/cancelled with closed=False) are never closed by _release_idle_panel_session.
    closed_calls: list[tuple[str, bool]] = []
    non_interrupted = SimpleNamespace(
        active=False,
        closed=False,
        phase="saved",
        writing=None,
        reservation=SimpleNamespace(pending=False),
        close=lambda reason="cancelled", *, send_stop=True: closed_calls.append((reason, send_stop)),
    )
    _release_idle_panel_session(non_interrupted)
    assert closed_calls == []


async def test_calibrate_all_button_guards_active_repairs_native_and_panel_calibrations(hass, plant):
    """CalibrateAllCoversButtonEntity.async_press() refuses to start a batch while Repairs, native, or panel owns the gateway."""
    from custom_components.myhome.button import (
        CalibrateAllCoversButtonEntity,
        _is_gateway_calibration_busy,
    )
    from custom_components.myhome.const import SERVICE_CALIBRATE_COVER

    entry = plant.entries[0]
    gateway = plant.gateways[0]
    gateway.config_entry = entry
    cover_a, cover_b = plant.covers[0], plant.covers[1]
    store = get_store(hass, entry.entry_id)
    hub = cover_a.calibration_hub

    called: list[str] = []

    async def _fake_calibrate(call):
        called.append(str(call.data.get("entity_id")))

    hass.services.async_register(DOMAIN, SERVICE_CALIBRATE_COVER, _fake_calibrate)
    btn_all = CalibrateAllCoversButtonEntity(hass=hass, config_entry=entry, gateway=gateway)

    # 1. Active Repairs Guided Start -> Stop manual timing blocks batch start and leaves Repairs untouched.
    repair_owner = object()
    assert cover_a.begin_manual_timing(repair_owner) is True
    try:
        assert hub.has_manual_timing() is True
        with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
            await btn_all.async_press()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hub.is_batch_running is False
        assert called == []
        mock_notify.assert_called_once()
        assert "already in progress" in mock_notify.call_args.args[1]
        assert cover_a._manual_timing_owner is repair_owner
        assert hub.has_manual_timing(exclude_owner=repair_owner) is False
    finally:
        cover_a.end_manual_timing(repair_owner)

    # 2. Active single-cover native calibration or queued cover blocks batch start.
    hub.active_cover = cover_a
    try:
        with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
            await btn_all.async_press()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hub.is_batch_running is False
        assert called == []
        mock_notify.assert_called_once()
    finally:
        hub.active_cover = None

    hub.queued_covers.add(cover_b)
    try:
        with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
            await btn_all.async_press()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hub.is_batch_running is False
        assert called == []
        mock_notify.assert_called_once()
    finally:
        hub.queued_covers.discard(cover_b)

    # 3. Active panel calibration session (store.calibration) blocks batch start.
    session, _queue = await _start_panel_session(hass, plant, index=0)
    try:
        with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
            await btn_all.async_press()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hub.is_batch_running is False
        assert called == []
        mock_notify.assert_called_once()

        # Interrupted WITH pending stop reservation still blocks batch start.
        session.reservation.dispatched()
        session.interrupt("unexpected_movement", send_stop=False)
        assert session.active is False and session.reservation.pending is True
        with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
            await btn_all.async_press()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hub.is_batch_running is False
        assert called == []
        mock_notify.assert_called_once()

        # Interrupted at rest (no pending reservation, not saving) does NOT block batch start.
        session.reservation.completed()
        assert session.phase == "interrupted" and not session.closed and not session.reservation.pending
        assert _is_gateway_calibration_busy(hass, entry.entry_id, hub) is False
        with patch("custom_components.myhome.button.persistent_notification.async_create"):
            await btn_all.async_press()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert set(called) == {cover_a.entity_id, cover_b.entity_id}
        assert hub.is_batch_running is False
    finally:
        session.close("cancelled", send_stop=False)
        session.reservation.completed()

    # 4. Cover-level fallback in store.covers when store.calibration is None (e.g. cover._manual_timing_owner set).
    called.clear()
    assert store.calibration is None
    cover_a._manual_timing_owner = object()
    try:
        assert _is_gateway_calibration_busy(hass, entry.entry_id, hub) is True
        with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
            await btn_all.async_press()
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hub.is_batch_running is False
        assert called == []
        mock_notify.assert_called_once()
    finally:
        cover_a._manual_timing_owner = None
    assert _is_gateway_calibration_busy(hass, entry.entry_id, hub) is False
