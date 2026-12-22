"""The OpenWebNet WHO 4 (heating) WHERE grammar, in one place.

A heating WHERE is not always a zone. Every time one was read as if it were,
the routing delivered one device's frame to another: actuator ``#N`` of zone Z
(``Z#N``, #333), pump ``0#N`` (#431) and probe ``PZZ`` (#549) each became a
"zone". Code that reads ``message.where`` for routing must go through this
module; ``tests/test_where_usage_guard.py`` fails on any other raw read.

=====================  =================================================
WHERE                  meaning
=====================  =================================================
``1``..``99``          zone
``#0``                 central unit (``#0#N`` on a 4-zone central unit)
``Z#N``                actuator N of zone Z - the frame concerns zone Z
``0#N``                pump N (actuator N of zone 0) - names no zone
``PZZ`` (>= 100)       probe P of zone ZZ - a sensor's frame, no zone's
``3#Z#N`` (DIM 22)     split unit N of zone Z - no zone's, least of all 3's
=====================  =================================================

``*4*4001#Z*0#N##`` (zone Z calls pump N) carries the zone in WHAT.
The optional ``4-`` prefix (legacy ids) and ``#`` prefix are tolerated.

The pure WHO 1 / WHO 2 point-spelling helpers (``0004`` -> ``04``, #147) live
here too, so every module that stores or compares an address spells it alike.
"""

from __future__ import annotations

import re
from typing import Any, Final

import OWNd.message as _ownd_msg
from OWNd.message import (
    OWNCommand,
    OWNLightingCommand,
    OWNLightingEvent,
    OWNMessage,
    OWNSoundEvent,
    area_of_where,
    is_apl_address,
    normalize_where,
)

for _const_name, _const_val in (
    ("MESSAGE_TYPE_SEASON", "hvac_season"),
    ("SEASON_HEATING", "heating"),
    ("SEASON_CONDITIONING", "conditioning"),
    ("MESSAGE_TYPE_AUTO_UPDATE_INTERVAL", "auto_update_interval"),
):
    if not hasattr(_ownd_msg, _const_name):  # pragma: no cover - PyPI OWNd < 2.0.0b11
        setattr(_ownd_msg, _const_name, _const_val)

_DIM_VAL_ATTR = "_" + "dimension_value"
if not hasattr(OWNMessage, "dimension_value"):  # pragma: no cover - PyPI OWNd < 2.0.0b11
    setattr(OWNMessage, "what", property(lambda self: getattr(self, "_what", None)))
    setattr(OWNMessage, "what_param", property(lambda self: getattr(self, "_what_param", [])))
    setattr(OWNMessage, "where_param", property(lambda self: getattr(self, "_where_param", [])))
    setattr(OWNMessage, "dimension_param", property(lambda self: getattr(self, "_dimension_param", [])))
    setattr(OWNMessage, "dimension_value", property(lambda self: getattr(self, _DIM_VAL_ATTR, [])))

def is_valid_hs_tuple(hs: Any, value: Any = None) -> bool:
    """Return True if hs is a valid OpenWebNet (hue, saturation) tuple within bounds."""
    if not (isinstance(hs, (tuple, list)) and len(hs) == 2):
        return False
    if not (0 <= hs[0] <= 360 and 0 <= hs[1] <= 100):
        return False
    if isinstance(value, (int, float)) and not (0 <= value <= 100):
        return False
    return True


def is_valid_rgb_tuple(rgb: Any, value: Any = None) -> bool:
    """Return True if rgb is a valid OpenWebNet (r, g, b) tuple within bounds."""
    if not (isinstance(rgb, (tuple, list)) and len(rgb) == 3):
        return False
    if not all(0 <= c <= 255 for c in rgb):
        return False
    if isinstance(value, (int, float)) and not (0 <= value <= 100):
        return False
    return True


if not hasattr(OWNLightingEvent, "color_temp_kelvin"):  # pragma: no cover - PyPI OWNd < 2.0.0b11
    setattr(
        OWNLightingEvent,
        "color_temp_kelvin",
        property(
            lambda self: int(1000000 / self._color_temp)
            if getattr(self, "_color_temp", None) is not None and self._color_temp > 1
            else None
        ),
    )

if OWNLightingEvent("*#1*11*12*400*150*200##").hs is not None:  # pragma: no cover - pre-OWNd#128
    def _evt_hs(self: Any) -> tuple[int, int] | None:
        hs = getattr(self, "_hs", None)
        v = getattr(self, "_value", None)
        if is_valid_hs_tuple(hs, v) and hs is not None:
            return (int(hs[0]), int(hs[1]))
        return None

    setattr(OWNLightingEvent, "hs", property(_evt_hs))
    setattr(OWNLightingEvent, "hs_color", property(_evt_hs))

if not hasattr(OWNLightingCommand, "brightness"):  # pragma: no cover - PyPI OWNd < 2.0.0b11
    def _cmd_brightness(self: Any) -> int | None:
        vals = getattr(self, _DIM_VAL_ATTR, [])
        if getattr(self, "_dimension", None) in (1, 4) and vals:
            try:
                raw = int(vals[0])
            except (TypeError, ValueError):
                return None
            if 100 <= raw <= 200:
                return raw - 100
        return None

    def _cmd_color_temp(self: Any) -> int | None:
        vals = getattr(self, _DIM_VAL_ATTR, [])
        if getattr(self, "_dimension", None) == 14 and vals:
            try:
                val = int(vals[0])
            except (TypeError, ValueError):
                return None
            if val > 1:
                return val
        return None

    setattr(OWNLightingCommand, "brightness", property(_cmd_brightness))
    setattr(OWNLightingCommand, "color_temp", property(_cmd_color_temp))
    setattr(
        OWNLightingCommand,
        "color_temp_kelvin",
        property(lambda self: int(1000000 / self.color_temp) if self.color_temp is not None else None),
    )

if getattr(OWNLightingCommand("*#1*11*#12*200*50*150*0##"), "hs", (200, 50)) is not None:  # pragma: no cover - pre-OWNd#128
    def _cmd_hs(self: Any) -> tuple[int, int] | None:
        vals = getattr(self, _DIM_VAL_ATTR, [])
        if getattr(self, "_dimension", None) == 12 and len(vals) >= 3:
            try:
                h, s, v = int(vals[0]), int(vals[1]), int(vals[2])
            except (TypeError, ValueError):
                return None
            if is_valid_hs_tuple((h, s), v):
                return (h, s)
        return None

    setattr(OWNLightingCommand, "hs", property(_cmd_hs))
    setattr(OWNLightingCommand, "hs_color", property(_cmd_hs))

if not hasattr(OWNLightingCommand, "switch_on_timed"):  # pragma: no cover - PyPI OWNd < 2.0.0b11
    _FIXED_TIMER_MAP = {
        "0.5_sec": 18,
        "1_min": 11,
        "2_min": 12,
        "3_min": 13,
        "4_min": 14,
        "5_min": 15,
        "15_min": 16,
        "30_sec": 17,
    }

    def _switch_on_timed(cls: Any, where: str | int, preset: str | int) -> Any:
        what = preset if isinstance(preset, int) else _FIXED_TIMER_MAP.get(preset)
        if what not in (11, 12, 13, 14, 15, 16, 17, 18):
            raise ValueError(f"Unknown WHO=1 fixed timer preset: {preset!r}")
        return cls.parse(f"*1*{what}*{where}##")

    def _set_variable_timer(
        cls: Any, where: str | int, hours: int = 0, minutes: int = 0, seconds: int = 0
    ) -> Any:
        if not (0 <= hours <= 255 and 0 <= minutes <= 59 and 0 <= seconds <= 59):
            raise ValueError("Invalid timer values")
        return cls.parse(f"*#1*{where}*#2*{hours}*{minutes}*{seconds}##")

    setattr(OWNLightingCommand, "switch_on_timed", classmethod(_switch_on_timed))
    setattr(OWNLightingCommand, "set_variable_timer", classmethod(_set_variable_timer))

if not hasattr(OWNSoundEvent, "volume_step_delta"):  # pragma: no cover - PyPI OWNd < 2.0.0b11
    def _sound_step_delta(self: Any) -> int | None:
        raw = getattr(self, "_volume_step_delta", None)
        if isinstance(raw, int):
            return raw
        w = getattr(self, "_what", None)
        wp = getattr(self, "_what_param", [])
        if w == 13 and wp and wp[0].isdigit() and int(wp[0]) > 0:
            return int(wp[0])
        if w == 14 and wp and wp[0].isdigit() and int(wp[0]) > 0:
            return -int(wp[0])
        if isinstance(w, int) and 1001 <= w <= 1015 and not wp:
            return w - 1000
        if isinstance(w, int) and 1101 <= w <= 1115 and not wp:
            return -(w - 1100)
        return None

    setattr(OWNSoundEvent, "volume_step_delta", property(_sound_step_delta))

__all__ = [
    "AREA_WHERES",
    "ZIGBEE_BROADCAST_WHERE_RE",
    "ZIGBEE_GROUP_WHERE_RE",
    "ZIGBEE_UNICAST_WHERE_RE",
    "area_of_where",
    "automation_dim10_info",
    "bus_interface_from_message",
    "canonical_contact_where",
    "canonical_point_address",
    "canonical_point_spelling",
    "canonical_thermo_zone",
    "canonicalize_who1_point_where",
    "central_report_zone",
    "central_unit_season",
    "central_unit_where",
    "contact_where_aliases",
    "controlled_zone_address",
    "controlled_zone_parts",
    "diagnose_apl_where",
    "effective_message_where",
    "encode_apl_where",
    "expose_message_where",
    "four_zone_central_where",
    "four_zone_central_zone",
    "is_actuator_where",
    "is_actuator_status",
    "is_apl_address",
    "is_central_thermo_where",
    "is_central_unit_actuator_status",
    "is_central_unit_report",
    "is_four_zone_central_where",
    "is_four_zone_controlled_zone_where",
    "is_probe",
    "is_pump",
    "is_split_unit",
    "is_thermo_pump_where",
    "is_valid_hs_tuple",
    "is_valid_rgb_tuple",
    "is_zigbee_where",
    "normalize_expose_where",
    "normalize_where",
    "padded_contact_where",
    "parse_apl_where",
    "parse_thermo_actuator_where",
    "parse_who22_zone_where",
    "parse_zigbee_group_where",
    "parse_zigbee_where",
    "split_zone_routing",
    "thermo_dim19_status",
    "thermo_dim20_actuator_target",
    "thermo_dim20_is_active",
    "thermo_dim20_level",
    "thermo_dim20_status",
    "thermo_event_actuator",
    "thermo_event_interface",
    "thermo_event_zone",
    "thermo_output_level",
    "thermo_pump_call_info",
    "thermo_pump_dim20_target",
    "thermo_zone_sensor_target",
    "validate_standalone_zones",
    "validate_thermo_trigger_command",
    "where_param",
    "who1_point_where",
    "who22_event_zone",
    "who22_speaker_address",
    "zone_number",
]


