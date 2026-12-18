"""Unified Firmware-Oracle-backed OpenWebNet frame safety engine.

Centralises syntax validation, target gateway resolution (including shared-bus
delegation and warm-standby failover), blanket crash guards, per-gateway crash
guards, and non-blocking caution notices across all transmit paths:

- ``myhome.send_message`` service ([services.py])
- Bus Monitor WebSocket ``check_frame`` and ``send`` ([websocket.py])
- ``thermo_switch`` trigger command validation ([where_grammar.py])
- ``CommandWorkerPool`` pre-wire defense-in-depth ([gateway_sessions.py])

All crash rules are empirically verified against the ``own-firmware-oracle``
16-gateway emulated fleet (13 Linux QEMU + 3 bare-metal; ``origin/main`` + ``origin/pr/92`` boundary sweep).
"""
from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from homeassistant.const import CONF_MAC, CONF_NAME
from OWNd.message import OWNCommand, OWNMessage, OWNSignaling

from .where_grammar import where_param

__all__ = [
    "ALL_EMULATED_GATEWAYS",
    "BLANKET_RULE_COUNT",
    "FrameSafetyVerdict",
    "_MH202_ALL_PROBES_CRASH_RE",
    "_handler_model_key",
    "_is_mh202_who4_crash_frame",
    "active_gateway_protections",
    "evaluate_blanket_crash_safety",
    "evaluate_frame_safety",
    "format_gateway_model",
    "gateway_crash_frame_reason",
    "is_valid_ascii_own_frame",
    "parse_sendable_frame",
    "resolve_effective_target",
    "who4_bt_termo_crash_verdict",
]

_MISSING = object()

ALL_EMULATED_GATEWAYS: frozenset[str] = frozenset(
    {
        "3488",
        "F450",
        "F453",
        "F453AV",
        "F454",
        "F455",
        "F459",
        "F460",
        "F461",
        "H4684",
        "L4686SDK",
        "MH200",
        "MH200N",
        "MH201",
        "MH202",
        "MYHOMESERVER1",
    }
)

_WHO4_DIM22_MODELS: tuple[str, ...] = (
    "3488",
    "F450",
    "F453",
    "F453AV",
    "F454",
    "F459",
    "F460",
    "F461",
    "MH200N",
    "MYHOMESERVER1",
)
_WHO18_DIM52_MODELS: tuple[str, ...] = ("3488", "F460", "F461")
_WHO1_EMPTY_WHERE_MODELS: tuple[str, ...] = ("MH202",)
_WHO22_BARE_ALL_MODELS: tuple[str, ...] = (
    "3488",
    "F453",
    "F453AV",
    "F454",
    "F459",
    "F460",
    "F461",
    "MH200N",
    "MH202",
    "MYHOMESERVER1",
)
_WHO22_BARE_33_44_45_MODELS: tuple[str, ...] = (
    "3488",
    "F453",
    "F453AV",
    "F454",
    "F459",
    "F460",
    "F461",
    "MH200N",
    "MYHOMESERVER1",
)
_WHO22_UNSTRUCTURED_WHERE_MODELS: tuple[str, ...] = (
    "3488",
    "F453",
    "F453AV",
    "F454",
    "F459",
    "F460",
    "F461",
    "MH200N",
    "MYHOMESERVER1",
)
_WHO4_DIM14_5DIGIT_MODELS: tuple[str, ...] = ("3488", "F460", "F461")
_WHO4_BT_TERMO_GEN_C_D_MODELS: tuple[str, ...] = (
    "3488",
    "F450",
    "F454",
    "F459",
    "F460",
    "F461",
    "MYHOMESERVER1",
)
_WHO13_NET_DIM_MODELS: tuple[str, ...] = ("H4684", "MH200")
_WHO13_DIM50_MODELS: tuple[str, ...] = ("F453", "F453AV", "MH200N")
_L4686SDK_MODELS: tuple[str, ...] = ("L4686SDK",)
_WHO13_WHERE0_CLOCK_RESET_MODELS: tuple[str, ...] = ("F455", "L4686SDK")
# Exact canonical DIMENSION tokens handled locally (or safely without SCS bus output)
# by F455 0x08010f78 (plus 17 in tokenizer 0x08018fac..0x08018fb8) on canonical WHO 13
# empty-WHERE frames. F455 matches both numeric value and exact digit count, so any
# leading-zero spelling (e.g. *#13**00##, *#13**01##, *#13**010*200##), non-local
# dimension, or '#'-subparameter exits 0x08010f78 into Bus/EZ 0x08026ff4.
_F455_WHO13_LOCAL_SAFE_DIM_TOKENS: frozenset[str] = frozenset(
    {"0", "1", "10", "11", "12", "15", "16", "17", "19", "22", "27"}
)
_BAREMETAL_DIAGNOSTIC_WHOS: frozenset[int] = frozenset(
    {1000, 1001, 1004, 1005, 1008, 1013, 1018, 1022}
)
_MH202_MODELS: tuple[str, ...] = ("MH202",)
_NOREPLY_WHO1_WHAT19_MODELS: tuple[str, ...] = ("H4684", "MH200")
_NOREPLY_WHO13_DIM27_MODELS: tuple[str, ...] = ("3488", "MH200", "MH200N", "MYHOMESERVER1")
_ZIGBEE_SERIAL_GATEWAYS: frozenset[str] = frozenset({"3578"})
_ZIGBEE_WHO13_CAUTION_MODELS: tuple[str, ...] = ("3578",)
_EUI64_COMPACT_RE = re.compile(r"^[0-9a-fA-F]{16}$", re.ASCII)

# Blanket WHO 22 bare WHAT values (zero gateways forward these without #params).
# MH202 drops {0, 1, 2, 21, 22, 23} cleanly (nack, silent in sound-who22-bare-power.tsv
# and sound-who22-what-range.cases:15) and crashes on {19, 20, 36..43, 46..53, 57}.
_WHO22_BARE_WHAT_NO_MH202: frozenset[int] = frozenset({0, 1, 2, 21, 22, 23})
_WHO22_BARE_WHAT_BLANKET: frozenset[int] = frozenset(
    {*_WHO22_BARE_WHAT_NO_MH202, 19, 20, *range(36, 44), *range(46, 54), 57}
)
# Per-gateway WHO 22 bare WHAT values (MH202 NACKs them cleanly via *#*0##; 9 bt_multi gateways crash).
_WHO22_BARE_WHAT_PER_GATEWAY: frozenset[int] = frozenset({33, 44, 45})
# WHO 22 2-parameter WHAT values that crash all 9 bt_multi gateways when given only 1 param.
# (0#<mm> and 1#<mm> NULL-check the 3rd strtok at F461 0x5b48 / 0x5c58 and are valid.)
_WHO22_TWO_PARAM_WHAT: frozenset[int] = frozenset({2, 21, 22, 23, 44, 45})
_WHO22_PARAM_REQUIRED_WHAT: frozenset[int] = _WHO22_BARE_WHAT_BLANKET | _WHO22_BARE_WHAT_PER_GATEWAY

BLANKET_RULE_COUNT = 13

_ASCII_OWN_FRAME_RE = re.compile(r"\*[0-9*#]*##", re.ASCII)
_C_ATOI_RE = re.compile(r"^\s*([+-]?[0-9]+)", re.ASCII)
_HASH_OR_WS_ONLY_RE = re.compile(r"^[#\s]+\Z", re.ASCII)
_WHO1_EMPTY_WHERE_RE = re.compile(r"\*#0*1\*##", re.ASCII)
_MH202_ALL_PROBES_CRASH_RE = re.compile(
    r"\*#0*4\*0(?:0[1-9]|[1-9][0-9])(?:[#*][0-9*#]*)?##", re.ASCII
)
_MH202_ALL_PROBES_WHERE_RE = re.compile(
    r"^0(?:0[1-9]|[1-9][0-9])(?:#.*)?$", re.ASCII
)
_WHO18_DIM52_CANONICAL_RE = re.compile(
    r"^\*#18\*[0-9]+(?:#0)?\*52(?:#[0-9]{1,2}#(?:0?[1-9]|1[0-2]))?(?:\*[0-9]+)?##$",
    re.ASCII,
)
_WHO4_DIM22_CANONICAL_PREFIX_RE = re.compile(
    r"^\*#4\*3#(?:[1-9]|[1-9][0-9])#[1-9]\*(?:22|#22\*[^#]*)##$",
    re.ASCII,
)

_PLACEHOLDER_MODEL_KEYS: frozenset[str] = frozenset(
    {
        "",
        "NONE",
        "NULL",
        "GENERIC",
        "GENERICGATEWAY",
        "GATEWAY",
        "UNKNOWN",
        "UNKNOWNMODEL",
        "CUSTOMIP",
        "CUSTOMIPGATEWAY",
        "MYHOME",
    }
)


def _redact_eui64_oui(mac: str) -> str:
    """Redact an 8-octet IEEE EUI-64 down to its 3-octet OUI prefix (``xx:xx:xx``)."""
    if not mac:
        return ""
    stripped = re.sub(r"[.:-]", "", "".join(mac.split()))
    if _EUI64_COMPACT_RE.fullmatch(stripped) is not None:
        lower = stripped.lower()
        return f"{lower[0:2]}:{lower[2:4]}:{lower[4:6]}"
    for sep in (":", "-"):
        if sep in mac:
            parts = mac.strip().split(sep)
            if len(parts) == 8 and all(1 <= len(p) <= 2 for p in parts):
                return ":".join(p.lower().zfill(2) for p in parts[:3])
    return mac


