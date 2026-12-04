"""Comprehensive unit tests for custom_components.myhome.validate.

Tests all validators, schemas, device and sensor rekeying, auto-button generation,
and error boundaries to achieve 100% test coverage.
"""
import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.const import CONF_MAC, CONF_NAME
from voluptuous import ALLOW_EXTRA, Invalid, MultipleInvalid

from custom_components.myhome.const import (
    CONF_ADVANCED_SHUTTER,
    CONF_BUS_INTERFACE,
    CONF_CENTRAL,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_MODEL,
    CONF_DIMMABLE,
    CONF_ENTITIES,
    CONF_ENTITY_NAME,
    CONF_ICON,
    CONF_ICON_ON,
    CONF_INVERTED,
    CONF_MANUFACTURER,
    CONF_MIN_POSITION_DELTA,
    CONF_PLATFORMS,
    CONF_SLAT_TILT,
    CONF_SLAT_TIME,
    CONF_WHERE,
    CONF_WHO,
    CONF_ZONE,
)
from custom_components.myhome.validate import (
    Area,
    BusInterface,
    DoorEntryWhere,
    General,
    Group,
    MacAddress,
    MyHomeSensorSchema,
    PointToPoint,
    SpecialWhere,
    alarm_control_panel_schema,
    binary_sensor_schema,
    climate_schema,
    config_schema,
    cover_schema,
    format_mac,
    light_schema,
    lock_schema,
    sensor_schema,
    switch_schema,
)

# ============================================================================
# format_mac and MacAddress Tests
# ============================================================================


class TestMacValidation:
    """Test MAC address normalization and validation."""

    @pytest.mark.parametrize(
        "raw_mac,expected",
        [
            ("00:03:50:ab:cd:ef", "00:03:50:ab:cd:ef"),
            ("00-03-50-AB-CD-EF", "00:03:50:ab:cd:ef"),
            ("00.03.50.ab.cd.ef", "00:03:50:ab:cd:ef"),
            ("00 03 50 AB CD EF", "00:03:50:ab:cd:ef"),
            ("000350abcdef", "00:03:50:ab:cd:ef"),
            ("000350ABCDEF", "00:03:50:ab:cd:ef"),
        ],
    )
    def test_format_mac_valid(self, raw_mac, expected):
        """Test valid MAC address strings with various delimiters."""
        assert format_mac(raw_mac) == expected

    @pytest.mark.parametrize(
        "invalid_mac",
        [
            "00:03:50",  # too short
            "00:03:50:ab:cd:ef:12",  # too long
            "00:03:50:ab:cd:zz",  # non-hex chars > F
            "00:03:50:ab:cd:g1",  # non-hex
            "00:03:50:ab:cd:??",  # non-alphanumeric
            "",  # empty
            "   ",  # whitespace only
        ],
    )
    def test_format_mac_invalid(self, invalid_mac):
        """Test invalid MAC address strings return None."""
        assert format_mac(invalid_mac) is None

    def test_mac_address_callable_success(self):
        """Test MacAddress validator with valid inputs."""
        validator = MacAddress("Invalid MAC format")
        assert validator("00:03:50:11:22:33") == "00:03:50:11:22:33"
        assert repr(validator) == "MacAddress(String, msg='Invalid MAC format')"

    def test_mac_address_callable_failure(self):
        """Test MacAddress validator raises voluptuous Invalid on bad MAC."""
        validator = MacAddress()
        with pytest.raises(Invalid, match="Invalid MAC address"):
            validator("invalid-mac")


# ============================================================================
# WHERE Validator Classes Tests
# ============================================================================


class TestWhereValidators:
    """Test custom WHERE validator classes."""

    def test_general_validator(self):
        """Test General validator (must be '0')."""
        validator = General("custom general msg")
        assert validator("0") == "0"
        assert repr(validator) == "Where(String, msg='custom general msg')"

        with pytest.raises(Invalid, match="Invalid General WHERE 1, it must be 0"):
            validator("1")
        with pytest.raises(Invalid, match="Invalid General WHERE 00, it must be 0"):
            validator("00")
        with pytest.raises(Invalid, match="Invalid General WHERE 0, it must be 0"):
            validator(0)  # integer instead of str

    def test_area_validator(self):
        """Test Area validator (must be '00', '1'-'9', or '100')."""
        validator = Area("custom area msg")
        assert validator("00") == "00"
        for i in range(1, 10):
            assert validator(str(i)) == str(i)
        assert validator("100") == "100"
        assert repr(validator) == "Where(String, msg='custom area msg')"

        with pytest.raises(Invalid, match="Invalid Area WHERE 0"):
            validator("0")
        with pytest.raises(Invalid, match="Invalid Area WHERE 10"):
            validator("10")
        with pytest.raises(Invalid, match="Invalid Area WHERE 11"):
            validator("11")
        with pytest.raises(Invalid, match="Invalid Area WHERE 1"):
            validator(1)  # int
        with pytest.raises(Invalid, match="Invalid Area WHERE None"):
            validator(None)

    def test_group_validator(self):
        """Test Group validator (must be '#[1-255]')."""
        validator = Group("custom group msg")
        assert validator("#1") == "#1"
        assert validator("#255") == "#255"
        assert validator("#01") == "#1"
        assert validator("#042") == "#42"
        assert repr(validator) == "Where(String, msg='custom group msg')"

        with pytest.raises(Invalid, match=r"Invalid Group WHERE #0"):
            validator("#0")
        with pytest.raises(Invalid, match=r"Invalid Group WHERE #256"):
            validator("#256")
        with pytest.raises(Invalid, match=r"Invalid Group WHERE 1"):
            validator("1")
        with pytest.raises(Invalid, match=r"Invalid Group WHERE #abc"):
            validator("#abc")
        with pytest.raises(Invalid, match=r"Invalid Group WHERE #"):
            validator("#")
        with pytest.raises(Invalid, match=r"Invalid Group WHERE 42"):
            validator(42)

    def test_point_to_point_validator(self):
        """Test PointToPoint validator (2 or 4 digits, A=[0-10], PL=[0-15])."""
        validator = PointToPoint("custom p2p msg")
        assert validator("11") == "11"
        assert validator("00") == "00"
        assert validator("99") == "99"
        assert validator("0101") == "0101"  # left as typed; only area 0 is rewritten (#147, OWNd#123)
        assert validator("1015") == "1015"
        assert validator("0000") == "0000"
        assert repr(validator) == "Where(String, msg='custom p2p msg')"

        # Non-digits / non-str
        with pytest.raises(Invalid, match="it must be a string of 2 or 4 digits"):
            validator("1a")
        with pytest.raises(Invalid, match="it must be a string of 2 or 4 digits"):
            validator(11)
        with pytest.raises(Invalid, match="it must be a string of 2 or 4 digits"):
            validator(None)

        # Invalid lengths
        with pytest.raises(Invalid, match="length, it must be a string of 2 or 4 digits"):
            validator("1")
        with pytest.raises(Invalid, match="length, it must be a string of 2 or 4 digits"):
            validator("123")
        with pytest.raises(Invalid, match="length, it must be a string of 2 or 4 digits"):
            validator("12345")

        # Range violations (A > 10 or PL > 15)
        # For 4-digit "9901": A="99" (>10), PL="01"
        with pytest.raises(Invalid, match="A must be \\[0-10\\] and PL must be \\[0-15\\]"):
            validator("9901")
        # For 4-digit "0199": A="01", PL="99" (>15)
        with pytest.raises(Invalid, match="A must be \\[0-10\\] and PL must be \\[0-15\\]"):
            validator("0199")

    def test_special_where_validator(self):
        """Test SpecialWhere validator (must be a string of digits)."""
        validator = SpecialWhere("custom special msg")
        assert validator("1") == "1"
        assert validator("123456") == "123456"
        assert repr(validator) == "Where(String, msg='custom special msg')"

        with pytest.raises(Invalid, match="it must be a string of digits"):
            validator("abc")
        with pytest.raises(Invalid, match="it must be a string of digits"):
            validator("#1")
        with pytest.raises(Invalid, match="it must be a string of digits"):
            validator("")
        with pytest.raises(Invalid, match="it must be a string of digits"):
            validator(123)

    def test_bus_interface_validator(self):
        """Test BusInterface validator (1-2 digits normalised to 2, 00-15, or None)."""
        validator = BusInterface("custom bus msg")
        assert validator("00") == "00"
        assert validator("05") == "05"
        assert validator("15") == "15"
        assert validator(None) is None
        assert repr(validator) == "BusInterface(String, msg='custom bus msg')"

        # A single digit (``interface: 3`` or an unquoted ``03``) is padded (#408)
        assert validator("3") == "03"
        assert validator("0") == "00"

        # Greater than 15
        with pytest.raises(Invalid, match="between 00 and 15"):
            validator("16")
        with pytest.raises(Invalid, match="between 00 and 15"):
            validator("99")

        # Invalid format / length
        with pytest.raises(Invalid, match="string of 2 digits"):
            validator("")
        with pytest.raises(Invalid, match="string of 2 digits"):
            validator("001")
        with pytest.raises(Invalid, match="string of 2 digits"):
            validator("ab")
        with pytest.raises(Invalid, match="string of 2 digits"):
            validator(5)


