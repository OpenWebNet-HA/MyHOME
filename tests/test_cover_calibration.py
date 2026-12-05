"""Cover calibration: measure up/down travel on the bus, store it, apply it (myhome.calibrate_cover)."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.cover import ATTR_POSITION
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from OWNd.message import OWNEvent

from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES, EVENT_COVER_CALIBRATION
from custom_components.myhome.cover import (
    CalibrationCutoff,
    CalibrationInterrupted,
    CoverCalibrationHub,
    MyHOMECover,
    _actuator_cutoff,
    _stored_calibration,
    async_stop_cover_calibration,
    get_last_calibration_trace,
)
from tests.conftest import attach_runtime, bind_entity


@pytest.fixture(autouse=True)
def _fresh_calibration_trace():
    """Hub traces must not leak across test runs."""
    CoverCalibrationHub.reset_for_tests()
    yield
    CoverCalibrationHub.reset_for_tests()


class Clock:
    def __init__(self):
        self.now = 0.0


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def fake_time(clock):
    with patch("custom_components.myhome.cover.time") as mock_time:
        mock_time.monotonic.side_effect = lambda: clock.now
        yield mock_time


@pytest.fixture
def sleeps(clock):
    """asyncio.sleep in the cover module advances the fake clock instead of waiting."""
    real_sleep = asyncio.sleep
    recorded = []

    async def fake_sleep(delay, *args, **kwargs):
        recorded.append(delay)
        clock.now += delay
        await real_sleep(0)

    with patch("custom_components.myhome.cover.asyncio.sleep", side_effect=fake_sleep):
        yield recorded


async def _yield(n=4):
    for _ in range(n):
        await asyncio.sleep(0)


@pytest.fixture
def gateway():
    gw = MagicMock()
    gw.mac = "00:03:50:00:00:01"
    gw.log_id = "[MH200 gateway - test]"
    gw.availability_signal = "myhome_avail"
    gw.available = True
    gw.device_registry_id = None
    gw.send_status_request = AsyncMock()
    gw.config_entry = MagicMock()
    gw.config_entry.options = {}
    gw.deliveries = []

    async def _send(message):
        fut = asyncio.get_running_loop().create_future()
        gw.deliveries.append((str(message), fut))
        return fut

    gw.send = AsyncMock(side_effect=_send)
    return gw


def _make_cover(hass, gateway, **kwargs):
    kwargs.setdefault("name", "Bedroom shutter")
    kwargs.setdefault("entity_name", None)
    kwargs.setdefault("device_id", "21")
    kwargs.setdefault("who", "2")
    kwargs.setdefault("where", "21")
    kwargs.setdefault("interface", None)
    kwargs.setdefault("advanced", False)
    kwargs.setdefault("manufacturer", "BTicino")
    kwargs.setdefault("model", "Shutter")
    kwargs.setdefault("travel_time", 25)
    c = MyHOMECover(
        hass=hass,
        gateway=gateway,
        **kwargs,
    )
    c.hass = hass
    c.entity_id = "cover.bedroom_shutter"
    c.async_write_ha_state = MagicMock()
    c.async_schedule_update_ha_state = MagicMock()
    return c


async def _drive_run(cover, gateway, clock, *, direction_frame: str, write_delay: float, motor_delay: float, run: float):
    """Play the bus for one calibration run: write, motor-start echo, stop after `run` seconds."""
    await _yield()
    _, written = gateway.deliveries[-1]
    clock.now += write_delay
    written.set_result(clock.now)
    await _yield()
    clock.now += motor_delay
    cover.handle_event(OWNEvent.parse(f"*2*{direction_frame}*21##"))  # motor start echo -> anchor
    await _yield()
    clock.now += run
    cover.handle_event(OWNEvent.parse("*2*0*21##"))  # actuator stop status
    await _yield()


# ── the measurement itself ───────────────────────────────────────────────


async def test_calibration_measures_down_and_up_and_persists(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    events = []

    @callback
    def _record_event(ev):
        events.append(ev.data)

    hass.bus.async_listen(EVENT_COVER_CALIBRATION, _record_event)
    task = asyncio.create_task(cover.async_calibrate())

    # run 1: up to the end stop (not timed), run 2: down 18.4 s, run 3: up 20.1 s
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.3, motor_delay=0.55, run=30.0)
    await _drive_run(cover, gateway, clock, direction_frame="2", write_delay=0.2, motor_delay=0.55, run=18.4)
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.2, motor_delay=0.55, run=20.1)
    result = await asyncio.wait_for(task, 5)

    assert result["down"] == pytest.approx(18.4, abs=0.01)
    assert result["up"] == pytest.approx(20.1, abs=0.01)
    assert result["measured_at"]
    assert [f for f, _ in gateway.deliveries] == ["*2*1*21##", "*2*2*21##", "*2*1*21##"]

    attrs = cover.extra_state_attributes
    assert attrs["travel_time"] == 18 and attrs["travel_time_down"] == pytest.approx(18.4)
    assert attrs["travel_time_up"] == pytest.approx(20.1)
    assert attrs["calibration_source"] == "measured" and attrs["calibrated_at"] == result["measured_at"]
    assert cover.current_cover_position == 100 and cover.is_closed is False
    assert cover._calibrating is False

    # persisted into the config entry options under the cover's device id
    hass.config_entries.async_update_entry = MagicMock()
    cover._persist_calibration(result)
    entry, kwargs = hass.config_entries.async_update_entry.call_args.args[0], hass.config_entries.async_update_entry.call_args.kwargs
    assert entry is gateway.config_entry
    assert kwargs["options"][CONF_COVER_TRAVEL_TIMES]["21"] == result

    await hass.async_block_till_done()
    phases = [(e["phase"], e.get("direction")) for e in events]
    assert phases == [("start", None), ("run", "open"), ("run", "close"), ("run", "open"), ("done", None)]
    assert events[-1]["down"] == result["down"] and events[-1]["entity_id"] == "cover.bedroom_shutter"


async def test_model_is_direction_aware_after_calibration(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway, calibration={"down": 10.0, "up": 20.0, "measured_at": "2026-09-13T12:00:00+00:00"})
    assert cover.extra_state_attributes["calibration_source"] == "measured"
    assert cover._travel_time == 10

    # closing from 100 to 50 uses the down time (5 s), opening 0 -> 50 the up time (10 s)
    cover._attr_current_cover_position = 100
    cover._start_position = 100
    await cover.async_set_cover_position(**{ATTR_POSITION: 50})
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    cover._motor_started.set()
    await _yield(6)
    assert pytest.approx(5.0) in [d for d in sleeps if d]

    cover._cancel_stop_task()
    cover._run_generation += 1
    cover._attr_current_cover_position = 0
    cover._start_position = 0
    cover._attr_is_opening = cover._attr_is_closing = False
    cover._move_start_time = None
    await cover.async_set_cover_position(**{ATTR_POSITION: 50})
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    cover._motor_started.set()
    await _yield(6)
    assert pytest.approx(10.0) in [d for d in sleeps if d]


def test_stored_calibration_lookup_and_defaults():
    entry = MagicMock()
    entry.options = {CONF_COVER_TRAVEL_TIMES: {"21": {"down": 18.4, "up": 20.1, "measured_at": "x"}, "22": "junk"}}
    assert _stored_calibration(entry, "21") == {"down": 18.4, "up": 20.1, "measured_at": "x"}
    assert _stored_calibration(entry, "22") is None
    assert _stored_calibration(entry, "99") is None
    entry.options = None
    assert _stored_calibration(entry, "21") is None


def test_yaml_travel_time_is_reported_as_yaml_source(hass, gateway):
    cover = _make_cover(hass, gateway, travel_time_source="yaml")
    attrs = cover.extra_state_attributes
    assert attrs["calibration_source"] == "yaml"
    assert attrs["travel_time_down"] == 25 and attrs["travel_time_up"] == 25 and attrs["calibrated_at"] is None


# ── refusals and failures ────────────────────────────────────────────────


async def test_advanced_cover_refuses_calibration(hass, gateway, caplog):
    from OWNd.message import OWNEvent

    from custom_components.myhome.cover import _is_standard_timed_shutter_model

    assert _is_standard_timed_shutter_model(None) is False
    assert _is_standard_timed_shutter_model("") is False
    for non_warn_model in ("F401", "67557", "H4661M2", "LN4661M2", "Shutter / Cover"):
        assert _is_standard_timed_shutter_model(non_warn_model) is False

    caplog.clear()
    cover = MyHOMECover(hass=hass, name="Pos", entity_name=None, device_id="31", who="2", where="31", interface=None,
                        advanced=True, manufacturer="BTicino", model="F401", gateway=gateway)
    assert "standard timed actuator" not in caplog.text
    with pytest.raises(HomeAssistantError, match=r"reports its position.*if this is a standard timed actuator.*F411"):
        await cover.async_calibrate()

    # Issue #761: configuring a standard timed actuator (F411/2, BT-F411/4, F411U2, H4671/2)
    # with advanced=True logs a startup warning, while genuine Dimension 10 models do not.
    for std_model in ("F411/2", "BT-F411/4", "F411U2", "H4671/2"):
        caplog.clear()
        MyHOMECover(hass=hass, name="Volet Salon", entity_name=None, device_id="51", who="2", where="51", interface=None,
                    advanced=True, manufacturer="BTicino", model=std_model, gateway=gateway)
        assert f"{std_model} is a standard timed actuator that does not report position" in caplog.text
        assert "remove advanced: true from myhome.yaml" in caplog.text

    # Model-independent runtime warning: when an advanced=True cover with a generic/non-F411 model
    # moves (*2*1*52##) and stops (*2*0*52##) without ever reporting a Dimension 10 frame, warn once.
    caplog.clear()
    generic_adv = MyHOMECover(hass=hass, name="Volet Cuisine", entity_name=None, device_id="52", who="2", where="52",
                              interface=None, advanced=True, manufacturer="Legrand", model="67557", gateway=gateway)
    assert caplog.text == ""
    generic_adv.handle_event(OWNEvent.parse("*2*1*52##"))
    generic_adv.handle_event(OWNEvent.parse("*2*0*52##"))
    assert "stopped with a plain status frame (*2*0*52##) and has never reported a Dimension 10 position" in caplog.text
    # Only warns once per cover
    caplog.clear()
    generic_adv.handle_event(OWNEvent.parse("*2*2*52##"))
    generic_adv.handle_event(OWNEvent.parse("*2*0*52##"))
    assert "never reported a Dimension 10 position" not in caplog.text

    # Once a Dimension 10 frame has been seen, plain *2*1/0* frames do not trigger the warning.
    caplog.clear()
    real_dim10 = MyHOMECover(hass=hass, name="Volet Bureau", entity_name=None, device_id="53", who="2", where="53",
                             interface=None, advanced=True, manufacturer="BTicino", model="F401", gateway=gateway)
    real_dim10.handle_event(OWNEvent.parse("*#2*53*10*10*40*001*0##"))
    real_dim10.handle_event(OWNEvent.parse("*2*1*53##"))
    real_dim10.handle_event(OWNEvent.parse("*2*0*53##"))
    assert "never reported a Dimension 10 position" not in caplog.text


async def test_set_position_refused_while_calibrating(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())
    await _yield()
    assert cover._calibrating is True
    with pytest.raises(HomeAssistantError, match="being calibrated"):
        await cover.async_set_cover_position(**{ATTR_POSITION: 20})
    with pytest.raises(HomeAssistantError, match="already being calibrated"):
        await cover.async_calibrate()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_no_stop_status_times_out_with_a_clear_message(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    events = []

    @callback
    def _record_event(ev):
        events.append(ev.data)

    hass.bus.async_listen(EVENT_COVER_CALIBRATION, _record_event)
    with patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 0.05):
        task = asyncio.create_task(cover.async_calibrate())
        await _yield()
        _, written = gateway.deliveries[-1]
        written.set_result(clock.now)
        cover._motor_started.set()
        with pytest.raises(HomeAssistantError, match="no stop status"):
            await asyncio.wait_for(task, 5)
    assert cover._calibrating is False
    assert cover._settles_on_timer is True
    # Safety stop frame must be sent so the actuator relay is de-energized and
    # the entity settles instead of staying stuck in opening/closing.
    stop_cmd, stop_written = gateway.deliveries[-1]
    assert str(stop_cmd) == "*2*0*21##"
    stop_written.set_result(clock.now + 0.06)
    await hass.async_block_till_done()
    assert cover.is_opening is False
    assert cover.is_closing is False
    assert cover._motion_started_at is None
    assert events[-1]["phase"] == "failed" and "no stop status" in events[-1]["error"]


async def test_no_stop_status_timeout_clears_motion_when_stop_raises(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    with (
        patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 0.05),
        patch.object(cover, "_async_stop", side_effect=RuntimeError("gateway down")),
    ):
        task = asyncio.create_task(cover.async_calibrate())
        await _yield()
        _, written = gateway.deliveries[-1]
        written.set_result(clock.now)
        cover._motor_started.set()
        with pytest.raises(HomeAssistantError, match="no stop status"):
            await asyncio.wait_for(task, 5)
    assert cover._calibrating is False
    assert cover._settles_on_timer is True
    assert cover.is_opening is False
    assert cover.is_closing is False
    assert cover._motion_started_at is None


async def test_no_stop_status_timeout_settles_when_stop_write_fails(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    with patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 0.05):
        task = asyncio.create_task(cover.async_calibrate())
        await _yield()
        _, written = gateway.deliveries[-1]
        written.set_result(clock.now)
        cover._motor_started.set()
        clock.now += 200.0
        with pytest.raises(HomeAssistantError, match="no stop status"):
            await asyncio.wait_for(task, 5)
    stop_cmd, stop_written = gateway.deliveries[-1]
    assert str(stop_cmd) == "*2*0*21##"
    stop_written.cancel()
    await hass.async_block_till_done()
    assert cover.is_opening is False
    assert cover.is_closing is False


async def test_no_stop_status_timeout_handles_already_failed_stop_future(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    failed_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    failed_fut.set_exception(RuntimeError("nack"))
    orig_send = gateway.send.side_effect

    async def _send_with_failed_stop(message):
        if str(message) == "*2*0*21##":
            gateway.deliveries.append((str(message), failed_fut))
            return failed_fut
        return await orig_send(message)

    gateway.send.side_effect = _send_with_failed_stop
    with patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 0.05):
        task = asyncio.create_task(cover.async_calibrate())
        await _yield()
        _, written = gateway.deliveries[-1]
        written.set_result(clock.now)
        cover._motor_started.set()
        with pytest.raises(HomeAssistantError, match="no stop status"):
            await asyncio.wait_for(task, 5)
    assert cover.is_opening is False
    assert cover.is_closing is False
    assert cover._motion_started_at is None
    await hass.async_block_till_done()
    assert cover.is_opening is False
    assert cover.is_closing is False


async def test_no_stop_status_timeout_failed_stop_does_not_abort_concurrent_move(
    hass, gateway, clock, fake_time, sleeps
):
    """A concurrent bus move while _async_stop() awaits send() must not be aborted if that stale stop fails."""
    cover = _make_cover(hass, gateway)
    orig_send = gateway.send.side_effect

    async def _send_with_concurrent_close(message):
        fut = await orig_send(message)
        if str(message) == "*2*0*21##":
            # External wall-switch close arrives while gateway.send() is suspended on a full queue.
            cover.handle_event(OWNEvent.parse("*2*2*21##"))
        return fut

    gateway.send.side_effect = _send_with_concurrent_close
    with patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 0.05):
        task = asyncio.create_task(cover.async_calibrate())
        await _yield()
        _, written = gateway.deliveries[-1]
        written.set_result(clock.now)
        cover._motor_started.set()
        with pytest.raises(HomeAssistantError, match="no stop status"):
            await asyncio.wait_for(task, 5)

    stop_cmd, stop_written = gateway.deliveries[-1]
    assert str(stop_cmd) == "*2*0*21##"
    assert cover._last_stop_generation < cover._run_generation
    assert cover.is_closing is True
    assert cover.is_opening is False

    stop_written.set_exception(RuntimeError("nack"))
    await hass.async_block_till_done()
    assert cover.is_closing is True
    assert cover.is_opening is False
    assert getattr(stop_written, "_log_traceback", False) is False


async def test_no_stop_status_timeout_stop_raise_does_not_abort_concurrent_move(
    hass, gateway, clock, fake_time, sleeps
):
    """An exception from _async_stop() after a concurrent bus move must not abort the newer run."""
    cover = _make_cover(hass, gateway)
    orig_send = gateway.send.side_effect

    async def _send_close_then_raise(message):
        if str(message) == "*2*0*21##":
            cover.handle_event(OWNEvent.parse("*2*2*21##"))
            raise RuntimeError("queue closed")
        return await orig_send(message)

    gateway.send.side_effect = _send_close_then_raise
    with patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 0.05):
        task = asyncio.create_task(cover.async_calibrate())
        await _yield()
        _, written = gateway.deliveries[-1]
        written.set_result(clock.now)
        cover._motor_started.set()
        with pytest.raises(HomeAssistantError, match="no stop status"):
            await asyncio.wait_for(task, 5)

    assert cover._last_stop_generation < cover._run_generation
    assert cover.is_closing is True
    assert cover.is_opening is False


async def test_no_stop_status_timeout_handles_non_future_stop_and_idle_raise(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    with (
        patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 0.05),
        patch.object(cover, "_async_stop", return_value=None),
    ):
        task = asyncio.create_task(cover.async_calibrate())
        await _yield()
        _, written = gateway.deliveries[-1]
        written.set_result(clock.now)
        cover._motor_started.set()
        with pytest.raises(HomeAssistantError, match="no stop status"):
            await asyncio.wait_for(task, 5)
    assert cover._calibrating is False

    # If the cover already stopped before _async_stop raised, timeout still surfaces cleanly.
    async def _stop_and_raise(**_kwargs):
        cover._attr_is_opening = False
        cover._attr_is_closing = False
        raise RuntimeError("socket closed")

    with (
        patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 0.05),
        patch.object(cover, "_async_stop", side_effect=_stop_and_raise),
    ):
        task2 = asyncio.create_task(cover.async_calibrate())
        await _yield()
        _, written2 = gateway.deliveries[-1]
        written2.set_result(clock.now)
        cover._motor_started.set()
        with pytest.raises(HomeAssistantError, match="no stop status"):
            await asyncio.wait_for(task2, 5)
    assert cover.is_opening is False
    assert cover.is_closing is False


async def test_external_command_interrupts_calibration(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())
    await _yield()
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    await _yield()
    clock.now += 0.55
    cover.handle_event(OWNEvent.parse("*2*1*21##"))  # our motor start
    await _yield()
    clock.now += 3.0
    cover.handle_event(OWNEvent.parse("*2*2*21##"))  # somebody closes it from the wall
    with pytest.raises(CalibrationInterrupted, match="external close"):
        await asyncio.wait_for(task, 5)
    assert cover._calibrating is False


@pytest.mark.parametrize(
    ("down", "up", "expected_msg", "expected_key", "expected_seconds"),
    [
        (0.2, 20.0, "implausible down run of 0.2 s", "calibration_implausible_run_down", "0.2"),
        (20.0, 0.2, "implausible up run of 0.2 s", "calibration_implausible_run_up", "0.2"),
        (326.0, 20.0, "implausible down run of 326.0 s", "calibration_implausible_run_down", "326.0"),
        (20.0, 326.0, "implausible up run of 326.0 s", "calibration_implausible_run_up", "326.0"),
    ],
)
async def test_implausible_run_is_not_stored(
    hass, gateway, clock, fake_time, sleeps, down, up, expected_msg, expected_key, expected_seconds
):
    cover = _make_cover(hass, gateway)
    events = []
    hass.bus.async_listen(EVENT_COVER_CALIBRATION, callback(lambda ev: events.append(ev.data)))
    with patch("custom_components.myhome.cover.CALIBRATION_RUN_TIMEOUT", 400.0):
        task = asyncio.create_task(cover.async_calibrate())
        await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=30.0)
        await _drive_run(cover, gateway, clock, direction_frame="2", write_delay=0.1, motor_delay=0.5, run=down)
        await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=up)
        with pytest.raises(HomeAssistantError, match=expected_msg) as err:
            await asyncio.wait_for(task, 5)
    assert err.value.translation_key == expected_key
    assert err.value.translation_placeholders == {"name": "Bedroom shutter", "seconds": expected_seconds}
    assert cover.extra_state_attributes["calibration_source"] == "default"
    assert cover._travel_time_down == 25.0 and cover._travel_time_up == 25.0
    await hass.async_block_till_done()
    assert events[-1]["phase"] == "failed" and expected_msg in events[-1]["error"]


async def test_calibrations_on_one_gateway_run_sequentially(hass, gateway, clock, fake_time, sleeps):
    a = _make_cover(hass, gateway)
    b = _make_cover(hass, gateway)
    b.entity_id = "cover.other"
    b._device_id = "22"
    events = []

    @callback
    def _record_event(ev):
        events.append((ev.data["entity_id"], ev.data["phase"]))

    hass.bus.async_listen(EVENT_COVER_CALIBRATION, _record_event)
    t_a = asyncio.create_task(a.async_calibrate())
    t_b = asyncio.create_task(b.async_calibrate())
    await _yield()
    assert a._calibrating is True and b._calibrating is False  # b waits for the gateway lock
    await hass.async_block_till_done()
    assert ("cover.bedroom_shutter", "start") in events
    assert ("cover.other", "queued") in events  # the UI shows "waiting", not "starting"
    t_a.cancel()
    t_b.cancel()
    for t in (t_a, t_b):
        with pytest.raises(asyncio.CancelledError):
            await t


def test_persist_is_a_noop_without_config_entry(hass, gateway):
    cover = _make_cover(hass, gateway)
    gateway.config_entry = None
    hass.config_entries.async_update_entry = MagicMock()
    cover._persist_calibration({"down": 1, "up": 1, "measured_at": "x"})
    hass.config_entries.async_update_entry.assert_not_called()


def test_calibration_event_is_skipped_without_hass(gateway):
    cover = _make_cover(None, gateway)
    cover.hass = None
    cover._fire_calibration_event("start")  # must not raise


# ── button entities ──────────────────────────────────────────────────────


async def test_calibrate_button_calls_the_service_for_its_cover(hass, gateway):
    from homeassistant.helpers import entity_registry as er

    from custom_components.myhome.button import CalibrateCoverButtonEntity
    from custom_components.myhome.const import DOMAIN

    registry = er.async_get(hass)
    registry.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-21", suggested_object_id="bedroom_shutter")

    btn = CalibrateCoverButtonEntity(hass=hass, platform="button", device_id="21", where="21", interface=None, name="Bedroom shutter", gateway=gateway)
    btn.hass = hass
    assert btn.unique_id == f"{gateway.mac}-2-21-calibrate"
    assert btn.translation_key == "calibrate_travel_time"
    await btn.async_update()  # no-op

    calls = []
    hass.services.async_register(DOMAIN, "calibrate_cover", callback(lambda call: calls.append(dict(call.data))))
    await btn.async_press()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == [{"entity_id": "cover.bedroom_shutter"}]

    # no cover entity registered for this device: nothing is called
    other = CalibrateCoverButtonEntity(hass=hass, platform="button", device_id="99", where="99", interface=None, name="Ghost", gateway=gateway)
    other.hass = hass
    await other.async_press()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == 1


async def test_calibrate_all_button_targets_every_enabled_cover_of_the_entry(hass, gateway):
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import CalibrateAllCoversButtonEntity
    from custom_components.myhome.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-21", suggested_object_id="a", config_entry=entry)
    registry.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-22", suggested_object_id="b", config_entry=entry)
    registry.async_get_or_create("light", DOMAIN, f"{gateway.mac}-1-12", suggested_object_id="l", config_entry=entry)
    disabled = registry.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-23", suggested_object_id="c", config_entry=entry)
    registry.async_update_entity(disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER)

    gateway.unique_id = gateway.mac
    btn = CalibrateAllCoversButtonEntity(hass=hass, config_entry=entry, gateway=gateway)
    assert btn.unique_id == f"{gateway.mac}-calibrate-all-covers"
    assert btn.available is True

    calls = []
    hass.services.async_register(DOMAIN, "calibrate_cover", callback(lambda call: calls.append(dict(call.data))))
    await btn.async_press()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == [{"entity_id": "cover.a"}, {"entity_id": "cover.b"}]

    # nothing to calibrate -> no call
    for eid in ("cover.a", "cover.b", "cover.c"):
        registry.async_remove(eid)
    await btn.async_press()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == 2


async def test_button_platform_creates_calibration_buttons_for_registered_and_discovered_covers(hass, gateway):
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.dispatcher import async_dispatcher_send
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import (
        CalibrateAllCoversButtonEntity,
        CalibrateCoverButtonEntity,
        async_setup_entry,
    )
    from custom_components.myhome.const import CONF_ENTITY, CONF_PLATFORMS, DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-21", suggested_object_id="bedroom", config_entry=entry, original_name="Bedroom")
    registry.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-22#4#02", suggested_object_id="kitchen", config_entry=entry, original_name="Kitchen")
    hass.data[DOMAIN] = {gateway.mac: {CONF_PLATFORMS: {"button": {}}, CONF_ENTITY: gateway}}

    added = []
    attach_runtime(hass, entry)
    await async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    calib = [e for e in added if isinstance(e, CalibrateCoverButtonEntity)]
    assert sorted(e.unique_id for e in calib) == sorted([f"{gateway.mac}-2-21-calibrate", f"{gateway.mac}-2-22#4#02-calibrate"])
    assert sum(isinstance(e, CalibrateAllCoversButtonEntity) for e in added) == 1
    assert calib[1]._interface == "02" or calib[0]._interface == "02"

    # a cover discovered later announces itself; a light does not get one; duplicates are ignored
    async_dispatcher_send(hass, f"myhome_new_device_{gateway.mac}", {"who": "2", "where": "23", "name": "Attic", "device_id": "23"})
    async_dispatcher_send(hass, f"myhome_new_device_{gateway.mac}", {"who": "2", "where": "23", "name": "Attic", "device_id": "23"})
    async_dispatcher_send(hass, f"myhome_new_device_{gateway.mac}", {"who": "1", "where": "12", "name": "Lamp", "device_id": "12"})
    calib = [e for e in added if isinstance(e, CalibrateCoverButtonEntity)]
    assert len(calib) == 3
    assert any(e.unique_id == f"{gateway.mac}-2-23-calibrate" for e in calib)


async def test_external_open_during_a_closing_run_interrupts_calibration(hass, gateway, clock, fake_time, sleeps):
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=25.0)
    # run 2 (close) starts; after the motor-start echo somebody presses "up" on the wall
    await _yield()
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    await _yield()
    clock.now += 0.5
    cover.handle_event(OWNEvent.parse("*2*2*21##"))
    await _yield()
    clock.now += 2.0
    cover.handle_event(OWNEvent.parse("*2*1*21##"))
    with pytest.raises(CalibrationInterrupted, match="external open"):
        await asyncio.wait_for(task, 5)


async def test_trailing_stop_echo_does_not_abort_calibration(hass, gateway, clock, fake_time, sleeps):
    """MH200 sends direction status then a stop echo ~0.1s later; calibration must ignore the echo."""
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())

    # Run 1: up
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=25.0)

    # Run 2: down with trailing stop echo 0.1s after motor start
    await _yield()
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    await _yield()
    clock.now += 0.5
    cover.handle_event(OWNEvent.parse("*2*2*21##"))  # motor start echo
    await _yield()
    clock.now += 0.1
    cover.handle_event(OWNEvent.parse("*2*0*21##"))  # trailing stop echo (< 0.15s)
    await _yield()
    assert not task.done()  # must not have aborted or finished early!
    clock.now += 20.0
    cover.handle_event(OWNEvent.parse("*2*0*21##"))  # actual actuator stop
    await _yield()

    # Run 3: up
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=22.0)
    result = await asyncio.wait_for(task, 5)
    assert result["down"] == pytest.approx(20.1, abs=0.01)
    assert result["up"] == pytest.approx(22.0, abs=0.01)


async def test_status_request_does_not_stop_calibration(hass, gateway, clock, fake_time, sleeps):
    """Status polls (*#2*21##, *#2*0##) on the bus must not abort ongoing calibration."""
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())

    # Run 1: up
    await _yield()
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    await _yield()
    clock.now += 0.5
    cover.handle_event(OWNEvent.parse("*2*1*21##"))
    await _yield()

    # Periodic poll arrives on bus
    clock.now += 5.0
    cover.handle_event(OWNEvent.parse("*#2*21##"))
    await _yield()
    assert not task.done()

    # General poll arrives on bus
    clock.now += 5.0
    cover.handle_event(OWNEvent.parse("*#2*0##"))
    await _yield()
    assert not task.done()

    clock.now += 15.0
    cover.handle_event(OWNEvent.parse("*2*0*21##"))  # actual stop
    await _yield()

    # Run 2 & 3
    await _drive_run(cover, gateway, clock, direction_frame="2", write_delay=0.1, motor_delay=0.5, run=20.0)
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=22.0)
    result = await asyncio.wait_for(task, 5)
    assert result["down"] == pytest.approx(20.0, abs=0.01)