@dataclass(frozen=True, slots=True)
class FrameSafetyVerdict:
    """Structured verdict for an OpenWebNet frame evaluated against a target gateway."""

    valid: bool
    blocked: bool
    severity: Literal["crash", "warning", "invalid"] | None = None
    rule_id: str | None = None
    reason: str | None = None
    scope: Literal["blanket", "gateway"] | None = None
    target_model: str = ""
    target_mac: str = ""
    delegated_from: str | None = None
    affected_models: tuple[str, ...] = ()
    oracle_ref: str | None = None

    def to_dict(self, *, redact_eui64: bool = False) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of this verdict."""
        return {
            "valid": self.valid,
            "blocked": self.blocked,
            "severity": self.severity,
            "rule_id": self.rule_id,
            "reason": self.reason,
            "scope": self.scope,
            "target_model": self.target_model,
            "target_mac": (
                _redact_eui64_oui(self.target_mac) if redact_eui64 else self.target_mac
            ),
            "delegated_from": self.delegated_from,
            "affected_models": list(self.affected_models),
            "oracle_ref": self.oracle_ref,
        }


@dataclass(frozen=True, slots=True)
class _GatewayRuleDescriptor:
    """Static catalog entry for a per-gateway Firmware Oracle crash rule."""

    rule_id: str
    summary: str
    affected_models: tuple[str, ...]
    oracle_ref: str


_GATEWAY_RULE_CATALOG: tuple[_GatewayRuleDescriptor, ...] = (
    _GatewayRuleDescriptor(
        rule_id="who22_bare_what_33_44_45",
        summary="WHO 22 bare WHAT 33/44/45 commands without #parameters crash the sound daemon.",
        affected_models=_WHO22_BARE_33_44_45_MODELS,
        oracle_ref="own-firmware-oracle/sound-who22-what",
    ),
    _GatewayRuleDescriptor(
        rule_id="who13_network_dims_10_11_12",
        summary="WHO 13 network dimensions 10, 11 and 12 crash the gateway daemon.",
        affected_models=_WHO13_NET_DIM_MODELS,
        oracle_ref="own-firmware-oracle/who13-identification",
    ),
    _GatewayRuleDescriptor(
        rule_id="who13_dim50",
        summary="WHO 13 dimension 50 crashes the gateway daemon.",
        affected_models=_WHO13_DIM50_MODELS,
        oracle_ref="own-firmware-oracle/gateway-who13-dimension-range",
    ),
    _GatewayRuleDescriptor(
        rule_id="l4686sdk_who13_clock_reset",
        summary=(
            "WHO 13 empty-WHERE canonical local-dimension time/date reads "
            "(*#13**0## / *#13**1##) and local-dimension non-'#' value-bearing "
            "report forms (*#13**<DIM>*<VAL...>## for canonical DIM in "
            "{0, 1, 10, 11, 12, 15, 16, 17, 19, 22, 27}) ignore the '#' write flag "
            "on L4686SDK and broadcast 00:00:00 / 00/00/0000 onto the SCS bus."
        ),
        affected_models=_L4686SDK_MODELS,
        oracle_ref="own-firmware-oracle/4686SDK_012001",
    ),
    _GatewayRuleDescriptor(
        rule_id="who13_where0_clock_reset",
        summary=(
            "WHO 13 WHERE=0/#0 (mod 2^32) reads/reports (*#13*0*0## / *#13*#0*0## / "
            "*#13*0*1##), leading-zero or non-local empty-WHERE reads/reports "
            "(*#13**00## / *#13**01## / *#13**010*200## / *#13**66*0##), bare-metal "
            "mod-256 WHO > 255 aliases (*#269**0## / *#269*0*0## / *#269*#0*0##), "
            "and mod-256 DIMENSION aliases (*#13**256## / *#13**#256*##) broadcast "
            "zeroed clock/date frames (00:00:00 / 00/00/0000) onto the SCS bus."
        ),
        affected_models=_WHO13_WHERE0_CLOCK_RESET_MODELS,
        oracle_ref="own-firmware-oracle/ownd-audit-frames",
    ),
    _GatewayRuleDescriptor(
        rule_id="mh202_who4_all_probes_001_099",
        summary="WHO 4 3-digit all-probes WHERE (001..099) crashes the thermostat daemon on MH202.",
        affected_models=_MH202_MODELS,
        oracle_ref="own-firmware-oracle/ownd-audit-frames",
    ),
    _GatewayRuleDescriptor(
        rule_id="mh202_who4_status_numeric_invalid",
        summary="WHO 4 dimensionless status with WHERE 000, 100..900, or leading-zero 0001..0099 crashes MH202.",
        affected_models=_MH202_MODELS,
        oracle_ref="own-firmware-oracle/thermo-where-forms",
    ),
    _GatewayRuleDescriptor(
        rule_id="mh202_who4_status_actuator_hash",
        summary=(
            "WHO 4 dimensionless status with actuator #-form WHERE "
            "(Z#N, 0<=Z<=99, 1<=N<=9; or 3+-token ...#L#I, 1<=L<=99, 1<=I<=9) crashes MH202."
        ),
        affected_models=_MH202_MODELS,
        oracle_ref="own-firmware-oracle/thermo-where-forms",
    ),
    _GatewayRuleDescriptor(
        rule_id="mh202_who1_status_where",
        summary="WHO 1 dimensionless status with WHERE 1111, <addr>#4, or <addr>#4#<IF>=19+ crashes MH202.",
        affected_models=_MH202_MODELS,
        oracle_ref="own-firmware-oracle/lights-where-extended",
    ),
)


def is_valid_ascii_own_frame(frame: str) -> bool:
    """True when ``frame`` is a single ASCII OpenWebNet frame bounded by ``*`` and ``##``."""
    return (
        isinstance(frame, str)
        and _ASCII_OWN_FRAME_RE.fullmatch(frame) is not None
        and "##" not in frame[:-2]
    )


_ADDR_TOKEN_RE = re.compile(
    r"\[[0-9A-Fa-f:]+\](?::[0-9]+)?"
    r"|(?:[0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f:]*"
    r"|[0-9A-Fa-f]{2}(?:(?:-[0-9A-Fa-f]{2}){7}|(?:-[0-9A-Fa-f]{2}){5})"
    r"|[0-9A-Fa-f]+(?:[.:][0-9A-Fa-f]+)+",
    re.ASCII,
)


def _norm_model_token(value: object) -> str:
    """Return the upper-case ASCII alphanumeric representation of ``value``."""
    return "".join(ch for ch in str(value).upper() if ch.isalnum())


def _is_placeholder_token(token: str) -> bool:
    """True when an upper-case alphanumeric ``token`` is a known placeholder."""
    if token in _PLACEHOLDER_MODEL_KEYS:
        return True
    while token.endswith("GATEWAY"):
        token = token[: -len("GATEWAY")]
        if token in _PLACEHOLDER_MODEL_KEYS:
            return True
    return False


def _is_placeholder_model_key(value: object, raw_candidate: object = None) -> bool:
    """True when ``value`` normalizes to an onboarding/generic placeholder rather than a model."""
    if _is_placeholder_token(_norm_model_token(value)):
        return True
    if raw_candidate is not None:
        stripped = _ADDR_TOKEN_RE.sub(" ", str(raw_candidate))
        if stripped != str(raw_candidate) and _is_placeholder_token(_norm_model_token(stripped)):
            return True
    return False


def _is_token_int(token: str, target: int) -> bool:
    """True when ``token`` is an ASCII decimal integer equal to ``target``."""
    return token.isascii() and token.isdigit() and int(token) == target


def _is_baremetal_mod256_who_alias(who: int | None, target_who: int) -> bool:
    """True when non-diagnostic ``who > 255`` aliases ``target_who`` mod 256 on F455 / L4686SDK.

    Both F455 (``0x080176b8..0x080176bc``, ``0x080176bc: uxtb r0, r0`` after ``0x08010e70: uxth``)
    and L4686SDK (32-bit diagnostic check ``0x6D66..0x6E38`` then low-byte copy ``0x6E3C``)
    match the 8 diagnostic WHOs (``1000, 1001, 1004, 1005, 1008, 1013, 1018, 1022``) first
    and truncate every other ``WHO`` mod 256 before subsystem dispatch.
    """
    return (
        who is not None
        and who > 255
        and who not in _BAREMETAL_DIAGNOSTIC_WHOS
        and (who & 0xFF) == target_who
    )


def _is_who13_zero_where(raw_where: str) -> bool:
    """True when ``raw_where`` is a single numeric zero (mod 2^32) token with optional leading ``#``.

    Both F455 (``0x08027046..0x08027054``) and L4686SDK (``0xA934``) parse
    ``WHERE`` as unsigned 32-bit and check ``WHERE.count == 1 && WHERE.val[0] == 0``
    without inspecting the ``#`` group prefix, so ``0``, ``00``, ``#0``, ``#00``,
    ``4294967296``, and ``#4294967296`` all enter Bus/EZ WHO 13 (whereas ``256``,
    ``65536``, and 2-subfield ``0#0`` NACK cleanly).
    """
    token = raw_where[1:] if raw_where.startswith("#") else raw_where
    return token.isascii() and token.isdigit() and (int(token) & 0xFFFFFFFF) == 0


