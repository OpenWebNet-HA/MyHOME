"""A stop status from the bus in a run the operator confirms dates the run instead of ending it."""
import asyncio

import pytest
import voluptuous as vol
from OWNd.message import OWNMessage

from custom_components.myhome.cover_profile_provenance import EVIDENCE, PROVENANCE
from custom_components.myhome.cover_profiles import ProfileError, read_profile
from tests.test_cover_calibration_geometry import GAP, LIFT, endpoint, lift, review, start
from tests.test_cover_calibration_geometry import geometry as geometry_fixture
from tests.test_cover_profiles import plant as plant_fixture
from tests.test_panel_cover_calibration import act, automatic_next, automatic_run, bus
from tests.test_panel_cover_calibration import calibration as calibration_fixture

plant = plant_fixture
calibration = calibration_fixture
geometry = geometry_fixture

STOP, RAISE, LOWER = "*2*0*11##", "*2*1*11##", "*2*2*11##"


async def opening_run(cal):
    """Guided: confirm closed, the worker sends Raise, the actuator reports it 2 s later."""
    await act(cal, "open")
    assert cal.queue[-1][1]()
    cal.clock[0] += 2
    bus(cal, RAISE)
    assert cal.session.phase == "opening"


async def closing_run(cal):
    await act(cal, "close")
    assert cal.queue[-1][1]()
    cal.clock[0] += 3
    bus(cal, LOWER)
    assert cal.session.phase == "closing"


def commands(cal):
    return [str(item[0]) for item in cal.queue]


# Guided timing (base session).

async def test_stop_before_the_confirmation_dates_the_run_and_the_press_records_it(hass, calibration):
    cal = calibration
    await opening_run(cal)
    sequence = cal.session.sequence
    cal.clock[0] += 21.004
    bus(cal, STOP)  # The actuator's own end-of-travel stop.
    view = cal.session.view()
    assert (view["phase"], view["reason"], view["motor_stopped"], view["stopped_elapsed"]) == ("opening", None, True, 21.0)
    assert cal.session.sequence == sequence + 1  # Published to every reader.
    assert cal.session.values == {} and cal.session.deadline is not None and not cal.session.deadline.cancelled()
    cal.clock[0] += 1.7  # The operator's reaction is not added.
    bus(cal, STOP)  # A repeated stop status changes nothing.
    assert cal.session.stopped_elapsed == 21.0 and cal.session.sequence == sequence + 1
    await act(cal, "endpoint")
    assert cal.session.values == {"opening_time": 21.0}
    assert cal.session.provenance["opening"]["ended_by"] == "bus_stop"
    view = cal.session.view()
    assert (view["phase"], view["motor_stopped"], view["stopped_elapsed"]) == ("confirm_open", False, None)
    assert cal.cover.current_cover_position == 100
    assert commands(cal)[-1] == STOP  # Stop is still written, as after every confirmation.


async def test_confirmation_before_the_stop_keeps_the_press_time(hass, calibration):
    cal = calibration
    await opening_run(cal)
    cal.clock[0] += 20.5
    await act(cal, "endpoint")
    cal.clock[0] += .8
    bus(cal, STOP)  # Arrives after the confirmation: ignored.
    assert cal.session.phase == "confirm_open" and cal.session.values == {"opening_time": 20.5}
    assert cal.session.provenance["opening"]["ended_by"] == "press"
    assert cal.session.view()["motor_stopped"] is False


async def test_both_orders_in_one_measurement_save_their_evidence(hass, calibration):
    cal = calibration
    await opening_run(cal)
    cal.clock[0] += 20.5
    await act(cal, "endpoint")
    bus(cal, STOP)
    await closing_run(cal)
    cal.clock[0] += 40
    bus(cal, STOP)
    cal.clock[0] += 2
    await act(cal, "endpoint")
    assert cal.session.phase == "review"
    assert cal.session.values == {"opening_time": 20.5, "closing_time": 40.0}
    await act(cal, "save", name="Measured")
    profile = (await read_profile(hass, cal.session.entry_id, cal.cover.entity_id))["profiles"][0]
    assert {direction: meta["ended_by"] for direction, meta in profile["provenance"].items()} == {
        "opening": "press", "closing": "bus_stop"}
    assert cal.cover._travel_time_down == 40