async def test_stop_cover_calibration_service(hass, gateway, clock, fake_time, sleeps):
    """Calling stop_cover_calibration halts the motor and interrupts queued runs."""
    a = _make_cover(hass, gateway)
    b = _make_cover(hass, gateway)
    b.entity_id = "cover.kitchen"
    b._device_id = "22"
    b._full_where = "22"

    task_a = asyncio.create_task(a.async_calibrate())
    task_b = asyncio.create_task(b.async_calibrate())
    await _yield()
    assert a._calibrating is True
    assert not task_a.done()
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    await _yield()

    stopped = await async_stop_cover_calibration(hass, gateway.mac)
    assert stopped is True
    with pytest.raises(CalibrationInterrupted):
        await asyncio.wait_for(task_a, 2)
    with pytest.raises(CalibrationInterrupted):
        await asyncio.wait_for(task_b, 2)
    assert a._calibrating is False
    assert b._calibrating is False


async def test_backend_calibration_trace(hass, gateway, clock, fake_time, sleeps):
    """Recent calibration trace captures TX, RX, and lifecycle events."""
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=25.0)
    await _drive_run(cover, gateway, clock, direction_frame="2", write_delay=0.1, motor_delay=0.5, run=20.0)
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=22.0)
    await asyncio.wait_for(task, 5)

    trace = get_last_calibration_trace()
    assert len(trace) > 0
    raws = [f["raw"] for f in trace]
    assert "*2*1*21##" in raws
    assert "*2*2*21##" in raws
    assert any("phase:start" in r or "phase:run" in r for r in raws)


async def test_set_cover_travel_time_manual(hass, gateway):
    """Setting manual travel time persists and updates attributes."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id="entry_manual_test", options={})
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    cover = _make_cover(hass, gateway)
    events = []

    @callback
    def _record_event(ev):
        events.append(ev.data)

    hass.bus.async_listen(EVENT_COVER_CALIBRATION, _record_event)

    res = await cover.async_set_travel_time(travel_time=18.5, travel_time_up=19.2)
    assert res["down"] == 18.5
    assert res["up"] == 19.2
    assert res["source"] == "manual"
    assert cover.extra_state_attributes["travel_time_down"] == 18.5
    assert cover.extra_state_attributes["travel_time_up"] == 19.2
    assert cover.extra_state_attributes["calibration_source"] == "manual"

    stored = _stored_calibration(gateway.config_entry, cover._device_id)
    assert stored["down"] == 18.5
    assert stored["up"] == 19.2
    assert stored["source"] == "manual"
    assert any(ev.get("phase") == "done" and ev.get("source") == "manual" for ev in events)


async def test_reset_cover_travel_time(hass, gateway):
    """Resetting travel time clears stored calibration and restores default/YAML."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id="entry_reset_test", options={})
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    cover = _make_cover(hass, gateway)
    await cover.async_set_travel_time(travel_time=18.5)
    assert cover.extra_state_attributes["calibration_source"] == "manual"

    await cover.async_reset_travel_time()
    assert cover._travel_time_down == 25.0
    assert cover._travel_time_up == 25.0
    assert cover.extra_state_attributes["calibration_source"] == "default"
    assert cover.extra_state_attributes["calibrated_at"] is None

    stored = _stored_calibration(gateway.config_entry, cover._device_id)
    assert stored is None


def test_calibration_lock_outside_running_loop(gateway):
    """Acquiring calibration lock when no loop is running gracefully handles RuntimeError."""
    from custom_components.myhome.cover import (
        _calibration_lock,
        get_calibration_hub,
    )

    hub = get_calibration_hub(gateway)
    _ = hub.lock
    assert hub._lock is not None
    hub._lock = None
    with patch("asyncio.get_running_loop", side_effect=RuntimeError("no running loop")):
        lock = _calibration_lock(gateway)
        assert lock is not None


async def test_stop_cover_calibration_filtering_and_error(hass, gateway):
    """Stopping calibration ignores mismatched gateways and catches errors during stop."""
    from custom_components.myhome.cover import async_stop_cover_calibration, get_calibration_hub

    cover = _make_cover(hass, gateway)
    cover._calibrating = True
    cover.async_stop_cover = AsyncMock(side_effect=RuntimeError("stop boom"))
    hub = get_calibration_hub(gateway)
    hub.active_cover = cover

    # 1. Stop for a different gateway should continue past this cover
    assert await async_stop_cover_calibration(hass, gateway_mac="other_gw_mac") is False

    # 2. Stop for this gateway catches the stop exception and logs a warning
    assert await async_stop_cover_calibration(hass, gateway_mac=gateway.mac) is True
    assert hub.active_cover is None


async def test_cover_async_stop_calibration_method(hass, gateway):
    """Cover entity method async_stop_calibration delegates to gateway."""
    cover = _make_cover(hass, gateway)
    with patch("custom_components.myhome.cover.async_stop_cover_calibration", new_callable=AsyncMock) as mock_stop:
        await cover.async_stop_calibration()
        mock_stop.assert_awaited_once_with(hass, gateway_mac=gateway.mac)


async def test_reset_travel_time_advanced_and_yaml(hass, gateway):
    """Reset travel time refuses advanced covers and honors YAML config."""
    from custom_components.myhome.const import CONF_PLATFORMS, CONF_TRAVEL_TIME, DOMAIN

    adv_cover = _make_cover(hass, gateway, advanced=True)
    with pytest.raises(HomeAssistantError, match="reports its position"):
        await adv_cover.async_reset_travel_time()

    # With YAML configuration on the entry's runtime data (seeded through the legacy mapping)
    cover = _make_cover(hass, gateway)
    hass.data[DOMAIN] = {
        gateway.mac: {
            CONF_PLATFORMS: {
                "cover": {
                    cover._device_id: {CONF_TRAVEL_TIME: 32.0}
                }
            }
        }
    }
    bind_entity(hass, cover, gateway.mac, gateway)
    await cover.async_reset_travel_time()
    assert cover._travel_time_down == 32.0
    assert cover._travel_time_up == 32.0
    assert cover.extra_state_attributes["calibration_source"] == "yaml"


async def test_calibration_ignores_general_frame_and_stop_closed_attr(hass, gateway):
    """Calibration ignores general frames and stop events respect message.is_closed."""
    cover = _make_cover(hass, gateway)
    cover._calibrating = True

    # General command is ignored during calibration
    cover.handle_event(OWNEvent.parse("*2*1*0##"))
    assert cover._calibrating is True

    # Stop frame with is_closed attribute
    cover._calibrating = False
    stop_event = MagicMock(
        spec=OWNEvent,
        is_closed=True,
        current_position=None,
        is_opening=False,
        is_closing=False,
        where="21",
        who=2,
        what=0,
        _what=0,
        human_readable_log="Stop",
        raw="*2*0*21##",
    )
    cover.handle_event(stop_event)
    assert cover._attr_is_closed is True