def _is_truncated_who13_clock_write(
    raw_dim_token: str, dim: int | None, dim_values: tuple[str, ...]
) -> bool:
    """True when a ``#0`` / ``#1`` (or mod-256 alias) write lacks full numeric ``H*M*S`` or ``DOW*D*M*Y`` values.

    Both F455 (``0x08027056: uxtb r1, r1`` before table ``0x08048230``) and L4686SDK
    (low-byte lookup in ``0xE910`` via ``0xB242 -> 0x7B6A``) truncate ``DIMENSION``
    modulo 256, so truncated ``#256`` / ``#257`` / ``#65536`` writes (accepted as
    ``valid=True`` by ``OWNd``) broadcast zeroed clock/date telegrams.
    """
    if not raw_dim_token.startswith("#") or dim is None or (dim & 0xFF) not in (0, 1):
        return False
    required = 3 if (dim & 0xFF) == 0 else 4
    return len(dim_values) < required or not all(
        v.isascii() and v.isdigit() for v in dim_values[:required]
    )


def _parsed_int(value: Any) -> int | None:
    """Coerce an OWNd numeric attribute to ``int``, returning ``None`` when absent/invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text and text.isascii() and text.isdigit():
        return int(text)
    return None


def _declared_callable(obj: Any, name: str) -> Callable[..., Any] | None:
    """Return ``obj.<name>`` only when declared on ``obj``/its class or explicitly mocked."""
    static = inspect.getattr_static(obj, name, _MISSING)
    if static is _MISSING:
        children = inspect.getattr_static(obj, "_mock_children", None)
        if not isinstance(children, Mapping) or name not in children:
            return None
    attr = getattr(obj, name, None)
    return attr if callable(attr) else None


def _handler_model_key(handler: Any) -> str:
    """Return the normalized gateway model key (``MH202``, ``H4684``, ``3488``, ...) or ``""``."""
    if handler is None:
        return ""
    from .gateway import _ZONE_REQUEST_MODELS, _resolve_model_key

    direct = getattr(handler, "_model_key", None)
    if isinstance(direct, str) and (
        direct in _ZONE_REQUEST_MODELS or direct in _ZIGBEE_SERIAL_GATEWAYS
    ):
        return direct

    raw_gw = getattr(handler, "gateway", None)
    profile = getattr(raw_gw, "profile", None)
    profile_model = getattr(profile, "model_name", None)
    if not isinstance(profile_model, str):
        profile = None
        profile_model = None
    cfg_entry = getattr(handler, "config_entry", None)
    cfg_data = getattr(cfg_entry, "data", None)
    cfg_name = cfg_data.get(CONF_NAME) if isinstance(cfg_data, Mapping) else None
    cfg_title = getattr(cfg_entry, "title", None)
    fallback_key = ""
    for candidate, cand_profile, allow_fallback in (
        (direct, None, True),
        (profile_model, profile, True),
        (getattr(raw_gw, "model_name", None), None, True),
        (getattr(raw_gw, "model", None), None, True),
        (getattr(handler, "model", None), None, True),
        (cfg_name, None, False),
        (cfg_title, None, False),
    ):
        if isinstance(candidate, str) and candidate.strip():
            resolved = _resolve_model_key(candidate, profile=cand_profile)
            if _is_placeholder_model_key(resolved, candidate):
                continue
            if resolved in _ZONE_REQUEST_MODELS or resolved in _ZIGBEE_SERIAL_GATEWAYS:
                return resolved
            if allow_fallback and not fallback_key:
                fallback_key = resolved
    return fallback_key


def _handler_mac(handler: Any) -> str:
    """Safely extract the gateway MAC string from ``handler``, or ``""``."""
    if handler is None:
        return ""
    mac = getattr(handler, "mac", None)
    if isinstance(mac, str) and mac.strip():
        return mac.strip()
    cfg_entry = getattr(handler, "config_entry", None)
    cfg_data = getattr(cfg_entry, "data", None)
    if isinstance(cfg_data, Mapping):
        raw_mac = cfg_data.get(CONF_MAC)
        if isinstance(raw_mac, str) and raw_mac.strip():
            return raw_mac.strip()
    return ""


def format_gateway_model(model: str) -> str:
    """Return the canonical human-readable product casing for a gateway model key."""
    stripped = str(model or "").strip()
    if stripped.upper() == "MYHOMESERVER1":
        return "MyHomeServer1"
    return stripped


def _handler_display_model(handler: Any) -> str:
    """Return a human-readable model label for ``handler`` when its key is empty."""
    model_key = _handler_model_key(handler)
    if model_key:
        return format_gateway_model(model_key)
    raw_gw = getattr(handler, "gateway", None)
    for cand in (
        getattr(raw_gw, "model_name", None),
        getattr(handler, "model", None),
    ):
        if isinstance(cand, str) and cand.strip():
            return format_gateway_model(cand)
    mac = _handler_mac(handler)
    return mac or "primary"


def _target_resolver(obj: Any, peek_name: str, live_name: str) -> Callable[..., Any] | None:
    """Prefer side-effect-free ``peek_name`` unless ``live_name`` is explicitly overridden on ``obj``."""
    inst_dict = getattr(obj, "__dict__", None)
    if isinstance(inst_dict, Mapping) and live_name in inst_dict and peek_name not in inst_dict:
        return _declared_callable(obj, live_name)
    return _declared_callable(obj, peek_name) or _declared_callable(obj, live_name)


def resolve_effective_target(handler: Any, parsed: Any) -> tuple[Any, str | None]:
    """Resolve the gateway handler that will actually transmit ``parsed``.

    WHO 13 and WHO 1013 are gateway-local and always stay on ``handler``.
    Other WHO subsystems follow the side-effect-free ``_peek_delegated_target(parsed)``
    or ``_peek_failover_target(parsed)`` hooks (falling back to ``_delegated_target``
    / ``_failover_target`` for test stubs) with a cycle guard. For ``who == 4``, if
    ``handler`` omits both delegation/failover hooks (as in lightweight mocks),
    falls back to ``_who4_target()``.

    Returns ``(effective_handler, delegated_from_model_or_none)``.
    """
    if handler is None:
        return None, None
    who = _parsed_int(getattr(parsed, "who", getattr(parsed, "_who", None)))
    if who in (13, 1013):
        return handler, None

    current = handler
    visited: set[int] = {id(current)}

    while True:
        delegated_fn = _target_resolver(current, "_peek_delegated_target", "_delegated_target")
        failover_fn = _target_resolver(current, "_peek_failover_target", "_failover_target")
        next_target: Any = None
        if delegated_fn is not None or failover_fn is not None:
            if delegated_fn is not None:
                try:
                    next_target = delegated_fn(parsed)
                except Exception:  # pragma: no cover - defensive against partial doubles
                    next_target = None
            if next_target is None and failover_fn is not None:
                try:
                    next_target = failover_fn(parsed)
                except Exception:  # pragma: no cover - defensive against partial doubles
                    next_target = None
        elif who == 4:
            who4_fn = _declared_callable(current, "_who4_target")
            if who4_fn is not None:
                try:
                    next_target = who4_fn()
                except Exception:  # pragma: no cover - defensive against partial doubles
                    next_target = None

        if next_target is None or id(next_target) in visited:
            break
        visited.add(id(next_target))
        current = next_target

    if current is handler:
        return handler, None
    return current, _handler_display_model(handler)


def _is_mh202_who4_status_numeric_invalid(raw_where: str) -> bool:
    """True for WHO 4 dimensionless status numeric WHERE forms that crash MH202.

    Matches ``000``, ``100..900`` (``dev_type=1`` in ``libthermo.so:0x1b4c``),
    and 4+ digit leading-zero spellings ``0001..0099``
    (``own-firmware-oracle`` ``findings/bt-termo.md`` ``CRASH-06``,
    ``thermo-where-forms.cases:30-42``).
    """
    if not raw_where or not (raw_where.isascii() and raw_where.isdigit()):
        return False
    if len(raw_where) == 3 and raw_where.endswith("00"):
        return True
    if len(raw_where) >= 4 and raw_where.startswith("0"):
        val = int(raw_where)
        return 1 <= val <= 99
    return False


def _is_mh202_who4_status_actuator_hash(raw_where: str) -> bool:
    """True for WHO 4 dimensionless status actuator ``#``-forms that crash MH202.

    ``libopenmsg.so`` (``0x2628``) terminates ``WHERE`` at the first ``##``
    (dropping a trailing ``#`` as in ``*#4*11#4#01###``) and shifts every 4th+
    ``#``-token into ``[0x10]``, leaving the final two tokens in ``[0x14]`` and
    ``[0x18]`` (``0x2568..0x25dc``). ``libthermo.so:device_recognition``
    (``0x1a34..0x1b48``) classifies ``Z#N`` (``0<=Z<=99, 1<=N<=9``) or any
    3+-token ``...#L#I`` (``1<=L<=99, 1<=I<=9``) as ``dev_type=4`` (actuator),
    causing ``libplug_thermo_tr.so`` to dereference NULL on STATE REQUEST.
    """
    if not raw_where or raw_where.startswith("#") or "#" not in raw_where:
        return False
    effective = raw_where[:-1] if raw_where.endswith("#") else raw_where
    if "#" not in effective:
        return False
    parts = effective.split("#")
    if not (
        parts[-2].isascii()
        and parts[-2].isdigit()
        and parts[-1].isascii()
        and parts[-1].isdigit()
    ):  # pragma: no cover - ASCII validated
        return False
    if len(parts) == 2:
        return 0 <= int(parts[0]) <= 99 and 1 <= int(parts[1]) <= 9
    return 1 <= int(parts[-2]) <= 99 and 1 <= int(parts[-1]) <= 9


_MH202_WHO4_RULE_IDS: frozenset[str] = frozenset(
    {
        "mh202_who4_all_probes_001_099",
        "mh202_who4_status_numeric_invalid",
        "mh202_who4_status_actuator_hash",
    }
)


@dataclass(frozen=True, slots=True)
class _StaticModelHandler:
    """Minimal handler stub carrying a fixed ``_model_key``."""

    _model_key: str


_MH202_STATIC_HANDLER = _StaticModelHandler(_model_key="MH202")


def _is_mh202_who1_status_where_crash(raw_where: str) -> bool:
    """True for WHO 1 dimensionless status WHERE forms that crash MH202.

    Matches ``1111``, ``<addr>#4`` (including leading-zero ``#04`` and multi-hop
    trailing ``#4``), and any ``#4#<IF>`` hop with ``int(IF) >= 19``
    (``own-firmware-oracle`` ``lights-where-extended.cases``,
    ``lights-where-forms.cases``). Group addresses like ``#4`` / ``#04`` and
    routed interfaces ``0..18`` (including ``<addr>#4#04``) are excluded.
    """
    if raw_where == "1111":
        return True
    if "#" not in raw_where:
        return False
    parts = raw_where.split("#")
    if raw_where.startswith("#"):
        if len(parts) < 3 or not parts[1]:
            return False
        wp = parts[2:]
    else:
        wp = parts[1:]
    idx = 0
    while idx < len(wp):
        if _is_token_int(wp[idx], 4):
            if idx + 1 >= len(wp):
                return True
            iface = wp[idx + 1]
            if not (iface.isascii() and iface.isdigit()) or int(iface) >= 19:
                return True
            idx += 2
        else:
            idx += 1
    return False


def _is_mh202_who4_crash_frame(frame: str) -> bool:
    """True when ``frame`` triggers any WHO 4 daemon crash on MH202 (010024)."""
    verdict = evaluate_frame_safety(_MH202_STATIC_HANDLER, frame, follow_routing=False)
    return bool(
        verdict.blocked
        and verdict.severity == "crash"
        and verdict.rule_id in _MH202_WHO4_RULE_IDS
    )


def _extract_frame_fields(
    clean: str, parsed: Any
) -> tuple[bool, int | None, int | None, tuple[str, ...], int | None, tuple[str, ...], tuple[str, ...], str, str | None]:
    """Extract canonical integer fields and raw wire tokens from a parsed frame."""
    is_dim_frame = clean.startswith("*#")
    who = _parsed_int(getattr(parsed, "who", getattr(parsed, "_who", None)))
    what = _parsed_int(getattr(parsed, "_what", getattr(parsed, "what", None)))
    what_params = tuple(str(p) for p in (getattr(parsed, "_what_param", None) or ()))
    dim = _parsed_int(getattr(parsed, "dimension", getattr(parsed, "_dimension", None)))
    dim_values = tuple(str(v) for v in (getattr(parsed, "dimension_value", None) or ()))
    where_params = tuple(str(p) for p in where_param(parsed))

    if is_dim_frame:
        raw_fields = clean[2:-2].split("*")
        raw_where = raw_fields[1] if len(raw_fields) >= 2 else ""
        raw_dim_token = raw_fields[2] if len(raw_fields) >= 3 else None
    else:
        raw_fields = clean[1:-2].split("*")
        raw_where = raw_fields[2] if len(raw_fields) >= 3 else ""
        raw_dim_token = None

    return (
        is_dim_frame,
        who,
        what,
        what_params,
        dim,
        dim_values,
        where_params,
        raw_where,
        raw_dim_token,
    )


def _who4_dim22_verdict(
    *,
    valid: bool,
    target_model: str,
    target_mac: str,
    delegated_from: str | None = None,
) -> FrameSafetyVerdict:
    """Build the blanket crash verdict for a refused WHO 4 dimension 22 frame."""
    from . import services as _services

    if _services.services_has_dimension_22_detector():
        reason = (
            "WHO 4 dimension 22 in this form crashes the gateway's thermostat daemon "
            "and is blocked for safety"
        )
    else:
        reason = (
            "WHO 4 dimension 22 frames are blocked as a precaution unless they are "
            "one of the published split forms this installation can recognise"
        )
    return FrameSafetyVerdict(
        valid=valid,
        blocked=True,
        severity="crash",
        rule_id="who4_dim22_no_actuator",
        reason=reason,
        scope="blanket",
        target_model=target_model,
        target_mac=target_mac,
        delegated_from=delegated_from,
        affected_models=_WHO4_DIM22_MODELS,
        oracle_ref="own-firmware-oracle/thermo-dim22",
    )


def _who18_dim52_verdict(
    ownd_reason: str | None,
    *,
    valid: bool,
    target_model: str,
    target_mac: str,
    delegated_from: str | None = None,
) -> FrameSafetyVerdict:
    """Build the blanket crash verdict for a refused WHO 18 dimension 52 frame."""
    return FrameSafetyVerdict(
        valid=valid,
        blocked=True,
        severity="crash",
        rule_id="who18_dim52_invalid_year",
        reason=(
            ownd_reason
            or "WHO 18 dimension 52 outside canonical 1-2 digit year and month 1..12 "
            "crashes F460, F461 and 3488 gateways and corrupts bus frames."
        ),
        scope="blanket",
        target_model=target_model,
        target_mac=target_mac,
        delegated_from=delegated_from,
        affected_models=_WHO18_DIM52_MODELS,
        oracle_ref="own-firmware-oracle/ownd-audit-frames",
    )


def _c_atoi(token: str) -> int | None:
    """Parse a leading base-10 integer the way C ``atoi()``/``strtol()`` does."""
    match = _C_ATOI_RE.match(token)
    return int(match.group(1)) if match else None


def _c_strtol_int32_variants(token: str) -> tuple[int, ...]:
    """Return signed 32-bit ``(int)strtol(token, NULL, 10)`` on ILP32 and LP64."""
    val = _c_atoi(token)
    if val is None:
        return (0,)
    ilp32 = max(-0x8000_0000, min(0x7FFF_FFFF, val))
    clamped64 = max(-0x8000_0000_0000_0000, min(0x7FFF_FFFF_FFFF_FFFF, val))
    lp64 = ((clamped64 + 0x8000_0000) & 0xFFFF_FFFF) - 0x8000_0000
    return (ilp32,) if ilp32 == lp64 else (ilp32, lp64)


def _extract_dove_len(where: str) -> int:
    """Length of ``Extract_dove()`` after ``Assegna_livello_interfaccia()``."""
    if where.startswith("#"):
        return 1 + len(where.lstrip("#").split("#", 1)[0])
    return len(where.split("#", 1)[0])


def who4_bt_termo_crash_verdict(
    clean: str,
    *,
    who: int | None,
    dim: int | None,
    is_dim_frame: bool,
    raw_where: str,
    raw_dim_token: str | None,
    valid: bool,
    target_model: str,
    target_mac: str,
    delegated_from: str | None = None,
) -> FrameSafetyVerdict | None:
    """Evaluate ``bt_termo`` CRASH-01, CRASH-03, and CRASH-04 WHO 4 crash vectors.

    Enforces ``OWNd``'s ``who4_bt_termo_crash_reason()`` (``own-firmware-oracle``
    ``findings/bt-termo.md`` §3.2, §3.6, §6.1) directly in ``frame_safety`` so
    installations running ``OWNd==2.0.2`` remain protected across all paths.
    """
    if who != 4:
        return None

    raw_fields = (clean[2:-2] if is_dim_frame else clean[1:-2]).split("*")
    raw_who = raw_fields[0]

    # CRASH-03a: len(WHO) >= 5 overflows bt_termo's 5-byte Extract_chi() stack buffer
    if len(raw_who) >= 5:
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who4_bt_termo_buffer_overflow",
            reason=(
                f"WHO 4 token '{raw_who}' ({len(raw_who)} chars) overflows bt_termo's "
                "5-byte chi stack buffer on 3488, F460 and F461 gateways (SIGABRT, CRASH-03)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO4_DIM14_5DIGIT_MODELS,
            oracle_ref="own-firmware-oracle/bt-termo",
        )

    # CRASH-01 & CRASH-03 on normal-command WHAT (Extract_cosa 20-byte buffer at 0x7258,
    # and OpenMsg::what() empty-vector SIGSEGV on bare '#' WHAT).
    if not is_dim_frame and len(raw_fields) >= 2:
        raw_what = raw_fields[1]
        if "#" in raw_what and _HASH_OR_WS_ONLY_RE.match(raw_what):
            return FrameSafetyVerdict(
                valid=valid,
                blocked=True,
                severity="crash",
                rule_id="who4_bt_termo_bare_hash_what",
                reason=(
                    "WHO 4 normal command with bare '#' in WHAT dereferences an empty vector "
                    "in bt_termo (SIGSEGV, CRASH-01)."
                ),
                scope="blanket",
                target_model=target_model,
                target_mac=target_mac,
                delegated_from=delegated_from,
                affected_models=_WHO4_DIM22_MODELS,
                oracle_ref="own-firmware-oracle/bt-termo",
            )
        if len(raw_what) >= 20:
            return FrameSafetyVerdict(
                valid=valid,
                blocked=True,
                severity="crash",
                rule_id="who4_bt_termo_buffer_overflow",
                reason=(
                    f"WHO 4 normal command WHAT '{raw_what}' ({len(raw_what)} chars) overflows "
                    "bt_termo's 20-byte cosa stack buffer on 3488, F460 and F461 gateways (SIGABRT, CRASH-03)."
                ),
                scope="blanket",
                target_model=target_model,
                target_mac=target_mac,
                delegated_from=delegated_from,
                affected_models=_WHO4_DIM14_5DIGIT_MODELS,
                oracle_ref="own-firmware-oracle/bt-termo",
            )

    # CRASH-01: bare '#' (or '#'/whitespace-only) WHERE dereferences an empty vector in OpenMsg::where()
    if "#" in raw_where and _HASH_OR_WS_ONLY_RE.match(raw_where):
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who4_bt_termo_bare_hash_where",
            reason=(
                "WHO 4 frame with bare '#' in WHERE dereferences an empty vector "
                "in bt_termo (SIGSEGV, CRASH-01)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO4_DIM22_MODELS,
            oracle_ref="own-firmware-oracle/bt-termo",
        )

    # CRASH-03b: primary WHERE token before '#' >= 10 chars overflows 10-byte Extract_dove() buffer
    dove_len = max(_extract_dove_len(raw_where), _extract_dove_len(raw_where.lstrip()))
    if dove_len >= 10:
        primary_where = (
            "#" + raw_where.lstrip().lstrip("#").split("#", 1)[0]
            if raw_where.lstrip().startswith("#")
            else raw_where.split("#", 1)[0]
        )
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who4_bt_termo_buffer_overflow",
            reason=(
                f"WHO 4 primary WHERE '{primary_where}' ({dove_len} chars) overflows "
                "bt_termo's 10-byte dove stack buffer on 3488, F460 and F461 gateways (SIGABRT, CRASH-03)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO4_DIM14_5DIGIT_MODELS,
            oracle_ref="own-firmware-oracle/bt-termo",
        )

    if not is_dim_frame or raw_dim_token is None or not raw_dim_token.startswith("#"):
        return None

    raw_values = raw_fields[3:]
    dim_num = dim if dim is not None else _c_atoi(raw_dim_token[1:].split("#", 1)[0])

    # CRASH-03c: any WHO 4 dimension write whose first value V0 has len(V0) >= 5
    if raw_values and len(raw_values[0]) >= 5:
        if dim_num == 14:
            return FrameSafetyVerdict(
                valid=valid,
                blocked=True,
                severity="crash",
                rule_id="who4_dim14_5digit_setpoint",
                reason=(
                    f"WHO 4 dimension 14 setpoint write '{raw_values[0]}' has {len(raw_values[0])} digits "
                    "(spec mandates 4-digit 0050..0400) and crashes 3488, F460 and F461 gateways."
                ),
                scope="blanket",
                target_model=target_model,
                target_mac=target_mac,
                delegated_from=delegated_from,
                affected_models=_WHO4_DIM14_5DIGIT_MODELS,
                oracle_ref="own-firmware-oracle/thermo-setpoint-writes-high",
            )
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who4_bt_termo_buffer_overflow",
            reason=(
                f"WHO 4 dimension write value '{raw_values[0]}' ({len(raw_values[0])} chars) overflows "
                "bt_termo's 5-byte value stack buffer on 3488, F460 and F461 gateways (SIGABRT, CRASH-03)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO4_DIM14_5DIGIT_MODELS,
            oracle_ref="own-firmware-oracle/bt-termo",
        )

    # CRASH-04a: WHO 4 dimension #14 write with fewer than 2 non-empty values
    if dim_num == 14 and (
        len(raw_values) < 2
        or not raw_values[0].strip("# \t\r\n")
        or not raw_values[1].strip("# \t\r\n")
    ):
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who4_bt_termo_missing_write_args",
            reason=(
                "WHO 4 dimension #14 write with fewer than 2 values throws an uncaught "
                "exception in bt_termo on F450, F454, F459, 3488, F460, F461 and MyHomeServer1 "
                "(SIGABRT, CRASH-04)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO4_BT_TERMO_GEN_C_D_MODELS,
            oracle_ref="own-firmware-oracle/bt-termo",
        )

    # CRASH-04b: WHO 4 dimension #7 write with M*F in {0*1, 1*1, 2*1, 3*1, 0*31}
    # (including ILP32/LP64 (int32_t)strtol wrap & LONG_MAX clamp on V1) and < 3 values
    if dim_num == 7 and len(raw_values) >= 2:
        m_val = _c_atoi(raw_values[0])
        if m_val is None:
            m_val = 0
        if (
            m_val <= 3
            and any(
                (f_val <= 5 or f_val in (31, 32))
                and _c_atoi(f"{m_val}{f_val}") in (1, 11, 21, 31)
                for f_val in _c_strtol_int32_variants(raw_values[1])
            )
            and (len(raw_values) < 3 or not raw_values[2].strip("# \t\r\n"))
        ):
            return FrameSafetyVerdict(
                valid=valid,
                blocked=True,
                severity="crash",
                rule_id="who4_bt_termo_missing_write_args",
                reason=(
                    "WHO 4 dimension #7 setpoint write without a 3rd temperature value throws an "
                    "uncaught exception in bt_termo on F450, F454, F459, 3488, F460, F461 and "
                    "MyHomeServer1 (SIGABRT, CRASH-04)."
                ),
                scope="blanket",
                target_model=target_model,
                target_mac=target_mac,
                delegated_from=delegated_from,
                affected_models=_WHO4_BT_TERMO_GEN_C_D_MODELS,
                oracle_ref="own-firmware-oracle/bt-termo",
            )

    return None


def _is_who22_incomplete_speaker_where(is_dim_frame: bool, raw_where: str) -> bool:
    """True for WHO 22 speaker WHERE forms missing ``#<P>`` that SIGSEGV ``bt_multi``."""
    if not raw_where:
        return False
    if not is_dim_frame and raw_where == "3":
        return True
    tokens = raw_where.split("#")
    if len(tokens) >= 2 and tokens[0] == "3":
        return len(tokens) < 3 or not tokens[1] or not tokens[2]
    if len(tokens) >= 2 and tokens[0] == "5" and tokens[1] == "3":
        return len(tokens) < 4 or not tokens[2] or not tokens[3]
    return False


def _evaluate_blanket_rules(
    clean: str,
    parsed: Any,
    *,
    valid: bool,
    target_model: str,
    target_mac: str,
    delegated_from: str | None,
) -> FrameSafetyVerdict | None:
    """Evaluate all blanket crash rules on a parsed or raw-stubbed single frame."""
    from . import services as _services

    if _WHO1_EMPTY_WHERE_RE.fullmatch(clean) is not None:
        return FrameSafetyVerdict(
            valid=False,
            blocked=True,
            severity="crash",
            rule_id="who1_empty_where",
            reason="Empty WHO 1 WHERE (*#1*##) is invalid and crashes the gateway daemon on MH202.",
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO1_EMPTY_WHERE_MODELS,
            oracle_ref="own-firmware-oracle/ownd-audit-frames",
        )

    (
        is_dim_frame,
        who,
        what,
        what_params,
        dim,
        _dim_values,
        where_params,
        raw_where,
        raw_dim_token,
    ) = _extract_frame_fields(clean, parsed)

    # 1. WHO 4 dimension 22 without canonical split-unit actuator form
    if _services.is_refused_dimension_22(clean) or (
        is_dim_frame
        and who == 4
        and dim == 22
        and _WHO4_DIM22_CANONICAL_PREFIX_RE.fullmatch(clean) is None
    ):
        return _who4_dim22_verdict(
            valid=valid,
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
        )

    # 2. WHO 18 dimension 52 invalid year / write / non-canonical spelling
    if is_dim_frame and who == 18 and dim == 52:
        ownd_reason = _services.destructive_frame_reason(clean)
        if ownd_reason is not None or _WHO18_DIM52_CANONICAL_RE.fullmatch(clean) is None:
            return _who18_dim52_verdict(
                ownd_reason,
                valid=valid,
                target_model=target_model,
                target_mac=target_mac,
                delegated_from=delegated_from,
            )

    # 2b. WHO 18 non-write dimension request with >= 10-char grandezza or primary dove
    #     overflows bt_supervisione's 10-byte gr_req[10] / dove_req[10] buffers (SIGABRT on 3488/F460/F461)
    if (
        is_dim_frame
        and who == 18
        and raw_dim_token is not None
        and not raw_dim_token.startswith("#")
        and (len(raw_dim_token) >= 10 or _extract_dove_len(raw_where) >= 10)
    ):
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who18_bt_supervisione_buffer_overflow",
            reason=(
                "WHO 18 dimension request with >= 10-character DIMENSION or primary WHERE "
                "overflows bt_supervisione's 10-byte tracking buffer on 3488, F460 and F461 "
                "gateways (SIGABRT)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO18_DIM52_MODELS,
            oracle_ref="own-firmware-oracle/bt-supervisione",
        )

    # 3. WHO 22 bare WHAT commands (zero gateways forward these without #params)
    if (
        not is_dim_frame
        and who == 22
        and what is not None
        and bool(raw_where)
        and not what_params
        and what in _WHO22_BARE_WHAT_BLANKET
    ):
        bare_models = (
            _WHO22_BARE_33_44_45_MODELS
            if what in _WHO22_BARE_WHAT_NO_MH202
            else _WHO22_BARE_ALL_MODELS
        )
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who22_bare_what_all",
            reason=(
                f"WHO 22 bare WHAT {what} without #parameters crashes the sound daemon "
                "(use the parameterized form with #params)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=bare_models,
            oracle_ref="own-firmware-oracle/sound-who22-what",
        )

    # 3b. WHO 22 incomplete or empty #parameters on 2-param WHATs ({2, 21, 22, 23, 44, 45})
    #     and trailing/empty # on 1-param WHATs (e.g. *22*36#*3#1#1##, *22*33#*3#1#1##)
    if not is_dim_frame and who == 22 and what is not None and bool(raw_where) and what_params:
        non_empty_params = tuple(p for p in what_params if p)
        if (what in _WHO22_TWO_PARAM_WHAT and len(non_empty_params) < 2) or (
            what in _WHO22_PARAM_REQUIRED_WHAT and not non_empty_params
        ):
            missing_models = (
                _WHO22_BARE_33_44_45_MODELS
                if what in (_WHO22_BARE_WHAT_NO_MH202 | _WHO22_BARE_WHAT_PER_GATEWAY)
                else _WHO22_BARE_ALL_MODELS
            )
            return FrameSafetyVerdict(
                valid=valid,
                blocked=True,
                severity="crash",
                rule_id="who22_missing_what_params",
                reason=(
                    f"WHO 22 WHAT {what} with incomplete or empty #parameters crashes the "
                    "sound daemon (provide all required #params)."
                ),
                scope="blanket",
                target_model=target_model,
                target_mac=target_mac,
                delegated_from=delegated_from,
                affected_models=missing_models,
                oracle_ref="own-firmware-oracle/sound-who22-what",
            )

    # 4. WHO 22 status/dimension frame with unstructured WHERE (exempt WHERE == "6")
    if is_dim_frame and who == 22 and bool(raw_where) and not where_params and raw_where != "6":
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who22_unstructured_where",
            reason=(
                f"WHO 22 status/dimension frame with unstructured WHERE '{raw_where}' "
                "crashes the sound daemon (use structured WHERE like 2#S, 3#A#P, 4#A, 5#... or 6)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO22_UNSTRUCTURED_WHERE_MODELS,
            oracle_ref="own-firmware-oracle/who-forwarding-matrix",
        )

    # 4b. WHO 22 incomplete speaker WHERE (bare 3 on commands, 3#<A>, or 5#3#<A> without #<P>)
    if who == 22 and _is_who22_incomplete_speaker_where(is_dim_frame, raw_where):
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="who22_incomplete_speaker_where",
            reason=(
                f"WHO 22 incomplete speaker WHERE '{raw_where}' dereferences NULL in bt_multi "
                "(use full speaker address 3#A#P or 5#3#A#P)."
            ),
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_WHO22_UNSTRUCTURED_WHERE_MODELS,
            oracle_ref="own-firmware-oracle/sound-who22-what",
        )

    # 5. WHO 4 bt_termo CRASH-01 (bare '#'), CRASH-03 (WHO/dove/V0 overflow), CRASH-04 (#14/#7 missing args)
    bt_termo_verdict = who4_bt_termo_crash_verdict(
        clean,
        who=who,
        dim=dim,
        is_dim_frame=is_dim_frame,
        raw_where=raw_where,
        raw_dim_token=raw_dim_token,
        valid=valid,
        target_model=target_model,
        target_mac=target_mac,
        delegated_from=delegated_from,
    )
    if bt_termo_verdict is not None:
        return bt_termo_verdict

    # 6. Fallback hook for any additional OWNd destructive frame classifier
    ownd_reason = _services.destructive_frame_reason(clean)
    if ownd_reason is not None:
        return FrameSafetyVerdict(
            valid=valid,
            blocked=True,
            severity="crash",
            rule_id="ownd_destructive_frame",
            reason=ownd_reason,
            scope="blanket",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=tuple(sorted(ALL_EMULATED_GATEWAYS)),
            oracle_ref="own-firmware-oracle/ownd-audit-frames",
        )

    return None