# ============================================================================
# Device Schema & Rekeying Tests
# ============================================================================


class TestDeviceSchemas:
    """Test individual entity platform schemas and device rekeying."""

    def test_light_schema_point_to_point(self):
        """Test light schema with point-to-point WHERE and default injections."""
        raw = {
            "living_room": {
                CONF_WHERE: "11",
                CONF_NAME: "Living Room Light",
            }
        }
        res = light_schema(raw)
        key = "1-11"
        assert key in res
        device = res[key]
        assert device[CONF_WHO] == "1"
        assert device[CONF_WHERE] == "11"
        assert device[CONF_NAME] == "Living Room Light"
        assert device[CONF_DIMMABLE] is False
        assert device[CONF_MANUFACTURER] == "BTicino S.p.A."
        assert device[CONF_DEVICE_MODEL] is None
        assert device[CONF_ICON] is None
        assert device[CONF_ICON_ON] is None
        assert device[CONF_ENTITY_NAME] is None
        assert device[CONF_ENTITIES] == {}

    def test_light_schema_bus_interface_and_options(self):
        """Test light schema with bus interface and custom options."""
        raw = {
            "dining_room": {
                CONF_WHERE: "12",
                CONF_BUS_INTERFACE: "04",
                CONF_NAME: "Dining Light",
                CONF_DIMMABLE: True,
                CONF_MANUFACTURER: "Legrand",
                CONF_DEVICE_MODEL: "F411/2",
                CONF_ICON: "mdi:lightbulb",
                CONF_ICON_ON: "mdi:lightbulb-on",
                CONF_ENTITY_NAME: "Dining Ceiling",
            }
        }
        res = light_schema(raw)
        key = "1-12#4#04"
        assert key in res
        device = res[key]
        assert device[CONF_DIMMABLE] is True
        assert device[CONF_MANUFACTURER] == "Legrand"
        assert device[CONF_DEVICE_MODEL] == "F411/2"
        assert device[CONF_ICON] == "mdi:lightbulb"
        assert device[CONF_ICON_ON] == "mdi:lightbulb-on"
        assert device[CONF_ENTITY_NAME] == "Dining Ceiling"

    def test_switch_schema(self):
        """Test switch schema with device class outlet and switch."""
        raw = {
            "boiler": {
                CONF_WHERE: "21",
                CONF_NAME: "Boiler Relay",
                CONF_DEVICE_CLASS: SwitchDeviceClass.SWITCH,
            },
            "coffee_machine": {
                CONF_WHERE: "22",
                CONF_NAME: "Coffee Socket",
                CONF_DEVICE_CLASS: SwitchDeviceClass.OUTLET,
            },
        }
        res = switch_schema(raw)
        assert "1-21" in res
        assert res["1-21"][CONF_DEVICE_CLASS] == SwitchDeviceClass.SWITCH
        assert "1-22" in res
        assert res["1-22"][CONF_DEVICE_CLASS] == SwitchDeviceClass.OUTLET

    def test_switch_schema_invalid_device_class(self):
        """Test switch schema rejects invalid device classes."""
        raw = {
            "bad_switch": {
                CONF_WHERE: "21",
                CONF_NAME: "Bad Switch",
                CONF_DEVICE_CLASS: "motion",
            }
        }
        with pytest.raises(Invalid):
            switch_schema(raw)

    def test_cover_schema(self):
        """Test cover schema with advanced shutter boolean and slat_time validation."""
        raw = {
            "bedroom_blind": {
                CONF_WHERE: "31",
                CONF_NAME: "Bedroom Blind",
                CONF_ADVANCED_SHUTTER: True,
                CONF_SLAT_TILT: True,
                CONF_SLAT_TIME: 2.5,
            }
        }
        res = cover_schema(raw)
        assert "2-31" in res
        assert res["2-31"][CONF_WHO] == "2"
        assert res["2-31"][CONF_ADVANCED_SHUTTER] is True
        assert res["2-31"][CONF_SLAT_TILT] is True
        assert res["2-31"][CONF_SLAT_TIME] == 2.5

        with pytest.raises(Invalid, match="slat_time can only be defined on a cover with slat_tilt enabled"):
            cover_schema({"c": {CONF_WHERE: "31", CONF_NAME: "Blind", CONF_SLAT_TIME: 2.0}})
        with pytest.raises(Invalid, match="slat_time can only be defined on a cover with slat_tilt enabled"):
            cover_schema({"c": {CONF_WHERE: "31", CONF_NAME: "Blind", CONF_SLAT_TILT: False, CONF_SLAT_TIME: 2.0}})

    def test_cover_schema_min_position_delta(self):
        """min_position_delta is a whole percent in 1..5, only on an advanced cover (discussion #770)."""
        res = cover_schema({"c": {CONF_WHERE: "31", CONF_NAME: "Shutter", CONF_ADVANCED_SHUTTER: True, CONF_MIN_POSITION_DELTA: "1"}})
        assert res["2-31"][CONF_MIN_POSITION_DELTA] == 1
        res = cover_schema({"c": {CONF_WHERE: "31", CONF_NAME: "Shutter", "strategy": "native", CONF_MIN_POSITION_DELTA: 5}})
        assert res["2-31"][CONF_MIN_POSITION_DELTA] == 5
        # Not set: no key, the cover falls back to MIN_POSITION_DELTA.
        assert CONF_MIN_POSITION_DELTA not in cover_schema({"c": {CONF_WHERE: "31", CONF_NAME: "Shutter", CONF_ADVANCED_SHUTTER: True}})["2-31"]

        for bad in (0, 6):
            with pytest.raises(Invalid):
                cover_schema({"c": {CONF_WHERE: "31", CONF_NAME: "Shutter", CONF_ADVANCED_SHUTTER: True, CONF_MIN_POSITION_DELTA: bad}})
        with pytest.raises(Invalid, match="min_position_delta only applies to an advanced cover"):
            cover_schema({"c": {CONF_WHERE: "31", CONF_NAME: "Shutter", CONF_MIN_POSITION_DELTA: 1}})

    def test_binary_sensor_schema(self):
        """Test binary sensor schema across supported WHOs (1, 9, 25)."""
        raw = {
            "door_sensor": {
                CONF_WHO: "25",
                CONF_WHERE: "101",
                CONF_NAME: "Front Door",
                CONF_DEVICE_CLASS: BinarySensorDeviceClass.DOOR,
                CONF_INVERTED: True,
            },
            "motion_sensor": {
                CONF_WHO: "1",
                CONF_WHERE: "102",
                CONF_NAME: "Corridor Motion",
                CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
            },
            "aux_sensor": {
                CONF_WHO: "9",
                CONF_WHERE: "103",
                CONF_NAME: "Aux Sensor",
            },
        }
        res = binary_sensor_schema(raw)
        assert "25-101" in res
        assert res["25-101"][CONF_INVERTED] is True
        assert "1-102" in res
        assert "9-103" in res

    def test_binary_sensor_schema_invalid_who(self):
        """Test binary sensor schema rejects unsupported WHO."""
        raw = {
            "bad_sensor": {
                CONF_WHO: "4",  # WHO 4 is climate, not binary sensor
                CONF_WHERE: "101",
                CONF_NAME: "Bad Sensor",
            }
        }
        with pytest.raises(Invalid):
            binary_sensor_schema(raw)

    def test_binary_sensor_schema_bus_interface_and_inline_routing(self):
        """Binary sensor schema accepts inline ``#4#II`` and ``interface:`` for WHO 1 and 25, rejecting WHO 9."""
        res = binary_sensor_schema(
            {
                "garage": {
                    CONF_WHO: "25",
                    CONF_WHERE: "301#4#01",
                    CONF_NAME: "Garage",
                    CONF_DEVICE_CLASS: BinarySensorDeviceClass.GARAGE_DOOR,
                },
                "side_gate": {
                    CONF_WHO: "25",
                    CONF_WHERE: 302,
                    CONF_BUS_INTERFACE: 1,
                    CONF_NAME: "Side Gate",
                    CONF_DEVICE_CLASS: BinarySensorDeviceClass.DOOR,
                },
                "matching_both": {
                    CONF_WHO: "25",
                    CONF_WHERE: "303#4#1",
                    CONF_BUS_INTERFACE: "01",
                    CONF_NAME: "Back Gate",
                },
                "routed_pir": {
                    CONF_WHO: "1",
                    CONF_WHERE: "0004#4#1",
                    CONF_NAME: "Hall PIR",
                    CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
                },
            }
        )
        assert res["25-301#4#01"][CONF_WHERE] == "301"
        assert res["25-301#4#01"][CONF_BUS_INTERFACE] == "01"
        assert res["25-302#4#01"][CONF_WHERE] == "302"
        assert res["25-302#4#01"][CONF_BUS_INTERFACE] == "01"
        assert res["25-303#4#01"][CONF_WHERE] == "303"
        assert res["25-303#4#01"][CONF_BUS_INTERFACE] == "01"
        assert res["1-04#4#01"][CONF_WHERE] == "04"
        assert res["1-04#4#01"][CONF_BUS_INTERFACE] == "01"

        for bad in (
            {CONF_WHO: "25", CONF_WHERE: "301#4#01", CONF_BUS_INTERFACE: "02", CONF_NAME: "Conflict"},
            {CONF_WHO: "25", CONF_WHERE: "#4#01", CONF_NAME: "Missing base"},
            {CONF_WHO: "25", CONF_WHERE: "301#4#01#4#02", CONF_NAME: "Double routing"},
            {CONF_WHO: "25", CONF_WHERE: "301#1", CONF_NAME: "Not F422"},
            {CONF_WHO: "25", CONF_WHERE: "301#4#99", CONF_NAME: "Out of range"},
            {CONF_WHO: "9", CONF_WHERE: "1", CONF_BUS_INTERFACE: "01", CONF_NAME: "Aux routed"},
            {CONF_WHO: "9", CONF_WHERE: "1#4#01", CONF_NAME: "Aux inline routed"},
            {CONF_WHO: "25", CONF_WHERE: "٣١", CONF_NAME: "Non-ASCII where"},
            {CONF_WHO: "25", CONF_WHERE: "31", CONF_BUS_INTERFACE: "٠١", CONF_NAME: "Non-ASCII iface"},
        ):
            with pytest.raises(Invalid):
                binary_sensor_schema({"bad": bad})

        for non_ascii_validator, sample in (
            (PointToPoint(), "٠٤"),
            (Group(), "#١"),
        ):
            with pytest.raises(Invalid):
                non_ascii_validator(sample)

    def test_climate_schema_zones_and_naming(self):
        """Test climate schema handling zone formatting and default names."""
        raw = {
            "zone_standard": {
                CONF_ZONE: "1",
                CONF_CENTRAL: False,
            },
            "zone_central": {
                CONF_ZONE: "2",
                CONF_CENTRAL: True,
            },
            "central_zero": {
                CONF_ZONE: "#0",
                CONF_CENTRAL: True,
            },
            "custom_named": {
                CONF_ZONE: "3",
                CONF_NAME: "Master Bedroom Heat",
            },
        }
        res = climate_schema(raw)

        # zone_standard: name defaults to "Zone 1", zone stays "1"
        assert "4-1" in res
        assert res["4-1"][CONF_ZONE] == "1"
        assert res["4-1"][CONF_NAME] == "Zone 1"

        # zone_central: zone becomes "#0#2", name defaults to "Central unit"
        assert "4-2" in res
        assert res["4-2"][CONF_ZONE] == "#0#2"
        assert res["4-2"][CONF_NAME] == "Central unit"

        # central_zero: zone stays "#0", name defaults to "Central unit"
        assert "4-#0" in res
        assert res["4-#0"][CONF_ZONE] == "#0"
        assert res["4-#0"][CONF_NAME] == "Central unit"

        # custom_named: preserved
        assert "4-3" in res
        assert res["4-3"][CONF_NAME] == "Master Bedroom Heat"


