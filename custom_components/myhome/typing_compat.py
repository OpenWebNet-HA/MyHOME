"""Typing shims for Home Assistant cores that disagree about their own types.

Home Assistant 2026.10 installs ``probatio`` as ``voluptuous`` at import time, so
at runtime every ``voluptuous`` schema below is a probatio schema and works. mypy
still resolves ``voluptuous`` to the real package, and the 2026.10 stubs expect
probatio types, so passing a voluptuous schema to a Home Assistant API is a type
error there and not on earlier cores. These helpers hide that mismatch behind
``Any`` in one place instead of ignoring it at every call site.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

import homeassistant.components.cover as _ha_cover
import homeassistant.components.light as _ha_light
import homeassistant.components.media_player as _ha_media_player
import homeassistant.helpers.typing as _ha_typing
from voluptuous import Schema


def _resolve_undefined(typing_module: Any) -> Any:
    """Resolve Home Assistant's ``Undefined`` sentinel across core versions.

    Home Assistant 2026.12 deprecated ``UNDEFINED`` in favour of ``Undefined``
    (removal in 2027.12). Reading ``vars(typing_module)`` resolves ``Undefined``
    on 2026.12+ without invoking module ``__getattr__`` deprecation checks,
    while falling back cleanly to ``UNDEFINED`` on 2026.8..2026.11.
    """
    return (
        vars(typing_module)["Undefined"]
        if "Undefined" in vars(typing_module)
        else getattr(typing_module, "UNDEFINED")
    )


UNDEFINED: Any = _resolve_undefined(_ha_typing)


def _resolve_cover_service_argument(
    cover_module: Any,
    enum_member: str,
    legacy_attr: str,
) -> str:
    """Resolve a cover service argument key across Home Assistant core versions.

    Home Assistant 2026.11 (``home-assistant/core#187472``) introduced
    ``CoverServiceArgument`` and Home Assistant 2027.1
    (``home-assistant/core#197346``) deprecated ``ATTR_POSITION``,
    ``ATTR_SPEED``, and ``ATTR_TILT_POSITION`` (removal in 2028.2.0).
    Reading ``vars(cover_module)`` resolves ``CoverServiceArgument`` on
    2026.11+ without invoking module ``__getattr__`` deprecation checks,
    while falling back cleanly to the legacy ``ATTR_*`` constant on
    2026.8..2026.10.
    """
    enum_cls = vars(cover_module).get("CoverServiceArgument")
    if enum_cls is not None:
        return cast("str", getattr(enum_cls, enum_member))
    return cast("str", getattr(cover_module, legacy_attr))


COVER_SERVICE_ARG_POSITION: str = _resolve_cover_service_argument(
    _ha_cover, "POSITION", "ATTR_POSITION"
)
COVER_SERVICE_ARG_TILT_POSITION: str = _resolve_cover_service_argument(
    _ha_cover, "TILT_POSITION", "ATTR_TILT_POSITION"
)


def _resolve_light_service_argument(
    light_module: Any,
    enum_member: str,
    legacy_attr: str,
) -> str:
    """Resolve a light service argument key across Home Assistant core versions.

    Home Assistant 2026.11 (``home-assistant/core#187458``) introduced
    ``LightServiceArgument`` and Home Assistant 2027.1
    (``home-assistant/core#197668``) deprecated the legacy ``ATTR_*`` light
    constants (removal in 2028.2.0). Reading ``vars(light_module)`` resolves
    ``LightServiceArgument`` on 2026.11+ without invoking module
    ``__getattr__`` deprecation checks, while falling back cleanly to the
    legacy ``ATTR_*`` constant on 2026.8..2026.10.
    """
    enum_cls = vars(light_module).get("LightServiceArgument")
    if enum_cls is not None:
        return cast("str", getattr(enum_cls, enum_member))
    return cast("str", getattr(light_module, legacy_attr))


LIGHT_SERVICE_ARG_BRIGHTNESS: str = _resolve_light_service_argument(
    _ha_light, "BRIGHTNESS", "ATTR_BRIGHTNESS"
)
LIGHT_SERVICE_ARG_BRIGHTNESS_PCT: str = _resolve_light_service_argument(
    _ha_light, "BRIGHTNESS_PCT", "ATTR_BRIGHTNESS_PCT"
)
LIGHT_SERVICE_ARG_COLOR_TEMP_KELVIN: str = _resolve_light_service_argument(
    _ha_light, "COLOR_TEMP_KELVIN", "ATTR_COLOR_TEMP_KELVIN"
)
LIGHT_SERVICE_ARG_FLASH: str = _resolve_light_service_argument(
    _ha_light, "FLASH", "ATTR_FLASH"
)
LIGHT_SERVICE_ARG_HS_COLOR: str = _resolve_light_service_argument(
    _ha_light, "HS_COLOR", "ATTR_HS_COLOR"
)
LIGHT_SERVICE_ARG_RGB_COLOR: str = _resolve_light_service_argument(
    _ha_light, "RGB_COLOR", "ATTR_RGB_COLOR"
)
LIGHT_SERVICE_ARG_TRANSITION: str = _resolve_light_service_argument(
    _ha_light, "TRANSITION", "ATTR_TRANSITION"
)


def _resolve_media_player_service_argument(
    media_player_module: Any,
    enum_member: str,
    legacy_attr: str,
) -> str:
    """Resolve a media player service argument key across Home Assistant core versions.

    Home Assistant 2026.11 (``home-assistant/core#187458``, extended with
    ``EXTRA`` in ``home-assistant/core#188746``) introduced
    ``MediaPlayerServiceArgument`` and Home Assistant 2027.1
    (``home-assistant/core#197730``) deprecated ``ATTR_MEDIA_ANNOUNCE`` and
    ``ATTR_MEDIA_EXTRA`` (removal in 2028.2.0). Reading
    ``vars(media_player_module)`` resolves ``MediaPlayerServiceArgument`` on
    2026.11+/2027.1+ without invoking module ``__getattr__`` deprecation
    checks, while falling back cleanly to the legacy ``ATTR_MEDIA_*``
    constant on 2026.8..2026.10.
    """
    enum_cls = vars(media_player_module).get("MediaPlayerServiceArgument")
    if enum_cls is not None and hasattr(enum_cls, enum_member):
        return cast("str", getattr(enum_cls, enum_member))
    return cast("str", getattr(media_player_module, legacy_attr))


MEDIA_PLAYER_SERVICE_ARG_ANNOUNCE: str = _resolve_media_player_service_argument(
    _ha_media_player, "ANNOUNCE", "ATTR_MEDIA_ANNOUNCE"
)
MEDIA_PLAYER_SERVICE_ARG_EXTRA: str = _resolve_media_player_service_argument(
    _ha_media_player, "EXTRA", "ATTR_MEDIA_EXTRA"
)


def device_info_to_dict(info: Any) -> dict[str, Any]:
    """Return ``DeviceInfo`` fields as a plain ``dict`` across Home Assistant cores.

    Home Assistant 2026.8–2026.10 represents ``DeviceInfo`` as a ``TypedDict``
    (a plain ``dict`` at runtime without ``as_dict()``). Home Assistant 2026.11
    converted ``DeviceInfo`` (and ``ChildDeviceInfo``) into ``@dataclass(slots=True)``
    with ``as_dict()`` and a silent ``_DeviceInfoMapping`` compatibility shim, and
    Home Assistant 2026.12 (``home-assistant/core#192323``) deprecated
    ``_DeviceInfoMapping`` via ``frame.report_usage`` (removal scheduled for
    2027.12.0).
    """
    as_dict = getattr(info, "as_dict", None)
    if callable(as_dict):
        return cast("dict[str, Any]", as_dict())
    if isinstance(info, Mapping):
        return dict(info)
    return {}


def flow_schema(definition: Any) -> Any:
    """Build a ``Schema`` for ``async_show_form(data_schema=...)``."""
    return Schema(definition)


def as_any(value: Any) -> Any:
    """Return ``value`` unchanged, typed as ``Any`` (service and websocket schemas)."""
    return value
