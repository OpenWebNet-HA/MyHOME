"""The panel's measurement of a cover and its actuator lock (WHO 14), its place in `is_calibrating`, the guided
measurement of the Repairs.

- A locked cover is refused at the start (`actuator_locked`), in every mode, on the lock state the cover already has.
- A lock during the session ends it (`actuator_locked`): nothing measured is kept, one Stop; the unlock restarts nothing.
- `MyHOMECover.is_calibrating` holds while the panel's session is active on the cover, and only then.
- The panel's session and the Repairs' guided measurement exclude each other.
"""
import asyncio
from unittest.mock import MagicMock, patch

import pytest
from OWNd.message import OWNMessage

from custom_components.myhome.actuator_lock import ActuatorLockManager
from custom_components.myhome.cover_calibration import begin
from custom_components.myhome.cover_profiles import ProfileError, get_store
from custom_components.myhome.repairs import CoverManualCalibrationRepairFlow
from tests.test_cover_calibration_base import (
    LOWER,
    RISE,
    STOP,
    act,
    bus,
    homing,
    opening,
    runs,
    written,
)
from tests.test_cover_calibration_base import base as base_fixture
from tests.test_cover_profiles import plant as plant_fixture

plant = plant_fixture
base = base_fixture
LOCK, UNLOCK = "*14*0*11##", "*14*1*11##"
CLOCK = "custom_components.myhome.cover_calibration.monotonic"


def locks(cover):
    """The gateway's WHO 14 tracking, as every gateway handler has one, with `cover` registered."""
    gateway = cover._gateway_handler
    if not isinstance(getattr(gateway, "_actuator_locks", None), ActuatorLockManager):
        gateway._actuator_locks = ActuatorLockManager(gateway)
    gateway._actuator_locks.register(cover)
    return gateway._actuator_locks


def frame_14(cover, raw):
    """A WHO 14 frame read on the bus, through the gateway's lock tracking."""
    assert locks(cover).observe(OWNMessage.parse(raw))


def sent(cal, since):
    return [str(item[0]) for item in cal.queue[since:]]


def request(plant, **options):
    return {"id": 78, "entry_id": plant.entries[0].entry_id, "entity_id": plant.records[0].entity_id, "revision": 0,
            **options}


async def start(hass, plant, queue, **options):
    def enqueue(message, guard, lock):
        future = hass.loop.create_future()
        queue.append((message, guard, lock, future))
        return future

    for gateway in plant.gateways:
        gateway.async_queue_calibration = enqueue
    return await begin(hass, MagicMock(subscriptions={}), request(plant, **options))


# ── 1 · the start ───────────────────────────────────────────────────

MODES = {
    "basic": {"slats": True, "home": True},
    "times_only": {"slats": False},  # «Solo i tempi»: the guided session the panel starts after its own close.
    "guided": {},
    "one_direction": {"direction": "opening"},
    "automatic": {"mode": "automatic"},
    "geometry": {"mode": "geometry"},
}


@pytest.mark.parametrize("options", MODES.values(), ids=MODES.keys())
async def test_a_locked_cover_is_refused_at_the_start_in_every_mode(hass, plant, options):
    cover, queue = plant.covers[0], []
    frame_14(cover, LOCK)
    assert cover.actuator_locked is True
    with pytest.raises(ProfileError, match="actuator_locked"):
        await start(hass, plant, queue, **options)
    store = get_store(hass, plant.entries[0].entry_id)
    assert store.calibration is None and cover._calibration is None
    assert queue == [] and cover._gateway_handler.send.call_count == 0, "nothing asked of the bus: no status request"
    frame_14(cover, UNLOCK)
    session = await start(hass, plant, queue, **options)
    assert session.active
    session.close(send_stop=False)
    session.reservation.completed()


async def test_the_refusal_reads_only_the_lock_state_the_cover_has(hass, plant):
    """A lock never seen (None), or seen released, does not refuse; nothing is asked of the actuator to decide."""
    cover, queue = plant.covers[0], []
    assert cover.actuator_locked is None
    session = await start(hass, plant, queue, slats=True)
    session.close(send_stop=False)
    session.reservation.completed()
    cover.handle_actuator_lock(False)
    session = await start(hass, plant, queue, slats=True)
    session.close(send_stop=False)
    session.reservation.completed()
    assert queue == [] and cover._gateway_handler.send.call_count == 0