# ============================================================================
# MyHomeSensorSchema Tests
# ============================================================================


class TestSensorSchema:
    """Test MyHomeSensorSchema with power, energy, temp, and illuminance."""

    def test_power_sensor_entities_injection(self):
        """Test power sensor sets WHO=18 and injects energy and power entities."""
        raw = {
            "main_power": {
                CONF_WHERE: "51",
                CONF_NAME: "Total Power",
                CONF_DEVICE_CLASS: SensorDeviceClass.POWER,
            }
        }
        res = sensor_schema(raw)
        assert "18-51" in res
        device = res["18-51"]
        assert device[CONF_WHO] == "18"
        assert "daily-energy" in device[CONF_ENTITIES]
        assert "monthly-energy" in device[CONF_ENTITIES]
        assert "total-energy" in device[CONF_ENTITIES]
        assert "power" in device[CONF_ENTITIES]

    def test_energy_sensor_entities_injection(self):
        """Test energy sensor sets WHO=18 and injects energy entities (without power)."""
        raw = {
            "solar_energy": {
                CONF_WHERE: "52",
                CONF_NAME: "Solar Energy",
                CONF_DEVICE_CLASS: SensorDeviceClass.ENERGY,
            }
        }
        res = sensor_schema(raw)
        assert "18-52" in res
        device = res["18-52"]
        assert device[CONF_WHO] == "18"
        assert "daily-energy" in device[CONF_ENTITIES]
        assert "monthly-energy" in device[CONF_ENTITIES]
        assert "total-energy" in device[CONF_ENTITIES]
        assert "power" not in device[CONF_ENTITIES]

    def test_temperature_sensor(self):
        """Test temperature sensor defaults WHO=4."""
        raw = {
            "outside_temp": {
                CONF_WHERE: "53",
                CONF_NAME: "Outside Temp",
                CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE,
            }
        }
        res = sensor_schema(raw)
        assert "4-53" in res
        assert res["4-53"][CONF_WHO] == "4"

    def test_illuminance_sensor(self):
        """Test illuminance sensor defaults WHO=1."""
        raw = {
            "garden_lux": {
                CONF_WHERE: "54",
                CONF_NAME: "Garden Light Level",
                CONF_DEVICE_CLASS: SensorDeviceClass.ILLUMINANCE,
            }
        }
        res = sensor_schema(raw)
        assert "1-54" in res
        assert res["1-54"][CONF_WHO] == "1"

    def test_sensor_bus_interface_keying(self):
        """Test sensor rekeying includes bus interface when present."""
        raw = {
            "sub_bus_power": {
                CONF_WHERE: "55",
                CONF_NAME: "Sub Bus Power",
                CONF_DEVICE_CLASS: SensorDeviceClass.POWER,
            }
        }
        # Injects bus interface manually in raw schema dictionary
        raw["sub_bus_power"][CONF_BUS_INTERFACE] = "02"
        # Since sensor_schema does not define CONF_BUS_INTERFACE in its Schema,
        # test MyHomeSensorSchema directly:
        schema = MyHomeSensorSchema({}, extra=ALLOW_EXTRA)
        processed = schema(raw)
        assert "18-55#4#02" in processed

    @pytest.mark.parametrize(
        "device_class,wrong_who",
        [
            (SensorDeviceClass.POWER, "1"),
            (SensorDeviceClass.ENERGY, "4"),
            (SensorDeviceClass.TEMPERATURE, "18"),
            (SensorDeviceClass.ILLUMINANCE, "4"),
        ],
    )
    def test_sensor_mismatched_who_raises_invalid(self, device_class, wrong_who):
        """Test that passing an invalid WHO for a sensor device class raises Invalid."""
        raw = {
            "invalid_sensor": {
                CONF_WHERE: "60",
                CONF_NAME: "Mismatched Sensor",
                CONF_DEVICE_CLASS: device_class,
                CONF_WHO: wrong_who,
            }
        }
        with pytest.raises(Invalid, match="invalid sensor class for selected who"):
            sensor_schema(raw)


