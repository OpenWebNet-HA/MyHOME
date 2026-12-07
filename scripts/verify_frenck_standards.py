#!/usr/bin/env python3
"""@frenck-style static, net-diff, and commit-history auditor for MyHOME.

Three-tier enforcement model:
  - Tier A (--commits <RANGE>): Immutable history checks on EVERY commit in
    BASE..HEAD (secrets/tokens/PII via anonymize_plant_fixture detectors,
    local-only excluded paths such as .agents/ and AGENTS.md, unresolved merge
    conflict markers, autosquash/WIP/malformed commit subjects, stray merges,
    and evil-merge conflict edits via ``git diff-tree --cc``).
  - Tier B (--tree and/or --diff <RANGE>): Full @frenck AST / JSON / YAML /
    Blueprint / Service / JS / Test rules with monotonically decreasing
    baseline ratchet (``scripts/frenck_baseline.json``) plus zero-new-violation
    enforcement on every added/modified (+) line in ``--diff``.
  - Tier C (--per-commit-ast): Opt-in per-commit AST, translation parity, and
    rule verification across every touched blob snapshot in ``--commits``.
"""
from __future__ import annotations

import argparse
import ast
import difflib
import importlib.util
import json
import multiprocessing
import os
import re
import shutil
import string
import subprocess
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

import yaml

# ---------------------------------------------------------------------------
# Constants & Configuration
# ---------------------------------------------------------------------------

Severity = Literal["error", "warning"]

DEFAULT_REPO_ROOT: Final = Path(__file__).resolve().parent.parent
DEFAULT_BASELINE_REL: Final = "scripts/frenck_baseline.json"
COMPONENT_REL: Final = "custom_components/myhome"
BLUEPRINTS_REL: Final = "blueprints"
TESTS_REL: Final = "tests"
FRONTEND_REL: Final = "custom_components/myhome/frontend"

RUFF_TARGETS: Final[tuple[str, ...]] = (
    "custom_components",
    "tests",
    "scripts",
    "tools",
    "sitecustomize.py",
)

ZERO_OID: Final = "0" * 40

# Local-only paths that must NEVER appear in any commit (even if reverted later)
FORBIDDEN_LOCAL_TOP_DIRS: Final[frozenset[str]] = frozenset(
    {".agents", ".claude", ".cursor", ".vscode", ".local"}
)
FORBIDDEN_LOCAL_FILENAMES: Final[frozenset[str]] = frozenset({"AGENTS.md"})

# Commit hygiene regexes (FRENCK-CMT-01 / CMT-04)
AUTOSQUASH_RE: Final = re.compile(r"^(fixup|squash|amend)!", re.IGNORECASE)
WIP_SUBJECT_RE: Final = re.compile(
    r"^(wip|dnm|do not merge|temp|tmp|oops|test ci)\b", re.IGNORECASE
)
CONFLICT_MARKER_RE: Final = re.compile(
    r"^(?:<{7}(?:\s|$)|={7}$|>{7}(?:\s|$))"
)
DEPENDABOT_BUMP_RE: Final = re.compile(
    r"^bump\s+\S+\s+from\s+\S+\s+to\s+\S+", re.IGNORECASE
)

# High-confidence secret/token patterns (FRENCK-CMT-03)
SECRET_TOKEN_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("GitHub classic PAT", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("GitLab PAT", re.compile(r"\bglpat-[A-Za-z0-9\-_]{16,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "Private key block",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    ),
    (
        "Bearer token",
        re.compile(
            r"Authorization\s*:\s*Bearer\s+(?!YOUR_|<|example|dummy|test|fake|xxxx)[A-Za-z0-9._\-]{20,}",
            re.IGNORECASE,
        ),
    ),
    (
        "Basic-auth URL credentials",
        re.compile(
            r"https?://[^/\s:@\"']+:[^/\s:@\"']+@"
            r"(?!example\.|localhost\b|127\.0\.0\.1\b|192\.0\.2\.)[^\s/\"']+"
        ),
    ),
)

# Detector definition files whose own regex definitions must not self-trigger
_SELF_DETECTOR_FILES: Final[frozenset[str]] = frozenset(
    {
        "scripts/anonymize_plant_fixture.py",
        "scripts/verify_frenck_standards.py",
    }
)

# Entity & HA base-class tables (FRENCK-ENT-*)
HA_ENTITY_BASES: Final[frozenset[str]] = frozenset(
    {
        "Entity",
        "RestoreEntity",
        "AlarmControlPanelEntity",
        "BinarySensorEntity",
        "ButtonEntity",
        "ClimateEntity",
        "CoordinatorEntity",
        "CoverEntity",
        "EventEntity",
        "LightEntity",
        "LockEntity",
        "MediaPlayerEntity",
        "NumberEntity",
        "SelectEntity",
        "SensorEntity",
        "SwitchEntity",
        "UpdateEntity",
    }
)

# Explicit table of active Home Assistant base-entity `_attr_*` properties
# (intentionally excludes removed legacy properties such as LightEntity.color_temp)
HA_BASE_ENTITY_ATTR_PROPS: Final[frozenset[str]] = frozenset(
    {
        # Entity
        "assumed_state",
        "attribution",
        "available",
        "device_class",
        "device_info",
        "entity_category",
        "entity_picture",
        "entity_registry_enabled_default",
        "entity_registry_visible_default",
        "extra_state_attributes",
        "force_update",
        "has_entity_name",
        "icon",
        "name",
        "should_poll",
        "supported_features",
        "translation_key",
        "unique_id",
        "unit_of_measurement",
        # BinarySensor / Switch / Light
        "is_on",
        "brightness",
        "color_mode",
        "color_temp_kelvin",
        "effect",
        "effect_list",
        "hs_color",
        "max_color_temp_kelvin",
        "min_color_temp_kelvin",
        "rgb_color",
        "rgbw_color",
        "rgbww_color",
        "supported_color_modes",
        "xy_color",
        # Cover
        "current_cover_position",
        "current_cover_tilt_position",
        "is_closed",
        "is_closing",
        "is_opening",
        # Climate
        "current_humidity",
        "current_temperature",
        "fan_mode",
        "fan_modes",
        "hvac_action",
        "hvac_mode",
        "hvac_modes",
        "max_humidity",
        "max_temp",
        "min_humidity",
        "min_temp",
        "preset_mode",
        "preset_modes",
        "swing_mode",
        "swing_modes",
        "target_humidity",
        "target_temperature",
        "target_temperature_high",
        "target_temperature_low",
        "target_temperature_step",
        "temperature_unit",
        # Sensor
        "last_reset",
        "native_unit_of_measurement",
        "native_value",
        "options",
        "state_class",
        "suggested_display_precision",
        "suggested_unit_of_measurement",
        # Number
        "mode",
        "native_max_value",
        "native_min_value",
        "native_step",
        # MediaPlayer
        "app_id",
        "app_name",
        "group_members",
        "is_volume_muted",
        "media_album_artist",
        "media_album_name",
        "media_artist",
        "media_channel",
        "media_content_id",
        "media_content_type",
        "media_duration",
        "media_episode",
        "media_image_remotely_accessible",
        "media_image_url",
        "media_playlist",
        "media_position",
        "media_position_updated_at",
        "media_season",
        "media_series_title",
        "media_title",
        "media_track",
        "repeat",
        "shuffle",
        "sound_mode",
        "sound_mode_list",
        "source",
        "source_list",
        "state",
        "volume_level",
        "volume_step",
        # AlarmControlPanel / Lock
        "alarm_state",
        "changed_by",
        "code_arm_required",
        "code_format",
        "is_jammed",
        "is_locked",
        "is_locking",
        "is_open",
        "is_unlocking",
    }
)

# Entity enum-only attributes (FRENCK-ENT-06)
ENUM_ONLY_ENTITY_ATTRS: Final[frozenset[str]] = frozenset(
    {
        "_attr_device_class",
        "_attr_entity_category",
        "_attr_state_class",
        "_attr_native_unit_of_measurement",
        "_attr_unit_of_measurement",
    }
)

# Translated HA exceptions (FRENCK-EXC-01 / EXC-02 / LOG-03)
HA_TRANSLATED_EXCEPTIONS: Final[frozenset[str]] = frozenset(
    {
        "HomeAssistantError",
        "ServiceValidationError",
        "ConfigEntryNotReady",
        "ConfigEntryAuthFailed",
        "ConfigEntryError",
    }
)

# Known HA enum classes for identity checks (`is` / `is not`) (FRENCK-STY-05)
HA_ENUM_CLASSES: Final[frozenset[str]] = frozenset(
    {
        "FlowResultType",
        "ConfigEntryState",
        "Platform",
        "EntityCategory",
        "HVACMode",
        "HVACAction",
        "MediaPlayerState",
        "AlarmControlPanelState",
        "SensorStateClass",
        "SensorDeviceClass",
        "BinarySensorDeviceClass",
        "ButtonDeviceClass",
        "CoverDeviceClass",
        "NumberDeviceClass",
        "SwitchDeviceClass",
        "NumberMode",
        "SupportsResponse",
        "IssueSeverity",
        "ColorMode",
        "LockState",
    }
)

PLATFORM_MODULES: Final[frozenset[str]] = frozenset(
    {
        "alarm_control_panel",
        "binary_sensor",
        "button",
        "climate",
        "cover",
        "light",
        "lock",
        "media_player",
        "number",
        "sensor",
        "switch",
    }
)

PRIVILEGED_SERVICE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "send_message",
        "sync_time",
        "sweep_bus",
        "start_bus_recording",
        "stop_bus_recording",
        "bus_recording_status",
    }
)

PRIVILEGED_SERVICE_CONSTANTS: Final[frozenset[str]] = frozenset(
    {
        "SERVICE_SEND_MESSAGE",
        "SERVICE_SYNC_TIME",
        "SERVICE_SWEEP_BUS",
        "SERVICE_START_BUS_RECORDING",
        "SERVICE_STOP_BUS_RECORDING",
        "SERVICE_BUS_RECORDING_STATUS",
    }
)

# HA callback-accepting registration APIs (FRENCK-STY-06)
CALLBACK_REGISTRARS: Final[dict[str, int]] = {
    "async_dispatcher_connect": 2,  # (hass, signal, target)
    "async_call_later": 2,  # (hass, delay, action)
    "async_track_time_interval": 1,  # (hass, action, interval)
    "async_track_state_change_event": 2,  # (hass, entity_ids, action)
    "async_track_point_in_time": 1,  # (hass, action, point_in_time)
    "async_track_time_change": 1,  # (hass, action, ...)
    "async_listen": 1,  # hass.bus.async_listen(event_type, listener)
    "async_listen_once": 1,  # hass.bus.async_listen_once(event_type, listener)
}

OPTIONAL_HA_COMPONENTS: Final[frozenset[str]] = frozenset(
    {"frontend", "ffmpeg", "tts"}
)

BLOCKING_OS_FUNCS: Final[frozenset[str]] = frozenset(
    {
        "listdir",
        "scandir",
        "stat",
        "lstat",
        "makedirs",
        "mkdir",
        "remove",
        "unlink",
        "rename",
        "replace",
        "rmdir",
        "walk",
    }
)
BLOCKING_OS_PATH_FUNCS: Final[frozenset[str]] = frozenset(
    {
        "exists",
        "isfile",
        "isdir",
        "islink",
        "getsize",
        "getmtime",
        "realpath",
    }
)
BLOCKING_PATH_METHODS: Final[frozenset[str]] = frozenset(
    {
        "exists",
        "is_file",
        "is_dir",
        "read_text",
        "read_bytes",
        "write_text",
        "write_bytes",
        "open",
        "mkdir",
        "unlink",
        "rmdir",
        "glob",
        "rglob",
        "iterdir",
        "stat",
        "lstat",
        "rename",
        "replace",
    }
)
_VAR_PLACEHOLDERS_RE: Final = re.compile(r"translation_placeholders\s*=\s*[A-Za-z_]")
_BLOCKING_IO_HINTS: Final[tuple[str, ...]] = (
    "open(",
    "time.sleep",
    "os.",
    "shutil.",
    "requests.",
    "urlopen",
    ".exists(",
    ".is_file(",
    ".is_dir(",
    ".read_text(",
    ".read_bytes(",
    ".write_text(",
    ".write_bytes(",
    ".open(",
    ".mkdir(",
    ".unlink(",
    ".rmdir(",
    ".glob(",
    ".rglob(",
    ".iterdir(",
    ".stat(",
    ".lstat(",
    ".rename(",
    ".replace(",
)

# Built-in HA config-flow abort reasons that do not need explicit strings.json entries
HA_BUILTIN_ABORT_REASONS: Final[frozenset[str]] = frozenset(
    {
        "already_configured",
        "already_in_progress",
        "reauth_successful",
        "reconfigure_successful",
        "single_instance_allowed",
        "unknown",
    }
)

# OpenWebNet frame pattern for FRENCK-TRN-02 (Markdown-rendered keys only)
OWN_FRAME_RE: Final = re.compile(r"\*#?\d+(?:\*[^*\s`\"',);]+)+##")

# Jinja unguarded type filter regex for FRENCK-TRN-05
JINJA_BLOCK_RE: Final = re.compile(r"(\{\{.*?\}\}|\{%.*?%\})", re.DOTALL)
UNGUARDED_JINJA_FILTER_RE: Final = re.compile(
    r"\|\s*(int|float|bool)\b(?:\s*\(\s*\)|(?!\s*\())"
)

# Versioned MyHOME / Home Assistant technical glossary for FRENCK-TRN-03 (Sentence Case)
MYHOME_SENTENCE_CASE_GLOSSARY: Final[frozenset[str]] = frozenset(
    {
        # Brands, products & proper nouns
        "MyHOME",
        "MyHome",
        "MyHOME_Suite",
        "MyHomeServer1",
        "BTicino",
        "Legrand",
        "Home",
        "Assistant",
        "Home+Project",
        "Project",
        "OpenWebNet",
        "OpenZigBee",
        "ZigBee",
        "SCS",
        "DALI",
        "DLNA",
        "DMR",
        "Sdomotica",
        "GitHub",
        "Jinja2",
        "YAML",
        "JSON",
        "Punto",
        "Luce",
        "Ambiente",
        "Ingresso",
        "Controllo",
        "Stereo",
        "Italiano",
        "Nederlands",
        "Deutsch",
        "Français",
        "English",
        # Gateway / hardware models
        "F411",
        "F422",
        "F430",
        "F453AV",
        "F454",
        "F455",
        "F461",
        "F500",
        "F500N",
        "MH200N",
        "MH201",
        "MH202",
        "L4686SDK",
        "H4890",
        "AM4890",
        "LN4890",
        "LN4890A",
        # Protocol terms, acronyms & SI units
        "WHO",
        "WHERE",
        "WHAT",
        "CEN",
        "CEN+",
        "AUX",
        "ACK",
        "NACK",
        "MAC",
        "IP",
        "IPv4",
        "TCP",
        "LAN",
        "UPnP",
        "SSDP",
        "PIN",
        "FM",
        "AM",
        "RDS",
        "RCA",
        "DST",
        "UTC",
        "LED",
        "ON",
        "OFF",
        "UP",
        "DOWN",
        "OPEN",
        "CLOSE",
        "STOP",
        "HA",
        "UI",
        "API",
        "URL",
        "ID",
        "RAM",
        "NTP",
        "WS",
        "HTTP",
        "HTTPS",
        "MHz",
        "kHz",
        "Hz",
        "kWh",
        "Wh",
        "kW",
        "W",
        "dB",
        "mV",
        "V",
        "A",
        "PL",
        "PZZ",
        "RGB",
        "HS",
        "CT",
        "S1",
        "S2",
        "S3",
        "S4",
        # Explicit HA/MyHOME UI literals
        "Submit",
        "Shared",
        "Primary",
        "Secondary",
        "Start",
        "Stop",
        "Closing",
        "Opening",
        "Expose",
        "Dimension",
        "Gateway",
        "Interface",
        "Pre-Amp",
        "Pre-Gain",
        "Venetian",
        "Area",
        "Point",
        "Raw",
    }
)

# Broad exceptions flagged by PT011 when pytest.raises(...) lacks match=
PT011_BROAD_EXCEPTIONS: Final[frozenset[str]] = frozenset(
    {
        "Exception",
        "ValueError",
        "TypeError",
        "RuntimeError",
        "KeyError",
        "IndexError",
        "AttributeError",
        "OSError",
        "IOError",
    }
)


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Finding:
    """Single @frenck audit finding."""

    rule: str
    path: str
    line: int
    message: str
    severity: Severity = "error"
    commit: str | None = None

    def format_text(self) -> str:
        loc = f"{self.path}:{self.line}" if self.path and self.line > 0 else (self.path or "<repo>")
        prefix = f"[{self.commit[:10]}] " if self.commit else ""
        sev = "WARN" if self.severity == "warning" else "ERROR"
        return f"{sev} {self.rule} {prefix}{loc}: {self.message}"

    def format_github_annotation(self) -> str:
        level = "warning" if self.severity == "warning" else "error"
        parts: list[str] = []
        if self.path:
            parts.append(f"file={self.path}")
            if self.line > 0:
                parts.append(f"line={self.line}")
        parts.append(f"title={self.rule}")
        msg = self.message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        if self.commit:
            msg = f"[{self.commit[:10]}] {msg}"
        return f"::{level} {','.join(parts)}::{msg}"


@dataclass(slots=True)
class FrenckAuditResult:
    """Structured result returned by ``run_audit``."""

    tree_findings: list[Finding] = field(default_factory=list)
    baseline_regressions: list[Finding] = field(default_factory=list)
    baselined_findings: list[Finding] = field(default_factory=list)
    diff_violations: list[Finding] = field(default_factory=list)
    commit_violations: list[Finding] = field(default_factory=list)
    warnings: list[Finding] = field(default_factory=list)
    ruff_passed: bool | None = None
    ruff_output: str = ""
    exit_code: int = 0

    @property
    def counts_by_rule(self) -> dict[str, int]:
        counts: dict[str, int] = defaultdict(int)
        for item in self.tree_findings:
            if item.severity == "error":
                counts[item.rule] += 1
        return dict(sorted(counts.items()))


@dataclass(frozen=True, slots=True)
class CommitFileChange:
    """Single changed path recorded by ``git log --raw --no-renames``."""

    old_mode: str
    new_mode: str
    old_oid: str
    new_oid: str
    status: str
    path: str


@dataclass(frozen=True, slots=True)
class CommitRecord:
    """Parsed commit metadata and file change list."""

    sha: str
    parents: tuple[str, ...]
    body: str
    changes: tuple[CommitFileChange, ...]

    @property
    def subject(self) -> str:
        for line in self.body.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
        return ""


# ---------------------------------------------------------------------------
# Graceful Import of anonymize_plant_fixture Detectors
# ---------------------------------------------------------------------------


def _load_privacy_module() -> Any | None:
    """Import ``scripts/anonymize_plant_fixture.py`` cleanly from any CWD."""
    script_path = Path(__file__).resolve().parent / "anonymize_plant_fixture.py"
    if not script_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_myhome_anonymize_plant_fixture", script_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        return None
    return mod


_PRIVACY_MOD: Any | None = _load_privacy_module()


# ---------------------------------------------------------------------------
# Suppression & Source-Location Helpers
# ---------------------------------------------------------------------------

_NOQA_RE: Final = re.compile(r"#\s*noqa(?:\s*:\s*([A-Za-z0-9_,\-\s]+))?", re.IGNORECASE)


def is_noqa_suppressed(
    lines: Sequence[str],
    lineno: int,
    rule_id: str,
    extra_codes: Sequence[str] = (),
) -> bool:
    """Return True when line ``lineno`` (1-based) suppresses ``rule_id`` via ``# noqa``."""
    if lineno < 1 or lineno > len(lines):
        return False
    line = lines[lineno - 1]
    if "noqa" not in line.lower():
        return False
    match = _NOQA_RE.search(line)
    if match is None:
        return False
    codes_raw = match.group(1)
    if codes_raw is None:
        # Bare noqa directive suppresses all lint rules on this line
        return True
    codes = {c.strip().upper() for c in codes_raw.split(",") if c.strip()}
    if "FRENCK" in codes:
        return True
    target = rule_id.upper()
    if target in codes:
        return True
    # Allow base rule code (e.g. FRENCK-EXC-02) to suppress sub-rule (FRENCK-EXC-02-EXTRA)
    for code in codes:
        if target.startswith(f"{code}-"):
            return True
    for extra in extra_codes:
        if extra.upper() in codes:
            return True
    return False


def _filter_noqa(
    findings: list[Finding],
    lines: Sequence[str],
    extra_codes_by_idx: Mapping[int, Sequence[str]] | None = None,
) -> list[Finding]:
    """Drop findings suppressed by inline ``# noqa: FRENCK...`` directives."""
    kept: list[Finding] = []
    for idx, finding in enumerate(findings):
        extras = extra_codes_by_idx.get(idx, ()) if extra_codes_by_idx else ()
        if not is_noqa_suppressed(lines, finding.line, finding.rule, extras):
            kept.append(finding)
    return kept


_JSON_TOKEN_RE: Final = re.compile(
    r'"(?:\\.|[^"\\])*"|\{|\}|\[|\]|:|,|\n|[^\s{}\[\]:,"]+'
)


def index_json_lines(raw_text: str) -> dict[tuple[str, ...], int]:
    """Map JSON object key paths to their exact 1-based line numbers."""
    if not raw_text:
        return {}
    line_map: dict[tuple[str, ...], int] = {}
    line = 1
    # Stack items: ("obj", path, state, current_key) or ("arr", path, index)
    stack: list[list[Any]] = []
    for m in _JSON_TOKEN_RE.finditer(raw_text):
        tok = m.group(0)
        if tok == "\n":
            line += 1
            continue
        if tok == "{":
            if not stack:
                stack.append(["obj", (), "key", None])
            else:
                top = stack[-1]
                if top[0] == "obj" and top[2] == "val" and top[3] is not None:
                    child_path = (*top[1], top[3])
                    top[2] = "after_val"
                    stack.append(["obj", child_path, "key", None])
                elif top[0] == "arr":
                    child_path = (*top[1], str(top[2]))
                    stack.append(["obj", child_path, "key", None])
        elif tok == "}":
            if stack and stack[-1][0] == "obj":
                stack.pop()
        elif tok == "[":
            if not stack:
                stack.append(["arr", (), 0])
            else:
                top = stack[-1]
                if top[0] == "obj" and top[2] == "val" and top[3] is not None:
                    child_path = (*top[1], top[3])
                    top[2] = "after_val"
                    stack.append(["arr", child_path, 0])
                elif top[0] == "arr":
                    child_path = (*top[1], str(top[2]))
                    stack.append(["arr", child_path, 0])
        elif tok == "]":
            if stack and stack[-1][0] == "arr":
                stack.pop()
        elif tok == ":":
            if stack and stack[-1][0] == "obj":
                stack[-1][2] = "val"
        elif tok == ",":
            if stack:
                if stack[-1][0] == "obj":
                    stack[-1][2] = "key"
                    stack[-1][3] = None
                elif stack[-1][0] == "arr":
                    stack[-1][2] += 1
        elif tok.startswith('"'):
            if stack and stack[-1][0] == "obj":
                if stack[-1][2] == "key":
                    try:
                        key = json.loads(tok)
                    except json.JSONDecodeError:
                        key = tok[1:-1]
                    stack[-1][3] = key
                    line_map[(*stack[-1][1], key)] = line
                elif stack[-1][2] == "val":
                    stack[-1][2] = "after_val"
            line += tok.count("\n")
        else:
            if stack and stack[-1][0] == "obj" and stack[-1][2] == "val":
                stack[-1][2] = "after_val"
    return line_map


