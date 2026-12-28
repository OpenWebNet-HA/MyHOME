"""Unit and regression tests for ``scripts/verify_regex_safety.py``."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "verify_regex_safety.py"


def _load_verifier() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify_regex_safety", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


vrs = _load_verifier()

# Exact buggy regex from commit 2eee8b1f (exponential m^k on repeated signed fields).
OLD_2EEE8B1F_ASCII_BUS_FRAME_RE = (
    r"^\*(?:(?:(?!##)[0-9*#])+|#?[0-9]+(?:\*(?:[0-9]|#(?!#))*(?:-[0-9]+(?:[0-9]|#(?!#))*)?){2,})##$"
)

# Fixed PR #1183 regexes.
FIXED_1183_ASCII_BUS_FRAME_RE = (
    r"^\*(?:(?:(?!##)[0-9*#])+|(?:#2|8)(?:\*(?:[0-9]|#(?!#))*(?:-(?=[0-9])(?:[0-9]|#(?!#))+)?){2,})##$"
)
FIXED_1183_AUTH_NEGOTIATION_RE = r"^\*0*98\*(?:(?!##|\s\*).)*##$"
FIXED_1183_TRUNCATED_SENSITIVE_RE = (
    r"(?:\*0*98\*(?:(?!##|\s\*).)*"
    r"|\*#(?:(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{6,}|[0-9]{6,})(?:\*[0-9a-fA-F]*)*"
    r"|\*#?0*5\*[^*#]+#[^*#]+.*"
    r"|\*#0*(?:13|10[0-9]{2})\*[^*]*\*#?0*(?:10|11|12|13|27|50|51|52)\*.*"
    r"|\*#?0*10[0-9]{2}\*[^*#]*#[0-9]{4,}\*.*"
    r"|\*#0*(?:16\*[^*]*\*#?0*8|22\*[^*]*\*#?0*10)\*.*)"
)


def test_rejects_old_2eee8b1f_buggy_regex_static_and_dynamic() -> None:
    """Detector must reject the 2eee8b1f exponential-backtracking regex both statically and dynamically."""
    static_rules = {
        rule for rule, _ in vrs.analyze_regex_static(OLD_2EEE8B1F_ASCII_BUS_FRAME_RE, re.ASCII)
    }
    assert "adjacent-overlapping-quantifiers-in-loop" in static_rules

    dynamic_rules = {
        rule for rule, _ in vrs.probe_regex_dynamic(OLD_2EEE8B1F_ASCII_BUS_FRAME_RE, re.ASCII)
    }
    assert "dynamic-redos-timeout" in dynamic_rules


@pytest.mark.parametrize(
    ("pattern", "flags", "expected_rule", "expect_dynamic"),
    [
        (r"(a+)+", 0, "nested-quantifier", True),
        (r"^(a+)+$", 0, "nested-quantifier", True),
        (r"^(a*)*$", 0, "nested-quantifier", True),
        (r"^(a{1,5})+$", 0, "nested-quantifier", True),
        (r"^([a-z]+-[a-z]+)+$", 0, "nested-quantifier", True),
        (r"^(?:\*(a+)+)+$", 0, "nested-quantifier", True),
        (r"^(?:\*\d+\.?\d*)+$", 0, "adjacent-overlapping-quantifiers-in-loop", True),
        (r"(?:[0-9]|\d)+", 0, "overlapping-alternation-in-loop", False),
        (r"^(?:a|aa)+$", 0, "overlapping-alternation-in-loop", True),
        (r"^(?:a|\w)+$", 0, "overlapping-alternation-in-loop", False),
        (r"^(?:a|A)+$", re.IGNORECASE, "overlapping-alternation-in-loop", False),
    ],
)
def test_rejects_catastrophic_backtracking_patterns(
    pattern: str,
    flags: int,
    expected_rule: str,
    expect_dynamic: bool,
) -> None:
    """Detector must reject nested quantifiers, adjacent overlapping loops, and overlapping alternations."""
    static_rules = {rule for rule, _ in vrs.analyze_regex_static(pattern, flags)}
    assert expected_rule in static_rules, f"Expected {expected_rule!r} for {pattern!r}, got {static_rules}"

    if expect_dynamic:
        dynamic_rules = {rule for rule, _ in vrs.probe_regex_dynamic(pattern, flags)}
        assert "dynamic-redos-timeout" in dynamic_rules, (
            f"Expected dynamic timeout for {pattern!r}, got {dynamic_rules}"
        )


@pytest.mark.parametrize(
    ("pattern", "flags", "language"),
    [
        (FIXED_1183_ASCII_BUS_FRAME_RE, re.ASCII, "python"),
        (FIXED_1183_ASCII_BUS_FRAME_RE, 0, "javascript"),
        (FIXED_1183_AUTH_NEGOTIATION_RE, re.DOTALL, "python"),
        (FIXED_1183_AUTH_NEGOTIATION_RE, re.DOTALL, "javascript"),
        (FIXED_1183_TRUNCATED_SENSITIVE_RE, re.DOTALL, "python"),
        (r"^\*#[0-9a-fA-F]{16,}(?:\*[0-9a-fA-F]{16,})+##$", re.ASCII, "python"),
        (r"(?:[0-9A-Fa-f]{0,4}:){2,}", 0, "python"),
        (r"^(?:ab|ac)+$", 0, "python"),
        (r"^(?:[0-9]|#(?!#))+$", 0, "python"),
        (r"(\d+(?:[.,]\d+)?) (s|cm|secondi|seconds|%)(?![\p{L}\d])", 0, "javascript"),
    ],
)
def test_accepts_fixed_1183_and_delimited_safe_regexes(
    pattern: str,
    flags: int,
    language: str,
) -> None:
    """Detector must accept the fixed PR #1183 scrub regexes and strictly delimited/disjoint patterns."""
    assert vrs.analyze_regex_static(pattern, flags, language=language) == []
    assert vrs.probe_regex_dynamic(pattern, flags, language=language) == []


