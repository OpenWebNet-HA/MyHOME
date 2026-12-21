"""Provides device triggers for MyHOME CEN / CEN+, gateway, and WHO=1 hold events."""
from __future__ import annotations

import logging
import re
from typing import Any, Final

import homeassistant.helpers.selector as selector
import voluptuous as vol
from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_DOMAIN,
    CONF_NAME,
    CONF_PLATFORM,
    CONF_TYPE,
)
from homeassistant.core import CALLBACK_TYPE, Event, HassJob, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_CENTRALIZED_SHUTTER_CLOSE,
    CONF_CENTRALIZED_SHUTTER_OPEN,
    CONF_CENTRALIZED_SHUTTER_STOP,
    CONF_DIRECTION,
    CONF_LIGHT_HOLD,
    CONF_LIGHT_HOLD_RELEASE,
    CONF_LIGHT_HOLD_REPEAT,
    CONF_LONG_PRESS,
    CONF_LONG_PRESS_REPEAT,
    CONF_LONG_RELEASE,
    CONF_MIN_DURATION,
    CONF_ROTARY_CCW_FAST,
    CONF_ROTARY_CCW_SLOW,
    CONF_ROTARY_CW_FAST,
    CONF_ROTARY_CW_SLOW,
    CONF_SERIAL_PORT,
    CONF_SHORT_PRESS,
    CONF_SHORT_RELEASE,
    DOMAIN,
    EVENT_LIGHT_HOLD,
    LIGHT_HOLD_DIRECTION_ANY,
    LIGHT_HOLD_DIRECTION_DOWN,
    LIGHT_HOLD_DIRECTION_UP,
    LIGHT_HOLD_EVENT_RELEASE,
    LIGHT_HOLD_EVENT_REPEAT,
    LIGHT_HOLD_EVENT_START,
    normalize_gateway_mac,
)
from .gateway import _resolve_model_key
from .where_grammar import canonicalize_who1_point_where

_LOGGER = logging.getLogger(__name__)


def _noop_unsubscribe() -> None:
    """Unsubscribe callback for a trigger that never subscribed."""

CONF_ADDRESS = "address"
CONF_OBJECT = "object"
CONF_SUBTYPE = "subtype"

TRIGGER_TYPES = {
    CONF_SHORT_PRESS,
    CONF_SHORT_RELEASE,
    CONF_LONG_PRESS,
    CONF_LONG_PRESS_REPEAT,
    CONF_LONG_RELEASE,
    CONF_ROTARY_CW_SLOW,
    CONF_ROTARY_CW_FAST,
    CONF_ROTARY_CCW_SLOW,
    CONF_ROTARY_CCW_FAST,
}

GATEWAY_TRIGGER_TYPES = {
    CONF_CENTRALIZED_SHUTTER_OPEN,
    CONF_CENTRALIZED_SHUTTER_CLOSE,
    CONF_CENTRALIZED_SHUTTER_STOP,
}

LIGHT_HOLD_TRIGGER_TYPES: Final = frozenset(
    {
        CONF_LIGHT_HOLD,
        CONF_LIGHT_HOLD_REPEAT,
        CONF_LIGHT_HOLD_RELEASE,
    }
)
_LIGHT_HOLD_TRIGGER_ORDER: Final = (
    CONF_LIGHT_HOLD,
    CONF_LIGHT_HOLD_REPEAT,
    CONF_LIGHT_HOLD_RELEASE,
)
_LIGHT_HOLD_DIRECTIONS: Final = (
    LIGHT_HOLD_DIRECTION_ANY,
    LIGHT_HOLD_DIRECTION_UP,
    LIGHT_HOLD_DIRECTION_DOWN,
)
_LIGHT_HOLD_MIN_DURATION: Final = 0.0
_LIGHT_HOLD_MAX_DURATION: Final = 60.0
_SELECTOR_LIGHT_HOLD_DIRECTION: Final = "light_hold_direction"

TRIGGER_SUBTYPES = [f"button_{i}" for i in range(0, 32)]

