"""Tests for unified gateway-aware OpenWebNet frame safety engine."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_NAME
from OWNd.connection import get_gateway_profile
from OWNd.message import OWNMessage

from custom_components.myhome import services
from custom_components.myhome.const import ATTR_GATEWAY, ATTR_MESSAGE, DOMAIN
from custom_components.myhome.frame_safety import (
    FrameSafetyVerdict,
    _declared_callable,
    _handler_display_model,
    _handler_mac,
    _handler_model_key,
    _is_mh202_who1_status_where_crash,
    _is_mh202_who4_crash_frame,
    _is_mh202_who4_status_actuator_hash,
    _is_mh202_who4_status_numeric_invalid,
    _parsed_int,
    active_gateway_protections,
    evaluate_blanket_crash_safety,
    evaluate_frame_safety,
    gateway_crash_frame_reason,
    is_valid_ascii_own_frame,
    resolve_effective_target,
)
from custom_components.myhome.gateway import (
    KNOWN_GATEWAY_MODELS,
    _profile_for_model,
    _resolve_model_key,
)
from custom_components.myhome.gateway_sessions import CommandWorkerPool
from custom_components.myhome.where_grammar import validate_thermo_trigger_command

ALL_13_MODELS: tuple[str, ...] = (
    "3488",
    "F450",
    "F453",
    "F453AV",
    "F454",
    "F459",
    "F460",
    "F461",
    "H4684",
    "MH200",
    "MH200N",
    "MH202",
    "MYHOMESERVER1",
)

WHO22_BARE_ALL_WHATS: tuple[int, ...] = (
    0,
    1,
    2,
    19,
    20,
    21,
    22,
    23,
    *range(36, 44),
    *range(46, 54),
    57,
)

WHO22_33_44_45_CRASH_MODELS: tuple[str, ...] = (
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
WHO22_33_44_45_SAFE_MODELS: tuple[str, ...] = tuple(
    m for m in ALL_13_MODELS if m not in WHO22_33_44_45_CRASH_MODELS
)

WHO13_10_11_12_CRASH_MODELS: tuple[str, ...] = ("H4684", "MH200")
WHO13_10_11_12_SAFE_MODELS: tuple[str, ...] = tuple(
    m for m in ALL_13_MODELS if m not in WHO13_10_11_12_CRASH_MODELS
)

WHO13_DIM50_CRASH_MODELS: tuple[str, ...] = ("F453", "F453AV", "MH200N")
WHO13_DIM50_SAFE_MODELS: tuple[str, ...] = tuple(
    m for m in ALL_13_MODELS if m not in WHO13_DIM50_CRASH_MODELS
)

NON_MH202_MODELS: tuple[str, ...] = tuple(m for m in ALL_13_MODELS if m != "MH202")


def _make_handler(
    model: str = "",
    *,
    mac: str = "00:03:50:aa:bb:cc",
    delegated: Any = None,
    failover: Any = None,
) -> SimpleNamespace:
    """Create a lightweight gateway handler stub for safety-engine tests."""
    return SimpleNamespace(
        _model_key=model,
        mac=mac,
        gateway=SimpleNamespace(model_name=model or "Generic", model=model or "Generic"),
        config_entry=None,
        _delegated_target=delegated if callable(delegated) else (lambda _msg: delegated),
        _failover_target=failover if callable(failover) else (lambda _msg: failover),
    )


# ---------------------------------------------------------------------------
# 1. Hard-blocked blanket crash rules (Rules 1-4, 6-7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", (*ALL_13_MODELS, ""))
@pytest.mark.parametrize(
    "frame",
    [
        "*#4*1*22##",
        "*#4*0*22##",
        "*#4*#0*22##",
        "*#4*#1*22##",
        "*#4*2#1*22##",
        "*#4*2*#22*1*0200*1*0##",
        "*#4*#0*#22*1*0200*1*0##",
    ],
)
def test_rule_who4_dim22_no_actuator_blocked_everywhere(model: str, frame: str) -> None:
    """Rule 1: WHO 4 dim 22 without canonical split WHERE is blanket-blocked."""
    verdict = evaluate_frame_safety(_make_handler(model), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who4_dim22_no_actuator"
    assert verdict.scope == "blanket"
    assert verdict.reason

    blanket = evaluate_blanket_crash_safety(frame)
    assert blanket.blocked is True
    assert blanket.rule_id == "who4_dim22_no_actuator"


@pytest.mark.parametrize("model", (*ALL_13_MODELS, ""))
@pytest.mark.parametrize(
    "frame",
    [
        "*#18*51*52#2026#10##",
        "*#18*51*#52*1##",
        "*#18*51*52#26#13##",
    ],
)
def test_rule_who18_dim52_invalid_year_blocked_everywhere(model: str, frame: str) -> None:
    """Rule 2: WHO 18 dim 52 outside canonical 1-2 digit year / month 1..12 is blanket-blocked."""
    verdict = evaluate_frame_safety(_make_handler(model), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who18_dim52_invalid_year"
    assert verdict.scope == "blanket"

    blanket = evaluate_blanket_crash_safety(frame)
    assert blanket.blocked is True
    assert blanket.rule_id == "who18_dim52_invalid_year"


def test_rule_who18_dim52_canonical_year_month_allowed() -> None:
    """Canonical 2-digit year + valid month WHO 18 dim 52 request is allowed."""
    verdict = evaluate_frame_safety(_make_handler("F461"), "*#18*51*52#26#10##")
    assert verdict.valid is True
    assert verdict.blocked is False


@pytest.mark.parametrize("model", (*ALL_13_MODELS, ""))
def test_rule_who1_empty_where_blocked_everywhere(model: str) -> None:
    """Rule 3: *#1*## is blanket-blocked with valid=False, severity='crash'."""
    verdict = evaluate_frame_safety(_make_handler(model), "*#1*##")
    assert verdict.valid is False
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who1_empty_where"
    assert verdict.scope == "blanket"

    blanket = evaluate_blanket_crash_safety("*#1*##")
    assert blanket.valid is False
    assert blanket.blocked is True
    assert blanket.severity == "crash"
    assert blanket.rule_id == "who1_empty_where"


@pytest.mark.parametrize("what", WHO22_BARE_ALL_WHATS)
def test_rule_who22_bare_what_all_every_what_blocked(what: int) -> None:
    """Rule 4: Every bare WHO 22 WHAT in {0,1,2,19..23,36..43,46..53,57} is blanket-blocked."""
    frame = f"*22*{what}*3#1#1##"
    blanket = evaluate_blanket_crash_safety(frame)
    assert blanket.blocked is True
    assert blanket.severity == "crash"
    assert blanket.rule_id == "who22_bare_what_all"
    assert blanket.scope == "blanket"