def test_parity_check_detects_pattern_drift(tmp_path: Path) -> None:
    """Modifying a single scrub regex in JS or Python must be flagged as parity drift."""
    py_src = (REPO_ROOT / vrs.TRACE_RECORDER_REL).read_text(encoding="utf-8")
    js_src = (REPO_ROOT / vrs.PANEL_BUS_VIEW_REL).read_text(encoding="utf-8")

    drifted_js = js_src.replace(
        "const EXPORT_AUTH_NEGOTIATION_RE = /^\\*0*98\\*(?:(?!##|\\s\\*).)*##$/s;",
        "const EXPORT_AUTH_NEGOTIATION_RE = /^\\*0*98\\*(?:(?!##).)*##$/s;",
    )
    assert drifted_js != js_src

    py_file = tmp_path / "trace_recorder.py"
    js_file = tmp_path / "panel-bus-monitor-view.js"
    py_file.write_text(py_src, encoding="utf-8")
    js_file.write_text(drifted_js, encoding="utf-8")

    findings = vrs.check_scrub_regex_parity(py_file, js_file)
    assert len(findings) == 1
    assert findings[0].py_name == "_AUTH_NEGOTIATION_FRAME_RE"
    assert findings[0].js_name == "EXPORT_AUTH_NEGOTIATION_RE"
    assert "pattern drift" in findings[0].detail


def test_parity_check_detects_flag_drift_and_unmapped_export_re(tmp_path: Path) -> None:
    """Flag mismatches (missing 's', stray 'g') and unmapped EXPORT_*_RE constants must fail parity."""
    py_src = (REPO_ROOT / vrs.TRACE_RECORDER_REL).read_text(encoding="utf-8")
    js_src = (REPO_ROOT / vrs.PANEL_BUS_VIEW_REL).read_text(encoding="utf-8")

    # 1. Remove `s` flag from EXPORT_AUTH_NEGOTIATION_RE and add stray `g` flag to EXPORT_OPEN_AUTH_RE.
    # 2. Add an unmapped EXPORT_NEW_SECRET_RE constant.
    mutated_js = (
        js_src.replace(
            "const EXPORT_AUTH_NEGOTIATION_RE = /^\\*0*98\\*(?:(?!##|\\s\\*).)*##$/s;",
            "const EXPORT_AUTH_NEGOTIATION_RE = /^\\*0*98\\*(?:(?!##|\\s\\*).)*##$/;\n"
            "const EXPORT_NEW_SECRET_RE = /^\\*99\\*.*##$/;",
        ).replace(
            "const EXPORT_OPEN_AUTH_RE = /^\\*#(?:(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{4,}|[0-9]{5,})##$/;",
            "const EXPORT_OPEN_AUTH_RE = /^\\*#(?:(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{4,}|[0-9]{5,})##$/g;",
        )
    )
    assert mutated_js != js_src

    py_file = tmp_path / "trace_recorder.py"
    js_file = tmp_path / "panel-bus-monitor-view.js"
    py_file.write_text(py_src, encoding="utf-8")
    js_file.write_text(mutated_js, encoding="utf-8")

    findings = vrs.check_scrub_regex_parity(py_file, js_file)
    details = [f.detail for f in findings]
    assert any("DOTALL flag mismatch" in d for d in details)
    assert any("JS global flag mismatch" in d for d in details)
    assert any("EXPORT_NEW_SECRET_RE" in d for d in details)