async def test_stop_cover_calibration_service_handler(hass, gateway):
    """Domain service myhome.stop_cover_calibration delegates to handler."""
    from custom_components.myhome.const import ATTR_GATEWAY, DOMAIN, SERVICE_STOP_COVER_CALIBRATION
    from custom_components.myhome.services import async_setup_services

    await async_setup_services(hass)
    with patch("custom_components.myhome.cover.async_stop_cover_calibration", new_callable=AsyncMock, return_value=True) as mock_stop:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_STOP_COVER_CALIBRATION,
            {ATTR_GATEWAY: gateway.mac},
            blocking=True,
        )
        mock_stop.assert_awaited_once_with(hass, gateway_mac=gateway.mac)


# ── calibration trace is scoped to one gateway (#319 review) ──────────────


def _second_gateway(gateway):
    other = MagicMock()
    other.mac = "00:03:50:00:00:02"
    other.log_id = "[MH200 gateway - other]"
    other.availability_signal = gateway.availability_signal
    other.available = True
    other.device_registry_id = None
    other.config_entry = MagicMock()
    other.config_entry.options = {}
    other.deliveries = []

    async def _send(message):
        fut = asyncio.get_running_loop().create_future()
        other.deliveries.append((str(message), fut))
        return fut

    other.send = AsyncMock(side_effect=_send)
    return other


async def _calibrate_on(hass, gateway, clock, *, entity_id, run):
    cover = _make_cover(hass, gateway)
    cover.entity_id = entity_id
    task = asyncio.create_task(cover.async_calibrate())
    for direction_frame in ("1", "2", "1"):
        await _drive_run(cover, gateway, clock, direction_frame=direction_frame, write_delay=0.1, motor_delay=0.5, run=run)
    await asyncio.wait_for(task, 5)
    return cover


async def test_calibration_trace_frames_carry_their_gateway(hass, gateway, clock, fake_time, sleeps):
    """Two gateways calibrate; each frame names the gateway that recorded it and reads filter on it."""
    other = _second_gateway(gateway)
    await _calibrate_on(hass, gateway, clock, entity_id="cover.a_shutter", run=20.0)
    await _calibrate_on(hass, other, clock, entity_id="cover.b_shutter", run=30.0)

    everything = get_last_calibration_trace()
    macs = {f["gateway_mac"] for f in everything}
    assert macs == {"00:03:50:00:00:01", "00:03:50:00:00:02"}

    only_a = get_last_calibration_trace(gateway_mac="00:03:50:00:00:01")
    assert only_a and all(f["gateway_mac"] == "00:03:50:00:00:01" for f in only_a)
    assert {f["entity_id"] for f in only_a} == {"cover.a_shutter"}
    # any spelling of the MAC selects the same frames
    assert get_last_calibration_trace(gateway_mac="000350000001") == only_a
    only_b = get_last_calibration_trace(gateway_mac="00:03:50:00:00:02")
    assert {f["entity_id"] for f in only_b} == {"cover.b_shutter"}
    assert len(only_a) + len(only_b) == len(everything)
    # a gateway without a MAC is not "all gateways"
    assert get_last_calibration_trace(gateway_mac="") == []


async def _ws_trace(hass, msg):
    from custom_components.myhome.websocket import ws_cover_calibration_trace

    conn = MagicMock()
    ws_cover_calibration_trace(hass, conn, {"type": "myhome/cover/calibration_trace", **msg})
    await hass.async_block_till_done()
    return conn


async def test_websocket_calibration_trace_is_scoped_to_the_requested_gateway(
    hass, gateway, clock, fake_time, sleeps, attach_gateway
):
    """Exporting for gateway A never carries gateway B's frames; omitted mac is the primary gateway; unknown is not_found."""
    other = _second_gateway(gateway)
    attach_gateway(gateway.mac, gateway)
    attach_gateway(other.mac, other)
    await _calibrate_on(hass, gateway, clock, entity_id="cover.a_shutter", run=20.0)
    await _calibrate_on(hass, other, clock, entity_id="cover.b_shutter", run=30.0)

    conn = await _ws_trace(hass, {"id": 1, "mac": other.mac})
    msg_id, result = conn.send_result.call_args[0]
    assert msg_id == 1 and result["mac"] == "00:03:50:00:00:02"
    assert result["frames"] and {f["entity_id"] for f in result["frames"]} == {"cover.b_shutter"}
    assert all(f["gateway_mac"] == "00:03:50:00:00:02" for f in result["frames"])

    conn = await _ws_trace(hass, {"id": 2, "mac": "000350000001"})
    _, result = conn.send_result.call_args[0]
    assert result["mac"] == "00:03:50:00:00:01"
    assert {f["entity_id"] for f in result["frames"]} == {"cover.a_shutter"}

    # mac omitted: the primary (first configured) gateway, as for every other command
    conn = await _ws_trace(hass, {"id": 3})
    _, result = conn.send_result.call_args[0]
    assert result["mac"] == "00:03:50:00:00:01"
    assert {f["entity_id"] for f in result["frames"]} == {"cover.a_shutter"}

    # unknown mac: an error, never a substitute gateway's frames
    conn = await _ws_trace(hass, {"id": 4, "mac": "00:03:50:ff:ff:ff"})
    conn.send_result.assert_not_called()
    assert conn.send_error.call_args[0][:2] == (4, "not_found")


async def test_websocket_calibration_trace_without_a_gateway_is_not_found(hass):
    conn = await _ws_trace(hass, {"id": 42})
    conn.send_result.assert_not_called()
    assert conn.send_error.call_args[0][0] == 42


# ── the actuator's 60 s run-time limit is refused, not stored (#319 review) ─


async def test_run_ending_at_the_actuator_cutoff_fails_at_once(hass, gateway, clock, fake_time, sleeps):
    """A 14 s shutter on an actuator with the 60 s limit: the first 61.5 s run fails, nothing is stored, no more runs."""
    cover = _make_cover(hass, gateway)
    events = []

    @callback
    def _record_event(ev):
        events.append(ev.data)

    hass.bus.async_listen(EVENT_COVER_CALIBRATION, _record_event)
    task = asyncio.create_task(cover.async_calibrate())
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.3, motor_delay=0.55, run=61.5)
    with pytest.raises(HomeAssistantError, match="60 s run-time limit") as err:
        await asyncio.wait_for(task, 5)
    assert "61.5 s" in str(err.value)
    assert "Settings -> System -> Repairs" in str(err.value)
    assert "stopwatch" not in str(err.value)

    assert [f for f, _ in gateway.deliveries] == ["*2*1*21##"]  # no second and third run
    assert cover.extra_state_attributes["calibration_source"] == "default"
    assert cover._travel_time_down == 25.0 and cover._travel_time_up == 25.0
    assert cover._calibrating is False
    await hass.async_block_till_done()
    assert events[-1]["phase"] == "failed" and "60 s run-time limit" in events[-1]["error"]
    assert events[-1]["actuator_limit"] == 60.0


async def test_run_ending_at_the_m1_cutoff_fails_at_once(hass, gateway, clock, fake_time, sleeps):
    """#837: an 86 s shutter on an F411 at M=1 (120 s): the 121.5 s run fails like the 60 s one, nothing is stored."""
    cover = _make_cover(hass, gateway)
    events = []

    @callback
    def _record_event(ev):
        events.append(ev.data)

    hass.bus.async_listen(EVENT_COVER_CALIBRATION, _record_event)
    task = asyncio.create_task(cover.async_calibrate())
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.3, motor_delay=0.55, run=121.5)
    with pytest.raises(CalibrationCutoff, match="120 s run-time limit") as err:
        await asyncio.wait_for(task, 5)
    assert "the open run ended after 121.5 s" in str(err.value)
    assert err.value.translation_key == "calibration_actuator_cutoff_open"
    assert err.value.translation_placeholders == {
        "name": "Bedroom shutter", "seconds": "121.5", "limit": "120",
    }

    assert [f for f, _ in gateway.deliveries] == ["*2*1*21##"]  # no second and third run
    assert cover.extra_state_attributes["calibration_source"] == "default"
    assert cover._travel_time_down == 25.0 and cover._travel_time_up == 25.0
    await hass.async_block_till_done()
    assert events[-1]["phase"] == "failed" and events[-1]["actuator_limit"] == 120.0
    failed = [f for f in get_last_calibration_trace(gateway.mac) if f.get("phase") == "failed"]
    assert failed[-1]["actuator_limit"] == 120.0


async def test_close_run_ending_at_the_m1_cutoff_fails_without_third_run(hass, gateway, clock, fake_time, sleeps):
    """#837: if the opening reference run ends early and the closing run hits M=1 (120 s), calibration aborts before the third run."""
    cover = _make_cover(hass, gateway)
    events = []

    @callback
    def _record_event(ev):
        events.append(ev.data)

    hass.bus.async_listen(EVENT_COVER_CALIBRATION, _record_event)
    task = asyncio.create_task(cover.async_calibrate())
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=30.0)
    await _drive_run(cover, gateway, clock, direction_frame="2", write_delay=0.3, motor_delay=0.55, run=121.5)
    with pytest.raises(CalibrationCutoff, match="120 s run-time limit") as err:
        await asyncio.wait_for(task, 5)
    assert "the close run ended after 121.5 s" in str(err.value)
    assert err.value.translation_key == "calibration_actuator_cutoff_close"
    assert err.value.translation_placeholders == {
        "name": "Bedroom shutter", "seconds": "121.5", "limit": "120",
    }

    assert [f for f, _ in gateway.deliveries] == ["*2*1*21##", "*2*2*21##"]  # no third run
    assert cover.extra_state_attributes["calibration_source"] == "default"
    assert cover._travel_time_down == 25.0 and cover._travel_time_up == 25.0
    await hass.async_block_till_done()
    assert events[-1]["phase"] == "failed" and events[-1]["actuator_limit"] == 120.0


@pytest.mark.parametrize(
    ("seconds", "limit"),
    [
        (float("-inf"), None),
        (-1.0, None),
        (0.0, None),
        (float("nan"), None),
        (float("inf"), None),
        (14.0, None),
        (58.9, None),
        (59.0, 60.0),
        (60.05, 60.0),
        (61.5, 60.0),
        (65.0, 60.0),
        (65.1, None),
        (86.0, None),
        (91.32, None),
        (118.9, None),
        (119.0, 120.0),
        (121.5, 120.0),
        (125.45, 120.0),
        (126.32, 120.0),
        (127.11, 120.0),
        (130.0, 120.0),
        (130.1, None),
        (178.9, None),
        (179.0, 180.0),
        (181.5, 180.0),
        (195.0, 180.0),
        (195.1, None),
        (298.9, None),
        (299.0, 300.0),
        (301.0, 300.0),
        (325.0, 300.0),
        (325.1, None),
        (538.9, None),
        (539.0, 540.0),
        (585.0, 540.0),
        (585.1, None),
        (598.9, None),
        (599.0, 600.0),
        (601.5, 600.0),
        (650.0, 600.0),
        (650.1, None),
    ],
)
def test_actuator_cutoff_windows(seconds, limit):
    """Each configurator limit from 1 to 10 min owns a window from 1 s before to 5 s/min after it."""
    assert _actuator_cutoff(seconds) == limit


async def test_trace_433_two_minute_actuator_stops_are_all_caught_as_120s_cutoff(
    hass, gateway, clock, fake_time, sleeps
):
    """Every ~2-minute actuator stop in TRACE_433 (#433, 29 s shutters on 4672) is rejected as the 120 s cutoff."""
    import re

    from tests.test_issue_433_cover_scope import POINTS, TRACE_433

    rx_frames = [(offset, raw) for offset, direction, raw in TRACE_433 if direction == "rx"]
    starts: dict[str, float] = {}
    end_stops: list[float] = []
    for idx, (offset, raw) in enumerate(rx_frames):
        match = re.match(r"^\*2\*(0|1|2)\*([^#*]+)##$", raw)
        assert match is not None
        what, where = match.group(1), match.group(2)
        if what == "1" and where == "0":
            for member in POINTS:
                starts[member] = offset
        elif what in ("1", "2"):
            starts[where] = offset
        elif what == "0" and where in starts:
            # In TRACE_433, every keypad press emits *2*0*W## ~40-50 ms before *2*1*W##;
            # skip those pre-direction stops to isolate genuine end-of-run stops.
            is_pre_direction = idx + 1 < len(rx_frames) and (
                rx_frames[idx + 1][0] - offset < 1.0
                and rx_frames[idx + 1][1] in (f"*2*1*{where}##", f"*2*2*{where}##")
            )
            if not is_pre_direction:
                dt = offset - starts.pop(where)
                if dt > 15.0:
                    end_stops.append(dt)

    assert len(end_stops) == 18  # 2 point-to-point + 2 * 8 general UP runs (125.45-127.11 s)
    assert min(end_stops) > 125.0 and max(end_stops) < 128.0
    assert [_actuator_cutoff(dt) for dt in end_stops] == [120.0] * 18

    # End-to-end check on the slowest TRACE_433 stop (127.114 s): rejected on first run, nothing stored.
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=max(end_stops))
    with pytest.raises(CalibrationCutoff, match="120 s run-time limit") as err:
        await asyncio.wait_for(task, 5)
    assert err.value.limit == 120.0
    assert cover.extra_state_attributes["calibration_source"] == "default"
    assert cover._travel_time_down == 25.0 and cover._travel_time_up == 25.0


@pytest.mark.parametrize(("down", "up"), [(58.0, 66.0), (118.0, 131.0)])
async def test_run_just_outside_the_cutoff_window_is_stored(hass, gateway, clock, fake_time, sleeps, down, up):
    """A genuine 58 s or 66 s (118 s or 131 s) run is a long shutter, not the limit."""
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=30.0)
    await _drive_run(cover, gateway, clock, direction_frame="2", write_delay=0.1, motor_delay=0.5, run=down)
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.1, motor_delay=0.5, run=up)
    result = await asyncio.wait_for(task, 5)
    assert result["down"] == pytest.approx(down) and result["up"] == pytest.approx(up)


# ── the backend measures every run for the stopwatch (#319 review) ─────────


async def test_plain_run_is_measured_from_motor_start_to_stop_write(hass, gateway, clock, fake_time):
    """open_cover then stop_cover: motion_started_at is the anchor, last_run_seconds the run to the stop's write."""
    cover = _make_cover(hass, gateway)
    attrs = cover.extra_state_attributes
    assert attrs["motion_started_at"] is None and attrs["last_run_seconds"] is None

    await cover.async_open_cover()
    assert cover.extra_state_attributes["motion_started_at"] is None  # not this run's anchor yet
    _, written = gateway.deliveries[-1]
    clock.now += 2.0  # queue wait: the click is 2 s before the write
    written.set_result(clock.now)
    await _yield()
    clock.now += 0.55
    cover.handle_event(OWNEvent.parse("*2*1*21##"))  # motor-start echo re-anchors
    await _yield()
    anchored = cover.extra_state_attributes["motion_started_at"]
    assert anchored and anchored.endswith("+00:00")

    clock.now += 14.0
    await cover.async_stop_cover()
    _, stop_written = gateway.deliveries[-1]
    clock.now += 1.0  # the stop frame leaves the queue a second after the click
    stop_written.set_result(clock.now)
    await _yield()

    attrs = cover.extra_state_attributes
    assert attrs["last_run_seconds"] == pytest.approx(15.0)  # motor start -> stop write, not click -> click
    assert attrs["last_run_direction"] == "open"
    assert attrs["last_run_ended_at"] and attrs["motion_started_at"] is None

    # When the gateway relays the stop status 42 ms later (MyHOMEServer1 median, #705),
    # last_run_seconds re-anchors to the stop status timestamp.
    clock.now += 0.042
    cover.handle_event(OWNEvent.parse("*2*0*21##"))
    assert cover.extra_state_attributes["last_run_seconds"] == pytest.approx(15.04)


async def test_actuator_stop_status_ends_the_measured_run(hass, gateway, clock, fake_time):
    """Without a stop command the actuator's own stop status ends the run."""
    cover = _make_cover(hass, gateway)
    await cover.async_close_cover()
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    await _yield()
    clock.now += 0.55
    cover.handle_event(OWNEvent.parse("*2*2*21##"))
    clock.now += 18.4
    cover.handle_event(OWNEvent.parse("*2*0*21##"))
    attrs = cover.extra_state_attributes
    assert attrs["last_run_seconds"] == pytest.approx(18.4) and attrs["last_run_direction"] == "close"
    cover._cancel_stop_task()  # a run from unknown settles its end position on the travel timer


async def test_set_position_re_anchor_does_not_shorten_the_measured_run(hass, gateway, clock, fake_time, sleeps):
    """set_position re-anchors the estimate at the target; the measured run still starts at the motor start."""
    cover = _make_cover(hass, gateway)
    cover._attr_current_cover_position = 100
    cover._start_position = 100
    await cover.async_set_cover_position(**{ATTR_POSITION: 50})
    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    cover._motor_started.set()
    await _yield(6)
    # the auto-stop slept the half travel (12.5 s) and wrote the stop
    _, stop_written = gateway.deliveries[-1]
    assert stop_written is not written
    stop_written.set_result(clock.now)
    await _yield()
    assert cover.extra_state_attributes["last_run_seconds"] == pytest.approx(12.5, abs=0.6)


# ── exception translations (quality-scale exception-translations) ────────


async def test_set_travel_time_validation_raises_translated_service_errors(hass, gateway):
    """Bad service input is a ServiceValidationError carrying a translation key."""
    from homeassistant.exceptions import ServiceValidationError

    cover = _make_cover(hass, gateway)

    with pytest.raises(ServiceValidationError, match="must be specified") as err:
        await cover.async_set_travel_time()
    assert err.value.translation_key == "travel_time_missing"

    with pytest.raises(ServiceValidationError, match="travel_time_down must be between") as err:
        await cover.async_set_travel_time(travel_time_down=0.2, travel_time_up=20)
    assert err.value.translation_placeholders["field"] == "travel_time_down"

    with pytest.raises(ServiceValidationError, match="travel_time_up must be between") as err:
        await cover.async_set_travel_time(travel_time_down=20, travel_time_up=999)
    assert err.value.translation_placeholders["field"] == "travel_time_up"

    advanced = MyHOMECover(hass=hass, name="Pos", entity_name=None, device_id="31", who="2", where="31",
                           interface=None, advanced=True, manufacturer="BTicino", model="F401", gateway=gateway)
    with pytest.raises(ServiceValidationError) as err:
        await advanced.async_set_travel_time(travel_time=10)
    assert err.value.translation_key == "cover_reports_position"

    with pytest.raises(HomeAssistantError) as reset_err:
        await advanced.async_reset_travel_time()
    assert reset_err.value.translation_key == "cover_reports_position"