# ============================================================================
# Full Configuration & Gateway Schema Tests
# ============================================================================


class TestFullConfigSchema:
    """Test full configuration parsing, gateway schema, and automatic button generation."""

    def test_complete_valid_configuration(self):
        """Test an end-to-end multi-platform gateway YAML configuration."""
        raw_config = {
            "main_gateway": {
                CONF_MAC: "00:03:50:AA:BB:CC",
                "light": {
                    "kitchen": {
                        CONF_WHERE: "11",
                        CONF_NAME: "Kitchen Light",
                    },
                    "living_group": {
                        CONF_WHERE: "#1",
                        CONF_NAME: "Living Group",
                    },
                },
                "switch": {
                    "boiler": {
                        CONF_WHERE: "12",
                        CONF_NAME: "Boiler Relay",
                    },
                    "pump_group": {
                        CONF_WHERE: "#2",
                        CONF_NAME: "Pump Group",
                    },
                },
                "cover": {
                    "patio_cover": {
                        CONF_WHERE: "13",
                        CONF_NAME: "Patio Shutter",
                    },
                    "all_covers": {
                        CONF_WHERE: "#3",
                        CONF_NAME: "All Shutters",
                    },
                },
                "binary_sensor": {
                    "front_door": {
                        CONF_WHERE: "14",
                        CONF_NAME: "Front Door Contact",
                    }
                },
                "sensor": {
                    "mains_power": {
                        CONF_WHERE: "15",
                        CONF_NAME: "Mains Power",
                        CONF_DEVICE_CLASS: SensorDeviceClass.POWER,
                    }
                },
                "climate": {
                    "living_hvac": {
                        CONF_ZONE: "1",
                        CONF_NAME: "Living Climate",
                    }
                },
            }
        }

        rekeyed = config_schema(raw_config)
        mac_key = "00:03:50:aa:bb:cc"

        assert mac_key in rekeyed
        platforms = rekeyed[mac_key][CONF_PLATFORMS]

        # Verify platform rekeying
        assert "light" in platforms
        assert "switch" in platforms
        assert "cover" in platforms
        assert "binary_sensor" in platforms
        assert "sensor" in platforms
        assert "climate" in platforms

        # Verify automatic button generation:
        # P2P devices (where not starting with '#') are added to button platform,
        # while Group devices (where starting with '#') are excluded.
        assert "button" in platforms
        buttons = platforms["button"]

        assert "1-11" in buttons  # from kitchen light
        assert "1-#1" not in buttons  # living_group skipped

        assert "1-12" in buttons  # from boiler switch
        assert "1-#2" not in buttons  # pump_group skipped

        assert "2-13" in buttons  # from patio_cover
        assert "2-#3" not in buttons  # all_covers skipped

    def test_config_schema_invalid_mac(self):
        """Test config_schema raises Invalid on malformed MAC."""
        bad_config = {
            "gateway_1": {
                CONF_MAC: "00:03:INVALID",
            }
        }
        with pytest.raises(Invalid, match="Invalid MAC address"):
            config_schema(bad_config)

    def test_format_mac_single_digit_octets(self):
        """Test format_mac normalizes single-digit octets and accepts non-standard formats (#408)."""
        # User scenario from #408: second octet '3' instead of '03'
        assert format_mac("00:3:50:CA:32:B6") == "00:03:50:ca:32:b6"
        assert format_mac("0:3:50:ca:32:b6") == "00:03:50:ca:32:b6"
        assert format_mac("00-3-50-ca-32-b6") == "00:03:50:ca:32:b6"
        assert format_mac("00.3.50.ca.32.b6") == "00:03:50:ca:32:b6"
        assert format_mac("000350ca32b6") == "00:03:50:ca:32:b6"
        assert format_mac(" 00:3:50:CA:32:B6 ") == "00:03:50:ca:32:b6"
        assert format_mac(None) is None  # type: ignore
        assert format_mac(12345) is None  # type: ignore

        # Ensure config_schema parses gateway with single-digit octet MAC
        cfg = {
            "gateway_1": {
                CONF_MAC: "00:3:50:CA:32:B6",
            }
        }
        res = config_schema(cfg)
        assert "00:03:50:ca:32:b6" in res

    def test_secondary_bus_rekeying(self):
        """Routed devices are rekeyed under a normalised ``#4#<bus>`` and never under a bare key (#408)."""
        res = config_schema({
            "00:03:50:CA:32:B6": {
                "light": {
                    "bus0": {CONF_WHERE: "13", CONF_NAME: "Bus 0 Light"},
                    "bus3": {CONF_WHERE: "13", CONF_BUS_INTERFACE: 3, CONF_NAME: "Bus 3 Light"},
                },
                "climate": {
                    "zone0": {CONF_ZONE: "1", CONF_NAME: "Bus 0 Zone"},
                    "zone3": {CONF_ZONE: "1", CONF_BUS_INTERFACE: "03", CONF_NAME: "Bus 3 Zone"},
                },
            }
        })
        lights = res["00:03:50:ca:32:b6"][CONF_PLATFORMS]["light"]
        assert lights["1-13"][CONF_NAME] == "Bus 0 Light"
        assert lights["1-13#4#03"][CONF_NAME] == "Bus 3 Light"
        assert lights["1-13#4#03"][CONF_BUS_INTERFACE] == "03"
        assert "1-13#4#3" not in lights

        zones = res["00:03:50:ca:32:b6"][CONF_PLATFORMS]["climate"]
        assert zones["4-1"][CONF_NAME] == "Bus 0 Zone"
        assert zones["1"][CONF_NAME] == "Bus 0 Zone"
        assert zones["zone_1"][CONF_NAME] == "Bus 0 Zone"
        assert zones["4-1#4#03"][CONF_NAME] == "Bus 3 Zone"
        assert zones["1#4#03"][CONF_NAME] == "Bus 3 Zone"
        assert "zone_1#4#03" not in zones

    def test_device_class_remapping_and_defaults(self):
        """Test string device_class remapping to CONF_DEVICE_CLASS and defaults in schemas."""
        # Switch with string device_class
        sw_data = {
            "sw1": {
                CONF_WHERE: "12",
                CONF_NAME: "Outlet 12",
                "device_class": SwitchDeviceClass.OUTLET,
            }
        }
        res_sw = switch_schema(sw_data)
        assert res_sw["1-12"][CONF_DEVICE_CLASS] == SwitchDeviceClass.OUTLET

        # Switch without device_class gets default SWITCH
        sw_no_dc = {
            "sw2": {
                CONF_WHERE: "13",
                CONF_NAME: "Switch 13",
            }
        }
        res_sw_no_dc = switch_schema(sw_no_dc)
        assert res_sw_no_dc["1-13"][CONF_DEVICE_CLASS] == SwitchDeviceClass.SWITCH

        # Binary sensor with string device_class
        bs_data = {
            "bs1": {
                CONF_WHERE: "21",
                CONF_NAME: "Front Door",
                "device_class": BinarySensorDeviceClass.DOOR,
            }
        }
        res_bs = binary_sensor_schema(bs_data)
        assert res_bs["25-21"][CONF_DEVICE_CLASS] == BinarySensorDeviceClass.DOOR

        # Cover with advanced_shutter
        cov_data = {
            "cov1": {
                CONF_WHERE: "22",
                CONF_NAME: "Living Cover",
                "advanced_shutter": True,
            }
        }
        res_cov = cover_schema(cov_data)
        assert res_cov["2-22"][CONF_ADVANCED_SHUTTER] is True

        # Cover travel_time bounds (0..300; 0 selects SimpleUpDownStopStrategy)
        for valid_tt in (0, 1, 25, 300):
            res_tt = cover_schema(
                {"cov1": {CONF_WHERE: "22", CONF_NAME: "Living Cover", "travel_time": valid_tt}}
            )
            assert res_tt["2-22"]["travel_time"] == valid_tt

        for invalid_tt in (-1, -5, 301):
            with pytest.raises(Invalid):
                cover_schema(
                    {"cov1": {CONF_WHERE: "22", CONF_NAME: "Living Cover", "travel_time": invalid_tt}}
                )

        # Cover with slat_tilt
        cov_tilt_data = {
            "cov2": {
                CONF_WHERE: "23",
                CONF_NAME: "Venetian Blind",
                "slat_tilt": True,
                "slat_time": 3.5,
            }
        }
        res_cov_tilt = cover_schema(cov_tilt_data)
        assert res_cov_tilt["2-23"][CONF_SLAT_TILT] is True
        assert res_cov_tilt["2-23"][CONF_SLAT_TIME] == 3.5

        # Invalid slat_time (< 0.5s or > 10.0s)
        for invalid_time in (0.2, 12.0, -1.0):
            with pytest.raises(MultipleInvalid):
                cover_schema({
                    "cov_bad": {
                        CONF_WHERE: "24",
                        CONF_NAME: "Bad Blind",
                        "slat_tilt": True,
                        "slat_time": invalid_time,
                    }
                })


