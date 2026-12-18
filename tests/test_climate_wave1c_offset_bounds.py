"""Wave 1c tests: F-14 (4692 ±3 °C dynamic min_temp/max_temp, offset bounds validation, °F services, 4695 max 35)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.components.climate.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM
from OWNd.message import OWNHeatingEvent

from custom_components.myhome.climate import MyHOMEClimate


def _gateway(*, has_central_unit: bool = False) -> MagicMock:
    gw = MagicMock()
    gw.mac = "00:03:50:11:22:33"
    gw.log_id = "[gw]"
    gw.model = "F461"
    gw.has_central_unit = has_central_unit
    gw.supports_zone_status = True
    gw.zone_temperature_poll_needed = False
    gw.silent_zone_poll_needed = False
    gw.initial_discovery_pending = False
    gw.humidity_request_refused = False
    gw.interface_zone_request_refused = False
    gw.central_season = None
    gw.central_season_learned_at = None
    gw.send = AsyncMock(return_value=None)
    gw.send_status_request = AsyncMock(return_value=None)
    gw.request_zone_dimension = MagicMock()
    gw.watch_zone_actuators = MagicMock(return_value=lambda: None)
    return gw


def _entity(
    hass: HomeAssistant,
    *,
    where: str = "2",
    central: bool = False,
    standalone: bool | None = True,
    gateway: MagicMock | None = None,
) -> MyHOMEClimate:
    gw = gateway or _gateway()
    ent = MyHOMEClimate(
        hass=hass,
        name="Central" if central else f"Zone {where}",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=True,
        fan=False,
        standalone=False if central else standalone,
        central=central,
        manufacturer="BTicino",
        model="Central Unit" if central else "Thermostat",
        gateway=gw,
    )
    ent.entity_id = "climate.central" if central else f"climate.zone_{where}"
    return ent


@pytest.mark.parametrize(
    ("dim13_code", "expected_min", "expected_max"),
    [
        ("00", 5.0, 40.0),
        ("01", 5.0, 41.0),
        ("02", 5.0, 42.0),
        ("03", 5.0, 43.0),
        ("11", 4.0, 40.0),
        ("12", 3.0, 40.0),
        ("13", 2.0, 40.0),
    ],
)
async def test_f14_dynamic_min_max_temp_properties_follow_4692_dial_offset(
    hass: HomeAssistant, dim13_code: str, expected_min: float, expected_max: float
) -> None:
    """Zone min_temp/max_temp widen dynamically for negative/positive 4692 dial offsets without stale cache."""
    zone = _entity(hass, where="2", standalone=True)
    zone.async_write_ha_state = MagicMock()
    assert (zone.min_temp, zone.max_temp) == (5.0, 40.0)

    zone.handle_event(OWNHeatingEvent(f"*#4*2*13*{dim13_code}##"))
    assert (zone.min_temp, zone.max_temp) == (expected_min, expected_max)


async def test_f14_central_units_keep_fixed_bounds_and_4695_caps_at_35(hass: HomeAssistant) -> None:
    """99-zone (#0) stays 5..40 °C and 4-zone (#0#1) stays 5..35 °C regardless of master dial offset."""
    cu99 = _entity(hass, where="#0", central=True)
    cu4 = _entity(hass, where="#0#1", central=True)
    cu4.async_write_ha_state = MagicMock()

    assert (cu99.min_temp, cu99.max_temp) == (5.0, 40.0)
    assert (cu4.min_temp, cu4.max_temp) == (5.0, 35.0)

    cu4.handle_event(OWNHeatingEvent("*#4*1*13*03##"))
    assert (cu4.min_temp, cu4.max_temp) == (5.0, 35.0)
    cu4.handle_event(OWNHeatingEvent("*#4*1*13*13##"))
    assert (cu4.min_temp, cu4.max_temp) == (5.0, 35.0)


@pytest.mark.parametrize(
    ("units", "dim13", "accepted_temp", "expected_wire", "rejected_temp"),
    [
        # +3 °C offset -> reachable 8.0..43.0 °C (46.4..109.4 °F)
        (METRIC_SYSTEM, "03", 43.0, "*#4*2*#14*0400*3##", 7.5),
        (METRIC_SYSTEM, "03", 8.0, "*#4*2*#14*0050*3##", 6.0),
        (US_CUSTOMARY_SYSTEM, "03", 109.4, "*#4*2*#14*0400*3##", 45.5),
        (US_CUSTOMARY_SYSTEM, "03", 46.4, "*#4*2*#14*0050*3##", 42.8),
        # -3 °C offset -> reachable 2.0..37.0 °C (35.6..98.6 °F)
        (METRIC_SYSTEM, "13", 2.0, "*#4*2*#14*0050*3##", 37.5),
        (METRIC_SYSTEM, "13", 37.0, "*#4*2*#14*0400*3##", 39.0),
        (US_CUSTOMARY_SYSTEM, "13", 35.6, "*#4*2*#14*0050*3##", 99.5),
        (US_CUSTOMARY_SYSTEM, "13", 98.6, "*#4*2*#14*0400*3##", 102.2),
    ],
    ids=[
        "C-plus3-high",
        "C-plus3-low",
        "F-plus3-high",
        "F-plus3-low",
        "C-minus3-low",
        "C-minus3-high",
        "F-minus3-low",
        "F-minus3-high",
    ],
)
async def test_f14_real_ha_service_set_temperature_in_c_and_f_at_offset_extremes(
    hass: HomeAssistant,
    units: object,
    dim13: str,
    accepted_temp: float,
    expected_wire: str,
    rejected_temp: float,
) -> None:
    """Real climate.set_temperature service calls in °C and °F accept reachable extremes and reject out-of-range."""
    hass.config.units = units  # type: ignore[assignment]
    assert await async_setup_component(hass, "climate", {})
    component = hass.data[DATA_COMPONENT]
    gw = _gateway()
    zone = _entity(hass, where="2", standalone=True, gateway=gw)
    await component.async_add_entities([zone])
    try:
        zone.handle_event(OWNHeatingEvent("*4*1*2##"))
        zone.handle_event(OWNHeatingEvent(f"*#4*2*13*{dim13}##"))
        zone.async_write_ha_state()

        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": zone.entity_id, "temperature": accepted_temp},
            blocking=True,
        )
        assert str(gw.send.await_args.args[0]) == expected_wire

        gw.send.reset_mock()
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": zone.entity_id, "temperature": rejected_temp},
                blocking=True,
            )
        assert err.value.translation_key == "setpoint_out_of_offset_range"
        gw.send.assert_not_awaited()
    finally:
        await component.async_remove_entity(zone.entity_id)