def test_every_raised_translation_key_is_defined():
    """Every literal translation_key used by a raised exception exists in strings.json and en.json."""
    import json
    import re
    from pathlib import Path

    root = Path("custom_components/myhome")
    # Repair issues pass their keys as constants; literal keys are only used by exceptions.
    raised = {
        key
        for source in root.glob("*.py")
        for key in re.findall(r'translation_key="([a-z_]+)"', source.read_text(encoding="utf-8"))
    }
    assert raised, "no translated exceptions found"
    for name in ("strings.json", "translations/en.json"):
        data = json.loads((root / name).read_text(encoding="utf-8"))
        defined = set(data["exceptions"]) | {
            key for platform in data["entity"].values() for key in platform
        }
        missing = raised - defined
        assert not missing, f"{name} lacks exception translations for {sorted(missing)}"


# ── coverage of the stop / manual travel-time paths ──────────────────────


def test_calibration_lock_outside_an_event_loop(gateway):
    """The per-gateway lock can be created from sync code (no running loop)."""
    from custom_components.myhome.cover_calibration import _calibration_lock, get_calibration_hub

    hub = get_calibration_hub(gateway)
    hub._lock = None
    lock = _calibration_lock(gateway)
    assert lock is _calibration_lock(gateway)


async def test_stop_cover_calibration_targets_one_gateway_and_survives_stop_errors(hass, gateway, clock, fake_time, sleeps, caplog):
    """A MAC filter leaves other gateways alone; a failing stop command is logged, not raised."""
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())
    await _yield()
    assert cover._calibrating is True

    _, written = gateway.deliveries[-1]
    written.set_result(clock.now)
    await _yield()

    # Another gateway's MAC: nothing is stopped
    assert await async_stop_cover_calibration(hass, "00:03:50:ff:ff:ff") is False
    assert cover._calibrating is True

    # This gateway, but the stop command fails on the bus
    with patch.object(cover, "async_stop_cover", AsyncMock(side_effect=RuntimeError("bus down"))):
        assert await async_stop_cover_calibration(hass, gateway.mac) is True
    assert "Error stopping cover" in caplog.text
    with pytest.raises(CalibrationInterrupted):
        await asyncio.wait_for(task, 2)


async def test_entity_stop_calibration_service_targets_its_gateway(hass, gateway):
    """cover.async_stop_calibration forwards the gateway MAC to the stop helper."""
    cover = _make_cover(hass, gateway)
    with patch("custom_components.myhome.cover.async_stop_cover_calibration", AsyncMock(return_value=True)) as stop:
        await cover.async_stop_calibration()
    stop.assert_awaited_once_with(hass, gateway_mac=gateway.mac)


async def test_set_travel_time_one_direction(hass, gateway):
    """Only up given keeps the current down; only down given applies to both."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id="entry_one_dir", options={})
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    cover = _make_cover(hass, gateway)

    res = await cover.async_set_travel_time(travel_time_up=19.0)
    assert res["down"] == 25.0 and res["up"] == 19.0
    # Only "down" given: "up" follows it (there is no separate default for up)
    res = await cover.async_set_travel_time(travel_time_down=17.0)
    assert res["down"] == 17.0 and res["up"] == 17.0


async def test_reset_travel_time_returns_to_yaml_value(hass, gateway):
    """Reset falls back to the myhome.yaml travel_time when the device has one."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import CONF_TRAVEL_TIME, DOMAIN
    from tests.conftest import bind_entity

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id="entry_yaml_reset", options={})
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    cover = _make_cover(hass, gateway)
    bound = bind_entity(hass, cover, gateway.mac, gateway)
    bound.runtime_data.platforms.setdefault("cover", {})["21"] = {CONF_TRAVEL_TIME: 31}

    await cover.async_set_travel_time(travel_time=12.0)
    await cover.async_reset_travel_time()
    assert cover._travel_time_down == 31.0 and cover._travel_time_up == 31.0
    assert cover.extra_state_attributes["calibration_source"] == "yaml"


async def test_general_frames_are_ignored_while_calibrating(hass, gateway, clock, fake_time, sleeps):
    """A general (WHERE=0) command during calibration does not interrupt the run."""
    cover = _make_cover(hass, gateway)
    task = asyncio.create_task(cover.async_calibrate())
    await _yield()
    assert cover._calibrating is True
    cover.handle_event(OWNEvent.parse("*2*2*0##"))  # general close from a wall switch
    await _yield()
    assert cover._calibration_interrupted is None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_stop_frame_derives_is_closed_from_position(hass, gateway):
    """A stop status without an explicit closed flag uses the tracked position."""
    cover = _make_cover(hass, gateway)
    cover._attr_current_cover_position = 0
    cover.handle_event(OWNEvent.parse("*2*0*21##"))
    assert cover.is_closed is True
    cover._attr_current_cover_position = 40
    cover.handle_event(OWNEvent.parse("*2*0*21##"))
    assert cover.is_closed is False
    # A dimension-10 position report at 0 % carries an explicit closed flag
    cover.handle_event(OWNEvent.parse("*#2*21*10*10*0*001*0##"))
    assert cover.is_closed is True
    # A WHAT=10 status (stopped, position known to the actuator) says "not closed" explicitly
    cover._attr_current_cover_position = 40
    cover.handle_event(OWNEvent.parse("*2*10*21##"))
    assert cover._attr_is_closed is False


async def test_copied_travel_time_reports_its_source(hass, gateway):
    """Times pushed from another cover are stored as `copied` with the source cover, and survive a restart as such."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id="entry_copied", options={})
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    cover = _make_cover(hass, gateway)

    res = await cover.async_set_travel_time(travel_time_down=28.3, travel_time_up=30.2, copied_from="cover.woonkamer_west")
    assert res["source"] == "copied" and res["copied_from"] == "cover.woonkamer_west"
    attrs = cover.extra_state_attributes
    assert attrs["calibration_source"] == "copied"
    assert attrs["copied_from"] == "cover.woonkamer_west"

    stored = _stored_calibration(gateway.config_entry, cover._device_id)
    assert stored["source"] == "copied" and stored["copied_from"] == "cover.woonkamer_west"

    # A cover built from the stored calibration (restart) keeps the real source, not "measured"
    restored = _make_cover(hass, gateway, calibration=stored)
    assert restored.extra_state_attributes["calibration_source"] == "copied"
    assert restored.extra_state_attributes["copied_from"] == "cover.woonkamer_west"

    # A manual save afterwards drops the provenance; a reset clears everything
    await cover.async_set_travel_time(travel_time=20)
    assert cover.extra_state_attributes["calibration_source"] == "manual"
    assert cover.extra_state_attributes["copied_from"] is None
    await cover.async_reset_travel_time()
    assert cover.extra_state_attributes["copied_from"] is None


async def test_cover_calibration_hub_lifecycle_and_methods(hass, gateway):
    """Cover calibration hub state transitions, stops, cleanup, and unloading."""
    import types

    import custom_components.myhome.cover as cover_mod
    from custom_components.myhome.cover import (
        CoverCalibrationHub,
        CoverFamily,
        CoverScope,
        MyHOMEScopeCover,
        async_unload_entry,
        get_calibration_hub,
    )
    from custom_components.myhome.data import MyHOMERuntimeData

    # Exercise module __dir__ and __getattr__
    mod_dir = dir(cover_mod)
    assert "CoverCalibrationHub" in mod_dir
    assert "MyHOMEScopeCover" in mod_dir
    assert cover_mod.CoverFamily is CoverFamily
    assert cover_mod.CoverScope is CoverScope
    assert cover_mod.MyHOMEScopeCover is MyHOMEScopeCover
    with pytest.raises(AttributeError, match="has no attribute 'NonExistent'"):
        getattr(cover_mod, "NonExistent")

    # get_calibration_hub with MyHOMERuntimeData
    runtime = MyHOMERuntimeData(gateway=gateway)
    assert runtime.calibration_hub is None
    entry = MagicMock()
    entry.runtime_data = runtime
    gateway.config_entry = entry

    hub1 = get_calibration_hub(gateway)
    assert isinstance(hub1, CoverCalibrationHub)
    assert runtime.calibration_hub is hub1

    # Returns already created hub from runtime_data
    hub1_again = get_calibration_hub(gateway)
    assert hub1_again is hub1

    # Returns hub from generic runtime_data container
    generic_runtime = types.SimpleNamespace(calibration_hub=hub1)
    entry.runtime_data = generic_runtime
    assert get_calibration_hub(gateway) is hub1

    # Properties and methods
    assert hub1.active_cover is None
    hub1.record_frame("tx", "*2*1*21##", entity_id="cover.shutter")
    trace = hub1.get_trace()
    assert len(trace) == 1
    assert trace[0]["raw"] == "*2*1*21##"

    # Hub async_stop with queued and active cover
    cover_active = _make_cover(hass, gateway)
    cover_active._calibrating = True
    cover_queued = _make_cover(hass, gateway)
    cover_queued.entity_id = "cover.queued"

    hub1.active_cover = cover_active
    hub1.queued_covers.add(cover_queued)

    # When async_stop_cover fails on the bus, hub logs and continues cleanly
    with patch.object(cover_active, "async_stop_cover", AsyncMock(side_effect=RuntimeError("bus down"))):
        stopped = await hub1.async_stop()
        assert stopped is True
        assert hub1.active_cover is None
        assert cover_queued not in hub1.queued_covers

    # async_stop when nothing active or queued returns False
    assert await hub1.async_stop() is False

    # async_unload_entry cleans up the hub
    entry.runtime_data = runtime
    runtime.calibration_hub = hub1
    assert await async_unload_entry(hass, entry) is True
    assert runtime.calibration_hub is None
    assert len(hub1.trace) == 0
    assert hub1.key not in CoverCalibrationHub._registry


async def test_calibration_lock_dynamic_loop_rebinding(gateway):
    """Event loop rebinding in _calibration_lock creates a fresh lock for a new running loop."""
    from custom_components.myhome.cover_calibration import _calibration_lock, get_calibration_hub

    hub = get_calibration_hub(gateway)
    # First acquire in current loop
    lock1 = _calibration_lock(gateway)
    assert lock1 is hub.lock
    async with lock1:
        pass

    # Simulate loop change by binding mock old loop
    old_loop = MagicMock()
    old_loop.is_closed.return_value = False
    setattr(lock1, "_bound_loop", old_loop)

    # Calling _calibration_lock in current running loop must detect mismatch and rebind
    lock2 = _calibration_lock(gateway)
    assert lock2 is not lock1
    assert lock2 is hub.lock
    async with lock2:
        pass

    # Test closed loop detection
    setattr(lock2, "_bound_loop", old_loop)
    old_loop.is_closed.return_value = True
    lock3 = _calibration_lock(gateway)
    assert lock3 is not lock2
    assert lock3 is hub.lock


async def test_multi_gateway_calibration_isolation(hass):
    """Active calibration on Gateway A does not cause Gateway B frames to be recorded or leak."""
    from custom_components.myhome.cover_calibration import (
        CoverCalibrationHub,
        async_stop_cover_calibration,
    )
    from custom_components.myhome.data import MyHOMERuntimeData

    # Setup Gateway A
    gw_a = MagicMock()
    gw_a.mac = "00:03:50:AA:AA:01"
    gw_a.log_id = "[GW A]"
    gw_a.availability_signal = "myhome_avail_a"
    gw_a.available = True
    gw_a.send = AsyncMock()
    entry_a = MagicMock()
    entry_a.runtime_data = MyHOMERuntimeData(gateway=gw_a)
    entry_a.runtime_data.calibration_hub = CoverCalibrationHub(gw_a)
    gw_a.config_entry = entry_a

    # Setup Gateway B
    gw_b = MagicMock()
    gw_b.mac = "00:03:50:BB:BB:02"
    gw_b.log_id = "[GW B]"
    gw_b.availability_signal = "myhome_avail_b"
    gw_b.available = True
    gw_b.send = AsyncMock()
    entry_b = MagicMock()
    entry_b.runtime_data = MyHOMERuntimeData(gateway=gw_b)
    entry_b.runtime_data.calibration_hub = CoverCalibrationHub(gw_b)
    gw_b.config_entry = entry_b

    hass.config_entries.async_entries = MagicMock(return_value=[entry_a, entry_b])

    cover_a = _make_cover(hass, gw_a, name="Cover A", device_id="11", where="11")
    cover_b = _make_cover(hass, gw_b, name="Cover B", device_id="22", where="22")

    # Start calibration on Gateway A only
    hub_a = entry_a.runtime_data.calibration_hub
    hub_b = entry_b.runtime_data.calibration_hub
    hub_a.active_cover = cover_a
    cover_a._calibrating = True

    assert hub_a.is_calibrating is True
    assert hub_b.is_calibrating is False
    assert cover_a.calibration_hub.is_calibrating is True
    assert cover_b.calibration_hub.is_calibrating is False

    # Gateway B cover receives an event frame
    cover_b.handle_event(OWNEvent.parse("*2*1*22##"))
    assert len(hub_b.get_trace()) == 0
    assert len(hub_a.get_trace()) == 0

    # Gateway A cover receives an event frame
    cover_a.handle_event(OWNEvent.parse("*2*1*11##"))
    assert len(hub_a.get_trace()) == 1
    assert len(hub_b.get_trace()) == 0
    assert hub_a.get_trace()[0]["where"] == "11"

    # Gateway B cover executes stop command
    fut = asyncio.get_running_loop().create_future()
    fut.set_result(0.0)
    gw_b.send.return_value = fut
    await cover_b.async_stop_cover()
    assert len(hub_b.get_trace()) == 0

    # Stop calibration targeted to Gateway A leaves Gateway B unaffected
    stopped = await async_stop_cover_calibration(hass, gateway_mac=gw_a.mac)
    assert stopped is True
    assert hub_a.active_cover is None
    assert hub_a.is_calibrating is False

    # Cleanup
    hub_a.cleanup()
    hub_b.cleanup()


def test_compute_freeze_position_motion_helpers():
    """Verify compute_freeze_position math and edge cases."""
    from custom_components.myhome.cover_motion import (
        compute_freeze_position,
        compute_interpolated_position,
        is_in_echo_window,
        travel_for,
    )

    # travel_for
    assert travel_for(20.0, 25.0, opening=True) == 20.0
    assert travel_for(20.0, 25.0, opening=False) == 25.0

    # is_in_echo_window
    assert is_in_echo_window(None, 10.0) is False
    assert is_in_echo_window(15.0, 10.0) is True
    assert is_in_echo_window(10.0, 10.0) is False
    assert is_in_echo_window(9.0, 10.0) is False

    # compute_freeze_position stationary: preserves current_position or start_position
    assert compute_freeze_position(50, None, 10.0, 20.0, False, False, current_position=75) == 75
    assert compute_freeze_position(50, None, 10.0, 20.0, False, False, current_position=None) == 50
    assert compute_freeze_position(50, 5.0, 10.0, 20.0, False, False, current_position=80) == 80
    assert compute_freeze_position(50, 5.0, 10.0, 0.0, True, False, current_position=60) == 60

    # compute_freeze_position moving open
    assert compute_freeze_position(50, 0.0, 10.0, 20.0, True, False) == 100
    assert compute_freeze_position(0, 0.0, 5.0, 20.0, True, False) == 25

    # compute_freeze_position moving close
    assert compute_freeze_position(50, 0.0, 10.0, 20.0, False, True) == 0
    assert compute_freeze_position(100, 0.0, 5.0, 20.0, False, True) == 75

    # compute_interpolated_position
    assert compute_interpolated_position(None, 50, None, 10.0, 20.0, False, False) is None
    assert compute_interpolated_position(50, 50, 0.0, 5.0, 20.0, True, False) == 75
    assert compute_interpolated_position(50, 50, 0.0, 5.0, 20.0, False, True) == 25


async def test_concurrent_two_gateway_async_calibrate(hass):
    """Concurrently calibrating two covers on separate gateways runs independently without lock contention or trace leakage."""
    from custom_components.myhome.cover_calibration import (
        CoverCalibrationHub,
        async_stop_cover_calibration,
        get_last_calibration_trace,
    )
    from custom_components.myhome.data import MyHOMERuntimeData

    # Setup Gateway A
    gw_a = MagicMock()
    gw_a.mac = "00:03:50:AA:AA:01"
    gw_a.log_id = "[GW A]"
    gw_a.availability_signal = "myhome_avail_a"
    gw_a.available = True
    gw_a.send = AsyncMock()
    entry_a = MagicMock()
    entry_a.options = {}
    entry_a.runtime_data = MyHOMERuntimeData(gateway=gw_a)
    hub_a = CoverCalibrationHub(gw_a)
    entry_a.runtime_data.calibration_hub = hub_a
    gw_a.config_entry = entry_a

    # Setup Gateway B
    gw_b = MagicMock()
    gw_b.mac = "00:03:50:BB:BB:02"
    gw_b.log_id = "[GW B]"
    gw_b.availability_signal = "myhome_avail_b"
    gw_b.available = True
    gw_b.send = AsyncMock()
    entry_b = MagicMock()
    entry_b.options = {}
    entry_b.runtime_data = MyHOMERuntimeData(gateway=gw_b)
    hub_b = CoverCalibrationHub(gw_b)
    entry_b.runtime_data.calibration_hub = hub_b
    gw_b.config_entry = entry_b

    hass.config_entries.async_entries = MagicMock(return_value=[entry_a, entry_b])

    cover_a = _make_cover(hass, gw_a, name="Cover A", device_id="11", where="11")
    cover_b = _make_cover(hass, gw_b, name="Cover B", device_id="22", where="22")
    cover_a._persist_calibration = MagicMock()
    cover_b._persist_calibration = MagicMock()

    # Mock _calibration_run to simulate hardware runs and record trace frames
    async def mock_run_a(direction):
        hub_a.record_frame("tx", f"*2*1*11## ({direction})", where="11")
        await asyncio.sleep(0.01)
        return 12.0

    async def mock_run_b(direction):
        hub_b.record_frame("tx", f"*2*1*22## ({direction})", where="22")
        await asyncio.sleep(0.01)
        return 16.0

    cover_a._calibration_run = mock_run_a
    cover_b._calibration_run = mock_run_b

    # Run calibration on both gateways concurrently
    res_a, res_b = await asyncio.gather(
        cover_a.async_calibrate(),
        cover_b.async_calibrate(),
    )

    assert res_a["down"] == 12.0
    assert res_a["up"] == 12.0
    assert res_b["down"] == 16.0
    assert res_b["up"] == 16.0

    # Locks were independent
    assert hub_a.lock is not hub_b.lock
    assert not hub_a.lock.locked()
    assert not hub_b.lock.locked()

    # Trace isolation: Gateway A trace has only Gateway A frames (start event + 3 motion runs + done event)
    trace_a = get_last_calibration_trace(gw_a.mac)
    trace_b = get_last_calibration_trace(gw_b.mac)
    assert len(trace_a) == 5
    assert len(trace_b) == 5
    assert all(f["gateway_mac"] == hub_a.mac for f in trace_a)
    assert all(f["gateway_mac"] == hub_b.mac for f in trace_b)
    assert all(f.get("where") == "11" for f in trace_a)
    assert all(f.get("where") == "22" for f in trace_b)

    # Unfiltered trace returns combined chronologically sorted trace
    trace_all = get_last_calibration_trace()
    assert len(trace_all) == 10
    for i in range(len(trace_all) - 1):
        assert trace_all[i]["timestamp"] <= trace_all[i + 1]["timestamp"]

    # Stopping one gateway leaves the other unaffected
    assert await async_stop_cover_calibration(hass, gateway_mac=gw_a.mac) is False


async def test_set_cover_travel_time_min_motor_pulse_only(hass, gateway):
    """Setting only min_motor_pulse retains travel times, source, and timestamps."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import CONF_COVER_TRAVEL_TIMES, DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id="entry_pulse_only_test", options={CONF_COVER_TRAVEL_TIMES: {}})
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    # 1. Default cover without stored calibration: keeps source='default', no 'down'/'up' in stored
    cover = _make_cover(hass, gateway)
    assert cover._travel_time_down == 25.0
    assert cover._travel_time_up == 25.0
    assert cover._min_motor_pulse == 0.4
    assert cover._calibration_source == "default"
    assert cover._calibrated_at is None

    res = await cover.async_set_travel_time(min_motor_pulse=0.25)
    assert res["down"] == 25.0
    assert res["up"] == 25.0
    assert res["min_motor_pulse"] == 0.25
    assert res["source"] == "default"
    assert res["measured_at"] is None

    assert cover._min_motor_pulse == 0.25
    assert cover._calibration_source == "default"
    assert cover._calibrated_at is None
    assert cover.extra_state_attributes["min_motor_pulse"] == 0.25
    assert cover.extra_state_attributes["travel_time_down"] == 25.0
    assert cover.extra_state_attributes["travel_time_up"] == 25.0
    assert cover.extra_state_attributes["calibration_source"] == "default"

    stored = _stored_calibration(gateway.config_entry, cover._device_id)
    assert stored is not None
    assert stored == {"min_motor_pulse": 0.25}
    assert "down" not in stored
    assert "up" not in stored
    assert "source" not in stored

    # 2. Cover with measured calibration: preserves source='measured', timestamp, and travel times
    cal_measured = {
        "down": 19.5,
        "up": 21.0,
        "source": "measured",
        "measured_at": "2026-10-10T12:00:00",
    }
    options = dict(gateway.config_entry.options)
    stored_all = dict(options.get(CONF_COVER_TRAVEL_TIMES, {}))
    stored_all["22"] = dict(cal_measured)
    options[CONF_COVER_TRAVEL_TIMES] = stored_all
    hass.config_entries.async_update_entry(gateway.config_entry, options=options)

    cover_measured = _make_cover(hass, gateway, device_id="22", where="22", calibration=cal_measured)
    res_m = await cover_measured.async_set_travel_time(min_motor_pulse=0.35)
    assert res_m["down"] == 19.5
    assert res_m["up"] == 21.0
    assert res_m["min_motor_pulse"] == 0.35
    assert res_m["source"] == "measured"
    assert res_m["measured_at"] == "2026-10-10T12:00:00"

    assert cover_measured._calibration_source == "measured"
    assert cover_measured._calibrated_at == "2026-10-10T12:00:00"
    stored_m = _stored_calibration(gateway.config_entry, "22")
    assert stored_m["down"] == 19.5
    assert stored_m["up"] == 21.0
    assert stored_m["source"] == "measured"
    assert stored_m["measured_at"] == "2026-10-10T12:00:00"
    assert stored_m["min_motor_pulse"] == 0.35

    # 3. Cover with copied calibration: preserves source='copied' and copied_from
    cal_copied = {
        "down": 18.0,
        "up": 18.5,
        "source": "copied",
        "measured_at": "2026-10-11T15:00:00",
        "copied_from": "cover.living_room_west",
    }
    stored_all["23"] = dict(cal_copied)
    options[CONF_COVER_TRAVEL_TIMES] = stored_all
    hass.config_entries.async_update_entry(gateway.config_entry, options=options)

    cover_copied = _make_cover(hass, gateway, device_id="23", where="23", calibration=cal_copied)
    res_c = await cover_copied.async_set_travel_time(min_motor_pulse=0.15)
    assert res_c["source"] == "copied"
    assert res_c["copied_from"] == "cover.living_room_west"
    assert res_c["min_motor_pulse"] == 0.15

    assert cover_copied._calibration_source == "copied"
    assert cover_copied._copied_from == "cover.living_room_west"
    stored_c = _stored_calibration(gateway.config_entry, "23")
    assert stored_c["source"] == "copied"
    assert stored_c["copied_from"] == "cover.living_room_west"
    assert stored_c["min_motor_pulse"] == 0.15

    # 4. Cover on YAML times: only min_motor_pulse is stored so later YAML edits are respected
    cover_yaml = _make_cover(hass, gateway, device_id="24", where="24", travel_time=18, travel_time_source="yaml")
    res_y = await cover_yaml.async_set_travel_time(min_motor_pulse=0.2)
    assert res_y["down"] == 18.0
    assert res_y["up"] == 18.0
    assert res_y["source"] == "yaml"
    assert res_y["measured_at"] is None

    stored_y = _stored_calibration(gateway.config_entry, "24")
    assert stored_y == {"min_motor_pulse": 0.2}

    # Simulate YAML configuration edit on reload: travel_time changed to 30.0 s
    reloaded = _make_cover(
        hass, gateway, device_id="24", where="24", travel_time=30, travel_time_source="yaml", calibration=stored_y
    )
    assert reloaded._travel_time_down == 30.0
    assert reloaded._travel_time_up == 30.0
    assert reloaded._min_motor_pulse == 0.2
    assert reloaded._calibration_source == "yaml"