def test_js_extractor_handles_comments_divisions_templates_and_regexp(tmp_path: Path) -> None:
    """JS lexical extractor ignores divisions/comments/strings while extracting literals and RegExp()."""
    js_file = tmp_path / "sample.js"
    js_file.write_text(
        """
// /(a+)+/ inside line comment must be ignored
/* /(b+)+/ inside block comment must be ignored */
const str = "/(c+)+/";
const ratio = total / count / 2;
const tpl = `prefix ${val.replace(/\\W/g, "-")} /not-a-regex/`;
const NAMED_RE = /^\\d+$/i;
const DYNAMIC_RE = new RegExp("^[a-z]+$", "m");
if (cond) /ok/.test(x);
""",
        encoding="utf-8",
    )
    entries = vrs.extract_js_regexes(js_file)
    patterns = [(e.name, e.pattern, e.js_flags) for e in entries]
    assert patterns == [
        (None, r"\W", "g"),
        ("NAMED_RE", r"^\d+$", "i"),
        ("DYNAMIC_RE", r"^[a-z]+$", "m"),
        (None, "ok", ""),
    ]


def test_atomic_and_possessive_wrappers_static_and_dynamic() -> None:
    """Atomic/possessive outer wrappers around catastrophic subpatterns are rejected; inner possessive/atomic stay safe."""
    # Catastrophic subpatterns hidden inside outer POSSESSIVE_REPEAT or ATOMIC_GROUP must be rejected statically.
    for bad_pat, expected_rule in (
        (r"((a+)+)++", "nested-quantifier"),
        (r"(?>(a+)+)", "nested-quantifier"),
        (r"((?>a)+)+", "nested-quantifier"),
        (r"(?>(?:[0-9]|\d)+)", "overlapping-alternation-in-loop"),
    ):
        rules = {rule for rule, _ in vrs.analyze_regex_static(bad_pat)}
        assert expected_rule in rules, f"Expected {expected_rule!r} for {bad_pat!r}, got {rules}"

    # When backtracking happens inside the atomic/possessive wrapper before it succeeds, dynamic probe catches it too.
    for bad_dyn in (r"^((a+)+b)++$", r"^(?>(a+)+b)$"):
        assert "nested-quantifier" in {r for r, _ in vrs.analyze_regex_static(bad_dyn)}
        assert "dynamic-redos-timeout" in {r for r, _ in vrs.probe_regex_dynamic(bad_dyn)}

    # Inner possessive/atomic quantifiers eliminate backtracking and must be accepted with zero false positives.
    for safe_pat in (r"^(a++)+$", r"^(?>a+)+$", r"^(a*+)*+$", r"^(?:a|aa)++$"):
        assert vrs.analyze_regex_static(safe_pat) == [], f"Unexpected static finding for {safe_pat!r}"
        assert vrs.probe_regex_dynamic(safe_pat) == [], f"Unexpected dynamic finding for {safe_pat!r}"


def test_dynamic_probe_confirm_on_breach_ignores_transient_spike(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A single transient CPU spike on a safe regex must re-run 2 confirmation samples and pass."""
    calls: list[str] = []
    # First call spikes above 25 ms; the 2 confirmation retries return 0.1 ms -> min < 25 ms -> PASS.
    scripted_ms = iter([35.0, 0.1, 0.1])

    def fake_measure(fn: object, text: str) -> float:
        calls.append(text)
        return next(scripted_ms, 0.1)

    monkeypatch.setattr(vrs, "_measure_cpu_ms", fake_measure)
    assert vrs.probe_regex_dynamic(r"^[0-9]+$", time_limit_ms=25.0, confirm_runs=3) == []
    # Confirm the exact same attack string was re-run 3 times on the initial spike.
    assert len(calls) >= 3
    assert calls[0] == calls[1] == calls[2]


def test_dynamic_probe_confirm_on_breach_fails_on_sustained_slowdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When all 3 confirmation samples exceed time_limit_ms, probe_regex_dynamic must report a failure."""
    scripted_ms = iter([35.0, 32.0, 30.0])

    def fake_measure(fn: object, text: str) -> float:
        return next(scripted_ms, 30.0)

    monkeypatch.setattr(vrs, "_measure_cpu_ms", fake_measure)
    findings = vrs.probe_regex_dynamic(r"^[0-9]+$", time_limit_ms=25.0, confirm_runs=3)
    assert len(findings) == 1
    rule, detail = findings[0]
    assert rule == "dynamic-redos-timeout"
    assert "min=30.0 ms across 3 runs" in detail


def test_entire_repository_passes_regex_safety_and_parity(capsys: pytest.CaptureFixture[str]) -> None:
    """Full repository scan must pass with 0 ReDoS findings and 100% Python <-> JS parity."""
    exit_code = vrs.main(["--root", str(REPO_ROOT), "--json"])
    assert exit_code == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["scanned_python"] >= 130
    assert payload["scanned_javascript"] >= 90
    assert payload["parity_pairs"] == len(vrs.SCRUB_REGEX_PARITY_MAP)
    assert payload["safety_findings"] == []
    assert payload["parity_findings"] == []
