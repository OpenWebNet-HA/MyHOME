"""WHO=18 load-control actuator (F522/F523) addressing, Dimension 71 parsing, and commands."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from homeassistant.helpers import device_registry as dr
from OWNd.message import OWNCommand, OWNEnergyCommand

from .const import DOMAIN
from .where_grammar import where_param

__all__ = [
    "LOAD_CONTROL_BUTTON_SUFFIXES",
    "SIGNAL_NEW_LOAD_CONTROL_ACTUATOR",
    "WHO18_ACTUATOR_DIM_STATUS",
    "WHO18_ACTUATOR_FORCE_MAX_TENS",
    "WHO18_ACTUATOR_FORCE_MIN_TENS",
    "WHO18_ACTUATOR_MAX_ID",
    "WHO18_ACTUATOR_MIN_ID",
    "WHO18_ACTUATOR_WHAT_ENABLE",
    "WHO18_ACTUATOR_WHAT_END_FORCE",
    "WHO18_ACTUATOR_WHAT_FORCE",
    "LoadControlStatus",
    "build_enable_actuator",
    "build_end_force_actuator",
    "build_force_actuator",
    "build_request_actuator_status",
    "extract_load_control_where",
    "normalize_load_control_where",
    "parse_actuator_status",
    "parse_load_control_button_unique_id",
    "resolve_load_control_device_name",
    "wire_load_control_where",
]

# Firmware-verified WHO 18 actuator ID range (own-firmware-oracle `energy-actuators`):
# Linux Gen 1B-3 gateways NACK N >= 64; bare-metal F455/MH201/L4686SDK silently wrap mod 64.
# Physical BTicino F522/F523 configurators also span P1/P2 = 1..63.
WHO18_ACTUATOR_MIN_ID = 1
WHO18_ACTUATOR_MAX_ID = 63

WHO18_ACTUATOR_DIM_STATUS = 71
WHO18_ACTUATOR_WHAT_ENABLE = 71
WHO18_ACTUATOR_WHAT_FORCE = 73
WHO18_ACTUATOR_WHAT_END_FORCE = 74

WHO18_ACTUATOR_FORCE_MIN_TENS = 1
WHO18_ACTUATOR_FORCE_MAX_TENS = 254

# Ordered longest-suffix-first so "-end-force" matches before "-force" when stripping suffixes.
LOAD_CONTROL_BUTTON_SUFFIXES: tuple[str, ...] = ("-enable", "-end-force", "-force")
SIGNAL_NEW_LOAD_CONTROL_ACTUATOR = "myhome_new_load_control_{}"

_ADVANCED_MODE_NAMES: dict[int, str] = {
    0: "basic",
    1: "advanced",
    2: "basic",
}

_MAC_PREFIX_RE = re.compile(
    r"^(?:[0-9a-f]{2}(?::[0-9a-f]{2}){5}|[0-9a-f]{2}(?:-[0-9a-f]{2}){5}|[0-9a-f]{12})-",
    re.ASCII | re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class LoadControlStatus:
    """Decoded WHO=18 Dimension 71 load-control actuator status.

    Real gateway firmware (all 12 WHO=18 actuator-capable gateways in
    ``own-firmware-oracle``, both Linux ``bt_supervisione`` and bare-metal
    ``F455`` / ``MH201`` / ``L4686SDK``) unpacks bits 7..2 of SCS status byte
    ``b0`` into six single-bit fields (``0`` or ``1``). ``WHO_18.pdf`` lists
    ``advanced`` as ``1 = advanced`` / ``2 = basic``, so ``2`` is also
    accepted as ``basic`` (``advanced=False``).
    """

    disabled: bool
    forced: bool
    below_threshold: bool
    protection: bool
    local_phase: bool
    advanced: bool
    advanced_mode: str
    advanced_raw: int


def _parse_ascii_uint(raw: Any) -> int | None:
    """Return non-negative int for an ASCII decimal string or non-bool int, else ``None``."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text and text.isascii() and text.isdigit():
            return int(text)
    return None