class TestLockSchemaValidation:
    """Test validation and restrictions on lock_schema."""

    @pytest.mark.parametrize("where", ["12", "72", "4"])
    def test_who1_lock_rejected(self, where):
        """A WHO=1 relay can be a motorized gate: as a lock it would bypass the access policy."""
        with pytest.raises(Invalid):
            lock_schema({"lock1": {CONF_WHO: "1", CONF_WHERE: where, CONF_NAME: "Gate as lock"}})

    def test_who8_lock_rejected(self):
        """Only WHO=6 door entry strikes are locks."""
        with pytest.raises(Invalid):
            lock_schema({"lock1": {CONF_WHO: "8", CONF_WHERE: "74", CONF_NAME: "Intercom lock"}})

    def test_who_defaults_to_6(self):
        res = lock_schema({"lock1": {CONF_WHERE: "4001", CONF_NAME: "Front door"}})
        assert "6-4001" in res
        assert res["6-4001"]["pulse_duration"] == 5.0

    @pytest.mark.parametrize("where", ["4001#2", "4095#2", "4000", "1", "99", "4099"])
    def test_who6_riser_and_panel_addresses_validate(self, where):
        """WHO 6 endpoints are 1..99 or 4000..4099, with #2 appended on a riser installation."""
        res = lock_schema({"lock1": {CONF_WHO: "6", CONF_WHERE: where, CONF_NAME: "Door"}})
        assert f"6-{where}" in res

    @pytest.mark.parametrize(
        "where",
        [
            "4001#3", "#2", "40#2#2", "abc", "12345", "4001#", "100", "500",
            "3999", "4101", "9999", "01", "0001", "0000", "0#2", "4100#2",
        ],
    )
    def test_who6_malformed_where_rejected(self, where):
        with pytest.raises(Invalid, match="Invalid door entry WHERE"):
            lock_schema({"lock1": {CONF_WHO: "6", CONF_WHERE: where, CONF_NAME: "Door"}})

    @pytest.mark.parametrize("bad_code", ["abc", "12-34", "123a", ""])
    def test_lock_non_digit_code_rejected(self, bad_code):
        """Lock code must contain only digits so it matches code_format."""
        with pytest.raises(Invalid, match="only digits"):
            lock_schema({"lock1": {CONF_WHO: "6", CONF_WHERE: "4001", CONF_NAME: "Door", "code": bad_code}})

    def test_who6_validates(self):
        """WHO=6 door entry lock with entrance panel WHERE succeeds."""
        data = {
            "lock1": {
                CONF_WHO: "6",
                CONF_WHERE: "1",
                CONF_NAME: "Main Entrance Panel",
            }
        }
        res = lock_schema(data)
        assert "6-1" in res

    def test_who6_general_or_broadcast_rejected(self):
        """WHO=6 door entry lock cannot use general 0 or the broadcast address."""
        for where in ("0", "4100"):
            with pytest.raises(Invalid, match="cannot use general"):
                lock_schema({"lock1": {CONF_WHO: "6", CONF_WHERE: where, CONF_NAME: "General Lock"}})

    def test_door_entry_where_repr(self):
        assert repr(DoorEntryWhere("custom door msg")) == "DoorEntryWhere(msg='custom door msg')"

    def test_who6_group_rejected(self):
        with pytest.raises(Invalid):
            lock_schema({"lock1": {CONF_WHO: "6", CONF_WHERE: "#2", CONF_NAME: "Group Lock"}})

    def test_pulse_duration_bounds(self):
        """Pulse duration must be between 0.1 and 10.0 seconds."""
        with pytest.raises(Invalid):
            lock_schema({
                "lock1": {
                    CONF_WHO: "6",
                    CONF_WHERE: "12",
                    CONF_NAME: "Negative Pulse Lock",
                    "pulse_duration": -3.0,
                }
            })
        with pytest.raises(Invalid):
            lock_schema({
                "lock1": {
                    CONF_WHO: "6",
                    CONF_WHERE: "12",
                    CONF_NAME: "Too Long Pulse Lock",
                    "pulse_duration": 15.0,
                }
            })