def _match_per_gateway_crash_rules(
    clean: str, parsed: Any
) -> tuple[tuple[str, str, tuple[str, ...], str], ...]:
    """Return all matching ``(rule_id, reason_template, affected_models, oracle_ref)`` per-gateway crash rules."""
    (
        is_dim_frame,
        who,
        what,
        what_params,
        dim,
        dim_values,
        _where_params,
        raw_where,
        raw_dim_token,
    ) = _extract_frame_fields(clean, parsed)

    matches: list[tuple[str, str, tuple[str, ...], str]] = []

    if (
        not is_dim_frame
        and who == 22
        and what is not None
        and bool(raw_where)
        and not what_params
        and what in _WHO22_BARE_WHAT_PER_GATEWAY
    ):
        matches.append(
            (
                "who22_bare_what_33_44_45",
                f"WHO 22 bare WHAT {what} without #parameters crashes the sound daemon",
                _WHO22_BARE_33_44_45_MODELS,
                "own-firmware-oracle/sound-who22-what",
            )
        )

    if is_dim_frame and who == 13 and dim in (10, 11, 12):
        matches.append(
            (
                "who13_network_dims_10_11_12",
                "WHO 13 network dimensions 10, 11 and 12 crash the gateway daemon",
                _WHO13_NET_DIM_MODELS,
                "own-firmware-oracle/who13-identification",
            )
        )

    if is_dim_frame and who == 13 and dim == 50:
        matches.append(
            (
                "who13_dim50",
                "WHO 13 dimension 50 crashes the gateway daemon",
                _WHO13_DIM50_MODELS,
                "own-firmware-oracle/gateway-who13-dimension-range",
            )
        )

    is_aliased_who13 = _is_baremetal_mod256_who_alias(who, 13)
    if (
        is_dim_frame
        and not isinstance(parsed, _RawFrameStub)
        and (who == 13 or is_aliased_who13)
        and raw_dim_token is not None
    ):
        # In the shared bare-metal tokenizer (F455 0x08018ee4 / L4686SDK 0x802C),
        # any frame with trailing '*VAL...' without a leading '#' on DIMENSION leaves
        # both the write dimension (0) and payload zeroed, and both Bus/EZ WHO 13
        # dispatchers truncate DIMENSION mod 256 (F455 0x08027056 uxtb r1, r1 ->
        # 0x08048230; L4686SDK low-byte lookup in 0xE910 via 0xB242 -> 0x7B6A).
        # Thus bare DIM 0/1 (or mod-256 aliases like 256/257/512/65536), non-'#'
        # value-bearing report forms, and truncated #0/#1/#256/#257 writes broadcast
        # zeroed 00:00:00 / 00/00/0000 telegrams onto the SCS bus.
        is_mod256_clock_dim = dim is not None and (dim & 0xFF) in (0, 1)
        is_non_hash_clock_reset = not raw_dim_token.startswith("#") and (
            is_mod256_clock_dim or bool(dim_values)
        )
        is_truncated_clock_write = _is_truncated_who13_clock_write(
            raw_dim_token, dim, dim_values
        )
        if is_non_hash_clock_reset or is_truncated_clock_write:
            if is_aliased_who13 and (
                raw_where == "" or _is_who13_zero_where(raw_where)
            ):
                matches.append(
                    (
                        "who13_where0_clock_reset",
                        (
                            f"WHO {who} aliases WHO 13 mod 256 in bare-metal firmware "
                            "(F455 0x080176bc uxtb / L4686SDK 0x6E3C) and clock-resetting "
                            f"frame ({clean}) broadcasts zeroed clock/date frames "
                            "(00:00:00 / 00/00/0000) onto the SCS bus"
                        ),
                        _WHO13_WHERE0_CLOCK_RESET_MODELS,
                        "own-firmware-oracle/ownd-audit-frames",
                    )
                )
            elif raw_where == "":
                # Exact canonical token membership inherently excludes leading-zero
                # spellings (00/01/010), non-local dims, '#'-writes (including
                # truncated writes), '#'-subparameters, and dim > 255 aliases.
                if raw_dim_token in _F455_WHO13_LOCAL_SAFE_DIM_TOKENS:
                    matches.append(
                        (
                            "l4686sdk_who13_clock_reset",
                            (
                                f"WHO 13 empty-WHERE read/report frame ({clean}) "
                                "ignores the '#' write flag (4686SDK_012001.HEX 0xA92C..0xAB58) and "
                                "broadcasts 00:00:00 / 00/00/0000 onto the SCS bus"
                            ),
                            _L4686SDK_MODELS,
                            "own-firmware-oracle/4686SDK_012001",
                        )
                    )
                else:
                    matches.append(
                        (
                            "who13_where0_clock_reset",
                            (
                                f"WHO 13 empty-WHERE frame ({clean}) bypasses F455 exact-token "
                                "local handling (0x08010f78 -> Bus/EZ 0x08026ff4 / 0x08027056 uxtb) "
                                "and L4686SDK (0xA8D4 / 0xE910) and broadcasts zeroed clock/date "
                                "frames (00:00:00 / 00/00/0000) onto the SCS bus"
                            ),
                            _WHO13_WHERE0_CLOCK_RESET_MODELS,
                            "own-firmware-oracle/ownd-audit-frames",
                        )
                    )
            elif _is_who13_zero_where(raw_where):
                matches.append(
                    (
                        "who13_where0_clock_reset",
                        (
                            f"WHO 13 WHERE=0/#0 read/report frame ({clean}) "
                            "broadcasts zeroed clock/date frames (00:00:00 / 00/00/0000) onto the SCS bus"
                        ),
                        _WHO13_WHERE0_CLOCK_RESET_MODELS,
                        "own-firmware-oracle/ownd-audit-frames",
                    )
                )

    if is_dim_frame and who == 4:
        if _MH202_ALL_PROBES_WHERE_RE.fullmatch(raw_where) is not None:
            matches.append(
                (
                    "mh202_who4_all_probes_001_099",
                    "WHO 4 3-digit all-probes WHERE (001..099) crashes the thermostat daemon",
                    _MH202_MODELS,
                    "own-firmware-oracle/ownd-audit-frames",
                )
            )
        elif dim is None and _is_mh202_who4_status_numeric_invalid(raw_where):
            matches.append(
                (
                    "mh202_who4_status_numeric_invalid",
                    f"WHO 4 dimensionless status WHERE '{raw_where}' crashes the thermostat daemon",
                    _MH202_MODELS,
                    "own-firmware-oracle/thermo-where-forms",
                )
            )
        elif dim is None and _is_mh202_who4_status_actuator_hash(raw_where):
            matches.append(
                (
                    "mh202_who4_status_actuator_hash",
                    f"WHO 4 dimensionless status actuator WHERE '{raw_where}' crashes the thermostat daemon",
                    _MH202_MODELS,
                    "own-firmware-oracle/thermo-where-forms",
                )
            )

    if is_dim_frame and who == 1 and dim is None and _is_mh202_who1_status_where_crash(raw_where):
        matches.append(
            (
                "mh202_who1_status_where",
                f"WHO 1 dimensionless status WHERE '{raw_where}' crashes the gateway daemon",
                _MH202_MODELS,
                "own-firmware-oracle/lights-where-extended",
            )
        )

    return tuple(matches)