# ── 2 · a lock during the session ───────────────────────────────────


async def locked_now(cal):
    """The lock arrives now: the session ends with its reason, its Stop the only command after it."""
    since = len(cal.queue)
    frame_14(cal.cover, LOCK)
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "actuator_locked")
    assert cal.session.values == {} and cal.session.samples == {} and cal.session.provenance == {}
    assert cal.session.store.data["profiles"] == {}, "nothing written"
    assert sent(cal, since) == [STOP], "one Stop"
    assert not cal.cover.is_calibrating
    # The unlock restarts nothing, nor does a late status of the run.
    since = len(cal.queue)
    frame_14(cal.cover, UNLOCK)
    bus(cal, RISE)
    await asyncio.sleep(0)
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "actuator_locked")
    assert sent(cal, since) == []
    assert cal.cover.actuator_locked is False


@pytest.mark.parametrize("base", [{"slats": True, "home": True}], indirect=True)
async def test_a_lock_during_the_close_to_the_rest_ends_the_session(base):
    await homing(base)
    await locked_now(base)


@pytest.mark.parametrize("base", [{"slats": True, "home": True}], indirect=True)
async def test_a_lock_before_the_close_to_the_rest_starts_ends_the_session(base):
    """Its Stop still on its way: the close back never goes out, the lock's Stop is the only new command."""
    assert base.session.back_stage == "stopping"
    await locked_now(base)
    assert written(base) == STOP  # The rehoming's own Stop, queued before the lock.
    await asyncio.sleep(0)
    assert base.session.settle is None, "no pause, no close back"


async def test_a_lock_at_the_start_of_a_run_ends_the_session(base):
    await act(base, "open")
    assert written(base) == RISE and base.session.phase == "starting_open"
    await locked_now(base)


async def test_a_lock_during_a_run_ends_the_session(base):
    await opening(base)
    base.clock[0] += 8
    await locked_now(base)


async def test_a_lock_while_waiting_for_the_next_run_ends_the_session(base):
    await opening(base)
    base.clock[0] += 21.8
    await act(base, "endpoint")
    bus(base, STOP)
    assert base.session.phase == "confirm_open" and base.session.values
    await locked_now(base)


@pytest.mark.parametrize("base", [{"slats": True}, {"slats": False}], indirect=True)
async def test_a_lock_in_review_or_before_the_lift_run_ends_the_session(base):
    await runs(base)
    assert base.session.phase in {"confirm_lift", "review"}
    await locked_now(base)


async def test_a_lock_on_another_cover_changes_nothing(base, plant):
    other = plant.covers[1]
    await opening(base)
    since = len(base.queue)
    locks(other).observe(OWNMessage.parse("*14*0*12##"))
    assert other.actuator_locked is True
    assert base.session.phase == "opening" and sent(base, since) == []


async def test_a_lock_already_known_again_does_not_end_a_finished_session_twice(base):
    """A repeated lock frame: the session already ended, nothing more is written."""
    await opening(base)
    frame_14(base.cover, LOCK)
    since = len(base.queue)
    frame_14(base.cover, LOCK)
    assert sent(base, since) == []


async def test_repeating_after_a_lock_while_still_locked_is_refused_by_the_same_check(hass, base, plant):
    """«Ripeti questo passo» on the panel starts the measurement again: the same start, refused while locked."""
    await opening(base)
    frame_14(base.cover, LOCK)
    base.session.close()  # The panel cancels the ended session before starting again.
    base.session.reservation.completed()
    with patch(CLOCK, side_effect=lambda: base.clock[0]), pytest.raises(ProfileError, match="actuator_locked"):
        await begin(hass, MagicMock(subscriptions={}), {**base.request, "id": 79, "home": True})
    frame_14(base.cover, UNLOCK)
    with patch(CLOCK, side_effect=lambda: base.clock[0]):
        session = await begin(hass, MagicMock(subscriptions={}), {**base.request, "id": 80, "home": True})
    assert session.phase == "rehoming"
    session.close()
    session.reservation.completed()