@pytest.mark.parametrize("frame", [LOWER, RAISE], ids=["opposite", "same_direction"])
async def test_movement_after_the_stop_still_interrupts(calibration, frame):
    cal = calibration
    await opening_run(cal)
    cal.clock[0] += 10
    bus(cal, STOP)
    bus(cal, frame)  # A wall switch or a scenario moves the cover again.
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "unexpected_movement")
    assert cal.session.values == {} and cal.session.view()["motor_stopped"] is False
    with pytest.raises(ProfileError, match="calibration_step"):
        await act(cal, "endpoint")


async def test_opposite_movement_without_a_stop_still_interrupts(calibration):
    cal = calibration
    await opening_run(cal)
    cal.clock[0] += 20.5
    await act(cal, "endpoint")
    await closing_run(cal)
    bus(cal, RAISE)
    assert cal.session.reason == "unexpected_movement"


async def test_no_confirmation_after_the_stop_ends_in_the_travel_timeout(calibration):
    cal = calibration
    await opening_run(cal)
    cal.clock[0] += 18
    bus(cal, STOP)
    cal.session.deadline._run()
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "travel_timeout")
    assert cal.session.values == {} and cal.session.stopped_elapsed is None


async def test_operator_stop_after_the_motor_stop_still_discards_the_run(calibration):
    cal = calibration
    await opening_run(cal)
    cal.clock[0] += 18
    bus(cal, STOP)
    await act(cal, "stop")
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "stopped")
    assert cal.session.view()["motor_stopped"] is False


@pytest.mark.parametrize("seconds", [59, 60.2, 65])
async def test_a_timer_actuator_stop_is_the_time_saved_when_not_confirmed_earlier(calibration, seconds):
    # The relay of a timer actuator (F411, 60 s by default) reports its release as the stop.
    cal = calibration
    await opening_run(cal)
    cal.clock[0] += seconds
    bus(cal, STOP)
    assert cal.session.phase == "opening"
    cal.clock[0] += 3
    await act(cal, "endpoint")
    assert cal.session.values == {"opening_time": seconds}
    assert cal.session.provenance["opening"]["ended_by"] == "bus_stop"


async def test_a_dimension_10_stop_neither_ends_nor_dates_the_run(calibration):
    """A timed cover whose actuator speaks Dimension 10 (#1043) reports its stop twice: `*#2*WHERE*10*10*…##` (state
    10), then the stop status. Only the stop status dates the run; the Dimension 10 one changes nothing."""
    cal = calibration
    await opening_run(cal)
    cal.clock[0] += 10
    bus(cal, "*#2*11*10*10*50*001*0##")
    assert (cal.session.phase, cal.session.reason, cal.session.motor_stopped) == ("opening", None, False)
    cal.clock[0] += .065
    bus(cal, STOP)
    assert cal.session.motor_stopped and cal.session.stopped_elapsed == pytest.approx(10.065, abs=.01)


def test_evidence_without_ended_by_stays_valid_and_unknown_values_are_refused():
    old = {"source": "guided", "recorded_at": "2026-09-15T11:00:00+00:00", "origin_unique_id": "abc"}
    assert EVIDENCE(old) == old
    assert PROVENANCE({"opening": old, "closing": {**old, "ended_by": "bus_stop"}})
    with pytest.raises(vol.Invalid):
        EVIDENCE({**old, "ended_by": "guess"})


# Guided geometry.