# Triggers a family can never fire, so they are not offered for its devices.
# CEN (WHO 15) has no rotary events and no separate repeat frame (its #3 both
# starts and repeats a hold); CEN+ (WHO 25) has no short-release frame.
_ROTARY_TRIGGER_TYPES = {
    CONF_ROTARY_CW_SLOW,
    CONF_ROTARY_CW_FAST,
    CONF_ROTARY_CCW_SLOW,
    CONF_ROTARY_CCW_FAST,
}
_UNSUPPORTED_TRIGGER_TYPES = {
    "15": _ROTARY_TRIGGER_TYPES | {CONF_LONG_PRESS_REPEAT},
    "25": {CONF_SHORT_RELEASE},
}


def _reject_bool_value(value: Any) -> Any:
    """Reject boolean values before numeric Voluptuous coercion."""
    if isinstance(value, bool):
        raise vol.Invalid("boolean value is not allowed for numeric field")
    return value


TRIGGER_SCHEMA = vol.Any(
    DEVICE_TRIGGER_BASE_SCHEMA.extend(
        {
            vol.Required(CONF_TYPE): vol.In(TRIGGER_TYPES),
            vol.Required(CONF_SUBTYPE): vol.In(TRIGGER_SUBTYPES),
            vol.Optional(CONF_ADDRESS): vol.Any(vol.Coerce(int), str),
            vol.Optional(CONF_OBJECT): vol.Any(vol.Coerce(int), str),
        }
    ),
    DEVICE_TRIGGER_BASE_SCHEMA.extend(
        {
            vol.Required(CONF_TYPE): vol.In(GATEWAY_TRIGGER_TYPES),
            vol.Optional(CONF_SUBTYPE): str,
        }
    ),
    DEVICE_TRIGGER_BASE_SCHEMA.extend(
        {
            vol.Required(CONF_TYPE): vol.In(LIGHT_HOLD_TRIGGER_TYPES),
            vol.Optional(
                CONF_DIRECTION, default=LIGHT_HOLD_DIRECTION_ANY
            ): vol.In(_LIGHT_HOLD_DIRECTIONS),
            vol.Optional(
                CONF_MIN_DURATION, default=_LIGHT_HOLD_MIN_DURATION
            ): vol.All(
                _reject_bool_value,
                vol.Coerce(float),
                vol.Range(
                    min=_LIGHT_HOLD_MIN_DURATION,
                    max=_LIGHT_HOLD_MAX_DURATION,
                ),
            ),
        }
    ),
)


_HYPHENATED_GATEWAY_MAC_RE = re.compile(
    r"^[0-9a-fA-F]{2}(?:(?:-[0-9a-fA-F]{2}){7}|(?:-[0-9a-fA-F]{2}){5})$",
    re.ASCII,
)
_GATEWAY_PREFIX_CHILD_RE = re.compile(
    r"^(?P<mac>"
    r"(?:[0-9a-fA-F]{2}[:.]){7}[0-9a-fA-F]{2}"
    r"|(?:[0-9a-fA-F]{2}[:.]){5}[0-9a-fA-F]{2}"
    r"|(?:[0-9a-fA-F]{2}-){7}[0-9a-fA-F]{2}"
    r"|(?:[0-9a-fA-F]{2}-){5}[0-9a-fA-F]{2}"
    r"|[0-9a-fA-F]{16}"
    r"|[0-9a-fA-F]{12}"
    r")-(?P<seg>[A-Za-z0-9_]+)-(?P<rest>.+)$",
    re.ASCII,
)
_NON_SCENARIO_DEVICE_SEGMENTS: frozenset[str] = frozenset(
    {
        "zigbee",
        "0",
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
        "9",
        "13",
        "14",
        "16",
        "17",
        "18",
        "22",
        "1001",
        "1004",
        "1013",
    }
)


def _is_child_device(device: dr.BaseDeviceEntry) -> bool:
    """Return True when ``device`` is a child device linked to a parent gateway."""
    if isinstance(device, dr.ChildDeviceEntry):
        return True
    via_device_id = getattr(device, "via_device_id", None)
    return isinstance(via_device_id, str) and bool(via_device_id)