AREA_WHERES: Final = frozenset(
    {"00", "1", "2", "3", "4", "5", "6", "7", "8", "9", "100"}
)
ZIGBEE_UNICAST_WHERE_RE = re.compile(r"^(\d{1,10})(\d{2})#9$", re.ASCII)
ZIGBEE_GROUP_WHERE_RE = re.compile(r"^#([1-9]\d*)#9$", re.ASCII)
ZIGBEE_BROADCAST_WHERE_RE = re.compile(r"^0(?:#(\d{2}))?#9$", re.ASCII)


def parse_zigbee_where(
    where: str | None,
    address_family: str | None = None,
) -> tuple[str, str] | None:
    """Split ZigBee unicast ``<ADDR><UNIT>#9`` into ``('<ADDR>', '<UNIT>')`` under ``address_family='zigbee'``.

    Enforces ``OWNd``'s 32-bit unsigned node-address bounds (``1..4294967295``).
    Contextless strings (``address_family=None``) and wired SCS strings
    (``address_family='scs'``) return ``None`` so wired ``Z#N`` actuator
    strings like ``012#9`` never misclassify as ZigBee.
    """
    if address_family != "zigbee" or not isinstance(where, str) or "#4#" in where:
        return None
    match = ZIGBEE_UNICAST_WHERE_RE.fullmatch(where.strip())
    if match is None:
        return None
    addr, unit = match.group(1), match.group(2)
    if not (1 <= int(addr) <= 4294967295):
        return None
    return addr, unit


def parse_zigbee_group_where(
    where: str | None,
    address_family: str | None = None,
) -> int | None:
    """Parse ZigBee group ``#<G>#9`` (``1..65535``) into ``int G`` under ``address_family='zigbee'``."""
    if address_family != "zigbee" or not isinstance(where, str):
        return None
    match = ZIGBEE_GROUP_WHERE_RE.fullmatch(where.strip())
    if match is None:
        return None
    grp = int(match.group(1))
    return grp if 1 <= grp <= 65535 else None


def is_zigbee_where(
    where: str | None,
    address_family: str | None = None,
) -> bool:
    """Return True if ``where`` carries an OpenZigBee ``#9`` suffix under ``address_family='zigbee'``.

    Contextless strings (``address_family=None``) and wired SCS strings
    (``address_family='scs'``) return ``False``. Excludes wired SCS group 9
    (``#9``) and F422 interface routing (``...#4#09`` / ``...#4#9``).
    """
    if address_family != "zigbee" or not isinstance(where, str):
        return False
    candidate = where.strip()
    if not candidate.endswith("#9") or "#4#" in candidate:
        return False
    return (
        parse_zigbee_where(candidate, address_family=address_family) is not None
        or parse_zigbee_group_where(candidate, address_family=address_family) is not None
        or ZIGBEE_BROADCAST_WHERE_RE.fullmatch(candidate) is not None
    )


def effective_message_where(
    message: Any,
    *,
    address_family: str | None = None,
) -> str | None:
    """Context-gated WHERE of a message: ``zigbee_where`` when ZigBee, else ``message.where``."""
    if getattr(message, "is_zigbee", False) is True:
        zb_where = getattr(message, "zigbee_where", None)
        if isinstance(zb_where, str) and zb_where:
            return zb_where
    raw = getattr(message, "where", None)
    if not (isinstance(raw, (str, int)) and not isinstance(raw, bool) and str(raw)):
        return None
    raw_str = str(raw)
    if address_family == "zigbee" and getattr(message, "who", None) in (1, 2, 13):
        wp = where_param(message)
        candidate = f"{raw_str}#{'#'.join(str(p) for p in wp)}" if wp else raw_str
        if is_zigbee_where(candidate, address_family="zigbee"):
            return candidate
    return raw_str


def is_actuator_where(where: str) -> bool:
    """Whether ``where`` addresses a WHO 4 actuator or split unit rather than a zone or central unit.

    Covers ``Z#N`` / ``Z#0`` / ``0#N`` / ``0#0`` and 3-token ``3#Z#N`` / ``A#B#C`` addresses
    (with or without a trailing ``#4#II`` interface suffix). Any ``#``-prefixed WHO 4 address
    (``#0``, ``#0#0``, ``#0#1..#0#99`` 4-zone central units, ``#Z`` central-routed zones, and
    ``#Z#C`` 4-zone controlled zones) is central-addressed rather than an actuator
    (``own-firmware-oracle findings/bt-termo.md:115-122, 241``), and ``Z#4#II`` is a routed
    zone (note that a 1-digit shorthand ``3#4#1``..``3#4#9`` is normalized as zone 3 behind
    interface ``01``..``09``; wire frames always write two-digit ``#4#01``..``#4#15``).
    Dimensionless ``*#4*Z#N##`` NACKs on nine gateways, cross-polls local zone ``Z`` on
    H4684/MH200, and crashes ``coso`` with ``SIGSEGV`` on MH202 ``010024`` (where
    ``libthermo.so`` ``device_recognition`` also classifies non-``#`` 3-token ``A#B#C`` with
    ``1 <= B <= 99`` and ``1 <= C <= 9`` as local actuator ``B#C``).
    """
    clean = (where or "").strip().removeprefix("4-")
    base, routing, iface = clean.rpartition("#4#")
    if routing and _is_f422_interface(iface):
        clean = base
    if clean.startswith("#"):
        return False
    parts = clean.split("#")
    if len(parts) in (2, 3):
        return all(part.isdigit() for part in parts) and 0 <= int(parts[-1]) <= 9
    return False


def zone_number(where: str) -> str:
    """Keep compound identities intact. Only simple zones lose their leading hash."""
    clean = where.removeprefix("4-")
    return clean if "#" in clean.removeprefix("#") else clean.removeprefix("#")


def controlled_zone_parts(where: str) -> tuple[str, str] | None:
    """Canonical (zone, controller) for a compound WHO 4 zone without routing."""
    match = re.fullmatch(r"#(0?[1-9]|[1-9][0-9])#(0?[1-9]|[1-9][0-9])", where.removeprefix("4-"))
    return (str(int(match[1])), str(int(match[2]))) if match else None


def controlled_zone_address(message: Any) -> str | None:
    """Reassemble the compound identity split across WHERE and its parameters by OWNd."""
    if (zone := four_zone_controlled_zone(message)) is None:
        return None
    return f"#{zone}#{int(_where_params(message)[0])}"


def canonical_thermo_zone(where: str) -> str | None:
    """Return canonical zone ``"1"``..``"99"`` for a WHO=4 address, or ``None`` for central/pumps/probes."""
    clean = str(where).strip().removeprefix("4-")
    if clean == "#0" or clean.startswith("#0#") or is_probe(clean):
        return None
    head = clean.removeprefix("#").split("#", 1)[0]
    if not head.isdigit():
        return None
    zone_int = int(head)
    if not (1 <= zone_int <= 99):
        return None
    return str(zone_int)


def canonical_central_zone(zone: str) -> str:
    """The WHERE of a ``central: true`` entry of ``myhome.yaml``, from its ``zone`` as typed or as stored.

    ``0``, ``00``, ``#0`` and ``#0#0`` are the 99-zone central unit ``#0``; ``N``, ``0N``, ``#N``,
    ``#0#N`` and ``#0#0N`` are a 4-zone central unit at ``#0#N`` (``#0`` 99-zone Central Unit in
    WHO 4; ``#0#1`` to ``#0#96`` on BTicino 4695 hardware per Technical Guide ``U1809C`` pp. 54-55
    and ``LH4695_AM5875_010103.fwz`` ROM, ``#0#1`` to ``#0#99`` in OpenWebNet gateways). An interface written inside the zone (``0#4#01``) is kept
    behind the address (zero-padded to two digits). 2.0.0 put ``#0#`` in front of whatever was typed but ``#0``; what it stored
    for an address typed with the prefix (``#0##0#1``, ``#0##1``, ``#0#01``, ``#0#0``) is read back
    to the same address.
    """
    base, routing, interface = str(zone).rpartition("#4#")
    if routing and base and _is_f422_interface(interface):
        suffix = f"#4#{interface.zfill(2)}"
    else:
        base, suffix = str(zone), ""
    while base.startswith("#0##0"):
        base = base[len("#0#") :]
    tail = base[len("#0#") :].removeprefix("#") if base.startswith("#0#") else base.removeprefix("#")
    if tail.isascii() and tail.isdigit():
        num = int(tail)
        base = "#0" if num == 0 else f"#0#{num}"
    else:
        base = base if base.startswith("#0#") else f"#0#{base}"
    return f"{base}{suffix}"


def split_zone_routing(zone: str, routing: str) -> tuple[str, str]:
    """Separate an inline ``#4#II`` F422 routing suffix from ``zone``."""
    base, sep, iface = zone.rpartition("#4#")
    if sep and base and _is_f422_interface(iface):
        return base, routing or f"#4#{iface.zfill(2)}"
    return zone, routing


def validate_standalone_zones(raw: Any) -> tuple[list[str], bool]:
    """Parse the "standalone thermostats" entry option: zone numbers 1..99 of the local bus.

    Returns ``(zones, is_valid)``: the zones as ``canonical_thermo_zone`` spells them
    (``"2"``, never ``"02"`` or ``"#2"``), sorted, without duplicates; ``is_valid`` is False
    when an item is not a zone (the central unit ``#0``, a probe ``102``, ``0``, an actuator
    ``2#1``, text). A string is split on commas, spaces and newlines.
    """
    if raw is None:
        return [], True
    if isinstance(raw, str):
        items: list[Any] = [item for item in re.split(r"[\s,;]+", raw) if item]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [item for item in raw if str(item).strip()]
    else:
        return [], False
    zones: set[str] = set()
    for item in items:
        text = str(item).strip()
        if not text.isascii() or not text.isdigit() or is_probe(text):
            return [], False
        zone = canonical_thermo_zone(text)
        if zone is None:
            return [], False
        zones.add(zone)
    return sorted(zones, key=int), True


def _is_ascii_uint(value: str) -> bool:
    """Return True when ``value`` consists solely of ASCII decimal digits."""
    return bool(value) and value.isascii() and value.isdigit()


def is_probe(where: str) -> bool:
    """A WHERE of ``PZZ``: probe ``P`` of zone ``ZZ`` (``105``, ``0105``, ``#105``, ``4-105``).

    Only a bare number counts. ``12#1`` is actuator 1 of zone 12, and read
    digit by digit (``121``) it would look like a probe. ``001``..``099`` is
    not a probe but the group of all probes in zone ``ZZ``.
    """
    bare = where.removeprefix("4-").removeprefix("#")
    return _is_ascii_uint(bare) and int(bare) >= 100


