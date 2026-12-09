"""The panel's measurement of a cover and its actuator lock (WHO 14), its place in `is_calibrating`, the guided
measurement of the Repairs, and two kinds of bus frames it reads before the cover does.

- A locked cover is refused at the start (`actuator_locked`), in every mode, on the lock state the cover already has.
- A lock during the session ends it (`actuator_locked`): nothing measured is kept, one Stop; the unlock restarts nothing.
- `MyHOMECover.is_calibrating` holds while the panel's session is active on the cover, and only then.
- The panel's session and the Repairs' guided measurement exclude each other.
- With WHO 14 tracking a command translation standing for a missing status (#1054) still reaches the session.
- The Dimension 10 stop frames of a timed cover (#1043) neither end, date nor interrupt a run: the stop status that comes
  with them decides.
"""
import asyncio
from types import SimpleNamespace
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
    fire,
    homing,
    opening,
    runs,
    written,
)
from tests.test_cover_calibration_base import base as base_fixture
from tests.test_cover_profiles import plant as plant_fixture
from tests.test_cover_translation import Relay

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


@pytest.mark.parametrize("with_stop_echo", [False, True], ids=["without_stop_echo", "with_stop_echo"])
async def test_interrupted_at_rest_panel_session_closes_on_repairs_without_rearming_reservation(
    hass, base, with_stop_echo
):
    """Closing an interrupted-at-rest session on Repairs takeover prevents re-arming the 600 s reservation."""
    store = base.session.store
    base.cover._gateway_handler.config_entry = base.plant.entries[0]
    base.session.interrupt("stopped", send_stop=False)
    assert base.session.phase == "interrupted"
    assert not base.session.closed
    assert not base.session.reservation.pending
    assert base.cover._calibration is base.session and store.calibration is base.session

    since = len(base.queue)
    flow = repairs_flow(hass)
    assert flow._preflight_motion(base.cover) is None
    assert sent(base, since) == [], "closing an idle interrupted session must not send Stop"
    assert base.session.closed is True
    assert base.session.phase == "cancelled" and base.session.reason == "cancelled"
    assert base.cover._calibration is None and store.calibration is None

    # Subsequent Repairs motion must not re-arm the 600 s reservation, with or without stop echo.
    bus(base, LOWER)
    if with_stop_echo:
        bus(base, STOP)
    assert base.session.reservation.pending is False
    assert base.cover.is_panel_calibration_busy() is False
    base.cover._check_panel_timing_owner()
    assert store.calibration is None

    flow._restore_manual_timing()
    saved = await base.cover.async_set_travel_time(travel_time_down=18.5, travel_time_up=19.2)
    assert saved["down"] == 18.5 and saved["up"] == 19.2
    assert store.data["native_fallbacks"][str(base.cover._device_id)]["down"] == 18.5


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


# ── 4.1 · WHO 14 tracking and a run started only by its translation ──
# Upstream #1054: on an F461 the basic actuators may report a start with the command translation alone
# (`*2*1000#1*WHERE##`), no `*2*1*WHERE##`. The relay delivers it, a grace later, as the movement it stands for; with
# WHO 14 tracking (every gateway handler has it) the cover discards it as no proof of motion. The session must still
# read it, or its run never starts and ends in `start_timeout`.


async def test_with_lock_tracking_the_session_starts_its_run_on_the_translation_alone(hass, base):
    cal = base
    locks(cal.cover)
    assert cal.cover._has_lock_tracking()
    relay = Relay(hass, cal.clock)
    relay.relay.deliver = cal.cover.handle_event
    await act(cal, "open")
    assert written(cal) == RISE
    for raw in ("*2*1000#0*11##", "*2*1000#1*11##"):  # As the F461 + F411/2 put them on the monitor.
        cal.clock[0] += .05
        relay.send(raw)
    arrived = cal.clock[0]
    assert cal.session.phase == "starting_open"
    relay.release("11")
    assert cal.session.phase == "opening", "not left to start_timeout"
    assert cal.session.started_at == pytest.approx(arrived), "dated when the translation arrived"
    assert cal.session.deadline._args == (cal.session.travel_reason,)
    # The cover itself still waits for a real status (upstream): the translation moved nothing of its own.
    assert not cal.cover.is_opening and cal.cover._move_start_time is None
    cal.clock[0] = arrived + 21.8
    bus(cal, STOP)  # The actuator's own stop at the top.
    assert cal.session.phase == "confirm_open" and cal.session.values["opening_time"] == 21.8
    relay.relay.close()