def _parse_child_identifier(
    ident: str, *, is_child: bool
) -> tuple[str, str, str] | None:
    """Parse ``<gateway_mac>-<segment>-<rest>`` from the left.

    For root/gateway devices (``is_child=False``), bare 6-octet and 8-octet
    hyphenated MAC/EUI-64 strings (e.g. ``00-12-4B-00-01-02-15-04``) are never
    split as child identifiers. Child devices (``is_child=True``) are never
    classified as bare 8-octet gateways, so 6-octet hyphenated MACs with 2-digit
    WHO and 2-digit WHERE (e.g. ``00-03-50-44-55-66-15-51``) parse cleanly.
    """
    if not is_child and _HYPHENATED_GATEWAY_MAC_RE.fullmatch(ident) is not None:
        return None
    match = _GATEWAY_PREFIX_CHILD_RE.fullmatch(ident)
    if match is not None:
        return match.group("mac"), match.group("seg"), match.group("rest")
    parts = ident.split("-")
    if len(parts) == 3 and _HYPHENATED_GATEWAY_MAC_RE.fullmatch(ident) is None:
        return parts[0], parts[1], parts[2]
    return None


def _scenario_where_from_rest(seg: str, rest: str) -> str:
    """Strip an optional repeated ``<who>-`` YAML key prefix from ``rest``."""
    return rest.removeprefix(f"{seg}-")


def _macs_mismatch(event_mac: object, target_gateway_mac: str) -> bool:
    """Return True when ``event_mac`` is present and names a different gateway."""
    if event_mac is None:
        return False
    raw_event = str(event_mac)
    norm_event = normalize_gateway_mac(raw_event) or raw_event
    norm_target = normalize_gateway_mac(target_gateway_mac) or target_gateway_mac
    return norm_event.lower() != norm_target.lower()


def _get_gateway_mac_from_device(device: dr.AnyDeviceEntry) -> str | None:
    """Extract normalized gateway MAC / EUI-64 address from device entry."""
    # A child device has no network connections; reading them is deprecated.
    connections = () if isinstance(device, dr.ChildDeviceEntry) else device.connections
    for conn_type, conn_val in connections:
        if conn_type in (dr.CONNECTION_NETWORK_MAC, dr.CONNECTION_ZIGBEE):
            raw = str(conn_val)
            return normalize_gateway_mac(raw) or raw
    is_child = _is_child_device(device)
    for identifier in device.identifiers:
        if identifier[0] != DOMAIN:
            continue
        ident = str(identifier[1])
        parsed = _parse_child_identifier(ident, is_child=is_child)
        if parsed is not None:
            raw_mac, seg, _rest = parsed
            if seg in ("15", "25", "cen", "cenplus", "zigbee"):
                return normalize_gateway_mac(raw_mac) or raw_mac
            continue
        if "-" not in ident or (
            not is_child and _HYPHENATED_GATEWAY_MAC_RE.fullmatch(ident) is not None
        ):
            return normalize_gateway_mac(ident) or ident
    return None


def _get_cen_address_from_device(device: dr.BaseDeviceEntry) -> str | None:
    """Extract scenario address as string from device entry deterministically."""
    candidates: list[str] = []
    is_child = _is_child_device(device)
    for identifier in device.identifiers:
        if identifier[0] != DOMAIN:
            continue
        ident = str(identifier[1])
        parsed = _parse_child_identifier(ident, is_child=is_child)
        if parsed is not None:
            _raw_mac, seg, rest = parsed
            if seg in ("15", "25", "cen", "cenplus"):
                candidates.append(_scenario_where_from_rest(seg, rest))
        elif ident.startswith("cen_") or ident.startswith("cenplus_"):
            candidates.append(ident.split("_", 1)[1])
    if not candidates:
        return None
    # Prefer wire format with leading zero / longer representation, then alphabetical
    candidates.sort(key=lambda s: (-len(s), s))
    return candidates[0]