@pytest.mark.parametrize("model", (*ALL_13_MODELS, ""))
@pytest.mark.parametrize("frame", ["*22*0*3#1#1##", "*22*1*1##", "*22*19*3#1#1##", "*22*36*3#1#1##", "*22*57*3#1#1##"])
def test_rule_who22_bare_what_all_blocked_across_all_models(model: str, frame: str) -> None:
    """Rule 4 blocks across all 13 emulated gateways and unknown gateways."""
    verdict = evaluate_frame_safety(_make_handler(model), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who22_bare_what_all"
    assert verdict.scope == "blanket"


@pytest.mark.parametrize("model", (*ALL_13_MODELS, ""))
@pytest.mark.parametrize("frame", ["*#22*31##", "*#22*31*1##", "*#22*06##", "*#22*1##", "*#22*0##"])
def test_rule_who22_unstructured_where_blocked_everywhere(model: str, frame: str) -> None:
    """Rule 6: Unstructured WHO 22 status/dim WHERE (except '6') is blanket-blocked."""
    verdict = evaluate_frame_safety(_make_handler(model), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who22_unstructured_where"
    assert verdict.scope == "blanket"

    blanket = evaluate_blanket_crash_safety(frame)
    assert blanket.blocked is True
    assert blanket.rule_id == "who22_unstructured_where"


@pytest.mark.parametrize("model", (*ALL_13_MODELS, ""))
@pytest.mark.parametrize(
    "frame",
    [
        "*#4*1*#14*02500*1##",
        "*#4*#1*#14*02150*3##",
        "*#4*1*#14*123456*1##",
    ],
)
def test_rule_who4_dim14_5digit_setpoint_blocked_everywhere(model: str, frame: str) -> None:
    """Rule 7: WHO 4 dim 14 write with >= 5-digit setpoint is blanket-blocked."""
    verdict = evaluate_frame_safety(_make_handler(model), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who4_dim14_5digit_setpoint"
    assert verdict.scope == "blanket"

    blanket = evaluate_blanket_crash_safety(frame)
    assert blanket.blocked is True
    assert blanket.rule_id == "who4_dim14_5digit_setpoint"


@pytest.mark.parametrize("frame", ["*#4*1*#14*0215*1##", "*#4*1*#14*0250*3##", "*#4*1*14##"])
def test_rule_who4_dim14_valid_4digit_setpoint_allowed(frame: str) -> None:
    """Valid 4-digit WHO 4 dim 14 setpoint writes and dim 14 reads remain allowed."""
    verdict = evaluate_frame_safety(_make_handler("F461"), frame)
    assert verdict.valid is True
    assert verdict.blocked is False


# ---------------------------------------------------------------------------
# 2. Hard-blocked per-gateway crash rules (Rules 5, 8-13)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("what", (33, 44, 45))
@pytest.mark.parametrize("model", WHO22_33_44_45_CRASH_MODELS)
def test_rule_who22_bare_what_33_44_45_blocked_on_crashing_models(model: str, what: int) -> None:
    """Rule 5: Bare WHO 22 WHAT 33/44/45 is blocked on all 9 crashing gateways."""
    verdict = evaluate_frame_safety(_make_handler(model), f"*22*{what}*3#1#1##")
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who22_bare_what_33_44_45"
    assert verdict.scope == "gateway"
    assert verdict.target_model == model


@pytest.mark.parametrize("what", (33, 44, 45))
@pytest.mark.parametrize("model", WHO22_33_44_45_SAFE_MODELS)
def test_rule_who22_bare_what_33_44_45_allowed_on_forwarding_models(model: str, what: int) -> None:
    """Rule 5: Bare WHO 22 WHAT 33/44/45 is allowed on MH202, F450, H4684, MH200."""
    verdict = evaluate_frame_safety(_make_handler(model), f"*22*{what}*3#1#1##")
    assert verdict.valid is True
    assert verdict.blocked is False


@pytest.mark.parametrize("dim", (10, 11, 12))
@pytest.mark.parametrize("model", WHO13_10_11_12_CRASH_MODELS)
def test_rule_who13_network_dims_10_11_12_blocked_on_crashing_models(model: str, dim: int) -> None:
    """Rule 8: WHO 13 dims 10/11/12 are blocked on H4684 and MH200."""
    verdict = evaluate_frame_safety(_make_handler(model), f"*#13**{dim}##")
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who13_network_dims_10_11_12"
    assert verdict.scope == "gateway"
    assert verdict.target_model == model


@pytest.mark.parametrize("dim", (10, 11, 12))
@pytest.mark.parametrize("model", WHO13_10_11_12_SAFE_MODELS)
def test_rule_who13_network_dims_10_11_12_allowed_on_other_models(model: str, dim: int) -> None:
    """Rule 8: WHO 13 dims 10/11/12 are safe on the other 11 emulated gateways."""
    verdict = evaluate_frame_safety(_make_handler(model), f"*#13**{dim}##")
    assert verdict.valid is True
    assert verdict.blocked is False


@pytest.mark.parametrize("model", WHO13_DIM50_CRASH_MODELS)
def test_rule_who13_dim50_blocked_on_crashing_models(model: str) -> None:
    """Rule 9: WHO 13 dim 50 is blocked on F453, F453AV, and MH200N."""
    verdict = evaluate_frame_safety(_make_handler(model), "*#13**50##")
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who13_dim50"
    assert verdict.scope == "gateway"
    assert verdict.target_model == model


@pytest.mark.parametrize("model", WHO13_DIM50_SAFE_MODELS)
def test_rule_who13_dim50_allowed_on_other_models(model: str) -> None:
    """Rule 9: WHO 13 dim 50 is safe on the other 10 emulated gateways."""
    verdict = evaluate_frame_safety(_make_handler(model), "*#13**50##")
    assert verdict.valid is True
    assert verdict.blocked is False


@pytest.mark.parametrize(
    "frame",
    [
        "*#4*001##",
        "*#4*001*0##",
        "*#4*001*#14*0215*1##",
        "*#4*001#4#01##",
        "*#4*009##",
        "*#4*099*0##",
    ],
)
def test_rule_mh202_who4_all_probes_001_099_blocked_on_mh202(frame: str) -> None:
    """Rule 10: 3-digit 001..099 WHO 4 requests crash MH202 regardless of dimension."""
    verdict = evaluate_frame_safety(_make_handler("MH202"), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "mh202_who4_all_probes_001_099"
    assert verdict.scope == "gateway"
    assert verdict.target_model == "MH202"


@pytest.mark.parametrize("model", NON_MH202_MODELS)
def test_rule_mh202_who4_all_probes_001_099_allowed_on_other_models(model: str) -> None:
    """Rule 10: 3-digit 001..099 WHO 4 requests are safe on all 12 non-MH202 gateways."""
    for frame in ("*#4*001##", "*#4*001*0##"):
        verdict = evaluate_frame_safety(_make_handler(model), frame)
        assert verdict.valid is True
        assert verdict.blocked is False


@pytest.mark.parametrize("frame", ["*#4*000##", "*#4*100##", "*#4*0001##", "*#4*0099##", "*#4*00005##"])
def test_rule_mh202_who4_status_numeric_invalid_blocked_on_mh202(frame: str) -> None:
    """Rule 11: Dimensionless WHO 4 numeric WHERE in {000, 100} or len>=4 0..99 crashes MH202."""
    verdict = evaluate_frame_safety(_make_handler("MH202"), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "mh202_who4_status_numeric_invalid"
    assert verdict.scope == "gateway"
    assert verdict.target_model == "MH202"


@pytest.mark.parametrize("model", NON_MH202_MODELS)
def test_rule_mh202_who4_status_numeric_invalid_allowed_on_other_models(model: str) -> None:
    """Rule 11: Dimensionless WHO 4 numeric status forms are safe on non-MH202 models."""
    for frame in ("*#4*000##", "*#4*100##", "*#4*0001##"):
        verdict = evaluate_frame_safety(_make_handler(model), frame)
        assert verdict.valid is True
        assert verdict.blocked is False


@pytest.mark.parametrize(
    "frame",
    [
        "*#4*2#1##",
        "*#4*0#1##",
        "*#4*99#9##",
        "*#4*2#4#01##",
        "*#4*3#1#2##",
        "*#4*2#1#4#01##",
        "*#4*1#2#3#4##",
    ],
)
def test_rule_mh202_who4_status_actuator_hash_blocked_on_mh202(frame: str) -> None:
    """Rule 12: Dimensionless WHO 4 non-#-prefixed actuator hash forms (1<=C<=9) crash MH202."""
    verdict = evaluate_frame_safety(_make_handler("MH202"), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "mh202_who4_status_actuator_hash"
    assert verdict.scope == "gateway"
    assert verdict.target_model == "MH202"


@pytest.mark.parametrize("model", NON_MH202_MODELS)
def test_rule_mh202_who4_status_actuator_hash_allowed_on_other_models(model: str) -> None:
    """Rule 12: Actuator hash dimensionless status forms are safe on non-MH202 models."""
    for frame in ("*#4*2#1##", "*#4*2#4#01##"):
        verdict = evaluate_frame_safety(_make_handler(model), frame)
        assert verdict.valid is True
        assert verdict.blocked is False


@pytest.mark.parametrize(
    "frame",
    [
        "*#1*1111##",
        "*#1*11#4##",
        "*#1*0#4##",
        "*#1*11#4#19##",
        "*#1*11#4#99##",
        "*#1*0#4#20##",
    ],
)
def test_rule_mh202_who1_status_where_blocked_on_mh202(frame: str) -> None:
    """Rule 13: Dimensionless WHO 1 status WHERE 1111, <addr>#4, <addr>#4#>=19 crashes MH202."""
    verdict = evaluate_frame_safety(_make_handler("MH202"), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "mh202_who1_status_where"
    assert verdict.scope == "gateway"
    assert verdict.target_model == "MH202"


@pytest.mark.parametrize("model", NON_MH202_MODELS)
def test_rule_mh202_who1_status_where_allowed_on_other_models(model: str) -> None:
    """Rule 13: WHO 1 status WHERE forms are forwarded/safe on all 12 non-MH202 gateways."""
    for frame in ("*#1*1111##", "*#1*11#4##", "*#1*11#4#19##"):
        verdict = evaluate_frame_safety(_make_handler(model), frame)
        assert verdict.valid is True
        assert verdict.blocked is False


# ---------------------------------------------------------------------------
# 3. False-positive regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ALL_13_MODELS)
@pytest.mark.parametrize(
    "frame",
    [
        "*#22*6##",
        "*#22*6*12##",
        "*#22*2#1##",
        "*22*36#1*3#1#1##",
        "*22*33#3*2#1##",
        "*22*1#1#1*3#1#1##",
        "*22*0#1#1*3#1#1##",
        "*22*19#1*3#1#1##",
        "*#4*3#1#1*22##",
    ],
)
def test_false_positive_regressions_allowed_across_all_models(model: str, frame: str) -> None:
    """Valid WHO 22 WHERE=6, structured WHERE, parameterized WHATs, and WHO 4 split reads pass."""
    verdict = evaluate_frame_safety(_make_handler(model), frame)
    assert verdict.valid is True
    assert verdict.blocked is False
    assert verdict.severity is None


@pytest.mark.parametrize(
    "frame",
    [
        "*#4*11#4#00##",
        "*#4*11#4#0##",
        "*#4*2#0##",
        "*#4*2#1#4#00##",
        "*#4*100*15##",
        "*#4*000*0##",
        "*#4*0001*0##",
        "*#4*101##",
        "*#4*0100*0##",
        "*#4*#0##",
        "*#4*#0#1##",
        "*#4*2#1*20##",
        "*#4*2#4#12##",
        "*#4*3#0#2##",
        "*#4*1#2#0#4##",
        "*#1*11#4#18##",
        "*#1*11#4#01##",
        "*#1*9999##",
        "*1*1*11#4#19##",
        "*#1*11#4#19*1##",
    ],
)
def test_false_positive_regressions_allowed_on_mh202(frame: str) -> None:
    """Confirmed-safe MH202 WHO 4 (C==0, dim reads, 101) and WHO 1 (IF<=18, 9999, cmds) pass."""
    verdict = evaluate_frame_safety(_make_handler("MH202"), frame)
    assert verdict.valid is True
    assert verdict.blocked is False
    assert verdict.severity is None


def test_who4_dim22_split_blocked_when_ownd_detector_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """When services._is_dimension_22_crash_form is None, split form falls back to blanket refusal."""
    monkeypatch.setattr(services, "_is_dimension_22_crash_form", None)
    verdict = evaluate_frame_safety(_make_handler("F461"), "*#4*3#1#1*22##")
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who4_dim22_no_actuator"


# ---------------------------------------------------------------------------
# 4. Leading-zero bypass closures & embedded '##' / invalid / signaling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "frame", "expected_rule"),
    [
        ("H4684", "*#013**10##", "who13_network_dims_10_11_12"),
        ("MH200", "*#13**010##", "who13_network_dims_10_11_12"),
        ("MH200N", "*#13**050##", "who13_dim50"),
        ("F453", "*#013**050##", "who13_dim50"),
        ("MH202", "*#04*001##", "mh202_who4_all_probes_001_099"),
        ("MH202", "*#01*1111##", "mh202_who1_status_where"),
        ("F461", "*22*01*3#1#1##", "who22_bare_what_all"),
        ("F461", "*022*1*3#1#1##", "who22_bare_what_all"),
        ("F461", "*022*33*3#1#1##", "who22_bare_what_33_44_45"),
        ("F461", "*#04*2*#22*1*0215*2*0##", "who4_dim22_no_actuator"),
        ("F461", "*#4*2*#022*1*0215*2*0##", "who4_dim22_no_actuator"),
        ("F461", "*#04*1*#014*02500*1##", "who4_dim14_5digit_setpoint"),
    ],
)
def test_leading_zero_bypass_closures(model: str, frame: str, expected_rule: str) -> None:
    """Leading zeroes in WHO/WHAT/DIM cannot bypass crash rules."""
    verdict = evaluate_frame_safety(_make_handler(model), frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == expected_rule


@pytest.mark.parametrize(
    "multi_frame",
    [
        "*1*1*11##*#13**10##",
        "*1*1*11##*1*0*11##",
        "*1*1*11##*#4*1*22##",
    ],
)
def test_embedded_double_hash_multi_frame_rejected(multi_frame: str) -> None:
    """Concatenated multi-frame payloads with embedded '##' are rejected everywhere."""
    assert is_valid_ascii_own_frame(multi_frame) is False
    assert services.is_valid_ascii_own_frame(multi_frame) is False

    verdict = evaluate_frame_safety(_make_handler("H4684"), multi_frame)
    assert verdict.valid is False
    assert verdict.blocked is True
    assert verdict.severity == "invalid"
    assert verdict.rule_id == "invalid_frame_format"

    blanket = evaluate_blanket_crash_safety(multi_frame)
    assert blanket.valid is False
    assert blanket.blocked is True
    assert blanket.severity == "invalid"
    assert blanket.rule_id == "invalid_frame_format"


@pytest.mark.parametrize("sig_frame", ["*#*1##", "*#*0##", "*#123456789##"])
def test_signaling_frames_rejected(sig_frame: str) -> None:
    """ACK, NACK, and NONCE signaling frames are rejected as signaling_frame."""
    verdict = evaluate_frame_safety(_make_handler("F461"), sig_frame)
    assert verdict.valid is False
    assert verdict.blocked is True
    assert verdict.severity == "invalid"
    assert verdict.rule_id == "signaling_frame"


@pytest.mark.parametrize("bad_frame", ["", "   ", "not_a_frame", "*1*2##", "*foo*bar##", "*1*1*\u0661\u0662##"])
def test_invalid_frame_formats_rejected(bad_frame: str) -> None:
    """Syntactically invalid or non-ASCII frames are rejected as invalid_frame_format."""
    verdict = evaluate_frame_safety(_make_handler("F461"), bad_frame)
    assert verdict.valid is False
    assert verdict.blocked is True
    assert verdict.severity == "invalid"
    assert verdict.rule_id == "invalid_frame_format"


# ---------------------------------------------------------------------------
# 5. Model normalization for 3488 / HOMETOUCH / 067259 / SMARTDES
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_name",
    [
        "3488",
        "BTicino 3488",
        "HOMETOUCH",
        "BTicino HomeTouch",
        "067259",
        "67259",
        "Legrand 067259",
        "SMARTDES",
        "SmartDES",
    ],
)
def test_3488_model_normalization_and_crash_protection(raw_name: str) -> None:
    """3488 and its HOMETOUCH / 067259 / SMARTDES aliases resolve to model key '3488'."""
    assert "3488" in KNOWN_GATEWAY_MODELS
    assert _resolve_model_key(raw_name) == "3488"

    handler = SimpleNamespace(
        gateway=SimpleNamespace(model_name=raw_name, model=raw_name, profile=get_gateway_profile("")),
        config_entry=SimpleNamespace(data={CONF_NAME: raw_name}, title=raw_name),
        mac="00:03:50:34:88:01",
    )
    assert services._handler_model_key(handler) == "3488"

    verdict = evaluate_frame_safety(handler, "*22*33*3#1#1##")
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "who22_bare_what_33_44_45"
    assert verdict.target_model == "3488"


# ---------------------------------------------------------------------------
# 6. Shared-bus delegation, failover routing, WHO 13 locality, _who4_target fallback
# ---------------------------------------------------------------------------


def test_delegated_and_failover_routing_who1_who4_who22() -> None:
    """WHO 1, WHO 4, and WHO 22 follow _delegated_target and _failover_target."""
    mh202 = _make_handler("MH202", mac="00:03:50:00:02:02")
    f461 = _make_handler("F461", mac="00:03:50:00:04:61")

    # Delegation: F461 delegates WHO 1 and WHO 4 to MH202
    f461_delegating = _make_handler(
        "F461",
        mac="00:03:50:00:04:61",
        delegated=lambda msg: mh202 if getattr(msg, "who", None) in (1, 4) else None,
    )
    v_who1 = evaluate_frame_safety(f461_delegating, "*#1*1111##")
    assert v_who1.blocked is True
    assert v_who1.rule_id == "mh202_who1_status_where"
    assert v_who1.target_model == "MH202"
    assert v_who1.delegated_from == "F461"

    v_who4 = evaluate_frame_safety(f461_delegating, "*#4*001##")
    assert v_who4.blocked is True
    assert v_who4.rule_id == "mh202_who4_all_probes_001_099"
    assert v_who4.target_model == "MH202"
    assert v_who4.delegated_from == "F461"

    # Delegation: MH202 delegates WHO 22 to F461
    mh202_delegating = _make_handler(
        "MH202",
        mac="00:03:50:00:02:02",
        delegated=lambda msg: f461 if getattr(msg, "who", None) == 22 else None,
    )
    v_who22 = evaluate_frame_safety(mh202_delegating, "*22*33*3#1#1##")
    assert v_who22.blocked is True
    assert v_who22.rule_id == "who22_bare_what_33_44_45"
    assert v_who22.target_model == "F461"
    assert v_who22.delegated_from == "MH202"

    # Failover: F461 fails over to MH202 when _delegated_target returns None
    f461_failover = _make_handler(
        "F461",
        mac="00:03:50:00:04:61",
        delegated=None,
        failover=lambda _msg: mh202,
    )
    v_fo = evaluate_frame_safety(f461_failover, "*#4*2#1##")
    assert v_fo.blocked is True
    assert v_fo.rule_id == "mh202_who4_status_actuator_hash"
    assert v_fo.target_model == "MH202"
    assert v_fo.delegated_from == "F461"


def test_who13_stays_local_to_primary_ignoring_delegation_and_failover() -> None:
    """WHO 13 / 1013 are gateway-local and never delegate or fail over."""
    f461 = _make_handler("F461", mac="00:03:50:00:04:61")
    h4684 = _make_handler(
        "H4684",
        mac="00:03:50:00:46:84",
        delegated=lambda _msg: f461,
        failover=lambda _msg: f461,
    )
    parsed_13 = OWNMessage.parse("*#13**10##")
    target, delegated_from = resolve_effective_target(h4684, parsed_13)
    assert target is h4684
    assert delegated_from is None

    v_h4684 = evaluate_frame_safety(h4684, "*#13**10##")
    assert v_h4684.blocked is True
    assert v_h4684.rule_id == "who13_network_dims_10_11_12"
    assert v_h4684.target_model == "H4684"
    assert v_h4684.delegated_from is None

    # Reverse: F461 delegating everything to H4684 still evaluates WHO 13 locally on F461 (safe)
    f461_with_h4684 = _make_handler(
        "F461",
        mac="00:03:50:00:04:61",
        delegated=lambda _msg: h4684,
        failover=lambda _msg: h4684,
    )
    v_f461 = evaluate_frame_safety(f461_with_h4684, "*#13**10##")
    assert v_f461.valid is True
    assert v_f461.blocked is False
    assert v_f461.target_model == "F461"
    assert v_f461.delegated_from is None


def test_resolve_effective_target_cycle_guard() -> None:
    """Cyclic delegation links terminate safely without infinite recursion."""
    a = _make_handler("F461", mac="00:03:50:00:00:01")
    b = _make_handler("MH202", mac="00:03:50:00:00:02")
    a._delegated_target = lambda _msg: b
    b._delegated_target = lambda _msg: a

    target, _ = resolve_effective_target(a, OWNMessage.parse("*#4*001##"))
    assert target in (a, b)


def test_mock_handler_who4_target_fallback() -> None:
    """Mock handlers providing only _who4_target() route WHO 4 but leave other WHOs local."""
    mh202_peer = SimpleNamespace(_model_key="MH202", mac="00:03:50:00:02:02")
    f461_stub = SimpleNamespace(
        _model_key="F461",
        mac="00:03:50:00:04:61",
        _who4_target=lambda: mh202_peer,
    )
    v_who4 = evaluate_frame_safety(f461_stub, "*#4*001##")
    assert v_who4.blocked is True
    assert v_who4.rule_id == "mh202_who4_all_probes_001_099"
    assert v_who4.target_model == "MH202"
    assert v_who4.delegated_from == "F461"

    # WHO 1 stays on F461 (not routed via _who4_target)
    v_who1 = evaluate_frame_safety(f461_stub, "*#1*1111##")
    assert v_who1.valid is True
    assert v_who1.blocked is False
    assert v_who1.target_model == "F461"
    assert v_who1.delegated_from is None


# ---------------------------------------------------------------------------
# 7. Non-blocking warning verdicts (4 no-reply rules + unknown gateway)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("frame", "warn_models", "clean_model", "expected_rule"),
    [
        ("*1*19*31##", ("H4684", "MH200"), "F461", "noreply_who1_what19"),
        ("*#14*1##", ("MH202",), "F461", "noreply_who14_request"),
        ("*#14*1*0##", ("MH202",), "F461", "noreply_who14_request"),
        ("*22*54*3#1#1##", ("MH202",), "F461", "noreply_who22_high_what"),
        ("*22*60*3#1#1##", ("MH202",), "F461", "noreply_who22_high_what"),
        ("*22*99*3#1#1##", ("MH202",), "F461", "noreply_who22_high_what"),
        ("*22*120*3#1#1##", ("MH202",), "F461", "noreply_who22_high_what"),
        ("*#13**27##", ("3488", "MH200", "MH200N", "MYHOMESERVER1"), "F461", "noreply_who13_dim27"),
    ],
)
def test_noreply_warning_verdicts(
    frame: str,
    warn_models: tuple[str, ...],
    clean_model: str,
    expected_rule: str,
) -> None:
    """No-reply frames produce non-blocking amber warnings on affected models and clean verdicts elsewhere."""
    for model in warn_models:
        verdict = evaluate_frame_safety(_make_handler(model), frame)
        assert verdict.valid is True
        assert verdict.blocked is False
        assert verdict.severity == "warning"
        assert verdict.rule_id == expected_rule
        assert verdict.reason

    clean = evaluate_frame_safety(_make_handler(clean_model), frame)
    assert clean.valid is True
    assert clean.blocked is False
    assert clean.severity is None


@pytest.mark.parametrize(
    ("frame", "expected_subset"),
    [
        ("*#13**10##", {"H4684", "MH200"}),
        ("*#13**50##", {"F453", "F453AV", "MH200N"}),
        ("*#4*001##", {"MH202"}),
        ("*#4*000##", {"MH202"}),
        ("*#4*2#1##", {"MH202"}),
        ("*#1*1111##", {"MH202"}),
        ("*22*33*3#1#1##", {"3488", "F453", "F453AV", "F454", "F459", "F460", "F461", "MH200N", "MYHOMESERVER1"}),
    ],
)
def test_unknown_gateway_warns_on_model_specific_rules(
    frame: str,
    expected_subset: set[str],
) -> None:
    """Unknown/Generic gateways allow model-specific rules with an amber caution listing affected models."""
    verdict = evaluate_frame_safety(_make_handler(""), frame)
    assert verdict.valid is True
    assert verdict.blocked is False
    assert verdict.severity == "warning"
    assert verdict.rule_id == "unknown_gateway_model_specific"
    assert expected_subset <= set(verdict.affected_models)
    payload = verdict.to_dict()
    assert isinstance(payload["affected_models"], list)
    assert expected_subset <= set(payload["affected_models"])


def test_verdict_to_dict_and_active_gateway_protections() -> None:
    """FrameSafetyVerdict.to_dict() and active_gateway_protections() expose structured metadata."""
    mh202 = _make_handler("MH202", mac="00:03:50:00:02:02")
    verdict = evaluate_frame_safety(mh202, "*#4*001##")
    assert isinstance(verdict, FrameSafetyVerdict)
    as_dict = verdict.to_dict()
    assert as_dict["blocked"] is True
    assert as_dict["severity"] == "crash"
    assert as_dict["rule_id"] == "mh202_who4_all_probes_001_099"
    assert isinstance(as_dict["affected_models"], list)

    prot_mh202 = active_gateway_protections(mh202)
    assert prot_mh202["model_key"] == "MH202"
    assert prot_mh202["model_known"] is True
    assert prot_mh202["blanket_rule_count"] >= 6
    rule_ids = {r["rule_id"] for r in prot_mh202["gateway_rules"]}
    assert {
        "mh202_who4_all_probes_001_099",
        "mh202_who4_status_numeric_invalid",
        "mh202_who4_status_actuator_hash",
        "mh202_who1_status_where",
    } <= rule_ids
    for rule in prot_mh202["gateway_rules"]:
        assert {"rule_id", "summary", "oracle_ref"} <= set(rule)

    prot_unknown = active_gateway_protections(_make_handler(""))
    assert prot_unknown["model_key"] == ""
    assert prot_unknown["model_known"] is False
    assert prot_unknown["blanket_rule_count"] >= 6
    assert prot_unknown["gateway_rules"] == []
    assert isinstance(prot_unknown["delegated_peers"], list)


# ---------------------------------------------------------------------------
# 8. validate_thermo_trigger_command() blanket crash enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_trigger",
    [
        "*#04*2*#22*1*0215*2*0##",
        "*#4*2*#022*1*0215*2*0##",
        "*22*1*3#1#1##",
        "*22*01*3#1#1##",
        "*22*36*3#1#1##",
        "*#4*1*#14*02500*1##",
        "*#18*51*52#2026#10##",
        "*#22*31##",
        "*1*1*12##*#13**10##",
        "*#13**#0*12*00*00##",  # valid OWN frame rejected by _TRIGGER_COMMAND_RE (empty WHERE)
        "*99*1*1##",  # matches _TRIGGER_COMMAND_RE, but OWNCommand.parse() returns None
    ],
)
def test_validate_thermo_trigger_command_rejects_crash_and_bypass_frames(bad_trigger: str) -> None:
    """validate_thermo_trigger_command() refuses leading-zero dim 22, bare WHO 22, 5-digit SP, WHO 18 dim 52."""
    with pytest.raises(ValueError):
        validate_thermo_trigger_command(bad_trigger)


@pytest.mark.parametrize(
    "good_trigger",
    [
        "*#4*3#1#1*#22*0*0215*1*0##",
        "*1*1*12##",
        "*#4*1*#14*0215*1##",
    ],
)
def test_validate_thermo_trigger_command_allows_valid_triggers(good_trigger: str) -> None:
    """Valid split-unit, lighting, and 4-digit setpoint triggers pass validation."""
    assert validate_thermo_trigger_command(good_trigger) == good_trigger


# ---------------------------------------------------------------------------
# 9. CommandWorkerPool defense-in-depth pre-wire refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "crash_frame"),
    [
        ("MH202", "*#4*001##"),
        ("MH202", "*#1*1111##"),
        ("H4684", "*#13**10##"),
        ("L4686SDK", "*#13*0*0##"),
        ("L4686SDK", "*#13*0*1##"),
    ],
)
async def test_command_worker_pool_refuses_crash_frame_before_wire(
    hass: Any,
    model: str,
    crash_frame: str,
) -> None:
    """CommandWorkerPool refuses crash frames on the transmitting handler before record_frame or socket send."""
    ready = asyncio.Event()
    ready.set()

    bus_monitor = MagicMock()
    bus_monitor.record_frame = MagicMock()

    handler = SimpleNamespace(
        hass=hass,
        _model_key=model,
        mac="00:03:50:de:ad:42",
        log_id=f"[{model}]",
        command_session_idle_timeout=5.0,
        bus_monitor=bus_monitor,
        config_entry=None,
        gateway=SimpleNamespace(
            model_name=model,
            model=model,
            profile=SimpleNamespace(max_queue_size=50, command_queue_delay=0.0),
        ),
        _delegated_target=lambda _msg: None,
        _failover_target=lambda _msg: None,
        _on_auth_refused=MagicMock(),
    )

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True, "Message": None})
    fake_session.send = AsyncMock(return_value=True)
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    pool = CommandWorkerPool(handler, event_session_ready=ready)

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        worker_task = asyncio.create_task(pool.sending_loop(0))
        try:
            written_fut = await pool.send(OWNMessage.parse(crash_frame))
            await pool.send_buffer.put(None)
            await asyncio.wait_for(worker_task, timeout=2.0)
        finally:
            if not worker_task.done():
                worker_task.cancel()

    bus_monitor.record_frame.assert_not_called()
    fake_session.send.assert_not_awaited()
    assert written_fut.cancelled() is True
    assert getattr(written_fut, "_not_written", False) is True


async def test_command_worker_pool_continues_sending_safe_frames_after_refusal(hass: Any) -> None:
    """After refusing a crash frame, CommandWorkerPool keeps running and sends subsequent safe frames."""
    ready = asyncio.Event()
    ready.set()

    bus_monitor = MagicMock()
    bus_monitor.record_frame = MagicMock()

    handler = SimpleNamespace(
        hass=hass,
        _model_key="MH202",
        mac="00:03:50:de:ad:43",
        log_id="[MH202]",
        command_session_idle_timeout=5.0,
        bus_monitor=bus_monitor,
        config_entry=None,
        gateway=SimpleNamespace(
            model_name="MH202",
            model="MH202",
            profile=SimpleNamespace(max_queue_size=50, command_queue_delay=0.0),
        ),
        _delegated_target=lambda _msg: None,
        _failover_target=lambda _msg: None,
        _on_auth_refused=MagicMock(),
    )

    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True, "Message": None})
    fake_session.send = AsyncMock(return_value=True)
    fake_session.close = AsyncMock()
    fake_session.last_error = None

    pool = CommandWorkerPool(handler, event_session_ready=ready)

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        worker_task = asyncio.create_task(pool.sending_loop(0))
        try:
            bad_fut = await pool.send(OWNMessage.parse("*#4*001##"))
            ok_fut = await pool.send(OWNMessage.parse("*1*1*12##"))
            await pool.send_buffer.put(None)
            await asyncio.wait_for(worker_task, timeout=2.0)
        finally:
            if not worker_task.done():
                worker_task.cancel()

    assert bad_fut.cancelled() is True
    assert getattr(bad_fut, "_not_written", False) is True
    assert ok_fut.done() is True
    assert ok_fut.cancelled() is False
    bus_monitor.record_frame.assert_called_once()
    assert bus_monitor.record_frame.call_args.kwargs["raw"] == "*1*1*12##"
    fake_session.send.assert_awaited_once()


