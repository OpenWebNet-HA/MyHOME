"""Climate restore across Home Assistant display units and temperature APIs."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import DATA_COMPONENT
from homeassistant.const import UnitOfTemperature
from homeassistant.core import State
from homeassistant.helpers.restore_state import RestoredExtraData
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM
from OWNd.message import OWNHeatingEvent
from pytest_homeassistant_custom_component.common import mock_restore_cache

from custom_components.myhome.climate import _NATIVE_TEMPERATURE_API, MyHOMEClimate
from tests.test_issue_981_climate_companion_sensors import _make_gateway


def _entity(hass, *, central=False):
    where = "#0#1" if central else "2"
    entity = MyHOMEClimate(
        hass=hass,
        name="Central" if central else "Zone",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=True,
        fan=False,
        standalone=not central,
        central=central,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=_make_gateway(),
    )
    entity.entity_id = "climate.central" if central else "climate.zone"
    return entity


def _assert_native(entity):
    """Exercise the actual ClimateEntity API exposed by each installed Core."""
    assert _NATIVE_TEMPERATURE_API == hasattr(ClimateEntity, "native_temperature_unit")
    if _NATIVE_TEMPERATURE_API:
        assert entity.native_temperature_unit == UnitOfTemperature.CELSIUS
        assert entity.native_current_temperature == 20.0
        assert entity.native_target_temperature == 21.0
    else:
        assert entity.temperature_unit == UnitOfTemperature.CELSIUS
        assert entity.current_temperature == 20.0
        assert entity.target_temperature == 21.0
    expected_min = min(5.0, round(5.0 + entity._applied_local_offset, 1))
    expected_max = max(40.0, round(40.0 + entity._applied_local_offset, 1))
    assert (entity.min_temp, entity.max_temp) == (expected_min, expected_max)


async def test_legacy_fahrenheit_restore(hass):
    """HA converts current and target for display, while custom attributes stay in °C."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert await async_setup_component(hass, "climate", {})
    component = hass.data[DATA_COMPONENT]
    zone = _entity(hass)
    mock_restore_cache(
        hass,
        [
            State(
                zone.entity_id,
                "heat",
                {
                    "current_temperature": 68.0,
                    "temperature": 69.8,
                    "local_target_temperature": 21.0,
                    "nominal_temperature": 19.0,
                    "local_offset": 2,
                },
            )
        ],
    )
    await component.async_add_entities([zone])
    _assert_native(zone)
    attrs = hass.states.get(zone.entity_id).attributes
    assert attrs["current_temperature"] == 68.0
    assert attrs["temperature"] == 69.8
    assert attrs["local_target_temperature"] == 21.0
    assert attrs["nominal_temperature"] == 19.0
    assert attrs["local_offset"] == 2
    await component.async_remove_entity(zone.entity_id)


@pytest.mark.parametrize(
    ("before", "after", "old_target", "new_target", "request_temp"),
    [
        (METRIC_SYSTEM, US_CUSTOMARY_SYSTEM, 21.0, 69.8, 71.6),
        (US_CUSTOMARY_SYSTEM, METRIC_SYSTEM, 69.8, 21.0, 22.0),
    ],
    ids=["C-to-F", "F-to-C"],
)
async def test_native_round_trip_and_set_temperature(
    hass, before, after, old_target, new_target, request_temp
):
    """Save and reload through HA's restore cache, then send a real climate service call."""
    hass.config.units = before
    assert await async_setup_component(hass, "climate", {})
    component = hass.data[DATA_COMPONENT]
    zone = _entity(hass)
    await component.async_add_entities([zone])
    for frame in ("*4*1*2##", "*#4*2*0*0200##", "*#4*2*14*0190*3##", "*#4*2*13*02##"):
        zone.handle_event(OWNHeatingEvent(frame))
    zone.async_write_ha_state()
    entity_id = zone.entity_id
    assert hass.states.get(entity_id).attributes["temperature"] == old_target
    snapshot = json.loads(json.dumps(zone.extra_restore_state_data.as_dict()))
    assert snapshot == {
        "version": 1,
        "unit": "°C",
        "current_temperature": 20.0,
        "target_temperature": 21.0,
        "local_target_temperature": 21.0,
        "nominal_temperature": 19.0,
        "local_offset": 2,
    }
    await component.async_remove_entity(entity_id)

    hass.config.units = after
    restored = _entity(hass)
    await component.async_add_entities([restored])
    assert (await restored.async_get_last_state()).attributes["temperature"] == old_target
    assert (await restored.async_get_last_extra_data()).as_dict() == snapshot
    _assert_native(restored)
    assert restored.extra_restore_state_data.as_dict() == snapshot
    assert type(restored._local_offset) is int
    assert hass.states.get(entity_id).attributes["temperature"] == new_target
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": entity_id, "temperature": request_temp},
        blocking=True,
    )
    # The service requests 22 °C. Only one +2 °C knob correction belongs on the wire.
    assert str(restored._gateway_handler.send.await_args.args[0]) == "*#4*2*#14*0200*3##"
    await component.async_remove_entity(entity_id)