async def test_with_lock_tracking_a_known_lock_keeps_its_translations_from_the_session(hass, base):
    """A locked actuator answers with the translations alone and does not move: the session has already ended."""
    cal = base
    relay = Relay(hass, cal.clock)
    relay.relay.deliver = cal.cover.handle_event
    await act(cal, "open")
    assert written(cal) == RISE
    relay.send(LOCK)
    frame_14(cal.cover, LOCK)
    relay.send("*2*1000#1*11##")
    assert relay.held() == []
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "actuator_locked")
    relay.relay.close()


# ── 4.2 · the Dimension 10 stop frames of a timed cover (upstream #1043, #1044) ─
# A timed cover whose actuator speaks Dimension 10 reports each stop twice: `*2*0*WHERE##` and
# `*#2*WHERE*10*10*LEVEL*000*0##` (tests/fixtures/traces/issue_1043_f461_timed_dim10_2026-11-29). The session reads
# them before the cover pairs them (`_consume_stop_pair_companion`).

DIM10_STOP = "*#2*11*10*10*0*000*0##"


async def test_the_gateways_stop_pair_before_the_movement_changes_nothing(base):
    """The pair around our Up (the #1043 trace: translation, Dimension 10 stop, plain stop, then the movement)."""
    cal = base
    await act(cal, "open")
    assert written(cal) == RISE
    for raw in ("*2*1000#0*11##", DIM10_STOP, STOP, "*2*1000#1*11##"):
        cal.clock[0] += .05
        bus(cal, raw)
    assert cal.session.phase == "starting_open"
    cal.clock[0] += .05
    bus(cal, "*#2*11*10*11*0*000*0##")  # The movement, in Dimension 10 first.
    anchor = cal.clock[0]
    bus(cal, RISE)
    assert cal.session.phase == "opening" and cal.session.started_at == anchor
    assert cal.session.reason is None


async def test_a_still_covers_dimension_10_stop_changes_nothing_while_waiting(base):
    cal = base
    await opening(cal)
    cal.clock[0] += 21.8
    bus(cal, STOP)
    assert cal.session.phase == "confirm_open"
    values = dict(cal.session.values)
    for raw in (DIM10_STOP, STOP, DIM10_STOP):  # The echo of the session's own Stop, a reply to a status sweep.
        cal.clock[0] += .1
        bus(cal, raw)
    assert (cal.session.phase, cal.session.reason, cal.session.values) == ("confirm_open", None, values)


@pytest.mark.parametrize("seconds", [0.5, 21.8], ids=["right_after_the_start", "at_the_end_stop"])
async def test_a_dimension_10_stop_in_a_run_changes_nothing_the_stop_status_decides(base, seconds):
    """Its status is 10, not the stop status (0): it is neither «already there», nor the run's end, nor foreign. The
    stop status that follows it decides: at once after the start the cover was already there, at the end stop the run
    is over."""
    cal = base
    await opening(cal)
    cal.clock[0] += seconds
    bus(cal, DIM10_STOP)
    assert (cal.session.phase, cal.session.reason, cal.session.motor_stopped) == ("opening", None, False)
    assert "opening_time" not in cal.session.values
    cal.clock[0] += .065
    bus(cal, STOP)
    if seconds < 2:
        assert (cal.session.phase, cal.session.reason) == ("confirm_closed", "already_at_end")
    else:
        assert cal.session.phase == "confirm_open"
        assert cal.session.values["opening_time"] == pytest.approx(21.865, abs=.01), "dated by the stop status"


async def test_a_dimension_10_stop_without_its_stop_status_ends_the_run_at_its_deadline(base):
    """No stop status after it: as in any run without one, the run's deadline ends it (`travel_timeout`)."""
    cal = base
    await opening(cal)
    cal.clock[0] += 21.8
    bus(cal, DIM10_STOP)
    deadline = cal.session.deadline
    assert cal.session.phase == "opening" and not deadline.cancelled()
    assert deadline._args == (cal.session.travel_reason,) == ("travel_timeout",)
    fire(deadline)
    assert (cal.session.phase, cal.session.reason, cal.session.values) == ("interrupted", "travel_timeout", {})