# ---------------------------------------------------------------------------
# 10. Edge-case helpers, fallbacks, delegated_peers, and send_message warning
# ---------------------------------------------------------------------------


def test_internal_parsing_handler_and_classifier_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cover internal coercion, None-handler, display-model, WHO 1/4 helper, and OWNd fallback branches."""
    # _parsed_int across None, bool, int, numeric string, non-numeric string
    assert _parsed_int(None) is None
    assert _parsed_int(True) is None
    assert _parsed_int(False) is None
    assert _parsed_int(4) == 4
    assert _parsed_int(" 13 ") == 13
    assert _parsed_int("abc") is None
    assert _parsed_int("") is None

    # _declared_callable distinguishes explicit MagicMock children from unconfigured auto-mocks
    plain_mock = MagicMock()
    assert _declared_callable(plain_mock, "_delegated_target") is None
    plain_mock._delegated_target.return_value = None
    assert _declared_callable(plain_mock, "_delegated_target") is plain_mock._delegated_target

    # None handler paths
    assert _handler_model_key(None) == ""
    assert _handler_mac(None) == ""
    assert resolve_effective_target(None, OWNMessage.parse("*1*1*12##")) == (None, None)
    v_none_clean = evaluate_frame_safety(None, "*1*1*12##")
    assert v_none_clean.valid is True
    assert v_none_clean.blocked is False
    assert v_none_clean.target_model == ""
    assert v_none_clean.target_mac == ""

    # _handler_mac config_entry fallback & empty fallback
    from homeassistant.const import CONF_MAC

    mac_from_cfg = SimpleNamespace(
        mac=None,
        config_entry=SimpleNamespace(data={CONF_MAC: " 00:03:50:11:22:33 "}),
    )
    assert _handler_mac(mac_from_cfg) == "00:03:50:11:22:33"
    assert _handler_mac(SimpleNamespace(mac="", config_entry=None)) == ""

    # _handler_display_model fallbacks (raw gateway model_name -> mac -> "primary")
    unknown_with_name = SimpleNamespace(
        _model_key="",
        mac="",
        gateway=SimpleNamespace(model_name="Generic", model="Generic"),
        model=None,
        config_entry=None,
    )
    assert _handler_display_model(unknown_with_name) == "Generic"
    unknown_with_mac = SimpleNamespace(
        _model_key="",
        mac="00:03:50:99:88:77",
        gateway=None,
        model=None,
        config_entry=None,
    )
    assert _handler_display_model(unknown_with_mac) == "00:03:50:99:88:77"
    unknown_bare = SimpleNamespace(
        _model_key="",
        mac="",
        gateway=None,
        model=None,
        config_entry=None,
    )
    assert _handler_display_model(unknown_bare) == "primary"

    # Delegation from unknown primary uses _handler_display_model for delegated_from
    mh202 = _make_handler("MH202", mac="00:03:50:00:02:02")
    unknown_with_mac._delegated_target = lambda _msg: mh202
    v_del_unknown = evaluate_frame_safety(unknown_with_mac, "*#4*001##")
    assert v_del_unknown.blocked is True
    assert v_del_unknown.delegated_from == "00:03:50:99:88:77"

    # follow_routing=False evaluates strictly against primary handler
    f461_delegating = _make_handler("F461", delegated=lambda _msg: mh202)
    v_local = evaluate_frame_safety(f461_delegating, "*#4*001##", follow_routing=False)
    assert v_local.valid is True
    assert v_local.blocked is False
    assert v_local.target_model == "F461"
    assert v_local.delegated_from is None

    # WHO 4 numeric/hash & WHO 1 helper edge cases
    assert _is_mh202_who4_status_numeric_invalid("") is False
    assert _is_mh202_who4_status_numeric_invalid("0000") is False
    assert _is_mh202_who4_status_numeric_invalid("12") is False
    assert _is_mh202_who4_status_actuator_hash("2#abc") is False
    assert _is_mh202_who4_status_actuator_hash("11#") is False
    assert _is_mh202_who4_status_actuator_hash("1#2#3#4#5") is True
    assert _is_mh202_who4_status_actuator_hash("1#2#3#4#0") is False
    assert _is_mh202_who1_status_where_crash("") is False
    assert _is_mh202_who1_status_where_crash("#4") is False
    assert _is_mh202_who1_status_where_crash("11#2") is False
    assert evaluate_frame_safety(mh202, "*#1*#4##").blocked is False
    assert evaluate_frame_safety(mh202, "*#1*11#2##").blocked is False
    assert _is_mh202_who4_crash_frame("*1*1*12##") is False
    assert _is_mh202_who4_crash_frame("*#*1##") is False
    assert _is_mh202_who4_crash_frame("*#1*12##") is False
    assert gateway_crash_frame_reason(_make_handler("F461"), "*1*1*12##") is None

    # OWNd destructive_frame_reason fallback rule (ownd_destructive_frame)
    monkeypatch.setattr(
        services,
        "_ownd_destructive_frame_reason",
        lambda _frame: "synthetic OWNd destructive reason",
    )
    v_ownd = evaluate_frame_safety(_make_handler("F461"), "*1*1*12##")
    assert v_ownd.blocked is True
    assert v_ownd.severity == "crash"
    assert v_ownd.rule_id == "ownd_destructive_frame"
    assert v_ownd.scope == "blanket"
    assert "synthetic OWNd destructive reason" in (v_ownd.reason or "")

    # OWNMessage.parse error & None fallback branches (wire-token fallback still protects crash frames)
    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)
    with patch("custom_components.myhome.frame_safety.OWNMessage.parse", side_effect=ValueError("boom")):
        v_parse_err = evaluate_frame_safety(_make_handler("F461"), "*1*1*12##")
        assert v_parse_err.valid is False
        assert v_parse_err.blocked is True
        assert v_parse_err.rule_id == "invalid_frame_format"
        assert _is_mh202_who4_crash_frame("*#4*001##") is True
        assert _is_mh202_who4_crash_frame("*#4*1*0##") is False

    with patch("custom_components.myhome.frame_safety.OWNMessage.parse", return_value=None):
        v_fallback_ok = evaluate_frame_safety(_make_handler("F461"), "*999*999*999##")
        assert v_fallback_ok.valid is True
        assert v_fallback_ok.blocked is False

        v_fallback_bad = evaluate_frame_safety(_make_handler("F461"), "*1*2##")
        assert v_fallback_bad.valid is False
        assert v_fallback_bad.blocked is True
        assert v_fallback_bad.rule_id == "invalid_frame_format"

    # Bare-metal F455 and MH201 are emulated in ALL_EMULATED_GATEWAYS (no unknown-model warning)
    for bare_metal in ("F455", "MH201"):
        v_bm = evaluate_frame_safety(_make_handler(bare_metal), "*#13**10##")
        assert v_bm.valid is True
        assert v_bm.blocked is False
        assert v_bm.severity is None

    # Unemulated known model (F452) gets unknown_gateway_model_specific warning on model-specific rule
    v_f452 = evaluate_frame_safety(_make_handler("F452"), "*#13**10##")
    assert v_f452.valid is True
    assert v_f452.blocked is False
    assert v_f452.severity == "warning"
    assert v_f452.rule_id == "unknown_gateway_model_specific"


def test_active_gateway_protections_delegated_and_standby_peers() -> None:
    """active_gateway_protections summarizes delegated secondary peers and standby failover peers."""
    mh202 = _make_handler("MH202", mac="00:03:50:00:02:02")
    standby = _make_handler("H4684", mac="00:03:50:00:46:84")

    primary = SimpleNamespace(
        _model_key="F461",
        mac="00:03:50:00:04:61",
        gateway=SimpleNamespace(model_name="F461", model="F461"),
        config_entry=None,
        delegated_away_whos=[4, "1", "bad", 22, 99],
        failover_active=True,
    )
    primary._get_secondary_for_who = lambda who: {
        1: mh202,
        4: mh202,
        22: None,
        99: primary,
    }.get(who)
    primary._get_standby_gateway = lambda: standby

    prot = active_gateway_protections(primary)
    assert prot["model_key"] == "F461"
    assert prot["model_known"] is True
    assert prot["delegated_peers"] == [
        {
            "role": "secondary",
            "model_key": "MH202",
            "mac": "00:03:50:00:02:02",
            "whos": [1, 4],
        },
        {
            "role": "standby",
            "model_key": "H4684",
            "mac": "00:03:50:00:46:84",
            "active": True,
        },
    ]

    # None standby and None handler produce empty delegated_peers
    primary._get_standby_gateway = lambda: None
    primary.delegated_away_whos = []
    assert active_gateway_protections(primary)["delegated_peers"] == []
    assert active_gateway_protections(None)["model_known"] is False


async def test_send_message_logs_warning_and_sends_noreply_caution_frame(
    hass: Any,
    attach_gateway: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """myhome.send_message logs a warning and still transmits non-blocking caution frames."""
    await services.async_setup_services(hass)
    h4684 = _make_handler("H4684", mac="00:03:50:19:46:84")
    h4684.log_id = "[H4684]"
    h4684.send = AsyncMock()
    h4684.send_status_request = AsyncMock()
    attach_gateway("00:03:50:19:46:84", h4684)

    with caplog.at_level("WARNING"):
        await hass.services.async_call(
            DOMAIN,
            services.SERVICE_SEND_MESSAGE,
            {ATTR_GATEWAY: "00:03:50:19:46:84", ATTR_MESSAGE: "*1*19*31##"},
            blocking=True,
        )

    h4684.send.assert_awaited_once()
    assert any("noreply_who1_what19" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 11. Audit regressions (Findings 1-4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "non_model_raw",
    [
        "MyHOME 192.168.34.88",
        "MyHOME 00:03:50:12:34:88",
        "MyHOME 00:03:50:ab:34:88",
        "MyHOME 00-03-50-12-34-88",
        "MyHOME 00-03-50-f4-61-01",
        "MyHOME 192.168.1.10:3488",
        "MyHOME 192.168.1.10:4890",
        "MyHOME 192.168.1.10:067259",
        "MyHOME 3488:20000",
        "MyHOME [fe80::3488]:20000",
        "MyHOME [fe80::a3488]:20000",
        "MyHOME [fe80::f461]:20000",
        "MyHOME fe80::f454",
        "MyHOME 2001:db8::f453",
        "Port 13488",
        "Port 34880",
        "34.88",
        "34:88",
        "06:72:59",
        "67.259",
        "00:03:50:af:46:10",
    ],
)
def test_numeric_model_resolution_rejects_ips_macs_ports_and_adjacent_digits(
    non_model_raw: str,
) -> None:
    """Finding 1: IPv4/IPv6 addresses, MAC octets, :port numbers, and longer numbers never resolve to a known model."""
    resolved = _resolve_model_key(non_model_raw)
    assert resolved not in KNOWN_GATEWAY_MODELS, f"{non_model_raw!r} falsely resolved to {resolved!r}"

    handler = SimpleNamespace(
        gateway=SimpleNamespace(model_name="Generic", model="Generic", profile=get_gateway_profile("")),
        config_entry=SimpleNamespace(data={CONF_NAME: "Generic"}, title=non_model_raw),
        mac="00:03:50:12:34:88",
    )
    assert _handler_model_key(handler) == ""
    verdict = evaluate_frame_safety(handler, "*22*33*3#1#1##")
    assert verdict.blocked is False
    assert verdict.severity == "warning"
    assert verdict.rule_id == "unknown_gateway_model_specific"


@pytest.mark.parametrize(
    ("valid_raw", "expected_key"),
    [
        ("3488", "3488"),
        ("Legrand 3488", "3488"),
        ("BTicino 3488 HOMETOUCH", "3488"),
        ("BTicino3488", "3488"),
        ("BTicino-3488", "3488"),
        ("BTicino 3488 (192.168.34.88)", "3488"),
        ("BTicino067259", "3488"),
        ("Legrand067292", "H4890"),
        ("BTicinoF461", "F461"),
        ("Home Touch", "3488"),
        ("BTicino Home Touch", "3488"),
        ("067259", "3488"),
        ("67259", "3488"),
        ("067292", "H4890"),
        ("67292", "H4890"),
        ("4890", "H4890"),
        ("H4890", "H4890"),
        ("003598", "F454"),
        ("03565", "MH200N"),
    ],
)
def test_numeric_and_aliased_valid_models_still_resolve(valid_raw: str, expected_key: str) -> None:
    """Finding 1: Standalone and brand-prefixed numeric model names/aliases continue to resolve."""
    from OWNd.profiles import GenericGatewayProfile, H4890Profile

    assert _resolve_model_key(valid_raw) == expected_key
    assert isinstance(_profile_for_model("067292"), H4890Profile)
    assert isinstance(_profile_for_model("06:72:92"), GenericGatewayProfile)
    assert isinstance(_profile_for_model("67.292"), GenericGatewayProfile)
    assert isinstance(_profile_for_model("[fe80::67292]"), GenericGatewayProfile)


def test_profile_for_model_blocks_colon_and_dot_fragments_before_ownd_aliases() -> None:
    """Colon/dot fragments stay Generic even when OWNd aliases numeric catalogue numbers (OWNd#193)."""
    from OWNd.profiles import F454Profile, F461Profile, GenericGatewayProfile, H4890Profile

    def _ownd_193_like_lookup(model_name: str | None) -> object:
        if not model_name:
            return GenericGatewayProfile(model_name="")
        norm = "".join(ch for ch in model_name.lower() if ch.isalnum())
        if norm in ("067292", "67292", "h4890"):
            return H4890Profile()
        if norm in ("003598", "f454"):
            return F454Profile()
        if norm == "f461":
            return F461Profile()
        return GenericGatewayProfile(model_name=model_name)

    for fragment in (
        "06:72:92",
        "67.292",
        "00:35:98",
        "00.35.98",
        "f4:54",
        "f4.61",
        "::f461",
        "[fe80::67292]",
        "[fe80::f461]",
    ):
        prof = _profile_for_model(fragment, lookup=_ownd_193_like_lookup)
        assert isinstance(prof, GenericGatewayProfile), f"{fragment!r} resolved to {type(prof).__name__}"

    assert isinstance(_profile_for_model("067292", lookup=_ownd_193_like_lookup), H4890Profile)
    assert isinstance(_profile_for_model("067292 (192.168.1.10)", lookup=_ownd_193_like_lookup), H4890Profile)
    assert isinstance(_profile_for_model("F461 (192.168.1.10)", lookup=_ownd_193_like_lookup), F461Profile)
    unknown = _profile_for_model("UnknownGateway (192.168.1.10)", lookup=_ownd_193_like_lookup)
    assert isinstance(unknown, GenericGatewayProfile)
    assert unknown.model_name == "UnknownGateway (192.168.1.10)"


@pytest.mark.parametrize(
    ("gw_name", "cfg_name", "cfg_title"),
    [
        ("Custom (IP Gateway)", "Custom (IP Gateway)", "Custom (IP Gateway) Gateway"),
        ("Unknown", "Unknown", "Unknown Gateway"),
        ("Unknown model", "Unknown model Gateway", "Unknown model Gateway"),
        ("MyHOME Gateway", "MyHOME Gateway", "MyHOME Gateway"),
        ("MyHOME", "MyHOME", "MyHOME"),
        ("MyHOME [fe80::3488]:20000", "Generic", "MyHOME [fe80::f461]:20000"),
        ("MyHOME fe80::1234", "Generic", "MyHOME fe80::1234"),
        ("MyHOME 00-03-50-12-34-88", "Generic", "MyHOME 00-03-50-12-34-88"),
        ("Generic Gateway", "Generic", "Basement Gateway"),
        ("Generic", "Basement Gateway", "Living Room Gateway"),
        ("Custom IP", "Custom IP", "Upstairs Hub"),
    ],
)
def test_onboarding_titles_and_custom_labels_do_not_leak_into_model_key(
    gw_name: str,
    cfg_name: str,
    cfg_title: str,
) -> None:
    """Finding 2: Onboarding Gateway suffixes, MyHOME placeholders, and custom room titles yield ''."""
    handler = SimpleNamespace(
        gateway=SimpleNamespace(model_name=gw_name, model=gw_name, profile=get_gateway_profile("")),
        config_entry=SimpleNamespace(data={CONF_NAME: cfg_name}, title=cfg_title),
        mac="00:03:50:aa:bb:cc",
    )
    assert _handler_model_key(handler) == ""
    prot = active_gateway_protections(handler)
    assert prot["model_key"] == ""
    assert prot["model_known"] is False

    # Direct hardware/mock non-placeholder _model_key fallback remains preserved
    exp = SimpleNamespace(_model_key="ExperimentalX99")
    assert _handler_model_key(exp) == "EXPERIMENTALX99"
    assert active_gateway_protections(exp)["model_known"] is False


@pytest.mark.parametrize(
    "crash_frame",
    [
        "*#1*11#04##",
        "*#1*11#004##",
        "*#1*0#04##",
        "*#1*#5#4##",
        "*#1*#5#04##",
        "*#1*11#04#19##",
        "*#1*11#004#019##",
        "*#1*#1#04#19##",
        "*#1*11#3#04##",
        "*#1*11#4#04#4##",
        "*#1*11#04#04#04##",
        "*#1*31#04#01#04##",
        "*#1*31#04#01#04#19##",
        "*#1*31#4#19#4#02##",
        "*#1*11#4#19#1##",
    ],
)
def test_mh202_who1_leading_zero_routing_token_blocked(crash_frame: str) -> None:
    """Finding 3: Leading-zero and multi-hop #4/#04 routing tokens in WHO 1 status WHERE are blocked on MH202."""
    verdict = evaluate_frame_safety(_make_handler("MH202"), crash_frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == "mh202_who1_status_where"
    assert verdict.scope == "gateway"


@pytest.mark.parametrize(
    "safe_frame",
    [
        "*#1*#04##",
        "*#1*#4##",
        "*#1*#4#01##",
        "*#1*11#4#04##",
        "*#1*11#04#04##",
        "*#1*11#04#18##",
        "*#1*#1#4#04##",
        "*#1*31#04#01#04#04##",
        "*#1*11#4#01#1##",
    ],
)
def test_mh202_who1_group_04_and_interface_04_allowed(safe_frame: str) -> None:
    """Finding 3: Group #04 and bus interface 04 (<=18) remain allowed on MH202."""
    assert _is_mh202_who1_status_where_crash("##4") is False
    verdict = evaluate_frame_safety(_make_handler("MH202"), safe_frame)
    assert verdict.valid is True
    assert verdict.blocked is False
    assert verdict.severity is None


@pytest.mark.parametrize(
    ("frame", "expected_rule"),
    [
        ("*#4*2*#22##", "who4_dim22_no_actuator"),
        ("*#04*2*#22##", "who4_dim22_no_actuator"),
        ("*#4*2*#022##", "who4_dim22_no_actuator"),
        ("*#04*2*#022##", "who4_dim22_no_actuator"),
        ("*#4*3#1#1*#22##", "who4_dim22_no_actuator"),
        ("*#18*51*#52##", "who18_dim52_invalid_year"),
        ("*#018*51*#52##", "who18_dim52_invalid_year"),
        ("*#18*51*#052##", "who18_dim52_invalid_year"),
    ],
)
async def test_unparseable_ownd_crash_frames_preserve_crash_severity_everywhere(
    hass: Any,
    attach_gateway: Any,
    monkeypatch: pytest.MonkeyPatch,
    frame: str,
    expected_rule: str,
) -> None:
    """Finding 4: Unparseable WHO 4 dim 22 and WHO 18 dim 52 crash frames report severity='crash' across all gates."""
    from homeassistant.exceptions import ServiceValidationError

    await services.async_setup_services(hass)
    f461 = _make_handler("F461", mac="00:03:50:aa:04:61")
    f461.log_id = "[F461]"
    f461.send = AsyncMock()
    f461.send_status_request = AsyncMock()
    attach_gateway("00:03:50:aa:04:61", f461)

    verdict = evaluate_frame_safety(f461, frame)
    assert verdict.valid is False
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == expected_rule
    assert verdict.scope == "blanket"

    blanket = evaluate_blanket_crash_safety(frame)
    assert blanket.valid is False
    assert blanket.blocked is True
    assert blanket.severity == "crash"
    assert blanket.rule_id == expected_rule

    # myhome.send_message raises send_message_refused_frame (not send_message_invalid_frame)
    with pytest.raises(ServiceValidationError) as exc_info:
        await hass.services.async_call(
            DOMAIN,
            services.SERVICE_SEND_MESSAGE,
            {ATTR_GATEWAY: "00:03:50:aa:04:61", ATTR_MESSAGE: frame},
            blocking=True,
        )
    assert exc_info.value.translation_key == "send_message_refused_frame"

    # validate_thermo_trigger_command surfaces the crash guard reason rather than generic regex failure
    with pytest.raises(ValueError) as trig_exc:
        validate_thermo_trigger_command(frame)
    if expected_rule == "who4_dim22_no_actuator":
        assert "crashes the gateway's thermostat daemon" in str(trig_exc.value)
    else:
        assert "Refusing OpenWebNet trigger command" in str(trig_exc.value)

    # Fallback paths when OWNd crash-form helpers are absent
    monkeypatch.setattr(services, "_is_dimension_22_crash_form", None)
    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)
    fallback_verdict = evaluate_frame_safety(f461, frame)
    assert fallback_verdict.blocked is True
    assert fallback_verdict.severity == "crash"
    assert fallback_verdict.rule_id == expected_rule


async def test_unparseable_crash_frame_worker_pool_and_destructive_fallback(
    hass: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 4: CommandWorkerPool blocks raw OWNMessage('*#4*2*#22##') and unparseable ownd_destructive_frame works."""
    ready = asyncio.Event()
    ready.set()
    bus_monitor = MagicMock()
    bus_monitor.record_frame = MagicMock()
    handler = SimpleNamespace(
        hass=hass,
        _model_key="F461",
        mac="00:03:50:de:ad:44",
        log_id="[F461]",
        command_session_idle_timeout=5.0,
        bus_monitor=bus_monitor,
        config_entry=None,
        gateway=SimpleNamespace(
            model_name="F461",
            model="F461",
            profile=SimpleNamespace(max_queue_size=50, command_queue_delay=0.0),
        ),
        _delegated_target=lambda _msg: None,
        _failover_target=lambda _msg: None,
        _on_auth_refused=MagicMock(),
    )
    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True, "Message": None})
    fake_session.send = AsyncMock(return_value=True)
    fake_session.close = AsyncMock()
    fake_session.last_error = None
    pool = CommandWorkerPool(handler, event_session_ready=ready)

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        worker_task = asyncio.create_task(pool.sending_loop(0))
        try:
            raw_unparsed_msg: Any = OWNMessage("*#4*2*#22##")
            written_fut = await pool.send(raw_unparsed_msg)
            await pool.send_buffer.put(None)
            await asyncio.wait_for(worker_task, timeout=2.0)
        finally:
            if not worker_task.done():
                worker_task.cancel()

    bus_monitor.record_frame.assert_not_called()
    fake_session.send.assert_not_awaited()
    assert written_fut.cancelled() is True
    assert getattr(written_fut, "_not_written", False) is True

    # Short unparseable *# frame, unparseable per-gateway & bare WHO 22 frames, delegation, and ownd fallback
    assert evaluate_frame_safety(handler, "*#4*##").rule_id == "invalid_frame_format"
    assert evaluate_frame_safety(handler, "*22*1*##").rule_id == "invalid_frame_format"
    assert evaluate_frame_safety(handler, "*#22*##").rule_id == "invalid_frame_format"
    assert evaluate_frame_safety(handler, "*22*2*3#1#1*99##").rule_id == "who22_bare_what_all"
    assert evaluate_frame_safety(handler, "*#22*31*#11##").rule_id == "who22_unstructured_where"
    assert evaluate_blanket_crash_safety("*1*2##").rule_id == "invalid_frame_format"

    # Unparseable crash frames also resolve shared-bus delegation & per-gateway crash rules
    mh202 = _make_handler("MH202", mac="00:03:50:00:02:02")
    f461_del_mh202 = _make_handler(
        "F461",
        mac="00:03:50:00:04:61",
        delegated=lambda msg: mh202 if getattr(msg, "who", None) in (1, 4) else None,
    )
    v_del_dim22 = evaluate_frame_safety(f461_del_mh202, "*#4*2*#22##")
    assert v_del_dim22.severity == "crash"
    assert v_del_dim22.rule_id == "who4_dim22_no_actuator"
    assert v_del_dim22.target_model == "MH202"
    assert v_del_dim22.delegated_from == "F461"

    v_del_mh202_unparsed = evaluate_frame_safety(f461_del_mh202, "*#4*001*#20##")
    assert v_del_mh202_unparsed.valid is False
    assert v_del_mh202_unparsed.blocked is True
    assert v_del_mh202_unparsed.severity == "crash"
    assert v_del_mh202_unparsed.rule_id == "mh202_who4_all_probes_001_099"
    assert v_del_mh202_unparsed.target_model == "MH202"
    assert v_del_mh202_unparsed.delegated_from == "F461"
    assert _is_mh202_who4_crash_frame("*#4*001*#20##") is True

    # Same unparseable per-gateway frame on non-affected/unknown model stays blocked as invalid_frame_format
    v_f461_unparsed_probes = evaluate_frame_safety(handler, "*#4*001*#20##")
    assert v_f461_unparsed_probes.blocked is True
    assert v_f461_unparsed_probes.severity == "invalid"
    assert v_f461_unparsed_probes.rule_id == "invalid_frame_format"
    v_unknown_unparsed_probes = evaluate_frame_safety(_make_handler(""), "*#4*001*#20##")
    assert v_unknown_unparsed_probes.blocked is True
    assert v_unknown_unparsed_probes.severity == "invalid"
    assert v_unknown_unparsed_probes.rule_id == "invalid_frame_format"

    v_h4684_unparsed_13 = evaluate_frame_safety(_make_handler("H4684"), "*#13**#10##")
    assert v_h4684_unparsed_13.blocked is True
    assert v_h4684_unparsed_13.severity == "crash"
    assert v_h4684_unparsed_13.rule_id == "who13_network_dims_10_11_12"

    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)
    v_dim52_hash_where = evaluate_frame_safety(handler, "*#18*#51*52##")
    assert v_dim52_hash_where.blocked is True
    assert v_dim52_hash_where.severity == "crash"
    assert v_dim52_hash_where.rule_id == "who18_dim52_invalid_year"

    monkeypatch.setattr(
        services,
        "_ownd_destructive_frame_reason",
        lambda _f: "custom unparseable destructive reason",
    )
    v_unparsed_ownd = evaluate_frame_safety(handler, "*1*2##")
    assert v_unparsed_ownd.valid is False
    assert v_unparsed_ownd.blocked is True
    assert v_unparsed_ownd.severity == "crash"
    assert v_unparsed_ownd.rule_id == "ownd_destructive_frame"


# ---------------------------------------------------------------------------
# 12. PR #1036 @gdluck review regressions (Items 1-4 + accuracy/UX nits)
# ---------------------------------------------------------------------------


def test_review_item1_3488_who13_dim27_and_myhomeserver1_display_casing() -> None:
    """Item 1 & Nit 2: 3488 warns on *#13**27##, and MYHOMESERVER1 formats as MyHomeServer1 in human prose."""
    from custom_components.myhome.frame_safety import format_gateway_model

    assert format_gateway_model("MYHOMESERVER1") == "MyHomeServer1"
    assert format_gateway_model("myhomeserver1") == "MyHomeServer1"
    assert format_gateway_model("F461") == "F461"
    assert format_gateway_model("") == ""

    v_3488 = evaluate_frame_safety(_make_handler("3488"), "*#13**27##")
    assert v_3488.valid is True
    assert v_3488.blocked is False
    assert v_3488.severity == "warning"
    assert v_3488.rule_id == "noreply_who13_dim27"
    assert "3488" in v_3488.affected_models
    assert "stored descriptor is empty" in (v_3488.reason or "")

    v_mhs1 = evaluate_frame_safety(_make_handler("MYHOMESERVER1"), "*#13**27##")
    assert v_mhs1.severity == "warning"
    assert v_mhs1.target_model == "MYHOMESERVER1"
    assert "MyHomeServer1" in (v_mhs1.reason or "")
    assert "MYHOMESERVER1" not in (v_mhs1.reason or "")

    v_mhs1_crash = evaluate_frame_safety(_make_handler("MYHOMESERVER1"), "*22*33*3#1#1##")
    assert v_mhs1_crash.blocked is True
    assert v_mhs1_crash.target_model == "MYHOMESERVER1"
    assert "MyHomeServer1" in (v_mhs1_crash.reason or "")
    assert "MYHOMESERVER1" not in (v_mhs1_crash.reason or "")

    v_unknown_mhs1 = evaluate_frame_safety(_make_handler(""), "*22*33*3#1#1##")
    assert v_unknown_mhs1.severity == "warning"
    assert "MyHomeServer1" in (v_unknown_mhs1.reason or "")
    assert "MYHOMESERVER1" not in (v_unknown_mhs1.reason or "")

    # Delegating primary with MYHOMESERVER1 displays as MyHomeServer1 in delegated_from
    mh202 = _make_handler("MH202", mac="00:03:50:00:02:02")
    mhs1_delegating = _make_handler("MYHOMESERVER1", delegated=lambda _msg: mh202)
    v_del = evaluate_frame_safety(mhs1_delegating, "*#4*001##")
    assert v_del.delegated_from == "MyHomeServer1"


async def test_review_item2_unified_parser_across_check_ws_and_send_message(
    hass: Any,
    attach_gateway: Any,
) -> None:
    """Item 2: *#99*1## and *99*1*1## parse identically in parse_sendable_frame, check_frame, WS send, and send_message."""
    from homeassistant.components import websocket_api

    from custom_components.myhome.frame_safety import parse_sendable_frame
    from custom_components.myhome.websocket import ws_bus_monitor_check_frame, ws_bus_monitor_send

    await services.async_setup_services(hass)
    f461 = _make_handler("F461", mac="00:03:50:99:04:61")
    f461.log_id = "[F461]"
    f461.send = AsyncMock()
    f461.send_status_request = AsyncMock()
    attach_gateway("00:03:50:99:04:61", f461)

    # Edge rejections in parse_sendable_frame
    assert parse_sendable_frame("") is None
    assert parse_sendable_frame("not_a_frame") is None
    assert parse_sendable_frame("*#*1##") is None
    assert parse_sendable_frame("*#123456789##") is None
    assert parse_sendable_frame("*#13**#0*15*00##") is None
    assert parse_sendable_frame("*#4*2*#22##") is None
    assert parse_sendable_frame("*1*2##") is None
    assert (
        parse_sendable_frame(
            "*1*1*12##",
            parse_fn=lambda _f: SimpleNamespace(is_valid=False),
        )
        is None
    )

    # 1. Unregistered subsystem status request *#99*1## -> status request on all paths
    cmd_sr = parse_sendable_frame("*#99*1##")
    assert cmd_sr is not None and cmd_sr.is_valid is True and cmd_sr.is_status_request is True

    await hass.services.async_call(
        DOMAIN,
        services.SERVICE_SEND_MESSAGE,
        {ATTR_GATEWAY: "00:03:50:99:04:61", ATTR_MESSAGE: "*#99*1##"},
        blocking=True,
    )
    f461.send_status_request.assert_awaited_once()
    assert str(f461.send_status_request.await_args.args[0]) == "*#99*1##"
    f461.send.assert_not_awaited()

    # 2. Unregistered subsystem command *99*1*1## -> command send on all paths
    f461.send_status_request.reset_mock()
    cmd_ev = parse_sendable_frame("*99*1*1##")
    assert cmd_ev is not None and cmd_ev.is_valid is True and cmd_ev.is_status_request is False

    await hass.services.async_call(
        DOMAIN,
        services.SERVICE_SEND_MESSAGE,
        {ATTR_GATEWAY: "00:03:50:99:04:61", ATTR_MESSAGE: "*99*1*1##"},
        blocking=True,
    )
    f461.send.assert_awaited_once()
    assert str(f461.send.await_args.args[0]) == "*99*1*1##"
    f461.send_status_request.assert_not_awaited()

    # Both also pass WS check_frame and WS send identically
    conn = MagicMock(spec=websocket_api.ActiveConnection)
    conn.user.is_admin = True
    conn.send_result = MagicMock()
    conn.send_error = MagicMock()
    for idx, raw in enumerate(("*#99*1##", "*99*1*1##"), start=1):
        ws_bus_monitor_check_frame(
            hass,
            conn,
            {"id": idx, "type": "myhome/bus_monitor/check_frame", "mac": "00:03:50:99:04:61", "frame": raw},
        )
        ws_bus_monitor_send(
            hass,
            conn,
            {"id": 10 + idx, "type": "myhome/bus_monitor/send", "mac": "00:03:50:99:04:61", "frame": raw},
        )
    await hass.async_block_till_done()
    conn.send_error.assert_not_called()
    assert conn.send_result.call_count == 4


@pytest.mark.parametrize(
    ("frame", "expected_rule"),
    [
        # CRASH-01: bare '#' in WHERE or normal-command WHAT
        ("*#4*###", "who4_bt_termo_bare_hash_where"),
        ("*4*1*###", "who4_bt_termo_bare_hash_where"),
        ("*#4*#*0##", "who4_bt_termo_bare_hash_where"),
        ("*#4*#*14##", "who4_bt_termo_bare_hash_where"),
        ("*#4*#*#14*0215*1##", "who4_bt_termo_bare_hash_where"),
        ("*#4*#*#11*1##", "who4_bt_termo_bare_hash_where"),
        ("*#04*###", "who4_bt_termo_bare_hash_where"),
        ("*4*#*1##", "who4_bt_termo_bare_hash_what"),
        ("*4*#*#0##", "who4_bt_termo_bare_hash_what"),
        # CRASH-03: len(WHO) >= 5, len(Extract_cosa()) >= 20, len(Extract_dove()) >= 10, or dim write len(V0) >= 5
        ("*#00004*1*0##", "who4_bt_termo_buffer_overflow"),
        ("*00004*1*1##", "who4_bt_termo_buffer_overflow"),
        ("*4*12345678901234567890*1##", "who4_bt_termo_buffer_overflow"),
        ("*4*312#0215#12345678901*#0##", "who4_bt_termo_buffer_overflow"),
        ("*4*12345678901234567890##", "who4_bt_termo_buffer_overflow"),
        ("*#4*1234567890*0##", "who4_bt_termo_buffer_overflow"),
        ("*#4*0123456789##", "who4_bt_termo_buffer_overflow"),
        ("*4*1*#012345678##", "who4_bt_termo_buffer_overflow"),
        ("*#4*1*#11*12345##", "who4_bt_termo_buffer_overflow"),
        ("*#4*1*#20*12345##", "who4_bt_termo_buffer_overflow"),
        ("*#4*1*#0*12345##", "who4_bt_termo_buffer_overflow"),
        ("*#4*1*#7*12345*1##", "who4_bt_termo_buffer_overflow"),
        ("*#4*1*#14*00215*1##", "who4_dim14_5digit_setpoint"),
        # CRASH-04: #14 < 2 values, or #7 setpoint M*F (incl. LP64 (int32_t)strtol wrap/clamp) without 3rd value
        ("*#4*1*#14##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#14*0200##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#14*0200*##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#14*0200*###", "who4_bt_termo_missing_write_args"),
        ("*#4*#0*#14*0200##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*0*1##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*1*1##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*2*1##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*3*1##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*0*31##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*1*1*##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*1*1*###", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7**1##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*#*1##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7**31##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*1*4294967297##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7**4294967297##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*0*4294967327##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*1*2147483648##", "who4_bt_termo_missing_write_args"),
        ("*#4*1*#7*1*999999999999999999999##", "who4_bt_termo_missing_write_args"),
    ],
)
async def test_review_item3_bt_termo_crash01_03_04_blocked_without_ownd_189(
    hass: Any,
    monkeypatch: pytest.MonkeyPatch,
    frame: str,
    expected_rule: str,
) -> None:
    """Item 3: CRASH-01/03/04 are blocked with severity='crash' even when OWNd==2.0.2 lacks OWNd#189."""
    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)
    f461 = _make_handler("F461")

    verdict = evaluate_frame_safety(f461, frame)
    assert verdict.blocked is True
    assert verdict.severity == "crash"
    assert verdict.rule_id == expected_rule
    assert verdict.scope == "blanket"

    blanket = evaluate_blanket_crash_safety(frame)
    assert blanket.blocked is True
    assert blanket.severity == "crash"
    assert blanket.rule_id == expected_rule


@pytest.mark.parametrize(
    "safe_frame",
    [
        "*#4*1*#11*1234##",
        "*#4*123456789*0##",
        "*#4*#10#1#4#01*20##",
        "*#4*11#4#01#12##",
        "*4*1234567890123456789*1##",
        "*#4*1*#14*0215*1##",
        "*#4*1*#7*1*1*0215##",
        "*#4*1*#7*1*4294967297*0200##",
        "*#4*1*#7*1*6##",
        "*#4*1*#7*1*4294967302##",
        "*#4*1*#7*0*2147483648##",
        "*#4*1*#7*1*0##",
        "*#4*1*#7*1*3##",
        "*#4*1*#7*1*4##",
        "*#4*1*#7*0*5##",
        "*#4*1*#7*1*31##",
        "*#4*1*#7*1*32##",
        "*#4*1*#7*0*11##",
        "*#4*1*#7*1*##",
        "*#4*#0*#30*25*12*2026##",
        "*#4*#0*#31*14*30##",
        "*#4*#0*#32*02*00##",
    ],
)
def test_review_item3_bt_termo_safe_controls_not_blocked(
    monkeypatch: pytest.MonkeyPatch,
    safe_frame: str,
) -> None:
    """Item 3: QEMU-verified safe 4-char V0, 9-char WHERE, #7 non-setpoint, and 3-arg #7 writes pass."""
    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)
    verdict = evaluate_frame_safety(_make_handler("F461"), safe_frame)
    assert verdict.valid is True
    assert verdict.blocked is False
    assert verdict.severity is None


def test_review_item3_bt_termo_unparseable_dim_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 3: Unparseable non-crashing #7/# forms stay invalid, while 5-char V0 on bare #* still blocks as crash."""
    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)
    f461 = _make_handler("F461")
    for non_crash_invalid in ("*#4*1*#7##", "*#4*1*#*1##"):
        v_inv = evaluate_frame_safety(f461, non_crash_invalid)
        assert v_inv.blocked is True
        assert v_inv.severity == "invalid"
        assert v_inv.rule_id == "invalid_frame_format"

    for crash_overflow in ("*#4*1*#11#1*12345##", "*#4*1*#*12345##"):
        v_crash = evaluate_frame_safety(f461, crash_overflow)
        assert v_crash.blocked is True
        assert v_crash.severity == "crash"
        assert v_crash.rule_id == "who4_bt_termo_buffer_overflow"