def _evaluate_noreply_warnings(
    clean: str,
    parsed: Any,
    *,
    target_model: str,
    target_mac: str,
    delegated_from: str | None,
) -> FrameSafetyVerdict | None:
    """Evaluate non-blocking no-reply / session-stall caution rules for ``target_model``."""
    if not target_model:
        return None
    (
        is_dim_frame,
        who,
        what,
        _what_params,
        dim,
        dim_values,
        _where_params,
        _raw_where,
        _raw_dim_token,
    ) = _extract_frame_fields(clean, parsed)

    if not is_dim_frame and who == 1 and what == 19 and target_model in _NOREPLY_WHO1_WHAT19_MODELS:
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="noreply_who1_what19",
            reason=(
                f"WHO 1 WHAT 19 produces no ACK/NACK reply on {target_model} and may stall the command session."
            ),
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_NOREPLY_WHO1_WHAT19_MODELS,
            oracle_ref="own-firmware-oracle/lights-no-reply",
        )

    if is_dim_frame and who == 14 and target_model == "MH202":
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="noreply_who14_request",
            reason=(
                "WHO 14 status/dimension frames produce no ACK/NACK reply on MH202 and may stall the command session."
            ),
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_MH202_MODELS,
            oracle_ref="own-firmware-oracle/actuator-lock-no-reply",
        )

    if (
        is_dim_frame
        and who == 22
        and dim == 6
        and target_model == "MH202"
        and dim_values
        and (_parsed_int(dim_values[0]) or 0) >= 33
    ):
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="noreply_who22_dim6_overflow",
            reason=(
                f"WHO 22 dimension 6 track/station {dim_values[0]} (>= 33) produces no ACK/NACK "
                "reply on MH202 and may stall the command session."
            ),
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_MH202_MODELS,
            oracle_ref="own-firmware-oracle/sound-who22",
        )

    if (
        not is_dim_frame
        and who == 22
        and what is not None
        and (what in (54, 60) or what >= 99)
        and target_model == "MH202"
    ):
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="noreply_who22_high_what",
            reason=(
                f"WHO 22 WHAT {what} produces no ACK/NACK reply on MH202 and may stall the command session."
            ),
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_MH202_MODELS,
            oracle_ref="own-firmware-oracle/sound-who22-no-reply",
        )

    if is_dim_frame and who == 13 and dim == 27 and target_model in _NOREPLY_WHO13_DIM27_MODELS:
        display_target = format_gateway_model(target_model)
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="noreply_who13_dim27",
            reason=(
                f"WHO 13 dimension 27 can stall the command session on {display_target} "
                "(no ACK when the stored descriptor is empty)."
            ),
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_NOREPLY_WHO13_DIM27_MODELS,
            oracle_ref="own-firmware-oracle/who13-identification",
        )

    return None