def _get_cen_info_from_device(device: dr.BaseDeviceEntry) -> tuple[bool, int | None]:
    """Check if device is a CEN/CEN+ scenario device or gateway, and extract address if available.

    Returns:
        (is_cen_or_gateway, address)
    """
    is_myhome = any(identifier[0] == DOMAIN for identifier in device.identifiers)
    if not is_myhome:
        return False, None

    is_child = _is_child_device(device)
    for identifier in device.identifiers:
        if identifier[0] != DOMAIN:
            continue
        ident = str(identifier[1])
        parsed = _parse_child_identifier(ident, is_child=is_child)
        # Identifiers like "{mac}-15-{where}", "{mac}-15-15-{where}", or "{mac}-25-{where}"
        if parsed is not None:
            _raw_mac, seg, rest = parsed
            if seg in ("15", "25", "cen", "cenplus"):
                where = _scenario_where_from_rest(seg, rest)
                try:
                    return True, int(where.split("#")[0])
                except ValueError:
                    pass
        elif ident.startswith("cen_") or ident.startswith("cenplus_"):
            try:
                return True, int(ident.split("_", 1)[1].split("#")[0])
            except ValueError:
                pass

    # Reject standard entities and ZigBee end-devices that are not button transmitters
    # (e.g. lights, covers, thermostats, binary sensors, audio, ZigBee nodes)
    for identifier in device.identifiers:
        if identifier[0] != DOMAIN:
            continue
        ident = str(identifier[1])
        parsed = _parse_child_identifier(ident, is_child=is_child)
        if parsed is not None and parsed[1] in _NON_SCENARIO_DEVICE_SEGMENTS:
            return False, None

    # Gateway or unspecified MyHOME device
    return True, None


def _get_cen_family_from_device(device: dr.BaseDeviceEntry) -> str | None:
    """Return "15" for a CEN device, "25" for a CEN+ device, else None."""
    is_child = _is_child_device(device)
    for identifier in device.identifiers:
        if identifier[0] != DOMAIN:
            continue
        ident = str(identifier[1])
        parsed = _parse_child_identifier(ident, is_child=is_child)
        if parsed is not None:
            if parsed[1] in ("15", "cen"):
                return "15"
            if parsed[1] in ("25", "cenplus"):
                return "25"
        if ident.startswith("cen_"):
            return "15"
        if ident.startswith("cenplus_"):
            return "25"
    return None


def _device_config_entry_ids(device: dr.AnyDeviceEntry) -> list[str]:
    """Return unique config entry IDs attached to ``device`` without deprecated lookups."""
    entry_ids: list[str] = []
    entry_id = getattr(device, "config_entry_id", None)
    if isinstance(entry_id, str) and entry_id:
        entry_ids.append(entry_id)
    if not isinstance(device, dr.BaseDeviceEntry) or device.is_composite_device:
        raw_entries = getattr(device, "config_entries", ())
        if isinstance(raw_entries, (set, frozenset, list, tuple)):
            for candidate in raw_entries:
                if (
                    isinstance(candidate, str)
                    and candidate
                    and candidate not in entry_ids
                ):
                    entry_ids.append(candidate)
    return entry_ids


def _is_zigbee_gateway_device(
    hass: HomeAssistant, device: dr.AnyDeviceEntry
) -> bool:
    """Return True when ``device`` represents a USB/serial OpenZigBee gateway."""
    saw_explicit_non_zigbee = False
    for entry_id in _device_config_entry_ids(device):
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            continue
        runtime = getattr(entry, "runtime_data", None)
        gateway = getattr(runtime, "gateway", None)
        if gateway is not None:
            is_zb = getattr(gateway, "is_zigbee_address_family", None)
            if isinstance(is_zb, bool):
                if is_zb:
                    return True
                saw_explicit_non_zigbee = True
                continue
        if CONF_SERIAL_PORT in entry.data:
            raw_name = entry.data.get(CONF_NAME)
            if (
                isinstance(raw_name, str)
                and _resolve_model_key(raw_name) == "L4686SDK"
            ):
                saw_explicit_non_zigbee = True
                continue
            return True
    if saw_explicit_non_zigbee:
        return False
    gw_mac = _get_gateway_mac_from_device(device)
    return isinstance(gw_mac, str) and gw_mac.count(":") == 7


