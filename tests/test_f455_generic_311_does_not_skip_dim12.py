"""Regression tests for inferred WHO=4 climate mode provenance (``#0`` & synthetic ``*4*311*#Z##``).

Live F455 1.0.76 plant capture (2026-12-01):
* Central unit #0 reported conditioning (``*4*2101*#0##``), and standalone zone 2 was in heating
  at 24.5 C (``*4*1*2##``, ``*#4*2*12*0245*3##``).
* During zone 2's silent-zone poll (``['*#4*2*13##', '*#4*2*14##', '*#4*2*12##']``):
  - ``*#4*2*13##`` answered ``*#4*2*13*00##``,
  - 4 ms later the F455 firmware synthesized ``*4*311*#2##``,
  - 0.5 s later, inside the 0.75 s pacing gap before ``*#4*2*14##`` was sent,
    ``_GENERIC_ZONE_FRAME_HOLD`` released ``*4*311*#2##`` and set ``hvac_mode = auto``,
  - ``*#4*2*14##`` answered ``*#4*2*14*0245*3##``,
  - ``_silent_read_answered('*#4*2*12##')`` saw ``hvac_mode == auto`` and skipped ``*#4*2*12##``.
* Also covers the provenance follow-ups across ``async_restore_last_state``,
  ``_core_zone_state_reported``, ``_silent_zone_reads``, ``_is_off``,
  ``_mark_standalone_detected``, ``_apply_zone_state``, ``MESSAGE_TYPE_SEASON``,
  ``generic_central_applied``, and ``_handle_central_mode_update``.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate.const import HVACAction, HVACMode
from homeassistant.core import State
from OWNd.message import OWNHeatingEvent

from custom_components.myhome import climate as climate_module
from custom_components.myhome.climate import MyHOMEClimate
from tests.test_f455_zone_polling import _handler, _queued, _ready

pytestmark = pytest.mark.usefixtures("fast_bus_pacing")


def _zone(
    hass,
    handler,
    where: str,
    *,
    cooling: bool | None = None,
    attached: bool = True,
) -> MyHOMEClimate:
    zone = MyHOMEClimate(
        hass=hass,
        name=f"Climate Zone {where}",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=cooling,
        fan=False,
        standalone=None,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=handler,
    )
    if attached:
        zone.hass = hass
        zone.platform = MagicMock()
        zone.entity_id = f"climate.climate_zone_{where}"
    else:
        zone.hass = None
        zone.platform = None
        zone.entity_id = None
    zone.async_write_ha_state = MagicMock()
    return zone


def _mark_central_season(handler, season: str) -> None:
    handler.has_central_unit = True
    handler.central_season = season
    handler.central_season_changed_at = 0.0


@pytest.mark.parametrize("cooling", [None, True])
async def test_f455_synthetic_311_after_dim13_does_not_skip_dim12_standalone_heating(
    hass, monkeypatch: pytest.MonkeyPatch, cooling: bool | None
) -> None:
    """Live F455 bug: synthetic *4*311*#2## after *13## must not skip *12## (autodiscovery cooling=None & cooling=True)."""
    monkeypatch.setattr(climate_module, "STANDALONE_SEASON_CONFIRM_DELAY", 0.01)
    monkeypatch.setattr(climate_module, "CENTRAL_SEASON_SETTLE", 0.0)

    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2", cooling=cooling)
    dim12_confirm_sent = False

    def _request_dim(where: str, dim: int, **_kwargs):
        nonlocal dim12_confirm_sent
        if dim == 12:
            dim12_confirm_sent = True
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0245*3##"))
            zone2.handle_event(OWNHeatingEvent("*4*1*2##"))
        return True

    handler.request_zone_dimension = _request_dim

    # Central unit #0 reports conditioning before zone 2's silent-zone poll runs.
    zone2._handle_central_mode_update(HVACMode.COOL)
    assert zone2.hvac_mode == HVACMode.COOL
    assert zone2._mode_inferred is True

    # Temperature, actuator, and fan speed already seen in sweep.
    zone2.handle_event(OWNHeatingEvent("*#4*2#1*20*8##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*19*5*8##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*11*0##"))

    held_timers: list = []

    def _capture_timer(_hass, _delay, cb):
        held_timers.append(cb)
        return lambda: held_timers.remove(cb) if cb in held_timers else None

    monkeypatch.setattr(climate_module, "async_call_later", _capture_timer)

    async def _send(command):
        raw = str(command)
        if raw == "*#4*2*13##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*13*00##"))
            zone2.handle_event(OWNHeatingEvent("*4*311*#2##"))
            assert len(held_timers) == 1
            held_timers.pop()(None)
            assert zone2.hvac_mode == HVACMode.AUTO
        elif raw == "*#4*2*14##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*14*0245*3##"))
        elif raw == "*#4*2*12##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0245*3##"))
            zone2.handle_event(OWNHeatingEvent("*4*1*2##"))

    _ready(handler, side_effect=_send)
    await zone2._poll_if_silent(grace=0)

    assert [f for f in _queued(handler) if not f.endswith("*11##")] == [
        "*#4*2*13##",
        "*#4*2*14##",
        "*#4*2*12##",
    ]
    if zone2._season_check_task is not None:
        await asyncio.wait_for(zone2._season_check_task, timeout=2.0)

    assert dim12_confirm_sent is True
    assert zone2._standalone_detected is True
    assert zone2.hvac_mode == HVACMode.HEAT
    assert HVACMode.AUTO not in zone2.hvac_modes
    assert zone2.extra_state_attributes.get("zone_operation") is None