async def test_review_item3_worker_pool_drops_bare_hash_where_crash01(
    hass: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 3: CommandWorkerPool drops *#4*#*0## as severity='crash' even on OWNd==2.0.2."""
    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)
    ready = asyncio.Event()
    ready.set()
    bus_monitor = MagicMock()
    bus_monitor.record_frame = MagicMock()
    handler = SimpleNamespace(
        hass=hass,
        _model_key="F461",
        mac="00:03:50:de:ad:45",
        log_id="[F461]",
        command_session_idle_timeout=5.0,
        bus_monitor=bus_monitor,
        config_entry=None,
        gateway=SimpleNamespace(
            model_name="F461",
            model="F461",
            profile=SimpleNamespace(max_queue_size=50, command_queue_delay=0.0),
        ),
        _delegated_target=lambda _msg: None,
        _failover_target=lambda _msg: None,
        _on_auth_refused=MagicMock(),
    )
    fake_session = MagicMock()
    fake_session.connect = AsyncMock(return_value={"Success": True, "Message": None})
    fake_session.send = AsyncMock(return_value=True)
    fake_session.close = AsyncMock()
    fake_session.last_error = None
    pool = CommandWorkerPool(handler, event_session_ready=ready)

    with (
        patch("custom_components.myhome.gateway.OWNCommandSession", return_value=fake_session),
        patch("custom_components.myhome.gateway._session_is_open", return_value=True),
    ):
        worker_task = asyncio.create_task(pool.sending_loop(0))
        try:
            raw_crash01: Any = OWNMessage("*#4*#*0##")
            written_fut = await pool.send(raw_crash01)
            await pool.send_buffer.put(None)
            await asyncio.wait_for(worker_task, timeout=2.0)
        finally:
            if not worker_task.done():
                worker_task.cancel()

    bus_monitor.record_frame.assert_not_called()
    fake_session.send.assert_not_awaited()
    assert written_fut.cancelled() is True
    assert getattr(written_fut, "_not_written", False) is True


