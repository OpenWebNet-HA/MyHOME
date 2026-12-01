"""Test issue #303: Standalone climate zones fan support and dynamic activation.

Regression tests for:
- Auto-discovery of standalone climate zones exposing FAN_MODE by default.
- Central unit (#0) not exposing FAN_MODE.
- Explicit YAML configuration (fan: false) suppressing fan support.
- Dimension 20 actuator frames (values >= 5) correctly reporting fan speed and fan state
  without corrupting valve hvac_action.
- Dynamic fan feature enablement upon receiving fan frames (Dimension 11 or Dimension 20).
- async_set_fan_mode for standalone zones emitting proper OpenWebNet syntax (*#4*<where>*#11*<speed>##).
- Real trace replay from issue #303 diagnostic bundle.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.components.climate.const import ClimateEntityFeature
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from OWNd.message import (
    MESSAGE_TYPE_ACTION,
    MESSAGE_TYPE_FAN_SPEED,
    MESSAGE_TYPE_MODE,
    MESSAGE_TYPE_MODE_TARGET,
    OWNEvent,
)

from custom_components.myhome.climate import (
    MyHOMEClimate,
    async_setup_entry,
)
from custom_components.myhome.const import (
    CONF_ENTITY,
    CONF_FAN_SUPPORT,
    CONF_PLATFORMS,
    CONF_STANDALONE,
    DOMAIN,
)
from tests.conftest import attach_runtime

MAC = "00:03:50:11:22:33"


@pytest.fixture
def mock_gateway():
    """Mock gateway with communication methods."""
    gw = MagicMock()
    gw.mac = MAC
    gw.log_id = "[issue 303]"
    gw.send = AsyncMock()
    gw.send_status_request = AsyncMock()
    return gw


async def test_standalone_zone_auto_discovery_exposes_fan_by_default(hass: HomeAssistant, mock_gateway):
    """Test that an auto-discovered standalone climate zone exposes FAN_MODE."""
    config_entry = MagicMock()
    config_entry.entry_id = "test_entry_303"
    config_entry.data = {CONF_MAC: MAC}

    # No YAML configuration provided for zone 1 (simulating auto-discovery)
    hass.data = {
        DOMAIN: {
            MAC: {
                CONF_PLATFORMS: {"climate": {}},
                CONF_ENTITY: mock_gateway,
            }
        }
    }

    added_entities: list[MyHOMEClimate] = []
    attach_runtime(hass, config_entry)
    await async_setup_entry(hass, config_entry, added_entities.extend)

    # Deliver two distinct frames from zone 1 to confirm auto-discovery
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1*0*0234##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*1*1##"))
    await hass.async_block_till_done()

    assert len(added_entities) == 1
    zone1 = added_entities[0]
    zone1.hass = hass
    assert zone1._where == "1"
    assert zone1._standalone is True
    assert zone1._fan is False
    assert not (zone1.supported_features & ClimateEntityFeature.FAN_MODE)
    assert zone1.fan_modes is None
    assert "fan_mode" not in zone1.extra_state_attributes

    # Deliver a fan frame from zone 1: dynamic activation enables FAN_MODE
    event_fan = OWNEvent.parse("*#4*1#2*20*8##")
    zone1.handle_event(event_fan)

    assert zone1._fan is True
    assert zone1.supported_features & ClimateEntityFeature.FAN_MODE
    assert zone1.fan_modes == ["auto", "low", "medium", "high"]
    assert zone1.fan_mode == "auto"
    assert zone1.extra_state_attributes["running_fan_speed"] == "high"


async def test_central_unit_does_not_expose_fan(hass: HomeAssistant, mock_gateway):
    """Test that a central unit (#0) does not expose FAN_MODE by default."""
    config_entry = MagicMock()
    config_entry.entry_id = "test_entry_303_central"
    config_entry.data = {CONF_MAC: MAC}

    hass.data = {
        DOMAIN: {
            MAC: {
                CONF_PLATFORMS: {"climate": {}},
                CONF_ENTITY: mock_gateway,
            }
        }
    }

    added_entities: list[MyHOMEClimate] = []
    attach_runtime(hass, config_entry)
    await async_setup_entry(hass, config_entry, added_entities.extend)

    event = OWNEvent.parse("*#4*#0*0*0215##")
    async_dispatcher_send(hass, f"myhome_message_{MAC}", event)
    await hass.async_block_till_done()

    assert len(added_entities) == 1
    central = added_entities[0]
    assert central._where == "#0"
    assert central._central is True
    assert central._fan is False
    assert not (central.supported_features & ClimateEntityFeature.FAN_MODE)
    assert central.fan_modes is None
    assert "fan_mode" not in central.extra_state_attributes


async def test_plant_with_central_unit_and_zone_1_radiator_has_no_fan(hass: HomeAssistant, mock_gateway):
    """Test plant with central unit #0 and zone 1 radiator does not expose fan on zone 1 (PR #352 review)."""
    config_entry = MagicMock()
    config_entry.entry_id = "test_entry_303_central_plus_zone1"
    config_entry.data = {CONF_MAC: MAC}

    hass.data = {
        DOMAIN: {
            MAC: {
                CONF_PLATFORMS: {"climate": {}},
                CONF_ENTITY: mock_gateway,
            }
        }
    }

    added_entities: list[MyHOMEClimate] = []
    attach_runtime(hass, config_entry)
    await async_setup_entry(hass, config_entry, added_entities.extend)

    # 1. Discover central unit #0
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*#0*0*0215##"))
    # 2. Discover zone 1 (radiator, emits temperature reading + mode confirmation)
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*#4*1*0*0205##"))
    async_dispatcher_send(hass, f"myhome_message_{MAC}", OWNEvent.parse("*4*1*1##"))
    await hass.async_block_till_done()

    assert len(added_entities) == 2
    by_where = {e._where: e for e in added_entities}

    # Central unit #0 has no fan
    central = by_where["#0"]
    assert central._fan is False
    assert not (central.supported_features & ClimateEntityFeature.FAN_MODE)

    # Zone 1 (radiator) has no fan
    zone1 = by_where["1"]
    assert zone1._fan is False
    assert not (zone1.supported_features & ClimateEntityFeature.FAN_MODE)
    assert zone1.fan_modes is None


async def test_fan_off_frame_after_high_transitions_to_off(hass: HomeAssistant, mock_gateway):
    """Test fan off frame (*20*5 and *11*4) updates fan_mode from high to off (PR #352 review)."""
    climate = MyHOMEClimate(
        hass=hass,
        name="Fancoil Zone",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=True,
        fan=True,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Fancoil Unit",
        gateway=mock_gateway,
    )
    climate.entity_id = "climate.fancoil_zone"
    climate.async_schedule_update_ha_state = MagicMock()

    # Dimension 20: set running speed to high (*20*8), then off (*20*5)
    climate.handle_event(OWNEvent.parse("*#4*1#2*20*8##"))
    assert climate.extra_state_attributes["running_fan_speed"] == "high"

    climate.handle_event(OWNEvent.parse("*#4*1#2*20*5##"))
    assert climate.extra_state_attributes["running_fan_speed"] == "off"

    # Dimension 11: set to high (*11*3)
    climate.handle_event(OWNEvent.parse("*#4*1*11*3##"))
    assert climate.fan_mode == "high"

    # Dimension 11 frame (*11*4 or fan_on=False) does not overwrite configured fan_mode preset
    climate.handle_event(OWNEvent.parse("*#4*1*11*4##"))
    assert climate.fan_mode == "high"


async def test_valve_active_in_auto_or_off_does_not_set_heating(hass: HomeAssistant, mock_gateway):
    """Test active valve (*20*1) only infers heating/cooling in HEAT/COOL, not in AUTO/OFF (PR #352 review)."""
    climate = MyHOMEClimate(
        hass=hass,
        name="Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=True,
        fan=False,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate.entity_id = "climate.zone_1"
    climate.async_schedule_update_ha_state = MagicMock()

    # 1. In HEAT mode -> valve open sets HVACAction.HEATING
    climate._attr_hvac_mode = HVACMode.HEAT
    climate.handle_event(OWNEvent.parse("*#4*1#1*20*1##"))
    assert climate.hvac_action == HVACAction.HEATING

    # 2. In COOL mode -> valve open sets HVACAction.COOLING
    climate._attr_hvac_mode = HVACMode.COOL
    climate.handle_event(OWNEvent.parse("*#4*1#1*20*1##"))
    assert climate.hvac_action == HVACAction.COOLING

    # 3. In AUTO mode (e.g. summer cooling) -> valve open leaves action alone
    climate._attr_hvac_mode = HVACMode.AUTO
    climate._attr_hvac_action = HVACAction.IDLE
    climate.handle_event(OWNEvent.parse("*#4*1#1*20*1##"))
    assert climate.hvac_action == HVACAction.IDLE

    # 4. In OFF mode -> valve open leaves action as OFF
    climate._attr_hvac_mode = HVACMode.OFF
    climate._attr_hvac_action = HVACAction.OFF
    climate.handle_event(OWNEvent.parse("*#4*1#1*20*1##"))
    assert climate.hvac_action == HVACAction.OFF


async def test_explicit_yaml_fan_false_respected(hass: HomeAssistant, mock_gateway):
    """Test that explicit fan: false in configuration is respected for standalone zones."""
    config_entry = MagicMock()
    config_entry.entry_id = "test_entry_303_yaml"
    config_entry.data = {CONF_MAC: MAC}

    hass.data = {
        DOMAIN: {
            MAC: {
                CONF_PLATFORMS: {
                    "climate": {
                        "1": {
                            "where": "1",
                            "name": "No Fan Zone",
                            CONF_STANDALONE: True,
                            CONF_FAN_SUPPORT: False,
                        }
                    }
                },
                CONF_ENTITY: mock_gateway,
            }
        }
    }

    added_entities: list[MyHOMEClimate] = []
    attach_runtime(hass, config_entry)
    await async_setup_entry(hass, config_entry, added_entities.extend)

    assert len(added_entities) == 1
    zone = added_entities[0]
    assert zone._where == "1"
    assert zone._fan is False
    assert not (zone.supported_features & ClimateEntityFeature.FAN_MODE)


async def test_dynamic_fan_mode_activation_on_actuator_event(hass: HomeAssistant, mock_gateway):
    """Test that a fan-disabled entity dynamically activates fan mode upon receiving a fan frame."""
    climate = MyHOMEClimate(
        hass=hass,
        name="Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=True,
        fan=False,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate.entity_id = "climate.zone_1"
    climate.async_schedule_update_ha_state = MagicMock()

    assert not (climate.supported_features & ClimateEntityFeature.FAN_MODE)
    assert climate._fan is False

    # Receive Dimension 20 actuator frame: Zone 1, actuator 2, value 6 (Fan speed 1 / low)
    event_fan_speed1 = OWNEvent.parse("*#4*1#2*20*6##")
    climate.handle_event(event_fan_speed1)

    assert climate._fan is True
    assert climate.supported_features & ClimateEntityFeature.FAN_MODE
    assert climate.fan_modes == ["auto", "low", "medium", "high"]
    assert climate.fan_mode == "auto"
    assert climate.extra_state_attributes["running_fan_speed"] == "low"
    # Actuator fan status without heat/cool mode must not set hvac_action to HEATING
    assert climate.hvac_action is None


async def test_dimension_20_does_not_corrupt_valve_hvac_action(hass: HomeAssistant, mock_gateway):
    """Test that fan off (val 5) does not clear valve heating state, and fan on does not override cooling."""
    climate = MyHOMEClimate(
        hass=hass,
        name="Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=True,
        fan=True,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate.entity_id = "climate.zone_1"
    climate.async_schedule_update_ha_state = MagicMock()
    climate._attr_hvac_mode = HVACMode.COOL

    # 1. Valve actuator opens in cooling: *#4*1#1*20*1## (actuator 1 is valve)
    event_valve = OWNEvent.parse("*#4*1#1*20*1##")
    climate.handle_event(event_valve)
    assert climate.hvac_action == HVACAction.COOLING

    # 2. Fan turns on at high speed: *#4*1#2*20*8## (actuator 2 is fan, val 8 = speed 3)
    event_fan_high = OWNEvent.parse("*#4*1#2*20*8##")
    climate.handle_event(event_fan_high)
    # Action remains COOLING; fan_mode remains "auto", running_fan_speed is "high"
    assert climate.hvac_action == HVACAction.COOLING
    assert climate.fan_mode == "auto"
    assert climate.extra_state_attributes["running_fan_speed"] == "high"

    # 3. Fan turns off: *#4*1#2*20*5## (val 5 = fan off)
    event_fan_off = OWNEvent.parse("*#4*1#2*20*5##")
    climate.handle_event(event_fan_off)
    # Action remains COOLING because valve is still open; fan off does NOT set IDLE
    assert climate.hvac_action == HVACAction.COOLING
    assert climate.fan_mode == "auto"
    assert climate.extra_state_attributes["running_fan_speed"] == "off"


async def test_dimension_11_event_handling(hass: HomeAssistant, mock_gateway):
    """Test Dimension 11 (fancoil fan speed) event handling."""
    climate = MyHOMEClimate(
        hass=hass,
        name="Zone 6",
        device_id="4-6",
        who="4",
        where="6",
        heating=True,
        cooling=True,
        fan=True,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate.entity_id = "climate.zone_6"
    climate.async_schedule_update_ha_state = MagicMock()

    # Speed 2 -> medium
    climate.handle_event(OWNEvent.parse("*#4*6*11*2##"))
    assert climate.fan_mode == "medium"

    # Speed 3 -> high
    climate.handle_event(OWNEvent.parse("*#4*6*11*3##"))
    assert climate.fan_mode == "high"

    # Speed 0 -> auto
    climate.handle_event(OWNEvent.parse("*#4*6*11*0##"))
    assert climate.fan_mode == "auto"


async def test_async_set_fan_mode_standalone_syntax(hass: HomeAssistant, mock_gateway):
    """Test async_set_fan_mode on standalone zone generates standalone frame without TypeError."""
    climate = MyHOMEClimate(
        hass=hass,
        name="Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=True,
        fan=True,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate.hass = hass
    climate.entity_id = "climate.zone_1"

    # Set fan mode to low (speed 1)
    await climate.async_set_fan_mode("low")
    assert climate.fan_mode == "low"
    mock_gateway.send.assert_awaited_once()
    # Standalone zone syntax is *#4*1*#11*1## (not *#4*#1*#11*1##)
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*1*#11*1##"

    # Set fan mode to auto (speed 0)
    mock_gateway.send.reset_mock()
    await climate.async_set_fan_mode("auto")
    assert climate.fan_mode == "auto"
    assert str(mock_gateway.send.call_args[0][0]) == "*#4*1*#11*0##"


async def test_issue_303_bus_trace_replay(hass: HomeAssistant, mock_gateway):
    """Replay the exact bus trace from issue #303 diagnostic bundle."""
    config_entry = MagicMock()
    config_entry.entry_id = "test_entry_303_replay"
    config_entry.data = {CONF_MAC: MAC}

    hass.data = {
        DOMAIN: {
            MAC: {
                CONF_PLATFORMS: {"climate": {}},
                CONF_ENTITY: mock_gateway,
            }
        }
    }

    added_entities: list[MyHOMEClimate] = []

    def _add_entities(entities):
        for e in entities:
            e.hass = hass
            hass.async_create_task(e.async_added_to_hass())
        added_entities.extend(entities)

    attach_runtime(hass, config_entry)
    await async_setup_entry(hass, config_entry, _add_entities)

    # Trace excerpt from issue 303:
    trace_frames = [
        "*4*303*1##",
        "*#4*1*0*0234##",
        "*4*4002#1*0#3##",
        "*4*4002*1##",
        "*4*4002#6*0#3##",
        "*4*4002*6##",
        "*#4*1#2*20*5##",  # Zone 1 fan off
        "*#4*6#2*20*5##",  # Zone 6 fan off
        "*#4*6#3*20*5##",  # Zone 6 actuator 3 fan off
        "*#4*3*0*0230##",  # Zone 3 temp 23.0
        "*#4*1#2*20*8##",  # Zone 1 fan speed 3 (high)
        "*#4*3#2*20*6##",  # Zone 3 fan speed 1 (low)
        "*#4*2#2*20*8##",  # Zone 2 fan speed 3 (high)
        "*#4*2#2*20*5##",  # Zone 2 fan off
        "*#4*5#2*20*6##",  # Zone 5 fan speed 1 (low)
    ]

    for frame in trace_frames:
        event = OWNEvent.parse(frame)
        if event is not None:
            async_dispatcher_send(hass, f"myhome_message_{MAC}", event)
            await hass.async_block_till_done()

    await hass.async_block_till_done()

    by_where = {e._where: e for e in added_entities}

    # Zones 1, 2, 3, 6 have >= 2 distinct frames and confirm immediately; Zone 5 has 1 frame and waits
    assert {"1", "2", "3", "6"} <= set(by_where)
    assert "5" not in by_where

    # Second distinct frame confirms Zone 5 and replays its held dim 20 fan speed frame
    confirm_z5 = OWNEvent.parse("*#4*5*0*0220##")
    assert confirm_z5 is not None
    async_dispatcher_send(hass, f"myhome_message_{MAC}", confirm_z5)
    await hass.async_block_till_done()

    by_where = {e._where: e for e in added_entities}
    assert "5" in by_where

    # All should have fan support enabled
    for zone in ("1", "2", "3", "5", "6"):
        assert by_where[zone]._fan is True
        assert by_where[zone].supported_features & ClimateEntityFeature.FAN_MODE
        assert by_where[zone].fan_modes == ["auto", "low", "medium", "high"]

    # Check resulting fan modes and running speeds:
    for zone in ("1", "2", "3", "5", "6"):
        assert by_where[zone].fan_mode == "auto"

    assert by_where["1"].extra_state_attributes["running_fan_speed"] == "high"
    assert by_where["2"].extra_state_attributes["running_fan_speed"] == "off"
    assert by_where["3"].extra_state_attributes["running_fan_speed"] == "low"
    assert by_where["5"].extra_state_attributes["running_fan_speed"] == "low"
    assert by_where["6"].extra_state_attributes["running_fan_speed"] == "off"


async def test_subordinate_zone_central_mode_update(hass: HomeAssistant, mock_gateway):
    """Test subordinate zone updates when central unit dispatches mode changes."""
    climate = MyHOMEClimate(
        hass=hass,
        name="Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=True,
        fan=True,
        standalone=False,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate.entity_id = "climate.zone_1"
    climate._attr_hvac_modes = [HVACMode.OFF, HVACMode.AUTO, HVACMode.HEAT, HVACMode.COOL]
    climate._attr_hvac_mode = HVACMode.HEAT

    # Master mode OFF -> zone mode OFF, action OFF
    climate._handle_central_mode_update(HVACMode.OFF)
    assert climate.hvac_mode == HVACMode.OFF
    assert climate.hvac_action == HVACAction.OFF

    # Master mode COOL when zone is OFF -> stays OFF
    climate._handle_central_mode_update(HVACMode.COOL)
    assert climate.hvac_mode == HVACMode.OFF

    # Master mode HEAT when zone is not OFF -> zone mode HEAT
    climate._attr_hvac_mode = HVACMode.COOL
    climate._handle_central_mode_update(HVACMode.HEAT)
    assert climate.hvac_mode == HVACMode.HEAT

    # Master mode COOL when zone is not OFF -> zone mode COOL
    climate._handle_central_mode_update(HVACMode.COOL)
    assert climate.hvac_mode == HVACMode.COOL

    # Master mode AUTO -> the zone keeps its mode (the central unit's `auto` is a command to the
    # central unit; a program is shown `heat` / `cool`, decisions of 2026-11-18 and 2026-11-22)
    climate._handle_central_mode_update(HVACMode.AUTO)
    assert climate.hvac_mode == HVACMode.COOL


async def test_central_unit_async_set_hvac_mode(hass: HomeAssistant, mock_gateway):
    """Test central unit async_set_hvac_mode and central mode dispatching."""
    central = MyHOMEClimate(
        hass=hass,
        name="Central Unit",
        device_id="4-#0",
        who="4",
        where="#0",
        heating=True,
        cooling=True,
        fan=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (3550)",
        gateway=mock_gateway,
    )
    central.entity_id = "climate.central_unit"

    for mode in [HVACMode.HEAT, HVACMode.COOL, HVACMode.AUTO, HVACMode.OFF]:
        mock_gateway.send.reset_mock()
        before = central.hvac_mode
        await central.async_set_hvac_mode(mode)
        # HEAT / COOL only change the season; the 3550's answer sets the mode shown.
        assert central.hvac_mode == (before if mode in (HVACMode.HEAT, HVACMode.COOL) else mode)
        mock_gateway.send.assert_awaited_once()

    # Invalid mode does nothing
    mock_gateway.send.reset_mock()
    await central.async_set_hvac_mode("invalid_mode")
    mock_gateway.send.assert_not_called()


async def test_central_unit_async_set_temperature(hass: HomeAssistant, mock_gateway):
    """Test central unit set_temperature in heat and cool modes."""
    central = MyHOMEClimate(
        hass=hass,
        name="Central Unit",
        device_id="4-#0",
        who="4",
        where="#0",
        heating=True,
        cooling=True,
        fan=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (3550)",
        gateway=mock_gateway,
    )
    central.entity_id = "climate.central_unit"

    # In HEAT mode (state follows the central unit's bus report, not an optimistic write)
    central._attr_hvac_mode = HVACMode.HEAT
    mock_gateway.send.reset_mock()
    await central.async_set_temperature(temperature=21.5)
    mock_gateway.send.assert_awaited_once()
    assert str(mock_gateway.send.await_args.args[0]) == "*#4*#0*#14*0215*3##"
    assert central.target_temperature is None
    central.handle_event(OWNEvent.parse("*4*110#0215*#0##"))
    assert central.target_temperature == 21.5

    # In COOL mode
    central._attr_hvac_mode = HVACMode.COOL
    mock_gateway.send.reset_mock()
    await central.async_set_temperature(temperature=24.0)
    mock_gateway.send.assert_awaited_once()
    assert str(mock_gateway.send.await_args.args[0]) == "*#4*#0*#14*0240*3##"
    assert central.target_temperature == 21.5
    central.handle_event(OWNEvent.parse("*4*210#0240*#0##"))
    assert central.target_temperature == 24.0


async def test_central_unit_event_dispatches_central_mode(hass: HomeAssistant, mock_gateway):
    """Test central unit dispatches central mode update on MESSAGE_TYPE_MODE and MESSAGE_TYPE_MODE_TARGET."""
    central = MyHOMEClimate(
        hass=hass,
        name="Central Unit",
        device_id="4-#0",
        who="4",
        where="#0",
        heating=True,
        cooling=True,
        fan=False,
        standalone=False,
        central=True,
        manufacturer="BTicino",
        model="Central Unit (3550)",
        gateway=mock_gateway,
    )
    central.entity_id = "climate.central_unit"
    central._attr_hvac_modes = [HVACMode.OFF, HVACMode.AUTO, HVACMode.HEAT, HVACMode.COOL]
    central.async_schedule_update_ha_state = MagicMock()

    # Manual heating mode, rather than the WHAT 1 season-only report.
    event_mode = OWNEvent.parse("*4*110*#0##")
    assert event_mode.message_type == MESSAGE_TYPE_MODE
    central.handle_event(event_mode)
    assert central.hvac_mode == HVACMode.HEAT

    # MESSAGE_TYPE_MODE_TARGET: manual heating with target 21.5.
    event_target = OWNEvent.parse("*4*110#0215*#0##")
    assert event_target.message_type == MESSAGE_TYPE_MODE_TARGET
    central.handle_event(event_target)
    assert central.hvac_mode == HVACMode.HEAT
    assert central.target_temperature == 21.5


async def test_dimension_20_and_11_all_speed_branches(hass: HomeAssistant, mock_gateway):
    """Test Dimension 20 values 7 (medium), 9 (auto), mock speed 0, and valve heat/default fallback."""
    climate = MyHOMEClimate(
        hass=hass,
        name="Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=True,
        fan=True,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate.entity_id = "climate.zone_1"
    climate.async_schedule_update_ha_state = MagicMock()

    # Dimension 20 val 7 -> speed 2 (medium running speed)
    climate.handle_event(OWNEvent.parse("*#4*1#2*20*7##"))
    assert climate.extra_state_attributes["running_fan_speed"] == "medium"
    assert climate.fan_mode == "auto"

    # Dimension 20 val 9 -> fan_speed None, fan_on True (auto)
    climate.handle_event(OWNEvent.parse("*#4*1#2*20*9##"))
    assert climate.fan_mode == "auto"

    # Mock event for speed == 0 in Dimension 20
    mock_event_speed0 = MagicMock()
    mock_event_speed0.message_type = MESSAGE_TYPE_ACTION
    mock_event_speed0.human_readable_log = "mock"
    mock_event_speed0.fan_speed = 0
    mock_event_speed0.fan_on = True
    climate.handle_event(mock_event_speed0)
    assert climate.fan_mode == "auto"

    # Valve active when hvac_mode is HEAT -> HVACAction.HEATING
    climate._attr_hvac_mode = HVACMode.HEAT
    climate.handle_event(OWNEvent.parse("*#4*1#1*20*1##"))
    assert climate.hvac_action == HVACAction.HEATING

    # Valve active when hvac_mode is AUTO -> does not force HEATING, action remains unchanged
    climate._attr_hvac_action = HVACAction.IDLE
    climate._attr_hvac_mode = HVACMode.AUTO
    climate.handle_event(OWNEvent.parse("*#4*1#1*20*1##"))
    assert climate.hvac_action == HVACAction.IDLE

    # Dimension 20 fan off frame (*20*5) sets running_fan_speed to "off", fan_mode stays auto
    climate.handle_event(OWNEvent.parse("*#4*1#2*20*5##"))
    assert climate.extra_state_attributes["running_fan_speed"] == "off"
    assert climate.fan_mode == "auto"

    # Dimension 11 frame (*11*4 or fan_on=False) does not overwrite configured fan_mode preset
    climate.handle_event(OWNEvent.parse("*#4*1*11*4##"))
    assert climate.fan_mode == "auto"

    # Dimension 11 mock event with speed None and fan_on True
    mock_d11 = MagicMock()
    mock_d11.message_type = MESSAGE_TYPE_FAN_SPEED
    mock_d11.human_readable_log = "mock"
    mock_d11.fan_speed = None
    mock_d11.fan_on = True
    climate.handle_event(mock_d11)
    assert climate.fan_mode == "auto"


async def test_climate_setup_skips_non_zone_addresses(hass: HomeAssistant, mock_gateway):
    """Test that non-zone addresses (>= 100) are skipped in entity registry and configured devices."""
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_entry_skip_non_zone",
        data={CONF_MAC: MAC},
    )
    config_entry.add_to_hass(hass)

    # Pre-populate entity registry with a non-zone address >= 100 (triggers lines 105-106)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        domain="climate",
        platform=DOMAIN,
        unique_id=f"{MAC}-4-105",
        config_entry=config_entry,
    )

    hass.data = {
        DOMAIN: {
            MAC: {
                CONF_PLATFORMS: {
                    "climate": {
                        # Configured device with where >= 100 (triggers lines 168-169)
                        "106": {
                            "where": "106",
                            "name": "Invalid Zone 106",
                        }
                    }
                },
                CONF_ENTITY: mock_gateway,
            }
        }
    }

    added_entities = []
    attach_runtime(hass, config_entry)
    await async_setup_entry(hass, config_entry, added_entities.extend)
    assert len(added_entities) == 0


async def test_climate_restore_invalid_hvac_mode(hass: HomeAssistant, mock_gateway):
    """Test climate entity restoration with unsupported or invalid HVAC modes (lines 476-478)."""
    from unittest.mock import patch

    from homeassistant.core import State

    # 1. Mode not in supported hvac modes (cooling=False, so cool is unsupported -> lines 476)
    climate1 = MyHOMEClimate(
        hass=hass,
        name="Zone 1",
        device_id="4-1",
        who="4",
        where="1",
        heating=True,
        cooling=False,
        fan=False,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate1.entity_id = "climate.zone_1"
    state_unsupported = State("climate.zone_1", "cool", {"temperature": "21.5"})
    with patch.object(climate1, "async_get_last_state", return_value=state_unsupported):
        await climate1.async_added_to_hass()
    assert climate1.hvac_mode == HVACMode.OFF
    assert climate1.target_temperature == 21.5

    # 2. Invalid garbage string raising ValueError (lines 477-478)
    climate2 = MyHOMEClimate(
        hass=hass,
        name="Zone 2",
        device_id="4-2",
        who="4",
        where="2",
        heating=True,
        cooling=True,
        fan=False,
        standalone=True,
        central=False,
        manufacturer="BTicino",
        model="Heating Zone",
        gateway=mock_gateway,
    )
    climate2.entity_id = "climate.zone_2"
    state_garbage = State("climate.zone_2", "totally_invalid_mode", {})
    with patch.object(climate2, "async_get_last_state", return_value=state_garbage):
        await climate2.async_added_to_hass()
    assert climate2.hvac_mode == HVACMode.OFF