def where_param(message: Any) -> list[str]:
    """The ``#``-separated tail of a frame's WHERE, however the OWNd version names it."""
    return getattr(message, "where_param", None) or getattr(message, "_where_param", None) or []


def bus_interface_from_message(message: Any) -> tuple[bool, str | None]:
    """Extract optional F422 ``#4#II`` interface (``00``..``15``) or reject foreign ``where_param``."""
    iface_attr = getattr(message, "interface", None)
    raw_iface = iface_attr if isinstance(iface_attr, str) and iface_attr else None
    raw_params = where_param(message)
    params = [str(p) for p in raw_params] if isinstance(raw_params, (list, tuple)) else []
    if raw_iface is not None:
        if params and not (len(params) == 2 and params[0] == "4"):
            return False, None
        if _is_ascii_uint(raw_iface) and 1 <= len(raw_iface) <= 2 and int(raw_iface) <= 15:
            return True, raw_iface.zfill(2)
        return False, None
    if not params:
        return True, None
    if (
        len(params) == 2
        and params[0] == "4"
        and _is_ascii_uint(params[1])
        and 1 <= len(params[1]) <= 2
        and int(params[1]) <= 15
    ):
        return True, params[1].zfill(2)
    return False, None


def is_external_probe(where: str) -> bool:
    """A probe WHERE of ``N00`` (``100``..``900``): external probe ``N``, as in ``validate.py``.

    The published slave probe is ``[1-8]+[01-99]`` (WHO 4 PDF, "Slave probe temperature
    request"), so ``ZZ`` is never ``00`` there; ``[PL_N]00`` is the external-probe address rule of
    MyHOME_Suite (Encyclopedia ``diagnostics/address-discovery.md``, family ``1004``). The two
    report on different dimensions in the captures: a slave probe ``*#4*303*0*0232##``
    (issue_932), ``*#4*105*0*0296##`` (issue_466); an external probe ``*#4*100*15*1*0253*0001##``
    (a 3455 behind an L4577 on an F454, #308).
    """
    bare = where.removeprefix("4-").removeprefix("#")
    return is_probe(where) and int(bare) <= 900 and int(bare) % 100 == 0


def is_pump(message: Any) -> bool:
    """WHERE ``0#N`` (or ``00#N``): OWNd reports WHERE ``0`` / ``00`` with the pump number as a parameter."""
    return str(getattr(message, "where", None)) in ("0", "00") and bool(where_param(message))


def is_split_unit(message: Any) -> bool:
    """WHERE ``3#Z#N`` or ``Z#N`` under DIMENSION 22: split unit ``N`` of zone ``Z``, not a heating zone.

    "Where= 3#<where actuators>, Where actuators= Z#N = [0-99]#[1-9]" (WHO 4 PDF 1.10.1 /
    1.10.2; Encyclopedia functional/who-4-temperature-control/addressing.md "Split control uses
    the additional prefix ``3#Z#N`` under ``DIMENSION 22``"). OWNd reports ``3#Z#N`` as WHERE
    ``3`` with parameters ``[Z, N]`` and zone 3: read as that zone's, a split unit's report
    created a "Zone 3" on a plant without one. Historical BTicino touchscreens and MH202
    (``010024``, own-firmware-oracle ``findings/thermo-dim22.md:90-93``; Encyclopedia
    ``dimensions.md`` "Historical partial split writes") also use the prefix-less ``Z#N``
    2-token form (e.g. ``*#4*45#1*#22*3**1*1##``), emitting the same SCS ``D1`` telegram on
    MH202; functional WHO 4 DIMENSION 22 is split-unit control only. ``3#4#N`` is split unit
    ``N`` of zone 4 here, not zone 3 behind interface ``N`` (:func:`is_actuator_where`).
    """
    if getattr(message, "dimension", None) != 22:
        return False
    where = str(getattr(message, "where", None) or "")
    params = [str(param) for param in where_param(message)]
    if len(params) >= 3 and params[-2] == "4" and _is_ascii_uint(params[-1]):
        params = params[:-2]
    if where == "3" and len(params) == 2 and all(_is_ascii_uint(param) for param in params):
        return True
    return (
        _is_ascii_uint(where)
        and 1 <= int(where) <= 99
        and len(params) == 1
        and _is_ascii_uint(params[0])
    )


def is_central_thermo_where(message: Any) -> bool:
    """Whether a WHO=4 message's WHERE is central-unit addressed (``#0``, ``#Z``, ``#0#N``), excluding probes."""
    raw = str(getattr(message, "where", None) or "").strip().removeprefix("4-")
    head = raw.removeprefix("#").split("#", 1)[0]
    return raw.startswith("#") and head.isdigit() and not is_probe(head)


def _where_params(message: Any) -> list[str]:
    """:func:`where_param` as strings; nothing for a test double that has no such list."""
    params = where_param(message)
    return [str(param) for param in params] if isinstance(params, (list, tuple)) else []


def _is_f422_interface(value: str) -> bool:
    """Whether ``value`` is a valid F422 bus interface number (``0``..``15`` / ``00``..``15``)."""
    return _is_ascii_uint(value) and 1 <= len(value) <= 2 and int(value) <= 15


def four_zone_central_zone(where: str) -> str | None:
    """Return master zone ``"1"``..``"99"`` for a 4-zone central unit WHERE (``#0#N`` / ``#0#N#4#II``), else ``None``.

    A BTicino 4695 4-zone central unit is configured with base zone ``N`` (``1``..``96`` on
    physical hardware; OpenWebNet gateways accept ``1``..``99``), reporting at ``#0#N``.
    ``#0`` and ``#0#4#II`` (99-zone central unit behind interface ``II``) return ``None``.
    """
    clean = (where or "").strip().removeprefix("4-")
    base, routing, iface = clean.rpartition("#4#")
    if routing and _is_f422_interface(iface):
        clean = base
    if not clean.startswith("#0#"):
        return None
    tail = clean[3:]
    if _is_ascii_uint(tail) and 1 <= int(tail) <= 99:
        return str(int(tail))
    return None


def is_four_zone_central_where(where: str) -> bool:
    """Whether ``where`` addresses a 4-zone central unit (``#0#1``..``#0#99``, optionally ``#4#II``)."""
    return four_zone_central_zone(where) is not None


def four_zone_central_where(message: Any) -> str | None:
    """``#0#N`` when a frame is addressed to a 4-zone central unit (``N`` 1-99), else ``None``.

    OWNd reports ``*4*303*#0#1##`` as WHERE ``#0`` with the parameter ``1`` (and zone 1), so
    the frame's own WHERE read ``#0``: the 99-zone central unit's. ``#0#N#4#II`` is the same
    central unit behind an F422 interface (parameters ``N``, ``4``, ``II``). ``#0#4#II`` (two
    parameters) is not one of them: it is the 99-zone central unit behind interface ``II``.
    """
    if str(getattr(message, "where", None)) != "#0":
        return None
    params = _where_params(message)
    if len(params) == 3 and params[1] == "4" and _is_f422_interface(params[2]):
        params = params[:1]
    if len(params) == 1 and _is_ascii_uint(params[0]) and 1 <= int(params[0]) <= 99:
        return f"#0#{int(params[0])}"
    return None


def central_unit_where(message: Any) -> str | None:
    """``#0`` or ``#0#4#II``: the frame is the 99-zone central unit's own, else ``None``.

    ``#0`` is "Central Unit" in the WHERE table (WHO 4 p. 6), and the only address its
    status flags are published for (``*4*[20-21]*#0##``, ``*4*whatn*#0##``, p. 23-24).
    ``#0#N`` (:func:`four_zone_central_where`) and the general ``0`` are other addresses.
    """
    if str(getattr(message, "where", None)) != "#0":
        return None
    params = _where_params(message)
    if not params:
        return "#0"
    if len(params) == 2 and params[0] == "4" and _is_f422_interface(params[1]):
        return f"#0#4#{params[1].zfill(2)}"
    return None


# Zone operation mode by central unit with its season (WHO 4 p. 65, 1.9.4; p. 9; bt_termo
# D2 04 C2 19/29): 110 / 210 manual, 104 / 204 timed manual, 111 / 211 automatic, 103 / 203 off,
# 102 / 202 protection. The generic 304 / 310 / 311 (p. 9 lists them on the monitor session too)
# are also the command text, and an F455 makes up *4*311*#Z## for a standalone thermostat; the
# live 3550 reported its zone 4 as *4*210*#4##, also in its quarter-hour push, so a central unit
# is still found.
_CENTRAL_ZONE_STATUS_WHATS = frozenset(
    {"110", "210", "104", "204", "111", "211", "103", "203", "102", "202"}
)


def is_actuator_status(message: Any) -> bool:
    """Whether a WHO=4 frame is an actuator status: dimension 20 (WHO 4 p. 7, 1.5.8 p. 22, 1.9.1 p. 62).

    ``*#4*WHERE*20##`` and ``*#4*WHERE*20*V##``, and the write form ``*#4*WHERE*#20*V##`` that an
    F461 shows before the status when an actuator switches (``*#4*2#1*#20*1##``, then
    ``*#4*2#1*20*1##``: f461_actuators_live_2026-10-25).
    """
    if getattr(message, "dimension", None) == 20:
        return True
    fields = str(message).removesuffix("##").split("*")
    return len(fields) > 3 and fields[1] == "#4" and fields[3].removeprefix("#") == "20"


def is_central_unit_actuator_status(message: Any) -> bool:
    """An actuator status with WHERE ``#0`` or ``#0#N``: ``*#4*#0*20*V##``, ``*#4*#0#1*20*V##`` (#944, #994).

    It names no zone and no actuator (OWNd falls back to actuator 1), and a central unit has
    no actuator status of its own: the WHERE of dimension 20 is ``Z#N``, ``Z#0`` or ``0#0``
    (WHO 4 p. 22, p. 62). So it discovers nothing and is delivered to no entity, like the pump
    frames ``0#N``. The same frame from behind an interface (built, no capture holds one:
    ``*#4*#0#4#01*20*1##``, ``*#4*#0#1#4#01*20*1##``) is the same thing.
    """
    return (
        central_unit_where(message) is not None or four_zone_central_where(message) is not None
    ) and is_actuator_status(message)