@pytest.mark.parametrize(
    ("zone_reply", "expected_mode", "expected_op"),
    [
        ("*4*303*2##", HVACMode.OFF, None),
        ("*4*102*2##", HVACMode.OFF, "antifreeze"),
    ],
)
async def test_f455_synthetic_311_does_not_mask_standalone_off_or_antifreeze(
    hass,
    monkeypatch: pytest.MonkeyPatch,
    zone_reply: str,
    expected_mode: HVACMode,
    expected_op: str | None,
) -> None:
    """When standalone zone 2 is OFF or in antifreeze, synthetic *4*311*#2## must not skip *12##."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2", cooling=None)
    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*19*5*0##"))

    held_timers: list = []
    monkeypatch.setattr(
        climate_module,
        "async_call_later",
        lambda _h, _d, cb: (
            held_timers.append(cb),
            lambda: held_timers.remove(cb) if cb in held_timers else None,
        )[1],
    )

    async def _send(command):
        raw = str(command)
        if raw == "*#4*2*13##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*13*00##"))
            zone2.handle_event(OWNHeatingEvent("*4*311*#2##"))
            held_timers.pop()(None)
        elif raw == "*#4*2*14##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*14*0245*3##"))
        elif raw == "*#4*2*12##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0070*3##"))
            zone2.handle_event(OWNHeatingEvent(zone_reply))

    _ready(handler, side_effect=_send)
    await zone2._poll_if_silent(grace=0)

    assert "*#4*2*12##" in _queued(handler)
    assert zone2.hvac_mode == expected_mode
    assert zone2.extra_state_attributes.get("zone_operation") == expected_op


async def test_subordinate_zone_with_real_seasonal_status_still_skips_dim12(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When *4*311*#4## is replaced by *4*211*#4## (real central status), *12## is still skipped."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone4 = _zone(hass, handler, "4", cooling=None)
    zone4.handle_event(OWNHeatingEvent("*#4*4*0*0242##"))
    zone4.handle_event(OWNHeatingEvent("*#4*4*19*5*0##"))
    zone4.handle_event(OWNHeatingEvent("*#4*4*11*0##"))

    held_timers: list = []
    monkeypatch.setattr(
        climate_module,
        "async_call_later",
        lambda _h, _d, cb: (
            held_timers.append(cb),
            lambda: held_timers.remove(cb) if cb in held_timers else None,
        )[1],
    )

    async def _send(command):
        raw = str(command)
        if raw == "*#4*4*13##":
            zone4.handle_event(OWNHeatingEvent("*#4*4*13*00##"))
            zone4.handle_event(OWNHeatingEvent("*4*311*#4##"))
            zone4.handle_event(OWNHeatingEvent("*4*211*#4##"))
        elif raw == "*#4*4*14##":
            zone4.handle_event(OWNHeatingEvent("*#4*4*14*0250*3##"))

    _ready(handler, side_effect=_send)
    await zone4._poll_if_silent(grace=0)

    assert held_timers == []
    assert [f for f in _queued(handler) if not f.endswith("*11##")] == ["*#4*4*13##", "*#4*4*14##"]
    assert zone4.hvac_mode == HVACMode.COOL


async def test_central_zone_with_only_generic_311_keeps_auto_after_dim12_season(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine central-managed zone whose central only sent *4*311*#1## stays AUTO after *4*1*1##."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "heating")
    zone1 = _zone(hass, handler, "1", cooling=None)
    zone1.handle_event(OWNHeatingEvent("*#4*1*0*0210##"))
    zone1.handle_event(OWNHeatingEvent("*#4*1*19*0*0##"))

    held_timers: list = []
    monkeypatch.setattr(
        climate_module,
        "async_call_later",
        lambda _h, _d, cb: (
            held_timers.append(cb),
            lambda: held_timers.remove(cb) if cb in held_timers else None,
        )[1],
    )

    async def _send(command):
        raw = str(command)
        if raw == "*#4*1*13##":
            zone1.handle_event(OWNHeatingEvent("*#4*1*13*00##"))
            zone1.handle_event(OWNHeatingEvent("*4*311*#1##"))
            held_timers.pop()(None)
        elif raw == "*#4*1*14##":
            zone1.handle_event(OWNHeatingEvent("*#4*1*14*0215*3##"))
        elif raw == "*#4*1*12##":
            zone1.handle_event(OWNHeatingEvent("*#4*1*12*0215*3##"))
            zone1.handle_event(OWNHeatingEvent("*4*1*1##"))

    _ready(handler, side_effect=_send)
    await zone1._poll_if_silent(grace=0)

    assert _queued(handler) == ["*#4*1*13##", "*#4*1*14##", "*#4*1*12##"]
    assert zone1.hvac_mode == HVACMode.AUTO
    assert zone1._mode_inferred is False
    assert zone1._silent_zone_reads() == []


async def test_central_mode_broadcast_alone_does_not_skip_dim12_for_silent_zone(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even without *4*311*#2##, #0's season broadcast alone must not suppress *#4*2*12##."""
    monkeypatch.setattr(climate_module, "STANDALONE_SEASON_CONFIRM_DELAY", 0.01)
    monkeypatch.setattr(climate_module, "CENTRAL_SEASON_SETTLE", 0.0)

    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2", cooling=None)

    def _request_dim(where: str, dim: int, **_kwargs):
        if dim == 12:
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0245*3##"))
            zone2.handle_event(OWNHeatingEvent("*4*1*2##"))
        return True

    handler.request_zone_dimension = _request_dim

    zone2._handle_central_mode_update(HVACMode.COOL)
    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*19*0*0##"))

    async def _send(command):
        raw = str(command)
        if raw == "*#4*2*13##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*13*00##"))
        elif raw == "*#4*2*14##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*14*0245*3##"))
        elif raw == "*#4*2*12##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0245*3##"))
            zone2.handle_event(OWNHeatingEvent("*4*1*2##"))

    _ready(handler, side_effect=_send)
    await zone2._poll_if_silent(grace=0)

    if zone2._season_check_task is not None:
        await asyncio.wait_for(zone2._season_check_task, timeout=2.0)

    assert _queued(handler) == ["*#4*2*13##", "*#4*2*14##", "*#4*2*12##"]
    assert zone2._mode_inferred is False
    assert zone2._standalone_detected is True
    assert zone2.hvac_mode == HVACMode.HEAT
    assert HVACMode.AUTO not in zone2.hvac_modes