def test_review_nit1_who22_bare_affected_models_split_mh202() -> None:
    """Nit 1: Bare WHO 22 {0,1,2,21,22,23} omit MH202 from affected_models; {19,20,36..43,46..53,57} include MH202."""
    for silent_on_mh202 in (0, 1, 2, 21, 22, 23):
        v = evaluate_frame_safety(_make_handler("F461"), f"*22*{silent_on_mh202}*3#1#1##")
        assert v.blocked is True
        assert v.rule_id == "who22_bare_what_all"
        assert "MH202" not in v.affected_models
        assert "F461" in v.affected_models

    for crash_on_mh202 in (19, 20, 36, 43, 46, 53, 57):
        v = evaluate_frame_safety(_make_handler("MH202"), f"*22*{crash_on_mh202}*3#1#1##")
        assert v.blocked is True
        assert v.rule_id == "who22_bare_what_all"
        assert "MH202" in v.affected_models


def test_bt_termo_p1_9_trigger_validator_and_dove_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OWNd#189 review parity: trigger validation rejects is_valid=False and new P1-9 crashes."""
    from custom_components.myhome.frame_safety import (
        _extract_dove_len,
        who4_bt_termo_crash_verdict,
    )
    from custom_components.myhome.where_grammar import validate_thermo_trigger_command

    monkeypatch.setattr(services, "_ownd_destructive_frame_reason", None)

    assert _extract_dove_len("##123456789") == 10
    assert _extract_dove_len("##12345678") == 9
    assert _extract_dove_len("#10#1#4#01") == 3
    assert _extract_dove_len("11#4#01#12") == 2

    # Direct leading-space / '# #' defensive boundary checks
    v_ws_dove = who4_bt_termo_crash_verdict(
        "*#4* #123456789*0##",
        who=4,
        dim=0,
        is_dim_frame=True,
        raw_where=" #123456789",
        raw_dim_token="0",
        valid=False,
        target_model="F461",
        target_mac="",
    )
    assert v_ws_dove is not None and v_ws_dove.rule_id == "who4_bt_termo_buffer_overflow"

    v_ws_hash = who4_bt_termo_crash_verdict(
        "*#4*# #*0##",
        who=4,
        dim=0,
        is_dim_frame=True,
        raw_where="# #",
        raw_dim_token="0",
        valid=False,
        target_model="F461",
        target_mac="",
    )
    assert v_ws_hash is not None and v_ws_hash.rule_id == "who4_bt_termo_bare_hash_where"

    for bad_trigger in (
        "*4*#*1##",
        "*4*#*#0##",
        "*4*12345678901234567890*1##",
        "*4*312#0215#12345678901*#0##",
        "*#4*1*#7*1*4294967297##",
        "*#4*1*#7*1*2147483648##",
        "*#4*1*#7*1*999999999999999999999##",
    ):
        with pytest.raises(ValueError, match=r"Refusing OpenWebNet trigger command"):
            validate_thermo_trigger_command(bad_trigger)

    # Malformed frame passing _TRIGGER_COMMAND_RE & safety rules must still fail parsed.is_valid
    with pytest.raises(ValueError, match=r"Invalid OpenWebNet command frame"):
        validate_thermo_trigger_command("*1*#*11##")

    # Multi-frame concatenated input (severity="invalid") fails immediately at safety boundary
    with pytest.raises(ValueError, match=r"Invalid OpenWebNet command frame"):
        validate_thermo_trigger_command("*1*1*12##*1*0*12##")