@pytest.mark.parametrize(
    "extra",
    [
        {"version": 2, "unit": "°C"},
        {"version": True, "unit": "°C"},
        {"version": 1, "unit": "°F"},
        {},
        None,
    ],
)
async def test_unusable_snapshot_falls_back_to_display_values(hass, extra):
    hass.config.units = US_CUSTOMARY_SYSTEM
    zone = _entity(hass)
    if extra is None:
        zone.async_get_last_extra_data = AsyncMock(side_effect=RuntimeError("cache unavailable"))
    else:
        zone.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(extra))
    await zone.async_restore_last_state(
        State(zone.entity_id, "heat", {"current_temperature": "68.04", "temperature": "69.79"})
    )
    _assert_native(zone)


async def test_direct_restore_without_hass_defaults_to_celsius():
    zone = _entity(None)
    await zone.async_restore_last_state(
        State(zone.entity_id, "heat", {"current_temperature": 20.0, "temperature": 21.0})
    )
    _assert_native(zone)


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("bad", [True, [], "warm", "NaN", float("inf"), float("-inf"), 10**400])
async def test_invalid_temperatures_are_ignored(hass, native, bad):
    zone = _entity(hass)
    attrs = {
        "temperature": bad,
        "current_temperature": bad,
        "local_target_temperature": bad,
        "nominal_temperature": bad,
        "local_offset": bad,
    }
    if native:
        data = dict(attrs, version=1, unit="°C", target_temperature=bad)
        zone.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(data))
        # A corrupt field in a recognized snapshot must never revive stale display values.
        attrs = {"temperature": 68.0, "current_temperature": 69.8}
    await zone.async_restore_last_state(State(zone.entity_id, "heat", attrs))
    saved = zone.extra_restore_state_data
    assert saved.current_temperature is saved.target_temperature is None
    assert saved.local_target_temperature is saved.nominal_temperature is None
    assert saved.local_offset == 0


@pytest.mark.parametrize("native", [False, True])
async def test_native_local_target_survives_bad_fields(hass, native):
    hass.config.units = US_CUSTOMARY_SYSTEM
    zone = _entity(hass)
    attrs = {
        "current_temperature": "NaN",
        "local_target_temperature": 21.5,
        "nominal_temperature": "warm",
        "local_offset": "inf",
    }
    if native:
        data = dict(attrs, version=1, unit="°C", target_temperature=None)
        zone.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(data))
        attrs = {}
    await zone.async_restore_last_state(State(zone.entity_id, "heat", attrs))
    assert zone.native_target_temperature == 21.5
    assert zone.extra_state_attributes["nominal_temperature"] == 21.5
    assert zone.extra_state_attributes["local_offset"] == 0


@pytest.mark.parametrize("live_knob", [False, True])
async def test_frames_during_storage_read_take_precedence(hass, live_knob):
    zone = _entity(hass)
    zone.async_write_ha_state = MagicMock()

    async def read_snapshot():
        for frame in ("*4*1*2##", "*#4*2*0*0240##", "*#4*2*14*0220*3##"):
            zone.handle_event(OWNHeatingEvent(frame))
        if live_knob:
            zone.handle_event(OWNHeatingEvent("*#4*2*13*01##"))
        return RestoredExtraData(
            {
                "version": 1,
                "unit": "°C",
                "current_temperature": 20.0,
                "target_temperature": 21.0,
                "local_target_temperature": 21.0,
                "nominal_temperature": 19.0,
                "local_offset": 2,
            }
        )

    zone.async_get_last_extra_data = read_snapshot
    await zone.async_restore_last_state(State(zone.entity_id, "off", {"local_offset": -1}))
    saved = zone.extra_restore_state_data
    assert saved.current_temperature == 24.0
    assert saved.nominal_temperature == 22.0
    assert saved.local_offset == (1 if live_knob else 2)
    assert saved.target_temperature == (23.0 if live_knob else 24.0)
    assert not zone._current_temperature_restored
    assert not zone._target_temperature_restored


@pytest.mark.parametrize("schedule", [False, True])
async def test_four_zone_central_restores_offset_once(hass, schedule):
    """A schedule includes the master knob, while a manual plant target is unshifted."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    central = _entity(hass, central=True)
    attrs = {"temperature": 69.8, "local_offset": 2}
    if schedule:
        attrs["program"] = 3
    await central.async_restore_last_state(State(central.entity_id, "heat", attrs))
    snapshot = central.extra_restore_state_data.as_dict()
    assert snapshot["nominal_temperature"] == (None if schedule else 21.0)
    hass.config.units = METRIC_SYSTEM
    restored = _entity(hass, central=True)
    restored.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(snapshot))
    await restored.async_restore_last_state(State(restored.entity_id, "heat", attrs))
    for entity in (central, restored):
        assert entity.native_target_temperature == 21.0
        assert entity._target_temperature == (19.0 if schedule else 21.0)
        assert entity._nominal_from_dim12 is schedule
        assert entity.extra_state_attributes["local_offset"] == 2