# ---------------------------------------------------------------------------
# Custom Line-Aware YAML Loader Supporting Home Assistant `!input`
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _YamlInputRef:
    name: str
    line: int


class _LineKey(str):
    """String subclass carrying its 1-based YAML start line."""

    line: int

    def __new__(cls, value: str, line: int) -> _LineKey:
        obj = super().__new__(cls, value)
        obj.line = line
        return obj


class _LineStr(str):
    """Scalar string carrying its 1-based YAML start/end line span and start column."""

    line: int
    end_line: int
    col: int

    def __new__(
        cls, value: str, line: int, end_line: int | None = None, col: int = 0
    ) -> _LineStr:
        obj = super().__new__(cls, value)
        obj.line = line
        obj.end_line = line if end_line is None else max(line, end_line)
        obj.col = col
        return obj


class _LineDict(dict[Any, Any]):
    """Dict carrying its 1-based YAML start line and per-key line numbers."""

    def __init__(self, line: int) -> None:
        super().__init__()
        self.line: int = line
        self.key_lines: dict[str, int] = {}


class _BlueprintSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader supporting ``!input`` tags and preserving line numbers."""


def _construct_input(loader: _BlueprintSafeLoader, node: yaml.Node) -> _YamlInputRef:
    val = loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode) else ""
    return _YamlInputRef(name=str(val), line=node.start_mark.line + 1)


def _construct_line_mapping(loader: _BlueprintSafeLoader, node: yaml.MappingNode) -> _LineDict:
    mapping = _LineDict(line=node.start_mark.line + 1)
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        value = loader.construct_object(value_node, deep=True)
        key_line = key_node.start_mark.line + 1
        key_str = str(key)
        mapping[key_str] = value
        mapping.key_lines[key_str] = key_line
    return mapping


def _construct_line_str(loader: _BlueprintSafeLoader, node: yaml.ScalarNode) -> _LineStr:
    return _LineStr(
        loader.construct_scalar(node),
        line=node.start_mark.line + 1,
        end_line=node.end_mark.line + 1,
        col=node.start_mark.column,
    )


_BlueprintSafeLoader.add_constructor("!input", _construct_input)
_BlueprintSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_line_mapping
)
_BlueprintSafeLoader.add_constructor(
    "tag:yaml.org,2002:str", _construct_line_str
)


def load_yaml_with_lines(raw_text: str) -> Any:
    """Parse YAML supporting ``!input`` tags while keeping line numbers."""
    return yaml.load(raw_text, Loader=_BlueprintSafeLoader)


# ---------------------------------------------------------------------------
# Git Engine (Per-Repo WSL git.exe Probe + Streaming Batch Cat-File)
# ---------------------------------------------------------------------------

_GIT_EXE_CACHE: dict[str, str] = {}


def resolve_git_executable(repo_root: Path) -> str:
    """Select ``git`` or ``git.exe`` per ``repo_root``.

    Under WSL Ubuntu, ``/usr/bin/git`` fails on Windows-created repos under
    ``/mnt/`` with ``unknown repository extension: relativeworktrees``, while
    Windows ``git.exe`` cannot access WSL ext4 temp paths (e.g. ``/tmp/...``).
    Probing per ``repo_root`` handles both seamlessly.
    """
    key = str(repo_root.resolve())
    cached = _GIT_EXE_CACHE.get(key)
    if cached is not None:
        return cached

    probe = subprocess.run(
        ["git", "rev-parse", "--git-dir"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode == 0:
        _GIT_EXE_CACHE[key] = "git"
        return "git"

    stderr_lower = (probe.stderr or "").lower()
    wsl_win_fallback = "unknown repository extension" in stderr_lower or (
        "not a git repository" in stderr_lower and (repo_root / ".git").is_file()
    )
    if wsl_win_fallback and shutil.which("git.exe"):
        win_probe = subprocess.run(
            ["git.exe", "rev-parse", "--git-dir"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if win_probe.returncode == 0:
            _GIT_EXE_CACHE[key] = "git.exe"
            return "git.exe"

    _GIT_EXE_CACHE[key] = "git"
    return "git"


def _run_git(
    repo_root: Path,
    args: Sequence[str],
    *,
    git_exe: str | None = None,
    binary: bool = False,
) -> subprocess.CompletedProcess[Any]:
    exe = git_exe or resolve_git_executable(repo_root)
    return subprocess.run(
        [exe, *args],
        cwd=str(repo_root),
        capture_output=True,
        text=not binary,
        check=False,
    )


def _git_rev_parse(repo_root: Path, ref: str, git_exe: str) -> str | None:
    res = _run_git(repo_root, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], git_exe=git_exe)
    if res.returncode != 0:
        return None
    out = str(res.stdout).strip()
    return out or None


def _git_is_ancestor(repo_root: Path, ancestor: str, descendant: str, git_exe: str) -> bool:
    res = _run_git(
        repo_root,
        ["merge-base", "--is-ancestor", ancestor, descendant],
        git_exe=git_exe,
    )
    return res.returncode == 0


def _resolve_auto_base_head(
    repo_root: Path, git_exe: str | None = None
) -> tuple[str, str] | None:
    """Resolve ``(base_sha, head_sha)`` for ``--commits auto`` / ``--diff auto``.

    Resolution priority:
      1. ``PRE_COMMIT_FROM_REF`` / ``PRE_COMMIT_TO_REF``
      2. ``@{upstream}..HEAD``
      3. ``merge-base(origin/master|origin/main|master|main, HEAD)..HEAD``
      4. ``HEAD~1..HEAD``
    Returns ``None`` when the range is empty (``base == head``) or cannot be resolved.
    """
    exe = git_exe or resolve_git_executable(repo_root)

    from_ref = os.environ.get("PRE_COMMIT_FROM_REF", "").strip()
    to_ref = os.environ.get("PRE_COMMIT_TO_REF", "").strip()
    if to_ref == ZERO_OID:
        # Branch deletion push (`git push --delete`): nothing to audit
        return None

    head_sha = _git_rev_parse(repo_root, to_ref, exe) if to_ref else None
    if from_ref and to_ref and from_ref != ZERO_OID:
        base_sha = _git_rev_parse(repo_root, from_ref, exe)
        if base_sha and head_sha:
            if base_sha == head_sha:
                return None
            if _git_is_ancestor(repo_root, base_sha, head_sha, exe):
                return (base_sha, head_sha)
            # Diverged force-push: fall through to merge-base against default branch

    if head_sha is None:
        head_sha = _git_rev_parse(repo_root, "HEAD", exe)
        if head_sha is None:
            return None

    if not from_ref:
        upstream_sha = _git_rev_parse(repo_root, "@{upstream}", exe)
        if upstream_sha:
            if upstream_sha == head_sha:
                return None
            if _git_is_ancestor(repo_root, upstream_sha, head_sha, exe):
                return (upstream_sha, head_sha)
            # Diverged local rebase vs @{upstream}: fall through to merge-base against default branch

    for candidate in ("refs/remotes/origin/master", "refs/remotes/origin/main", "master", "main"):
        cand_sha = _git_rev_parse(repo_root, candidate, exe)
        if cand_sha is None:
            continue
        mb_res = _run_git(repo_root, ["merge-base", cand_sha, head_sha], git_exe=exe)
        if mb_res.returncode == 0:
            mb_sha = str(mb_res.stdout).strip()
            if mb_sha and mb_sha != head_sha:
                return (mb_sha, head_sha)
            if mb_sha == head_sha:
                # On the base branch itself: fall back to HEAD~1 if present
                break

    parent_sha = _git_rev_parse(repo_root, "HEAD~1", exe)
    if parent_sha and parent_sha != head_sha:
        return (parent_sha, head_sha)
    return None


def resolve_auto_commit_range(
    repo_root: Path, git_exe: str | None = None
) -> str | None:
    """Resolve ``--commits auto`` to ``BASE..HEAD`` or ``None`` if empty."""
    pair = _resolve_auto_base_head(repo_root, git_exe=git_exe)
    if pair is None:
        return None
    return f"{pair[0]}..{pair[1]}"


def resolve_auto_diff_range(
    repo_root: Path, git_exe: str | None = None
) -> str | None:
    """Resolve ``--diff auto`` to ``BASE...HEAD`` or ``None`` if empty."""
    pair = _resolve_auto_base_head(repo_root, git_exe=git_exe)
    if pair is None:
        return None
    return f"{pair[0]}...{pair[1]}"


def _range_is_empty(repo_root: Path, rev_range: str, git_exe: str) -> bool:
    """Return True when ``BASE..HEAD`` or ``BASE...HEAD`` resolves to identical commits."""
    sep = "..." if "..." in rev_range else (".." if ".." in rev_range else "")
    if not sep:
        return False
    left, right = rev_range.split(sep, 1)
    if not left or not right:
        return False
    left_sha = _git_rev_parse(repo_root, left, git_exe)
    right_sha = _git_rev_parse(repo_root, right, git_exe)
    return left_sha is not None and right_sha is not None and left_sha == right_sha


def _extract_range_base(repo_root: Path, rev_range: str, git_exe: str) -> str | None:
    sep = "..." if "..." in rev_range else (".." if ".." in rev_range else "")
    if not sep:
        return None
    left = rev_range.split(sep, 1)[0]
    if not left:
        return None
    return _git_rev_parse(repo_root, left, git_exe)


class _GitBatchCatFile:
    """Single persistent ``git cat-file --batch`` pipe for fast blob reads."""

    def __init__(self, repo_root: Path, git_exe: str) -> None:
        self._repo_root = repo_root
        self._git_exe = git_exe
        self._proc: subprocess.Popen[bytes] | None = None
        self._cache: dict[str, bytes | None] = {}

    def __enter__(self) -> _GitBatchCatFile:
        self._proc = subprocess.Popen(
            [self._git_exe, "cat-file", "--batch"],
            cwd=str(self._repo_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._proc is not None:
            if self._proc.stdin is not None:
                try:
                    self._proc.stdin.close()
                except OSError:
                    pass
            if self._proc.stdout is not None:
                try:
                    self._proc.stdout.close()
                except OSError:
                    pass
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
            self._proc = None

    def read_blob(self, spec: str) -> bytes | None:
        """Read a git object (OID or ``<commit>:<path>``) via the persistent pipe."""
        if not spec or spec == ZERO_OID:
            return None
        if spec in self._cache:
            return self._cache[spec]
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            return None
        self._proc.stdin.write(f"{spec}\n".encode())
        self._proc.stdin.flush()
        header = self._proc.stdout.readline()
        if not header:
            self._cache[spec] = None
            return None
        parts = header.decode("utf-8", errors="replace").strip().split()
        if len(parts) < 3 or parts[-1] == "missing":
            self._cache[spec] = None
            return None
        try:
            size = int(parts[2])
        except ValueError:
            self._cache[spec] = None
            return None
        data = self._proc.stdout.read(size)
        # Consume trailing newline emitted after each object payload to keep pipe synchronized
        self._proc.stdout.read(1)
        if parts[1] != "blob":
            self._cache[spec] = None
            return None
        self._cache[spec] = data
        return data


def _is_binary_bytes(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def _stream_commits(
    repo_root: Path, commit_range: str, git_exe: str
) -> list[CommitRecord]:
    """Stream commits and raw file changes via a single ``git log -z`` invocation."""
    proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotepath=false",
            "log",
            "-z",
            "--raw",
            "--no-renames",
            "--full-index",
            "--format=%x1e%H%x00%P%x00%B%x00",
            commit_range,
        ],
        git_exe=git_exe,
        binary=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git log failed for range '{commit_range}': {err}")

    raw: bytes = proc.stdout
    commits: list[CommitRecord] = []
    for chunk in raw.split(b"\x1e"):
        if not chunk:
            continue
        first_split = chunk.split(b"\x00", 3)
        if len(first_split) < 3:
            continue
        sha = first_split[0].decode("utf-8", errors="replace").strip()
        parents_raw = first_split[1].decode("utf-8", errors="replace").strip()
        body = first_split[2].decode("utf-8", errors="replace")
        parents = tuple(p for p in parents_raw.split() if p)
        rest = first_split[3] if len(first_split) == 4 else b""
        # Strip leading separator NULs/newlines between %B%x00 and raw diff lines
        rest = rest.lstrip(b"\x00\r\n")
        changes: list[CommitFileChange] = []
        if rest:
            tokens = rest.split(b"\x00")
            i = 0
            while i + 1 < len(tokens):
                meta_bytes = tokens[i].lstrip(b"\r\n")
                if not meta_bytes:
                    i += 1
                    continue
                meta = meta_bytes.decode("utf-8", errors="replace")
                if not meta.startswith(":"):
                    i += 1
                    continue
                path = tokens[i + 1].decode("utf-8", errors="replace")
                parts = meta[1:].split()
                if len(parts) >= 5:
                    changes.append(
                        CommitFileChange(
                            old_mode=parts[0],
                            new_mode=parts[1],
                            old_oid=parts[2],
                            new_oid=parts[3],
                            status=parts[4],
                            path=path,
                        )
                    )
                i += 2
        commits.append(
            CommitRecord(
                sha=sha,
                parents=parents,
                body=body,
                changes=tuple(changes),
            )
        )
    return commits


def _inspect_merge_evil_diff(
    repo_root: Path, sha: str, num_parents: int, git_exe: str
) -> tuple[list[tuple[str, str, str]], dict[str, list[tuple[int, str]]]]:
    """Inspect a merge commit via ``git diff-tree --cc`` for evil-merge edits.

    Returns ``(touched_entries, added_lines_by_path)`` where each entry in
    ``touched_entries`` is ``(path, new_mode, new_oid)`` and each item in
    ``added_lines_by_path[path]`` is ``(lineno, line_text)``.
    """
    raw_proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotepath=false",
            "diff-tree",
            "--cc",
            "-r",
            "-z",
            "--raw",
            "--full-index",
            "--no-commit-id",
            sha,
        ],
        git_exe=git_exe,
        binary=True,
    )
    if raw_proc.returncode != 0 or not raw_proc.stdout:
        return [], {}

    touched: list[tuple[str, str, str]] = []
    tokens = raw_proc.stdout.lstrip(b"\x00\r\n").split(b"\x00")
    i = 0
    while i + 1 < len(tokens):
        meta = tokens[i].lstrip(b"\r\n").decode("utf-8", errors="replace")
        if not meta.startswith(":"):
            i += 1
            continue
        path = tokens[i + 1].decode("utf-8", errors="replace")
        # Format for n parents: '::'<m1>..<mn> <new_mode> <o1>..<on> <new_oid> <status>
        parts = meta.lstrip(":").split()
        expected = 2 * num_parents + 3
        if len(parts) >= expected:
            new_mode = parts[num_parents]
            new_oid = parts[2 * num_parents + 1]
            touched.append((path, new_mode, new_oid))
        i += 2

    if not touched:
        return [], {}

    patch_proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotepath=false",
            "-c",
            "diff.noprefix=false",
            "-c",
            "diff.mnemonicPrefix=false",
            "diff-tree",
            "--cc",
            "-p",
            "--no-ext-diff",
            "-r",
            "--no-commit-id",
            sha,
        ],
        git_exe=git_exe,
        binary=True,
    )
    added_by_path: dict[str, list[tuple[int, str]]] = defaultdict(list)
    if patch_proc.returncode != 0 or not patch_proc.stdout:
        return touched, added_by_path

    text = patch_proc.stdout.decode("utf-8", errors="replace")
    current_path: str | None = None
    cur_line = 0
    in_hunk = False
    hunk_re = re.compile(r"^@{2,}.*\+(\d+)(?:,\d+)?\s+@{2,}")
    for line in text.splitlines():
        if line.startswith("+++ b/"):
            current_path = line[6:]
            in_hunk = False
            continue
        if line.startswith("+++ /dev/null"):
            current_path = None
            in_hunk = False
            continue
        if line.startswith("diff --cc ") or line.startswith("diff --combined "):
            in_hunk = False
            continue
        m_hunk = hunk_re.match(line)
        if m_hunk is not None:
            cur_line = int(m_hunk.group(1))
            in_hunk = True
            continue
        if not in_hunk or current_path is None:
            continue
        if line.startswith("\\"):
            continue
        if len(line) < num_parents:
            continue
        prefix = line[:num_parents]
        content = line[num_parents:]
        # Lines absent from result have '-' in some column
        if "-" in prefix:
            continue
        # Pure evil-merge addition: '+' in ALL parent columns (present in neither parent)
        if "+" in prefix and all(ch == "+" for ch in prefix):
            added_by_path[current_path].append((cur_line, content))
        cur_line += 1

    return touched, added_by_path


def compute_diff_added_lines(
    repo_root: Path, diff_range: str, git_exe: str | None = None
) -> dict[str, set[int]]:
    """Compute 1-based added/modified line numbers per file across ``diff_range``."""
    exe = git_exe or resolve_git_executable(repo_root)
    if _range_is_empty(repo_root, diff_range, exe):
        return {}
    proc = _run_git(
        repo_root,
        [
            "-c",
            "core.quotepath=false",
            "-c",
            "diff.noprefix=false",
            "-c",
            "diff.mnemonicPrefix=false",
            "diff",
            "--no-ext-diff",
            "--unified=0",
            "--no-color",
            "--no-renames",
            diff_range,
        ],
        git_exe=exe,
        binary=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed for range '{diff_range}': {err}")

    text = proc.stdout.decode("utf-8", errors="replace")
    added: dict[str, set[int]] = defaultdict(set)
    current_path: str | None = None
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    for line in text.splitlines():
        if line.startswith("+++ b/"):
            current_path = line[6:]
            continue
        if line.startswith("+++ /dev/null"):
            current_path = None
            continue
        if current_path is None:
            continue
        m = hunk_re.match(line)
        if m is not None:
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count > 0:
                added[current_path].update(range(start, start + count))
    return dict(added)


def _compute_blob_added_lines(
    old_text: str | None, new_text: str
) -> list[tuple[int, str]]:
    """Return ``(1-based lineno, line_text)`` for every added/changed line."""
    new_lines = new_text.splitlines()
    if old_text is None:
        return [(idx + 1, line) for idx, line in enumerate(new_lines)]
    old_lines = old_text.splitlines()
    if old_lines == new_lines:
        return []
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    added: list[tuple[int, str]] = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            for j in range(j1, j2):
                added.append((j + 1, new_lines[j]))
    return added


# ---------------------------------------------------------------------------
# Tier A: Immutable Commit History Checks (FRENCK-CMT-01..04)
# ---------------------------------------------------------------------------


def _is_forbidden_local_path(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if not parts:
        return False
    if parts[0] in FORBIDDEN_LOCAL_TOP_DIRS:
        return True
    return parts[-1] in FORBIDDEN_LOCAL_FILENAMES


def _check_commit_added_lines_privacy_and_secrets(
    rel_path: str,
    added_lines: Sequence[tuple[int, str]],
    full_blob_text: str,
    commit_sha: str,
) -> list[Finding]:
    """Run FRENCK-CMT-01 conflict-marker and FRENCK-CMT-03 secret/PII checks."""
    out: list[Finding] = []
    if not added_lines:
        return out

    is_self_detector = rel_path in _SELF_DETECTOR_FILES

    # 1. Conflict markers on every added line (FRENCK-CMT-01)
    for lineno, line in added_lines:
        if CONFLICT_MARKER_RE.match(line):
            out.append(
                Finding(
                    rule="FRENCK-CMT-01",
                    path=rel_path,
                    line=lineno,
                    message=f"Unresolved merge conflict marker '{line[:16].strip()}' in commit history",
                    commit=commit_sha,
                )
            )

    if is_self_detector:
        return out

    # Respect privacy-check: allow-samples marker (from anonymize_plant_fixture.py)
    allow_samples_marker = (
        getattr(_PRIVACY_MOD, "ALLOW_SAMPLES", "privacy-check: allow-samples")
        if _PRIVACY_MOD is not None
        else "privacy-check: allow-samples"
    )
    has_allow_samples = allow_samples_marker in full_blob_text

    # 2. High-confidence secret/token regexes on every added line (FRENCK-CMT-03)
    if not has_allow_samples:
        for lineno, line in added_lines:
            if "noqa" in line.lower() and (
                "FRENCK-CMT-03" in line.upper() or "FRENCK" in line.upper()
            ):
                continue
            for label, pat in SECRET_TOKEN_PATTERNS:
                if pat.search(line):
                    out.append(
                        Finding(
                            rule="FRENCK-CMT-03",
                            path=rel_path,
                            line=lineno,
                            message=f"Possible {label} leaked in commit history",
                            commit=commit_sha,
                        )
                    )

    # 3. Reuse anonymize_plant_fixture.py PII/LAN/MAC/path/secret detectors
    if _PRIVACY_MOD is not None and not has_allow_samples:
        path_obj = Path(rel_path)
        if "translations" not in path_obj.parts:
            data_suffixes: tuple[str, ...] = getattr(
                _PRIVACY_MOD, "DATA_SUFFIXES", (".json", ".yaml", ".yml", ".jsonl")
            )
            is_data_file = path_obj.suffix in data_suffixes or path_obj.name.endswith(".jsonl.gz")
            added_joined = "\n".join(line for _, line in added_lines)
            if (
                path_obj.name == "firmware_oracle.json"
                and '"generator": "own-firmware-oracle"' in full_blob_text
            ):
                for qemu_frame in getattr(_PRIVACY_MOD, "_ORACLE_QEMU_WHO13_FRAMES", ()):
                    added_joined = added_joined.replace(qemu_frame, "")
            # Scan line-by-line only when file-level findings() flags something, for exact line numbers
            hits = _PRIVACY_MOD.findings(
                added_joined, data_file=is_data_file, filename=path_obj.name
            )
            if hits:
                reported_kinds: set[str] = set()
                for lineno, line in added_lines:
                    line_text = line
                    if (
                        path_obj.name == "firmware_oracle.json"
                        and '"generator": "own-firmware-oracle"' in full_blob_text
                    ):
                        for qemu_frame in getattr(_PRIVACY_MOD, "_ORACLE_QEMU_WHO13_FRAMES", ()):
                            line_text = line_text.replace(qemu_frame, "")
                    line_hits = _PRIVACY_MOD.findings(
                        line_text, data_file=is_data_file, filename=path_obj.name
                    )
                    for hit in line_hits:
                        reported_kinds.add(hit)
                        out.append(
                            Finding(
                                rule="FRENCK-CMT-03",
                                path=rel_path,
                                line=lineno,
                                message=f"Potential personal data / secret ({hit}) in commit history",
                                commit=commit_sha,
                            )
                        )
                # Catch filename-level or multi-line hits (e.g. TRACE_FILENAME_MAC)
                for hit in hits:
                    if hit not in reported_kinds:
                        out.append(
                            Finding(
                                rule="FRENCK-CMT-03",
                                path=rel_path,
                                line=added_lines[0][0],
                                message=f"Potential personal data / secret ({hit}) in commit history",
                                commit=commit_sha,
                            )
                        )

    return out


def audit_commits(
    repo_root: Path,
    commit_range: str,
    *,
    allow_merge_commits: bool = False,
    per_commit_ast: bool = False,
    git_exe: str | None = None,
) -> list[Finding]:
    """Audit every commit in ``commit_range`` (Tier A + optional Tier C)."""
    exe = git_exe or resolve_git_executable(repo_root)
    if _range_is_empty(repo_root, commit_range, exe):
        return []

    range_base = _extract_range_base(repo_root, commit_range, exe)
    commits = _stream_commits(repo_root, commit_range, exe)
    if not commits:
        return []

    findings: list[Finding] = []
    with _GitBatchCatFile(repo_root, exe) as cat_file:
        for commit in commits:
            is_merge = len(commit.parents) > 1
            subject = commit.subject

            # FRENCK-CMT-01: Commit subject hygiene
            if AUTOSQUASH_RE.match(subject):
                findings.append(
                    Finding(
                        rule="FRENCK-CMT-01",
                        path="",
                        line=0,
                        message=f"Autosquash commit subject not allowed in history: '{subject}'",
                        commit=commit.sha,
                    )
                )
            elif WIP_SUBJECT_RE.match(subject):
                findings.append(
                    Finding(
                        rule="FRENCK-CMT-01",
                        path="",
                        line=0,
                        message=f"WIP/temporary commit subject not allowed in history: '{subject}'",
                        commit=commit.sha,
                    )
                )
            elif len(subject.split()) < 2:
                findings.append(
                    Finding(
                        rule="FRENCK-CMT-01",
                        path="",
                        line=0,
                        message=f"Single-word commit subject is too terse: '{subject}'",
                        commit=commit.sha,
                    )
                )
            if subject.endswith("."):
                findings.append(
                    Finding(
                        rule="FRENCK-CMT-01",
                        path="",
                        line=0,
                        message=f"Commit subject must not end with a trailing period: '{subject}'",
                        commit=commit.sha,
                    )
                )

            # FRENCK-CMT-02: Stray non-sync merge commits
            if is_merge and not allow_merge_commits:
                is_base_sync = (
                    range_base is not None
                    and len(commit.parents) >= 2
                    and _git_is_ancestor(repo_root, commit.parents[1], range_base, exe)
                )
                if not is_base_sync:
                    findings.append(
                        Finding(
                            rule="FRENCK-CMT-02",
                            path="",
                            line=0,
                            message=(
                                "Non-sync feature merge commit found "
                                "(rebase onto base or pass --allow-merge-commits)"
                            ),
                            commit=commit.sha,
                        )
                    )

            touched_paths_all: list[str] = []
            tier_c_blobs: list[tuple[str, bytes]] = []

            if not is_merge:
                for ch in commit.changes:
                    touched_paths_all.append(ch.path)
                    # FRENCK-CMT-02: Forbidden local-only paths (even if deleted!)
                    if _is_forbidden_local_path(ch.path):
                        findings.append(
                            Finding(
                                rule="FRENCK-CMT-02",
                                path=ch.path,
                                line=0,
                                message=f"Local-only excluded path touched in commit history: '{ch.path}'",
                                commit=commit.sha,
                            )
                        )
                    # Skip deleted OIDs and submodules (160000)
                    if ch.status == "D" or ch.new_oid == ZERO_OID or ch.new_mode == "160000":
                        continue
                    new_bytes = cat_file.read_blob(ch.new_oid)
                    if new_bytes is None or _is_binary_bytes(new_bytes):
                        continue
                    new_text = new_bytes.decode("utf-8", errors="replace")
                    old_text: str | None = None
                    if ch.old_oid != ZERO_OID and ch.old_mode != "160000":
                        old_bytes = cat_file.read_blob(ch.old_oid)
                        if old_bytes is not None and not _is_binary_bytes(old_bytes):
                            old_text = old_bytes.decode("utf-8", errors="replace")
                    added_lines = _compute_blob_added_lines(old_text, new_text)
                    findings.extend(
                        _check_commit_added_lines_privacy_and_secrets(
                            ch.path, added_lines, new_text, commit.sha
                        )
                    )
                    if per_commit_ast:
                        tier_c_blobs.append((ch.path, new_bytes))
            else:
                # Merge commit: inspect evil-merge conflict edits via git diff-tree --cc
                evil_touched, evil_added = _inspect_merge_evil_diff(
                    repo_root, commit.sha, len(commit.parents), exe
                )
                for path, new_mode, new_oid in evil_touched:
                    touched_paths_all.append(path)
                    if _is_forbidden_local_path(path):
                        findings.append(
                            Finding(
                                rule="FRENCK-CMT-02",
                                path=path,
                                line=0,
                                message=f"Local-only excluded path touched in merge commit: '{path}'",
                                commit=commit.sha,
                            )
                        )
                    if new_oid == ZERO_OID or new_mode == "160000":
                        continue
                    new_bytes = cat_file.read_blob(new_oid)
                    if new_bytes is None or _is_binary_bytes(new_bytes):
                        continue
                    new_text = new_bytes.decode("utf-8", errors="replace")
                    added_lines = evil_added.get(path, [])
                    if added_lines:
                        findings.extend(
                            _check_commit_added_lines_privacy_and_secrets(
                                path, added_lines, new_text, commit.sha
                            )
                        )
                    if per_commit_ast:
                        tier_c_blobs.append((path, new_bytes))

            # FRENCK-CMT-04 (advisory warning only): Dependabot-style bump touching custom_components/
            if DEPENDABOT_BUMP_RE.match(subject) and any(
                p.startswith("custom_components/") for p in touched_paths_all
            ):
                findings.append(
                    Finding(
                        rule="FRENCK-CMT-04",
                        path="",
                        line=0,
                        message=(
                            f"Dependency bump commit '{subject}' modifies custom_components/; "
                            "verify compatibility changes are intentional"
                        ),
                        severity="warning",
                        commit=commit.sha,
                    )
                )

            # Tier C: Opt-in per-commit AST, parity & rule verification
            if per_commit_ast and tier_c_blobs:
                findings.extend(
                    _audit_commit_snapshot_blobs(commit.sha, tier_c_blobs, cat_file)
                )

    return findings


def _audit_commit_snapshot_blobs(
    commit_sha: str,
    blobs: Sequence[tuple[str, bytes]],
    cat_file: _GitBatchCatFile,
) -> list[Finding]:
    """Tier C snapshot audit for every blob touched by ``commit_sha``."""
    out: list[Finding] = []
    strings_raw = cat_file.read_blob(f"{commit_sha}:{COMPONENT_REL}/strings.json")
    en_raw = cat_file.read_blob(f"{commit_sha}:{COMPONENT_REL}/translations/en.json")
    icons_raw = cat_file.read_blob(f"{commit_sha}:{COMPONENT_REL}/icons.json")
    services_raw = cat_file.read_blob(f"{commit_sha}:{COMPONENT_REL}/services.yaml")

    strings_data: dict[str, Any] | None = None
    if strings_raw is not None:
        try:
            strings_data = json.loads(strings_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            strings_data = None

    icons_data: dict[str, Any] | None = None
    if icons_raw is not None:
        try:
            icons_data = json.loads(icons_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            icons_data = None

    services_data: dict[str, Any] | None = None
    if services_raw is not None:
        try:
            loaded_svc = load_yaml_with_lines(services_raw.decode("utf-8"))
            if isinstance(loaded_svc, dict):
                services_data = loaded_svc
        except (UnicodeDecodeError, yaml.YAMLError):
            services_data = None

    touched_paths = {p for p, _ in blobs}

    # strings.json == translations/en.json parity check when either was touched
    strings_path = f"{COMPONENT_REL}/strings.json"
    en_path = f"{COMPONENT_REL}/translations/en.json"
    if strings_path in touched_paths or en_path in touched_paths:
        if strings_raw is not None and en_raw is not None:
            try:
                s_obj = json.loads(strings_raw.decode("utf-8"))
                e_obj = json.loads(en_raw.decode("utf-8"))
                if s_obj != e_obj:
                    out.append(
                        Finding(
                            rule="FRENCK-TRN-01",
                            path=en_path,
                            line=1,
                            message="strings.json and translations/en.json are out of sync at this commit",
                            commit=commit_sha,
                        )
                    )
            except (UnicodeDecodeError, json.JSONDecodeError) as err:
                out.append(
                    Finding(
                        rule="FRENCK-TRN-01",
                        path=strings_path,
                        line=1,
                        message=f"Invalid JSON in translation files at this commit: {err}",
                        commit=commit_sha,
                    )
                )

    for rel_path, blob_bytes in blobs:
        text = blob_bytes.decode("utf-8", errors="replace")
        blob_findings: list[Finding] = []
        if rel_path.endswith(".py"):
            try:
                ast.parse(text, filename=rel_path)
            except SyntaxError as err:
                out.append(
                    Finding(
                        rule="FRENCK-STY-04",
                        path=rel_path,
                        line=err.lineno or 1,
                        message=f"Python SyntaxError at commit snapshot: {err.msg}",
                        commit=commit_sha,
                    )
                )
                continue
            blob_findings = audit_python_source(
                rel_path,
                text,
                strings_data=strings_data,
                icons_data=icons_data,
                services_data=services_data,
            )
        elif rel_path == strings_path:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as err:
                out.append(
                    Finding(
                        rule="FRENCK-TRN-01",
                        path=rel_path,
                        line=err.lineno,
                        message=f"Invalid JSON in strings.json: {err.msg}",
                        commit=commit_sha,
                    )
                )
                continue
            if isinstance(parsed, dict):
                blob_findings = audit_strings_json(rel_path, parsed, raw_text=text)
        elif rel_path == f"{COMPONENT_REL}/services.yaml":
            try:
                parsed_svc = load_yaml_with_lines(text)
            except yaml.YAMLError as err:
                out.append(
                    Finding(
                        rule="FRENCK-SVC-01",
                        path=rel_path,
                        line=1,
                        message=f"Invalid YAML in services.yaml: {err}",
                        commit=commit_sha,
                    )
                )
                continue
            if isinstance(parsed_svc, dict) and isinstance(strings_data, dict):
                blob_findings = audit_services_yaml(
                    rel_path, parsed_svc, strings_data, raw_text=text
                )
        elif rel_path.startswith(f"{BLUEPRINTS_REL}/") and rel_path.endswith((".yaml", ".yml")):
            blob_findings = audit_blueprint_yaml(rel_path, text)
        elif rel_path.startswith(f"{FRONTEND_REL}/") and rel_path.endswith(".js"):
            blob_findings = audit_js_source(rel_path, text)

        for bf in blob_findings:
            out.append(
                Finding(
                    rule=bf.rule,
                    path=bf.path,
                    line=bf.line,
                    message=bf.message,
                    severity=bf.severity,
                    commit=commit_sha,
                )
            )
    return out


# ---------------------------------------------------------------------------
# AST Helper Utilities
# ---------------------------------------------------------------------------


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _call_name(node: ast.Call) -> str:
    return _dotted_name(node.func)


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
    return ""


def _keyword_arg(call: ast.Call, name: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _is_not_none_narrowing(expr: ast.expr) -> bool:
    """Return True for pure ``assert <name/attr> is not None`` mypy narrowing."""
    if isinstance(expr, ast.Compare):
        if (
            isinstance(expr.left, (ast.Name, ast.Attribute))
            and len(expr.ops) == 1
            and isinstance(expr.ops[0], ast.IsNot)
            and len(expr.comparators) == 1
            and isinstance(expr.comparators[0], ast.Constant)
            and expr.comparators[0].value is None
        ):
            return True
        return False
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        return bool(expr.values) and all(_is_not_none_narrowing(v) for v in expr.values)
    return False


def _extract_string_constants(
    expr: ast.expr, module_consts: Mapping[str, str]
) -> list[str]:
    """Resolve static string literal(s) from Constant, Name, or IfExp."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value]
    if isinstance(expr, ast.Name) and expr.id in module_consts:
        return [module_consts[expr.id]]
    if isinstance(expr, ast.IfExp):
        return [
            *_extract_string_constants(expr.body, module_consts),
            *_extract_string_constants(expr.orelse, module_consts),
        ]
    return []


