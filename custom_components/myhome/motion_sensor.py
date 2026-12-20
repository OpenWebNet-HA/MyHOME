"""Runtime helpers for manually declared WHO=1 motion sensors."""

from __future__ import annotations

import math
from typing import Any

from homeassistant.components.binary_sensor import (  # type: ignore[attr-defined, unused-ignore]
    BinarySensorDeviceClass,
)
from homeassistant.const import CONF_NAME

from .const import (
    BUS_ROUTING,
    CONF_BUS_INTERFACE,
    CONF_DEVICE_CLASS,
    CONF_DEVICE_MODEL,
    CONF_ENTITIES,
    CONF_INVERTED,
    CONF_MANUFACTURER,
    CONF_TIMEOUT,
    CONF_WHERE,
    CONF_WHO,
    LOGGER,
    MAX_MOTION_TIMEOUT,
    MIN_MOTION_TIMEOUT,
    SUBENTRY_TYPE_MOTION_SENSOR,
)
from .where_grammar import encode_apl_where, parse_apl_where

_VALID_BUS_INTERFACE_INTS: frozenset[int] = frozenset((*range(1, 10), *range(11, 16)))


def _normalize_bus_interface(raw_interface: Any) -> str | None:
    """Validate and zero-pad an optional F422 bus interface (``01``..``09``, ``11``..``15``)."""
    if raw_interface is None:
        return None
    if isinstance(raw_interface, bool):
        raise ValueError(f"Invalid F422 bus interface: {raw_interface!r}")
    if isinstance(raw_interface, int):
        iface_int = raw_interface
    else:
        clean = str(raw_interface).strip()
        if not clean:
            return None
        if not (clean.isascii() and clean.isdigit() and 1 <= len(clean) <= 2):
            raise ValueError(f"Invalid F422 bus interface: {raw_interface!r}")
        iface_int = int(clean)
    if iface_int not in _VALID_BUS_INTERFACE_INTS:
        raise ValueError(
            f"F422 bus interface must be 01..09 or 11..15 (got {raw_interface!r})"
        )
    return f"{iface_int:02d}"


def parse_motion_sensor_where(
    raw_where: Any, raw_interface: Any = None
) -> tuple[str, str | None]:
    """Parse and canonicalize a WHO=1 motion sensor point-to-point WHERE address.

    Accepts canonical 2-digit and 4-digit SCS APL addresses (plus ``0001``..``0009``
    which canonicalize to ``01``..``09``), optionally routed behind an F422 local bus
    interface (``#4#01``..``#4#09``, ``#4#11``..``#4#15`` inline or via
    ``raw_interface``). Rejects general/broadcast (``0``, ``00``), area, group, and
    PL=0 addresses.

    Returns ``(canonical_where, normalized_interface)``.
    """
    if raw_where is None or isinstance(raw_where, bool) or isinstance(raw_interface, bool):
        raise ValueError(f"Invalid WHO=1 motion sensor WHERE address: {raw_where!r}")

    clean = str(raw_where).strip()
    if not clean:
        raise ValueError("WHO=1 motion sensor WHERE address is required")

    arg_iface = _normalize_bus_interface(raw_interface)
    if BUS_ROUTING in clean:
        parsed = parse_apl_where(clean)
        if parsed is None:
            raise ValueError(f"Invalid WHO=1 motion sensor WHERE address: {raw_where!r}")
        area, point, emb_iface = parsed
        if arg_iface is not None and emb_iface != arg_iface:
            raise ValueError(
                f"Conflicting F422 bus interface in WHERE ({emb_iface}) and interface ({arg_iface})"
            )
        return encode_apl_where(area, point), emb_iface

    candidate = f"{clean}{BUS_ROUTING}{arg_iface}" if arg_iface is not None else clean
    parsed = parse_apl_where(candidate)
    if parsed is None:
        raise ValueError(f"Invalid WHO=1 motion sensor WHERE address: {raw_where!r}")
    area, point, iface = parsed
    return encode_apl_where(area, point), iface


def parse_motion_sensor_timeout(raw_timeout: Any) -> int | None:
    """Parse an optional motion sensor timeout override in seconds (``5``..``3600``).

    Returns ``None`` when unset/blank, or an integer in
    ``[MIN_MOTION_TIMEOUT, MAX_MOTION_TIMEOUT]``. Raises ``ValueError`` for booleans,
    non-integers, non-finite values, or out-of-range numbers.
    """
    if raw_timeout is None:
        return None
    if isinstance(raw_timeout, bool):
        raise ValueError(f"Invalid motion sensor timeout: {raw_timeout!r}")
    if isinstance(raw_timeout, str):
        stripped = raw_timeout.strip()
        if not stripped:
            return None
        if not stripped.isascii():
            raise ValueError(f"Invalid motion sensor timeout: {raw_timeout!r}")
        raw_timeout = stripped
    if isinstance(raw_timeout, float):
        if not math.isfinite(raw_timeout) or not raw_timeout.is_integer():
            raise ValueError(f"Invalid motion sensor timeout: {raw_timeout!r}")
        val = int(raw_timeout)
    else:
        try:
            val = int(raw_timeout)
        except (TypeError, ValueError, OverflowError) as err:
            raise ValueError(
                f"Invalid motion sensor timeout: {raw_timeout!r}"
            ) from err
    if not (MIN_MOTION_TIMEOUT <= val <= MAX_MOTION_TIMEOUT):
        raise ValueError(
            f"Motion sensor timeout must be between {MIN_MOTION_TIMEOUT} and "
            f"{MAX_MOTION_TIMEOUT} seconds (got {val})"
        )
    return val