def is_central_unit_report(message: Any) -> bool:
    """Whether a WHO=4 frame shows that the plant has a central unit.

    ``#0`` and ``#0#N`` are the central unit itself (WHO 4 p. 6, p. 64). A ``#Z`` frame counts
    when it is a dimension or a zone status with its season (WHO 4 p. 65). A generic one does
    not: an F455 puts ``*4*311*#2##`` on its event session after every status of a standalone
    thermostat, on a plant with or without a central unit (live, 2026-11-08).

    An actuator status (dimension 20) does not count on any of these WHEREs. The WHERE of an
    actuator status is ``Z#N``, ``Z#0`` or ``0#0`` (WHO 4 p. 22, p. 62), and the one seen with
    WHERE ``#0`` is an answer to the all-zone request that 2.0.0 sent on an F461 and a
    MyHomeServer1 (``*#4*#0*20##``; the published ``*#4*0#0*20##`` since). An F461 2.0.11 on a plant with no central
    unit answered that request with ``*#4*#0*20*1##`` between the actuator frames of its
    zones (#944), and with the central unit taken as present its standalone zones wrote
    ``*#4*#6*#14*0225*3##``, which nothing answered.
    """
    if not is_central_thermo_where(message) or is_actuator_status(message):
        return False
    raw = str(getattr(message, "where", None) or "").strip().removeprefix("4-")
    if raw.removeprefix("#").split("#", 1)[0] == "0":
        return (
            central_unit_where(message) is not None
            or four_zone_central_where(message) is not None
        )
    params = _where_params(message)
    if params and not (
        (len(params) == 2 and params[0] == "4" and _is_f422_interface(params[1]))
        or is_four_zone_controlled_zone_where(message)
    ):
        return False
    frame = str(message)
    if not frame.startswith("*4*"):
        return True
    what = frame.split("*")[2].split("#", 1)[0]
    return what in _CENTRAL_ZONE_STATUS_WHATS


def central_unit_season(message: Any) -> str | None:
    """The season a central unit's report carries, for the gateway's own bus; else ``None``.

    Its own status (``*4*102*#0##`` heating, ``*4*202*#0##`` conditioning) and its status of one
    of its zones (``*4*110*#3##``, ``*4*203*#4##``): a central unit runs its zones in its own
    season, and its quarter-hour report names only zones, so a gateway that is not asked for
    the central unit's status (an F455) learns the season from those. A frame from behind an
    interface is another bus's central unit. A report with no season (``*4*21*#0##``,
    ``*4*303*#0##``, a dimension) gives ``None``.
    """
    if not is_central_unit_report(message) or thermo_event_interface(message) is not None:
        return None
    season = getattr(message, "season", None)
    return season if isinstance(season, str) else None


def is_four_zone_controlled_zone_where(message: Any) -> bool:
    """Whether ``message`` addresses a zone under a 4-zone central unit (``#Z#C`` / ``#Z#C#4#II``).

    OWNd parses ``*4*110*#3#1##`` and ``*#4*#3#1*14*0180*1##`` as ``where="#3"``,
    ``where_param=["1"]``. The 4695 implements ``#Z#C`` (SCS ``C2``) read-only and drops all
    ``#Z#C`` / ``#Z`` writes (``plant-cu4695.tsv:27,35-36``), so a ``#Z#C`` report must never
    flip ``has_central_unit`` or mark zone ``Z`` as controlled by a 99-zone central unit (#994).
    """
    return four_zone_controlled_zone(message) is not None


def four_zone_controlled_zone(message: Any) -> str | None:
    """Return canonical zone ``"1"``..``"99"`` for a ``#Z#C`` / ``#Z#C#4#II`` frame, else ``None``."""
    raw = str(getattr(message, "where", None) or "").strip().removeprefix("4-")
    if not raw.startswith("#"):
        return None
    zone_digits = raw[1:]
    if not (_is_ascii_uint(zone_digits) and 1 <= int(zone_digits) <= 99):
        return None
    params = _where_params(message)
    if len(params) == 3 and params[1] == "4" and _is_f422_interface(params[2]):
        params = params[:1]
    if len(params) == 1 and _is_ascii_uint(params[0]) and 1 <= int(params[0]) <= 99:
        return str(int(zone_digits))
    return None


def central_report_zone(message: Any) -> str | None:
    """The zone (``"1"``..``"99"``) a 99-zone central unit's own report is about, else ``None``.

    For a frame :func:`is_central_unit_report` accepts whose WHERE is ``#Z``: ``*4*110*#3##``
    and ``*#4*#3*14*0250*1##`` give ``"3"``. ``#0`` / ``#0#N`` (a central unit itself),
    4-zone controlled-zone reports (``#Z#C``, e.g. ``*4*110*#3#1##``), and the generic
    ``*4*310*#Z##`` / ``*4*311*#Z##`` give ``None``.
    """
    if not is_central_unit_report(message) or is_four_zone_controlled_zone_where(message):
        return None
    return canonical_thermo_zone(str(getattr(message, "where", None) or "").strip())


def canonical_point_spelling(where: str) -> str:
    """``0004`` -> ``04``, silently; anything else as typed.

    The pure rewrite behind :func:`canonical_point_where`, for stored spellings
    (registry ids, entry options) that nobody typed in myhome.yaml.
    """
    if len(where) == 4 and _is_ascii_uint(where) and where[:3] == "000" and where[3] != "0":
        return f"{where[1]}{where[3]}"
    return where


def canonical_point_address(address: str) -> str:
    """:func:`canonical_point_spelling` of the WHERE before an optional ``#4#II`` suffix."""
    base, sep, rest = address.partition("#")
    return f"{canonical_point_spelling(base)}{sep}{rest}"