def _get_who1_hold_target_from_device(
    hass: HomeAssistant, device: dr.AnyDeviceEntry | None
) -> tuple[str, str] | None:
    """Return ``(gateway_mac, canonical_where)`` for a WHO=1 point light/switch device."""
    if device is None:
        return None
    device_id = getattr(device, "id", None)
    if not isinstance(device_id, str) or not device_id:
        return None
    if _is_zigbee_gateway_device(hass, device):
        return None

    is_child = _is_child_device(device)
    targets: set[tuple[str, str]] = set()
    for identifier in device.identifiers:
        if identifier[0] != DOMAIN:
            continue
        parsed = _parse_child_identifier(str(identifier[1]), is_child=is_child)
        if parsed is None:
            continue
        raw_mac, seg, rest = parsed
        if seg != "1":
            continue
        gw_mac = normalize_gateway_mac(raw_mac) or raw_mac
        if gw_mac.count(":") == 7:
            return None
        canon_where = canonicalize_who1_point_where(rest.removeprefix("1-"))
        if canon_where is None:
            return None
        targets.add((gw_mac.lower(), canon_where))

    if len(targets) != 1:
        return None

    ent_reg = er.async_get(hass)
    has_light_or_switch = any(
        entry.platform == DOMAIN and entry.domain in ("light", "switch")
        for entry in er.async_entries_for_device(
            ent_reg, device_id, include_disabled_entities=True
        )
    )
    if not has_light_or_switch:
        return None

    return next(iter(targets))


async def async_get_triggers(
    hass: HomeAssistant, device_id: str
) -> list[dict[str, Any]]:
    """List device triggers for MyHOME CEN/CEN+, gateway, and WHO=1 hold devices."""
    device_registry = dr.async_get(hass)
    device = device_registry.async_get(device_id)

    if device is None:
        return []

    triggers: list[dict[str, Any]] = []
    if _get_who1_hold_target_from_device(hass, device) is not None:
        triggers.extend(
            {
                CONF_PLATFORM: "device",
                CONF_DEVICE_ID: device_id,
                CONF_DOMAIN: DOMAIN,
                CONF_TYPE: trigger_type,
            }
            for trigger_type in _LIGHT_HOLD_TRIGGER_ORDER
        )

    is_valid, address = _get_cen_info_from_device(device)
    if not is_valid:
        return triggers

    unsupported = _UNSUPPORTED_TRIGGER_TYPES.get(
        _get_cen_family_from_device(device) or "", set()
    )
    if not (address is None and _is_zigbee_gateway_device(hass, device)):
        for trigger_type in TRIGGER_TYPES - unsupported:
            for subtype in TRIGGER_SUBTYPES:
                trigger: dict[str, Any] = {
                    CONF_PLATFORM: "device",
                    CONF_DEVICE_ID: device_id,
                    CONF_DOMAIN: DOMAIN,
                    CONF_TYPE: trigger_type,
                    CONF_SUBTYPE: subtype,
                }
                if address is not None:
                    trigger[CONF_ADDRESS] = address
                triggers.append(trigger)

    if address is None:
        for gw_trigger_type in sorted(GATEWAY_TRIGGER_TYPES):
            triggers.append(
                {
                    CONF_PLATFORM: "device",
                    CONF_DEVICE_ID: device_id,
                    CONF_DOMAIN: DOMAIN,
                    CONF_TYPE: gw_trigger_type,
                }
            )

    return triggers