def load_motion_sensor_subentries(
    config_entry: Any, platforms: dict[str, dict[str, Any]]
) -> None:
    """Populate ``platforms['binary_sensor']`` from ``motion_sensor`` subentries."""
    subentries = getattr(config_entry, "subentries", None) or {}
    if not hasattr(subentries, "items"):
        return

    for sub_id, subentry in subentries.items():
        if getattr(subentry, "subentry_type", None) != SUBENTRY_TYPE_MOTION_SENSOR:
            continue
        data = dict(getattr(subentry, "data", None) or {})
        try:
            norm_where, norm_if = parse_motion_sensor_where(
                data.get(CONF_WHERE), data.get(CONF_BUS_INTERFACE)
            )
        except ValueError as err:
            LOGGER.warning(
                "Skipping invalid motion_sensor subentry %s: %s", sub_id, err
            )
            continue

        try:
            timeout = parse_motion_sensor_timeout(data.get(CONF_TIMEOUT))
        except ValueError as err:
            LOGGER.warning(
                "Skipping invalid timeout on motion_sensor subentry %s: %s",
                sub_id,
                err,
            )
            continue

        target_map = platforms.setdefault("binary_sensor", {})
        dev_key = (
            f"1-{norm_where}{BUS_ROUTING}{norm_if}" if norm_if else f"1-{norm_where}"
        )

        # Do not overwrite an explicit YAML WHO=1 declaration (which may live under
        # any symbolic key such as ``hallway_presence``) or another subentry targeting
        # the same canonical ``(where, interface)`` address.
        conflict = False
        for existing in target_map.values():
            if (
                not isinstance(existing, dict)
                or str(existing.get(CONF_WHO, "25")) != "1"
                or existing.get("subentry_id") == str(sub_id)
            ):
                continue
            try:
                ex_where, ex_if = parse_motion_sensor_where(
                    existing.get(CONF_WHERE), existing.get(CONF_BUS_INTERFACE)
                )
            except ValueError:
                continue
            if (ex_where, ex_if) == (norm_where, norm_if):
                conflict = True
                break
        if conflict:
            continue

        existing_own = target_map.get(dev_key)
        existing_entities = (
            existing_own[CONF_ENTITIES]
            if isinstance(existing_own, dict)
            and isinstance(existing_own.get(CONF_ENTITIES), dict)
            else {}
        )

        suffix = f"{norm_where}I{norm_if}" if norm_if else norm_where
        raw_name = str(data.get(CONF_NAME) or "").strip()
        cfg: dict[str, Any] = {
            CONF_WHO: "1",
            CONF_WHERE: norm_where,
            CONF_NAME: raw_name or f"Motion Sensor {suffix}",
            CONF_DEVICE_CLASS: BinarySensorDeviceClass.MOTION,
            CONF_INVERTED: bool(data.get(CONF_INVERTED, False)),
            CONF_MANUFACTURER: "BTicino",
            CONF_DEVICE_MODEL: "Motion Sensor",
            CONF_ENTITIES: existing_entities,
            "subentry_id": str(sub_id),
        }
        if norm_if is not None:
            cfg[CONF_BUS_INTERFACE] = norm_if
        if timeout is not None:
            cfg[CONF_TIMEOUT] = timeout
        target_map[dev_key] = cfg


def has_motion_sensor_subentry(
    config_entry: Any,
    where: str,
    interface: str | None = None,
    *,
    subentry_id: str | None = None,
) -> bool:
    """Return True if ``config_entry`` holds a ``motion_sensor`` subentry for ``(where, interface)``."""
    subentries = getattr(config_entry, "subentries", None) or {}
    if not hasattr(subentries, "items"):
        return False

    try:
        norm_where, norm_if = parse_motion_sensor_where(where, interface)
    except ValueError:
        return False

    for sub_id, subentry in subentries.items():
        if getattr(subentry, "subentry_type", None) != SUBENTRY_TYPE_MOTION_SENSOR:
            continue
        if subentry_id is not None and str(sub_id) != subentry_id:
            continue
        data = dict(getattr(subentry, "data", None) or {})
        try:
            sub_where, sub_if = parse_motion_sensor_where(
                data.get(CONF_WHERE), data.get(CONF_BUS_INTERFACE)
            )
        except ValueError:
            if subentry_id is not None and str(sub_id) == subentry_id:
                return True
            continue
        if (sub_where, sub_if) == (norm_where, norm_if):
            return True
    return False