def test_review_6113446797_h3_h4_mh202_who4_crash06() -> None:
    """H3 (200..900) and H4 (libopenmsg sliding window + trailing #) on MH202 CRASH-06."""
    from custom_components.myhome.frame_safety import _GATEWAY_RULE_CATALOG

    mh202 = _make_handler("MH202")
    f461 = _make_handler("F461")

    # H3: 000, 100, 200..900 dimensionless status crash MH202; 0100, 101, and dim *200*0## stay allowed
    for century in ("000", "100", "200", "300", "400", "500", "600", "700", "800", "900"):
        v = evaluate_frame_safety(mh202, f"*#4*{century}##")
        assert v.blocked is True, century
        assert v.severity == "crash"
        assert v.rule_id == "mh202_who4_status_numeric_invalid"
        assert evaluate_frame_safety(f461, f"*#4*{century}##").blocked is False

    for safe_frame in ("*#4*0100##", "*#4*101##", "*#4*200*0##", "*#4*900*0##"):
        v_safe = evaluate_frame_safety(mh202, safe_frame)
        assert v_safe.blocked is False, safe_frame

    # H4: libopenmsg shifts 4th+ #-tokens leaving parts[-2] & parts[-1] in [0x14]/[0x18],
    # and drops a single trailing '#' cut by g_strstr_len("##")
    for crash_frame in (
        "*#4*11#0#1#1##",
        "*#4*11#4#01#1#1##",
        "*#4*11#0#0#1#1##",
        "*#4*11#4#01###",
        "*#4*11#4###",
    ):
        v = evaluate_frame_safety(mh202, crash_frame)
        assert v.blocked is True, crash_frame
        assert v.severity == "crash", f"{crash_frame} must stay severity='crash' (not downgraded to invalid)"
        assert v.rule_id == "mh202_who4_status_actuator_hash"

    for non_crash_frame in (
        "*#4*11#4#01#0##",
        "*#4*11#4#01#0#1##",
        "*#4*11#4#01#1#0##",
    ):
        v = evaluate_frame_safety(mh202, non_crash_frame)
        assert v.blocked is False, non_crash_frame

    # Single trailing '#' on plain zone (*#4*11###) is invalid syntax, not actuator-hash crash
    v_plain_trailing = evaluate_frame_safety(mh202, "*#4*11###")
    assert v_plain_trailing.blocked is True
    assert v_plain_trailing.severity == "invalid"

    # Catalog summaries stay synced with H3 and H4
    summaries = {r.rule_id: r.summary for r in _GATEWAY_RULE_CATALOG}
    assert "100..900" in summaries["mh202_who4_status_numeric_invalid"]
    assert "3+-token" in summaries["mh202_who4_status_actuator_hash"]


def test_review_6113446797_a3_who22_missing_params_and_speaker_where() -> None:
    """A3: WHO 22 1-param 2-arg WHATs, empty # params, and incomplete speaker WHERE crash bt_multi."""
    from custom_components.myhome.frame_safety import _is_who22_incomplete_speaker_where

    f461 = _make_handler("F461")
    mh202 = _make_handler("MH202")

    # 1-param 2-arg WHATs and empty-# forms -> blanket crash
    for frame in (
        "*22*2#4*3#1#1##",
        "*22*2#4#*3#1#1##",
        "*22*21#4*3#1#1##",
        "*22*22#4*3#1#1##",
        "*22*23#4*3#1#1##",
        "*22*44#1*3#1#1##",
        "*22*45#1*3#1#1##",
        "*22*33#*3#1#1##",
        "*22*0#*3#1#1##",
        "*22*1#*3#1#1##",
    ):
        v = evaluate_frame_safety(f461, frame)
        assert v.blocked is True, frame
        assert v.severity == "crash"
        assert v.scope == "blanket"
        assert v.rule_id == "who22_missing_what_params"
        assert "MH202" not in v.affected_models

    # Empty-# on 1-param WHATs like 36# also crashes MH202
    v_36 = evaluate_frame_safety(mh202, "*22*36#*3#1#1##")
    assert v_36.blocked is True
    assert v_36.severity == "crash"
    assert v_36.rule_id == "who22_missing_what_params"
    assert "MH202" in v_36.affected_models

    # Safe controls: 0#<mm> and 1#<mm> NULL-check the 3rd strtok (ack out on F461), plus complete params
    for safe_frame in (
        "*22*0#4*3#1#1##",
        "*22*1#4*3#1#1##",
        "*22*2#4#1*3#1#1##",
        "*22*21#4#1*3#1#1##",
        "*22*44#1#1*3#1#1##",
        "*22*45#1#1*3#1#1##",
        "*22*36#1*3#1#1##",
        "*22*33#1*3#1#1##",
    ):
        v_ok = evaluate_frame_safety(f461, safe_frame)
        assert v_ok.blocked is False, safe_frame

    # Incomplete speaker WHERE (bare 3 on command, 3#<A>, 5#3#<A> without #<P>)
    assert _is_who22_incomplete_speaker_where(True, "") is False
    for frame in (
        "*22*5*3##",
        "*22*5*3#1##",
        "*22*5*3#1###",
        "*#22*3#1##",
        "*#22*3#1*1##",
        "*22*5*5#3#1##",
        "*#22*5#3#1##",
    ):
        v = evaluate_frame_safety(f461, frame)
        assert v.blocked is True, frame
        assert v.severity == "crash"
        assert v.scope == "blanket"
        assert v.rule_id == "who22_incomplete_speaker_where"

    # Safe WHERE controls (3#A#P, 5#3#A#P, 0#3#1, 5#2#1, 6)
    for safe_where in (
        "*22*5*3#1#1##",
        "*#22*3#1#1##",
        "*22*5*5#3#1#1##",
        "*#22*5#3#1#1##",
        "*22*5*0#3#1##",
        "*22*5*5#2#1##",
        "*#22*6##",
    ):
        v_ok = evaluate_frame_safety(f461, safe_where)
        assert v_ok.blocked is False, safe_where


def test_review_6113446797_a4_who18_bt_supervisione_buffers() -> None:
    """A4: WHO 18 non-write dimension requests with >= 10-char grandezza or primary dove SIGABRT."""
    f461 = _make_handler("F461")

    for crash_frame in (
        "*#18*51*511#100#15##",
        "*#18*51*511#100#15*1##",
        "*#18*5000000001*113##",
        "*#18*7000000001#0*113##",
    ):
        v = evaluate_frame_safety(f461, crash_frame)
        assert v.blocked is True, crash_frame
        assert v.severity == "crash"
        assert v.scope == "blanket"
        assert v.rule_id == "who18_bt_supervisione_buffer_overflow"
        assert v.affected_models == ("3488", "F460", "F461")

    # 9-char controls and dimension writes stay allowed
    for safe_frame in (
        "*#18*51*511#10#15##",
        "*#18*500000001*113##",
        "*#18*70000000#0*113##",
        "*#18*51*#1200#1*10##",
    ):
        v_ok = evaluate_frame_safety(f461, safe_frame)
        assert v_ok.blocked is False, safe_frame


def test_review_6113446797_m1_peek_routing_has_no_side_effects_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """M1: resolve_effective_target uses side-effect-free, log-free _peek_* helpers on real handlers."""
    import logging

    from custom_components.myhome.topology import GatewayTopologyMixin

    class _FakeTopologyHandler(GatewayTopologyMixin):
        def __init__(
            self,
            model_key: str,
            *,
            mac: str,
            connected: bool = True,
            delegated: set[int] | None = None,
            secondary: Any = None,
            standby: Any = None,
        ) -> None:
            self._model_key = model_key
            self.mac = mac
            self.log_id = f"[{model_key}]"
            self.is_connected = connected
            self._delegated = delegated or set()
            self._secondary = secondary
            self._standby = standby
            self.evaluate_failover_calls = 0

        @property
        def delegated_away_whos(self) -> set[int]:
            return self._delegated

        def _profile_supports_who(self, _who: int) -> bool:
            return True

        def _get_secondary_for_who(self, _who: int) -> Any:
            return self._secondary

        def _get_standby_gateway(self) -> Any:
            return self._standby

        def _evaluate_failover(self) -> None:
            self.evaluate_failover_calls += 1

    mh202_sec = _FakeTopologyHandler("MH202", mac="00:03:50:00:02:02", connected=True)
    primary_del = _FakeTopologyHandler(
        "F461",
        mac="00:03:50:00:04:61",
        connected=True,
        delegated={4},
        secondary=mh202_sec,
    )
    primary_failover = _FakeTopologyHandler(
        "F461",
        mac="00:03:50:00:04:62",
        connected=False,
        standby=mh202_sec,
    )

    with caplog.at_level(logging.DEBUG, logger="custom_components.myhome.topology"):
        v_del = evaluate_frame_safety(primary_del, "*#4*001##")
        v_fb = evaluate_frame_safety(primary_failover, "*#4*001##")

    assert v_del.blocked is True and v_del.target_model == "MH202" and v_del.delegated_from == "F461"
    assert v_fb.blocked is True and v_fb.target_model == "MH202" and v_fb.delegated_from == "F461"
    assert primary_failover.evaluate_failover_calls == 0
    assert caplog.records == [], f"Unexpected topology logs during read-only check: {caplog.records}"

    # Verify live _failover_target still invokes _evaluate_failover() when actually transmitting
    assert primary_failover._failover_target(OWNMessage.parse("*#4*1*0##")) is mh202_sec
    assert primary_failover.evaluate_failover_calls == 1


def test_review_6113446797_m2_m5_a6_gen_c_hyphens_and_polish() -> None:
    """M2 (Gen C CRASH-04), M5 (hyphenated numeric spans + spaced SKU), and A6 polish checks."""
    from OWNd.profiles import F461Profile, GenericGatewayProfile, H4684Profile, H4890Profile

    from custom_components.myhome.frame_safety import (
        BLANKET_RULE_COUNT,
        active_gateway_protections,
        parse_sendable_frame,
    )

    # M2: CRASH-04 includes Gen C (F450, F454, F459) and Gen D
    for frame in ("*#4*1*#14*0200##", "*#4*1*#7*1*1##"):
        v = evaluate_blanket_crash_safety(frame)
        assert v.rule_id == "who4_bt_termo_missing_write_args"
        for model in ("F450", "F454", "F459", "3488", "F460", "F461", "MYHOMESERVER1"):
            assert model in v.affected_models
        assert "F450" in (v.reason or "") and "F454" in (v.reason or "") and "F459" in (v.reason or "")

    # M5: Hyphenated & slash-delimited numeric spans stay Generic; spaced Legrand SKU & brand-hyphen resolve
    for fragment in ("00-35-35", "00-35-98", "0-067292", "00/35/98", "34-88"):
        assert isinstance(_profile_for_model(fragment), GenericGatewayProfile), fragment
        assert _resolve_model_key(fragment) not in KNOWN_GATEWAY_MODELS, fragment

    assert _resolve_model_key("00-35-35") == ""
    assert _resolve_model_key("00-35-98") == ""
    assert isinstance(_profile_for_model("0 672 92"), H4890Profile)
    assert isinstance(_profile_for_model("0 672 92 (192.168.1.10)"), H4890Profile)
    assert isinstance(_profile_for_model("F461 (00-03-50-12-34-88)"), F461Profile)
    assert isinstance(_profile_for_model("H/L4684"), H4684Profile)
    assert _resolve_model_key("0 672 92") == "H4890"
    assert _resolve_model_key("BTicino-3488") == "3488"

    # A6: BLANKET_RULE_COUNT synced, MH202 WHO 14 dim write & WHO 22 dim #6>=33 warnings, parse_sendable_frame exception safety
    mh202 = _make_handler("MH202")
    f461 = _make_handler("F461")
    assert BLANKET_RULE_COUNT == 13
    assert active_gateway_protections(mh202)["blanket_rule_count"] == 13

    v_who14_w = evaluate_frame_safety(mh202, "*#14*32*#1*0##")
    assert v_who14_w.valid is True and v_who14_w.blocked is False
    assert v_who14_w.severity == "warning" and v_who14_w.rule_id == "noreply_who14_request"
    assert evaluate_frame_safety(f461, "*#14*32*#1*0##").severity is None

    v_who22_d6 = evaluate_frame_safety(mh202, "*#22*2#1*#6*33##")
    assert v_who22_d6.valid is True and v_who22_d6.blocked is False
    assert v_who22_d6.severity == "warning" and v_who22_d6.rule_id == "noreply_who22_dim6_overflow"
    assert evaluate_frame_safety(mh202, "*#22*2#1*#6*32##").severity is None
    assert evaluate_frame_safety(f461, "*#22*2#1*#6*33##").severity is None

    with patch("custom_components.myhome.frame_safety.OWNCommand.parse", side_effect=RuntimeError("boom")):
        assert parse_sendable_frame("*99*1*1##", parse_fn=lambda _f: None) is None