async def test_set_cover_travel_time_both_times_and_min_motor_pulse(hass, gateway):
    """Setting both travel times and min_motor_pulse updates all values."""
    cover = _make_cover(hass, gateway)
    res = await cover.async_set_travel_time(travel_time=15.0, min_motor_pulse=0.3)
    assert res["down"] == 15.0
    assert res["up"] == 15.0
    assert res["min_motor_pulse"] == 0.3

    assert cover._min_motor_pulse == 0.3
    assert cover.extra_state_attributes["min_motor_pulse"] == 0.3
    assert cover.extra_state_attributes["travel_time_down"] == 15.0
    assert cover.extra_state_attributes["travel_time_up"] == 15.0


async def test_set_cover_travel_time_validation_min_motor_pulse(hass, gateway):
    """min_motor_pulse outside 0.0-5.0 or missing all arguments raises ServiceValidationError."""
    from homeassistant.exceptions import ServiceValidationError

    cover = _make_cover(hass, gateway)

    with pytest.raises(ServiceValidationError, match="min_motor_pulse must be between") as err:
        await cover.async_set_travel_time(min_motor_pulse=-0.1)
    assert err.value.translation_key == "travel_time_out_of_range"
    assert err.value.translation_placeholders["field"] == "min_motor_pulse"

    with pytest.raises(ServiceValidationError, match="min_motor_pulse must be between") as err:
        await cover.async_set_travel_time(min_motor_pulse=5.1)
    assert err.value.translation_key == "travel_time_out_of_range"
    assert err.value.translation_placeholders["field"] == "min_motor_pulse"

    with pytest.raises(ServiceValidationError, match="must be specified") as err:
        await cover.async_set_travel_time()
    assert err.value.translation_key == "travel_time_missing"


async def test_reset_cover_travel_time_restores_min_motor_pulse(hass, gateway):
    """Resetting travel time restores min_motor_pulse to YAML/default and clears options."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id="entry_pulse_reset_test", options={})
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    cover = _make_cover(hass, gateway)
    await cover.async_set_travel_time(travel_time=18.0, min_motor_pulse=0.2)
    assert cover.extra_state_attributes["min_motor_pulse"] == 0.2

    events = []
    hass.bus.async_listen(EVENT_COVER_CALIBRATION, callback(lambda ev: events.append(ev.data)))

    await cover.async_reset_travel_time()
    assert cover._min_motor_pulse == 0.4
    assert cover.extra_state_attributes["min_motor_pulse"] == 0.4
    assert any(ev.get("phase") == "reset" and ev.get("min_motor_pulse") == 0.4 for ev in events)

    stored = _stored_calibration(gateway.config_entry, cover._device_id)
    assert stored is None


def test_stored_calibration_restores_min_motor_pulse(hass, gateway):
    """Restoring calibration with or without min_motor_pulse initializes properly."""
    # Stored calibration with min_motor_pulse
    cal_with_pulse = {"down": 19.5, "up": 21.0, "source": "measured", "min_motor_pulse": 0.15}
    cover1 = _make_cover(hass, gateway, device_id="31", where="31", calibration=cal_with_pulse)
    assert cover1._min_motor_pulse == 0.15
    assert cover1.extra_state_attributes["min_motor_pulse"] == 0.15

    # Stored legacy calibration without min_motor_pulse defaults to 0.4
    cal_legacy = {"down": 19.5, "up": 21.0, "source": "measured"}
    cover2 = _make_cover(hass, gateway, device_id="32", where="32", calibration=cal_legacy)
    assert cover2._min_motor_pulse == 0.4
    assert cover2.extra_state_attributes["min_motor_pulse"] == 0.4

    # Stored calibration with min_motor_pulse=0.0 (disabled floor)
    cal_zero_pulse = {"down": 19.5, "up": 21.0, "source": "measured", "min_motor_pulse": 0.0}
    cover3 = _make_cover(hass, gateway, device_id="33", where="33", calibration=cal_zero_pulse)
    assert cover3._min_motor_pulse == 0.0
    assert cover3.extra_state_attributes["min_motor_pulse"] == 0.0


@pytest.mark.asyncio
async def test_yaml_cover_travel_time_and_source_consistent_across_first_and_second_start(
    hass, gateway
):
    """Explicit-YAML covers report identical travel_time and calibration_source on 1st (yaml) and 2nd (registry) starts."""
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import (
        CONF_EXPLICIT_KINEMATICS,
        CONF_EXPLICIT_TRAVEL_TIME,
        CONF_PLATFORMS,
        CONF_TRAVEL_TIME,
        CONF_WHERE,
        DOMAIN,
    )
    from custom_components.myhome.cover import async_setup_entry as setup_covers
    from tests.conftest import attach_runtime

    mac = gateway.mac
    yaml_cover = {
        CONF_WHERE: "06",
        "name": "Shutter 06",
        CONF_TRAVEL_TIME: 15,
        CONF_EXPLICIT_KINEMATICS: True,
        CONF_EXPLICIT_TRAVEL_TIME: True,
    }

    async def _run_start(options: dict, registered: bool):
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={"mac": mac},
            options=options,
            unique_id=f"{mac}-{registered}-{bool(options)}",
        )
        entry.add_to_hass(hass)
        if registered:
            er.async_get(hass).async_get_or_create(
                domain="cover", platform=DOMAIN, unique_id=f"{mac}-2-06", config_entry=entry
            )
        hass.data[DOMAIN] = {
            mac: {
                "entity": gateway,
                CONF_PLATFORMS: {"cover": {"06": dict(yaml_cover)}},
            }
        }
        attach_runtime(hass, entry)
        added = []
        await setup_covers(hass, entry, added.extend)
        assert len(added) == 1
        c = added[0]
        return (c._travel_time_down, c._travel_time_up, c._calibration_source)

    # Without stored calibration: both starts use YAML travel_time with source="yaml"
    assert await _run_start({}, registered=False) == (15.0, 15.0, "yaml")
    assert await _run_start({}, registered=True) == (15.0, 15.0, "yaml")

    # With stored measured calibration: both starts honor stored calibration consistently
    cal_opts = {CONF_COVER_TRAVEL_TIMES: {"06": {"down": 15.06, "up": 15.12, "source": "measured"}}}
    assert await _run_start(cal_opts, registered=False) == (15.06, 15.12, "measured")
    assert await _run_start(cal_opts, registered=True) == (15.06, 15.12, "measured")

    # With partial stored record (min_motor_pulse only): both starts keep YAML travel_time and source="yaml"
    partial_opts = {CONF_COVER_TRAVEL_TIMES: {"06": {"min_motor_pulse": 0.25}}}
    assert await _run_start(partial_opts, registered=False) == (15.0, 15.0, "yaml")
    assert await _run_start(partial_opts, registered=True) == (15.0, 15.0, "yaml")


# ── v2.0.2 cover calibration UX, button orchestration, source & legacy cutoff ─


def test_calibration_cutoff_message_guides_manual_timing_not_stopwatch() -> None:
    """CalibrationCutoff references guided Repairs manual timing and drops removed Stop & Save/shutter copy."""
    err_close = CalibrationCutoff("Living Curtain", "close", 60.9, 60.0)
    msg_close = str(err_close)
    assert "Stop & Save" not in msg_close
    assert "stopwatch" not in msg_close.lower()
    assert "shutter" not in msg_close.lower()
    assert "cannot measure this cover automatically" in msg_close
    assert "Settings -> System -> Repairs" in msg_close
    assert "last_run_seconds" in msg_close
    assert "myhome.set_cover_travel_time" in msg_close
    assert err_close.limit == 60.0
    assert err_close.seconds == 60.9
    assert err_close.translation_key == "calibration_actuator_cutoff_close"
    assert err_close.translation_placeholders == {
        "name": "Living Curtain",
        "seconds": "60.9",
        "limit": "60",
    }

    err_open = CalibrationCutoff("Living Curtain", "open", 121.2, 120.0)
    assert err_open.translation_key == "calibration_actuator_cutoff_open"
    assert err_open.limit == 120.0
    assert err_open.seconds == 121.2


async def test_calibrate_button_cutoff_logs_warning_notifies_and_creates_repair(
    hass, gateway, caplog
) -> None:
    """CalibrateCoverButtonEntity handles CalibrationCutoff with warning log, notification, and fixable repair."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import CalibrateCoverButtonEntity
    from custom_components.myhome.const import DOMAIN
    from custom_components.myhome.repairs import ISSUE_COVER_CALIBRATION_CUTOFF

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac)
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{gateway.mac}-2-22#4#02")},
        name="Cover 22I02",
    )
    dev_reg.async_update_device(device.id, name_by_user="Gordijn woonkamer")

    ent_reg = er.async_get(hass)
    cover_entry = ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gateway.mac}-2-22#4#02",
        suggested_object_id="gordijn_woonkamer",
        config_entry=entry,
        device_id=device.id,
    )

    btn = CalibrateCoverButtonEntity(
        hass=hass,
        platform="button",
        device_id="22#4#02",
        where="22",
        interface="02",
        name="Cover 22I02",
        gateway=gateway,
        config_entry=entry,
    )
    btn.hass = hass

    mode = {"action": "cutoff"}

    async def _fake_calibrate(call) -> None:
        if mode["action"] == "cutoff":
            raise CalibrationCutoff("Gordijn woonkamer", "close", 60.9, 60.0)
        if mode["action"] == "error":
            raise HomeAssistantError("Actuator locked via WHO=14")

    hass.services.async_register(DOMAIN, "calibrate_cover", _fake_calibrate)

    with (
        patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify,
        patch("custom_components.myhome.button.persistent_notification.async_dismiss") as mock_dismiss,
        caplog.at_level("WARNING"),
    ):
        await btn.async_press()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert any(rec.levelname == "WARNING" and "cutoff" in rec.message.lower() for rec in caplog.records)
        assert not any(rec.levelname == "ERROR" for rec in caplog.records)
        mock_notify.assert_called_once()
        notif_msg = mock_notify.call_args.args[1]
        assert "/config/repairs" in notif_msg
        assert "Gordijn woonkamer" in mock_notify.call_args.kwargs["title"]

        issue_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22_4_02"
        issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.is_fixable is True
        assert issue.translation_key == ISSUE_COVER_CALIBRATION_CUTOFF
        assert issue.translation_placeholders == {
            "name": "Gordijn woonkamer",
            "limit": "60",
            "seconds": "60.9",
        }
        assert issue.data["entity_id"] == cover_entry.entity_id
        assert issue.data["device_id"] == "22#4#02"

        # Non-cutoff HomeAssistantError posts notification cleanly without crashing
        mock_notify.reset_mock()
        caplog.clear()
        mode["action"] = "error"
        await btn.async_press()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert any(rec.levelname == "WARNING" for rec in caplog.records)
        assert not any(rec.levelname == "ERROR" for rec in caplog.records)
        mock_notify.assert_called_once()
        assert "Actuator locked" in mock_notify.call_args.args[1]

        # Subsequent success dismisses notification and clears the cutoff repair issue
        mode["action"] = "ok"
        await btn.async_press()
        await hass.async_block_till_done(wait_background_tasks=True)
        mock_dismiss.assert_called_once()
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_calibrate_button_resolves_entry_mac_fallback_and_suffix_name(hass, gateway) -> None:
    """Routed covers keep Cover <suffix> default name and CalibrateCoverButtonEntity falls back to entry_mac."""
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import (
        CalibrateCoverButtonEntity,
    )
    from custom_components.myhome.button import (
        async_setup_entry as setup_buttons,
    )
    from custom_components.myhome.const import CONF_ENTITY, CONF_PLATFORMS, DOMAIN

    # 1. Routed cover without device/entity name gets "Cover 22I02" (address.suffix), not "Cover 22"
    entry_suffix = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac)
    entry_suffix.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{gateway.mac}-2-22#4#02",
        suggested_object_id="cover_22i02",
        config_entry=entry_suffix,
    )
    hass.data[DOMAIN] = {gateway.mac: {CONF_PLATFORMS: {"button": {}}, CONF_ENTITY: gateway}}
    added: list = []
    attach_runtime(hass, entry_suffix)
    await setup_buttons(hass, entry_suffix, added.extend)
    calib_btns = [e for e in added if isinstance(e, CalibrateCoverButtonEntity)]
    assert len(calib_btns) == 1
    assert calib_btns[0]._device_name == "Cover 22I02"

    # 2. entry_mac fallback when entity unique_id uses entry.data[CONF_MAC] rather than gateway.mac
    entry_mac = "00:03:50:aa:bb:ff"
    entry_fallback = MockConfigEntry(domain=DOMAIN, data={"mac": entry_mac}, unique_id=entry_mac)
    entry_fallback.add_to_hass(hass)
    ent_reg.async_get_or_create(
        "cover",
        DOMAIN,
        f"{entry_mac}-2-33#4#02",
        suggested_object_id="fallback_cover",
        config_entry=entry_fallback,
    )
    btn = CalibrateCoverButtonEntity(
        hass=hass,
        platform="button",
        device_id="33#4#02",
        where="33",
        interface="02",
        name="Cover 33I02",
        gateway=gateway,
        config_entry=entry_fallback,
    )
    btn.hass = hass

    called: list[dict] = []
    hass.services.async_register(DOMAIN, "calibrate_cover", callback(lambda call: called.append(dict(call.data))))
    await btn.async_press()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert called == [{"entity_id": "cover.fallback_cover"}]