def _evaluate_zigbee_caution_warnings(
    clean: str,
    parsed: Any,
    *,
    target_handler: Any,
    target_model: str,
    target_mac: str,
    delegated_from: str | None,
) -> FrameSafetyVerdict | None:
    """Evaluate non-blocking warnings for destructive OpenZigBee WHO 13 network/reset commands."""
    (
        is_dim_frame,
        who,
        what,
        what_params,
        _dim,
        _dim_values,
        where_params,
        raw_where,
        _raw_dim_token,
    ) = _extract_frame_fields(clean, parsed)
    if is_dim_frame or who != 13 or what_params:
        return None
    is_zigbee_target = (
        target_model in ("3578", "")
        or getattr(target_handler, "is_zigbee_address_family", False) is True
    )
    if what == 30 and not raw_where and is_zigbee_target:
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="zigbee_who13_create_network",
            reason=(
                "WHO 13 WHAT 30 (*13*30*##) creates a new ZigBee PAN, wiping the existing "
                "network and leaving it open."
            ),
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_ZIGBEE_WHO13_CAUTION_MODELS,
            oracle_ref="openwebnet-zigbee-v4.0/who13-network",
        )
    if (
        what == 34
        and (not raw_where or "9" in where_params)
        and (is_zigbee_target or "9" in where_params)
    ):
        reason = (
            f"WHO 13 WHAT 34 ({clean}) ejects the addressed ZigBee product from the PAN."
            if raw_where
            else "WHO 13 WHAT 34 (*13*34*##) instructs the OpenZigBee coordinator to leave the PAN."
        )
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="zigbee_who13_leave_network",
            reason=reason,
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_ZIGBEE_WHO13_CAUTION_MODELS,
            oracle_ref="openwebnet-zigbee-v4.0/who13-network",
        )
    if what == 22 and not raw_where and is_zigbee_target:
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="zigbee_who13_reset_interface",
            reason=(
                "WHO 13 WHAT 22 (*13*22*##) resets the OpenZigBee USB interface and clears "
                "Supervisor mode."
            ),
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=_ZIGBEE_WHO13_CAUTION_MODELS,
            oracle_ref="openwebnet-zigbee-v4.0/who13-reset",
        )
    return None