def normalize_load_control_where(raw: Any) -> str | None:
    """Normalize a WHO=18 actuator address to canonical device key ``"7N"`` (``N = 1..63``).

    Accepts ``"71"``..``"763"``, ``"71#0"``..``"763#0"``, and optional ``"18-"``
    prefix. Rejects F422 bus routing (``#4#..``), non-``#0`` suffixes, meter
    addresses (``5N``), leading zeros in ``N`` (e.g. ``701``), and out-of-range
    IDs (``N < 1`` or ``N > 63``).
    """
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if text.startswith("18-"):
        text = text[3:]
    if not text or "#4#" in text:
        return None
    if "#" in text:
        base, sep, suffix = text.partition("#")
        if not sep or suffix != "0" or "#" in suffix:
            return None
    else:
        base = text
    if not base.startswith("7") or len(base) < 2:
        return None
    index_str = base[1:]
    if not (index_str.isascii() and index_str.isdigit()) or index_str.startswith("0"):
        return None
    index = int(index_str)
    if not (WHO18_ACTUATOR_MIN_ID <= index <= WHO18_ACTUATOR_MAX_ID):
        return None
    return f"7{index}"


def wire_load_control_where(raw: Any) -> str | None:
    """Return canonical wire WHERE ``"7N#0"`` (``N = 1..63``), or ``None`` if invalid."""
    norm = normalize_load_control_where(raw)
    return f"{norm}#0" if norm is not None else None


def parse_load_control_button_unique_id(unique_id: Any, *macs: str) -> str | None:
    """Return canonical actuator key ``"7N"`` if ``unique_id`` is a WHO=18 load-control button.

    Strips the gateway MAC prefix first so WHO=14 lock/unlock buttons on a WHO=1
    or WHO=2 actuator at ``WHERE = 18`` (``{mac}-1-18-enable`` / ``{mac}-2-18-enable``)
    or gateways whose hyphenated MAC contains ``-18-`` never match.
    """
    if not isinstance(unique_id, str) or not unique_id:
        return None
    uid_lower = unique_id.lower()
    rem = ""
    prefixes: list[str] = []
    for mac in macs:
        if not mac:
            continue
        clean_hex = mac.replace(":", "").replace("-", "").lower()
        for form in (
            mac.lower(),
            ":".join(clean_hex[i : i + 2] for i in range(0, 12, 2)) if len(clean_hex) == 12 else "",
            "-".join(clean_hex[i : i + 2] for i in range(0, 12, 2)) if len(clean_hex) == 12 else "",
            clean_hex if len(clean_hex) == 12 else "",
        ):
            if form:
                pref = f"{form}-"
                if pref not in prefixes:
                    prefixes.append(pref)
    if prefixes:
        for pref in prefixes:
            if uid_lower.startswith(pref):
                rem = unique_id[len(pref) :]
                break
    else:
        match = _MAC_PREFIX_RE.match(unique_id)
        rem = unique_id[match.end() :] if match is not None else unique_id
    if not rem.startswith("18-") or not rem.endswith(LOAD_CONTROL_BUTTON_SUFFIXES):
        return None
    raw_addr = rem[3:]
    for suffix in LOAD_CONTROL_BUTTON_SUFFIXES:
        if raw_addr.endswith(suffix):
            raw_addr = raw_addr[: -len(suffix)]
            break
    return normalize_load_control_where(raw_addr)


def resolve_load_control_device_name(
    hass: Any,
    entry_id: str,
    mac: str,
    norm_where: str,
    explicit_name: Any = None,
) -> str:
    """Return explicit name, existing WHO=18 device registry name, or default actuator label."""
    if explicit_name:
        return str(explicit_name)
    if hass is not None:
        dev_reg = dr.async_get(hass)
        ident = (DOMAIN, f"{mac}-18-{norm_where}")
        if hasattr(dev_reg, "async_get_device_by_identifier"):
            existing_dev = dev_reg.async_get_device_by_identifier(
                ident, config_entry_id=entry_id
            )
        else:
            existing_dev = dev_reg.async_get_device(identifiers={ident})
        if existing_dev is not None:
            existing_name = existing_dev.name_by_user or existing_dev.name
            if existing_name:
                return str(existing_name)
    return f"Load Control Actuator {norm_where}"