async def test_geometry_home_arrives_at_the_actuators_own_stop(hass, geometry):
    """A run to an end stop that times nothing ends at the actuator's stop, as the basic calibration's runs: no
    `motor_stopped` waiting for a press."""
    cal = geometry
    await start(cal)
    assert (cal.session.step, cal.session.phase) == ("home", "closing")
    cal.clock[0] += 9
    bus(cal, STOP)
    # The bus already reported the stop: no second stop status is awaited.
    view = cal.session.view()
    assert (view["step"], view["phase"], view["motor_stopped"], view["stopped_elapsed"]) == ("lift", "briefing", False, None)
    assert str(cal.queue[-1][0]) == STOP and cal.session.values == {}
    assert cal.cover.current_cover_position == 0
    cal.queue[-1][3].set_result(cal.clock[0])  # Its delivery, or a stop status after it, changes nothing.
    bus(cal, STOP)
    bus(cal, LOWER)  # A status of the run still on its way (a reply to a sweep sent before the stop): nothing.
    assert (cal.session.step, cal.session.phase, cal.session.view()["motor_stopped"]) == ("lift", "briefing", False)


async def test_geometry_full_runs_take_the_bus_stop_or_the_press(hass, geometry):
    cal = geometry
    await lift(cal)
    await act(cal, "reading", reading_cm=GAP)
    await endpoint(cal, 8)  # Reset, confirmed before its stop.
    assert cal.session.step == "opening"
    await start(cal)
    cal.clock[0] += 22
    bus(cal, STOP)  # The motor stops by itself at the top: the run is over, timed to that stop.
    assert cal.session.phase == "reading" and cal.session.values == {"opening_time": 22}
    assert cal.session.provenance["opening"]["ended_by"] == "bus_stop"
    await act(cal, "reading", reading_cm=200)
    await endpoint(cal, 20)  # Full descent confirmed before its stop.
    assert cal.session.values["closing_time"] == 20
    assert cal.session.provenance["closing"]["ended_by"] == "press"
    assert (cal.session.step, cal.session.phase) == ("half_open", "briefing")


async def test_geometry_lift_stop_before_the_press_still_interrupts(geometry):
    cal = geometry
    await endpoint(cal, 9)
    await start(cal)
    assert (cal.session.step, cal.session.phase) == ("lift", "opening")
    cal.clock[0] += LIFT - .5
    bus(cal, STOP)  # The edge-lifted press never came: a genuine early stop.
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "unexpected_stop")


async def test_geometry_opposite_movement_after_the_stop_still_interrupts(geometry):
    cal = geometry
    await lift(cal)
    await act(cal, "reading", reading_cm=GAP)
    await endpoint(cal, 8)
    await start(cal)
    cal.clock[0] += 60
    bus(cal, STOP)  # A relay timer: the timed ascent still waits for the press.
    assert cal.session.motor_stopped
    bus(cal, LOWER)
    assert (cal.session.phase, cal.session.reason) == ("interrupted", "unexpected_movement")


async def test_geometry_timer_actuator_stop_is_saved_as_the_opening_time(geometry):
    cal = geometry
    await lift(cal)
    await act(cal, "reading", reading_cm=GAP)
    await endpoint(cal, 8)
    await start(cal)
    cal.clock[0] += 60
    bus(cal, STOP)  # The relay releases after 60 s; nobody pressed earlier.
    cal.clock[0] += 4
    await act(cal, "endpoint")
    assert cal.session.values == {"opening_time": 60}
    assert cal.session.provenance["opening"]["ended_by"] == "bus_stop"


async def test_geometry_check_return_to_the_end_stop_takes_the_bus_stop(hass, geometry):
    cal = geometry
    await review(cal)
    await act(cal, "check")
    await start(cal)
    assert (cal.session.step, cal.session.phase) == ("home", "closing")
    cal.clock[0] += 20
    bus(cal, STOP)  # At the end stop: arrived, the check goes on.
    assert (cal.session.step, cal.session.phase) == ("check", "briefing")
    assert cal.session.check_interrupted is None
    # A check run is stopped by the session: a stop before that is still early.
    await start(cal)
    bus(cal, STOP)
    view = cal.session.view()
    assert (view["phase"], view["check_interrupted"], view["motor_stopped"]) == ("review", "unexpected_stop", False)


# A press that crossed the stop's view in flight (sequence just before the stop).