async def test_calibrate_all_button_continues_on_cover_failure_and_aborts_on_stop(hass, gateway) -> None:
    """CalibrateAllCoversButtonEntity continues past per-cover failures and stops immediately on stop_cover_calibration."""
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import CalibrateAllCoversButtonEntity
    from custom_components.myhome.const import DOMAIN
    from custom_components.myhome.cover_calibration import get_calibration_hub
    from custom_components.myhome.repairs import ISSUE_COVER_CALIBRATION_CUTOFF

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac)
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    gateway.unique_id = gateway.mac

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-21", suggested_object_id="a", config_entry=entry)
    ent_reg.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-22", suggested_object_id="b", config_entry=entry)
    ent_reg.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-23", suggested_object_id="c", config_entry=entry)

    btn = CalibrateAllCoversButtonEntity(hass=hass, config_entry=entry, gateway=gateway)
    hub = get_calibration_hub(gateway)

    # Part 1: cover.a hits cutoff, cover.b succeeds, cover.c fails with locked -> all 3 attempted
    attempted: list[str] = []

    async def _run_part1(call) -> None:
        eid = call.data["entity_id"]
        attempted.append(eid)
        if eid == "cover.a":
            raise CalibrationCutoff("Cover A", "close", 61.0, 60.0)
        if eid == "cover.c":
            raise HomeAssistantError("Cover C: locked via WHO=14")

    hass.services.async_register(DOMAIN, "calibrate_cover", _run_part1)

    with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
        await btn.async_press()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert attempted == ["cover.a", "cover.b", "cover.c"]
        assert ir.async_get(hass).async_get_issue(
            DOMAIN, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21"
        ) is not None
        assert ir.async_get(hass).async_get_issue(
            DOMAIN, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_22"
        ) is None
        mock_notify.assert_called_once()
        summary = mock_notify.call_args.args[1]
        assert "Succeeded: 1" in summary
        assert "Failed: 2" in summary
        assert "/config/repairs" in summary

    # Part 2: stop_cover_calibration called during cover.a -> aborts cover.b & cover.c immediately
    attempted.clear()
    gen_before = hub.stop_generation

    async def _run_part2(call) -> None:
        eid = call.data["entity_id"]
        attempted.append(eid)
        if eid == "cover.a":
            stopped = await async_stop_cover_calibration(hass)
            assert stopped is True
            raise CalibrationInterrupted("Cover A", "Calibration stopped by user")

    hass.services.async_register(DOMAIN, "calibrate_cover", _run_part2)

    with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
        await btn.async_press()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert hub.stop_generation == gen_before + 1
        assert attempted == ["cover.a"]
        mock_notify.assert_called_once()
        summary = mock_notify.call_args.args[1]
        assert "Stopped / remaining: 3" in summary


async def test_calibrate_persists_source_measured(hass, gateway, clock, fake_time, sleeps) -> None:
    """async_calibrate() persists 'source': 'measured' into cover_travel_times options."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac, options={})
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    cover = _make_cover(hass, gateway, device_id="21", where="21")
    task = asyncio.create_task(cover.async_calibrate())
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.2, motor_delay=0.5, run=22.0)
    await _drive_run(cover, gateway, clock, direction_frame="2", write_delay=0.2, motor_delay=0.5, run=19.2)
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.2, motor_delay=0.5, run=20.4)
    result = await asyncio.wait_for(task, 5)

    assert result["source"] == "measured"
    stored = entry.options[CONF_COVER_TRAVEL_TIMES]["21"]
    assert stored["source"] == "measured"
    assert stored["down"] == pytest.approx(19.2, abs=0.01)
    assert stored["up"] == pytest.approx(20.4, abs=0.01)


async def test_legacy_cutoff_travel_times_create_and_auto_clear_repair_issues(hass, gateway) -> None:
    """Legacy ~61s/121s stored travel times with source None/'measured' create per-cover fixable issues and auto-clear."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import CONF_IGNORED_ADDRESSES, DOMAIN
    from custom_components.myhome.cover import async_sync_cover_calibration_issues
    from custom_components.myhome.repairs import ISSUE_COVER_LEGACY_CUTOFF

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": gateway.mac},
        unique_id=gateway.mac,
        options={
            CONF_IGNORED_ADDRESSES: ["2/25"],
            CONF_COVER_TRAVEL_TIMES: {
                "21": {"down": 60.9, "up": 61.0, "measured_at": "2026-09-13T12:00:00+00:00"},
                "22#4#02": {"down": 121.5, "up": 38.0, "source": "measured"},
                "23": {"down": 61.0, "up": 61.0, "source": "manual"},
                "24": {"down": 61.0, "up": 61.0, "source": "copied", "copied_from": "cover.other"},
                "25": {"down": 61.0, "up": 61.0},  # ignored address
                "26": {"slat_time": 1.8, "min_motor_pulse": 0.4},  # partial record
                "27": {"down": 22.4, "up": 23.1, "source": "measured"},  # valid non-cutoff
                "28": {"down": 61.0, "up": 61.0},  # deleted cover (not in registry)
                "29": {"down": 61.0, "up": 61.0},  # disabled cover in entity registry
            },
        },
    )
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    dev_reg = dr.async_get(hass)
    dev_21 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{gateway.mac}-2-21")},
        name="Cover 21",
    )
    dev_reg.async_update_device(dev_21.id, name_by_user="Gordijn badkamer")

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-21", suggested_object_id="gordijn_badkamer", config_entry=entry, device_id=dev_21.id
    )
    for dev_id in ("22#4#02", "23", "24", "25", "26", "27"):
        ent_reg.async_get_or_create(
            "cover", DOMAIN, f"{gateway.mac}-2-{dev_id}", config_entry=entry
        )
    disabled_29 = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-29", config_entry=entry
    )
    ent_reg.async_update_entity(disabled_29.entity_id, disabled_by=er.RegistryEntryDisabler.USER)

    async_sync_cover_calibration_issues(hass, entry)

    issue_reg = ir.async_get(hass)
    issue_21_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_21"
    issue_22_id = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_22_4_02"
    issue_21 = issue_reg.async_get_issue(DOMAIN, issue_21_id)
    issue_22 = issue_reg.async_get_issue(DOMAIN, issue_22_id)
    assert issue_21 is not None
    assert issue_21.is_fixable is True
    assert issue_21.translation_placeholders == {"name": "Gordijn badkamer", "down": "60.9", "up": "61.0"}
    assert issue_22 is not None
    assert issue_22.is_fixable is True
    assert issue_22.translation_placeholders["down"] == "121.5"

    # Non-legacy, manual, copied, ignored, partial, normal, deleted, and disabled covers must NOT be flagged
    for excluded_slug in ("23", "24", "25", "26", "27", "28", "29"):
        assert issue_reg.async_get_issue(
            DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_{excluded_slug}"
        ) is None

    # Saving manual travel times auto-clears cover 21's issue while keeping 22#4#02
    cover_21 = _make_cover(hass, gateway, device_id="21", where="21", name="Gordijn badkamer")
    await cover_21.async_set_travel_time(travel_time_down=38.5, travel_time_up=39.2)
    assert issue_reg.async_get_issue(DOMAIN, issue_21_id) is None
    assert issue_reg.async_get_issue(DOMAIN, issue_22_id) is not None

    # Resetting travel times auto-clears cover 22#4#02's issue
    cover_22 = _make_cover(hass, gateway, device_id="22#4#02", where="22", interface="02", name="Cover 22I02")
    await cover_22.async_reset_travel_time()
    assert issue_reg.async_get_issue(DOMAIN, issue_22_id) is None


async def test_manual_timing_failsafe_restores_settle_on_timeout_and_cancels_cleanly(hass, gateway) -> None:
    """begin_manual_timing() arms a 330s failsafe, stops runaway covers on expiry, and enforces 2-way exclusivity."""
    from datetime import timedelta

    from homeassistant.components.cover import ATTR_POSITION, ATTR_TILT_POSITION
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.myhome.const import CALIBRATION_MAX_RUN, CALIBRATION_RUN_TIMEOUT
    from custom_components.myhome.cover import MANUAL_TIMING_RUN_TIMEOUT

    assert MANUAL_TIMING_RUN_TIMEOUT == CALIBRATION_MAX_RUN + 30.0 == 330.0

    cover = _make_cover(hass, gateway, device_id="21", where="21", slat_tilt=True)
    assert cover.is_calibrating is False

    # 1. Timeout does NOT expire early at 180s (supports M=2 181-300s runs); expires at 330s
    assert cover.begin_manual_timing() is True
    assert cover.is_calibrating is True
    assert cover._settles_on_timer is False
    assert cover._manual_timing_failsafe_unsub is not None

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=CALIBRATION_RUN_TIMEOUT + 1))
    await hass.async_block_till_done()
    assert cover._settles_on_timer is False
    assert cover._manual_timing_owner is cover

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=MANUAL_TIMING_RUN_TIMEOUT + 1))
    await hass.async_block_till_done()
    assert cover._settles_on_timer is True
    assert cover._manual_timing_owner is None
    assert cover._manual_timing_failsafe_unsub is None
    assert cover.is_calibrating is False

    # 1b. Abandoned moving cover (e.g. M=4 unlimited cutoff) is actively stopped when 330s failsafe fires
    gateway.deliveries.clear()
    assert cover.begin_manual_timing("abandoned_tab") is True
    await cover.async_close_cover()
    assert cover.is_closing is True
    gateway.deliveries.clear()

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=MANUAL_TIMING_RUN_TIMEOUT + 1))
    await hass.async_block_till_done()
    assert cover._manual_timing_owner is None
    assert cover._settles_on_timer is True
    assert "*2*0*21##" in [f for f, _ in gateway.deliveries]

    # 2. end_manual_timing() cancels the failsafe handle immediately
    cover.begin_manual_timing()
    assert cover._manual_timing_failsafe_unsub is not None
    cover.end_manual_timing()
    assert cover._settles_on_timer is True
    assert cover._manual_timing_failsafe_unsub is None

    # 3. Entity removal cancels any pending failsafe handle and restores _settles_on_timer
    cover.begin_manual_timing()
    assert cover._manual_timing_failsafe_unsub is not None
    await cover.async_will_remove_from_hass()
    assert cover._settles_on_timer is True
    assert cover._manual_timing_failsafe_unsub is None

    # 4. Two-way exclusivity: _calibrating, queued_covers, and is_batch_running block begin_manual_timing;
    #    active _manual_timing_owner blocks async_calibrate (pre-lock & inside lock), set_cover_position, and set_cover_tilt_position.
    cover._calibrating = True
    assert cover.is_calibrating is True
    assert cover.begin_manual_timing("owner_a") is False
    cover._calibrating = False

    hub = cover.calibration_hub
    other = _make_cover(hass, gateway, device_id="22", where="22")
    hub.queued_covers.add(other)
    assert cover.begin_manual_timing("owner_a") is False
    hub.queued_covers.clear()

    batch_gen = hub.begin_batch()
    assert cover.begin_manual_timing("owner_a") is False
    hub.end_batch(batch_gen)

    assert cover.begin_manual_timing("owner_a") is True
    assert cover.begin_manual_timing("owner_b") is False
    cover.end_manual_timing("owner_b")
    assert cover._settles_on_timer is False
    assert cover._manual_timing_owner == "owner_a"

    with pytest.raises(HomeAssistantError) as exc_cal:
        await cover.async_calibrate()
    assert exc_cal.value.translation_key == "calibration_in_progress"

    with pytest.raises(HomeAssistantError) as exc_pos:
        await cover.async_set_cover_position(**{ATTR_POSITION: 50})
    assert exc_pos.value.translation_key == "cover_busy_calibrating"

    with pytest.raises(HomeAssistantError) as exc_tilt:
        await cover.async_set_cover_tilt_position(**{ATTR_TILT_POSITION: 50})
    assert exc_tilt.value.translation_key == "cover_busy_calibrating"

    cover.end_manual_timing("owner_a")
    assert cover._settles_on_timer is True
    assert cover._manual_timing_owner is None

    # Inside-lock check: if _manual_timing_owner is claimed while async_calibrate waits on hub.lock
    await hub.lock.acquire()
    cal_task = asyncio.create_task(cover.async_calibrate())
    await asyncio.sleep(0)
    assert cover in hub.queued_covers
    cover._manual_timing_owner = "late_owner"
    hub.lock.release()
    with pytest.raises(HomeAssistantError) as exc_in_lock:
        await cal_task
    assert exc_in_lock.value.translation_key == "calibration_in_progress"
    cover._manual_timing_owner = None

    # 5. confirm_open_end_stop() anchors position=100, is_closed=False, drift=0.0, and slat_tilt=100
    cover._attr_current_cover_position = None
    cover._attr_current_cover_tilt_position = None
    cover._attr_is_closed = None
    cover._position_drift_bound = 4.5
    cover.confirm_open_end_stop()
    assert cover.current_cover_position == 100
    assert cover.current_cover_tilt_position == 100
    assert cover.is_closed is False
    assert cover._position_drift_bound == 0.0


async def test_legacy_cutoff_sync_guards_native_scope_zero_padded_and_registry_removal(
    hass, gateway
) -> None:
    """M2, M3, M4: Legacy sync skips native/scope/00-shadowed covers, cleans 00-aliases, and cleans on entity deletion."""
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import CONF_ADVANCED_COVERS, DOMAIN
    from custom_components.myhome.cover import async_sync_cover_calibration_issues
    from custom_components.myhome.data import MyHOMERuntimeData
    from custom_components.myhome.repairs import ISSUE_COVER_LEGACY_CUTOFF

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": gateway.mac},
        unique_id=gateway.mac,
        options={
            CONF_ADVANCED_COVERS: {"30": True},
            CONF_COVER_TRAVEL_TIMES: {
                # M2: promoted native cover (stored advanced) -> must NOT be flagged
                "30": {"down": 61.0, "up": 61.0},
                # M2: group/scope cover -> must NOT be flagged
                "#1": {"down": 61.0, "up": 61.0},
                # M3: legacy 0004 shadowed by canonical 04 manual -> must NOT be flagged
                "0004": {"down": 61.0, "up": 61.0},
                "04": {"down": 22.0, "up": 23.0, "source": "manual"},
                # M3 + M4: legacy 0005 alone for active cover 05 -> flagged under canonical 05
                "0005": {"down": 60.8, "up": 61.1},
                # M4: active cover 06 for registry removal test
                "06": {"down": 61.0, "up": 61.0},
            },
        },
    )
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    ent_reg = er.async_get(hass)
    for dev_id in ("30", "#1", "04", "05", "06"):
        ent_reg.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-{dev_id}", config_entry=entry)

    cover_05 = _make_cover(hass, gateway, device_id="05", where="05", name="Cover 05")
    cover_06 = _make_cover(hass, gateway, device_id="06", where="06", name="Cover 06")
    runtime = MyHOMERuntimeData(gateway=gateway)
    runtime.entities["cover"] = {"05": cover_05, "06": cover_06}
    entry.runtime_data = runtime

    async_sync_cover_calibration_issues(hass, entry)
    issue_reg = ir.async_get(hass)

    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_30") is None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}__1") is None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_04") is None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_0004") is None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_05") is not None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_06") is not None

    # M3: Saving manual travel time on 05 pops stale '0005' alias so issue stays cleared
    await cover_05.async_set_travel_time(travel_time_down=18.0, travel_time_up=19.0)
    assert "0005" not in entry.options[CONF_COVER_TRAVEL_TIMES]
    assert entry.options[CONF_COVER_TRAVEL_TIMES]["05"]["source"] == "manual"
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_05") is None

    # M4: Deleting cover 06 from registry cleans CONF_COVER_TRAVEL_TIMES, pops runtime entity, and clears issue
    reg_06 = ent_reg.async_get_entity_id("cover", DOMAIN, f"{gateway.mac}-2-06")
    assert reg_06 is not None
    ent_reg.async_remove(reg_06)
    await cover_06.async_removed_from_registry()
    assert "06" not in entry.options.get(CONF_COVER_TRAVEL_TIMES, {})
    assert "06" not in runtime.entities["cover"]
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_06") is None