def extract_load_control_where(message: Any) -> str | None:
    """Extract canonical actuator key ``"7N"`` from a WHO=18 ``7N#0`` wire message, or ``None``."""
    if getattr(message, "who", None) != 18:
        return None
    if getattr(message, "is_general", False) is True:
        return None
    candidate = getattr(message, "target_address", None)
    if not candidate:
        candidate = getattr(message, "where", None)
    raw_params = where_param(message)
    if raw_params:
        # Wire actuator frames MUST carry the #0 suffix (OWNd parses 7N#0 as where_param=["0"]);
        # non-#0 suffixes (#1..#3) and F422 routing (#4#II) are rejected.
        if len(raw_params) != 1 or str(raw_params[0]) != "0":
            return None
    elif not (isinstance(candidate, str) and candidate.strip().endswith("#0")):
        return None
    return normalize_load_control_where(candidate)


def parse_actuator_status(message: Any) -> LoadControlStatus | None:
    """Parse WHO=18 Dimension 71 actuator status from an ``OWNEnergyEvent``.

    Prefers typed properties exposed by ``OWNd`` >= 2.0.4 (``actuator_status`` /
    ``is_disabled`` / ...) and falls back cleanly to raw ``dimension == 71`` +
    ``dimension_value`` on released ``OWNd==2.0.3``.
    """
    if getattr(message, "who", None) != 18:
        return None
    if getattr(message, "is_dimension_writing", False) is True:
        return None
    if getattr(message, "is_dimension_request", False) is True:
        return None

    raw_vals = getattr(message, "dimension_value", None)
    parsed_raw: tuple[int, int, int, int, int, int] | None = None
    if isinstance(raw_vals, (list, tuple)) and raw_vals:
        if len(raw_vals) < 6:
            return None
        raw_parsed = [_parse_ascii_uint(item) for item in raw_vals[:6]]
        if any(val is None for val in raw_parsed):
            return None
        flags_i = [int(v) for v in raw_parsed[:5] if v is not None]
        raw_adv = raw_parsed[5]
        if any(flag not in (0, 1) for flag in flags_i) or raw_adv not in (0, 1, 2):
            return None
        parsed_raw = (flags_i[0], flags_i[1], flags_i[2], flags_i[3], flags_i[4], raw_adv)

    mtype = getattr(message, "message_type", None)
    is_disabled = getattr(message, "is_disabled", None)
    if mtype == "actuator_status" and isinstance(is_disabled, bool):
        is_forced = getattr(message, "is_forced", None)
        is_below = getattr(message, "is_below_threshold", None)
        is_prot = getattr(message, "is_in_protection", None)
        is_local_phase = getattr(message, "is_local_phase_disabled", None)
        adv_raw = _parse_ascii_uint(getattr(message, "advanced_mode", None))
        if (
            isinstance(is_forced, bool)
            and isinstance(is_below, bool)
            and isinstance(is_prot, bool)
            and isinstance(is_local_phase, bool)
            and adv_raw in (0, 1, 2)
        ):
            is_adv_prop = getattr(message, "is_advanced", None)
            is_adv = is_adv_prop if isinstance(is_adv_prop, bool) else (adv_raw == 1)
            adv_name_prop = getattr(message, "advanced_mode_name", None)
            adv_name = (
                adv_name_prop
                if isinstance(adv_name_prop, str) and adv_name_prop
                else _ADVANCED_MODE_NAMES[adv_raw]
            )
            return LoadControlStatus(
                disabled=is_disabled,
                forced=is_forced,
                below_threshold=is_below,
                protection=is_prot,
                local_phase=is_local_phase,
                advanced=is_adv,
                advanced_mode=adv_name,
                advanced_raw=adv_raw,
            )

    # Released OWNd==2.0.3 fallback: Dimension 71 with 6 positional integer fields.
    if getattr(message, "dimension", None) != WHO18_ACTUATOR_DIM_STATUS or parsed_raw is None:
        return None
    disabled_i, forced_i, threshold_i, protection_i, phase_i, adv_raw = parsed_raw
    return LoadControlStatus(
        disabled=disabled_i == 1,
        forced=forced_i == 1,
        below_threshold=threshold_i == 1,
        protection=protection_i == 1,
        local_phase=phase_i == 1,
        advanced=adv_raw == 1,
        advanced_mode=_ADVANCED_MODE_NAMES[adv_raw],
        advanced_raw=adv_raw,
    )