async def async_get_trigger_capabilities(
    hass: HomeAssistant, config: ConfigType
) -> dict[str, Any]:
    """Return extra capability fields for WHO=1 wall-control hold triggers."""
    if config.get(CONF_TYPE) not in LIGHT_HOLD_TRIGGER_TYPES:
        return {}

    return {
        "extra_fields": vol.Schema(
            {
                vol.Optional(
                    CONF_DIRECTION, default=LIGHT_HOLD_DIRECTION_ANY
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(_LIGHT_HOLD_DIRECTIONS),
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key=_SELECTOR_LIGHT_HOLD_DIRECTION,
                    )
                ),
                vol.Optional(
                    CONF_MIN_DURATION, default=_LIGHT_HOLD_MIN_DURATION
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=_LIGHT_HOLD_MIN_DURATION,
                        max=_LIGHT_HOLD_MAX_DURATION,
                        step=0.5,
                        unit_of_measurement="s",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
            }
        )
    }


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: Any,
    trigger_info: dict[str, Any],
) -> CALLBACK_TYPE:
    """Attach a trigger to Home Assistant event bus."""
    trigger_data = trigger_info.get("trigger_data")
    if trigger_data is None:
        trigger_data = trigger_info
    trigger_type = config[CONF_TYPE]

    if trigger_type in LIGHT_HOLD_TRIGGER_TYPES:
        device_id = config.get(CONF_DEVICE_ID)
        device = (
            dr.async_get(hass).async_get(device_id)
            if isinstance(device_id, str) and device_id
            else None
        )
        target = _get_who1_hold_target_from_device(hass, device)
        if target is None:
            _LOGGER.warning(
                "Device trigger %s: device %s is missing or not a WHO=1 light/switch point; trigger is inactive",
                trigger_data.get("id", trigger_type),
                device_id,
            )
            return _noop_unsubscribe

        target_mac, target_where = target
        expected_direction = str(
            config.get(CONF_DIRECTION, LIGHT_HOLD_DIRECTION_ANY)
        )
        min_duration = float(
            config.get(CONF_MIN_DURATION, _LIGHT_HOLD_MIN_DURATION)
        )
        job = HassJob(action)
        fired = False

        @callback
        def _handle_light_hold_event(event: Event[Any]) -> None:
            nonlocal fired
            event_data = event.data
            raw_event_mac = event_data.get("gateway_mac")
            if not isinstance(raw_event_mac, str):
                return
            norm_event_mac = (
                normalize_gateway_mac(raw_event_mac) or raw_event_mac
            ).lower()
            if norm_event_mac != target_mac:
                return
            if canonicalize_who1_point_where(event_data.get("where")) != target_where:
                return

            ev_name = event_data.get("event")
            if trigger_type == CONF_LIGHT_HOLD:
                if ev_name in (LIGHT_HOLD_EVENT_START, LIGHT_HOLD_EVENT_RELEASE):
                    fired = False
                if ev_name not in (
                    LIGHT_HOLD_EVENT_START,
                    LIGHT_HOLD_EVENT_REPEAT,
                ):
                    return
            elif trigger_type == CONF_LIGHT_HOLD_REPEAT:
                if ev_name != LIGHT_HOLD_EVENT_REPEAT:
                    return
            elif ev_name != LIGHT_HOLD_EVENT_RELEASE:
                return

            if (
                expected_direction != LIGHT_HOLD_DIRECTION_ANY
                and event_data.get("direction") != expected_direction
            ):
                return

            raw_duration = event_data.get("hold_duration")
            if isinstance(raw_duration, bool) or not isinstance(
                raw_duration, (int, float)
            ):
                return
            if not (float(raw_duration) >= min_duration):
                return

            if trigger_type == CONF_LIGHT_HOLD:
                if fired:
                    return
                fired = True

            hass.async_run_hass_job(
                job,
                {
                    "trigger": {
                        **trigger_data,
                        "platform": "device",
                        "event": event_data,
                    }
                },
                event.context,
            )

        return hass.bus.async_listen(EVENT_LIGHT_HOLD, _handle_light_hold_event)

    if trigger_type in GATEWAY_TRIGGER_TYPES:
        target_gateway_mac = None
        if CONF_DEVICE_ID in config:
            device_registry = dr.async_get(hass)
            device = device_registry.async_get(config[CONF_DEVICE_ID])
            if device is not None:
                target_gateway_mac = _get_gateway_mac_from_device(device)

        expected_event = {
            CONF_CENTRALIZED_SHUTTER_OPEN: "open",
            CONF_CENTRALIZED_SHUTTER_CLOSE: "close",
            CONF_CENTRALIZED_SHUTTER_STOP: "stop",
        }[trigger_type]

        async def _handle_gateway_event(event: Any) -> None:
            event_data = event.data
            if event_data.get("event") == expected_event:
                if target_gateway_mac is not None and _macs_mismatch(
                    event_data.get("gateway_mac"), target_gateway_mac
                ):
                    return
                await action(
                    {
                        "trigger": {
                            **trigger_data,
                            "platform": "device",
                            "event": event_data,
                        }
                    },
                    event.context,
                )

        return hass.bus.async_listen("myhome_general_automation_event", _handle_gateway_event)

    subtype = config[CONF_SUBTYPE]
    button_num = int(subtype.replace("button_", ""))

    # Determine target scenario address and gateway MAC from config or associated device
    target_address = config.get(CONF_ADDRESS)
    if target_address is None:
        target_address = config.get(CONF_OBJECT)

    target_gateway_mac = None
    # CEN (15) and CEN+ (25) objects are separate address spaces. A trigger on a
    # device of a known family only listens to that family's events; a bare
    # address (no device, or a gateway) keeps matching both.
    family: str | None = None
    if CONF_DEVICE_ID in config:
        device_registry = dr.async_get(hass)
        device = device_registry.async_get(config[CONF_DEVICE_ID])
        if device is None:
            # The family is unknown, so listening to both streams would bring
            # #601 back. Fail closed rather than fire on the wrong family.
            _LOGGER.warning(
                "Device trigger %s: device %s not found; trigger is inactive",
                trigger_data.get("id", trigger_type),
                config[CONF_DEVICE_ID],
            )
            return _noop_unsubscribe
        target_gateway_mac = _get_gateway_mac_from_device(device)
        family = _get_cen_family_from_device(device)
        if target_address is None:
            target_address = _get_cen_address_from_device(device)
            if target_address is None:
                _, dev_addr = _get_cen_info_from_device(device)
                if dev_addr is not None:
                    target_address = dev_addr

    async def _handle_event(event: Any) -> None:
        event_data = event.data
        if (
            event_data.get("event") == trigger_type
            and event_data.get("pushbutton") == button_num
        ):
            # Gateway MAC filtering for multi-gateway plant isolation (P6)
            if target_gateway_mac is not None and _macs_mismatch(
                event_data.get("gateway_mac"), target_gateway_mac
            ):
                return

            # Address filtering with string and numeric tolerance (P2)
            if target_address is not None:
                event_object = event_data.get("object")
                event_where = event_data.get("where")
                event_raw_where = event_data.get("raw_where")
                str_target = str(target_address)
                is_cenplus = event.event_type == "myhome_cenplus_event"

                if is_cenplus:
                    # CEN+ (WHO 25): object is scenario ID (e.g. 1), wire WHERE is 2<object> (e.g. 21)
                    matches_str = (
                        (event_object is not None and str(event_object) == str_target)
                        or (event_raw_where is not None and str(event_raw_where) == str_target)
                        or (event_object is not None and str_target == f"2{event_object}")
                    )
                    if not matches_str:
                        try:
                            target_clean = str(target_address).split("#")[0]
                            int_target = int(target_clean)
                            int_object = (
                                int(str(event_object).split("#")[0])
                                if event_object is not None
                                else None
                            )
                            int_raw_where = (
                                int(str(event_raw_where).split("#")[0])
                                if event_raw_where is not None
                                else None
                            )
                            if (
                                int_object != int_target
                                and int_raw_where != int_target
                                and (int_object is None or str(int_target) != f"2{int_object}")
                            ):
                                return
                        except (ValueError, TypeError):  # pragma: no cover - defensive
                            return
                else:
                    # CEN (WHO 15): where is wire address (e.g. "0512"), object is int (e.g. 512)
                    matches_str = (
                        (event_where is not None and str(event_where) == str_target)
                        or (event_object is not None and str(event_object) == str_target)
                        or (event_raw_where is not None and str(event_raw_where) == str_target)
                    )
                    if not matches_str:
                        try:
                            target_clean = str(target_address).split("#")[0]
                            int_target = int(target_clean)
                            int_object = (
                                int(str(event_object).split("#")[0])
                                if event_object is not None
                                else None
                            )
                            int_where = (
                                int(str(event_where).split("#")[0])
                                if event_where is not None
                                else None
                            )
                            int_raw_where = (
                                int(str(event_raw_where).split("#")[0])
                                if event_raw_where is not None
                                else None
                            )
                            if (
                                int_object != int_target
                                and int_where != int_target
                                and int_raw_where != int_target
                            ):
                                return
                        except (ValueError, TypeError):
                            return

            await action(
                {
                    "trigger": {
                        **trigger_data,
                        "platform": "device",
                        "event": event_data,
                    }
                },
                event.context,
            )

    event_types = {
        "15": ("myhome_cen_event",),
        "25": ("myhome_cenplus_event",),
    }.get(family or "", ("myhome_cen_event", "myhome_cenplus_event"))
    unsubs = [hass.bus.async_listen(event_type, _handle_event) for event_type in event_types]

    def _unsubscribe_all() -> None:
        for unsub in unsubs:
            unsub()

    return _unsubscribe_all