# ── 3 · `is_calibrating` ────────────────────────────────────────────


@pytest.mark.parametrize(("end", "reason"), [
    ("interrupted", "unexpected_movement"),
    ("cancelled", "cancelled"),
    ("error", "internal_error"),
    ("saved", None),
])
async def test_is_calibrating_while_the_panel_session_is_active_and_only_then(base, end, reason):
    cover = base.cover
    assert cover.is_calibrating, "from its start, at rest"
    await opening(base)
    assert cover.is_calibrating, "in a run"
    if end == "interrupted":
        bus(base, LOWER)
    elif end == "cancelled":
        await act(base, "cancel")
    elif end == "error":
        with patch.object(base.session, "bus_event", side_effect=RuntimeError("boom")):
            bus(base, STOP)
    else:
        base.clock[0] += 21.8
        await act(base, "endpoint")
        bus(base, STOP)
        await act(base, "close")
        assert base.queue[-1][1]()
        base.clock[0] += 1
        bus(base, LOWER)
        base.clock[0] += 21.2
        await act(base, "endpoint")
        bus(base, STOP)
        assert base.session.phase == "confirm_lift"
        await act(base, "open")
        assert written(base) == RISE
        base.clock[0] += 1
        bus(base, RISE)
        base.clock[0] += 4
        await act(base, "lift")
        await act(base, "save", name="Locked test")
    assert base.session.phase in {"interrupted", "cancelled", "saved"}
    assert base.session.reason == reason
    assert not cover.is_calibrating


async def test_is_calibrating_does_not_stop_the_session_itself(base):
    """The session's commands go through its own queue, never through the cover's commands that read the flag."""
    await opening(base)
    assert base.cover.is_calibrating
    base.clock[0] += 21.8
    await act(base, "endpoint")
    await act(base, "close")
    assert str(base.queue[-1][0]) == LOWER and base.queue[-1][1]()
    assert base.session.phase == "starting_close"


async def test_an_outside_command_still_ends_the_session_and_runs(base):
    """As today: Home Assistant's own command ends the panel's session first, then moves the cover."""
    await opening(base)
    base.clock[0] += 8
    cover = base.cover
    await cover.async_set_cover_position(position=40)
    assert (base.session.phase, base.session.reason) == ("interrupted", "external_command")
    assert cover._gateway_handler.send.await_count >= 1, "the cover's own command went to the bus"
    cover._cancel_stop_task()


async def test_the_native_calibration_is_refused_while_the_panel_session_is_active(base):
    from homeassistant.exceptions import HomeAssistantError
    with pytest.raises(HomeAssistantError):
        await base.cover.async_calibrate()


# ── 3 · the Repairs' guided measurement ─────────────────────────────


def repairs_flow(hass):
    flow = CoverManualCalibrationRepairFlow({})
    flow.hass, flow.handler, flow.flow_id = hass, "myhome", "repairs-flow"
    return flow


async def test_the_repairs_measurement_does_not_start_during_the_panel_session(hass, base):
    flow = repairs_flow(hass)
    result = flow._preflight_motion(base.cover)
    assert result["type"] == "abort" and result["reason"] == "calibration_in_progress"
    assert base.cover._manual_timing_owner is None
    assert base.session.phase == "confirm_closed", "the session goes on"
    base.session.interrupt("stopped", send_stop=False)
    assert flow._preflight_motion(base.cover) is None, "an ended session no longer holds the cover"
    flow._restore_manual_timing()


async def test_the_panel_session_does_not_start_while_the_repairs_hold_the_cover(hass, plant):
    cover, queue = plant.covers[0], []
    flow = repairs_flow(hass)
    assert flow._preflight_motion(cover) is None
    assert cover._manual_timing_owner is flow and cover.is_calibrating
    with pytest.raises(ProfileError, match="calibration_busy"):
        await start(hass, plant, queue, slats=True)
    assert queue == []
    flow._restore_manual_timing()
    session = await start(hass, plant, queue, slats=True)
    assert session.active and cover.is_calibrating
    session.close(send_stop=False)
    session.reservation.completed()
    assert not cover.is_calibrating