async def test_the_basic_calibration_succeeds_with_the_frames_of_issue_1043(base):
    """The exact sequence of the #1043 trace (F461, a timed cover whose actuator speaks Dimension 10), at the start
    and at the end of a run, each frame at its own offset from the command: the ascent mirrored, the descent as
    captured."""
    cal = base

    def replay(sent_at, frames):
        for offset, raw in frames:
            cal.clock[0] = sent_at + offset
            bus(cal, raw)

    await act(cal, "open")
    assert written(cal) == RISE
    sent_at = cal.clock[0]
    replay(sent_at, [(.065, "*2*1000#0*11##"), (.090, "*#2*11*10*10*0*000*0##"), (.139, STOP), (.186, "*2*1000#1*11##"),
            (.226, "*#2*11*10*11*0*000*0##"), (.299, RISE)])
    assert cal.session.phase == "opening"
    started = cal.session.started_at
    replay(sent_at, [(33.512, "*#2*11*10*10*100*000*0##"), (33.577, STOP)])
    assert cal.session.phase == "confirm_open"
    assert started == pytest.approx(sent_at + .226), "dated by the first movement, in Dimension 10"
    await act(cal, "close")
    assert written(cal) == LOWER
    sent_at = cal.clock[0]
    replay(sent_at, [(.065, "*2*1000#0*11##"), (.090, "*#2*11*10*10*100*000*0##"), (.139, STOP), (.186, "*2*1000#2*11##"),
            (.226, "*#2*11*10*12*100*000*0##"), (.299, LOWER)])
    assert cal.session.phase == "closing"
    started = cal.session.started_at
    replay(sent_at, [(33.512, "*#2*11*10*10*0*000*0##"), (33.577, STOP)])
    assert (cal.session.phase, cal.session.reason) == ("confirm_lift", None)
    assert started == pytest.approx(sent_at + .226)
    # The actuator's own stop status ends each run: 33.577 - 0.226 s after the command, as in the trace.
    assert cal.session.values == {"opening_time": pytest.approx(33.35, abs=.01), "closing_time": pytest.approx(33.35, abs=.01)}
    assert {d: cal.session.provenance[d]["ended_by"] for d in ("opening", "closing")} == {
        "opening": "bus_stop", "closing": "bus_stop"}


@pytest.mark.parametrize(("run", "outcome"), [
    ("opening", ("interrupted", "unexpected_movement")),  # The other direction.
    ("closing", ("closing", None)),  # Its own direction: the run goes on.
])
async def test_a_dimension_10_closing_status_in_a_run_is_a_movement_never_a_lock(base, run, outcome):
    """`*#2*WHERE*10*12*…##` is «closing» (its status field, #1043); a lock is the info field, the last (12/13, #1052).
    The session reads the status as any movement; the lock reaches it only through `handle_actuator_lock`."""
    cal = base
    await opening(cal)
    if run == "closing":
        cal.clock[0] += 21.8
        bus(cal, STOP)
        await act(cal, "close")
        assert written(cal) == LOWER
        cal.clock[0] += 1
        bus(cal, LOWER)
    cal.clock[0] += 5
    bus(cal, "*#2*11*10*12*40*000*0##")
    assert (cal.session.phase, cal.session.reason) == outcome
    assert cal.cover.actuator_locked is not True


async def test_a_dimension_10_lock_in_a_run_ends_it_as_a_lock(base):
    """The info field 13 (locked, #1052) on a Dimension 10 stop: the frame itself changes nothing in the session, the
    lock the cover reads from it ends the run (`actuator_locked`)."""
    cal = base
    locks(cal.cover)
    await opening(cal)
    cal.clock[0] += 5
    since = len(cal.queue)
    bus(cal, "*#2*11*10*10*40*000*13##")
    assert cal.cover.actuator_locked is True
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "actuator_locked")
    assert sent(cal, since) == [STOP]


async def test_a_guided_run_is_dated_by_the_plain_stop_only(hass, plant):
    """The guided session of one direction: the Dimension 10 stop does not date the run (`motor_stopped`)."""
    queue, clock = [], [100.0]
    with patch(CLOCK, side_effect=lambda: clock[0]):
        session = await start(hass, plant, queue, direction="opening")
        cal = SimpleNamespace(session=session, cover=plant.covers[0], queue=queue, clock=clock)
        await act(cal, "open")
        assert cal.queue[-1][1]()
        clock[0] += 1
        bus(cal, RISE)
        clock[0] += 20
        bus(cal, DIM10_STOP)
        assert not session.motor_stopped and session.stopped_elapsed is None
        session.close(send_stop=False)
        session.reservation.completed()