class TestImpulseCoverTypeConsistency:
    """`type` has to agree with `who`; it used to be ignored silently."""

    @staticmethod
    def _cover(**cfg):
        return cover_schema({"gate": {CONF_WHERE: "72", CONF_NAME: "Gate", **cfg}})

    def test_impulse_type_with_who2_rejected(self):
        with pytest.raises(Invalid, match="needs who: 1"):
            self._cover(**{CONF_WHO: "2", "type": "impulse_relay"})

    @pytest.mark.parametrize("kind", ["shutter", "standard"])
    def test_shutter_type_with_who1_rejected(self, kind):
        with pytest.raises(Invalid, match="who: 1 is an impulse relay"):
            self._cover(**{CONF_WHO: "1", "type": kind})

    def test_matching_types_validate(self):
        assert "1-72" in self._cover(**{CONF_WHO: "1", "type": "impulse_relay"})
        assert "1-72" in self._cover(**{CONF_WHO: "1"})
        assert "2-72" in self._cover(**{CONF_WHO: "2", "type": "shutter"})

    def test_pin_code_needs_an_access_block(self):
        """A PIN is only checked by the access policy; a plain impulse cover needs none."""
        assert "1-72" in self._cover(**{CONF_WHO: "1"})
        with pytest.raises(Invalid, match="pin_code is checked by the access policy"):
            self._cover(**{CONF_WHO: "1", "pin_code": "1234"})

    @pytest.mark.parametrize("bad_pin", ["abcd", "12-34", "12a4", ""])
    def test_impulse_cover_non_digit_pin_rejected(self, bad_pin):
        with pytest.raises(Invalid, match="only digits"):
            self._cover(**{CONF_WHO: "1", "pin_code": bad_pin, "access": {}})

    @pytest.mark.parametrize(("pulse", "cycle"), [(2.0, 1.0), (1.5, 1.5)])
    def test_impulse_cover_min_cycle_time_must_exceed_pulse_duration(self, pulse, cycle):
        with pytest.raises(Invalid, match="min_cycle_time must be greater than pulse_duration"):
            self._cover(**{CONF_WHO: "1", "pulse_duration": pulse, "min_cycle_time": cycle})