async def test_a_press_sent_before_the_stop_view_arrived_is_accepted(hass, calibration):
    cal = calibration
    await opening_run(cal)
    before = cal.session.sequence  # What the panel holds when the operator presses.
    cal.clock[0] += 21
    bus(cal, STOP)
    cal.clock[0] += .3
    await cal.session.action({"action": "endpoint", "sequence": before})
    assert cal.session.phase == "confirm_open" and cal.session.values == {"opening_time": 21.0}
    assert cal.session.provenance["opening"]["ended_by"] == "bus_stop"


async def test_a_press_with_the_old_sequence_before_the_stop_keeps_the_rule(calibration):
    cal = calibration
    await opening_run(cal)
    stale = cal.session.sequence - 1
    cal.clock[0] += 20.5
    with pytest.raises(ProfileError, match="calibration_step"):  # No stop yet: nothing to cross.
        await cal.session.action({"action": "endpoint", "sequence": stale})
    await act(cal, "endpoint")  # Pressed first with the current sequence: the press time.
    bus(cal, STOP)
    assert cal.session.values == {"opening_time": 20.5}
    assert cal.session.provenance["opening"]["ended_by"] == "press"


async def test_only_endpoint_and_only_the_sequence_just_before_the_stop_cross_it(calibration):
    cal = calibration
    await opening_run(cal)
    before = cal.session.sequence
    cal.clock[0] += 21
    bus(cal, STOP)
    for msg in ({"action": "endpoint", "sequence": before - 1}, {"action": "save", "sequence": before}):
        with pytest.raises(ProfileError, match="calibration_step"):
            await cal.session.action(msg)
    cal.session.emit()  # Any later transition (an ownership change, say) closes the allowance.
    with pytest.raises(ProfileError, match="calibration_step"):
        await cal.session.action({"action": "endpoint", "sequence": before})
    assert cal.session.phase == "opening" and cal.session.motor_stopped
    await act(cal, "endpoint")
    assert cal.session.values == {"opening_time": 21.0}


async def test_geometry_press_sent_before_the_stop_view_arrived_is_accepted(geometry):
    cal = geometry
    await lift(cal)
    await act(cal, "reading", reading_cm=GAP)
    await endpoint(cal, 8)
    await start(cal)
    before = cal.session.sequence
    cal.clock[0] += 61
    bus(cal, STOP)  # A relay timer: the press decides.
    await cal.session.action({"action": "endpoint", "sequence": before})
    assert (cal.session.phase, cal.session.values) == ("reading", {"opening_time": 61})


async def test_geometry_a_press_that_crossed_the_arrival_at_the_actuators_stop_changes_nothing(geometry):
    """The actuator's stop ended the run while the operator's press was on its way, with the sequence just before:
    nothing is left to confirm, and the press is not refused. Any later transition closes that allowance."""
    cal = geometry
    await start(cal)
    before = cal.session.sequence
    cal.clock[0] += 9
    bus(cal, STOP)
    arrived = cal.session.view()
    assert (arrived["step"], arrived["phase"]) == ("lift", "briefing")
    view = await cal.session.action({"action": "endpoint", "sequence": before})
    assert (view["step"], view["phase"], view["sequence"]) == ("lift", "briefing", arrived["sequence"])
    with pytest.raises(ProfileError, match="calibration_step"):
        await cal.session.action({"action": "endpoint", "sequence": before - 1})
    cal.session.emit()
    with pytest.raises(ProfileError, match="calibration_step"):
        await cal.session.action({"action": "endpoint", "sequence": before})


# The gateway relaying a stop right after our own direction command.

async def test_an_echo_stop_right_after_the_start_does_not_date_the_run(hass, calibration):
    cal = calibration
    await opening_run(cal)
    sequence = cal.session.sequence
    cal.clock[0] += .05
    bus(cal, STOP)  # Relayed around our Raise: an echo, not the end of the travel.
    assert (cal.session.phase, cal.session.motor_stopped, cal.session.sequence) == ("opening", False, sequence)
    cal.clock[0] += 19.95
    bus(cal, STOP)  # The real end stop dates the run.
    assert cal.session.stopped_elapsed == 20.0
    cal.clock[0] += 1.5
    await act(cal, "endpoint")
    assert cal.session.values == {"opening_time": 20.0}
    assert cal.session.provenance["opening"]["ended_by"] == "bus_stop"