@dataclass(frozen=True, slots=True)
class _RawFrameStub:
    """Wire-token fallback representation for ASCII frames rejected by OWNMessage.parse."""

    who: int | None = None
    _what: int | None = None
    _what_param: tuple[str, ...] = ()
    dimension: int | None = None
    dimension_value: tuple[str, ...] = ()
    is_dimension_writing: bool = False
    _where_param: tuple[str, ...] = ()


def _raw_where_params(raw_where: str) -> tuple[str, ...]:
    """Extract ``#``-parameters after the base address or ``#group`` token."""
    body = raw_where[1:] if raw_where.startswith("#") else raw_where
    parts = body.split("#")
    return tuple(parts[1:]) if len(parts) > 1 else ()


def _build_raw_frame_stub(clean: str) -> _RawFrameStub:
    """Extract wire-level integer/parameter tokens from an unparseable ASCII frame."""
    if clean.startswith("*#"):
        fields = clean[2:-2].split("*")
        who = _parsed_int(fields[0]) if fields else None
        raw_where = fields[1] if len(fields) >= 2 else ""
        dim: int | None = None
        is_write = False
        dim_values: tuple[str, ...] = ()
        if len(fields) >= 3:
            is_write = fields[2].startswith("#")
            dim_head = (fields[2][1:] if is_write else fields[2]).split("#", 1)[0]
            dim = _parsed_int(dim_head)
            dim_values = tuple(fields[3:])
        return _RawFrameStub(
            who=who,
            dimension=dim,
            dimension_value=dim_values,
            is_dimension_writing=is_write,
            _where_param=_raw_where_params(raw_where),
        )
    fields = clean[1:-2].split("*")
    if len(fields) < 3:
        return _RawFrameStub(who=_parsed_int(fields[0]) if fields else None)
    what_parts = fields[1].split("#")
    return _RawFrameStub(
        who=_parsed_int(fields[0]),
        _what=_parsed_int(what_parts[0]),
        _what_param=tuple(what_parts[1:]) if len(what_parts) > 1 else (),
        _where_param=_raw_where_params(fields[2]),
    )


def _invalid_format_verdict(clean: str, *, base_model: str, base_mac: str) -> FrameSafetyVerdict:
    """Return the standard invalid_frame_format verdict."""
    return FrameSafetyVerdict(
        valid=False,
        blocked=True,
        severity="invalid",
        rule_id="invalid_frame_format",
        reason=f"Invalid OpenWebNet frame format: {clean}",
        target_model=base_model,
        target_mac=base_mac,
    )


