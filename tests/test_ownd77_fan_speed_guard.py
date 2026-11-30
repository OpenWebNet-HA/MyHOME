"""Fan speed on a central unit is refused with a service error (OWNd#77, A2).

The MyHomeServer1 firmware forwards ``*#4*Z*#11*S##`` only for a plain zone 1..99;
``*#4*#0*#11*1##`` and ``*#4*#0#2*#11*1##`` produce no bus frame. OWNd (PR #82)
therefore raises ValueError for a central unit or the general zone. The entity
must turn that into a ServiceValidationError, send nothing and keep its fan mode.
The OWNd builder is patched so the test does not depend on the OWNd release.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ServiceValidationError
from OWNd.message import OWNEvent

from custom_components.myhome.climate import MyHOMEClimate
from custom_components.myhome.const import DOMAIN


@pytest.fixture
def mock_gateway():
    gw = MagicMock()
    gw.mac = "00:03:50:11:22:77"
    gw.log_id = "[OWNd#77]"
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    return gw


def _central(hass: HomeAssistant, gateway, where: str) -> MyHOMEClimate:
    climate = MyHOMEClimate(
        hass=hass,
        name="Central Unit",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=True,
        fan=True,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (3550)",
        gateway=gateway,
    )
    climate.hass = hass
    climate.entity_id = "climate.central_unit"
    return climate


@pytest.mark.parametrize("where", ["#0", "#0#1"])
async def test_fan_speed_on_central_unit_raises_service_error(
    hass: HomeAssistant, mock_gateway, where: str
) -> None:
    climate = _central(hass, mock_gateway, where)
    before = climate.fan_mode

    with (
        patch(
            "custom_components.myhome.climate.OWNHeatingCommand.set_fan_speed",
            side_effect=ValueError(f"Fan speed cannot be set on central unit or general zone: {where}"),
        ),
        pytest.raises(ServiceValidationError) as excinfo,
    ):
        await climate.async_set_fan_mode("high")

    assert excinfo.value.translation_domain == DOMAIN
    assert excinfo.value.translation_key == "fan_speed_zone_only"
    mock_gateway.send.assert_not_awaited()
    assert climate.fan_mode == before


def _zone(hass: HomeAssistant, gateway, where: str, *, fan: bool = True) -> MyHOMEClimate:
    gateway.request_zone_dimension = MagicMock(return_value=True)
    gateway.has_central_unit = False
    climate = MyHOMEClimate(
        hass=hass,
        name=f"Zone {where}",
        device_id=f"4-{where}",
        who="4",
        where=where,
        heating=True,
        cooling=True,
        fan=fan,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Thermostat",
        gateway=gateway,
    )
    climate.hass = hass
    climate.entity_id = f"climate.zone_{where}"
    climate.async_write_ha_state = MagicMock()
    return climate


async def test_fan_speed_refused_in_heating_season_for_cooling_only_fancoil(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Cooling-only fan coil (Bus 2 Zone 47: *#4*47*19*5*1##) refuses fan writes in heating."""
    zone = _zone(hass, mock_gateway, "47")
    zone.handle_event(OWNEvent.parse("*#4*47*19*5*1##"))
    zone.handle_event(OWNEvent.parse("*4*1*47##"))
    assert zone.fan_mode == "auto"

    with pytest.raises(ServiceValidationError) as excinfo:
        await zone.async_set_fan_mode("low")

    assert excinfo.value.translation_domain == DOMAIN
    assert excinfo.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    mock_gateway.send.assert_not_awaited()
    assert zone.fan_mode == "auto"

    # Once switched to cooling season, the same zone accepts fan speed writes.
    zone.handle_event(OWNEvent.parse("*4*0*47##"))
    await zone.async_set_fan_mode("low")
    mock_gateway.send.assert_awaited_once()
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*47*#11*1##"
    assert zone.fan_mode == "low"


async def test_fan_speed_refused_in_cooling_season_for_heating_only_fancoil(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Heating-only fan coil refuses fan writes in cooling season and allows them in heating."""
    zone = _zone(hass, mock_gateway, "2")
    zone.handle_event(OWNEvent.parse("*#4*2*19*0*5##"))
    zone.handle_event(OWNEvent.parse("*4*0*2##"))

    with pytest.raises(ServiceValidationError) as excinfo:
        await zone.async_set_fan_mode("medium")

    assert excinfo.value.translation_domain == DOMAIN
    assert excinfo.value.translation_key == "fan_speed_no_fancoil_in_cooling_season"
    mock_gateway.send.assert_not_awaited()
    assert zone.fan_mode == "auto"

    zone.handle_event(OWNEvent.parse("*4*1*2##"))
    await zone.async_set_fan_mode("medium")
    mock_gateway.send.assert_awaited_once()
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*2##"
    assert zone.fan_mode == "medium"


async def test_fan_speed_allowed_on_dual_side_fancoil_and_before_dim19(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Both-sides fan coils (*#4*2*19*5*8##) and zones with unknown sides/season remain writable."""
    unknown_sides = _zone(hass, mock_gateway, "2")
    unknown_sides.handle_event(OWNEvent.parse("*4*1*2##"))
    await unknown_sides.async_set_fan_mode("low")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*1##"

    mock_gateway.send.reset_mock()
    unknown_season = _zone(hass, mock_gateway, "47")
    unknown_season.handle_event(OWNEvent.parse("*#4*47*19*5*1##"))
    await unknown_season.async_set_fan_mode("high")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*47*#11*3##"

    mock_gateway.send.reset_mock()
    dual = _zone(hass, mock_gateway, "2")
    dual.handle_event(OWNEvent.parse("*#4*2*19*5*8##"))
    dual.handle_event(OWNEvent.parse("*4*1*2##"))
    await dual.async_set_fan_mode("low")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*1##"
    dual.handle_event(OWNEvent.parse("*4*0*2##"))
    await dual.async_set_fan_mode("high")
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*2*#11*3##"


async def test_fan_speed_refused_for_restored_non_fancoil_season_and_pure_valve_yaml(
    hass: HomeAssistant, mock_gateway
) -> None:
    """Restored fan-coil sides and YAML-forced pure-valve zones refuse non-fancoil fan writes."""
    restored = _zone(hass, mock_gateway, "47")
    await restored.async_restore_last_state(
        State(
            "climate.zone_47",
            HVACMode.HEAT,
            {
                "fan_mode": "auto",
                "season": "heating",
                "fan_coil_heating": False,
                "fan_coil_cooling": True,
            },
        )
    )
    with pytest.raises(ServiceValidationError) as excinfo:
        await restored.async_set_fan_mode("low")
    assert excinfo.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    mock_gateway.send.assert_not_awaited()

    valve_only = _zone(hass, mock_gateway, "3", fan=True)
    valve_only.handle_event(OWNEvent.parse("*#4*3*19*0*0##"))
    valve_only.handle_event(OWNEvent.parse("*4*1*3##"))
    with pytest.raises(ServiceValidationError) as excinfo2:
        await valve_only.async_set_fan_mode("low")
    assert excinfo2.value.translation_key == "fan_speed_no_fancoil_in_heating_season"
    mock_gateway.send.assert_not_awaited()