class TestWhoCoercionAcrossSchemas:
    """Unquoted integer `who` in myhome.yaml coerces cleanly to `str` across all schemas."""

    @pytest.mark.parametrize(
        ("schema_fn", "raw_entry", "who_int", "expected_key"),
        [
            (light_schema, {CONF_WHERE: "11", CONF_NAME: "Light"}, 1, "1-11"),
            (switch_schema, {CONF_WHERE: "12", CONF_NAME: "Switch"}, 1, "1-12"),
            (switch_schema, {CONF_WHERE: "8", CONF_NAME: "Thermo Sw"}, 4, "4-8"),
            (cover_schema, {CONF_WHERE: "21", CONF_NAME: "Shutter"}, 2, "2-21"),
            (cover_schema, {CONF_WHERE: "72", CONF_NAME: "Gate"}, 1, "1-72"),
            (binary_sensor_schema, {CONF_WHERE: "04", CONF_NAME: "Motion"}, 1, "1-04"),
            (binary_sensor_schema, {CONF_WHERE: "01", CONF_NAME: "Aux 1"}, 9, "9-01"),
            (binary_sensor_schema, {CONF_WHERE: "31", CONF_NAME: "Contact"}, 25, "25-31"),
            (
                sensor_schema,
                {CONF_WHERE: "04", CONF_NAME: "Lux", CONF_DEVICE_CLASS: SensorDeviceClass.ILLUMINANCE},
                1,
                "1-04",
            ),
            (
                sensor_schema,
                {CONF_WHERE: "101", CONF_NAME: "Temp", CONF_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE},
                4,
                "4-101",
            ),
            (
                sensor_schema,
                {CONF_WHERE: "51", CONF_NAME: "Power", CONF_DEVICE_CLASS: SensorDeviceClass.POWER},
                18,
                "18-51",
            ),
            (climate_schema, {CONF_ZONE: "1", CONF_NAME: "Zone 1"}, 4, "4-1"),
            (alarm_control_panel_schema, {CONF_WHERE: "0", CONF_NAME: "Alarm"}, 5, "5-0"),
            (lock_schema, {CONF_WHERE: "4001", CONF_NAME: "Door"}, 6, "6-4001"),
        ],
    )
    def test_integer_and_string_who_coerce_to_str(
        self, schema_fn, raw_entry, who_int, expected_key
    ):
        for raw_who in (who_int, str(who_int)):
            res = schema_fn({"dev": {**raw_entry, CONF_WHO: raw_who}})
            assert expected_key in res
            assert res[expected_key][CONF_WHO] == str(who_int)
            assert isinstance(res[expected_key][CONF_WHO], str)

    @pytest.mark.parametrize(
        ("schema_fn", "raw_entry"),
        [
            (cover_schema, {CONF_WHERE: "21", CONF_NAME: "Shutter"}),
            (binary_sensor_schema, {CONF_WHERE: "31", CONF_NAME: "Contact"}),
            (
                sensor_schema,
                {CONF_WHERE: "51", CONF_NAME: "Power", CONF_DEVICE_CLASS: SensorDeviceClass.POWER},
            ),
            (climate_schema, {CONF_ZONE: "1", CONF_NAME: "Zone 1"}),
            (alarm_control_panel_schema, {CONF_WHERE: "0", CONF_NAME: "Alarm"}),
            (lock_schema, {CONF_WHERE: "4001", CONF_NAME: "Door"}),
        ],
    )
    @pytest.mark.parametrize("bad_who", [99, "99", True, False])
    def test_invalid_integer_or_boolean_who_rejected(self, schema_fn, raw_entry, bad_who):
        with pytest.raises(Invalid):
            schema_fn({"dev": {**raw_entry, CONF_WHO: bad_who}})