def parse_sendable_frame(
    frame: str,
    *,
    parse_fn: Callable[[str], Any] | None = None,
    gateway: Any = None,
) -> OWNCommand | None:
    """Parse ``frame`` into a sendable ``OWNCommand`` using the unified transmit predicate.

    Accepts canonical ``OWNCommand.parse`` results as well as valid generic
    OpenWebNet frames (such as unregistered subsystems like ``*#99*1##`` or
    ``*99*1*1##``) via ``OWNCommand(frame)``, while rejecting ``OWNSignaling``
    frames, parser exceptions (such as truncated ``WHO = 13`` clock writes),
    and malformed strings.
    """
    if not frame or not is_valid_ascii_own_frame(frame):
        return None
    try:
        parsed_msg = (
            parse_fn(frame)
            if parse_fn is not None
            else OWNMessage.parse(frame, gateway=gateway)
        )
    except Exception:
        return None
    if isinstance(parsed_msg, OWNSignaling):
        return None
    if parsed_msg is not None and not getattr(parsed_msg, "is_valid", False):
        return None
    if isinstance(parsed_msg, OWNCommand):
        return parsed_msg
    try:
        cmd = (
            OWNCommand.parse(frame, gateway=gateway)
            if gateway is not None
            else OWNCommand.parse(frame)
        )
        if cmd is None:
            cmd = OWNCommand(frame)
    except Exception:
        return None
    return cmd if getattr(cmd, "is_valid", False) else None


def _parse_or_raw_stub(
    clean: str, *, base_model: str, base_mac: str, gateway: Any = None
) -> tuple[Any, bool, FrameSafetyVerdict | None]:
    """Validate single-frame ASCII syntax and parse via OWNd, falling back to a wire-token stub."""
    if not clean or not is_valid_ascii_own_frame(clean):
        return None, False, _invalid_format_verdict(clean, base_model=base_model, base_mac=base_mac)

    try:
        parsed_msg = (
            OWNMessage.parse(clean, gateway=gateway)
            if gateway is not None
            else OWNMessage.parse(clean)
        )
    except Exception:
        return _build_raw_frame_stub(clean), False, None

    if isinstance(parsed_msg, OWNSignaling):
        return None, False, FrameSafetyVerdict(
            valid=False,
            blocked=True,
            severity="invalid",
            rule_id="signaling_frame",
            reason=f"Signaling frames ({clean}) cannot be sent as commands.",
            target_model=base_model,
            target_mac=base_mac,
        )

    cmd = parse_sendable_frame(clean, parse_fn=lambda _f: parsed_msg, gateway=gateway)
    if cmd is not None:
        return cmd, True, None

    return _build_raw_frame_stub(clean), False, None


def evaluate_blanket_crash_safety(frame: str) -> FrameSafetyVerdict:
    """Evaluate syntax and blanket crash rules without a gateway handler."""
    clean = str(frame).strip()
    parsed, is_valid, hard_verdict = _parse_or_raw_stub(clean, base_model="", base_mac="")
    if hard_verdict is not None:
        return hard_verdict

    blanket = _evaluate_blanket_rules(
        clean,
        parsed,
        valid=is_valid,
        target_model="",
        target_mac="",
        delegated_from=None,
    )
    if blanket is not None:
        return blanket

    if not is_valid:
        return _invalid_format_verdict(clean, base_model="", base_mac="")

    return FrameSafetyVerdict(valid=True, blocked=False)


def evaluate_frame_safety(
    handler: Any,
    frame: str,
    *,
    follow_routing: bool = True,
) -> FrameSafetyVerdict:
    """Evaluate ``frame`` against syntax, blanket crash, per-gateway crash, and caution rules."""
    clean = str(frame).strip()
    base_model = _handler_model_key(handler)
    base_mac = _handler_mac(handler)

    parsed, is_valid, hard_verdict = _parse_or_raw_stub(
        clean,
        base_model=base_model,
        base_mac=base_mac,
        gateway=getattr(handler, "profile", None),
    )
    if hard_verdict is not None:
        return hard_verdict

    if follow_routing and handler is not None:
        target_handler, delegated_from = resolve_effective_target(handler, parsed)
    else:
        target_handler, delegated_from = handler, None

    target_model = _handler_model_key(target_handler)
    target_mac = _handler_mac(target_handler)

    blanket = _evaluate_blanket_rules(
        clean,
        parsed,
        valid=is_valid,
        target_model=target_model,
        target_mac=target_mac,
        delegated_from=delegated_from,
    )
    if blanket is not None:
        return blanket

    gw_matches = _match_per_gateway_crash_rules(clean, parsed)
    for rule_id, base_reason, affected_models, oracle_ref in gw_matches:
        if target_model in affected_models:
            return FrameSafetyVerdict(
                valid=is_valid,
                blocked=True,
                severity="crash",
                rule_id=rule_id,
                reason=f"{base_reason} on {format_gateway_model(target_model)}.",
                scope="gateway",
                target_model=target_model,
                target_mac=target_mac,
                delegated_from=delegated_from,
                affected_models=affected_models,
                oracle_ref=oracle_ref,
            )
    if (
        gw_matches
        and is_valid
        and target_model not in ALL_EMULATED_GATEWAYS
        and target_model not in _ZIGBEE_SERIAL_GATEWAYS
    ):
        model_desc = format_gateway_model(target_model) or "unknown"
        all_affected = tuple(
            dict.fromkeys(m for _, _, models, _ in gw_matches for m in models)
        )
        details = "; ".join(
            f"{base_reason} on {', '.join(format_gateway_model(m) for m in models)}"
            for _, base_reason, models, _ in gw_matches
        )
        return FrameSafetyVerdict(
            valid=True,
            blocked=False,
            severity="warning",
            rule_id="unknown_gateway_model_specific",
            reason=(
                f"{details}; target gateway model "
                f"({model_desc}) is not emulated in the Firmware Oracle."
            ),
            scope="gateway",
            target_model=target_model,
            target_mac=target_mac,
            delegated_from=delegated_from,
            affected_models=all_affected,
            oracle_ref=gw_matches[0][3],
        )

    if not is_valid:
        return _invalid_format_verdict(clean, base_model=base_model, base_mac=base_mac)

    zigbee_caution = _evaluate_zigbee_caution_warnings(
        clean,
        parsed,
        target_handler=target_handler,
        target_model=target_model,
        target_mac=target_mac,
        delegated_from=delegated_from,
    )
    if zigbee_caution is not None:
        return zigbee_caution

    noreply = _evaluate_noreply_warnings(
        clean,
        parsed,
        target_model=target_model,
        target_mac=target_mac,
        delegated_from=delegated_from,
    )
    if noreply is not None:
        return noreply

    return FrameSafetyVerdict(
        valid=True,
        blocked=False,
        target_model=target_model,
        target_mac=target_mac,
        delegated_from=delegated_from,
    )


def gateway_crash_frame_reason(handler: Any, frame: str) -> str | None:
    """Return a refusal reason when ``frame`` triggers a per-gateway crash rule on ``handler``."""
    verdict = evaluate_frame_safety(handler, frame)
    if verdict.blocked and verdict.severity == "crash" and verdict.scope == "gateway":
        return verdict.reason
    return None


def active_gateway_protections(handler: Any) -> dict[str, Any]:
    """Return a JSON-serializable summary of active crash protections for ``handler``."""
    from .gateway import KNOWN_GATEWAY_MODELS

    known_models = KNOWN_GATEWAY_MODELS | _ZIGBEE_SERIAL_GATEWAYS
    model_key = _handler_model_key(handler)
    model_known = bool(model_key and model_key in known_models)
    gateway_rules = [
        {
            "rule_id": rule.rule_id,
            "summary": rule.summary,
            "oracle_ref": rule.oracle_ref,
        }
        for rule in _GATEWAY_RULE_CATALOG
        if model_key and model_key in rule.affected_models
    ]

    delegated_peers: list[dict[str, Any]] = []
    if handler is not None:
        delegated_away = getattr(handler, "delegated_away_whos", None)
        get_sec = _declared_callable(handler, "_get_secondary_for_who")
        if (
            isinstance(delegated_away, (set, frozenset, list, tuple))
            and get_sec is not None
        ):
            by_peer: dict[int, tuple[Any, list[int]]] = {}
            for raw_who in delegated_away:
                who_int = _parsed_int(raw_who)
                if who_int is None:  # pragma: no cover - delegated_away_whos holds ints
                    continue
                try:
                    peer = get_sec(who_int)
                except Exception:  # pragma: no cover - defensive against partial doubles
                    peer = None
                if peer is None or peer is handler:  # pragma: no cover - defensive
                    continue
                entry = by_peer.setdefault(id(peer), (peer, []))
                entry[1].append(who_int)
            for peer, whos in by_peer.values():
                peer_key = _handler_model_key(peer)
                delegated_peers.append(
                    {
                        "role": "secondary",
                        "model_key": peer_key if peer_key in known_models else "",
                        "mac": _handler_mac(peer),
                        "whos": sorted(set(whos)),
                    }
                )

        get_standby = _declared_callable(handler, "_get_standby_gateway")
        if get_standby is not None:
            try:
                standby = get_standby()
            except Exception:  # pragma: no cover - defensive against partial doubles
                standby = None
            if standby is not None and standby is not handler:
                standby_key = _handler_model_key(standby)
                delegated_peers.append(
                    {
                        "role": "standby",
                        "model_key": standby_key if standby_key in known_models else "",
                        "mac": _handler_mac(standby),
                        "active": getattr(handler, "failover_active", False) is True,
                    }
                )

    return {
        "model_key": model_key if model_known else "",
        "model_known": model_known,
        "blanket_rule_count": BLANKET_RULE_COUNT,
        "gateway_rules": gateway_rules,
        "delegated_peers": delegated_peers,
    }