async def test_f14_half_degree_quantization_and_non_finite_validation(hass: HomeAssistant) -> None:
    """0.5 °C wire quantization decides boundary acceptance; non-finite values raise ServiceValidationError."""
    gw = _gateway()
    zone = _entity(hass, where="2", standalone=True, gateway=gw)
    zone.async_write_ha_state = MagicMock()
    zone.handle_event(OWNHeatingEvent("*4*1*2##"))
    zone.handle_event(OWNHeatingEvent("*#4*2*13*00##"))

    # 4.8 quantizes to 5.0 (accepted), 4.7 quantizes to 4.5 (rejected)
    await zone.async_set_temperature(temperature=4.8)
    assert str(gw.send.await_args.args[0]) == "*#4*2*#14*0050*3##"
    gw.send.reset_mock()
    with pytest.raises(ServiceValidationError) as err_low:
        await zone.async_set_temperature(temperature=4.7)
    assert err_low.value.translation_key == "setpoint_out_of_offset_range"
    gw.send.assert_not_awaited()

    # 40.2 quantizes to 40.0 (accepted), 40.3 quantizes to 40.5 (rejected)
    await zone.async_set_temperature(temperature=40.2)
    assert str(gw.send.await_args.args[0]) == "*#4*2*#14*0400*3##"
    gw.send.reset_mock()
    with pytest.raises(ServiceValidationError) as err_high:
        await zone.async_set_temperature(temperature=40.3)
    assert err_high.value.translation_key == "setpoint_out_of_offset_range"
    gw.send.assert_not_awaited()

    for bad in (float("nan"), float("inf"), float("-inf"), "warm", True):
        with pytest.raises(ServiceValidationError) as err_bad:
            await zone.async_set_temperature(temperature=bad)
        assert err_bad.value.translation_key == "invalid_temperature"
    gw.send.assert_not_awaited()


@pytest.mark.parametrize("dim13", ["03", "13"])
async def test_f14_mode_and_auto_routes_never_double_subtract_offset(
    hass: HomeAssistant, dim13: str
) -> None:
    """HEAT, COOL, and standalone AUTO routes already use nominal temperature and must never subtract offset again."""
    gw = _gateway(has_central_unit=False)
    zone = _entity(hass, where="2", standalone=True, gateway=gw)
    zone.async_write_ha_state = MagicMock()
    zone.handle_event(OWNHeatingEvent("*4*1*2##"))
    zone.handle_event(OWNHeatingEvent("*#4*2*14*0200*3##"))
    zone.handle_event(OWNHeatingEvent(f"*#4*2*13*{dim13}##"))

    await zone.async_set_hvac_mode(HVACMode.HEAT)
    assert str(gw.send.await_args.args[0]) == "*#4*2*#14*0200*1##"

    await zone.async_set_hvac_mode(HVACMode.COOL)
    assert str(gw.send.await_args.args[0]) == "*#4*2*#14*0200*2##"

    await zone.async_set_hvac_mode(HVACMode.AUTO)
    assert str(gw.send.await_args.args[0]) == "*#4*2*#14*0200*3##"


async def test_f14_four_zone_central_service_in_fahrenheit_enforces_35c_ceiling(
    hass: HomeAssistant,
) -> None:
    """4695 (#0#1) accepts 95.0 °F (35.0 °C) and HA rejects 96.8 °F (36.0 °C) via max_temp."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert await async_setup_component(hass, "climate", {})
    component = hass.data[DATA_COMPONENT]
    gw = _gateway()
    cu4 = _entity(hass, where="#0#1", central=True, gateway=gw)
    await component.async_add_entities([cu4])
    try:
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": cu4.entity_id, "temperature": 95.0},
            blocking=True,
        )
        assert str(gw.send.await_args.args[0]) == "*#4*#0#1*#14*0350*3##"

        gw.send.reset_mock()
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": cu4.entity_id, "temperature": 96.8},
                blocking=True,
            )
        gw.send.assert_not_awaited()
    finally:
        await component.async_remove_entity(cu4.entity_id)