def _extract_placeholders_from_message(message: str) -> set[str]:
    """Return all ``{field}`` placeholder names from a Python format string."""
    slots: set[str] = set()
    try:
        for _lit, field_name, _spec, _conv in string.Formatter().parse(message):
            if field_name:
                root = field_name.split(".", 1)[0].split("[", 1)[0]
                if root:
                    slots.add(root)
    except ValueError:
        for m in re.finditer(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", message):
            slots.add(m.group(1))
    return slots


def _collect_module_str_constants(tree: ast.Module) -> dict[str, str]:
    consts: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if (
                isinstance(target, ast.Name)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                consts[target.id] = stmt.value.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            consts[stmt.target.id] = stmt.value.value
    return consts


def _dict_literal_keys(node: ast.expr) -> set[str] | None:
    """Return static string key set for a dict literal, or None if dynamic."""
    if not isinstance(node, ast.Dict):
        return None
    keys: set[str] = set()
    for k in node.keys:
        if isinstance(k, ast.Constant) and isinstance(k.value, str):
            keys.add(k.value)
        else:
            return None
    return keys


def _expr_mentions_name(node: ast.AST | None, target: str) -> bool:
    """Fast AST check whether ``node`` references identifier or attribute ``target``."""
    if node is None:
        return False
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id == target:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr == target:
            return True
    return False


def _is_path_receiver(node: ast.expr) -> bool:
    """Return True if ``node`` looks like a ``pathlib.Path`` receiver without ``ast.unparse``."""
    if isinstance(node, ast.Call):
        return _call_name(node).rsplit(".", 1)[-1] == "Path"
    if isinstance(node, ast.Name):
        low = node.id.lower()
        return low.endswith(("_path", "path", "_file", "file", "_dir", "dir"))
    if isinstance(node, ast.Attribute):
        low = node.attr.lower()
        return low.endswith(("_path", "path", "_file", "file", "_dir", "dir"))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _is_path_receiver(node.left)
    return False


def _collect_helper_param_dict_keys(tree: ast.Module) -> dict[tuple[str, str], list[set[str]]]:
    """For module-level private helpers ``_fn(placeholders)``, collect caller dict keys in a single pass."""
    func_params: dict[str, list[str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func_params[stmt.name] = [a.arg for a in stmt.args.args]
    if not func_params:
        return {}

    result: dict[tuple[str, str], list[set[str]]] = defaultdict(list)

    def _visit(node: ast.AST, local_dicts: dict[str, set[str]]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Start a fresh dict scope for each function body
            new_locals: dict[str, set[str]] = {}
            for child in ast.iter_child_nodes(node):
                _visit(child, new_locals)
            return
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            keys = _dict_literal_keys(node.value)
            if keys is not None:
                local_dicts[node.targets[0].id] = keys
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            keys = _dict_literal_keys(node.value)
            if keys is not None:
                local_dicts[node.target.id] = keys
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            callee = node.func.id
            if callee in func_params:
                params = func_params[callee]
                for idx, arg in enumerate(node.args):
                    if idx >= len(params):
                        break
                    keys = _dict_literal_keys(arg)
                    if keys is None and isinstance(arg, ast.Name):
                        keys = local_dicts.get(arg.id)
                    if keys is not None:
                        result[(callee, params[idx])].append(keys)
                for kw in node.keywords:
                    if kw.arg is None:
                        continue
                    keys = _dict_literal_keys(kw.value)
                    if keys is None and isinstance(kw.value, ast.Name):
                        keys = local_dicts.get(kw.value.id)
                    if keys is not None:
                        result[(callee, kw.arg)].append(keys)
        for child in ast.iter_child_nodes(node):
            _visit(child, local_dicts)

    for stmt in tree.body:
        _visit(stmt, {})
    return result


# ---------------------------------------------------------------------------
# Repo-Wide Class MRO & Constant Index (for FRENCK-ENT-01, CFG-06, TRN-01)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RepoCodeIndex:
    """Lightweight cross-file index of class bases, entity flags, step methods & constants."""

    class_bases: dict[str, tuple[str, ...]] = field(default_factory=dict)
    class_has_entity_name: dict[str, bool] = field(default_factory=dict)
    class_step_methods: dict[str, set[str]] = field(default_factory=dict)
    const_strings: dict[str, str] = field(default_factory=dict)

    def is_entity_subclass(self, cls_name: str, seen: set[str] | None = None) -> bool:
        if cls_name in HA_ENTITY_BASES or cls_name == "MyHOMEEntity":
            return True
        if seen is None:
            seen = set()
        if cls_name in seen:
            return False
        seen.add(cls_name)
        for base in self.class_bases.get(cls_name, ()):
            if base in HA_ENTITY_BASES or base == "MyHOMEEntity":
                return True
            if self.is_entity_subclass(base, seen):
                return True
        return False

    def inherits_has_entity_name_true(self, cls_name: str, seen: set[str] | None = None) -> bool:
        if cls_name in self.class_has_entity_name:
            return self.class_has_entity_name[cls_name]
        if cls_name == "MyHOMEEntity":
            return True
        if seen is None:
            seen = set()
        if cls_name in seen:
            return False
        seen.add(cls_name)
        for base in self.class_bases.get(cls_name, ()):
            if self.inherits_has_entity_name_true(base, seen):
                return True
        return False

    def all_step_methods(self, cls_name: str, seen: set[str] | None = None) -> set[str]:
        if seen is None:
            seen = set()
        if cls_name in seen:
            return set()
        seen.add(cls_name)
        steps = set(self.class_step_methods.get(cls_name, ()))
        for base in self.class_bases.get(cls_name, ()):
            steps.update(self.all_step_methods(base, seen))
        return steps


def _index_module_into(tree: ast.Module, idx: RepoCodeIndex) -> None:
    idx.const_strings.update(_collect_module_str_constants(tree))
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = tuple(_base_name(b) for b in node.bases if _base_name(b))
        idx.class_bases[node.name] = bases
        steps: set[str] = set()
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if item.name.startswith("async_step_"):
                    steps.add(item.name.removeprefix("async_step_"))
            elif isinstance(item, ast.Assign):
                for tgt in item.targets:
                    if (
                        isinstance(tgt, ast.Name)
                        and tgt.id == "_attr_has_entity_name"
                        and isinstance(item.value, ast.Constant)
                        and isinstance(item.value.value, bool)
                    ):
                        idx.class_has_entity_name[node.name] = item.value.value
            elif (
                isinstance(item, ast.AnnAssign)
                and isinstance(item.target, ast.Name)
                and item.target.id == "_attr_has_entity_name"
                and isinstance(item.value, ast.Constant)
                and isinstance(item.value.value, bool)
            ):
                idx.class_has_entity_name[node.name] = item.value.value
        if steps:
            idx.class_step_methods[node.name] = steps


def build_repo_code_index(comp_dir: Path) -> RepoCodeIndex:
    """Index all Python modules under ``custom_components/myhome``."""
    idx = RepoCodeIndex()
    if not comp_dir.is_dir():
        return idx
    for py_file in sorted(comp_dir.rglob("*.py")):
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        _index_module_into(tree, idx)
    return idx


# ---------------------------------------------------------------------------
# Tier B: Python Rules (Component & Tests)
# ---------------------------------------------------------------------------


def _audit_entity_rules(
    rel_path: str,
    source: str,
    tree: ast.Module,
    all_nodes: Sequence[ast.AST],
    code_index: RepoCodeIndex,
    strings_data: Mapping[str, Any] | None,
    icons_data: Mapping[str, Any] | None,
    findings: list[Finding],
) -> None:
    """Run FRENCK-ENT-01, 02, 03, 04, 06, 08, 09 on a component Python AST."""
    module_stem = Path(rel_path).stem
    st_entities = (
        strings_data.get("entity", {}) if isinstance(strings_data, Mapping) else {}
    )
    ic_entities = (
        icons_data.get("entity", {}) if isinstance(icons_data, Mapping) else {}
    )

    # FRENCK-ENT-06: Greek mu check (micro sign U+00B5 forbidden)
    if "\u00b5" in source:
        for node in all_nodes:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if "\u00b5" in node.value:
                    findings.append(
                        Finding(
                            rule="FRENCK-ENT-06",
                            path=rel_path,
                            line=node.lineno,
                            message="Use Greek small letter mu (U+03BC 'μ') instead of micro sign (U+00B5 'µ')",
                        )
                    )

    # FRENCK-ENT-04: mutable list of *EntityDescription instances at module level
    for stmt in tree.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            val = stmt.value
            if isinstance(val, ast.List) and val.elts and all(
                isinstance(el, ast.Call) and _call_name(el).endswith("EntityDescription")
                for el in val.elts
            ):
                findings.append(
                    Finding(
                        rule="FRENCK-ENT-04",
                        path=rel_path,
                        line=stmt.lineno,
                        message="EntityDescription collections should be immutable tuples, not lists",
                    )
                )

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = tuple(_base_name(b) for b in node.bases if _base_name(b))

        # FRENCK-ENT-04: *EntityDescription classes must be @dataclass(frozen=True, kw_only=True)
        if node.name.endswith("EntityDescription") or any(
            b.endswith("EntityDescription") for b in bases
        ):
            has_frozen_kw = False
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and _dotted_name(dec.func).endswith("dataclass"):
                    frozen_arg = _keyword_arg(dec, "frozen")
                    kw_only_arg = _keyword_arg(dec, "kw_only")
                    if (
                        isinstance(frozen_arg, ast.Constant)
                        and frozen_arg.value is True
                        and isinstance(kw_only_arg, ast.Constant)
                        and kw_only_arg.value is True
                    ):
                        has_frozen_kw = True
            if not has_frozen_kw:
                findings.append(
                    Finding(
                        rule="FRENCK-ENT-04",
                        path=rel_path,
                        line=node.lineno,
                        message=f"{node.name} must be decorated with @dataclass(frozen=True, kw_only=True)",
                    )
                )

        is_entity = code_index.is_entity_subclass(node.name)
        is_abstract_or_mixin = (
            node.name.endswith("Mixin")
            or node.name.startswith("_")
            or "ABC" in bases
            or "Protocol" in bases
        )
        if not is_entity:
            continue

        # FRENCK-ENT-01: Concrete Entity subclasses must have _attr_has_entity_name = True
        if not is_abstract_or_mixin:
            explicit = code_index.class_has_entity_name.get(node.name)
            if explicit is False:
                findings.append(
                    Finding(
                        rule="FRENCK-ENT-01",
                        path=rel_path,
                        line=node.lineno,
                        message=f"Entity {node.name} must not set _attr_has_entity_name = False",
                    )
                )
            elif not code_index.inherits_has_entity_name_true(node.name):
                findings.append(
                    Finding(
                        rule="FRENCK-ENT-01",
                        path=rel_path,
                        line=node.lineno,
                        message=f"Concrete entity {node.name} must inherit or set _attr_has_entity_name = True",
                    )
                )

        # Collect class-level device_class & translation_key for FRENCK-ENT-03
        detected_dc_member: str | None = None
        detected_tkey: tuple[str, int] | None = None

        for item in node.body:
            # Check class-level attribute assignments
            if isinstance(item, (ast.Assign, ast.AnnAssign)):
                targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                val = item.value
                for tgt in targets:
                    if not isinstance(tgt, ast.Name) or val is None:
                        continue
                    attr_name = tgt.id
                    if attr_name == "_attr_name" and (
                        (isinstance(val, ast.Constant) and isinstance(val.value, str) and val.value != "")
                        or isinstance(val, ast.JoinedStr)
                    ):
                        findings.append(
                            Finding(
                                rule="FRENCK-ENT-02",
                                path=rel_path,
                                line=item.lineno,
                                message=f"Entity {node.name} must not hardcode English _attr_name literal; use translation_key",
                            )
                        )
                    if attr_name == "_attr_icon" and (
                        (isinstance(val, ast.Constant) and isinstance(val.value, str) and val.value.startswith("mdi:"))
                        or (isinstance(val, ast.JoinedStr) and any(
                            isinstance(v, ast.Constant) and isinstance(v.value, str) and "mdi:" in v.value
                            for v in val.values
                        ))
                    ):
                        findings.append(
                            Finding(
                                rule="FRENCK-ENT-08",
                                path=rel_path,
                                line=item.lineno,
                                message=f"Entity {node.name} must not hardcode '{val.value if isinstance(val, ast.Constant) else 'mdi:...'}' in _attr_icon; use icons.json",
                            )
                        )
                    if (
                        attr_name in ENUM_ONLY_ENTITY_ATTRS
                        and isinstance(val, ast.Constant)
                        and isinstance(val.value, str)
                    ):
                        findings.append(
                            Finding(
                                rule="FRENCK-ENT-06",
                                path=rel_path,
                                line=item.lineno,
                                message=f"Use Home Assistant enum/UnitOf* constant instead of raw string {val.value!r} for {attr_name}",
                            )
                        )
                    if attr_name == "_attr_device_class" and isinstance(val, ast.Attribute):
                        detected_dc_member = val.attr.lower()
                    if (
                        attr_name == "_attr_translation_key"
                        and isinstance(val, ast.Constant)
                        and isinstance(val.value, str)
                    ):
                        detected_tkey = (val.value, item.lineno)

            # Inspect methods on Entity class
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_prop = any(
                    (isinstance(d, ast.Name) and d.id == "property")
                    or (isinstance(d, ast.Attribute) and d.attr == "property")
                    for d in item.decorator_list
                )
                # FRENCK-ENT-08: forbid @property def icon(self)
                if is_prop and item.name == "icon":
                    findings.append(
                        Finding(
                            rule="FRENCK-ENT-08",
                            path=rel_path,
                            line=item.lineno,
                            message=f"Entity {node.name} defines @property def icon; move icons to icons.json",
                        )
                    )
                # FRENCK-ENT-09: trivial pass-through @property def <prop> -> return self._attr_<prop>
                elif is_prop and item.name in HA_BASE_ENTITY_ATTR_PROPS:
                    stmts = item.body
                    if (
                        stmts
                        and isinstance(stmts[0], ast.Expr)
                        and isinstance(stmts[0].value, ast.Constant)
                        and isinstance(stmts[0].value.value, str)
                    ):
                        stmts = stmts[1:]
                    if (
                        len(stmts) == 1
                        and isinstance(stmts[0], ast.Return)
                        and isinstance(stmts[0].value, ast.Attribute)
                        and isinstance(stmts[0].value.value, ast.Name)
                        and stmts[0].value.value.id == "self"
                        and stmts[0].value.attr == f"_attr_{item.name}"
                    ):
                        findings.append(
                            Finding(
                                rule="FRENCK-ENT-09",
                                path=rel_path,
                                line=item.lineno,
                                message=(
                                    f"Redundant @property def {item.name} returning self._attr_{item.name}; "
                                    "Home Assistant base entity already exposes this attribute"
                                ),
                            )
                        )

                # Inspect statements inside entity methods
                for sub in ast.walk(item):
                    if isinstance(sub, (ast.Assign, ast.AnnAssign)):
                        sub_targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                        sub_val = sub.value
                        if sub_val is None:
                            continue
                        for tgt in sub_targets:
                            if (
                                not isinstance(tgt, ast.Attribute)
                                or not isinstance(tgt.value, ast.Name)
                                or tgt.value.id != "self"
                            ):
                                continue
                            if tgt.attr == "_attr_name" and (
                                (isinstance(sub_val, ast.Constant) and isinstance(sub_val.value, str) and sub_val.value != "")
                                or isinstance(sub_val, ast.JoinedStr)
                            ):
                                findings.append(
                                    Finding(
                                        rule="FRENCK-ENT-02",
                                        path=rel_path,
                                        line=sub.lineno,
                                        message=f"Entity {node.name} must not hardcode English _attr_name literal; use translation_key",
                                    )
                                )
                            if tgt.attr == "_attr_icon" and (
                                (isinstance(sub_val, ast.Constant) and isinstance(sub_val.value, str) and sub_val.value.startswith("mdi:"))
                                or (isinstance(sub_val, ast.JoinedStr) and any(
                                    isinstance(v, ast.Constant) and isinstance(v.value, str) and "mdi:" in v.value
                                    for v in sub_val.values
                                ))
                            ):
                                findings.append(
                                    Finding(
                                        rule="FRENCK-ENT-08",
                                        path=rel_path,
                                        line=sub.lineno,
                                        message=f"Entity {node.name} must not hardcode 'mdi:...' literal in self._attr_icon; use icons.json",
                                    )
                                )
                            if (
                                tgt.attr in ENUM_ONLY_ENTITY_ATTRS
                                and isinstance(sub_val, ast.Constant)
                                and isinstance(sub_val.value, str)
                            ):
                                findings.append(
                                    Finding(
                                        rule="FRENCK-ENT-06",
                                        path=rel_path,
                                        line=sub.lineno,
                                        message=f"Use Home Assistant enum/UnitOf* constant instead of raw string {sub_val.value!r} for self.{tgt.attr}",
                                    )
                                )
                            if tgt.attr == "_attr_device_class" and isinstance(sub_val, ast.Attribute):
                                detected_dc_member = sub_val.attr.lower()
                            if (
                                tgt.attr == "_attr_translation_key"
                                and isinstance(sub_val, ast.Constant)
                                and isinstance(sub_val.value, str)
                            ):
                                detected_tkey = (sub_val.value, sub.lineno)
                    elif isinstance(sub, ast.Call) and item.name == "__init__":
                        # Capture super().__init__(..., translation_key="...")
                        if (
                            isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "__init__"
                            and isinstance(sub.func.value, ast.Call)
                            and isinstance(sub.func.value.func, ast.Name)
                            and sub.func.value.func.id == "super"
                        ):
                            tk_expr = _keyword_arg(sub, "translation_key")
                            if isinstance(tk_expr, ast.Constant) and isinstance(tk_expr.value, str):
                                detected_tkey = (tk_expr.value, sub.lineno)

        # FRENCK-ENT-03: translation_key repeating default device_class name
        # Exempt icon-only keys present in icons.json['entity'][platform] (required by verify_ha_standards.py:2952)
        if detected_dc_member and detected_tkey is not None:
            tkey, tline = detected_tkey
            plat_icons = ic_entities.get(module_stem, {}) if isinstance(ic_entities, Mapping) else {}
            is_icon_bound = isinstance(plat_icons, Mapping) and tkey in plat_icons
            if not is_icon_bound:
                dc_display = detected_dc_member.replace("_", " ")
                plat_strings = st_entities.get(module_stem, {}) if isinstance(st_entities, Mapping) else {}
                st_entry = plat_strings.get(tkey) if isinstance(plat_strings, Mapping) else None
                st_name = (
                    st_entry.get("name", "").strip().lower()
                    if isinstance(st_entry, Mapping) and isinstance(st_entry.get("name"), str)
                    else ""
                )
                if tkey.lower() == detected_dc_member or (st_name and st_name == dc_display):
                    findings.append(
                        Finding(
                            rule="FRENCK-ENT-03",
                            path=rel_path,
                            line=tline,
                            message=(
                                f"Entity {node.name} sets translation_key='{tkey}' repeating "
                                f"default device_class '{detected_dc_member}' name"
                            ),
                        )
                    )


def _audit_config_and_lifecycle_rules(
    rel_path: str,
    source: str,
    tree: ast.Module,
    all_nodes: Sequence[ast.AST],
    code_index: RepoCodeIndex,
    strings_data: Mapping[str, Any] | None,
    findings: list[Finding],
) -> None:
    """Run FRENCK-CFG-01, 03, 05, 06, 07, 08, 09 and flow/repair FRENCK-TRN-01."""
    filename = Path(rel_path).name
    is_flow_file = filename.startswith("config_flow") or filename == "repairs.py"
    is_repairs = filename == "repairs.py"

    # FRENCK-CFG-01: bare `ConfigEntry` in annotations (W7460)
    if "ConfigEntry" in source:
        def _collect_bare_config_entry(ann: ast.AST | None) -> None:
            if ann is None:
                return
            if isinstance(ann, ast.Subscript):
                if isinstance(ann.value, ast.Name) and ann.value.id == "ConfigEntry":
                    # Subscripted ConfigEntry[T] is typed; only inspect slice
                    _collect_bare_config_entry(ann.slice)
                    return
            elif isinstance(ann, ast.Name) and ann.id == "ConfigEntry":
                findings.append(
                    Finding(
                        rule="FRENCK-CFG-01",
                        path=rel_path,
                        line=ann.lineno,
                        message="Use typed MyHOMEConfigEntry instead of bare ConfigEntry annotation",
                    )
                )
                return
            for child in ast.iter_child_nodes(ann):
                _collect_bare_config_entry(child)

        for node in all_nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    _collect_bare_config_entry(arg.annotation)
                if node.args.vararg:
                    _collect_bare_config_entry(node.args.vararg.annotation)
                if node.args.kwarg:
                    _collect_bare_config_entry(node.args.kwarg.annotation)
                _collect_bare_config_entry(node.returns)
            elif isinstance(node, ast.AnnAssign):
                _collect_bare_config_entry(node.annotation)

    # FRENCK-CFG-01: raw string-keyed hass.data[DOMAIN]["..."] / hass.data.setdefault(DOMAIN, {})
    if "hass.data" in source:
        for node in all_nodes:
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Subscript)
                and _dotted_name(node.value.value) in {"hass.data", "self.hass.data"}
                and isinstance(node.value.slice, ast.Name)
                and node.value.slice.id == "DOMAIN"
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                findings.append(
                    Finding(
                        rule="FRENCK-CFG-01",
                        path=rel_path,
                        line=node.lineno,
                        message=(
                            f"Avoid raw string-keyed hass.data[DOMAIN][{node.slice.value!r}]; "
                            "prefer entry.runtime_data or HassKey[T]"
                        ),
                    )
                )
            elif (
                isinstance(node, ast.Call)
                and _call_name(node) in {"hass.data.setdefault", "self.hass.data.setdefault"}
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "DOMAIN"
            ):
                findings.append(
                    Finding(
                        rule="FRENCK-CFG-01",
                        path=rel_path,
                        line=node.lineno,
                        message=(
                            "Avoid raw hass.data.setdefault(DOMAIN, {}); "
                            "prefer entry.runtime_data or HassKey[T]"
                        ),
                    )
                )

    # FRENCK-CFG-03: forbid .async_reload(...) in repairs.py
    if is_repairs and "async_reload" in source:
        for node in all_nodes:
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "async_reload"
            ):
                findings.append(
                    Finding(
                        rule="FRENCK-CFG-03",
                        path=rel_path,
                        line=node.lineno,
                        message="Avoid .async_reload() inside repairs.py; use async_schedule_reload()",
                    )
                )

    # FRENCK-CFG-08: Literal string keys in description_placeholders / translation_placeholders (C7459)
    # and no IP/host flowing into async_set_unique_id (W7406)
    _HOST_IDENTIFIERS = frozenset(
        {"host", "ip", "ip_address", "address", "CONF_HOST", "CONF_IP_ADDRESS", "CONF_ADDRESS"}
    )
    if "placeholders" in source or "async_set_unique_id" in source:
        for node in all_nodes:
            if not isinstance(node, ast.Call):
                continue
            cname = _call_name(node)
            for kw_name in ("description_placeholders", "translation_placeholders"):
                kw_val = _keyword_arg(node, kw_name)
                if isinstance(kw_val, ast.Dict):
                    for k in kw_val.keys:
                        if k is not None and not (
                            isinstance(k, ast.Constant) and isinstance(k.value, str)
                        ):
                            findings.append(
                                Finding(
                                    rule="FRENCK-CFG-08",
                                    path=rel_path,
                                    line=k.lineno,
                                    message=(
                                        f"{kw_name} keys must be string literals, "
                                        f"not constant/expression '{_dotted_name(k) or type(k).__name__}'"
                                    ),
                                )
                            )
            if cname.endswith("async_set_unique_id") and node.args:
                uid_arg = node.args[0]
                bad_host_ref = False
                for sub in ast.walk(uid_arg):
                    if isinstance(sub, ast.Name) and sub.id in _HOST_IDENTIFIERS:
                        bad_host_ref = True
                        break
                    if isinstance(sub, ast.Attribute) and sub.attr in {"host", "ip", "ip_address"}:
                        bad_host_ref = True
                        break
                    if (
                        isinstance(sub, ast.Subscript)
                        and isinstance(sub.slice, ast.Constant)
                        and isinstance(sub.slice.value, str)
                        and sub.slice.value in {"host", "ip", "ip_address", "address"}
                    ):
                        bad_host_ref = True
                        break
                if bad_host_ref:
                    findings.append(
                        Finding(
                            rule="FRENCK-CFG-08",
                            path=rel_path,
                            line=node.lineno,
                            message="Do not use host/IP address as unique_id in async_set_unique_id; use MAC/serial",
                        )
                    )

    # FRENCK-CFG-09: dev_reg.async_remove_device ownership reference check
    # (EVENT_ENTITY_REGISTRY_UPDATED read-only listeners are NOT flagged!)
    if "async_remove_device" in source:
        _OWNERSHIP_TOKENS = frozenset(
            {
                "config_entry",
                "config_entries",
                "config_entry_id",
                "entry_id",
                "entry",
                "DOMAIN",
                "async_entries_for_config_entry",
                "_device_for_identifier",
                "async_get_device",
            }
        )
        for func in all_nodes:
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            remove_calls: list[ast.Call] = []
            has_ownership = False
            for arg in (*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs):
                if arg.arg in _OWNERSHIP_TOKENS:
                    has_ownership = True
            for sub in ast.walk(func):
                if isinstance(sub, ast.Call):
                    if isinstance(sub.func, ast.Attribute) and sub.func.attr == "async_remove_device":
                        remove_calls.append(sub)
                    elif (
                        isinstance(sub.func, ast.Name)
                        and sub.func.id == "getattr"
                        and len(sub.args) >= 2
                        and isinstance(sub.args[1], ast.Constant)
                        and sub.args[1].value in _OWNERSHIP_TOKENS
                    ):
                        has_ownership = True
                elif isinstance(sub, ast.Name) and sub.id in _OWNERSHIP_TOKENS:
                    has_ownership = True
                elif isinstance(sub, ast.Attribute) and sub.attr in _OWNERSHIP_TOKENS:
                    has_ownership = True
            if remove_calls and not has_ownership:
                for call in remove_calls:
                    findings.append(
                        Finding(
                            rule="FRENCK-CFG-09",
                            path=rel_path,
                            line=call.lineno,
                            message=(
                                "async_remove_device() called without referencing config_entry / "
                                "config_entries / DOMAIN to verify device ownership"
                            ),
                        )
                    )

    if not is_flow_file:
        return

    # Flow-specific checks: FRENCK-CFG-05, FRENCK-CFG-06, FRENCK-CFG-07, FRENCK-TRN-01
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        cls_bases = tuple(_base_name(b) for b in cls.bases if _base_name(b))
        is_options_flow = any(
            b in {"OptionsFlow", "OptionsFlowWithReload"} for b in cls_bases
        )
        cls_steps = code_index.all_step_methods(cls.name)

        # FRENCK-CFG-07: Legacy OptionsFlow pattern on class definition
        if is_options_flow:
            for item in cls.body:
                if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                    param_names = [a.arg for a in item.args.args[1:]]
                    if any("config_entry" in p for p in param_names):
                        findings.append(
                            Finding(
                                rule="FRENCK-CFG-07",
                                path=rel_path,
                                line=item.lineno,
                                message=(
                                    f"Legacy OptionsFlow {cls.name}.__init__ accepts config_entry; "
                                    "HA injects self.config_entry automatically"
                                ),
                            )
                        )
                    for sub in ast.walk(item):
                        if isinstance(sub, ast.Assign):
                            for tgt in sub.targets:
                                if (
                                    isinstance(tgt, ast.Attribute)
                                    and isinstance(tgt.value, ast.Name)
                                    and tgt.value.id == "self"
                                    and tgt.attr in {"_config_entry", "config_entry"}
                                ):
                                    findings.append(
                                        Finding(
                                            rule="FRENCK-CFG-07",
                                            path=rel_path,
                                            line=sub.lineno,
                                            message=f"Legacy OptionsFlow assigns self.{tgt.attr} manually",
                                        )
                                    )
                elif isinstance(item, ast.FunctionDef) and item.name == "config_entry":
                    is_prop = any(
                        isinstance(d, ast.Name) and d.id == "property"
                        for d in item.decorator_list
                    )
                    if is_prop:
                        findings.append(
                            Finding(
                                rule="FRENCK-CFG-07",
                                path=rel_path,
                                line=item.lineno,
                                message=f"Legacy OptionsFlow {cls.name} overrides @property def config_entry",
                            )
                        )

        # FRENCK-CFG-07: Passing config_entry to OptionsFlow constructor in async_get_options_flow
        for item in cls.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "async_get_options_flow":
                for sub in ast.walk(item):
                    if (
                        isinstance(sub, ast.Call)
                        and "OptionsFlow" in _call_name(sub)
                        and (sub.args or sub.keywords)
                    ):
                        findings.append(
                            Finding(
                                rule="FRENCK-CFG-07",
                                path=rel_path,
                                line=sub.lineno,
                                message="Do not pass config_entry to OptionsFlow handler constructor",
                            )
                        )

        # Inspect async_step_* methods for CFG-05 & CFG-06
        for item in cls.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            step_name = (
                item.name.removeprefix("async_step_")
                if item.name.startswith("async_step_")
                else None
            )

            # FRENCK-CFG-05: Flow return self.async_show_form / async_create_entry inside try: body
            if step_name is not None:
                for sub in ast.walk(item):
                    if isinstance(sub, ast.Try) and sub.handlers:
                        for try_stmt in sub.body:
                            for inner in ast.walk(try_stmt):
                                if isinstance(inner, ast.Return) and isinstance(inner.value, ast.Call):
                                    rc = _call_name(inner.value)
                                    if rc in {
                                        "self.async_show_form",
                                        "self.async_create_entry",
                                        "self.async_show_menu",
                                    }:
                                        findings.append(
                                            Finding(
                                                rule="FRENCK-CFG-05",
                                                path=rel_path,
                                                line=inner.lineno,
                                                message=(
                                                    f"Flow return '{rc}(...)' should be outside try: "
                                                    "block (use else: or place after try/except)"
                                                ),
                                            )
                                        )

            # FRENCK-CFG-06: step_id & menu_options parity
            for sub in ast.walk(item):
                if not isinstance(sub, ast.Call):
                    continue
                cname = _call_name(sub)
                if cname in {"self.async_show_form", "self.async_show_menu"}:
                    sid_expr = _keyword_arg(sub, "step_id")
                    if sid_expr is None and sub.args:
                        sid_expr = sub.args[0]
                    if (
                        step_name is not None
                        and isinstance(sid_expr, ast.Constant)
                        and isinstance(sid_expr.value, str)
                        and sid_expr.value != step_name
                    ):
                        # Subentry/reconfigure flows occasionally reuse a shared step; allow if target step exists only?
                        # Actually W7434 checks exact step_id match when literal in async_step_<X>,
                        # except if `async_step_<step_id>` does not exist on the class
                        if sid_expr.value not in cls_steps:
                            findings.append(
                                Finding(
                                    rule="FRENCK-CFG-06",
                                    path=rel_path,
                                    line=sub.lineno,
                                    message=(
                                        f"{cname}(step_id='{sid_expr.value}') in async_step_{step_name} "
                                        "does not match an existing async_step_* method"
                                    ),
                                )
                            )
                if cname == "self.async_show_menu":
                    menu_expr = _keyword_arg(sub, "menu_options")
                    opts: list[str] = []
                    if isinstance(menu_expr, (ast.List, ast.Tuple)):
                        opts = [
                            el.value
                            for el in menu_expr.elts
                            if isinstance(el, ast.Constant) and isinstance(el.value, str)
                        ]
                    elif isinstance(menu_expr, ast.Dict):
                        opts = [
                            k.value
                            for k in menu_expr.keys
                            if isinstance(k, ast.Constant) and isinstance(k.value, str)
                        ]
                    for opt in opts:
                        if cls_steps and opt not in cls_steps:
                            findings.append(
                                Finding(
                                    rule="FRENCK-CFG-06",
                                    path=rel_path,
                                    line=sub.lineno,
                                    message=f"menu_options entry '{opt}' has no corresponding async_step_{opt} method on {cls.name}",
                                )
                            )

    # FRENCK-TRN-01: Cross-check flow error keys, abort reasons, SelectSelector keys
    if not isinstance(strings_data, Mapping):
        return

    config_errors = set((strings_data.get("config", {}).get("error") or {}).keys())
    config_aborts = set((strings_data.get("config", {}).get("abort") or {}).keys()) | HA_BUILTIN_ABORT_REASONS
    options_errors = set((strings_data.get("options", {}).get("error") or {}).keys())
    options_aborts = set((strings_data.get("options", {}).get("abort") or {}).keys()) | HA_BUILTIN_ABORT_REASONS
    subentries = strings_data.get("config_subentries") or {}
    expose_errors = set(((subentries.get("expose") or {}).get("error") or {}).keys())
    expose_aborts = set(((subentries.get("expose") or {}).get("abort") or {}).keys()) | HA_BUILTIN_ABORT_REASONS
    thermo_errors = set(((subentries.get("thermo_switch") or {}).get("error") or {}).keys())
    thermo_aborts = set(((subentries.get("thermo_switch") or {}).get("abort") or {}).keys()) | HA_BUILTIN_ABORT_REASONS
    repair_errors: set[str] = set()
    repair_aborts: set[str] = set(HA_BUILTIN_ABORT_REASONS)
    for issue_obj in (strings_data.get("issues") or {}).values():
        if isinstance(issue_obj, Mapping):
            ff = issue_obj.get("fix_flow")
            if isinstance(ff, Mapping):
                repair_errors.update((ff.get("error") or {}).keys())
                repair_aborts.update((ff.get("abort") or {}).keys())

    def _scope_tables_for_class(cls_name: str | None) -> tuple[set[str], set[str]]:
        if filename == "repairs.py":
            return repair_errors, repair_aborts
        if filename == "config_flow_expose.py":
            return expose_errors, expose_aborts
        if filename == "config_flow_thermo_switch.py":
            return thermo_errors, thermo_aborts
        if filename in {"config_flow_options.py", "config_flow_audio.py"}:
            return options_errors, options_aborts
        if filename == "config_flow_topology.py":
            if cls_name and "Options" in cls_name:
                return options_errors, options_aborts
            if cls_name and "ConfigFlow" in cls_name:
                return config_errors, config_aborts
            return config_errors | options_errors, config_aborts | options_aborts
        return config_errors, config_aborts

    def _check_flow_scope(node_root: ast.AST, cls_name: str | None) -> None:
        valid_errors, valid_aborts = _scope_tables_for_class(cls_name)
        for sub in ast.walk(node_root):
            # errors[...] = "<key>"
            if isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Constant) and isinstance(sub.value.value, str):
                for tgt in sub.targets:
                    if (
                        isinstance(tgt, ast.Subscript)
                        and isinstance(tgt.value, ast.Name)
                        and tgt.value.id == "errors"
                    ):
                        err_key = sub.value.value
                        if err_key and err_key not in valid_errors:
                            findings.append(
                                Finding(
                                    rule="FRENCK-TRN-01",
                                    path=rel_path,
                                    line=sub.lineno,
                                    message=f"Flow error key '{err_key}' missing from strings.json",
                                )
                            )
            # self.async_abort(reason="...")
            elif isinstance(sub, ast.Call):
                cname = _call_name(sub)
                if cname == "self.async_abort":
                    reason_expr = _keyword_arg(sub, "reason")
                    if reason_expr is None and sub.args:
                        reason_expr = sub.args[0]
                    if isinstance(reason_expr, ast.Constant) and isinstance(reason_expr.value, str):
                        if reason_expr.value not in valid_aborts:
                            findings.append(
                                Finding(
                                    rule="FRENCK-TRN-01",
                                    path=rel_path,
                                    line=sub.lineno,
                                    message=f"Flow abort reason '{reason_expr.value}' missing from strings.json",
                                )
                            )
                elif cname == "self.async_show_form":
                    errs_expr = _keyword_arg(sub, "errors")
                    if isinstance(errs_expr, ast.Dict):
                        for val in errs_expr.values:
                            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                                if val.value and val.value not in valid_errors:
                                    findings.append(
                                        Finding(
                                            rule="FRENCK-TRN-01",
                                            path=rel_path,
                                            line=val.lineno,
                                            message=f"Flow error key '{val.value}' missing from strings.json",
                                        )
                                    )

    for top in tree.body:
        if isinstance(top, ast.ClassDef):
            _check_flow_scope(top, top.name)
        elif isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _check_flow_scope(top, None)


def _audit_logging_and_exceptions(
    rel_path: str,
    source: str,
    tree: ast.Module,
    all_nodes: Sequence[ast.AST],
    code_index: RepoCodeIndex,
    strings_data: Mapping[str, Any] | None,
    findings: list[Finding],
) -> None:
    """Run FRENCK-LOG-02, FRENCK-LOG-03, FRENCK-EXC-01, FRENCK-EXC-02 (+ EXTRA), and TRN-01 selector/issue checks."""
    module_consts = {**code_index.const_strings, **_collect_module_str_constants(tree)}
    has_var_placeholders = _VAR_PLACEHOLDERS_RE.search(source) is not None
    helper_param_dicts = (
        _collect_helper_param_dict_keys(tree) if has_var_placeholders else {}
    )
    st_exceptions = (
        strings_data.get("exceptions", {}) if isinstance(strings_data, Mapping) else {}
    )
    st_selectors = (
        strings_data.get("selector", {}) if isinstance(strings_data, Mapping) else {}
    )
    st_issues = (
        strings_data.get("issues", {}) if isinstance(strings_data, Mapping) else {}
    )

    _LOG_METHODS = frozenset({"debug", "info", "warning", "error", "critical", "exception"})
    _LOG_RAISE_METHODS = frozenset({"warning", "error", "critical", "exception"})
    _LOGGER_NAMES = frozenset({"LOGGER", "_LOGGER", "logger", "_logger"})

    def _is_logger_call(expr: ast.expr, methods: frozenset[str]) -> ast.Call | None:
        if not isinstance(expr, ast.Call):
            return None
        if (
            isinstance(expr.func, ast.Attribute)
            and expr.func.attr in methods
            and isinstance(expr.func.value, ast.Name)
            and expr.func.value.id in _LOGGER_NAMES
        ):
            return expr
        return None

    # FRENCK-LOG-03: No log-and-raise immediately before HA exception
    def _check_stmt_list(stmts: Sequence[ast.stmt]) -> None:
        for i in range(len(stmts) - 1):
            cur = stmts[i]
            nxt = stmts[i + 1]
            if isinstance(cur, ast.Expr) and _is_logger_call(cur.value, _LOG_RAISE_METHODS):
                if isinstance(nxt, ast.Raise) and isinstance(nxt.exc, ast.Call):
                    exc_name = _call_name(nxt.exc).rsplit(".", 1)[-1]
                    if exc_name in HA_TRANSLATED_EXCEPTIONS:
                        findings.append(
                            Finding(
                                rule="FRENCK-LOG-03",
                                path=rel_path,
                                line=cur.lineno,
                                message=f"Avoid logging immediately before raising {exc_name} (log-and-raise)",
                            )
                        )
        for st in stmts:
            for attr in ("body", "orelse", "finalbody"):
                sub = getattr(st, attr, None)
                if isinstance(sub, list):
                    _check_stmt_list(sub)
            if isinstance(st, ast.Try):
                for h in st.handlers:
                    _check_stmt_list(h.body)

    _check_stmt_list(tree.body)

    # Single-pass call checks: use flat `all_nodes` when no local-var placeholder resolution is needed
    def _check_call_node(
        node: ast.Call,
        cur_func_name: str | None,
        cur_locals: dict[str, set[str]],
    ) -> None:
        # FRENCK-LOG-02: Log message hygiene (no trailing '.', uppercase start, no 'MyHOME: ' prefix)
        log_call = _is_logger_call(node, _LOG_METHODS)
        if log_call is not None and log_call.args:
            first_arg = log_call.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                stripped = first_arg.value.strip()
                if stripped:
                    if stripped.endswith(".") and not stripped.endswith("..."):
                        findings.append(
                            Finding(
                                rule="FRENCK-LOG-02",
                                path=rel_path,
                                line=log_call.lineno,
                                message="Log message should not end with a trailing period",
                            )
                        )
                    if stripped[0].isascii() and stripped[0].islower():
                        findings.append(
                            Finding(
                                rule="FRENCK-LOG-02",
                                path=rel_path,
                                line=log_call.lineno,
                                message="Log message should start with an uppercase letter",
                            )
                        )
                    if re.match(r"^MyHOME\s*:", stripped, re.IGNORECASE):
                        findings.append(
                            Finding(
                                rule="FRENCK-LOG-02",
                                path=rel_path,
                                line=log_call.lineno,
                                message="Do not prefix log messages with 'MyHOME:'; the logger name already identifies the integration",
                            )
                        )

        cname = _call_name(node)
        short_name = cname.rsplit(".", 1)[-1]

        # FRENCK-TRN-01: SelectSelectorConfig(translation_key=...)
        if short_name == "SelectSelectorConfig" and isinstance(st_selectors, Mapping):
            tk_expr = _keyword_arg(node, "translation_key")
            if isinstance(tk_expr, ast.Constant) and isinstance(tk_expr.value, str):
                if tk_expr.value not in st_selectors:
                    findings.append(
                        Finding(
                            rule="FRENCK-TRN-01",
                            path=rel_path,
                            line=node.lineno,
                            message=f"SelectSelector translation_key '{tk_expr.value}' missing from strings.json['selector']",
                        )
                    )

        # FRENCK-TRN-01: ir.async_create_issue(..., translation_key=...)
        if short_name == "async_create_issue" and isinstance(st_issues, Mapping):
            tk_expr = _keyword_arg(node, "translation_key")
            if tk_expr is not None:
                for key in _extract_string_constants(tk_expr, module_consts):
                    if key not in st_issues:
                        findings.append(
                            Finding(
                                rule="FRENCK-TRN-01",
                                path=rel_path,
                                line=node.lineno,
                                message=f"Repair issue translation_key '{key}' missing from strings.json['issues']",
                            )
                        )

        # FRENCK-EXC-01 & FRENCK-EXC-02: Translated HA exceptions
        if short_name in HA_TRANSLATED_EXCEPTIONS:
            td_expr = _keyword_arg(node, "translation_domain")
            tk_expr = _keyword_arg(node, "translation_key")
            if td_expr is None or tk_expr is None:
                findings.append(
                    Finding(
                        rule="FRENCK-EXC-01",
                        path=rel_path,
                        line=node.lineno,
                        message=f"{short_name} must specify translation_domain=DOMAIN and translation_key=...",
                    )
                )
            elif isinstance(st_exceptions, Mapping) and st_exceptions:
                candidate_keys = _extract_string_constants(tk_expr, module_consts)
                if candidate_keys:
                    ph_expr = _keyword_arg(node, "translation_placeholders")
                    provided_key_sets: list[set[str]] | None = None
                    if ph_expr is None or (
                        isinstance(ph_expr, ast.Constant) and ph_expr.value is None
                    ):
                        provided_key_sets = [set()]
                    else:
                        direct = _dict_literal_keys(ph_expr)
                        if direct is not None:
                            provided_key_sets = [direct]
                        elif isinstance(ph_expr, ast.Name):
                            local_keys = cur_locals.get(ph_expr.id)
                            if local_keys is not None:
                                provided_key_sets = [local_keys]
                            elif cur_func_name is not None:
                                caller_sets = helper_param_dicts.get(
                                    (cur_func_name, ph_expr.id)
                                )
                                if caller_sets:
                                    provided_key_sets = caller_sets

                    for key in candidate_keys:
                        if key not in st_exceptions:
                            findings.append(
                                Finding(
                                    rule="FRENCK-EXC-02",
                                    path=rel_path,
                                    line=node.lineno,
                                    message=f"Exception translation_key '{key}' is not defined in strings.json['exceptions']",
                                )
                            )
                            continue

                        entry = st_exceptions[key]
                        msg_tmpl = entry.get("message", "") if isinstance(entry, Mapping) else ""
                        required_slots = _extract_placeholders_from_message(str(msg_tmpl))

                        if provided_key_sets is None:
                            continue

                        for provided in provided_key_sets:
                            missing = sorted(required_slots - provided)
                            if missing:
                                findings.append(
                                    Finding(
                                        rule="FRENCK-EXC-02",
                                        path=rel_path,
                                        line=node.lineno,
                                        message=(
                                            f"Exception '{key}' missing required translation_placeholders: "
                                            f"{', '.join(missing)}"
                                        ),
                                        severity="error",
                                    )
                                )
                            extra = sorted(provided - required_slots)
                            if extra:
                                findings.append(
                                    Finding(
                                        rule="FRENCK-EXC-02-EXTRA",
                                        path=rel_path,
                                        line=node.lineno,
                                        message=(
                                            f"Exception '{key}' passes unused translation_placeholders: "
                                            f"{', '.join(extra)}"
                                        ),
                                        severity="warning",
                                    )
                                )

    def _collect_assigns_shallow(node: ast.AST, out: dict[str, set[str]]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            keys = _dict_literal_keys(node.value)
            if keys is not None:
                out[node.targets[0].id] = keys
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            keys = _dict_literal_keys(node.value)
            if keys is not None:
                out[node.target.id] = keys
        for child in ast.iter_child_nodes(node):
            _collect_assigns_shallow(child, out)

    def _visit_calls(
        node: ast.AST,
        cur_func_name: str | None,
        cur_locals: dict[str, set[str]],
    ) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_locals: dict[str, set[str]] = {}
            for child in ast.iter_child_nodes(node):
                _collect_assigns_shallow(child, fn_locals)
            for child in ast.iter_child_nodes(node):
                _visit_calls(child, node.name, fn_locals)
            return
        if isinstance(node, ast.Call):
            _check_call_node(node, cur_func_name, cur_locals)
        for child in ast.iter_child_nodes(node):
            _visit_calls(child, cur_func_name, cur_locals)

    if has_var_placeholders:
        _visit_calls(tree, None, {})
    else:
        for node in all_nodes:
            if type(node) is ast.Call:
                _check_call_node(node, None, {})


def _audit_diagnostics_rule(
    rel_path: str, tree: ast.Module, all_nodes: Sequence[ast.AST], findings: list[Finding]
) -> None:
    """FRENCK-TRN-06: Verify diagnostics.py redacts config entry data via async_redact_data."""
    if Path(rel_path).name != "diagnostics.py":
        return

    has_redact_import = False
    has_redact_call = False
    for node in all_nodes:
        if isinstance(node, ast.ImportFrom) and any(
            a.name == "async_redact_data" for a in node.names
        ):
            has_redact_import = True
        elif isinstance(node, ast.Call) and _call_name(node).endswith("async_redact_data"):
            has_redact_call = True

    diag_func_line = 1
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "async_get_config_entry_diagnostics":
            diag_func_line = node.lineno
            break

    if not (has_redact_import and has_redact_call):
        findings.append(
            Finding(
                rule="FRENCK-TRN-06",
                path=rel_path,
                line=diag_func_line,
                message="diagnostics.py must pass config entry data through async_redact_data(..., TO_REDACT)",
            )
        )


def _audit_privileged_services_python(
    rel_path: str, source: str, all_nodes: Sequence[ast.AST], findings: list[Finding]
) -> None:
    """FRENCK-SVC-01: Privileged services must not register via hass.services.async_register."""
    if "async_register" not in source:
        return
    for node in all_nodes:
        if not isinstance(node, ast.Call):
            continue
        cname = _call_name(node)
        if not cname.endswith("services.async_register"):
            continue
        # Exempt _AdminServiceRegistrar / admin_services.async_register
        if "admin_services" in cname.lower() or "admin" in cname.lower():
            continue
        svc_arg: ast.expr | None = None
        if len(node.args) >= 2:
            svc_arg = node.args[1]
        else:
            svc_arg = _keyword_arg(node, "service")
        if svc_arg is None:
            continue
        is_priv = False
        svc_label = ""
        if isinstance(svc_arg, ast.Constant) and isinstance(svc_arg.value, str):
            svc_label = svc_arg.value
            if svc_label in PRIVILEGED_SERVICE_NAMES or "bus_recording" in svc_label:
                is_priv = True
        elif isinstance(svc_arg, ast.Name):
            svc_label = svc_arg.id
            if svc_label in PRIVILEGED_SERVICE_CONSTANTS or "BUS_RECORDING" in svc_label:
                is_priv = True
        if is_priv:
            findings.append(
                Finding(
                    rule="FRENCK-SVC-01",
                    path=rel_path,
                    line=node.lineno,
                    message=(
                        f"Privileged service '{svc_label}' must use async_register_admin_service "
                        "or _AdminServiceRegistrar, not hass.services.async_register"
                    ),
                )
            )


def _collect_docstring_node_ids(all_nodes: Sequence[ast.AST]) -> set[int]:
    ids: set[int] = set()
    for node in all_nodes:
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                ids.add(id(node.body[0].value))
    return ids


def _audit_style_async_security_rules(
    rel_path: str,
    source: str,
    lines: Sequence[str],
    tree: ast.Module,
    all_nodes: Sequence[ast.AST],
    findings: list[Finding],
    extra_noqa: dict[int, Sequence[str]],
) -> None:
    """Run FRENCK-STY-01, 02, 04, 05, 06, 07 on a component Python file (single AST pass)."""
    filename = Path(rel_path).name
    stem = Path(rel_path).stem
    has_bticino_spa = "BTicino S.p.A." in source
    docstring_ids = _collect_docstring_node_ids(all_nodes) if has_bticino_spa else set()
    exempt_private_file = filename == "typing_compat.py"

    def _add(finding: Finding, extra_codes: Sequence[str] = ()) -> None:
        if extra_codes:
            extra_noqa[len(findings)] = extra_codes
        findings.append(finding)

    # Line-based checks: # pylint:, bare # type: ignore (FRENCK-STY-02)
    if "pylint" in source or "type:" in source or "type :" in source:
        pylint_re = re.compile(r"#\s*pylint\s*:")
        bare_type_ignore_re = re.compile(r"#\s*type\s*:\s*ignore\b(?!\s*\[)")
        for lineno, line in enumerate(lines, start=1):
            if "#" not in line:
                continue
            if "pylint" in line and pylint_re.search(line):
                _add(
                    Finding(
                        rule="FRENCK-STY-02",
                        path=rel_path,
                        line=lineno,
                        message="Remove legacy `# pylint:` directive",
                    )
                )
            if "ignore" in line and bare_type_ignore_re.search(line):
                _add(
                    Finding(
                        rule="FRENCK-STY-02",
                        path=rel_path,
                        line=lineno,
                        message="Use specific `# type: ignore[error-code]` instead of bare `# type: ignore`",
                    )
                )

    # FRENCK-STY-04: __future__ & TYPE_CHECKING position (top-level only)
    has_future = any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and any(a.name == "annotations" for a in stmt.names)
        for stmt in tree.body
    )
    if not has_future and tree.body:
        _add(
            Finding(
                rule="FRENCK-STY-04",
                path=rel_path,
                line=1,
                message="Missing `from __future__ import annotations`",
            )
        )

    seen_type_checking_line: int | None = None
    for stmt in tree.body:
        if isinstance(stmt, ast.If) and (
            (isinstance(stmt.test, ast.Name) and stmt.test.id == "TYPE_CHECKING")
            or (isinstance(stmt.test, ast.Attribute) and stmt.test.attr == "TYPE_CHECKING")
        ):
            if seen_type_checking_line is None:
                seen_type_checking_line = stmt.lineno
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)) and seen_type_checking_line is not None:
            _add(
                Finding(
                    rule="FRENCK-STY-04",
                    path=rel_path,
                    line=seen_type_checking_line,
                    message="Move `if TYPE_CHECKING:` block after all top-level runtime imports",
                )
            )
            seen_type_checking_line = None

    # Helper for FRENCK-STY-06 callback checks
    def _has_callback_decorator(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        return any(
            (isinstance(d, ast.Name) and d.id == "callback")
            or (isinstance(d, ast.Attribute) and d.attr == "callback")
            for d in fn.decorator_list
        )

    # Single combined node pass over all_nodes covering STY-01, STY-02, STY-05, STY-06, STY-07
    for node in all_nodes:
        ntype = type(node)
        if ntype is ast.Constant:
            if (
                has_bticino_spa
                and isinstance(node.value, str)
                and id(node) not in docstring_ids
                and "BTicino S.p.A." in node.value
            ):
                _add(
                    Finding(
                        rule="FRENCK-STY-01",
                        path=rel_path,
                        line=node.lineno,
                        message="Use clean manufacturer name 'BTicino' instead of 'BTicino S.p.A.' in Python code",
                    )
                )
        elif ntype is ast.AnnAssign:
            if (
                isinstance(node.annotation, ast.Subscript)
                and _dotted_name(node.annotation.value) in {"Final", "typing.Final"}
                and isinstance(node.annotation.slice, ast.Name)
                and node.annotation.slice.id in {"str", "int", "float", "bool", "bytes"}
                and isinstance(node.value, ast.Constant)
            ):
                _add(
                    Finding(
                        rule="FRENCK-STY-01",
                        path=rel_path,
                        line=node.lineno,
                        message="Use bare `Final = <literal>` instead of redundant `Final[T] = <literal>`",
                    )
                )
        elif ntype is ast.ImportFrom:
            if (
                stem in PLATFORM_MODULES
                and node.level == 1
                and node.module in PLATFORM_MODULES
                and node.module != stem
            ):
                for alias in node.names:
                    if alias.name.isupper() and len(alias.name) > 1:
                        _add(
                            Finding(
                                rule="FRENCK-STY-01",
                                path=rel_path,
                                line=node.lineno,
                                message=(
                                    f"Do not import constant '{alias.name}' across sibling platform "
                                    f"'.{node.module}'; move shared constants to const.py"
                                ),
                            )
                        )
            if node.module == "homeassistant.helpers.entity_platform":
                for alias in node.names:
                    if alias.name == "AddEntitiesCallback":
                        _add(
                            Finding(
                                rule="FRENCK-STY-05",
                                path=rel_path,
                                line=node.lineno,
                                message="Use AddConfigEntryEntitiesCallback instead of AddEntitiesCallback",
                            )
                        )
            elif node.module == "urllib.parse":
                for alias in node.names:
                    if alias.name == "urlparse":
                        _add(
                            Finding(
                                rule="FRENCK-STY-07",
                                path=rel_path,
                                line=node.lineno,
                                message="Avoid urllib.parse.urlparse; use urllib.parse.urlsplit or yarl.URL",
                            )
                        )
            if not exempt_private_file and node.module and node.module.startswith("homeassistant."):
                for alias in node.names:
                    if alias.name.startswith("_"):
                        _add(
                            Finding(
                                rule="FRENCK-STY-07",
                                path=rel_path,
                                line=node.lineno,
                                message=f"Avoid importing private Home Assistant symbol '{alias.name}' from {node.module}",
                            ),
                            extra_codes=("SLF001",),
                        )
        elif ntype is ast.Assert:
            if not _is_not_none_narrowing(node.test):
                _add(
                    Finding(
                        rule="FRENCK-STY-02",
                        path=rel_path,
                        line=node.lineno,
                        message=(
                            "Do not use `assert` for runtime validation in integration code "
                            "(only pure `assert x is not None` mypy narrowing is permitted)"
                        ),
                    )
                )
        elif ntype is ast.Call:
            func = node.func
            if isinstance(func, ast.Attribute):
                attr = func.attr
                if (
                    attr in {"utcnow", "now"}
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "datetime"
                ):
                    _add(
                        Finding(
                            rule="FRENCK-STY-05",
                            path=rel_path,
                            line=node.lineno,
                            message=f"Use dt_util.{attr}() instead of datetime.{attr}()",
                        )
                    )
                elif attr == "call_later" and isinstance(func.value, ast.Name) and "loop" in func.value.id.lower():
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=node.lineno,
                            message=(
                                f"Avoid raw `{func.value.id}.call_later()`; prefer Home Assistant managed "
                                "hass.async_create_task / entry.async_create_background_task / async_call_later"
                            ),
                        )
                    )
                elif attr in {"create_task", "ensure_future"} and isinstance(func.value, ast.Name) and func.value.id == "asyncio":
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=node.lineno,
                            message=(
                                f"Avoid raw `asyncio.{attr}()`; prefer Home Assistant managed "
                                "hass.async_create_task / entry.async_create_background_task / async_call_later"
                            ),
                        )
                    )
                elif attr == "gather" and isinstance(func.value, ast.Name) and func.value.id == "asyncio":
                    re_arg = _keyword_arg(node, "return_exceptions")
                    if not (isinstance(re_arg, ast.Constant) and re_arg.value is True):
                        _add(
                            Finding(
                                rule="FRENCK-STY-07",
                                path=rel_path,
                                line=node.lineno,
                                message="asyncio.gather() should pass return_exceptions=True to avoid partial-failure leaks",
                            )
                        )
                elif attr == "urlparse" and _dotted_name(func.value) == "urllib.parse":
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=node.lineno,
                            message="Avoid urllib.parse.urlparse; use urllib.parse.urlsplit or yarl.URL",
                        )
                    )
                elif not exempt_private_file and attr == "get" and node.args:
                    if (
                        isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                        and node.args[0].value != "myhome"
                        and _dotted_name(func.value) in {"hass.data", "self.hass.data"}
                    ):
                        _add(
                            Finding(
                                rule="FRENCK-STY-07",
                                path=rel_path,
                                line=node.lineno,
                                message=f"Avoid cross-domain hass.data.get({node.args[0].value!r}) private access",
                            ),
                            extra_codes=("SLF001",),
                        )
            elif isinstance(func, ast.Name) and func.id == "urlparse":
                _add(
                    Finding(
                        rule="FRENCK-STY-07",
                        path=rel_path,
                        line=node.lineno,
                        message="Avoid urllib.parse.urlparse; use urllib.parse.urlsplit or yarl.URL",
                    )
                )
        elif ntype is ast.Compare:
            operands = [node.left, *node.comparators]
            for idx_op, op in enumerate(node.ops):
                if not isinstance(op, (ast.Eq, ast.NotEq)):
                    continue
                lhs = operands[idx_op]
                rhs = operands[idx_op + 1]
                for side in (lhs, rhs):
                    if (
                        isinstance(side, ast.Attribute)
                        and isinstance(side.value, ast.Name)
                        and side.value.id in HA_ENUM_CLASSES
                        and side.attr.isupper()
                    ):
                        _add(
                            Finding(
                                rule="FRENCK-STY-05",
                                path=rel_path,
                                line=node.lineno,
                                message=(
                                    f"Compare enum member {side.value.id}.{side.attr} with "
                                    "`is` / `is not` instead of `==` / `!=`"
                                ),
                            )
                        )
                        break
        elif ntype is ast.Attribute:
            attr = node.attr
            if attr == "entity_id" and isinstance(node.value, ast.Name) and node.value.id == "cv":
                _add(
                    Finding(
                        rule="FRENCK-STY-07",
                        path=rel_path,
                        line=node.lineno,
                        message="Prefer domain-specific cv.entity_domain(...) over unconstrained cv.entity_id",
                    )
                )
            elif not exempt_private_file and attr.startswith("_") and not attr.startswith("__"):
                root_chain = _dotted_name(node.value)
                if root_chain == "hass" or root_chain.startswith(("hass.", "self.hass.")):
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=node.lineno,
                            message=f"Avoid accessing private Home Assistant attribute '{root_chain}.{attr}'",
                        ),
                        extra_codes=("SLF001",),
                    )
        elif ntype is ast.Subscript:
            if (
                not exempt_private_file
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
                and node.slice.value != "myhome"
                and _dotted_name(node.value) in {"hass.data", "self.hass.data"}
            ):
                _add(
                    Finding(
                        rule="FRENCK-STY-07",
                        path=rel_path,
                        line=node.lineno,
                        message=f"Avoid cross-domain hass.data[{node.slice.value!r}] private access",
                    ),
                    extra_codes=("SLF001",),
                )
        elif ntype in (ast.FunctionDef, ast.AsyncFunctionDef):
            if node.decorator_list:
                if ntype is ast.AsyncFunctionDef and _has_callback_decorator(node):
                    _add(
                        Finding(
                            rule="FRENCK-STY-06",
                            path=rel_path,
                            line=node.lineno,
                            message=f"Coroutine `async def {node.name}` must not be decorated with @callback (W7402)",
                        )
                    )
                dec_names = {
                    (
                        _dotted_name(d.func)
                        if isinstance(d, ast.Call)
                        else _dotted_name(d)
                    ).rsplit(".", 1)[-1]
                    for d in node.decorator_list
                }
                if "websocket_command" in dec_names and "require_admin" not in dec_names:
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=node.lineno,
                            message=f"WebSocket command `{node.name}` must be decorated with @websocket_api.require_admin",
                        )
                    )

    # Single scope-aware traversal for:
    # - FRENCK-STY-04 (PLC0415, BLE001, BaseException CancelledError, optional HA component guards)
    # - FRENCK-STY-06 (sync callback registration checks)
    # - FRENCK-STY-07 (blocking I/O inside async def)
    class_methods: dict[str, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    top_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for top in tree.body:
        if isinstance(top, ast.ClassDef):
            class_methods[top.name] = {
                item.name: item
                for item in top.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
        elif isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_funcs[top.name] = top

    def _block_always_reraises(stmts: Sequence[ast.stmt]) -> bool:
        return bool(stmts) and isinstance(stmts[-1], ast.Raise)

    def _check_optional_import_node(
        imp: ast.Import | ast.ImportFrom, guarded: bool
    ) -> None:
        if guarded:
            return
        if isinstance(imp, ast.ImportFrom) and imp.module:
            for comp in OPTIONAL_HA_COMPONENTS:
                if (
                    imp.module == f"homeassistant.components.{comp}"
                    or imp.module.startswith(f"homeassistant.components.{comp}.")
                    or (
                        imp.module == "homeassistant.components"
                        and any(a.name == comp for a in imp.names)
                    )
                ):
                    _add(
                        Finding(
                            rule="FRENCK-STY-04",
                            path=rel_path,
                            line=imp.lineno,
                            message=(
                                f"Optional Home Assistant component '{comp}' import must be guarded "
                                f"by `if \"{comp}\" in hass.config.components:` or TYPE_CHECKING"
                            ),
                        )
                    )
        elif isinstance(imp, ast.Import):
            for alias in imp.names:
                for comp in OPTIONAL_HA_COMPONENTS:
                    if alias.name == f"homeassistant.components.{comp}" or alias.name.startswith(
                        f"homeassistant.components.{comp}."
                    ):
                        _add(
                            Finding(
                                rule="FRENCK-STY-04",
                                path=rel_path,
                                line=imp.lineno,
                                message=(
                                    f"Optional Home Assistant component '{comp}' import must be guarded "
                                    f"by `if \"{comp}\" in hass.config.components:` or TYPE_CHECKING"
                                ),
                            )
                        )

    def _is_components_guard(test: ast.expr) -> bool:
        for sub in ast.walk(test):
            if isinstance(sub, ast.Attribute) and sub.attr == "components":
                if _dotted_name(sub).endswith("config.components"):
                    return True
        return False

    has_cb_registrar = any(reg in source for reg in CALLBACK_REGISTRARS)
    has_blocking_io = any(h in source for h in _BLOCKING_IO_HINTS)

    def _check_expr_in_scope(
        expr: ast.AST,
        *,
        in_async: bool,
        cls_name: str | None,
        local_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    ) -> None:
        check_bio = in_async and has_blocking_io
        if not check_bio and not has_cb_registrar:
            return
        for sub in ast.walk(expr):
            if not isinstance(sub, ast.Call):
                continue
            cname = _call_name(sub)
            if has_cb_registrar:
                short = cname.rsplit(".", 1)[-1]
                arg_idx = CALLBACK_REGISTRARS.get(short)
                if arg_idx is not None:
                    cb_expr: ast.expr | None = None
                    if len(sub.args) > arg_idx:
                        cb_expr = sub.args[arg_idx]
                    else:
                        for kw_cand in ("target", "action", "listener"):
                            cb_expr = _keyword_arg(sub, kw_cand)
                            if cb_expr is not None:
                                break
                    target_fn: ast.FunctionDef | ast.AsyncFunctionDef | None = None
                    if isinstance(cb_expr, ast.Name):
                        target_fn = local_defs.get(cb_expr.id) or top_funcs.get(cb_expr.id)
                    elif (
                        isinstance(cb_expr, ast.Attribute)
                        and isinstance(cb_expr.value, ast.Name)
                        and cb_expr.value.id == "self"
                        and cls_name is not None
                    ):
                        target_fn = class_methods.get(cls_name, {}).get(cb_expr.attr)
                    if isinstance(target_fn, ast.FunctionDef) and not _has_callback_decorator(target_fn):
                        _add(
                            Finding(
                                rule="FRENCK-STY-06",
                                path=rel_path,
                                line=target_fn.lineno,
                                message=(
                                    f"Synchronous callback `{target_fn.name}` passed to {short}() "
                                    "must be decorated with @callback"
                                ),
                            )
                        )
            if check_bio:
                if cname == "open":
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=sub.lineno,
                            message="Blocking open() inside async def; run file I/O in executor",
                        )
                    )
                elif cname == "time.sleep":
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=sub.lineno,
                            message="Blocking time.sleep() inside async def; use asyncio.sleep()",
                        )
                    )
                elif cname.startswith("os.path.") and cname.split(".")[-1] in BLOCKING_OS_PATH_FUNCS:
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=sub.lineno,
                            message=f"Blocking {cname}() inside async def; offload to executor",
                        )
                    )
                elif cname.startswith("os.") and cname.count(".") == 1 and cname.split(".")[-1] in BLOCKING_OS_FUNCS:
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=sub.lineno,
                            message=f"Blocking {cname}() inside async def; offload to executor",
                        )
                    )
                elif cname.startswith(("shutil.", "requests.", "urllib.request.urlopen")):
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=sub.lineno,
                            message=f"Blocking {cname}() inside async def; use async API or executor",
                        )
                    )
                elif (
                    isinstance(sub.func, ast.Attribute)
                    and sub.func.attr in BLOCKING_PATH_METHODS
                    and _is_path_receiver(sub.func.value)
                ):
                    _add(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=sub.lineno,
                            message=f"Blocking Path.{sub.func.attr}() inside async def; offload to executor",
                        )
                    )

    def _walk_scope(
        stmts: Sequence[ast.stmt],
        *,
        in_func: bool,
        in_async: bool,
        in_type_checking: bool,
        in_component_guard: bool,
        cls_name: str | None,
        local_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    ) -> None:
        # Pre-collect local defs in this block so forward references resolve
        block_defs = local_defs
        for s in stmts:
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if block_defs is local_defs:
                    block_defs = dict(local_defs)
                block_defs[s.name] = s

        for stmt in stmts:
            stype = type(stmt)
            if stype in (ast.Import, ast.ImportFrom):
                _check_optional_import_node(stmt, guarded=in_type_checking or in_component_guard)
                if in_func:
                    _add(
                        Finding(
                            rule="FRENCK-STY-04",
                            path=rel_path,
                            line=stmt.lineno,
                            message="Import should be at top-level of file (PLC0415)",
                        ),
                        extra_codes=("PLC0415",),
                    )
            elif stype is ast.If:
                if in_async or has_cb_registrar:
                    _check_expr_in_scope(stmt.test, in_async=in_async, cls_name=cls_name, local_defs=block_defs)
                is_tc = (
                    (isinstance(stmt.test, ast.Name) and stmt.test.id == "TYPE_CHECKING")
                    or (isinstance(stmt.test, ast.Attribute) and stmt.test.attr == "TYPE_CHECKING")
                )
                is_guard = in_component_guard or _is_components_guard(stmt.test)
                _walk_scope(
                    stmt.body,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking or is_tc,
                    in_component_guard=is_guard,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
                _walk_scope(
                    stmt.orelse,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    in_component_guard=in_component_guard,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
            elif stype is ast.FunctionDef:
                _walk_scope(
                    stmt.body,
                    in_func=True,
                    in_async=False,
                    in_type_checking=in_type_checking,
                    in_component_guard=in_component_guard,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
            elif stype is ast.AsyncFunctionDef:
                _walk_scope(
                    stmt.body,
                    in_func=True,
                    in_async=True,
                    in_type_checking=in_type_checking,
                    in_component_guard=in_component_guard,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
            elif stype is ast.ClassDef:
                _walk_scope(
                    stmt.body,
                    in_func=in_func,
                    in_async=False,
                    in_type_checking=in_type_checking,
                    in_component_guard=in_component_guard,
                    cls_name=stmt.name,
                    local_defs={},
                )
            elif stype is ast.Try:
                catches_import_err = any(
                    _expr_mentions_name(h.type, "ImportError") for h in stmt.handlers
                )
                catches_cancelled_earlier = False
                _walk_scope(
                    stmt.body,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    in_component_guard=in_component_guard or catches_import_err,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
                for h in stmt.handlers:
                    h_type = h.type
                    if _expr_mentions_name(h_type, "CancelledError"):
                        catches_cancelled_earlier = True
                    if h_type is None or (isinstance(h_type, ast.Name) and h_type.id == "Exception"):
                        if not _block_always_reraises(h.body):
                            _add(
                                Finding(
                                    rule="FRENCK-STY-04",
                                    path=rel_path,
                                    line=h.lineno,
                                    message="Avoid blind `except Exception:` (BLE001); catch specific exceptions",
                                ),
                                extra_codes=("BLE001",),
                            )
                    if h_type is not None and (
                        (isinstance(h_type, ast.Name) and h_type.id == "BaseException")
                        or (
                            isinstance(h_type, ast.Tuple)
                            and any(isinstance(e, ast.Name) and e.id == "BaseException" for e in h_type.elts)
                        )
                    ):
                        if not catches_cancelled_earlier and not _block_always_reraises(h.body):
                            if not _expr_mentions_name(h, "CancelledError"):
                                _add(
                                    Finding(
                                        rule="FRENCK-STY-04",
                                        path=rel_path,
                                        line=h.lineno,
                                        message="`except BaseException:` must re-raise asyncio.CancelledError",
                                    )
                                )
                    _walk_scope(
                        h.body,
                        in_func=in_func,
                        in_async=in_async,
                        in_type_checking=in_type_checking,
                        in_component_guard=in_component_guard,
                        cls_name=cls_name,
                        local_defs=block_defs,
                    )
                _walk_scope(
                    stmt.orelse,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    in_component_guard=in_component_guard,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
                _walk_scope(
                    stmt.finalbody,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    in_component_guard=in_component_guard,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
            else:
                if in_async or has_cb_registrar:
                    # Check expressions on this statement without descending into compound child bodies twice
                    for field_name, field_val in ast.iter_fields(stmt):
                        if field_name in {"body", "orelse", "finalbody", "handlers"}:
                            continue
                        if isinstance(field_val, ast.AST):
                            _check_expr_in_scope(
                                field_val, in_async=in_async, cls_name=cls_name, local_defs=block_defs
                            )
                        elif isinstance(field_val, list):
                            for elem in field_val:
                                if isinstance(elem, ast.AST):
                                    _check_expr_in_scope(
                                        elem, in_async=in_async, cls_name=cls_name, local_defs=block_defs
                                    )
                for attr in ("body", "orelse"):
                    sub = getattr(stmt, attr, None)
                    if isinstance(sub, list):
                        _walk_scope(
                            sub,
                            in_func=in_func,
                            in_async=in_async,
                            in_type_checking=in_type_checking,
                            in_component_guard=in_component_guard,
                            cls_name=cls_name,
                            local_defs=block_defs,
                        )

    _walk_scope(
        tree.body,
        in_func=False,
        in_async=False,
        in_type_checking=False,
        in_component_guard=False,
        cls_name=None,
        local_defs={},
    )


def _audit_test_rules(
    rel_path: str,
    tree: ast.Module,
    findings: list[Finding],
) -> None:
    """Run FRENCK-TST-01, FRENCK-TST-03, FRENCK-TST-04 on ``tests/**/*.py``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            cname = _call_name(node)
            short = cname.rsplit(".", 1)[-1]

            # FRENCK-TST-01: Direct async_setup_entry / async_unload_entry calls (W7421)
            # Exclude hass.config_entries.async_setup / mock assertions / super()
            if short in {"async_setup_entry", "async_unload_entry"}:
                if isinstance(node.func, ast.Name) or (
                    isinstance(node.func, ast.Attribute)
                    and not cname.startswith(("hass.config_entries.", "self.", "super"))
                    and not cname.endswith((".assert_called", ".assert_awaited"))
                ):
                    findings.append(
                        Finding(
                            rule="FRENCK-TST-01",
                            path=rel_path,
                            line=node.lineno,
                            message=(
                                f"Avoid calling {short}() directly in tests; "
                                "use hass.config_entries.async_setup() / async_unload()"
                            ),
                        )
                    )

            # FRENCK-TST-04: time.sleep and asyncio.sleep(t > 0) (allow asyncio.sleep(0))
            if cname == "time.sleep":
                findings.append(
                    Finding(
                        rule="FRENCK-TST-04",
                        path=rel_path,
                        line=node.lineno,
                        message="Avoid time.sleep() in tests; use deterministic async/freezer controls",
                    )
                )
            elif cname == "asyncio.sleep" and node.args:
                arg0 = node.args[0]
                if (
                    isinstance(arg0, ast.Constant)
                    and isinstance(arg0.value, (int, float))
                    and not isinstance(arg0.value, bool)
                    and arg0.value > 0
                ):
                    findings.append(
                        Finding(
                            rule="FRENCK-TST-04",
                            path=rel_path,
                            line=node.lineno,
                            message=(
                                f"Avoid positive-duration asyncio.sleep({arg0.value}) in tests "
                                "(asyncio.sleep(0) loop yield is allowed)"
                            ),
                        )
                    )

            # FRENCK-TST-04: PT011 pytest.raises(BroadError) without match=
            if cname == "pytest.raises" and node.args:
                exc_name = _dotted_name(node.args[0]).rsplit(".", 1)[-1]
                if exc_name in PT011_BROAD_EXCEPTIONS and _keyword_arg(node, "match") is None:
                    findings.append(
                        Finding(
                            rule="FRENCK-TST-04",
                            path=rel_path,
                            line=node.lineno,
                            message=f"pytest.raises({exc_name}) is too broad without match=... (PT011)",
                        )
                    )

            # FRENCK-TST-04: PT006 & PT007 on @pytest.mark.parametrize
            if cname == "pytest.mark.parametrize" and len(node.args) >= 2:
                argnames = node.args[0]
                argvalues = node.args[1]
                # PT006: comma-separated string or list for multiple argnames -> prefer tuple
                if isinstance(argnames, ast.Constant) and isinstance(argnames.value, str) and "," in argnames.value:
                    findings.append(
                        Finding(
                            rule="FRENCK-TST-04",
                            path=rel_path,
                            line=node.lineno,
                            message="Use tuple of parameter names instead of comma-separated string in parametrize (PT006)",
                        )
                    )
                elif isinstance(argnames, ast.List):
                    findings.append(
                        Finding(
                            rule="FRENCK-TST-04",
                            path=rel_path,
                            line=node.lineno,
                            message="Use tuple (or str for single param) instead of list for argnames in parametrize (PT006)",
                        )
                    )
                # PT007: list of lists or tuple of lists for argvalues -> prefer list of tuples
                if isinstance(argvalues, (ast.List, ast.Tuple)) and argvalues.elts:
                    if any(isinstance(el, ast.List) for el in argvalues.elts):
                        findings.append(
                            Finding(
                                rule="FRENCK-TST-04",
                                path=rel_path,
                                line=node.lineno,
                                message="Use tuples instead of lists for parametrize value rows (PT007)",
                            )
                        )

        # FRENCK-TST-03: manual SOURCE_REAUTH / SOURCE_RECONFIGURE in context dict (W7445)
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=False):
                if (
                    isinstance(k, ast.Constant)
                    and k.value == "source"
                    and v is not None
                    and (
                        (isinstance(v, ast.Name) and v.id in {"SOURCE_REAUTH", "SOURCE_RECONFIGURE"})
                        or (isinstance(v, ast.Attribute) and v.attr in {"SOURCE_REAUTH", "SOURCE_RECONFIGURE"})
                    )
                ):
                    findings.append(
                        Finding(
                            rule="FRENCK-TST-03",
                            path=rel_path,
                            line=node.lineno,
                            message=(
                                "Avoid manual context={'source': SOURCE_REAUTH/SOURCE_RECONFIGURE}; "
                                "use entry.start_reauth(hass) / entry.start_reconfigure_flow(hass)"
                            ),
                        )
                    )


_TEST_FAST_PRECHECK_RE: Final = re.compile(
    r"\b(?:async_setup_entry|async_unload_entry)\s*\("
    r"|\b(?:SOURCE_REAUTH|SOURCE_RECONFIGURE)\b"
    r"|\btime\.sleep\s*\("
    r"|\basyncio\.sleep\s*\(\s*(?!0+(?:\.0+)?\s*\))(?:\d|\.\d)"
    r"|\bpytest\.raises\s*\(\s*(?:\w+\.)?(?:Exception|ValueError|TypeError|RuntimeError|KeyError|IndexError|AttributeError|OSError|IOError)\s*(?:\)|,(?![^)]{0,200}match\s*=))"
    r"|\bpytest\.mark\.parametrize\s*\(\s*(?:\[|['\"][^'\"]*,)"
)
_PARAMETRIZE_CALL_RE: Final = re.compile(r"\bpytest\.mark\.parametrize\s*\(")


def _parametrize_may_have_list_rows(source: str) -> bool:
    """Fast balanced-paren check whether any ``pytest.mark.parametrize`` call has list rows (PT007)."""
    n = len(source)
    for m in _PARAMETRIZE_CALL_RE.finditer(source):
        i = m.end()
        depth = 1
        bracket_depth = 0
        seen_top_comma = False
        while i < n and depth > 0:
            ch = source[i]
            if ch == "#":
                nl = source.find("\n", i)
                i = n if nl == -1 else nl + 1
                continue
            if ch in ("'", '"'):
                q = ch
                if source[i : i + 3] == q * 3:
                    end = source.find(q * 3, i + 3)
                    i = n if end == -1 else end + 3
                else:
                    i += 1
                    while i < n and source[i] != q:
                        i += 2 if source[i] == "\\" else 1
                    i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "[":
                if seen_top_comma and depth == 1 and bracket_depth == 1:
                    # Direct list element inside argvalues list -> PT007 candidate
                    return True
                if seen_top_comma and depth == 2 and bracket_depth == 0:
                    # Direct list element inside argvalues tuple -> PT007 candidate
                    return True
                bracket_depth += 1
            elif ch == "]":
                if bracket_depth > 0:
                    bracket_depth -= 1
            elif ch == "," and depth == 1 and bracket_depth == 0:
                seen_top_comma = True
            i += 1
    return False


def _test_source_may_have_findings(source: str) -> bool:
    """Lossless pre-check before parsing a test module AST."""
    if _TEST_FAST_PRECHECK_RE.search(source) is not None:
        return True
    if "pytest.mark.parametrize" in source and _parametrize_may_have_list_rows(source):
        return True
    return False


def audit_python_source(
    rel_path: str,
    source: str,
    *,
    strings_data: Mapping[str, Any] | None = None,
    icons_data: Mapping[str, Any] | None = None,
    services_data: Mapping[str, Any] | None = None,
    code_index: RepoCodeIndex | None = None,
    _tree: ast.Module | None = None,
) -> list[Finding]:
    """Audit a single Python source string according to its repo-relative path."""
    del services_data  # reserved for future cross-checks
    is_component = rel_path.startswith(f"{COMPONENT_REL}/")
    is_test = rel_path.startswith(f"{TESTS_REL}/")
    if not is_component and not is_test:
        return []
    if is_test and _tree is None and not _test_source_may_have_findings(source):
        return []

    if _tree is not None:
        tree = _tree
    else:
        try:
            tree = ast.parse(source, filename=rel_path)
        except SyntaxError as err:
            return [
                Finding(
                    rule="FRENCK-STY-04",
                    path=rel_path,
                    line=err.lineno or 1,
                    message=f"SyntaxError: {err.msg}",
                )
            ]

    lines = source.splitlines()
    findings: list[Finding] = []
    extra_noqa: dict[int, Sequence[str]] = {}

    if is_component:
        idx = code_index
        if idx is None:
            idx = RepoCodeIndex()
            _index_module_into(tree, idx)
        all_nodes = list(ast.walk(tree))
        _audit_entity_rules(rel_path, source, tree, all_nodes, idx, strings_data, icons_data, findings)
        _audit_config_and_lifecycle_rules(rel_path, source, tree, all_nodes, idx, strings_data, findings)
        _audit_logging_and_exceptions(rel_path, source, tree, all_nodes, idx, strings_data, findings)
        _audit_diagnostics_rule(rel_path, tree, all_nodes, findings)
        _audit_privileged_services_python(rel_path, source, all_nodes, findings)
        _audit_style_async_security_rules(rel_path, source, lines, tree, all_nodes, findings, extra_noqa)
    elif is_test:
        _audit_test_rules(rel_path, tree, findings)

    return _filter_noqa(findings, lines, extra_noqa)


# ---------------------------------------------------------------------------
# Tier B: Translations (strings.json) — FRENCK-TRN-01, TRN-02, TRN-03
# ---------------------------------------------------------------------------


def _count_non_glossary_title_case_words(label: str) -> list[str]:
    """Return non-allowlisted Title-Case words in a short UI label (excluding segment starts)."""
    # Strip placeholders like {name} and parenthetical notes like (Optional)
    cleaned = re.sub(r"\{[^}]+\}", " ", label)
    # Split on clause/segment separators where a fresh capital word is normal
    segments = re.split(r"[:—–/|→\n]|\s+-\s+|\(", cleaned)
    offenders: list[str] = []
    word_re = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ0-9_+-]*")
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        words = word_re.findall(seg)
        # Skip the first word of each segment (Sentence Case capitalizes segment start)
        for w in words[1:]:
            if w in MYHOME_SENTENCE_CASE_GLOSSARY:
                continue
            # Also allow singular/plural or hyphenated glossary compounds
            if "-" in w and all(
                part in MYHOME_SENTENCE_CASE_GLOSSARY or part.islower()
                for part in w.split("-")
            ):
                continue
            # Skip ALL-CAPS acronyms (handled separately) and short <=2-char tokens
            if w.isupper() or len(w) <= 2:
                continue
            if w[0].isupper() and any(ch.islower() for ch in w[1:]):
                offenders.append(w)
    return offenders


def _is_short_ui_label_path(path: tuple[str, ...]) -> bool:
    """Return True if a ``strings.json`` path represents a short UI label."""
    if not path:
        return False
    # Exclude top-level integration title and flow_title / device_automation subtypes
    if path in {("title",), ("config", "flow_title")}:
        return False
    if path[0] == "device_automation":
        return False
    if path[0] == "exceptions":
        return False
    leaf = path[-1]
    parent = path[-2] if len(path) >= 2 else ""
    if leaf in {"title", "name", "entry_type"}:
        # Exclude repair issue top-level titles (often full descriptive clauses with {name}: ...)
        if path[0] == "issues" and len(path) == 3 and leaf == "title":
            return False
        return True
    if parent in {"initiate_flow", "menu_options"}:
        return True
    if len(path) >= 3 and path[0] == "selector" and parent == "options":
        return True
    return False


def audit_strings_json(
    rel_path: str,
    data: Mapping[str, Any],
    raw_text: str = "",
) -> list[Finding]:
    """Audit ``strings.json`` for FRENCK-TRN-01, FRENCK-TRN-02, and FRENCK-TRN-03."""
    findings: list[Finding] = []
    line_map = index_json_lines(raw_text) if raw_text else {}

    def _line_for(path: tuple[str, ...]) -> int:
        return line_map.get(path, 1)

    def _walk(obj: Any, path: tuple[str, ...]) -> None:
        if isinstance(obj, Mapping):
            # FRENCK-TRN-01: Zero {placeholder} in async_show_menu step titles (PR #1083)
            if "menu_options" in obj and isinstance(obj.get("title"), str):
                slots = _extract_placeholders_from_message(obj["title"])
                if slots:
                    findings.append(
                        Finding(
                            rule="FRENCK-TRN-01",
                            path=rel_path,
                            line=_line_for((*path, "title")),
                            message=(
                                f"Menu step '{'.'.join(path)}' title must not contain "
                                f"placeholders ({', '.join(sorted(slots))}); HA Frontend "
                                "IntlMessageFormat crashes on placeholders in menu titles"
                            ),
                        )
                    )
            for k, v in obj.items():
                _walk(v, (*path, str(k)))
        elif isinstance(obj, str):
            leaf = path[-1] if path else ""
            parent = path[-2] if len(path) >= 2 else ""

            # FRENCK-TRN-02: Unbackticked *<digits>...## strictly in Markdown-rendered keys
            if leaf == "description" or parent == "data_description":
                without_backticks = re.sub(r"`[^`]*`", "", obj)
                m = OWN_FRAME_RE.search(without_backticks)
                if m is not None:
                    findings.append(
                        Finding(
                            rule="FRENCK-TRN-02",
                            path=rel_path,
                            line=_line_for(path),
                            message=(
                                f"OpenWebNet frame '{m.group(0)}' in Markdown key "
                                f"'{'.'.join(path)}' must be wrapped in backticks"
                            ),
                        )
                    )

            # FRENCK-TRN-03: Sentence Case on short UI labels (>=2 non-allowlisted Title-Case tokens)
            if _is_short_ui_label_path(path):
                offenders = _count_non_glossary_title_case_words(obj)
                if len(offenders) >= 2:
                    findings.append(
                        Finding(
                            rule="FRENCK-TRN-03",
                            path=rel_path,
                            line=_line_for(path),
                            message=(
                                f"Short UI label '{'.'.join(path)}' uses Title Case "
                                f"({', '.join(offenders[:4])}); use Sentence Case"
                            ),
                        )
                    )

    _walk(data, ())
    return findings


# ---------------------------------------------------------------------------
# Tier B: Services Parity & Target Integration — FRENCK-SVC-01
# ---------------------------------------------------------------------------


def _norm_ws(text: str) -> str:
    return " ".join(str(text).split())


def audit_services_yaml(
    rel_path: str,
    services_data: Mapping[str, Any],
    strings_data: Mapping[str, Any],
    raw_text: str = "",
) -> list[Finding]:
    """Audit ``services.yaml`` ↔ ``strings.json['services']`` parity and target integration."""
    del raw_text
    findings: list[Finding] = []
    st_services = strings_data.get("services") if isinstance(strings_data, Mapping) else {}
    if not isinstance(st_services, Mapping):
        st_services = {}

    key_lines: dict[str, int] = getattr(services_data, "key_lines", {})

    for svc_name, svc_def in services_data.items():
        if not isinstance(svc_def, Mapping):
            continue
        svc_line = key_lines.get(svc_name, getattr(svc_def, "line", 1))
        svc_key_lines: dict[str, int] = getattr(svc_def, "key_lines", {})

        # 1. target.entity must specify integration: myhome
        target = svc_def.get("target")
        if isinstance(target, Mapping) and "entity" in target:
            ent_target = target["entity"]
            entries = ent_target if isinstance(ent_target, list) else [ent_target]
            for entry in entries:
                if isinstance(entry, Mapping) and entry.get("integration") != "myhome":
                    t_line = svc_key_lines.get("target", svc_line)
                    findings.append(
                        Finding(
                            rule="FRENCK-SVC-01",
                            path=rel_path,
                            line=t_line,
                            message=f"Service '{svc_name}' target.entity must specify `integration: myhome`",
                        )
                    )

        # 2. services.yaml <-> strings.json['services'] description & field parity
        st_svc = st_services.get(svc_name)
        if not isinstance(st_svc, Mapping):
            continue

        for attr in ("name", "description"):
            y_val = svc_def.get(attr)
            s_val = st_svc.get(attr)
            if isinstance(y_val, str) and isinstance(s_val, str):
                if _norm_ws(y_val) != _norm_ws(s_val):
                    findings.append(
                        Finding(
                            rule="FRENCK-SVC-01",
                            path=rel_path,
                            line=svc_key_lines.get(attr, svc_line),
                            message=(
                                f"Service '{svc_name}' {attr} in services.yaml differs from "
                                "strings.json['services']"
                            ),
                        )
                    )

        y_fields = svc_def.get("fields")
        s_fields = st_svc.get("fields")
        if isinstance(y_fields, Mapping) and isinstance(s_fields, Mapping):
            f_key_lines: dict[str, int] = getattr(y_fields, "key_lines", {})
            for fname, fdef in y_fields.items():
                sfdef = s_fields.get(fname)
                if not (isinstance(fdef, Mapping) and isinstance(sfdef, Mapping)):
                    continue
                f_inner_lines: dict[str, int] = getattr(fdef, "key_lines", {})
                f_line = f_key_lines.get(fname, svc_line)
                for attr in ("name", "description"):
                    yv = fdef.get(attr)
                    sv = sfdef.get(attr)
                    if isinstance(yv, str) and isinstance(sv, str):
                        if _norm_ws(yv) != _norm_ws(sv):
                            findings.append(
                                Finding(
                                    rule="FRENCK-SVC-01",
                                    path=rel_path,
                                    line=f_inner_lines.get(attr, f_line),
                                    message=(
                                        f"Service '{svc_name}' field '{fname}' {attr} in "
                                        "services.yaml differs from strings.json['services']"
                                    ),
                                )
                            )

    return findings


# ---------------------------------------------------------------------------
# Tier B: Blueprint YAML — FRENCK-TRN-05 & FRENCK-TRN-03
# ---------------------------------------------------------------------------


def audit_blueprint_yaml(rel_path: str, raw_text: str) -> list[Finding]:
    """Audit an automation/script blueprint YAML file for FRENCK-TRN-05 & FRENCK-TRN-03."""
    findings: list[Finding] = []
    try:
        doc = load_yaml_with_lines(raw_text)
    except yaml.YAMLError as err:
        return [
            Finding(
                rule="FRENCK-TRN-05",
                path=rel_path,
                line=1,
                message=f"Invalid blueprint YAML: {err}",
            )
        ]

    if not isinstance(doc, Mapping):
        return findings

    top_key_lines: dict[str, int] = getattr(doc, "key_lines", {})

    # 1. Legacy top-level singular keys: trigger / condition / action
    for singular, plural in (
        ("trigger", "triggers"),
        ("condition", "conditions"),
        ("action", "actions"),
    ):
        if singular in doc:
            findings.append(
                Finding(
                    rule="FRENCK-TRN-05",
                    path=rel_path,
                    line=top_key_lines.get(singular, 1),
                    message=f"Blueprint uses legacy singular `{singular}:`; use HA 2024.10+ plural `{plural}:`",
                )
            )

    # 2. Recursively detect legacy `- platform:` inside trigger lists and wait_for_trigger
    def _walk_triggers(obj: Any, *, in_trigger_list: bool = False) -> None:
        if isinstance(obj, Mapping):
            kl: dict[str, int] = getattr(obj, "key_lines", {})
            if in_trigger_list and "platform" in obj:
                findings.append(
                    Finding(
                        rule="FRENCK-TRN-05",
                        path=rel_path,
                        line=kl.get("platform", getattr(obj, "line", 1)),
                        message="Blueprint trigger uses legacy `platform:` key; use HA 2024.10+ `trigger:`",
                    )
                )
            for k, v in obj.items():
                if k in {"trigger", "triggers", "wait_for_trigger"}:
                    _walk_triggers(v, in_trigger_list=True)
                else:
                    _walk_triggers(v, in_trigger_list=False)
        elif isinstance(obj, list):
            for item in obj:
                _walk_triggers(item, in_trigger_list=in_trigger_list)

    _walk_triggers(doc)

    # 3. Unguarded Jinja `| int` / `| float` / `| bool` filters without defaults
    # Scan scalar string values with a monotonic (line, col) cursor across each scalar's raw YAML span
    # so folded (`>` / `>-`), literal (`|` / `|-`), same-line, and consecutive-line matches are exact.
    raw_lines = raw_text.splitlines()

    def _walk_jinja(obj: Any) -> None:
        if isinstance(obj, Mapping):
            for v in obj.values():
                _walk_jinja(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk_jinja(item)
        elif isinstance(obj, str) and ("{{" in obj or "{%" in obj):
            base_line: int = getattr(obj, "line", 1)
            end_line: int = getattr(obj, "end_line", base_line)
            search_line = max(1, base_line)
            search_col: int = getattr(obj, "col", 0)
            for blk in JINJA_BLOCK_RE.finditer(obj):
                blk_text = blk.group(0)
                for m in UNGUARDED_JINJA_FILTER_RE.finditer(blk_text):
                    exact_line, search_line, search_col = _find_yaml_filter_line(
                        raw_lines,
                        search_line,
                        search_col,
                        end_line,
                        m.group(0),
                        m.group(1),
                    )
                    filter_name = m.group(1)
                    default_example = "false" if filter_name == "bool" else "0"
                    findings.append(
                        Finding(
                            rule="FRENCK-TRN-05",
                            path=rel_path,
                            line=exact_line,
                            message=(
                                f"Jinja filter `| {filter_name}` in blueprint must provide an "
                                f"explicit default (e.g. `| {filter_name}({default_example})`)"
                            ),
                        )
                    )

    _walk_jinja(doc)

    # 4. FRENCK-TRN-03: Sentence Case on blueprint name and input.*.name
    bp = doc.get("blueprint")
    if isinstance(bp, Mapping):
        bp_kl: dict[str, int] = getattr(bp, "key_lines", {})
        bp_name = bp.get("name")
        if isinstance(bp_name, str):
            offenders = _count_non_glossary_title_case_words(bp_name)
            if len(offenders) >= 2:
                findings.append(
                    Finding(
                        rule="FRENCK-TRN-03",
                        path=rel_path,
                        line=bp_kl.get("name", 1),
                        message=(
                            f"Blueprint name uses Title Case ({', '.join(offenders[:4])}); "
                            "use Sentence Case"
                        ),
                    )
                )
        inputs = bp.get("input")
        if isinstance(inputs, Mapping):
            in_kl: dict[str, int] = getattr(inputs, "key_lines", {})
            for inp_key, inp_def in inputs.items():
                if isinstance(inp_def, Mapping) and isinstance(inp_def.get("name"), str):
                    inp_inner_kl: dict[str, int] = getattr(inp_def, "key_lines", {})
                    offenders = _count_non_glossary_title_case_words(inp_def["name"])
                    if len(offenders) >= 2:
                        findings.append(
                            Finding(
                                rule="FRENCK-TRN-03",
                                path=rel_path,
                                line=inp_inner_kl.get("name", in_kl.get(inp_key, 1)),
                                message=(
                                    f"Blueprint input '{inp_key}' name uses Title Case "
                                    f"({', '.join(offenders[:4])}); use Sentence Case"
                                ),
                            )
                        )

    return findings


def _find_yaml_filter_line(
    raw_lines: Sequence[str],
    search_line: int,
    search_col: int,
    end_line: int,
    token: str,
    filter_name: str,
) -> tuple[int, int, int]:
    """Locate ``token`` forward within ``[search_line, end_line]`` and advance cursor."""
    if not raw_lines:
        return 1, 1, 0
    max_ln = min(len(raw_lines), max(search_line, end_line))
    start_ln = max(1, min(search_line, max_ln))

    for ln in range(start_ln, max_ln + 1):
        col_from = search_col if ln == start_ln else 0
        pos = raw_lines[ln - 1].find(token, col_from)
        if pos != -1:
            return ln, ln, pos + len(token)

    # Fallback for whitespace differences across folded lines (e.g. `|  int`)
    fallback_re = re.compile(rf"\|\s*{re.escape(filter_name)}\b")
    for ln in range(start_ln, max_ln + 1):
        col_from = search_col if ln == start_ln else 0
        m = fallback_re.search(raw_lines[ln - 1], col_from)
        if m is not None:
            return ln, ln, m.end()

    return start_ln, start_ln, search_col


# ---------------------------------------------------------------------------
# Tier B: Sink-Aware JS `.innerHTML` & `_showBanner` XSS Auditor (FRENCK-STY-07)
# ---------------------------------------------------------------------------


def _extract_js_template_literal(text: str, backtick_pos: int) -> tuple[str, int] | None:
    """Parse a JS template literal starting at ``backtick_pos``, handling nested ``${...}``."""
    n = len(text)
    if backtick_pos >= n or text[backtick_pos] != "`":
        return None
    i = backtick_pos + 1
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            return text[backtick_pos + 1 : i], i + 1
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            # Skip balanced braces inside ${...}
            depth = 1
            i += 2
            while i < n and depth > 0:
                c = text[i]
                if c == "\\":
                    i += 2
                    continue
                if c in ('"', "'"):
                    q = c
                    i += 1
                    while i < n and text[i] != q:
                        if text[i] == "\\":
                            i += 2
                        else:
                            i += 1
                    i += 1
                    continue
                if c == "`":
                    nested = _extract_js_template_literal(text, i)
                    if nested is None:
                        return None
                    i = nested[1]
                    continue
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                i += 1
            continue
        i += 1
    return None


def _extract_template_interpolations(template_body: str, base_offset: int) -> list[tuple[str, int]]:
    """Return ``(expr_text, abs_char_offset)`` for every ``${...}`` in a JS template body."""
    results: list[tuple[str, int]] = []
    n = len(template_body)
    i = 0
    while i < n:
        ch = template_body[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$" and i + 1 < n and template_body[i + 1] == "{":
            expr_start = i + 2
            depth = 1
            i = expr_start
            while i < n and depth > 0:
                c = template_body[i]
                if c == "\\":
                    i += 2
                    continue
                if c in ('"', "'"):
                    q = c
                    i += 1
                    while i < n and template_body[i] != q:
                        if template_body[i] == "\\":
                            i += 2
                        else:
                            i += 1
                    i += 1
                    continue
                if c == "`":
                    nested = _extract_js_template_literal(template_body, i)
                    if nested is None:
                        break
                    i = nested[1]
                    continue
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        expr = template_body[expr_start:i].strip()
                        results.append((expr, base_offset + expr_start))
                        i += 1
                        break
                i += 1
            continue
        i += 1
    return results


_JS_SIMPLE_STRING_RE: Final = re.compile(r'^(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')$')
_JS_SAFE_CSS_HELPER_RE: Final = re.compile(
    r"^(?:this\._getWhoClass|this\._getWhoBadgeStyle)\s*\("
)
_JS_ESCAPE_CALL_RE: Final = re.compile(r"^(?:this\.)?_escapeHtml\s*\(")
_JS_NUMERIC_EXPR_RE: Final = re.compile(
    r"^(?:\d+(?:\.\d+)?|[A-Za-z_$][\w$.]*\.length|Number\([^)]+\))$"
)
_JS_LITERAL_TERNARY_RE: Final = re.compile(
    r"^[^?]+\?\s*(?P<t>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')\s*:\s*(?P<f>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')$"
)


def _is_safe_js_interpolation(
    expr: str, safe_html_vars: set[str], safe_css_vars: set[str]
) -> bool:
    expr = expr.strip()
    if not expr:
        return True
    if _JS_ESCAPE_CALL_RE.match(expr):
        return True
    if _JS_NUMERIC_EXPR_RE.match(expr):
        return True
    if _JS_SIMPLE_STRING_RE.match(expr):
        return True
    if _JS_LITERAL_TERNARY_RE.match(expr):
        return True
    if expr in safe_html_vars or expr in safe_css_vars:
        return True
    return False


def audit_js_source(rel_path: str, raw_text: str) -> list[Finding]:
    """Sink-aware JS ``.innerHTML`` & ``_showBanner`` XSS audit (FRENCK-STY-07)."""
    findings: list[Finding] = []
    if not raw_text:
        return findings

    def _offset_to_line(offset: int) -> int:
        return raw_text[:offset].count("\n") + 1

    # 1. Analyze local `*Class` / `*Style` variables (verified safe if only assigned string literals / safe helpers)
    safe_css_vars: set[str] = set()
    unsafe_css_vars: set[str] = set()
    css_assign_re = re.compile(
        r"(?:\b(?:const|let|var)\s+)?\b([A-Za-z_$]\w*(?:Class|Style))\s*(?:\+=|=)\s*([^;\n]+)"
    )
    for m in css_assign_re.finditer(raw_text):
        var_name = m.group(1)
        rhs = m.group(2).strip()
        if (
            _JS_SIMPLE_STRING_RE.match(rhs)
            or _JS_LITERAL_TERNARY_RE.match(rhs)
            or _JS_SAFE_CSS_HELPER_RE.match(rhs)
        ):
            safe_css_vars.add(var_name)
        else:
            unsafe_css_vars.add(var_name)
    safe_css_vars -= unsafe_css_vars

    # 2. Analyze `*Html` variables (e.g. whoOptionsHtml, refHtml, modelsHtml):
    #    Safe ONLY if all template literals / expressions assigned to them escape dynamic values.
    safe_html_vars: set[str] = set()
    unsafe_html_vars: set[str] = set()
    html_assign_re = re.compile(
        r"(?:\b(?:const|let|var)\s+)?\b([A-Za-z_$]\w*Html)\s*(?:\+=|=)\s*"
    )
    for m in html_assign_re.finditer(raw_text):
        var_name = m.group(1)
        rhs_start = m.end()
        # Extract up to statement terminator `;`
        stmt_end = raw_text.find(";", rhs_start)
        rhs_chunk = raw_text[rhs_start:stmt_end] if stmt_end != -1 else raw_text[rhs_start : rhs_start + 300]
        # Verify every template literal inside rhs_chunk has only safe interpolations
        all_safe = True
        pos = 0
        while pos < len(rhs_chunk):
            bt = rhs_chunk.find("`", pos)
            if bt == -1:
                break
            parsed = _extract_js_template_literal(rhs_chunk, bt)
            if parsed is None:
                all_safe = False
                break
            body, next_pos = parsed
            for expr, _ in _extract_template_interpolations(body, 0):
                if not _is_safe_js_interpolation(expr, safe_html_vars, safe_css_vars):
                    # Also allow safe `.join("")` of mapped escaped templates
                    if not (
                        _JS_ESCAPE_CALL_RE.search(expr)
                        or expr.endswith(".join(\"\")")
                        or expr.endswith(".join('')")
                    ):
                        all_safe = False
            pos = next_pos
        if all_safe:
            safe_html_vars.add(var_name)
        else:
            unsafe_html_vars.add(var_name)
    safe_html_vars -= unsafe_html_vars

    # Find `_showBanner(...)` method definition range so `banner.innerHTML = html;` inside it
    # is delegated to auditing every `_showBanner(...)` call site!
    show_banner_def_span: tuple[int, int] | None = None
    m_def = re.search(r"\b_showBanner\s*\([^)]*\)\s*\{", raw_text)
    if m_def is not None:
        brace_start = m_def.end() - 1
        depth = 1
        i = brace_start + 1
        while i < len(raw_text) and depth > 0:
            if raw_text[i] == "{":
                depth += 1
            elif raw_text[i] == "}":
                depth -= 1
            i += 1
        show_banner_def_span = (brace_start, i)

    # 3. Audit every `.innerHTML = <rhs>` sink
    innerhtml_re = re.compile(r"\.innerHTML\s*(?:\+=|=)\s*")
    for m in innerhtml_re.finditer(raw_text):
        pos = m.start()
        rhs_start = m.end()
        if (
            show_banner_def_span is not None
            and show_banner_def_span[0] <= pos <= show_banner_def_span[1]
            and re.match(r"html\s*;", raw_text[rhs_start:])
        ):
            continue
        if rhs_start >= len(raw_text):
            continue
        ch = raw_text[rhs_start]
        if ch == "`":
            parsed = _extract_js_template_literal(raw_text, rhs_start)
            if parsed is None:
                continue
            body, _ = parsed
            for expr, abs_off in _extract_template_interpolations(body, rhs_start + 1):
                if not _is_safe_js_interpolation(expr, safe_html_vars, safe_css_vars):
                    findings.append(
                        Finding(
                            rule="FRENCK-STY-07",
                            path=rel_path,
                            line=_offset_to_line(abs_off),
                            message=(
                                f"Unescaped interpolation `${{{expr}}}` in `.innerHTML` sink; "
                                "wrap with `this._escapeHtml(...)` or use `.textContent`"
                            ),
                        )
                    )
        elif ch in ('"', "'"):
            # Static quoted string literal — safe unless concatenated with `+`
            q = ch
            j = rhs_start + 1
            while j < len(raw_text) and raw_text[j] != q:
                j += 2 if raw_text[j] == "\\" else 1
            after_str = raw_text[j + 1 : j + 20].lstrip()
            if after_str.startswith("+"):
                findings.append(
                    Finding(
                        rule="FRENCK-STY-07",
                        path=rel_path,
                        line=_offset_to_line(pos),
                        message="Dynamic string concatenation assigned to `.innerHTML`; use `.textContent` or `this._escapeHtml(...)`",
                    )
                )
        else:
            # Direct variable/expression assigned to .innerHTML = expr
            semi = raw_text.find(";", rhs_start)
            nl = raw_text.find("\n", rhs_start)
            end = min(x for x in (semi, nl, len(raw_text)) if x != -1)
            rhs_expr = raw_text[rhs_start:end].strip()
            if not _is_safe_js_interpolation(rhs_expr, safe_html_vars, safe_css_vars):
                findings.append(
                    Finding(
                        rule="FRENCK-STY-07",
                        path=rel_path,
                        line=_offset_to_line(pos),
                        message=(
                            f"Unverified expression `{rhs_expr}` assigned directly to `.innerHTML`; "
                            "escape with `this._escapeHtml(...)` or use `.textContent`"
                        ),
                    )
                )

    # 4. Audit every `this._showBanner(className, htmlArg, ...)` call site
    show_banner_call_re = re.compile(r"\bthis\._showBanner\s*\(")
    for m in show_banner_call_re.finditer(raw_text):
        # Skip the first argument (className) to reach the second argument (html)
        i = m.end()
        n = len(raw_text)
        paren_depth = 1
        arg_idx = 0
        arg2_start: int | None = None
        while i < n and paren_depth > 0:
            c = raw_text[i]
            if c in ('"', "'"):
                q = c
                i += 1
                while i < n and raw_text[i] != q:
                    i += 2 if raw_text[i] == "\\" else 1
                i += 1
                continue
            if c == "`":
                if arg_idx == 1 and arg2_start is not None:
                    parsed = _extract_js_template_literal(raw_text, i)
                    if parsed is not None:
                        body, next_i = parsed
                        for expr, abs_off in _extract_template_interpolations(body, i + 1):
                            if not _is_safe_js_interpolation(expr, safe_html_vars, safe_css_vars):
                                findings.append(
                                    Finding(
                                        rule="FRENCK-STY-07",
                                        path=rel_path,
                                        line=_offset_to_line(abs_off),
                                        message=(
                                            f"Unescaped interpolation `${{{expr}}}` passed to "
                                            "`this._showBanner(...)` HTML sink"
                                        ),
                                    )
                                )
                        i = next_i
                        arg2_start = None
                        continue
                parsed = _extract_js_template_literal(raw_text, i)
                if parsed is None:
                    break
                i = parsed[1]
                continue
            if c == "(":
                paren_depth += 1
            elif c == ")":
                paren_depth -= 1
                if paren_depth == 0 and arg_idx == 1 and arg2_start is not None:
                    arg2_expr = raw_text[arg2_start:i].strip()
                    if arg2_expr and not _is_safe_js_interpolation(
                        arg2_expr, safe_html_vars, safe_css_vars
                    ):
                        findings.append(
                            Finding(
                                rule="FRENCK-STY-07",
                                path=rel_path,
                                line=_offset_to_line(arg2_start),
                                message=(
                                    f"Unverified HTML argument `{arg2_expr}` passed to `this._showBanner(...)`"
                                ),
                            )
                        )
            elif c == "," and paren_depth == 1:
                if arg_idx == 1 and arg2_start is not None:
                    arg2_expr = raw_text[arg2_start:i].strip()
                    if arg2_expr and not _is_safe_js_interpolation(
                        arg2_expr, safe_html_vars, safe_css_vars
                    ):
                        findings.append(
                            Finding(
                                rule="FRENCK-STY-07",
                                path=rel_path,
                                line=_offset_to_line(arg2_start),
                                message=(
                                    f"Unverified HTML argument `{arg2_expr}` passed to `this._showBanner(...)`"
                                ),
                            )
                        )
                    arg2_start = None
                arg_idx += 1
                if arg_idx == 1:
                    arg2_start = i + 1
            i += 1

    return findings


# ---------------------------------------------------------------------------
# Tier B: Whole-Tree Auditor
# ---------------------------------------------------------------------------


_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "fixtures", "golden"}
)


def _fast_scan_files(root: Path, suffixes: tuple[str, ...]) -> list[Path]:
    """Fast recursive directory scan skipping cache and fixture directories."""
    if not root.is_dir():
        return []
    out: list[Path] = []
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in _SKIP_DIRS:
                            stack.append(Path(entry.path))
                    elif entry.name.endswith(suffixes):
                        out.append(Path(entry.path))
        except OSError:
            continue
    out.sort()
    return out


def _audit_test_file_batch(items: Sequence[tuple[str, Path]]) -> list[Finding]:
    """Read and audit a slice of test files (top-level worker for fork pool)."""
    out: list[Finding] = []
    for rel, path in items:
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        out.extend(audit_python_source(rel, source))
    return out


def audit_tree(repo_root: Path) -> list[Finding]:
    """Audit the full working tree under ``repo_root`` against all Tier B rules."""
    findings: list[Finding] = []
    comp_dir = repo_root / COMPONENT_REL
    strings_path = comp_dir / "strings.json"
    icons_path = comp_dir / "icons.json"
    services_path = comp_dir / "services.yaml"

    # Fast directory discovery up front
    comp_py_files = _fast_scan_files(comp_dir, (".py",))
    js_files = _fast_scan_files(repo_root / FRONTEND_REL, (".js",))
    bp_files = _fast_scan_files(repo_root / BLUEPRINTS_REL, (".yaml", ".yml"))
    test_py_files = _fast_scan_files(repo_root / TESTS_REL, (".py",))

    # On single-threaded POSIX runs (CLI / CI), overlap test-file auditing in forked workers
    # while the main process audits component/JSON/YAML/JS files (never forks if multithreaded).
    test_futures: list[Any] = []
    pool_ctx: ProcessPoolExecutor | None = None
    use_fork_pool = (
        os.name == "posix"
        and threading.active_count() == 1
        and len(test_py_files) >= 40
        and (os.cpu_count() or 1) >= 2
    )
    if use_fork_pool:
        n_workers = min(4, os.cpu_count() or 2)
        test_items = [(p.relative_to(repo_root).as_posix(), p) for p in test_py_files]
        chunks = [test_items[i::n_workers] for i in range(n_workers) if test_items[i::n_workers]]
        pool_ctx = ProcessPoolExecutor(
            max_workers=len(chunks),
            mp_context=multiprocessing.get_context("fork"),
        )
        test_futures = [pool_ctx.submit(_audit_test_file_batch, chunk) for chunk in chunks]

    try:
        strings_raw = ""
        strings_data: dict[str, Any] = {}
        if strings_path.is_file():
            strings_raw = strings_path.read_text(encoding="utf-8")
            try:
                loaded = json.loads(strings_raw)
                if isinstance(loaded, dict):
                    strings_data = loaded
            except json.JSONDecodeError as err:
                findings.append(
                    Finding(
                        rule="FRENCK-TRN-01",
                        path=f"{COMPONENT_REL}/strings.json",
                        line=err.lineno,
                        message=f"Invalid JSON in strings.json: {err.msg}",
                    )
                )

        icons_data: dict[str, Any] = {}
        if icons_path.is_file():
            try:
                loaded_ic = json.loads(icons_path.read_text(encoding="utf-8"))
                if isinstance(loaded_ic, dict):
                    icons_data = loaded_ic
            except json.JSONDecodeError:
                pass

        services_raw = ""
        services_data: dict[str, Any] = {}
        if services_path.is_file():
            services_raw = services_path.read_text(encoding="utf-8")
            try:
                loaded_svc = load_yaml_with_lines(services_raw)
                if isinstance(loaded_svc, dict):
                    services_data = loaded_svc
            except yaml.YAMLError as err:
                findings.append(
                    Finding(
                        rule="FRENCK-SVC-01",
                        path=f"{COMPONENT_REL}/services.yaml",
                        line=1,
                        message=f"Invalid YAML in services.yaml: {err}",
                    )
                )

        # 1. strings.json rules
        if strings_data:
            findings.extend(
                audit_strings_json(
                    f"{COMPONENT_REL}/strings.json", strings_data, raw_text=strings_raw
                )
            )

        # 2. services.yaml parity & target.entity integration
        if services_data:
            findings.extend(
                audit_services_yaml(
                    f"{COMPONENT_REL}/services.yaml",
                    services_data,
                    strings_data,
                    raw_text=services_raw,
                )
            )

        # 3. Read component / JS / blueprint (+ test files if not using fork pool)
        read_paths = [*comp_py_files, *js_files, *bp_files]
        if not use_fork_pool:
            read_paths.extend(test_py_files)
        contents: dict[Path, str] = {}
        if read_paths:
            with ThreadPoolExecutor(max_workers=8) as tpool:
                texts = list(tpool.map(lambda p: p.read_text(encoding="utf-8"), read_paths))
            contents = dict(zip(read_paths, texts, strict=True))

        if comp_py_files:
            code_index = RepoCodeIndex()
            parsed_comp: list[tuple[str, str, ast.Module | None]] = []
            for py_file in comp_py_files:
                rel = py_file.relative_to(repo_root).as_posix()
                source = contents[py_file]
                try:
                    tree = ast.parse(source, filename=rel)
                except SyntaxError:
                    parsed_comp.append((rel, source, None))
                    continue
                _index_module_into(tree, code_index)
                parsed_comp.append((rel, source, tree))

            for rel, source, tree in parsed_comp:
                findings.extend(
                    audit_python_source(
                        rel,
                        source,
                        strings_data=strings_data,
                        icons_data=icons_data,
                        services_data=services_data,
                        code_index=code_index,
                        _tree=tree,
                    )
                )

        # 4. Frontend JS files
        for js_file in js_files:
            rel = js_file.relative_to(repo_root).as_posix()
            findings.extend(audit_js_source(rel, contents[js_file]))

        # 5. Blueprints YAML files
        for bp_file in bp_files:
            rel = bp_file.relative_to(repo_root).as_posix()
            findings.extend(audit_blueprint_yaml(rel, contents[bp_file]))

        # 6. Test Python files
        if use_fork_pool:
            for fut in test_futures:
                findings.extend(fut.result())
        else:
            for py_file in test_py_files:
                rel = py_file.relative_to(repo_root).as_posix()
                findings.extend(audit_python_source(rel, contents[py_file]))
    finally:
        if pool_ctx is not None:
            pool_ctx.shutdown(wait=True)

    findings.sort(key=lambda f: (f.rule, f.path, f.line, f.message))
    return findings


# ---------------------------------------------------------------------------
# Baseline Ratchet (Monotonically Decreasing)
# ---------------------------------------------------------------------------


def load_baseline(path: Path) -> dict[str, dict[str, int]]:
    """Load per-``(rule, path)`` ceiling counts from ``frenck_baseline.json``."""
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    rules = raw.get("rules", {}) if isinstance(raw, dict) else {}
    out: dict[str, dict[str, int]] = {}
    if isinstance(rules, dict):
        for rule_id, file_map in rules.items():
            if isinstance(file_map, dict):
                out[str(rule_id)] = {
                    str(p): int(c) for p, c in file_map.items() if int(c) > 0
                }
    return out


def save_baseline(
    path: Path,
    findings: Sequence[Finding],
    *,
    init: bool = False,
) -> dict[str, Any]:
    """Write ``frenck_baseline.json``.

    Strictly monotonic when ``init=False`` and the file already exists: lowers
    any existing count that dropped, removes zero-count entries, and NEVER
    raises an existing ceiling or introduces unbaselined rules/files.
    """
    current: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for f in findings:
        if f.severity != "error":
            continue
        current[f.rule][f.path] += 1

    if not init and path.is_file():
        existing = load_baseline(path)
        merged: dict[str, dict[str, int]] = {}
        for rule_id, file_map in existing.items():
            kept_files: dict[str, int] = {}
            for rel_path, ceiling in file_map.items():
                now_count = current.get(rule_id, {}).get(rel_path, 0)
                new_val = min(ceiling, now_count)
                if new_val > 0:
                    kept_files[rel_path] = new_val
            if kept_files:
                merged[rule_id] = dict(sorted(kept_files.items()))
        rules_payload = dict(sorted(merged.items()))
    else:
        rules_payload = {
            rule_id: dict(sorted(file_map.items()))
            for rule_id, file_map in sorted(current.items())
            if file_map
        }

    total = sum(
        count for file_map in rules_payload.values() for count in file_map.values()
    )
    payload: dict[str, Any] = {
        "_comment": (
            "Monotonically decreasing @frenck violation ceiling per (rule, file). "
            "Lower via `python scripts/verify_frenck_standards.py --update-baseline`; never raise."
        ),
        "total": total,
        "rules": rules_payload,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def evaluate_baseline(
    findings: Sequence[Finding],
    baseline: Mapping[str, Mapping[str, int]],
) -> tuple[list[Finding], list[Finding]]:
    """Split error findings into ``(regressions, baselined)`` against ceilings.

    Any omitted rule or new file has an implicit ceiling of ``0``.
    """
    grouped: dict[tuple[str, str], list[Finding]] = defaultdict(list)
    for f in findings:
        if f.severity != "error":
            continue
        grouped[(f.rule, f.path)].append(f)

    regressions: list[Finding] = []
    baselined: list[Finding] = []
    for (rule_id, rel_path), items in sorted(grouped.items()):
        ceiling = baseline.get(rule_id, {}).get(rel_path, 0)
        if len(items) <= ceiling:
            baselined.extend(items)
        else:
            baselined.extend(items[:ceiling])
            regressions.extend(items[ceiling:])
    return regressions, baselined


# ---------------------------------------------------------------------------
# Explicit Ruff Execution (No CI-Env Magic)
# ---------------------------------------------------------------------------


def run_ruff_check(
    repo_root: Path, *, require_ruff: bool = False
) -> tuple[bool, str]:
    """Run Ruff on explicit tracked paths, preferring ``sys.executable -m ruff``.

    Never checks ``os.getenv('CI')`` so pytest callers in external conformance
    environments (e.g. OWNd) never break when Ruff is absent.
    """
    targets = [t for t in RUFF_TARGETS if (repo_root / t).exists()]
    if not targets:
        return True, "No Ruff targets present in repo_root"

    cmd: list[str] | None = None
    probe = subprocess.run(
        [sys.executable, "-m", "ruff", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode == 0:
        cmd = [sys.executable, "-m", "ruff", "check", *targets]
    else:
        ruff_bin = shutil.which("ruff")
        if ruff_bin:
            cmd = [ruff_bin, "check", *targets]

    if cmd is None:
        if require_ruff:
            return False, "ruff is required (--require-ruff) but not installed in this environment"
        return True, "ruff not installed; skipped"

    res = subprocess.run(
        cmd,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    output = (res.stdout + "\n" + res.stderr).strip()
    return res.returncode == 0, output


# ---------------------------------------------------------------------------
# High-Level Orchestrator, Reporting & CLI
# ---------------------------------------------------------------------------


def run_audit(
    repo_root: Path,
    *,
    check_tree: bool = False,
    diff_range: str | None = None,
    commit_range: str | None = None,
    allow_merge_commits: bool = False,
    per_commit_ast: bool = False,
    baseline_path: Path | None = None,
    run_ruff: bool = True,
    require_ruff: bool = False,
    update_baseline: bool = False,
    init_baseline: bool = False,
) -> FrenckAuditResult:
    """Execute the requested audit modes and return a structured ``FrenckAuditResult``."""
    result = FrenckAuditResult()
    b_path = baseline_path or (repo_root / DEFAULT_BASELINE_REL)
    git_exe = resolve_git_executable(repo_root) if (diff_range or commit_range) else None

    # Resolve `auto` ranges cleanly
    resolved_commits: str | None = commit_range
    if commit_range == "auto":
        resolved_commits = resolve_auto_commit_range(repo_root, git_exe=git_exe)

    resolved_diff: str | None = diff_range
    if diff_range == "auto":
        resolved_diff = resolve_auto_diff_range(repo_root, git_exe=git_exe)

    # 1. Tree scan (needed for --tree, --diff, --update-baseline, --init-baseline)
    need_tree = check_tree or bool(resolved_diff) or update_baseline or init_baseline
    if need_tree:
        result.tree_findings = audit_tree(repo_root)
        result.warnings.extend(f for f in result.tree_findings if f.severity == "warning")

    if init_baseline or update_baseline:
        save_baseline(b_path, result.tree_findings, init=init_baseline)

    if check_tree:
        baseline = load_baseline(b_path)
        regressions, baselined = evaluate_baseline(result.tree_findings, baseline)
        result.baseline_regressions = regressions
        result.baselined_findings = baselined

    # 2. Net diff (+) line gate: fail on ANY error landing on a `+` line, even in baselined files
    if resolved_diff:
        added_lines = compute_diff_added_lines(repo_root, resolved_diff, git_exe=git_exe)
        for f in result.tree_findings:
            if f.severity != "error":
                continue
            file_lines = added_lines.get(f.path)
            if file_lines and f.line in file_lines:
                result.diff_violations.append(f)

    # 3. Tier A (and optional Tier C) commit history scan
    if resolved_commits:
        cmt_findings = audit_commits(
            repo_root,
            resolved_commits,
            allow_merge_commits=allow_merge_commits,
            per_commit_ast=per_commit_ast,
            git_exe=git_exe,
        )
        for f in cmt_findings:
            if f.severity == "warning":
                result.warnings.append(f)
            else:
                result.commit_violations.append(f)

    # 4. Ruff execution
    if run_ruff or require_ruff:
        ok, output = run_ruff_check(repo_root, require_ruff=require_ruff)
        result.ruff_passed = ok
        result.ruff_output = output

    failed = bool(
        result.baseline_regressions
        or result.diff_violations
        or result.commit_violations
        or (result.ruff_passed is False)
    )
    result.exit_code = 1 if failed else 0
    return result


def format_step_summary_markdown(result: FrenckAuditResult, elapsed_s: float) -> str:
    """Build a concise Markdown summary table for ``$GITHUB_STEP_SUMMARY``."""
    status = "PASS" if result.exit_code == 0 else "FAIL"
    ruff_str = (
        "SKIPPED"
        if result.ruff_passed is None
        else ("PASS" if result.ruff_passed else "FAIL")
    )
    lines = [
        f"## @frenck Standards Audit — **{status}** ({elapsed_s:.2f}s)",
        "",
        "| Gate | Count | Status |",
        "| --- | ---: | --- |",
        f"| Commit History (Tier A / C) | {len(result.commit_violations)} | {'PASS' if not result.commit_violations else 'FAIL'} |",
        f"| Net Diff (+) Violations (Tier B) | {len(result.diff_violations)} | {'PASS' if not result.diff_violations else 'FAIL'} |",
        f"| Baseline Regressions (Tier B) | {len(result.baseline_regressions)} | {'PASS' if not result.baseline_regressions else 'FAIL'} |",
        f"| Baselined Legacy Backlog | {len(result.baselined_findings)} | INFO |",
        f"| Advisory Warnings | {len(result.warnings)} | WARN |",
        f"| Pinned Ruff | — | {ruff_str} |",
        "",
    ]
    all_errors = [
        *result.commit_violations,
        *result.diff_violations,
        *result.baseline_regressions,
    ]
    if all_errors:
        lines.append("### Blocking Violations (first 30)")
        lines.append("")
        for f in all_errors[:30]:
            lines.append(f"- `{f.format_text()}`")
        lines.append("")
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="@frenck-style static, net-diff, and commit-history standards auditor for MyHOME."
    )
    parser.add_argument(
        "--tree",
        action="store_true",
        help="Audit full working tree against all Tier B rules and baseline ceilings.",
    )
    parser.add_argument(
        "--diff",
        metavar="RANGE",
        help="Audit added/modified (+) lines across net diff RANGE (BASE...HEAD, BASE..HEAD, or 'auto').",
    )
    parser.add_argument(
        "--commits",
        metavar="RANGE",
        help="Audit every commit in RANGE (BASE..HEAD or 'auto') for Tier A history hazards.",
    )
    parser.add_argument(
        "--per-commit-ast",
        action="store_true",
        help="Opt-in Tier C: run AST, translation parity, and @frenck rules on every commit snapshot in --commits.",
    )
    parser.add_argument(
        "--allow-merge-commits",
        action="store_true",
        help="Allow non-sync merge commits in --commits.",
    )
    ruff_group = parser.add_mutually_exclusive_group()
    ruff_group.add_argument(
        "--require-ruff",
        action="store_true",
        help="Run Ruff and fail if ruff is not installed or reports violations.",
    )
    ruff_group.add_argument(
        "--no-ruff",
        action="store_true",
        help="Skip Ruff execution.",
    )
    parser.add_argument(
        "--no-annotations",
        action="store_true",
        help="Suppress GitHub Actions ::error / ::warning annotations.",
    )
    parser.add_argument(
        "--step-summary",
        action="store_true",
        help="Append a Markdown audit table to $GITHUB_STEP_SUMMARY when set.",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help=f"Path to baseline JSON (default: <repo-root>/{DEFAULT_BASELINE_REL}).",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Monotonically lower baseline ceilings to current counts (never raises existing ceilings).",
    )
    parser.add_argument(
        "--init-baseline",
        action="store_true",
        help="Initialize/overwrite baseline JSON with all current Tier B error counts.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=DEFAULT_REPO_ROOT,
        help="Repository root directory (defaults to MyHOME repo root).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    repo_root: Path = args.repo_root.resolve()
    baseline_path: Path | None = (
        args.baseline if args.baseline is None or args.baseline.is_absolute() else repo_root / args.baseline
    )

    # Default to --tree if no mode flag was specified
    check_tree = bool(args.tree)
    if not (check_tree or args.diff or args.commits or args.update_baseline or args.init_baseline):
        check_tree = True

    run_ruff = not args.no_ruff
    t0 = time.perf_counter()
    try:
        result = run_audit(
            repo_root,
            check_tree=check_tree,
            diff_range=args.diff,
            commit_range=args.commits,
            allow_merge_commits=args.allow_merge_commits,
            per_commit_ast=args.per_commit_ast,
            baseline_path=baseline_path,
            run_ruff=run_ruff,
            require_ruff=args.require_ruff,
            update_baseline=args.update_baseline,
            init_baseline=args.init_baseline,
        )
    except RuntimeError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    elapsed = time.perf_counter() - t0
    emit_gh = os.environ.get("GITHUB_ACTIONS") == "true" and not args.no_annotations

    # Print blocking violations (deduplicated across diff + baseline)
    seen_blocking: set[tuple[str, str, int, str, str | None]] = set()
    for label, group in (
        ("COMMIT", result.commit_violations),
        ("DIFF", result.diff_violations),
        ("BASELINE-REGRESSION", result.baseline_regressions),
    ):
        for f in group:
            key = (f.rule, f.path, f.line, f.message, f.commit)
            if key in seen_blocking:
                continue
            seen_blocking.add(key)
            print(f"[{label}] {f.format_text()}")
            if emit_gh:
                print(f.format_github_annotation())

    for w in result.warnings:
        print(w.format_text())
        if emit_gh:
            print(w.format_github_annotation())

    if result.ruff_passed is False and result.ruff_output:
        print("[RUFF] Failures:")
        print(result.ruff_output)

    print(
        f"@frenck audit {'PASSED' if result.exit_code == 0 else 'FAILED'} in {elapsed:.2f}s "
        f"(commits={len(result.commit_violations)}, diff={len(result.diff_violations)}, "
        f"regressions={len(result.baseline_regressions)}, baselined={len(result.baselined_findings)}, "
        f"warnings={len(result.warnings)}, ruff={'skip' if result.ruff_passed is None else ('ok' if result.ruff_passed else 'fail')})"
    )

    if args.step_summary:
        summary_file = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if summary_file:
            md = format_step_summary_markdown(result, elapsed)
            with Path(summary_file).open("a", encoding="utf-8") as fh:
                fh.write(md + "\n")

    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