async def test_calibrate_buttons_guard_unloaded_unavailable_exposed_and_duplicate_batch(
    hass, gateway
) -> None:
    """M5, Minor #3, Minor #4: Buttons reject unloaded/unavailable covers without clearing issues, skip exposed covers, and block duplicate batches."""
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import (
        CalibrateAllCoversButtonEntity,
        CalibrateCoverButtonEntity,
    )
    from custom_components.myhome.const import CONF_WHERE, CONF_WHO, DOMAIN
    from custom_components.myhome.data import MyHOMERuntimeData
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        async_create_cover_cutoff_issue,
        cover_calibration_notification_id,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac)
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    gateway.unique_id = gateway.mac

    ent_reg = er.async_get(hass)
    ent_21 = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-21", suggested_object_id="unloaded_21", config_entry=entry
    )
    ent_22 = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-22", suggested_object_id="loaded_22", config_entry=entry
    )
    ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-23", suggested_object_id="exposed_23", config_entry=entry
    )

    cover_22 = _make_cover(hass, gateway, device_id="22", where="22", name="Cover 22")
    cover_22.entity_id = ent_22.entity_id

    runtime = MyHOMERuntimeData(
        gateway=gateway,
        expose=[{CONF_WHO: 2, CONF_WHERE: "23", "entity_id": "cover.external"}],
    )
    # 21 is intentionally absent (unloaded), 22 is loaded
    runtime.entities["cover"] = {"22": cover_22}
    entry.runtime_data = runtime

    # Existing cutoff issue on 21 must NOT be deleted when 21 is unloaded
    async_create_cover_cutoff_issue(
        hass, entry.entry_id, "21", ent_21.entity_id, "Cover 21", 60.0, 61.0
    )
    issue_21_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21"

    called: list[str] = []
    block_22 = asyncio.Event()
    started_22 = asyncio.Event()

    async def _svc_calibrate(call) -> None:
        eid = call.data["entity_id"]
        called.append(eid)
        if eid == ent_22.entity_id:
            started_22.set()
            await block_22.wait()

    hass.services.async_register(DOMAIN, "calibrate_cover", _svc_calibrate)

    # 1. Single-cover button on unloaded 21 -> warns, notifies, never calls service, preserves cutoff issue
    btn_21 = CalibrateCoverButtonEntity(
        hass=hass,
        platform="button",
        device_id="21",
        where="21",
        interface=None,
        name="Cover 21",
        gateway=gateway,
        config_entry=entry,
    )
    btn_21.hass = hass
    with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
        await btn_21.async_press()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert called == []
        mock_notify.assert_called_once()
        assert "not loaded" in mock_notify.call_args.args[1]
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_21_id) is not None

    # 2. Batch button skips exposed 23, marks unloaded 21 as Failed, and rejects duplicate concurrent batch press
    btn_all = CalibrateAllCoversButtonEntity(hass=hass, config_entry=entry, gateway=gateway)
    with patch(
        "custom_components.myhome.button.is_exposed_on_bus",
        side_effect=lambda _h, _e, who, where: str(who) == "2" and str(where) == "23",
    ):
        assert btn_all._cover_entity_ids() == sorted([ent_21.entity_id, ent_22.entity_id])

        with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
            await btn_all.async_press()
            await asyncio.wait_for(started_22.wait(), timeout=2.0)
            assert cover_22.calibration_hub.is_batch_running is True

            # Duplicate press while batch is running is rejected immediately
            await btn_all.async_press()
            assert any("already in progress" in c.args[1] for c in mock_notify.call_args_list)

            block_22.set()
            await hass.async_block_till_done(wait_background_tasks=True)

            assert called == [ent_22.entity_id]  # only loaded 22 ran; 21 failed preflight; 23 excluded
            final_summary = mock_notify.call_args_list[-1].args[1]
            assert "Succeeded: 1" in final_summary
            assert "Failed: 1" in final_summary
            assert ir.async_get(hass).async_get_issue(DOMAIN, issue_21_id) is not None

    # 3. Minor #4: Resolving 21 via set_cover_travel_time dismisses its deterministic notification
    cover_21 = _make_cover(hass, gateway, device_id="21", where="21", name="Cover 21")
    notif_21 = cover_calibration_notification_id(entry.entry_id, "21")
    with patch("custom_components.myhome.repairs.persistent_notification.async_dismiss") as mock_dismiss:
        await cover_21.async_set_travel_time(travel_time_down=20.0, travel_time_up=21.0)
        assert any(c.args[1] == notif_21 for c in mock_dismiss.call_args_list)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_21_id) is None


async def test_button_readiness_helpers_and_batch_interruption_edge_cases(hass, gateway) -> None:
    """Exercise button readiness checks, entity_component fallback, wall-switch interruption, and pre-loop batch stop."""
    from types import SimpleNamespace

    from homeassistant.const import STATE_UNAVAILABLE
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.entity_component import DATA_INSTANCES
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import (
        CalibrateAllCoversButtonEntity,
        _check_cover_ready_for_calibration,
        _resolve_cover_device_id,
    )
    from custom_components.myhome.const import DOMAIN
    from custom_components.myhome.cover import async_sync_cover_calibration_issues
    from custom_components.myhome.cover_calibration import get_calibration_hub
    from custom_components.myhome.data import MyHOMERuntimeData
    from custom_components.myhome.repairs import ISSUE_COVER_LEGACY_CUTOFF

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac)
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    gateway.unique_id = gateway.mac

    # 1. _resolve_cover_device_id returns None when entity is absent from registry
    assert _resolve_cover_device_id(hass, "cover.missing", gateway.mac, entry) is None

    # 2. _check_cover_ready_for_calibration branches: gateway down, state unavailable, runtime cover unavailable, entity_comp fallback
    gateway.available = False
    assert (
        _check_cover_ready_for_calibration(hass, entry, gateway, "cover.c1", "21", "Cover 21")
        == "Cover 21: gateway is unavailable"
    )
    gateway.available = True

    hass.states.async_set("cover.c1", STATE_UNAVAILABLE)
    assert (
        _check_cover_ready_for_calibration(hass, entry, gateway, "cover.c1", "21", "Cover 21")
        == "Cover 21: cover is unavailable"
    )
    hass.states.async_set("cover.c1", "open")

    runtime = MyHOMERuntimeData(gateway=gateway)
    runtime.entities["cover"] = {"21": SimpleNamespace(available=False)}
    entry.runtime_data = runtime
    assert (
        _check_cover_ready_for_calibration(hass, entry, gateway, "cover.c1", "21", "Cover 21")
        == "Cover 21: cover is unavailable"
    )

    # EntityComponent fallback when runtime has no "cover" dict
    entry_no_rt = MockConfigEntry(domain=DOMAIN, data={"mac": "00:03:50:aa:bb:01"}, unique_id="00:03:50:aa:bb:01")
    entry_no_rt.add_to_hass(hass)
    comp_map: dict[str, object] = {"cover.c1": SimpleNamespace(available=True)}
    hass.data.setdefault(DATA_INSTANCES, {})["cover"] = SimpleNamespace(
        get_entity=lambda eid: comp_map.get(eid)
    )
    try:
        assert (
            _check_cover_ready_for_calibration(hass, entry_no_rt, gateway, "cover.c1", "21", "Cover 21")
            is None
        )
        assert (
            _check_cover_ready_for_calibration(hass, entry_no_rt, gateway, "cover.missing", "99", "Cover 99")
            == "Cover 99: cover entity is not loaded"
        )
    finally:
        hass.data[DATA_INSTANCES].pop("cover", None)

    # 3. Batch button: wall-switch CalibrationInterrupted without stop_all continues to next cover;
    #    stop_all after non-interrupted error hits top-of-loop is_batch_stopped on next cover.
    entry.runtime_data = MyHOMERuntimeData(gateway=gateway)
    ent_reg = er.async_get(hass)
    e1 = ent_reg.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-21", suggested_object_id="b1", config_entry=entry)
    e2 = ent_reg.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-22", suggested_object_id="b2", config_entry=entry)
    e3 = ent_reg.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-23", suggested_object_id="b3", config_entry=entry)

    btn_all = CalibrateAllCoversButtonEntity(hass=hass, config_entry=entry, gateway=gateway)
    hub = get_calibration_hub(gateway)
    seen: list[str] = []

    async def _svc_wall_and_stop(call) -> None:
        eid = call.data["entity_id"]
        seen.append(eid)
        if eid == e1.entity_id:
            raise CalibrationInterrupted("Cover 21", "External wall switch pressed")
        if eid == e2.entity_id:
            await hub.async_stop()

    hass.services.async_register(DOMAIN, "calibrate_cover", _svc_wall_and_stop)
    with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
        await btn_all.async_press()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert seen == [e1.entity_id, e2.entity_id]  # e3 skipped at top of loop after stop_all()
        summary = mock_notify.call_args.args[1]
        assert "Succeeded: 1" in summary
        assert "Failed: 1" in summary
        assert "Stopped / remaining: 1" in summary
        assert e3.entity_id not in seen

    # 4. cover.py sync & reset edge cases: None guard, non-mapping stored item, live-only covers, and 000X reset
    async_sync_cover_calibration_issues(None, None)

    mac2 = "00:03:50:aa:bb:02"
    gw2 = MagicMock()
    gw2.mac = mac2
    gw2.log_id = "[GW2]"
    gw2.available = True
    gw2.is_who_available = lambda _w: True
    gw2.availability_signal = f"avail_{mac2}"
    gw2.device_registry_id = None

    entry_live = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": mac2},
        unique_id=mac2,
        options={
            CONF_COVER_TRAVEL_TIMES: {
                "bad": "not-a-dict",
                "05": {"down": 20.0, "up": 21.0, "source": "manual"},
                "0007": {"down": 61.0, "up": 61.0},
                "31": {"down": 61.0, "up": 61.0},
                "32": {"down": 61.0, "up": 61.0},
                "33": {"down": 61.0, "up": 61.0},
            }
        },
    )
    entry_live.add_to_hass(hass)
    gw2.config_entry = entry_live

    # First: no registry entries on entry_live -> live_covers loop populates active_covers for 31, skips disabled 32
    cov_31 = _make_cover(hass, gw2, device_id="31", where="31", name="Live 31")
    cov_32 = _make_cover(hass, gw2, device_id="32", where="32", name="Disabled 32")
    cov_32.registry_entry = SimpleNamespace(disabled_by="user")
    rt2 = MyHOMERuntimeData(gateway=gw2)
    rt2.entities["cover"] = {"31": cov_31, "32": cov_32}
    entry_live.runtime_data = rt2
    async_sync_cover_calibration_issues(hass, entry_live)
    from homeassistant.helpers import issue_registry as ir

    issue_reg = ir.async_get(hass)
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry_live.entry_id}_31") is not None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry_live.entry_id}_32") is None

    # Second: registered_any=True with stale live cover 33 whose entity_id is no longer in registry -> skipped
    ent_reg.async_get_or_create("cover", DOMAIN, f"{mac2}-2-07", suggested_object_id="cov_07", config_entry=entry_live)
    cov_33 = _make_cover(hass, gw2, device_id="33", where="33", name="Deleted 33")
    cov_33.entity_id = "cover.deleted_33"
    rt2.entities["cover"]["33"] = cov_33
    async_sync_cover_calibration_issues(hass, entry_live)
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry_live.entry_id}_33") is None

    # Third: async_reset_travel_time pops legacy 0007 key even when canonical 07 is absent from stored
    cov_07 = _make_cover(hass, gw2, device_id="07", where="07", name="Cover 07")
    await cov_07.async_reset_travel_time()
    assert "0007" not in entry_live.options[CONF_COVER_TRAVEL_TIMES]


async def test_guided_cover_calibration_button_and_explicit_simple_exclusion(hass, gateway) -> None:
    """GuidedCoverCalibrationButtonEntity gates like CalibrateAllCovers, creates gateway issue+notification, and excludes explicit strategy: simple."""
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.helpers.entity import EntityCategory
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.button import (
        CalibrateAllCoversButtonEntity,
        CalibrateCoverButtonEntity,
        GuidedCoverCalibrationButtonEntity,
        _is_non_calibratable_cover,
        async_setup_entry,
    )
    from custom_components.myhome.const import CONF_ENTITY, CONF_PLATFORMS, CONF_STRATEGY, DOMAIN
    from custom_components.myhome.cover import is_explicit_simple_cover
    from custom_components.myhome.data import MyHOMERuntimeData
    from custom_components.myhome.repairs import (
        ISSUE_COVER_MANUAL_CALIBRATION,
        cover_manual_calibration_notification_id,
    )

    # 1. is_explicit_simple_cover edge branches: None entry, runtime=None, live entity, 00XX + F422 symbolic YAML fallback
    assert is_explicit_simple_cover(None, "21") is False

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Main",
        data={"mac": gateway.mac},
        unique_id=gateway.mac,
        options={"ignored_addresses": ["2/26"]},
    )
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    gateway.unique_id = gateway.mac
    assert is_explicit_simple_cover(entry, "21") is False

    cover_timed = _make_cover(hass, gateway, device_id="21", where="21", name="Timed 21")
    cover_zero = _make_cover(hass, gateway, device_id="22", where="22", name="Zero 22", travel_time=0)
    cover_simple_live = _make_cover(
        hass, gateway, device_id="23", where="23", name="Simple 23", strategy_name="simple"
    )
    runtime = MyHOMERuntimeData(
        gateway=gateway,
        platforms={
            "button": {},
            "cover": {
                "24": {"where": "24", CONF_STRATEGY: "simple"},
                "25": {"where": "25", "travel_time": 0},
                "2-07": {"where": "07", CONF_STRATEGY: "simple"},
                "2-28": {
                    "where": "28",
                    "bus_interface": "02",
                    CONF_STRATEGY: "simple",
                },
            },
        },
    )
    runtime.entities["cover"] = {
        "21": cover_timed,
        "22": cover_zero,
        "23": cover_simple_live,
    }
    entry.runtime_data = runtime

    assert is_explicit_simple_cover(entry, "21") is False
    assert is_explicit_simple_cover(entry, "22") is False
    assert is_explicit_simple_cover(entry, "23") is True
    assert is_explicit_simple_cover(entry, "24") is True
    assert is_explicit_simple_cover(entry, "25") is False
    assert is_explicit_simple_cover(entry, "0007") is True
    assert is_explicit_simple_cover(entry, "28#4#02") is True

    assert _is_non_calibratable_cover(hass, entry, gateway.mac, "23") is True
    assert _is_non_calibratable_cover(hass, entry, gateway.mac, "24") is True
    assert _is_non_calibratable_cover(hass, entry, gateway.mac, "0007") is True
    assert _is_non_calibratable_cover(hass, entry, gateway.mac, "28#4#02") is True
    assert _is_non_calibratable_cover(hass, entry, gateway.mac, "22") is False

    # 2. async_setup_entry creates GuidedCoverCalibrationButtonEntity and skips per-cover button for explicit simple,
    #    while _GatewayCoverCalibrationButtonBase._cover_entity_ids() filters empty device_id and IgnoredAddresses
    ent_reg = er.async_get(hass)
    e21 = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-21", suggested_object_id="timed_21", config_entry=entry
    )
    e22 = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-22", suggested_object_id="zero_22", config_entry=entry
    )
    ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-23", suggested_object_id="simple_23", config_entry=entry
    )
    ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-26", suggested_object_id="ignored_26", config_entry=entry
    )
    ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-", suggested_object_id="corrupt_empty", config_entry=entry
    )
    ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-1-51", suggested_object_id="impulse_51", config_entry=entry
    )
    hass.data[DOMAIN] = {gateway.mac: {CONF_PLATFORMS: {"button": {}}, CONF_ENTITY: gateway}}

    added: list[object] = []
    await async_setup_entry(hass, entry, added.extend)
    guided_btns = [e for e in added if isinstance(e, GuidedCoverCalibrationButtonEntity)]
    all_btns = [e for e in added if isinstance(e, CalibrateAllCoversButtonEntity)]
    per_cover_btns = [e for e in added if isinstance(e, CalibrateCoverButtonEntity)]
    assert len(guided_btns) == 1 and len(all_btns) == 1
    assert sorted(b.unique_id for b in per_cover_btns) == sorted(
        [f"{gateway.mac}-2-21-calibrate", f"{gateway.mac}-2-22-calibrate"]
    )

    guided_btn = guided_btns[0]
    assert guided_btn.unique_id == f"{gateway.mac}-guided-cover-calibration"
    assert guided_btn.translation_key == "guided_cover_calibration"
    assert guided_btn.entity_category == EntityCategory.CONFIG
    assert guided_btn._cover_entity_ids() == sorted([e21.entity_id, e22.entity_id])
    assert guided_btn.available is True

    # 3. Pressing when unavailable logs warning and creates NO issue or notification
    gateway.available = False
    assert guided_btn.available is False
    with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
        await guided_btn.async_press()
        mock_notify.assert_not_called()
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry.entry_id}"
        )
        is None
    )

    # 4. Pressing when available creates gateway issue + persistent notification linking to /config/repairs
    gateway.available = True
    with patch("custom_components.myhome.button.persistent_notification.async_create") as mock_notify:
        await guided_btn.async_press()
        mock_notify.assert_called_once()
        notif_msg = mock_notify.call_args.args[1]
        assert "/config/repairs" in notif_msg
        assert (
            mock_notify.call_args.kwargs["notification_id"]
            == cover_manual_calibration_notification_id(entry.entry_id)
        )
    gw_issue_id = f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry.entry_id}"
    gw_issue = ir.async_get(hass).async_get_issue(DOMAIN, gw_issue_id)
    assert gw_issue is not None and gw_issue.is_fixable
    assert gw_issue.translation_placeholders == {"target": "F454 Main"}

    # 5. @gdluck #2b: Ignoring gateway issue and pressing button again clears dismissed_version
    ir.async_get(hass).async_ignore(DOMAIN, gw_issue_id, True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, gw_issue_id).dismissed_version is not None
    with patch("custom_components.myhome.button.persistent_notification.async_create"):
        await guided_btn.async_press()
    assert ir.async_get(hass).async_get_issue(DOMAIN, gw_issue_id).dismissed_version is None