class TestCoverTiltGeometryAndPulseBudgetValidation:
    """Validate opt-in HA 2026.12 slat tilt geometry keys and unified pulse-budget rule."""

    @staticmethod
    def _cover(**cfg):
        return cover_schema({"blind": {CONF_WHERE: "21", CONF_NAME: "Blind", **cfg}})

    def test_unconfigured_cover_omits_tilt_geometry_keys(self):
        res = self._cover(**{CONF_SLAT_TILT: True})["2-21"]
        for key in (
            "open_tilt_position",
            "closed_tilt_positions",
            "tilt_start_angle",
            "tilt_end_angle",
        ):
            assert key not in res

    def test_valid_tilt_geometry_configurations(self):
        # 180 deg via angles
        res_angles = self._cover(
            **{CONF_SLAT_TILT: True, "tilt_start_angle": -90, "tilt_end_angle": 90}
        )["2-21"]
        assert res_angles["tilt_start_angle"] == -90
        assert res_angles["tilt_end_angle"] == 90
        assert res_angles["_explicit_kinematics"] is True

        # 180 deg via explicit positions + unsorted closed list normalized
        res_pos = self._cover(
            **{
                CONF_SLAT_TILT: True,
                "open_tilt_position": 50,
                "closed_tilt_positions": [100, 0],
            }
        )["2-21"]
        assert res_pos["open_tilt_position"] == 50
        assert res_pos["closed_tilt_positions"] == [0, 100]

        # Scalar closed_tilt_positions coerced to list
        res_scalar_0 = self._cover(
            **{CONF_SLAT_TILT: True, "closed_tilt_positions": 0}
        )["2-21"]
        assert res_scalar_0["closed_tilt_positions"] == [0]

        res_scalar_100 = self._cover(
            **{CONF_SLAT_TILT: True, "open_tilt_position": 0, "closed_tilt_positions": 100}
        )["2-21"]
        assert res_scalar_100["closed_tilt_positions"] == [100]

        # Pergola (-90..60), reversed 90 deg (0..90), open_tilt_position: 0 alone
        assert "2-21" in self._cover(
            **{CONF_SLAT_TILT: True, "tilt_start_angle": -90, "tilt_end_angle": 60}
        )
        assert "2-21" in self._cover(
            **{CONF_SLAT_TILT: True, "tilt_start_angle": 0, "tilt_end_angle": 90}
        )
        assert "2-21" in self._cover(**{CONF_SLAT_TILT: True, "open_tilt_position": 0})
        assert "2-21" in self._cover(
            **{
                CONF_SLAT_TILT: True,
                "tilt_start_angle": -90,
                "tilt_end_angle": 60,
                "open_tilt_position": 55,
            }
        )
        assert "2-21" in self._cover(
            **{
                CONF_SLAT_TILT: True,
                "tilt_start_angle": -90,
                "tilt_end_angle": 90,
                "open_tilt_position": 0,
                "closed_tilt_positions": [100],
            }
        )

        # strategy: venetian, advanced + slat_tilt, and scope cover
        assert "2-21" in self._cover(
            strategy="venetian", tilt_start_angle=-90, tilt_end_angle=90
        )
        assert "2-21" in self._cover(
            **{
                CONF_ADVANCED_SHUTTER: True,
                CONF_SLAT_TILT: True,
                "tilt_start_angle": -90,
                "tilt_end_angle": 90,
            }
        )
        scope_res = cover_schema(
            {
                "area": {
                    CONF_WHERE: "2",
                    CONF_NAME: "Area 2",
                    CONF_SLAT_TILT: True,
                    "tilt_start_angle": -90,
                    "tilt_end_angle": 90,
                }
            }
        )
        assert scope_res["2-2"]["tilt_start_angle"] == -90

    @pytest.mark.parametrize(
        "extra",
        [
            {"open_tilt_position": 50},
            {"closed_tilt_positions": [0]},
            {"tilt_start_angle": -90, "tilt_end_angle": 90},
        ],
    )
    def test_tilt_geometry_requires_slat_tilt(self, extra):
        with pytest.raises(Invalid, match="slat_tilt enabled"):
            self._cover(**extra)

    @pytest.mark.parametrize(
        "extra",
        [
            {"open_tilt_position": 50},
            {CONF_SLAT_TILT: True, "tilt_start_angle": -90, "tilt_end_angle": 90},
        ],
    )
    def test_tilt_geometry_rejected_on_who1_impulse_cover(self, extra):
        with pytest.raises(Invalid, match="only apply to WHO 2 covers"):
            self._cover(**{CONF_WHO: "1", **extra})

    @pytest.mark.parametrize(
        "bad_cfg",
        [
            {"tilt_start_angle": -90},
            {"tilt_end_angle": 90},
            {"tilt_start_angle": 0, "tilt_end_angle": 0},
            {"tilt_start_angle": -90, "tilt_end_angle": -90},
            {"tilt_start_angle": -91, "tilt_end_angle": 90},
            {"tilt_start_angle": -90, "tilt_end_angle": 91},
            {"tilt_start_angle": True, "tilt_end_angle": 90},
            {"tilt_start_angle": -90, "tilt_end_angle": False},
            {"tilt_start_angle": -45.5, "tilt_end_angle": 90},
            {"open_tilt_position": -1},
            {"open_tilt_position": 101},
            {"open_tilt_position": True},
            {"open_tilt_position": 50.5},
            {"closed_tilt_positions": []},
            {"closed_tilt_positions": [50]},
            {"closed_tilt_positions": [0, 0]},
            {"closed_tilt_positions": [0, 50]},
            {"closed_tilt_positions": [True]},
            {"closed_tilt_positions": True},
            {"closed_tilt_positions": [50.5]},
            {"closed_tilt_positions": "bad"},
            {"closed_tilt_positions": [100]},
            {"tilt_start_angle": -90, "tilt_end_angle": 90, "open_tilt_position": 100},
        ],
    )
    def test_invalid_tilt_geometry_rejected(self, bad_cfg):
        with pytest.raises(Invalid):
            self._cover(**{CONF_SLAT_TILT: True, **bad_cfg})

    def test_unified_slat_pulse_budget_validation(self):
        # 90 deg: equality allowed (0.5 / 0.5), exceeding rejected (0.6 / 0.5, 2.1 / 2.0)
        assert "2-21" in self._cover(
            **{CONF_SLAT_TILT: True, CONF_SLAT_TIME: 0.5, "min_motor_pulse": 0.5}
        )
        with pytest.raises(Invalid, match="below min_motor_pulse"):
            self._cover(**{CONF_SLAT_TILT: True, CONF_SLAT_TIME: 0.5, "min_motor_pulse": 0.6})
        with pytest.raises(Invalid, match="below min_motor_pulse"):
            self._cover(strategy="venetian", slat_time=2.0, min_motor_pulse=2.1)

        # 180 deg: 0.8 / 0.4 accepted (0.4 >= 0.4), 0.6 / 0.4 rejected (0.3 < 0.4)
        assert "2-21" in self._cover(
            **{
                CONF_SLAT_TILT: True,
                CONF_SLAT_TIME: 0.8,
                "min_motor_pulse": 0.4,
                "tilt_start_angle": -90,
                "tilt_end_angle": 90,
            }
        )
        with pytest.raises(Invalid, match="below min_motor_pulse"):
            self._cover(
                **{
                    CONF_SLAT_TILT: True,
                    CONF_SLAT_TIME: 0.6,
                    "min_motor_pulse": 0.4,
                    "tilt_start_angle": -90,
                    "tilt_end_angle": 90,
                }
            )
        # Advanced + slat_tilt enforced too
        with pytest.raises(Invalid, match="below min_motor_pulse"):
            self._cover(
                **{
                    CONF_ADVANCED_SHUTTER: True,
                    CONF_SLAT_TILT: True,
                    CONF_SLAT_TIME: 0.6,
                    "min_motor_pulse": 0.4,
                    "tilt_start_angle": -90,
                    "tilt_end_angle": 90,
                }
            )
        # min_motor_pulse == 0.0 always accepted
        assert "2-21" in self._cover(
            **{
                CONF_SLAT_TILT: True,
                CONF_SLAT_TIME: 0.5,
                "min_motor_pulse": 0.0,
                "tilt_start_angle": -90,
                "tilt_end_angle": 90,
            }
        )
        # Non-slat_tilt cover keeps full 0..5 s range
        assert "2-21" in self._cover(min_motor_pulse=5.0)