# ── Post-merge provenance audit follow-up regression tests ───────────────────


async def test_season_frame_exits_inferred_auto_and_drops_auto_mode_on_confirmed_standalone(
    hass,
) -> None:
    """P1 #1: Confirmed standalone zone holding inferred *4*311*#2## AUTO must switch to HEAT and drop AUTO."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "heating")
    # Pre-attach *4*311*#2## applies immediately (line 4746) and sets _mode_inferred = True.
    zone2 = _zone(hass, handler, "2", cooling=None, attached=False)
    zone2.handle_event(OWNHeatingEvent("*4*311*#2##"))
    assert zone2.hvac_mode == HVACMode.AUTO
    assert zone2._mode_inferred is True

    # Zone becomes confirmed standalone before *4*1*2## arrives (e.g. setpoint write on same-season plant).
    zone2._set_standalone_detected(True)
    zone2._refresh_hvac_modes()
    assert zone2.hvac_mode == HVACMode.AUTO
    assert HVACMode.AUTO in zone2.hvac_modes  # kept while AUTO is the active mode

    # Trailing season frame must NOT mistake inferred AUTO for a live Dim 7 schedule.
    zone2.handle_event(OWNHeatingEvent("*4*1*2##"))
    assert zone2._mode_inferred is False
    assert zone2.hvac_mode == HVACMode.HEAT
    assert HVACMode.AUTO not in zone2.hvac_modes

    # Contrast: a live Dim 7 automatic schedule (*#4*2*7*3*0##) IS preserved across *4*1*2##.
    zone_sched = _zone(hass, handler, "5", cooling=None)
    zone_sched.handle_event(OWNHeatingEvent("*#4*5*7*3*0##"))
    zone_sched._set_standalone_detected(True)
    zone_sched._refresh_hvac_modes()
    assert zone_sched.hvac_mode == HVACMode.AUTO
    assert zone_sched._mode_inferred is False
    zone_sched.handle_event(OWNHeatingEvent("*4*1*5##"))
    assert zone_sched.hvac_mode == HVACMode.AUTO


@pytest.mark.parametrize(
    ("initial_frame", "expected_op"),
    [
        ("*4*303*2##", None),
        ("*4*102*2##", "antifreeze"),
    ],
)
async def test_synthetic_311_after_plain_off_or_antifreeze_still_marks_mode_inferred_and_polls_dim12(
    hass,
    monkeypatch: pytest.MonkeyPatch,
    initial_frame: str,
    expected_op: str | None,
) -> None:
    """P1 #2: Trailing synthetic *4*311*#2## overwriting plain-Z OFF/antifreeze keeps *#4*2*12##."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2", cooling=None)
    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*13*00##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*14*0245*3##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*19*0*0##"))

    # Plain-Z OFF / antifreeze arrives first (not yet confirmed standalone or central-managed).
    zone2.handle_event(OWNHeatingEvent(initial_frame))
    assert zone2.hvac_mode == HVACMode.OFF
    assert zone2._mode_inferred is False
    assert zone2._central_zone_seen is False

    # Trailing synthetic *4*311*#2## releases and overwrites mode to AUTO.
    held_timers: list = []
    monkeypatch.setattr(
        climate_module,
        "async_call_later",
        lambda _h, _d, cb: (
            held_timers.append(cb),
            lambda: held_timers.remove(cb) if cb in held_timers else None,
        )[1],
    )
    zone2.handle_event(OWNHeatingEvent("*4*311*#2##"))
    assert len(held_timers) == 1
    held_timers.pop()(None)
    assert zone2.hvac_mode == HVACMode.AUTO
    assert zone2._mode_inferred is True
    assert "*#4*2*12##" in zone2._silent_zone_reads()

    async def _send(command):
        if str(command) == "*#4*2*12##":
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0070*3##"))
            zone2.handle_event(OWNHeatingEvent(initial_frame))

    _ready(handler, side_effect=_send)
    await zone2._poll_if_silent(grace=0)

    assert "*#4*2*12##" in _queued(handler)
    assert zone2.hvac_mode == HVACMode.OFF
    assert zone2.extra_state_attributes.get("zone_operation") == expected_op
    assert zone2._mode_inferred is False

    # Contrast: a zone already seen via a real central #Z frame does NOT mark _mode_inferred.
    zone4 = _zone(hass, handler, "4", cooling=True)
    zone4.handle_event(OWNHeatingEvent("*4*211*#4##"))
    assert zone4._central_zone_seen is True
    assert zone4._mode_inferred is False
    zone4.handle_event(OWNHeatingEvent("*4*311*#4##"))
    held_timers.pop()(None)
    assert zone4._mode_inferred is False