async def test_calibrate_cover_mode_guided_auto_cutoff_rejections_and_zero_travel_promotion(
    hass, gateway, clock, fake_time, sleeps
) -> None:
    """myhome.calibrate_cover supports mode=guided without moving, rejects invalid targets, creates cutoff issue in auto, and promotes travel_time:0."""
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN
    from custom_components.myhome.cover import MyHOMEImpulseCover, MyHOMEScopeCover
    from custom_components.myhome.cover_scope import CoverScope
    from custom_components.myhome.repairs import (
        ISSUE_COVER_CALIBRATION_CUTOFF,
        ISSUE_COVER_MANUAL_CALIBRATION,
        cover_manual_calibration_notification_id,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Main",
        data={"mac": gateway.mac},
        unique_id=gateway.mac,
        options={},
    )
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    # 1. mode="guided" on timed cover creates per-cover issue + notification without energizing relays
    cover = _make_cover(hass, gateway, device_id="21", where="21", name="Living Blind")
    gateway.deliveries.clear()
    with patch("custom_components.myhome.cover.persistent_notification.async_create") as mock_notify:
        res = await cover.async_calibrate(mode="guided")
        assert res == {
            "mode": "guided",
            "entity_id": cover.entity_id,
            "device_id": "21",
        }
        assert gateway.deliveries == []
        mock_notify.assert_called_once()
        assert "/config/repairs" in mock_notify.call_args.args[1]
        assert (
            mock_notify.call_args.kwargs["notification_id"]
            == cover_manual_calibration_notification_id(entry.entry_id, "21")
        )
    per_issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry.entry_id}_21"
    )
    assert per_issue is not None and per_issue.is_fixable
    assert per_issue.translation_placeholders == {"target": "Living Blind"}

    # 2. Rejections: native Dim 10, scope, explicit strategy: simple, impulse cover
    native_cover = _make_cover(
        hass, gateway, device_id="22", where="22", name="Native 22", advanced=True
    )
    with pytest.raises(HomeAssistantError) as err_native:
        await native_cover.async_calibrate(mode="guided")
    assert err_native.value.translation_key == "cover_reports_position"

    scope_cover = MyHOMEScopeCover(
        hass=hass,
        name="Area 1",
        entity_name=None,
        device_id="1",
        who="2",
        where="1",
        interface=None,
        advanced=False,
        manufacturer="BTicino",
        model="Shutter",
        gateway=gateway,
        travel_time=25,
        scope=CoverScope.of("1"),
    )
    with pytest.raises(HomeAssistantError) as err_scope:
        await scope_cover.async_calibrate(mode="guided")
    assert err_scope.value.translation_key == "cover_not_calibratable"

    simple_cover = _make_cover(
        hass, gateway, device_id="23", where="23", name="Simple 23", strategy_name="simple"
    )
    with pytest.raises(HomeAssistantError) as err_simple:
        await simple_cover.async_calibrate(mode="guided")
    assert err_simple.value.translation_key == "cover_not_calibratable"
    with pytest.raises(HomeAssistantError) as err_simple_auto:
        await simple_cover.async_calibrate(mode="auto")
    assert err_simple_auto.value.translation_key == "cover_not_calibratable"

    from homeassistant.components.cover import CoverDeviceClass

    impulse = MyHOMEImpulseCover(
        hass=hass,
        name="Garage Gate",
        entity_name=None,
        device_id="51",
        who="1",
        where="51",
        interface=None,
        device_class=CoverDeviceClass.GATE,
        travel_time=20,
        pulse_duration=0.5,
        min_cycle_time=5.0,
        pin_code=None,
        state_sensor=None,
        manufacturer="BTicino",
        model="F411",
        gateway=gateway,
    )
    with pytest.raises(ServiceValidationError):
        await impulse.async_calibrate(mode="guided")

    # 3. travel_time: 0 without strategy: simple calibrates and promotes to TimedCurtainStrategy
    zero_cover = _make_cover(
        hass, gateway, device_id="24", where="24", name="Zero 24", travel_time=0
    )
    assert zero_cover.strategy.assumed_state is True
    task_z = asyncio.create_task(zero_cover.async_calibrate(mode="auto"))
    for direction_frame, run_s in (("1", 20.0), ("2", 17.5), ("1", 18.5)):
        await _yield()
        _, written = gateway.deliveries[-1]
        clock.now += 0.2
        written.set_result(clock.now)
        await _yield()
        clock.now += 0.5
        zero_cover.handle_event(OWNEvent.parse(f"*2*{direction_frame}*24##"))
        await _yield()
        clock.now += run_s
        zero_cover.handle_event(OWNEvent.parse("*2*0*24##"))
        await _yield()
    res_z = await asyncio.wait_for(task_z, 5)
    assert res_z["down"] == pytest.approx(17.5, abs=0.01)
    assert zero_cover.strategy.assumed_state is False

    # 4. mode="auto" hitting CalibrationCutoff directly creates ISSUE_COVER_CALIBRATION_CUTOFF in cover.py
    cutoff_id = f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry.entry_id}_21"
    assert ir.async_get(hass).async_get_issue(DOMAIN, cutoff_id) is None
    task_c = asyncio.create_task(cover.async_calibrate(mode="auto"))
    await _drive_run(cover, gateway, clock, direction_frame="1", write_delay=0.2, motor_delay=0.5, run=25.0)
    await _drive_run(cover, gateway, clock, direction_frame="2", write_delay=0.2, motor_delay=0.5, run=60.9)
    with pytest.raises(CalibrationCutoff):
        await asyncio.wait_for(task_c, 5)
    cutoff_issue = ir.async_get(hass).async_get_issue(DOMAIN, cutoff_id)
    assert cutoff_issue is not None and cutoff_issue.is_fixable
    assert cutoff_issue.translation_placeholders["limit"] == "60"


async def test_confirm_end_stops_assumed_state_guard_and_manual_issue_cleanup_hooks(
    hass, gateway
) -> None:
    """confirm_closed_end_stop, assumed_state guard on both end stops, and manual issue cleanup on removal/save/Dim10."""
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import DOMAIN
    from custom_components.myhome.data import MyHOMERuntimeData
    from custom_components.myhome.repairs import (
        ISSUE_COVER_MANUAL_CALIBRATION,
        async_create_cover_manual_calibration_issue,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={"mac": gateway.mac}, unique_id=gateway.mac, options={})
    entry.add_to_hass(hass)
    gateway.config_entry = entry

    # 1. confirm_closed_end_stop() on Venetian timed cover sets position=0, is_closed=True, tilt=0, drift=0
    venetian = _make_cover(hass, gateway, device_id="21", where="21", name="Venetian 21", slat_tilt=True)
    venetian._attr_current_cover_position = 65
    venetian._attr_current_cover_tilt_position = 40
    venetian._attr_is_closed = False
    venetian._position_drift_bound = 3.2
    venetian.async_write_ha_state.reset_mock()
    venetian.confirm_closed_end_stop()
    assert venetian.current_cover_position == 0
    assert venetian.current_cover_tilt_position == 0
    assert venetian.is_closed is True
    assert venetian._position_drift_bound == 0.0
    venetian.async_write_ha_state.assert_called_once()

    # 2. assumed_state=True guard on BOTH confirm_open_end_stop() and confirm_closed_end_stop()
    simple = _make_cover(hass, gateway, device_id="22", where="22", name="Simple 22", strategy_name="simple")
    assert simple.strategy.assumed_state is True
    simple._attr_current_cover_position = None
    simple._attr_is_closed = None
    simple.async_write_ha_state.reset_mock()
    simple.confirm_open_end_stop()
    simple.confirm_closed_end_stop()
    assert simple.current_cover_position is None
    assert simple.is_closed is None
    simple.async_write_ha_state.assert_not_called()

    # 3. Per-cover manual issue cleanup on async_set_travel_time (full down+up only, not partial slat_time),
    #    Dim 10 promotion (_persist_advanced_cover), and cleanup_removed_cover_state (async_removed_from_registry).
    issue_reg = ir.async_get(hass)

    # 3a. async_set_travel_time(slat_time=...) preserves manual issue; full down+up clears it
    issue_21 = async_create_cover_manual_calibration_issue(
        hass, entry.entry_id, device_id="21", entity_id=venetian.entity_id, cover_name="Venetian 21"
    )
    assert issue_reg.async_get_issue(DOMAIN, issue_21) is not None
    await venetian.async_set_travel_time(slat_time=1.8)
    assert issue_reg.async_get_issue(DOMAIN, issue_21) is not None
    await venetian.async_set_travel_time(travel_time_down=20.0, travel_time_up=21.0)
    assert issue_reg.async_get_issue(DOMAIN, issue_21) is None

    # 3b. Dim 10 promotion clears per-cover manual issue (and keeps gateway issue while another cover remains)
    ent_reg = er.async_get(hass)
    reg_23 = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-23", suggested_object_id="promo_23", config_entry=entry
    )
    reg_24 = ent_reg.async_get_or_create(
        "cover", DOMAIN, f"{gateway.mac}-2-24", suggested_object_id="rem_24", config_entry=entry
    )
    cov_23 = _make_cover(hass, gateway, device_id="23", where="23", name="Promo 23")
    cov_23.entity_id = reg_23.entity_id
    cov_23.registry_entry = reg_23
    cov_24 = _make_cover(hass, gateway, device_id="24", where="24", name="Removed 24")
    cov_24.entity_id = reg_24.entity_id
    cov_24.registry_entry = reg_24
    runtime = MyHOMERuntimeData(gateway=gateway)
    runtime.entities["cover"] = {"23": cov_23, "24": cov_24}
    entry.runtime_data = runtime

    gw_issue = async_create_cover_manual_calibration_issue(
        hass, entry.entry_id, gateway_name="F454"
    )
    issue_23 = async_create_cover_manual_calibration_issue(
        hass, entry.entry_id, device_id="23", entity_id=cov_23.entity_id, cover_name="Promo 23"
    )
    assert issue_reg.async_get_issue(DOMAIN, issue_23) is not None
    cov_23._advanced = True
    cov_23._persist_advanced_cover()
    assert issue_reg.async_get_issue(DOMAIN, issue_23) is None
    assert issue_reg.async_get_issue(DOMAIN, gw_issue) is not None  # cov_24 still calibratable

    # 3c. cleanup_removed_cover_state() clears per-cover manual issue AND prunes gateway issue when 0 calibratable remain
    issue_24 = async_create_cover_manual_calibration_issue(
        hass, entry.entry_id, device_id="24", entity_id=cov_24.entity_id, cover_name="Removed 24"
    )
    assert issue_reg.async_get_issue(DOMAIN, issue_24) is not None
    ent_reg.async_remove(reg_24.entity_id)
    await cov_24.async_removed_from_registry()
    assert issue_reg.async_get_issue(DOMAIN, issue_24) is None
    assert issue_reg.async_get_issue(DOMAIN, gw_issue) is None
    assert issue_24 == f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry.entry_id}_24"


async def test_legacy_cutoff_excludes_explicit_simple_and_service_schema_stop_written_and_wall_settle(
    hass, gateway
) -> None:
    """Verify @gdluck #1 (simple legacy cutoff exclusion), #38 #4 (HA calibrate_cover service call), and #39 #1/#3."""
    import logging
    from datetime import timedelta

    import voluptuous as vol
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.helpers.entity_platform import EntityPlatform
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome import cover as cover_module
    from custom_components.myhome.const import (
        CONF_ENTITY,
        CONF_PLATFORMS,
        CONF_STRATEGY,
        DOMAIN,
        SERVICE_CALIBRATE_COVER,
    )
    from custom_components.myhome.cover import async_sync_cover_calibration_issues
    from custom_components.myhome.data import MyHOMERuntimeData
    from custom_components.myhome.repairs import (
        ISSUE_COVER_LEGACY_CUTOFF,
        ISSUE_COVER_MANUAL_CALIBRATION,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Svc",
        data={"mac": gateway.mac},
        unique_id=gateway.mac,
        options={
            CONF_COVER_TRAVEL_TIMES: {
                "21": {"down": 61.0, "up": 61.0},  # live explicit simple -> must NOT flag
                "22": {"down": 61.0, "up": 61.0},  # YAML explicit simple -> must NOT flag
                "23": {"down": 61.0, "up": 61.0},  # timed -> flagged
            }
        },
    )
    entry.add_to_hass(hass)
    gateway.config_entry = entry
    gateway.unique_id = gateway.mac

    ent_reg = er.async_get(hass)
    for dev_id in ("21", "22", "23"):
        ent_reg.async_get_or_create("cover", DOMAIN, f"{gateway.mac}-2-{dev_id}", config_entry=entry)

    simple_live = _make_cover(
        hass, gateway, device_id="21", where="21", name="Simple Live", strategy_name="simple"
    )
    timed_23 = _make_cover(hass, gateway, device_id="23", where="23", name="Timed 23")
    runtime = MyHOMERuntimeData(
        gateway=gateway,
        platforms={
            "cover": {
                "22": {"where": "22", CONF_STRATEGY: "simple"},
            }
        },
    )
    runtime.entities["cover"] = {"21": simple_live, "23": timed_23}
    entry.runtime_data = runtime

    # 1. @gdluck #1: async_sync_cover_calibration_issues skips both live and YAML-only explicit simple covers
    issue_reg = ir.async_get(hass)
    async_sync_cover_calibration_issues(hass, entry)
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_21") is None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_22") is None
    assert issue_reg.async_get_issue(DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry.entry_id}_23") is not None

    # 2. #39 #1: async_stop_and_wait_written handles Future success, failure/cancel/timeout, and non-Future return
    ok_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    ok_fut.set_result(1.0)
    with patch.object(timed_23, "_async_stop", AsyncMock(return_value=ok_fut)):
        assert await timed_23.async_stop_and_wait_written(timeout=0.05) is True

    err_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    err_fut.set_exception(RuntimeError("nack"))
    with patch.object(timed_23, "_async_stop", AsyncMock(return_value=err_fut)):
        assert await timed_23.async_stop_and_wait_written(timeout=0.05) is False

    pending_fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
    with patch.object(timed_23, "_async_stop", AsyncMock(return_value=pending_fut)):
        assert await timed_23.async_stop_and_wait_written(timeout=0.01) is False

    with patch.object(timed_23, "_async_stop", AsyncMock(return_value=None)):
        assert await timed_23.async_stop_and_wait_written(timeout=0.05) is True

    # 3. #39 #3: Wall-switch move during guided timing arms _wall_settle_unsub when end_manual_timing() restores timer
    assert timed_23.begin_manual_timing("flow_owner") is True
    timed_23.handle_event(OWNEvent.parse("*2*1*23##"))
    assert timed_23.is_opening is True
    assert timed_23._wall_settle_unsub is None  # suppressed while manual timing owns cover
    timed_23.end_manual_timing("flow_owner")
    assert timed_23._wall_settle_unsub is not None  # armed immediately by _recompute_active_settle()!
    timed_23.handle_event(OWNEvent.parse("*2*0*23##"))

    # 4. #38 #4: Real hass.services.async_call("myhome", "calibrate_cover", ...) multi-cover fan-out & schema validation
    mac_svc = "00:03:50:00:00:99"
    gw_svc = MagicMock()
    gw_svc.mac = mac_svc
    gw_svc.unique_id = mac_svc
    gw_svc.log_id = "[SVC GW]"
    gw_svc.available = True
    gw_svc.is_who_available = lambda _w: True
    gw_svc.availability_signal = f"avail_{mac_svc}"
    gw_svc.device_registry_id = None
    gw_svc.send = AsyncMock()
    gw_svc.send_status_request = AsyncMock()

    entry_svc = MockConfigEntry(
        domain=DOMAIN, title="SVC GW", data={"mac": mac_svc}, unique_id=mac_svc, options={}
    )
    entry_svc.add_to_hass(hass)
    gw_svc.config_entry = entry_svc
    hass.data[DOMAIN] = {
        mac_svc: {
            CONF_ENTITY: gw_svc,
            CONF_PLATFORMS: {
                "cover": {
                    "31": {"where": "31", "who": "2", "name": "Svc Cover A"},
                    "32": {"where": "32", "who": "2", "name": "Svc Cover B"},
                }
            },
        }
    }
    attach_runtime(hass, entry_svc)
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="cover",
        platform_name=DOMAIN,
        platform=cover_module,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    assert await platform.async_setup_entry(entry_svc)
    await hass.async_block_till_done()
    try:
        eids = sorted(platform.entities.keys())
        assert len(eids) == 2

        # Ignore one issue beforehand to also verify @gdluck #2b via service call
        from custom_components.myhome.repairs import async_create_cover_manual_calibration_issue

        async_create_cover_manual_calibration_issue(
            hass, entry_svc.entry_id, device_id="31", cover_name="Svc Cover A"
        )
        ir.async_get(hass).async_ignore(
            DOMAIN, f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry_svc.entry_id}_31", True
        )

        await hass.services.async_call(
            DOMAIN,
            SERVICE_CALIBRATE_COVER,
            {"entity_id": eids, "mode": "guided"},
            blocking=True,
        )
        gw_svc.send.assert_not_called()
        for dev_slug in ("31", "32"):
            iss = ir.async_get(hass).async_get_issue(
                DOMAIN, f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry_svc.entry_id}_{dev_slug}"
            )
            assert iss is not None and iss.dismissed_version is None

        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_CALIBRATE_COVER,
                {"entity_id": eids[0], "mode": "invalid_mode"},
                blocking=True,
            )
    finally:
        await platform.async_reset()