async def test_a_stop_just_after_the_echo_window_dates_the_run(calibration):
    from custom_components.myhome.cover_motion import ECHO_WINDOW

    cal = calibration
    await opening_run(cal)
    cal.clock[0] += ECHO_WINDOW
    bus(cal, STOP)
    assert cal.session.motor_stopped and cal.session.stopped_elapsed == ECHO_WINDOW


async def test_geometry_echo_stop_right_after_the_start_does_not_date_the_run(geometry):
    cal = geometry
    await lift(cal)
    await act(cal, "reading", reading_cm=GAP)
    await endpoint(cal, 8)
    await start(cal)
    cal.clock[0] += .05
    bus(cal, STOP)
    assert cal.session.phase == "opening" and not cal.session.motor_stopped
    cal.clock[0] += 21.95
    bus(cal, STOP)  # The real end stop ends and dates the run.
    assert cal.session.phase == "reading" and cal.session.values == {"opening_time": 22}


# The actuator's answer to a status request, as the gateway reads it on the command session.

def status_reply(cal, raw=STOP):
    """A status request sent around the run's command can be answered «stopped» before the motor starts; read on
    the command session, that answer can reach the session after the run's start."""
    reply = OWNMessage.parse(raw)
    reply.myhome_status_reply = True
    cal.cover.handle_event(reply)


async def test_a_status_reply_neither_dates_nor_ends_a_guided_run(calibration):
    cal = calibration
    await opening_run(cal)
    sequence = cal.session.sequence
    cal.clock[0] += 3
    status_reply(cal)
    assert (cal.session.phase, cal.session.motor_stopped, cal.session.sequence) == ("opening", False, sequence)
    cal.clock[0] += 18
    bus(cal, STOP)  # The actuator's own stop still dates the run.
    assert cal.session.stopped_elapsed == 21.0
    await act(cal, "endpoint")
    assert cal.session.values == {"opening_time": 21.0}
    assert cal.session.provenance["opening"]["ended_by"] == "bus_stop"


async def test_a_status_reply_does_not_interrupt_a_geometry_half_run(geometry):
    cal = geometry
    await lift(cal)
    await act(cal, "reading", reading_cm=GAP)
    await endpoint(cal, 8)
    await start(cal)
    cal.clock[0] += 3
    status_reply(cal)
    assert cal.session.phase == "opening" and cal.session.reason is None and not cal.session.motor_stopped


async def test_a_status_reply_after_the_sessions_stop_does_not_end_a_geometry_half_run(geometry):
    """Once the session's Stop of a half run is written, only the actuator's own stop moves on to the reading."""
    cal = geometry
    await lift(cal)
    await act(cal, "reading", reading_cm=GAP)
    await endpoint(cal, 8)
    await endpoint(cal, 22)
    await act(cal, "reading", reading_cm=200)
    await endpoint(cal, 20)
    await start(cal)  # The half open, which the session stops by itself.
    assert cal.session.step == "half_open"
    cal.clock[0] += 12
    callback = cal.session.deadline._callback
    cal.session.deadline.cancel()
    callback()
    _, guard, _, written = cal.queue[-1]
    assert guard()
    written.set_result(cal.clock[0])
    await asyncio.sleep(0)
    status_reply(cal)
    assert cal.session.phase == "geometry_wait_stop"
    bus(cal, STOP)
    assert cal.session.phase == "reading"


@pytest.mark.parametrize("calibration", ["automatic"], indirect=True)
async def test_a_status_reply_does_not_end_an_automatic_run(calibration):
    cal = calibration
    await act(cal, "run")
    automatic_run(cal, "open", 0.5)
    automatic_next(cal)
    assert cal.queue[-1][1]()
    cal.clock[0] += 2
    bus(cal, LOWER)
    cal.clock[0] += 3
    status_reply(cal)  # Would otherwise be taken for a 3 s closing time.
    assert cal.session.phase == "closing" and cal.session.values == {} and cal.session.reason is None
    cal.clock[0] += 19.5
    bus(cal, STOP)
    assert cal.session.values == {"closing_time": 22.5} and cal.session.phase == "settling"