async def test_is_off_and_asleep_treat_inferred_mode_as_potentially_off_and_fall_back_to_direct_write(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #3a: When _own_off is None and mode is inferred, writing held nominal setpoint still tries direct write."""
    monkeypatch.setattr(climate_module, "SETPOINT_CONFIRM_TIMEOUT", 0.01)
    monkeypatch.setattr(climate_module, "SETPOINT_READ_TIMEOUT", 0.02)

    handler = _handler(hass, "F461")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2", cooling=None)
    zone2._handle_central_mode_update(HVACMode.COOL)
    assert zone2._own_off is None
    assert zone2._mode_inferred is True
    assert zone2._is_off() is True
    assert zone2._asleep() is True

    sent_frames: list[str] = []

    async def _send(command):
        raw = str(command)
        sent_frames.append(raw)
        if raw == "*#4*2*14##":
            # Physically OFF thermostat reports its already-stored 20.0 C nominal setpoint.
            zone2.handle_event(OWNHeatingEvent("*#4*2*14*0200*3##"))
        elif raw == "*#4*2*#14*0200*3##":
            # Direct write succeeds and wakes/answers directly.
            zone2.handle_event(OWNHeatingEvent("*#4*2*12*0200*3##"))
            zone2.handle_event(OWNHeatingEvent("*4*1*2##"))
            zone2.handle_event(OWNHeatingEvent("*#4*2*14*0200*3##"))
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(0.0)
        return fut

    handler.send = AsyncMock(side_effect=_send)
    handler.send_status_request = AsyncMock(side_effect=_send)
    handler.request_zone_dimension = MagicMock(return_value=True)

    await zone2.async_set_temperature(temperature=20.0)

    assert "*#4*#2*#14*0200*3##" in sent_frames
    assert "*#4*2*#14*0200*3##" in sent_frames
    assert zone2._standalone_detected is True


async def test_mark_standalone_detected_promotes_season_out_of_inferred_central_off(hass) -> None:
    """P1 #3b: _mark_standalone_detected promotes _season when #0 inferred OFF and _own_off is None."""
    handler = _handler(hass, "F461")
    _mark_central_season(handler, "heating")
    zone2 = _zone(hass, handler, "2", cooling=None)
    zone2._season = "heating"
    zone2._season_reported = True
    zone2._handle_central_mode_update(HVACMode.OFF)
    assert zone2._own_off is None
    assert zone2._mode_inferred is True
    assert zone2.hvac_mode == HVACMode.OFF
    assert zone2.hvac_action == HVACAction.OFF

    zone2._mark_standalone_detected()

    assert zone2.hvac_mode == HVACMode.HEAT
    assert zone2._mode_inferred is False
    assert zone2.hvac_action == HVACAction.IDLE


@pytest.mark.parametrize(
    ("pre_event", "saved_state", "saved_op", "expected_mode", "expected_op"),
    [
        ("central_cool", "off", "antifreeze", HVACMode.OFF, "antifreeze"),
        ("generic_311", "off", "antifreeze", HVACMode.OFF, "antifreeze"),
        ("central_off", "heat", None, HVACMode.HEAT, None),
    ],
)
async def test_restore_discards_pre_restore_inferred_mode_for_saved_standalone_zone(
    hass,
    pre_event: str,
    saved_state: str,
    saved_op: str | None,
    expected_mode: HVACMode,
    expected_op: str | None,
) -> None:
    """P2 #4: Pre-restore #0 or *4*311*#Z## must not clobber restored standalone_detected state."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2", cooling=None, attached=False)

    if pre_event == "central_cool":
        zone2._handle_central_mode_update(HVACMode.COOL)
    elif pre_event == "central_off":
        zone2._handle_central_mode_update(HVACMode.OFF)
        assert zone2.hvac_action == HVACAction.OFF
        assert zone2._actuators_off_by_central is True
    elif pre_event == "generic_311":
        zone2.handle_event(OWNHeatingEvent("*4*311*#2##"))
    assert zone2._mode_inferred is True

    attrs: dict = {"standalone_detected": True, "season": "heating"}
    if saved_op is not None:
        attrs["zone_operation"] = saved_op
    last_state = State("climate.climate_zone_2", saved_state, attrs)

    await zone2.async_restore_last_state(last_state)

    assert zone2._standalone_detected is True
    assert zone2.hvac_mode == expected_mode
    assert zone2._hvac_mode_restored is True
    assert zone2._mode_inferred is False
    assert zone2.extra_state_attributes.get("zone_operation") == expected_op
    assert HVACMode.AUTO not in zone2.hvac_modes
    if expected_mode == HVACMode.HEAT:
        assert zone2.hvac_action is None
        assert zone2._actuators_off_by_central is False


async def test_silent_zone_reads_queues_dim14_when_nominal_from_dim12_under_inferred_mode(
    hass,
) -> None:
    """P2 #5: *#4*Z*14## must be queued when _nominal_from_dim12 was set under _mode_inferred=True."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "conditioning")
    zone2 = _zone(hass, handler, "2", cooling=None)
    zone2._handle_central_mode_update(HVACMode.COOL)
    assert zone2._mode_inferred is True
    assert zone2._hvac_mode_restored is False

    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    zone2.handle_event(OWNHeatingEvent("*#4*2*13*00##"))
    # Protection setpoint arrives while mode is only inferred from #0.
    zone2.handle_event(OWNHeatingEvent("*#4*2*12*0070*3##"))
    assert zone2._nominal_from_dim12 is True
    assert zone2._silent_read_answered("*#4*2*14##") is False
    assert "*#4*2*14##" in zone2._silent_zone_reads()


async def test_core_zone_state_reported_is_false_when_mode_only_inferred_from_central_off(
    hass,
) -> None:
    """P2 #6: #0 OFF + Dim 0 temp must not skip post-discovery *#4*Z## poll on status-capable gateways."""
    handler = _handler(hass, "F461")
    _mark_central_season(handler, "heating")
    zone2 = _zone(hass, handler, "2", cooling=None)

    zone2._handle_central_mode_update(HVACMode.OFF)
    zone2.handle_event(OWNHeatingEvent("*#4*2*0*0231##"))
    assert zone2._temperature_reported() is True
    assert zone2.hvac_mode == HVACMode.OFF
    assert zone2._mode_inferred is True
    assert zone2._core_zone_state_reported() is False

    _ready(handler)
    await zone2._async_send_zone_polls(skip_reported=True)
    assert "*#4*2##" in _queued(handler)


async def test_dim7_noop_zone_state_preserves_mode_inferred_while_real_dim7_clears_it(
    hass,
) -> None:
    """P3 #7: No-op Dim 7 frames must not clear _mode_inferred; real Dim 7 state transitions do."""
    handler = _handler(hass, "MyHomeServer1")
    _mark_central_season(handler, "heating")
    zone2 = _zone(hass, handler, "2", cooling=None)

    # 1. Generic setpoint Dim 7 (*#4*2*7*0*1*0210##) while inferred OFF is a no-op on mode.
    zone2._handle_central_mode_update(HVACMode.OFF)
    assert zone2._mode_inferred is True
    zone2.handle_event(OWNHeatingEvent("*#4*2*7*0*1*0210##"))
    assert zone2.hvac_mode == HVACMode.OFF
    assert zone2._mode_inferred is True

    # 2. Non-mode Dim 7 state (state_31 / state_32) is also a no-op on mode.
    zone2.handle_event(OWNHeatingEvent("*#4*2*7*0*31##"))
    assert zone2._mode_inferred is True

    # 3. Real Dim 7 OFF (*#4*2*7*0*5##) clears _mode_inferred.
    zone2.handle_event(OWNHeatingEvent("*#4*2*7*0*5##"))
    assert zone2.hvac_mode == HVACMode.OFF
    assert zone2._mode_inferred is False

    # 4. Real Dim 7 heating setpoint clears _mode_inferred.
    zone3 = _zone(hass, handler, "3", cooling=None)
    zone3._handle_central_mode_update(HVACMode.COOL)
    assert zone3._mode_inferred is True
    zone3.handle_event(OWNHeatingEvent("*#4*3*7*1*1*0215##"))
    assert zone3.hvac_mode == HVACMode.HEAT
    assert zone3._mode_inferred is False

    # 5. Generic Dim 7 comfort fallback from inferred OFF clears _mode_inferred.
    zone4 = _zone(hass, handler, "4", cooling=None)
    zone4._handle_central_mode_update(HVACMode.OFF)
    assert zone4._mode_inferred is True
    zone4.handle_event(OWNHeatingEvent("*#4*4*7*0*3##"))
    assert zone4._mode_inferred is False


async def test_central_mode_update_preserves_confirmed_mode_provenance(hass) -> None:
    """#0 broadcast sets _mode_inferred when unconfirmed, and keeps False once zone confirmed its mode."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "heating")
    zone3 = _zone(hass, handler, "3", cooling=True)

    # Unconfirmed: #0 OFF sets _mode_inferred = True.
    zone3._handle_central_mode_update(HVACMode.OFF)
    assert zone3.hvac_mode == HVACMode.OFF
    assert zone3._mode_inferred is True

    # Zone confirms its own mode (*4*111*#3##): _mode_inferred becomes False.
    zone3.handle_event(OWNHeatingEvent("*4*111*#3##"))
    assert zone3.hvac_mode == HVACMode.HEAT
    assert zone3._mode_inferred is False

    # Subsequent #0 COOL / OFF broadcasts see mode_was_unconfirmed == False and leave _mode_inferred False.
    zone3._handle_central_mode_update(HVACMode.COOL)
    assert zone3.hvac_mode == HVACMode.COOL
    assert zone3._mode_inferred is False
    zone3._handle_central_mode_update(HVACMode.OFF)
    assert zone3.hvac_mode == HVACMode.OFF
    assert zone3._mode_inferred is False


async def test_opposite_season_frame_preserves_inferred_provenance_until_confirmed_or_restored(
    hass,
) -> None:
    """Opposite-season *4*0/1*Z## keeps _mode_inferred=True while #0 holds the opposite season,
    so restore recovers the live standalone season instead of trapping #0's mode; and replaces
    stale inferred mode immediately when no opposing central season holds it."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "heating")

    # 1. Central #0 holds heating; standalone zone 2 (not yet restored) answers *4*0*2##.
    #    Mode stays HEAT on the single frame (guarding #453), but _mode_inferred stays True so
    #    restoring standalone_detected=True recovers live COOL instead of trapping HEAT forever.
    zone2 = _zone(hass, handler, "2", cooling=None, attached=False)
    zone2._handle_central_mode_update(HVACMode.HEAT)
    assert zone2.hvac_mode == HVACMode.HEAT
    assert zone2._mode_inferred is True

    zone2.handle_event(OWNHeatingEvent("*4*0*2##"))
    assert zone2.hvac_mode == HVACMode.HEAT
    assert zone2._mode_inferred is True

    await zone2.async_restore_last_state(
        State("climate.climate_zone_2", "heat", {"standalone_detected": True})
    )
    assert zone2._standalone_detected is True
    assert zone2.hvac_mode == HVACMode.COOL
    assert zone2._mode_inferred is False
    assert zone2._hvac_mode_restored is False
    assert HVACMode.AUTO not in zone2.hvac_modes

    # 2. When no opposing central season holds the zone (e.g. central_season unknown/cleared),
    #    an inferred opposite-season mode is replaced immediately by the zone's season frame.
    handler_no_season = _handler(hass, "F455")
    zone3 = _zone(hass, handler_no_season, "3", cooling=None, attached=False)
    zone3._handle_central_mode_update(HVACMode.COOL)
    assert zone3.hvac_mode == HVACMode.COOL
    assert zone3._mode_inferred is True

    zone3.handle_event(OWNHeatingEvent("*4*1*3##"))
    assert zone3.hvac_mode == HVACMode.HEAT
    assert zone3._mode_inferred is False
    assert HVACMode.COOL not in zone3.hvac_modes


async def test_restore_recovers_live_mode_and_clears_clobbered_actuators_for_standalone_zone(
    hass,
) -> None:
    """Pre-restore *4*311*#Z## + live plain-Z frames (either order) and #0 OFF actuator clobber."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "heating")

    # Order A: *4*311*#2## then *4*1*2## before restore (trailing season cleared _mode_inferred
    # while leaving _generic_central_mode_active=True).
    zone_a = _zone(hass, handler, "2", cooling=None, attached=False)
    zone_a.handle_event(OWNHeatingEvent("*4*311*#2##"))
    zone_a.handle_event(OWNHeatingEvent("*4*1*2##"))
    assert zone_a.hvac_mode == HVACMode.AUTO
    assert zone_a._mode_inferred is False
    assert zone_a._generic_central_mode_active is True

    await zone_a.async_restore_last_state(
        State("climate.climate_zone_2", "cool", {"standalone_detected": True, "cooling_seen": True})
    )
    assert zone_a._standalone_detected is True
    assert zone_a.hvac_mode == HVACMode.HEAT
    assert zone_a._hvac_mode_restored is False
    assert zone_a._generic_central_mode_active is False
    assert HVACMode.AUTO not in zone_a.hvac_modes

    # Order B: live *4*1*2## then synthetic *4*311*#2## before restore; live HEAT wins over stale saved cool.
    zone_b = _zone(hass, handler, "3", cooling=None, attached=False)
    zone_b.handle_event(OWNHeatingEvent("*4*1*3##"))
    zone_b.handle_event(OWNHeatingEvent("*4*311*#3##"))
    assert zone_b.hvac_mode == HVACMode.AUTO
    assert zone_b._mode_inferred is True

    await zone_b.async_restore_last_state(
        State("climate.climate_zone_3", "cool", {"standalone_detected": True, "cooling_seen": True})
    )
    assert zone_b.hvac_mode == HVACMode.HEAT
    assert zone_b._hvac_mode_restored is False
    assert zone_b._mode_inferred is False

    # Order C: live *4*303*4## (OFF) then synthetic *4*311*#4##; live OFF wins over stale saved heat.
    zone_c = _zone(hass, handler, "4", cooling=None, attached=False)
    zone_c.handle_event(OWNHeatingEvent("*4*303*4##"))
    zone_c.handle_event(OWNHeatingEvent("*4*311*#4##"))
    assert zone_c.hvac_mode == HVACMode.AUTO
    assert zone_c._mode_inferred is True

    await zone_c.async_restore_last_state(
        State("climate.climate_zone_4", "heat", {"standalone_detected": True})
    )
    assert zone_c.hvac_mode == HVACMode.OFF
    assert zone_c.hvac_action == HVACAction.OFF
    assert zone_c._hvac_mode_restored is False

    # Order A2: *4*311*#2## -> *4*1*2## followed by #0 OFF before restore must not drop provenance.
    zone_a2 = _zone(hass, handler, "6", cooling=None, attached=False)
    zone_a2.handle_event(OWNHeatingEvent("*4*311*#6##"))
    zone_a2.handle_event(OWNHeatingEvent("*4*1*6##"))
    assert zone_a2._mode_inferred is False
    assert zone_a2._generic_central_mode_active is True
    zone_a2._handle_central_mode_update(HVACMode.OFF)
    assert zone_a2._mode_inferred is True
    assert zone_a2._generic_central_mode_active is False

    await zone_a2.async_restore_last_state(
        State("climate.climate_zone_6", "cool", {"standalone_detected": True, "cooling_seen": True})
    )
    assert zone_a2._standalone_detected is True
    assert zone_a2.hvac_mode == HVACMode.HEAT
    assert zone_a2.hvac_action == HVACAction.IDLE
    assert zone_a2._hvac_mode_restored is False
    assert zone_a2._mode_inferred is False

    # Order D: live actuator activity + live *4*1*5## clobbered by pre-restore #0 OFF (no manual
    # _mode_inferred injection) -> restore recovers live HEAT / IDLE, clears forced-off actuator
    # & Dim 19 source state so Dim 19/20 re-poll, and requests Dim 20 again=True on attached F461.
    f461 = _handler(hass, "F461")
    _mark_central_season(f461, "heating")
    f461.request_zone_dimension = MagicMock(return_value=True)
    zone_d = _zone(hass, f461, "5", cooling=None, attached=True)
    zone_d.handle_event(OWNHeatingEvent("*#4*5#1*20*8##"))
    zone_d.handle_event(OWNHeatingEvent("*#4*5*19*0*1##"))
    zone_d.handle_event(OWNHeatingEvent("*4*1*5##"))
    assert zone_d._mode_inferred is False
    assert zone_d._active_source == "zone"
    assert zone_d._active_sides == (True, False)
    assert zone_d._silent_read_answered("*#4*5*19##") is True

    zone_d._handle_central_mode_update(HVACMode.OFF)
    assert zone_d._mode_inferred is True
    assert zone_d._actuators_off_by_central is True
    assert zone_d._actuators_assumed_off == {"1"}
    assert zone_d._actuator_states == {"1": False}
    assert zone_d._zone_active is False

    f461.request_zone_dimension.reset_mock()
    await zone_d.async_restore_last_state(
        State("climate.climate_zone_5", "cool", {"standalone_detected": True})
    )
    assert zone_d.hvac_mode == HVACMode.HEAT
    assert zone_d.hvac_action == HVACAction.IDLE
    assert zone_d._mode_inferred is False
    assert zone_d._actuators_off_by_central is False
    assert zone_d._actuators_assumed_off == set()
    assert zone_d._zone_active is None
    assert zone_d._active_source is None
    assert zone_d._active_sides is None
    assert zone_d._silent_read_answered("*#4*5*19##") is False
    assert zone_d._actuator_states == {}
    f461.request_zone_dimension.assert_called_once_with("5", 20, again=True)

    # Unconfirmed-topology plain-Z zone overridden by #0 COOL before restore also marks inferred.
    zone_e = _zone(hass, handler, "7", cooling=None, attached=False)
    zone_e.handle_event(OWNHeatingEvent("*4*1*7##"))
    assert zone_e._mode_inferred is False
    zone_e._handle_central_mode_update(HVACMode.COOL)
    assert zone_e.hvac_mode == HVACMode.COOL
    assert zone_e._mode_inferred is True

    await zone_e.async_restore_last_state(
        State("climate.climate_zone_7", "cool", {"standalone_detected": True})
    )
    assert zone_e.hvac_mode == HVACMode.HEAT
    assert zone_e._mode_inferred is False


@pytest.mark.parametrize(
    ("frame", "expected_op"),
    [
        ("*4*310*#2##", "manual"),
        ("*4*304*#2##", "timed_manual"),
    ],
)
async def test_synthetic_310_and_304_operation_cleared_on_standalone_and_season(
    hass, frame: str, expected_op: str
) -> None:
    """Synthetic F455 *4*310*#Z## / *4*304*#Z## must not leave stale manual/timed_manual on standalone."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "heating")

    # 1. Cleared when standalone detection settles via _set_standalone_detected(True).
    zone2 = _zone(hass, handler, "2", cooling=None, attached=False)
    zone2.handle_event(OWNHeatingEvent(frame))
    assert zone2.extra_state_attributes.get("zone_operation") == expected_op
    assert zone2._generic_central_mode_active is True

    zone2._set_standalone_detected(True)
    assert zone2.extra_state_attributes.get("zone_operation") is None

    # 2. Trailing *4*1*2## on a standalone zone holding synthetic 310/304 exits AUTO and clears op.
    zone3 = _zone(hass, handler, "3", cooling=None, attached=False)
    zone3.handle_event(OWNHeatingEvent(frame))
    zone3._standalone_detected = True  # simulate already standalone without calling setter
    zone3._refresh_hvac_modes()
    zone3.handle_event(OWNHeatingEvent("*4*1*3##"))
    assert zone3.hvac_mode == HVACMode.HEAT
    assert zone3.extra_state_attributes.get("zone_operation") is None
    assert zone3._generic_central_mode_active is False


async def test_unsupported_season_or_mode_frame_preserves_mode_inferred(hass) -> None:
    """Rejected/unsupported season, mode, or mode_target frames must not clear _mode_inferred."""
    handler = _handler(hass, "F455")
    _mark_central_season(handler, "heating")
    zone2 = _zone(hass, handler, "2", cooling=False)
    zone2._handle_central_mode_update(HVACMode.HEAT)
    assert zone2._mode_inferred is True

    # Cooling is explicitly disabled: conditioning season/mode/mode_target cannot confirm mode.
    zone2.handle_event(OWNHeatingEvent("*4*0*2##"))
    assert zone2.hvac_mode == HVACMode.HEAT
    assert zone2._mode_inferred is True

    zone2.handle_event(OWNHeatingEvent("*4*210*#2##"))
    assert zone2.hvac_mode == HVACMode.HEAT
    assert zone2._mode_inferred is True

    zone2.handle_event(OWNHeatingEvent("*4*210#0210*#2##"))
    assert zone2.hvac_mode == HVACMode.HEAT
    assert zone2._mode_inferred is True

    # A valid heating mode_target frame confirms the mode and clears _mode_inferred.
    zone2.handle_event(OWNHeatingEvent("*4*110#0210*#2##"))
    assert zone2.hvac_mode == HVACMode.HEAT
    assert zone2._mode_inferred is False

    # Rejected conditioning mode / mode_target on a cooling=False zone with a restored mode must
    # also keep _hvac_mode_restored=True (so mode_known stays False for silent-zone polling).
    zone_restored = _zone(hass, handler, "4", cooling=False, attached=False)
    await zone_restored.async_restore_last_state(State("climate.climate_zone_4", "heat", {}))
    assert zone_restored.hvac_mode == HVACMode.HEAT
    assert zone_restored._hvac_mode_restored is True

    zone_restored.handle_event(OWNHeatingEvent("*4*210*4##"))
    assert zone_restored.hvac_mode == HVACMode.HEAT
    assert zone_restored._hvac_mode_restored is True

    zone_restored.handle_event(OWNHeatingEvent("*4*210#0210*4##"))
    assert zone_restored.hvac_mode == HVACMode.HEAT
    assert zone_restored._hvac_mode_restored is True

    # A generic central frame (*4*311*#4##) replacing a restored mode clears _hvac_mode_restored
    # while marking _mode_inferred=True; a valid heating mode_target clears both.
    zone_restored.handle_event(OWNHeatingEvent("*4*311*#4##"))
    assert zone_restored.hvac_mode == HVACMode.AUTO
    assert zone_restored._hvac_mode_restored is False
    assert zone_restored._mode_inferred is True

    zone_restored.handle_event(OWNHeatingEvent("*4*110#0210*#4##"))
    assert zone_restored.hvac_mode == HVACMode.HEAT
    assert zone_restored._hvac_mode_restored is False
    assert zone_restored._mode_inferred is False