def build_request_actuator_status(where: str) -> OWNCommand | None:
    """Build ``*#18*7N#0*71##`` (Dimension 71 status read), or ``None`` if invalid."""
    wire = wire_load_control_where(where)
    if wire is None:
        return None
    builder = getattr(OWNEnergyCommand, "request_actuator_status", None)
    if callable(builder):
        cmd = builder(wire)
        return cmd if isinstance(cmd, OWNCommand) else None
    parsed = OWNCommand.parse(f"*#18*{wire}*{WHO18_ACTUATOR_DIM_STATUS}##")
    return parsed if isinstance(parsed, OWNCommand) else None


def build_enable_actuator(where: str) -> OWNCommand | None:
    """Build ``*18*71*7N#0##`` (Enable actuator), or ``None`` if invalid."""
    wire = wire_load_control_where(where)
    if wire is None:
        return None
    builder = getattr(OWNEnergyCommand, "enable_actuator", None)
    if callable(builder):
        cmd = builder(wire)
        return cmd if isinstance(cmd, OWNCommand) else None
    parsed = OWNCommand.parse(f"*18*{WHO18_ACTUATOR_WHAT_ENABLE}*{wire}##")
    return parsed if isinstance(parsed, OWNCommand) else None


def build_force_actuator(where: str, duration_tens: int | None = None) -> OWNCommand | None:
    """Build ``*18*73*7N#0##`` (default duration) or ``*18*73#<T>*7N#0##`` (``T = 1..254``)."""
    wire = wire_load_control_where(where)
    if wire is None:
        return None
    if duration_tens is not None:
        if (
            isinstance(duration_tens, bool)
            or not isinstance(duration_tens, int)
            or not (WHO18_ACTUATOR_FORCE_MIN_TENS <= duration_tens <= WHO18_ACTUATOR_FORCE_MAX_TENS)
        ):
            raise ValueError(
                f"WHO 18 force duration_tens must be an int in "
                f"{WHO18_ACTUATOR_FORCE_MIN_TENS}..{WHO18_ACTUATOR_FORCE_MAX_TENS} (got {duration_tens!r})"
            )
    builder = getattr(OWNEnergyCommand, "force_actuator", None)
    if callable(builder):
        cmd = builder(wire, duration_tens) if duration_tens is not None else builder(wire)
        return cmd if isinstance(cmd, OWNCommand) else None
    if duration_tens is not None:
        raw = f"*18*{WHO18_ACTUATOR_WHAT_FORCE}#{duration_tens}*{wire}##"
    else:
        raw = f"*18*{WHO18_ACTUATOR_WHAT_FORCE}*{wire}##"
    parsed = OWNCommand.parse(raw)
    return parsed if isinstance(parsed, OWNCommand) else None


def build_end_force_actuator(where: str) -> OWNCommand | None:
    """Build ``*18*74*7N#0##`` (End forcing), or ``None`` if invalid."""
    wire = wire_load_control_where(where)
    if wire is None:
        return None
    builder = getattr(OWNEnergyCommand, "end_force_actuator", None)
    if callable(builder):
        cmd = builder(wire)
        return cmd if isinstance(cmd, OWNCommand) else None
    parsed = OWNCommand.parse(f"*18*{WHO18_ACTUATOR_WHAT_END_FORCE}*{wire}##")
    return parsed if isinstance(parsed, OWNCommand) else None