def _parse_who1_f422_interface(raw: Any) -> str | None:
    """Validate an F422 local-bus interface (``1``..``15`` / ``01``..``15``) as two ASCII digits."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return None
    text = str(raw).strip()
    if not _is_ascii_uint(text) or not (1 <= len(text) <= 2):
        return None
    num = int(text)
    if not (1 <= num <= 15):
        return None
    return f"{num:02d}"


def canonicalize_who1_point_where(
    where: Any,
    interface: Any = None,
) -> str | None:
    """Return canonical WHO=1 point-to-point WHERE (with optional ``#4#II``), or ``None``.

    Validates raw ASCII digits before applying :func:`canonical_point_spelling` so
    invalid 4-digit addresses (e.g. ``0016``) are rejected rather than coerced to
    ``16``, and single-digit area broadcasts (e.g. ``4``) are never coerced to
    ``04``. Does not strip ``1-`` prefixes.
    """
    if where is None or isinstance(where, bool) or not isinstance(where, (str, int)):
        return None
    arg_iface: str | None = None
    if interface is not None and not (
        isinstance(interface, str) and interface.strip() == ""
    ):
        arg_iface = _parse_who1_f422_interface(interface)
        if arg_iface is None:
            return None

    raw = str(where).strip()
    if not raw or not raw.isascii() or raw.startswith("#"):
        return None

    base, routing, inline_raw = raw.partition("#4#")
    if routing:
        if inline_raw != inline_raw.strip():
            return None
        inline_iface = _parse_who1_f422_interface(inline_raw)
        if inline_iface is None or (arg_iface is not None and arg_iface != inline_iface):
            return None
        iface: str | None = inline_iface
    else:
        iface = arg_iface

    if not _is_ascii_uint(base) or base == "0" or base in AREA_WHERES:
        return None
    if len(base) == 4:
        if base == "0000" or int(base[:2]) > 10 or int(base[2:]) > 15:
            return None
    elif len(base) != 2:
        return None

    canon = canonical_point_spelling(base)
    return f"{canon}#4#{iface}" if iface is not None else canon


def who1_point_where(message: Any) -> str | None:
    """Return canonical WHO=1 point-to-point WHERE from ``message``, or ``None``.

    Rejects non-WHO=1 frames, ZigBee frames, general/area/group scopes,
    status/dimension requests, foreign ``where_param`` suffixes (including ``#9``),
    and invalid APL or F422 interface values.
    """
    who = getattr(message, "who", None)
    if isinstance(who, bool) or who != 1:
        return None
    if (
        getattr(message, "is_zigbee", False) is True
        or getattr(message, "is_general", False) is True
        or getattr(message, "is_area", False) is True
        or getattr(message, "is_group", False) is True
        or getattr(message, "is_status_request", False) is True
        or getattr(message, "is_dimension_request", False) is True
    ):
        return None
    valid_bus, iface = bus_interface_from_message(message)
    if not valid_bus:
        return None
    return canonicalize_who1_point_where(getattr(message, "where", None), iface)


_LOCAL_BUS_SUFFIX_RE = re.compile(r"4#(0[1-9]|1[1-5])", re.ASCII)
_GROUP_SCOPE_WHERE_RE = re.compile(
    r"#[1-9]\d*(?:#(?:3|4#(?:0[1-9]|1[1-5])))?", re.ASCII
)


def encode_apl_where(
    area: int, point: int, interface: str | int | None = None
) -> str:
    """Encode ``(area, point, interface)`` into canonical OpenWebNet ``WHERE``.

    Uses 2-digit ``APL`` when ``0 <= A <= 9`` and ``1 <= PL <= 9`` (e.g. ``88``,
    ``08``), and 4-digit zero-padded ``AAPL`` whenever ``A == 10`` or ``PL >= 10``
    (e.g. ``0812``, ``0012``, ``1008``, ``1012``), optionally followed by
    ``#4#01``..``#4#09`` or ``#4#11``..``#4#15`` for an F422 local-bus interface.
    """
    if isinstance(area, bool) or not isinstance(area, int) or not (0 <= area <= 10):
        raise ValueError(f"Area A must be an integer in 0..10 (got {area!r})")
    if isinstance(point, bool) or not isinstance(point, int) or not (1 <= point <= 15):
        raise ValueError(f"Point PL must be an integer in 1..15 (got {point!r})")

    if area == 10 or point >= 10:
        base = f"{area:02d}{point:02d}"
    else:
        base = f"{area}{point}"

    if interface is None or (isinstance(interface, str) and interface.strip() == ""):
        return base
    if isinstance(interface, bool):
        raise ValueError(f"Invalid local-bus interface: {interface!r}")
    if isinstance(interface, int):
        iface_int = interface
    elif isinstance(interface, str):
        iface_str = interface.strip()
        if not (_is_ascii_uint(iface_str) and 1 <= len(iface_str) <= 2):
            raise ValueError(f"Invalid local-bus interface: {interface!r}")
        iface_int = int(iface_str)
    else:
        raise ValueError(f"Invalid local-bus interface: {interface!r}")
    if not (1 <= iface_int <= 9 or 11 <= iface_int <= 15):
        raise ValueError(
            f"Local-bus interface must be 01..09 or 11..15 (got {interface!r})"
        )
    return f"{base}#4#{iface_int:02d}"


def parse_apl_where(where: str | None) -> tuple[int, int, str | None] | None:
    """Parse a point-to-point ``WHO = 1`` / ``WHO = 2`` ``WHERE`` into ``(A, PL, interface)``."""
    if not isinstance(where, str):
        return None
    raw = where.strip()
    if not raw or not raw.isascii() or raw.startswith("#"):
        return None
    base, sep, suffix = raw.partition("#")
    if sep:
        if not _LOCAL_BUS_SUFFIX_RE.fullmatch(suffix):
            return None
        iface: str | None = suffix[2:]
    else:
        iface = None
    if not is_apl_address(base):
        return None
    if len(base) == 2:
        return (int(base[0]), int(base[1]), iface)
    return (int(base[:2]), int(base[2:]), iface)


def diagnose_apl_where(raw_where: str) -> tuple[str, dict[str, str]] | None:
    """Return ``(error_key, placeholders)`` for an invalid ``WHO = 1`` / ``2`` point ``WHERE``.

    Returns ``None`` for valid point-to-point strings (including ``0001..0009``, which
    auto-normalize to ``01..09``) or empty strings.
    """
    raw = raw_where.strip()
    if not raw or parse_apl_where(raw) is not None:
        return None
    if _GROUP_SCOPE_WHERE_RE.fullmatch(raw):
        return ("invalid_where_group_or_scope", {})
    if raw.startswith("#"):
        return ("invalid_where_apl", {})

    base, sep, suffix = raw.partition("#")
    if not _is_ascii_uint(base):
        return ("invalid_where_apl", {})
    if sep:
        if not _LOCAL_BUS_SUFFIX_RE.fullmatch(suffix):
            return ("invalid_where_interface", {})
        iface: str | None = suffix[2:]
    else:
        iface = None
    if base in ("0", "00", "100") or len(base) == 1:
        return ("invalid_where_group_or_scope", {})

    if len(base) == 2:
        return ("invalid_where_pl_zero", {"raw": raw})

    if len(base) == 4:
        a = int(base[:2])
        pl = int(base[2:])
        if 0 <= a <= 10 and pl == 0:
            return ("invalid_where_pl_zero", {"raw": raw})
        if 1 <= a <= 9 and 1 <= pl <= 9:
            suggested = encode_apl_where(a, pl, iface)
            return (
                "invalid_where_use_2_digits",
                {"raw": raw, "suggested": suggested, "area": str(a), "point": str(pl)},
            )
        return ("invalid_where_apl_range", {"raw": raw})

    if len(base) == 3:
        if base.startswith("10") and 1 <= int(base[2]) <= 9:
            a, pl = 10, int(base[2])
            suggested = encode_apl_where(a, pl, iface)
            return (
                "invalid_where_use_4_digits",
                {"raw": raw, "suggested": suggested, "area": str(a), "point": str(pl)},
            )
        if 0 <= int(base[0]) <= 9 and 10 <= int(base[1:]) <= 15:
            a, pl = int(base[0]), int(base[1:])
            suggested = encode_apl_where(a, pl, iface)
            return (
                "invalid_where_use_4_digits",
                {"raw": raw, "suggested": suggested, "area": str(a), "point": str(pl)},
            )
        return ("invalid_where_apl", {})

    return ("invalid_where_apl", {})


# A WHO 25 dry contact is ``3`` + its number, [1-201] for the automation interface and Z N
# ([1-9][1-9]) for the alarm / IR one (WHO 25 PDF, WHERE table), so no published WHERE has a
# ``0`` right after the ``3``. An F455 1.0.76 writes contacts 1 and 2 as ``301`` / ``302`` where
# an F461 2.0.11 on the same bus writes ``31`` / ``32`` for the same frame (live 2026-11-18:
# ``*25*31#0*301##`` and ``*25*31#0*31##`` 13 ms apart, both in answer to ``*#25*301##``). Only
# that one padding zero in front of a single digit was captured, so only that is rewritten.
_PADDED_CONTACT_RE = re.compile(r"^30([1-9])((?:#4#(?:0?[0-9]|1[0-5]))?)$")
_SHORT_CONTACT_RE = re.compile(r"^3([1-9])((?:#4#(?:0?[0-9]|1[0-5]))?)$")


def canonical_contact_where(where: str) -> str:
    """``301`` -> ``31`` (WHO 25 dry contact, before an optional ``#4#II`` suffix); anything else as given.

    The spelling of the WHO 25 PDF examples (``*25*31#1*31##`` is contact 1) and of every other
    gateway with a capture (F454, MH200N, MH202: ``31``, ``33``). Both gateways put either
    spelling of the status request on the bus, but an F461 2.0.11 answered the padded request
    ``*#25*301##`` on its command session with NACK (four reads of four, the contact's answer
    ``*25*31#0*31##`` was on the bus) and acknowledged ``*#25*31##``; requests are therefore
    written with this spelling, and an entity keeps the unique id it was created with.
    """
    match = _PADDED_CONTACT_RE.match(str(where))
    return f"3{match[1]}{match[2]}" if match else str(where)


def padded_contact_where(where: str) -> str:
    """``31`` -> ``301`` (F455 padded WHO 25 dry contact, before an optional ``#4#II`` suffix); anything else as given."""
    match = _SHORT_CONTACT_RE.match(str(where))
    return f"30{match[1]}{match[2]}" if match else str(where)


def contact_where_aliases(where: str) -> list[str]:
    """Return both short and F455-padded spellings for a WHO 25 contact, normalizing leading zeros and ``#4#I``."""
    text = str(where)
    base, sep, iface = text.partition("#4#")
    clean_base = base.lstrip("0") or "0" if _is_ascii_uint(base) else base
    valid_iface = bool(sep and _is_ascii_uint(iface) and 1 <= len(iface) <= 2 and int(iface) <= 15)
    clean_iface = iface.zfill(2) if valid_iface else iface
    normalized = f"{clean_base}#4#{clean_iface}" if sep else clean_base
    candidates = [
        text,
        normalized,
        canonical_contact_where(text),
        padded_contact_where(text),
        canonical_contact_where(normalized),
        padded_contact_where(normalized),
    ]
    if valid_iface:
        short_routed = f"{clean_base}#4#{int(iface)}"
        candidates.extend(
            (
                short_routed,
                canonical_contact_where(short_routed),
                padded_contact_where(short_routed),
            )
        )
    return list(dict.fromkeys(candidates))


def normalize_expose_where(
    who: int,
    where: str | int | None,
    address_family: str | None = None,
) -> str:
    """Return canonical WHERE string for an expose binding on ``who``."""
    raw = str(where if where is not None else "").strip()
    if who == 13 or not raw:
        return ""
    if who == 4:
        clean = raw.removeprefix("4-")
        bare = clean.removeprefix("#")
        if is_probe(bare):
            return bare
        return clean
    if who in (1, 2, 14):
        if who in (1, 2) and is_zigbee_where(raw, address_family=address_family):
            return raw
        # OWNd keeps `0004` as typed (OWNd#123); the gateways only accept and
        # report an area-0 point in two digits, so the MyHOME boundary spells
        # it `04` (#147). Silent: the yaml / UI value is validated elsewhere.
        if not raw.isascii():
            return raw
        canon = canonical_point_address(normalize_where(raw) or raw)
        if who in (1, 2):
            base, sep, iface = canon.rpartition("#4#")
            if (
                sep
                and base
                and "#4#" not in base
                and _is_ascii_uint(iface)
                and 1 <= len(iface) <= 2
                and 1 <= int(iface) <= 15
            ):
                return f"{base}#4#{int(iface):02d}"
        return canon
    return raw


def expose_message_where(message: Any) -> str:
    """Extract canonical WHERE string from a received OpenWebNet message for expose matching."""
    who = getattr(message, "who", None)
    raw_where = getattr(message, "where", None)
    if who == 13 or raw_where is None:
        return ""
    raw_str = str(raw_where).strip()
    tail = where_param(message)
    full_str = f"{raw_str}#{'#'.join(str(p) for p in tail)}" if tail else raw_str
    address_family = "zigbee" if getattr(message, "is_zigbee", False) is True else None
    return (
        normalize_expose_where(who, full_str, address_family=address_family)
        if isinstance(who, int)
        else full_str
    )


_THERMO_ACTUATOR_WHERE_RE = re.compile(
    r"^(?:(0?[1-9]|[1-9][0-9])(?:#([1-9]))?|(0?0)#([1-9]))(?:#4#([0-9]{1,2}))?$"
)


def parse_thermo_actuator_where(
    raw: str | int | None, interface: str | None = None
) -> tuple[str, str, str | None, str | None]:
    """Parse and normalize a WHO=4 thermo actuator WHERE address.

    Accepts ``Z`` (``1``..``99``), ``Z#N`` (``Z=1..99``, ``N=1..9``), or a zone-0
    circulation pump ``0#N`` (``N=1..9``, also accepting ``00#N`` normalized to
    ``0#N``), each with an optional F422 bus routing suffix ``#4#IF``
    (``00``..``15``) or ``interface`` parameter. Rejects bare zone 0 (``0`` /
    ``00``), all-actuators selectors (``0#0`` / ``Z#0``), central units
    (``#0`` / ``#0#N``), and temperature probes (``>= 100``).

    Returns ``(normalized_where, zone_str, actuator_or_none, normalized_interface)``.
    """
    if raw is None or isinstance(raw, bool) or isinstance(interface, bool):
        raise ValueError("Invalid WHO=4 thermo actuator WHERE address")
    clean = str(raw).strip().removeprefix("4-")
    match = _THERMO_ACTUATOR_WHERE_RE.fullmatch(clean)
    if match is None:
        raise ValueError(f"Invalid WHO=4 thermo actuator WHERE address: {raw!r}")

    if match.group(3) is not None:
        zone_str = "0"
        actuator: str | None = match.group(4)
    else:
        zone_str = str(int(match.group(1)))
        actuator = match.group(2)
    emb_if_raw = match.group(5)
    emb_if: str | None = None
    if emb_if_raw is not None:
        emb_int = int(emb_if_raw)
        if emb_int > 15:
            raise ValueError(f"Invalid F422 bus interface: {emb_if_raw!r}")
        emb_if = f"{emb_int:02d}"

    arg_if: str | None = None
    if interface is not None and str(interface).strip() != "":
        if_clean = str(interface).strip()
        if not if_clean.isdigit() or int(if_clean) > 15:
            raise ValueError(f"Invalid F422 bus interface: {interface!r}")
        arg_if = f"{int(if_clean):02d}"

    if emb_if is not None and arg_if is not None and emb_if != arg_if:
        raise ValueError(
            f"Conflicting F422 bus interface in WHERE ({emb_if}) and interface ({arg_if})"
        )

    norm_if = arg_if if arg_if is not None else emb_if
    norm_where = f"{zone_str}#{actuator}" if actuator is not None else zone_str
    return norm_where, zone_str, actuator, norm_if


def is_thermo_pump_where(raw: str | int | None, interface: str | None = None) -> bool:
    """Return True if ``raw`` is a valid WHO=4 zone-0 circulation pump address (``0#1``..``0#9``)."""
    try:
        _nw, zone_str, actuator, _if = parse_thermo_actuator_where(raw, interface)
    except ValueError:
        return False
    return zone_str == "0" and actuator is not None


def _extract_pump_where_target(message: Any) -> tuple[str, str | None] | None:
    """Return ``(pump_num, interface)`` if ``message`` addresses pump ``0#1``..``0#9`` (optionally ``#4#IF``)."""
    who = getattr(message, "who", None)
    if isinstance(who, (int, str)) and str(who) != "4":
        return None
    if is_central_thermo_where(message) or not is_pump(message):
        return None
    raw_tail = [str(p) for p in where_param(message)]
    if len(raw_tail) == 3 and raw_tail[1] == "4":
        base_tail = [raw_tail[0]]
        raw_if: str | None = raw_tail[2]
    elif len(raw_tail) == 1:
        base_tail = raw_tail
        raw_if = None
    else:
        return None
    pump_tok = base_tail[0]
    if not _is_ascii_uint(pump_tok) or len(pump_tok) != 1 or not (1 <= int(pump_tok) <= 9):
        return None
    if raw_if is None:
        iface = thermo_event_interface(message)
        if iface is not None:
            if not _is_ascii_uint(iface) or len(iface) > 2 or int(iface) > 15:
                return None
            return str(int(pump_tok)), f"{int(iface):02d}"
        return str(int(pump_tok)), None
    if not _is_ascii_uint(raw_if) or len(raw_if) > 2 or int(raw_if) > 15:
        return None
    return str(int(pump_tok)), f"{int(raw_if):02d}"


def thermo_pump_dim20_target(message: Any) -> tuple[str, str | None] | None:
    """Return ``(pump_num, interface)`` for a WHO=4 Dimension 20 pump frame (``0#1``..``0#9``).

    Matches status reports (``*#4*0#1*20*1##``) and write echoes (``*#4*0#1*#20*1##``),
    optionally behind an F422 bus interface (``*#4*0#1#4#01*20*1##``). Strictly rejects
    central-unit addresses (``#0``, ``#0#1``), all-actuators selectors (``0#0``),
    non-pump zone actuators (``1#1``..``99#9``), and out-of-range pumps or interfaces.
    """
    if getattr(message, "dimension", None) != 20:
        return None
    return _extract_pump_where_target(message)


def thermo_pump_call_info(
    message: Any,
) -> tuple[bool, int | None, str | None, str | None] | None:
    """Parse WHO=4 circulation-pump demand calls (``WHAT 4001`` / ``4002``).

    Works on both OWNd 2.0.2 (raw ``_what`` / ``_what_param``) and OWNd#190+
    (typed ``message_type == "pump_call"``).

    Returns ``(active, calling_zone, pump, interface)`` or ``None`` if not a pump call:
    - ``*4*4001#5*0#1##`` -> ``(True, 5, "1", None)``
    - ``*4*4002#5*0#1##`` -> ``(False, 5, "1", None)``
    - ``*4*4002*5##`` -> ``(False, 5, None, None)`` (zone-level release, all pumps on bus)
    - ``*4*4002*0#1##`` -> ``(False, None, "1", None)`` (pump-level release)
    - ``*4*4001#5*0#1#4#01##`` -> ``(True, 5, "1", "01")``
    """
    who = getattr(message, "who", None)
    if isinstance(who, (int, str)) and str(who) != "4":
        return None
    if getattr(message, "dimension", None) is not None:
        return None
    if is_central_thermo_where(message):
        return None

    active: bool | None = None
    msg_type = getattr(message, "message_type", None)
    if msg_type == "pump_call":
        raw_active = getattr(message, "pump_call_active", None)
        if isinstance(raw_active, bool):
            active = raw_active
    if active is None:
        raw_what = getattr(message, "what", None)
        if raw_what is None:
            raw_what = getattr(message, "_what", None)
        what_str = str(raw_what) if raw_what is not None else ""
        if what_str == "4001":
            active = True
        elif what_str == "4002":
            active = False
        else:
            return None

    pump: str | None = None
    iface: str | None = None
    pump_target = _extract_pump_where_target(message)
    if pump_target is not None:
        pump, iface = pump_target
    elif is_pump(message):
        # Frame explicitly addressed ``0#...`` but failed pump/interface validation (e.g. ``0#0`` or ``0#1#4#99``).
        return None
    else:
        ok_if, iface = bus_interface_from_message(message)
        if not ok_if:
            return None
        raw_pump = getattr(message, "pump", None)
        if (
            isinstance(raw_pump, int)
            and not isinstance(raw_pump, bool)
            and 1 <= raw_pump <= 9
        ):
            pump = str(raw_pump)

    what_params = (
        getattr(message, "what_param", None)
        or getattr(message, "_what_param", None)
        or []
    )
    if what_params and pump is None:
        # Pump-addressed calls (``4001#Z`` / ``4002#Z``) require a valid pump WHERE (``0#1``..``0#9``);
        # malformed frames like ``*4*4002#5*6##`` or ``*4*4002#5*0##`` must not become bus-wide releases.
        return None
    calling_zone: int | None = None
    if hasattr(message, "calling_zone"):
        raw_cz = message.calling_zone
        if raw_cz is not None:
            if not (isinstance(raw_cz, int) and not isinstance(raw_cz, bool) and 1 <= raw_cz <= 99):
                return None
            calling_zone = raw_cz
        elif what_params:
            # OWNd#190+ explicitly rejected a malformed WHAT parameter (e.g. ``4001#1#2`` or
            # ``4001#001``) by leaving ``calling_zone = None``; reject the frame rather than
            # falling back to ``what_params[0]`` or misreading ``4002`` as a pump-wide release.
            return None
    elif what_params:
        if len(what_params) != 1:
            return None
        tok = str(what_params[0])
        if not (_is_ascii_uint(tok) and len(tok) <= 2 and 1 <= int(tok) <= 99):
            return None
        calling_zone = int(tok)
    elif pump is None and not active:
        # Broadcast release form ``*4*4002*Z##`` (or ``*4*4002*Z#4#II##``) puts Z in WHERE;
        # ``thermo_zone_sensor_target`` enforces the same 1-2 digit bare-zone grammar as OWNd#190+.
        zone_target = thermo_zone_sensor_target(message)
        if zone_target is not None:
            calling_zone = int(zone_target[0])

    if pump is None and (active or calling_zone is None):
        return None
    return active, calling_zone, pump, iface


def thermo_event_interface(message: Any) -> str | None:
    """Return normalized 2-digit F422 interface from a WHO=4 event, or ``None``."""
    raw_if = getattr(message, "interface", None)
    if not isinstance(raw_if, (str, int)) or isinstance(raw_if, bool) or not str(raw_if):
        return None
    if_str = str(raw_if)
    return if_str.zfill(2) if if_str.isdigit() else if_str


_DIM20_ACTIVE_CODES = frozenset({1, 2, 6, 7, 8, 9, 10, 11, 12, 18, 19, 20, 21, 22})
_DIM20_INACTIVE_CODES = frozenset({0, 3, 4, 5, 13, 14, 15, 16, 17, 100})
_FAN_ACTIVE_CODES = frozenset({6, 7, 8, 9})
_FAN_INACTIVE_CODES = frozenset({5, 14, 15, 16})
_FAN_SPEED_BY_CODE: dict[int, int] = {6: 1, 7: 2, 8: 3}


def _decode_thermo_output_code(
    code: int,
) -> tuple[bool, bool | None, int | None] | None:
    """Decode a WHO=4 Dimension 19/20 output code into ``(is_active, fan_on, fan_speed)``.

    Gateway firmware support matrix (5 inspected gateways):
    - Discrete ``0..13``: ``MH200N`` (``010108``), ``F454`` (``020051``), ``MH202``
      (``010024``), ``MyHomeServer1`` (``028206``), and ``F461`` (``020011``) across
      Dimension 19 and Dimension 20 (including ``9`` on Dimension 19).
    - Expanded discrete ``0..22``: ``MyHomeServer1`` (``028206``) and ``F461``
      (``020011``) across Dimension 19, Dimension 20, and ``#20``.
    - Proportional 0-10 V ``100..200`` (``0%..100%``, SCS ``0x80..0xE4`` as ``100 + pct``):
      unsupported on ``MH200N`` (``010108``); emulator-verified on Dimension 20 only on
      ``F459`` (``020105``) and ``MH202`` (``010024``); ``F454`` (``020051``) is
      Dimension 20 only by firmware reading, not observed on the emulator (the emulated
      ``020051`` image emitted nothing on inbound ``$17B7...``, including the
      ``17B40230F9`` control frame); supported on Dimension 19, Dimension 20, and
      ``#20`` on ``MyHomeServer1`` (``028206``) and ``F461`` (``020011``). Short 4-byte
      inbound ``$17B7<DST>3<ACT><VAL>\r`` (2-digit UART PIC) /
      ``$017B7<DST>3<ACT><VAL>\r`` (3-digit RPMsg PIC on ``F461``) translates
      to Dimension 20 (``*#4*Z#N*20*...##``) only (``$04B7...`` is an outbound prefix);
      Dimension 19 ``100..200`` on ``MyHomeServer1`` ``028206`` / ``F461`` ``020011``
      comes only from extended 8-byte zone valve replies
      ``D2 <Z> 03 04 13 <HV> <CV> 00`` (``$18D2...`` / ``$018D2...``) in firmware
      disassembly/emulation with no live capture yet. Live ``MyHomeServer1``
      (``2.87.13``) captures cover ``#908`` (``100``) and ``#949`` / ``#952``
      (``100, 120..200``, including the full 221-frame heating ramp on ``F430V10`` /
      ``F459``); ``10..16`` and ``17..22`` are firmware-verified without a live capture
      yet.

    Per-code semantics:
    - ``0, 3, 4``: valve/actuator OFF, Closed, Stop -> ``(False, None, None)``
      (``MyHomeServer1`` ``bt_thermo_manager`` active bitmask marks ``4`` active,
      but ``MyHOME`` keeps ``4`` = 3-point motorized valve Stop inactive so stopped
      valves report ``HVACAction.IDLE``)
    - ``1, 2``: valve/actuator ON, Opened -> ``(True, None, None)``
    - ``5``: fan-coil OFF -> ``(False, False, None)``
    - ``6, 7, 8``: fan-coil ON at speed 1..3 -> ``(True, True, 1..3)``
    - ``9``: fan-coil ON in Auto speed -> ``(True, True, None)``
    - ``10, 11, 12``: active discrete output per ``MyHomeServer1``
      ``bt_thermo_manager`` bitmask (no fan state claimed) -> ``(True, None, None)``
    - ``13, 17``: inactive discrete output per ``MyHomeServer1``
      ``bt_thermo_manager`` bitmask (no fan state claimed) -> ``(False, None, None)``
    - ``14, 15, 16``: extended fan-coil OFF speeds 1..3 (``MyHomeServer1``/``F461``)
      -> ``(False, False, None)``
    - ``18..22``: active discrete output per ``MyHomeServer1``
      ``bt_thermo_manager`` bitmask (no fan state claimed) -> ``(True, None, None)``
    - ``100``: proportional 0-10 V output at 0% (OFF / stopped) -> ``(False, None, None)``
    - ``101..200``: proportional 0-10 V output at 1%..100% (active)
      -> ``(True, None, None)``
    - ``< 0``, ``23..99``, ``> 200``: unassigned -> ``None`` (note: for out-of-table
      SCS bytes on Dimension 19, emulated ``MyHomeServer1`` ``028206`` and ``F461``
      ``020011`` emit an empty field such as ``*#4*1*19*0*##``, for which
      :func:`thermo_dim19_status` returns ``None``)
    """
    if code in _DIM20_ACTIVE_CODES:
        return (
            True,
            True if code in _FAN_ACTIVE_CODES else None,
            _FAN_SPEED_BY_CODE.get(code),
        )
    if 101 <= code <= 200:
        return (True, None, None)
    if code in _DIM20_INACTIVE_CODES:
        return (
            False,
            False if code in _FAN_INACTIVE_CODES else None,
            None,
        )
    return None


def thermo_event_zone(message: Any) -> str | None:
    """Return zone ``"1"``..``"99"`` of a WHO=4 event or command, or ``None`` for pumps/probes/split units/99-zone central.

    For a 4-zone central unit (``#0#1``..``#0#99``), returns its master zone ``"1"``..``"99"``
    so master-zone output sensors stay routed to ``#0#N`` OFF events; ``#0``, ``#0#0``, and
    out-of-range ``#0#100+`` return ``None``.
    """
    raw_where = str(getattr(message, "where", None) or "")
    if is_pump(message) or is_probe(raw_where) or is_split_unit(message):
        return None
    raw_clean = raw_where.strip().removeprefix("4-")
    if raw_clean.startswith("#") and _is_ascii_uint(raw_clean[1:]) and int(raw_clean[1:]) == 0:
        central = four_zone_central_where(message)
        return four_zone_central_zone(central) if central is not None else None
    zone = getattr(message, "zone", None)
    if isinstance(zone, int) and not isinstance(zone, bool) and 1 <= zone <= 99:
        return str(zone)
    bare = raw_where.removeprefix("4-").removeprefix("#")
    if bare.isdigit() and 1 <= int(bare) <= 99:
        return str(int(bare))
    return None


def thermo_zone_sensor_target(message: Any) -> tuple[str, str | None] | None:
    """Return ``(zone, interface)`` for a point WHO=4 zone temperature/humidity report, else ``None``.

    Accepts bare zone master-probe addresses ``Z`` (``1 <= Z <= 99``, 1-2 digits) and
    F422-routed zone addresses ``Z#4#II`` (``00 <= II <= 15``) on non-write frames.
    Rejects ``#DIM`` writes (``is_dimension_writing``), central-unit addresses
    (``#0``, ``#0#C``, ``#Z``), all-probes-in-zone selectors (``001..099``),
    actuator/split addresses (``Z#N``, ``Z#N#4#II``, ``3#Z#N``), pumps (``0#N``),
    and standalone probes (``>= 100``).
    """
    raw_where = getattr(message, "where", None)
    where_str = str(raw_where).strip().removeprefix("4-") if raw_where is not None else ""
    if (
        getattr(message, "is_dimension_writing", False) is True
        or is_central_thermo_where(message)
        or (
            where_str != ""
            and (len(where_str.split("#", 1)[0]) > 2 or is_actuator_where(where_str))
        )
        or (zone := thermo_event_zone(message)) is None
    ):
        return None
    wp = where_param(message)
    if not wp:
        iface = thermo_event_interface(message)
        return (
            (zone, f"{int(iface):02d}")
            if iface is not None and _is_ascii_uint(iface) and int(iface) <= 15
            else (zone, None)
            if iface is None
            else None
        )
    if (
        len(wp) == 2
        and str(wp[0]) == "4"
        and (iface := thermo_event_interface(message)) is not None
        and _is_ascii_uint(iface)
        and int(iface) <= 15
    ):
        return (zone, f"{int(iface):02d}")
    return None


def thermo_event_actuator(message: Any) -> str:
    """Return actuator id ``"0"``..``"9"`` (default ``"1"``) of a WHO=4 Dimension 20 frame."""
    act = getattr(message, "actuator", None)
    if act is not None and str(act).isdigit():
        return str(int(str(act)))
    return "1"


def automation_dim10_info(message: Any) -> int | None:
    """Return the 4th parameter (``SHUTTER_INFO``) of a WHO=2 Dimension 10 reply, or ``None``.

    Format: ``*#2*WHERE*10*STATUS*LEVEL*PRIO*INFO##`` (e.g. ``0`` / ``15`` normal/unlocked,
    ``12`` / ``13`` disabled/locked, ``14`` command not executed).
    """
    who = getattr(message, "who", None)
    if isinstance(who, bool) or str(who) != "2":
        return None
    if (
        getattr(message, "is_translation", False) is True
        or isinstance(message, OWNCommand)
        or getattr(message, "dimension", None) != 10
    ):
        return None
    vals = getattr(message, "dimension_value", None)
    if not isinstance(vals, (list, tuple)) or len(vals) < 4:
        return None
    raw_info = vals[3]
    if raw_info is None or isinstance(raw_info, bool):
        return None
    info_str = str(raw_info).strip()
    if len(info_str) > 10 or not _is_ascii_uint(info_str):
        return None
    return int(info_str)



def thermo_dim20_status(message: Any) -> tuple[bool, bool | None, int | None] | None:
    """Return ``(is_active, fan_on, fan_speed)`` for a WHO=4 Dimension 20 event or ``#20`` write.

    Decodes ``dimension_value[0]`` directly before delegating to ``OWNd`` because:
    - ``#20`` writes (``OWNCommand``) do not expose ``.is_active()``.
    - ``OWNd <= 2.0.0b14`` treats every Dimension 20 value ``>= 6`` (including
      ``100`` = 0% proportional 0-10 V OFF and ``14..16`` = extended fan-coil OFF
      speeds) as ``is_active = True, fan_on = True`` (#908).
    - ``OWNd`` ``b2a1f9ee`` returned ``None`` for ``10..13`` and ``17..22``;
      ``OWNd#178`` (``549da04``) subsequently adopted the same ``MyHomeServer1``
      ``bt_thermo_manager`` active/inactive bitmask (``13, 17`` inactive;
      ``10..12, 18..22`` active, no fan claim) so both decoders agree across all
      codes ``0..999``.

    Falls back to ``message.is_active()`` only for unit-test mocks without a
    ``dimension_value`` sequence.
    """
    who = getattr(message, "who", None)
    if isinstance(who, (int, str)) and str(who) != "4":
        return None
    if getattr(message, "dimension", None) != 20:
        return None
    is_action = getattr(message, "message_type", None) == "hvac_action"
    if not is_action and not isinstance(message, OWNCommand):
        return None
    vals = getattr(message, "dimension_value", None)
    if isinstance(vals, (list, tuple)):
        if not vals:
            return None
        first = str(vals[0])
        if not _is_ascii_uint(first):
            return None
        return _decode_thermo_output_code(int(first))
    if is_action and callable(getattr(message, "is_active", None)):
        raw_fan_on = getattr(message, "fan_on", None)
        raw_speed = getattr(message, "fan_speed", None)
        fan_on = raw_fan_on if isinstance(raw_fan_on, bool) else None
        speed = (
            raw_speed
            if isinstance(raw_speed, int) and not isinstance(raw_speed, bool)
            else None
        )
        return (bool(message.is_active()), fan_on, speed)
    return None


def thermo_dim20_is_active(message: Any) -> bool | None:
    """Return actuator active state for a WHO=4 Dimension 20 event or ``#20`` write, or ``None``.

    On ``MyHomeServer1`` (``bt_thermo_manager``), toggling a Towel Warmer in Home + Control,
    running a ``BNTR`` Scenario, or reverting an unauthorized write broadcasts a Dimension 20
    *write* frame (``*#4*Z#N*#20*1##`` / ``*#4*Z#N*#20*0##``, parsed by ``OWNd`` as
    :class:`OWNHeatingCommand` with ``dimension == 20`` and non-empty ``dimension_value``)
    while the physical ``F430`` actuator only emits ``*#4*Z#N*20*VAL##`` when polled.
    Dimension 20 status *requests* (``*#4*Z#N*20##``) have an empty ``dimension_value``
    and return ``None``.
    """
    status = thermo_dim20_status(message)
    return status[0] if status is not None else None


def thermo_output_level(code: int) -> int | None:
    """Return ``0..100`` percentage for a WHO=4 proportional 0-10 V code ``100..200``, else ``None``."""
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    if 100 <= code <= 200:
        return code - 100
    return None


def thermo_dim20_level(message: Any) -> int | None:
    """Return ``0..100`` percentage for a WHO=4 Dimension 20 event or ``#20`` write carrying ``100..200``, else ``None``."""
    who = getattr(message, "who", None)
    if isinstance(who, (int, str)) and str(who) != "4":
        return None
    if getattr(message, "dimension", None) != 20:
        return None
    is_action = getattr(message, "message_type", None) == "hvac_action"
    if not is_action and not isinstance(message, OWNCommand):
        return None
    vals = getattr(message, "dimension_value", None)
    if not isinstance(vals, (list, tuple)) or not vals:
        return None
    first = str(vals[0])
    if not _is_ascii_uint(first):
        return None
    return thermo_output_level(int(first))


def thermo_dim20_actuator_target(
    message: Any,
) -> tuple[str, str, str | None] | None:
    """Return ``(zone, actuator, interface)`` for a point WHO=4 Dimension 20 actuator frame.

    Requires an explicit actuator token ``Z#N`` (``1 <= Z <= 99`` and ``1 <= N <= 9``,
    with an optional 2-digit F422 interface ``#4#00``..``#4#15``; ``WHO_4.pdf`` 1.5.8
    p. 22 defines ``Z#N``, ``Z#0``, ``0#0`` for Dimension 20, never bare ``Z``). Rejects
    bare zone addresses (``Z``, ``Z#4#II``), central-unit addresses (``#0``, ``#0#C``,
    ``#Z``), pumps (``0#N``), probes (``>= 100``), all-actuators selectors (``Z#0``),
    out-of-range actuators (``> 9``), 3-token split addresses (``3#Z#N``), and invalid
    interfaces.
    """
    if is_central_thermo_where(message):
        return None
    zone = thermo_event_zone(message)
    if zone is None:
        return None
    raw_tail = [str(p) for p in where_param(message)]
    if len(raw_tail) == 3 and raw_tail[1] == "4":
        base_tail = [raw_tail[0]]
        raw_if: str | None = raw_tail[2]
    else:
        base_tail = raw_tail
        raw_if = None
    if len(base_tail) != 1:
        return None
    iface = thermo_event_interface(message)
    if raw_if is not None and iface is None:
        iface = raw_if.zfill(2) if _is_ascii_uint(raw_if) else raw_if
    if iface is not None and (not _is_ascii_uint(iface) or int(iface) > 15):
        return None
    if not _is_ascii_uint(base_tail[0]):
        return None
    act_int = int(base_tail[0])
    if not (1 <= act_int <= 9):
        return None
    return (zone, str(act_int), f"{int(iface):02d}" if iface is not None else None)


def thermo_dim20_whole_zone_target(message: Any) -> bool:
    """Whether a WHO=4 Dimension 20 frame addresses a whole zone.

    The all-actuators selector ``Z#0``, or the bare zone ``Z`` (what the whole-zone thermo switch
    writes; OWNd reports actuator 1 for it), each also behind an F422 interface (``#4#00``..
    ``#4#15``). Every other WHERE that :func:`thermo_dim20_actuator_target` rejects (a 3-token
    address such as ``3#1#2``, an interface out of range) is neither a zone nor one actuator.
    """
    if is_central_thermo_where(message) or thermo_event_zone(message) is None:
        return False
    tail = [str(p) for p in where_param(message)]
    if len(tail) >= 2 and tail[-2] == "4":
        if not _is_ascii_uint(tail[-1]) or int(tail[-1]) > 15:
            return False
        tail = tail[:-2]
    return tail in ([], ["0"])


def thermo_dim19_status(
    message: Any,
) -> tuple[bool | None, bool | None, bool | None, bool | None, bool | None, int | None] | None:
    """Return ``(cooling_active, heating_active, zone_active, cooling_fan_on, heating_fan_on, fan_speed)``.

    Decodes WHO=4 Dimension 19 (``*#4*WHERE*19*CV*HV##``) directly via
    :func:`_decode_thermo_output_code` so proportional 0-10 V 0% OFF (``100``) and
    ``MyHomeServer1``/``F461`` extended fan-coil OFF states (``14..16``) are not
    misclassified as active heating/cooling fans by ``OWNd <= 2.0.0b14`` (#908),
    ``10..13`` and ``17..22`` follow the ``MyHomeServer1`` ``bt_thermo_manager``
    bitmask in alignment with ``OWNd#178`` (``549da04``; older ``OWNd``
    ``b2a1f9ee`` returned ``None``), and active fan speed is preserved across both
    the heating (``HV``) and cooling (``CV``) sides.

    When ``bt_termo`` emits a single empty field for an unmapped SCS byte
    (``*#4*Z*19**1##`` or ``*#4*Z*19*0*##``, ``findings/bt-termo.md`` QUIRK-03),
    the populated side is decoded independently while the empty side stays ``None``;
    ``zone_active`` is ``True`` if the populated side is active and ``None``
    otherwise (never claiming the zone is idle while the other side is unknown).
    Both-empty frames or an explicit unrecognized non-empty code still return
    ``None``. Falls back to ``message.is_active()`` only for unit-test mocks
    without a ``dimension_value`` sequence.
    """
    who = getattr(message, "who", None)
    if isinstance(who, (int, str)) and str(who) != "4":
        return None
    if (
        getattr(message, "dimension", None) != 19
        or getattr(message, "message_type", None) != "hvac_action"
    ):
        return None
    vals = getattr(message, "dimension_value", None)
    if isinstance(vals, (list, tuple)):
        if len(vals) < 2:
            return None
        raw_c = str(vals[0])
        raw_h = str(vals[1])
        c_is_uint = _is_ascii_uint(raw_c)
        h_is_uint = _is_ascii_uint(raw_h)
        if c_is_uint and h_is_uint:
            c_dec = _decode_thermo_output_code(int(raw_c))
            h_dec = _decode_thermo_output_code(int(raw_h))
            if c_dec is None or h_dec is None:
                return None
            fan_speed = (
                h_dec[2]
                if h_dec[1] is True
                else c_dec[2]
                if c_dec[1] is True
                else None
            )
            return (
                c_dec[0],
                h_dec[0],
                bool(c_dec[0] or h_dec[0]),
                c_dec[1],
                h_dec[1],
                fan_speed,
            )
        if raw_c == "" and h_is_uint:
            h_dec = _decode_thermo_output_code(int(raw_h))
            if h_dec is None:
                return None
            fan_speed = h_dec[2] if h_dec[1] is True else None
            return (
                None,
                h_dec[0],
                True if h_dec[0] else None,
                None,
                h_dec[1],
                fan_speed,
            )
        if raw_h == "" and c_is_uint:
            c_dec = _decode_thermo_output_code(int(raw_c))
            if c_dec is None:
                return None
            fan_speed = c_dec[2] if c_dec[1] is True else None
            return (
                c_dec[0],
                None,
                True if c_dec[0] else None,
                c_dec[1],
                None,
                fan_speed,
            )
        return None
    if callable(getattr(message, "is_active", None)):
        raw_cfan = getattr(message, "cooling_fan_on", None)
        raw_hfan = getattr(message, "fan_on", None)
        raw_cspeed = getattr(message, "cooling_fan_speed", None)
        raw_hspeed = getattr(message, "fan_speed", None)
        c_fan = raw_cfan if isinstance(raw_cfan, bool) else None
        h_fan = raw_hfan if isinstance(raw_hfan, bool) else None
        c_speed = (
            raw_cspeed
            if isinstance(raw_cspeed, int) and not isinstance(raw_cspeed, bool)
            else None
        )
        h_speed = (
            raw_hspeed
            if isinstance(raw_hspeed, int) and not isinstance(raw_hspeed, bool)
            else None
        )
        speed = h_speed if h_fan is True else c_speed if c_fan is True else h_speed
        c_act = bool(message.is_cooling())
        h_act = bool(message.is_heating())
        z_act = bool(message.is_active() or c_act or h_act or c_fan or h_fan)
        return (c_act, h_act, z_act, c_fan, h_fan, speed)
    return None

_TRIGGER_COMMAND_RE = re.compile(
    r"^\*(?:[0-9]+\*[0-9#]+\*[0-9#]+|#[0-9]+\*[0-9#]+\*#[0-9]+(?:\*[0-9#]+)+)##$"
)


def validate_thermo_trigger_command(raw: str | None) -> str:
    """Validate an OpenWebNet command frame used to trigger a thermo switch."""
    if not isinstance(raw, str):
        raise ValueError("OpenWebNet command must be a string")
    frame = raw.strip()
    if not frame.startswith("*") or not frame.endswith("##"):
        raise ValueError("OpenWebNet command must start with '*' and end with '##'")
    if frame.startswith("*#*"):
        raise ValueError("ACK/NACK frames cannot be used as trigger commands")
    if frame.startswith("*#") and "*#" not in frame[2:]:
        raise ValueError(
            "OpenWebNet status request cannot be used as a write/trigger command"
        )
    from .frame_safety import evaluate_blanket_crash_safety
    from .services import services_has_dimension_22_detector

    verdict = evaluate_blanket_crash_safety(frame)
    if verdict.blocked or not verdict.valid:
        if verdict.severity == "crash":
            if verdict.rule_id == "who4_dim22_no_actuator":
                if services_has_dimension_22_detector():
                    detail = "only the split-unit write *#4*3#Z#N*#22*MOD*SP*VEL*SWING## is accepted"
                else:
                    detail = (
                        "the installed OWNd (< 2.0.0b12) cannot tell the split-unit write "
                        "*#4*3#Z#N*#22*MOD*SP*VEL*SWING## from the crash forms, so every "
                        "Dimension 22 write is refused"
                    )
                raise ValueError(
                    "WHO=4 Dimension 22 in this form crashes the gateway's thermostat daemon; "
                    + detail
                )
            raise ValueError(f"Refusing OpenWebNet trigger command {frame}: {verdict.reason}")
        raise ValueError(f"Invalid OpenWebNet command frame: {frame}")
    if not _TRIGGER_COMMAND_RE.fullmatch(frame):
        raise ValueError(f"Invalid OpenWebNet command frame: {frame}")
    try:
        parsed = OWNCommand.parse(frame)
    except Exception as err:  # pragma: no cover - defensive against future OWNd changes
        raise ValueError(f"Invalid OpenWebNet command frame: {frame}") from err
    if parsed is None or not parsed.is_valid:
        raise ValueError(f"Invalid OpenWebNet command frame: {frame}")
    return frame


def message_is_broadcast_where(message: Any) -> bool:
    """Return True when ``message`` carries an anonymous/broadcast WHERE (``0`` or ``00``, optionally ``#4#IF``)."""
    raw = getattr(message, "where", None)
    if not raw:
        return getattr(message, "is_general", False) is True
    clean = str(raw).split("-")[-1]
    return not clean.startswith("#") and clean.split("#")[0] in ("0", "00")


def parse_who22_zone_where(raw: str) -> str | None:
    """Parse a WHO=22 speaker/zone-control WHERE (``3#A#P`` or ``5#3#A#P``) into ``EA``.

    Both ``A`` and ``P`` are single ASCII digits ``0``..``9``; broadcast ``0#0``
    (``3#0#0`` / ``5#3#0#0``) is rejected and returns ``None``.
    """
    text = raw.strip()
    parts = text.split("#")
    if len(parts) == 3 and parts[0] == "3":
        area_tok, point_tok = parts[1], parts[2]
    elif len(parts) == 4 and parts[0] == "5" and parts[1] == "3":
        area_tok, point_tok = parts[2], parts[3]
    else:
        return None
    if (
        len(area_tok) == 1
        and len(point_tok) == 1
        and _is_ascii_uint(area_tok)
        and _is_ascii_uint(point_tok)
        and not (area_tok == "0" and point_tok == "0")
    ):
        return f"{area_tok}{point_tok}"
    return None


def who22_event_zone(message: Any) -> str | None:
    """Extract canonical two-digit zone ``EA`` from a WHO=22 speaker or zone-control frame.

    Handles both OWNd's split representation (``where="3"``, ``where_param=["A", "P"]``;
    ``where="5"``, ``where_param=["3", "A", "P"]``) and pre-joined test strings
    (``where="3#A#P"``). Never misparses Area 4 (``3#4#P``) as an F422 ``#4#II`` suffix.
    """
    if str(getattr(message, "who", "")) != "22":
        return None
    raw_where = getattr(message, "where", None)
    if not raw_where:
        return None
    where_str = str(raw_where).strip()
    if "#" not in where_str:
        params = _where_params(message)
        if params:
            where_str = f"{where_str}#{'#'.join(params)}"
    return parse_who22_zone_where(where_str)


def who22_speaker_address(zone: str) -> str | None:
    """Format a canonical two-digit audio zone ``EA`` (``01``..``99``) as WHO=22 ``3#E#A``."""
    if len(zone) == 2 and _is_ascii_uint(zone) and zone != "00":
        return f"3#{zone[0]}#{zone[1]}"
    return None