def test_l4686sdk_who13_clock_reset_rule_in_frame_safety() -> None:
    """WHO 13 clock-reset rules: canonical local empty-WHERE on L4686SDK; leading-zero & WHERE=0 on F455 & L4686SDK."""
    from custom_components.myhome.frame_safety import (
        ALL_EMULATED_GATEWAYS,
        active_gateway_protections,
    )

    assert len(ALL_EMULATED_GATEWAYS) == 16
    assert {"F455", "MH201", "L4686SDK"}.issubset(ALL_EMULATED_GATEWAYS)

    # Canonical empty-WHERE local-dimension forms stay local on F455 (WHO is matched numerically,
    # while DIMENSION requires exact canonical digit count) and are blocked on L4686SDK only.
    empty_where_frames = (
        "*#13**0##",
        "*#13**1##",
        "*#013**0##",
        "*#013**1##",
        "*#13**0*12*30*00*001##",
        "*#13**1*04*25*12*2025##",
        "*#13**15*200##",
        "*#13**15*##",
    )
    where0_frames = (
        "*#13*0*0##",
        "*#13*0*1##",
        "*#013*00*00##",
        "*#013*0*01##",
        "*#13*0*0#1##",
        "*#13*0*1#1##",
        "*#13*#0*0##",
        "*#13*#00*0##",
        "*#13*#0*1##",
        "*#13*4294967296*0##",
        "*#13*#4294967296*0##",
        "*#13*4294967296*1##",
        "*#13*4294967296*15*200##",
        "*#13*0*0*12*30*00*001##",
        "*#13*0*1*04*25*12*2025##",
        "*#13*0*15*200##",
        "*#13*#0*15*200##",
        "*#13*0*15*##",
        # Leading-zero DIMENSION tokens exit F455 local 0x08010f78 into Bus/EZ 0x08026ff4
        # and broadcast 00:00:00 / 00/00/0000 on both F455 and L4686SDK.
        "*#13**00##",
        "*#13**000##",
        "*#013**00##",
        "*#0013**00##",
        "*#13**01##",
        "*#13**001##",
        "*#013**01##",
        "*#0013**01##",
        "*#13**00*12*30*00*001##",
        "*#13**01*04*25*12*2025##",
        "*#13**010*200##",
        "*#13**011*200##",
        "*#13**012*200##",
        "*#13**015*200##",
        "*#13**016*1##",
        "*#13**019*0##",
        "*#13**027*0##",
        "*#13**010*##",
        "*#13**015*##",
    )

    for alias in ("L4686SDK", "3559", "03559", "003559", "088230", "N4686SDK", "0 882 30", "0 035 59"):
        h = _make_handler(alias, mac="00:03:50:10:86:01")
        for frame in empty_where_frames:
            v = evaluate_frame_safety(h, frame)
            assert v.blocked is True, (alias, frame)
            assert v.severity == "crash", (alias, frame)
            assert v.scope == "gateway", (alias, frame)
            assert v.rule_id == "l4686sdk_who13_clock_reset", (alias, frame)
            assert v.target_model == "L4686SDK", (alias, frame)
            assert v.affected_models == ("L4686SDK",), (alias, frame)
            assert v.oracle_ref == "own-firmware-oracle/4686SDK_012001", (alias, frame)

        for frame in where0_frames:
            v = evaluate_frame_safety(h, frame)
            assert v.blocked is True, (alias, frame)
            assert v.severity == "crash", (alias, frame)
            assert v.scope == "gateway", (alias, frame)
            assert v.rule_id == "who13_where0_clock_reset", (alias, frame)
            assert v.target_model == "L4686SDK", (alias, frame)
            assert v.affected_models == ("F455", "L4686SDK"), (alias, frame)
            assert v.oracle_ref == "own-firmware-oracle/ownd-audit-frames", (alias, frame)

        # Malformed truncated clock writes/reads remain blocked as invalid_frame_format
        for malformed in ("*#13*0*#0##", "*#13*0*#1##", "*#13*0*0*##", "*#13**#0##", "*#13**#1##"):
            v_bad = evaluate_frame_safety(h, malformed)
            assert v_bad.blocked is True, (alias, malformed)
            assert v_bad.severity == "invalid", (alias, malformed)

        # Explicit writes, non-clock reads (including leading-zero bare reads outside 00/01),
        # non-zero uint32 WHERE (256/65536), and 2-subfield 0#0 WHERE remain allowed
        for safe_frame in (
            "*#13*0*#0*12*30*00*001##",
            "*#13*#0*#0*12*30*00*001##",
            "*#13**#0*12*30*00*001##",
            "*#13*0*#1*00*01*01*2026##",
            "*#13*#0*#1*00*01*01*2026##",
            "*#13**#1*00*01*01*2026##",
            "*#13*0*16##",
            "*#13*#0*16##",
            "*#13*0#0*0##",
            "*#13*256*0##",
            "*#13*65536*0##",
            "*#13**15##",
            "*#13**16##",
            "*#13**015##",
            "*#13**016##",
        ):
            v_safe = evaluate_frame_safety(h, safe_frame)
            assert v_safe.blocked is False, (alias, safe_frame)
            assert v_safe.rule_id is None, (alias, safe_frame)

    # OpenZigBee 3578 product-info query (*#13**66*0##) remains allowed with no warning on 3578,
    # while blocked on both F455 (falls through local 0x08010f78 to Bus/EZ 0x08026ff4) and
    # L4686SDK (0xA8D4) where non-local empty-WHERE non-'#' value-bearing frames broadcast 00:00:00.
    v_zb = evaluate_frame_safety(_make_handler("3578"), "*#13**66*0##")
    assert v_zb.blocked is False
    assert v_zb.severity is None
    for bm_model in ("F455", "L4686SDK"):
        v_bm_66 = evaluate_frame_safety(_make_handler(bm_model), "*#13**66*0##")
        assert v_bm_66.blocked is True, bm_model
        assert v_bm_66.severity == "crash", bm_model
        assert v_bm_66.rule_id == "who13_where0_clock_reset", bm_model
        assert v_bm_66.affected_models == ("F455", "L4686SDK"), bm_model

    # F455: explicit WHERE=0/#0 (mod 2^32) and leading-zero empty-WHERE frames are hard-blocked
    # (bus write 00:00:00 / 00/00/0000), while canonical empty-WHERE local RTC reads/reports
    # (*#13**0##, *#13**1##, *#013**0##, *#013**1##) remain safe with no warning.
    f455 = _make_handler("F455")
    for frame in where0_frames:
        v_f455_bad = evaluate_frame_safety(f455, frame)
        assert v_f455_bad.blocked is True, frame
        assert v_f455_bad.severity == "crash", frame
        assert v_f455_bad.rule_id == "who13_where0_clock_reset", frame
        assert v_f455_bad.target_model == "F455", frame
        assert v_f455_bad.affected_models == ("F455", "L4686SDK"), frame
    for frame in empty_where_frames:
        v_f455_ok = evaluate_frame_safety(f455, frame)
        assert v_f455_ok.blocked is False, frame
        assert v_f455_ok.severity is None, frame
    for frame in ("*#13*256*0##", "*#13*65536*0##", "*#13**015##", "*#13**016##"):
        v_f455_safe = evaluate_frame_safety(f455, frame)
        assert v_f455_safe.blocked is False, frame
        assert v_f455_safe.severity is None, frame

    # Leading-zero DIM 10/11/12 empty-WHERE reports remain blocked on H4684/MH200 too
    for model in WHO13_10_11_12_CRASH_MODELS:
        v_net_lz = evaluate_frame_safety(_make_handler(model), "*#13**010*200##")
        assert v_net_lz.blocked is True and v_net_lz.rule_id == "who13_network_dims_10_11_12", model

    # MH201: safe on both empty-WHERE (local RTC) and WHERE=0 / leading-zero (clean NACK) with no warning
    mh201 = _make_handler("MH201")
    for frame in (*empty_where_frames, *where0_frames):
        v_mh201 = evaluate_frame_safety(mh201, frame)
        assert v_mh201.blocked is False, frame
        assert v_mh201.severity is None, frame

    # Active protections summary advertises the exact per-gateway WHO 13 rules
    prot = active_gateway_protections(_make_handler("L4686SDK"))
    assert prot["model_key"] == "L4686SDK"
    assert prot["model_known"] is True
    assert [r["rule_id"] for r in prot["gateway_rules"]] == [
        "l4686sdk_who13_clock_reset",
        "who13_where0_clock_reset",
    ]
    prot_f455 = active_gateway_protections(f455)
    assert [r["rule_id"] for r in prot_f455["gateway_rules"]] == ["who13_where0_clock_reset"]
    assert active_gateway_protections(mh201)["gateway_rules"] == []

    # Emulated Linux gateways are unaffected (not blocked, no warning)
    f461 = _make_handler("F461")
    for frame in ("*#13**0##", "*#13**1##", "*#13*0*0##", "*#13*0*1##"):
        v_f461 = evaluate_frame_safety(f461, frame)
        assert v_f461.blocked is False
        assert v_f461.severity is None

    # WHO 13 stays gateway-local on shared-bus delegation and failover
    l4686_sec = _make_handler("L4686SDK", mac="00:03:50:10:86:02")
    f461_with_l4686 = _make_handler(
        "F461",
        mac="00:03:50:10:86:03",
        delegated=lambda _msg: l4686_sec,
        failover=lambda _msg: l4686_sec,
    )
    v_local_f461 = evaluate_frame_safety(f461_with_l4686, "*#13**0##")
    assert v_local_f461.blocked is False
    assert v_local_f461.target_model == "F461"
    assert v_local_f461.delegated_from is None

    l4686_with_f461 = _make_handler(
        "L4686SDK",
        mac="00:03:50:10:86:04",
        delegated=lambda _msg: f461,
        failover=lambda _msg: f461,
    )
    for frame, expected_rule in (
        ("*#13**0##", "l4686sdk_who13_clock_reset"),
        ("*#13*0*0##", "who13_where0_clock_reset"),
    ):
        v_local_sdk = evaluate_frame_safety(l4686_with_f461, frame)
        assert v_local_sdk.blocked is True
        assert v_local_sdk.rule_id == expected_rule
        assert v_local_sdk.target_model == "L4686SDK"
        assert v_local_sdk.delegated_from is None

    # Unemulated / unknown gateways receive non-blocking amber caution
    unknown = _make_handler("")
    for frame, expected_models in (
        ("*#13**0##", ("L4686SDK",)),
        ("*#13**1##", ("L4686SDK",)),
        ("*#13*0*0##", ("F455", "L4686SDK")),
    ):
        v_unk = evaluate_frame_safety(unknown, frame)
        assert v_unk.blocked is False
        assert v_unk.severity == "warning"
        assert v_unk.rule_id == "unknown_gateway_model_specific"
        assert v_unk.affected_models == expected_models


def test_topology_tx_only_routing_parity_and_trigger_ownd_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preflight routing honors #1039 TX-only checks; trigger validation forwards OWNd destructive hook."""
    from custom_components.myhome.topology import GatewayTopologyMixin

    class _TxTopologyHandler(GatewayTopologyMixin):
        def __init__(
            self,
            model_key: str,
            *,
            mac: str,
            connected: bool = True,
            delegated: set[int] | None = None,
            secondary: Any = None,
            standby: Any = None,
            tx_whos: set[int] | None = None,
            rx_whos: set[int] | None = None,
        ) -> None:
            self._model_key = model_key
            self.mac = mac
            self.log_id = f"[{model_key}]"
            self.is_connected = connected
            self._delegated = delegated or set()
            self._secondary = secondary
            self._standby = standby
            self._tx_whos = tx_whos if tx_whos is not None else {1, 2, 4, 14}
            self._rx_whos = rx_whos if rx_whos is not None else set(self._tx_whos)
            self.gateway = SimpleNamespace(
                model_name=model_key,
                model=model_key,
                profile=_profile_for_model(model_key),
            )

        @property
        def delegated_away_whos(self) -> set[int]:
            return self._delegated

        def _profile_supports_who_tx(self, who: int) -> bool:
            return who in self._tx_whos

        def _profile_supports_who(self, who: int) -> bool:
            return who in self._rx_whos

        def _get_secondary_for_who(self, _who: int) -> Any:
            return self._secondary

        def _get_standby_gateway(self) -> Any:
            return self._standby

        def _evaluate_failover(self) -> None:
            return None

    # F460 remote BlockWho blocks WHO 14 over LAN: WHO 14 stays on F461 on delegation and failover
    f460_blocked = _TxTopologyHandler("F460", mac="00:03:50:11:04:60", tx_whos={1, 2, 4}, rx_whos={1, 2, 4})
    f461_del = _TxTopologyHandler(
        "F461", mac="00:03:50:11:04:61", delegated={1, 2}, secondary=f460_blocked
    )
    f461_fail = _TxTopologyHandler(
        "F461", mac="00:03:50:11:04:62", connected=False, standby=f460_blocked
    )
    who14_cmd = OWNMessage.parse("*#14*11##")
    assert f461_del._delegated_target(who14_cmd) is None
    assert f461_fail._failover_target(who14_cmd) is None

    v_del14 = evaluate_frame_safety(f461_del, "*#14*11##")
    assert v_del14.target_model == "F461" and v_del14.delegated_from is None
    v_fb14 = evaluate_frame_safety(f461_fail, "*#14*11##")
    assert v_fb14.target_model == "F461" and v_fb14.delegated_from is None

    # 3488 is RX-only for WHO 8: WHO 8 delegation must not resolve to 3488 for TX
    gw_3488 = _TxTopologyHandler("3488", mac="00:03:50:11:34:88", tx_whos={1, 2, 4}, rx_whos={1, 2, 4, 8})
    f461_who8 = _TxTopologyHandler(
        "F461", mac="00:03:50:11:04:63", delegated={8}, secondary=gw_3488
    )
    who8_cmd = OWNMessage.parse("*8*19*20##")
    assert f461_who8._delegated_target(who8_cmd) is None
    v_who8 = evaluate_frame_safety(f461_who8, "*8*19*20##")
    assert v_who8.target_model == "F461" and v_who8.delegated_from is None

    # validate_thermo_trigger_command still enforces services._ownd_destructive_frame_reason via frame_safety
    monkeypatch.setattr(
        services,
        "_ownd_destructive_frame_reason",
        lambda frame: "synthetic OWNd destructive reason" if frame == "*1*1*11##" else None,
    )
    with pytest.raises(
        ValueError,
        match=r"Refusing OpenWebNet trigger command \*1\*1\*11##: synthetic OWNd destructive reason",
    ):
        validate_thermo_trigger_command("*1*1*11##")


