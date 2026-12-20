"""Validator for the MyHome configuration file."""
from __future__ import annotations

import math
import re
import typing
from collections.abc import Mapping

from homeassistant.components.alarm_control_panel import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as ALARM_CONTROL_PANEL,
)
from homeassistant.components.binary_sensor import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as BINARY_SENSOR,
)
from homeassistant.components.binary_sensor import (  # type: ignore[attr-defined, unused-ignore]
    BinarySensorDeviceClass,
)
from homeassistant.components.button import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as BUTTON,
)
from homeassistant.components.climate import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as CLIMATE,
)
from homeassistant.components.cover import (
    DOMAIN as COVER,
)
from homeassistant.components.cover import (
    CoverDeviceClass,
)
from homeassistant.components.light import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as LIGHT,
)
from homeassistant.components.lock import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as LOCK,
)
from homeassistant.components.media_player import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as MEDIA_PLAYER,
)
from homeassistant.components.sensor import (
    DOMAIN as SENSOR,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
)
from homeassistant.components.switch import (  # type: ignore[attr-defined, unused-ignore]
    DOMAIN as SWITCH,
)
from homeassistant.components.switch import (  # type: ignore[attr-defined, unused-ignore]
    SwitchDeviceClass,
)
from homeassistant.const import (
    CONF_ATTRIBUTE,
    CONF_CODE,
    CONF_ENTITY_ID,
    CONF_MAC,
    CONF_NAME,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import format_mac as ha_format_mac
from homeassistant.helpers.template import Template
from voluptuous import (
    All,
    Any,
    Boolean,
    Coerce,
    In,
    Invalid,
    Match,
    Optional,
    Range,
    Required,
    Schema,
)

from .const import (
    BUS_ROUTING,
    CALIBRATION_MAX_MOTOR_PULSE,
    CALIBRATION_MAX_RUN,
    CALIBRATION_MIN_MOTOR_PULSE,
    CALIBRATION_MIN_RUN,
    CONF_ACCESS,
    CONF_ADVANCED_SHUTTER,
    CONF_ALLOWED_USERS,
    CONF_APPROVAL_TIMEOUT,
    CONF_APPROVERS,
    CONF_BIDIRECTIONAL,
    CONF_BRIGHTNESS_STEP_PCT,
    CONF_BUS_INTERFACE,
    CONF_CAMERA,
    CONF_CENTRAL,
    CONF_CLOSE_BLOCK_ENTITY,
    CONF_CLOSED_TILT_POSITIONS,
    CONF_COLOR_TEMP,
    CONF_COOLDOWN,
    CONF_COOLING_SUPPORT,
    CONF_DEFAULT,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_MODEL,
    CONF_DIMENSION,
    CONF_DIMMABLE,
    CONF_ENTITIES,
    CONF_ENTITY_NAME,
    CONF_EXPLICIT_KINEMATICS,
    CONF_EXPLICIT_TRAVEL_TIME,
    CONF_EXPOSE,
    CONF_FAN_SUPPORT,
    CONF_HEATING_SUPPORT,
    CONF_HS,
    CONF_HUMIDITY_SUPPORT,
    CONF_ICON,
    CONF_ICON_ON,
    CONF_INVERTED,
    CONF_LOCK_FEATURES,
    CONF_MANUFACTURER,
    CONF_MEMBERS,
    CONF_MIN_CYCLE_TIME,
    CONF_MIN_DELTA,
    CONF_MIN_MOTOR_PULSE,
    CONF_MIN_POSITION_DELTA,
    CONF_ON_STATES,
    CONF_OPEN_TILT_POSITION,
    CONF_OUTPUT_AREA,
    CONF_PERIODIC_SEND,
    CONF_PIN_CODE,
    CONF_PLATFORMS,
    CONF_PREWARN_LIGHT,
    CONF_PREWARN_SECONDS,
    CONF_PULSE_DURATION,
    CONF_REMOTE_CLOSE,
    CONF_RESPOND_TO_READ,
    CONF_RGB,
    CONF_SAFETY_CHECK_DAYS,
    CONF_SAFETY_DEVICES_VERIFIED,
    CONF_SLAT_TILT,
    CONF_SLAT_TIME,
    CONF_STANDALONE,
    CONF_STATE_SENSOR,
    CONF_STEP_DOWN_ACTION,
    CONF_STEP_UP_ACTION,
    CONF_STOP_BEFORE_MOVE,
    CONF_STRATEGY,
    CONF_TILT_END_ANGLE,
    CONF_TILT_START_ANGLE,
    CONF_TIMEOUT,
    CONF_TRAVEL_TIME,
    CONF_TURN_OFF_ACTION,
    CONF_TURN_OFF_COMMAND,
    CONF_TURN_ON_ACTION,
    CONF_TURN_ON_COMMAND,
    CONF_TYPE,
    CONF_VALUE_TEMPLATE,
    CONF_WATCHDOG_MARGIN,
    CONF_WHERE,
    CONF_WHO,
    CONF_ZONE,
    COVER_STRATEGIES,
    DEFAULT_MIN_MOTOR_PULSE,
    DEFAULT_SLAT_TIME,
    EXPLICIT_COVER_KINEMATICS_KEYS,
    LOGGER,
    MAX_MIN_POSITION_DELTA,
    MAX_MOTION_TIMEOUT,
    MAX_SLAT_TIME,
    MIN_MOTION_TIMEOUT,
    MIN_SLAT_TIME,
    TYPE_IMPULSE_RELAY,
)
from .cover_motion import (
    DEFAULT_TILT_GEOMETRY,
    resolve_tilt_geometry,
    validate_slat_pulse_budget,
)
from .load_control import normalize_load_control_where
from .motion_sensor import _normalize_bus_interface, parse_motion_sensor_where
from .where_grammar import (
    ZIGBEE_BROADCAST_WHERE_RE,
    canonical_central_zone,
    canonical_point_spelling,
    canonical_thermo_zone,
    diagnose_apl_where,
    is_four_zone_central_where,
    is_zigbee_where,
    normalize_expose_where,
    parse_thermo_actuator_where,
    parse_who22_zone_where,
    parse_zigbee_group_where,
    parse_zigbee_where,
    split_zone_routing,
    validate_thermo_trigger_command,
    zone_number,
)


def format_mac(address: object) -> str:
    if isinstance(address, str):
        mac = "".join(address.split())
        for sep in (":", "-", "."):
            if sep in mac:
                parts = mac.split(sep)
                if len(parts) in (6, 8) and all(1 <= len(p) <= 2 for p in parts):
                    mac = "".join(p.zfill(2) for p in parts)
                break
        mac = re.sub("[.:-]", "", mac).upper()
    else:
        mac = ""
    if len(mac) not in (12, 16) or not mac.isalnum() or re.search("[G-Z]", mac) is not None:
        return None  # type: ignore
    if len(mac) == 16:
        return ":".join(mac[i : i + 2].lower() for i in range(0, 16, 2))
    return ha_format_mac(mac)


class MacAddress(object):
    def __init__(self, msg=None):  # type: ignore
        self.msg = msg

    def __call__(self, v):  # type: ignore
        v = format_mac(v)
        if v is None:
            raise Invalid("Invalid MAC address")
        return format_mac(v)

    def __repr__(self):  # type: ignore
        return "MacAddress(%s, msg=%r)" % ("String", self.msg)


class General(object):
    def __init__(self, msg: str | None = None, allow_zigbee: bool = True) -> None:
        self.msg = msg
        self.allow_zigbee = allow_zigbee

    def __call__(self, v):  # type: ignore
        if isinstance(v, str) and (
            v == "0"
            or (self.allow_zigbee and ZIGBEE_BROADCAST_WHERE_RE.fullmatch(v) is not None)
        ):
            return v
        raise Invalid(f"Invalid General WHERE {v}, it must be 0.")

    def __repr__(self):  # type: ignore
        return "Where(%s, msg=%r)" % ("String", self.msg)


class Area(object):
    def __init__(self, msg=None):  # type: ignore
        self.msg = msg

    def __call__(self, v):  # type: ignore
        if isinstance(v, str) and v in ["00", "1", "2", "3", "4", "5", "6", "7", "8", "9", "100"]:
            return v
        else:
            raise Invalid(f"Invalid Area WHERE {v}, it must be a string in [00, 1-9, 100].")

    def __repr__(self):  # type: ignore
        return "Where(%s, msg=%r)" % ("String", self.msg)


class Group(object):
    def __init__(self, msg: str | None = None, allow_zigbee: bool = True) -> None:
        self.msg = msg
        self.allow_zigbee = allow_zigbee

    def __call__(self, v):  # type: ignore
        if isinstance(v, str):
            if self.allow_zigbee and (
                zb_grp := parse_zigbee_group_where(v, address_family="zigbee")
            ) is not None:
                return f"#{zb_grp}#9"
            if v.startswith("#") and v[1:].isascii() and v[1:].isdigit() and 1 <= int(v[1:]) <= 255:
                return f"#{int(v[1:])}"
        raise Invalid(f"Invalid Group WHERE {v}, it must be a string like '#[1-255]'.")

    def __repr__(self):  # type: ignore
        return "Where(%s, msg=%r)" % ("String", self.msg)


# 4-digit spellings already warned about, so each rewritten address is logged once.
_warned_point_rewrites: set[str] = set()


def canonical_point_where(where: str) -> str:
    """The spelling of a point address that the gateways accept and report (#147).

    An area-0 point with PL 1..9 has a 2-digit form: ``0004`` is ``04``. Only the MH202
    accepts the 4-digit spelling of such a point (``*#1*0001##`` is refused everywhere
    else) and every gateway reports it in two digits, so a light configured as ``0004``
    never sees its own status. Any other 4-digit input (``0015``, ``0109``, ``0209``,
    ``1015``) is left as typed, as OWNd does (OWNd#123), and so is anything that is not
    a 4-digit point; the ``0809`` of #135 (area 8, PL 9) is one of those, so #135 stays
    open. A rewrite is logged once per address: this is the myhome.yaml path, and the
    user can fix the spelling there.
    """
    canonical = canonical_point_spelling(where)
    if canonical != where and where not in _warned_point_rewrites:
        _warned_point_rewrites.add(where)
        LOGGER.warning(
            "WHERE '%s' is the 4-digit spelling of the point A=%s PL=%s; using '%s', the form the "
            "gateways accept and report. Write '%s' in myhome.yaml to silence this warning.",
            where, where[1], where[3], canonical, canonical,
        )
    return canonical


class PointToPoint:
    def __init__(
        self,
        msg: str | None = None,
        canonical: bool = True,
        allow_zigbee: bool = True,
    ) -> None:
        self.msg = msg
        self.canonical = canonical
        self.allow_zigbee = allow_zigbee

    def __call__(self, v: typing.Any) -> typing.Any:
        if isinstance(v, str):
            if self.allow_zigbee and (
                zb := parse_zigbee_where(v, address_family="zigbee")
            ) is not None:
                return f"{zb[0]}{zb[1]}#9"
            if v.isascii() and v.isdigit():
                _length = len(v)
                if _length == 2 or _length == 4:
                    _a = v[0 : _length // 2]
                    _pl = v[_length // 2 :]
                    if int(_a) >= 0 and int(_a) <= 10 and int(_pl) >= 0 and int(_pl) <= 15:
                        return canonical_point_where(f"{_a}{_pl}") if self.canonical else f"{_a}{_pl}"
                    raise Invalid(f"Invalid WHERE {v}, A must be [0-10] and PL must be [0-15].")
                raise Invalid(f"Invalid WHERE {v} length, it must be a string of 2 or 4 digits.")
        raise Invalid(f"Invalid WHERE {v}, it must be a string of 2 or 4 digits.")

    def __repr__(self):  # type: ignore
        return "Where(%s, msg=%r)" % ("String", self.msg)


class SpecialWhere(object):
    def __init__(self, msg=None):  # type: ignore
        self.msg = msg

    def __call__(self, v):  # type: ignore
        if isinstance(v, str) and v.isascii() and v.isdigit():
            return v
        else:
            raise Invalid(f"Invalid WHERE {v}, it must be a string of digits.")

    def __repr__(self):  # type: ignore
        return "Where(%s, msg=%r)" % ("String", self.msg)


class BusInterface(object):
    def __init__(self, msg=None):  # type: ignore
        self.msg = msg

    def __call__(self, v):  # type: ignore
        if v is None:
            return v
        # ``interface: 3`` and an unquoted ``interface: 03`` both reach here as "3"
        if isinstance(v, str) and v.isascii() and v.isdigit() and 1 <= len(v) <= 2:
            if int(v) > 15:
                raise Invalid(f"Invalid Bus Interface number {v}, it must be between 00 and 15.")
            return v.zfill(2)
        raise Invalid(f"Invalid Bus Interface number {v}, it must be a string of 2 digits.")

    def __repr__(self):  # type: ignore
        return "BusInterface(%s, msg=%r)" % ("String", self.msg)


def _is_eui64_mac(mac: object) -> bool:
    """Return True when ``mac`` normalizes to an 8-octet IEEE EUI-64."""
    formatted = format_mac(mac)
    return isinstance(formatted, str) and formatted.count(":") == 7


def _reject_zigbee_wheres_on_scs_gateway(
    gateway_mac: str,
    platforms: Mapping[str, Mapping[str, Mapping[str, typing.Any]]],
) -> None:
    """Reject OpenZigBee ``#9`` WHEREs / members inside non-EUI-64 wired SCS gateway blocks."""
    for platform_devices in platforms.values():
        for dev_cfg in platform_devices.values():
            if str(dev_cfg.get(CONF_WHO, "")) not in ("1", "2", "5", "13"):
                continue
            where_val = dev_cfg.get(CONF_WHERE)
            if isinstance(where_val, str) and is_zigbee_where(
                where_val, address_family="zigbee"
            ):
                raise Invalid(
                    f"OpenZigBee '#9' WHERE '{where_val}' is only valid under an "
                    f"8-octet EUI-64 ZigBee gateway (got '{gateway_mac}')."
                )
            members_val = dev_cfg.get(CONF_MEMBERS)
            if isinstance(members_val, list):
                for member in members_val:
                    if isinstance(member, str) and is_zigbee_where(
                        member, address_family="zigbee"
                    ):
                        raise Invalid(
                            f"OpenZigBee '#9' member WHERE '{member}' is only valid under an "
                            f"8-octet EUI-64 ZigBee gateway (got '{gateway_mac}')."
                        )


class MyHomeConfigSchema(Schema):
    def __call__(self, data):  # type: ignore
        data = super().__call__(data)  # type: ignore
        _rekeyed_data = {}  # type: ignore
        for gateway in data:
            gateway_mac = data[gateway].get(CONF_MAC) or format_mac(gateway) or gateway
            _rekeyed_data[gateway_mac] = {}
            _rekeyed_data[gateway_mac][CONF_PLATFORMS] = {}
            for platform in data[gateway]:
                if platform == CONF_EXPOSE:
                    _rekeyed_data[gateway_mac][CONF_EXPOSE] = data[gateway][CONF_EXPOSE]
                elif platform != CONF_MAC:
                    _rekeyed_data[gateway_mac][CONF_PLATFORMS][platform] = data[gateway][platform]

            if not _is_eui64_mac(gateway_mac):
                _reject_zigbee_wheres_on_scs_gateway(
                    str(gateway_mac), _rekeyed_data[gateway_mac][CONF_PLATFORMS]
                )

            if (
                (LIGHT in _rekeyed_data[gateway_mac][CONF_PLATFORMS])
                or (SWITCH in _rekeyed_data[gateway_mac][CONF_PLATFORMS])
                or (COVER in _rekeyed_data[gateway_mac][CONF_PLATFORMS])
            ):
                _rekeyed_data[gateway_mac][CONF_PLATFORMS][BUTTON] = {}
                if LIGHT in _rekeyed_data[gateway_mac][CONF_PLATFORMS]:
                    for key, value in _rekeyed_data[gateway_mac][CONF_PLATFORMS][LIGHT].items():
                        if not value[CONF_WHERE].startswith("#"):
                            _rekeyed_data[gateway_mac][CONF_PLATFORMS][BUTTON][key] = value
                if SWITCH in _rekeyed_data[gateway_mac][CONF_PLATFORMS]:
                    for key, value in _rekeyed_data[gateway_mac][CONF_PLATFORMS][SWITCH].items():
                        if str(value.get(CONF_WHO, "1")) == "1" and not value[CONF_WHERE].startswith("#"):
                            _rekeyed_data[gateway_mac][CONF_PLATFORMS][BUTTON][key] = value
                if COVER in _rekeyed_data[gateway_mac][CONF_PLATFORMS]:
                    for key, value in _rekeyed_data[gateway_mac][CONF_PLATFORMS][COVER].items():
                        if not value[CONF_WHERE].startswith("#"):
                            _rekeyed_data[gateway_mac][CONF_PLATFORMS][BUTTON][key] = value

        return _rekeyed_data


class MyHomeDeviceSchema(Schema):
    def __call__(self, data):  # type: ignore
        explicit_kinematics = {
            str(device)
            for device, raw in (data.items() if isinstance(data, Mapping) else ())
            if isinstance(raw, Mapping)
            and any(key in raw for key in EXPLICIT_COVER_KINEMATICS_KEYS)
        }
        explicit_travel_time = {
            str(device)
            for device, raw in (data.items() if isinstance(data, Mapping) else ())
            if isinstance(raw, Mapping) and CONF_TRAVEL_TIME in raw
        }
        data = super().__call__(data)  # type: ignore
        _rekeyed_data = {}
        # A 4-zone central unit (``central: true``, ``zone: "1"`` -> ``#0#1``) also answers to
        # its bare zone number. Where the file has a zone with that number too, the number
        # is the zone's whatever the order of the two entries: filed last, without replacing.
        _central_aliases: list[tuple[str, typing.Any]] = []
        # The number of a zone written ``#1`` or ``01`` (``1``, ``zone_1``, ``4-1``): the zone's,
        # ahead of a central unit's alias, behind an entry that is written with that number.
        _zone_numbers: list[tuple[str, str, typing.Any]] = []

        for device in data:
            data[device][CONF_EXPLICIT_KINEMATICS] = str(device) in explicit_kinematics
            data[device][CONF_EXPLICIT_TRAVEL_TIME] = str(device) in explicit_travel_time
            data[device][CONF_ENTITIES] = {}
            interface = data[device].get(CONF_BUS_INTERFACE)
            routing = f"{BUS_ROUTING}{interface}" if interface is not None else ""
            if CONF_WHERE in data[device]:
                _rekeyed_data[f"{data[device][CONF_WHO]}-{data[device][CONF_WHERE]}{routing}"] = data[device]
            elif CONF_ZONE in data[device]:
                raw_base, raw_routing = split_zone_routing(str(data[device][CONF_ZONE]), routing)
                zone = str(data[device][CONF_ZONE])
                if (
                    data[device][CONF_CENTRAL]
                    or is_four_zone_central_where(zone)
                    or raw_base in ("0", "#0")
                ):
                    # Infer the central unit for 0 and #0, never for a broadcast 00
                    # or hand-typed #0#0. Explicit central entries also accept #0#0.
                    # Keep an inline interface behind the canonical address.
                    zone = canonical_central_zone(zone)
                    data[device][CONF_CENTRAL] = True
                base_zone, eff_routing = split_zone_routing(zone, routing)
                full_zone = f"{base_zone}{eff_routing}"
                _new_key = (
                    f"{data[device][CONF_WHO]}-{full_zone}"
                    if base_zone == "#0"
                    else f"{data[device][CONF_WHO]}-{raw_base}{raw_routing}"
                )
                data[device][CONF_ZONE] = base_zone if routing else full_zone
                data[device][CONF_NAME] = (
                    data[device][CONF_NAME] if CONF_NAME in data[device] else "Central unit" if data[device][CONF_ZONE].startswith("#0") else f"Zone {data[device][CONF_ZONE]}"
                )
                _rekeyed_data[str(device)] = data[device]
                clean_zone = base_zone.removeprefix("#0#") if base_zone.startswith("#0#") else zone_number(base_zone)
                _rekeyed_data[full_zone] = data[device]
                _zone_aliases = [_new_key, f"{clean_zone}{eff_routing}"]
                if not eff_routing:
                    _zone_aliases.append(f"zone_{clean_zone}")
                if base_zone.startswith("#0#"):
                    _central_aliases.extend((alias, data[device]) for alias in _zone_aliases)
                else:
                    _rekeyed_data.update(dict.fromkeys(_zone_aliases, data[device]))
                    # ``1``, ``01`` and ``#1`` are zone 1; ``001`` is all the probes of zone 1, another address.
                    if (
                        (digits := base_zone.removeprefix("#")).isdigit()
                        and len(digits) <= 2
                        and (canon := canonical_thermo_zone(base_zone)) is not None
                    ):
                        _bare = f"{canon}{eff_routing}"
                        _numbers = [_bare, f"{data[device][CONF_WHO]}-{_bare}"]
                        if not eff_routing:
                            _numbers.append(f"zone_{canon}")
                        _zone_numbers.extend((alias, _bare, data[device]) for alias in _numbers if alias not in _zone_aliases)
            if CONF_DEVICE_MODEL not in data[device]:
                data[device][CONF_DEVICE_MODEL] = None
            if CONF_ICON not in data[device]:
                data[device][CONF_ICON] = None
            if CONF_ICON_ON not in data[device]:
                data[device][CONF_ICON_ON] = None
            if CONF_ENTITY_NAME not in data[device]:
                data[device][CONF_ENTITY_NAME] = None
            if "advanced_shutter" in data[device] and data[device]["advanced_shutter"]:
                data[device][CONF_ADVANCED_SHUTTER] = True
            if "device_class" in data[device] and CONF_DEVICE_CLASS not in data[device]:
                data[device][CONF_DEVICE_CLASS] = data[device]["device_class"]
            if CONF_DEVICE_CLASS not in data[device]:
                data[device][CONF_DEVICE_CLASS] = SwitchDeviceClass.SWITCH

        for alias, _bare, entry in _zone_numbers:
            # ``4-1`` and ``zone_1`` are whose ``1`` is: one zone under all three.
            _rekeyed_data.setdefault(alias, _rekeyed_data.get(_bare, entry))
        for alias, central in _central_aliases:
            _rekeyed_data.setdefault(alias, central)
        return _rekeyed_data


class MyHomeSensorSchema(Schema):
    def __call__(self, data):  # type: ignore
        data = super().__call__(data)  # type: ignore
        _rekeyed_data = {}

        for device in data:
            data[device][CONF_ENTITIES] = {}
            if CONF_DEVICE_CLASS in data[device]:
                if data[device][CONF_DEVICE_CLASS] in [
                    SensorDeviceClass.POWER,
                    SensorDeviceClass.ENERGY,
                ]:
                    if CONF_WHO not in data[device]:
                        data[device][CONF_WHO] = "18"
                    elif data[device][CONF_WHO] != "18":
                        raise Invalid("invalid sensor class for selected who")
                    data[device][CONF_ENTITIES][f"daily-{SensorDeviceClass.ENERGY}"] = {}
                    data[device][CONF_ENTITIES][f"monthly-{SensorDeviceClass.ENERGY}"] = {}
                    data[device][CONF_ENTITIES][f"total-{SensorDeviceClass.ENERGY}"] = {}
                    if data[device][CONF_DEVICE_CLASS] in [SensorDeviceClass.POWER]:
                        data[device][CONF_ENTITIES][f"{SensorDeviceClass.POWER}"] = {}
                elif data[device][CONF_DEVICE_CLASS] in [SensorDeviceClass.TEMPERATURE]:
                    if CONF_WHO not in data[device]:
                        data[device][CONF_WHO] = "4"
                    elif data[device][CONF_WHO] != "4":
                        raise Invalid("invalid sensor class for selected who")
                elif data[device][CONF_DEVICE_CLASS] in [SensorDeviceClass.ILLUMINANCE]:
                    if CONF_WHO not in data[device]:
                        data[device][CONF_WHO] = "1"
                    elif data[device][CONF_WHO] != "1":
                        raise Invalid("invalid sensor class for selected who")
            if CONF_WHERE in data[device]:
                _canonical_who1_point(data[device])  # the WHO default above is in by now
                interface = data[device].get(CONF_BUS_INTERFACE)
                routing = f"{BUS_ROUTING}{interface}" if interface is not None else ""
                _rekeyed_data[f"{data[device][CONF_WHO]}-{data[device][CONF_WHERE]}{routing}"] = data[device]
            if CONF_DEVICE_MODEL not in data[device]:
                data[device][CONF_DEVICE_MODEL] = None

        return _rekeyed_data


def _device_metadata(value: object) -> str | None:
    """Preserve nulls for the platform defaults, including YAML's literal None."""
    return None if value in (None, "None") else str(value)


_manufacturer = All(Any(None, str), _device_metadata)


light_schema = MyHomeDeviceSchema(
    {
        Required(str): {
            Optional(CONF_WHO, default="1"): All(Coerce(str), In(["1"])),
            Required(CONF_WHERE): All(
                Coerce(str),
                Any(
                    General(allow_zigbee=False),
                    Area(),  # type: ignore[no-untyped-call]
                    Group(),
                    PointToPoint(),
                    msg="Invalid <WHERE>, expecting a valid General, Area, Group or Point-to-Point <WHERE>",
                ),
            ),
            Optional(CONF_BUS_INTERFACE): All(Coerce(str), BusInterface()),  # type: ignore
            Required(CONF_NAME): str,
            Optional(CONF_ENTITY_NAME): str,
            Optional(CONF_ICON): str,
            Optional(CONF_ICON_ON): str,
            Optional(CONF_DIMMABLE, default=False): Boolean(),
            # DALI DT8 capabilities (issue #273 / #288).  Without lock_features
            # these are only the starting point: the light still learns
            # dimming, tunable white and HSV colour from the bus.  With
            # lock_features the three flags are the whole truth.
            Optional(CONF_COLOR_TEMP): Boolean(),
            Optional(CONF_RGB): Boolean(),
            Optional(CONF_HS): Boolean(),
            Optional(CONF_LOCK_FEATURES): Boolean(),
            Optional(CONF_MANUFACTURER, default="BTicino S.p.A."): _manufacturer,  # frenck-ignore: FRENCK-STY-01 - preserves pre-existing YAML default
            Optional(CONF_DEVICE_MODEL): _device_metadata,
            Optional(CONF_MEMBERS): [All(Coerce(str), PointToPoint())],
        }
    }
)

def _validate_light_members(data: dict[str, typing.Any]) -> dict[str, typing.Any]:
    for device, cfg in data.items():
        if CONF_MEMBERS in cfg:
            where = cfg.get(CONF_WHERE)
            if not where or not str(where).startswith("#"):
                raise Invalid("Members can only be defined on a group light (where must start with #)")
    return data

light_schema = All(light_schema, _validate_light_members)  # type: ignore[assignment]


_WHO1_WHERE_VALIDATOR = Any(
    General(),
    Area(),  # type: ignore[no-untyped-call]
    Group(),
    PointToPoint(),
    msg="Invalid <WHERE>, expecting a valid General, Area, Group or Point-to-Point <WHERE>",
)


def _validate_switch_entry(entry: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Validate WHO=1 lighting relays vs WHO=4 probe-less thermo actuator switches."""
    who = str(entry.get(CONF_WHO, "1"))
    entry[CONF_WHO] = who
    if who == "1":
        if CONF_TURN_ON_COMMAND in entry or CONF_TURN_OFF_COMMAND in entry:
            raise Invalid(
                "turn_on_command and turn_off_command are only supported on WHO=4 thermo switches"
            )
        entry[CONF_WHERE] = _WHO1_WHERE_VALIDATOR(str(entry[CONF_WHERE]))
        return entry

    try:
        norm_where, zone, _act, norm_if = parse_thermo_actuator_where(
            entry[CONF_WHERE], entry.get(CONF_BUS_INTERFACE)
        )
    except ValueError as err:
        raise Invalid(str(err)) from err
    entry[CONF_WHERE] = norm_where
    if norm_if is not None:
        entry[CONF_BUS_INTERFACE] = norm_if

    on_cmd = entry.get(CONF_TURN_ON_COMMAND)
    off_cmd = entry.get(CONF_TURN_OFF_COMMAND)
    if bool(on_cmd) != bool(off_cmd):
        raise Invalid(
            "turn_on_command and turn_off_command must both be provided together"
        )
    if zone == "0" and not (on_cmd and off_cmd):
        raise Invalid(
            "WHO=4 zone-0 circulation pumps (0#1..0#9) under 'switch:' require paired "
            "'turn_on_command' and 'turn_off_command'; use 'binary_sensor:' for read-only pump monitoring"
        )
    if on_cmd is not None and off_cmd is not None:
        try:
            entry[CONF_TURN_ON_COMMAND] = validate_thermo_trigger_command(on_cmd)
            entry[CONF_TURN_OFF_COMMAND] = validate_thermo_trigger_command(off_cmd)
        except ValueError as err:
            raise Invalid(str(err)) from err
    return entry


switch_schema = MyHomeDeviceSchema(
    {
        Required(str): All(
            {
                Optional(CONF_WHO, default="1"): All(Coerce(str), In(["1", "4"])),
                Required(CONF_WHERE): Coerce(str),
                Optional(CONF_BUS_INTERFACE): All(Coerce(str), BusInterface()),  # type: ignore
                Required(CONF_NAME): str,
                Optional(CONF_ENTITY_NAME): str,
                Optional(CONF_ICON): str,
                Optional(CONF_ICON_ON): str,
                Optional(CONF_TURN_ON_COMMAND): str,
                Optional(CONF_TURN_OFF_COMMAND): str,
                Optional(CONF_DEVICE_CLASS): In(
                    [
                        SwitchDeviceClass.OUTLET,
                        SwitchDeviceClass.SWITCH,
                    ]
                ),
                Optional("device_class"): In(
                    [
                        SwitchDeviceClass.OUTLET,
                        SwitchDeviceClass.SWITCH,
                    ]
                ),
                Optional(CONF_MANUFACTURER, default="BTicino S.p.A."): _manufacturer,  # frenck-ignore: FRENCK-STY-01 - preserves pre-existing YAML default
                Optional(CONF_DEVICE_MODEL): _device_metadata,
            },
            _validate_switch_entry,
        )
    }
)

def _validate_access(access: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Cross-field rules of an impulse cover's access policy."""
    allowed = set(access[CONF_ALLOWED_USERS])
    approvers = access[CONF_APPROVERS]
    missing = sorted(allowed - set(approvers))
    if missing:
        raise Invalid(f"every allowed user needs an approver (notify service); missing for {missing}")
    extra = sorted(set(approvers) - allowed)
    if extra:
        raise Invalid(f"approvers lists users that are not in allowed_users: {extra}")
    for user, service in approvers.items():
        if not service.startswith("notify.") or service == "notify.":
            raise Invalid(f"approver of {user} must be a notify service such as notify.mobile_app_phone")
    if access[CONF_REMOTE_CLOSE] == "with_camera" and CONF_CAMERA not in access:
        raise Invalid("remote_close: with_camera needs a camera entity")
    return access


access_schema = All(
    Schema(
        {
            Optional(CONF_ALLOWED_USERS, default=[]): [Coerce(str)],
            Optional(CONF_APPROVERS, default={}): {Coerce(str): Coerce(str)},
            Optional(CONF_REMOTE_CLOSE, default="never"): In(["never", "at_home", "with_camera"]),
            Optional(CONF_SAFETY_DEVICES_VERIFIED): cv.date,
            Optional(CONF_SAFETY_CHECK_DAYS, default=31): All(Coerce(int), Range(min=1, max=366)),
            Optional(CONF_CAMERA): cv.entity_id,
            Optional(CONF_PREWARN_LIGHT): cv.entity_id,
            Optional(CONF_PREWARN_SECONDS, default=5): All(Coerce(float), Range(min=3, max=30)),
            Optional(CONF_CLOSE_BLOCK_ENTITY): cv.entity_id,
            Optional(CONF_WATCHDOG_MARGIN, default=10): All(Coerce(float), Range(min=1, max=120)),
            Optional(CONF_APPROVAL_TIMEOUT, default=60): All(Coerce(float), Range(min=15, max=300)),
        }
    ),
    _validate_access,
)


def _non_bool_int(v: typing.Any) -> int:
    """Coerce ``v`` to an int, rejecting booleans, non-ASCII strings, non-finite floats, and fractional floats."""
    if (
        isinstance(v, bool)
        or (isinstance(v, str) and not v.isascii())
        or (isinstance(v, float) and (not math.isfinite(v) or not v.is_integer()))
    ):
        raise Invalid(f"expected an integer, got {v!r}")
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError) as err:
        raise Invalid(f"expected an integer, got {v!r}") from err


_TILT_GEOMETRY_KEYS: tuple[str, ...] = (
    CONF_OPEN_TILT_POSITION,
    CONF_CLOSED_TILT_POSITIONS,
    CONF_TILT_START_ANGLE,
    CONF_TILT_END_ANGLE,
)


def _coerce_closed_tilt_positions(v: typing.Any) -> list[int]:
    """Accept a scalar closed tilt position (0 or 100) or a list of integer positions."""
    if isinstance(v, (list, tuple)):
        return [_non_bool_int(item) for item in v]
    return [_non_bool_int(v)]


cover_schema = MyHomeDeviceSchema(
    {
        Required(str): {
            Optional(CONF_WHO, default="2"): All(Coerce(str), In(["1", "2"])),
            Required(CONF_WHERE): All(
                Coerce(str), Any(General(), Area(), Group(), PointToPoint(), msg="Invalid <WHERE>, expecting a valid General, Area, Group or Point-to-Point <WHERE>")  # type: ignore
            ),
            Optional(CONF_BUS_INTERFACE): All(Coerce(str), BusInterface()),  # type: ignore
            Required(CONF_NAME): str,
            Optional(CONF_ENTITY_NAME): str,
            Optional(CONF_DEVICE_CLASS): In(
                [
                    CoverDeviceClass.AWNING,
                    CoverDeviceClass.BLIND,
                    CoverDeviceClass.CURTAIN,
                    CoverDeviceClass.DAMPER,
                    CoverDeviceClass.DOOR,
                    CoverDeviceClass.GARAGE,
                    CoverDeviceClass.GATE,
                    CoverDeviceClass.SHADE,
                    CoverDeviceClass.SHUTTER,
                    CoverDeviceClass.WINDOW,
                ]
            ),
            Optional("device_class"): In(
                [
                    CoverDeviceClass.AWNING,
                    CoverDeviceClass.BLIND,
                    CoverDeviceClass.CURTAIN,
                    CoverDeviceClass.DAMPER,
                    CoverDeviceClass.DOOR,
                    CoverDeviceClass.GARAGE,
                    CoverDeviceClass.GATE,
                    CoverDeviceClass.SHADE,
                    CoverDeviceClass.SHUTTER,
                    CoverDeviceClass.WINDOW,
                ]
            ),
            Optional(CONF_TYPE): In([TYPE_IMPULSE_RELAY, "shutter", "standard"]),
            Optional(CONF_PIN_CODE): All(Coerce(str), Match(r"^\d+$", msg="PIN code must contain only digits")),
            Optional(CONF_STATE_SENSOR): cv.entity_id,
            Optional(CONF_PULSE_DURATION, default=0.5): All(Coerce(float), Range(min=0.2, max=2.0)),
            Optional(CONF_MIN_CYCLE_TIME, default=5.0): All(Coerce(float), Range(min=1.0, max=120.0)),
            Optional(CONF_ACCESS): access_schema,
            Optional(CONF_ADVANCED_SHUTTER, default=False): Boolean(),
            Optional("advanced_shutter"): Boolean(),
            Optional(CONF_STRATEGY): In(list(COVER_STRATEGIES)),
            Optional(CONF_SLAT_TILT, default=False): Boolean(),
            Optional(CONF_SLAT_TIME): All(
                Coerce(float), Range(min=MIN_SLAT_TIME, max=MAX_SLAT_TIME)
            ),
            Optional(CONF_OPEN_TILT_POSITION): All(_non_bool_int, Range(min=0, max=100)),
            Optional(CONF_CLOSED_TILT_POSITIONS): _coerce_closed_tilt_positions,
            Optional(CONF_TILT_START_ANGLE): All(_non_bool_int, Range(min=-90, max=90)),
            Optional(CONF_TILT_END_ANGLE): All(_non_bool_int, Range(min=-90, max=90)),
            Optional(CONF_TRAVEL_TIME, default=25): All(
                Coerce(int),
                Any(0, Range(min=int(CALIBRATION_MIN_RUN), max=int(CALIBRATION_MAX_RUN))),
            ),
            Optional(CONF_MIN_MOTOR_PULSE, default=DEFAULT_MIN_MOTOR_PULSE): All(
                Coerce(float), Range(min=CALIBRATION_MIN_MOTOR_PULSE, max=CALIBRATION_MAX_MOTOR_PULSE)
            ),
            Optional(CONF_MIN_POSITION_DELTA): All(Coerce(int), Range(min=1, max=MAX_MIN_POSITION_DELTA)),
            Optional(CONF_STOP_BEFORE_MOVE): Boolean(),
            Optional(CONF_MANUFACTURER, default="BTicino S.p.A."): _manufacturer,  # frenck-ignore: FRENCK-STY-01 - preserves pre-existing YAML default
            Optional(CONF_DEVICE_MODEL): _device_metadata,
            Optional(CONF_MEMBERS): [All(Coerce(str), PointToPoint())],
        }
    }
)


def _validate_cover_members(data: dict[str, typing.Any]) -> dict[str, typing.Any]:
    # A general or area cover's members follow from the addresses (issue #433);
    # a group's membership is programmed in the actuators, never seen on the bus.
    for device, cfg in data.items():
        if CONF_MEMBERS in cfg:
            where = cfg.get(CONF_WHERE)
            if not where or not str(where).startswith("#"):
                raise Invalid("Members can only be defined on a group cover (where must start with #)")
        strategy = cfg.get(CONF_STRATEGY)
        advanced = bool(cfg.get(CONF_ADVANCED_SHUTTER) or cfg.get("advanced_shutter"))
        if strategy not in (None, "native") and advanced:
            raise Invalid(f"strategy: {strategy} cannot be combined with advanced (use strategy: native)")
        if strategy == "timed" and cfg.get(CONF_SLAT_TILT):
            raise Invalid("strategy: timed cannot be combined with slat_tilt (use strategy: venetian)")
        if strategy == "timed" and cfg.get(CONF_TRAVEL_TIME) == 0:
            raise Invalid("strategy: timed requires a positive travel_time")
        if strategy == "venetian":
            cfg[CONF_SLAT_TILT] = True
        elif strategy == "native":
            cfg[CONF_ADVANCED_SHUTTER] = True
        elif strategy == "simple" and cfg.get(CONF_SLAT_TILT):
            raise Invalid("strategy: simple cannot be combined with slat_tilt")
        if cfg.get(CONF_SLAT_TILT) and cfg.get(CONF_TRAVEL_TIME) == 0 and not cfg.get(CONF_ADVANCED_SHUTTER):
            raise Invalid("slat_tilt requires a positive travel_time or advanced_shutter")
        if CONF_SLAT_TIME in cfg and not cfg.get(CONF_SLAT_TILT):
            raise Invalid("slat_time can only be defined on a cover with slat_tilt enabled")
        is_impulse = str(cfg.get(CONF_WHO, "2")) == "1"
        has_tilt_geometry = any(key in cfg for key in _TILT_GEOMETRY_KEYS)
        tilt_geom = DEFAULT_TILT_GEOMETRY
        if has_tilt_geometry and not is_impulse:
            if not cfg.get(CONF_SLAT_TILT):
                raise Invalid(
                    "tilt geometry options (open_tilt_position, closed_tilt_positions, "
                    "tilt_start_angle, tilt_end_angle) can only be defined on a cover "
                    "with slat_tilt enabled"
                )
            try:
                tilt_geom = resolve_tilt_geometry(
                    open_tilt_position=cfg.get(CONF_OPEN_TILT_POSITION),
                    closed_tilt_positions=cfg.get(CONF_CLOSED_TILT_POSITIONS),
                    tilt_start_angle=cfg.get(CONF_TILT_START_ANGLE),
                    tilt_end_angle=cfg.get(CONF_TILT_END_ANGLE),
                )
            except ValueError as err:
                raise Invalid(f"{device}: {err}") from err
            if CONF_CLOSED_TILT_POSITIONS in cfg and tilt_geom.raw_closed_positions is not None:
                cfg[CONF_CLOSED_TILT_POSITIONS] = list(tilt_geom.raw_closed_positions)
        if CONF_MIN_POSITION_DELTA in cfg and not cfg.get(CONF_ADVANCED_SHUTTER) and not advanced:
            raise Invalid("min_position_delta only applies to an advanced cover (use min_motor_pulse on a timed cover)")
        if CONF_STOP_BEFORE_MOVE in cfg and (cfg.get(CONF_ADVANCED_SHUTTER) or advanced):
            raise Invalid(
                "stop_before_move only applies to a timed cover (an advanced cover runs its own level write)"
            )
        if cfg.get(CONF_ADVANCED_SHUTTER):
            if not cfg.get(CONF_EXPLICIT_TRAVEL_TIME):
                cfg.pop(CONF_TRAVEL_TIME, None)
            if not cfg.get(CONF_SLAT_TILT):
                if cfg.get(CONF_MIN_MOTOR_PULSE) == DEFAULT_MIN_MOTOR_PULSE:
                    cfg.pop(CONF_MIN_MOTOR_PULSE, None)
            else:
                cfg.setdefault(CONF_SLAT_TIME, DEFAULT_SLAT_TIME)
        else:
            cfg.setdefault(CONF_SLAT_TIME, DEFAULT_SLAT_TIME)
        if cfg.get(CONF_SLAT_TILT) and not is_impulse:
            slat_time = float(cfg.get(CONF_SLAT_TIME, DEFAULT_SLAT_TIME))
            min_pulse = float(cfg.get(CONF_MIN_MOTOR_PULSE, DEFAULT_MIN_MOTOR_PULSE))
            try:
                validate_slat_pulse_budget(slat_time, min_pulse, tilt_geom)
            except ValueError as err:
                raise Invalid(f"{device}: {err}") from err
    return data


def _validate_impulse_covers(data: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """An impulse cover pulses exactly one relay; access settings only apply to impulse covers."""
    for device, cfg in data.items():
        is_impulse = str(cfg.get(CONF_WHO)) == "1"
        cover_type = cfg.get(CONF_TYPE)
        if cover_type == TYPE_IMPULSE_RELAY and not is_impulse:
            raise Invalid(f"{device}: type: {TYPE_IMPULSE_RELAY} needs who: 1 (a WHO 2 cover has no impulse relay)")
        if is_impulse and cover_type in ("shutter", "standard"):
            raise Invalid(f"{device}: who: 1 is an impulse relay; type: {cover_type} only applies to who: 2")
        if is_impulse:
            if CONF_STOP_BEFORE_MOVE in cfg:
                raise Invalid(f"{device}: stop_before_move only applies to WHO 2 covers (not impulse covers on who: 1)")
            if any(key in cfg for key in _TILT_GEOMETRY_KEYS):
                raise Invalid(
                    f"{device}: tilt geometry options only apply to WHO 2 covers (not impulse covers on who: 1)"
                )
            try:
                PointToPoint()(str(cfg[CONF_WHERE]))
            except Invalid as err:
                raise Invalid(
                    f"{device}: an impulse cover (who: 1) needs a point-to-point <WHERE>; a general, area or "
                    "group address would pulse several motors at once"
                ) from err
            if float(cfg.get(CONF_MIN_CYCLE_TIME, 5.0)) <= float(cfg.get(CONF_PULSE_DURATION, 0.5)):
                raise Invalid(f"{device}: min_cycle_time must be greater than pulse_duration")
            if float(cfg.get(CONF_TRAVEL_TIME, 25)) <= 0:
                raise Invalid(
                    f"{device}: an impulse cover needs a travel_time (how long the door takes to open or close); "
                    "0 only applies to WHO 2 covers"
                )
            if CONF_PIN_CODE in cfg and CONF_ACCESS not in cfg:
                raise Invalid(f"{device}: pin_code is checked by the access policy; add an access: block or remove it")
        elif CONF_ACCESS in cfg or CONF_PIN_CODE in cfg or CONF_STATE_SENSOR in cfg:
            raise Invalid(f"{device}: access, pin_code and state_sensor only apply to impulse covers (who: 1)")
    return data


cover_schema = All(cover_schema, _validate_cover_members, _validate_impulse_covers)  # type: ignore[assignment]

def _canonical_who1_point(device: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """A WHO 1 sensor WHERE is a WHO 1 point: ``0004`` is ``04`` (#147).

    `SpecialWhere()` sees one field and cannot know the WHO; this runs on the
    whole mapping once the WHO default is in. Other WHO keep their grammar.
    """
    if str(device.get(CONF_WHO)) == "1" and isinstance(device.get(CONF_WHERE), str):
        device[CONF_WHERE] = canonical_point_where(device[CONF_WHERE])
    return device


def _validate_binary_sensor_entry(device: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Validate binary sensor WHERE, optional F422 bus routing, WHO=4 pumps, and WHO=1 motion sensors."""
    who = str(device.get(CONF_WHO, "25"))
    device[CONF_WHO] = who
    if CONF_TIMEOUT in device and who != "1":
        raise Invalid("timeout is only supported on WHO=1 motion binary sensors.")
    if who == "4":
        try:
            norm_where, zone, actuator, norm_if = parse_thermo_actuator_where(
                device[CONF_WHERE], device.get(CONF_BUS_INTERFACE)
            )
        except ValueError as err:
            raise Invalid(str(err)) from err
        if zone != "0" or actuator is None:
            raise Invalid(
                "WHO=4 binary sensors only support zone-0 circulation pump actuators "
                "(0#1..0#9), optionally behind #4#IF (00..15)."
            )
        if device.get(CONF_INVERTED):
            raise Invalid("WHO=4 pump binary sensors do not support inverted state.")
        # MyHomeDeviceSchema defaults CONF_DEVICE_CLASS to SwitchDeviceClass.SWITCH;
        # normalize omitted/switch default to RUNNING so WHO=4 YAML pump sensors never
        # crash MyHOMEThermoPumpBinarySensor with ValueError("switch is not a valid BinarySensorDeviceClass").
        raw_cls = device.get(CONF_DEVICE_CLASS) or device.get("device_class")
        if raw_cls is None or raw_cls == SwitchDeviceClass.SWITCH:
            device[CONF_DEVICE_CLASS] = BinarySensorDeviceClass.RUNNING
        device[CONF_WHERE] = norm_where
        if norm_if is not None:
            device[CONF_BUS_INTERFACE] = norm_if
        return device

    if who == "18":
        if device.get(CONF_BUS_INTERFACE) is not None:
            raise Invalid("WHO=18 load-control actuators do not support bus interface routing.")
        norm_lc_where = normalize_load_control_where(device[CONF_WHERE])
        if norm_lc_where is None:
            raise Invalid(
                "WHO=18 binary sensors only support load-control actuator addresses "
                "71#0..763#0 (or 71..763)."
            )
        if device.get(CONF_INVERTED):
            raise Invalid("WHO=18 load-control binary sensors do not support inverted state.")
        raw_cls = device.get(CONF_DEVICE_CLASS) or device.get("device_class")
        if raw_cls is None or raw_cls == SwitchDeviceClass.SWITCH:
            device[CONF_DEVICE_CLASS] = BinarySensorDeviceClass.PROBLEM
        device[CONF_WHERE] = norm_lc_where
        return device

    if who == "1":
        raw_cls = device.get(CONF_DEVICE_CLASS)
        alt_cls = device.get("device_class")
        for candidate_cls in (raw_cls, alt_cls):
            if (
                candidate_cls is not None
                and candidate_cls != SwitchDeviceClass.SWITCH
                and candidate_cls != BinarySensorDeviceClass.MOTION
            ):
                raise Invalid(
                    f"WHO=1 binary sensors only support class '{BinarySensorDeviceClass.MOTION}' (got '{candidate_cls}')."
                )
        if raw_cls is None or raw_cls == SwitchDeviceClass.SWITCH:
            device[CONF_DEVICE_CLASS] = BinarySensorDeviceClass.MOTION

        raw_where_str = str(device[CONF_WHERE]).strip()
        inline_iface_raw: str | None = None
        if BUS_ROUTING in raw_where_str:
            base_part, _, tail_part = raw_where_str.partition(BUS_ROUTING)
            if not base_part or "#" in base_part or "#" in tail_part:
                raise Invalid(
                    f"Invalid WHERE {device[CONF_WHERE]}, it must be '<digits>' or '<digits>#4#<interface>'."
                )
            inline_iface_raw = tail_part
        else:
            base_part = raw_where_str

        if not base_part:
            raise Invalid("WHO=1 motion sensor WHERE address is required.")
        if set(base_part) == {"0"}:
            raise Invalid(
                f"Invalid WHO=1 motion sensor WHERE {base_part}: broadcast addresses 0 and 00 are not allowed."
            )

        explicit_iface = device.get(CONF_BUS_INTERFACE)
        try:
            norm_inline = (
                _normalize_bus_interface(inline_iface_raw)
                if inline_iface_raw is not None
                else None
            )
            norm_explicit = (
                _normalize_bus_interface(explicit_iface)
                if explicit_iface is not None
                else None
            )
        except ValueError as err:
            raise Invalid(str(err)) from err

        if (
            norm_inline is not None
            and norm_explicit is not None
            and norm_inline != norm_explicit
        ):
            raise Invalid(
                f"Conflicting bus interface between where '{device[CONF_WHERE]}' and interface '{explicit_iface}'."
            )
        eff_iface = norm_inline if norm_inline is not None else norm_explicit

        canon_base = canonical_point_where(base_part)
        if canon_base == "102":
            device[CONF_WHERE] = canon_base
            if eff_iface is not None:
                device[CONF_BUS_INTERFACE] = eff_iface
            return device

        diag = diagnose_apl_where(canon_base)
        if diag is not None:
            err_key, placeholders = diag
            hint = ""
            if err_key in ("invalid_where_use_2_digits", "invalid_where_use_4_digits"):
                hint = (
                    f"; for A={placeholders['area']}, PL={placeholders['point']} "
                    f"use '{placeholders['suggested']}'"
                )
            elif err_key == "invalid_where_pl_zero":
                hint = "; PL=0 is invalid, PL must be 1..15"
            raise Invalid(
                f"Invalid WHO=1 motion sensor WHERE {base_part!r}{hint}."
            )

        norm_where, norm_if = parse_motion_sensor_where(canon_base, eff_iface)
        device[CONF_WHERE] = norm_where
        if norm_if is not None:
            device[CONF_BUS_INTERFACE] = norm_if
        return device

    raw_where = str(device[CONF_WHERE])
    inline_iface: str | None = None
    if BUS_ROUTING in raw_where:
        base, _, tail = raw_where.partition(BUS_ROUTING)
        if not base or "#" in base or "#" in tail:
            raise Invalid(
                f"Invalid WHERE {raw_where}, it must be '<digits>' or '<digits>#4#<interface>'."
            )
        raw_where = SpecialWhere()(base)  # type: ignore[no-untyped-call]
        inline_iface = BusInterface()(tail)  # type: ignore[no-untyped-call]
    else:
        raw_where = SpecialWhere()(raw_where)  # type: ignore[no-untyped-call]

    explicit_iface = device.get(CONF_BUS_INTERFACE)
    if inline_iface is not None:
        if explicit_iface is not None and explicit_iface != inline_iface:
            raise Invalid(
                f"Conflicting bus interface between where '{device[CONF_WHERE]}' and interface '{explicit_iface}'."
            )
        device[CONF_BUS_INTERFACE] = inline_iface

    if who == "9" and device.get(CONF_BUS_INTERFACE) is not None:
        raise Invalid("WHO=9 auxiliary channels do not support bus interface routing.")

    device[CONF_WHERE] = raw_where
    return device


binary_sensor_schema = MyHomeDeviceSchema(
    {
        Required(str): All({
            Optional(CONF_WHO, default="25"): All(Coerce(str), In(["1", "4", "9", "18", "25"])),
            Required(CONF_WHERE): Coerce(str),
            Optional(CONF_BUS_INTERFACE): All(Coerce(str), BusInterface()),  # type: ignore
            Required(CONF_NAME): str,
            Optional(CONF_ENTITY_NAME): str,
            Optional(CONF_INVERTED, default=False): Boolean(),
            Optional(CONF_TIMEOUT): All(
                _non_bool_int, Range(min=MIN_MOTION_TIMEOUT, max=MAX_MOTION_TIMEOUT)
            ),
            Optional(CONF_DEVICE_CLASS): In(
                [
                    BinarySensorDeviceClass.BATTERY,
                    BinarySensorDeviceClass.BATTERY_CHARGING,
                    BinarySensorDeviceClass.COLD,
                    BinarySensorDeviceClass.CONNECTIVITY,
                    BinarySensorDeviceClass.DOOR,
                    BinarySensorDeviceClass.GARAGE_DOOR,
                    BinarySensorDeviceClass.GAS,
                    BinarySensorDeviceClass.HEAT,
                    BinarySensorDeviceClass.LIGHT,
                    BinarySensorDeviceClass.LOCK,
                    BinarySensorDeviceClass.MOISTURE,
                    BinarySensorDeviceClass.MOTION,
                    BinarySensorDeviceClass.MOVING,
                    BinarySensorDeviceClass.OCCUPANCY,
                    BinarySensorDeviceClass.OPENING,
                    BinarySensorDeviceClass.PLUG,
                    BinarySensorDeviceClass.POWER,
                    BinarySensorDeviceClass.PRESENCE,
                    BinarySensorDeviceClass.PROBLEM,
                    BinarySensorDeviceClass.RUNNING,
                    BinarySensorDeviceClass.SAFETY,
                    BinarySensorDeviceClass.SMOKE,
                    BinarySensorDeviceClass.SOUND,
                    BinarySensorDeviceClass.VIBRATION,
                    BinarySensorDeviceClass.WINDOW,
                ]
            ),
            Optional("device_class"): In(
                [
                    BinarySensorDeviceClass.BATTERY,
                    BinarySensorDeviceClass.BATTERY_CHARGING,
                    BinarySensorDeviceClass.COLD,
                    BinarySensorDeviceClass.CONNECTIVITY,
                    BinarySensorDeviceClass.DOOR,
                    BinarySensorDeviceClass.GARAGE_DOOR,
                    BinarySensorDeviceClass.GAS,
                    BinarySensorDeviceClass.HEAT,
                    BinarySensorDeviceClass.LIGHT,
                    BinarySensorDeviceClass.LOCK,
                    BinarySensorDeviceClass.MOISTURE,
                    BinarySensorDeviceClass.MOTION,
                    BinarySensorDeviceClass.MOVING,
                    BinarySensorDeviceClass.OCCUPANCY,
                    BinarySensorDeviceClass.OPENING,
                    BinarySensorDeviceClass.PLUG,
                    BinarySensorDeviceClass.POWER,
                    BinarySensorDeviceClass.PRESENCE,
                    BinarySensorDeviceClass.PROBLEM,
                    BinarySensorDeviceClass.RUNNING,
                    BinarySensorDeviceClass.SAFETY,
                    BinarySensorDeviceClass.SMOKE,
                    BinarySensorDeviceClass.SOUND,
                    BinarySensorDeviceClass.VIBRATION,
                    BinarySensorDeviceClass.WINDOW,
                ]
            ),
            Optional(CONF_MANUFACTURER, default="BTicino S.p.A."): _manufacturer,  # frenck-ignore: FRENCK-STY-01 - preserves pre-existing YAML default
            Optional(CONF_DEVICE_MODEL): _device_metadata,
        }, _validate_binary_sensor_entry)
    }
)

def _validate_sensor_entry(device: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Validate sensor WHERE and optional F422 bus interface routing (inline or ``interface:``)."""
    raw_where = str(device[CONF_WHERE])
    inline_iface: str | None = None
    if BUS_ROUTING in raw_where:
        base, _, tail = raw_where.partition(BUS_ROUTING)
        if not base or "#" in base or "#" in tail:
            raise Invalid(
                f"Invalid WHERE {raw_where}, it must be '<digits>' or '<digits>#4#<interface>'."
            )
        raw_where = SpecialWhere()(base)  # type: ignore[no-untyped-call]
        inline_iface = BusInterface()(tail)  # type: ignore[no-untyped-call]
    else:
        raw_where = SpecialWhere()(raw_where)  # type: ignore[no-untyped-call]

    explicit_iface = device.get(CONF_BUS_INTERFACE)
    if inline_iface is not None:
        if explicit_iface is not None and explicit_iface != inline_iface:
            raise Invalid(
                f"Conflicting bus interface between where '{device[CONF_WHERE]}' and interface '{explicit_iface}'."
            )
        device[CONF_BUS_INTERFACE] = inline_iface

    device[CONF_WHERE] = raw_where
    return device


sensor_schema = MyHomeSensorSchema(
    {
        Required(str): All({
            Optional(CONF_WHO): All(Coerce(str), In(["1", "4", "18"])),
            Required(CONF_WHERE): Coerce(str),
            Optional(CONF_BUS_INTERFACE): All(Coerce(str), BusInterface()),  # type: ignore[no-untyped-call]
            Required(CONF_NAME): str,
            Required(CONF_DEVICE_CLASS): In(
                [
                    SensorDeviceClass.TEMPERATURE,
                    SensorDeviceClass.POWER,
                    SensorDeviceClass.ENERGY,
                    SensorDeviceClass.ILLUMINANCE,
                ]
            ),
            Optional(CONF_MANUFACTURER, default="BTicino S.p.A."): _manufacturer,  # frenck-ignore: FRENCK-STY-01 - preserves pre-existing YAML default
            Optional(CONF_DEVICE_MODEL): _device_metadata,
        }, _validate_sensor_entry)
    }
)

climate_schema = MyHomeDeviceSchema(
    {
        Required(str): {
            Optional(CONF_WHO, default="4"): All(Coerce(str), In(["4"])),
            Optional(CONF_ZONE, default="#0"): Coerce(str),
            Optional(CONF_BUS_INTERFACE): All(Coerce(str), BusInterface()),  # type: ignore
            Optional(CONF_NAME): str,
            Optional(CONF_HEATING_SUPPORT, default=True): Boolean(),
            Optional(CONF_COOLING_SUPPORT): Boolean(),
            Optional(CONF_FAN_SUPPORT): Boolean(),
            Optional(CONF_HUMIDITY_SUPPORT, default=False): Boolean(),
            Optional(CONF_STANDALONE): Boolean(),
            Optional(CONF_CENTRAL, default=False): Boolean(),
            Optional(CONF_MANUFACTURER, default="BTicino S.p.A."): _manufacturer,  # frenck-ignore: FRENCK-STY-01 - preserves pre-existing YAML default
            Optional(CONF_DEVICE_MODEL): _device_metadata,
        }
    }
)

alarm_control_panel_schema = MyHomeDeviceSchema(
    {
        Required(str): {
            Optional(CONF_WHO, default="5"): All(Coerce(str), In(["5"])),
            Required(CONF_WHERE): All(
                Coerce(str),
                Any(
                    General(allow_zigbee=False),
                    Area(),  # type: ignore[no-untyped-call]
                    Group(allow_zigbee=False),
                    PointToPoint(canonical=False, allow_zigbee=False),
                    SpecialWhere(),  # type: ignore[no-untyped-call]
                ),
            ),
            Required(CONF_NAME): str,
            Optional(CONF_ENTITY_NAME): str,
            Optional(CONF_MANUFACTURER, default="BTicino S.p.A."): _manufacturer,  # frenck-ignore: FRENCK-STY-01 - preserves pre-existing YAML default
            Optional(CONF_DEVICE_MODEL, default="F4201"): _device_metadata,
        }
    }
)

class DoorEntryWhere:
    """WHERE of a WHO 6 door entry endpoint: 1..99 or 4000..4099, optionally with ``#2`` riser."""

    def __init__(self, msg: str | None = None) -> None:
        self.msg = msg

    def __call__(self, v: typing.Any) -> typing.Any:
        if isinstance(v, str):
            m = re.fullmatch(r"(\d{1,4})(#2)?", v)
            if m and not (len(m.group(1)) > 1 and m.group(1).startswith("0")):
                num = int(m.group(1))
                riser = m.group(2) is not None
                if (not riser and num in (0, 4100)) or (1 <= num <= 99) or (4000 <= num <= 4099):
                    return v
        raise Invalid(
            f"Invalid door entry WHERE {v}, expected 1-99 or 4000-4099 (optionally followed by #2)."
        )

    def __repr__(self) -> str:
        return "DoorEntryWhere(msg=%r)" % self.msg


lock_schema = MyHomeDeviceSchema(
    {
        Required(str): {
            # Only door entry strikes. A WHO 1 relay can be a motorized gate, and a lock
            # would let it bypass the cover's access policy, so there is no `who: 1` here.
            Optional(CONF_WHO, default="6"): All(Coerce(str), In(["6"])),
            Required(CONF_WHERE): All(Coerce(str), DoorEntryWhere()),
            Optional(CONF_BUS_INTERFACE): All(Coerce(str), BusInterface()),  # type: ignore
            Required(CONF_NAME): str,
            Optional(CONF_ENTITY_NAME): str,
            Optional(CONF_CODE): All(Coerce(str), Match(r"^\d+$", msg="PIN code must contain only digits")),
            Optional(CONF_PULSE_DURATION, default=5.0): All(
                Coerce(float), Range(min=0.1, max=10.0)
            ),
            Optional(CONF_MANUFACTURER, default="BTicino S.p.A."): _manufacturer,  # frenck-ignore: FRENCK-STY-01 - preserves pre-existing YAML default
            Optional(CONF_DEVICE_MODEL, default="Door Entry Lock"): _device_metadata,
        }
    }
)


def _validate_locks(data: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """A door entry lock needs a single entrance address, never general, area or broadcast."""
    for device, cfg in data.items():
        where = str(cfg.get(CONF_WHERE, ""))
        num = int(where.split("#", 1)[0])
        if num in (0, 4100):
            raise Invalid(f"{device}: a door entry lock cannot use general ('0') or broadcast ('4100') addressing")
    return data


lock_schema = All(lock_schema, _validate_locks)  # type: ignore[assignment]


def _validate_media_player_entry(entry: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Validate WHO=16 or WHO=22 audio zone YAML entries."""
    who = str(entry.get(CONF_WHO, "16"))
    entry[CONF_WHO] = who
    raw_where = str(entry[CONF_WHERE]).strip()
    if who == "22":
        parsed = parse_who22_zone_where(raw_where)
        if parsed is not None:
            entry[CONF_WHERE] = parsed
            return entry
        if (
            len(raw_where) == 2
            and raw_where.isascii()
            and raw_where.isdigit()
            and raw_where != "00"
        ):
            entry[CONF_WHERE] = raw_where
            return entry
        raise Invalid(
            f"Invalid WHO=22 audio zone WHERE {raw_where!r}; expected '3#A#P' or two-digit '01'..'99'"
        )
    if CONF_OUTPUT_AREA in entry:
        raise Invalid("output_area is only supported for WHO 22 media_player zones")
    if (
        raw_where.isascii()
        and raw_where.isdigit()
        and len(raw_where) <= 2
        and 1 <= int(raw_where) <= 99
    ):
        entry[CONF_WHERE] = raw_where
        return entry
    raise Invalid(
        f"Invalid WHO=16 audio zone WHERE {raw_where!r}; expected amplifier address '01'..'99'"
    )


media_player_schema = MyHomeDeviceSchema(
    {
        Required(str): All(
            {
                Optional(CONF_WHO, default="16"): All(Coerce(str), In(["16", "22"])),
                Required(CONF_WHERE): Coerce(str),
                Required(CONF_NAME): str,
                Optional(CONF_OUTPUT_AREA): All(_non_bool_int, Range(min=1, max=9)),
                Optional(CONF_MANUFACTURER, default="BTicino"): _manufacturer,
                Optional(CONF_DEVICE_MODEL): _device_metadata,
            },
            _validate_media_player_entry,
        )
    }
)


def _finite_float(v: typing.Any) -> float:
    """Coerce ``v`` to a finite float, rejecting booleans and NaN/inf."""
    if isinstance(v, bool):
        raise Invalid("boolean is not a valid numeric value")
    try:
        fval = float(v)
    except (TypeError, ValueError, OverflowError) as err:
        raise Invalid(f"expected a finite number, got {v!r}") from err
    if not math.isfinite(fval):
        raise Invalid("numeric value must be finite")
    return fval


def _non_bool_str(v: typing.Any) -> str:
    """Coerce ``v`` to a string, rejecting booleans/non-finite floats and treating None as empty."""
    if v is None:
        return ""
    if isinstance(v, bool) or (isinstance(v, float) and not math.isfinite(v)):
        raise Invalid(f"expected a string, got {v!r}")
    return str(v)


def _stringify_templates(val: typing.Any) -> typing.Any:
    """Convert any pre-compiled HA Template objects back to raw template strings."""
    if isinstance(val, Template):
        return val.template
    if isinstance(val, dict):
        return {
            _stringify_templates(k): _stringify_templates(v) for k, v in val.items()
        }
    if isinstance(val, list):
        return [_stringify_templates(x) for x in val]
    return val


def _validate_expose_action(val: typing.Any) -> list[dict[str, typing.Any]]:
    """Validate an expose action sequence using Home Assistant's SCRIPT_SCHEMA."""
    if isinstance(val, bool) or val is None:
        raise Invalid("expose action must be a valid script action or sequence")
    if isinstance(val, (list, dict)) and not val:
        raise Invalid("expose action sequence cannot be empty")
    return typing.cast(
        list[dict[str, typing.Any]],
        _stringify_templates(cv.SCRIPT_SCHEMA(_stringify_templates(val))),
    )


# Master probe Z of zone 1..99 (required for #0 temperature writes on bt_termo
# gateways: F461 020011 and MyHomeServer1 028206 translate 1..99
# to SCS D1 <ZZ> 03 02 F0 <TT> <TT> 00 and silently NACK >= 100), external probe
# N00 (N = 1..9), or individual probe PZZ (P = 1..8, ZZ = 01..99).
# 0 and 001..099 address all probes and all probes of a zone, and #Z addresses
# the central unit's zone object, so a virtual probe must not answer on them.
_WHO4_EXPOSE_PROBE_RE = re.compile(
    r"(?:[1-9]\d?|[1-9]00|[1-8](?:0[1-9]|[1-9]\d))",
    re.ASCII,
)
_WHO18_EXPOSE_WHERE_RE = re.compile(
    r"(?:5(?:[1-9]|[1-9]\d|1\d\d|2[0-4]\d|25[0-5])(?:#\d)?|7(?:[1-9]|[1-9]\d|1\d\d|2[0-4]\d|25[0-5])#0)",
    re.ASCII,
)


def _validate_expose_entry(item: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Validate cross-field constraints on a single expose entry."""
    who = int(item[CONF_WHO])
    raw_where_val = item.get(CONF_WHERE)
    raw_where = str(raw_where_val if raw_where_val is not None else "").strip()
    dim = item.get(CONF_DIMENSION)
    default_val = item.get(CONF_DEFAULT)
    if (isinstance(default_val, float) and not math.isfinite(default_val)) or (
        isinstance(default_val, str)
        and default_val.strip().lower()
        in ("nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity")
    ):
        raise Invalid("expose 'default' must be a finite value")

    if who == 13:
        if raw_where:
            raise Invalid(f"WHO=13 does not take a 'where' address (got {raw_where!r})")
        if dim is not None and int(dim) not in (0, 1, 22):
            raise Invalid(
                f"WHO=13 expose dimension must be one of 0, 1, 22 (got {dim})"
            )
        item[CONF_WHERE] = ""
        return item

    if not raw_where or "*" in raw_where:
        raise Invalid(
            f"expose entry for WHO={who} requires a non-empty 'where' address without '*'"
        )

    has_entity = bool(item.get(CONF_ENTITY_ID))
    action_keys = (
        CONF_TURN_ON_ACTION,
        CONF_TURN_OFF_ACTION,
        CONF_STEP_UP_ACTION,
        CONF_STEP_DOWN_ACTION,
    )
    has_actions = any(item.get(k) for k in action_keys)
    if who in (4, 18) and not has_entity:
        raise Invalid(f"expose entry for WHO={who} requires 'entity_id'")
    if who in (1, 2) and not (has_entity or has_actions):
        raise Invalid(
            f"expose entry for WHO={who} requires 'entity_id' or custom action(s)"
        )

    if who in (1, 2):
        if dim is not None:
            raise Invalid(f"WHO={who} expose does not support 'dimension' (got {dim})")
        diag = diagnose_apl_where(raw_where)
        if diag is not None:
            hint = ""
            err_key, placeholders = diag
            if err_key in (
                "invalid_where_use_2_digits",
                "invalid_where_use_4_digits",
            ):
                hint = (
                    f"; for A={placeholders['area']}, PL={placeholders['point']} "
                    f"use '{placeholders['suggested']}'"
                )
            elif err_key == "invalid_where_pl_zero":
                hint = "; PL=0 is invalid, PL must be 1..15"
            elif err_key == "invalid_where_interface":
                hint = "; local-bus suffix must be #4#01..#4#09 or #4#11..#4#15"
            raise Invalid(
                f"WHO={who} expose 'where' must be a point-to-point actuator address (got {raw_where!r}){hint}"
            )
        item[CONF_WHERE] = normalize_expose_where(who, raw_where)
        return item

    where = normalize_expose_where(who, raw_where)
    item[CONF_WHERE] = where

    if who == 4:
        if not _WHO4_EXPOSE_PROBE_RE.fullmatch(where):
            raise Invalid(
                f"WHO=4 expose 'where' must be a probe address (zone master probe '1'..'99', external probe '100'..'900', or probe PZZ '101'..'899', got {raw_where!r})"
            )
        if dim is not None and int(dim) != 0:
            raise Invalid(
                f"WHO=4 temperature probe expose supports only dimension 0 (got {dim})"
            )
        if default_val is not None:
            def_temp = _finite_float(default_val)
            if not -99.9 <= def_temp <= 99.9:
                raise Invalid(
                    "WHO=4 expose 'default' must be between -99.9 and 99.9"
                )
    elif who == 18:
        if dim is None:
            raise Invalid(
                "WHO=18 energy expose requires 'dimension' (one of 51, 52, 53, 54, 113)"
            )
        if int(dim) not in (51, 52, 53, 54, 113):
            raise Invalid(
                f"WHO=18 energy expose dimension must be one of 51, 52, 53, 54, 113 (got {dim})"
            )
        if not _WHO18_EXPOSE_WHERE_RE.fullmatch(where):
            raise Invalid(
                f"WHO=18 expose 'where' must be '5N' or '7N#0' with N=1..255 (e.g. '51', '512', '5255', '71#0'; got {raw_where!r})"
            )
        if default_val is not None:
            def_en = _finite_float(default_val)
            if def_en < 0.0:
                raise Invalid("WHO=18 expose 'default' must be non-negative")
    return item


def _validate_expose_list(entries: list[dict[str, typing.Any]]) -> list[dict[str, typing.Any]]:
    """Reject duplicate (who, where, dimension) bindings within an expose list."""
    seen: set[tuple[int, str, int | None]] = set()
    for item in entries:
        who = int(item[CONF_WHO])
        where = str(item.get(CONF_WHERE) or "")
        raw_dim = item.get(CONF_DIMENSION)
        if raw_dim is not None:
            dim: int | None = int(raw_dim)
        elif who == 4:
            dim = 0
        elif who == 13:
            dim = 22
        else:
            dim = None
        key = (who, where, dim)
        if key in seen:
            raise Invalid(
                f"Duplicate expose binding for WHO={who} WHERE={where!r} dimension={dim}"
            )
        seen.add(key)
    return entries


expose_entry_schema = All(
    Schema(
        {
            Required(CONF_WHO): All(_non_bool_int, In([1, 2, 4, 13, 18])),
            Optional(CONF_WHERE): _non_bool_str,
            Optional(CONF_ENTITY_ID): cv.entity_id,
            Optional(CONF_ATTRIBUTE): _non_bool_str,
            Optional(CONF_DIMENSION): _non_bool_int,
            Optional(CONF_VALUE_TEMPLATE): _non_bool_str,
            Optional(CONF_COOLDOWN, default=1.0): All(
                _finite_float, Range(min=0.0, max=3600.0)
            ),
            Optional(CONF_MIN_DELTA): All(_finite_float, Range(min=0.0)),
            Optional(CONF_PERIODIC_SEND): All(
                _finite_float, Range(min=0.0, max=604800.0)
            ),
            Optional(CONF_RESPOND_TO_READ, default=True): Boolean(),
            Optional(CONF_BIDIRECTIONAL): Boolean(),
            Optional(CONF_DEFAULT): Any(str, int, float, bool),
            Optional(CONF_ON_STATES): Any([Coerce(str)], Coerce(str)),
            Optional(CONF_TURN_ON_ACTION): _validate_expose_action,
            Optional(CONF_TURN_OFF_ACTION): _validate_expose_action,
            Optional(CONF_STEP_UP_ACTION): _validate_expose_action,
            Optional(CONF_STEP_DOWN_ACTION): _validate_expose_action,
            Optional(CONF_BRIGHTNESS_STEP_PCT, default=10): All(
                _non_bool_int, Range(min=1, max=100)
            ),
        }
    ),
    _validate_expose_entry,
)


def _coerce_expose_collection(value: typing.Any) -> list[dict[str, typing.Any]]:
    """Accept either a list of expose dicts or a named slug->dict mapping in YAML."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        if not value:
            return []
        if all(isinstance(v, dict) for v in value.values()):
            return [dict(v) for v in value.values()]
    raise Invalid(
        "expose configuration must be a list of bindings or a mapping of named bindings"
    )


expose_schema = All(
    _coerce_expose_collection, Schema([expose_entry_schema]), _validate_expose_list
)

# The device schemas are Schema subclasses whose overridden __call__ performs
# post-processing (rekeying to "who-where" and injecting default keys). Nested
# schema instances are not guaranteed to be invoked through __call__ by the
# validation engine (HA Core 2026.9 replaced voluptuous with probatio, whose
# compatibility shim compiles nested Schema declarations directly), so wrap
# them in plain callables to force the subclass __call__ to run.
gateway_schema = Schema(
    {
        Optional(CONF_MAC): MacAddress(),  # type: ignore
        Optional(LIGHT): lambda v: light_schema(v),
        Optional(SWITCH): lambda v: switch_schema(v),
        Optional(COVER): lambda v: cover_schema(v),
        Optional(BINARY_SENSOR): lambda v: binary_sensor_schema(v),
        Optional(SENSOR): lambda v: sensor_schema(v),
        Optional(CLIMATE): lambda v: climate_schema(v),
        Optional(ALARM_CONTROL_PANEL): lambda v: alarm_control_panel_schema(v),
        Optional(LOCK): lambda v: lock_schema(v),
        Optional(MEDIA_PLAYER): lambda v: media_player_schema(v),
        Optional(CONF_EXPOSE): lambda v: expose_schema(v),
    }
)

config_schema = MyHomeConfigSchema({Required(str): gateway_schema})
