"""The panel's measurement of a cover and its actuator lock (WHO 14).

- A locked cover is refused at the start (`actuator_locked`), in every mode, on the lock state the cover already has.
- A lock during the session ends it (`actuator_locked`): nothing measured is kept, one Stop; the unlock restarts nothing.
"""
import asyncio
from unittest.mock import MagicMock, patch

import pytest
from OWNd.message import OWNMessage

from custom_components.myhome.actuator_lock import ActuatorLockManager
from custom_components.myhome.cover_calibration import begin
from custom_components.myhome.cover_profiles import ProfileError, get_store
from tests.test_cover_calibration_base import (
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