def test_baremetal_who_gt_255_mod256_who13_aliasing_in_frame_safety() -> None:
    """F455 (0x080176bc uxtb) and L4686SDK (0x6E3C) truncate non-diagnostic WHO > 255 mod 256."""
    from custom_components.myhome.frame_safety import (
        _BAREMETAL_DIAGNOSTIC_WHOS,
        _GATEWAY_RULE_CATALOG,
        _is_baremetal_mod256_who_alias,
        _is_truncated_who13_clock_write,
        _is_who13_zero_where,
    )

    # Unit checks for helper predicates across diagnostic, canonical, and wrapped WHO IDs
    assert _is_baremetal_mod256_who_alias(None, 13) is False
    assert _is_baremetal_mod256_who_alias(13, 13) is False
    assert _is_baremetal_mod256_who_alias(255, 255) is False
    assert _is_baremetal_mod256_who_alias(269, 13) is True
    assert _is_baremetal_mod256_who_alias(525, 13) is True
    assert _is_baremetal_mod256_who_alias(1037, 13) is True
    assert _is_baremetal_mod256_who_alias(65549, 13) is True
    assert _is_baremetal_mod256_who_alias(270, 13) is False
    for diag_who in _BAREMETAL_DIAGNOSTIC_WHOS:
        assert _is_baremetal_mod256_who_alias(diag_who, diag_who & 0xFF) is False

    assert _is_who13_zero_where("0") is True
    assert _is_who13_zero_where("00") is True
    assert _is_who13_zero_where("#0") is True
    assert _is_who13_zero_where("#00") is True
    assert _is_who13_zero_where("4294967296") is True
    assert _is_who13_zero_where("#4294967296") is True
    assert _is_who13_zero_where("8589934592") is True
    assert _is_who13_zero_where("") is False
    assert _is_who13_zero_where("#") is False
    assert _is_who13_zero_where("##0") is False
    assert _is_who13_zero_where("0#0") is False
    assert _is_who13_zero_where("#0#0") is False
    assert _is_who13_zero_where("1") is False
    assert _is_who13_zero_where("#1") is False
    assert _is_who13_zero_where("256") is False
    assert _is_who13_zero_where("65536") is False
    assert _is_who13_zero_where("4294967295") is False

    assert _is_truncated_who13_clock_write("0", 0, ()) is False
    assert _is_truncated_who13_clock_write("#0", None, ("",)) is False
    assert _is_truncated_who13_clock_write("#15", 15, ("",)) is False
    assert _is_truncated_who13_clock_write("#258", 258, ("",)) is False
    assert _is_truncated_who13_clock_write("#0", 0, ("",)) is True
    assert _is_truncated_who13_clock_write("#0", 0, ("12", "30")) is True
    assert _is_truncated_who13_clock_write("#0", 0, ("", "", "", "")) is True
    assert _is_truncated_who13_clock_write("#0", 0, ("12", "30", "00")) is False
    assert _is_truncated_who13_clock_write("#0", 0, ("12", "30", "00", "")) is False
    assert _is_truncated_who13_clock_write("#1", 1, ("04", "25", "12")) is True
    assert _is_truncated_who13_clock_write("#1", 1, ("", "", "", "")) is True
    assert _is_truncated_who13_clock_write("#1", 1, ("04", "25", "12", "2025")) is False
    assert _is_truncated_who13_clock_write("#256", 256, ("",)) is True
    assert _is_truncated_who13_clock_write("#256", 256, ("0",)) is True
    assert _is_truncated_who13_clock_write("#256", 256, ("12", "30")) is True
    assert _is_truncated_who13_clock_write("#256", 256, ("12", "30", "00")) is False
    assert _is_truncated_who13_clock_write("#257", 257, ("",)) is True
    assert _is_truncated_who13_clock_write("#257", 257, ("04", "25", "12")) is True
    assert _is_truncated_who13_clock_write("#257", 257, ("04", "25", "12", "2025")) is False
    assert _is_truncated_who13_clock_write("#65536", 65536, ("",)) is True
    assert _is_truncated_who13_clock_write("#65537", 65537, ("04", "25", "12")) is True

    aliased_clock_reads = (
        "*#269**0##",
        "*#269**1##",
        "*#0269**00##",
        "*#269**0#1##",
        "*#269**0*##",
        "*#269**0*0##",
        "*#269**0*12*30*00*001##",
        "*#269**1*04*25*12*2025##",
        "*#269**15*200##",
        "*#269*0*0##",
        "*#269*0*1##",
        "*#0269*00*00##",
        "*#269*0*0#1##",
        "*#269*0*0*##",
        "*#269*0*0*0##",
        "*#269*0*0*12*30*00*001##",
        "*#269*0*1*04*25*12*2025##",
        "*#269*0*15*200##",
        "*#269*#0*0##",
        "*#269*#00*0##",
        "*#269*#0*1##",
        "*#269*#0*0*12*30*00*001##",
        "*#269*#0*15*200##",
        "*#269*4294967296*0##",
        "*#269*#4294967296*0##",
        "*#269**#0*##",
        "*#269**#0*0##",
        "*#269**#0*12*30##",
        "*#269**#0****##",
        "*#269*0*#0*0##",
        "*#269*#0*#0*0##",
        "*#269**#1*##",
        "*#269**#1*0##",
        "*#269**#1*04*25*12##",
        "*#269**#1*****##",
        "*#269**256##",
        "*#269**257##",
        "*#269*0*256##",
        "*#269*#0*257##",
        "*#269**#256*##",
        "*#269**#257*##",
        "*#269**#65536*##",
        "*#269*0*#256*##",
        "*#525**0##",
        "*#1037*0*1##",
        "*#65549**0##",
        "*#65549*0*0##",
    )

    # F455 (256..65535 and WHERE=0/#0 bypass local 0x08010f78, then 0x080176bc: uxtb -> 13 ->
    # Bus/EZ 0x08026ff4; *#65549**0## wraps to 13 at 0x08010e70: uxth on F455 while broadcasting
    # midnight on L4686SDK 32-bit 0x6E3C, and is defensively blocked on both) and L4686SDK
    # hard-block all mod-256 WHO 13 clock-resetting reads, non-'#' value-bearing frames, and
    # truncated aliased #0/#1 writes.
    for model_alias, expected_target in (
        ("F455", "F455"),
        ("L4686SDK", "L4686SDK"),
        ("3559", "L4686SDK"),
        ("088230", "L4686SDK"),
    ):
        handler = _make_handler(model_alias)
        for frame in aliased_clock_reads:
            verdict = evaluate_frame_safety(handler, frame)
            assert verdict.valid is True, (model_alias, frame)
            assert verdict.blocked is True, (model_alias, frame)
            assert verdict.severity == "crash", (model_alias, frame)
            assert verdict.scope == "gateway", (model_alias, frame)
            assert verdict.rule_id == "who13_where0_clock_reset", (model_alias, frame)
            assert verdict.target_model == expected_target, (model_alias, frame)
            assert verdict.affected_models == ("F455", "L4686SDK"), (model_alias, frame)
            assert "aliases WHO 13 mod 256" in (verdict.reason or ""), (model_alias, frame)

        # Complete explicit writes, non-zero/multi-subfield WHERE, non-clock single reads, and diagnostic WHOs stay unblocked
        for safe_frame in (
            "*#269**#0*12*30*00*001##",
            "*#269**#0*12*30*00*##",
            "*#269**#0*12*30*00##",
            "*#269*0*#0*12*30*00*001##",
            "*#269*#0*#0*12*30*00*001##",
            "*#269**#1*00*01*01*2026##",
            "*#269*0*#1*00*01*01*2026##",
            "*#269*#0*#1*00*01*01*2026##",
            "*#269**#15*##",
            "*#269*1*0##",
            "*#269*#1*0##",
            "*#269*0#0*0##",
            "*#269**15##",
            "*#269*0*16##",
            "*#269*#0*16##",
            "*#1013**0##",
            "*#1013*0*0##",
            "*#1001**0##",
        ):
            v_safe = evaluate_frame_safety(handler, safe_frame)
            assert v_safe.blocked is False, (model_alias, safe_frame)
            assert v_safe.rule_id is None, (model_alias, safe_frame)

        # Malformed truncated writes remain invalid_frame_format
        for malformed in ("*#269**#0##", "*#269*0*#0##", "*#269**#1##", "*#269*0*#1##"):
            v_bad = evaluate_frame_safety(handler, malformed)
            assert v_bad.blocked is True, (model_alias, malformed)
            assert v_bad.severity == "invalid", (model_alias, malformed)

    # MH201 and all 13 Linux gateways compare full WHO and are unaffected
    for unaffected in ("MH201", *ALL_13_MODELS):
        h_ok = _make_handler(unaffected)
        for frame in ("*#269**0##", "*#269*0*0##", "*#525**1##"):
            v_ok = evaluate_frame_safety(h_ok, frame)
            assert v_ok.blocked is False, (unaffected, frame)
            assert v_ok.severity is None, (unaffected, frame)

    # Unknown / unemulated models emit non-blocking amber caution naming F455 and L4686SDK
    for unk_model in ("", "F452"):
        h_unk = _make_handler(unk_model)
        for frame in ("*#269**0##", "*#269*0*0##"):
            v_unk = evaluate_frame_safety(h_unk, frame)
            assert v_unk.blocked is False, (unk_model, frame)
            assert v_unk.severity == "warning", (unk_model, frame)
            assert v_unk.rule_id == "unknown_gateway_model_specific", (unk_model, frame)
            assert v_unk.affected_models == ("F455", "L4686SDK"), (unk_model, frame)

    summaries = {r.rule_id: r.summary for r in _GATEWAY_RULE_CATALOG}
    assert "local-dimension" in summaries["l4686sdk_who13_clock_reset"]
    assert "*#13**00##" in summaries["who13_where0_clock_reset"]
    assert "*#269**0##" in summaries["who13_where0_clock_reset"]
    assert gateway_crash_frame_reason(_make_handler("F455"), "*#269**0##") is not None
    assert gateway_crash_frame_reason(_make_handler("F461"), "*#269**0##") is None


def test_who13_multi_rule_non_local_fallthrough_and_dim_mod256_in_frame_safety() -> None:
    """PR #1132 Round 2: multi-rule WHO 13 DIM 10/11/12/50, F455 non-local fallthrough, and DIM mod-256."""
    # 1. Multi-rule evaluation: WHO 13 DIM 10/11/12 and DIM 50 non-'#' value-bearing frames must
    #    not be shadowed for F455 / L4686SDK while keeping H4684/MH200 and F453/F453AV/MH200N blocked.
    dim10_12_empty_where = ("*#13**10*200##", "*#13**11*200##", "*#13**10*##")
    for frame in dim10_12_empty_where:
        for model in WHO13_10_11_12_CRASH_MODELS:
            v = evaluate_frame_safety(_make_handler(model), frame)
            assert v.blocked is True and v.rule_id == "who13_network_dims_10_11_12", (model, frame)
        v_sdk = evaluate_frame_safety(_make_handler("L4686SDK"), frame)
        assert v_sdk.blocked is True and v_sdk.rule_id == "l4686sdk_who13_clock_reset", frame
        assert v_sdk.affected_models == ("L4686SDK",), frame
        # F455 handles empty-WHERE DIM 10/11/12 locally without SCS bus output
        v_f455 = evaluate_frame_safety(_make_handler("F455"), frame)
        assert v_f455.blocked is False and v_f455.severity is None, frame
        v_mh201 = evaluate_frame_safety(_make_handler("MH201"), frame)
        assert v_mh201.blocked is False and v_mh201.severity is None, frame
        v_unk = evaluate_frame_safety(_make_handler(""), frame)
        assert v_unk.blocked is False and v_unk.severity == "warning", frame
        assert v_unk.rule_id == "unknown_gateway_model_specific", frame
        assert v_unk.affected_models == ("H4684", "MH200", "L4686SDK"), frame

    dim10_12_where0 = (
        "*#13*0*10*200##",
        "*#13*#0*10*200##",
        "*#13*0*12*200##",
        "*#13*0*10*##",
    )
    for frame in dim10_12_where0:
        for model in WHO13_10_11_12_CRASH_MODELS:
            v = evaluate_frame_safety(_make_handler(model), frame)
            assert v.blocked is True and v.rule_id == "who13_network_dims_10_11_12", (model, frame)
        for model in ("F455", "L4686SDK"):
            v = evaluate_frame_safety(_make_handler(model), frame)
            assert v.blocked is True and v.rule_id == "who13_where0_clock_reset", (model, frame)
            assert v.affected_models == ("F455", "L4686SDK"), (model, frame)
        v_unk = evaluate_frame_safety(_make_handler("F452"), frame)
        assert v_unk.blocked is False and v_unk.severity == "warning", frame
        assert v_unk.affected_models == ("H4684", "MH200", "F455", "L4686SDK"), frame

    dim50_value_bearing = (
        "*#13**50*200##",
        "*#13**50*##",
        "*#13*0*50*200##",
        "*#13*#0*50*200##",
        "*#13*0*50*##",
    )
    for frame in dim50_value_bearing:
        for model in WHO13_DIM50_CRASH_MODELS:
            v = evaluate_frame_safety(_make_handler(model), frame)
            assert v.blocked is True and v.rule_id == "who13_dim50", (model, frame)
        for model in ("F455", "L4686SDK"):
            v = evaluate_frame_safety(_make_handler(model), frame)
            assert v.blocked is True and v.rule_id == "who13_where0_clock_reset", (model, frame)
            assert v.affected_models == ("F455", "L4686SDK"), (model, frame)
        v_mh201 = evaluate_frame_safety(_make_handler("MH201"), frame)
        assert v_mh201.blocked is False and v_mh201.severity is None, frame
        v_unk = evaluate_frame_safety(_make_handler(""), frame)
        assert v_unk.blocked is False and v_unk.severity == "warning", frame
        assert v_unk.affected_models == ("F453", "F453AV", "MH200N", "F455", "L4686SDK"), frame

    # Bare DIM 10/11/12/50 reads without values stay unblocked on F455 and L4686SDK
    for bare in ("*#13**10##", "*#13**11##", "*#13**12##", "*#13**50##"):
        for model in ("F455", "L4686SDK"):
            v = evaluate_frame_safety(_make_handler(model), bare)
            assert v.blocked is False and v.severity is None, (model, bare)

    # 2. Empty-WHERE canonical WHO 13 non-'#' value-bearing frames outside F455's exact
    #    canonical local-safe token set {"0", "1", "10", "11", "12", "15", "16", "17",
    #    "19", "22", "27"} fall through 0x08010f78 into Bus/EZ 0x08026ff4 and broadcast
    #    00:00:00 on both F455 and L4686SDK (e.g. *#13**66*0##, *#13**18*0*0##, *#13**2*0##);
    #    non-canonical '#'-subparam forms (*#13**0#1##, which emits 01:00:00 on L4686SDK
    #    while staying local on F455, and *#13**15#1*200##, local on both) are also
    #    defensively blocked under the same exact-token guard.
    f455_non_local_empty_where = (
        "*#13**66*0##",
        "*#13**18*0##",
        "*#13**18*0*0##",
        "*#13**18*##",
        "*#13**2*0##",
        "*#13**2*##",
        "*#13**13*0##",
        "*#13**217*0##",
        "*#13**255*0##",
        "*#13**0#1##",
        "*#13**15#1*200##",
    )
    for frame in f455_non_local_empty_where:
        for model in ("F455", "L4686SDK"):
            v = evaluate_frame_safety(_make_handler(model), frame)
            assert v.valid is True and v.blocked is True, (model, frame)
            assert v.severity == "crash", (model, frame)
            assert v.rule_id == "who13_where0_clock_reset", (model, frame)
            assert v.affected_models == ("F455", "L4686SDK"), (model, frame)
        for safe_model in ("MH201", "F461", "3578"):
            v_ok = evaluate_frame_safety(_make_handler(safe_model), frame)
            assert v_ok.blocked is False and v_ok.severity is None, (safe_model, frame)

    # All 11 F455 local-safe empty-WHERE dimensions remain unblocked on F455 (blocked on L4686SDK)
    f455_local_safe_reports = (
        "*#13**0*12*30*00*001##",
        "*#13**1*04*25*12*2025##",
        "*#13**10*192*168*1*35##",
        "*#13**11*255*255*255*0##",
        "*#13**12*0*3*80*1*2*3##",
        "*#13**15*200##",
        "*#13**16*1*1*2##",
        "*#13**17*1*0*0##",
        "*#13**19*0*0*0*0##",
        "*#13**22*12*30*00*001*04*25*12*2025##",
        "*#13**27*70#52#53#53##",
    )
    for frame in f455_local_safe_reports:
        v_f455 = evaluate_frame_safety(_make_handler("F455"), frame)
        assert v_f455.blocked is False and v_f455.severity is None, frame
        v_sdk = evaluate_frame_safety(_make_handler("L4686SDK"), frame)
        assert v_sdk.blocked is True and v_sdk.rule_id == "l4686sdk_who13_clock_reset", frame

    # 3. Bare-metal DIMENSION mod-256 truncation (F455 0x08027056 uxtb / L4686SDK 0xE910):
    #    bare reads and truncated #DIM writes with dim > 255 and (dim & 0xFF) in (0, 1)
    #    broadcast 00:00:00 / 00/00/0000 on both F455 and L4686SDK.
    dim_mod256_clock_resets = (
        "*#13**256##",
        "*#13**257##",
        "*#13**512##",
        "*#13**65536##",
        "*#13**65537##",
        "*#13*0*256##",
        "*#13*0*257##",
        "*#13*#0*256##",
        "*#13**#256*##",
        "*#13**#257*##",
        "*#13*0*#256*##",
        "*#13*0*#257*##",
        "*#13*#0*#256*##",
        "*#13**#256*0##",
        "*#13**#65536*##",
        "*#13**#1**25*12*2025##",
    )
    for frame in dim_mod256_clock_resets:
        for model in ("F455", "L4686SDK"):
            v = evaluate_frame_safety(_make_handler(model), frame)
            assert v.valid is True and v.blocked is True, (model, frame)
            assert v.severity == "crash", (model, frame)
            assert v.rule_id == "who13_where0_clock_reset", (model, frame)
            assert v.affected_models == ("F455", "L4686SDK"), (model, frame)
        for safe_model in ("MH201", *ALL_13_MODELS):
            v_ok = evaluate_frame_safety(_make_handler(safe_model), frame)
            assert v_ok.blocked is False and v_ok.severity is None, (safe_model, frame)
        v_unk = evaluate_frame_safety(_make_handler(""), frame)
        assert v_unk.blocked is False and v_unk.severity == "warning", frame
        assert v_unk.rule_id == "unknown_gateway_model_specific", frame
        assert v_unk.affected_models == ("F455", "L4686SDK"), frame

    # Non-clock dim > 255 reads, complete #256/#257 writes, and non-zero WHERE stay unblocked
    for safe_frame in (
        "*#13**258##",
        "*#13**271##",
        "*#13**#256*12*30*00*001##",
        "*#13**#257*04*25*12*2025##",
        "*#13*1*256##",
        "*#13*1*#256*##",
        "*#269**271##",
        "*#269**#256*12*30*00*001##",
    ):
        for model in ("F455", "L4686SDK"):
            v_safe = evaluate_frame_safety(_make_handler(model), safe_frame)
            assert v_safe.blocked is False and v_safe.severity is None, (model, safe_frame)
